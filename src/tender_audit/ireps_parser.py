"""HTML-first IREPS tabulation parser with Markdown fallback."""

from __future__ import annotations

from html.parser import HTMLParser
import json
from pathlib import Path
import re
from typing import Any

from tender_audit.logging_utils import get_logger
from tender_audit.models import (
    BrandDeclaration,
    DigitalCertificate,
    FinancialQuote,
    ParsedIreps,
)

logger = get_logger(__name__)

_BID_ID_RE = re.compile(r"^(.*?)\s*\[(\d+)\]\s*$")
_VENDOR_CODE_RE = re.compile(r"^(.*?)\s*\((\d+)\)\s*(?:\d{1,3}(?:\.\d{1,3}){3}.*)?$")
_BID_IP_RE = re.compile(r"\(\d+\)\s*(\d{1,3}(?:\.\d{1,3}){3})\b")
_SERIAL_RE = re.compile(r"SERIAl\s*NUMBER\s*=\s*([A-Za-z0-9]+)", re.I)
_ITEM_HEADER_RE = re.compile(r"([A-Za-z0-9_-]+)\s*\((Goods|Service)\)", re.I)
_BID_HEADER_RE = re.compile(r"Bid\s*ID/\s*Date/Time-\s*\[(\d+)\]", re.I)
_GROUP_VALUE_RE = re.compile(r"All\s+Inclusive\s+Value\s*\(Group\).*?([\d,]+(?:\.\d+)?)", re.I)
_GROUP_RANK_RE = re.compile(r"\(\s*(L\d+)\s*\)", re.I)
_GROUP_NAME_RE = re.compile(r"Group\s*:\s*([A-Za-z0-9_-]+)", re.I)
_STD_BIDDER_CELL_RE = re.compile(r"^(.+?)\s*/\s*\(\s*(L\d+(?:/L\d+)*)\s*\)\s*/\s*\[(\d+)\]")
_STD_RATE_CELL_RE = re.compile(
    r"Basic\s*Rate-\s*Rs\.?\s*([\d,.]+).*?Uncond\.\s*Discount-\s*([\d,.]+)%.*?"
    r"(?:Packing\s*Charges-\s*Rs\.?\s*([\d,.]+).*?)?"
    r"(?:Forwarding-\s*Rs\.?\s*([\d,.]+).*?)?"
    r"(?:Freight-\s*Rs\.?\s*([\d,.]+).*?)?"
    r"GST-\s*(?:Extra\s*)?([\d,.]+)%",
    re.I | re.S,
)


