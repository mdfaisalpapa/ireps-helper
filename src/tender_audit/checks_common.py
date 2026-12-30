"""Shared constants, cache, and low-level helpers for tender_audit checks."""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import tempfile
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pymupdf
import pytesseract
from PIL import Image

_logger = logging.getLogger(__name__)
_RUN_CACHE: dict[str, Any] = {}
_RAPIDOCR_ENGINE: Any = None
_RAPIDOCR_LOCK = threading.Lock()


def _collapse_ws(s: str) -> str:
    """Collapse internal whitespace runs to single spaces and strip."""
    return re.sub(r"\s+", " ", s).strip()


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a temp file in the same directory and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def clear_run_cache() -> None:
    """Clear per-run memoization cache."""
    _RUN_CACHE.clear()


def _load_zonal_pos_cache(root: Path) -> dict[str, str]:
    """Load `_extracted/zonal_pos_cache.json` safely, returning `{}` on missing/invalid data."""
    cache_path = root / "_extracted" / "zonal_pos_cache.json"
    if not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        _logger.warning("Failed to read zonal_pos_cache %s: %s", cache_path, exc)
        return {}


def _scan_zonal_pos_pvc(root: Path, *, has_existing_app_hits: bool = False) -> tuple[list[str], list[str]]:
    """Scan cached Zonal PO texts for PVC Applicable / Not Applicable references."""
    app_hits: list[str] = []
    na_hits: list[str] = []
    na_set: set[str] = set()
    app_set: set[str] = set()
    for zk, zv in _load_zonal_pos_cache(root).items():
        if not isinstance(zv, str):
            continue
        label = f"ZonalPO F/{zk}"
        found_na = False
        found_app = False
        for m_pvc in re.finditer(r"\bPVC\s*[:|=\-]\s*(NOT\s*APPLICABLE|N\s*/\s*A|NA|APPLICABLE)\b", zv, re.I):
            val = _collapse_ws(m_pvc.group(1)).upper().replace(" ", "")
            if val in ("NOTAPPLICABLE", "N/A", "NA"):
                found_na = True
            else:
                found_app = True
        if found_na and label not in na_set:
            na_set.add(label)
            na_hits.append(label)
        if found_app and not found_na and label not in app_set:
            app_set.add(label)
            app_hits.append(label)
        if not (has_existing_app_hits or app_hits) and label not in na_set:
            pvc_phrase_na = re.search(
                r"Price\s*Variation\s*Clause\s*[:|=\-]?\s*(?:NOT\s*APPLICABLE|N\s*/\s*A|NA)\b",
                zv,
                re.I,
            )
            if not pvc_phrase_na and re.search(r"Price\s*Variation\s*Clause\b", zv, re.I):
                if any(k in zv.lower() for k in ("p.o.no", "purchase order", "history sheet")):
                    app_set.add(label)
                    app_hits.append(label)
    app_hits = [h for h in app_hits if h not in na_set]
    return app_hits, na_hits


def _bidder_cache_dirs(root: Path, *, existing_only: bool = False) -> tuple[Path, ...]:
    """Return canonical bidder PDF extraction cache directories in lookup order."""
    dirs = (root / "_extracted" / "bidder_docs_cache", root / "_extracted_bidder")
    if existing_only:
        return tuple(d for d in dirs if d.is_dir())
    return dirs


_BIDDER_DOC_KEYWORDS = re.compile(
    r"(local|ca|makeinindia|mii|udyam|uddam|msme|uvam|approval|prototype|commercialterms|[-_]lc|self_decla|udin|cert|document|delcer|inspect|emd|receipt)",
    re.IGNORECASE,
)


_LC_DOC_SUBSTRS = ("local", "ca", "makeinindia", "mii", "-lc", "_lc", "self_decla", "udin", "cert", "document", "delcer")


_OFFICIAL_UDYAM_HOSTS = frozenset({"udyamregistration.gov.in", "www.udyamregistration.gov.in"})


_IREPS_SIG_RE = re.compile(
    r"(?:page\s+\d+\s+of\s+\d+|Digitally\s+signed\s+by\b.{0,400}?Signature\s+Not\s+Verified|Reason:\s*IREPS-CRIS|Location:\s*New\s*Delhi)",
    re.IGNORECASE | re.DOTALL,
)


_FIRM_STOP_WORDS = frozenset(
    {"M", "S", "MS", "PRIVATE", "PVT", "LIMITED", "LTD", "LLP", "COMPANY", "CO", "INDIA", "AND"}
)


def _fmt_rate(val: float) -> str:
    """Format unit rate: >=1000 as ,.0f (if whole) or ,.2f; <1000 with 2-4 significant decimals."""
    if abs(val) >= 1000:
        return f"{val:,.0f}" if abs(val - round(val)) < 1e-6 else f"{val:,.2f}"
    s = f"{val:.4f}".rstrip("0")
    if "." in s:
        int_p, dec_p = s.split(".", 1)
        if len(dec_p) < 2:
            dec_p = dec_p.ljust(2, "0")
        return f"{int_p}.{dec_p}"
    return f"{s}.00"


def _firm_name_matches(bidder_name: str, target_text: str, is_short_name: bool = False) -> bool:
    """Verify whether a certificate's enterprise name or body text belongs to the bidder."""
    candidates: list[list[str]] = []
    full_bt = _core_firm_tokens(bidder_name)
    if full_bt:
        candidates.append(full_bt)
    if "-" in bidder_name:
        prefix, suffix = bidder_name.rsplit("-", 1)
        suf_toks = _core_firm_tokens(suffix)
        raw_suf_toks = re.findall(r"[A-Za-z0-9]+", suffix)
        pref_bt = _core_firm_tokens(prefix)
        _suf_is_single_city = len(suf_toks) == 1 and suf_toks[0].isalpha()
        _suf_is_multi_city = (
            len(suf_toks) in (2, 3)
            and len(raw_suf_toks) in (2, 3)
            and all(t.isalpha() for t in raw_suf_toks)
            and len(pref_bt) >= 2
            and not any(t.upper() in _FIRM_STOP_WORDS for t in raw_suf_toks)
        )
        # Strip trailing 1-, 2-, or 3-word city/district suffix (never truncate HI-TECH -> HI)
        if (_suf_is_single_city or _suf_is_multi_city) and len("".join(pref_bt)) >= 4 and pref_bt != full_bt:
            candidates.append(pref_bt)
    if not candidates:
        return False

    if is_short_name:
        tt = _core_firm_tokens(target_text)
        if not tt:
            return False
        for bt in candidates:
            ratio = difflib.SequenceMatcher(None, " ".join(bt), " ".join(tt)).ratio()
            overlap = len(set(bt) & set(tt)) / len(set(bt))
            if ratio >= 0.78 or overlap >= 0.8:
                return True
        return False

    txt_norm = re.sub(r"[^A-Z0-9]+", " ", target_text.upper())
    txt_compact = txt_norm.replace(" ", "")
    target_lines = [_core_firm_tokens(ln) for ln in target_text.splitlines()]
    target_lines = [lt for lt in target_lines if lt]
    for bt in candidates:
        joined = "".join(bt)
        if len(joined) >= 6 and joined in txt_compact:
            return True
        present = sum(1 for t in bt if re.search(rf"\b{re.escape(t)}\b", txt_norm))
        if present / len(bt) >= 0.8:
            return True
        bt_str = " ".join(bt)
        if any(difflib.SequenceMatcher(None, bt_str, " ".join(lt)).ratio() >= 0.78 for lt in target_lines):
            return True
    return False


def _make_matches_firm_initials(firm_name: str, make: str) -> bool:
    """Match an abbreviated Make/Brand (e.g. KEC, VITPL, ATL, Rahee) to the bidder's own firm name."""
    mk_clean = re.sub(r"[^A-Za-z0-9]", "", make or "").upper()
    if len(mk_clean) < 2 or not mk_clean.isalpha():
        return False
    base = re.sub(r"^\s*M\s*/?\s*S\.?\s+", "", (firm_name or "").strip(), flags=re.I)
    if "-" in base:
        prefix, suffix = base.rsplit("-", 1)
        suf_toks = _core_firm_tokens(suffix)
        raw_suf_toks = re.findall(r"[A-Za-z0-9]+", suffix)
        pref_bt = _core_firm_tokens(prefix)
        _suf_single = len(suf_toks) == 1 and suf_toks[0].isalpha()
        _suf_multi = (
            len(suf_toks) in (2, 3)
            and len(raw_suf_toks) in (2, 3)
            and all(t.isalpha() for t in raw_suf_toks)
            and len(pref_bt) >= 2
            and not any(t.upper() in _FIRM_STOP_WORDS for t in raw_suf_toks)
        )
        if (_suf_single or _suf_multi) and len("".join(pref_bt)) >= 4:
            base = prefix
    words = [w.upper() for w in re.findall(r"[A-Za-z0-9]+", base) if w]
    if not words:
        return False
    corp_drop = {"PRIVATE", "PVT", "LIMITED", "LTD", "LLP", "AND", "M", "S", "MS"}
    pvt_drop = {"PRIVATE", "PVT", "AND", "M", "S", "MS"}
    acronyms = {
        "".join(w[0] for w in words),
        "".join(w[0] for w in words if w not in pvt_drop),
        "".join(w[0] for w in words if w not in corp_drop),
        "".join(w[0] for w in words if w not in _FIRM_STOP_WORDS),
    }
    if mk_clean in acronyms:
        return True
    first_core = next((w for w in words if w not in _FIRM_STOP_WORDS), "")
    return bool(first_core and len(mk_clean) >= 3 and mk_clean == first_core)


