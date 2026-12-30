"""UVAM, QR/Udyam, Bidder Docs, TechTab, and Financial Tabulation checks."""


from __future__ import annotations

import html as _html
import http.client
import json
import logging
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pymupdf

from tender_audit.checks_common import (
    _BIDDER_DOC_KEYWORDS,
    _IREPS_SIG_RE,
    _LC_DOC_SUBSTRS,
    _OFFICIAL_UDYAM_HOSTS,
    _clean_nit_text,
    _core_firm_tokens,
    _evaluate_special_eligibility,
    _extract_pdf_cached,
    _extract_udin,
    _find_eoffice_correspondence_pdf,
    _firm_name_matches,
    _fmt_rate,
    _format_multi_items,
    _ireps_doc_url_map,
    _ocr_pdf_rapidocr,
    _parse_num,
    _read,
    detect_tender_profile,
)
from tender_audit.models import ParsedIreps

_logger = logging.getLogger(__name__)

_DED_LC_SUBSTRS = ("local", "makeinindia", "-lc", "_lc", "self_decla", "delcer", "cacert")
_EMD_OK_STATUSES = frozenset({"SUCCESS", "SUCCESSFUL", "COMPLETED", "PAID", "PAID (IREPS OFFER)"})
_PIN_RE = re.compile(r"\b([1-8]\d{5})\b")
_NOT_FOUND_TTL_SECS = 86400.0


def _fmt_lc_pct(val: float) -> str:
    """Format LC% as integer if whole, else 1 decimal place."""
    return f"{int(val)}%" if val == int(val) else f"{val:.1f}%"


def _safe_float(val: Any, default: float = 0.0) -> float:
    """Parse a float safely, stripping commas."""
    try:
        return float(str(val).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _safe_strptime(raw: str | None, fmt: str = "%d/%m/%Y") -> datetime | None:
    """Parse a date string safely, returning None on ValueError."""
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), fmt)
    except ValueError:
        return None


def _rank_sort_key(rank: str) -> tuple[int, int, str]:
    """Sort key for rank strings like L1, L2, L10, gracefully handling non-L\\d+ labels."""
    m = re.match(r"^[Ll](\d+)$", rank.strip())
    return (0, int(m.group(1)), rank) if m else (1, 0, rank)


def _short_firm_name(name: str) -> str:
    """Strip trailing IREPS '-CITY' suffix while preserving internal hyphens in firm names."""
    s = name.strip()
    if "-" not in s:
        return s
    head, _sep, _tail = s.rpartition("-")
    return head.strip() if head.strip() else s


def _is_non_compliance_row(line: str) -> bool:
    """Identify true IREPS non-compliance ('No' / 'Not Complied') rows, avoiding '| MSME | No |'."""
    s = line.strip()
    if not s.startswith("|"):
        return False
    return bool(
        re.match(r"^\|\s*(?:\d+\s*\|\s*)?[^|\n]+\[\d+\]\s*\|\s*(?:No|Not\s+Complied)\s*\|", s, re.I)
        or re.search(r"\|\s*Not\s+Complied\s*\|", s, re.I)
    )


_EMD_EXEMPTION_ROW_RE = re.compile(
    r"\b(?:emd|earnest\s+money|bid\s+secur\w*|msme|mse\s+unit|udyam|exempt(?:ed|ion)?|online\s+emd)\b",
    re.I,
)


def _collect_non_compliance_rows(tech_md: str) -> list[str]:
    """Collect true non-compliance ('No') rows while excluding EMD/BSD exemption declaration rows."""
    rows: list[str] = []
    in_emd_section = False
    for line in tech_md.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        low = s.lower()
        if re.search(r"\[\d+\]", s):
            if _is_non_compliance_row(s):
                # Skip EMD/BSD exemption rows (e.g., "No | we have submitted online EMD payment",
                # "No | exempted as being MSME unit", or rows under the EMD exemption question).
                if in_emd_section or _EMD_EXEMPTION_ROW_RE.search(s):
                    continue
                rows.append(re.sub(r"\s+", " ", line).strip()[:140])
            continue
        # Track clause/question header rows preceding bidder response tables
        if any(k in low for k in ("earnest money", "bid securing", "emd", "exemption from emd")):
            in_emd_section = True
        elif re.match(r"^\|\s*(?:\d+\s*\|\s*)?[a-z]", low) and "bidder's name" not in low:
            in_emd_section = False
    return rows


def _parse_udyam_class_history(txt: str) -> list[tuple[str, str, datetime | None]]:
    """Parse Udyam 'Classification Year | Enterprise Type | Classification Date' history rows."""
    rows: list[tuple[str, str, datetime | None]] = []
    if not txt:
        return rows
    for m in re.finditer(
        r"\b(20\d{2}-\d{2})\s+(Micro|Small|Medium)\s+(\d{2}/\d{2}/20\d{2})\b",
        txt,
        re.I,
    ):
        fy = m.group(1)
        ent = m.group(2).title()
        dt = _safe_strptime(m.group(3), "%d/%m/%Y")
        rows.append((fy, ent, dt))
    return rows


def _eval_udyam_medium_retention(
    history: list[tuple[str, str, datetime | None]],
    tod_dt: datetime | None,
) -> tuple[str, str]:
    """Evaluate S.O. 4926(E) 3-year upward-reclassification retention for a Medium enterprise."""
    if not history:
        return (
            "verify_online",
            "No classification history in PDF — check 3-yr upward retention per S.O. 4926(E)",
        )
    ms_rows = [(fy, ent, dt) for fy, ent, dt in history if ent in ("Micro", "Small") and dt is not None]
    if ms_rows:
        # Sort newest first
        ms_rows.sort(key=lambda r: r[2], reverse=True)
        last_fy, last_ent, last_dt = ms_rows[0]
        ref_dt = tod_dt or datetime.now()
        days_since = (ref_dt - last_dt).days
        if days_since <= 3 * 366:
            return (
                "eligible_3yr",
                f"{last_ent} on {last_dt.strftime('%d/%m/%Y')} ({last_fy}) — within 3-yr S.O. 4926(E) window",
            )
        return (
            "ineligible_medium",
            f"Last {last_ent} on {last_dt.strftime('%d/%m/%Y')} ({last_fy}) — >3 yrs before opening",
        )
    med_dts = sorted(dt for _, ent, dt in history if ent == "Medium" and dt is not None)
    if med_dts:
        return (
            "ineligible_medium",
            f"Medium continuously since {med_dts[0].strftime('%d/%m/%Y')} (no Micro/Small history)",
        )
    return ("verify_online", "Classification dates unparsed — verify 3-yr retention online")


def _parse_offer_emd_payment(offer_md: str) -> dict[str, str]:
    """Extract official EMD payment details from the IREPS 'Payments Made/ Exemptions Claimed' table."""
    result: dict[str, str] = {}
    if not offer_md:
        return result
    m_sec = re.search(r"Payments\s+Made\s*/\s*Exemptions\s+Claimed", offer_md, re.I)
    if not m_sec:
        return result
    snippet = offer_md[m_sec.start() : m_sec.start() + 900]
    m_row = re.search(
        r"\|\s*EMD\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)\s*\|\s*([^|\n]+?)\s*\|\s*([^|\n]+?)(?:\s*\||\Z)",
        snippet,
        re.I,
    )
    if not m_row:
        return result
    mode = re.sub(r"\s+", " ", m_row.group(3)).strip()
    if not mode or "exemption" in mode.lower():
        return result
    amt = _parse_num(m_row.group(2)) or _parse_num(m_row.group(1))
    if amt <= 0:
        return result
    ref_cell = re.sub(r"\s+", " ", m_row.group(4)).strip()
    parts = [p.strip() for p in ref_cell.split("/") if p.strip() and p.strip() != "-"]
    ireps_ref = parts[0] if parts else ""
    bank_id = parts[1] if len(parts) > 1 else ""
    pay_date = " / ".join(parts[2:]) if len(parts) > 2 else ""
    result = {
        "amt": f"{amt:.2f}",
        "mode": mode,
        "ref": ireps_ref,
        "bank_id": bank_id,
        "date": pay_date,
    }
    return result


def _uvam_header_positions(uvam_text: str) -> list[tuple[int, str]]:
    """Return sorted (offset, status) tuples for Approved/Developmental section headers."""
    headers = [
        (m.start(), "Approved") for m in re.finditer(r"Approved\s+Vendors", uvam_text, re.I)
    ] + [
        (m.start(), "Developmental") for m in re.finditer(r"Developmental\s+Vendors", uvam_text, re.I)
    ]
    headers.sort(key=lambda x: x[0])
    return headers


def _uvam_category_at(headers: list[tuple[int, str]], pos: int) -> str:
    """Determine Approved vs Developmental from the nearest preceding section header."""
    cat = "Approved"
    for h_pos, h_cat in headers:
        if h_pos <= pos:
            cat = h_cat
        else:
            break
    return cat


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON via a temp file in the same directory and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_official_udyam_url(url: str) -> tuple[bool, str]:
    """Validate that a URL uses https, an official Udyam host, port 443/default, and no userinfo."""
    try:
        p = urlparse(url)
    except ValueError:
        return False, "invalid"
    host = (p.hostname or "").lower()
    try:
        port = p.port
    except ValueError:
        return False, host or "invalid"
    if (
        p.scheme.lower() != "https"
        or host not in _OFFICIAL_UDYAM_HOSTS
        or port not in (None, 443)
        or p.username
        or p.password
    ):
        return False, host or p.scheme or "unknown"
    return True, host


class _BlockedRedirectError(ValueError):
    """Raised when an HTTP redirect leaves the official Udyam host allowlist."""

    def __init__(self, host: str) -> None:
        super().__init__(f"Blocked redirect to non-official host: {host}")
        self.host = host


class _UdyamRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop against the official Udyam URL policy."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        ok, bad_host = _validate_official_udyam_url(newurl)
        if not ok:
            raise _BlockedRedirectError(bad_host)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _extract_lc_doc_fields(pdf_name: str, txt: str) -> tuple[bool, float | None, str | None]:
    """Extract (is_dedicated_lc_doc, lc_pct, udin) from a local-content candidate PDF."""
    low_name = pdf_name.lower()
    is_ded_lc = any(k in low_name for k in _DED_LC_SUBSTRS)
    pct_num = _extract_lc_pct(txt, is_ded_lc=is_ded_lc)
    return is_ded_lc, pct_num, _extract_udin(txt)


def _parse_lc_cert_date(txt: str, *, line_anchored: bool = True) -> tuple[datetime | None, str]:
    """Parse a local-content certificate date string and datetime if present."""
    pat = r"(?m)^\s*Dated?[:\s-]+(\d{2}[./-]\d{2}[./-]\d{4})" if line_anchored else r"Dated?[:\s-]*(\d{2}[./-]\d{2}[./-]\d{4})"
    m_dt = re.search(pat, txt, re.I)
    if m_dt:
        raw_dt = m_dt.group(1)
        try:
            return datetime.strptime(re.sub(r"[.-]", "/", raw_dt), "%d/%m/%Y"), raw_dt
        except ValueError:
            return None, raw_dt
    if not line_anchored:
        return None, ""
    m_dt2 = re.search(
        r"(?m)^\s*Dated?[:\s-]+(?:this\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(?:day\s+of\s+)?(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?),?\s+(\d{4})",
        txt,
        re.I,
    )
    if m_dt2:
        raw_dt = f"{m_dt2.group(1)} {m_dt2.group(2)[:3]} {m_dt2.group(3)}"
        try:
            return datetime.strptime(raw_dt, "%d %b %Y"), raw_dt
        except ValueError:
            return None, raw_dt
    return None, ""


