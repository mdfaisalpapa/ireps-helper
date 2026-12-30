"""eOffice, Quantity Review, Zonal POs, Rate Justification, and Risk checks."""


from __future__ import annotations

import difflib
import ipaddress
import json
import math
import re
import statistics
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pymupdf
import pytesseract
from PIL import Image

from tender_audit.checks_bidder_docs import (
    _best_uvam_md,
    _resolve_uvam_status_by_bid_id,
)
from tender_audit.checks_common import (
    _bidder_cache_dirs,
    _clean_nit_text,
    _extract_nit_pl,
    _find_eoffice_correspondence_pdf,
    _find_file,
    _fmt_rate,
    _format_multi_items,
    _load_zonal_pos_cache,
    _parse_num,
    _read,
)
from tender_audit.logging_utils import get_logger

logger = get_logger(__name__)

_NIT_SPEC_RE = re.compile(
    r"\b(?:SPEC\.?\s*NO\.?\s*[:\-]?\s*[A-Z0-9./-]+\d|RDSO/[^\s,;)]+/\d{3,5})",
    re.I,
)
_IREPS_FETCHED_MARKER = "<!-- ireps_fetched -->"
_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_GENERIC_DSC_ORGS = frozenset(
    {"PERSONAL", "INDIVIDUAL", "SELF", "NA", "N/A", "NOT APPLICABLE", "NONE", "NIL"}
)
_DSC_CA_ORG_RE = re.compile(
    r"(?:VERASYS|EMUDHRA|SIFY|CAPRICORN|PANTAGON|SIGNX|\(N\)CODE|"
    r"\b(?:NCODE|GNFC|IDSIGN|SAFESCRYPT|XTRATRUST|PRODIGISIGN|VSIGN|CARESIGN|TCS|NIC|CDAC|IDRBT|NSDL)\b)",
    re.I,
)
_GENERIC_PDF_CREATOR_RE = re.compile(
    r"(?:Chrome|Chromium|Edge|Firefox|Safari|Mozilla|wkhtmltopdf|Skia/PDF|Quartz\s+PDFContext|"
    r"Microsoft.*?(?:Word|Excel|Print)|Print\s+to\s+PDF|LibreOffice|OpenOffice|"
    r"iText|TCPDF|FPDF|ReportLab|PDFium|JasperReports|"
    r"iLovePDF|Smallpdf|Sejda|DocuSign|Adobe\s+PDF\s+Library|"
    r"\b(?:IREPS|eOffice|Udyam|NIC)\b|GST\s+Portal)",
    re.I,
)


def _quote_url_path(path_str: str) -> str:
    """URL-encode a filename or relative path while preserving '/' separators."""
    return quote(path_str, safe="/")


def _resolve_corr_pdf_page(corr_doc: Any, rec_no: str, p_start: int, has_cover_offset: int) -> int:
    """Resolve exact 1-based PDF page in correspondence PDF using full rec_no with word boundaries."""
    if not corr_doc or len(corr_doc) == 0:
        return max(1, p_start + has_cover_offset)
    n_pg = len(corr_doc)
    default_pg = min(n_pg, max(1, p_start + has_cover_offset))
    rec_clean = rec_no.strip()
    if rec_clean:
        pat = re.compile(rf"(?<!\w){re.escape(rec_clean)}(?!\w)")
        start_idx = max(0, min(n_pg - 1, p_start - 1 + has_cover_offset))
        end_idx = min(n_pg, start_idx + 6)
        for cand_idx in range(start_idx, end_idx):
            if pat.search(corr_doc[cand_idx].get_text("text") or ""):
                return cand_idx + 1
    return default_pg


def _parse_pvc_status(txt: str) -> str:
    """Parse PVC applicability from PO text, checking negative phrasing before positive."""
    lbl = r"(?:PVC|Price\s+Variation\s+Clause)"
    m_pvc = re.search(rf"\b{lbl}\s*[:|=\-]?\s*(NOT\s+APPLICABLE|N/?A|NO(?!\s+deviation)|APPLICABLE|YES)\b", txt, re.I)
    if m_pvc:
        raw = re.sub(r"\s+", " ", m_pvc.group(1)).strip().upper()
        return "NOT APPLICABLE" if raw in ("NOT APPLICABLE", "N/A", "NO") else "APPLICABLE"
    if re.search(
        rf"\b{lbl}\b[^\n]{{0,30}}\b(?:not\s+applicable|n/?a|no\b(?!\s+deviation))\b|\b(?:no|without)\s+{lbl}\b",
        txt,
        re.I,
    ):
        return "NOT APPLICABLE"
    if re.search(rf"\b{lbl}\b(?:\s+(?:MODFN|FORMULA|BASE))?|New\s+PVC\s+applicable", txt, re.I):
        return "APPLICABLE"
    return "?"


def _check_freight_outliers(fin_text: str) -> list[str]:
    """Flag bidders quoting separate Freight > 2x the peer median (when >= 4 non-zero quotes exist)."""
    if not fin_text:
        return []
    fr_by_bid: dict[str, tuple[str, float]] = {}
    for m in re.finditer(
        r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*Freight-\s*Rs\.?\s*([\d,.]+)",
        fin_text,
        re.I,
    ):
        bname = re.sub(r"\s+", " ", m.group(1)).split("-")[0].strip()
        bid_id = m.group(2)
        fr_val = _parse_num(m.group(3))
        if fr_val > 0 and (bid_id not in fr_by_bid or fr_val > fr_by_bid[bid_id][1]):
            fr_by_bid[bid_id] = (bname, fr_val)
    if len(fr_by_bid) < 4:
        return []
    vals = [v for _, v in fr_by_bid.values()]
    med = statistics.median(vals)
    if med <= 0:
        return []
    outliers = [
        (bid, nm, v)
        for bid, (nm, v) in sorted(fr_by_bid.items(), key=lambda kv: -kv[1][1])
        if v > 2.0 * med and (v - med) > 0.5
    ]
    if not outliers:
        return [
            f"- **Freight Outlier Check**: **PASS** — `{len(fr_by_bid)}` non-zero freight quotes within `2×` peer median (`Rs.{_fmt_rate(med)}`/unit)"
        ]
    out_items = [f"`{nm}` (`{bid}`): `Rs.{_fmt_rate(v)}` (`{v / med:.1f}×` median)" for bid, nm, v in outliers[:6]]
    return [
        f"- **Freight Outlier Check**: **⚠️ {len(outliers)} OUTLIER(S)** vs. peer median `Rs.{_fmt_rate(med)}`/unit (`{len(fr_by_bid)}` non-zero quotes): "
        + ", ".join(out_items)
    ]


def _check_fin_tab_arithmetic(fin_text: str) -> str | None:
    """Verify Financial Tabulation line-item TUR and All-Incl Value arithmetic."""
    math_rows = 0
    math_errs: list[str] = []
    for m_row in re.finditer(
        r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*"
        r"Basic\s*Rate-\s*Rs\.?([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d.]+)%,\s*"
        r"Packing\s*Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)[,]?\s*"
        r"Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)",
        fin_text,
        re.I,
    ):
        math_rows += 1
        rk, bid_id = m_row.group(1), m_row.group(2)
        qty = _parse_num(m_row.group(3))
        basic = _parse_num(m_row.group(4))
        disc = float(m_row.group(5))
        pkg = _parse_num(m_row.group(6))
        fwd = _parse_num(m_row.group(7))
        fr = _parse_num(m_row.group(8))
        gst = float(m_row.group(9))
        tur = _parse_num(m_row.group(10))
        all_incl_v = _parse_num(m_row.group(11))
        calc_tur = (basic * (1.0 - disc / 100.0) + pkg + fwd + fr) * (1.0 + gst / 100.0)
        if abs(calc_tur - tur) > max(0.02, 0.0005 * tur):
            math_errs.append(f"{rk} (`{bid_id}`): calc TUR `{_fmt_rate(calc_tur)}` != `{_fmt_rate(tur)}`")
        if all_incl_v > 0 and abs(tur * qty - all_incl_v) > max(1.0, 0.0005 * all_incl_v):
            math_errs.append(f"{rk} (`{bid_id}`): TUR*Qty `{tur*qty:,.2f}` != All-Incl `{all_incl_v:,.2f}`")
    if not math_rows:
        return None
    if math_errs:
        return f"- **Financial Tabulation Math Check**: **⚠️ {len(math_errs)} MISMATCH(ES)** — {'; '.join(math_errs[:4])}"
    return f"- **Financial Tabulation Math Check**: **PASS — All `{math_rows}/{math_rows}` bidder rows verified (TUR & All-Incl Value)**"


def _parse_pdf_date_aware(cdate: str) -> datetime | None:
    """Parse PDF creationDate with explicit timezone offset; return None for timezone-naive dates."""
    m_dt = re.search(r"D:(\d{14})(?:([Z+\-])(?:(\d{2})'?(\d{2})'?)?)?", cdate)
    if not m_dt:
        return None
    tz_sign = m_dt.group(2)
    if not tz_sign:
        return None
    try:
        dt = datetime.strptime(m_dt.group(1), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    if tz_sign == "Z":
        return dt.replace(tzinfo=timezone.utc)
    hh = int(m_dt.group(3) or "0")
    mm = int(m_dt.group(4) or "0")
    if hh > 23 or mm > 59:
        return None
    delta = timedelta(hours=hh, minutes=mm) * (1 if tz_sign == "+" else -1)
    return dt.replace(tzinfo=timezone(delta)).astimezone(timezone.utc)


def _compute_sr_security_deposit(contract_value: float) -> dict[str, Any]:
    """Compute statutory Southern Railway Security Deposit per Part A Para 10.0(A)(a), 10.2, 10.2.1."""
    if contract_value <= 2_500_000:
        return {
            "sd_amount": 0,
            "slab": "Exempt (<= Rs. 25L, Para 10.0(A)(a))",
            "capped": False,
            "uncapped_5pct": 0,
        }
    raw_5pct = math.ceil(0.05 * contract_value / 10) * 10
    if contract_value <= 500_000_000:
        capped = raw_5pct > 5_000_000
        return {
            "sd_amount": min(raw_5pct, 5_000_000),
            "slab": "5% capped at Rs. 50L (Para 10.2)",
            "capped": capped,
            "uncapped_5pct": raw_5pct,
        }
    return {
        "sd_amount": 10_000_000,
        "slab": "Rs. 1 Cr fixed (Para 10.2)",
        "capped": True,
        "uncapped_5pct": raw_5pct,
    }



def _fetch_ireps_po_and_mas_text(
    root: Path,
    po_no: str,
    *,
    rly_code: str | None = None,
    po_date: str | None = None,
    ma_ids: list[str] | None = None,
    fallback_probe_zones: bool = False,
) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]]]:
    """Fetch & cache an IREPS PO PDF (and any cited Modification Advice PDFs) and return combined text + parsed metadata."""
    from tender_audit import ireps_po

    cache_dir = root / "_ireps_po_cache"
    res = ireps_po.download_po_pdf(
        po_no,
        cache_dir=cache_dir,
        rly_code=rly_code,
        po_date=po_date,
        fallback_probe_zones=fallback_probe_zones,
    )
    if res.get("status") not in ("downloaded", "cached") or not res.get("path"):
        return "", None, []

    po_txt, _ = ireps_po.extract_pdf_text_with_ocr(res["path"], max_pages=4)
    parsed_po = ireps_po.parse_po_pdf_text(po_txt)
    parsed_po["_url"] = res.get("url", "")
    parsed_po["_year"] = res.get("year")
    parsed_po["_rly_code"] = res.get("rly_code", "")

    parts = [po_txt] if po_txt else []
    parsed_mas: list[dict[str, Any]] = []
    seen_mas: set[str] = set()
    for raw_ma in ma_ids or []:
        ma_clean = ireps_po._normalize_ma_id(raw_ma)
        if not ma_clean or ma_clean in seen_mas:
            continue
        seen_mas.add(ma_clean)
        ma_res = ireps_po.download_ma_pdf(
            po_no,
            ma_clean,
            cache_dir=cache_dir,
            year=res.get("year"),
            rly_code=res.get("rly_code") or rly_code,
            po_date=po_date,
            fallback_probe_zones=fallback_probe_zones,
        )
        if ma_res.get("status") in ("downloaded", "cached"):
            ma_txt = ma_res.get("text", "")
            if ma_txt:
                parts.append(f"--- MODIFICATION ADVICE {ma_clean} ---\n{ma_txt}")
            parsed_mas.append(ma_res.get("parsed") or {"ma_id": ma_clean})

    return "\n".join(parts), parsed_po, parsed_mas


def _extract_po_and_poview_refs(text: str) -> tuple[list[str], list[str]]:
    """Extract 12-16 digit PO numbers and POVIEW URLs from surrounding text."""
    if not text:
        return [], []
    po_nos = list(dict.fromkeys(re.findall(r"\b(\d{12,16})\b", text)))
    poview_urls = list(
        dict.fromkeys(
            m.group(0).strip()
            for m in re.finditer(r"https?://[^\s<>'\"]+poview[^\s<>'\"]*", text, re.I)
        )
    )
    return po_nos, poview_urls


def _resolve_entry_via_ireps(
    root: Path,
    subj: str,
    txt: str,
    *,
    fallback_probe_zones: bool = True,
) -> tuple[str, str]:
    """Resolve PO/MA/POVIEW references via ireps_po and return (combined_text, ireps_url)."""
    from tender_audit import ireps_po

    combined_src = "\n".join(part for part in (subj, txt) if part)
    po_nos, poview_urls = _extract_po_and_poview_refs(combined_src)
    m_rly_hdr = re.match(r"^(WR|NWR|SECR|SER|SWR|ECoR|WCR|NR|NER|CR|ER|SCR|ECR|NFR|NCR|SR|SRLY)\b", subj, re.I)
    rly_hint = m_rly_hdr.group(1) if m_rly_hdr else None
    m_dt_hdr = re.search(r"dated\s*(\d{2}[-./](?:[A-Za-z]{3}|\d{2})[-./]\d{2,4})", combined_src, re.I)
    dt_hint = m_dt_hdr.group(1) if m_dt_hdr else None

    extra_parts: list[str] = []
    first_url = ""
    seen_pos: set[str] = set()

    for pv_url in poview_urls:
        try:
            pv = ireps_po.fetch_poview(pv_url)
        except (OSError, urllib.error.URLError, ValueError, RuntimeError) as exc:
            logger.warning("Failed to fetch poview %s: %s", pv_url, exc)
            continue
        pv_po = (pv.get("po_no") or "").strip()
        pv_rly = pv.get("rly_code") or rly_hint
        pv_dt = pv.get("po_date") or dt_hint
        pv_ma_ids = [m.get("ma_id") for m in (pv.get("mas") or []) if m.get("ma_id")]
        if pv_po:
            if pv_po not in po_nos:
                po_nos.append(pv_po)
            seen_pos.add(pv_po)
            ireps_txt, parsed_ireps, _ = _fetch_ireps_po_and_mas_text(
                root,
                pv_po,
                rly_code=pv_rly,
                po_date=pv_dt,
                ma_ids=pv_ma_ids,
                fallback_probe_zones=fallback_probe_zones,
            )
            if ireps_txt:
                extra_parts.append(ireps_txt)
            if not first_url and parsed_ireps:
                first_url = parsed_ireps.get("_url") or pv.get("po_url") or ""

    for po_no in po_nos:
        if po_no in seen_pos:
            continue
        seen_pos.add(po_no)
        ma_hints = _extract_ma_ids_for_po(combined_src, po_no)
        ireps_txt, parsed_ireps, _ = _fetch_ireps_po_and_mas_text(
            root,
            po_no,
            rly_code=rly_hint,
            po_date=dt_hint,
            ma_ids=ma_hints,
            fallback_probe_zones=fallback_probe_zones,
        )
        if ireps_txt:
            extra_parts.append(ireps_txt)
        if not first_url and parsed_ireps:
            first_url = parsed_ireps.get("_url", "")

    return "\n".join(p for p in extra_parts if p).strip(), first_url


def _extract_ma_ids_for_po(text: str, po_no: str) -> list[str]:
    """Extract 4-6 digit Modification Advice IDs scoped specifically to `po_no`."""
    if not text or not po_no:
        return []
    found: list[str] = []
    for m_pair in re.finditer(rf"{re.escape(po_no)}_(\d{{4,6}})\b", text):
        found.append(m_pair.group(1))
    ma_re = re.compile(r"\bM\.?A\.?\s*(?:No\.?|ID)?\s*[:.-]?\s*(?:\d{12,16}_)?(\d{4,6})\b", re.I)
    po_matches = list(re.finditer(rf"\b{re.escape(po_no)}\b", text))
    other_pos = [m for m in re.finditer(r"\b(\d{12,16})\b", text) if m.group(1) != po_no]
    if po_matches:
        for pm in po_matches:
            win_end = min(len(text), pm.end() + 300)
            for op in other_pos:
                if op.start() >= pm.end() and op.start() < win_end:
                    win_end = op.start()
                    break
            seg = text[pm.start():win_end]
            for m_ma in ma_re.finditer(seg):
                prefix = seg[max(0, m_ma.start() - 20):m_ma.end()]
                m_own = re.search(r"(\d{12,16})_\d{4,6}\b", prefix)
                if m_own and m_own.group(1) != po_no:
                    continue
                found.append(m_ma.group(1))
    elif not other_pos:
        for m_ma in ma_re.finditer(text):
            found.append(m_ma.group(1))
    return list(dict.fromkeys(found))