def _find_eoffice_correspondence_pdf(root: Path) -> Path | None:
    """Prefer separate eoffice_correspondence.pdf (1:1 folio numbers), fallback to eoffice_complete_file.pdf."""
    for name in ("eoffice_correspondence.pdf", "eoffice_complete_file.pdf"):
        p = root / name
        if p.is_file() and p.stat().st_size > 0:
            return p
    return None


def _extract_nit_clauses(clean_text: str) -> list[tuple[str, str, str]]:
    """Extract (section_name, clause_no, clause_text) tuples from cleaned NIT markdown."""
    section = "HEADER"
    clauses: list[tuple[str, str, str]] = []
    cur_no = ""
    cur_parts: list[str] = []

    section_re = re.compile(
        r"^(?:#{1,3}\s*\*{0,2})?(?:\d+\.\s*)?"
        r"(ELIGIBILITY CONDITIONS|Special Eligibility Criteria|COMPLIANCE CONDITIONS|Check List|"
        r"Commercial-Compliance|General Instructions|Other Conditions|Special Conditions|"
        r"Technical-Compliances|DOCUMENTS ATTACHED WITH TENDER|RESPONSIVENESS|T AND C|"
        r"Undertakings?|Bidder Certifications?|Bidders shall confirm and certify\b[^:\n]*)",
        re.I,
    )
    row_start_re = re.compile(r"^\|?\s*(\d{1,2})\s*(?:\||\s)\s*(.+)$")

    def flush() -> None:
        nonlocal cur_no, cur_parts
        if cur_no and cur_parts:
            text = re.sub(r"\s+", " ", " ".join(cur_parts)).strip(" |")
            if len(text) > 12:
                clauses.append((section, cur_no, text))
        cur_no = ""
        cur_parts = []

    for line in clean_text.splitlines():
        s = line.strip()
        if not s:
            continue
        s_plain = s.replace("*", "").strip()
        m_sec = section_re.search(s_plain)
        if m_sec and len(s_plain) < 130:
            flush()
            sec_raw = m_sec.group(1).strip()
            if re.match(r"^Bidders\s+shall\s+confirm\s+and\s+certify\b", sec_raw, re.I):
                section = "Undertakings"
            else:
                section = sec_raw
            continue
        # Skip boilerplate table header lines
        if re.match(r"^\|?\s*\*?\*?S\.No\*?\*?", s, re.I):
            continue
        m_row = row_start_re.match(s)
        if m_row and section not in ("HEADER", "DOCUMENTS ATTACHED WITH TENDER"):
            num = m_row.group(1)
            rest = m_row.group(2).replace("|", " ").strip()
            # Avoid false positives on standalone numbers/dates
            if int(num) <= 99 and not re.match(
                r"^(?:(?:of|numbers|nos|months|days|years?|weeks?|lakhs?|crores?|mm)\b|%(?=\s|$|[.,;:]))",
                rest,
                re.I,
            ):
                flush()
                cur_no = num
                cur_parts = [rest]
                continue
        if cur_no:
            cleaned = s.replace("|", " ").strip()
            if cleaned:
                cur_parts.append(cleaned)
    flush()
    return clauses


def _clean_nit_text(nit_text: str) -> str:
    """Strip PDF page headers/footers and markdown table noise from extracted NIT text."""
    lines: list[str] = []
    seen_tender_no = False
    seen_closing = False
    for raw in nit_text.splitlines():
        s = raw.strip()
        if not s:
            lines.append("")
            continue
        if re.match(r"^(<!--\s*Page\s+\d+\s*-->|Page\s+\d+\s+of\s+\d+|Run Date/Time:|STORES/[A-Z\s]+RLY\s+TENDER\s+DOCUMENT)", s, re.I):
            continue
        if re.match(r"^\*\*Tender No:\*\*", s, re.I):
            if seen_tender_no:
                continue
            seen_tender_no = True
        elif re.match(r"^\*\*Closing Date/Time:\*\*", s, re.I):
            if seen_closing:
                continue
            seen_closing = True
        s = s.replace("<br>", " ").replace("~~", "")
        if re.match(r"^\|[-\s|]+\|$", s):
            continue
        lines.append(s)
    return "\n".join(lines)


def _core_firm_tokens(s: str) -> list[str]:
    s = re.sub(r"\bM\s*/\s*S\.?\b", " ", s, flags=re.I).replace("&", " ")
    toks = re.findall(r"[A-Z0-9]+", s.upper())
    out = [t for t in toks if t not in _FIRM_STOP_WORDS and len(t) >= 2]
    return out or [t for t in toks if t not in _FIRM_STOP_WORDS]


def _parse_num(s: str) -> float:
    cleaned = s.replace(",", "").strip()
    if not cleaned or cleaned.upper() in ("-", "N/A", "NA", "NIL", "NONE"):
        return 0.0
    return float(cleaned)


def _format_multi_items(items: list[str], *, indent: str = "  ", limit: int | None = None) -> str:
    """Render multi-item findings as bullet lines when >1 item exists; keep single-item inline."""
    if not items:
        return ""
    shown = items[:limit] if limit is not None else items
    if len(shown) == 1:
        return f" {shown[0]}"
    return "\n" + "\n".join(f"{indent}- {it}" for it in shown)


def _extract_nit_pl(plain_nit: str) -> str:
    """Extract 8-to-12 digit PL / Unified PL (UPL) code from cleaned NIT text."""
    m_lbl = re.search(
        r"(?:Unified\s*PL|UPL|Item\s*Code|PL\s*No\.?)\s*[:|]?\s*(\d{8,12})\b",
        plain_nit,
        re.I,
    )
    if m_lbl:
        return m_lbl.group(1)
    m_row = re.search(r"^\|\s*\d+\s*\|\s*(\d{8,12})\s*\|", plain_nit, re.M)
    if m_row:
        return m_row.group(1)
    m_tno = re.search(r"Tender\s*No\.?\s*[:|]?\s*([0-9A-Z]+)", plain_nit, re.I)
    tender_no = m_tno.group(1) if m_tno else ""
    for m_fb in re.finditer(r"\b(\d{8,12})\b", plain_nit):
        cand = m_fb.group(1)
        if tender_no and cand == tender_no:
            continue
        prefix = plain_nit[max(0, m_fb.start() - 30) : m_fb.start()]
        if re.search(r"Tender\s*No\.?\s*[:|]?\s*$", prefix, re.I):
            continue
        return cand
    return ""


_OCR_DONE_MARKER = "<!-- ocr_done:v1 -->"