def _extract_lc_pct(txt: str, is_ded_lc: bool = False) -> float | None:
    """Extract Local Content % (0..100) from OCR/PDF text, tolerating spaceless RapidOCR output."""
    txt_lc = re.sub(
        r"(?<=[\doOlI])(?:[ \t]*(?:[oO]\s*/\s*[oO09%]|0\s*/\s*[oO%])|[ \t]+0\s*/\s*[oO09%])(?!\s*[/\da-zA-Z]|\.\d)",
        "%",
        txt,
    )
    txt_lc = re.sub(r"\b[lI1][oO0]{2}\s*%", "100%", txt_lc)
    txt_lc = re.sub(
        r"minimum\s+local\s+content\s*(?:is\s*)?\(?\s*50\s*%\s*(?:and|or)?\s*(?:above)?\s*\)?",
        "",
        txt_lc,
        flags=re.I,
    )
    txt_lc = re.sub(r"local\s+content\s+is\s+minimum\s+50\s*%", "", txt_lc, flags=re.I)
    txt_lc = re.sub(r"95\s*%\s*(?:payment|against|balance)", "", txt_lc, flags=re.I)
    m_pct = (
        re.search(r"in\s*percent\s*is\s*\(?(\d{1,3}(?:\.\d+)?)", txt_lc, re.I)
        or re.search(r"local\s*content[^\d\n]{0,50}(\d{1,3}(?:\.\d+)?)\s*%", txt_lc, re.I)
        or re.search(r"(\d{1,3}(?:\.\d+)?)\s*%\s*local\s+content", txt_lc, re.I)
        or re.search(r"\bis\s+(\d{1,3}(?:\.\d+)?)\s*%", txt_lc, re.I)
        or (re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", txt_lc) if is_ded_lc else None)
    )
    if m_pct:
        pct_num = float(m_pct.group(1))
        if 0.0 <= pct_num <= 100.0:
            return pct_num
    return None


def _attached_dev_msgs(root: Path | None, tech_md: str, category: str) -> list[str]:
    """Format attached-PDF deviations for a given category with firm name and clickable link."""
    if not root:
        return []
    all_devs = _scan_attached_commercial_deviations(root)
    if not all_devs:
        return []
    bid_to_firm = {
        m.group(2): re.sub(r"\s+", " ", m.group(1)).strip()
        for m in re.finditer(r"\|\s*([^|\n]+?)\s*\[(\d+)\]\s*\|", tech_md or "")
    }
    bid_complied: dict[str, str] = {}
    for m_c in re.finditer(
        r"^\|\s*(?:\d+\s*\|\s*)?[^|\n]+\[(\d+)\]\s*\|\s*(Yes|No|Complied|Not\s*Complied)\b",
        tech_md or "",
        re.I | re.M,
    ):
        bid_complied.setdefault(m_c.group(1), m_c.group(2).strip())
    msgs: list[str] = []
    for bid_id, hits in sorted(all_devs.items()):
        cat_hits = [h for h in hits if h[0] == category]
        if not cat_hits:
            continue
        fname = bid_to_firm.get(bid_id, f"Bidder [{bid_id}]")
        hit_parts: list[str] = []
        for _, p_name, doc_url, pg, snip in cat_hits:
            doc_ref = f"[{p_name} p.{pg}]({doc_url})" if doc_url else f"`{p_name}` p.{pg}"
            hit_parts.append(f"{doc_ref} states: `{snip}`")
        comp_val = bid_complied.get(bid_id, "")
        comp_lbl = f"IREPS `Complied={comp_val}`, but " if comp_val else ""
        cnt_lbl = f" ({len(cat_hits)} hit(s))" if len(cat_hits) > 1 else ""
        msgs.append(f"`{fname}` ({comp_lbl}{'; '.join(hit_parts)}{cnt_lbl})")
    return msgs


def _best_uvam_md(root: Path) -> tuple[Path | None, str]:
    """Return (md_path, text) for the best UVAM Vendor Directory markdown (preferring live CDP capture & matching Sub-Item ID)."""
    # Detect target Sub-Item ID (e.g. '3100584002') from NIT/TechTab if specified
    target_sub_id = ""
    sub_cands = (
        sorted((root / "_extracted").glob("viewNitPdf*.md")) if (root / "_extracted").is_dir() else []
    ) + [root / "ireps_tech_tabulation.md"]
    for sc in sub_cands:
        if not sc.is_file():
            continue
        stxt = sc.read_text(encoding="utf-8", errors="replace")
        m_sub = re.search(r"(?:Sub\s*Item\s*Id|RDSO\s*sub\s*Item\s*ID)\s*[:-]+\s*(\d{9,12})", stxt, re.I)
        if m_sub:
            target_sub_id = m_sub.group(1)
            break

    def _slice_sub_item(txt: str) -> str:
        if not target_sub_id:
            return txt
        m_start = re.search(rf"Sub\s*Item\s*ID\s*:\s*{re.escape(target_sub_id)}\b", txt, re.I)
        if not m_start:
            return txt
        rest = txt[m_start.start():]
        m_next = re.search(r"\nSub\s*Item\s*ID\s*:\s*\d+", rest[20:], re.I)
        return rest[: 20 + m_next.start()] if m_next else rest

    live_cands = sorted(root.glob("uvam_directory_*.md")) + (
        sorted((root / "_extracted").glob("uvam_directory_*.md")) if (root / "_extracted").is_dir() else []
    )
    first_live: tuple[Path, str] | None = None
    for cand in live_cands:
        txt = cand.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\(ID-\s*\d+\)", txt):
            if target_sub_id and re.search(rf"\b{re.escape(target_sub_id)}\b", txt):
                return cand, _slice_sub_item(txt)
            if first_live is None:
                first_live = (cand, _slice_sub_item(txt))
    if first_live is not None:
        return first_live

    best_path: Path | None = None
    uvam_text = ""
    best_score = (-1, -1, -1, -1)
    for cand in sorted((root / "_extracted_bidder").glob("*UVAM*.md")) if (root / "_extracted_bidder").is_dir() else []:
        txt = cand.read_text(encoding="utf-8", errors="replace")
        if "Approved Vendors" in txt or "Developmental Vendors" in txt:
            has_sub = 1 if (target_sub_id and re.search(rf"\b{re.escape(target_sub_id)}\b", txt)) else 0
            cnt = len(re.findall(r"\(ID-\s*\d+\)", txt))
            is_native = 1 if txt.count("\n") > 50 else 0
            score = (has_sub, cnt, is_native, 1 if "latest" in cand.name.lower() else 0)
            if score > best_score:
                best_score = score
                best_path = cand
                uvam_text = _slice_sub_item(txt)
    return best_path, uvam_text


def _check_bidder_docs(root: Path, fin_text: str, nit_text: str) -> list[str]:
    bidder_dir = root / "bidder_docs"
    if not bidder_dir.is_dir():
        return ["- `bidder_docs/` not present."]

    # Map BidId -> (Name, Ranks, UVAM Status) directly from Financial Tabulation & UVAM (not TCM)
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    bid_meta: dict[str, tuple[str, str]] = {}
    eval_ids: list[str] = []
    for m in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\]", fin_text):
        name, rk, bid_id = m.group(1).strip(), m.group(2), m.group(3)
        if bid_id not in bid_meta:
            bid_meta[bid_id] = (name, f"{rk}-{uvam_status.get(bid_id, '?')}")
            if (bidder_dir / bid_id).is_dir():
                eval_ids.append(bid_id)

    m_close = re.search(r"Closing\s*Date/Time\s*\|?\s*(\d{2}/\d{2}/\d{4})", fin_text, re.I) or re.search(
        r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", nit_text, re.I
    )
    closing_dt = _safe_strptime(m_close.group(1)) if m_close else None
    cache_dir = root / "_extracted_bidder"
    out: list[str] = []
    for bid_id in eval_ids:
        bdir = bidder_dir / bid_id
        if not bdir.is_dir():
            continue
        lc_pct, udin, ent_type, gender, lc_date_note = "?", "?", "?", "?", ""
        for pdf in sorted(bdir.glob("*.pdf")):
            if not _BIDDER_DOC_KEYWORDS.search(pdf.name) or pdf.stat().st_size > 10_000_000:
                continue
            txt = _extract_pdf_cached(
                pdf,
                cache_dir,
                bid_id,
                alt_cache_dirs=(root / "_extracted" / "bidder_docs_cache",),
            )
            if any(k in pdf.name.lower() for k in _LC_DOC_SUBSTRS):
                is_ded_lc, pct_num, found_udin = _extract_lc_doc_fields(pdf.name, txt)
                if pct_num is not None and (lc_pct == "?" or is_ded_lc):
                    lc_pct = _fmt_lc_pct(pct_num)
                if found_udin and udin == "?":
                    udin = found_udin
                cert_dt, raw_dt = _parse_lc_cert_date(txt, line_anchored=False)
                if cert_dt is not None and closing_dt and cert_dt > closing_dt:
                    lc_date_note = f" ⚠️ Post-opening cert `{raw_dt}`"
            if "udyam" in pdf.name.lower() or "msme" in pdf.name.lower():
                txt_no_hdr = re.sub(
                    r"(?:Ministry\s+of\s+)?(?:MICRO|WOCRO)[,\s]+SMALL\s+(?:and|&|4)\s+MEDIUM\s+ENTERPRISES",
                    " ",
                    txt,
                    flags=re.I,
                )
                m_ent = (
                    re.search(r"Type\s+of\s+Enterprise\s*\|?\s*(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                    or re.search(r"\b(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                )
                if m_ent:
                    ent_type = m_ent.group(1).title()
                m_gen = re.search(r"Gender\s*\|\s*(Male|Female)", txt, re.I) or re.search(r"Gender\s+(Male|Female)", txt, re.I)
                if m_gen:
                    gender = m_gen.group(1).title()
                m_udyam = re.search(r"(UDYAM-[A-Z]{2}-\d{2}-\d{7})", txt, re.I)
                if m_udyam:
                    ent_type = f"{ent_type} ({m_udyam.group(1).upper()})"
                if re.search(r"Major\s*Activity\s*\|\s*Trading|\bTrading\b", txt, re.I) and not re.search(r"Manufacturing", txt, re.I):
                    ent_type += " [Trading-only!]"
        bname, bstatus = bid_meta.get(bid_id, ("Unknown", "?"))
        out.append(
            f"- **{bname}** (`BidId {bid_id}`, `{bstatus}`): Local Content `{lc_pct}` (UDIN `{udin}`){lc_date_note}, "
            f"Udyam `{ent_type}` / Gender `{gender}`"
        )
    return out


def _check_financial_tabulation(
    root: Path,
    fin_text: str,
    tech_md: str = "",
    nit_text: str = "",
    parsed_ireps: ParsedIreps | None = None,
    docs_map: dict[str, dict[str, str]] | None = None,
    elig_res: dict[str, Any] | None = None,
) -> list[str]:
    out: list[str] = []
    row_re = re.compile(
        r"\|\s*([^|/]+?)\s*/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*"
        r"Basic Rate-\s*Rs\.?([\d,.]+),\s*Uncond\. Discount-\s*([\d.]+)%,\s*"
        r"Packing Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)\s*"
        r"Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)",
        re.S,
    )
    bidder_summary: dict[str, dict] = defaultdict(
        lambda: {
            "name": "",
            "ranks": set(),
            "turs": set(),
            "freights": set(),
            "basics": set(),
            "gsts": set(),
        }
    )

    if parsed_ireps is not None and parsed_ireps.financial_quotes:
        for q in parsed_ireps.financial_quotes:
            if not q.bid_id:
                continue
            val = q.group_value if (q.is_group and q.group_value is not None) else q.tur
            if val is None:
                continue
            b = bidder_summary[q.bid_id]
            if q.bidder_name:
                b["name"] = q.bidder_name
            if q.rank:
                b["ranks"].add(q.rank)
            b["turs"].add(val)
            if q.freight is not None:
                b["freights"].add(q.freight)
            if q.basic_rate is not None:
                b["basics"].add(q.basic_rate)
            if q.gst_pct is not None:
                b["gsts"].add(q.gst_pct)

    if not bidder_summary:
        for m in row_re.finditer(fin_text):
            name, rank, bid_id = m.group(1).strip(), m.group(2), m.group(3)
            basic = _safe_float(m.group(5), -1.0)
            freight = _safe_float(m.group(9), -1.0)
            gst = _safe_float(m.group(10), -1.0)
            tur = _safe_float(m.group(11), -1.0)
            if tur < 0.0:
                continue
            b = bidder_summary[bid_id]
            b["name"] = name
            b["ranks"].add(rank)
            b["turs"].add(tur)
            if freight >= 0.0:
                b["freights"].add(freight)
            if basic >= 0.0:
                b["basics"].add(basic)
            if gst >= 0.0:
                b["gsts"].add(gst)

    if not bidder_summary:
        grp_re = re.compile(
            r"\|\s*([^|\n]+?)\s*\|\s*Bid\s*ID/\s*Date/Time-\s*\[(\d+)\][^|\n]*\|\s*Rank\s*\n"
            r"\s*\|\s*All\s*Inclusive\s*Value\s*\(Group\)\s*\(\s*Rs\.?\s*\)\s*([\d,.]+)\s*\|\s*\((L\d+)\)",
            re.I,
        )
        for m in grp_re.finditer(fin_text):
            name, bid_id = m.group(1).strip(), m.group(2)
            grp_val = _safe_float(m.group(3), -1.0)
            if grp_val < 0.0:
                continue
            rank = m.group(4)
            b = bidder_summary[bid_id]
            b["name"] = name
            b["ranks"].add(rank)
            b["turs"].add(grp_val)

    # Map approval status & Vendor IDs from UVAM, MSE status & TechTab details, and bidder_docs details
    uvam_details = _resolve_uvam_details_by_bid_id(root, fin_text, nit_text)
    uvam_status = {bid_id: d["status"] for bid_id, d in uvam_details.items() if d.get("status") not in ("", "?")}
    insp_info_map = _extract_inspection_info_by_bid_id(root, tech_md)
    tech_summary = _parse_tech_tab_summary(tech_md)
    mse_map = _parse_mse_ownership_map(tech_md)
    if docs_map is None:
        docs_map = _extract_bidder_docs_map(root, fin_text, nit_text)
    attached_for_devs = _scan_attached_commercial_deviations(root)
    tc_raw_for_wd = _read(root / "01_TC_Minutes_Page.md")
    withdrawn_ranks: set[str] = set()
    cond_rate_ranks: set[str] = set()
    if tc_raw_for_wd:
        _wd_re = re.compile(
            r"\b(?:withdrawn\s+(?:its?|their)\s+offer|withdrew\s+(?:its?|their)\s+offer|backed\s+out)\b",
            re.I,
        )
        _cr_re = re.compile(
            r"(?:commercial\s+terms\s*/?\s*rates?|quoted\s+rates?|rates?)\s+(?:shall|will)\s+be\s+revised"
            r"|rate\s+deviation\s+is\s+not\s+mentioned\s+in\s+the\s+deviation\s+tab"
            r"|if\s+SD\s+is\s+not\s+waived",
            re.I,
        )
        _disc_hdrs = list(
            re.finditer(
                r"DISCUSSION\s+OF\s+OFFER\s+FROM\s+M/s\.?\s*[^\n(/]+?\s*(?:/\s*)?\(\s*(L\d+)\s*\)",
                tc_raw_for_wd,
                re.I,
            )
        )
        for _hi, _hm in enumerate(_disc_hdrs):
            _end = _disc_hdrs[_hi + 1].start() if _hi + 1 < len(_disc_hdrs) else len(tc_raw_for_wd)
            _sec = tc_raw_for_wd[_hm.end() : _end]
            # Stop before summary tables so later firm rows (e.g. L1 in summary table) never bleed into the last L# block
            _m_tbl_stop = re.search(
                r"\n\s*(?:SL\.?\s*NO\.?\s+FIRM\s+NAME|6\.0\s+|7\.0\s+Recommendations?|SUMMARY\s+OF\s+OFFERS|INTER[- ]?SE\s+POSITION)",
                _sec,
                re.I,
            )
            if _m_tbl_stop:
                _sec = _sec[: _m_tbl_stop.start()]
            # Also stop before any "L1 ... withdrawn its offer" summary row outside the individual discussion
            _m_other_tbl = re.search(r"\n\s*1\s+[^\n]{0,80}\bL1\b[^\n]{0,80}(?:withdrawn|withdrew)", _sec, re.I)
            if _m_other_tbl and _hm.group(1).upper() != "L1":
                _sec = _sec[: _m_other_tbl.start()]
            if _wd_re.search(_sec):
                withdrawn_ranks.add(_hm.group(1).upper())
            if _cr_re.search(_sec):
                cond_rate_ranks.add(_hm.group(1).upper())
        for _wm in re.finditer(
            r"(?:NOT\s+TO\s+CONSIDER|PASS\s+OVER)\s+THIS\s+(L\d+)\s+OFFER",
            tc_raw_for_wd,
            re.I,
        ):
            withdrawn_ranks.add(_wm.group(1).upper())
    tender_prof = detect_tender_profile(root, nit_text=nit_text, fin_text=fin_text, tech_md=tech_md).get("profile", "stores_non_stock")

    def _is_eligible_mse(bid_id: str) -> bool:
        if not mse_map.get(bid_id, "").startswith("MSE"):
            return False
        di = docs_map.get(bid_id, {})
        if di.get("qr_ent_type") == "Medium":
            return False
        if not di.get("qr_ent_type") and di.get("pdf_ent_type") == "Medium":
            return False
        u_txt = di.get("udyam", "")
        if "[Trading-only!]" in u_txt or "[Trading-only!]" in di.get("qr_badge", ""):
            return False
        if di.get("udyam_major_activity") == "Trading" and not di.get("udyam_has_mfg"):
            return False
        if tender_prof != "service_works" and (
            "[Services-only!]" in u_txt
            or (di.get("udyam_major_activity") == "Services" and not di.get("udyam_has_mfg"))
        ):
            return False
        return True

    approved_sorted = sorted(
        [(bid_id, info["name"], min(info["turs"])) for bid_id, info in bidder_summary.items() if uvam_status.get(bid_id) == "Approved"],
        key=lambda x: x[2],
    )
    dev_sorted = sorted(
        [(bid_id, info["name"], min(info["turs"])) for bid_id, info in bidder_summary.items() if uvam_status.get(bid_id) == "Developmental"],
        key=lambda x: x[2],
    )
    is_split = bool(
        re.search(
            r"Pre-decided Quantity Splitting|Split\s+Clause\s*:|split\s*/\s*distribute\s+the\s+procurable\s+quantity",
            (nit_text or "") + "\n" + (tech_md or ""),
            re.I,
        )
    )
    bench_pool = approved_sorted or dev_sorted
    bench_is_dev_only = (not approved_sorted) and bool(dev_sorted)
    if bench_pool:
        l_app_tur = bench_pool[0][2]
        top_n = bench_pool[:3] if is_split else bench_pool[:1]
        top_qual_bids = {bid for bid, _, _ in top_n}
        dev_qual_bids = (
            {
                bid_id
                for bid_id, info in bidder_summary.items()
                if uvam_status.get(bid_id) == "Developmental" and min(info["turs"]) <= l_app_tur
            }
            if approved_sorted
            else set()
        )
        lowest_app_is_mse = _is_eligible_mse(bench_pool[0][0])
        top_app_mse_cnt = sum(1 for bid, _, _ in top_n if _is_eligible_mse(bid))
        dev_mse_cnt = sum(1 for bid in dev_qual_bids if _is_eligible_mse(bid))
        mse_satisfied = lowest_app_is_mse or (is_split and top_app_mse_cnt >= 2) or (top_app_mse_cnt >= 1 and dev_mse_cnt >= 1)
    else:
        sorted_all = sorted(bidder_summary.items(), key=lambda kv: min(kv[1]["turs"]))
        l_app_tur = min(sorted_all[0][1]["turs"]) if sorted_all else 0.0
        top_qual_bids = {bid for bid, _ in sorted_all[:3]}
        dev_qual_bids = set()
        mse_satisfied = any(_is_eligible_mse(b) for b in top_qual_bids)

    mse_ceiling = round(l_app_tur * 1.15, 2) if l_app_tur else 0.0

    if bidder_summary:
        emd_decl_bids: set[str] = set()
        if tech_md and "bid security exemption declaration" in tech_md.lower():
            _after_emd = re.split(r"Bid Security Exemption Declaration", tech_md, maxsplit=1, flags=re.I)[-1]
            _blk_emd = re.split(
                r"\n\s*\|\s*(?:Statutory Variation|Option Clause|Standard Governing|Special Eligibility|"
                r"Payment Mode|Payment Terms|Deviations|Checklist|Performance Statement|"
                r"PO to be placed|GST Jurisdictional|Industry and Ownership|Bidder's Name\s*/\s*ID|"
                r"Make Brand|Vendor|---End Of Report)\b",
                _after_emd,
                maxsplit=1,
                flags=re.I,
            )[0]
            for _el in _blk_emd.splitlines():
                _me = re.match(r"^\|\s*[^|\n]+?\s*\[(\d+)\]\s*\|?\s*$", _el.strip())
                if _me:
                    emd_decl_bids.add(_me.group(1))
        m_nit_emd = re.search(
            r"Earnest\s*Money\s*\(INR\)\s*\|\s*(?:Rs\.?|INR|₹)?\s*([\d,.]+)",
            _clean_nit_text(nit_text).replace("**", "") if nit_text else "",
            re.I,
        )
        nit_emd_val = _parse_num(m_nit_emd.group(1)) if m_nit_emd else 0.0
        if elig_res is None:
            elig_res = _evaluate_special_eligibility(root, nit_text, tech_md, fin_text, docs_map)
        elig_notes_by_bid = elig_res.get("per_bidder_notes", {})

        exec_qty_by_rank = _extract_exec_qty_cells_by_rank(tc_raw_for_wd, nit_text, fin_text, root=root)
        uvam_hdr_url = _uvam_pdf_url(root)
        uvam_hdr = f"[UVAM Status]({uvam_hdr_url})" if uvam_hdr_url else "UVAM Status"
        out.extend([
            "",
            f"| Rank | {uvam_hdr} | Firm Name | BidId | MSE / Ownership | EMD Exemption | In 15% Band? | Executed Qty | Doc LC% | UDIN | Udyam (PDF) | Basic (Rs.) | Freight (Rs.) | GST | TUR (Rs.) | Remarks (Review) |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
        ])
        for bid_id, info in sorted(bidder_summary.items(), key=lambda kv: min(kv[1]["turs"])):
            ranks_sorted = sorted(info["ranks"], key=_rank_sort_key)
            st = uvam_status.get(bid_id, "?")
            uinfo = uvam_details.get(bid_id, {})
            ireps_vid = uinfo.get("ireps_vid", "")
            uvam_vid = uinfo.get("uvam_vid", "")
            since_date = uinfo.get("since_date", "")
            changed_after = uinfo.get("changed_after_opening", "")
            uvam_fac_pins = [p for p in uinfo.get("fac_pins", "").split(",") if p]
            uvam_fac_addr = uinfo.get("fac_addr", "")
            insp_entry = insp_info_map.get(bid_id, {"pins": [], "addr": ""})
            insp_pins = insp_entry.get("pins", [])
            insp_addr = insp_entry.get("addr", "")
            brand = tech_summary["brand_map"].get(bid_id, "")
            firm_sub: list[str] = []
            if ireps_vid:
                firm_sub.append(f"IREPS ID: {ireps_vid}")
            if brand:
                firm_sub.append(f"Make: {brand}")
            firm_cell = f"{info['name']}<br>{' · '.join(firm_sub)}" if firm_sub else info["name"]
            uvam_lines: list[str] = [st]
            if ireps_vid and uvam_vid and ireps_vid == uvam_vid:
                uvam_lines.append(f"UVAM ID: {uvam_vid} ✅")
            elif ireps_vid and uvam_vid:
                uvam_lines.append(f"⚠️ UVAM {uvam_vid} ≠ {ireps_vid}")
            elif ireps_vid:
                uvam_lines.append("⚠️ Not in UVAM")
            if since_date:
                if changed_after == "Yes":
                    uvam_lines.append(f"⚠️ Changed {since_date} (post-opening)")
                else:
                    uvam_lines.append(f"Since {since_date} ✅")
            if uvam_fac_addr:
                uvam_lines.append(f"UVAM Factory: {uvam_fac_addr}")
            elif uvam_fac_pins:
                uvam_lines.append(f"UVAM Factory PIN: {','.join(uvam_fac_pins)}")
            insp_mismatch = False
            insp_same_site = False
            if insp_pins and uvam_fac_pins:
                if any(p in uvam_fac_pins for p in insp_pins):
                    uvam_lines.append(f"Bid Insp ✅: {insp_addr or insp_pins[0]}")
                else:
                    insp_mismatch = True
                    insp_same_site = bool(uvam_fac_addr and insp_addr and _addr_tokens_match(uvam_fac_addr, insp_addr))
                    if insp_same_site:
                        uvam_lines.append(
                            f"⚠️ Bid Insp (PIN {insp_pins[0]} ≠ UVAM {','.join(uvam_fac_pins)}; same locality): {insp_addr}"
                        )
                    else:
                        uvam_lines.append(f"⚠️ Bid Insp: {insp_addr or insp_pins[0]}")
            elif insp_addr:
                uvam_lines.append(f"Bid Insp: {insp_addr}")
            if insp_mismatch:
                _u_doc_txt = ""
                for _cdir in (root / "_extracted_bidder", root / "_extracted" / "bidder_docs_cache"):
                    if _cdir.is_dir():
                        _umds = [p for p in sorted(_cdir.glob(f"{bid_id}_*.md")) if "udyam" in p.name.lower()]
                        if _umds:
                            _u_doc_txt = _read(_umds[0])
                            break
                _tri = _extract_doc_factory_pins(root, bid_id, _u_doc_txt)
                _tri_parts = []
                if _tri["rdso"]:
                    _tri_parts.append(f"RDSO={','.join(_tri['rdso'])}")
                if _tri["udyam"]:
                    _tri_parts.append(f"Udyam={','.join(_tri['udyam'])}")
                if _tri_parts:
                    uvam_lines.append(f"Works PINs: {', '.join(_tri_parts)}")
            if uinfo.get("multi_unit") == "Yes":
                uvam_lines.append("⚠️ Multi-unit UVAM vendor — lock PO to approved unit")
            allied_sister = uinfo.get("allied_sister", "")
            if allied_sister:
                if allied_sister.lower() in ("nil", "none", "n/a", "na", "-"):
                    uvam_lines.append("Allied/Sister: Nil")
                else:
                    uvam_lines.append(f"Allied/Sister: {allied_sister}")
            uvam_cell = "<br>".join(uvam_lines)
            mse_lbl = mse_map.get(bid_id, "?")
            dinfo = docs_map.get(bid_id, {"lc_pct": "?", "udin": "?", "udyam": "?"})
            min_t = min(info["turs"])
            if mse_ceiling:
                diff_pct = (min_t - l_app_tur) / l_app_tur * 100.0
                if uvam_status and st not in ("Approved", "Developmental"):
                    band_lbl = f"Ineligible ({diff_pct:+.1f}%) [Not in UVAM]"
                elif abs(min_t - l_app_tur) < 0.01:
                    band_lbl = "Benchmark (0.0%)"
                elif min_t < l_app_tur:
                    band_lbl = f"Below ({diff_pct:+.1f}%)"
                elif min_t <= mse_ceiling:
                    _di_band = docs_map.get(bid_id, {})
                    _u_band = _di_band.get("udyam", "")
                    _is_trd_band = (
                        "[Trading-only!]" in _u_band
                        or "[Trading-only!]" in _di_band.get("qr_badge", "")
                        or (_di_band.get("udyam_major_activity") == "Trading" and not _di_band.get("udyam_has_mfg"))
                    )
                    _is_srv_band = tender_prof != "service_works" and (
                        "[Services-only!]" in _u_band
                        or (_di_band.get("udyam_major_activity") == "Services" and not _di_band.get("udyam_has_mfg"))
                    )
                    _is_med_band = _di_band.get("qr_ent_type") == "Medium" or (
                        not _di_band.get("qr_ent_type") and _di_band.get("pdf_ent_type") == "Medium"
                    )
                    if _is_eligible_mse(bid_id):
                        band_lbl = f"Yes ({diff_pct:+.1f}%)"
                    elif mse_lbl.startswith("MSE") and _is_med_band:
                        band_lbl = f"No (Medium Udyam, {diff_pct:+.1f}%)"
                    elif mse_lbl.startswith("MSE") and (_is_trd_band or _is_srv_band):
                        band_lbl = f"No ({'Trading' if _is_trd_band else 'Services'} Udyam, {diff_pct:+.1f}%)"
                    else:
                        band_lbl = f"No (Non-MSE, {diff_pct:+.1f}%)"
                else:
                    band_lbl = f"No ({diff_pct:+.1f}%)"
            else:
                band_lbl = "-"
            if bid_id in top_qual_bids:
                band_lbl += " [Top-3]"
            elif bid_id in dev_qual_bids:
                band_lbl += " [Dev-Qual]"
            elif (not mse_satisfied) and mse_ceiling and l_app_tur < min_t <= mse_ceiling and _is_eligible_mse(bid_id):
                band_lbl += " [MSE-Pref]"
            turs = ", ".join(_fmt_rate(t) for t in sorted(info["turs"]))
            frs = ", ".join(_fmt_rate(f) for f in sorted(info["freights"]))
            udin_val = dinfo["udin"]
            udin_url = dinfo.get("udin_url", "")
            lc_name_badge = dinfo.get("lc_name_badge", "")
            if udin_url:
                udin_cell = f"[`{udin_val}`]({udin_url})" if udin_val != "?" else f"? ([Doc]({udin_url}))"
            else:
                udin_cell = f"`{udin_val}`"
            if lc_name_badge:
                udin_cell = f"{udin_cell} {lc_name_badge}"
            udyam_val = dinfo["udyam"]
            udyam_url = dinfo.get("udyam_url", "")
            qr_badge = dinfo.get("qr_badge", "")
            if udyam_url:
                udyam_cell = f"[Cert: {udyam_val}]({udyam_url})"
            else:
                udyam_cell = udyam_val
            if qr_badge:
                udyam_cell = f"{udyam_cell}<br>{qr_badge}"

            review_notes: list[str] = []
            if ireps_vid and uvam_vid and ireps_vid != uvam_vid:
                review_notes.append(f"IREPS ID {ireps_vid} ≠ UVAM ID {uvam_vid}")
            elif ireps_vid and not uvam_vid:
                review_notes.append(f"IREPS ID {ireps_vid} not in UVAM")
            if changed_after == "Yes":
                review_notes.append(f"UVAM status changed {since_date} (after opening)")
            if insp_mismatch:
                if insp_same_site:
                    review_notes.append(
                        f"Insp PIN {insp_pins[0]} ≠ UVAM ({','.join(uvam_fac_pins)}) — same locality (verify UVAM office-PIN typo)"
                    )
                else:
                    review_notes.append(f"Insp PIN {insp_pins[0]} ≠ UVAM Factory ({','.join(uvam_fac_pins)})")
            if uinfo.get("multi_unit") == "Yes":
                review_notes.append("Multi-unit UVAM vendor: lock PO/TPI to approved unit")
            ireps_lc_map: dict[str, float] = {}
            if tech_md:
                lc_mode = False
                for tline in tech_md.splitlines():
                    ts = tline.strip()
                    if re.match(r"^\|\s*\d+\s*\|", ts):
                        lc_mode = "enter the percentage of local content" in ts.lower()
                        continue
                    if lc_mode and ts.startswith("|"):
                        m_lr = re.match(r"^\|\s*[^|]+\[(\d+)\]\s*\|\s*[^|]+?\|\s*([^|]+?)\s*\|", ts)
                        if m_lr:
                            m_ln = re.search(r"\b(\d{1,3}(?:\.\d+)?)\b", m_lr.group(2))
                            if m_ln:
                                ln_val = float(m_ln.group(1))
                                if 0.0 <= ln_val <= 100.0:
                                    ireps_lc_map[m_lr.group(1)] = ln_val

            m_lc_num = re.match(r"(\d+(?:\.\d+)?)", str(dinfo.get("lc_pct", "")))
            pdf_lc_num: float | None = float(m_lc_num.group(1)) if m_lc_num else None
            ireps_lc = ireps_lc_map.get(bid_id)
            lc_cell = dinfo["lc_pct"]
            if dinfo.get("lc_pct", "?") == "?" and not udin_url:
                review_notes.append("No LC/MII doc")
            elif ireps_lc is not None and pdf_lc_num is not None and abs(ireps_lc - pdf_lc_num) > 0.05:
                resolved_by_rapidocr = False
                lc_src_pdf_str = dinfo.get("lc_src_pdf", "")
                if lc_src_pdf_str and Path(lc_src_pdf_str).is_file():
                    r_txt = _ocr_pdf_rapidocr(
                        Path(lc_src_pdf_str),
                        root / "_extracted" / "bidder_docs_cache",
                        bid_id,
                    )
                    r_pct = _extract_lc_pct(r_txt, is_ded_lc=True) if r_txt else None
                    if r_pct is not None and abs(r_pct - ireps_lc) <= 0.05:
                        date_suffix = str(dinfo.get("lc_pct", ""))[len(m_lc_num.group(0)) :].lstrip("%") if m_lc_num else ""
                        pdf_lc_num = ireps_lc
                        lc_cell = f"{_fmt_lc_pct(ireps_lc)}{date_suffix}"
                        resolved_by_rapidocr = True
                if not resolved_by_rapidocr:
                    lc_cell = f"{_fmt_lc_pct(ireps_lc)} (IREPS) / {dinfo['lc_pct']} (PDF OCR ⚠️)"
                    _lc_link = (
                        f"bidder_docs/{bid_id}/{Path(lc_src_pdf_str).name}"
                        if (lc_src_pdf_str and Path(lc_src_pdf_str).is_file())
                        else udin_url
                    )
                    _scan_txt = f"[verify scan]({_lc_link})" if _lc_link else "verify scan"
                    review_notes.append(
                        f"LC % mismatch: IREPS={_fmt_lc_pct(ireps_lc)} vs PDF OCR={_fmt_lc_pct(pdf_lc_num)} ({_scan_txt})"
                    )
            eff_lc = pdf_lc_num if pdf_lc_num is not None else ireps_lc
            if eff_lc is not None and eff_lc < 50.0:
                lc_cls = "Non-Local (<20%)" if eff_lc < 20.0 else "Class-II (<50%)"
                review_notes.append(f"LC {_fmt_lc_pct(eff_lc)} ({lc_cls})")
            if "Post-opening" in str(dinfo.get("lc_pct", "")):
                review_notes.append("Post-opening LC cert")
            elif "Pre-publishing" in str(dinfo.get("lc_pct", "")):
                review_notes.append("Pre-publishing LC cert (check tender-specific validity)")
            if udin_val == "?" and udin_url:
                _lc_pdf_str2 = str(dinfo.get("lc_src_pdf", ""))
                _udin_link = (
                    f"bidder_docs/{bid_id}/{Path(_lc_pdf_str2).name}"
                    if (_lc_pdf_str2 and Path(_lc_pdf_str2).is_file())
                    else udin_url
                )
                review_notes.append(f"No CA UDIN ([check doc]({_udin_link}))")
            if lc_name_badge == "⚠️ Name?":
                review_notes.append("LC doc name missing/mismatch")
            qr_st = dinfo.get("qr_status", "")
            qr_ent = dinfo.get("qr_ent_type", "")
            pdf_ent = dinfo.get("pdf_ent_type", "")
            if mse_lbl.startswith("MSE") and not udyam_url:
                review_notes.append("MSE claimed; Udyam PDF missing")
            if qr_st == "non_official":
                review_notes.append("Non-official Udyam QR")
            elif qr_st == "mismatch":
                review_notes.append("Udyam QR no. mismatch")
            elif qr_st == "not_found":
                review_notes.append("Udyam QR not found")
            elif qr_st == "offline":
                review_notes.append("Verify Udyam QR online")
            elif qr_st == "cv2_missing":
                review_notes.append("Udyam QR unchecked (cv2 missing)")
            elif qr_st == "no_qr" and udyam_url:
                review_notes.append("Udyam PDF has no QR")
            is_trading_udyam = "[Trading-only!]" in udyam_val or "[Trading-only!]" in qr_badge or (
                dinfo.get("udyam_major_activity") == "Trading" and not dinfo.get("udyam_has_mfg")
            )
            is_services_only_udyam = (
                "[Services-only!]" in udyam_val
                or (dinfo.get("udyam_major_activity") == "Services" and not dinfo.get("udyam_has_mfg"))
            )
            mse_udyam_ineligible_reason = (
                "Udyam Trading-only (ineligible for MSE benefits)"
                if is_trading_udyam
                else (
                    "Udyam Services-only (no Manufacturing NIC — ineligible for MSE benefits in Goods/M&P tender)"
                    if (is_services_only_udyam and tender_prof != "service_works")
                    else ""
                )
            )
            if "Name Mismatch" in qr_badge or "PDF Name?" in qr_badge:
                review_notes.append("Udyam name mismatch")
            if mse_udyam_ineligible_reason:
                review_notes.append(mse_udyam_ineligible_reason)
            for enote in elig_notes_by_bid.get(bid_id, []):
                if enote not in review_notes:
                    review_notes.append(enote)
            if pdf_ent in ("Micro", "Small", "Medium") and qr_ent in ("Micro", "Small", "Medium") and pdf_ent != qr_ent:
                review_notes.append(f"Udyam {pdf_ent}->{qr_ent} on QR")
            elif pdf_ent == "?" and udyam_url:
                review_notes.append(f"Udyam PDF type unreadable (QR={qr_ent or '?'})")
            if mse_lbl.startswith("MSE") and qr_ent == "Medium":
                review_notes.append("IREPS=MSE but QR=Medium")
            elif mse_lbl.startswith("Non-MSE") and qr_ent in ("Micro", "Small"):
                review_notes.append(f"IREPS=Non-MSE but QR={qr_ent}")
            if "Women" in mse_lbl:
                _qr_gen = "Male" if "/ Male" in qr_badge else ("Female" if "/ Female" in qr_badge else "")
                _pdf_gen = "Male" if "/ Male" in udyam_val else ("Female" if "/ Female" in udyam_val else "")
                if _qr_gen == "Male":
                    review_notes.append("IREPS claims Women-owned, but Udyam QR Gender=Male")
                elif not _qr_gen and _pdf_gen == "Male":
                    review_notes.append("IREPS claims Women-owned, but Udyam PDF Gender=Male")
            if withdrawn_ranks and any(rk in withdrawn_ranks for rk in info["ranks"]):
                review_notes.append(
                    "Offer withdrawn (verify EMD forfeiture / 6-mo BSD debarment — [TCM](01_TC_Minutes_Page.html))"
                )
            if cond_rate_ranks and any(rk in cond_rate_ranks for rk in info["ranks"]):
                review_notes.append(
                    "Conditional/off-portal rate deviation (verify Part B Para 13.0(f) — [TCM](01_TC_Minutes_Page.html))"
                )
            po_on = tech_summary["po_placed"].get(bid_id, "")
            if po_on and ("dealer" in po_on.lower() or "agent" in po_on.lower()):
                review_notes.append(f"PO on Authorized Dealer ({po_on.split('/')[0].strip()})")
            if tech_summary["gst_officer"] and bid_id not in tech_summary["gst_officer"]:
                review_notes.append("GST Officer missing")
            pm = tech_summary["pay_mode"].get(bid_id, "")
            if pm and "RTGS" not in pm.upper() and "NEFT" not in pm.upper():
                review_notes.append(f"Pay mode: {pm}")
            for dev_item in tech_summary["firm_devs"].get(bid_id, []):
                if "inspection" not in dev_item.lower():
                    review_notes.append(dev_item)
            if bid_id in attached_for_devs:
                for cat, p_name, doc_url, pg, _ in attached_for_devs[bid_id]:
                    loc_ref = doc_url or f"bidder_docs/{bid_id}/{p_name}#page={pg}"
                    lbl = (
                        "FOR: EX-WORKS"
                        if cat == "for"
                        else "Conditional/off-portal rate dev (Part B Para 13.0(f))"
                        if cat == "conditional_rate"
                        else f"{cat.upper()} dev"
                    )
                    note = f"{lbl} in [{p_name} p.{pg}]({loc_ref})"
                    if note not in review_notes:
                        review_notes.append(note)

            emd_url = dinfo.get("emd_url", "")
            emd_pdf_name = dinfo.get("emd_pdf_name", "")
            emd_amt_str = dinfo.get("emd_amt", "")
            emd_amt_val = _safe_float(emd_amt_str) if emd_amt_str else 0.0
            emd_ref = dinfo.get("emd_ref", "")
            emd_status = dinfo.get("emd_status", "")
            emd_offer_mode = dinfo.get("emd_offer_mode", "")
            emd_online_decl = bool(dinfo.get("emd_online_declared"))
            emd_is_verified_paid = bool(
                (emd_url and (not emd_status or emd_status in _EMD_OK_STATUSES))
                or (emd_amt_val > 0 and emd_offer_mode and "exemption" not in emd_offer_mode.lower())
            )
            _is_med_udyam = qr_ent == "Medium" or (not qr_ent and pdf_ent == "Medium")

            if emd_is_verified_paid and nit_emd_val > 0:
                amt_lbl = f"Rs. {emd_amt_val:,.0f}" if emd_amt_val > 0 else "Receipt"
                ref_lbl = f" · Ref `{emd_ref}`" if emd_ref else ""
                src_lbl = f" ({emd_offer_mode})" if (emd_offer_mode and not emd_pdf_name) else ""
                link_url = emd_url or f"bidder_offers/{bid_id}_offer.md"
                emd_cell = f"✅ [Paid{src_lbl}: {amt_lbl}]({link_url}){ref_lbl}"
                if emd_amt_val > 0 and abs(emd_amt_val - nit_emd_val) >= 1.0:
                    review_notes.append(f"EMD paid Rs. {emd_amt_val:,.0f} ≠ NIT Rs. {nit_emd_val:,.0f}")
            elif bid_id in emd_decl_bids:
                basis_parts: list[str] = []
                if mse_lbl.startswith("MSE") and udyam_url and not _is_med_udyam and not mse_udyam_ineligible_reason:
                    ent_tag = qr_ent if qr_ent in ("Micro", "Small") else (pdf_ent if pdf_ent in ("Micro", "Small") else "")
                    basis_parts.append(f"MSE ({ent_tag})" if ent_tag else "MSE")
                if st in ("Approved", "Developmental"):
                    basis_parts.append(f"UVAM {st}")
                if basis_parts:
                    emd_cell = f"✅ Exempt ({' + '.join(basis_parts)})"
                elif mse_lbl.startswith("MSE") and mse_udyam_ineligible_reason:
                    bad_tag = "Trading Udyam" if is_trading_udyam else "Services Udyam"
                    emd_cell = f"⚠️ Decl. (Ineligible: {bad_tag})"
                    review_notes.append(f"EMD exemption invalid: {bad_tag} (not Manufacturing)")
                elif mse_lbl.startswith("MSE") and _is_med_udyam:
                    med_sts = dinfo.get("udyam_medium_status", "")
                    med_det = dinfo.get("udyam_medium_detail", "")
                    if med_sts == "eligible_3yr":
                        emd_cell = "✅ Exempt (MSE — 3-yr upward retention)"
                        if med_det:
                            review_notes.append(f"Udyam Medium retained: {med_det}")
                    elif med_sts == "verify_online":
                        emd_cell = "⚠️ Decl. (Medium — Verify 3-yr History)"
                        review_notes.append(med_det or "QR/PDF shows Medium; verify 3-yr upward retention per S.O. 4926(E)")
                    else:
                        emd_cell = "⚠️ Decl. (Ineligible: Medium Enterprise)"
                        review_notes.append(
                            f"EMD exemption invalid: {med_det}"
                            if med_det
                            else "EMD exemption invalid: Udyam is Medium Enterprise (MSE exemption is Micro/Small only)"
                        )
                elif mse_lbl.startswith("MSE") and not udyam_url:
                    emd_cell = "⚠️ Decl. (Udyam PDF Missing)"
                    review_notes.append("EMD exemption unverified: Udyam PDF missing")
                else:
                    emd_cell = "⚠️ Decl. (Basis Unverified)"
                    review_notes.append("EMD exemption basis unverified (Non-MSE / Not Approved)")
            elif nit_emd_val <= 0:
                emd_cell = "N/A (NIT EMD=0)"
            elif emd_url:
                amt_lbl = f"Rs. {emd_amt_val:,.0f}" if emd_amt_val > 0 else "Receipt"
                ref_lbl = f" · Ref `{emd_ref}`" if emd_ref else ""
                emd_cell = f"⚠️ [Paid: {amt_lbl} ({emd_status})]({emd_url}){ref_lbl}"
                review_notes.append(f"EMD receipt status={emd_status}")
            elif emd_online_decl:
                emd_cell = "⚠️ Paid (Receipt PDF Missing)"
                review_notes.append("Online EMD declared; receipt PDF missing")
            else:
                emd_cell = "⚠️ Paid / No Decl. (Receipt Missing)"
                review_notes.append("No EMD exemption decl. & EMD receipt PDF missing")

            remarks_cell = (
                ("⚠️ " + _format_multi_items(review_notes, indent="").replace("\n", "<br>"))
                if len(review_notes) > 1
                else (("⚠️ " + review_notes[0]) if review_notes else "✅ OK")
            )

            basics_set = info["basics"]
            if not basics_set:
                basic_cell = "Group Total"
            elif len(basics_set) == 1:
                basic_cell = _fmt_rate(next(iter(basics_set)))
            else:
                basic_cell = ", ".join(_fmt_rate(v) for v in sorted(basics_set)) if len(basics_set) <= 2 else f"{len(basics_set)} rates"
            frs_cell = frs if frs else "—"
            gsts_set = info["gsts"]
            if not gsts_set:
                gst_cell = "—"
            elif len(gsts_set) == 1:
                gst_cell = f"{next(iter(gsts_set)):.0f}%"
            else:
                gst_cell = ", ".join(f"{g:.0f}%" for g in sorted(gsts_set))
            exec_qty_cell = next((exec_qty_by_rank[rk.upper()] for rk in ranks_sorted if rk.upper() in exec_qty_by_rank), "—")
            out.append(
                f"| {'/'.join(ranks_sorted)} | {uvam_cell} | {firm_cell} | `{bid_id}` | {mse_lbl} | {emd_cell} | {band_lbl} | {exec_qty_cell} | "
                f"{lc_cell} | {udin_cell} | {udyam_cell} | "
                f"{basic_cell} | {frs_cell} | {gst_cell} | {turs} | {remarks_cell} |"
            )
        out.append("")

        # Financial Tabulation Line-Item Arithmetic Check
        math_rows = 0
        math_errs: list[str] = []
        for m_row in re.finditer(
            r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*Basic\s*Rate-\s*Rs\.?([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d.]+)%,\s*Packing\s*Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)\s*Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)",
            fin_text,
            re.I,
        ):
            math_rows += 1
            rk, bid_id = m_row.group(1), m_row.group(2)
            qty = _parse_num(m_row.group(3))
            basic = _parse_num(m_row.group(4))
            disc = _safe_float(m_row.group(5))
            pkg = _parse_num(m_row.group(6))
            fwd = _parse_num(m_row.group(7))
            fr = _parse_num(m_row.group(8))
            gst = _safe_float(m_row.group(9))
            tur = _parse_num(m_row.group(10))
            all_incl_v = _parse_num(m_row.group(11))
            calc_tur = (basic * (1.0 - disc / 100.0) + pkg + fwd + fr) * (1.0 + gst / 100.0)
            if abs(calc_tur - tur) > max(0.02, 0.0005 * tur):
                math_errs.append(f"{rk} (`{bid_id}`): calc TUR `{_fmt_rate(calc_tur)}` != `{_fmt_rate(tur)}`")
            if all_incl_v > 0 and abs(tur * qty - all_incl_v) > max(1.0, 0.0005 * all_incl_v):
                math_errs.append(f"{rk} (`{bid_id}`): TUR*Qty `{tur*qty:,.2f}` != All-Incl `{all_incl_v:,.2f}`")
        if math_rows:
            if math_errs:
                out.append(f"- **Financial Tabulation Math Check**: **⚠️ {len(math_errs)} MISMATCH(ES)** — {'; '.join(math_errs[:4])}")
            else:
                out.append(f"- **Financial Tabulation Math Check**: **PASS — All `{math_rows}/{math_rows}` bidder rows verified (TUR & All-Incl Value)**")

    # MSE 15% Price Preference Band summary (evaluated for the tender as a whole)
    if bench_pool:
        _, l_app_name, l_app_tur = bench_pool[0]
        l_app_short = _short_firm_name(l_app_name)
        top_n = bench_pool[:3] if is_split else bench_pool[:1]
        dev_note = " (0 Approved bidders quoted; benchmarked on Lowest Eligible Developmental)" if bench_is_dev_only else ""
        whole_mse = [
            f"{_short_firm_name(nm)} [{mse_map.get(bid, 'MSE')}]"
            for bid, nm, _ in top_n
            if _is_eligible_mse(bid)
        ] + [
            f"{_short_firm_name(bidder_summary[bid]['name'])} [Dev, {mse_map.get(bid, 'MSE')}]"
            for bid in sorted(dev_qual_bids, key=lambda b: min(bidder_summary[b]["turs"]))
            if _is_eligible_mse(bid)
        ]
        if mse_satisfied and is_split and not lowest_app_is_mse:
            in_band = [
                f"{_short_firm_name(info['name'])} (`Rs.{_fmt_rate(min(info['turs']))}`)"
                for bid_id, info in bidder_summary.items()
                if uvam_status.get(bid_id) in ("Approved", "Developmental")
                and min(info["turs"]) <= mse_ceiling
                and min(info["turs"]) > l_app_tur
                and _is_eligible_mse(bid_id)
            ]
            out.append(
                f"- **MSE 15% Preference Band**: **Conditionally Satisfied via Split Counter-Offers**{dev_note} "
                f"(Top-3: {', '.join(whole_mse)}; fallback MSEs within +15% of `Rs.{_fmt_rate(l_app_tur)}` up to `Rs.{_fmt_rate(mse_ceiling)}`: "
                + (", ".join(in_band[:6]) if in_band else "None")
                + ")"
            )
        elif mse_satisfied:
            out.append(
                f"- **MSE 15% Preference Band (Tender as a Whole)**: **Not Required** — Qualifying UVAM pool already satisfies 25% MSE{dev_note} "
                f"({', '.join(whole_mse)}; benchmark `{l_app_short}` `Rs.{_fmt_rate(l_app_tur)}`)"
            )
        else:
            in_band = [
                f"{_short_firm_name(info['name'])} (`Rs.{min(info['turs']):,.0f}`)"
                for bid_id, info in bidder_summary.items()
                if uvam_status.get(bid_id) in ("Approved", "Developmental")
                and min(info["turs"]) <= mse_ceiling
                and min(info["turs"]) > l_app_tur
                and _is_eligible_mse(bid_id)
            ]
            out.append(
                f"- **MSE 15% Preference Band (Triggered — Whole-tender MSE target not met)**{dev_note} "
                f"(vs. `{l_app_short}` `Rs.{_fmt_rate(l_app_tur)}`, ceiling `Rs.{_fmt_rate(mse_ceiling)}`): "
                + (", ".join(in_band[:6]) if in_band else "No eligible MSE within +15%")
            )

    # UVAM Vendor ID, Post-Opening Status & Factory Address Summary (Section 1 observation)
    if bidder_summary and uvam_details:
        uvam_md_path, _ = _best_uvam_md(root)
        uvam_src_lbl = uvam_md_path.name if uvam_md_path else "UVAM Directory"
        uvam_flags: list[str] = []
        uvam_checked_cnt = 0
        insp_checked_cnt = 0
        for bid_id, info in bidder_summary.items():
            short_nm = _short_firm_name(info["name"])
            uinfo = uvam_details.get(bid_id, {})
            ireps_vid = uinfo.get("ireps_vid", "")
            uvam_vid = uinfo.get("uvam_vid", "")
            if ireps_vid or uvam_vid:
                uvam_checked_cnt += 1
            if ireps_vid and not uvam_vid:
                uvam_flags.append(f"{short_nm} (`{bid_id}`): IREPS ID `{ireps_vid}` not in UVAM")
            elif ireps_vid and uvam_vid and ireps_vid != uvam_vid:
                uvam_flags.append(f"{short_nm} (`{bid_id}`): IREPS ID `{ireps_vid}` ≠ UVAM `{uvam_vid}`")
            if uinfo.get("changed_after_opening") == "Yes":
                uvam_flags.append(
                    f"{short_nm} (`{bid_id}`): UVAM status changed on `{uinfo.get('since_date')}` (post-opening)"
                )
            uvam_fac_pins = [p for p in uinfo.get("fac_pins", "").split(",") if p]
            insp_pins = insp_info_map.get(bid_id, {}).get("pins", [])
            if insp_pins and uvam_fac_pins:
                insp_checked_cnt += 1
                if not any(p in uvam_fac_pins for p in insp_pins):
                    uvam_flags.append(
                        f"{short_nm} (`{bid_id}`): Insp PIN `{insp_pins[0]}` ≠ UVAM Factory `{','.join(uvam_fac_pins)}`"
                    )
        if not uvam_flags:
            out.append(
                f"- **UVAM Vendor ID & Factory Verification (`{uvam_src_lbl}`)**: **PASS** — "
                f"`{uvam_checked_cnt}/{len(bidder_summary)}` bidder(s) matched Vendor ID in UVAM (no UVAM status change after tender opening), "
                f"and `{insp_checked_cnt}/{len(bidder_summary)}` bidder(s) had declared inspection PINs verified against UVAM factory PINs (0 deviations)."
            )
        else:
            out.append(
                f"- **UVAM Vendor ID & Factory Verification (`{uvam_src_lbl}`)**: **⚠️ {len(uvam_flags)} Deviation(s)** "
                f"(checked UVAM ID: `{uvam_checked_cnt}/{len(bidder_summary)}`, Insp PIN: `{insp_checked_cnt}/{len(bidder_summary)}`)"
                + _format_multi_items(uvam_flags, indent="  ")
            )

    # Techno-Commercial Tabulation summary (folded into Section 1)
    if tech_md:
        no_cnt = len(tech_summary["no_rows"])
        gst_cnt = len(tech_summary["gst_officer"])
        total_t = len(tech_summary["all_firms"]) or len(bidder_summary)
        dealers = [
            f"{tech_summary['all_firms'].get(b, b)} (`{b}` -> {p})"
            for b, p in tech_summary["po_placed"].items()
            if "dealer" in p.lower() or "agent" in p.lower()
        ]
        tc_parts = [
            f"Non-Compliance 'No' rows=`{no_cnt}`" + (" ⚠️" if no_cnt else ""),
            f"GST Officer=`{gst_cnt}/{total_t}`" + (" ✅" if gst_cnt >= total_t and gst_cnt else " ⚠️"),
            f"PO via Dealer=`{len(dealers)}`" + (
                " ⚠️" + _format_multi_items(dealers, indent="    ") if dealers else " ✅"
            ),
        ]
        out.append(f"- **Techno-Commercial Tabulation Summary**: {' | '.join(tc_parts)}")

    return out