def _extract_item_geometry_tokens(text: str) -> tuple[set[str], set[str]]:
    """Extract normalized pad/item thickness tokens and RDSO drawing numbers from text."""
    if not text:
        return set(), set()
    thicknesses: set[str] = set()
    for m_th in re.finditer(r"\b(\d+(?:\.\d+)?)\s*[-\s]*mm\b", text, re.I):
        val = m_th.group(1)
        if "." in val:
            val = val.rstrip("0").rstrip(".")
        val = val.lstrip("0") or "0"
        if val.startswith("."):
            val = "0" + val
        thicknesses.add(f"{val}mm")
    drawings: set[str] = set()
    for m_drw in re.finditer(r"\b(?:RDSO[/\s-]*)?(?:DRW|DRG|DRAWING)\s*(?:NO\.?\s*)?[:\-]?\s*(T-\d{3,5}(?:[A-Z0-9-]*)?)\b", text, re.I):
        drw = re.sub(r"\s+", "", m_drw.group(1).upper())
        drawings.add(drw)
    return thicknesses, drawings


def _is_item_match_consistent(
    base_same_item: bool,
    nit_text: str,
    po_text: str,
) -> bool:
    """Verify item match and reject mismatches in thickness or RDSO drawing number."""
    if not base_same_item:
        return False
    nit_th, nit_drw = _extract_item_geometry_tokens(nit_text)
    po_th, po_drw = _extract_item_geometry_tokens(po_text)
    if nit_th and po_th and not (nit_th & po_th):
        return False
    if nit_drw and po_drw and not (nit_drw & po_drw):
        return False
    return True