def _extract_pdf_cached(
    pdf_path: Path,
    cache_dir: Path,
    bid_id: str,
    *,
    alt_cache_dirs: tuple[Path, ...] = (),
    on_progress: Any = None,
) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{bid_id}_{pdf_path.stem}.md"
    cached = cache_dir / fname
    pdf_mtime_ns = pdf_path.stat().st_mtime_ns if pdf_path.is_file() else None
    for cand in (cached, *(d / fname for d in alt_cache_dirs)):
        if not cand.is_file():
            continue
        c_stat = cand.stat()
        if pdf_mtime_ns is not None and c_stat.st_mtime_ns < pdf_mtime_ns:
            continue
        c_txt = cand.read_text(encoding="utf-8", errors="replace")
        if _OCR_DONE_MARKER in c_txt:
            return c_txt
        if c_stat.st_size > 200:
            pages = re.split(r"<!--\s*Page\s+\d+\s*-->", c_txt)[1:] or [c_txt]
            needs_reocr = any(
                ("IREPS-CRIS" in p or "Signature Not" in p) and len(_IREPS_SIG_RE.sub("", p).strip()) < 50
                for p in pages
            )
            if not needs_reocr and len(_IREPS_SIG_RE.sub("", c_txt).strip()) >= 50:
                return c_txt

    doc = pymupdf.open(pdf_path)
    def _ocr_single(img: Image.Image) -> tuple[str, Exception | None]:
        try:
            return (pytesseract.image_to_string(img) or "").strip(), None
        except (OSError, RuntimeError, ValueError) as exc:
            return "", exc

    page_texts: dict[int, str] = {}
    ocr_indices: list[int] = []
    ocr_errors = 0
    n_pages = 0
    try:
        n_pages = len(doc)
        for i, page in enumerate(doc):
            t = (page.get_text("text") or "").strip()
            t_clean = _IREPS_SIG_RE.sub("", t).strip()
            if len(t_clean) < 50:
                ocr_indices.append(i)
            else:
                page_texts[i] = t
        if ocr_indices:
            os.environ.setdefault("OMP_THREAD_LIMIT", "1")
            workers = min(6, max(1, (os.cpu_count() or 2) - 1), len(ocr_indices))
            if on_progress and len(ocr_indices) >= 5:
                on_progress(f"OCR {pdf_path.name} ({len(ocr_indices)}/{n_pages} scanned pages, {workers}w)...")
            if workers == 1:
                for idx in ocr_indices:
                    try:
                        pix = doc[idx].get_pixmap(dpi=200, colorspace=pymupdf.csRGB, alpha=False)
                        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    except (OSError, RuntimeError, ValueError) as exc:
                        _logger.warning("Render failed for %s page %d: %s", pdf_path.name, idx + 1, exc)
                        page_texts[idx] = ""
                        ocr_errors += 1
                        continue
                    txt, err = _ocr_single(img)
                    if err is not None:
                        _logger.warning("OCR failed for %s page %d: %s", pdf_path.name, idx + 1, err)
                        ocr_errors += 1
                    page_texts[idx] = txt
            else:
                batch_size = workers * 2
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for start in range(0, len(ocr_indices), batch_size):
                        if on_progress and len(ocr_indices) >= 12 and start > 0:
                            on_progress(f"OCR {pdf_path.name} ({start}/{len(ocr_indices)} scanned pages)...")
                        batch = ocr_indices[start : start + batch_size]
                        imgs: list[tuple[int, Image.Image]] = []
                        for idx in batch:
                            try:
                                pix = doc[idx].get_pixmap(dpi=200, colorspace=pymupdf.csRGB, alpha=False)
                                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                                imgs.append((idx, img))
                            except (OSError, RuntimeError, ValueError) as exc:
                                _logger.warning("Render failed for %s page %d: %s", pdf_path.name, idx + 1, exc)
                                page_texts[idx] = ""
                                ocr_errors += 1
                        if imgs:
                            for (idx, _img), (txt, err) in zip(imgs, pool.map(lambda pair: _ocr_single(pair[1]), imgs), strict=True):
                                if err is not None:
                                    _logger.warning("OCR failed for %s page %d: %s", pdf_path.name, idx + 1, err)
                                    ocr_errors += 1
                                page_texts[idx] = txt
    finally:
        doc.close()
    parts = [f"<!-- Page {i + 1} -->\n{page_texts.get(i, '')}" for i in range(n_pages)]
    marker = f"\n{_OCR_DONE_MARKER}\n" if ocr_errors == 0 else "\n"
    text = "\n\n".join(parts) + marker
    _atomic_write_text(cached, text)
    return text


def _read(path: Path | None) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path and path.is_file() else ""


def _extract_udin(txt: str) -> str | None:
    """Extract an 18-char ICAI/ICMAI UDIN (tolerating OCR spaces/noise) or 16-20 char fallback."""
    def _valid_udin(cleaned: str) -> bool:
        if not (16 <= len(cleaned) <= 20 and re.fullmatch(r"[0-9A-Z]+", cleaned)):
            return False
        if not cleaned[:2].isdigit():
            return False
        yr = int(cleaned[:2])
        return 19 <= yr <= 35

    for pat in (
        r"\bUDIN\b[: \t-]*([0-9]{2}[0-9A-Z]{6}(?:[ \t]*[0-9A-Z]){10})(?![0-9A-Za-z])",
        r"\bUDIN\b[: \t-]*([0-9A-Z]{16,20})(?![0-9A-Za-z])",
    ):
        for m in re.finditer(pat, txt, re.I):
            cleaned = re.sub(r"\s+", "", m.group(1)).upper()
            if _valid_udin(cleaned):
                return cleaned
    for m_noisy in re.finditer(r"\bUDIN\b[: \t-]*([^\n(,;]{16,30})", txt, re.I):
        raw_seg = re.split(r"\bDate\b", m_noisy.group(1), maxsplit=1, flags=re.I)[0]
        cleaned = re.sub(r"[\s|]+", "", raw_seg).upper()
        if _valid_udin(cleaned):
            return cleaned
    return None


def _find_file(root: Path, names: list[str], prefix: str | None = None) -> Path | None:
    extracted = root / "_extracted"
    for name in names:
        for base in (root, extracted):
            p = base / name
            if p.is_file():
                return p
    if prefix and extracted.is_dir():
        for p in sorted(extracted.glob("*.md")):
            if p.name.lower().startswith(prefix.lower()):
                return p
    return None


def _find_common_docs_dir(root: Path) -> Path | None:
    """Locate shared _common_docs directory (sibling of tender folder or ~/tenders/_common_docs)."""
    for candidate in (root.parent / "_common_docs", Path("~/tenders/_common_docs").expanduser()):
        if candidate.is_dir():
            return candidate
    return None


def _ireps_doc_url_map(root: Path) -> dict[tuple[str, str], str]:
    """Map (bid_id, local_pdf_filename) -> direct IREPS download URL from tabulation HTML."""
    url_map: dict[tuple[str, str], str] = {}
    for name in ("ireps_tech_tabulation.html", "ireps_fin_tabulation.html"):
        hp = root / name
        if not hp.is_file():
            continue
        html = hp.read_text(encoding="utf-8", errors="replace")
        bm = re.search(
            r"""function\s+downloadBidderDoc[^}]*?['"](/(?:ireps|epsn|epsr)/[^'"]+)['"]""",
            html,
            re.S,
        )
        if not bm:
            continue
        base_prefix = bm.group(1).rstrip("/")
        for bid_id, doc_id, fname in re.findall(
            r"""downloadBidderDoc\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*\)""",
            html,
        ):
            safe_fname = re.sub(r"[^A-Za-z0-9._-]", "_", fname)
            url_map[(bid_id, f"{doc_id}-{safe_fname}")] = (
                f"https://www.ireps.gov.in{base_prefix}/{bid_id}/{doc_id}-{quote(fname, safe='._-()')}"
            )
    return url_map


def _ocr_pdf_rapidocr(pdf_path: Path, cache_dir: Path, bid_id: str, max_pages: int = 5) -> str:
    """Optional cached RapidOCR fallback for PDFs when Tesseract LC% disagrees with IREPS."""
    global _RAPIDOCR_ENGINE
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{bid_id}_{pdf_path.stem}.p{max_pages}.rapidocr.md"
    pdf_mtime_ns = pdf_path.stat().st_mtime_ns if pdf_path.is_file() else None
    if cached.is_file() and cached.stat().st_size > 0:
        if pdf_mtime_ns is None or cached.stat().st_mtime_ns >= pdf_mtime_ns:
            return cached.read_text(encoding="utf-8", errors="replace")

    try:
        import numpy as np  # type: ignore
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except ImportError:
        return ""

    try:
        with _RAPIDOCR_LOCK:
            if _RAPIDOCR_ENGINE is None:
                _RAPIDOCR_ENGINE = RapidOCR()
            engine = _RAPIDOCR_ENGINE
        doc = pymupdf.open(pdf_path)
        pages_out: list[str] = []
        try:
            for i in range(min(max_pages, len(doc))):
                pix = doc[i].get_pixmap(dpi=200, colorspace=pymupdf.csRGB, alpha=False)
                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
                res, _ = engine(arr)
                lines = [item[1] for item in (res or []) if len(item) >= 2 and item[1]]
                pages_out.append(f"<!-- Page {i + 1} -->\n" + "\n".join(lines))
        finally:
            doc.close()
        text = "\n\n".join(pages_out).strip()
        if text:
            _atomic_write_text(cached, text)
        return text
    except (OSError, RuntimeError, ValueError) as exc:
        _logger.debug("RapidOCR failed for %s: %s", pdf_path, exc)
        return ""


