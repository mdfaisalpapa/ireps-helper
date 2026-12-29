"""Offline-cached Southern Railway Stores Policy Circulars sync & tender matcher."""

from __future__ import annotations

import hashlib
import html as _html
import io
import json
import re
from collections.abc import Callable
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import httpx

DEFAULT_BASE_URL = "http://10.185.80.93/circulars"
DEFAULT_RB_URL = "https://ir.indianrailways.gov.in/railwayboard/view_section.jsp?lang=0&id=0,1,304,366,508,511,3217"
DEFAULT_RB_BANNING_URL = "https://ir.indianrailways.gov.in/railwayboard/view_section.jsp?lang=0&id=0,1,304,366,526,627,1293"
DEFAULT_CACHE_NAME = "policy_circulars.json"
DEFAULT_PDF_DIR_NAME = "circular_pdfs"
DEFAULT_TEXT_DIR_NAME = "circular_texts"
PRIORITY_TOPIC_TAGS = frozenset({
    "fixed_dp", "emd_sd", "mii", "tpi", "option_clause",
    "pvc", "dop", "bg_sfms", "msme", "two_packet",
})
_RS_LETTER_RE = re.compile(r"\b((?:19|20)?\d{2}/RS\([A-Z]{1,3}\)/\d+(?:/\d+)?)", re.I)
_PAN_RE = re.compile(r"\b([A-Z]{5}\d{4}[A-Z])\b")
_GSTIN_RE = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b")
_DIN_RE = re.compile(r"\bDIN\s*(?:No\.?|Number)?\s*[:\-]?\s*(\d{8})\b", re.I)

_TOPIC_RULES: list[tuple[str, re.Pattern[str], re.Pattern[str]]] = [
    ("debarment", re.compile(r"\bdebar\w*|\bbann\w*|\bbusiness\s+dealing", re.I), re.compile(r".*", re.S)),
    ("mii", re.compile(r"PPP[- ]?MII|Make\s+in\s+India|local\s+content|Domestically\s+Manufactured\s+Iron", re.I), re.compile(r"local\s+content|MII|Class[- ]?I|steel|iron", re.I)),
    ("emd_sd", re.compile(r"\bEMD\b|\bSD\b|Security\s+Deposit|Performance\s+Security|Earnest\s+Money", re.I), re.compile(r"EMD|Earnest\s+Money|Security\s+Deposit", re.I)),
    ("pvc", re.compile(r"Price\s+Variation\s+Clause|\bPVC\b", re.I), re.compile(r"\bPVC\b|Price\s+Variation", re.I)),
    ("tpi", re.compile(r"Third\s+Party\s+Inspection|\bTPI\b|Process\s+Inspection", re.I), re.compile(r"\bTPI\b|Third\s+Party\s+Inspection|Process\s+Inspection", re.I)),
    ("rail_pad", re.compile(r"Rail\s+Pads?|CGRSP|Rubber\s+Sole", re.I), re.compile(r"Rail\s+Pad|CGRSP|Sole\s+Plate|T[- ]?55", re.I)),
    ("erc", re.compile(r"Elastic\s+Rail\s+Clips?|\bERCs?\b", re.I), re.compile(r"Elastic\s+Rail\s+Clip|\bERC\b|MK[- ]?(?:III|V)", re.I)),
    ("sleeper", re.compile(r"PSC\s+Sleepers?", re.I), re.compile(r"PSC\s+Sleeper|Bridge\s+Sleeper", re.I)),
    ("vss", re.compile(r"Video\s+Surveillance|\bVSS\b|\bMNVR\b", re.I), re.compile(r"Video\s+Surveillance|\bVSS\b|\bMNVR\b", re.I)),
    ("vhf", re.compile(r"\bVHF\s+sets?\b", re.I), re.compile(r"\bVHF\b", re.I)),
    ("mp", re.compile(r"\bM&P\b|Machinery", re.I), re.compile(r"\bM&P\b|Wheel\s+Lathe|CAMC|Concomitant", re.I)),
    ("option_clause", re.compile(r"option\s+clause", re.I), re.compile(r"option\s+clause|30\s*%", re.I)),
    ("bg_sfms", re.compile(r"Bank\s+Guarantee|\bSFMS\b|\bFDR\b|\bTDR\b", re.I), re.compile(r"Bank\s+Guarantee|\bBG\b|Warranty\s+BG", re.I)),
    ("fixed_dp", re.compile(r"Fixed\s+Delivery\s+Period|Delivery\s+Period", re.I), re.compile(r"Delivery\s+Period|Delivery\s+Schedule", re.I)),
    ("two_packet", re.compile(r"Two\s+Packet\s+System", re.I), re.compile(r"Two\s+Packet", re.I)),
    ("dop", re.compile(r"delegation\s+of\s+powers|SRSOP|Composition\s+of\s+Tender\s+committee", re.I), re.compile(r"Tender\s+Committee|Service\s+Contract|EPC", re.I)),
    ("vendor_dir", re.compile(r"approved\s+Sources|Vendor\s+Directory|UVAM|BOM", re.I), re.compile(r"RDSO|UVAM|Approved\s+Sources", re.I)),
    ("track_fittings", re.compile(r"Track\s+Fitting|Unification", re.I), re.compile(r"HVN|Metal\s+Liner|CGRSP|ERC|T[- ]?3706|T[- ]?3740|T[- ]?8748|T[- ]?8747", re.I)),
    ("msme", re.compile(r"\bMSME\b|\bMSE\b|Udyam", re.I), re.compile(r"\bMSE\b|\bMSME\b|Udyam", re.I)),
]

_STOP_FIRM_WORDS = frozenset({
    "m/s", "ms", "the", "and", "of", "pvt", "private", "ltd", "limited", "llp", "co",
    "company", "india", "indian", "industries", "industry", "enterprises", "enterprise",
    "engineering", "engg", "works", "trading", "corp", "corporation", "inc", "allied",
    "firms", "firm", "associates", "group", "metals", "steels", "steel", "polymers",
    "plastics", "rail", "railway", "electronics", "electricals", "products", "product",
})