def _check_rdso_vendor_and_factory(root: Path, nit_text: str, tech_md: str) -> list[str]:
    """Verify bidder IREPS Vendor IDs and quoted factory/inspection addresses against UVAM directory."""
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    is_approved_proc = bool(
        re.search(r"Procure\s*From\s*Approved\s*Sources\s*\|\s*Yes", plain_nit, re.I)
        or re.search(r"Procure\s*From\s*Approved\s*Sources\s*\|\s*Yes", tech_md, re.I)
    )
    if not is_approved_proc:
        return ["- Procurement not restricted to RDSO approved sources; check skipped."]

    tech_html_path = root / "ireps_tech_tabulation.html"
    tech_md_path = root / "ireps_tech_tabulation.md"
    if not tech_html_path.is_file():
        return ["- `ireps_tech_tabulation.html` not found; cannot extract bidder Vendor IDs."]

    tech_html = tech_html_path.read_text(encoding="utf-8", errors="replace")
    bidder_vids = sorted(
        set(re.findall(r"viewVendordetails\(['\"](\d+)['\"],\s*['\"]([^'\"]+)['\"]\)", tech_html)),
        key=lambda x: x[1],
    )
    if not bidder_vids:
        return ["- No `viewVendordetails(vendor_id, name)` entries found in `ireps_tech_tabulation.html`."]

    uvam_path, uvam_text = _best_uvam_md(root)
    if not uvam_text or uvam_path is None:
        return ["- Extracted UVAM Vendor Directory not found; cannot cross-check Vendor IDs."]
    uvam_source = uvam_path.name

    # Parse UVAM blocks starting at each (ID- <vid>) without crossing into the next (ID- ...)
    uvam_blocks: dict[str, dict[str, str]] = {}
    uvam_headers = _uvam_header_positions(uvam_text)
    matches = list(re.finditer(r"\(ID-\s*(\d+)\)", uvam_text))
    for idx, m in enumerate(matches):
        vid = m.group(1).strip()
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(uvam_text)
        tail = uvam_text[m.end() : min(next_start, m.end() + 900)]
        m_dt = re.search(r"Current\s+status\s+since\s*-\s*(?:before\s+)?(\d{2}/\d{2}/\d{4})", tail, re.I)
        m_regd = re.search(r"Regd\s*Add\.[^\n]+", tail, re.I)
        fac_seg = tail[m_regd.end() : m_dt.start()] if (m_regd and m_dt) else (tail[m_regd.end() :] if m_regd else tail)
        m_stop = re.search(r"(?:Current\s+status\s+since|Capacity\s*\(PA\)|Remarks\s*:|Last\s+Quality\s+Audit|View\s+BoM|M/s\s+)", fac_seg, re.I)
        if m_stop:
            fac_seg = fac_seg[: m_stop.start()]
        fac_addr = re.sub(r"\s+", " ", fac_seg).strip(" \t\r\n,|")
        block = re.sub(r"\s+", " ", tail).strip()
        cat = _uvam_category_at(uvam_headers, m.start())
        pins = _PIN_RE.findall(fac_seg) or _PIN_RE.findall(block)
        m_rem = re.search(r"General\s*Remarks:\s*([^\n]+)", tail, re.I)
        rem = m_rem.group(1).strip() if m_rem else "none"
        uvam_blocks[vid] = {
            "category": cat,
            "block": block,
            "fac_addr": fac_addr,
            "pins": ",".join(dict.fromkeys(pins)),
            "remarks": rem,
        }

    # Collect quoted inspection/factory addresses from TechTab + bidder_docs, plus BidId map
    tech_md = _read(tech_md_path)
    insp_info_map = _extract_inspection_info_by_bid_id(root, tech_md)
    bid_id_by_name: dict[str, str] = {}
    for m_bid in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", _read(root / "ireps_fin_tabulation.md")):
        bid_id_by_name[m_bid.group(1).strip().lower()] = m_bid.group(2)

    out: list[str] = [f"- **UVAM Source**: `{uvam_source}` (`{len(bidder_vids)}` quoting bidders checked)"]
    id_mismatches = 0

    for vid, name in bidder_vids:
        bid_id = bid_id_by_name.get(name.lower(), "?")
        uv = uvam_blocks.get(vid)
        if not uv:
            id_mismatches += 1
            out.append(f"  - ⚠️ **{name}** (Quote `BidId {bid_id}`, IREPS `VendorID {vid}`): **NOT FOUND in UVAM Directory**")
            continue

        insp_entry = insp_info_map.get(bid_id, {"pins": [], "addr": ""})
        quoted_pins = insp_entry.get("pins", [])
        quoted_addr = insp_entry.get("addr", "")
        uv_pins = uv["pins"].split(",") if uv["pins"] else []
        uv_fac_addr = uv.get("fac_addr") or f"PIN `{uv['pins'] or 'N/A'}`"
        if quoted_pins:
            pin_match = any(p in uv_pins for p in quoted_pins)
            addr_status = (
                f"UVAM Factory: `{uv_fac_addr}` | Bid Inspection: `{quoted_addr or quoted_pins[0]}` **MATCHES**"
                if pin_match
                else f"⚠️ Bid Inspection `{quoted_addr or quoted_pins[0]}` **DIFFERS from UVAM Factory `{uv_fac_addr}`**"
            )
        else:
            addr_status = f"UVAM Factory: `{uv_fac_addr}` (Bid Inspection: Standard tender TPI terms)"

        cond_note = ""
        if uv["category"] == "Developmental":
            rem = uv.get("remarks", "none")
            cond_note = " (Unconditional)" if rem.lower() in ("null", "none", "") else f" (⚠️ Remarks: `{rem[:50]}`)"
        out.append(
            f"  - **{name}** (Quote `BidId {bid_id}`, IREPS `VendorID {vid}` == UVAM `ID-{vid}` `{uv['category']}`{cond_note} **MATCH**): {addr_status}"
        )

    matched_cnt = len(bidder_vids) - id_mismatches
    summary_msg = (
        f"**ALL {matched_cnt}/{len(bidder_vids)} quoting bidders' IREPS Vendor IDs match their RDSO/UVAM Vendor IDs** (0 mismatches)."
        if id_mismatches == 0
        else f"**{matched_cnt}/{len(bidder_vids)} matched**; **⚠️ {id_mismatches} mismatch(es) found**."
    )
    out.insert(1, f"- **Vendor ID Verification Summary**: {summary_msg}")
    return out


