"""Offline-cached WPI / CPI-IW index store, importers, data.gov.in sync, and PVC cross-check."""

from __future__ import annotations

import csv
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

DEFAULT_INDICES_CACHE_NAME = "pvc_indices.json"
DEFAULT_WPI_2022_RESOURCE_ID = "40f128a7-a9e4-474c-83d8-a420644161b8"

_MON_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Canonical key -> regex matching official WPI/CPI-IW names and Railway TCM labels
_INDEX_KEY_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("cpi_iw", "CPI-IW (All India)", re.compile(r"cpi[\s\-]*iw|consumer\s+price\s+index.*industrial\s+workers", re.I)),
    ("plastics", "WPI Manufacture of Plastics Products", re.compile(r"manufacture\s+of\s+plastics?\s+products|plastics?\s+products", re.I)),
    ("fuel_power", "WPI Fuel & Power", re.compile(r"fuel\s*(?:&|and)\s*power", re.I)),
    ("basic_iron_steel", "WPI Manufacture of Basic Iron & Steel", re.compile(r"manufacture\s+of\s+basic\s+iron|basic\s+iron\s*(?:&|and)\s*steel", re.I)),
    ("steel_inputs", "WPI Inputs into Steel Making", re.compile(r"inputs?\s+into\s+steel\s+making", re.I)),
    ("metallic_iron", "WPI Metallic Iron", re.compile(r"metallic\s+iron", re.I)),
    ("semi_finished_steel", "WPI Semi-Finished Steel", re.compile(r"semi[\s\-]*finished\s+steel", re.I)),
]


def canonical_index_key(label: str) -> str:
    """Map a WPI/CPI-IW commodity label or TCM description to a canonical key."""
    for key, _, pat in _INDEX_KEY_RULES:
        if pat.search(label or ""):
            return key
    return ""


def parse_month_label(raw: str) -> str:
    """Normalize labels like 'Aug-26', 'AUG 2026', '2026-08', 'INDX_08_2026', '08/2026' to 'YYYY-MM'."""
    s = re.sub(r"\s+", " ", (raw or "").strip())
    if not s:
        return ""
    m_iso = re.search(r"(?<!\d)(19|20)(\d{2})[-/_](0?[1-9]|1[0-2])(?!\d)", s)
    if m_iso:
        return f"{m_iso.group(1)}{m_iso.group(2)}-{int(m_iso.group(3)):02d}"
    m_my = re.search(r"(?<!\d)(0?[1-9]|1[0-2])[-/_](20\d{2})(?!\d)", s)
    if m_my:
        return f"{m_my.group(2)}-{int(m_my.group(1)):02d}"
    m_txt = re.search(r"(?<![A-Za-z])([A-Za-z]{3,9})[\s\-.,_'/]*(20\d{2}|\d{2})(?!\d)", s)
    if m_txt:
        mo = _MON_MAP.get(m_txt.group(1)[:3].lower())
        if mo:
            yr_s = m_txt.group(2)
            yr = int(yr_s) if len(yr_s) == 4 else (2000 + int(yr_s))
            return f"{yr:04d}-{mo:02d}"
    return ""


def load_pvc_indices(root: Path) -> dict[str, Any] | None:
    """Load cached pvc_indices.json from tender dir or sibling _common_docs/."""
    for cand in (
        root / "_common_docs" / DEFAULT_INDICES_CACHE_NAME,
        root.parent / "_common_docs" / DEFAULT_INDICES_CACHE_NAME,
        root / DEFAULT_INDICES_CACHE_NAME,
    ):
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("series"), dict):
                    return data
            except (OSError, ValueError):
                continue
    return None


