"""Offline-cached Southern Railway Stores Policy Circulars sync & tender matcher."""

from __future__ import annotations

import html as _html
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

DEFAULT_BASE_URL = "http://10.185.80.93/circulars"
DEFAULT_RB_URL = "https://ir.indianrailways.gov.in/railwayboard/view_section.jsp?lang=0&id=0,1,304,366,508,511,3217"
DEFAULT_CACHE_NAME = "policy_circulars.json"
_RS_LETTER_RE = re.compile(r"\b((?:19|20)?\d{2}/RS\([A-Z]{1,3}\)/\d+(?:/\d+)?)", re.I)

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
    """Extract normalized firm name from a debarment circular subject line."""
    m = re.search(
        r"(?:debarment|banning)(?:\s+order)?\s+of\s+(?:M/s\.?\s*)?([^,;\n]+?)(?:,|;|\band\s+its\b|\bfor\s+a\s+period\b|\breg\b|$)",
        subject,
        re.I,
    )
    if not m:
        return ""
    name = re.sub(r"\s+", " ", m.group(1)).strip(" .-")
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


def sync_policy_circulars(
    out_dir: Path,
    years: list[int] | None = None,
    base_url: str = DEFAULT_BASE_URL,
    rb_url: str | None = DEFAULT_RB_URL,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Fetch SR intranet year-wise circulars and/or Railway Board public apex circulars."""
    if years is None:
        cur_y = datetime.now().year
        years = list(range(cur_y - 4, cur_y + 1))
    all_items: list[dict[str, Any]] = []
    fetched_years: list[int] = []
    failed_years: list[int] = []
    rb_count = 0
    rb_ok = False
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
    payload: dict[str, Any] = {
        "source_url": f"{base_url.rstrip('/')}/circulars_yearwise.asp",
        "rb_source_url": rb_url or "",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "fetched_years": fetched_years,
        "failed_years": failed_years,
        "rb_fetched": rb_ok,
        "rb_count": rb_count,
        "count": len(all_items),
        "circulars": all_items,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / DEFAULT_CACHE_NAME
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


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
) -> list[str]:
    """Offline check matching tender bidders & topics against cached SR Stores Policy Circulars."""
    index = load_policy_circulars(root)
    if not index:
        return []
    circulars: list[dict[str, Any]] = index.get("circulars") or []
    if not circulars:
        return []

    # Collect participating bidder names from fin_text / tech_md
    bidder_names: set[str] = set()
    for m in re.finditer(r"\|\s*([^|/|\n]{4,80}?)\s*(?:/\s*\(\s*L\d+\s*\)\s*/)?\s*\[\d{6,10}\]", f"{fin_text}\n{tech_md}"):
        nm = re.sub(r"\s+", " ", m.group(1)).strip()
        if nm and "bidder's name" not in nm.lower():
            bidder_names.add(nm)

    # 1. Debarment circular cross-check (STRICT token match: require >= 2 shared distinctive tokens,
    #    or 1 distinctive token when the debarred firm only has 1 distinctive token >= 6 chars)
    deb_hits: list[str] = []
    seen_deb: set[tuple[str, str]] = set()
    for circ in circulars:
        dfirm = str(circ.get("debarred_firm") or "").strip()
        if not dfirm:
            continue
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
                key = (circ.get("circular_no", ""), bname)
                if key not in seen_deb:
                    seen_deb.add(key)
                    cno = circ.get("circular_no", "?")
                    url = circ.get("pdf_url", "")
                    lnk = f"[{cno}]({url})" if url else f"`{cno}`"
                    deb_hits.append(f"`{bname}` matches {lnk} ({circ.get('letter_date', '?')}): {str(circ.get('subject', ''))[:100]}")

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
    if deb_hits:
        out.append(f"- **SR Policy Circular Debarment Match**: **⚠️ {len(deb_hits)} POSSIBLE MATCH(ES) — Verify against PDF**")
        for h in deb_hits[:6]:
            out.append(f"  - {h}")
    else:
        n_deb = sum(1 for c in circulars if c.get("debarred_firm"))
        out.append(f"- **SR Policy Circular Debarment Match**: **PASS** — `0` matches across `{len(bidder_names)}` bidders vs. `{n_deb}` cached debarment circular(s)")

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
        out.append(f"- **Applicable Policy Circulars** (cached `{len(circulars)}`): " + "; ".join(top_refs))
    return out
