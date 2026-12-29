"""Reusable IREPS direct PO PDF downloader with caching and %PDF validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, UTC
from pathlib import Path
from typing import Any

from tender_audit.logging_utils import get_logger

logger = get_logger(__name__)

_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
_BASE_URL = "https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO"

# Empirically verified: NER="04", SR="06", SCR="07"
# Standard CRIS/iMMS 2-digit codes for other Indian Railways zones/PUs
RLY_CODE_MAP: dict[str, str] = {
    "CR": "01",
    "ER": "02",
    "NR": "03",
    "NER": "04",   # Empirically verified (26265053102754)
    "NFR": "05",
    "SR": "06",    # Empirically verified (03265469202523)
    "SCR": "07",   # Empirically verified (60267156105137)
    "SER": "08",
    "WR": "09",
    "ECOR": "10",
    "ECR": "11",
    "NCR": "12",
    "NWR": "13",
    "SECR": "14",
    "SWR": "15",
    "WCR": "16",
    "MR": "17",
    "ICF": "18",
    "RCF": "19",
    "CLW": "20",
    "BLW": "21",
    "DLW": "21",
    "MCF": "22",
    "RWF": "23",
    "PLW": "24",
    "COFMOW": "25",
    "CORE": "26",
}

_RLY_ALIASES: dict[str, str] = {
    "CENTRAL RAILWAY": "01",
    "EASTERN RAILWAY": "02",
    "NORTHERN RAILWAY": "03",
    "NORTH EASTERN RAILWAY": "04",
    "NORTHEAST FRONTIER RAILWAY": "05",
    "SOUTHERN RAILWAY": "06",
    "S.RLY": "06",
    "SRLY": "06",
    "SOUTH CENTRAL RAILWAY": "07",
    "SOUTH EASTERN RAILWAY": "08",
    "WESTERN RAILWAY": "09",
    "EAST COAST RAILWAY": "10",
    "EAST CENTRAL RAILWAY": "11",
    "NORTH CENTRAL RAILWAY": "12",
    "NORTH WESTERN RAILWAY": "13",
    "SOUTH EAST CENTRAL RAILWAY": "14",
    "SOUTH WESTERN RAILWAY": "15",
    "WEST CENTRAL RAILWAY": "16",
    "INTEGRAL COACH FACTORY": "18",
    "RAIL COACH FACTORY": "19",
}


def normalize_rly_code(rly: str) -> str | None:
    """Normalize a Railway abbreviation, full name, or 1-2 digit code to a 2-digit string."""
    if not rly:
        return None
    s = re.sub(r"\s+", " ", rly.strip()).upper()
    if re.fullmatch(r"\d{1,2}", s):
        return f"{int(s):02d}"
    s_clean = s.replace(".", "").replace(" ", "")
    if s_clean in RLY_CODE_MAP:
        return RLY_CODE_MAP[s_clean]
    if s in _RLY_ALIASES:
        return _RLY_ALIASES[s]
    if s_clean in _RLY_ALIASES:
        return _RLY_ALIASES[s_clean]
    return None


def extract_po_year(po_date: str | date | None = None, po_no: str | None = None) -> list[int]:
    """Extract candidate calendar year(s) from po_date or fallback to PO digits 3-4."""
    years: list[int] = []
    if isinstance(po_date, (date, datetime)):
        years.append(po_date.year)
    elif isinstance(po_date, str) and po_date.strip():
        s = po_date.strip()
        for fmt in ("%d-%b-%y", "%d-%b-%Y", "%d.%m.%Y", "%d/%m/%Y", "%d/%m/%y", "%d.%m.%y", "%Y-%m-%d"):
            try:
                years.append(datetime.strptime(s, fmt).year)
                break
            except ValueError:
                continue
        if not years:
            m_yr = re.search(r"\b(20\d{2})\b", s)
            if m_yr:
                years.append(int(m_yr.group(1)))

    if not years and po_no:
        digits = re.sub(r"\D", "", po_no)
        if len(digits) >= 4:
            yy = int(digits[2:4])
            if 15 <= yy <= 35:
                years.extend([2000 + yy, 2000 + yy + 1])

    if not years:
        years.append(datetime.now().year)
    return list(dict.fromkeys(years))


def build_po_pdf_url(po_no: str, year: int, rly_code: str) -> str:
    """Build direct IREPS MMIS PO PDF URL preserving leading zeros."""
    return f"{_BASE_URL}/{int(year)}/{int(rly_code):02d}/{po_no.strip()}.pdf"


def _normalize_ma_id(ma_id: str) -> str:
    """Normalize a Modification Advice ID (e.g. '005106', '5106', or '{PO}_005106') to a 6-digit string."""
    raw = ma_id.strip()
    if "_" in raw:
        raw = raw.rsplit("_", 1)[-1].strip()
    if raw.isdigit() and len(raw) <= 6:
        return f"{int(raw):06d}"
    return raw


def build_ma_pdf_url(po_no: str, ma_id: str, year: int, rly_code: str) -> str:
    """Build direct IREPS MMIS Modification Advice PDF URL preserving leading zeros."""
    ma_clean = _normalize_ma_id(ma_id)
    return f"{_BASE_URL}/{int(year)}/{int(rly_code):02d}/{po_no.strip()}_{ma_clean}.pdf"


def candidate_ma_urls(
    po_no: str,
    ma_id: str,
    *,
    year: int | None = None,
    rly_code: str | None = None,
    po_date: str | date | None = None,
    ma_date: str | date | None = None,
    probe_adjacent_years: bool = True,
) -> list[tuple[int, str, str]]:
    """Return ordered list of (year, rly_code, url) candidates for a Modification Advice PDF."""
    ma_clean = _normalize_ma_id(ma_id)
    base_cands = candidate_po_urls(
        po_no,
        year=year,
        rly_code=rly_code,
        po_date=po_date,
        probe_adjacent_years=probe_adjacent_years,
    )
    out: list[tuple[int, str, str]] = []
    seen: set[tuple[int, str]] = set()
    for y, c, _ in base_cands:
        seen.add((y, c))
        out.append((y, c, build_ma_pdf_url(po_no, ma_clean, y, c)))
    if ma_date is not None:
        codes = list(dict.fromkeys(c for _, c, _ in base_cands))
        for my in extract_po_year(po_date=ma_date):
            for c in codes:
                if (my, c) not in seen:
                    seen.add((my, c))
                    out.append((my, c, build_ma_pdf_url(po_no, ma_clean, my, c)))
    return out


def candidate_po_urls(
    po_no: str,
    *,
    year: int | None = None,
    rly_code: str | None = None,
    po_date: str | date | None = None,
    probe_adjacent_years: bool = True,
) -> list[tuple[int, str, str]]:
    """Return ordered list of (year, rly_code, url) candidates."""
    years = [int(year)] if year is not None else extract_po_year(po_date=po_date, po_no=po_no)
    if probe_adjacent_years and years:
        base_y = years[0]
        for adj in (base_y - 1, base_y + 1):
            if adj not in years:
                years.append(adj)

    codes: list[str] = []
    if rly_code:
        norm_c = normalize_rly_code(rly_code)
        if norm_c:
            codes.append(norm_c)
    if not codes:
        codes = [
            "06", "04", "07", "01", "02", "03", "05", "08", "09", "10",
            "11", "12", "13", "14", "15", "16", "17", "18", "19", "20",
            "21", "22", "23", "24", "25", "26",
        ]

    out: list[tuple[int, str, str]] = []
    for y in years:
        for c in codes:
            out.append((y, c, build_po_pdf_url(po_no, y, c)))
    return out


def download_po_pdf(
    po_no: str,
    *,
    cache_dir: str | Path,
    year: int | None = None,
    rly_code: str | None = None,
    po_date: str | date | None = None,
    force: bool = False,
    timeout: float = 20.0,
    probe_adjacent_years: bool = True,
    fallback_probe_zones: bool = False,
) -> dict[str, Any]:
    """Download an IREPS PO PDF with local caching, atomic write, and %PDF validation."""
    po_clean = po_no.strip()
    if not re.fullmatch(r"\d{10,18}", po_clean):
        return {
            "status": "not_found",
            "po_no": po_clean,
            "path": "",
            "url": "",
            "year": None,
            "rly_code": "",
            "size_bytes": 0,
            "sha256": "",
            "error": f"Invalid PO number format: {po_clean!r}",
        }
    cdir = Path(cache_dir).expanduser().resolve()
    cdir.mkdir(parents=True, exist_ok=True)
    pdf_path = cdir / f"{po_clean}.pdf"
    meta_path = cdir / f"{po_clean}.meta.json"

    if not force and pdf_path.is_file() and pdf_path.stat().st_size >= 1024:
        with pdf_path.open("rb") as fh:
            if fh.read(4) == b"%PDF":
                meta: dict[str, Any] = {}
                if meta_path.is_file():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        logger.warning("Failed to read PO meta %s: %s", meta_path, exc)
                        meta = {}
                return {
                    "status": "cached",
                    "po_no": po_clean,
                    "path": str(pdf_path),
                    "url": meta.get("url", ""),
                    "year": meta.get("year"),
                    "rly_code": meta.get("rly_code", ""),
                    "size_bytes": pdf_path.stat().st_size,
                    "sha256": meta.get("sha256", ""),
                    "error": "",
                }

    cands = candidate_po_urls(
        po_clean,
        year=year,
        rly_code=rly_code,
        po_date=po_date,
        probe_adjacent_years=probe_adjacent_years,
    )
    if fallback_probe_zones and rly_code:
        existing_urls = {u for _, _, u in cands}
        for y, c, u in candidate_po_urls(po_clean, year=year, rly_code=None, po_date=po_date, probe_adjacent_years=False):
            if u not in existing_urls:
                cands.append((y, c, u))

    last_err = "No candidate URLs"
    for y, c, url in cands:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code} on {url}"
            continue
        except (urllib.error.URLError, OSError, ValueError) as e:
            last_err = f"{type(e).__name__}: {e}"
            logger.warning("PO PDF download failed for %s (%s): %s", po_clean, url, last_err)
            continue

        if not data.startswith(b"%PDF") or len(data) < 1024:
            last_err = f"Invalid PDF payload ({len(data)} bytes) from {url}"
            continue

        sha = hashlib.sha256(data).hexdigest()
        fd, tmp_name = tempfile.mkstemp(dir=cdir, prefix=f".{po_clean}_", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as tmp_f:
                tmp_f.write(data)
            os.replace(tmp_name, pdf_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        meta_obj = {
            "po_no": po_clean,
            "url": url,
            "year": y,
            "rly_code": c,
            "size_bytes": len(data),
            "sha256": sha,
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        meta_path.write_text(json.dumps(meta_obj, indent=2), encoding="utf-8")
        return {
            "status": "downloaded",
            "po_no": po_clean,
            "path": str(pdf_path),
            "url": url,
            "year": y,
            "rly_code": c,
            "size_bytes": len(data),
            "sha256": sha,
            "error": "",
        }

    return {
        "status": "not_found",
        "po_no": po_clean,
        "path": "",
        "url": "",
        "year": None,
        "rly_code": "",
        "size_bytes": 0,
        "sha256": "",
        "error": last_err,
    }


def parse_po_pdf_text(text: str) -> dict[str, Any]:
    """Parse structured PO fields (po_no, po_date, tender_no, tender_open_date, basic_rate, freight, gst_pct, all_in_rate, qty) from text."""
    out: dict[str, Any] = {
        "po_no": None,
        "po_date": None,
        "tender_no": None,
        "tender_open_date": None,
        "basic_rate": None,
        "freight": None,
        "gst_pct": None,
        "all_in_rate": None,
        "qty": None,
    }
    if not text:
        return out

    m_po = re.search(r"P\.?O\.?\s*No\.?\s*[:.]?\s*(\d{12,16})(?:\s+dated\s+([0-9A-Za-z/-]+))?", text, re.I)
    if m_po:
        out["po_no"] = m_po.group(1).strip()
        if m_po.group(2):
            out["po_date"] = m_po.group(2).strip()

    m_tnd = re.search(r"Tender\s*No\.?\s*[:.]?\s*([A-Z0-9/-]+?)\s+opened\s+on\s+(\d{2})[./](\d{2})[./](\d{2,4})", text, re.I)
    if m_tnd:
        out["tender_no"] = m_tnd.group(1).strip()
        yy = m_tnd.group(4)
        yr = yy if len(yy) == 4 else f"20{yy}"
        out["tender_open_date"] = f"{m_tnd.group(2)}/{m_tnd.group(3)}/{yr}"

    m_basic = re.search(r"Basic\s*Rate\s*[:.]?\s*Rs\.?\s*([\d,]+(?:\.\d+)?)", text, re.I)
    if m_basic:
        out["basic_rate"] = float(m_basic.group(1).replace(",", ""))

    m_fr = re.search(r"Freight\s*[:\-\n]\s*(?:Rs\.?\s*([\d,]+(?:\.\d+)?)|NIL|Free\s+delivery|Included)", text, re.I)
    if m_fr:
        out["freight"] = float(m_fr.group(1).replace(",", "")) if m_fr.group(1) else 0.0

    m_gst = re.search(r"\bGST\s*(?:@|:)?\s*(\d{1,2}(?:\.\d+)?)\s*%", text, re.I)
    if not m_gst:
        m_gst = re.search(r"\bGST\s*(?:@|:)\s*(\d{1,2}(?:\.\d+)?)\b", text, re.I)
    if m_gst:
        out["gst_pct"] = float(m_gst.group(1))

    m_qty = re.search(r"(?:Item\s*Qty|Total\s*Qty|Quantity)\s*[:.]?\s*([\d,]+(?:\.\d+)?)\s*(?:Nos?|SET|KGS?|MT|MTR|PAIRS?|EACH|LTR)\b", text, re.I)
    if m_qty:
        out["qty"] = float(m_qty.group(1).replace(",", ""))

    m_val = re.search(r"Total\s*Order\s*Value\s*[:.]?\s*Rs\.?\s*([\d,]+(?:\.\d+)?)", text, re.I)
    if m_val and out["qty"] and out["qty"] > 0:
        tot_v = float(m_val.group(1).replace(",", ""))
        out["all_in_rate"] = round(tot_v / out["qty"], 4)
    elif out["basic_rate"] is not None and out["gst_pct"] is not None:
        fr_v = out["freight"] or 0.0
        out["all_in_rate"] = round((out["basic_rate"] + fr_v) * (1.0 + out["gst_pct"] / 100.0), 4)

    if out["freight"] is None and out["all_in_rate"] and out["basic_rate"] and out["gst_pct"] is not None:
        implied_fr = (out["all_in_rate"] / (1.0 + out["gst_pct"] / 100.0)) - out["basic_rate"]
        out["freight"] = round(max(0.0, implied_fr), 2)

    return out


def extract_po_pvc_terms(text: str) -> dict[str, Any]:
    """Extract PVC applicability, formula weights, base year, and lag wording from full PO PDF text."""
    out: dict[str, Any] = {
        "pvc_applicable": None,
        "formula_in_annexure": False,
        "formula_raw": None,
        "fixed_weight": None,
        "variable_weights": [],
        "base_year": None,
        "lag_months": None,
    }
    if not text:
        return out
    norm = re.sub(r"\s+", " ", text)

    m_app = re.search(r"\bPVC\s*:\s*(NOT\s+APPLICABLE|APPLICABLE)\b", norm, re.I)
    if m_app:
        out["pvc_applicable"] = "NOT" not in m_app.group(1).upper()
    elif re.search(r"Price\s*Variation\s*Clause\s+is\s+not\s+applicable", norm, re.I):
        out["pvc_applicable"] = False
    elif re.search(r"Price\s*Variation\s*Clause\s+is\s+applicable", norm, re.I):
        out["pvc_applicable"] = True

    m_f = re.search(
        r"P\s*1\s*=\s*[\[\(\{]*\s*P\s*[0O]\s*/\s*100\s*[\]\)\}]?\s*[xX×\*]\s*[\[\(\{]([^\]\}]{5,180})[\]\}]",
        norm,
        re.I,
    )
    if m_f:
        raw_eq = m_f.group(0).strip()
        body = m_f.group(1)
        out["formula_raw"] = raw_eq
        m_fix = re.match(r"^\s*([\d.]+)\s*\+", body)
        if m_fix:
            out["fixed_weight"] = float(m_fix.group(1))
        var_w: list[float] = []
        for w_str in re.findall(r"\(\s*([\d.]+)\s*[xX×\*]\s*[A-Za-zIl]\s*[1Il]\s*/\s*[A-Za-z]\s*[0O]\s*\)", body):
            var_w.append(float(w_str))
        out["variable_weights"] = var_w

        ctx = norm[max(0, m_f.start() - 250) : min(len(norm), m_f.end() + 1400)]
        m_by = re.search(r"\b(2011-12|2022-23)\b", ctx)
        if m_by:
            out["base_year"] = m_by.group(1)
        if re.search(r"preceding\s+(?:the\s+)?(?:two|2)\s+months?", ctx, re.I):
            out["lag_months"] = 2
        elif re.search(r"month\s+just\s+preceding\s+the\s+month", ctx, re.I):
            out["lag_months"] = 1
    elif re.search(r"as\s+per\s+PVC\s+annexure", norm, re.I):
        out["formula_in_annexure"] = True

    return out


def parse_po_pdf_rates(pdf_path: str | Path) -> dict[str, Any]:
    """Extract text from a signed IREPS PO PDF using pymupdf and parse structured rate & PVC fields."""
    import pymupdf

    p = Path(pdf_path).expanduser().resolve()
    doc = pymupdf.open(p)
    try:
        head_txt = "\n".join(pg.get_text("text") or "" for pg in doc[:3])
        full_txt = "\n".join(pg.get_text("text") or "" for pg in doc[:15])
    finally:
        doc.close()
    out = parse_po_pdf_text(head_txt)
    out["pvc"] = extract_po_pvc_terms(full_txt)
    return out


def extract_pdf_text_with_ocr(pdf_path: str | Path, max_pages: int = 5) -> tuple[str, str]:
    """Extract text from a PDF via pymupdf, falling back to RapidOCR or Tesseract for rasterized PDFs."""
    import pymupdf

    p = Path(pdf_path).expanduser().resolve()
    doc = pymupdf.open(p)
    try:
        pages = list(doc[:max_pages])
        native_parts = [(pg.get_text("text") or "").strip() for pg in pages]
        native_txt = "\n".join(part for part in native_parts if part).strip()
        if len(native_txt) >= 40:
            return native_txt, "pymupdf"

        png_pages: list[bytes] = []
        for pg in pages:
            pix = pg.get_pixmap(dpi=180)
            png_pages.append(pix.tobytes("png"))
    finally:
        doc.close()

    # 1. Try RapidOCR if available
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        engine = RapidOCR()
        ocr_parts: list[str] = []
        for png_bytes in png_pages:
            res, _ = engine(png_bytes)
            if res:
                ocr_parts.append("\n".join(str(item[1]) for item in res if len(item) >= 2 and item[1]))
        ocr_txt = "\n".join(part for part in ocr_parts if part).strip()
        if ocr_txt:
            return ocr_txt, "rapidocr"
    except (ImportError, RuntimeError, OSError, ValueError) as exc:
        logger.debug("RapidOCR fallback unavailable/failed: %s", exc)

    # 2. Fallback to pytesseract + Pillow
    try:
        import io
        import pytesseract  # type: ignore
        from PIL import Image  # type: ignore

        tess_parts: list[str] = []
        for png_bytes in png_pages:
            with Image.open(io.BytesIO(png_bytes)) as img:
                t = (pytesseract.image_to_string(img) or "").strip()
                if t:
                    tess_parts.append(t)
        tess_txt = "\n".join(tess_parts).strip()
        if tess_txt:
            return tess_txt, "tesseract"
    except (ImportError, RuntimeError, OSError, ValueError) as exc:
        logger.debug("Tesseract fallback unavailable/failed: %s", exc)

    return native_txt, "none"


def parse_ma_pdf_text(text: str) -> dict[str, Any]:
    """Parse structured fields from an IREPS Modification Advice (MA) text."""
    out: dict[str, Any] = {
        "ma_id": None,
        "ma_date": None,
        "po_no": None,
        "po_date": None,
        "amendments": [],
    }
    if not text:
        return out

    m_ma = re.search(r"M\.?A\.?\s*No\.?\s*[:.]?\s*(?:\d{12,16}_)?(\d{4,8})(?:\s+dated\s+([0-9A-Za-z/-]+))?", text, re.I)
    if m_ma:
        out["ma_id"] = _normalize_ma_id(m_ma.group(1))
        if m_ma.group(2):
            out["ma_date"] = m_ma.group(2).strip()

    m_po = re.search(r"P\.?O\.?\s*No\.?\s*[:.]?\s*(\d{12,16})(?:\s+(?:dt\.?|dated)\s+([0-9A-Za-z/-]+))?", text, re.I)
    if m_po:
        out["po_no"] = m_po.group(1).strip()
        if m_po.group(2):
            out["po_date"] = m_po.group(2).strip()

    for m_sr in re.finditer(r"(?:^|\n)\s*(0\d{2})\s*[|\s]+([^\n]+)", text):
        out["amendments"].append({"sr_no": m_sr.group(1), "text": re.sub(r"\s+", " ", m_sr.group(2)).strip()})

    return out


def download_ma_pdf(
    po_no: str,
    ma_id: str,
    *,
    cache_dir: str | Path,
    year: int | None = None,
    rly_code: str | None = None,
    po_date: str | date | None = None,
    ma_date: str | date | None = None,
    force: bool = False,
    timeout: float = 20.0,
    probe_adjacent_years: bool = True,
    fallback_probe_zones: bool = False,
    extract_text: bool = True,
) -> dict[str, Any]:
    """Download an IREPS Modification Advice PDF with caching, %PDF validation, and OCR fallback."""
    po_clean = po_no.strip()
    ma_clean = _normalize_ma_id(ma_id)
    if not re.fullmatch(r"\d{10,18}", po_clean) or not re.fullmatch(r"[A-Za-z0-9]{1,12}", ma_clean):
        return {
            "status": "not_found",
            "po_no": po_clean,
            "ma_id": ma_clean,
            "path": "",
            "url": "",
            "year": None,
            "rly_code": "",
            "size_bytes": 0,
            "sha256": "",
            "error": f"Invalid PO/MA format: {po_clean!r} / {ma_clean!r}",
        }
    stem = f"{po_clean}_{ma_clean}"
    cdir = Path(cache_dir).expanduser().resolve()
    cdir.mkdir(parents=True, exist_ok=True)
    pdf_path = cdir / f"{stem}.pdf"
    meta_path = cdir / f"{stem}.meta.json"
    txt_path = cdir / f"{stem}.txt"

    def _attach_text(res_dict: dict[str, Any], cached_meta: dict[str, Any]) -> dict[str, Any]:
        if not extract_text:
            return res_dict
        if not force and txt_path.is_file():
            txt = txt_path.read_text(encoding="utf-8", errors="replace")
            method = cached_meta.get("ocr_method", "cached_txt")
        else:
            txt, method = extract_pdf_text_with_ocr(pdf_path)
            if txt:
                txt_path.write_text(txt, encoding="utf-8")
            if meta_path.is_file():
                try:
                    m_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    logger.warning("Failed to read MA meta %s: %s", meta_path, exc)
                    m_obj = {}
                m_obj["ocr_method"] = method
                meta_path.write_text(json.dumps(m_obj, indent=2), encoding="utf-8")
        res_dict["text"] = txt
        res_dict["ocr_method"] = method
        res_dict["parsed"] = parse_ma_pdf_text(txt)
        return res_dict

    if not force and pdf_path.is_file() and pdf_path.stat().st_size >= 1024:
        with pdf_path.open("rb") as fh:
            if fh.read(4) == b"%PDF":
                meta: dict[str, Any] = {}
                if meta_path.is_file():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        logger.warning("Failed to read cached MA meta %s: %s", meta_path, exc)
                        meta = {}
                out_cached: dict[str, Any] = {
                    "status": "cached",
                    "po_no": po_clean,
                    "ma_id": ma_clean,
                    "path": str(pdf_path),
                    "url": meta.get("url", ""),
                    "year": meta.get("year"),
                    "rly_code": meta.get("rly_code", ""),
                    "size_bytes": pdf_path.stat().st_size,
                    "sha256": meta.get("sha256", ""),
                    "error": "",
                }
                return _attach_text(out_cached, meta)

    cands = candidate_ma_urls(
        po_clean,
        ma_clean,
        year=year,
        rly_code=rly_code,
        po_date=po_date,
        ma_date=ma_date,
        probe_adjacent_years=probe_adjacent_years,
    )
    if fallback_probe_zones and rly_code:
        existing_urls = {u for _, _, u in cands}
        for y, c, u in candidate_ma_urls(
            po_clean,
            ma_clean,
            year=year,
            rly_code=None,
            po_date=po_date,
            ma_date=ma_date,
            probe_adjacent_years=False,
        ):
            if u not in existing_urls:
                cands.append((y, c, u))

    last_err = "No candidate URLs"
    for y, c, url in cands:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code} on {url}"
            continue
        except (urllib.error.URLError, OSError, ValueError) as e:
            last_err = f"{type(e).__name__}: {e}"
            logger.warning("MA PDF download failed for %s (%s): %s", stem, url, last_err)
            continue

        if not data.startswith(b"%PDF") or len(data) < 1024:
            last_err = f"Invalid PDF payload ({len(data)} bytes) from {url}"
            continue

        sha = hashlib.sha256(data).hexdigest()
        fd, tmp_name = tempfile.mkstemp(dir=cdir, prefix=f".{stem}_", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as tmp_f:
                tmp_f.write(data)
            os.replace(tmp_name, pdf_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        meta_obj: dict[str, Any] = {
            "po_no": po_clean,
            "ma_id": ma_clean,
            "url": url,
            "year": y,
            "rly_code": c,
            "size_bytes": len(data),
            "sha256": sha,
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        meta_path.write_text(json.dumps(meta_obj, indent=2), encoding="utf-8")
        out_dl: dict[str, Any] = {
            "status": "downloaded",
            "po_no": po_clean,
            "ma_id": ma_clean,
            "path": str(pdf_path),
            "url": url,
            "year": y,
            "rly_code": c,
            "size_bytes": len(data),
            "sha256": sha,
            "error": "",
        }
        return _attach_text(out_dl, meta_obj)

    return {
        "status": "not_found",
        "po_no": po_clean,
        "ma_id": ma_clean,
        "path": "",
        "url": "",
        "year": None,
        "rly_code": "",
        "size_bytes": 0,
        "sha256": "",
        "error": last_err,
    }


def parse_poview_html(html_text: str, base_url: str = "https://www.ireps.gov.in") -> dict[str, Any]:
    """Parse an IREPS POVIEW HTML page listing a Purchase Order and its Modification Advices."""
    out: dict[str, Any] = {
        "po_no": None,
        "po_date": None,
        "po_url": None,
        "year": None,
        "rly_code": None,
        "mas": [],
    }
    if not html_text:
        return out

    for m_a in re.finditer(r"<a\b[^>]*?href\s*=\s*['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", html_text, re.I | re.S):
        href = m_a.group(1).strip()
        label = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m_a.group(2))).strip()
        full_url = urllib.parse.urljoin(base_url, href)
        m_path = re.search(r"/MMIS/PO/(\d{4})/(\d{2})/([^/]+)\.pdf$", full_url, re.I)
        yr = int(m_path.group(1)) if m_path else None
        rc = m_path.group(2) if m_path else None
        stem = m_path.group(3) if m_path else ""

        if "_" in stem or re.search(r"\bM\.?A\.?\s*No", label, re.I):
            ma_no = stem if "_" in stem else ""
            ma_id = _normalize_ma_id(stem) if "_" in stem else ""
            if not ma_id:
                m_lbl_ma = re.search(r"(?:\d{12,16}_)?(\d{4,8})", label)
                if m_lbl_ma:
                    ma_id = _normalize_ma_id(m_lbl_ma.group(1))
            m_dt = re.search(r"(?:dt\.?|dated)\s*([0-9A-Za-z/-]+)", label, re.I)
            ma_dt = m_dt.group(1).strip() if m_dt else None
            out["mas"].append(
                {
                    "ma_id": ma_id,
                    "ma_no": ma_no or (f"{out['po_no']}_{ma_id}" if out["po_no"] and ma_id else ma_id),
                    "ma_date": ma_dt,
                    "url": full_url,
                    "year": yr,
                    "rly_code": rc,
                }
            )
        elif stem or re.search(r"\bP\.?O\.?\s*No", label, re.I):
            po_no = stem
            if not po_no:
                m_lbl_po = re.search(r"\b(\d{12,16})\b", label)
                if m_lbl_po:
                    po_no = m_lbl_po.group(1)
            m_dt = re.search(r"(?:dt\.?|dated)\s*([0-9A-Za-z/-]+)", label, re.I)
            out["po_no"] = po_no or None
            out["po_date"] = m_dt.group(1).strip() if m_dt else None
            out["po_url"] = full_url
            out["year"] = yr
            out["rly_code"] = rc

    if not out["po_no"] and out["mas"]:
        first_ma_no = out["mas"][0].get("ma_no", "")
        if "_" in first_ma_no:
            out["po_no"] = first_ma_no.split("_", 1)[0]
    if out["po_no"]:
        for m_item in out["mas"]:
            if not m_item.get("ma_no") or "_" not in str(m_item["ma_no"]):
                if m_item.get("ma_id"):
                    m_item["ma_no"] = f"{out['po_no']}_{m_item['ma_id']}"

    return out


def fetch_poview(source: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch and parse an IREPS POVIEW page from an http(s) URL, local HTML path, or HTML string."""
    src = source.strip()
    if re.match(r"^https?://", src, re.I):
        req = urllib.request.Request(src, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html_text = resp.read().decode("utf-8", errors="replace")
        return parse_poview_html(html_text, base_url=src)
    p = Path(src).expanduser()
    if p.is_file():
        return parse_poview_html(p.read_text(encoding="utf-8", errors="replace"))
    return parse_poview_html(src)