def _save_indices_store(out_dir: Path, store: dict[str, Any]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / DEFAULT_INDICES_CACHE_NAME
    store["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(store, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def _load_or_init_store(out_dir: Path) -> dict[str, Any]:
    target = out_dir / DEFAULT_INDICES_CACHE_NAME
    if target.is_file():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("series"), dict):
                return data
        except (OSError, ValueError):
            pass
    return {"schema_version": 1, "sources": {}, "series": {}}


def _set_point(store: dict[str, Any], series_id: str, index_key: str, ym: str, value: float) -> None:
    store.setdefault("series", {}).setdefault(series_id, {}).setdefault(index_key, {})[ym] = round(float(value), 4)


def import_wpi_csv(csv_path: Path, out_dir: Path, series: str = "2022-23") -> dict[str, int]:
    """Import a DPIIT / data.gov.in WPI CSV (supports both wide INDX/month columns and long rows)."""
    store = _load_or_init_store(out_dir)
    csv_path = Path(csv_path).expanduser().resolve()
    points = 0
    matched_keys: set[str] = set()
    with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        headers = list(reader.fieldnames or [])
        lower_map = {h.lower().strip(): h for h in headers}

        name_col = next(
            (lower_map[k] for k in ("comm_name", "commodity_name", "commodity", "name", "item", "index_name", "description") if k in lower_map),
            headers[0] if headers else "",
        )
        # Detect long format (month/year/value columns)
        ym_col = next((lower_map[k] for k in ("month_year", "period", "date", "month") if k in lower_map), "")
        yr_col = next((lower_map[k] for k in ("year", "yr") if k in lower_map), "")
        val_col = next((lower_map[k] for k in ("index_value", "index", "value", "wpi") if k in lower_map), "")

        month_cols: list[tuple[str, str]] = []
        for h in headers:
            if h == name_col:
                continue
            ym = parse_month_label(h)
            if ym:
                month_cols.append((h, ym))

        for row in reader:
            raw_name = str(row.get(name_col) or "")
            ikey = canonical_index_key(raw_name)
            if not ikey:
                continue
            if month_cols:
                for col, ym in month_cols:
                    raw_v = str(row.get(col) or "").replace(",", "").strip()
                    if not raw_v or raw_v in ("-", "NA", "N/A", "null"):
                        continue
                    try:
                        _set_point(store, series, ikey, ym, float(raw_v))
                        points += 1
                        matched_keys.add(ikey)
                    except ValueError:
                        continue
            elif ym_col and val_col:
                ym_raw = str(row.get(ym_col) or "")
                if yr_col and not re.search(r"20\d{2}", ym_raw):
                    ym_raw = f"{ym_raw} {row.get(yr_col) or ''}"
                ym = parse_month_label(ym_raw)
                raw_v = str(row.get(val_col) or "").replace(",", "").strip()
                if ym and raw_v:
                    try:
                        _set_point(store, series, ikey, ym, float(raw_v))
                        points += 1
                        matched_keys.add(ikey)
                    except ValueError:
                        continue

    store.setdefault("sources", {})[f"wpi_{series}_csv"] = csv_path.name
    _save_indices_store(out_dir, store)
    return {"points": points, "keys": len(matched_keys)}


def import_cpi_iw_csv(csv_path: Path, out_dir: Path, series: str = "cpi_iw") -> dict[str, int]:
    """Import a Labour Bureau All-India CPI-IW CSV (month/year/value columns or wide months)."""
    store = _load_or_init_store(out_dir)
    csv_path = Path(csv_path).expanduser().resolve()
    points = 0
    with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        headers = list(reader.fieldnames or [])
        lower_map = {h.lower().strip(): h for h in headers}
        ym_col = next((lower_map[k] for k in ("month_year", "period", "date", "month") if k in lower_map), "")
        yr_col = next((lower_map[k] for k in ("year", "yr") if k in lower_map), "")
        val_col = next((lower_map[k] for k in ("index_value", "index", "value", "cpi", "cpi_iw", "all_india") if k in lower_map), "")
        month_cols = [(h, parse_month_label(h)) for h in headers if parse_month_label(h)]

        for row in reader:
            if month_cols:
                for col, ym in month_cols:
                    raw_v = str(row.get(col) or "").replace(",", "").strip()
                    if raw_v:
                        try:
                            _set_point(store, series, "cpi_iw", ym, float(raw_v))
                            points += 1
                        except ValueError:
                            continue
            elif ym_col and val_col:
                ym_raw = str(row.get(ym_col) or "")
                if yr_col and not re.search(r"20\d{2}", ym_raw):
                    ym_raw = f"{ym_raw} {row.get(yr_col) or ''}"
                ym = parse_month_label(ym_raw)
                raw_v = str(row.get(val_col) or "").replace(",", "").strip()
                if ym and raw_v:
                    try:
                        _set_point(store, series, "cpi_iw", ym, float(raw_v))
                        points += 1
                    except ValueError:
                        continue

    store.setdefault("sources", {})["cpi_iw_csv"] = csv_path.name
    _save_indices_store(out_dir, store)
    return {"points": points, "keys": 1 if points else 0}


def sync_wpi_from_data_gov(
    out_dir: Path,
    api_key: str | None = None,
    resource_id: str = DEFAULT_WPI_2022_RESOURCE_ID,
    series: str = "2022-23",
    page_size: int = 1000,
    max_pages: int = 10,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Fetch official WPI monthly records from api.data.gov.in using a personal API key."""
    key = (api_key or os.environ.get("DATA_GOV_API_KEY") or "").strip()
    if not key:
        raise ValueError("Set DATA_GOV_API_KEY or pass --api-key (free key from https://data.gov.in).")
    store = _load_or_init_store(out_dir)
    points = 0
    matched_keys: set[str] = set()
    rows_seen = 0
    url = f"https://api.data.gov.in/resource/{resource_id}"
    with httpx.Client(timeout=timeout, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for page in range(max_pages):
            resp = client.get(
                url,
                params={"api-key": key, "format": "json", "limit": page_size, "offset": page * page_size},
            )
            resp.raise_for_status()
            payload = resp.json()
            records = payload.get("records") or []
            if not records:
                break
            rows_seen += len(records)
            for rec in records:
                name = str(
                    rec.get("comm_name") or rec.get("commodity_name") or rec.get("commodity")
                    or rec.get("index_name") or rec.get("description") or ""
                )
                ikey = canonical_index_key(name)
                if not ikey:
                    continue
                for k, v in rec.items():
                    ym = parse_month_label(k)
                    if not ym or v in (None, "", "-", "NA"):
                        continue
                    try:
                        _set_point(store, series, ikey, ym, float(str(v).replace(",", "")))
                        points += 1
                        matched_keys.add(ikey)
                    except ValueError:
                        continue
                ym_row = parse_month_label(str(rec.get("month_year") or rec.get("date") or f"{rec.get('month', '')} {rec.get('year', '')}"))
                val_row = rec.get("index_value") or rec.get("index") or rec.get("value")
                if ym_row and val_row not in (None, "", "-", "NA"):
                    try:
                        _set_point(store, series, ikey, ym_row, float(str(val_row).replace(",", "")))
                        points += 1
                        matched_keys.add(ikey)
                    except ValueError:
                        continue
            if len(records) < page_size:
                break

    store.setdefault("sources", {})[f"data_gov_{series}"] = resource_id
    target = _save_indices_store(out_dir, store)
    return {"path": str(target), "rows_seen": rows_seen, "points": points, "keys": sorted(matched_keys)}


def verify_tcm_indices_against_cache(
    tc_text: str,
    root: Path,
    tolerance: float = 0.05,
) -> tuple[int, list[str]]:
    """Verify labeled PVC index rows in TCM against offline-cached pvc_indices.json."""
    store = load_pvc_indices(root)
    if not store or not tc_text:
        return 0, []
    series_map: dict[str, dict[str, dict[str, float]]] = store.get("series") or {}
    if not series_map:
        return 0, []

    checked = 0
    mismatches: list[str] = []
    # Match rows like: C1 (Manufacture of Plastic products)(F/4183) | Aug-26 | 106.1
    row_pat = re.compile(
        r"\b([A-Z][01O])\s*\(([^)\n]{6,90})\)[^\n\dA-Za-z]{0,25}?(?:\([^)\n]{1,20}\))?\s*[\t| ]+\s*"
        r"([A-Za-z]{3,9}[\s\-.,']*(?:20\d{2}|\d{2}))(?:\s*\([^)\n]{1,18}\))?\s*[\t| ]+\s*(\d{2,4}(?:\.\d+)?)",
        re.I,
    )
    for m in row_pat.finditer(tc_text):
        sym, desc, mon_raw, val_raw = m.group(1).upper(), m.group(2), m.group(3), m.group(4)
        ikey = canonical_index_key(desc)
        ym = parse_month_label(mon_raw)
        if not ikey or not ym:
            continue
        ctx = tc_text[max(0, m.start() - 600) : min(len(tc_text), m.end() + 400)]
        series_id = "cpi_iw" if ikey == "cpi_iw" else ("2011-12" if "2011-12" in ctx else "2022-23")
        official = ((series_map.get(series_id) or {}).get(ikey) or {}).get(ym)
        if official is None:
            continue
        stated = float(val_raw)
        checked += 1
        if abs(stated - official) > tolerance:
            mismatches.append(
                f"Index `{sym}` ({ikey}, `{series_id}`, `{ym}`): stated `{stated}` != official cached `{official}`"
            )
    return checked, mismatches