class _CircularTableParser(HTMLParser):
    """Parse FrontPage-style ASP HTML tables (handles unclosed <tr> tags)."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[tuple[str, str]]] = []
        self._cur_row: list[tuple[str, str]] | None = None
        self._cur_cell: list[str] | None = None
        self._cur_href: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        ad = dict(attrs)
        if t == "tr":
            if self._cur_row:
                self.rows.append(self._cur_row)
            self._cur_row = []
        elif t == "td" and self._cur_row is not None:
            self._cur_cell = []
            self._cur_href = ""
        elif t == "a" and self._cur_cell is not None:
            self._cur_href = (ad.get("href") or "").strip()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "td" and self._cur_cell is not None and self._cur_row is not None:
            txt = re.sub(r"\s+", " ", "".join(self._cur_cell)).strip()
            self._cur_row.append((txt, self._cur_href))
            self._cur_cell = None
        elif t == "tr" and self._cur_row is not None:
            self.rows.append(self._cur_row)
            self._cur_row = None

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None:
            self._cur_cell.append(data)

    def finalize(self) -> list[list[tuple[str, str]]]:
        if self._cur_row:
            self.rows.append(self._cur_row)
            self._cur_row = None
        return self.rows


def _classify_circular(subject: str) -> list[str]:
    return [tag for tag, subj_re, _ in _TOPIC_RULES if subj_re.search(subject)]


def _extract_debarred_firm(subject: str) -> str:
    """Extract normalized firm name from a debarment/banning circular subject line."""
    if re.search(r"implementation\s+of\s+instructions|vendors\s*:|guidelines|debarment\s+across", subject, re.I):
        return ""
    m = re.search(
        r"(?:debarment|bann?ing)(?:\s+order)?(?:\s+of\s+busin(?:ee|es)s\s+dealings?|\s+of\s+business|\s+dealings?)?\s+(?:of|with|against)\s+"
        r"(?:the\s+firm\s+)?(?:contractor\s+)?(?:M/+s\.?\s*|Shri\s+|Sh\.?\s*)?([^,;\n]+?)(?:,|;|\band\s+its\b|\bas\s+well\s+as\b|\bfrom\s+participat|\bfor\s+(?:a\s+period\s+of\s+)?[\d(]|\bfor\s+(?:one|two|three|five|six)\b|\breg\b|$)",
        subject,
        re.I,
    )
    if not m:
        return ""
    name = re.sub(r"\s+", " ", m.group(1)).strip(" .-")
    if name.lower().startswith(("the firm", "vendors", "business")):
        return ""
    return name if len(name) >= 4 else ""


def _core_firm_tokens(name: str) -> set[str]:
    cleaned = re.sub(r"\bM/s\.?\s*", " ", name, flags=re.I)
    cleaned = cleaned.split("-")[0]
    toks = {t.lower() for t in re.findall(r"[A-Za-z0-9]{3,}", cleaned)}
    return {t for t in toks if t not in _STOP_FIRM_WORDS}


def parse_circular_list_html(html: str, year: int, base_url: str = DEFAULT_BASE_URL) -> list[dict[str, Any]]:
    """Parse one year's circularlist_yearwise.asp HTML into structured dicts."""
    parser = _CircularTableParser()
    parser.feed(html)
    rows = parser.finalize()
    out: list[dict[str, Any]] = []
    base = base_url.rstrip("/") + "/"
    for row in rows:
        if len(row) < 5 or not row[0][0].isdigit():
            continue
        cno, href = row[1]
        letter_no = row[2][0]
        letter_date = row[3][0]
        subject = row[4][0]
        if not cno or not subject:
            continue
        tags = _classify_circular(subject)
        debarred_firm = _extract_debarred_firm(subject) if "debarment" in tags else ""
        out.append({
            "year": year,
            "circular_no": cno,
            "letter_no": letter_no,
            "letter_date": letter_date,
            "subject": subject,
            "pdf_url": urljoin(base, href) if href else "",
            "tags": tags,
            "debarred_firm": debarred_firm,
        })
    return out


def parse_rb_circulars_html(html: str, page_url: str = DEFAULT_RB_URL) -> list[dict[str, Any]]:
    """Parse Railway Board public Procurement Policy Circulars HTML into structured dicts."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.I | re.S):
        if "/stores/" not in tr.lower():
            continue
        cells = [
            re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", c))).replace("\u200b", "").strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.I | re.S)
        ]
        m_href = re.search(r'href=["\']([^"\']*\.pdf[^"\']*)["\']', tr, re.I)
        if not cells or not m_href:
            continue
        non_empty = [c for c in cells if c]
        if len(non_empty) < 2 or non_empty[0].lower().startswith("letter no"):
            continue
        letter_no = non_empty[0]
        subject = non_empty[1]
        letter_date = non_empty[2] if len(non_empty) >= 3 else ""
        # Extract 4-digit year from DD.MM.YYYY (handling occasional space typos like "18.03.202 6")
        dt_clean = re.sub(r"\s+", "", letter_date)
        m_yr = re.search(r"(20\d{2})", dt_clean)
        year = int(m_yr.group(1)) if m_yr else 0
        pdf_url = urljoin(page_url, _html.unescape(m_href.group(1).strip()))
        key = (letter_no, dt_clean, pdf_url)
        if key in seen:
            continue
        seen.add(key)
        tags = _classify_circular(subject)
        out.append({
            "source": "RB",
            "year": year,
            "circular_no": letter_no,
            "letter_no": letter_no,
            "letter_date": dt_clean,
            "subject": subject,
            "pdf_url": pdf_url,
            "tags": tags,
            "debarred_firm": _extract_debarred_firm(subject) if "debarment" in tags else "",
        })
    return out


def parse_rb_banning_html(html: str, page_url: str = DEFAULT_RB_BANNING_URL) -> list[dict[str, Any]]:
    """Parse Railway Board 'Banning of Business — Live Cases' HTML into debarment entries."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.I | re.S):
        if ".pdf" not in tr.lower() or "uploads/" not in tr.lower():
            continue
        cells = [
            re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", c))).replace("\u200b", "").strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.I | re.S)
        ]
        m_href = re.search(r'href=["\']([^"\']*\.pdf[^"\']*)["\']', tr, re.I)
        non_empty = [c for c in cells if c]
        if len(non_empty) < 2 or not m_href or non_empty[0].lower().startswith("letter no"):
            continue
        letter_no = non_empty[0]
        subject = non_empty[1]
        letter_date = re.sub(r"\s+", "", non_empty[2]) if len(non_empty) >= 3 else ""
        m_yr = re.search(r"(20\d{2})", letter_date)
        year = int(m_yr.group(1)) if m_yr else 0
        pdf_url = urljoin(page_url, _html.unescape(m_href.group(1).strip()))
        key = (letter_no, letter_date, pdf_url)
        if key in seen:
            continue
        seen.add(key)
        dfirm = _extract_debarred_firm(subject)
        if not dfirm:
            m_l = re.search(r"(?:M/s\.?\s*)?([A-Za-z][^(/]+?)(?:\s*\(\d+\))?$", letter_no)
            if m_l:
                dfirm = m_l.group(1).strip(" .-")
        out.append({
            "source": "RB_BAN",
            "year": year,
            "circular_no": letter_no,
            "letter_no": letter_no,
            "letter_date": letter_date,
            "subject": subject,
            "pdf_url": pdf_url,
            "tags": ["debarment"],
            "debarred_firm": dfirm,
        })
    return out