def _strip_eoffice_stamp(text: str) -> str:
    """Strip eOffice running footers and digital signature stamps before native-text length checks."""
    cleaned = re.sub(
        r"Digitally\s+signed\s+by[\s\S]{0,240}?Signature\s+Not\s+Verified",
        " ",
        text,
        flags=re.I,
    )
    cleaned = re.sub(r"File\s+No\.?\s+[^\n]+", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"Receipt\s+No\.?\s*:[^\n]+", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"Generated\s+from\s+eOffice\s+by[^\n]+", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"(?m)^\s*\d{1,5}\s*$", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _analyse_zonal_po_references(
    root: Path,
    corr_pdf: Path | None,
    corr_entries: list[tuple[str, str, str, str]],
    has_cover_offset: int,
    nit_text: str = "",
    fin_text: str = "",
) -> tuple[tuple[str, str, str] | None, list[str]]:
    """OCR & compare Zonal Railway reference POs in eOffice (with IREPS PO/MA fallback) against current tender item, PVC, FOR & L1/Approved rates."""
    po_entries = [
        (rec, subj, pgs)
        for rec, subj, _, pgs in corr_entries
        if re.search(r"^(?:WR|NWR|SECR|SER|SWR|ECoR|WCR|NR|NER|CR|ER|SCR|ECR|NFR|NCR|SR|SRLY)\s+(?:REFERENCE\s+)?PO\b", subj, re.I)
    ]
    if not po_entries:
        return None, []

    cache_path = root / "_extracted" / "zonal_pos_cache.json"
    cache = _load_zonal_pos_cache(root)

    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pl = _extract_nit_pl(plain_nit)
    m_uvam = re.search(r"(?:Item\s*Id|RDSO\s*Item\s*ID)\s*[:-]+\s*(\d{5,9})", plain_nit, re.I)
    nit_uvam = m_uvam.group(1) if m_uvam else ""
    m_spec = _NIT_SPEC_RE.search(plain_nit)
    nit_spec_tok = m_spec.group(0).lower() if m_spec else ""
    nit_pvc = bool(
        re.search(
            r"Price\s*Variation\s*Clause\s*\(PVC\)\s*\|\s*Yes|Price\s*Variation\s*Clause\s+is\s+applicable|PVC\s+formula|No deviation from the Price Variation Clause",
            plain_nit,
            re.I,
        )
    )

    # Extract current L1 All-Incl Unit Rate (TUR) from fin_text
    l1_tur = 0.0
    if fin_text:
        tur_vals = [_parse_num(m) for m in re.findall(r"\d+(?:\.\d+)?%\s*\|\s*([\d,]+\.\d{2,4})\s*\|", fin_text)]
        tur_vals = [v for v in tur_vals if v > 0]
        if tur_vals:
            l1_tur = min(tur_vals)

    corr_doc = None
    dirty_cache = False
    parsed_pos: list[dict[str, Any]] = []

    has_corr_file = bool(corr_pdf and corr_pdf.is_file())
    try:
        for rec, subj, pgs in po_entries:
            p_start = int(pgs.split("-")[0])
            p_end = int(pgs.split("-")[-1])
            ckey = f"{p_start}-{p_end}"
            txt = cache.get(ckey, "")
            pdf_s = max(1, p_start + has_cover_offset)
            if not txt and has_corr_file:
                if corr_doc is None:
                    corr_doc = pymupdf.open(corr_pdf)
                pdf_s = _resolve_corr_pdf_page(corr_doc, rec, p_start, has_cover_offset)
                if len(corr_doc) > 0:
                    pdf_e = min(len(corr_doc), pdf_s + min(2, p_end - p_start))
                    parts: list[str] = []
                    for pno in range(pdf_s, pdf_e + 1):
                        native_txt = (corr_doc[pno - 1].get_text("text") or "").strip()
                        meaningful_txt = _strip_eoffice_stamp(native_txt)
                        if len(meaningful_txt) >= 80:
                            parts.append(native_txt)
                        else:
                            pix = corr_doc[pno - 1].get_pixmap(dpi=180)
                            img = Image.frombytes("RGBA" if pix.alpha else "RGB", [pix.width, pix.height], pix.samples)
                            ocr_txt = (pytesseract.image_to_string(img) or "").strip()
                            parts.append(ocr_txt or native_txt)
                    txt = "\n".join(parts)
                    cache[ckey] = txt
                    dirty_cache = True
            elif has_corr_file:
                if corr_doc is None:
                    corr_doc = pymupdf.open(corr_pdf)
                pdf_s = _resolve_corr_pdf_page(corr_doc, rec, p_start, has_cover_offset)

            po_nos_found, poview_found = _extract_po_and_poview_refs(f"{subj}\n{txt}")
            m_po_no = re.search(r"\b(\d{12,16})\b", f"{subj} {txt}")
            ma_hints = _extract_ma_ids_for_po(f"{subj}\n{txt}", m_po_no.group(1)) if m_po_no else []

            ireps_url = ""
            already_fetched = _IREPS_FETCHED_MARKER in txt
            if not already_fetched and (po_nos_found or poview_found) and (not txt or ma_hints or poview_found or not re.search(r"Total\s*Order\s*Value|Basic\s*Rate", txt, re.I)):
                ireps_txt, ireps_url = _resolve_entry_via_ireps(
                    root,
                    subj,
                    txt,
                    fallback_probe_zones=True,
                )
                if ireps_txt:
                    if ireps_txt.strip() not in txt:
                        txt = f"{txt}\n{ireps_txt}\n{_IREPS_FETCHED_MARKER}".strip() if txt else f"{ireps_txt}\n{_IREPS_FETCHED_MARKER}"
                    else:
                        txt = f"{txt}\n{_IREPS_FETCHED_MARKER}".strip()
                    cache[ckey] = txt
                    dirty_cache = True

            if not txt:
                continue
            if re.search(r"MA\s+DETAILS|MODIFICATION\s+ADVICE|Purchase\s+Order\s+List|VENDOR\s+PERFORMANCE", txt, re.I) and not re.search(r"Total\s*Order\s*Value|Basic\s*Rate", txt, re.I):
                continue
            # Skip non-PO tender/NIT documents or pure eOffice footer/signature stamps
            if re.search(r"invites\s+E-?Tenders\s+against\s+Tender\s+No", txt, re.I) and not re.search(r"Total\s*Order\s*Value|Basic\s*Rate", txt, re.I):
                continue
            if not _strip_eoffice_stamp(txt):
                continue
            pdf_pg = pdf_s
            m_val = re.search(r"Total\s*Order\s*Value\s*:\s*Rs\.?\s*([\d,]+\.\d{2})", txt, re.I)
            m_qty = re.search(r"(?:Item\s*Qty|Total\s*Qty|Quantity)\s*[:|]?\s*([\d,]+(?:\.\d+)?)\s*Nos?", txt, re.I)
            m_basic = re.search(r"(?:Basic\s*Rate|Unit\s*Rate|Rate)\s*[:|]?\s*Rs\.?\s*([\d,]+(?:\.\d{1,4})?)", txt, re.I)
            m_gst = re.search(r"GST\s*@?\s*(\d{1,2})\s*%", txt, re.I)
            m_for = re.search(r"(F\.?O\.?R\.?\s*Destination|free\s+of\s+incidental\s+charges|Ex[\s-]*Works)", txt, re.I)
            m_insp = re.search(r"Inspection\s*agency\s*:\s*([^\n]+)", txt, re.I)
            m_pl_po = re.search(r"PL\s*No\s*[:|]\s*(\d{8,12})", txt, re.I)

            same_item = _is_item_match_consistent(
                bool(
                    (nit_pl and m_pl_po and m_pl_po.group(1) == nit_pl)
                    or (nit_pl and nit_pl in txt)
                    or (nit_uvam and nit_uvam in txt)
                    or (nit_spec_tok and nit_spec_tok in txt.lower())
                ),
                plain_nit,
                txt,
            )
            tot_val = _parse_num(m_val.group(1)) if m_val else 0.0
            qty = _parse_num(m_qty.group(1)) if m_qty else 0.0
            tur = (tot_val / qty) if (tot_val and qty) else 0.0
            if tur == 0.0 and m_basic:
                basic = _parse_num(m_basic.group(1))
                gst_p = float(m_gst.group(1)) if m_gst else 18.0
                tur = basic * (1.0 + gst_p / 100.0)
                if tot_val and tur:
                    qty = round(tot_val / tur)

            pvc_str = _parse_pvc_status(txt)
            pvc_match = (pvc_str == ("APPLICABLE" if nit_pvc else "NOT APPLICABLE"))
            for_str = "FOR Dest." if (m_for and "ex" not in m_for.group(1).lower()) else (m_for.group(1) if m_for else "?")
            insp_str = "TPI" if (m_insp and ("tpi" in m_insp.group(1).lower() or "third party" in m_insp.group(1).lower() or "tuv" in m_insp.group(1).lower() or "rites" in m_insp.group(1).lower())) else "?"
            comparable = same_item and pvc_match and for_str != "?" and ("EX" not in for_str.upper())

            # Skip unparsed pages where neither rate nor qty could be extracted
            if tur <= 0 and qty <= 0:
                continue

            parsed_pos.append({
                "subj": subj,
                "pgs": pgs,
                "pdf_pg": pdf_pg,
                "ireps_url": ireps_url,
                "same_item": same_item,
                "qty": qty,
                "tur": tur,
                "pvc": pvc_str,
                "for": for_str,
                "insp": insp_str,
                "comparable": comparable,
            })
    finally:
        if corr_doc is not None:
            corr_doc.close()

    if dirty_cache:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    comp_list = [p for p in parsed_pos if p["comparable"] and p["tur"] > 0]
    if not parsed_pos:
        return None, []

    turs = [p["tur"] for p in comp_list]
    rng_str = f"`Rs.{_fmt_rate(min(turs))}`–`Rs.{_fmt_rate(max(turs))}`" if turs else "N/A"
    vs_l1 = ""
    if l1_tur and turs:
        d_min = (l1_tur - max(turs)) / max(turs) * 100.0
        vs_l1 = f" (current L1 `Rs.{_fmt_rate(l1_tur)}` is `{d_min:+.2f}%` vs. highest comparable Zonal PO `Rs.{_fmt_rate(max(turs))}`)"

    def _zonal_src_link(p_item: dict[str, Any], short: bool = True) -> str:
        lbl = p_item["subj"].split(" dated")[0]
        if corr_pdf and corr_pdf.is_file():
            tag = f"F/{p_item['pgs']}" if short else f"p.{p_item['pdf_pg']}"
            return f"[{lbl} ({tag})]({_quote_url_path(corr_pdf.name)}#page={p_item['pdf_pg']})"
        if p_item.get("ireps_url"):
            return f"[{lbl} (F/{p_item['pgs']})]({p_item['ireps_url']})"
        return f"{lbl} (F/{p_item['pgs']})"

    pvc_lbl = "PVC Applicable" if nit_pvc else "Firm/No PVC"
    row = (
        "Reference Rate Justification (Zonal POs)",
        f"{'✅' if comp_list else '⚠️'} `{len(comp_list)}/{len(parsed_pos)}` comparable Zonal PO(s) "
        f"(Same Item, {pvc_lbl}, FOR Dest.); All-Incl TUR {rng_str}{vs_l1}",
        ", ".join(_zonal_src_link(p, short=True) for p in parsed_pos[:4]),
    )

    bullets = [
        f"- **Zonal PO Rate & Condition Justification (`{len(comp_list)}/{len(parsed_pos)}` comparable — Same Item, PVC=`{'Yes' if nit_pvc else 'Not Applicable'}`, FOR=`Dest.`)**:"
        + _format_multi_items(
            [
                f"{_zonal_src_link(p, short=False)}: "
                f"`Rs.{_fmt_rate(p['tur'])}` (`{int(p['qty'])}` nos., PVC={p['pvc']}, {p['for']}, {p['insp']})"
                for p in parsed_pos
            ],
            indent="  ",
        )
    ]
    return row, bullets


def _build_rate_justification_section(
    root: Path,
    fin_text: str,
    nit_text: str,
    eo_text: str,
    tech_md: str = "",
) -> list[str]:
    """Build dedicated Section 4 Rate Justification table comparing Estimate, History Sheet POs, and Zonal POs with % diff."""
    corr_pdf = _find_eoffice_correspondence_pdf(root)
    if not fin_text:
        return ["- Financial tabulation not present; rate justification skipped."]

    # 1. Extract Tender Qty and L1 & Lowest Approved Basic/TUR from fin_text + UVAM
    m_tqty = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,.]+)", fin_text)
    tender_qty = _parse_num(m_tqty.group(1)) if m_tqty else 0.0
    tqty_lbl = f" · `{int(tender_qty)}` nos." if tender_qty else ""

    bidder_turs: dict[str, tuple[str, float, float]] = {}
    for m in re.finditer(
        r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|\s*Basic Rate-\s*Rs\.([\d,.]+)[^|]*\|\s*([\d,.]+)",
        fin_text,
    ):
        bname, bid_id = re.sub(r"\s+", " ", m.group(1)).strip(), m.group(2)
        basic_v, tur_v = _parse_num(m.group(3)), _parse_num(m.group(4))
        if tur_v > 0 and (bid_id not in bidder_turs or tur_v < bidder_turs[bid_id][2]):
            bidder_turs[bid_id] = (bname, basic_v, tur_v)

    if not bidder_turs:
        for m in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d.]+)", fin_text):
            bname, bid_id, tur_v = re.sub(r"\s+", " ", m.group(1)).strip(), m.group(2), _parse_num(m.group(3))
            if tur_v > 0 and (bid_id not in bidder_turs or tur_v < bidder_turs[bid_id][2]):
                bidder_turs[bid_id] = (bname, 0.0, tur_v)

    if not bidder_turs:
        # Group-wise financial tabulation fallback (e.g. All Inclusive Value (Group))
        try:
            from tender_audit.ireps_parser import parse_ireps_folder

            parsed_ireps = parse_ireps_folder(root)
            for fq in parsed_ireps.financial_quotes:
                val = fq.tur if (fq.tur and fq.tur > 0) else (fq.group_value or 0.0)
                if val > 0 and (fq.bid_id not in bidder_turs or val < bidder_turs[fq.bid_id][2]):
                    bidder_turs[fq.bid_id] = (
                        re.sub(r"\s+", " ", fq.bidder_name).strip(),
                        fq.basic_rate or 0.0,
                        val,
                    )
        except (OSError, ValueError, KeyError, AttributeError) as exc:
            logger.warning("ParsedIreps group fallback failed for %s: %s", root.name, exc)

    if not bidder_turs:
        tur_vals = sorted({_parse_num(m) for m in re.findall(r"\d+(?:\.\d+)?%\s*\|\s*([\d,]+\.\d{2,4})\s*\|", fin_text) if _parse_num(m) > 0})
        l1_tur = tur_vals[0] if tur_vals else 0.0
        l1_basic = 0.0
        l_app_tur = l1_tur
        l_app_basic = 0.0
        l1_name = "L1"
        l_app_name = "Lowest Approved"
    else:
        sorted_all = sorted(bidder_turs.items(), key=lambda kv: kv[1][2])
        l1_id, (l1_name, l1_basic, l1_tur) = sorted_all[0]
        uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
        l1_eligible = (not uvam_status) or (uvam_status.get(l1_id) in ("Approved", "Developmental"))
        app_list = [(bid, nm, b, t) for bid, (nm, b, t) in sorted_all if uvam_status.get(bid) == "Approved"]
        dev_list = [(bid, nm, b, t) for bid, (nm, b, t) in sorted_all if uvam_status.get(bid) == "Developmental"]
        elig_pool = app_list or dev_list
        if elig_pool:
            _, l_app_name, l_app_basic, l_app_tur = elig_pool[0]
        else:
            l_app_name, l_app_basic, l_app_tur = l1_name, l1_basic, l1_tur

    def _pct_vs(ref_val: float, cur_val: float) -> str:
        if not ref_val or not cur_val:
            return "-"
        d = (cur_val - ref_val) / ref_val * 100.0
        return f"`{d:+.2f}%`"

    plain_nit_hdr = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pvc_flag = bool(
        re.search(r"Price\s*Variation\s*Clause\s*\(PVC\)\s*\|\s*Yes|PVC\s+formula|No deviation from the Price Variation Clause", plain_nit_hdr, re.I)
    )
    m_insp_nit = re.search(r"Inspection\s*Agency\s*\|\s*([^|\n]+)", plain_nit_hdr, re.I)
    nit_insp_lbl = m_insp_nit.group(1).strip() if m_insp_nit else "TPI"
    nit_for_lbl = "FOR Dest." if re.search(r"\bDestination\b|F\.?O\.?R\.?\s*Dest", plain_nit_hdr, re.I) else "FOR"
    cur_cond_lbl = f"{'PVC Applicable' if nit_pvc_flag else 'Firm / No PVC'}, {nit_for_lbl}, {nit_insp_lbl}"

    if not bidder_turs:
        l1_eligible = True

    rows: list[tuple[str, ...]] = []
    if l1_eligible:
        rows.append((
            f"**Current L1 (`{l1_name.split('-')[0].strip()}`)**",
            f"Current Tender{tqty_lbl}",
            "1.0x",
            cur_cond_lbl,
            f"`Rs.{_fmt_rate(l1_basic)}`" if l1_basic else "-",
            f"**`Rs.{_fmt_rate(l1_tur)}`**",
            "0.00%",
            _pct_vs(l_app_tur, l1_tur),
            "[FinTab](ireps_fin_tabulation.html)",
        ))
    if (not l1_eligible) or (l_app_tur and abs(l_app_tur - l1_tur) > 0.01):
        r_app = [
            f"**Current Lowest Approved (`{l_app_name.split('-')[0].strip()}`)**",
            f"Current Tender{tqty_lbl}",
            "1.0x",
            cur_cond_lbl,
            f"`Rs.{_fmt_rate(l_app_basic)}`" if l_app_basic else "-",
            f"**`Rs.{_fmt_rate(l_app_tur)}`**",
        ]
        if l1_eligible:
            r_app.append(_pct_vs(l1_tur, l_app_tur))
        r_app.extend(["0.00%", "[FinTab](ireps_fin_tabulation.html)"])
        rows.append(tuple(r_app))

    # 2. Vetted Estimate from tech_md Advertised Value / eOffice
    est_basic = 0.0
    m_qty_est = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,.]+)", fin_text)
    m_adv_est = re.search(r"Advertised\s*Value\s*\|\s*([\d,]+)", tech_md or "", re.I)
    if m_qty_est and m_adv_est and _parse_num(m_qty_est.group(1)) > 0:
        est_basic = _parse_num(m_adv_est.group(1)) / _parse_num(m_qty_est.group(1))
    if not est_basic:
        m_est = re.search(r"Estimate(?:d)?\s*(?:Unit\s*)?Rate\s*[:|]?\s*Rs\.?\s*([\d,]+(?:\.\d+)?)", eo_text, re.I)
        if m_est:
            est_basic = _parse_num(m_est.group(1))
    # Also check fin_text advertised estimate or LPR in History Sheet
    if not est_basic:
        m_lpr = re.search(r"Last\s*Purchase\s*Rate\s*\|\s*([\d,]+\.\d{2})", fin_text, re.I)
        if m_lpr:
            est_basic = _parse_num(m_lpr.group(1))
    has_cover = 1
    corr_len = 0
    if corr_pdf and corr_pdf.is_file():
        with pymupdf.open(corr_pdf) as cd:
            corr_len = len(cd)
            has_cover = 1 if (corr_len > 1 and "File No." in (cd[0].get_text("text") or "")) else 0

    if est_basic > 0:
        est_incl = est_basic
        est_src = "eOffice"
        if corr_pdf:
            m_est_toc = re.search(r"^\s*[EP]\s+\S+\s+([^\t\n]*estimate[^\t\n]*)\s+\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M\s+(\d+(?:-\d+)?)", eo_text, re.I | re.M)
            if m_est_toc:
                epgs = m_est_toc.group(2)
                ep_s = int(epgs.split("-")[0])
                ep_pdf = min(corr_len, max(1, ep_s + has_cover)) if corr_len > 0 else max(1, ep_s + has_cover)
                est_src = f"[Estimate (F/{epgs})]({_quote_url_path(corr_pdf.name)}#page={ep_pdf})"
        r_est = [
            "Vetted Estimate / LPR (All-Incl)",
            f"Tender Estimate{tqty_lbl}",
            "1.0x",
            "Estimate Benchmark",
            "-",
            f"**`Rs.{_fmt_rate(est_incl)}`**",
        ]
        if l1_eligible:
            r_est.append(_pct_vs(est_incl, l1_tur))
        r_est.extend([_pct_vs(est_incl, l_app_tur), est_src])
        rows.append(tuple(r_est))

    # 3. Comparable Zonal POs from cache (populated by _analyse_zonal_po_references)
    cache_path = root / "_extracted" / "zonal_pos_cache.json"
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pl = _extract_nit_pl(plain_nit)
    m_uvam = re.search(r"(?:Item\s*Id|RDSO\s*Item\s*ID)\s*[:-]+\s*(\d{5,9})", plain_nit, re.I)
    nit_uvam = m_uvam.group(1) if m_uvam else ""
    m_spec = _NIT_SPEC_RE.search(plain_nit)
    nit_spec_tok = m_spec.group(0).lower() if m_spec else ""
    nit_pvc = bool(
        re.search(
            r"Price\s*Variation\s*Clause\s*\(PVC\)\s*\|\s*Yes|Price\s*Variation\s*Clause\s+is\s+applicable|PVC\s+formula|No deviation from the Price Variation Clause",
            plain_nit,
            re.I,
        )
    )

    corr_entries: list[tuple[str, str, str, str]] = []
    for line in eo_text.splitlines():
        m_c = re.match(r"^\s*[EP]\s+([^\t\s]+)\s+(.+?)\s+(\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M)\s+(\d+(?:-\d+)?)\b", line)
        if m_c and re.search(r"^(?:WR|NWR|SECR|SER|SWR|ECoR|WCR|NR|NER|CR|ER|SCR|ECR|NFR|NCR|SR|SRLY)\s+(?:REFERENCE\s+)?PO\b", m_c.group(2), re.I):
            corr_entries.append((m_c.group(1), re.sub(r"\s+", " ", m_c.group(2)).strip(), m_c.group(3), m_c.group(4)))

    cache = _load_zonal_pos_cache(root)

    comp_turs: list[float] = []
    comp_qtys: list[float] = []
    unresolved_toc: list[tuple[str, str, str, str]] = []
    dirty_rj_cache = False
    for rec, subj, dt_col, pgs in corr_entries:
        p_start = int(pgs.split("-")[0])
        p_end = int(pgs.split("-")[-1])
        ckey = f"{p_start}-{p_end}"
        txt = cache.get(ckey, "")
        po_nos_found, poview_found = _extract_po_and_poview_refs(f"{subj}\n{txt}")
        has_rate_or_pvc = bool(
            re.search(r"Total\s*Order\s*Value|Basic\s*Rate|Rate/", txt, re.I)
            and re.search(r"PVC\s*[:|]|PVC\s+MODFN|New\s+PVC\s+applicable", txt, re.I)
        )
        already_fetched = _IREPS_FETCHED_MARKER in txt
        if not already_fetched and (not txt or poview_found or (po_nos_found and not has_rate_or_pvc)):
            ireps_txt, _ = _resolve_entry_via_ireps(
                root,
                subj,
                txt,
                fallback_probe_zones=True,
            )
            if ireps_txt:
                if ireps_txt.strip() not in txt:
                    txt = f"{txt}\n{ireps_txt}\n{_IREPS_FETCHED_MARKER}".strip() if txt else f"{ireps_txt}\n{_IREPS_FETCHED_MARKER}"
                else:
                    txt = f"{txt}\n{_IREPS_FETCHED_MARKER}".strip()
                cache[ckey] = txt
                dirty_rj_cache = True
        if not txt:
            unresolved_toc.append((rec, subj, dt_col, pgs))
            continue
        pdf_pg = min(corr_len, max(1, p_start + has_cover)) if corr_len > 0 else max(1, p_start + has_cover)
        m_val = re.search(r"Total\s*Order\s*Value\s*[:.]?\s*Rs\.?\s*([\d,]+\.\d{2})", txt, re.I)
        m_qty = re.search(r"(?:Item\s*Qty|Total\s*Qty|Quantity)\s*[:|]?\s*([\d,]+(?:\.\d+)?)\s*Nos?", txt, re.I)
        if not m_qty:
            m_qty = re.search(r"\b(\d{3,7})\s+(?:-\s*)?(?:2[3-9]\.\d{2}\.\d{2}|\d{2}[-./]\d{2}[-./]\d{2,4})\b", txt)
        m_basic = re.search(r"(?:Basic\s*Rate|Unit\s*Rate)\s*[:.]?\s*(?:amended\s+to\s+)?Rs\.?\s*([\d,]+(?:\.\d{1,4})?)", txt, re.I)
        if not m_basic:
            m_basic = re.search(r"\b(\d{1,5}(?:\.\d{1,4})?)\s*\|\s*0?0[12]\s*\|", txt)
        m_gst = re.search(r"GST\s*@?\s*(\d{1,2}(?:\.\d+)?)\s*%", txt, re.I)
        gst_p = float(m_gst.group(1)) if m_gst else 18.0
        pvc_str = _parse_pvc_status(txt)
        m_for = re.search(r"(F\.?O\.?R\.?\s*Destination|free\s+of\s+incidental\s+charges|Ex[\s-]*Works)", txt, re.I)
        m_insp = re.search(r"Inspection\s*agency\s*:\s*([^\n]+)", txt, re.I)
        m_dt = re.search(r"dated\s*(\d{2}[-./](?:[A-Za-z]{3}|\d{2})[-./]\d{2,4})", subj + " " + txt, re.I)
        m_pl_po = re.search(r"PL\s*No\s*[:|]\s*(\d{8,12})", txt, re.I)
        same_item = _is_item_match_consistent(
            bool(
                (nit_pl and m_pl_po and m_pl_po.group(1) == nit_pl)
                or (nit_pl and nit_pl in txt)
                or (nit_uvam and nit_uvam in txt)
                or (nit_spec_tok and nit_spec_tok in txt.lower())
            ),
            plain_nit,
            txt,
        )
        tot_val = _parse_num(m_val.group(1)) if m_val else 0.0
        qty = _parse_num(m_qty.group(1)) if m_qty else 0.0
        tur = (tot_val / qty) if (tot_val and qty) else 0.0
        basic_r = _parse_num(m_basic.group(1)) if m_basic else (tur / (1.0 + gst_p / 100.0) if tur else 0.0)
        if tur == 0.0 and basic_r > 0:
            tur = basic_r * (1.0 + gst_p / 100.0)
            if tot_val and tur and qty == 0.0:
                qty = round(tot_val / tur)
        pvc_match = (pvc_str == ("APPLICABLE" if nit_pvc else "NOT APPLICABLE"))
        for_str = "FOR Dest." if (m_for and "ex" not in m_for.group(1).lower()) else (m_for.group(1) if m_for else "?")
        insp_str = "TPI" if (m_insp and any(k in m_insp.group(1).lower() for k in ("tpi", "third party", "tuv", "rites"))) else "?"
        cond_badge = "✅" if (same_item and pvc_match and for_str != "?" and "EX" not in for_str.upper()) else "⚠️"
        if cond_badge == "✅" and tur > 0:
            comp_turs.append(tur)
            if qty > 0:
                comp_qtys.append(qty)
        po_lbl = subj.split(" dated")[0].strip()
        item_status = "Same Item" if same_item else "Diff Item/Spec"
        dt_qty = f"{m_dt.group(1) if m_dt else ''} · `{int(qty)}` nos."
        qty_ratio = f"`{tender_qty / qty:.1f}x`" if (tender_qty and qty) else "-"
        src_lnk = f"[F/{pgs}]({_quote_url_path(corr_pdf.name)}#page={pdf_pg})" if corr_pdf else f"F/{pgs}"
        r_po = [
            f"{cond_badge} {po_lbl}",
            dt_qty,
            qty_ratio,
            f"{item_status}, PVC={pvc_str}, {for_str}, {insp_str}",
            f"`Rs.{basic_r:,.0f}`" if basic_r else "-",
            f"`Rs.{tur:,.0f}`" if tur else "-",
        ]
        if l1_eligible:
            r_po.append(_pct_vs(tur, l1_tur))
        r_po.extend([_pct_vs(tur, l_app_tur), src_lnk])
        rows.append(tuple(r_po))

    if l1_eligible:
        out = [
            "| Reference / Benchmark | Date & Qty | Tender / Ref Qty | Item & Conditions (PVC / FOR / Insp.) | Basic (Rs.) | All-Incl TUR (Rs.) | % vs. L1 | % vs. Lowest Approved | Source |",
            "| :--- | :--- | ---: | :--- | ---: | ---: | ---: | ---: | :--- |",
        ]
    else:
        out = [
            "| Reference / Benchmark | Date & Qty | Tender / Ref Qty | Item & Conditions (PVC / FOR / Insp.) | Basic (Rs.) | All-Incl TUR (Rs.) | % vs. Lowest Approved | Source |",
            "| :--- | :--- | ---: | :--- | ---: | ---: | ---: | :--- |",
        ]
    for r in rows:
        out.append(f"| {' | '.join(r)} |")
    math_line = _check_fin_tab_arithmetic(fin_text)
    if math_line:
        out.append("")
        out.append(math_line)
    if not l1_eligible:
        if not math_line:
            out.append("")
        out.append(f"- **Ineligible L1 Excluded**: Overall `L1` (`{l1_name.split('-')[0].strip()}`, `Rs.{l1_tur:,.0f}`) is **Not in UVAM** and excluded from Rate Justification.")
    if dirty_rj_cache:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    if unresolved_toc and not corr_pdf:
        po_toc_lbls = [f"`{s}` (F/{p})" for _, s, _, p in unresolved_toc]
        if not math_line and l1_eligible:
            out.append("")
        out.append(
            f"- **⚠️ Reference POs Found in eOffice TOC (`eoffice_correspondence.pdf` not captured locally)**: "
            f"{', '.join(po_toc_lbls)} — run `tender-audit capture-eoffice` to pull & compare rates/PVC/FOR."
        )

    if comp_turs:
        latest_hi = max(comp_turs)
        scale_note = ""
        if tender_qty and comp_qtys:
            max_q, min_q, avg_q = max(comp_qtys), min(comp_qtys), sum(comp_qtys) / len(comp_qtys)
            scale_note = (
                f" **Economies of Scale**: Current tender qty (`{int(tender_qty)}` nos.) is **`{tender_qty / max_q:.1f}x`–`{tender_qty / min_q:.1f}x`** "
                f"larger than individual Zonal POs (`{int(min_q)}`–`{int(max_q)}` nos., avg `{avg_q:.0f}` nos.); "
                + (
                    "bulk volume supports seeking further rate reduction / negotiation below single-lot Zonal PO benchmarks."
                    if tender_qty >= 2.0 * max_q
                    else "order size is broadly comparable to reference POs."
                )
            )
        out.append("")
        l1_inf = f"current **L1** (`Rs.{l1_tur:,.0f}`) is **`{(l1_tur - latest_hi) / latest_hi * 100.0:+.2f}%`** and " if l1_eligible else ""
        out.append(
            f"- **Rate Reasonableness & Quantity Scale Inference**: Against `{len(comp_turs)}` comparable Zonal POs "
            f"(Same Item, `{'PVC Applicable' if nit_pvc else 'Firm/No PVC'}`, FOR Destination), "
            f"{l1_inf}**Lowest Eligible/Approved** (`Rs.{l_app_tur:,.0f}`) is **`{(l_app_tur - latest_hi) / latest_hi * 100.0:+.2f}%`** "
            f"vs. the highest comparable Zonal PO (`Rs.{latest_hi:,.0f}`)."
            + scale_note
        )
    return out