class _TableExtractor(HTMLParser):
    """Stack-based HTML table extractor that captures nested tables."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self.table_contexts: list[tuple[str, str]] = []
        self._stack: list[dict[str, Any]] = []
        self._cur_item_code: str = ""
        self._cur_item_type: str = "Unknown"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            entry: dict[str, Any] = {"rows": [], "cur_row": None, "cur_cell": None}
            self.tables.append(entry["rows"])
            self.table_contexts.append((self._cur_item_code, self._cur_item_type))
            self._stack.append(entry)
        elif tag == "tr" and self._stack:
            self._stack[-1]["cur_row"] = []
        elif tag in ("td", "th") and self._stack and self._stack[-1]["cur_row"] is not None:
            self._stack[-1]["cur_cell"] = []
        elif tag in ("br", "p", "div") and self._stack and self._stack[-1]["cur_cell"] is not None:
            self._stack[-1]["cur_cell"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._stack and self._stack[-1]["cur_cell"] is not None:
            txt = " ".join("".join(self._stack[-1]["cur_cell"]).split())
            m_item = _ITEM_HEADER_RE.search(txt)
            if m_item:
                self._cur_item_code = m_item.group(1).strip()
                self._cur_item_type = "Goods" if m_item.group(2).strip().lower() == "goods" else "Service"
            self._stack[-1]["cur_row"].append(txt)
            self._stack[-1]["cur_cell"] = None
        elif tag == "tr" and self._stack and self._stack[-1]["cur_row"] is not None:
            if self._stack[-1]["cur_row"]:
                self._stack[-1]["rows"].append(self._stack[-1]["cur_row"])
            self._stack[-1]["cur_row"] = None
        elif tag == "table" and self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        if self._stack and self._stack[-1]["cur_cell"] is not None:
            self._stack[-1]["cur_cell"].append(data)


def _extract_tables_with_context(html_text: str) -> tuple[list[list[list[str]]], list[tuple[str, str]]]:
    parser = _TableExtractor()
    parser.feed(html_text)
    parser.close()
    return parser.tables, parser.table_contexts


def _extract_tables(html_text: str) -> list[list[list[str]]]:
    tables, _ = _extract_tables_with_context(html_text)
    return tables


def _to_float(val: str) -> float | None:
    cleaned = re.sub(r"[^0-9.\-]", "", (val or "").strip())
    if not cleaned or cleaned in {"-", "."}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _split_bidder_and_id(raw: str) -> tuple[str, str]:
    m = _BID_ID_RE.match((raw or "").strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return (raw or "").strip(), ""


def _parse_fin_tables(tables: list[list[list[str]]]) -> tuple[bool, list[FinancialQuote]]:
    is_group = False
    quotes: list[FinancialQuote] = []

    for tbl in tables:
        joined = " ".join(" ".join(r) for r in tbl[:3]).lower()
        if "group wise" in joined:
            is_group = True

    cur_bid_id = ""
    cur_bidder_name = ""
    cur_group_name = ""
    seen_group_keys: set[tuple[str, str, float | None]] = set()
    for tbl in tables:
        matched_header = False
        for idx, row in enumerate(tbl):
            for c_idx, cell in enumerate(row):
                m_grp = _GROUP_NAME_RE.search(cell)
                if m_grp:
                    cur_group_name = m_grp.group(1).strip()
                    cur_bid_id = ""
                    cur_bidder_name = ""
                m_hdr = _BID_HEADER_RE.search(cell)
                if m_hdr:
                    cur_bid_id = m_hdr.group(1).strip()
                    if c_idx > 0 and row[c_idx - 1].strip():
                        cur_bidder_name = row[c_idx - 1].strip()
            low_cells = [c.lower() for c in row]
            if any("all inclusive value (group)" in c or "all inclusive value(group)" in c for c in low_cells):
                is_group = True
                if cur_bid_id:
                    joined_row = " ".join(row)
                    m_val = _GROUP_VALUE_RE.search(joined_row)
                    m_rnk = _GROUP_RANK_RE.search(joined_row)
                    gval = _to_float(m_val.group(1)) if m_val else None
                    gkey = (cur_bid_id, cur_group_name, gval)
                    if gkey not in seen_group_keys:
                        seen_group_keys.add(gkey)
                        quotes.append(
                            FinancialQuote(
                                bid_id=cur_bid_id,
                                bidder_name=cur_bidder_name,
                                rank=m_rnk.group(1).upper() if m_rnk else "",
                                qty=None,
                                basic_rate=None,
                                discount_pct=None,
                                packing=None,
                                forwarding=None,
                                freight=None,
                                gst_pct=None,
                                tur=None,
                                group_value=gval,
                                is_group=True,
                                group_name=cur_group_name,
                            )
                        )
                    cur_bid_id = ""
                    cur_bidder_name = ""
                else:
                    col_map = _map_fin_columns(row)
                    for data_row in tbl[idx + 1 :]:
                        q = _row_to_quote(data_row, col_map, is_group=True, group_name=cur_group_name)
                        if q is not None:
                            quotes.append(q)
                    matched_header = True
                    break
                matched_header = True
            if any("basic rate" in c for c in low_cells) and any("rank" in c for c in low_cells):
                col_map = _map_fin_columns(row)
                for data_row in tbl[idx + 1 :]:
                    q = _row_to_quote(data_row, col_map, is_group=False, group_name=cur_group_name)
                    if q is not None:
                        quotes.append(q)
                matched_header = True
                break
        if matched_header:
            continue
        # IREPS standard inline financial rows: [Bidder / (L1) / [BidID], Qty, Basic Rate- ..., TUR, Total]
        for row in tbl:
            if len(row) < 4:
                continue
            m_bid = _STD_BIDDER_CELL_RE.search(row[0])
            m_rate = _STD_RATE_CELL_RE.search(row[2])
            if m_bid and m_rate:
                quotes.append(
                    FinancialQuote(
                        bid_id=m_bid.group(3),
                        bidder_name=m_bid.group(1).strip(),
                        rank=m_bid.group(2),
                        qty=_to_float(row[1]),
                        basic_rate=_to_float(m_rate.group(1)),
                        discount_pct=_to_float(m_rate.group(2)),
                        packing=_to_float(m_rate.group(3)) if m_rate.group(3) else 0.0,
                        forwarding=_to_float(m_rate.group(4)) if m_rate.group(4) else 0.0,
                        freight=_to_float(m_rate.group(5)) if m_rate.group(5) else 0.0,
                        gst_pct=_to_float(m_rate.group(6)),
                        tur=_to_float(row[3]),
                        group_value=_to_float(row[4]) if len(row) > 4 else None,
                        is_group=False,
                        group_name=cur_group_name,
                    )
                )

    return is_group, quotes


def _map_fin_columns(header: list[str]) -> dict[str, int]:
    col_map: dict[str, int] = {}
    for i, cell in enumerate(header):
        c = cell.lower().strip()
        if "bid id" in c or ("bidder" in c and "name" in c) or "firm" in c:
            col_map.setdefault("bidder", i)
        elif c == "rank" or "rank" in c:
            col_map.setdefault("rank", i)
        elif "qty" in c or "quantity" in c:
            col_map.setdefault("qty", i)
        elif "basic rate" in c:
            col_map.setdefault("basic_rate", i)
        elif "discount" in c:
            col_map.setdefault("discount_pct", i)
        elif "packing" in c:
            col_map.setdefault("packing", i)
        elif "forwarding" in c:
            col_map.setdefault("forwarding", i)
        elif "freight" in c:
            col_map.setdefault("freight", i)
        elif "gst" in c:
            col_map.setdefault("gst_pct", i)
        elif c == "tur" or "total unit rate" in c or "all inclusive" in c:
            if "group" in c:
                col_map.setdefault("group_value", i)
            else:
                col_map.setdefault("tur", i)
    return col_map


def _row_to_quote(row: list[str], col_map: dict[str, int], is_group: bool, group_name: str = "") -> FinancialQuote | None:
    if len(row) < 3:
        return None
    bidder_idx = col_map.get("bidder", 0)
    if bidder_idx >= len(row):
        return None
    bidder_raw = row[bidder_idx].strip()
    if not bidder_raw or bidder_raw.lower().startswith(("total", "group :", "itemcode")):
        return None
    bidder_name, bid_id = _split_bidder_and_id(bidder_raw)
    if not bid_id and not any(ch.isdigit() for ch in "".join(row)):
        return None

    def _get(key: str) -> str:
        pos = col_map.get(key)
        return row[pos].strip() if pos is not None and pos < len(row) else ""

    return FinancialQuote(
        bid_id=bid_id,
        bidder_name=bidder_name,
        rank=_get("rank"),
        qty=_to_float(_get("qty")),
        basic_rate=_to_float(_get("basic_rate")),
        discount_pct=_to_float(_get("discount_pct")),
        packing=_to_float(_get("packing")),
        forwarding=_to_float(_get("forwarding")),
        freight=_to_float(_get("freight")),
        gst_pct=_to_float(_get("gst_pct")),
        tur=_to_float(_get("tur")),
        group_value=_to_float(_get("group_value")),
        is_group=is_group,
        group_name=group_name,
    )


def _parse_tech_tables(
    tables: list[list[list[str]]],
    table_contexts: list[tuple[str, str]] | None = None,
) -> tuple[list[BrandDeclaration], list[DigitalCertificate]]:
    brands: list[BrandDeclaration] = []
    dscs: list[DigitalCertificate] = []

    seen_brands: set[tuple[str, str, str]] = set()

    for idx, tbl in enumerate(tables):
        if not tbl:
            continue
        ctx_code, ctx_type = table_contexts[idx] if table_contexts and idx < len(table_contexts) else ("", "Unknown")
        hdr = tbl[0]
        if len(hdr) >= 5 and "bidder" in hdr[0].lower() and "certificate details" in hdr[2].lower():
            for row in tbl[1:]:
                if len(row) < 5:
                    continue
                cell0 = row[0].strip()
                m_vc = _VENDOR_CODE_RE.match(cell0)
                b_name = m_vc.group(1).strip() if m_vc else cell0
                v_code = m_vc.group(2).strip() if m_vc else ""
                m_ip = _BID_IP_RE.search(cell0)
                bid_ip = m_ip.group(1).strip() if m_ip else ""
                m_sn = _SERIAL_RE.search(row[2])
                serial = m_sn.group(1).strip() if m_sn else row[2].strip()
                dscs.append(
                    DigitalCertificate(
                        bidder_name=b_name,
                        vendor_code=v_code,
                        user_details=row[1].strip(),
                        serial_number=serial,
                        issuer=row[3].strip(),
                        expiry_date=row[4].strip(),
                        bid_ip=bid_ip,
                        certificate_details=row[2].strip(),
                    )
                )
            continue

        if len(hdr) == 2 and (
            _BID_ID_RE.match(hdr[0].strip())
            or ("bidder" in hdr[0].lower() and any(k in hdr[1].lower() for k in ("brand", "make")))
        ):
            start_row = 0 if _BID_ID_RE.match(hdr[0].strip()) else 1
            for row in tbl[start_row:]:
                if len(row) != 2:
                    continue
                b_name, bid_id = _split_bidder_and_id(row[0])
                if not bid_id:
                    continue
                brand_val = row[1].strip()
                key = (bid_id, ctx_code, brand_val)
                if key not in seen_brands:
                    seen_brands.add(key)
                    brands.append(
                        BrandDeclaration(
                            bid_id=bid_id,
                            bidder_name=b_name,
                            item_code=ctx_code,
                            item_type=ctx_type,
                            brand=brand_val,
                        )
                    )

    return brands, dscs


def _parse_fin_markdown(md_text: str) -> tuple[bool, list[FinancialQuote]]:
    is_group = "all inclusive value (group)" in md_text.lower() or "group wise" in md_text.lower()
    quotes: list[FinancialQuote] = []
    header: list[str] | None = None
    col_map: dict[str, int] = {}
    cur_group = ""
    cur_bid_id = ""
    cur_bidder = ""

    for line in md_text.splitlines():
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if all(set(c) <= {"-", ":"} for c in cells if c):
            continue
        joined_line = " ".join(cells)
        m_grp = _GROUP_NAME_RE.search(joined_line)
        if m_grp:
            cur_group = m_grp.group(1).strip()
            cur_bid_id = ""
            cur_bidder = ""
        m_bh = _BID_HEADER_RE.search(joined_line)
        if m_bh:
            cur_bid_id = m_bh.group(1).strip()
            for ci, c in enumerate(cells):
                if _BID_HEADER_RE.search(c) and ci > 0 and cells[ci - 1].strip():
                    cur_bidder = cells[ci - 1].strip()
                    break
        low = joined_line.lower()
        if ("all inclusive value (group)" in low or "all inclusive value(group)" in low) and cur_bid_id:
            m_val = _GROUP_VALUE_RE.search(joined_line)
            m_rnk = _GROUP_RANK_RE.search(joined_line)
            quotes.append(
                FinancialQuote(
                    bid_id=cur_bid_id,
                    bidder_name=cur_bidder,
                    rank=m_rnk.group(1).upper() if m_rnk else "",
                    group_value=_to_float(m_val.group(1)) if m_val else None,
                    is_group=True,
                    group_name=cur_group,
                )
            )
            cur_bid_id = ""
            cur_bidder = ""
            continue
        if ("basic rate" in low or "all inclusive value" in low) and "rank" in low:
            header = cells
            col_map = _map_fin_columns(header)
            continue
        if len(cells) >= 4:
            m_bid = _STD_BIDDER_CELL_RE.search(cells[0])
            m_rate = _STD_RATE_CELL_RE.search(cells[2])
            if m_bid and m_rate:
                quotes.append(
                    FinancialQuote(
                        bid_id=m_bid.group(3),
                        bidder_name=m_bid.group(1).strip(),
                        rank=m_bid.group(2),
                        qty=_to_float(cells[1]),
                        basic_rate=_to_float(m_rate.group(1)),
                        discount_pct=_to_float(m_rate.group(2)),
                        packing=_to_float(m_rate.group(3)) if m_rate.group(3) else 0.0,
                        forwarding=_to_float(m_rate.group(4)) if m_rate.group(4) else 0.0,
                        freight=_to_float(m_rate.group(5)) if m_rate.group(5) else 0.0,
                        gst_pct=_to_float(m_rate.group(6)),
                        tur=_to_float(cells[3]),
                        group_value=_to_float(cells[4]) if len(cells) > 4 else None,
                        is_group=False,
                        group_name=cur_group,
                    )
                )
                continue
        if header is not None:
            q = _row_to_quote(cells, col_map, is_group=is_group, group_name=cur_group)
            if q is not None:
                quotes.append(q)

    return is_group, quotes


def _parse_tech_markdown(md_text: str) -> tuple[list[BrandDeclaration], list[DigitalCertificate]]:
    brands: list[BrandDeclaration] = []
    dscs: list[DigitalCertificate] = []
    seen_brands: set[tuple[str, str, str]] = set()
    in_dsc = False
    in_brand = False
    cur_item_code = ""
    cur_item_type = "Unknown"
    for line in md_text.splitlines():
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if all(set(c) <= {"-", ":"} for c in cells if c):
            continue
        joined = " ".join(cells)
        m_item = _ITEM_HEADER_RE.search(joined)
        if m_item:
            cur_item_code = m_item.group(1).strip()
            cur_item_type = "Goods" if m_item.group(2).strip().lower() == "goods" else "Service"
        if len(cells) >= 1 and "make brand" in cells[0].lower():
            in_brand = True
            in_dsc = False
            continue
        if in_brand and re.match(r"^(?:po to be placed|gst jurisdictional|industry and ownership|deviations|special eligibility|digital certificates)\b", cells[0].lower()):
            in_brand = False
        if len(cells) >= 5 and "bidder" in cells[0].lower() and "certificate details" in cells[2].lower():
            in_dsc = True
            in_brand = False
            continue
        if in_brand and len(cells) >= 2:
            b_name, bid_id = _split_bidder_and_id(cells[0])
            if bid_id:
                brand_val = cells[1].strip()
                key = (bid_id, cur_item_code, brand_val)
                if key not in seen_brands:
                    seen_brands.add(key)
                    brands.append(
                        BrandDeclaration(
                            bid_id=bid_id,
                            bidder_name=b_name,
                            item_code=cur_item_code,
                            item_type=cur_item_type,
                            brand=brand_val,
                        )
                    )
            continue
        if in_dsc and len(cells) >= 5:
            m_vc = _VENDOR_CODE_RE.match(cells[0])
            b_name = m_vc.group(1).strip() if m_vc else cells[0]
            v_code = m_vc.group(2).strip() if m_vc else ""
            m_ip = _BID_IP_RE.search(cells[0])
            bid_ip = m_ip.group(1).strip() if m_ip else ""
            m_sn = _SERIAL_RE.search(cells[2])
            serial = m_sn.group(1).strip() if m_sn else cells[2]
            dscs.append(
                DigitalCertificate(
                    bidder_name=b_name,
                    vendor_code=v_code,
                    user_details=cells[1],
                    serial_number=serial,
                    issuer=cells[3],
                    expiry_date=cells[4],
                    bid_ip=bid_ip,
                    certificate_details=cells[2],
                )
            )
    return brands, dscs


def parse_ireps_folder(folder: Path) -> ParsedIreps:
    """Parse IREPS financial and technical tabulations from HTML (or MD fallback)."""
    root = Path(folder).expanduser().resolve()
    result = ParsedIreps(tender_dir=str(root))

    fin_html = root / "ireps_fin_tabulation.html"
    fin_md = root / "ireps_fin_tabulation.md"
    if fin_html.is_file():
        result.fin_source = fin_html.name
        try:
            tables = _extract_tables(fin_html.read_text(encoding="utf-8", errors="replace"))
            result.is_group_tender, result.financial_quotes = _parse_fin_tables(tables)
        except OSError as exc:
            logger.warning("Failed to read %s: %s", fin_html, exc)
    elif fin_md.is_file():
        result.fin_source = fin_md.name
        try:
            result.is_group_tender, result.financial_quotes = _parse_fin_markdown(
                fin_md.read_text(encoding="utf-8", errors="replace")
            )
        except OSError as exc:
            logger.warning("Failed to read %s: %s", fin_md, exc)

    tech_html = root / "ireps_tech_tabulation.html"
    tech_md = root / "ireps_tech_tabulation.md"
    if tech_html.is_file():
        result.tech_source = tech_html.name
        try:
            tables, contexts = _extract_tables_with_context(tech_html.read_text(encoding="utf-8", errors="replace"))
            result.brand_declarations, result.digital_certificates = _parse_tech_tables(tables, contexts)
        except OSError as exc:
            logger.warning("Failed to read %s: %s", tech_html, exc)
    elif tech_md.is_file():
        result.tech_source = tech_md.name
        try:
            result.brand_declarations, result.digital_certificates = _parse_tech_markdown(
                tech_md.read_text(encoding="utf-8", errors="replace")
            )
        except OSError as exc:
            logger.warning("Failed to read %s: %s", tech_md, exc)

    return result


def write_parsed_ireps(folder: Path, parsed: ParsedIreps | None = None) -> Path:
    """Parse IREPS tabulations in folder and write <folder>/_parsed_ireps.json."""
    root = Path(folder).expanduser().resolve()
    data = parsed if parsed is not None else parse_ireps_folder(root)
    out_path = root / "_parsed_ireps.json"
    out_path.write_text(json.dumps(data.to_dict(), indent=2), encoding="utf-8")
    return out_path