def sync_policy_circulars(
    out_dir: Path,
    years: list[int] | None = None,
    base_url: str = DEFAULT_BASE_URL,
    rb_url: str | None = DEFAULT_RB_URL,
    rb_banning_url: str | None = DEFAULT_RB_BANNING_URL,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Fetch SR intranet year-wise circulars, Railway Board apex circulars, and RB live banning cases."""
    if years is None:
        cur_y = datetime.now().year
        years = list(range(cur_y - 4, cur_y + 1))
    all_items: list[dict[str, Any]] = []
    fetched_years: list[int] = []
    failed_years: list[int] = []
    rb_count = 0
    rb_ok = False
    rb_ban_count = 0
    rb_ban_ok = False
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0"},
    ) as client:
        for yr in sorted(years, reverse=True):
            url = f"{base_url.rstrip('/')}/circularlist_yearwise.asp?d5={yr}"
            try:
                resp = client.get(url)
                resp.raise_for_status()
                items = parse_circular_list_html(resp.text, year=yr, base_url=base_url)
                for it in items:
                    it.setdefault("source", "SR")
                all_items.extend(items)
                fetched_years.append(yr)
            except (httpx.HTTPError, OSError):
                failed_years.append(yr)
        if rb_url:
            try:
                resp = client.get(rb_url)
                resp.raise_for_status()
                rb_items = parse_rb_circulars_html(resp.text, page_url=rb_url)
                all_items.extend(rb_items)
                rb_count = len(rb_items)
                rb_ok = True
            except (httpx.HTTPError, OSError):
                rb_ok = False
        if rb_banning_url:
            try:
                resp = client.get(rb_banning_url)
                resp.raise_for_status()
                ban_items = parse_rb_banning_html(resp.text, page_url=rb_banning_url)
                all_items.extend(ban_items)
                rb_ban_count = len(ban_items)
                rb_ban_ok = True
            except (httpx.HTTPError, OSError):
                rb_ban_ok = False
    payload: dict[str, Any] = {
        "source_url": f"{base_url.rstrip('/')}/circulars_yearwise.asp",
        "rb_source_url": rb_url or "",
        "rb_banning_url": rb_banning_url or "",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "fetched_years": fetched_years,
        "failed_years": failed_years,
        "rb_fetched": rb_ok,
        "rb_count": rb_count,
        "rb_banning_fetched": rb_ban_ok,
        "rb_banning_count": rb_ban_count,
        "count": len(all_items),
        "circulars": all_items,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / DEFAULT_CACHE_NAME
    # Preserve previously extracted PDF/text/debarment fields for matching (source, pdf_url) entries
    if target.is_file():
        try:
            old_data = json.loads(target.read_text(encoding="utf-8"))
            old_by_key = {
                (str(c.get("source") or "SR"), str(c.get("pdf_url") or "")): c
                for c in (old_data.get("circulars") or [])
                if isinstance(c, dict) and c.get("pdf_url")
            }
            for it in all_items:
                prev = old_by_key.get((str(it.get("source") or "SR"), str(it.get("pdf_url") or "")))
                if not prev:
                    continue
                for keep in ("local_pdf", "local_text", "extract_method", "text_chars", "debarment_details"):
                    if keep in prev:
                        it[keep] = prev[keep]
        except (OSError, ValueError):
            pass
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


def _circular_cache_stem(circ: dict[str, Any]) -> str:
    """Build a collision-free filesystem-safe stem for a circular's cached PDF/text."""
    src = str(circ.get("source") or "SR").upper()
    raw_id = str(circ.get("circular_no") or circ.get("letter_no") or "circ")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_id).strip("_")[:48] or "circ"
    digest = hashlib.sha1(f"{src}|{circ.get('pdf_url', '')}|{circ.get('letter_date', '')}".encode()).hexdigest()[:8]
    return f"{src}_{slug}_{digest}"


def _parse_dmy_date(ds: str) -> date | None:
    """Parse DD.MM.YYYY / DD/MM/YYYY / DD-MM-YYYY into a date object."""
    cleaned = re.sub(r"\s+", "", ds or "")
    m = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](20\d{2})", cleaned)
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _add_years(dt: date, years: int) -> date:
    try:
        return dt.replace(year=dt.year + years)
    except ValueError:
        return dt.replace(year=dt.year + years, day=28)