def _check_bid_rigging(root: Path, fin_text: str, tech_md: str = "") -> list[str]:
    """Cross-check bidder IP, /24 subnet, DSC, Mobile, Phone, Email, Street Address & sister-concern links."""
    bid_names: dict[str, str] = {}
    for bname, bid_id in re.findall(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        bid_names[bid_id] = re.sub(r"\s+", " ", bname.strip().split("-")[0]).strip()
    if tech_md:
        for bname, bid_id in re.findall(r"\|\s*([A-Z0-9][^|\[\n]+?)\s*\[\s*(\d{5,12})\s*\]", tech_md):
            bid_names.setdefault(bid_id, re.sub(r"\s+", " ", bname.strip().split("-")[0]).strip())

    shared: dict[str, dict[str, list[str]]] = {
        "IP Address": defaultdict(list),
        "IP /24 Subnet": defaultdict(list),
        "DSC Serial": defaultdict(list),
        "DSC Signer": defaultdict(list),
        "DSC Organization": defaultdict(list),
        "Sister-Concern Street/Address": defaultdict(list),
        "Mobile No": defaultdict(list),
        "Landline No": defaultdict(list),
        "Email": defaultdict(list),
        "Corporate Email Domain": defaultdict(list),
    }
    free_email_domains = {
        "gmail.com", "yahoo.com", "yahoo.co.in", "yahoo.in", "ymail.com",
        "rediffmail.com", "outlook.com", "outlook.in", "hotmail.com",
        "live.com", "icloud.com", "protonmail.com", "proton.me", "zoho.com", "bsnl.in",
    }

    def _is_public_ipv4(ip_str: str) -> bool:
        try:
            addr = ipaddress.IPv4Address(ip_str)
        except ValueError:
            return False
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified or addr.is_reserved:
            return False
        if any(addr in net for net in _RFC1918_NETS):
            return False
        if ip_str.startswith(("2.5.4.", "1.2.840.", "1.3.6.", "2.16.840.")):
            return False
        return True

    def _scan_submission_blob(bid_key: str, txt: str) -> None:
        # Strip DSC Issuer / Certifying Authority segment (with or without '|') so CA addresses/orgs never trigger false positives
        subj_txt = re.split(
            r"(?:\||,)\s*CN\s*=\s*[^,|]*?(?:Sub[-\s]*CA|Certifying\s*Authority)|\bIssuer(?:\s+DN)?\s*[:=]\s*CN\s*=",
            txt,
            maxsplit=1,
            flags=re.I,
        )[0]

        labeled_ips = re.findall(
            r"(?:IP\s*(?:Address|Addr\.?)?|Submitted\s*(?:From|IP)|Client\s*IP)\s*[:=\-]?\s*(?<!\d\.)(\d{1,3}(?:\.\d{1,3}){3})(?!\.\d)\b",
            subj_txt,
            re.I,
        )
        raw_ips = labeled_ips if labeled_ips else re.findall(r"(?<!\d\.)\b(\d{1,3}(?:\.\d{1,3}){3})\b(?!\.\d)", subj_txt)
        ips = {ip for ip in raw_ips if _is_public_ipv4(ip)}
        for ip in ips:
            shared["IP Address"][ip].append(bid_key)
            shared["IP /24 Subnet"][".".join(ip.split(".")[:3]) + ".*"].append(bid_key)

        for ser in set(re.findall(r"SERIAL\s*NUMBER\s*=\s*([0-9A-Fa-f]{12,})", subj_txt, re.I)):
            shared["DSC Serial"][ser.upper()].append(bid_key)
        for cn in set(re.findall(r"SERIAL\s*NUMBER\s*=\s*[0-9A-Fa-f]{12,}\s*,\s*CN\s*=\s*([^,]+)", subj_txt, re.I)):
            shared["DSC Signer"][cn.strip().upper()].append(bid_key)
        for org in set(re.findall(r",\s*O\s*=\s*([^,|]+)", subj_txt, re.I)):
            org_u = org.strip().upper()
            org_norm = re.sub(r"\s+", " ", org_u.strip("., "))
            if org_norm and org_norm not in _GENERIC_DSC_ORGS and not _DSC_CA_ORG_RE.search(org_norm):
                shared["DSC Organization"][org_norm].append(bid_key)
        for st in set(re.findall(r'STREET\s*=\s*(?:"([^"]{10,})"|([^,|]{10,}))', subj_txt, re.I)):
            raw_st = st[0] or st[1]
            st_norm = re.sub(r"[^A-Z0-9]+", " ", raw_st.upper()).strip()
            if st_norm:
                shared["Sister-Concern Street/Address"][st_norm[:60]].append(bid_key)

        rail_phones = {
            m.group(1)[-10:]
            for m in re.finditer(
                r"(?:Dy\.?CMM|Dy\.?CME|PCME|SMM|DMS|Sr\.?DSC|Sr\.?DOM|Sr\.?DMM|railnet\.gov\.in)[^\n]{0,120}?(\d{10,12})",
                txt,
                re.I,
            )
        }
        for m_mob in re.finditer(r"(?:Mobile|Cell)\s*No\.?\s*[:\s]*(\d{10,12})", subj_txt, re.I):
            ph = m_mob.group(1)[-10:]
            if ph not in rail_phones:
                shared["Mobile No"][ph].append(bid_key)
        for m_land in re.finditer(r"(?:Landline|Phone)\s*No\.?\s*[:\s]*([\d,\s-]{8,25})", subj_txt, re.I):
            for num in re.findall(r"\d{8,12}", m_land.group(1)):
                ph = num[-10:]
                if ph not in rail_phones:
                    shared["Landline No"][ph].append(bid_key)
        for m_mail in re.finditer(r"(?:E-?Mail(?:\s*ID)?|EMAILADDRESS)\s*[:=]\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", subj_txt, re.I):
            em = m_mail.group(1).lower()
            shared["Email"][em].append(bid_key)
            dom = em.split("@")[-1]
            if dom not in free_email_domains:
                shared["Corporate Email Domain"][dom].append(bid_key)

    sources_checked: list[str] = []
    # Map normalized display name -> canonical bid_id(s) for resolving Vendor ID `(12345)` in tech_md DSC table
    norm_name_to_ids: dict[str, list[str]] = defaultdict(list)
    for _bid, _nm in bid_names.items():
        _n = re.sub(r"[^A-Z0-9]+", " ", _nm.upper()).strip()
        if _n and _bid not in norm_name_to_ids[_n]:
            norm_name_to_ids[_n].append(_bid)

    # 1. Parse Bidder Submission / DSC table at bottom of ireps_tech_tabulation.md
    if tech_md:
        blocks = re.split(r"(?=\|\s*[A-Z0-9][^|\n]+\(\d{3,12}\)\s*\n)", tech_md)
        tech_bidders = 0
        for blk in blocks:
            m_hdr = re.match(r"^\|\s*([A-Z0-9][^|\n]+?)\s*\((\d{3,12})\)\s*\n", blk)
            if not m_hdr:
                continue
            if "SERIAL NUMBER" not in blk.upper() and "email:" not in blk.lower():
                continue
            tech_bidders += 1
            raw_id = m_hdr.group(2)
            firm_label = re.sub(r"\s+", " ", m_hdr.group(1).split("-")[0]).strip()
            canon_id = raw_id
            if raw_id not in bid_names:
                firm_norm = re.sub(r"[^A-Z0-9]+", " ", firm_label.upper()).strip()
                matched_bids = norm_name_to_ids.get(firm_norm, [])
                if len(matched_bids) == 1:
                    canon_id = matched_bids[0]
            bid_names.setdefault(canon_id, firm_label)
            _scan_submission_blob(canon_id, re.sub(r"\s+", " ", blk))
        if tech_bidders:
            tech_src = "[ireps_tech_tabulation.html](ireps_tech_tabulation.html)" if (root / "ireps_tech_tabulation.html").is_file() else "[ireps_tech_tabulation.md](ireps_tech_tabulation.md)"
            sources_checked.append(f"{tech_src} ({tech_bidders} bidders)")

    # 2. Also parse bidder_offers/*_offer.md if captured
    offers_dir = root / "bidder_offers"
    offer_files = sorted(offers_dir.glob("*_offer.md")) if offers_dir.is_dir() else []
    for of in offer_files:
        bid_id = of.stem.split("_")[0]
        bid_names.setdefault(bid_id, bid_id)
        _scan_submission_blob(bid_id, re.sub(r"\s+", " ", of.read_text(encoding="utf-8", errors="replace")))
    if offer_files:
        sources_checked.append(f"[bidder_offers/](bidder_offers/) ({len(offer_files)} offer views)")

    if not sources_checked:
        return ["- Neither `ireps_tech_tabulation.md` DSC/IP block nor `bidder_offers/` present."]

    def _fmt_bid(bid_key: str) -> str:
        return bid_names.get(bid_key, bid_key)

    out: list[str] = [f"- **Bid-Rigging & Sister-Concern Sources Checked**: {', '.join(sources_checked)}"]
    exact_ip_pairs: set[tuple[str, str]] = set()
    for _ip_val, _ip_firms in shared.get("IP Address", {}).items():
        _uf = sorted(set(_ip_firms))
        for _i in range(len(_uf)):
            for _j in range(_i + 1, len(_uf)):
                exact_ip_pairs.add((_uf[_i], _uf[_j]))

    candidates: list[tuple[str, str, list[str]]] = []
    flagged_pairs: set[tuple[str, str]] = set()
    non_subnet_pairs: set[tuple[str, str]] = set()
    for field, mapping in shared.items():
        for val, firms in sorted(mapping.items()):
            uniq_firms = sorted(set(firms))
            if len(uniq_firms) > 1:
                if field == "IP /24 Subnet":
                    has_new_pair = any(
                        (uniq_firms[i], uniq_firms[j]) not in exact_ip_pairs
                        for i in range(len(uniq_firms))
                        for j in range(i + 1, len(uniq_firms))
                    )
                    if not has_new_pair:
                        continue
                candidates.append((field, val, uniq_firms))
                for i in range(len(uniq_firms)):
                    for j in range(i + 1, len(uniq_firms)):
                        pair = (uniq_firms[i], uniq_firms[j])
                        flagged_pairs.add(pair)
                        if field != "IP /24 Subnet":
                            non_subnet_pairs.add(pair)

    name_to_ids: dict[str, set[str]] = defaultdict(set)
    for b_id, b_nm in bid_names.items():
        name_to_ids[b_nm].add(b_id)
    flagged_name_pairs: set[tuple[str, str]] = set()
    for b1, b2 in flagged_pairs:
        n1, n2 = _fmt_bid(b1), _fmt_bid(b2)
        if n1 != n2:
            flagged_name_pairs.add((n1, n2) if n1 < n2 else (n2, n1))
    corrob, corrob_name_pairs = (
        _corroborate_flagged_bidder_docs(root, flagged_name_pairs, bid_names)
        if flagged_name_pairs
        else ([], set())
    )
    corrob_pairs: set[tuple[str, str]] = set()
    for n1, n2 in corrob_name_pairs:
        for id1 in name_to_ids.get(n1, (n1,)):
            for id2 in name_to_ids.get(n2, (n2,)):
                if id1 != id2:
                    corrob_pairs.add((id1, id2) if id1 < id2 else (id2, id1))

    alerts: list[str] = []
    info_notes: list[str] = []
    for field, val, uniq_firms in candidates:
        if field == "IP /24 Subnet":
            # Evaluate /24 corroboration per bidder rather than any() over the entire group
            corrob_members: set[str] = set()
            uncorrob_members: set[str] = set()
            for i, fi in enumerate(uniq_firms):
                fi_corrob = False
                has_new_with_fi = False
                for j, fj in enumerate(uniq_firms):
                    if i == j:
                        continue
                    pair = (fi, fj) if fi < fj else (fj, fi)
                    if pair in exact_ip_pairs:
                        continue
                    has_new_with_fi = True
                    if pair in non_subnet_pairs or pair in corrob_pairs:
                        fi_corrob = True
                if has_new_with_fi:
                    if fi_corrob:
                        corrob_members.add(fi)
                    else:
                        uncorrob_members.add(fi)
            if len(corrob_members) >= 2:
                tag = "POTENTIAL SISTER CONCERN / COLLUSION"
                alerts.append(
                    f"  - ⚠️ **{tag}** (`{field}={val}`): {', '.join(_fmt_bid(b) for b in sorted(corrob_members))}"
                )
            if uncorrob_members:
                shown_uncorrob = sorted(uncorrob_members | (corrob_members if len(corrob_members) == 1 else set()))
                if len(shown_uncorrob) >= 2 or (shown_uncorrob and corrob_members):
                    info_notes.append(
                        f"  - ℹ️ **INFO — SHARED IP /24 SUBNET (UNCORROBORATED)** (`{field}={val}`): {', '.join(_fmt_bid(b) for b in shown_uncorrob)} "
                        f"— no corroborating CA/partner/email/PDF overlap found; likely shared ISP pool."
                    )
            continue
        tag = "POTENTIAL SISTER CONCERN / COLLUSION" if field in ("IP /24 Subnet", "DSC Organization", "Sister-Concern Street/Address", "Corporate Email Domain") else f"SHARED {field.upper()}"
        alerts.append(f"  - ⚠️ **{tag}** (`{field}={val}`): {', '.join(_fmt_bid(b) for b in uniq_firms)}")

    din_alerts = _scan_all_bidder_din_and_partners(root)
    if din_alerts:
        alerts.extend(din_alerts)

    if alerts:
        out.append(f"- **Bid-Rigging & Sister-Concern Check**: **⚠️ {len(alerts)} OVERLAP(S) DETECTED**")
        out.extend(alerts)
        if corrob:
            out.extend(corrob)
        if info_notes:
            out.extend(info_notes)
    elif info_notes:
        out.append("- **Bid-Rigging & Sister-Concern Check**: **PASS — 0 corroborated bid-rigging overlaps detected (info-only /24 subnet note below).**")
        out.extend(info_notes)
    else:
        out.append("- **Bid-Rigging & Sister-Concern Check**: **PASS — 0 shared IP Address, /24 Subnet, DSC Serial/Signer/Org, Street Address, Mobile, Landline, Email, or Corporate Domain across all checked bidders.**")
    return out


def _scan_all_bidder_din_and_partners(root: Path) -> list[str]:
    """Lightweight all-bidder scan for shared 8-digit Director DINs across cached PDF texts."""
    cache_dirs = _bidder_cache_dirs(root, existing_only=True)
    if not cache_dirs:
        return []
    din_to_bids: dict[str, set[str]] = defaultdict(set)
    seen_files: set[str] = set()
    for cdir in cache_dirs:
        for md_file in sorted(cdir.glob("*.md")):
            if md_file.name in seen_files:
                continue
            seen_files.add(md_file.name)
            m_fn = re.match(r"^(\d+)_", md_file.name)
            if not m_fn:
                continue
            bid_id = m_fn.group(1)
            try:
                txt = md_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for din in re.findall(r"\bDIN\s*[:.\-#]?\s*(\d{8})\b", txt, re.I):
                din_to_bids[din].add(bid_id)
    hits: list[str] = []
    for din, bids in sorted(din_to_bids.items()):
        if len(bids) >= 2:
            hits.append(
                f"  - ⚠️ **SHARED DIRECTOR DIN (ALL-BIDDER SCAN)** (`DIN={din}`): {', '.join(f'`{b}`' for b in sorted(bids))}"
            )
    return hits


def _corroborate_flagged_bidder_docs(
    root: Path,
    flagged_pairs: set[tuple[str, str]],
    bid_names: dict[str, str],
) -> tuple[list[str], set[tuple[str, str]]]:
    """For bidder pairs already flagged in bid-rigging alerts, scan _extracted_bidder/*.md
    and bidder_docs/*.pdf for shared CA/auditor emails, CA Membership Nos., GST Annexure-B
    partners, W/o-S/o relative links, filename patterns, and PDF metadata proximity."""
    cache_dirs = _bidder_cache_dirs(root, existing_only=True)
    if not flagged_pairs or not cache_dirs:
        return [], set()

    flagged_firms = {f for pair in flagged_pairs for f in pair}
    # Map bid_id -> firm label for flagged firms only
    flagged_ids: dict[str, str] = {}
    for bid_id, name in bid_names.items():
        if name in flagged_firms:
            flagged_ids[bid_id] = name
    if not flagged_ids:
        return [], set()

    govt_doms = ("gov.in", "nic.in", "railnet.gov.in", "cris.org.in", "indianrailways.gov.in")
    generic_stems = {
        "UDYAM", "UDYAMCERTIFICATE", "UDYAMREGISTRATION", "GST", "GSTCERTIFICATE",
        "GSTREGISTRATION", "PAN", "PANCARD", "LOCALCONTENT", "ANNEXURE", "CERTIFICATE",
        "INVOICE", "PO", "ORDER", "DECLARATION", "AUTHORIZATION", "UNDERTAKING",
        "BALANCE", "BALANCESHEET", "TURNOVER", "MSME", "ISO", "TENDER",
    }

    def _norm_person(raw: str) -> str:
        s = re.sub(r"\b(?:LATE|SH\.?|SHRI|SMT\.?|MR\.?|MRS\.?|MS\.?|DR\.?)\b", " ", raw.upper())
        s = re.sub(r"[^A-Z\s]+", " ", s)
        tokens = [t for t in s.split() if len(t) >= 2]
        return " ".join(tokens) if len(tokens) >= 2 else ""

    bdir = root / "bidder_docs"
    # Resolve display stem -> markdown link (prefer raw PDF in bidder_docs/, else cache dir)
    doc_links: dict[tuple[str, str], str] = {}

    def _reg_doc_link(
        firm: str,
        bid_id: str,
        clean_stem: str,
        md_name: str = "",
        md_rel: str = "",
        pdf_rel: str = "",
    ) -> None:
        key = (firm, clean_stem)
        if pdf_rel:
            doc_links[key] = f"[`{clean_stem}`]({_quote_url_path(pdf_rel)})"
            return
        if key not in doc_links:
            cand_pdf = bdir / bid_id / f"{md_name[len(bid_id)+1:-3]}.pdf" if md_name.endswith(".md") else None
            if cand_pdf is not None and cand_pdf.is_file():
                doc_links[key] = f"[`{clean_stem}`]({_quote_url_path(f'bidder_docs/{bid_id}/{cand_pdf.name}')})"
            elif md_rel:
                doc_links[key] = f"[`{clean_stem}`]({_quote_url_path(md_rel)})"
            elif md_name:
                doc_links[key] = f"[`{clean_stem}`]({_quote_url_path(f'_extracted_bidder/{md_name}')})"

    def _fmt_doc(firm: str, stem: str) -> str:
        return doc_links.get((firm, stem), f"`{stem}`")

    def _fmt_docs(firm: str, stems: set[str]) -> str:
        return ", ".join(_fmt_doc(firm, s) for s in sorted(stems)[:2])

    email_hits: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    ca_mno_hits: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    din_hits: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    firm_doc_stems: dict[str, list[tuple[str, str]]] = defaultdict(list)
    # firm -> norm_person -> set(doc_stem) from GST Annexure-B
    gst_partners: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    # firm -> list of (person_norm, rel_tag, related_norm, doc_stem) from W/o, S/o, D/o, H/o
    rel_links: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)

    seen_md_keys: set[tuple[str, str]] = set()
    md_entries: list[tuple[Path, str, str, str]] = []
    for cdir in cache_dirs:
        for md_file in sorted(cdir.glob("*.md")):
            m_fn = re.match(r"^(\d+)_(.+)\.md$", md_file.name)
            if not m_fn:
                continue
            bid_id, doc_slug = m_fn.group(1), m_fn.group(2)
            dedup_key = (bid_id, md_file.name)
            if dedup_key in seen_md_keys:
                continue
            seen_md_keys.add(dedup_key)
            md_entries.append((md_file, bid_id, doc_slug, cdir.relative_to(root).as_posix()))

    for md_file, bid_id, doc_slug, cdir_rel in md_entries:
        firm = flagged_ids.get(bid_id)
        if not firm:
            continue
        # Strip leading IREPS numeric doc-id prefix (e.g. 83348392-LOCALCONTENT...)
        clean_stem = re.sub(r"^\d+[-_]", "", doc_slug).strip()
        _reg_doc_link(firm, bid_id, clean_stem, md_name=md_file.name, md_rel=f"{cdir_rel}/{md_file.name}")
        norm_stem = re.sub(r"[^A-Z0-9]+", "", clean_stem.upper())
        if len(norm_stem) >= 12 and norm_stem not in generic_stems:
            firm_doc_stems[firm].append((clean_stem, norm_stem))
        try:
            txt = md_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for em in re.findall(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", txt):
            em_l = em.lower()
            dom = em_l.split("@")[-1]
            if any(dom == gd or dom.endswith("." + gd) for gd in govt_doms):
                continue
            email_hits[em_l][firm].add(clean_stem)
        for mno in re.findall(r"\b(?:M\.?\s*No\.?|Membership\s*No\.?)\s*[:.\-#]?\s*(\d{5,7})\b", txt, re.I):
            ca_mno_hits[mno][firm].add(clean_stem)
        for din in re.findall(r"\bDIN\s*[:.\-#]?\s*(\d{8})\b", txt, re.I):
            din_hits[din][firm].add(clean_stem)

        # GST Annexure-B Partner/Director/Proprietor extraction (bounded to Annexure-B section)
        m_ann = re.search(r"Annexure\s*-?\s*B\b|Details\s+of\s+(?:Managing|Authorized|Proprietor|Partner|Director)", txt, re.I)
        if m_ann:
            ann_txt = txt[m_ann.start():]
            m_next_sec = re.search(
                r"\n[ \t]*(?:#+\s*)?(?:Annexure\s*-?\s*[A-Z0-9]|Signature\b|Verification\b|Terms\s+and\s+Conditions\b|Page\s+\d+\s+of\s+\d+)",
                ann_txt[len(m_ann.group(0)):],
                re.I,
            )
            if m_next_sec:
                ann_txt = ann_txt[: len(m_ann.group(0)) + m_next_sec.start()]
            for m_nm in re.finditer(r"(?:^|\n)[ \t]*Name[ \t]*(?:[:|]|[ \t]{2,})[ \t]*([A-Za-z][A-Za-z. \t]{3,55})", ann_txt):
                raw_nm = m_nm.group(1).strip()
                if re.search(r"\b(?:LEGAL|TRADE|ADDITIONAL|ENTERPRISES|INDUSTRIES|PRIVATE|LIMITED|PVT|LTD|STATE)\b", raw_nm, re.I):
                    continue
                pnorm = _norm_person(raw_nm)
                if pnorm:
                    gst_partners[firm][pnorm].add(clean_stem)

        # W/o, S/o, D/o, H/o relative-link extraction (Partnership Deeds / Affidavits)
        for m_rel in re.finditer(
            r"([A-Za-z][A-Za-z. \t]{2,45}?)[ \t]+(W/o|S/o|D/o|H/o)[ \t]+([A-Za-z][A-Za-z. \t]{2,45}?)(?=[ \t]*(?:R/o\b|residing\b|aged\b|hereinafter\b|,|\n|$))",
            txt,
            re.I,
        ):
            p1 = _norm_person(m_rel.group(1))
            rel_tag = m_rel.group(2).strip()
            p2 = _norm_person(m_rel.group(3))
            if p1 and p2 and p1 != p2:
                rel_links[firm].append((p1, rel_tag, p2, clean_stem))

    findings: list[str] = []
    corrob_pairs: set[tuple[str, str]] = set()
    pair_signals: dict[tuple[str, str], list[str]] = defaultdict(list)

    def _add_sig(pair: tuple[str, str], label: str) -> None:
        if label not in pair_signals[pair]:
            pair_signals[pair].append(label)

    for em, fmap in sorted(email_hits.items()):
        for f1, f2 in sorted(flagged_pairs):
            if f1 in fmap and f2 in fmap:
                corrob_pairs.add((f1, f2))
                _add_sig((f1, f2), "shared certifying CA/document email")
                detail = f"{f1} ({_fmt_docs(f1, fmap[f1])}), {f2} ({_fmt_docs(f2, fmap[f2])})"
                findings.append(f"  - 🔎 **CORROBORATING SHARED DOC EMAIL** (`{em}`): {detail}")
    for mno, fmap in sorted(ca_mno_hits.items()):
        for f1, f2 in sorted(flagged_pairs):
            if f1 in fmap and f2 in fmap:
                corrob_pairs.add((f1, f2))
                _add_sig((f1, f2), f"same certifying CA (`M. No. {mno}`)")
                detail = f"{f1} ({_fmt_docs(f1, fmap[f1])}), {f2} ({_fmt_docs(f2, fmap[f2])})"
                findings.append(f"  - 🔎 **CORROBORATING SHARED CA M. NO.** (`M. No. {mno}`): {detail}")
    for din, fmap in sorted(din_hits.items()):
        for f1, f2 in sorted(flagged_pairs):
            if f1 in fmap and f2 in fmap:
                corrob_pairs.add((f1, f2))
                _add_sig((f1, f2), f"common Director DIN (`{din}`)")
                detail = f"{f1} ({_fmt_docs(f1, fmap[f1])}), {f2} ({_fmt_docs(f2, fmap[f2])})"
                findings.append(f"  - 🔎 **CORROBORATING COMMON DIRECTOR DIN** (`DIN {din}`): {detail}")

    # Common GST Annexure-B Partner/Director & W/o-S/o Relative-Link cross-checks (IRS Clause 20)
    seen_rel: set[tuple[str, str, str, str]] = set()
    for f1, f2 in sorted(flagged_pairs):
        common_p = sorted(set(gst_partners.get(f1, {})) & set(gst_partners.get(f2, {})))
        for pname in common_p:
            corrob_pairs.add((f1, f2))
            _add_sig((f1, f2), f"common GST Annexure-B partner/director (`{pname}`)")
            findings.append(
                f"  - 🔎 **CORROBORATING COMMON PARTNER/DIRECTOR** (IRS Clause 20, `{pname}`): "
                f"{f1} ({_fmt_docs(f1, gst_partners[f1][pname])}), {f2} ({_fmt_docs(f2, gst_partners[f2][pname])})"
            )
        for src_f, dst_f in ((f1, f2), (f2, f1)):
            dst_partners = gst_partners.get(dst_f, {})
            if not dst_partners:
                continue
            for p_src, rel_tag, p_rel, doc_src in rel_links.get(src_f, []):
                if p_rel in dst_partners:
                    rkey = (src_f, p_src, dst_f, p_rel)
                    if rkey not in seen_rel:
                        seen_rel.add(rkey)
                        corrob_pairs.add((f1, f2))
                        _add_sig((f1, f2), f"statutory related-party partner link (`{p_src}` {rel_tag} `{p_rel}`)")
                        findings.append(
                            f"  - 🔎 **CORROBORATING RELATED-PARTY PARTNER LINK** (IRS Clause 20): "
                            f"{src_f} `{p_src}` ({rel_tag} `{p_rel}`, {_fmt_doc(src_f, doc_src)}) ↔ "
                            f"{dst_f} GST Annexure-B partner `{p_rel}` ({_fmt_docs(dst_f, dst_partners[p_rel])})"
                        )

    # Pairwise filename-pattern similarity restricted to actual flagged pairs
    _generic_fn_re = re.compile(
        r"CERTIFICATE|REGISTRATION|DECLARATION|PERFORMANCE|AFFIDAVIT|APPROVAL|ANNEXURE|"
        r"LOCAL|CONTENT|MAKE|INDIA|UDYAM|MSME|NSIC|RDSO|GST|PAN|CERT|SIGNED|COPY|"
        r"SELF|LAND|BORDER|SECURITY|STATEMENT|RECEIPT|BANK|MANDATE|CANCELLED|CHEQUE|"
        r"BID|EMD|DOC|PDF|NEW|OLD|FINAL",
        re.I,
    )
    seen_pairs: set[tuple[str, str, str, str]] = set()
    for f1, f2 in sorted(flagged_pairs):
        for s1, n1 in firm_doc_stems.get(f1, []):
            for s2, n2 in firm_doc_stems.get(f2, []):
                if n1 == n2:
                    continue
                # Require common prefix >= 10 chars, high similarity, and non-generic shared prefix
                cprefix = 0
                for c1, c2 in zip(n1, n2, strict=False):
                    if c1 == c2:
                        cprefix += 1
                    else:
                        break
                shared = n1[:cprefix]
                shared_digits = sum(1 for ch in shared if ch.isdigit())
                shared_resid = re.sub(r"[^A-Z0-9]", "", _generic_fn_re.sub("", shared))
                if (
                    cprefix >= 10
                    and (shared_digits >= 3 or len(shared_resid) >= 6)
                    and difflib.SequenceMatcher(None, n1, n2).ratio() >= 0.85
                ):
                    key = (f1, s1, f2, s2)
                    if key not in seen_pairs:
                        seen_pairs.add(key)
                        corrob_pairs.add((f1, f2))
                        _add_sig((f1, f2), "parallel uploaded filename conventions")
                        findings.append(
                            f"  - 🔎 **CORROBORATING FILENAME PATTERN**: {f1} ({_fmt_doc(f1, s1)}) ↔ {f2} ({_fmt_doc(f2, s2)})"
                        )

    # Raw PDF creation-time & creator/author proximity in bidder_docs/
    if bdir.is_dir():
        firm_pdfs: dict[str, list[tuple[str, datetime, str, str]]] = defaultdict(list)
        for bid_id, firm in flagged_ids.items():
            cand_dir = bdir / bid_id
            pdf_list = sorted(cand_dir.glob("*.pdf")) if cand_dir.is_dir() else []
            for pdf_path in pdf_list:
                try:
                    with pymupdf.open(pdf_path) as doc:
                        meta = doc.metadata or {}
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning("Failed to inspect PDF metadata for %s: %s", pdf_path, exc)
                    continue
                cdate = str(meta.get("creationDate") or "")
                dt = _parse_pdf_date_aware(cdate)
                if dt is None:
                    continue
                author = str(meta.get("author") or "").strip()
                creator = str(meta.get("creator") or "").strip()
                if creator and _GENERIC_PDF_CREATOR_RE.search(creator):
                    creator = ""
                if not author and not creator:
                    continue
                stem = re.sub(r"^\d+[-_]", "", pdf_path.stem).strip()
                _reg_doc_link(firm, bid_id, stem, pdf_rel=f"bidder_docs/{bid_id}/{pdf_path.name}")
                firm_pdfs[firm].append((stem, dt, author, creator))

        grouped_pdf: dict[tuple[str, str, str], dict[tuple[str, str], int]] = defaultdict(dict)
        for f1, f2 in sorted(flagged_pairs):
            for s1, dt1, a1, c1 in firm_pdfs.get(f1, []):
                for s2, dt2, a2, c2 in firm_pdfs.get(f2, []):
                    gap_sec = int(abs((dt1 - dt2).total_seconds()))
                    if gap_sec > 900:
                        continue
                    matched_tool = ""
                    if c1 and c1 == c2:
                        short_c = c1[:42] + "..." if len(c1) > 45 else c1
                        matched_tool = f"creator={short_c}"
                    elif a1 and a1 == a2:
                        matched_tool = f"author={a1[:42]}"
                    if not matched_tool:
                        continue
                    gkey = (f1, f2, matched_tool)
                    skey = (s1, s2)
                    prev_gap = grouped_pdf[gkey].get(skey)
                    if prev_gap is None or gap_sec < prev_gap:
                        grouped_pdf[gkey][skey] = gap_sec

        for (f1, f2, matched_tool), pair_gaps in sorted(grouped_pdf.items()):
            ranked = sorted(pair_gaps.items(), key=lambda kv: (kv[1], kv[0][0], kv[0][1]))
            min_gap = ranked[0][1]
            mins, secs = divmod(min_gap, 60)
            gap_str = f"{mins}m {secs}s" if mins else f"{secs}s"
            sample_str = ", ".join(f"{_fmt_doc(f1, s1)} ↔ {_fmt_doc(f2, s2)}" for (s1, s2), _ in ranked[:2])
            extra = f" (+{len(ranked) - 2} more pairs)" if len(ranked) > 2 else ""
            corrob_pairs.add((f1, f2))
            _add_sig((f1, f2), "near-simultaneous PDF creation using identical tools/scanners")
            findings.append(
                f"  - 🔎 **CORROBORATING PDF METADATA PROXIMITY** (`{matched_tool}`, min `{gap_str}` apart): "
                f"{f1} ↔ {f2}: {sample_str}{extra}"
            )

    # Descriptive inference summary per corroborated pair
    for (f1, f2), sigs in sorted(pair_signals.items()):
        sig_text = ", ".join(sigs[:-1]) + (f", and {sigs[-1]}" if len(sigs) > 1 else sigs[0])
        if len(sigs) == 1:
            sig_lead = f"An independent corroborating indicator — {sig_text} — points"
        else:
            sig_lead = f"Multiple independent corroborating indicators — {sig_text} — point"
        findings.append(
            f"  - 📋 **Bid-Rigging / Sister-Concern Inference ({f1} ↔ {f2})**: "
            f"{sig_lead} to probable common control, "
            f"related-party association, or coordinated bid preparation/submission from a shared back-office. "
            f"Tender Committee should verify allied/sister-concern disclosures and evaluate potential conflict of interest "
            f"under **IRS Conditions of Contract Clause 20 (Code of Integrity)** before finalizing award."
        )
    return findings, corrob_pairs


def _check_eoffice(
    root: Path,
    eo_text: str,
    notings_text: str = "",
    qty_lines: list[str] | None = None,
    nit_text: str = "",
    fin_text: str = "",
) -> list[str]:
    """Summarize actual audit checks verified from eOffice Notings & Correspondences with direct links."""
    if not eo_text and not notings_text:
        return ["- `eoffice_file_text.md` / `eoffice_notings.md` not present."]
    out: list[str] = []
    corr_pdf = _find_eoffice_correspondence_pdf(root)
    notings_pdf = root / "eoffice_notings.pdf"

    m_comp = re.search(r"Computer No:\s*(\d+)\s+File No:\s*([^\s]+)", eo_text)
    file_links: list[str] = []
    if notings_pdf.is_file():
        file_links.append(f"[eoffice_notings.pdf]({_quote_url_path(notings_pdf.name)})")
    if corr_pdf:
        file_links.append(f"[{corr_pdf.name}]({_quote_url_path(corr_pdf.name)})")
    if (root / "eoffice_file_text.md").is_file():
        file_links.append("[eoffice_file_text.md](eoffice_file_text.md)")
    if m_comp:
        out.append(
            f"- **eOffice File**: Computer No `{m_comp.group(1)}`, File No `{m_comp.group(2)}`"
            + (f" ({' · '.join(file_links)})" if file_links else "")
        )

    # Parse correspondence TOC entries: (receipt_no, subject, dt, pgs)
    corr_entries: list[tuple[str, str, str, str]] = []
    for line in eo_text.splitlines():
        m_c = re.match(
            r"^\s*[EP]\s+([^\t\s]+)\s+(.+?)\s+(\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M)\s+(\d+(?:-\d+)?)\b",
            line,
        )
        if m_c:
            corr_entries.append((m_c.group(1), re.sub(r"\s+", " ", m_c.group(2)).strip(), m_c.group(3), m_c.group(4)))

    corr_doc = pymupdf.open(corr_pdf) if corr_pdf else None
    rows: list[tuple[str, str, str]] = []
    hist_bullets: list[str] = []

    try:
        has_cover_offset = 1 if (corr_doc and len(corr_doc) > 1 and "File No." in (corr_doc[0].get_text("text") or "")) else 0

        def _corr_link(rec_no: str, subj: str, pgs: str) -> str:
            p_start = int(pgs.split("-")[0])
            if not corr_pdf or not corr_doc or len(corr_doc) == 0:
                return f"{subj} (F/{pgs})"
            pdf_pg = _resolve_corr_pdf_page(corr_doc, rec_no, p_start, has_cover_offset)
            return f"[{subj} (F/{pgs})]({_quote_url_path(corr_pdf.name)}#page={pdf_pg})"

        # Parse Notings with exact page numbers
        notes_by_num: dict[int, tuple[int, str, str]] = {}
        if notings_text:
            cur_pg = 1
            cur_num: int | None = None
            cur_note_pg = 1
            cur_lines: list[str] = []
            cur_meta = ""

            def _flush_note() -> None:
                nonlocal cur_meta
                if cur_num is None:
                    return
                body = re.sub(r"<[^>]+>|\*+", "", " ".join(cur_lines))
                body = re.sub(r"\s+", " ", body).replace("|", "/").strip()
                # Preserve the first real note heading; do not overwrite with repeated attachment headers
                if cur_num not in notes_by_num:
                    notes_by_num[cur_num] = (cur_note_pg, cur_meta, body)
                cur_meta = ""

            for ln in notings_text.splitlines():
                m_pg = re.match(r"^<!--\s*Page\s+(\d+)\s*-->$", ln.strip())
                if m_pg:
                    cur_pg = int(m_pg.group(1))
                    continue
                m_note = re.match(
                    r"^#{0,3}\s*\*{0,2}(?:\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M\s+)?Note\s+No\.?\s*#(\d+)\*{0,2}(.*)$",
                    ln.strip(),
                    re.I,
                )
                if m_note:
                    note_rest = m_note.group(2).strip()
                    if re.match(r"^Attachment\s*:", note_rest, re.I):
                        continue
                    cand_num = int(m_note.group(1))
                    if cand_num in notes_by_num:
                        continue
                    _flush_note()
                    cur_num = cand_num
                    cur_note_pg = cur_pg
                    cur_lines = [note_rest] if note_rest else []
                    m_inline_dt = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M)", ln)
                    if m_inline_dt:
                        cur_meta = m_inline_dt.group(1)
                    continue
                m_meta = re.match(r"^\*{0,2}(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M(?:\s+[^*\n]+)?)\*{0,2}$", ln.strip())
                if m_meta and cur_num is not None:
                    cur_meta = m_meta.group(1).strip()
                    continue
                if cur_num is not None and ln.strip():
                    cur_lines.append(ln.strip())
            _flush_note()

        def _note_link(num: int) -> str:
            if num in notes_by_num and notings_pdf.is_file():
                pg = notes_by_num[num][0]
                return f"[Note #{num} (p.{pg})]({_quote_url_path(notings_pdf.name)}#page={pg})"
            return f"Note #{num}"

        def _find_notes(kw_pat: str) -> list[int]:
            return [n for n, (_, _, b) in sorted(notes_by_num.items()) if re.search(kw_pat, b, re.I)]

        def _find_corrs(kw_pat: str) -> list[tuple[str, str, str]]:
            return [(r, s, p) for r, s, _, p in corr_entries if re.search(kw_pat, s, re.I)]

        # 1. AAC Vetting & Quantity Review (Proposed vs. Vetted vs. Procured)
        aac_vet_notes = _find_notes(r"AAC\s+(?:vetted|approved)|quantity\s+review")
        aac_c = _find_corrs(r"aac\s+vett|vetting\s+proposed\s+qty")
        if aac_vet_notes or aac_c:
            refs = [_note_link(n) for n in aac_vet_notes[:4]] + [_corr_link(r, s, p) for r, s, p in aac_c[:2]]
            q_blob = "\n".join(qty_lines or [])
            m_vet = re.search(r"Vetted AAC Total=`(\d+)`", q_blob)
            m_npq = re.search(r"NPQ\((\d+)\)", q_blob)
            m_ns = re.search(r"NS Indent\((\d+)\)", q_blob)
            m_tot = re.search(r"NIT Total\((\d+)\)`?\s*->\s*\*\*(.+?)\*\*", q_blob)
            m_qws = re.search(r"Stock Quantity Working Sheet[^\n]*:\s*`([^`]+)`", q_blob)
            m_cese = re.search(r"(?:approved|revised).*?quantity of\s+(\d+)\s+nos", notings_text or "", re.I)
            prop_aac = m_cese.group(1) if m_cese else (m_vet.group(1) if m_vet else "?")
            if m_vet and m_tot:
                match_ok = "PASS" in m_tot.group(2) and (prop_aac == "?" or prop_aac == m_vet.group(1))
                icon = "✅" if match_ok else "⚠️"
                qws_str = f"Stock QWS: `{m_qws.group(1)}` · " if m_qws else ""
                status = (
                    f"{icon} Proposed AAC `{prop_aac}` · Vetted AAC `{m_vet.group(1)}` ({m_tot.group(2)})"
                    f"<br>{qws_str}NS Indent: `{m_ns.group(1) if m_ns else '?'}` · Total (NIT): `{m_npq.group(1) if m_npq else '?'}` + `{m_ns.group(1) if m_ns else '?'}` = `{m_tot.group(1)}`"
                )
            else:
                status = "✅ AAC vetted by Finance"
                if not corr_pdf:
                    status += " · ⚠️ Capture correspondence PDF for auto QWS check"
            rows.append(("AAC Vetting & Quantity Review", status, ", ".join(dict.fromkeys(refs))))

        # 2. Estimate Vetting & NS Funds Certification
        fund_c = _find_corrs(r"funds?\s*certif")
        est_c = _find_corrs(r"finance\s+vetting\s+of\s+estimate|estimate")
        if fund_c or est_c:
            refs = [_corr_link(r, s, p) for r, s, p in (est_c + fund_c)[:4]]
            rows.append((
                "Estimate Vetting & NS Funds Certification",
                f"✅ {'Estimate vetted' if est_c else 'Estimate N/A'}; {'NS Funds certified' if fund_c else 'Funds N/A'}",
                ", ".join(refs),
            ))

        # 3. Approval Note for Calling Tender & Class-I MII Correction
        float_notes = _find_notes(r"approved to float|PP\s+no\s+[A-Z0-9]+\s+is\s+approved|Tender Schedule.*authorised")
        mii_notes = _find_notes(r"Reserved for Class-?I")
        call_notes = list(dict.fromkeys(float_notes + mii_notes))
        if call_notes:
            approvers: list[str] = []
            for n in float_notes:
                _, meta_n, body_n = notes_by_num[n]
                m_auth = re.search(
                    r"([A-Z][A-Z.\s]{2,32}\((?:PCMM|CMM[^)]*|DY\.?\s*CMM[^)]*|AMM[^)]*|GM)\))",
                    f"{meta_n} {body_n}",
                )
                m_dt = re.search(r"(\d{2}/\d{2}/\d{4})", meta_n)
                if m_auth:
                    lbl = re.sub(r"\s+", " ", m_auth.group(1)).strip()
                    if m_dt:
                        lbl += f" on {m_dt.group(1)}"
                    if lbl not in approvers:
                        approvers.append(lbl)
            by_str = f" by {', '.join(approvers[:2])}" if approvers else ""
            call_details: list[str] = []
            if float_notes:
                call_details.append("tender floated")
            if mii_notes:
                call_details.append("Class-I MII noted")
            if any(re.search(r"Tender Schedule.*authorised", notes_by_num[n][2], re.I) for n in call_notes):
                call_details.append("Tender Schedule authorised")
            det_str = f" ({', '.join(call_details)})" if call_details else ""
            rows.append((
                "Approval for Calling Tender & Class-I MII",
                f"✅ Approved{by_str}{det_str}",
                ", ".join(_note_link(n) for n in call_notes[:5]),
            ))

        # 4. History Sheet (Previous Rates, Stock, Delivery & Surplus)
        hist_c = _find_corrs(r"history\s+sheet")
        if hist_c:
            hist_status = "✅ Linked for LPR/previous rates check" if corr_pdf else "⚠️ Capture correspondence PDF to extract previous PO rates"
            if corr_doc is not None and corr_pdf is not None and len(corr_doc) > 0:
                corr_url = _quote_url_path(corr_pdf.name)
                r0, _, p0 = hist_c[0]
                p_s = int(p0.split("-")[0])
                p_e = int(p0.split("-")[-1])
                pdf_s = _resolve_corr_pdf_page(corr_doc, r0, p_s, has_cover_offset)
                span = max(1, p_e - p_s + 1)
                h_txt = "\n".join(
                    (corr_doc[idx].get_text("text") or "")
                    for idx in range(max(0, pdf_s - 1), min(len(corr_doc), pdf_s - 1 + span))
                )
                hs_parts: list[str] = []
                m_cons = re.search(
                    r"TOTAL\(\s*CONSUMPTION\s*\):\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.[^0-9]*(\d+)\s*Nos\.\s*\(([^)]+)\)",
                    h_txt,
                    re.S | re.I,
                )
                if m_cons:
                    c24, c25, c26, c27, gaac, dstock, dmths = m_cons.groups()
                    hs_parts.append(f"Depot Stock `{dstock}` ({dmths}); Global AAC `{gaac}`")
                    hist_bullets.append(
                        f"- **History Sheet Stock & Consumption ([`{corr_pdf.name}` p.{pdf_s}]({corr_url}#page={pdf_s}))**: "
                        f"Consumption `23-24={c24}`, `24-25={c25}`, `25-26={c26}`, `26-27={c27}` | Global AAC=`{gaac}` | Depot Stock=`{dstock}` ({dmths})"
                    )
                m_udm = re.search(r"Stock Qty\s+([\d.]+)\s*Nos\..*?Stock Value\s+([\d.]+)", h_txt, re.S | re.I)
                if m_udm:
                    u_qty, u_val = float(m_udm.group(1)), float(m_udm.group(2))
                    hs_parts.append(f"UDM Stock `{u_qty:,.0f}`")
                    udm_pg = min(len(corr_doc), pdf_s + 1)
                    hist_bullets.append(
                        f"- **UDM User/Consignee Ledger Stock ([`{corr_pdf.name}` p.{udm_pg}]({corr_url}#page={udm_pg}))**: `{u_qty:,.0f}` nos. (`Rs.{u_val:,.0f}`)"
                    )

                # Same-Railway depot stock/months over-stock & closed-depot check
                st_idx = h_txt.find("STOCK, AAC AND CONSUMPTION")
                tot_idx = h_txt.find("TOTAL( CONSUMPTION )")
                if st_idx != -1 and tot_idx != -1:
                    sec_st = h_txt[st_idx:tot_idx]
                    high_mths: list[str] = []
                    closed_with_stock: list[str] = []
                    for dblk in re.split(r"\n(?=\d{2}\s+[A-Z]{2,4}/[A-Z]{2,4}\b)", sec_st):
                        m_d = re.match(r"(\d{2}\s+[A-Z]{2,4}/[A-Z]{2,4})\b", dblk.strip())
                        if not m_d:
                            continue
                        is_closed = bool(re.search(r"\(\s*Closed\s*\)", dblk, re.I))
                        m_st = re.search(r"(\d+)\s+\(([\d.]+)\)", dblk)
                        qty_d = int(m_st.group(1)) if m_st else 0
                        mths_d = float(m_st.group(2)) if m_st else 0.0
                        if is_closed and qty_d > 0:
                            closed_with_stock.append(f"{m_d.group(1)}: `{qty_d}`")
                        elif qty_d > 0 and mths_d >= 6.0:
                            high_mths.append(f"{m_d.group(1)}: `{qty_d}` nos. (`{mths_d:g}` mths)")
                    if closed_with_stock:
                        hs_parts.append(f"⚠️ Closed-depot stock ({len(closed_with_stock)})")
                        hist_bullets.append(
                            f"- **⚠️ Same-Rly Closed Depot with Stock ([`{corr_pdf.name}` p.{pdf_s}]({corr_url}#page={pdf_s}))**: {', '.join(closed_with_stock)}"
                        )
                    if high_mths:
                        hist_bullets.append(
                            f"- **Same-Rly Depot High-Month Stock (>=6 mths, [`{corr_pdf.name}` p.{pdf_s}]({corr_url}#page={pdf_s}))**: {', '.join(high_mths)} "
                            "(check inter-depot balancing)"
                        )

                ord_idx = h_txt.find("ORDERS PLACED DURING LAST 3 YEARS")
                sur_idx = h_txt.find("OVER-STOCK/SURPLUS/INACTIVE IN OTHER RAILWAY")
                ord_blk = h_txt[ord_idx : sur_idx if sur_idx != -1 else len(h_txt)] if ord_idx != -1 else ""
                po_summ: list[str] = []
                ox_list: list[str] = []
                low_deliv: list[str] = []
                for blk in re.split(r"(?=P\.O\.No\.)", ord_blk)[1:]:
                    m_h = re.match(r"P\.O\.No\.(\S+)\s+dt\.(\S+)\s+on\s+M/s\.([^\n]+(?:\n[^\n]+)?)", blk)
                    if not m_h:
                        continue
                    po_no, dt = m_h.group(1), m_h.group(2)
                    vend = re.sub(r"\s*PO-CAT:.*", "", re.sub(r"\s+", " ", m_h.group(3))).strip()
                    prows = re.findall(
                        r"\b\d{3}\s+[A-Z0-9/]+\s+([\d.]+)\s+(\d+)\s+Nos\.\s+(\d+)\s+(\d+)\s+(\d+)\s+\d{2}/\d{2}/\d{2}.*?\b(OP|OX|OC)\b",
                        blk,
                        re.S,
                    )
                    if not prows:
                        continue
                    rate = float(prows[0][0])
                    pqty = sum(int(r[1]) for r in prows)
                    rqty = sum(int(r[4]) for r in prows)
                    sts = {r[5] for r in prows}
                    vshort = vend.split("-")[0].strip()[:26]
                    ma_note = ""
                    if "OX" in sts or ("OP" in sts and pqty >= 10 and (rqty / pqty) < 0.5):
                        hs_mas = _extract_ma_ids_for_po(blk, po_no)
                        if re.fullmatch(r"\d{14}", po_no):
                            _, parsed_hs_po, parsed_hs_mas = _fetch_ireps_po_and_mas_text(
                                root,
                                po_no,
                                rly_code="06",
                                po_date=dt,
                                ma_ids=hs_mas,
                            )
                            if parsed_hs_mas:
                                ma_tags = [f"MA `{m.get('ma_id')}`" + (f" dt.{m['ma_date']}" if m.get("ma_date") else "") for m in parsed_hs_mas]
                                ma_note = f" [IREPS {', '.join(ma_tags)}]"
                            elif parsed_hs_po:
                                ma_note = " [IREPS PO verified, 0 cited MAs]"
                    if "OX" in sts:
                        ox_list.append(f"`{po_no}` ({vshort}, `{pqty}` nos. @ `Rs.{rate:,.0f}`{ma_note})")
                    elif "OP" in sts and pqty >= 10 and (rqty / pqty) < 0.5:
                        low_deliv.append(f"`{po_no}` ({vshort}, `{rqty}/{pqty}` = `{rqty/pqty*100:.1f}%` @ `Rs.{rate:,.0f}`{ma_note})")
                    if len(po_summ) < 4:
                        po_summ.append(f"`{po_no}` ({dt}, {vshort}: `Rs.{rate:,.0f}`, `{rqty}/{pqty}` {','.join(sorted(sts))})")
                ord_pg = min(len(corr_doc), pdf_s + 2)
                last_pg = min(len(corr_doc), pdf_s + span - 1)
                if po_summ:
                    hist_bullets.append(
                        f"- **History Sheet SR POs (Last 3 Yrs, [`{corr_pdf.name}` p.{ord_pg}]({corr_url}#page={ord_pg}))**: {'; '.join(po_summ)}"
                    )
                if ox_list:
                    hs_parts.append(f"⚠️ {len(ox_list)} `OX` PO(s)")
                    hist_bullets.append(
                        f"- **⚠️ Cancelled/Expired (`OX`) POs in History Sheet ([`{corr_pdf.name}` p.{last_pg}]({corr_url}#page={last_pg}))**: {'; '.join(ox_list)} "
                        "— *Inference: Prior non-supply/cancellation on these vendors; verify any Risk Purchase/LD or adverse performance before considering them, and note unexecuted qty carried into current demand.*"
                    )
                if low_deliv:
                    hs_parts.append(f"⚠️ {len(low_deliv)} low-delivery PO(s)")
                    hist_bullets.append(
                        f"- **⚠️ Low-Delivery (<50%) Open POs ([`{corr_pdf.name}` p.{ord_pg + 1 if ord_pg < last_pg else ord_pg}]({corr_url}#page={ord_pg + 1 if ord_pg < last_pg else ord_pg}))**: {'; '.join(low_deliv)} "
                        "— *Inference: Slow supply against open dues; verify delivery progress & validity of dues (and exercise caution before operating +30% Option Clause).* "
                    )

                sur_blk = h_txt[sur_idx:] if sur_idx != -1 else ""
                sur_rows = re.findall(
                    r"\b(NR|NER|WR|WCR|SR|CR|ER|SER|NWR|SWR|SCR|ECR|ECoR|SECR|NFR|NCR)\s+([^\n]+?)\s+\d{2}\s+\d{2}\s+\d+\s+([\d.]+)\s+Nos\.",
                    sur_blk,
                )
                if sur_rows:
                    sur_tot = sum(float(r[2]) for r in sur_rows)
                    top_sur = ", ".join(f"{r[0]} {r[1].strip()}: `{float(r[2]):,.0f}`" for r in sur_rows[:5])
                    hs_parts.append(f"⚠️ Other-Rly Surplus `{sur_tot:,.0f}`")
                    hist_bullets.append(
                        f"- **⚠️ Over-Stock/Surplus in Other Railways ([`{corr_pdf.name}` p.{last_pg}]({corr_url}#page={last_pg}))**: `{sur_tot:,.0f}` nos. ({top_sur}) "
                        "— *Inference: Surplus stock is available on other Zonal Railways; TC/Finance may verify whether inter-railway transfer can offset part of the fresh procurement.*"
                    )

                if hs_parts:
                    hist_status = " · ".join(hs_parts)

            rows.append((
                "History Sheet (Previous Rates & Stock)",
                hist_status,
                ", ".join(_corr_link(r, s, p) for r, s, p in hist_c[:3]),
            ))

        # 5. Post-Opening UDIN / Udyam Verification in eOffice
        ver_c = _find_corrs(r"verified\s+(?:udin|udyam|ca\s+cert)")
        if ver_c:
            aai_note = " (includes CA Cert & UDIN verification)" if any("udin" in s.lower() or "ca cert" in s.lower() for _, s, _ in ver_c) else ""
            rows.append((
                "Post-Opening UDIN / Udyam Verification",
                f"✅ {len(ver_c)} verification folio(s) in eOffice{aai_note}",
                ", ".join(_corr_link(r, s, p) for r, s, p in ver_c[:6]),
            ))

        # 6. Prior POs, Intra Performance & Payment Report
        perf_c = _find_corrs(r"performance|payment report|po\s*no")
        if perf_c:
            rows.append((
                "Prior POs, Intra Performance & Payment Report",
                f"ℹ️ {len(perf_c)} reference folio(s) attached (Zonal POs, Intra performance, Payment Report)",
                ", ".join(_corr_link(r, s, p) for r, s, p in perf_c[:4]) + (f" (+{len(perf_c)-4} more)" if len(perf_c) > 4 else ""),
            ))

        zonal_row, zonal_bullets = _analyse_zonal_po_references(
            root, corr_pdf, corr_entries, has_cover_offset, nit_text=nit_text, fin_text=fin_text
        )
        if zonal_row:
            rows.append(zonal_row)
            hist_bullets.extend(zonal_bullets)

        # 7. Tender Opening & TC Technical Scrutiny Referral
        open_notes = _find_notes(r"opened on|technical scrutiny|tabulation.*submitted")
        if open_notes:
            rows.append((
                "Tender Opening & Technical Scrutiny",
                "✅ Opened, tabulation submitted, and referred for technical scrutiny",
                ", ".join(_note_link(n) for n in open_notes[:4]),
            ))
    finally:
        if corr_doc is not None:
            corr_doc.close()

    if rows:
        out.extend([
            "",
            "| eOffice Audit Check | Finding / Status | Linked eOffice Notes / Correspondences |",
            "| :--- | :--- | :--- |",
        ])
        for chk, st, ref in rows:
            out.append(f"| **{chk}** | {st} | {ref} |")
    if hist_bullets:
        out.extend(["", *hist_bullets])

    return out


