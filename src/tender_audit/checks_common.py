"""Shared constants, cache, and low-level helpers for tender_audit checks."""

from __future__ import annotations

import difflib
import html as _html
import json
import logging
import re
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import pymupdf
import pytesseract
from PIL import Image

_logger = logging.getLogger(__name__)
_RUN_CACHE: dict[str, Any] = {}
_RAPIDOCR_ENGINE: Any = None


def clear_run_cache() -> None:
    """Clear per-run memoization cache."""
    _RUN_CACHE.clear()


_BIDDER_DOC_KEYWORDS = re.compile(
    r"(local|ca|makeinindia|mii|udyam|uddam|msme|uvam|approval|prototype|commercialterms|[-_]lc|self_decla|udin|cert|document|delcer|inspect|emd|receipt)",
    re.IGNORECASE,
)


_LC_DOC_SUBSTRS = ("local", "ca", "makeinindia", "mii", "-lc", "_lc", "self_decla", "udin", "cert", "document", "delcer")


_OFFICIAL_UDYAM_HOSTS = frozenset({"udyamregistration.gov.in", "www.udyamregistration.gov.in"})


_IREPS_SIG_RE = re.compile(
    r"(?:page\s+\d+\s+of\s+\d+|Digitally\s+signed\s+by\b.*?Signature\s+Not\s+Verified|Reason:\s*IREPS-CRIS|Location:\s*New\s*Delhi)",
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
    bt = _core_firm_tokens(bidder_name.split("-")[0])
    if not bt:
        return False
    if is_short_name:
        tt = _core_firm_tokens(target_text)
        if not tt:
            return False
        ratio = difflib.SequenceMatcher(None, " ".join(bt), " ".join(tt)).ratio()
        overlap = len(set(bt) & set(tt)) / len(set(bt))
        return ratio >= 0.78 or overlap >= 0.8
    txt_norm = re.sub(r"[^A-Z0-9]+", " ", target_text.upper())
    if "".join(bt) in txt_norm.replace(" ", ""):
        return True
    present = sum(1 for t in bt if re.search(rf"\b{re.escape(t)}\b", txt_norm))
    if present / len(bt) >= 0.8:
        return True
    best = 0.0
    for ln in target_text.splitlines():
        lt = _core_firm_tokens(ln)
        if lt:
            r = difflib.SequenceMatcher(None, " ".join(bt), " ".join(lt)).ratio()
            if r > best:
                best = r
    return best >= 0.78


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
            if int(num) <= 30 and not re.match(r"^(of|numbers|nos|months|days|%)\b", rest, re.I):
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
    for raw in nit_text.splitlines():
        s = raw.strip()
        if not s:
            lines.append("")
            continue
        if re.match(r"^(<!--\s*Page\s+\d+\s*-->|Page\s+\d+\s+of\s+\d+|Run Date/Time:|STORES/SOUTHERN RLY TENDER DOCUMENT|\*\*Tender No:\*\*|\*\*Closing Date/Time:\*\*)", s, re.I):
            continue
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
    return float(s.replace(",", "").strip())


def _format_multi_items(items: list[str], *, indent: str = "  ", limit: int | None = None) -> str:
    """Render multi-item findings as bullet lines when >1 item exists; keep single-item inline."""
    if not items:
        return ""
    shown = items[:limit] if limit is not None else items
    if len(shown) == 1:
        return shown[0]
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


def _extract_pdf_cached(pdf_path: Path, cache_dir: Path, bid_id: str) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{bid_id}_{pdf_path.stem}.md"
    if cached.is_file() and cached.stat().st_size > 200:
        c_txt = cached.read_text(encoding="utf-8", errors="replace")
        pages = re.split(r"<!--\s*Page\s+\d+\s*-->", c_txt)[1:] or [c_txt]
        needs_reocr = any(
            ("IREPS-CRIS" in p or "Signature Not" in p) and len(_IREPS_SIG_RE.sub("", p).strip()) < 50
            for p in pages
        )
        if not needs_reocr and len(_IREPS_SIG_RE.sub("", c_txt).strip()) >= 50:
            return c_txt

    doc = pymupdf.open(pdf_path)
    parts: list[str] = []
    try:
        for i, page in enumerate(doc):
            t = (page.get_text("text") or "").strip()
            t_clean = _IREPS_SIG_RE.sub("", t).strip()
            if len(t_clean) < 50:
                pix = page.get_pixmap(dpi=200)
                img = Image.frombytes("RGBA" if pix.alpha else "RGB", [pix.width, pix.height], pix.samples)
                t = (pytesseract.image_to_string(img) or "").strip()
            parts.append(f"<!-- Page {i + 1} -->\n{t}")
    finally:
        doc.close()
    text = "\n\n".join(parts) + "\n"
    cached.write_text(text, encoding="utf-8")
    return text


def _read(path: Path | None) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path and path.is_file() else ""


def _extract_udin(txt: str) -> str | None:
    """Extract an 18-char ICAI/ICMAI UDIN (tolerating OCR spaces/noise) or 16-20 char fallback."""
    for pat in (
        r"UDIN[: \t-]*([0-9]{2}[0-9A-Z]{6}(?:[ \t]*[0-9A-Z]){10})",
        r"UDIN[: \t-]*([0-9A-Z]{16,20})",
    ):
        for m in re.finditer(pat, txt, re.I):
            cleaned = re.sub(r"\s+", "", m.group(1)).upper()
            if 16 <= len(cleaned) <= 20:
                return cleaned
    for m_noisy in re.finditer(r"UDIN[: \t-]*([^\n]{16,30})", txt, re.I):
        cleaned = re.sub(r"[\s|]+", "", m_noisy.group(1)).upper()
        if 16 <= len(cleaned) <= 20 and cleaned[:2].isdigit() and re.fullmatch(r"[0-9A-Z]+", cleaned):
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
    cached = cache_dir / f"{bid_id}_{pdf_path.stem}.rapidocr.md"
    if cached.is_file() and cached.stat().st_size > 0:
        return cached.read_text(encoding="utf-8", errors="replace")

    try:
        import numpy as np  # type: ignore
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except ImportError:
        return ""

    try:
        if _RAPIDOCR_ENGINE is None:
            _RAPIDOCR_ENGINE = RapidOCR()
        doc = pymupdf.open(pdf_path)
        pages_out: list[str] = []
        try:
            for i in range(min(max_pages, len(doc))):
                pix = doc[i].get_pixmap(dpi=200)
                ch = 4 if pix.alpha else 3
                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, ch)
                res, _ = _RAPIDOCR_ENGINE(arr)
                lines = [item[1] for item in (res or []) if len(item) >= 2 and item[1]]
                pages_out.append(f"<!-- Page {i + 1} -->\n" + "\n".join(lines))
        finally:
            doc.close()
        text = "\n\n".join(pages_out).strip()
        if text:
            cached.write_text(text, encoding="utf-8")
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