def parse_debarment_details(text: str, subject: str = "", letter_date: str = "") -> dict[str, Any]:
    """Extract structured identifiers (PAN, GSTIN, DIN, allied firms, ban period) from a debarment circular."""
    blob = f"{subject}\n{text}"
    gstins = sorted(set(_GSTIN_RE.findall(blob)))
    pans = sorted(set(_PAN_RE.findall(blob)) | {g[2:12] for g in gstins})
    dins = sorted(set(_DIN_RE.findall(blob)))

    # Extract allied / sister firms mentioned in "M/s ..." phrases near allied/partner/director clauses
    allied_firms: list[str] = []
    seen_allied: set[str] = set()
    for m_sec in re.finditer(
        r"(?:allied\s+firms?|sister\s+concerns?|associates?|partners?|proprietors?|directors?)"
        r"[^\n]{0,220}",
        text,
        re.I,
    ):
        frag = m_sec.group(0)
        for m_firm in re.finditer(
            r"\bM/s\.?\s*([A-Z][A-Za-z0-9&'()\- ]{3,65}?)"
            r"(?=,|;|\.|\band\b|\bare\b|\bis\b|\bwas\b|\bhas\b|\bhave\b|\bshall\b|\bdebarred\b|\bbanned\b|\bfor\b|\breg\b|\bPAN\b|\bGST|$)",
            frag,
        ):
            cand = re.sub(r"\s+", " ", m_firm.group(1)).strip(" .,-")
            if len(cand) >= 4 and cand.lower() not in seen_allied:
                seen_allied.add(cand.lower())
                allied_firms.append(cand)

    # Exclude the primary subject-line firm from allied_firms if duplicated
    primary = _extract_debarred_firm(subject)
    primary_toks = _core_firm_tokens(primary) if primary else set()
    if primary_toks:
        allied_firms = [f for f in allied_firms if _core_firm_tokens(f) != primary_toks]

    # Parse ban validity period ("from X to Y", "up to / till / w.e.f. X", or "for a period of N year(s)")
    # Ignore dates earlier than the circular's own letter_date (those are usually past contract/incident dates).
    min_ban_end = _parse_dmy_date(letter_date)
    period_from = ""
    period_to = ""
    period_raw = ""
    d_pat = r"\d{1,2}[./-]\d{1,2}[./-]20\d{2}"
    m_range = re.search(rf"\bfrom\s+({d_pat})\s+(?:to|up\s*to|till)\s+({d_pat})", text, re.I)
    if m_range:
        df, dt = _parse_dmy_date(m_range.group(1)), _parse_dmy_date(m_range.group(2))
        if df and dt and (min_ban_end is None or dt >= min_ban_end):
            period_from, period_to = df.isoformat(), dt.isoformat()
            period_raw = m_range.group(0).strip()
    if not period_to:
        for m_upto in re.finditer(rf"(?:up\s*to|upto|till|ending(?:\s+on)?)\s+({d_pat})", text, re.I):
            dt = _parse_dmy_date(m_upto.group(1))
            if dt and (min_ban_end is None or dt >= min_ban_end):
                period_to = dt.isoformat()
                period_raw = m_upto.group(0).strip()
                break
    if not period_from:
        m_wef = re.search(rf"(?:w\.?\s*e\.?\s*f\.?|effective\s+from|date\s+of\s+order)\s*[:\-]?\s*({d_pat})", text, re.I)
        if m_wef:
            df = _parse_dmy_date(m_wef.group(1))
            if df:
                period_from = df.isoformat()
                if not period_raw:
                    period_raw = m_wef.group(0).strip()
    if not period_to:
        # Handle OCR spacing glitches, parenthesized numerals "(03) three years", "two (02) years", and "6 months"
        compact_txt = re.sub(r"\s+", " ", text)
        word_years = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
        word_months = {"six": 6, "twelve": 12, "eighteen": 18}
        yrs = 0
        mos = 0
        m_yr_dur = re.search(
            r"(?:for\s*a\s*period\s*of|for)\s*(?:\(\s*(\d{1,2})\s*\)\s*)?(?:(\d{1,2})\s*)?(?:\(\s*(one|two|three|four|five)\s*\)|(one|two|three|four|five))?\s*(?:\(\s*[o0]?(\d)\s*\)\s*)?years?",
            compact_txt,
            re.I,
        )
        if m_yr_dur:
            num_tok = m_yr_dur.group(1) or m_yr_dur.group(2) or m_yr_dur.group(5)
            wrd_tok = (m_yr_dur.group(3) or m_yr_dur.group(4) or "").lower()
            if num_tok and 1 <= int(num_tok) <= 10:
                yrs = int(num_tok)
            elif wrd_tok in word_years:
                yrs = word_years[wrd_tok]
        if not yrs:
            m_mo_dur = re.search(
                r"for\s*a\s*period\s*of\s*(?:\(\s*(\d{1,2})\s*\)\s*)?(?:(\d{1,2})\s*)?(?:\(\s*(six|twelve|eighteen)\s*\)|(six|twelve|eighteen))?\s*months?",
                compact_txt,
                re.I,
            )
            if m_mo_dur:
                num_tok = m_mo_dur.group(1) or m_mo_dur.group(2)
                wrd_tok = (m_mo_dur.group(3) or m_mo_dur.group(4) or "").lower()
                if num_tok and 1 <= int(num_tok) <= 60:
                    mos = int(num_tok)
                elif wrd_tok in word_months:
                    mos = word_months[wrd_tok]
        if yrs or mos:
            base_dt = None
            if period_from:
                try:
                    base_dt = date.fromisoformat(period_from)
                except ValueError:
                    base_dt = None
            if not base_dt:
                # Prefer order date near top of PDF ("Dated 22.11.2024") over SR repost date
                m_top_dt = re.search(rf"(?:dated|date)\s*[:\-]?\s*({d_pat})", compact_txt[:1500], re.I)
                if m_top_dt:
                    base_dt = _parse_dmy_date(m_top_dt.group(1))
            if not base_dt:
                base_dt = _parse_dmy_date(letter_date)
            if base_dt:
                period_from = period_from or base_dt.isoformat()
                if yrs:
                    period_to = _add_years(base_dt, yrs).isoformat()
                    period_raw = m_yr_dur.group(0).strip() if m_yr_dur else f"{yrs} years"
                else:
                    total_m = base_dt.month - 1 + mos
                    ny, nm = base_dt.year + total_m // 12, total_m % 12 + 1
                    nd = min(base_dt.day, 28)
                    period_to = date(ny, nm, nd).isoformat()
                    period_raw = f"{mos} months"

    return {
        "pans": pans[:20],
        "gstins": gstins[:20],
        "dins": dins[:20],
        "allied_firms": allied_firms[:15],
        "period_from": period_from,
        "period_to": period_to,
        "period_raw": period_raw,
    }