def _sum_imms_pdf_sup_qty(doc: Any, start_page: int, end_page: int, firm_hint: str) -> tuple[int, int, int] | None:
    """Resolve folio offset and sum Sup.Qty from iMMIS VENDOR PERFORMANCE pages in eoffice_correspondence.pdf.

    Returns (pdf_first_page, pdf_last_page, total_sup_qty) or None if header not found.
    """
    n_pages = len(doc)
    hint_toks = [t for t in _core_firm_tokens(firm_hint) if len(t) >= 4]

    def _matches_vendor(txt: str) -> bool:
        if "VENDOR PERFORMANCE" not in txt.upper():
            return False
        if not hint_toks:
            return True
        up = txt.upper()
        return any(t in up for t in hint_toks[:2])

    # eOffice PDF includes a 1-page cover sheet at p.1, so Folio N is normally PDF p.N+1
    offset: int | None = None
    for off in (1, 0, 2, -1):
        p = start_page + off
        if 1 <= p <= n_pages and _matches_vendor(doc[p - 1].get_text()):
            offset = off
            break
    if offset is None:
        return None

    pdf_start = start_page + offset
    pdf_last = min(n_pages, max(pdf_start, end_page + offset))
    # Walk forward to include continuation pages (no new vendor header) up to 12 pages max
    cur_end = pdf_last
    while cur_end < min(n_pages, pdf_start + 12):
        nxt_txt = doc[cur_end].get_text()  # 0-indexed page cur_end == 1-indexed cur_end + 1
        if "VENDOR PERFORMANCE" in nxt_txt.upper():
            if _matches_vendor(nxt_txt):
                cur_end += 1
                continue
            break
        # Continuation table page if it mentions metal liner / Nos. / PO number
        if re.search(r"Metal\s+liner|Nos\.?|PO\s+Sr|6009N|60120", nxt_txt, re.I):
            cur_end += 1
            continue
        break

    total_sup = 0
    for p in range(pdf_start, cur_end + 1):
        lines = [ln.strip() for ln in doc[p - 1].get_text().splitlines() if ln.strip()]
        for i, ln in enumerate(lines):
            if re.fullmatch(r"\d{2}\.\d{2}\.\d{2}", ln) and i >= 2 and re.fullmatch(r"[\d,]+", lines[i - 2]):
                total_sup += int(lines[i - 2].replace(",", ""))
    return pdf_start, cur_end, total_sup