def detect_tender_profile(
    root: Path,
    nit_text: str = "",
    fin_text: str = "",
    tech_md: str = "",
    tc_text: str = "",
) -> dict[str, Any]:
    """Deterministically classify tender profile from NIT, tabulations, TCM, and uploaded filenames."""
    if not nit_text:
        nit_path = _find_file(root, [], prefix="viewNitPdf")
        nit_text = _read(nit_path)
    if not fin_text:
        fin_text = _read(_find_file(root, ["ireps_fin_tabulation.md"]))
    if not tech_md:
        tech_md = _read(root / "ireps_tech_tabulation.md")
    if not tc_text:
        tc_text = _read(_find_file(root, ["01_TC_Minutes_Page.md"]))

    doc_names: list[str] = []
    for p in root.glob("*.pdf"):
        doc_names.append(p.name)
    bdocs_dir = root / "bidder_docs"
    if bdocs_dir.is_dir():
        for p in bdocs_dir.rglob("*.pdf"):
            doc_names.append(p.name)

    corpus = "\n".join([nit_text, fin_text, tech_md, tc_text, " ".join(doc_names)])
    scores: dict[str, int] = {
        "mp_turnkey": 0,
        "stores_stock": 0,
        "stores_non_stock": 0,
        "service_works": 0,
    }
    matched: dict[str, list[str]] = {k: [] for k in scores}

    def _add(prof: str, weight: int, label: str, pat: str) -> None:
        if re.search(pat, corpus, re.I):
            scores[prof] += weight
            if label not in matched[prof]:
                matched[prof].append(label)

    # M&P / Turnkey signals
    _add("mp_turnkey", 4, "Bid Document Part-I/II", r"Bid\s+Document\s+Part[-\s]*(?:I|II|1|2)\b")
    _add("mp_turnkey", 4, "Proving Test Certificate (Annexure L)", r"Proving\s+Test\s+Certificate|Annexure[-\s]*L\b")
    _add("mp_turnkey", 3, "Joint Commissioning Note", r"Joint\s+Commissioning\s+Note")
    _add("mp_turnkey", 3, "CAMC", r"\bCAMC\b|Comprehensive\s+Annual\s+Maintenance")
    _add("mp_turnkey", 3, "COFMOW / M&P Machine", r"\bCOFMOW\b|Wheel\s+Lathe|Under\s+Floor\s+Pit|CNC\s+Machine")
    _add("mp_turnkey", 3, "Turnkey Foundation/Track/Power", r"Foundation.{0,60}(?:Linkage\s+of\s+track|power\s+supply)|turnkey")
    _add("mp_turnkey", 2, "60/20/20 Milestone Payment", r"60%\s*Payment.{0,120}20%\s*(?:Intermediate|Payment)")
    _add("mp_turnkey", 2, "Warranty Bank Guarantee", r"Warranty\s+Bank\s+Guarantee")
    _add("mp_turnkey", 2, "Structured Annex_8..40 Files", r"Annex_(?:8|9|10|11|40)[_-]")
    _add("mp_turnkey", 1, "Site Plan / Machine Catalogue", r"Site\s*Plan|Machine\s*Catalogue")

    # Stores — Stock signals
    _add("stores_stock", 3, "UVAM / RDSO Approved Vendor", r"\b(?:UVAM|RDSO|CLW|ICF|BLW|RCF)\b.{0,40}(?:Approved|Vendor|Item\s*Id|Directory)")
    _add("stores_stock", 3, "8-Digit PL Code", r"(?:Item\s*Code/PL\s*No|PL\s*No\.?)\s*[-:|]?\s*\d{8}\b")
    _add("stores_stock", 2, "Bulk / Developmental Order Split", r"Developmental\s+Order|Bulk\s+Order|Pre-?decided\s+splitting")
    _add("stores_stock", 2, "Price Variation Clause (PVC)", r"Price\s+Variation\s+Clause|\bPVC\b.{0,30}(?:applicable|formula|base\s+date)")
    _add("stores_stock", 1, "95%/5% R-Note Payment", r"95%\s*(?:against|on).{0,40}(?:Inspection|R-?Note)")

    # Service / AMC / Works signals
    _add("service_works", 4, "General Conditions of Contract (GCC)", r"General\s+Conditions\s+of\s+Contract|\bGCC\b")
    _add("service_works", 3, "Manpower / Housekeeping / Security", r"Manpower|Housekeeping|Security\s+Services|Conservancy")
    _add("service_works", 2, "SLA / Minimum Wages / EPF-ESIC", r"Service\s+Level\s+Agreement|Minimum\s+Wages|\bEPF\b.{0,20}\bESIC\b")

    # Stores — Non-Stock signals
    _add("stores_non_stock", 3, "Non-Stock / PAC Indent", r"\bNon[-\s]?Stock\b|Proprietary\s+Article\s+Certificate|\bPAC\b")
    _add("stores_non_stock", 1, "100% Receipt & Acceptance", r"100%\s*(?:payment\s*)?(?:after|on)\s*receipt\s*and\s*acceptance")

    best_prof = max(scores, key=lambda k: scores[k])
    best_score = scores[best_prof]
    sorted_scores = sorted(scores.values(), reverse=True)
    runner_up = sorted_scores[1] if len(sorted_scores) > 1 else 0

    if best_score == 0:
        best_prof = "stores_non_stock"
        confidence = "low"
    elif best_score >= 8 and (best_score - runner_up) >= 4:
        confidence = "high"
    elif best_score >= 3:
        confidence = "medium"
    else:
        confidence = "low"

    labels = {
        "mp_turnkey": "M&P / Turnkey",
        "stores_stock": "Stores — Stock",
        "stores_non_stock": "Stores — Non-Stock",
        "service_works": "Service / AMC / Works",
    }
    return {
        "profile": best_prof,
        "label": labels[best_prof],
        "confidence": confidence,
        "scores": scores,
        "signals": matched[best_prof][:6],
    }


_DATE_TOKEN_RE = r"(?:\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?[\s./-]+[A-Za-z]{3,9},?[\s./-]+\d{2,4})"


def _parse_date_flexible(raw: str) -> datetime | None:
    s = _collapse_ws(raw or "")
    if not s:
        return None
    s_compact = re.sub(r"\s+", "", s)
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s_compact, fmt)
        except ValueError:
            continue
    s_words = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", s, flags=re.I)
    s_words = re.sub(r"[,./-]+", " ", s_words)
    s_words = _collapse_ws(s_words)
    for fmt in ("%d %b %Y", "%d %B %Y", "%d %b %y", "%d %B %y"):
        try:
            return datetime.strptime(s_words, fmt)
        except ValueError:
            continue
    return None


def _check_perf_item_relevance(corpus: str, nit_text: str, tech_md: str) -> list[str]:
    """Flag performance statements/certificates that appear to pertain to a different item."""
    if not corpus or not re.search(r"performance|supply\s*list|completed\s*order|proof\s*of\s*suppl|ptc", corpus, re.I):
        return []
    src = f"{tech_md or ''}\n{nit_text or ''}"
    m_item = re.search(
        r"(?:Item\s*Description|Brief\s*Description|Description\s*of\s*(?:Store|Item|Work)|Name\s*of\s*Work)\s*[:|]\s*([^\n|]{6,220})",
        src,
        re.I,
    )
    if not m_item:
        return []
    stop = {
        "supply", "item", "items", "tender", "railway", "railways", "indian", "system", "machine",
        "equipment", "work", "works", "number", "numbers", "quantity", "year", "years", "certificate",
        "performance", "statement", "satisfactory", "order", "purchase", "date", "india", "limited",
        "private", "with", "from", "that", "this", "unit", "units", "complete", "accessories",
        "standard", "clause", "para", "part", "section", "specification", "model", "make", "type",
        "including", "along", "installation", "commissioning", "testing", "training", "warranty",
    }
    item_kws = [
        w.lower()
        for w in re.findall(r"[a-zA-Z][a-zA-Z0-9-]{3,}", m_item.group(1))
        if w.lower() not in stop
    ]
    item_kws = list(dict.fromkeys(item_kws))[:12]
    if len(item_kws) < 2:
        return []
    corp_low = corpus.lower()
    overlap = sum(1 for kw in item_kws if kw in corp_low)
    if overlap > 0:
        return []
    equip_terms = (
        "lathe", "crane", "compressor", "welding", "transformer", "switchgear", "coach", "wagon",
        "locomotive", "signal", "cable", "pump", "generator", "furnace", "grinding", "milling",
        "drilling", "boring", "press", "forklift", "tractor", "battery", "inverter", "chiller",
        "conveyor", "valve", "bearing", "wheel", "axle", "bogie", "brake", "coupler", "pantograph",
        "rectifier",
    )
    other_items = [t for t in equip_terms if re.search(rf"\b{t}s?\b", corp_low) and t not in item_kws]
    if not other_items:
        return []
    return [
        f"⚠️ Performance document may pertain to a different item (0/{len(item_kws)} tender item keyword match; mentions {', '.join(other_items[:3])})"
    ]