def extract_circular_pdf_text(pdf_path: Path, max_pages: int = 12) -> tuple[str, str]:
    """Extract text page-by-page via PyMuPDF, falling back to RapidOCR/Tesseract on scanned pages."""
    import pymupdf

    doc = pymupdf.open(pdf_path)
    parts: list[str] = []
    methods: set[str] = set()
    rapid_engine: Any = None
    rapid_tried = False
    try:
        for idx, pg in enumerate(doc[:max_pages]):
            native = (pg.get_text("text") or "").strip()
            if len(native) >= 40:
                parts.append(f"--- Page {idx + 1} ---\n{native}")
                methods.add("pymupdf")
                continue

            png_bytes = pg.get_pixmap(dpi=180).tobytes("png")
            ocr_txt = ""
            if not rapid_tried:
                rapid_tried = True
                try:
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore

                    rapid_engine = RapidOCR()
                except (ImportError, RuntimeError, OSError, ValueError):
                    rapid_engine = None
            if rapid_engine is not None:
                try:
                    res, _ = rapid_engine(png_bytes)
                    if res:
                        ocr_txt = "\n".join(str(it[1]) for it in res if len(it) >= 2 and it[1]).strip()
                        if ocr_txt:
                            methods.add("rapidocr")
                except (RuntimeError, OSError, ValueError):
                    ocr_txt = ""
            if not ocr_txt:
                try:
                    import pytesseract  # type: ignore
                    from PIL import Image  # type: ignore

                    with Image.open(io.BytesIO(png_bytes)) as img:
                        ocr_txt = (pytesseract.image_to_string(img) or "").strip()
                        if ocr_txt:
                            methods.add("tesseract")
                except (ImportError, RuntimeError, OSError, ValueError):
                    ocr_txt = ""
            if ocr_txt:
                parts.append(f"--- Page {idx + 1} ---\n{ocr_txt}")
            elif native:
                parts.append(f"--- Page {idx + 1} ---\n{native}")
                methods.add("pymupdf")
    finally:
        doc.close()

    full_text = "\n\n".join(parts).strip()
    if not methods:
        method = "empty"
    elif len(methods) == 1:
        method = next(iter(methods))
    else:
        method = "mixed"
    return full_text, method


def _select_circulars_for_fetch(circulars: list[dict[str, Any]], scope: str) -> list[dict[str, Any]]:
    sc = scope.lower().strip()
    if sc == "debarment":
        return [c for c in circulars if c.get("pdf_url") and "debarment" in (c.get("tags") or [])]
    if sc == "all":
        return [c for c in circulars if c.get("pdf_url")]
    # Default "priority": all debarment + active RB key-topic (>=2023) + active SR key-topic (>=2024)
    selected: list[dict[str, Any]] = []
    for c in circulars:
        if not c.get("pdf_url"):
            continue
        tags = set(c.get("tags") or [])
        yr = int(c.get("year") or 0)
        is_rb = c.get("source") == "RB"
        if (
            "debarment" in tags
            or (is_rb and yr >= 2023 and (tags & PRIORITY_TOPIC_TAGS))
            or (not is_rb and yr >= 2024 and (tags & PRIORITY_TOPIC_TAGS))
        ):
            selected.append(c)
    return selected


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def download_and_extract_circular_pdfs(
    out_dir: Path,
    scope: str = "priority",
    max_pages: int = 12,
    force: bool = False,
    timeout: float = 20.0,
    on_progress: Callable[[int, int, str, str], None] | None = None,
) -> dict[str, Any]:
    """Download circular PDFs and extract native text / OCR locally (checkpointed, Ctrl+C safe)."""
    index_path = out_dir / DEFAULT_CACHE_NAME
    if not index_path.is_file():
        return {
            "scope": scope, "selected": 0, "downloaded": 0, "skipped": 0,
            "extracted": 0, "ocred": 0, "failed": 0, "debarment_parsed": 0,
            "interrupted": False,
        }
    data = json.loads(index_path.read_text(encoding="utf-8"))
    circulars: list[dict[str, Any]] = data.get("circulars") or []
    selected = _select_circulars_for_fetch(circulars, scope=scope)

    pdf_dir = out_dir / DEFAULT_PDF_DIR_NAME
    text_dir = out_dir / DEFAULT_TEXT_DIR_NAME
    pdf_dir.mkdir(parents=True, exist_ok=True)
    text_dir.mkdir(parents=True, exist_ok=True)

    stats: dict[str, Any] = {
        "scope": scope,
        "selected": len(selected),
        "downloaded": 0,
        "skipped": 0,
        "extracted": 0,
        "ocred": 0,
        "failed": 0,
        "debarment_parsed": 0,
        "interrupted": False,
    }
    total = len(selected)
    dirty = False

    def _flush() -> None:
        data["pdfs_updated_at"] = datetime.now(timezone.utc).isoformat()
        data["pdfs_indexed"] = sum(1 for c in circulars if c.get("local_text"))
        _write_json_atomic(index_path, data)

    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0"},
        ) as client:
            for idx, circ in enumerate(selected, 1):
                stem = _circular_cache_stem(circ)
                label = f"{circ.get('source', 'SR')} {circ.get('circular_no', '?')}"
                pdf_path = pdf_dir / f"{stem}.pdf"
                txt_path = text_dir / f"{stem}.txt"
                url = str(circ.get("pdf_url") or "")
                safe_url = quote(url, safe=":/?&=%#()+,-._~")
                changed = False

                if force or not pdf_path.is_file() or pdf_path.stat().st_size < 200:
                    try:
                        resp = client.get(safe_url)
                        resp.raise_for_status()
                        if b"%PDF" not in resp.content[:1024] and len(resp.content) < 500:
                            circ["extract_method"] = "error"
                            stats["failed"] += 1
                            dirty = True
                            _flush()
                            if on_progress:
                                on_progress(idx, total, label, "invalid-pdf")
                            continue
                        pdf_path.write_bytes(resp.content)
                        stats["downloaded"] += 1
                        changed = True
                    except (httpx.HTTPError, OSError):
                        circ["extract_method"] = "error"
                        stats["failed"] += 1
                        dirty = True
                        _flush()
                        if on_progress:
                            on_progress(idx, total, label, "download-error")
                        continue
                else:
                    stats["skipped"] += 1

                circ["local_pdf"] = f"{DEFAULT_PDF_DIR_NAME}/{pdf_path.name}"

                need_extract = force or not txt_path.is_file() or not circ.get("extract_method")
                if need_extract:
                    try:
                        txt, method = extract_circular_pdf_text(pdf_path, max_pages=max_pages)
                        txt_path.write_text(txt, encoding="utf-8")
                        circ["local_text"] = f"{DEFAULT_TEXT_DIR_NAME}/{txt_path.name}"
                        circ["extract_method"] = method
                        circ["text_chars"] = len(txt)
                        stats["extracted"] += 1
                        if method in ("rapidocr", "tesseract", "mixed"):
                            stats["ocred"] += 1
                        changed = True
                        status_msg = method
                    except (OSError, RuntimeError, ValueError):
                        circ["extract_method"] = "error"
                        stats["failed"] += 1
                        dirty = True
                        _flush()
                        if on_progress:
                            on_progress(idx, total, label, "extract-error")
                        continue
                else:
                    try:
                        txt = txt_path.read_text(encoding="utf-8")
                        circ["local_text"] = f"{DEFAULT_TEXT_DIR_NAME}/{txt_path.name}"
                        circ["text_chars"] = len(txt)
                    except OSError:
                        txt = ""
                    status_msg = "cached"

                if "debarment" in (circ.get("tags") or []) and txt:
                    details = parse_debarment_details(
                        txt,
                        subject=str(circ.get("subject") or ""),
                        letter_date=str(circ.get("letter_date") or ""),
                    )
                    circ["debarment_details"] = details
                    stats["debarment_parsed"] += 1
                    changed = True

                if changed:
                    dirty = True
                    _flush()
                if on_progress and (changed or idx == total or idx % 25 == 0):
                    on_progress(idx, total, label, status_msg)
    except KeyboardInterrupt:
        stats["interrupted"] = True
    finally:
        if dirty or stats["interrupted"]:
            _flush()
    return stats