def _check_finance_and_capacity_risks(
    root: Path,
    nit_text: str,
    fin_text: str,
    tech_md: str,
) -> list[str]:
    """Check Cartel identical rates, Estimate variance %, UVAM Capacity/Audit validity, SD/PO value, and NS Funds."""
    out: list[str] = []
    if not fin_text:
        return out

    # 1. Parse bidder Basic & min TUR from fin_text (track per item so multi-item tenders don't overwrite earlier items)
    bid_basic: dict[str, tuple[str, float]] = {}
    bid_tur: dict[str, tuple[str, float]] = {}
    by_basic: dict[tuple[str, float], list[str]] = defaultdict(list)
    by_tur: dict[tuple[str, float], list[str]] = defaultdict(list)
    seen_item_bid: set[tuple[str, str]] = set()
    item_hdr_re = re.compile(r"\|\s*([0-9A-Z]+)\s*/\s*[YN]\s*\|")
    row_re = re.compile(
        r"\|\s*([^|/\n]+?)\s*/\s*\(\s*(L\d+(?:/L\d+)*)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*"
        r"Basic\s*Rate-\s*Rs\.?\s*([\d,.]+),[^|]*\|\s*([\d,.]+)",
        re.I,
    )
    events: list[tuple[int, str, Any]] = []
    for hm in item_hdr_re.finditer(fin_text):
        events.append((hm.start(), "item", hm.group(1)))
    for rm in row_re.finditer(fin_text):
        events.append((rm.start(), "row", rm))
    events.sort(key=lambda e: e[0])
    cur_item = "default"
    for _, kind, payload in events:
        if kind == "item":
            cur_item = payload
            continue
        m = payload
        nm = m.group(1).split("-")[0].strip()
        bid_id = m.group(3)
        basic = _parse_num(m.group(5))
        tur = _parse_num(m.group(6))
        if bid_id not in bid_basic or basic < bid_basic[bid_id][1]:
            bid_basic[bid_id] = (nm, basic)
        if bid_id not in bid_tur or tur < bid_tur[bid_id][1]:
            bid_tur[bid_id] = (nm, tur)
        ikey = (cur_item, bid_id)
        if ikey not in seen_item_bid:
            seen_item_bid.add(ikey)
            by_basic[(cur_item, basic)].append(f"{nm} (`{bid_id}`)")
            by_tur[(cur_item, tur)].append(f"{nm} (`{bid_id}`)")

    # Cartel / Identical Rates Check (Part B Para 4.1)
    dup_basic = {k: fs for k, fs in by_basic.items() if len(fs) > 1}
    dup_tur = {k: fs for k, fs in by_tur.items() if len(fs) > 1}
    if dup_basic or dup_tur:
        parts = [f"Basic `Rs.{r:,.0f}`" + (f" [{it}]" if it != "default" else "") + f": {', '.join(fs)}" for (it, r), fs in dup_basic.items()] + [
            f"TUR `Rs.{r:,.0f}`" + (f" [{it}]" if it != "default" else "") + f": {', '.join(fs)}" for (it, r), fs in dup_tur.items()
        ]
        out.append(f"- **Cartel / Identical Rates (`Part B Para 4.1`)**: **⚠️ IDENTICAL RATES DETECTED** — {'; '.join(parts[:4])}")
    elif bid_tur:
        out.append(f"- **Cartel / Identical Rates (`Part B Para 4.1`)**: **PASS — All `{len(bid_tur)}` bidders quoted distinct Basic Rates and TURs**")

    # 2. Estimate Variance %, Total PO Value & 5% SD (Source: IREPS TechTab Advertised Value)
    m_qty = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,.]+)", fin_text)
    total_qty = _parse_num(m_qty.group(1)) if m_qty else 0.0
    m_est = re.search(r"Advertised\s*Value\s*\|\s*([\d,]+)", tech_md or "", re.I)
    est_total = _parse_num(m_est.group(1)) if m_est else 0.0
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)

    if bid_tur and total_qty > 0:
        l1_bid, (l1_nm, l1_tur) = min(bid_tur.items(), key=lambda kv: kv[1][1])
        app_bids = [(bid, inf) for bid, inf in bid_tur.items() if uvam_status.get(bid) == "Approved"]
        dev_bids = [(bid, inf) for bid, inf in bid_tur.items() if uvam_status.get(bid) == "Developmental"]
        elig_bids = app_bids or dev_bids
        rec_bid, (rec_nm, rec_tur) = min(elig_bids, key=lambda kv: kv[1][1]) if elig_bids else (l1_bid, (l1_nm, l1_tur))
        l1_elig = (not uvam_status) or (uvam_status.get(l1_bid) in ("Approved", "Developmental"))
        rec_val = rec_tur * total_qty
        sd_info = _compute_sr_security_deposit(rec_val)
        uncap_note = (
            f" (uncapped 5% = Rs. {sd_info['uncapped_5pct']:,.0f} only if raised under Para 10.2.1)"
            if sd_info["capped"]
            else ""
        )
        out.append(
            f"- **Estimated Contract Value & Statutory SD**: Based on `{rec_nm}` (`{rec_bid}`, `Rs.{rec_tur:,.0f}` x `{int(total_qty)}`) = "
            f"**`Rs. {rec_val:,.0f}` (`Rs. {rec_val/1e7:.2f} Cr`)**; "
            f"Statutory SD = `Rs. {sd_info['sd_amount']:,.0f}` [{sd_info['slab']}; valid 60d beyond warranty per Para 10.3]{uncap_note}"
        )
        if est_total > 0:
            est_unit = est_total / total_qty
            l1_var = round((l1_tur - est_unit) / est_unit * 100.0, 2)
            rec_var = round((rec_tur - est_unit) / est_unit * 100.0, 2)
            var_flag = " **⚠️ VARIANCE > +10% (Finance justification needed)**" if rec_var > 10.0 else ""
            l1_part = f" | L1=`{l1_var:+.2f}%`" if l1_elig else ""
            out.append(
                f"- **Rate vs. Vetted Estimate**: Est. Unit=`Rs.{est_unit:,.0f}`{l1_part} | "
                f"Lowest Eligible/Approved=`{rec_var:+.2f}%`{var_flag}"
            )

    # 3. UVAM Capacity (PA) & Quality Audit Validity
    tech_html_path = root / "ireps_tech_tabulation.html"
    _, uvam_txt = _best_uvam_md(root)
    if tech_html_path.is_file() and uvam_txt:
        tech_html = tech_html_path.read_text(encoding="utf-8", errors="replace")
        vids = sorted(set(re.findall(r"viewVendordetails\(['\"](\d+)['\"],\s*['\"]([^'\"]+)['\"]\)", tech_html)))
        cap_issues: list[str] = []
        audit_issues: list[str] = []
        checked_uv = 0
        cap_checked = 0
        qa_checked = 0
        today = datetime.now().date()
        for vid, vname in vids:
            m_blk = re.search(rf"\(ID-\s*{re.escape(vid)}\)(.*?)(?=\(ID-\s*\d+\)|\Z)", uvam_txt, re.S)
            if not m_blk:
                continue
            checked_uv += 1
            blk = m_blk.group(1)[:900]
            short_v = vname.split("-")[0].strip()
            m_cap = re.search(r"Capacity\s*\(PA\)\s*[:-]+\s*([\d,]+)", blk, re.I)
            if m_cap and total_qty > 0:
                cap_checked += 1
                cap = _parse_num(m_cap.group(1))
                if cap < total_qty:
                    cap_issues.append(f"`{short_v}` (`ID-{vid}`): Capacity `{int(cap)}` < Tender Qty `{int(total_qty)}`")
            m_qa = re.search(r"Next\s*Quality\s*Audit\s*Date\s*:\s*(\d{2}/\d{2}/\d{4})", blk, re.I)
            if m_qa:
                try:
                    qa_dt = datetime.strptime(m_qa.group(1), "%d/%m/%Y").date()
                except ValueError:
                    audit_issues.append(f"`{short_v}` (`ID-{vid}`): invalid Quality Audit date `{m_qa.group(1)}`")
                else:
                    qa_checked += 1
                    if qa_dt < today:
                        audit_issues.append(f"`{short_v}` (`ID-{vid}`): Quality Audit expired `{m_qa.group(1)}`")
        if checked_uv:
            if cap_issues or audit_issues:
                out.append(f"- **UVAM Capacity & Quality Audit**: **⚠️ REVIEW** — {'; '.join(cap_issues + audit_issues)}")
            elif qa_checked < checked_uv or (total_qty > 0 and cap_checked < checked_uv):
                out.append(
                    f"- **UVAM Capacity & Quality Audit**: **ℹ️ PARTIAL** — Checked `{checked_uv}` UVAM-matched bidder(s) "
                    f"(Capacity present for `{cap_checked}/{checked_uv}`, QA date present for `{qa_checked}/{checked_uv}`); manual check needed for missing field(s)"
                )
            else:
                out.append(f"- **UVAM Capacity & Quality Audit**: **PASS — All `{checked_uv}` UVAM-matched bidders have valid Quality Audit dates and Capacity (PA) >= Tender Qty**")

    return out