def _extract_exec_qty_cells_by_rank(
    tc_text: str,
    nit_text: str,
    fin_text: str,
    root: Path | None = None,
) -> dict[str, str]:
    """Build per-rank Section 1 'Executed Qty' cell from TCM performance folios & eOffice PDF cross-sum."""
    if not tc_text:
        return {}
    m_pct = re.search(
        r"at\s+least\s+(\d+(?:\.\d+)?)\s*%\s*(?:\(cumulatively\)\s*)?of\s+the\s+tendered\s+quantity",
        nit_text,
        re.I,
    ) or re.search(
        r"at\s+least\s+(\d+(?:\.\d+)?)\s*%\s*(?:\(cumulatively\)\s*)?of\s+the\s+tendered\s+quantity",
        tc_text,
        re.I,
    )
    req_pct = float(m_pct.group(1)) if m_pct else 0.0
    m_tqty = re.search(r"(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?)\s*numbers\s+ROUNDED", tc_text, re.I)
    if not m_tqty:
        m_tqty = re.search(r"35%\s+of\s+tendered\s+quantity\s*[:\-]\s*([\d,]+(?:\.\d+)?)", tc_text, re.I)
    target_qty = int(round(_parse_num(m_tqty.group(1)))) if m_tqty else 0
    npq = 0.0
    if fin_text:
        m_fq = re.search(r"\|\s*[\d.]+\s*/\s*[YN]\s*\|\s*([\d,]+(?:\.\d+)?)", fin_text)
        if m_fq:
            npq = _parse_num(m_fq.group(1))
    if not target_qty and req_pct > 0 and npq > 0:
        target_qty = int(round(npq * req_pct / 100.0))
    if not npq and req_pct > 0 and target_qty > 0:
        npq = target_qty * 100.0 / req_pct

    eo_pdf = _find_eoffice_correspondence_pdf(root) if root else None
    eo_doc = None
    if eo_pdf and eo_pdf.is_file():
        try:
            import pymupdf

            eo_doc = pymupdf.open(eo_pdf)
        except Exception:
            eo_doc = None

    matches = list(
        re.finditer(
            r"DISCUSSION\s+OF\s+OFFER\s+FROM\s+M/s\.?\s*([^\n(/]+?)\s*(?:/\s*)?\(\s*(L\d+)\s*\)",
            tc_text,
            re.I,
        )
    )
    out: dict[str, str] = {}
    try:
        for i, m in enumerate(matches):
            firm = re.sub(r"\s+", " ", m.group(1)).strip()
            rank = m.group(2).upper()
            blk_end = matches[i + 1].start() if i + 1 < len(matches) else len(tc_text)
            blk = tc_text[m.end() : blk_end]
            vp_lines = list(
                re.finditer(
                    r"Vendor\s+performance\s+from\s+\d{2}\.\d{2}\.\d{4}\s+to\s+\d{2}\.\d{2}\.\d{4}"
                    r"(?:\s*@\s*F/(\d+))?[^\n]{0,40}?Qty\s*:\s*(NIL|[\d,]+(?:\.\d+)?)",
                    blk,
                    re.I,
                )
            )
            if not vp_lines:
                continue
            yr_vals = [0 if v.group(2).upper() == "NIL" else int(round(_parse_num(v.group(2)))) for v in vp_lines]
            folios = [int(v.group(1)) for v in vp_lines if v.group(1)]
            srly_sum = sum(yr_vals)
            m_tot = re.search(r"Total\s+quantity\s+supplied\s+to\s+SRLY[^\n]{0,40}?([\d,]+)\s*numbers", blk, re.I)
            stated_tot = int(round(_parse_num(m_tot.group(1)))) if m_tot else None
            m_cons = re.search(
                r"TOTAL\s+SUPPLIED\s+QUANTITY\s+under\s+consideration\s+is\s+(?:only\s+)?([\d,]+)",
                blk,
                re.I,
            ) or re.search(
                r"TOTAL\s+QUANTITY\s+SUPPLIED\s+([\d,]+)\s*Nos\.?",
                blk,
                re.I,
            )
            cons_qty = int(round(_parse_num(m_cons.group(1)))) if m_cons else 0
            eff_qty = max(srly_sum, cons_qty)

            folio_link = ""
            pdf_note = ""
            if folios:
                f_min, f_max = min(folios), max(folios)
                if eo_doc is not None:
                    res = _sum_imms_pdf_sup_qty(eo_doc, f_min, f_max, firm)
                    if res is not None:
                        p_start, p_end, pdf_sup = res
                        lbl = f"p.{p_start}–{p_end}" if p_start != p_end else f"p.{p_start}"
                        folio_link = f"[{lbl}]({eo_pdf.name}#page={p_start})" if eo_pdf else lbl
                        if pdf_sup == srly_sum:
                            pdf_note = "PDF ✅"
                        else:
                            pdf_note = f"PDF {pdf_sup:,}≠SR {srly_sum:,}"
                if not folio_link:
                    # eOffice PDF has a 1-page cover sheet -> Folio N = PDF p.(N+1)
                    lbl = f"F/{f_min}–{f_max}" if f_min != f_max else f"F/{f_min}"
                    folio_link = f"[{lbl}](eoffice_correspondence.pdf#page={f_min + 1})"

            parts: list[str] = []
            if target_qty and eff_qty >= target_qty:
                parts.append(f"✅ **{eff_qty:,}**")
                tag = f"≥{req_pct:g}% met" if req_pct else "Met"
            elif stated_tot is not None and stated_tot != srly_sum:
                parts.append(f"⚠️ **{eff_qty:,}**")
                tag = f"SR={srly_sum:,}≠{stated_tot:,}"
            elif eff_qty > 0:
                pct_str = f" ({eff_qty / npq * 100:.1f}%)" if npq > 0 else ""
                parts.append(f"**{eff_qty:,}**{pct_str}")
                tag = f"<{req_pct:g}% (Dev)" if req_pct else ""
            else:
                parts.append("0")
                tag = "NIL"

            sub: list[str] = []
            if cons_qty > srly_sum:
                sub.append(f"SR {srly_sum:,} + ZR {cons_qty - srly_sum:,}")
            if tag:
                sub.append(tag)
            if pdf_note:
                sub.append(pdf_note)
            if folio_link:
                sub.append(folio_link)
            if sub:
                parts.append(" · ".join(sub))
            out[rank] = "<br>".join(parts)
    finally:
        if eo_doc is not None:
            eo_doc.close()
    return out