def _evaluate_special_eligibility(
    root: Path,
    nit_text: str,
    tech_md: str,
    fin_md: str = "",
    docs_map: dict[str, dict[str, str]] | None = None,
    on_progress: Any = None,
) -> dict[str, Any]:
    """Deterministically evaluate NIT Section 4 Special Eligibility Criteria across all bidders."""
    findings: list[str] = []
    per_bidder_notes: dict[str, list[str]] = defaultdict(list)
    if not tech_md:
        return {"findings": findings, "per_bidder_notes": dict(per_bidder_notes), "items_checked": 0}

    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    flat_nit = re.sub(r"\s+", " ", plain_nit)

    t_no_m = (
        re.search(r"Tender\s*(?:No\.?|Number)\s*[:|]\s*([A-Z0-9/-]+)", tech_md, re.I)
        or re.search(r"Tender\s*(?:No\.?|Number)\s*[:|]\s*([A-Z0-9/-]+)", flat_nit, re.I)
    )
    tender_no = t_no_m.group(1) if t_no_m else ""

    closing_dt: datetime | None = None
    m_close = re.search(
        rf"(?:Closing\s*Date\s*/?\s*Time|Tender\s*Closing\s*Date\s*Time)\s*\|\s*({_DATE_TOKEN_RE})",
        tech_md,
        re.I,
    )
    if m_close:
        closing_dt = _parse_date_flexible(m_close.group(1))

    tender_prof = detect_tender_profile(root, nit_text=nit_text or "", fin_text=fin_md or "", tech_md=tech_md or "")["profile"]

    # 1. Extract Special Eligibility Criteria blocks from tech_md
    sec_match = re.search(
        r"\|\s*Special\s+Eligibility\s+Criteria\s*\|(.*?)(?=\n\s*\|\s*(?:Certificate|Commercial-Compliance|Check\s*List|Technical-Compliance|Compliance\s+Conditions)\b|\Z)",
        tech_md,
        re.S | re.I,
    )
    criteria_items: list[dict[str, Any]] = []
    if sec_match:
        sec_block = sec_match.group(1)
        item_splits = list(re.finditer(r"^\|\s*(\d+)\s*\|\s*(.+)$", sec_block, re.M))
        for idx, m_item in enumerate(item_splits):
            sno = m_item.group(1)
            desc = re.sub(r"\s+", " ", m_item.group(2)).strip().rstrip("|").strip()
            start_pos = m_item.end()
            end_pos = item_splits[idx + 1].start() if idx + 1 < len(item_splits) else len(sec_block)
            sub_tbl = sec_block[start_pos:end_pos]
            rows: list[dict[str, str]] = []
            for rline in sub_tbl.splitlines():
                rs = rline.strip()
                m_br = re.match(
                    r"^\|\s*([^|]+?\[(\d+)\])\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|?$",
                    rs,
                )
                if m_br:
                    rows.append(
                        {
                            "firm": re.sub(r"\s+", " ", m_br.group(1)).strip(),
                            "bid_id": m_br.group(2),
                            "complied": m_br.group(3).strip(),
                            "remarks": m_br.group(4).strip(),
                            "docs": m_br.group(5).strip(),
                        }
                    )
            criteria_items.append({"sno": sno, "desc": desc, "rows": rows})

    # 2. Parse Context Specific Documents Attached By Bidders
    ctx_docs: dict[str, dict[str, str]] = defaultdict(dict)
    m_ctx = re.search(
        r"\|\s*Context\s+Specific\s+Documents\s+Attached\s+By\s+Bidders\s*\|(.*?)(?=\n\s*\|\s*(?:Make\s+Brand|Financial|Deviations|Bid\s+Security)\b|\Z)",
        tech_md,
        re.S | re.I,
    )
    if m_ctx:
        cur_bid = ""
        for cline in m_ctx.group(1).splitlines():
            cs = cline.strip()
            m_bf = re.match(r"^\|\s*\d+\s*\|\s*[^|]+?\[(\d+)\]", cs)
            if m_bf:
                cur_bid = m_bf.group(1)
                continue
            if cur_bid:
                m_ct = re.match(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|?$", cs)
                if m_ct and m_ct.group(1).strip().lower() != "context type":
                    ctx_docs[cur_bid][m_ct.group(1).strip().lower()] = m_ct.group(2).strip()

    # 3. Parse Make Brand table & Authorized Dealer PO requests
    make_by_bid: dict[str, list[str]] = defaultdict(list)
    m_mb = re.search(r"\|\s*Make\s+Brand\s*\|(.*?)(?=\n\s*#|$)", tech_md, re.S | re.I)
    if m_mb:
        for mline in m_mb.group(1).splitlines():
            ms = mline.strip()
            m_mr = re.match(r"^\|\s*[^|]+?\[(\d+)\]\s*\|\s*([^|]+?)\s*\|?$", ms)
            if m_mr:
                mk = m_mr.group(2).strip()
                if mk and mk != "-":
                    make_by_bid[m_mr.group(1)].append(mk)

    dealer_po_by_bid: dict[str, str] = {}
    for _raw_firm, bid_id, raw_dealer in re.findall(
        r"\|\s*([^|\n]+\[(\d+)\])\s*\|\s*([^|\n]+?)\s*/\s*Our\s+Authorized\s+Dealer",
        tech_md,
        re.I,
    ):
        dealer_po_by_bid[bid_id] = re.sub(r"\s+", " ", raw_dealer).strip()

    # Collect all known bidders
    all_bidders: dict[str, str] = {}
    for item in criteria_items:
        for r in item["rows"]:
            all_bidders[r["bid_id"]] = r["firm"]
    for m_bf in re.finditer(r"\|\s*([^|\n]+?\[(\d+)\])\s*\|", tech_md):
        bid_k = m_bf.group(2)
        if bid_k not in all_bidders:
            all_bidders[bid_k] = re.sub(r"\s+", " ", m_bf.group(1)).strip()

    # 4. Evaluate each Special Eligibility row (Complied / Remarks / Attachments)
    has_oem_criterion = False
    has_para0500_criterion = False
    for item in criteria_items:
        sno = item["sno"]
        desc_low = item["desc"].lower()
        is_oem_row = "preferably manufacturers should participate" in desc_low or "authorization letter issued by the oem" in desc_low
        is_0500_row = "para 0500" in desc_low or "0501" in desc_low
        if is_oem_row:
            has_oem_criterion = True
        if is_0500_row:
            has_para0500_criterion = True

        for r in item["rows"]:
            bid_id = r["bid_id"]
            firm = r["firm"]
            comp = r["complied"]
            rem = r["remarks"]
            docs_txt = r["docs"]
            if comp.lower() != "yes":
                msg = f"Sec 4 S.No.{sno}: Complied=`{comp or 'Blank'}` (Remarks: `{rem or 'NIL'}`)"
                findings.append(f"⚠️ `{firm}` — {msg}")
                per_bidder_notes[bid_id].append(msg)
            elif rem and rem.upper() not in ("NIL", "N/A", "NA", "-", "COMPLIED", "COMPLIED, WE ARE OEM", "WE ARE OEM"):
                if not re.fullmatch(r"complied[,;:\s-]*(?:we are oem|oem|noted|agreed|accepted)?", rem, re.I):
                    msg = f"Sec 4 S.No.{sno} remark: `{rem[:90]}`"
                    findings.append(f"⚠️ `{firm}` — {msg} (verify no hidden deviation)")
                    per_bidder_notes[bid_id].append(msg)

            if is_0500_row:
                has_spec_doc = bool(docs_txt and docs_txt.upper() not in ("NIL", "N/A", "NA", "-"))
                b_ctx = ctx_docs.get(bid_id, {})
                has_ctx_elig = bool(
                    b_ctx.get("special eligibility criteria")
                    or b_ctx.get("perf-cd")
                    or b_ctx.get("perf-poe")
                )
                if not has_spec_doc and not has_ctx_elig:
                    msg = f"Sec 4 S.No.{sno} (`Para 0500` Qualifying Req.): 0 eligibility/performance docs attached (`Docs={docs_txt or 'NIL'}`)"
                    findings.append(f"⚠️ `{firm}` — {msg}")
                    per_bidder_notes[bid_id].append("Sec 4 Para 0500: no qualifying/performance docs attached")
                else:
                    attached_summary = docs_txt if has_spec_doc else ", ".join(
                        f"{k}={v}" for k, v in b_ctx.items() if k in ("special eligibility criteria", "perf-cd", "perf-poe")
                    )
                    findings.append(f"✅ `{firm}` — Sec 4 S.No.{sno} (`Para 0500`): confirmed with `{attached_summary}`")

    # 5. Evaluate OEM vs. Trader/Agent Authorization (Para 3.4 Part B / S.No. 2)
    if has_oem_criterion or dealer_po_by_bid or make_by_bid:
        cache_dir = root / "_extracted" / "bidder_docs_cache"
        for bid_id, firm in sorted(all_bidders.items()):
            makes = make_by_bid.get(bid_id, [])
            dealer_name = dealer_po_by_bid.get(bid_id, "")
            dinfo = (docs_map or {}).get(bid_id, {})
            is_non_mfg_udyam = (
                tender_prof != "service_works"
                and dinfo.get("udyam_major_activity") in ("Services", "Trading")
                and not dinfo.get("udyam_has_mfg")
            )
            oem_remark = ""
            for item in criteria_items:
                if "preferably manufacturers should participate" in item["desc"].lower():
                    for r in item["rows"]:
                        if r["bid_id"] == bid_id:
                            oem_remark = r["remarks"]

            remark_declares_oem = bool(
                oem_remark
                and re.search(r"\b(?:we\s+are\s+(?:the\s+)?oem|direct\s+oem|manufacturer|own\s+make)\b", oem_remark, re.I)
                and not re.search(r"\bnot\s+(?:an?\s+|the\s+)?oem\b", oem_remark, re.I)
            )
            firm_base = firm.split("[", 1)[0].strip()
            is_non_oem_make = bool(
                not remark_declares_oem
                and any(
                    not re.search(r"\b(?:oem|self|own|manufacturer)\b", mk, re.I)
                    and not (
                        firm_base
                        and (
                            _firm_name_matches(firm_base, mk, is_short_name=True)
                            or _make_matches_firm_initials(firm_base, mk)
                        )
                    )
                    for mk in makes
                )
            )

            is_trader_or_agent = bool(dealer_name or is_non_oem_make or is_non_mfg_udyam)
            if not is_trader_or_agent:
                if oem_remark:
                    findings.append(f"✅ `{firm}` — Direct OEM (`Make={', '.join(makes) or 'OEM'}`, Remark=`{oem_remark}`)")
                continue

            # Scan bidder_docs/<bid_id>/*.pdf for OEM authorization letter
            bdir = root / "bidder_docs" / bid_id
            pdfs = sorted(bdir.glob("*.pdf")) if bdir.is_dir() else []
            dealer_clean = re.sub(r"\s*\(\d+\)\s*$", "", dealer_name).strip() if dealer_name else ""
            if " - " in dealer_clean:
                dealer_prefix = dealer_clean.rsplit(" - ", 1)[0].strip()
                if len(dealer_prefix) >= 4:
                    dealer_clean = dealer_prefix
            auth_hits: list[tuple[str, bool, str]] = []  # (filename, is_valid_auth, detail)
            if on_progress and pdfs:
                on_progress(f"Scanning OEM auth docs for {firm} ({len(pdfs)} PDFs)...")
            alt_caches = (root / "_extracted_bidder",)
            for p in pdfs:
                if re.search(r"form[\s_-]*cra|cra[\s_-]*2|aoc[\s_-]*4|mgt[\s_-]*7|balance[\s_-]*sheet|\bitr\b|gst", p.name, re.I):
                    continue
                txt = _extract_pdf_cached(p, cache_dir, bid_id, alt_cache_dirs=alt_caches, on_progress=on_progress)
                low = txt.lower()
                has_auth = bool(
                    re.search(
                        r"authori[sz]ed\s+(?:dealer|distributor|agent|stockist)|oem\s+authori[sz]ation|manufacturer'?s?\s+authori[sz]ation|dealership\s+certificate|authori[sz]ation\s+letter",
                        low,
                    )
                )
                has_dealer = bool(dealer_clean and len(dealer_clean) >= 4 and _firm_name_matches(dealer_clean, txt))
                if has_auth:
                    tspec = bool(
                        tender_no
                        and len(tender_no) >= 4
                        and re.search(rf"(?<![A-Z0-9/-]){re.escape(tender_no)}(?![A-Z0-9/-])", low, re.I)
                    )
                    m_val = re.search(
                        rf"valid\s*(?:up\s*to|upto|till|until|through)\s*[:\-]?\s*({_DATE_TOKEN_RE})",
                        low,
                    )
                    dealer_note = " (dealer matched)" if has_dealer else ""
                    if m_val:
                        val_str = _collapse_ws(m_val.group(1))
                        val_dt = _parse_date_flexible(val_str)
                        kind = "tender-specific" if tspec else "general"
                        if val_dt is None:
                            auth_hits.append((p.name, False, f"unverified expiry date '{val_str}' in {kind} auth{dealer_note}"))
                        elif closing_dt is None:
                            auth_hits.append((p.name, False, f"unverified {kind} auth (valid till {val_str}; tender closing date missing){dealer_note}"))
                        elif val_dt < closing_dt:
                            auth_hits.append((p.name, False, f"EXPIRED {kind} auth (valid till {val_str} < closing){dealer_note}"))
                        else:
                            auth_hits.append((p.name, True, f"{kind} auth valid till {val_str}{dealer_note}"))
                    elif tspec:
                        auth_hits.append((p.name, True, f"tender-specific{dealer_note}"))
                    else:
                        auth_hits.append((p.name, False, f"general auth SILENT on validity/expiry date{dealer_note}"))

            role_bits: list[str] = []
            if makes:
                role_bits.append(f"Make=`{', '.join(makes[:2])}`")
            if dealer_name:
                role_bits.append(f"PO on Dealer=`{dealer_name}`")
            if is_non_mfg_udyam:
                role_bits.append(f"Udyam=`{dinfo.get('udyam_major_activity')}-only`")
            role_lbl = ", ".join(role_bits) or "Trader/Agent"

            valid_hits = [h for h in auth_hits if h[1]]
            invalid_hits = [h for h in auth_hits if not h[1]]
            if valid_hits:
                desc_hits = ", ".join(f"`{fn}` ({det})" for fn, _, det in valid_hits[:2])
                findings.append(f"✅ `{firm}` ({role_lbl}) — OEM authorization verified: {desc_hits}")
            elif invalid_hits:
                desc_hits = ", ".join(f"`{fn}` ({det})" for fn, _, det in invalid_hits[:2])
                findings.append(
                    f"⚠️ **INVALID OEM AUTHORIZATION (`Para 3.4 Part B`)**: `{firm}` ({role_lbl}) attached {desc_hits} — "
                    "offer liable to be ignored per Sec 4 S.No.2"
                )
                per_bidder_notes[bid_id].append(f"OEM auth invalid: {invalid_hits[0][2]} (Para 3.4 Part B)")
            else:
                findings.append(
                    f"⚠️ **MISSING OEM AUTHORIZATION (`Para 3.4 Part B`)**: `{firm}` ({role_lbl}) attached `0/{len(pdfs)}` "
                    "OEM authorization PDFs — offer liable to be ignored per Sec 4 S.No.2"
                )
                per_bidder_notes[bid_id].append(f"Missing OEM authorization ({role_lbl} — Para 3.4 Part B)")

    # 6. Profile-Dynamic NIT Attached Bid Document Extraction & Bidder Document Verification
    prof_res = _evaluate_profile_bid_doc_criteria(
        root=root,
        tender_prof=tender_prof,
        plain_nit=plain_nit,
        tech_md=tech_md,
        all_bidders=all_bidders,
        has_para0500=has_para0500_criterion,
        docs_map=docs_map,
    )
    findings.extend(prof_res["findings"])
    for _bid, _notes in prof_res["per_bidder_notes"].items():
        for _n in _notes:
            if _n not in per_bidder_notes[_bid]:
                per_bidder_notes[_bid].append(_n)

    sub_criteria_rows: list[dict[str, str]] = []
    ext_reqs = prof_res.get("extracted_requirements") or {}
    if ext_reqs.get("part1_found") or ext_reqs.get("part2_found") or has_para0500_criterion:
        sub_criteria_rows.append({
            "parent": "Para 0500 — Qualifying Requirement of Tenderers",
            "sub_criterion": "Clauses 0501–0504 & Ref 0501(e) / Part-II",
            "rule": "; ".join(filter(None, [
                f"Clauses: {', '.join(sorted((ext_reqs.get('clauses') or {}).keys()))}" if ext_reqs.get('clauses') else "",
                f"Spec: {ext_reqs.get('spec_no')}" if ext_reqs.get('spec_no') else "",
                "No major deviation" if ext_reqs.get('no_deviation_major') else "",
            ])) or "Para 0500 / Bid Doc criteria",
            "bidders": " | ".join(
                f"`{b}`: " + ("; ".join(per_bidder_notes.get(b) or ["OK"]))
                for b in sorted(all_bidders.keys())
            ) or "-",
        })

    return {
        "findings": findings,
        "per_bidder_notes": dict(per_bidder_notes),
        "items_checked": len(criteria_items),
        "has_para0500": has_para0500_criterion,
        "extracted_requirements": prof_res["extracted_requirements"],
        "sub_criteria_rows": sub_criteria_rows,
    }


def _load_nit_attached_docs_text(root: Path, plain_nit: str) -> dict[str, dict[str, str]]:
    """Locate NIT-attached PDFs/markdowns (e.g., Bid Document Part-I/II) from viewDocsDetails or NIT."""
    docs_src = ""
    vd = root / "ireps_03_viewDocsDetails.md"
    if vd.is_file():
        try:
            docs_src = vd.read_text(encoding="utf-8", errors="replace")
        except OSError:
            docs_src = ""
    if not docs_src:
        docs_src = plain_nit

    root_resolved = root.resolve()
    attached: dict[str, dict[str, str]] = {}
    for ln in docs_src.splitlines():
        m = re.match(r"^\|\s*\d+\s*\|\s*([^|]+?\.pdf)\s*\|\s*([^|]+?)\s*\|?$", ln.strip(), re.I)
        if not m:
            continue
        fname = m.group(1).strip()
        desc = _collapse_ws(m.group(2))
        pdf_path = (root / fname).resolve()
        if not pdf_path.is_relative_to(root_resolved):
            _logger.warning("Skipping out-of-root attached PDF reference: %s", fname)
            continue
        stem = Path(fname).stem
        md_path = (root / "_extracted" / f"{stem}.md").resolve()
        txt = ""
        if md_path.is_relative_to(root_resolved) and md_path.is_file():
            try:
                txt = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                txt = ""
        elif pdf_path.is_file():
            doc = None
            try:
                doc = pymupdf.open(str(pdf_path))
                txt = "\n".join(pg.get_text("text") for pg in doc)
            except (OSError, RuntimeError, ValueError) as exc:
                _logger.warning("Failed to extract PDF %s: %s", pdf_path, exc)
                txt = ""
            finally:
                if doc is not None:
                    doc.close()
        if txt:
            attached[fname] = {"desc": desc, "text": txt}
    return attached


def _extract_para0500_and_part2_specs(attached_docs: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Extract Para 0500 (Clauses 0501-0504), Clause 0501(e) Reference Clause, and Part-II specs."""
    part1_text = ""
    part2_text = ""
    for _fname, info in attached_docs.items():
        desc_l = info["desc"].lower()
        is_amend = bool(re.search(r"\b(?:amendment|corrigendum|addendum)\b", desc_l))
        txt = info["text"]
        if "part-i" in desc_l and "part-ii" not in desc_l:
            if not part1_text and not is_amend:
                part1_text = txt
        elif "part-ii" in desc_l or "part-2" in desc_l:
            if not part2_text and not is_amend:
                part2_text = txt
        elif not part1_text and not is_amend and re.search(r"BID\s+DOCUMENT\s*[–-]\s*PART\s*I\b", txt, re.I):
            part1_text = txt
        elif not part2_text and not is_amend and re.search(r"BID\s+DOCUMENT\s*[–-]\s*PART\s*II\b", txt, re.I):
            part2_text = txt

    reqs: dict[str, Any] = {
        "part1_found": bool(part1_text),
        "part2_found": bool(part2_text),
        "clauses": {},
        "ref_clause": {},
        "spec_no": "",
        "no_deviation_major": False,
    }
    if part1_text:
        flat1 = re.sub(r"<[^>]+>|\*\*|\s+", " ", part1_text)
        if re.search(r"\b0501\b", flat1):
            reqs["clauses"]["0501"] = "Regular manufacturer, 3-yr audited financials / bank report, plant & QC system, Special Conditions Ref Clause"
        if re.search(r"\b0502\b", flat1):
            m_yrs = re.search(r"Annexure-1[^.]{0,120}?last\s+(\d+)\s+years", flat1, re.I)
            yrs = m_yrs.group(1) if m_yrs else "5"
            reqs["clauses"]["0502"] = f"Annexure-1 performance statement ({yrs} yrs) + Annexure-2 equipment & QC statement"
        if re.search(r"\b0503\b", flat1):
            reqs["clauses"]["0503"] = "Works/office capacity assessment facility for Purchaser representative"
        if re.search(r"\b0504\b", flat1):
            reqs["clauses"]["0504"] = "Mandatory notarized non-judicial stamp paper Affidavit (Annexure-A) — summary rejection if missing"

    if part2_text:
        flat2 = re.sub(r"<[^>]+>|\*\*|\s+", " ", part2_text)
        m_spec = re.search(
            r"specification\s+no\.?\s*([A-Z][A-Z0-9/()._-]*(?:\s+[A-Z0-9/()._-]+){0,3}/\d{4})\b",
            flat2,
            re.I,
        )
        if m_spec:
            cand_spec = _collapse_ws(m_spec.group(1))
            if not re.search(r"\b(?:the|and|for|that|this|which|shall|have|been)\b", cand_spec, re.I):
                reqs["spec_no"] = cand_spec
        if re.search(r"NO\s+DEVIATION\s+SHALL\s+BE\s+PERMITTED\s+AGAINST\s+MAJOR\s+PARAMETER", flat2, re.I):
            reqs["no_deviation_major"] = True
        m_ref = re.search(r"Qualifying\s+Requirement\s+of\s+Tenderers\s*[–-]\s*Clause\s*0501\s*\(e\)(.*?)(?=SECTION-VI|ANNEXURE-A|$)", flat2, re.I)
        if m_ref:
            ref_body = m_ref.group(1)
            if re.search(r"ISO\s*9001", ref_body, re.I):
                reqs["ref_clause"]["iso_9001"] = True
            m_past = re.search(r"past\s+supplies\s+made\s+in\s+last\s+(\d+)\s+years", ref_body, re.I)
            if m_past:
                reqs["ref_clause"]["past_supply_years"] = m_past.group(1)
            if re.search(r"Performance\s+certificate", ref_body, re.I):
                reqs["ref_clause"]["perf_cert_1yr"] = True

    return reqs


def _parse_ddmmyyyy_date(raw: str) -> datetime | None:
    if not raw:
        return None
    m = re.search(_DATE_TOKEN_RE, raw)
    if not m:
        return None
    return _parse_date_flexible(m.group(0))


def _check_iso9001_and_perf_dates(corpus: str, tech_md: str) -> list[str]:
    """Check ISO 9001 validity against tender closing date and performance certificate recency."""
    notes: list[str] = []
    closing_dt = None
    m_close = re.search(rf"Closing\s*Date(?:/Time)?\s*\|\s*({_DATE_TOKEN_RE})", tech_md or "", re.I)
    if m_close:
        closing_dt = _parse_ddmmyyyy_date(m_close.group(1))
    if not closing_dt:
        return notes

    iso_dates: list[datetime] = []
    for m_iso in re.finditer(
        rf"iso\s*9001[\s\S]{{0,160}}?(?:valid\s*(?:till|up\s*to|until)|expiry|exp\.?\s*date)\s*[:\-]?\s*({_DATE_TOKEN_RE})",
        corpus,
        re.I,
    ):
        dt = _parse_ddmmyyyy_date(m_iso.group(1))
        if dt:
            iso_dates.append(dt)
    if iso_dates:
        latest_iso = max(iso_dates)
        if latest_iso < closing_dt:
            notes.append(f"ISO 9001 expired (`{latest_iso.strftime('%d/%m/%Y')}` < closing `{closing_dt.strftime('%d/%m/%Y')}`)")

    perf_dates: list[datetime] = []
    for m_perf in re.finditer(
        rf"(?:performance\s*certificate|ptc|completed\s*order)[\s\S]{{0,120}}?({_DATE_TOKEN_RE})",
        corpus,
        re.I,
    ):
        dt = _parse_ddmmyyyy_date(m_perf.group(1))
        if dt:
            perf_dates.append(dt)
    if perf_dates:
        post_closing = [d for d in perf_dates if d > closing_dt]
        for pd in sorted(set(post_closing)):
            notes.append(f"Performance certificate dated `{pd.strftime('%d/%m/%Y')}` is post-closing (> closing `{closing_dt.strftime('%d/%m/%Y')}`)")
        in_window = [d for d in perf_dates if d <= closing_dt]
        if in_window:
            most_recent = max(in_window)
            try:
                five_yrs_ago = closing_dt.replace(year=closing_dt.year - 5)
            except ValueError:
                five_yrs_ago = closing_dt.replace(year=closing_dt.year - 5, day=28)
            if most_recent < five_yrs_ago:
                notes.append(f"Performance certificate dated `{most_recent.strftime('%d/%m/%Y')}` (>5 yrs before closing)")

    return notes


def _bidder_doc_corpus(root: Path, bid_id: str) -> tuple[list[str], str]:
    """Collect filenames and cached/extracted text for a bidder's uploaded PDFs."""
    bdir = root / "bidder_docs" / bid_id
    if not bdir.is_dir():
        return [], ""
    pdfs = sorted(bdir.glob("*.pdf"))
    names = [p.name for p in pdfs]
    chunks: list[str] = [" ".join(names)]
    cache_dirs = _bidder_cache_dirs(root)
    cache_dir = cache_dirs[0]
    ext_dir = root / "_extracted"
    for p in pdfs:
        stem = p.stem
        pdf_mtime_ns = p.stat().st_mtime_ns if p.is_file() else None
        rapid_cands = tuple(sorted(cache_dir.glob(f"{bid_id}_{stem}.*.rapidocr.md"))) if cache_dir.is_dir() else ()
        scoped_cands = (
            *(cdir / f"{bid_id}_{stem}.md" for cdir in cache_dirs),
            cache_dir / f"{bid_id}_{stem}.rapidocr.md",
            *rapid_cands,
        )
        cands = (*scoped_cands, ext_dir / f"{stem}.md")
        loaded = False
        for cand in cands:
            if not cand.is_file():
                continue
            try:
                c_stat = cand.stat()
                if pdf_mtime_ns is not None:
                    is_legacy_ext = cand.parent == ext_dir
                    if is_legacy_ext:
                        if (pdf_mtime_ns - c_stat.st_mtime_ns) > 1_000_000_000:
                            continue
                    elif c_stat.st_mtime_ns < pdf_mtime_ns:
                        continue
                chunks.append(cand.read_text(encoding="utf-8", errors="replace")[:20000])
                loaded = True
                break
            except OSError:
                pass
        if not loaded:
            if p.stat().st_size <= 10_000_000:
                doc = None
                try:
                    doc = pymupdf.open(str(p))
                    txt = "\n".join(doc[i].get_text("text") for i in range(min(4, len(doc))))
                    if txt.strip():
                        chunks.append(txt[:20000])
                except (OSError, RuntimeError, ValueError, IndexError) as exc:
                    _logger.warning("Failed to read PDF %s: %s", p, exc)
                finally:
                    if doc is not None:
                        doc.close()
            else:
                _logger.warning("Skipping uncached large PDF %s (%d bytes)", p, p.stat().st_size)
    return names, "\n".join(chunks)


def _evaluate_profile_bid_doc_criteria(
    root: Path,
    tender_prof: str,
    plain_nit: str,
    tech_md: str,
    all_bidders: dict[str, str],
    has_para0500: bool,
    docs_map: dict[str, dict[str, str]] | None = None,
    uvam_status: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Profile-dynamic extraction of NIT Bid Documents and bidder attachment verification."""
    findings: list[str] = []
    per_bidder_notes: dict[str, list[str]] = defaultdict(list)
    attached_docs = _load_nit_attached_docs_text(root, plain_nit)
    extracted: dict[str, Any] = {"profile": tender_prof, "attached_count": len(attached_docs)}

    if tender_prof == "mp_turnkey" or has_para0500:
        reqs = _extract_para0500_and_part2_specs(attached_docs)
        extracted.update(reqs)
        if reqs["part1_found"] or reqs["part2_found"]:
            summary_bits: list[str] = []
            if reqs["clauses"]:
                summary_bits.append("Part-I `Para 0500` (`" + "`, `".join(sorted(reqs["clauses"].keys())) + "`)")
            if reqs["spec_no"]:
                summary_bits.append(f"Part-II Spec `{reqs['spec_no']}`")
            if reqs["no_deviation_major"]:
                summary_bits.append("`NO DEVIATION ON MAJOR PARAMETERS`")
            if reqs["ref_clause"].get("iso_9001"):
                summary_bits.append("`ISO 9001` mandatory")
            if reqs["ref_clause"].get("past_supply_years"):
                summary_bits.append(f"`{reqs['ref_clause']['past_supply_years']}-yr` past supply + `>=1 yr` satisfactory Perf. Cert.")
            if summary_bits:
                findings.append("**Extracted Bid Document Requirements (`Part-I & Part-II`)**: " + "; ".join(summary_bits))

        if reqs["part1_found"] or reqs["part2_found"] or has_para0500:
            for bid_id, firm in sorted(all_bidders.items()):
                names, corpus = _bidder_doc_corpus(root, bid_id)
                if not names:
                    msg = "0 PDFs uploaded for required `Para 0500 / Bid Doc` categories"
                    findings.append(f"⚠️ `{firm}` — {msg}")
                    per_bidder_notes[bid_id].append(msg)
                    continue
                missing_buckets: list[str] = []
                present_buckets: list[str] = []

                has_affidavit = bool(re.search(r"affidavit|annex[_\s-]*4[_-]?e|non[-\s]?judicial\s+stamp", corpus, re.I))
                has_financials = bool(re.search(r"balance\s*sheet|profit\s*(?:&|and)\s*loss|turnover|audited|bankers?\s*report|annex[_\s-]*(?:19|20|21)\b", corpus, re.I))
                has_perf = bool(re.search(r"supply\s*list|completed\s*order|performance|proof\s*of\s*suppl|ptc|proven\s*test|annex[_\s-]*5", corpus, re.I))
                has_iso_qc = bool(re.search(r"iso\s*9001|quality\s*assurance|\bqap\b|machinery\s*(?:&|and)?\s*plant|factory\s*license|annex[_\s-]*(?:11-c|12|14|23)", corpus, re.I))
                has_tech_comp = bool(re.search(r"clausewise|sec\s*(?:iv|v|vi)|comments\s*on\s*cls\s*0500|annex[_\s-]*(?:8|9|10|13)\b", corpus, re.I))

                if "0504" in reqs["clauses"] or reqs["part1_found"]:
                    (present_buckets if has_affidavit else missing_buckets).append("Notarized Affidavit (`Cl. 0504 / Annex-A`)")
                if "0501" in reqs["clauses"] or reqs["part1_found"]:
                    (present_buckets if has_financials else missing_buckets).append("3-Yr Audited Financials / Bank Report (`Cl. 0501(b)`)")
                if "0502" in reqs["clauses"] or has_para0500:
                    (present_buckets if has_perf else missing_buckets).append("Performance Statement / PO & PTC Proof (`Cl. 0502(a)`)")
                if reqs["ref_clause"].get("iso_9001") or "0502" in reqs["clauses"]:
                    (present_buckets if has_iso_qc else missing_buckets).append("Plant/QAP & Valid ISO 9001 (`Cl. 0501(e)/0502(c)`)")
                if reqs["part2_found"]:
                    (present_buckets if has_tech_comp else missing_buckets).append("Sec IV/V/VI Technical Clause-wise Compliance")

                date_warns = _check_iso9001_and_perf_dates(corpus, tech_md)
                for dw in date_warns:
                    findings.append(f"⚠️ `{firm}` — {dw}")
                    per_bidder_notes[bid_id].append(dw)

                rel_warns = _check_perf_item_relevance(corpus, plain_nit, tech_md)
                for rw in rel_warns:
                    findings.append(f"⚠️ `{firm}` — {rw}")
                    per_bidder_notes[bid_id].append(rw)

                if missing_buckets:
                    findings.append(
                        f"⚠️ `{firm}` (`{len(names)}` PDFs) — Missing `Para 0500 / Bid Doc` evidence: " + ", ".join(missing_buckets)
                    )
                    per_bidder_notes[bid_id].append(f"Missing Bid Doc/0500 items ({len(missing_buckets)}): " + ", ".join(re.sub(r"\s*\(`[^`]+`\)", "", m) for m in missing_buckets))
                elif present_buckets:
                    findings.append(
                        f"✅ `{firm}` (`{len(names)}` PDFs) — Verified all `{len(present_buckets)}` `Para 0500 / Bid Doc` evidence categories"
                    )

    elif tender_prof in ("stores_stock", "stores_non_stock"):
        for bid_id, firm in sorted(all_bidders.items()):
            dinfo = (docs_map or {}).get(bid_id, {})
            u_stat = str((uvam_status or {}).get(bid_id) or dinfo.get("uvam_status") or "").strip().lower()
            is_known_vendor = any(tok in u_stat for tok in ("approved", "developmental"))
            bdir = root / "bidder_docs" / bid_id
            has_pdfs = bdir.is_dir() and any(bdir.glob("*.pdf"))
            if attached_docs and not has_pdfs and not is_known_vendor:
                findings.append(f"⚠️ `{firm}` — No vendor approval / technical credential PDF attached for `{tender_prof}` tender")
                per_bidder_notes[bid_id].append("No vendor/STR credential PDF attached")

    elif tender_prof == "service_works":
        for bid_id, firm in sorted(all_bidders.items()):
            names, corpus = _bidder_doc_corpus(root, bid_id)
            if not names:
                msg = "0 PDFs uploaded for required Service/Works eligibility categories"
                findings.append(f"⚠️ `{firm}` — {msg}")
                per_bidder_notes[bid_id].append(msg)
                continue
            missing_srv: list[str] = []
            if not re.search(r"turnover|balance\s*sheet|ca\s*cert|audited", corpus, re.I):
                missing_srv.append("Financial Turnover/CA Cert")
            if not re.search(r"experience|completion|work\s*order|contract", corpus, re.I):
                missing_srv.append("Work Experience/Completion Cert")
            if re.search(r"\b(?:EPF|ESIC)\b", plain_nit, re.I) and not re.search(r"\b(?:EPF|ESIC|provident)\b", corpus, re.I):
                missing_srv.append("EPF/ESIC Registration")
            if missing_srv:
                findings.append(f"⚠️ `{firm}` — Missing Service/Works eligibility docs: " + ", ".join(missing_srv))
                per_bidder_notes[bid_id].append("Missing: " + ", ".join(missing_srv))

    return {"findings": findings, "per_bidder_notes": dict(per_bidder_notes), "extracted_requirements": extracted}