def _check_quantity_review(root: Path, eo_text: str, nit_text: str, tc_text: str) -> list[str]:
    """Verify Quantity Review using eOffice TOC page ranges (AAC Vetting, QWS/SPS, NS Indent) vs NIT/TCM."""
    out: list[str] = []
    complete_pdf = _find_eoffice_correspondence_pdf(root)
    if not eo_text or not complete_pdf:
        qty_hits = _notings_qty_fallback(root, has_corr_pdf=bool(complete_pdf))
        if qty_hits:
            return qty_hits
        return [
            "- **Quantity Review (eOffice)**: `eoffice_file_text.md` or `eoffice_correspondence.pdf` / `eoffice_complete_file.pdf` not present.",
            "- **⚠️ TECHNICAL MEMBER CERTIFICATION REQUIRED**: Automated Quantity Review could not be performed — Technical Member must certify the Quantity Review.",
        ]

    # Parse TOC lines in eoffice_file_text.md that have folio numbers/ranges (avoiding FY like 2025-26)
    qty_keywords = re.compile(r"(aac|vetting|qws|sps|indent|draft\s*proposal|quantity)", re.I)
    toc_hits: list[tuple[str, int, int]] = []
    for line in eo_text.splitlines():
        if not qty_keywords.search(line):
            continue
        m_pg = re.search(r"\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M\s+(\d{1,4})(?:-(\d{1,4}))?\b", line)
        if not m_pg:
            m_pg = re.search(r"\s+(\d{1,4})(?:-(\d{1,4}))?\s*$", line)
            if m_pg and re.fullmatch(r"(?:19|20)\d{2}-\d{2}", m_pg.group(0).strip()):
                continue
        if not m_pg:
            continue
        p_start = int(m_pg.group(1))
        p_end = int(m_pg.group(2) or m_pg.group(1))
        if 1 <= p_start <= p_end:
            cols = [c.strip() for c in re.split(r"\t+|\s{2,}", line.strip()) if c.strip()]
            title = next((c for c in cols if qty_keywords.search(c) and not re.match(r"^\d+/\d{4}/", c)), line.strip()[:80])
            toc_hits.append((title, p_start, p_end))

    if not toc_hits:
        qty_hits = _notings_qty_fallback(root, has_corr_pdf=True)
        if qty_hits:
            return qty_hits
        return [
            "- **Quantity Review (eOffice)**: No AAC/Vetting/QWS/SPS/Indent TOC entries found in `eoffice_file_text.md`.",
            "- **⚠️ TECHNICAL MEMBER CERTIFICATION REQUIRED**: Automated Quantity Review could not be performed — Technical Member must certify the Quantity Review.",
        ]

    complete_url = _quote_url_path(complete_pdf.name)
    out.append(
        "- **eOffice Quantity Review Index**: Found "
        f"`{len(toc_hits)}` relevant TOC folio(s): "
        + ", ".join(
            f"[{t} ({f'F/{s}' if s == e else f'F/{s}-{e}'})]({complete_url}#page={s + 1 if s > 0 else 1})"
            for t, s, e in toc_hits[:6]
        )
    )

    # Extract Stock vs Non-Stock quantities from NIT Item Details (before Section 3 T AND C)
    stock_qty = 0.0
    ns_qty = 0.0
    if nit_text:
        item_section = re.split(r"#\s*\*?\*?3\.\s*T AND C", _clean_nit_text(nit_text).replace("**", ""), maxsplit=1, flags=re.I)[0]
        for line in item_section.splitlines():
            clean_row = line.replace("|", "")
            m_q = re.search(r"([\d,.]+)\s*Numbe", clean_row, re.I)
            if not m_q:
                continue
            q = _parse_num(m_q.group(1))
            if re.search(r"\bSSE/", clean_row, re.I):
                ns_qty += q
            elif re.search(r"\b(?:AMM|CSD|DMM|DY\.?CMM|GSD|SR\.?DMM|CDMS)/", clean_row, re.I):
                stock_qty += q
    if stock_qty or ns_qty:
        out.append(f"- **NIT Tendered Qty Split**: Stock=`{int(stock_qty)}`, Non-Stock=`{int(ns_qty)}`, Total=`{int(stock_qty + ns_qty)}`")

    doc = pymupdf.open(complete_pdf)
    try:
        total_pages = len(doc)
        vetted_found = False
        vetted_aac_val: int | None = None
        seen_qv: set[tuple[str, str]] = set()
        qws_summary: dict[str, int] | None = None
        qws_page: int | None = None
        ns_indent_qty: int | None = None
        ns_indent_no = ""
        ns_indent_page: int | None = None

        for title, p_start, p_end in toc_hits:
            low_t = title.lower()
            # eOffice TOC page numbers can be offset by +1..+2 cover/TOC pages
            lo = max(1, p_start)
            hi = min(total_pages, p_end + 2)

            if any(k in low_t for k in ("aac approval", "aac vetting", "vetting proposed", "aac fixation")):
                for pno in range(lo, hi + 1):
                    txt = (doc[pno - 1].get_text("text") or "").strip()
                    if "quantity vetting" in txt.lower() or "aac vetted" in txt.lower():
                        vetted_found = True
                        m_qv = re.search(r"Q\.V\.NO[:\s]*([^\n]+)", txt, re.I)
                        m_dt = re.search(r"DATE[:\s]*(\d{2}\.\d{2}\.\d{4})", txt, re.I)
                        m_tot = re.search(r"TOTAL\s+([\d,]+(?:\.\d+)?)\s+Numbers", txt, re.I)
                        qv_s = re.sub(r"\s+", " ", m_qv.group(1)).strip() if m_qv else "?"
                        dt_s = m_dt.group(1) if m_dt else "?"
                        tot_val = int(round(_parse_num(m_tot.group(1)))) if m_tot else None
                        tot_s = str(tot_val) if tot_val is not None else "?"
                        if (qv_s, tot_s) in seen_qv:
                            continue
                        seen_qv.add((qv_s, tot_s))
                        if tot_val is not None:
                            vetted_aac_val = tot_val
                        out.append(
                            f"- **Finance Quantity Vetting ([`{complete_pdf.name}` p.{pno}]({complete_url}#page={pno}))**: "
                            f"`Q.V.No {qv_s}`, Date=`{dt_s}`, Vetted AAC Total=`{tot_s}` nos."
                        )

            if qws_summary is None and any(k in low_t for k in ("qws", "draft proposal", "vetting")):
                for pno in range(lo, min(hi, lo + 12) + 1):
                    txt = (doc[pno - 1].get_text("text") or "").strip()
                    if "quantity working sheet" in txt.lower():
                        # Find 7-number summary row (AAC, AAC_NCP, IP, CP, STOCK, DUES, NPQ)
                        # Prefer the last row where IP + CP - (STOCK + DUES) == NPQ (the Total row before LPR)
                        num_tok = r"([\d,]+(?:\.\d+)?)"
                        all_7 = re.findall(
                            rf"^[ \t]*{num_tok}\s+{num_tok}\s+{num_tok}\s+{num_tok}\s+{num_tok}\s+{num_tok}\s+{num_tok}[ \t]*$",
                            txt,
                            re.M,
                        )
                        valid_7 = [
                            [int(round(_parse_num(x))) for x in grp]
                            for grp in all_7
                            if abs(_parse_num(grp[2]) + _parse_num(grp[3]) - (_parse_num(grp[4]) + _parse_num(grp[5])) - _parse_num(grp[6])) < 0.5
                        ]
                        if valid_7:
                            aac, aac_ncp, ip_q, cp_q, stk, dues, npq = valid_7[-1]
                            qws_summary = {
                                "aac": aac,
                                "aac_ncp": aac_ncp,
                                "ip": ip_q,
                                "cp": cp_q,
                                "stock": stk,
                                "dues": dues,
                                "npq": npq,
                            }
                            qws_page = pno
                            break

            if ns_indent_qty is None and ("ns indent" in low_t or "indent" in low_t):
                indent_text_parts: list[str] = []
                for pno in range(lo, min(hi, lo + 4) + 1):
                    txt = (doc[pno - 1].get_text("text") or "").strip()
                    if "non-stock demand details" in txt.lower() or "schedule of requirements" in txt.lower():
                        if ns_indent_page is None:
                            ns_indent_page = pno
                        indent_text_parts.append(txt)
                if indent_text_parts:
                    joined_ns = "\n".join(indent_text_parts)
                    m_dno = re.search(r"Demand-No\.?:\s*\n?\s*([A-Z0-9-]+)", joined_ns, re.I)
                    if m_dno:
                        ns_indent_no = m_dno.group(1).strip()
                    # Sum consignee quantities like "70 Nos." in Schedule of Requirements (before Delivery Schedule text)
                    sched_part = joined_ns.split("Schedule of Requirements")[-1]
                    sched_part = re.split(r"(?:Delivery\s+Schedule|For\s+Non-Stock|Consignee\s+wise\s+Delivery)", sched_part, maxsplit=1, flags=re.I)[0]
                    qtys = [int(round(_parse_num(x))) for x in re.findall(r"\b([\d,]+(?:\.\d+)?)\s+Nos\.", sched_part, re.I)]
                    if qtys:
                        ns_indent_qty = sum(qtys)

        if not vetted_found:
            out.append("- **Finance Quantity Vetting**: Referenced in eOffice TOC, but `QUANTITY VETTING` text not extracted (check if scanned image / OCR needed).")

        if qws_summary and qws_page:
            ip_q, cp_q = qws_summary["ip"], qws_summary["cp"]
            stk, dues, npq = qws_summary["stock"], qws_summary["dues"], qws_summary["npq"]
            calc_npq = ip_q + cp_q - (stk + dues)
            math_flag = "**PASS**" if calc_npq == npq else f"**⚠️ ARITHMETIC MISMATCH (`{calc_npq} != {npq}`)**"
            aac_ncp_val = qws_summary["aac_ncp"]
            aac_match = ""
            if vetted_aac_val is not None:
                aac_res = "PASS" if aac_ncp_val == vetted_aac_val else f"⚠️ MISMATCH ({aac_ncp_val} vs {vetted_aac_val})"
                aac_match = f", Vetted AAC match={aac_res}"
            stk_match = ""
            if stock_qty:
                stk_res = "**PASS**" if npq == int(stock_qty) else f"**⚠️ MISMATCH ({npq} vs {int(stock_qty)})**"
                stk_match = f", NIT Stock match={stk_res}"
            out.append(
                f"- **Stock Quantity Working Sheet ([`{complete_pdf.name}` p.{qws_page}]({complete_url}#page={qws_page}))**: "
                f"`IP({ip_q}) + CP({cp_q}) - [Stock({stk}) + Dues({dues})] = NPQ({npq})` ({math_flag}{aac_match}{stk_match})"
            )

        if ns_indent_qty is not None and ns_indent_page:
            ns_match = ""
            if ns_qty:
                ns_match = f" — NIT Non-Stock match={'**PASS**' if ns_indent_qty == int(ns_qty) else f'**⚠️ MISMATCH ({ns_indent_qty} vs {int(ns_qty)})**'}"
            out.append(
                f"- **Non-Stock Demand/Indent ([`{complete_pdf.name}` p.{ns_indent_page}]({complete_url}#page={ns_indent_page}))**: "
                f"`{ns_indent_no or 'NS Indent'}` summed qty=`{ns_indent_qty}` nos.{ns_match}"
            )

        if qws_summary and ns_indent_qty is not None and (stock_qty or ns_qty):
            src_total = qws_summary["npq"] + ns_indent_qty
            nit_total = int(stock_qty + ns_qty)
            tot_flag = "**PASS**" if src_total == nit_total else f"**⚠️ MISMATCH (`{src_total} != {nit_total}`)**"
            out.append(f"- **Total Quantity Reconciliation**: `eOffice NPQ({qws_summary['npq']}) + NS Indent({ns_indent_qty}) = {src_total}` vs `NIT Total({nit_total})` -> {tot_flag}")

        aac_ok = (vetted_aac_val is None) or (qws_summary is not None and qws_summary["aac_ncp"] == vetted_aac_val)
        stock_ok = (stock_qty == 0) or (qws_summary is not None and qws_summary["npq"] == int(stock_qty) and vetted_found and aac_ok)
        ns_ok = (ns_qty == 0) or (ns_indent_qty is not None and ns_indent_qty == int(ns_qty))
        if not (stock_ok and ns_ok) or (qws_summary is None and ns_indent_qty is None):
            out.append(
                "- **⚠️ TECHNICAL MEMBER CERTIFICATION REQUIRED**: Automated Quantity Review could not be fully verified "
                "(missing/scanned QWS/Vetting/Indent or quantity mismatch) — Technical Member must certify the Quantity Review."
            )
        else:
            out.append("- **Quantity Review Status**: **PASS** — Automated Quantity Review verified from eOffice source folios.")
    finally:
        doc.close()

    return out