def _check_tech_deviations(root: Path) -> list[str]:
    """Comprehensive evaluation of IREPS Techno-Commercial Tabulation (ireps_tech_tabulation.md)."""
    tech_md = _read(root / "ireps_tech_tabulation.md")
    if not tech_md:
        return ["- `ireps_tech_tabulation.md` not present."]
    out: list[str] = []

    # 1. Non-compliance ('No') rows
    no_rows = _collect_non_compliance_rows(tech_md)
    out.append(f"- **Non-Compliance ('No') Rows**: `{len(no_rows)}` found" + (" **⚠️ REVIEW**" if no_rows else ""))
    for r in no_rows[:6]:
        out.append(f"  - `{r}`")

    # 2. Parse per-bidder Deviations from "| Deviations" section
    firm_devs: dict[str, list[str]] = defaultdict(list)
    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        dev_block = re.split(
            r"\n\s*\|\s*(?:1\.\s*\|\s*I am aware|Checklist|Performance Statement)\b",
            tech_md[dev_idx:],
            maxsplit=1,
            flags=re.I,
        )[0]
        cur_id = ""
        cur_kind = ""
        for ln in dev_block.splitlines():
            s = ln.strip()
            m_hdr = re.match(r"^\|\s*[^|\n]+?\((\d{6,10})\)\s*$", s)
            if m_hdr:
                cur_id = m_hdr.group(1)
                cur_kind = ""
                continue
            if not cur_id:
                continue
            low = s.lower()
            if "no commercial or technical deviation" in low or "no technical deviation" in low:
                continue
            if "commercial deviation" in low:
                cur_kind = "Comm"
                continue
            if "technical deviation" in low:
                cur_kind = "Tech"
                continue
            if s.startswith("|") and not any(h in s for h in ("Clause No", "Document Name", "Description as per clause")):
                cols = [c.strip() for c in s.split("|") if c.strip()]
                meaningful = [
                    c
                    for c in cols
                    if c.upper() not in ("NO", "NA", "N/A", "NIL", "NO DEVIATION", "NONE", "AS PER TENDER DOCUMENTS", "AS PER TENDER DOCUMENT", "AS PER TENDER")
                ]
                if meaningful:
                    firm_devs[cur_id].append(f"{cur_kind or 'Dev'}: {' / '.join(meaningful)[:90]}")

    # 3. Parse PO to be placed, GST Jurisdictional Officer, Make/Brand, Payment Mode
    po_placed: dict[str, str] = {}
    if "| PO to be placed" in tech_md:
        po_blk = re.split(r"\n\s*\|\s*(?:GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| PO to be placed", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in po_blk.splitlines():
            m_p = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^|]+)", ln.strip())
            if m_p:
                po_placed[m_p.group(1)] = m_p.group(2).strip()

    gst_officer: dict[str, str] = {}
    if "| GST Jurisdictional Assessing Officer" in tech_md:
        gst_blk = re.split(r"\n\s*\|\s*(?:Industry and Ownership|Bidder's Name / ID)\b", tech_md.split("| GST Jurisdictional Assessing Officer", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in gst_blk.splitlines():
            m_g = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*[^|]+\|\s*([^|]+)", ln.strip())
            if m_g:
                gst_officer[m_g.group(1)] = m_g.group(2).strip()[:35]

    brand_map: dict[str, str] = {}
    if "| Make Brand" in tech_md:
        mb_blk = re.split(r"\n\s*\|\s*(?:PO to be placed|GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| Make Brand", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in mb_blk.splitlines():
            m_b = re.match(r"^\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^\n|]+)", ln.strip())
            if m_b:
                brand_map[m_b.group(1)] = m_b.group(2).strip()

    pay_mode: dict[str, str] = {}
    if "| Payment Mode" in tech_md:
        pm_blk = re.split(r"\n\s*\|\s*(?:Bid Security|Statutory Variation)\b", tech_md.split("| Payment Mode", 1)[1], maxsplit=1, flags=re.I)[0]
        cur_pm = ""
        for ln in pm_blk.splitlines():
            s = ln.strip()
            if re.search(r"Bank\s+Transfer|RTGS|NEFT|\bLC\b", s):
                cur_pm = "RTGS/NEFT" if ("RTGS" in s or "NEFT" in s) else s.strip("| ")[:20]
            m_id = re.search(r"\[(\d+)\]", s)
            if m_id and cur_pm:
                pay_mode[m_id.group(1)] = cur_pm

    # 4. Collect all bidders (from Payment Terms / Industry table) for summary table
    all_firms: dict[str, str] = {}
    for m_f in re.finditer(r"^\s*\|\s*([^|\n]+?)\s*\[(\d+)\]", tech_md, re.M):
        nm, bid_id = re.sub(r"\s+", " ", m_f.group(1)).strip(), m_f.group(2)
        if not re.match(r"^\d+\s*\|", nm) and bid_id not in all_firms:
            all_firms[bid_id] = _short_firm_name(nm)

    dealers = [f"`{all_firms.get(b, b)}` (`{b}` -> {p})" for b, p in po_placed.items() if "dealer" in p.lower() or "agent" in p.lower()]
    if dealers:
        out.append(
            f"- **PO Placement (`Authorized Dealer` Check)**: **⚠️ {len(dealers)} bidder(s) placing PO via Dealer/Agent**"
            + _format_multi_items(dealers, indent="  ")
        )
    missing_gst_off = [f"`{all_firms.get(b, b)}` (`{b}`)" for b in all_firms if b not in gst_officer]
    if missing_gst_off:
        out.append(f"- **GST Jurisdictional Assessing Officer**: **⚠️ Missing for {len(missing_gst_off)} bidder(s)**: {', '.join(missing_gst_off)}")
    elif gst_officer:
        out.append(f"- **GST Jurisdictional Assessing Officer**: **PASS — Provided by all `{len(gst_officer)}` bidders**")

    if all_firms:
        out.extend([
            "",
            "| Firm Name | BidId | Make/Brand | Payment Mode | PO Placed On | GST Officer | Deviations Tab Entries |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ])
        for bid_id, nm in sorted(all_firms.items(), key=lambda kv: kv[1]):
            devs = "; ".join(firm_devs.get(bid_id, [])) or "None"
            po_on = po_placed.get(bid_id, "?")
            if "dealer" in po_on.lower() or "agent" in po_on.lower():
                po_on = f"⚠️ {po_on[:45]}"
            out.append(
                f"| {nm} | `{bid_id}` | {brand_map.get(bid_id, '?')} | {pay_mode.get(bid_id, '?')} | "
                f"{po_on[:45]} | {gst_officer.get(bid_id, '?')} | {devs[:95]} |"
            )
        out.append("")

    return out


def _decode_pdf_qr_url(pdf_path: Path, max_pages: int = 6, hint_text: str = "") -> str:
    """Multi-stage QR decoder: prioritize UDYAM/MSME/NSIC pages (native + OCR hint), prefer official Udyam URLs."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return "__CV2_MISSING__"

    def _qr_kind(val: str) -> str:
        try:
            p = urlparse(val)
        except ValueError:
            return "other"
        scheme = p.scheme.lower()
        host = (p.hostname or "").lower()
        if (
            scheme == "https"
            and host in _OFFICIAL_UDYAM_HOSTS
            and p.path.lower().startswith("/verifyudyambarcode.aspx")
        ):
            return "udyam"
        if scheme in ("http", "https") and host:
            return "url"
        return "other"

    first_url = ""

    def _accept(val: str) -> str:
        nonlocal first_url
        if not val:
            return ""
        kind = _qr_kind(val)
        if kind == "udyam":
            return val
        if kind == "url" and not first_url:
            first_url = val
        return ""

    det = cv2.QRCodeDetector()
    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:
        _logger.warning("Failed to open PDF %s for QR scan: %s", pdf_path, exc)
        return ""
    if doc.is_encrypted and not doc.authenticate(""):
        doc.close()
        return ""

    def _scan_image(img: Any) -> str:
        for val in _decode_qr_candidates(img, det):
            hit = _accept(val)
            if hit:
                return hit
        return ""

    try:
        scan_limit = min(len(doc), 50)
        # Prioritize pages containing UDYAM / MSME / NSIC text (native or OCR hint + adjacent page) before max_pages
        prio_set: set[int] = {
            i
            for i in range(scan_limit)
            if any(k in (doc[i].get_text("text") or "").upper() for k in ("UDYAM", "MSME", "NSIC"))
        }
        if hint_text:
            for m_pg in re.finditer(r"<!--\s*Page\s+(\d+)\s*-->(.*?)(?=<!--\s*Page\s+\d+\s*-->|\Z)", hint_text, re.S | re.I):
                idx = int(m_pg.group(1)) - 1
                if 0 <= idx < scan_limit and any(k in m_pg.group(2).upper() for k in ("UDYAM", "MSME", "NSIC")):
                    prio_set.add(idx)
                    if idx > 0:
                        prio_set.add(idx - 1)
                    if idx + 1 < scan_limit:
                        prio_set.add(idx + 1)
        prio_idx = sorted(prio_set)
        ordered_idx = (prio_idx + [i for i in range(scan_limit) if i not in prio_set])[:max_pages]
        seen_xrefs: set[int] = set()

        for page_idx in ordered_idx:
            page = doc[page_idx]
            # Pass A: Embedded images (composite 4-channel RGBA onto white)
            for im in page.get_images(full=True):
                xref = im[0]
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                img_info = doc.extract_image(xref)
                if not img_info or not img_info.get("image"):
                    continue
                raw = img_info["image"]
                arr = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
                if arr is None:
                    continue
                if arr.ndim == 3 and arr.shape[2] == 4:
                    alpha = arr[:, :, 3:4] / 255.0
                    arr = (arr[:, :, :3] * alpha + 255.0 * (1.0 - alpha)).astype(np.uint8)
                hit = _scan_image(arr)
                if hit:
                    return hit
                gray_im = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY) if arr.ndim == 3 else arr
                _, otsu_im = cv2.threshold(gray_im, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                hit = _scan_image(otsu_im)
                if hit:
                    return hit

            # Pass B: 250 DPI page render (raw, Otsu, adaptive), plus 350 DPI fallback on prioritized pages
            dpis = (250, 350) if page_idx in prio_set else (250,)
            for dpi in dpis:
                pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
                bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
                gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
                _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                adap = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10)
                for img in (bgr, otsu, adap):
                    hit = _scan_image(img)
                    if hit:
                        return hit

            # Pass C: Halves & 45%x45% corners (raw, Otsu, adaptive, + 2x corner upscale)
            h, w = bgr.shape[:2]
            ch, cw = int(h * 0.45), int(w * 0.45)
            halves = [bgr[h // 2 :, :], bgr[: h // 2, :]]
            corners = [bgr[:ch, :cw], bgr[:ch, w - cw :], bgr[h - ch :, :cw], bgr[h - ch :, w - cw :]]
            for crop in halves + corners:
                cg = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
                _, co = cv2.threshold(cg, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                ca = cv2.adaptiveThreshold(cg, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10)
                for img in (crop, co, ca):
                    hit = _scan_image(img)
                    if hit:
                        return hit
            for crop in corners:
                up2 = cv2.resize(crop, (0, 0), fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                hit = _scan_image(up2)
                if hit:
                    return hit
    finally:
        doc.close()
    return first_url


def _extract_bidder_docs_map(
    root: Path,
    fin_text: str,
    nit_text: str,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, dict[str, str]]:
    """Extract per-BidId Local Content %, UDIN, Udyam number/type, and Gender from bidder_docs/."""
    docs_map: dict[str, dict[str, str]] = {}
    bidder_dir = root / "bidder_docs"
    if not bidder_dir.is_dir():
        return docs_map

    eval_ids: list[str] = []
    bid_names: dict[str, str] = {}
    for m in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        bname, bid_id = m.group(1).strip(), m.group(2)
        if bid_id not in bid_names:
            bid_names[bid_id] = bname
        if bid_id not in eval_ids and (bidder_dir / bid_id).is_dir():
            eval_ids.append(bid_id)
    if not eval_ids:
        for m in re.finditer(r"\|\s*([^|\n]+?)\s*\|\s*Bid\s*ID/\s*Date/Time-\s*\[(\d+)\]", fin_text, re.I):
            bname, bid_id = m.group(1).strip(), m.group(2)
            if bid_id not in bid_names:
                bid_names[bid_id] = bname
            if bid_id not in eval_ids and (bidder_dir / bid_id).is_dir():
                eval_ids.append(bid_id)
    if not eval_ids:
        for sub in sorted(bidder_dir.iterdir()):
            if sub.is_dir() and sub.name.isdigit() and sub.name not in eval_ids:
                eval_ids.append(sub.name)

    m_close = re.search(r"Closing\s*Date/Time\s*\|?\s*(\d{2}/\d{2}/\d{4})", fin_text, re.I) or re.search(
        r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", nit_text, re.I
    )
    closing_dt = _safe_strptime(m_close.group(1)) if m_close else None
    plain_nit_dt = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_pub = re.search(r"Publishing\s*Date\s*/\s*Time\s*\|\s*(\d{2}/\d{2}/\d{4})", plain_nit_dt, re.I)
    pub_dt = _safe_strptime(m_pub.group(1)) if m_pub else None
    cache_dir = root / "_extracted_bidder"
    ireps_urls = _ireps_doc_url_map(root)
    tech_udyam_hints: dict[str, set[str]] = defaultdict(set)
    tech_md_txt = _read(root / "ireps_tech_tabulation.md")
    if "Bidder's Name / ID" in tech_md_txt:
        ind_blk = re.split(
            r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
            tech_md_txt.split("Bidder's Name / ID", 1)[1],
            maxsplit=1,
        )[0]
        cur_b = ""
        for ln in ind_blk.splitlines():
            mb = re.search(r"\[(\d+)\]", ln)
            if mb:
                cur_b = mb.group(1)
            if cur_b:
                for pfn in re.findall(r"([A-Za-z0-9_.-]+\.pdf)", ln, re.I):
                    tech_udyam_hints[cur_b].add(Path(pfn).stem.lower()[:18])

    for bid_id in eval_ids:
        bdir = bidder_dir / bid_id
        lc_pct, udin, ent_type, gender, lc_date_note = "?", "?", "?", "?", ""
        pdf_udyam_no = ""
        lc_cands: list[dict[str, Any]] = []
        lc_src_pdf: Path | None = None
        lc_src_txt = ""
        udyam_cands: list[dict[str, Any]] = []
        udyam_src_pdf: Path | None = None
        udyam_src_txt = ""
        udyam_major_activity = ""
        udyam_has_mfg = False
        emd_src_pdf: Path | None = None
        emd_amt = 0.0
        emd_ref = ""
        emd_bank_id = ""
        emd_status = ""
        emd_offer_mode = ""
        emd_offer_date = ""
        emd_online_declared = False
        offer_md_path = root / "bidder_offers" / f"{bid_id}_offer.md"
        offer_md = _read(offer_md_path)
        offer_emd = _parse_offer_emd_payment(offer_md)
        if offer_emd:
            emd_online_declared = True
            emd_offer_mode = offer_emd["mode"]
            emd_offer_date = offer_emd["date"]
        elif offer_md and re.search(r"submitted\s+online\s+EMD\s+payment|\(\s*EMD\s+Receipt\s*\)", offer_md, re.I):
            emd_online_declared = True
        b_hints = tech_udyam_hints.get(bid_id, set())
        cand_pdfs = [
            p
            for p in sorted(bdir.glob("*.pdf"))
            if (any(h and h in p.name.lower() for h in b_hints) or _BIDDER_DOC_KEYWORDS.search(p.name))
            and p.stat().st_size <= 10_000_000
        ]
        if on_progress and cand_pdfs:
            on_progress(f"Reading bidder {bid_id}: {len(cand_pdfs)} PDF(s)...")
        for idx, pdf in enumerate(cand_pdfs, 1):
            is_ind_hint = any(h and h in pdf.name.lower() for h in b_hints)
            if on_progress:
                on_progress(f"Reading bidder {bid_id} [{idx}/{len(cand_pdfs)}]: {pdf.name}")
            txt = _extract_pdf_cached(
                pdf,
                cache_dir,
                bid_id,
                alt_cache_dirs=(root / "_extracted" / "bidder_docs_cache",),
                on_progress=on_progress,
            )
            fn_emd_low = pdf.name.lower()
            if ("emd" in fn_emd_low or "receipt" in fn_emd_low) and not any(
                k in fn_emd_low for k in ("declaration", "exemption")
            ):
                is_emd_rcpt = bool(
                    re.search(
                        r"E-Receipt\s+Of\s+IREPS\s+Payment|Purpose\s+of\s+Payment\s*[:|\s]+Earnest\s+Money|Earnest\s+Money\s+Deposit",
                        txt,
                        re.I,
                    )
                    and (re.search(r"Transaction\s+Amount|IREPS\s+Ref", txt, re.I) or "receipt" in fn_emd_low)
                )
                if is_emd_rcpt:
                    m_amt = re.search(r"Transaction\s+Amount\s*[:|\s]+(?:Rs\.?|INR|₹)?\s*([\d,]+(?:\.\d+)?)", txt, re.I)
                    cand_amt = _parse_num(m_amt.group(1)) if m_amt else 0.0
                    m_ref = re.search(r"IREPS\s+Ref\.?\s*No\.?\s*[:|\s]+([A-Z0-9]+)", txt, re.I)
                    cand_ref = m_ref.group(1).strip() if m_ref else ""
                    m_bnk = re.search(r"Bank\s+Transaction\s+Id\s*[:|\s]+([A-Z0-9]+)", txt, re.I)
                    cand_bnk = m_bnk.group(1).strip() if m_bnk else ""
                    m_sts = re.search(r"Transaction\s+Status\s*[:|\s]+([A-Z]+)", txt, re.I)
                    cand_sts = m_sts.group(1).strip().upper() if m_sts else ""
                    cand_ok = cand_sts in _EMD_OK_STATUSES
                    cur_ok = emd_status in _EMD_OK_STATUSES
                    cand_has_url = (bid_id, pdf.name) in ireps_urls
                    cur_has_url = emd_src_pdf is not None and (bid_id, emd_src_pdf.name) in ireps_urls
                    cand_rank = (1 if cand_ok else 0, 1 if cand_amt > 0 else 0, 1 if cand_has_url else 0)
                    cur_rank = (1 if cur_ok else 0, 1 if emd_amt > 0 else 0, 1 if cur_has_url else 0)
                    if emd_src_pdf is None or cand_rank > cur_rank:
                        emd_src_pdf = pdf
                        emd_amt = cand_amt
                        emd_ref = cand_ref
                        emd_bank_id = cand_bnk
                        emd_status = cand_sts
            if any(k in pdf.name.lower() for k in _LC_DOC_SUBSTRS):
                is_ded_lc, pct_num, found_udin = _extract_lc_doc_fields(pdf.name, txt)
                has_lc_txt = bool(re.search(r"local\s+content|make\s+in\s+india|\bmii\b", txt, re.I))
                date_note = ""
                if closing_dt or pub_dt:
                    cert_dt, raw_dt = _parse_lc_cert_date(txt, line_anchored=True)
                    if cert_dt is not None:
                        if closing_dt and cert_dt > closing_dt:
                            date_note = f" ⚠️ Post-opening `{raw_dt}`"
                        elif pub_dt and cert_dt < pub_dt:
                            date_note = f" ⚠️ Pre-publishing `{raw_dt}`"
                lc_cands.append({
                    "pdf": pdf,
                    "txt": txt,
                    "is_ded_lc": is_ded_lc,
                    "has_lc_txt": has_lc_txt,
                    "pct_num": pct_num,
                    "udin": found_udin or "",
                    "date_note": date_note,
                    "is_lc_name": any(k in pdf.name.lower() for k in ("local", "makeinindia", "self_decla", "delcer", "udin")),
                })
            if is_ind_hint or any(k in pdf.name.lower() for k in ("udyam", "uddam", "msme", "nsic")):
                fn_low = pdf.name.lower()
                if re.search(r"partnership|power[\s_-]*of[\s_-]*attorney|\bpoa\b|balance[\s_-]*sheet", fn_low):
                    continue
                is_explicit_udyam = any(k in fn_low for k in ("udyam", "uddam"))
                if not is_explicit_udyam and not re.search(r"UDYAM-|Udyam\s+Registration|NSIC|\b(?:Micro|Small)\b", txt, re.I):
                    continue
                txt_no_hdr = re.sub(
                    r"(?:Ministry\s+of\s+)?(?:MICRO|WOCRO)[,\s]+SMALL\s+(?:and|&|4)\s+MEDIUM\s+ENTERPRISES",
                    " ",
                    txt,
                    flags=re.I,
                )
                m_ent = (
                    re.search(r"Type\s+of\s+Enterprise\s*\|?\s*(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                    or re.search(r"\b(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                )
                c_ent_short = m_ent.group(1).title() if m_ent else ""
                m_gen = re.search(r"Gender\s*\|\s*(Male|Female)", txt, re.I) or re.search(r"Gender\s+(Male|Female)", txt, re.I)
                c_gender = m_gen.group(1).title() if m_gen else ""
                m_udyam = re.search(r"(UDYAM-[A-Z]{2}-\d{2}-\d{7})", txt, re.I)
                c_udyam_no = m_udyam.group(1).upper() if m_udyam else ""
                m_act = re.search(r"Major\s*Activity\s*[:|\s]+(Manufacturing|Services|Trading)\b", txt, re.I)
                c_act = m_act.group(1).title() if m_act else ""
                c_has_mfg = bool(re.search(r"\bManufacturing\b", txt, re.I))
                c_is_trd_only = (
                    c_act == "Trading" or bool(re.search(r"Major\s*Activity\s*\|\s*Trading|\bTrading\b", txt, re.I))
                ) and not c_has_mfg
                c_is_srv_only = (
                    c_act == "Services" or bool(re.search(r"Activity\s*[:|\s]+Services\b", txt, re.I))
                ) and not c_has_mfg
                udyam_cands.append({
                    "pdf": pdf,
                    "txt": txt,
                    "is_explicit_udyam": is_explicit_udyam,
                    "ent_short": c_ent_short,
                    "pdf_udyam_no": c_udyam_no,
                    "gender": c_gender,
                    "major_activity": c_act,
                    "has_mfg": c_has_mfg,
                    "is_trading_only": c_is_trd_only,
                    "is_services_only": c_is_srv_only,
                })

        if lc_cands:
            def _lc_rank(c: dict[str, Any]) -> tuple[int, int, int, int, int]:
                return (
                    1 if c["is_ded_lc"] else 0,
                    1 if c["has_lc_txt"] else 0,
                    1 if c["pct_num"] is not None else 0,
                    1 if c["udin"] else 0,
                    1 if c["is_lc_name"] else 0,
                )

            best_lc = max(lc_cands, key=_lc_rank)
            if best_lc["pct_num"] is not None or best_lc["udin"] or best_lc["has_lc_txt"] or best_lc["is_lc_name"]:
                lc_src_pdf = best_lc["pdf"]
                lc_src_txt = best_lc["txt"]
                lc_date_note = best_lc["date_note"]
            if best_lc["pct_num"] is not None:
                lc_pct = _fmt_lc_pct(best_lc["pct_num"])
            else:
                pct_cands = [c for c in lc_cands if c["pct_num"] is not None]
                if pct_cands:
                    best_pct = max(pct_cands, key=_lc_rank)
                    lc_pct = _fmt_lc_pct(best_pct["pct_num"])
            if best_lc["udin"]:
                udin = best_lc["udin"]
            else:
                udin_cands = [c for c in lc_cands if c["udin"]]
                if udin_cands:
                    best_udin = max(udin_cands, key=_lc_rank)
                    udin = best_udin["udin"]

        if lc_src_pdf is None:
            for pdf in sorted(bdir.glob("*.pdf")):
                if pdf.stat().st_size > 2_000_000:
                    continue
                txt_fb = _extract_pdf_cached(
                    pdf,
                    cache_dir,
                    bid_id,
                    alt_cache_dirs=(root / "_extracted" / "bidder_docs_cache",),
                    on_progress=on_progress,
                )
                fb_udin = _extract_udin(txt_fb)
                if fb_udin or re.search(r"local\s+content", txt_fb, re.I):
                    lc_src_pdf = pdf
                    lc_src_txt = txt_fb
                    if fb_udin and udin == "?":
                        udin = fb_udin
                    if lc_pct == "?":
                        pct_n = _extract_lc_pct(txt_fb, is_ded_lc=False)
                        if pct_n is not None:
                            lc_pct = _fmt_lc_pct(pct_n)
                    break

        qr_rank = {"verified": 4, "mismatch": 4, "offline": 3, "not_found": 3, "non_official": 2, "no_qr": 1, "cv2_missing": 0}
        qr_res: dict[str, str] = {}
        best_u: dict[str, Any] | None = None
        ordered_udyam = sorted(
            udyam_cands,
            key=lambda c: (
                0 if c["is_explicit_udyam"] else 1,
                0 if c["pdf_udyam_no"] else 1,
                c["pdf"].name.lower(),
            ),
        )
        for uc in ordered_udyam:
            cand_qr = _verify_udyam_qr_cached(
                uc["pdf"],
                cache_dir,
                bid_id,
                pdf_udyam_no=uc["pdf_udyam_no"],
                hint_text=uc["txt"],
            )
            cst = cand_qr.get("status", "no_qr")
            if best_u is None or qr_rank.get(cst, 0) > qr_rank.get(qr_res.get("status", "no_qr"), -1):
                qr_res = cand_qr
                best_u = uc
            if cst in ("verified", "mismatch"):
                break

        if best_u is not None:
            udyam_src_pdf = best_u["pdf"]
            udyam_src_txt = best_u["txt"]
            ent_type = best_u["ent_short"] or "?"
            pdf_udyam_no = best_u["pdf_udyam_no"]
            if pdf_udyam_no:
                ent_type = f"{ent_type} ({pdf_udyam_no})"
            gender = best_u["gender"] or "?"
            udyam_major_activity = best_u["major_activity"]
            udyam_has_mfg = best_u["has_mfg"]
            if best_u["is_trading_only"] and "[Trading-only!]" not in ent_type:
                ent_type += " [Trading-only!]"
            elif best_u["is_services_only"] and "[Services-only!]" not in ent_type:
                ent_type += " [Services-only!]"

        qr_status = qr_res.get("status", "")
        qr_url = qr_res.get("qr_url", "")
        qr_stat_parts: list[str] = []
        if qr_status in ("verified", "mismatch"):
            if qr_res.get("enterprise_type") and qr_res.get("udyam_no"):
                qr_stat_parts.append(f"{qr_res['enterprise_type']} ({qr_res['udyam_no']})")
            elif qr_res.get("udyam_no"):
                qr_stat_parts.append(qr_res["udyam_no"])
            if qr_res.get("gender"):
                qr_stat_parts.append(f"/ {qr_res['gender']}")
            live_act_low = qr_res.get("major_activity", "").lower()
            if live_act_low and "manufacturing" not in live_act_low:
                if "trading" in live_act_low:
                    qr_stat_parts.append("[Trading-only!]")
                    udyam_major_activity = "Trading"
                    udyam_has_mfg = False
                elif "services" in live_act_low:
                    qr_stat_parts.append("[Services-only!]")
                    udyam_major_activity = "Services"
                    udyam_has_mfg = False
            elif live_act_low and "manufacturing" in live_act_low:
                udyam_major_activity = "Manufacturing"
                udyam_has_mfg = True
        qr_stat_lbl = " ".join(qr_stat_parts)

        bname = bid_names.get(bid_id, "")
        qr_badge = ""
        if qr_status == "verified":
            live_ent_name = qr_res.get("enterprise_name", "")
            if bname and live_ent_name and not _firm_name_matches(bname, live_ent_name, is_short_name=True):
                qr_badge = f"[QR ⚠️ Name Mismatch ({live_ent_name}): {qr_stat_lbl}]({qr_url})"
            else:
                qr_badge = f"[QR ✅: {qr_stat_lbl}]({qr_url})" if qr_stat_lbl else f"[QR ✅]({qr_url})"
        elif qr_status == "mismatch":
            qr_badge = f"[QR ⚠️ Mismatch: {qr_stat_lbl or qr_res.get('udyam_no', '?')}]({qr_url})"
        elif qr_status == "non_official":
            qr_badge = f"QR ⚠️ Non-official ({qr_res.get('host', '?')})"
        elif qr_status == "offline":
            qr_badge = f"[QR: Unverified offline]({qr_url})"
        elif qr_status == "not_found":
            qr_badge = f"[QR ⚠️: Record not found]({qr_url})"
        elif qr_status == "cv2_missing" and udyam_src_pdf is not None:
            qr_badge = "QR: Unchecked (cv2 missing)"
        elif qr_status == "no_qr" and udyam_src_pdf is not None:
            qr_badge = "QR: None"

        # Check whether Udyam PDF text itself is in the bidder's name (when QR didn't already confirm it)
        if bname and udyam_src_pdf is not None and qr_status != "verified":
            u_clean = _IREPS_SIG_RE.sub("", re.sub(r"<!--.*?-->", "", udyam_src_txt)).strip()
            if len(u_clean) >= 80 and not _firm_name_matches(bname, u_clean):
                qr_badge = f"{qr_badge} ⚠️ PDF Name?" if qr_badge else "⚠️ PDF Name?"

        # Check whether UDIN / Local Content certificate is in favour of the bidder
        lc_name_badge = ""
        if bname and lc_src_pdf is not None:
            lc_clean = _IREPS_SIG_RE.sub("", re.sub(r"<!--.*?-->", "", lc_src_txt)).strip()
            if len(lc_clean) >= 80:
                lc_name_badge = "✅" if _firm_name_matches(bname, lc_clean) else "⚠️ Name?"

        udin_url = ireps_urls.get((bid_id, lc_src_pdf.name), "") if lc_src_pdf else ""
        if not udin_url and lc_src_pdf is not None:
            udin_url = lc_src_pdf.resolve().as_uri()
        udyam_url = ireps_urls.get((bid_id, udyam_src_pdf.name), "") if udyam_src_pdf else ""
        if not udyam_url and udyam_src_pdf is not None:
            udyam_url = udyam_src_pdf.resolve().as_uri()
        emd_url = ireps_urls.get((bid_id, emd_src_pdf.name), "") if emd_src_pdf else ""
        if not emd_url and emd_src_pdf is not None:
            emd_url = emd_src_pdf.resolve().as_uri()
        if emd_src_pdf is None and offer_emd:
            emd_amt = _parse_num(offer_emd["amt"])
            emd_ref = offer_emd["ref"]
            emd_bank_id = offer_emd["bank_id"]
            emd_status = "PAID (IREPS OFFER)"
            if offer_md_path.is_file():
                emd_url = f"bidder_offers/{offer_md_path.name}"
        _eff_pdf_ent = (
            "Micro" if ent_type.startswith("Micro")
            else "Small" if ent_type.startswith("Small")
            else "Medium" if ent_type.startswith("Medium")
            else "?"
        )
        _eff_qr_ent = qr_res.get("enterprise_type", "")
        _med_sts = ""
        _med_det = ""
        if _eff_qr_ent == "Medium" or (not _eff_qr_ent and _eff_pdf_ent == "Medium"):
            _class_hist = _parse_udyam_class_history(udyam_src_txt)
            _med_sts, _med_det = _eval_udyam_medium_retention(_class_hist, closing_dt)
        docs_map[bid_id] = {
            "emd_url": emd_url,
            "emd_pdf_name": emd_src_pdf.name if emd_src_pdf else "",
            "emd_amt": f"{emd_amt:.2f}" if emd_amt > 0 else "",
            "emd_ref": emd_ref,
            "emd_bank_id": emd_bank_id,
            "emd_status": emd_status,
            "emd_offer_mode": emd_offer_mode,
            "emd_offer_date": emd_offer_date,
            "emd_online_declared": "1" if emd_online_declared else "",
            "lc_pct": f"{lc_pct}{lc_date_note}",
            "lc_src_pdf": str(lc_src_pdf) if lc_src_pdf else "",
            "udin": udin,
            "udin_url": udin_url,
            "lc_name_badge": lc_name_badge,
            "udyam": f"{ent_type} / {gender}" if gender != "?" else ent_type,
            "udyam_url": udyam_url,
            "udyam_major_activity": udyam_major_activity,
            "udyam_has_mfg": "1" if udyam_has_mfg else "",
            "udyam_medium_status": _med_sts,
            "udyam_medium_detail": _med_det,
            "qr_badge": qr_badge,
            "qr_status": qr_status,
            "qr_ent_type": _eff_qr_ent,
            "pdf_ent_type": _eff_pdf_ent,
        }
    return docs_map


def _extract_inspection_info_by_bid_id(root: Path, tech_md: str) -> dict[str, dict[str, Any]]:
    """Extract declared Inspection / Works 6-digit PINs and full address per BidId."""
    info_by_bid: dict[str, dict[str, Any]] = defaultdict(lambda: {"pins": [], "addr": ""})

    def _add(bid_id: str, pins: list[str], addr: str = "") -> None:
        for p in pins:
            if p not in info_by_bid[bid_id]["pins"]:
                info_by_bid[bid_id]["pins"].append(p)
        if addr and not info_by_bid[bid_id]["addr"]:
            info_by_bid[bid_id]["addr"] = addr

    # 1. Commercial/Technical Deviation section in ireps_tech_tabulation.md
    cur_bid = ""
    for line in (tech_md or "").splitlines():
        s_line = line.strip()
        if any(stop in s_line for stop in ("All Bidders while submitting", "Performance Statement", "PO to be placed")):
            cur_bid = ""
            continue
        m_hdr = re.match(r"^\|\s*[^|]+?\((\d{6,10})\)\s*$", s_line)
        if m_hdr:
            cur_bid = m_hdr.group(1)
            continue
        low = line.lower()
        if (
            cur_bid
            and ("inspection" in low or "at our works" in low or "ex-works" in low)
            and "95% payment" not in low
        ):
            pins = _PIN_RE.findall(line)
            cells = [re.sub(r"\s+", " ", c).strip() for c in line.split("|") if c.strip()]
            pin_cells = [c for c in cells if _PIN_RE.search(c)]
            best_addr = max(pin_cells, key=len) if pin_cells else ""
            if best_addr:
                best_addr = re.sub(r"^(?:INSPECTION\s+ADDRESS|Place\s+of\s+Inspection)\s*[:-]*\s*", "", best_addr, flags=re.I)
            _add(cur_bid, pins, best_addr)

    # 2. Explicit Place of Inspection PDFs in bidder_docs/
    bidder_dir = root / "bidder_docs"
    cache_dir = root / "_extracted_bidder"
    if bidder_dir.is_dir():
        for bdir in sorted(bidder_dir.iterdir()):
            if not bdir.is_dir() or not bdir.name.isdigit():
                continue
            bid_id = bdir.name
            for pdf in sorted(bdir.glob("*.pdf")):
                if "inspect" in pdf.name.lower() and pdf.stat().st_size <= 10_000_000:
                    txt = _extract_pdf_cached(
                        pdf,
                        cache_dir,
                        bid_id,
                        alt_cache_dirs=(root / "_extracted" / "bidder_docs_cache",),
                    )
                    clean = _IREPS_SIG_RE.sub("", re.sub(r"<!--.*?-->", "", txt))
                    # Drop corporate footer lines containing Tel./CIN/Reason
                    body_lines = [
                        ln.strip()
                        for ln in clean.splitlines()
                        if ln.strip() and not re.search(r"\b(?:Tel\.?:|CIN\s*No|E-?mail:|IREPS-CRIS)\b", ln, re.I)
                    ]
                    body = "\n".join(body_lines)
                    m_blk = re.search(
                        r"(?:PLACE\s+OF\s+INSPECTION[^:]{0,80}:|at\s+our\s+Works)\s*(.{10,220}?\b[1-8]\d{5}\b[^\n]*)",
                        body,
                        re.I | re.S,
                    )
                    if m_blk:
                        snippet = re.sub(r"\s+", " ", m_blk.group(1)).strip(" ,:-")
                        line_start = body.rfind("\n", 0, m_blk.start()) + 1
                        prefix_on_line = body[line_start : m_blk.start()]
                        has_table_bleed = bool(
                            "|" in prefix_on_line
                            or "|" in snippet
                            or re.search(r"\b\d{1,3}\s*years?\b", snippet, re.I)
                        )
                        if has_table_bleed:
                            clean_snippet = ""
                            for m_cl in re.finditer(
                                r"(?:^|\n)\s*((?:WORKS|FACTORY)\s*:\s*[^\n|]{10,220}?\b[1-8]\d{5}\b[^\n|]*)",
                                body,
                                re.I,
                            ):
                                cand = re.sub(r"\s+", " ", m_cl.group(1)).strip(" ,:-")
                                if not re.search(r"\b\d{1,3}\s*years?\b", cand, re.I):
                                    clean_snippet = re.sub(r"^(?:WORKS|FACTORY)\s*:\s*", "", cand, flags=re.I)
                                    break
                            if clean_snippet:
                                _add(bid_id, _PIN_RE.findall(clean_snippet), clean_snippet)
                            else:
                                _add(bid_id, _PIN_RE.findall(snippet))
                        else:
                            _add(bid_id, _PIN_RE.findall(snippet), snippet)
                    else:
                        _add(bid_id, _PIN_RE.findall(body))
    return dict(info_by_bid)


def _extract_inspection_pins_by_bid_id(root: Path, tech_md: str) -> dict[str, list[str]]:
    """Backward-compatible wrapper returning declared Inspection/Works 6-digit PINs per BidId."""
    return {k: v["pins"] for k, v in _extract_inspection_info_by_bid_id(root, tech_md).items()}


def _parse_mse_ownership_map(tech_md: str) -> dict[str, str]:
    """Parse per-BidId MSE / SC-ST / Women status from IREPS tech tabulation."""
    mse_map: dict[str, str] = {}
    if not tech_md or "Bidder's Name / ID" not in tech_md:
        return mse_map
    ind_block = re.split(
        r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied|Bid Security Exemption Declaration|Statutory Variation|Option Clause|Standard Governing|Special Eligibility)\b",
        tech_md.split("Bidder's Name / ID", 1)[1],
        maxsplit=1,
    )[0]
    cur_bid = ""
    cur_parts: list[str] = []

    def _flush() -> None:
        nonlocal cur_bid, cur_parts
        if not cur_bid:
            return
        cols = [c.strip() for c in " ".join(cur_parts).split("|")]
        ind_type = cols[2] if len(cols) > 2 else ""
        is_mse = bool(re.search(r"\bMSE\b", ind_type, re.I) and "non-mse" not in ind_type.lower())
        is_scst = len(cols) > 3 and cols[3].lower().startswith("yes")
        is_women = len(cols) > 4 and cols[4].lower().startswith("yes")
        tags: list[str] = []
        if is_scst:
            tags.append("SC/ST")
        if is_women:
            tags.append("Women")
        base = "MSE" if is_mse else "Non-MSE"
        mse_map[cur_bid] = f"{base} ({'/'.join(tags)})" if tags else base
        cur_bid = ""
        cur_parts = []

    for line in ind_block.splitlines():
        s = line.strip()
        m_id = re.search(r"\[(\d+)\]", s)
        if m_id and s.startswith("|"):
            _flush()
            cur_bid = m_id.group(1)
            cur_parts = [s.lstrip("| ")]
        elif cur_bid and s:
            cur_parts.append(s)
    _flush()
    return mse_map


def _parse_tech_tab_summary(tech_md: str) -> dict[str, Any]:
    """Parse Non-Compliance rows, Deviations, PO placement, GST Officer, Make/Brand, and Payment Mode."""
    empty: dict[str, Any] = {
        "no_rows": [],
        "firm_devs": {},
        "po_placed": {},
        "gst_officer": {},
        "brand_map": {},
        "pay_mode": {},
        "all_firms": {},
    }
    if not tech_md:
        return empty

    no_rows = _collect_non_compliance_rows(tech_md)

    firm_devs: dict[str, list[str]] = defaultdict(list)
    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        dev_block = re.split(
            r"\n\s*\|\s*(?:1\.\s*\|\s*I am aware|Checklist|Performance Statement)\b",
            tech_md[dev_idx:],
            maxsplit=1,
            flags=re.I,
        )[0]
        cur_id = ""
        cur_kind = ""
        for ln in dev_block.splitlines():
            s = ln.strip()
            m_hdr = re.match(r"^\|\s*[^|\n]+?\((\d{6,10})\)\s*$", s)
            if m_hdr:
                cur_id = m_hdr.group(1)
                cur_kind = ""
                continue
            if not cur_id:
                continue
            low = s.lower()
            if "no commercial or technical deviation" in low or "no technical deviation" in low:
                continue
            if "commercial deviation" in low:
                cur_kind = "Comm"
                continue
            if "technical deviation" in low:
                cur_kind = "Tech"
                continue
            if s.startswith("|") and not any(h in s for h in ("Clause No", "Document Name", "Description as per clause")):
                cols = [c.strip() for c in s.split("|") if c.strip()]
                meaningful = [
                    c
                    for c in cols
                    if c.upper() not in ("NO", "NA", "N/A", "NIL", "NO DEVIATION", "NONE", "AS PER TENDER DOCUMENTS", "AS PER TENDER DOCUMENT", "AS PER TENDER")
                ]
                if meaningful:
                    firm_devs[cur_id].append(f"{cur_kind or 'Dev'}: {' / '.join(meaningful)[:90]}")

    po_placed: dict[str, str] = {}
    if "| PO to be placed" in tech_md:
        po_blk = re.split(r"\n\s*\|\s*(?:GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| PO to be placed", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in po_blk.splitlines():
            m_p = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^|]+)", ln.strip())
            if m_p:
                po_placed[m_p.group(1)] = m_p.group(2).strip()

    gst_officer: dict[str, str] = {}
    if "| GST Jurisdictional Assessing Officer" in tech_md:
        gst_blk = re.split(r"\n\s*\|\s*(?:Industry and Ownership|Bidder's Name / ID)\b", tech_md.split("| GST Jurisdictional Assessing Officer", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in gst_blk.splitlines():
            m_g = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*[^|]+\|\s*([^|]+)", ln.strip())
            if m_g:
                gst_officer[m_g.group(1)] = m_g.group(2).strip()[:35]

    brand_map: dict[str, str] = {}
    if "| Make Brand" in tech_md:
        mb_blk = re.split(r"\n\s*\|\s*(?:PO to be placed|GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| Make Brand", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in mb_blk.splitlines():
            m_b = re.match(r"^\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^\n|]+)", ln.strip())
            if m_b:
                brand_map[m_b.group(1)] = m_b.group(2).strip()

    pay_mode: dict[str, str] = {}
    if "| Payment Mode" in tech_md:
        pm_blk = re.split(r"\n\s*\|\s*(?:Bid Security|Statutory Variation)\b", tech_md.split("| Payment Mode", 1)[1], maxsplit=1, flags=re.I)[0]
        cur_pm = ""
        for ln in pm_blk.splitlines():
            s = ln.strip()
            if re.search(r"Bank\s+Transfer|RTGS|NEFT|\bLC\b", s):
                cur_pm = "RTGS/NEFT" if ("RTGS" in s or "NEFT" in s) else s.strip("| ")[:20]
            m_id = re.search(r"\[(\d+)\]", s)
            if m_id and cur_pm:
                pay_mode[m_id.group(1)] = cur_pm

    all_firms: dict[str, str] = {}
    for m_f in re.finditer(r"^\s*\|\s*([^|\n]+?)\s*\[(\d+)\]", tech_md, re.M):
        nm, bid_id = re.sub(r"\s+", " ", m_f.group(1)).strip(), m_f.group(2)
        if not re.match(r"^\d+\s*\|", nm) and bid_id not in all_firms:
            all_firms[bid_id] = _short_firm_name(nm)

    return {
        "no_rows": no_rows,
        "firm_devs": dict(firm_devs),
        "po_placed": po_placed,
        "gst_officer": gst_officer,
        "brand_map": brand_map,
        "pay_mode": pay_mode,
        "all_firms": all_firms,
    }


_ADDR_STOP_WORDS = frozenset({
    "NO", "N0", "SY", "SURVEY", "PLOT", "DOOR", "GATE", "GATA", "HOUSE", "FLAT",
    "BLOCK", "DIST", "DISTT", "DISTRICT", "ROAD", "RD", "KM", "KMS", "UNIT",
    "INDIA", "MANDAL", "VILLAGE", "VILL", "PO", "PS", "PIN", "CODE", "OF", "AT",
    "NEAR", "OPP", "STATE", "AND", "THE", "SECTOR", "SEC", "PHASE", "IND",
    "INDUSTRIAL", "AREA", "ESTATE", "TEHSIL", "TALUK", "STREET", "LANE",
})


def _addr_tokens_match(addr_a: str, addr_b: str) -> bool:
    """Return True when two factory/inspection addresses share enough locality/number tokens to be the same site."""
    def _toks(s: str) -> set[str]:
        raw = re.findall(r"[A-Za-z0-9]+", (s or "").upper())
        return {t for t in raw if len(t) >= 2 and t not in _ADDR_STOP_WORDS}

    ta, tb = _toks(addr_a), _toks(addr_b)
    if not ta or not tb:
        return False
    common = ta & tb
    has_num = any(t.isdigit() for t in common)
    return (has_num and len(common) >= 2) or len(common) >= 3


def _extract_doc_factory_pins(root: Path, bid_id: str, udyam_txt: str = "") -> dict[str, list[str]]:
    """Extract factory/works PINs from Udyam Unit(s) table and cached RDSO approval letters."""
    res: dict[str, list[str]] = {"udyam": [], "rdso": []}
    if udyam_txt:
        m_unit = re.search(
            r"Unit\s*\(\s*s\s*\)\s*Details(.*?)(?:Official\s+address|National\s+Industry|\Z)",
            udyam_txt,
            re.I | re.S,
        )
        if m_unit:
            res["udyam"] = list(dict.fromkeys(_PIN_RE.findall(m_unit.group(1))))

    for cdir in (root / "_extracted_bidder", root / "_extracted" / "bidder_docs_cache"):
        if not cdir.is_dir():
            continue
        for md in sorted(cdir.glob(f"{bid_id}_*.md")):
            if not re.search(r"rdso|girj|approval|cert", md.name, re.I):
                continue
            txt = _read(md)
            if not re.search(r"Research\s+Designs|RDSO|Quality\s+Audit|Vendor\s+Directory", txt, re.I):
                continue
            for m_w in re.finditer(
                r"(?:Works\s+address|Works\s*:|Factory\s+address\s*:|VITPL\s*1|UNIT\s*[- ]?I\b)([^\n]*(?:\n[^\n]*){0,5})",
                txt,
                re.I,
            ):
                for p in _PIN_RE.findall(m_w.group(1)):
                    if p not in res["rdso"]:
                        res["rdso"].append(p)
            if res["rdso"]:
                break
    return res


def _resolve_uvam_details_by_bid_id(root: Path, fin_text: str, nit_text: str = "") -> dict[str, dict[str, str]]:
    """Resolve Approved/Developmental status, status-since date, factory PINs, and IREPS vs UVAM Vendor IDs."""
    tech_html_path = root / "ireps_tech_tabulation.html"
    if not tech_html_path.is_file():
        return {}
    tech_html = tech_html_path.read_text(encoding="utf-8", errors="replace")
    bidder_vids = set(re.findall(r"viewVendordetails\(['\"](\d+)['\"],\s*['\"]([^'\"]+)['\"]\)", tech_html))
    if not bidder_vids:
        return {}

    _, uvam_text = _best_uvam_md(root)
    if not uvam_text:
        return {}

    m_close = re.search(r"Closing\s*Date/Time\s*\|?\s*(\d{2}/\d{2}/\d{4})", fin_text, re.I) or re.search(
        r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", nit_text, re.I
    )
    closing_dt = _safe_strptime(m_close.group(1)) if m_close else None
    uvam_headers = _uvam_header_positions(uvam_text)
    vid_info: dict[str, dict[str, str]] = {}
    uvam_entries: list[tuple[str, dict[str, str], str]] = []
    matches = list(re.finditer(r"\(ID-\s*(\d+)\)", uvam_text))
    for idx, m in enumerate(matches):
        uid = m.group(1).strip()
        cat = _uvam_category_at(uvam_headers, m.start())
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(uvam_text)
        blk = uvam_text[m.end() : min(next_start, m.end() + 900)]
        m_dt = re.search(r"Current\s+status\s+since\s*-\s*(?:before\s+)?(\d{2}/\d{2}/\d{4})", blk, re.I)
        since_date = m_dt.group(1) if m_dt else ""
        changed_after = ""
        if since_date and closing_dt:
            since_dt = _safe_strptime(since_date)
            if since_dt is not None:
                changed_after = "Yes" if since_dt > closing_dt else "No"
        m_regd = re.search(r"Regd\s*Add\.[^\n]+", blk, re.I)
        if m_regd and m_dt:
            fac_seg = blk[m_regd.end() : m_dt.start()]
        elif m_regd:
            fac_seg = blk[m_regd.end() :]
        else:
            fac_seg = blk
        m_stop = re.search(r"(?:Current\s+status\s+since|Capacity\s*\(PA\)|Remarks\s*:|Last\s+Quality\s+Audit|View\s+BoM|M/s\s+)", fac_seg, re.I)
        if m_stop:
            fac_seg = fac_seg[: m_stop.start()]
        fac_pins = list(dict.fromkeys(_PIN_RE.findall(fac_seg)))
        if not fac_pins:
            fac_pins = list(dict.fromkeys(_PIN_RE.findall(blk)))
        fac_addr = re.sub(r"\s+", " ", fac_seg).strip(" \t\r\n,|")
        unit_markers = set(re.findall(r"\bUNIT\s*[- ]?\s*(?:I{1,3}|IV|\d+)\b", fac_seg, re.I))
        multi_unit = "Yes" if (len(unit_markers) >= 2 or len(fac_pins) >= 2) else ""
        allied_sister = ""
        m_allied = re.search(
            r"Allied\s*/?\s*Sister\s+concerns?(?:\s*\(?\s*Updated\s+on\s*[^:)\n]+\)?)?\s*:\s*([^\n]+)",
            blk,
            re.I,
        )
        if m_allied:
            allied_val = re.sub(r"\s+", " ", m_allied.group(1)).strip(" \t\r\n,|.")
            allied_val = re.split(
                r"\s+(?:Last\s+Quality\s+Audit|View\s+BoM)\b", allied_val, maxsplit=1, flags=re.I
            )[0].strip(" ,|.")
            allied_sister = allied_val
        entry = {
            "status": cat,
            "since_date": since_date,
            "changed_after_opening": changed_after,
            "fac_pins": ",".join(fac_pins),
            "fac_addr": fac_addr,
            "multi_unit": multi_unit,
            "allied_sister": allied_sister,
        }
        vid_info[uid] = entry
        prev_end = matches[idx - 1].end() if idx > 0 else 0
        ctx_start = max(prev_end, m.start() - 180)
        uvam_entries.append((uid, entry, uvam_text[ctx_start : m.end()]))

    bid_id_by_name: dict[str, str] = {}
    for m_bid in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        bid_id_by_name[m_bid.group(1).strip().lower()] = m_bid.group(2)

    out: dict[str, dict[str, str]] = {}
    for vid, name in bidder_vids:
        bid_id = bid_id_by_name.get(name.strip().lower())
        if not bid_id:
            continue
        if vid in vid_info:
            out[bid_id] = {**vid_info[vid], "ireps_vid": vid, "uvam_vid": vid}
        else:
            matched_uid = ""
            matched_entry: dict[str, str] = {
                "status": "?",
                "since_date": "",
                "changed_after_opening": "",
                "fac_pins": "",
                "fac_addr": "",
                "multi_unit": "",
                "allied_sister": "",
            }
            for uid, entry, ctx in uvam_entries:
                if _firm_name_matches(name, ctx):
                    matched_uid, matched_entry = uid, entry
                    break
            out[bid_id] = {**matched_entry, "ireps_vid": vid, "uvam_vid": matched_uid}
    return out


def _resolve_uvam_status_by_bid_id(root: Path, fin_text: str) -> dict[str, str]:
    """Resolve Approved/Developmental status per BidId directly from UVAM + ireps_tech_tabulation.html."""
    details = _resolve_uvam_details_by_bid_id(root, fin_text)
    return {bid_id: d["status"] for bid_id, d in details.items() if d.get("status") not in ("", "?")}


def _scan_attached_commercial_deviations(root: Path) -> dict[str, list[tuple[str, str, str, int, str]]]:
    """Scan bidder commercial/offer PDFs in bidder_docs/ for hidden deviations across key clauses.

    Returns {bid_id: [(category, pdf_name, doc_url, page_no, snippet), ...]}.
    """
    bdocs_dir = root / "bidder_docs"
    if not bdocs_dir.is_dir():
        return {}

    skip_pat = re.compile(
        r"(itr|bal\s*sheet|balance|rnote|porbc|icfpo|wrpo|_po\b|\bpo[-_]|supplyrecord|supplyrate|"
        r"performance|credential|rdso|uvam|udyam|uddam|msme|gst|pan|iso|iris|factory|aadhar|"
        r"shilaadhar|neft|mandate|land|cartel|integrity|conflict|hsn|itc|inputtax|bidsec|oemdecl|"
        r"servicenetwork|inspectionadd|certificatea|localcontent|self_decla|delcer|cacert)",
        re.I,
    )
    comm_hint = re.compile(
        r"(commercial|terms|offer|quot|annexure[-_\s]*i\b|deviation|warranty|declaration|undertaking|sd[-_\s]*(?:exempt|waiv)|alternate|conditional|letter|clarif|cover)",
        re.I,
    )
    cat_pats = {
        "for": re.compile(
            r"\b(ex[\s-]*works|ex[\s-]*factory|station\s+of\s+despatch|f\.?o\.?r\.?\s+(?:station|works|noida|kolkata|delhi|mumbai|factory))\b",
            re.I,
        ),
        "delivery": re.compile(
            r"\b(subject\s+to\s+prior\s+sale|delivery\s+(?:period|schedule)\s*(?:shall\s+be|is|:)\s*\d+\s*(?:weeks?|months?)|within\s+\d+\s*weeks?\s+(?:from|of)\s+(?:receipt|po))\b",
            re.I,
        ),
        "payment": re.compile(
            r"\b(100%\s*(?:advance|payment\s+against\s+(?:dispatch|despatch|proforma|pi|invoice))|letter\s+of\s+credit|l/c\s+payment|advance\s+payment)\b",
            re.I,
        ),
        "pvc": re.compile(
            r"\b(prices?\s+(?:are|shall\s+be)\s+variable|pvc\s+(?:is\s+)?applicable|subject\s+to\s+(?:price\s+variation|pvc))\b",
            re.I,
        ),
        "validity": re.compile(
            r"\b(valid(?:ity)?\s*(?:for|is|:)?\s*(?:15|30|45|60|90)\s*days)\b",
            re.I,
        ),
        "inspection": re.compile(
            r"\b(self[\s-]*inspection|waive\s+tpi|no\s+third\s+party\s+inspection)\b",
            re.I,
        ),
        "warranty": re.compile(
            r"\b(warrant(?:y|ee)\s*(?:for|is|:)?\s*(?:12|18|24|36)\s*months)\b",
            re.I,
        ),
        "conditional_rate": re.compile(
            r"\b((?:commercial\s+terms\s*/?\s*rates?|quoted\s+(?:commercial\s+terms\s*/?\s*)?rates?|rates?)\s+(?:shall|will)\s+be\s+revised"
            r"|alternative\s+commercial\s+terms"
            r"|alternate\s+(?:offer|rate)"
            r"|if\s+(?:the\s+)?(?:security\s+deposit|sd)\s+is\s+(?:not\s+waived|insisted))\b",
            re.I,
        ),
    }

    cache_dir = root / "_extracted_bidder"
    ireps_urls = _ireps_doc_url_map(root)
    out: dict[str, list[tuple[str, str, str, int, str]]] = {}

    for bdir in sorted(bdocs_dir.iterdir()):
        if not bdir.is_dir() or not bdir.name.isdigit():
            continue
        bid_id = bdir.name
        hits: list[tuple[str, str, str, int, str]] = []
        for p in sorted(bdir.glob("*.pdf")):
            if skip_pat.search(p.name) or not comm_hint.search(p.name) or p.stat().st_size > 5_000_000:
                continue
            txt = _extract_pdf_cached(
                p,
                cache_dir,
                bid_id,
                alt_cache_dirs=(root / "_extracted" / "bidder_docs_cache",),
            )
            pg = 1
            for line in txt.splitlines():
                m_pg = re.match(r"<!--\s*Page\s+(\d+)\s*-->", line.lstrip())
                if m_pg:
                    pg = int(m_pg.group(1))
                    continue
                low = line.lower()
                has_exception = bool(re.search(r"\b(except|but|however|instead|extra)\b", low))
                if (("no deviation" in low or "as per tender" in low) and not has_exception) or "not ex-works" in low:
                    continue
                for cat, pat in cat_pats.items():
                    if pat.search(line):
                        snip = re.sub(r"\s+", " ", line).strip()[:120]
                        doc_url = ireps_urls.get((bid_id, p.name), "")
                        hits.append((cat, p.name, doc_url, pg, snip))
        if hits:
            out[bid_id] = hits
    return out


def _try_decode_qr_images(img: Any, det: Any) -> list[str]:
    """Return all unique decoded QR strings from an image using zxingcpp then OpenCV."""
    if img is None:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        s = val.strip() if val else ""
        if s and s not in seen:
            seen.add(s)
            found.append(s)

    try:
        import zxingcpp  # type: ignore

        for b in (zxingcpp.Binarizer.LocalAverage, zxingcpp.Binarizer.GlobalHistogram):
            res = zxingcpp.read_barcodes(
                img,
                formats=zxingcpp.BarcodeFormat.QRCode,
                try_rotate=True,
                try_downscale=True,
                try_invert=True,
                binarizer=b,
            )
            for r in res:
                if r.text:
                    _add(r.text)
    except (ImportError, RuntimeError, ValueError, TypeError) as exc:
        _logger.debug("zxingcpp QR decode failed: %s", exc)

    cv2_errs: tuple[type[BaseException], ...] = (RuntimeError, ValueError, TypeError)
    try:
        import cv2

        cv2_errs = (cv2.error, RuntimeError, ValueError, TypeError)
    except ImportError:
        pass

    try:
        val, _, _ = det.detectAndDecode(img)
        if val:
            _add(val)
    except cv2_errs as exc:
        _logger.debug("OpenCV detectAndDecode QR failed: %s", exc)
    try:
        ok, vals, _, _ = det.detectAndDecodeMulti(img)
        if ok:
            for v in vals:
                if v:
                    _add(v)
    except cv2_errs as exc:
        _logger.debug("OpenCV detectAndDecodeMulti QR failed: %s", exc)
    return found


def _try_decode_qr_image(img: Any, det: Any) -> str:
    """Try zxingcpp (if installed) then OpenCV QRCodeDetector on an image."""
    vals = _try_decode_qr_images(img, det)
    return vals[0] if vals else ""


_DEFAULT_TRY_DECODE_QR_IMAGE = _try_decode_qr_image


def _decode_qr_candidates(img: Any, det: Any) -> list[str]:
    """Decode all QR strings from an image, honoring monkeypatches on _try_decode_qr_image."""
    if _try_decode_qr_image is _DEFAULT_TRY_DECODE_QR_IMAGE:
        return _try_decode_qr_images(img, det)
    val = _try_decode_qr_image(img, det)
    if isinstance(val, (list, tuple)):
        return [str(v).strip() for v in val if v and str(v).strip()]
    return [val.strip()] if isinstance(val, str) and val.strip() else []


def _uvam_pdf_url(root: Path) -> str:
    """Resolve the direct IREPS (or local file://) URL for the active UVAM Vendor Directory PDF/HTML."""
    uvam_md_path, _ = _best_uvam_md(root)
    if uvam_md_path is None:
        return ""
    if uvam_md_path.name.startswith("uvam_directory_"):
        pdf_cand = root / f"{uvam_md_path.stem}.pdf"
        if pdf_cand.is_file():
            return pdf_cand.resolve().as_uri()
        html_cand = root / f"{uvam_md_path.stem}.html"
        if html_cand.is_file():
            return html_cand.resolve().as_uri()
        return uvam_md_path.resolve().as_uri()
    if "_" not in uvam_md_path.stem:
        return ""
    src_bid, src_stem = uvam_md_path.stem.split("_", 1)
    pdf_name = f"{src_stem}.pdf"
    ireps_url = _ireps_doc_url_map(root).get((src_bid, pdf_name), "")
    if ireps_url:
        return ireps_url
    local_pdf = root / "bidder_docs" / src_bid / pdf_name
    return local_pdf.resolve().as_uri() if local_pdf.is_file() else ""


def _verify_udyam_qr_cached(
    pdf_path: Path,
    cache_dir: Path,
    bid_id: str,
    pdf_udyam_no: str = "",
    hint_text: str = "",
) -> dict[str, str]:
    """Decode Udyam QR code, enforce official udyamregistration.gov.in host, and verify live."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    qcache = cache_dir / f"{bid_id}_{pdf_path.stem}.qr.json"
    try:
        st_info = pdf_path.stat()
        pdf_meta: dict[str, Any] = {"pdf_mtime_ns": st_info.st_mtime_ns, "pdf_size": st_info.st_size}
    except OSError:
        pdf_meta = {}

    if qcache.is_file():
        try:
            data = json.loads(qcache.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("QR cache root is not a JSON object")
            meta_matches = True
            if pdf_meta and ("pdf_mtime_ns" in data or "pdf_size" in data):
                meta_matches = (
                    data.get("pdf_mtime_ns") == pdf_meta["pdf_mtime_ns"]
                    and data.get("pdf_size") == pdf_meta["pdf_size"]
                )
            st = data.get("status")
            qr_cached_url = str(data.get("qr_url", "")).strip().lower()
            not_found_fresh = False
            if st == "not_found":
                cached_at = data.get("cached_at")
                if cached_at is not None:
                    try:
                        not_found_fresh = (time.time() - float(cached_at)) < _NOT_FOUND_TTL_SECS
                    except (TypeError, ValueError):
                        not_found_fresh = False
            if meta_matches and (
                st in ("verified", "mismatch")
                or (st == "not_found" and not_found_fresh)
                or (st == "non_official" and qr_cached_url.startswith(("http://", "https://")))
                or (st == "no_qr" and data.get("decoder_v") == 3)
            ):
                if data.get("status") in ("verified", "mismatch") and pdf_udyam_no and data.get("udyam_no"):
                    data["status"] = (
                        "verified" if data["udyam_no"].upper() == pdf_udyam_no.upper() else "mismatch"
                    )
                return data
        except (OSError, ValueError) as exc:
            _logger.warning("Corrupt QR cache %s: %s", qcache, exc)

    qr_url = _decode_pdf_qr_url(pdf_path, hint_text=hint_text)
    if qr_url == "__CV2_MISSING__":
        return {"status": "cv2_missing", "qr_url": ""}
    if not qr_url:
        res = {"status": "no_qr", "qr_url": "", "decoder_v": 3, **pdf_meta}
        _write_json_atomic(qcache, res)
        return res

    parsed = urlparse(qr_url)
    ok_url, bad_host = _validate_official_udyam_url(qr_url)
    if not ok_url or not parsed.path.lower().startswith("/verifyudyambarcode.aspx"):
        res = {"status": "non_official", "host": bad_host, "qr_url": qr_url, **pdf_meta}
        _write_json_atomic(qcache, res)
        return res

    try:
        req = urllib.request.Request(
            qr_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
            },
        )
        opener = urllib.request.build_opener(_UdyamRedirectHandler())
        with opener.open(req, timeout=8) as resp:
            ok_final, final_host = _validate_official_udyam_url(resp.geturl())
            if not ok_final:
                res = {"status": "non_official", "host": final_host, "qr_url": qr_url, **pdf_meta}
                _write_json_atomic(qcache, res)
                return res
            raw_html = resp.read(2_000_000).decode("utf-8", errors="replace")
    except _BlockedRedirectError as exc:
        res = {"status": "non_official", "host": exc.host, "qr_url": qr_url, **pdf_meta}
        _write_json_atomic(qcache, res)
        return res
    except (OSError, ValueError, http.client.HTTPException) as exc:
        _logger.warning("Udyam QR live verification failed for %s: %s", qr_url, exc)
        return {"status": "offline", "qr_url": qr_url}

    fields: dict[str, str] = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw_html, re.S | re.I):
        cells = [
            re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", td))).strip()
            for td in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S | re.I)
        ]
        if len(cells) >= 2 and cells[0]:
            norm_k = re.sub(r"[^a-z0-9]+", " ", cells[0].lower()).strip()
            if norm_k:
                fields[norm_k] = cells[1]

    live_udyam = fields.get("udyam registration no", "").strip().upper()
    live_ent = fields.get("type of enterprise", "").strip()
    m_ent = re.search(r"\b(MICRO|SMALL|MEDIUM)\b", live_ent, re.I)
    live_ent_short = m_ent.group(1).title() if m_ent else ""
    live_act = fields.get("major activity", "").strip()
    live_gen = fields.get("gender of entrepreneur", "").strip().title()
    if not live_udyam:
        status = "not_found"
    elif pdf_udyam_no and live_udyam != pdf_udyam_no.upper():
        status = "mismatch"
    else:
        status = "verified"

    res = {
        "status": status,
        "qr_url": qr_url,
        "udyam_no": live_udyam,
        "enterprise_name": fields.get("name of enterprise", "").strip(),
        "enterprise_type": live_ent_short,
        "major_activity": live_act,
        "gender": live_gen if live_gen in ("Male", "Female") else "",
        "cached_at": time.time(),
        **pdf_meta,
    }
    _write_json_atomic(qcache, res)
    return res

