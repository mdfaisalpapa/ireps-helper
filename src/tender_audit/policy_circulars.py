"""Offline-cached Southern Railway Stores Policy Circulars sync & tender matcher."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

DEFAULT_BASE_URL = "http://10.185.80.93/circulars"
DEFAULT_CACHE_NAME = "policy_circulars.json"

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


def sync_policy_circulars(
    out_dir: Path,
    years: list[int] | None = None,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch year-wise SR Stores Policy Circular metadata from intranet and cache JSON."""
    if years is None:
        cur_y = datetime.now().year
        years = list(range(cur_y - 4, cur_y + 1))
    all_items: list[dict[str, Any]] = []
    fetched_years: list[int] = []
    failed_years: list[int] = []
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for yr in sorted(years, reverse=True):
            url = f"{base_url.rstrip('/')}/circularlist_yearwise.asp?d5={yr}"
            try:
                resp = client.get(url)
                resp.raise_for_status()
                items = parse_circular_list_html(resp.text, year=yr, base_url=base_url)
                all_items.extend(items)
                fetched_years.append(yr)
            except (httpx.HTTPError, OSError):
                failed_years.append(yr)
    payload: dict[str, Any] = {
        "source_url": f"{base_url.rstrip('/')}/circulars_yearwise.asp",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "fetched_years": fetched_years,
        "failed_years": failed_years,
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

    # 2. Topic-relevant recent circulars (match against NIT header + exclude item-specific mismatches)
    _item_specific_tags = {"rail_pad", "erc", "sleeper", "vss", "mp"}
    header_blob = f"{(nit_text or '')[:3500]}\n{(tc_text or '')[:1800]}"
    active_tags: set[str] = {
        tag
        for tag, _, tender_re in _TOPIC_RULES
        if tag != "debarment" and tender_re.search(header_blob)
    }
    relevant: list[dict[str, Any]] = []
    for circ in circulars:
        tags = set(circ.get("tags") or [])
        if "debarment" in tags:
            continue
        # Never show an item-specific circular (e.g. PSC Sleepers / VSS / Rail Pads) unless tender matches that item
        circ_item_tags = tags & _item_specific_tags
        if circ_item_tags and not (circ_item_tags & active_tags):
            continue
        if "mp" in active_tags and "other than m&p" in str(circ.get("subject", "")).lower():
            continue
        matched = tags & active_tags
        if not matched:
            continue
        score = len(matched) * 10 + (int(circ.get("year") or 0) - 2000)
        if matched & (_item_specific_tags | {"option_clause", "bg_sfms", "fixed_dp", "pvc", "mii", "emd_sd"}):
            score += 20
        relevant.append({**circ, "_score": score})
    relevant.sort(key=lambda c: (-int(c["_score"]), -int(c.get("year") or 0)))

    out: list[str] = []
    if deb_hits:
        out.append(f"- **SR Policy Circular Debarment Match**: **⚠️ {len(deb_hits)} POSSIBLE MATCH(ES) — Verify against PDF**")
        for h in deb_hits[:6]:
            out.append(f"  - {h}")
    else:
        n_deb = sum(1 for c in circulars if c.get("debarred_firm"))
        out.append(f"- **SR Policy Circular Debarment Match**: **PASS** — `0` matches across `{len(bidder_names)}` bidders vs. `{n_deb}` cached debarment circular(s)")

    if relevant:
        top_refs = []
        for c in relevant[:6]:
            cno = c.get("circular_no", "?")
            url = c.get("pdf_url", "")
            lbl = f"[{cno}]({url})" if url else f"`{cno}`"
            top_refs.append(f"{lbl} ({str(c.get('subject', ''))[:55]})")
        out.append(f"- **Applicable SR Stores Policy Circulars** (cached `{len(circulars)}`): " + "; ".join(top_refs))
    return out