def _extract_complete_eoffice_highlights(root: Path) -> list[str]:
    """Selectively inspect eOffice Notings PDF + Correspondence/Complete PDF without full-file OCR."""
    out: list[str] = []
    notings_pdf = root / "eoffice_notings.pdf"
    if notings_pdf.is_file() and notings_pdf.stat().st_size > 0:
        ndoc = pymupdf.open(notings_pdf)
        try:
            nhits: list[str] = []
            for idx, pg in enumerate(ndoc):
                t = (pg.get_text("text") or "").strip()
                for m in re.finditer(r"(Note\s*(?:No\.?)?\s*#?\s*\d+[^\n]{0,100})", t, re.I):
                    hit_s = re.sub(r"\s+", " ", m.group(1)).strip()
                    nhits.append(f"p.{idx+1}: `{hit_s}`")
            out.append(f"- **eOffice Notings (`eoffice_notings.pdf`)**: `{len(ndoc)}` pages" + (f" ({', '.join(nhits[-8:])})" if nhits else ""))
        finally:
            ndoc.close()

    complete_pdf = _find_eoffice_correspondence_pdf(root)
    if not complete_pdf:
        return out
    doc = pymupdf.open(complete_pdf)
    try:
        total_pages = len(doc)
        out.append(f"- **eOffice Correspondence/File (`{complete_pdf.name}`)**: `{total_pages}` pages")
        # Scan last 45 pages (eOffice appends Notings at the end of Complete File)
        noting_hits: list[str] = []
        for idx in range(max(0, total_pages - 45), total_pages):
            txt = (doc[idx].get_text("text") or "").strip()
            if not txt:
                continue
            for m in re.finditer(r"(Note\s*(?:No\.?)?\s*#?\s*\d+[^\n]{0,100})", txt, re.I):
                hit_s = re.sub(r"\s+", " ", m.group(1)).strip()
                noting_hits.append(f"p.{idx+1}: `{hit_s}`")
        if noting_hits:
            out.append(f"  - Noting references: {', '.join(noting_hits[:10])}")
        # Scan key recent correspondence/noting pages generically
        tail_hits: list[str] = []
        for idx in range(max(0, total_pages - 90), total_pages):
            txt = (doc[idx].get_text("text") or "").strip()
            if any(k in txt.lower() for k in ("vetted", "funds", "udin", "law no", "estimate", "aac", "pcmm")):
                snippet = re.sub(r"\s+", " ", txt).strip()[:120]
                tail_hits.append(f"p.{idx+1}: `{snippet}`")
        if tail_hits:
            out.append(f"  - Key recent correspondence/noting pages: {len(tail_hits)} page(s) matched (e.g. {tail_hits[0]})")
    finally:
        doc.close()

    return out


