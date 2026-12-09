"""Reusable IREPS direct PO PDF downloader with caching and %PDF validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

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
        codes = ["06", "04", "07", "01", "02", "03", "05", "08", "09", "10", "11", "12", "13", "14", "15", "16"]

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
                    except Exception:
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
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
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
            "fetched_at": datetime.now(timezone.utc).isoformat(),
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

    m_gst = re.search(r"GST\s*@?\s*(\d{1,2}(?:\.\d+)?)\s*%?", text, re.I)
    if m_gst:
        out["gst_pct"] = float(m_gst.group(1))

    m_qty = re.search(r"(?:Item\s*Qty|Total\s*Qty|Quantity)\s*[:.]?\s*([\d,]+(?:\.\d+)?)\s*Nos?", text, re.I)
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


def parse_po_pdf_rates(pdf_path: str | Path) -> dict[str, Any]:
    """Extract text from a signed IREPS PO PDF using pymupdf and parse structured rate fields."""
    import pymupdf

    p = Path(pdf_path).expanduser().resolve()
    doc = pymupdf.open(p)
    try:
        txt = "\n".join(pg.get_text("text") or "" for pg in doc[:3])
    finally:
        doc.close()
    return parse_po_pdf_text(txt)