def _esc_cell(val: Any) -> str:
    return re.sub(r"\s+", " ", str(val or "")).replace("|", "\\|").strip()


def write_policy_circulars_index(out_dir: Path, today: date | None = None) -> tuple[Path, Path]:
    """Generate human-readable POLICY_CIRCULARS_INDEX.md and .html from policy_circulars.json."""
    from tender_audit.auditor import render_markdown_html

    index_path = out_dir / DEFAULT_CACHE_NAME
    data = json.loads(index_path.read_text(encoding="utf-8"))
    circulars: list[dict[str, Any]] = data.get("circulars") or []
    ref_today = today or date.today()

    deb_rows = [c for c in circulars if "debarment" in (c.get("tags") or [])]
    rb_rows = [c for c in circulars if c.get("source") == "RB"]
    sr_rows = [c for c in circulars if c.get("source") not in ("RB", "RB_BAN")]
    n_indexed = sum(1 for c in circulars if c.get("local_text"))
    n_ocred = sum(1 for c in circulars if c.get("extract_method") in ("rapidocr", "tesseract", "mixed"))

    def _links_cell(c: dict[str, Any]) -> str:
        parts = []
        if c.get("local_pdf"):
            parts.append(f"[PDF]({c['local_pdf']})")
        if c.get("local_text"):
            parts.append(f"[TXT]({c['local_text']})")
        if c.get("pdf_url"):
            parts.append(f"[Web]({c['pdf_url']})")
        return " · ".join(parts) or "—"

    def _status_badge(c: dict[str, Any]) -> str:
        d = c.get("debarment_details") or {}
        pto_s = str(d.get("period_to") or "")
        if not pto_s:
            return "Verify dates"
        try:
            pto = date.fromisoformat(pto_s)
        except ValueError:
            return "Verify dates"
        if pto >= ref_today:
            return f"**ACTIVE** till `{pto_s}`"
        return f"Expired `{pto_s}`"

    def _sort_yr_no(c: dict[str, Any]) -> tuple[int, str]:
        return (-int(c.get("year") or 0), str(c.get("circular_no") or ""))

    lines: list[str] = [
        "# Policy Circulars & Debarment Orders Index",
        "",
        f"Generated from `policy_circulars.json` (updated `{data.get('updated_at', '')[:19]}Z`).",
        "",
        "| Metric | Count |",
        "|---|---:|",
        f"| Total cached circulars | **{len(circulars)}** |",
        f"| Southern Railway (SR) circulars | {len(sr_rows)} |",
        f"| Railway Board apex circulars (`RB`) | {len(rb_rows)} |",
        f"| Railway Board live banning orders (`RB_BAN`) | {sum(1 for c in deb_rows if c.get('source') == 'RB_BAN')} |",
        f"| Debarment / banning entries (total) | {len(deb_rows)} |",
        f"| Locally extracted PDFs (`.txt` cached) | **{n_indexed}** (`{n_ocred}` OCR'd) |",
        "",
        "## 1. Debarment & Banning Orders",
        "",
        "| Source | Circular / Letter No. | Firm | Ban Status | Date | Extract | Links |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in sorted(deb_rows, key=lambda x: (0 if x.get("source") == "RB_BAN" else 1, -int(x.get("year") or 0), str(x.get("circular_no") or ""))):
        lines.append(
            f"| `{_esc_cell(c.get('source', 'SR'))}` "
            f"| {_esc_cell(c.get('circular_no'))} "
            f"| {_esc_cell(c.get('debarred_firm') or '*(policy/see PDF)*')} "
            f"| {_status_badge(c)} "
            f"| {_esc_cell(c.get('letter_date'))} "
            f"| `{_esc_cell(c.get('extract_method') or '—')}` "
            f"| {_links_cell(c)} |"
        )

    lines.extend([
        "",
        "## 2. Railway Board Apex Procurement Policy Circulars (`RB`)",
        "",
        "| Year | Letter No. | Date | Subject | Tags | Extract | Links |",
        "|---:|---|---|---|---|---|---|",
    ])
    for c in sorted(rb_rows, key=_sort_yr_no):
        tags = ", ".join(c.get("tags") or []) or "—"
        lines.append(
            f"| {int(c.get('year') or 0)} "
            f"| {_esc_cell(c.get('circular_no'))} "
            f"| {_esc_cell(c.get('letter_date'))} "
            f"| {_esc_cell(str(c.get('subject') or '')[:120])} "
            f"| `{_esc_cell(tags)}` "
            f"| `{_esc_cell(c.get('extract_method') or '—')}` "
            f"| {_links_cell(c)} |"
        )

    lines.extend([
        "",
        "## 3. Southern Railway Stores Policy Circulars (`SR`)",
        "",
        "| Year | Circular No. | Date | Subject | Tags | Extract | Links |",
        "|---:|---|---|---|---|---|---|",
    ])
    for c in sorted(sr_rows, key=_sort_yr_no):
        tags = ", ".join(c.get("tags") or []) or "—"
        lines.append(
            f"| {int(c.get('year') or 0)} "
            f"| {_esc_cell(c.get('circular_no'))} "
            f"| {_esc_cell(c.get('letter_date'))} "
            f"| {_esc_cell(str(c.get('subject') or '')[:120])} "
            f"| `{_esc_cell(tags)}` "
            f"| `{_esc_cell(c.get('extract_method') or '—')}` "
            f"| {_links_cell(c)} |"
        )

    md_text = "\n".join(lines) + "\n"
    md_path = out_dir / "POLICY_CIRCULARS_INDEX.md"
    html_path = out_dir / "POLICY_CIRCULARS_INDEX.html"
    md_path.write_text(md_text, encoding="utf-8")
    html_path.write_text(
        render_markdown_html(md_text, title="Policy Circulars & Debarment Orders Index"),
        encoding="utf-8",
    )
    return md_path, html_path


def load_policy_circulars(root: Path) -> dict[str, Any] | None:
    """Load cached policy_circulars.json from tender dir or sibling _common_docs/."""
    for cand in (
        root / "_common_docs" / DEFAULT_CACHE_NAME,
        root.parent / "_common_docs" / DEFAULT_CACHE_NAME,
        root / DEFAULT_CACHE_NAME,
    ):
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("circulars"), list):
                    return data
            except (OSError, ValueError):
                continue
    return None