def _hidden_eoffice_notings_digest(root: Path) -> str:
    """Build a hidden HTML comment containing chronological eOffice Notings for any external LLM."""
    notings_md = root / "_extracted" / "eoffice_notings.md"
    if not notings_md.is_file():
        return ""
    raw = notings_md.read_text(encoding="utf-8", errors="replace")
    cur_pg = 1
    cur_num: int | None = None
    cur_pg_num = 1
    cur_lines: list[str] = []
    cur_meta = ""
    notes: list[tuple[int, int, str, str]] = []

    def _flush() -> None:
        nonlocal cur_meta
        if cur_num is None:
            return
        cleaned_lines = [
            re.sub(r"Generated from eOffice by.*$", "", x, flags=re.I).strip()
            for x in cur_lines
        ]
        body = re.sub(r"<[^>]+>|\*+", "", " ".join(x for x in cleaned_lines if x))
        body = re.sub(r"\s+", " ", body).strip()
        if body:
            notes.append((cur_num, cur_pg_num, cur_meta, body[:200]))
        cur_meta = ""

    for ln in raw.splitlines():
        m_pg = re.match(r"^<!--\s*Page\s+(\d+)\s*-->$", ln.strip())
        if m_pg:
            cur_pg = int(m_pg.group(1))
            continue
        m_note = re.match(
            r"^#{0,3}\s*\*{0,2}(?:\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M\s+)?Note\s+No\.?\s*#(\d+)\*{0,2}(.*)$",
            ln.strip(),
            re.I,
        )
        if m_note:
            note_rest = m_note.group(2).strip()
            if re.match(r"^Attachment\s*:", note_rest, re.I):
                continue
            cand_num = int(m_note.group(1))
            if cur_num == cand_num and cur_pg != cur_pg_num and not re.sub(r"[\s*_#]+", "", note_rest):
                continue
            _flush()
            cur_num = cand_num
            cur_pg_num = cur_pg
            cur_lines = [note_rest] if note_rest else []
            m_dt = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M)", ln)
            if m_dt:
                cur_meta = m_dt.group(1)
            continue
        m_meta = re.match(r"^\*{0,2}(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M(?:\s+[^*\n]+)?)\*{0,2}$", ln.strip())
        if m_meta and cur_num is not None:
            cur_meta = m_meta.group(1).strip()
            continue
        if cur_num is not None and ln.strip():
            cur_lines.append(ln.strip())
    _flush()
    if not notes:
        return ""
    lines = [
        f"- Note #{n} (p.{pg}" + (f", {meta}" if meta else "") + f"): {txt}"
        for n, pg, meta, txt in notes
    ]
    digest_body = "\n".join(lines).replace("-->", "-- >")
    return "<!--\nEOFFICE_NOTINGS_DIGEST (for LLM History of the Case review; hidden in HTML):\n" + digest_body + "\n-->"


def _notings_qty_fallback(root: Path, has_corr_pdf: bool = False) -> list[str]:
    """Parse quantity breakdown notes (e.g. Open line + Construction = Total) in eoffice_notings.md."""
    notings_md = _read(_find_file(root, ["eoffice_notings.md"]))
    if not notings_md:
        return []
    m_nit_q = re.search(r"\|\s*\d{6,12}\s*/\s*[YN]\s*\|\s*([\d,.]+)", _read(_find_file(root, ["ireps_fin_tabulation.md"])))
    nit_tot_q = _parse_num(m_nit_q.group(1)) if m_nit_q else 0.0
    cur_pg = 1
    cur_note = ""
    cur_note_pg = 1
    note_blocks: list[tuple[str, int, str]] = []
    buf: list[str] = []
    for ln in notings_md.splitlines():
        m_pg = re.match(r"<!--\s*Page\s+(\d+)\s*-->", ln)
        if m_pg:
            cur_pg = int(m_pg.group(1))
            continue
        m_n = re.match(r"^#\s*\*?\*?Note\s*(?:No\.?)?\s*#?\s*(\d+)", ln.strip(), re.I)
        if m_n:
            if cur_note and buf:
                note_blocks.append((cur_note, cur_note_pg, "\n".join(buf)))
            cur_note = m_n.group(1)
            cur_note_pg = cur_pg
            buf = []
        elif cur_note:
            buf.append(ln)
    if cur_note and buf:
        note_blocks.append((cur_note, cur_note_pg, "\n".join(buf)))

    qty_hits: list[str] = []
    for n_no, n_pg, blk in note_blocks:
        low_b = blk.lower()
        if ("open line requirement" in low_b or "construction requirement" in low_b or "npq" in low_b or "net procurement quantity" in low_b) and re.search(r"total\s*[-:=]?\s*[\d,]+", low_b):
            m_tot = re.search(r"total\s*[-:=]?\s*([\d,]+)\s*(?:nos?|numbers?)?", blk, re.I)
            tot_v = _parse_num(m_tot.group(1)) if m_tot else 0.0
            parts_b = [re.sub(r"\s+", " ", line).strip() for line in blk.splitlines() if any(k in line.lower() for k in ("requirement", "total", "consignee"))]
            lnk = f"[Note #{n_no} (p.{n_pg})](eoffice_notings.pdf#page={n_pg})" if (root / "eoffice_notings.pdf").is_file() else f"`Note #{n_no}` (p.{n_pg})"
            match_s = ""
            if nit_tot_q and tot_v:
                match_s = f" vs NIT `{int(nit_tot_q):,}` -> **{'PASS' if abs(tot_v - nit_tot_q) < 0.5 else '⚠️ MISMATCH'}**"
            qty_hits.append(f"- **Quantity Review ({lnk})**: {' · '.join(parts_b[:4])}{match_s}")

    if qty_hits and not has_corr_pdf:
        qty_hits.append("- **Quantity Review Folios (`eoffice_correspondence.pdf`)**: Not captured locally (verified from eOffice Notings above; capture `eoffice_correspondence.pdf` if QWS/Indent folio cross-check is needed).")
    return qty_hits