def _check_policy_circulars(
    root: Path,
    nit_text: str,
    fin_text: str,
    tech_md: str,
    tc_text: str,
    today: date | None = None,
) -> list[str]:
    """Offline check matching tender bidders & topics against cached SR/RB Policy Circulars."""
    index = load_policy_circulars(root)
    if not index:
        return []
    circulars: list[dict[str, Any]] = index.get("circulars") or []
    if not circulars:
        return []
    ref_today = today or date.today()

    # Collect participating bidder names from fin_text / tech_md
    bidder_names: set[str] = set()
    for m in re.finditer(r"\|\s*([^|/|\n]{4,80}?)\s*(?:/\s*\(\s*L\d+\s*\)\s*/)?\s*\[\d{6,10}\]", f"{fin_text}\n{tech_md}"):
        nm = re.sub(r"\s+", " ", m.group(1)).strip()
        if nm and "bidder's name" not in nm.lower():
            bidder_names.add(nm)

    # Collect tender-side PAN/GSTIN/DIN only if any cached debarment circular has extracted IDs
    has_deb_ids = any(
        (c.get("debarment_details") or {}).get(k)
        for c in circulars
        for k in ("pans", "gstins", "dins")
    )
    bidder_pans: set[str] = set()
    bidder_gstins: set[str] = set()
    bidder_dins: set[str] = set()
    if has_deb_ids:
        id_chunks = [fin_text or "", tech_md or "", tc_text or ""]
        bd_cache = root / "_extracted" / "bidder_docs_cache"
        if bd_cache.is_dir():
            for md_file in bd_cache.glob("*.md"):
                try:
                    id_chunks.append(md_file.read_text(encoding="utf-8", errors="ignore")[:50000])
                except OSError:
                    continue
        id_blob = "\n".join(id_chunks)
        bidder_gstins = set(_GSTIN_RE.findall(id_blob))
        bidder_pans = set(_PAN_RE.findall(id_blob)) | {g[2:12] for g in bidder_gstins}
        bidder_dins = set(_DIN_RE.findall(id_blob))

    def _ban_status_label(details: dict[str, Any]) -> tuple[str, bool]:
        pto_s = str(details.get("period_to") or "")
        if not pto_s:
            return "Verify Dates", True
        try:
            pto = date.fromisoformat(pto_s)
        except ValueError:
            return "Verify Dates", True
        if pto >= ref_today:
            return f"ACTIVE till {pto_s}", True
        return f"EXPIRED {pto_s}", False

    # 1. Debarment circular cross-check (subject firm + extracted allied firms / PAN / GSTIN / DIN)
    deb_hits: list[str] = []
    deb_expired: list[str] = []
    seen_deb: set[tuple[str, str]] = set()
    for circ in circulars:
        details = circ.get("debarment_details") or {}
        if not (circ.get("debarred_firm") or details):
            continue
        cno = circ.get("circular_no", "?")
        url = circ.get("pdf_url", "")
        lnk = f"[{cno}]({url})" if url else f"`{cno}`"
        local_note = " (PDF text cached)" if circ.get("local_text") else ""
        status_lbl, is_active = _ban_status_label(details)

        def _record_hit(label: str, reason: str, _cno: str = cno, _lnk: str = lnk, _circ: dict[str, Any] = circ, _status: str = status_lbl, _active: bool = is_active, _local: str = local_note) -> None:
            key = (_cno, label)
            if key in seen_deb:
                return
            seen_deb.add(key)
            msg = f"{label} ({reason}) matches {_lnk} (`{_status}`, {_circ.get('letter_date', '?')}){_local}: {str(_circ.get('subject', ''))[:90]}"
            (deb_hits if _active else deb_expired).append(msg)

        # Name matching against primary debarred firm and extracted allied firms
        candidate_firms = []
        if circ.get("debarred_firm"):
            candidate_firms.append((str(circ["debarred_firm"]), "firm name"))
        for af in details.get("allied_firms") or []:
            candidate_firms.append((str(af), "allied firm"))

        for dfirm, kind in candidate_firms:
            dtoks = _core_firm_tokens(dfirm)
            if not dtoks:
                continue
            for bname in sorted(bidder_names):
                btoks = _core_firm_tokens(bname)
                overlap = dtoks & btoks
                is_match = (
                    (len(dtoks) >= 2 and len(overlap) >= 2)
                    or (len(dtoks) == 1 and len(overlap) == 1 and len(next(iter(dtoks))) >= 6)
                )
                if is_match:
                    _record_hit(f"`{bname}`", kind)

        # Exact PAN / GSTIN / DIN matches from OCR'd/extracted circular PDFs
        for pan in details.get("pans") or []:
            if pan in bidder_pans:
                _record_hit(f"PAN `{pan}`", "PAN")
        for gst in details.get("gstins") or []:
            if gst in bidder_gstins:
                _record_hit(f"GSTIN `{gst}`", "GSTIN")
        for din in details.get("dins") or []:
            if din in bidder_dins:
                _record_hit(f"DIN `{din}`", "DIN")

    # 2. Topic-relevant recent circulars (match item-specific tags ONLY against Tender Title / Item Description)
    _item_specific_tags = {"rail_pad", "erc", "sleeper", "vss", "vhf", "mp"}
    m_title = re.search(r"Tender\s*Title\s*\|?\s*([^\n|]+)", nit_text or "", re.I)
    m_desc = re.search(r"Item\s*Description\s*\|?\s*([^\n|]+)", nit_text or "", re.I)
    item_blob = " ".join(x for x in (m_title.group(1) if m_title else "", m_desc.group(1) if m_desc else "") if x)
    if not item_blob:
        item_blob = (nit_text or "")[:1000]
    header_blob = f"{(nit_text or '')[:3500]}\n{(tc_text or '')[:1800]}"
    active_item_tags: set[str] = {
        tag
        for tag, _, tender_re in _TOPIC_RULES
        if tag in _item_specific_tags and tender_re.search(item_blob)
    }
    active_tags: set[str] = active_item_tags | {
        tag
        for tag, _, tender_re in _TOPIC_RULES
        if tag != "debarment" and tag not in _item_specific_tags and tender_re.search(header_blob)
    }
    relevant: list[dict[str, Any]] = []
    for circ in circulars:
        tags = set(circ.get("tags") or [])
        if "debarment" in tags:
            continue
        # Never show an item-specific circular (e.g. PSC Sleepers / VSS / Rail Pads / ERC) unless tender item matches
        circ_item_tags = tags & _item_specific_tags
        if circ_item_tags and not (circ_item_tags & active_item_tags):
            continue
        if "mp" in active_item_tags and "other than m&p" in str(circ.get("subject", "")).lower():
            continue
        matched = tags & active_tags
        if not matched:
            continue
        score = len(matched) * 10 + (int(circ.get("year") or 0) - 2000)
        if matched & (_item_specific_tags | {"option_clause", "bg_sfms", "fixed_dp", "pvc", "mii", "emd_sd"}):
            score += 20
        if circ.get("source") == "RB":
            score += 3
        relevant.append({**circ, "_score": score})
    relevant.sort(key=lambda c: (-int(c["_score"]), -int(c.get("year") or 0)))

    # 3. Cross-check RS(G)/RS(L)/RS(IC) apex letter numbers cited in NIT/TCM against cached RB circulars
    def _parse_circ_date(ds: str) -> tuple[int, int, int]:
        m_d = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](20\d{2})", re.sub(r"\s+", "", ds or ""))
        if not m_d:
            return (0, 0, 0)
        return (int(m_d.group(3)), int(m_d.group(2)), int(m_d.group(1)))

    rb_by_letter: dict[str, list[dict[str, Any]]] = {}
    for circ in circulars:
        if circ.get("source") != "RB":
            continue
        m_l = _RS_LETTER_RE.search(str(circ.get("letter_no") or ""))
        if m_l:
            rb_by_letter.setdefault(m_l.group(1).upper(), []).append(circ)

    cited_letters = sorted({m.group(1).upper() for m in _RS_LETTER_RE.finditer(f"{nit_text or ''}\n{tc_text or ''}")})
    rb_cited_notes: list[str] = []
    for lno in cited_letters:
        matches = rb_by_letter.get(lno)
        if not matches:
            continue
        latest = max(matches, key=lambda c: _parse_circ_date(str(c.get("letter_date") or "")))
        url = latest.get("pdf_url", "")
        lbl = f"[{lno}]({url})" if url else f"`{lno}`"
        dt_s = latest.get("letter_date") or str(latest.get("year") or "")
        rb_cited_notes.append(f"{lbl} (latest RB: `{dt_s}` — {str(latest.get('subject', ''))[:55]})")

    out: list[str] = []
    n_deb = sum(1 for c in circulars if c.get("debarred_firm") or c.get("debarment_details"))
    n_deb_idx = sum(1 for c in circulars if "debarment" in (c.get("tags") or []) and c.get("local_text"))
    n_pdfs_idx = sum(1 for c in circulars if c.get("local_text"))
    idx_suffix = f", `{n_deb_idx}` PDFs OCR/text-indexed" if n_deb_idx else ""
    if deb_hits:
        out.append(f"- **SR Policy Circular Debarment Match**: **⚠️ {len(deb_hits)} POSSIBLE MATCH(ES) — Verify against PDF**")
        for h in deb_hits[:6]:
            out.append(f"  - {h}")
        for h in deb_expired[:3]:
            out.append(f"  - *(Expired)* {h}")
    elif deb_expired:
        out.append(f"- **SR Policy Circular Debarment Match**: **INFO** — `0` active matches (`{len(deb_expired)}` expired historical match(es)){idx_suffix}")
        for h in deb_expired[:4]:
            out.append(f"  - {h}")
    else:
        out.append(f"- **SR Policy Circular Debarment Match**: **PASS** — `0` matches across `{len(bidder_names)}` bidders vs. `{n_deb}` cached debarment circular(s){idx_suffix}")

    if rb_cited_notes:
        out.append(f"- **Cited Railway Board Apex Circulars** (matched `{len(rb_cited_notes)}`): " + "; ".join(rb_cited_notes[:6]))

    if relevant:
        top_refs = []
        for c in relevant[:6]:
            cno = c.get("circular_no", "?")
            url = c.get("pdf_url", "")
            src_tag = "RB " if c.get("source") == "RB" else ""
            lbl = f"[{src_tag}{cno}]({url})" if url else f"`{src_tag}{cno}`"
            top_refs.append(f"{lbl} ({str(c.get('subject', ''))[:55]})")
        pdf_note = f", `{n_pdfs_idx}` PDFs indexed" if n_pdfs_idx else ""
        out.append(f"- **Applicable Policy Circulars** (cached `{len(circulars)}`{pdf_note}): " + "; ".join(top_refs))
    return out
