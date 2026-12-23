"""NIT and IREPS compliance checks."""


from __future__ import annotations

import difflib
import html as _html
import json
import math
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

from tender_audit.checks_common import _evaluate_special_eligibility, _format_multi_items, detect_tender_profile
from tender_audit.logging_utils import get_logger
from tender_audit.models import ParsedIreps

logger = get_logger(__name__)


def _parse_warranty_months(text: str) -> int | None:
    """Parse explicit warranty duration in months (returning minimum if multiple appear)."""
    if not text:
        return None
    months: list[int] = []
    for m in re.finditer(r"(\d+)\s*months?\b", text, re.I):
        months.append(int(m.group(1)))
    for m in re.finditer(r"(\d+)\s*years?\b", text, re.I):
        months.append(int(m.group(1)) * 12)
    return min(months) if months else None


def _compute_sr_emd(advertised_value: float) -> dict[str, Any]:
    """Compute statutory Southern Railway EMD per Part A Para 2.1(a), 2.3."""
    if advertised_value <= 2_500_000:
        return {
            "emd_amount": 0,
            "slab": "Exempt (<= Rs. 25L, Para 2.1(a))",
        }
    if advertised_value <= 500_000_000:
        raw_2pct = math.ceil(0.02 * advertised_value / 10) * 10
        return {
            "emd_amount": min(raw_2pct, 2_000_000),
            "slab": "2% capped at Rs. 20L (Para 2.3)",
        }
    return {
        "emd_amount": 5_000_000,
        "slab": "Rs. 50L fixed (Para 2.3)",
    }


def _extract_bidder_deviations(tech_md: str, include_non_substantive: bool = False) -> list[dict[str, str]]:
    """Parse Commercial/Technical deviations from ireps_tech_tabulation.md.

    Separates administrative enclosure notes and standard tender reiterations
    (such as 'PVC/SVC applicable', 'UDYAM enclosed', 'Inspection as per tender')
    from substantive deviations.
    """
    if not tech_md:
        return []
    m_sec = re.search(r"^\s*\|\s*Deviations\s*\|.*$", tech_md, re.M | re.I)
    if not m_sec:
        return []
    sec_txt = tech_md[m_sec.end() :]
    benign = {
        "",
        "no",
        "nil",
        "na",
        "n/a",
        "none",
        "x",
        "-",
        "--",
        "as per tender",
        "complied",
        "accepted",
        "not applicable",
        "0",
        ".",
    }

    def _is_benign_dev(val: str) -> bool:
        v = re.sub(r"\s+", " ", val).strip(" \t\r\n.,;:-").lower()
        if v in benign:
            return True
        if re.match(r"^(?:no|nil|none)\s*(?:commercial|technical|comm\.?|tech\.?)?\s*dev[a-z]{3,9}\.?$", v):
            return True
        if re.match(r"^as\s+per\s+tender(?:\s+(?:condition|document)s?)?\.?$", v):
            return True
        return False

    def _is_non_substantive_item(item: str) -> bool:
        s = re.sub(r"\s+", " ", item).strip(" \t\r\n.,;:-").lower()
        if not s or _is_benign_dev(s):
            return True
        # Reject if explicit counter-terms or restrictions appear
        if re.search(r"\b(?:not\s+applicable|not\s+agreed|not\s+acceptable|instead\s+of|except|excluded|subject\s+to|advance\s+payment)\b", s):
            return False
        # 1. Pure credential / declaration / bank-detail enclosure notes
        if re.match(
            r"^(?:udyam|msme|mse|gst(?:in)?|pan|rdso|uvam|bg|pooled\s+bg|bank\s+details?|neft|rtgs|mandate|authority\s+letter|authorization|performance\s+statement|certificate|declaration|bid[\s-]*(?:border|securing)|local\s+content|make\s+in\s+india|mii|land\s+border|hsn|itc|anti[\s-]*profiteering)[a-z0-9\s./()&,-]{0,95}\b(?:is\s+|are\s+)?(?:enclosed|attached|submitted|uploaded)\b\.?$",
            s,
        ):
            return True
        if re.match(r"^(?:bank\s+details?|neft|rtgs)\b.{0,65}\b(?:enclosed|attached|for\s+(?:neft|rtgs)\s+payment)\b\.?$", s):
            return True
        # 2. Informational HSN / GSTIN PO-addressing notes
        if re.match(r"^(?:our\s+)?hsn(?:\s+code)?(?:\s+|is|:|-)*\d{4,8}\.?$", s):
            return True
        if re.match(r"^(?:please\s+)?(?:mention|incorporate|update)\s+(?:our\s+)?gst(?:in|\s+no\.?)?(?:\s+|:|-)*[0-9a-z]{15}\b.*$", s):
            return True
        # 3. Standard compliance / PVC / SVC reiterations
        if re.match(
            r"^(?:inspection|delivery|payment|warranty|guarantee|packing|forwarding|freight|option\s+clause|fall\s+clause|ld|liquidated\s+damages|sd|security\s+deposit|emd)\s+(?:as\s+per\s+(?:tender|nit|irs|rdso)\s*(?:condition|specification|term|clause)s?|accepted|complied)\.?$",
            s,
        ):
            return True
        if re.match(
            r"^(?:pvc|price\s+variation(?:\s+clause)?|svc|statutory\s+variation(?:\s+clause)?)\s+(?:shall\s+be\s+|is\s+)?(?:applicable|accepted|as\s+per\s+(?:tender|nit|irs))\.?$",
            s,
        ):
            return True
        if ("variation in taxes" in s or "statutory variation" in s) and re.search(
            r"\bto\s+(?:your|railways?|purchaser'?s)\s+account\b",
            s,
        ):
            return True
        return False

    def _is_non_substantive_entry(c_det: str) -> bool:
        raw = re.sub(r"\s+", " ", c_det).strip()
        if not raw:
            return True
        parts = re.split(r"(?:^|\s+)\d{1,2}\s*[\)\.]\s*(?=[A-Za-z])", raw)
        items = [p.strip() for p in parts if p.strip()]
        if not items:
            return True
        return all(_is_non_substantive_item(it) for it in items)

    out: list[dict[str, str]] = []
    cur_bidder = ""
    cur_bid_id = ""
    cur_kind = "Commercial"
    for line in sec_txt.splitlines():
        s = line.strip()
        if not s:
            continue
        if re.search(r"All\s+Bidders\s+while\s+submitting\s+their\s+offer\s+have\s+confirmed", s, re.I):
            break
        if re.match(
            r"^\|\s*(?:---End Of Report|Performance Statement|Commercial[- ]?Compliance|Technical[- ]?Compliance|Check\s*List|General\s+Compliance)\b",
            s,
            re.I,
        ):
            break
        m_bid = re.match(r"^\s*\|\s*([^|\n]+?)\s*\((\d+)\)\s*\|?\s*$", line)
        if m_bid:
            cur_bidder = m_bid.group(1).strip()
            cur_bid_id = m_bid.group(2).strip()
            continue
        if re.search(r"Commercial\s+Deviation", s, re.I):
            cur_kind = "Commercial"
            continue
        if re.search(r"Technical\s+Deviation", s, re.I):
            cur_kind = "Technical"
            continue
        if re.search(
            r"no\s+(?:commercial|technical|commercial\s+or\s+technical)\s+deviation[s]?\s+submitted\s+by\s+the\s+bidder",
            s,
            re.I,
        ):
            continue
        if s.startswith("|") and cur_bid_id:
            cols = [c.strip() for c in s.strip("|").split("|")]
            if len(cols) >= 4:
                c_clause, c_doc, c_desc, c_det = cols[0], cols[1], cols[2], cols[3]
                if c_clause.lower() in ("clause no", "s.no", "---", ":---"):
                    continue
                if _is_benign_dev(c_det) or all(_is_benign_dev(c) for c in (c_clause, c_doc, c_desc, c_det)):
                    continue
                is_non_sub = _is_non_substantive_entry(c_det)
                if is_non_sub and not include_non_substantive:
                    continue
                detail = re.sub(r"\s+", " ", c_det or c_desc).strip()[:140]
                out.append(
                    {
                        "bidder": cur_bidder,
                        "bid_id": cur_bid_id,
                        "kind": cur_kind,
                        "clause": c_clause,
                        "detail": detail,
                        "substantive": "false" if is_non_sub else "true",
                    }
                )
    return out


from tender_audit.checks_common import (
    _BIDDER_DOC_KEYWORDS,
    _FIRM_STOP_WORDS,
    _IREPS_SIG_RE,
    _LC_DOC_SUBSTRS,
    _OFFICIAL_UDYAM_HOSTS,
    _clean_nit_text,
    _core_firm_tokens,
    _extract_nit_clauses,
    _extract_nit_pl,
    _extract_pdf_cached,
    _extract_udin,
    _find_common_docs_dir,
    _find_eoffice_correspondence_pdf,
    _find_file,
    _firm_name_matches,
    _fmt_rate,
    _ireps_doc_url_map,
    _parse_num,
    _read,
    clear_run_cache,
)

from tender_audit.checks_bidder_docs import (
    _attached_dev_msgs,
    _best_uvam_md,
    _check_bidder_docs,
    _check_financial_tabulation,
    _check_rdso_vendor_and_factory,
    _check_tech_deviations,
    _decode_pdf_qr_url,
    _extract_bidder_docs_map,
    _extract_inspection_info_by_bid_id,
    _extract_inspection_pins_by_bid_id,
    _parse_mse_ownership_map,
    _parse_tech_tab_summary,
    _resolve_uvam_details_by_bid_id,
    _resolve_uvam_status_by_bid_id,
    _scan_attached_commercial_deviations,
    _try_decode_qr_image,
    _uvam_pdf_url,
    _verify_udyam_qr_cached,
)

def _analyse_delivery_schedule(
    plain_nit: str,
    fin_text: str = "",
    qty_lines: list[str] | None = None,
) -> list[str]:
    """Evaluate whether proposed Stock & Non-Stock delivery periods are too short or too long."""
    if not plain_nit:
        return []

    word_nums = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
        "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
        "twelve": 12, "fifteen": 15, "eighteen": 18, "twenty": 20, "twentyfour": 24,
    }

    def _to_months(tok: str) -> float | None:
        t = re.sub(r"[\s-]+", "", tok.lower())
        if t.isdigit():
            return float(t)
        return float(word_nums[t]) if t in word_nums else None

    def _parse_nit_dt(s: str) -> datetime | None:
        s = s.strip()
        for fmt in ("%d-%b-%y", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        return None

    has_tpi = bool(re.search(r"Inspection\s*Agency\s*[:|]\s*TPI|TPI\s+Agency", plain_nit, re.I))
    firm_price = not bool(re.search(r"Price\s*Variation\s*Clause\s*\(PVC\)\s*[:|]\s*(?:Yes|Applicable)", plain_nit, re.I))

    # Extract QWS metrics from qty_lines if available
    aac = npq = ns_qty = stock_plus_dues = 0.0
    if qty_lines:
        qblob = "\n".join(qty_lines)
        m_qws = re.search(r"IP\((\d+)\)\s*\+\s*CP\((\d+)\)\s*-\s*\[Stock\((\d+)\)\s*\+\s*Dues\((\d+)\)\]\s*=\s*NPQ\((\d+)\)", qblob)
        if m_qws:
            aac = float(m_qws.group(2))
            stock_plus_dues = float(m_qws.group(3)) + float(m_qws.group(4))
            npq = float(m_qws.group(5))
        m_ns = re.search(r"Non-Stock\s*Demand/Indent.*?summed qty=`?(\d+)`?", qblob)
        if m_ns:
            ns_qty = float(m_ns.group(1))

    notes: list[str] = []
    flags: list[str] = []
    stock_dp_months: float | None = None
    first_stock_lot_qty = 0.0
    first_stock_lot_m: float | None = None

    m_dp = re.search(r"For all items\s*\|\s*([^\n|]+)\|\s*([^\n|]+)", plain_nit, re.I)
    if m_dp:
        dp_col, rate_col = m_dp.group(1), m_dp.group(2)
        m_comm = re.search(r"Commencement\s*:\s*On or after\s*([0-9]{2}-[A-Za-z]{3}-[0-9]{2,4})", dp_col, re.I)
        m_comp = re.search(r"Completion\s*:\s*On or before\s*([0-9]{2}-[A-Za-z]{3}-[0-9]{2,4})", dp_col, re.I)
        if m_comm and m_comp:
            d_start = _parse_nit_dt(m_comm.group(1))
            d_end = _parse_nit_dt(m_comp.group(1))
            if d_start and d_end and d_end >= d_start:
                stock_dp_months = round((d_end - d_start).days / 30.4375, 1)
                lead_str = ""
                m_open = re.search(r"Closing\s*Date(?:/Time)?\s*[:|]\s*(\d{2}/\d{2}/\d{4})", plain_nit, re.I)
                if m_open:
                    d_open = _parse_nit_dt(m_open.group(1))
                    if d_open:
                        lead_m = round((d_start - d_open).days / 30.4375, 1)
                        lead_str = f", lead from opening `{lead_m}m`"
                        if lead_m < 2.0:
                            flags.append(f"⚠️ Stock lead time `{lead_m}m` from opening is tight/too short for TC & PO finalization")

                rate_str = ""
                m_first = re.search(r"(\d+)%\s*quantity\s*to\s*(?:be\s*)?supplied\s*within\s*(\d+)\s*months?", rate_col, re.I)
                if m_first:
                    pct = float(m_first.group(1))
                    first_stock_lot_m = float(m_first.group(2))
                    if npq > 0:
                        first_stock_lot_qty = round(npq * pct / 100.0)
                    rate_str = f"; {int(pct)}% within `{int(first_stock_lot_m)}m`"
                    if first_stock_lot_m <= 2.0 and has_tpi:
                        flags.append(f"⚠️ Stock first lot `{int(first_stock_lot_m)}m` is too short with TPI inspection")

                cov_str = ""
                if npq > 0 and stock_dp_months > 0:
                    mo_rate = npq / stock_dp_months
                    cov_str = f" (`{mo_rate:.1f}` nos./mo"
                    if aac > 0:
                        cov_str += f" = `{mo_rate / (aac / 12.0):.2f}x` monthly AAC `{aac / 12.0:.1f}`"
                    cov_str += ")"

                if stock_dp_months < 3.0:
                    flags.append(f"⚠️ Stock DP `{stock_dp_months}m` is too short (<3m)")
                elif stock_dp_months > 12.0:
                    flags.append(f"⚠️ Stock DP `{stock_dp_months}m` is too long (>12m CP{' on Firm Price' if firm_price else ''})")

                notes.append(
                    f"Stock DP: `{stock_dp_months}m` ({m_comm.group(1)} to {m_comp.group(1)}{lead_str}{rate_str}){cov_str}"
                )
                if stock_plus_dues > 0 and aac > 0:
                    cov_m = stock_plus_dues / (aac / 12.0)
                    notes.append(f"Stock+Dues Coverage: `{int(stock_plus_dues)}` nos. = `{cov_m:.1f}m` of AAC (`{int(aac)}`/yr)")

    # Non-Stock consignee-wise staggered schedule (e.g., Commercial-Compliance #16)
    ns_lots: list[tuple[float, float]] = []
    m_ns_clause = re.search(r"For\s+Non-Stock\s*\(Consignee\s+wise\s+Delivery\s+Schedule\)[^\n|]*", plain_nit, re.I)
    if m_ns_clause:
        clause_txt = m_ns_clause.group(0)
        for q_tok, m_tok in re.findall(
            r"(\d+)\s*Nos?\.?\s*(?:within|in)\s*([A-Za-z]+|\d+)\s*months?",
            clause_txt,
            re.I,
        ):
            m_val = _to_months(m_tok)
            if m_val is not None:
                ns_lots.append((float(q_tok), m_val))

    if ns_lots:
        min_m = min(m for _, m in ns_lots)
        max_m = max(m for _, m in ns_lots)
        early_ns_qty = sum(q for q, m in ns_lots if m == min_m)
        tail_ns_qty = sum(q for q, m in ns_lots if m == max_m)
        notes.append(
            f"Non-Stock DP: `{int(min_m)}m` to `{int(max_m)}m` (`{int(early_ns_qty)}` nos. due in `{int(min_m)}m`; "
            f"`{int(tail_ns_qty)}` nos. at `{int(max_m)}m`)"
        )
        if min_m <= 2.0 and (has_tpi or early_ns_qty >= 50):
            flags.append(
                f"⚠️ **Non-Stock first lot TOO SHORT**: `{int(early_ns_qty)}` nos. due within `{int(min_m)}m` of PO "
                f"({'with TPI inspection — ' if has_tpi else ''}tight for raw material, manufacturing, TPI & dispatch; risks early DP default)"
            )
        if max_m > 12.0:
            flags.append(
                f"⚠️ **Non-Stock tail TOO LONG**: extends to `{int(max_m)}m` (`{int(tail_ns_qty)}` nos., vs. "
                f"`{stock_dp_months or '?'}m` Stock DP & 12m CP{' on Firm Price / No PVC' if firm_price else ''})"
            )
        if first_stock_lot_qty > 0 and min_m <= 3.0 and (first_stock_lot_m or 99) <= 3.0:
            comb = int(early_ns_qty + first_stock_lot_qty)
            tot_q = int(npq + ns_qty) if (npq + ns_qty) > 0 else comb
            notes.append(
                f"Combined Early Load (first 2–3m): `{comb}`/`{tot_q}` nos. (`{comb * 100.0 / tot_q:.1f}%`: "
                f"`{int(early_ns_qty)}` NS in `{int(min_m)}m` + `{int(first_stock_lot_qty)}` Stock in `{int(first_stock_lot_m)}m`)"
            )

    if not notes and not flags:
        return []
    verdict = "**⚠️ REVIEW (Too Short / Too Long Flags)**" if flags else "**PASS — Proposed DP balanced (neither too short nor too long)**"
    out = [f"- **Delivery Schedule Adequacy**: {verdict}"]
    for n in notes:
        out.append(f"  - {n}")
    for fl in flags:
        out.append(f"  - {fl}")
    return out


def _apply_corrigenda_to_nit(root: Path, nit_text: str) -> tuple[str, list[str]]:
    """Parse published corrigenda serially and overlay updates onto the NIT text."""
    corr_summary_md = _read(_find_file(root, ["ireps_02_viewCorrigendum.md"]))
    corr_dir = root / "corrigenda"
    corr_files = sorted(corr_dir.glob("corrigendum_*.md")) if corr_dir.is_dir() else []

    if not corr_summary_md and not corr_files:
        return nit_text, ["- **Corrigenda Issued**: `ireps_02_viewCorrigendum.md` not present."]

    if corr_summary_md and "no corrigendum issued against this tender" in corr_summary_md.lower() and not corr_files:
        return nit_text, ["- **Corrigenda Issued**: `None` (No Corrigendum issued against this tender till date)"]

    effective_nit = nit_text
    applied_notes: list[str] = []
    sources = corr_files if corr_files else [root / "ireps_02_viewCorrigendum.md"]

    for seq, cpath in enumerate(sources, 1):
        ctxt = _read(cpath)
        if not ctxt:
            continue
        # Extract Closing Date/Time updates serially (last corrigendum wins)
        m_close_new = re.search(
            r"(?:Revised|New|Extended)\s*Closing\s*Date(?:/Time)?\s*[:|\-]?\s*(\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2})?)",
            ctxt,
            re.I,
        )
        if m_close_new and effective_nit:
            new_dt = m_close_new.group(1).strip()
            effective_nit = re.sub(
                r"(Closing\s*Date/Time\s*[:|\*]*\s*)\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2})?",
                rf"\g<1>{new_dt}",
                effective_nit,
                flags=re.I,
            )
            applied_notes.append(f"Corrigendum #{seq} (`{cpath.name}`): Closing Date updated -> `{new_dt}`")

        # Extract Old -> New clause/field changes
        changes: list[str] = []
        for line in ctxt.splitlines():
            s = line.strip()
            if "|" in s and any(k in s.lower() for k in ("modified", "added", "deleted", "revised", "extended", "->")):
                clean_c = re.sub(r"\s+", " ", s.replace("|", " ")).strip()
                if len(clean_c) > 15 and not clean_c.lower().startswith(("source:", "tender no")):
                    changes.append(clean_c[:150])
        if changes:
            effective_nit += f"\n\n<!-- CORRIGENDUM #{seq} ({cpath.name}) -->\n" + "\n".join(changes)
            applied_notes.append(f"Corrigendum #{seq} (`{cpath.name}`): `{len(changes)}` change line(s) overlaid onto NIT")
        elif not m_close_new:
            applied_notes.append(f"Corrigendum #{seq} (`{cpath.name}`): **⚠️ Manual Review Required** (free-text corrigendum)")

    out = [f"- **Corrigenda Issued & Applied Serially (`{len(sources)}`)**:"]
    out.extend(f"  - {n}" for n in applied_notes)
    return effective_nit, out


def _check_10_point_certificate(tech_md: str) -> list[str]:
    """Verify the 10-point Bidder Certificate / Declaration on the IREPS Technical Tabulation page."""
    if not tech_md:
        return ["- **10-Point Bidder Certificate**: `ireps_tech_tabulation.md` not present."]
    m_cert = re.search(
        r"(?:^|\n)\s*(?:\|\s*)?Certificate\s*\n(.*?)(?=\n\s*\|\s*(?:Technical Compliance|Commercial Compliance)\b|\Z)",
        tech_md,
        re.I | re.S,
    )
    if not m_cert:
        return ["- **10-Point Bidder Certificate**: **⚠️ NOT FOUND on `ireps_tech_tabulation.md` — Manual Review Required**"]

    block = m_cert.group(1)
    all_confirmed = "all the bidders confirmed and certified" in block.lower()
    pts = re.findall(r"^\s*\|\s*(\d{1,2})\s*\|\s*.+", block, re.M)
    pt_nums = [int(x) for x in pts if 1 <= int(x) <= 20]
    if all_confirmed and len(pt_nums) >= 10:
        return [f"- **10-Point Bidder Certificate (`ireps_tech_tabulation.md`)**: **PASS — All bidders confirmed and certified all `{len(pt_nums)}` points (1–10: non-blacklisting, authenticity, Land Border, etc.)**"]
    if all_confirmed:
        return [f"- **10-Point Bidder Certificate (`ireps_tech_tabulation.md`)**: **⚠️ INCOMPLETE** — Only `{len(pt_nums)}/10` points found under `Certificate`"]
    return ["- **10-Point Bidder Certificate (`ireps_tech_tabulation.md`)**: **⚠️ NON-STANDARD CONFIRMATION** — 'All the bidders confirmed and certified' line missing; verify per-bidder compliance manually"]


def _check_brand_offered(nit_text: str, tech_md: str, parsed_ireps: ParsedIreps | None = None) -> list[str]:
    """Extract Make/Brand offered per bidder from tech tabulation and compare with NIT Make/Brand if specified."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_nit_brand = re.search(r"(?:Approved\s*Makes?|Make\s*/\s*Brand|Brand\s*Name)\s*[:|\-]\s*([^\n|]{3,120})", plain_nit, re.I)
    nit_brand = m_nit_brand.group(1).strip() if m_nit_brand else ""

    bidder_brands: dict[str, list[str]] = {}
    bidder_short: dict[str, str] = {}
    blank_by_bidder: dict[str, list[str]] = {}
    mismatches: list[str] = []
    seen_mismatches: set[tuple[str, str]] = set()
    service_items: list[str] = []
    goods_items_seen: set[str] = set()

    if parsed_ireps is not None and parsed_ireps.brand_declarations:
        for decl in parsed_ireps.brand_declarations:
            item_code = (decl.item_code or "").strip()
            kind = (decl.item_type or "").strip().lower()
            if kind == "service":
                if item_code and item_code not in service_items:
                    service_items.append(item_code)
                continue
            if kind == "goods" and item_code:
                goods_items_seen.add(item_code)
            firm = re.sub(r"\s+", " ", f"{decl.bidder_name} [{decl.bid_id}]").strip()
            br = (decl.brand or "").strip()
            short = firm.split("[")[0].split("-")[0].strip()
            bidder_short[firm] = short
            vals = bidder_brands.setdefault(firm, [])
            if br.upper() in ("", "NIL", "N/A", "NA", "-"):
                item_list = blank_by_bidder.setdefault(firm, [])
                if item_code and item_code not in item_list:
                    item_list.append(item_code)
            else:
                if br not in vals:
                    vals.append(br)
                if nit_brand and br.upper() != "SELF" and br.lower() not in nit_brand.lower():
                    key = (firm, br.lower())
                    if key not in seen_mismatches:
                        seen_mismatches.add(key)
                        mismatches.append(f"`{firm}` offered `{br}` (NIT specifies `{nit_brand}`)")
        block = ""
    else:
        if not tech_md or "| Make Brand" not in tech_md:
            return [f"- **Make / Brand Offered**: NIT Brand=`{nit_brand or 'Not restricted (RDSO/Spec)'}`; `Make Brand` table not found in `ireps_tech_tabulation.md`"]
        after = tech_md.split("| Make Brand", 1)[1]
        block = re.split(r"\n\s*\|\s*(?:PO to be placed|GST Jurisdictional|Industry and Ownership)\b", after, maxsplit=1, flags=re.I)[0]

    current_item = ""
    current_kind = ""

    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_single_hdr = re.match(r"^\|\s*([A-Za-z0-9/_-]+)\s*\((Goods|Service)\)\s*\|?$", line, re.I)
        if m_single_hdr:
            current_item = m_single_hdr.group(1).strip()
            current_kind = m_single_hdr.group(2).strip().lower()
            if current_kind == "service" and current_item not in service_items:
                service_items.append(current_item)
            elif current_kind == "goods":
                goods_items_seen.add(current_item)
            continue
        m_kind_cont = re.match(r"^\((Goods|Service)\)\s*\|?$", line, re.I)
        if m_kind_cont:
            current_kind = m_kind_cont.group(1).strip().lower()
            if current_kind == "service" and current_item and current_item not in service_items:
                service_items.append(current_item)
            elif current_kind == "goods" and current_item:
                goods_items_seen.add(current_item)
            continue
        m_item_start = re.match(r"^\|\s*([A-Za-z0-9/_-]{4,})\s*$", line)
        if m_item_start and "bidder" not in line.lower() and "itemcode" not in line.lower():
            current_item = m_item_start.group(1).strip()
            current_kind = ""
            continue

        m_row = re.match(r"^\|\s*([^|\n]+?\[\d+\])\s*\|\s*([^\n|]*?)\s*(?:\|)?\s*$", line)
        if not m_row:
            continue
        if current_kind == "service":
            continue
        firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
        br = m_row.group(2).strip()
        short = firm.split("[")[0].split("-")[0].strip()
        bidder_short[firm] = short
        vals = bidder_brands.setdefault(firm, [])
        if br.upper() in ("", "NIL", "N/A", "NA", "-"):
            item_list = blank_by_bidder.setdefault(firm, [])
            if current_item and current_item not in item_list:
                item_list.append(current_item)
        else:
            if br not in vals:
                vals.append(br)
            if nit_brand and br.upper() != "SELF" and br.lower() not in nit_brand.lower():
                key = (firm, br.lower())
                if key not in seen_mismatches:
                    seen_mismatches.add(key)
                    mismatches.append(f"`{firm}` offered `{br}` (NIT specifies `{nit_brand}`)")

    svc_note = f" (excluded `{len(service_items)}` Service item(s))" if service_items else ""
    if not bidder_brands and service_items:
        out.append(f"- **Make / Brand Offered**: **N/A** — All `{len(service_items)}` item(s) in `Make Brand` table are Service items")
        return out

    brand_str = ", ".join(
        f"{bidder_short[firm]}=`{' / '.join(vals) if vals else '-'}`"
        for firm, vals in bidder_brands.items()
    )
    if mismatches:
        out.append(f"- **Make / Brand Offered (vs. NIT `{nit_brand}`)**: **⚠️ {len(mismatches)} MISMATCH(ES)**{svc_note}" + _format_multi_items(mismatches, indent="  "))
    elif blank_by_bidder:
        blank_labels = []
        for firm, items in blank_by_bidder.items():
            if items and len(goods_items_seen) > 1:
                blank_labels.append(f"`{firm}` ({', '.join(f'`{it}`' for it in items)})")
            else:
                blank_labels.append(f"`{firm}`")
        out.append(f"- **Make / Brand Offered**: **⚠️ {len(blank_by_bidder)} bidder(s) left Make/Brand blank**{svc_note}: {', '.join(blank_labels)}")
    else:
        hdr = f"NIT=`{nit_brand}`" if nit_brand else "NIT=Generic/Spec (not brand-restricted)"
        out.append(f"- **Make / Brand Offered (`{hdr}`)**: **PASS — All `{len(bidder_brands)}` bidders declared Make/Brand**{svc_note}: {brand_str}")
    return out


def _check_delivery_schedule_compliance(
    nit_text: str,
    tech_md: str,
    root: Path,
    fin_text: str = "",
    qty_lines: list[str] | None = None,
) -> list[str]:
    """Check NIT Delivery Period/Schedule, evaluate DP adequacy, and flag any per-bidder delivery deviations."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_dp = re.search(r"For all items\s*\|\s*([^\n|]+)\|\s*([^\n|]+)", plain_nit, re.I)
    if m_dp:
        dp_str = f"{m_dp.group(1).strip()} | {m_dp.group(2).strip()[:120]}"
        out.append(f"- **NIT Delivery Schedule**: `{dp_str}`")
    out.extend(_analyse_delivery_schedule(plain_nit, fin_text=fin_text, qty_lines=qty_lines))

    if not tech_md:
        return out

    dp_map: dict[str, tuple[str, str]] = {}
    dp_mode = False
    for line in tech_md.splitlines():
        s = line.strip()
        low = s.lower()
        if re.match(r"^\|\s*\d{1,2}\s*\|", s):
            dp_mode = "delivery schedule" in low or "delivery period" in low
            continue
        if dp_mode and s.startswith("|"):
            m_row = re.match(r"^\|\s*([^|]+\[\d+\])\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", s)
            if m_row:
                firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
                dp_map[firm] = (m_row.group(2).strip(), m_row.group(3).strip())

    devs: list[str] = []
    for firm, (comp, rem) in sorted(dp_map.items()):
        rem_low = rem.lower()
        if comp.lower() in ("no", "n", "not complied") or (
            rem_low not in ("nil", "n/a", "na", "noted", "noted and accepted", "complied", "accepted")
            and any(k in rem_low for k in ("deviation", "instead", "extend", "months", "not agreed"))
            and "no deviation" not in rem_low
        ):
            devs.append(f"`{firm}` (Complied=`{comp}`, Remarks=`{rem[:80]}`)")

    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        dev_block = re.split(
            r"\n\s*\|\s*(?:1\.\s*\|\s*I am aware|Checklist|Performance Statement)\b",
            tech_md[dev_idx:],
            maxsplit=1,
            flags=re.I,
        )[0]
        for line in dev_block.splitlines():
            low = line.lower()
            if any(k in low for k in ("delivery", "dp ", "schedule", "months")) and "no deviation" not in low:
                devs.append(f"Deviations table: `{re.sub(r'\\s+', ' ', line).strip()[:110]}`")

    offers_dir = root / "bidder_offers"
    if offers_dir.is_dir():
        for opath in sorted(offers_dir.glob("*_offer.md")):
            for line in _read(opath).splitlines():
                low = line.lower()
                if "delivery" in low and ("deviation" in low or "not agreed" in low) and "no deviation" not in low:
                    devs.append(f"{opath.name}: `{re.sub(r'\\s+', ' ', line).strip()[:110]}`")

    if devs:
        out.append(f"- **Delivery Schedule Compliance**: **⚠️ {len(devs)} DEVIATION(S) DETECTED**" + _format_multi_items(devs, indent="  ", limit=6))
    else:
        att_devs = _attached_dev_msgs(root, tech_md, "delivery")
        if att_devs:
            out.append(f"- **Delivery Schedule Compliance**: **⚠️ {len(att_devs)} ATTACHED-DOC DEVIATION(S)**" + _format_multi_items(att_devs, indent="  ", limit=6))
        elif dp_map:
            out.append(f"- **Delivery Schedule Compliance**: **PASS — All `{len(dp_map)}` bidders confirmed `Complied=Yes`; 0 delivery deviations**")
    return out


def _check_eligibility_mode_and_performance(root: Path, nit_text: str, tech_md: str, fin_text: str) -> list[str]:
    """Evaluate NIT Eligibility Mode: Approval-Based (RDSO/UVAM/Agency) and/or Supply Performance-Based."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    flat_nit = re.sub(r"\s+", " ", plain_nit)

    m_app_src = re.search(r"Procure\s*From\s*Approved\s*Sources\s*\|\s*(Yes|No)", plain_nit, re.I)
    m_app_ag = re.search(r"Approving\s*Agency\s*\|\s*([^|\n]+)", plain_nit, re.I)
    is_approval = bool(m_app_src and m_app_src.group(1).lower() == "yes")
    agency = m_app_ag.group(1).strip() if m_app_ag else "RDSO/Specified Agency"

    elig_clauses = [
        txt for sec, _, txt in _extract_nit_clauses(plain_nit) if "ELIGIBILITY" in sec.upper()
    ]
    elig_blob = " ".join(elig_clauses).lower()
    is_perf = (not is_approval) or any(
        k in elig_blob for k in ("past performance", "supply performance", "satisfactory performance", "similar item", "proven", "r-note", "rnote", "crac")
    )
    sr_auto_perf = bool(
        re.search(r"southern\s+railway.*?(?:performance|supply).*?(?:even if not|without|not uploaded|railway record|own record)", flat_nit, re.I)
        or re.search(r"(?:even if not|without)\s+uploaded.*?(?:southern\s+railway|sr\s+performance)", flat_nit, re.I)
    )

    modes: list[str] = []
    if is_approval:
        modes.append(f"Approval-Based (`{agency}` / UVAM)")
    if is_perf:
        modes.append("Supply Performance-Based")
    out.append(f"- **NIT Eligibility Basis**: {', '.join(modes) if modes else 'Standard'}")

    if is_approval:
        uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
        if uvam_status:
            app_c = sum(1 for v in uvam_status.values() if v == "Approved")
            dev_c = sum(1 for v in uvam_status.values() if v == "Developmental")
            out.append(
                f"  - **Agency Verification (`{agency}` / UVAM)**: Verified `{len(uvam_status)}` bidder(s) against UVAM directory "
                f"(`Approved={app_c}`, `Developmental={dev_c}`; see Section 3 for VendorID & PIN details)"
            )
        else:
            out.append(
                f"  - **⚠️ AGENCY VERIFICATION REQUIRED (`{agency}`)**: UVAM / `{agency}` vendor approval directory not found in `_extracted_bidder/` — "
                f"verify bidder approval status directly on `{agency}` / UVAM vendor approval page."
            )

    # Parse IREPS Performance Statement from ireps_tech_tabulation.md
    if tech_md and "| Performance Statement" in tech_md:
        perf_idx = tech_md.find("| Performance Statement")
        perf_block = re.split(r"\n\s*\|\s*(?:Responsiveness|Checklist)\b", tech_md[perf_idx:], maxsplit=1, flags=re.I)[0]
        cur_firm = ""
        perf_map: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
        no_perf: list[str] = []
        for line in perf_block.splitlines():
            s = line.strip()
            m_hdr = re.match(r"^\|\s*([A-Z0-9][^|\n]+?\(\d+\))\s*$", s)
            if m_hdr:
                cur_firm = m_hdr.group(1).strip()
                continue
            if not cur_firm:
                continue
            if "no performance details submitted" in s.lower():
                no_perf.append(cur_firm.split("-")[0].strip())
                continue
            m_po = re.match(
                r"^\|\s*([0-9A-Z/-]{8,})\s*\|\s*(\d{2}/\d{2}/\d{4})\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*[^|]*\|\s*[^|]*\|\s*[^|]*\|\s*([^|\n]+)",
                s,
            )
            if m_po:
                perf_map[cur_firm.split("-")[0].strip()].append(
                    (m_po.group(1).strip(), m_po.group(3).strip(), m_po.group(4).strip(), m_po.group(5).strip())
                )

        if perf_map or no_perf:
            submitted_s = ", ".join(
                f"{f} ({len(rows)} PO(s): " + "; ".join(f"{po} qty {q}/{oq} {rly}" for po, q, oq, rly in rows[:3]) + ")"
                for f, rows in sorted(perf_map.items())
            )
            out.append(
                f"  - **IREPS Performance Statement**: `{len(perf_map)}` bidder(s) submitted POs"
                + (f" [{submitted_s}]" if submitted_s else "")
                + f"; `{len(no_perf)}` bidder(s) submitted `No Performance details`"
            )
            if is_perf and no_perf:
                flag_msg = (
                    " (NIT allows SR own performance without upload — check eOffice/IREPS SR PO history)"
                    if sr_auto_perf
                    else " — **⚠️ ELIGIBILITY REVIEW REQUIRED** (check uploaded PO/IC/R-Note in `bidder_docs/`)"
                )
                out.append(f"  - **Performance-Based Eligibility Gap**: `{len(no_perf)}` bidder(s) have blank Performance Statement{flag_msg}")

    if sr_auto_perf:
        out.append("- **Southern Railway Own Performance Clause**: Present in NIT (SR PO execution considered even if not uploaded by bidder)")

    return out


def _check_emd_and_bid_securing_declaration(
    root: Path,
    nit_text: str,
    tech_md: str,
    fin_text: str,
    docs_map: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """Verify NIT EMD requirement and Bid Securing Declaration / exemption eligibility on tabulation page."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_emd = re.search(r"Earnest\s*Money\s*\(INR\)\s*\|\s*([\d,.]+)", plain_nit, re.I)
    emd_val = _parse_num(m_emd.group(1)) if m_emd else 0.0
    if emd_val <= 0:
        return ["- **EMD / Bid Securing Declaration**: NIT EMD=`0.00` (Not applicable)"]

    if not tech_md:
        return [f"- **EMD / Bid Securing Declaration**: NIT EMD=`Rs. {emd_val:,.0f}` (`ireps_tech_tabulation.md` not present)"]

    # Parse Bid Security Exemption Declaration list from ireps_tech_tabulation.md
    decl_bids: dict[str, str] = {}
    if "bid security exemption declaration" in tech_md.lower():
        after = re.split(r"Bid Security Exemption Declaration", tech_md, maxsplit=1, flags=re.I)[-1]
        block = re.split(r"\n\s*\|\s*(?:Statutory Variation|Option Clause|Standard Governing|Special Eligibility)\b", after, maxsplit=1, flags=re.I)[0]
        for line in block.splitlines():
            m_b = re.match(r"^\|\s*([^|\n]+?)\s*\[(\d+)\]\s*\|?\s*$", line.strip())
            if m_b:
                decl_bids[m_b.group(2)] = re.sub(r"\s+", " ", m_b.group(1)).strip()

    # Collect all quoting bidders from fin_text (item-wise or group-wise), plus MSE status from tech_md & Approved/Dev from UVAM
    all_bidders: dict[str, str] = {}
    for bname, bid_id in re.findall(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        all_bidders[bid_id] = bname.strip()
    if not all_bidders:
        for bname, bid_id in re.findall(r"\|\s*([^|\n]+?)\s*\|\s*Bid\s*ID/\s*Date/Time-\s*\[(\d+)\]", fin_text, re.I):
            all_bidders[bid_id] = bname.strip()
    if not all_bidders and "Bidder's Name / ID" in tech_md:
        ind_blk0 = re.split(
            r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
            tech_md.split("Bidder's Name / ID", 1)[1],
            maxsplit=1,
        )[0]
        for m_ind in re.finditer(r"\|\s*([^|\n]+?)\s*\[(\d+)\]", ind_blk0):
            all_bidders[m_ind.group(2)] = re.sub(r"\s+", " ", m_ind.group(1)).strip()

    mse_bids: set[str] = set()
    if "Bidder's Name / ID" in tech_md:
        ind_block = re.split(r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b", tech_md.split("Bidder's Name / ID", 1)[1], maxsplit=1)[0]
        cur_bid_id = ""
        for line in ind_block.splitlines():
            m_id = re.search(r"\[(\d+)\]", line)
            if m_id:
                cur_bid_id = m_id.group(1)
            if cur_bid_id and re.search(r"\bMSE\b", line, re.I) and "non-mse" not in line.lower():
                mse_bids.add(cur_bid_id)

    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    bdocs_info = docs_map or {}
    paid_emd_bidders: list[str] = []
    paid_bid_ids: set[str] = set()
    emd_amt_mismatches: list[str] = []
    for bid_id, nm in sorted(all_bidders.items()):
        if bid_id in decl_bids:
            continue
        bi = bdocs_info.get(bid_id, {})
        e_url = bi.get("emd_url", "")
        e_amt = float(bi["emd_amt"]) if bi.get("emd_amt") else 0.0
        e_ref = bi.get("emd_ref", "")
        e_sts = bi.get("emd_status", "")
        if e_url:
            paid_bid_ids.add(bid_id)
            amt_txt = f"Rs. {e_amt:,.0f}" if e_amt > 0 else "Receipt"
            ref_txt = f", Ref `{e_ref}`" if e_ref else ""
            sts_txt = f", Status `{e_sts}`" if e_sts and e_sts != "SUCCESS" else ""
            paid_emd_bidders.append(f"`{nm} [{bid_id}]` ([Paid {amt_txt}{ref_txt}{sts_txt}]({e_url}))")
            if e_amt > 0 and abs(e_amt - emd_val) >= 1.0:
                emd_amt_mismatches.append(f"`{nm} [{bid_id}]` paid `Rs. {e_amt:,.0f}` != NIT `Rs. {emd_val:,.0f}`")
            elif e_sts and e_sts != "SUCCESS":
                emd_amt_mismatches.append(f"`{nm} [{bid_id}]` EMD receipt status=`{e_sts}`")

    missing_decl = [
        f"`{nm} [{bid_id}]`"
        for bid_id, nm in sorted(all_bidders.items())
        if bid_id not in decl_bids and bid_id not in paid_bid_ids
    ]
    tender_prof = detect_tender_profile(root, nit_text=nit_text, fin_text=fin_text, tech_md=tech_md).get(
        "profile", "stores_non_stock"
    )
    unverified_exempt: list[str] = []
    for bid_id, nm in sorted(decl_bids.items()):
        if uvam_status.get(bid_id) in ("Approved",):
            continue
        if bid_id not in mse_bids:
            unverified_exempt.append(f"`{nm} [{bid_id}]` (not MSE and UVAM=`{uvam_status.get(bid_id, '?')}`)")
            continue
        bi = bdocs_info.get(bid_id, {})
        u_str = bi.get("udyam", "")
        u_act = bi.get("udyam_major_activity", "")
        u_mfg = bi.get("udyam_has_mfg", "")
        if "[Trading-only!]" in u_str or (u_act == "Trading" and not u_mfg):
            unverified_exempt.append(f"`{nm} [{bid_id}]` (MSE claimed, but Udyam is Trading-only)")
        elif tender_prof != "service_works" and (
            "[Services-only!]" in u_str or (u_act == "Services" and not u_mfg)
        ):
            unverified_exempt.append(
                f"`{nm} [{bid_id}]` (MSE claimed, but Udyam is Services-only — no Manufacturing NIC)"
            )

    if not decl_bids and not paid_emd_bidders:
        out.append(f"- **EMD / Bid Securing Declaration (NIT EMD `Rs. {emd_val:,.0f}`)**: **⚠️ Not found in `ireps_tech_tabulation.md`** — verify EMD payment / Bid Securing Declaration manually")
    else:
        status_flag = ""
        if paid_emd_bidders:
            status_flag += f"; **EMD Paid (`{len(paid_emd_bidders)}`)**: {', '.join(paid_emd_bidders)}"
        if emd_amt_mismatches:
            status_flag += f"; **⚠️ EMD Receipt Mismatch**: {', '.join(emd_amt_mismatches)}"
        if missing_decl:
            status_flag += f"; **⚠️ {len(missing_decl)} missing Bid Securing Decl / EMD Receipt**: {', '.join(missing_decl)}"
        if unverified_exempt:
            status_flag += f"; **⚠️ {len(unverified_exempt)} exemption eligibility check needed**: {', '.join(unverified_exempt)}"
        if not emd_amt_mismatches and not missing_decl and not unverified_exempt:
            status_flag += " — **PASS (all bidders covered via verified EMD payment or eligible MSE/Approved exemption)**"
        out.append(
            f"- **EMD / Bid Securing Declaration (NIT EMD `Rs. {emd_val:,.0f}`)**: `{len(decl_bids)}/{len(all_bidders) or len(decl_bids)}` exemption decl., `{len(paid_emd_bidders)}/{len(all_bidders) or len(paid_emd_bidders)}` paid EMD{status_flag}"
        )
    return out


def _check_for_delivery(nit_text: str, tech_md: str, root: Path) -> list[str]:
    """Verify NIT F.O.R. delivery condition (e.g. FOR Destination) and flag any bidder deviations."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    for_term = "Not specified"
    m_for = re.search(r"#\s*F\.O\.R\s*\n+#\s*Description\s*\n+#\s*([^\n]+)", plain_nit, re.I)
    if m_for:
        for_term = m_for.group(1).strip()
    elif re.search(r"for\s+destination\s+basis\s+by\s+road", plain_nit, re.I):
        for_term = "Destination (by road)"
    else:
        m_for_sc = re.search(r"F\.?O\.?R\.?\s*(?:Free\s+delivery\s+up\s+to\s+destination|Destination)[^\n|]*", plain_nit, re.I)
        if m_for_sc:
            raw_for = re.sub(r"\s+", " ", m_for_sc.group(0)).strip()
            raw_for = re.split(r"\s+(?:ii\)|iii\)|DELIVERY\s+SCHEDULE)\b", raw_for, maxsplit=1, flags=re.I)[0].strip()
            raw_for = re.sub(r"\s+(?:i|ii|iii)\)\s*$", "", raw_for, flags=re.I).strip()
            for_term = raw_for[:120]

    out.append(f"- **NIT F.O.R. Delivery Condition**: `{for_term}`")
    if not tech_md:
        return out

    for_map: dict[str, tuple[str, str]] = {}
    for_mode = False
    for line in tech_md.splitlines():
        s = line.strip()
        low = s.lower()
        if re.match(r"^\|\s*\d{1,2}\s*\|", s):
            for_mode = "for destination" in low or "f.o.r" in low
            continue
        if for_mode and s.startswith("|"):
            m_row = re.match(r"^\|\s*([^|]+\[\d+\])\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", s)
            if m_row:
                firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
                for_map[firm] = (m_row.group(2).strip(), m_row.group(3).strip())

    devs: list[str] = []
    for firm, (comp, rem) in sorted(for_map.items()):
        rem_low = rem.lower()
        if comp.lower() not in ("yes", "y") or (
            any(k in rem_low for k in ("ex-works", "ex works", "station of despatch", "deviation", "not agreed"))
            and "no deviation" not in rem_low
        ):
            devs.append(f"`{firm}` (Complied=`{comp}`, Remarks=`{rem}`)")

    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        dev_block = re.split(
            r"\n\s*\|\s*(?:1\.\s*\|\s*I am aware|Checklist|Performance Statement)\b",
            tech_md[dev_idx:],
            maxsplit=1,
            flags=re.I,
        )[0]
        for line in dev_block.splitlines():
            low = line.lower()
            if any(k in low for k in ("f.o.r", "for destination", "ex-works", "ex works", "station of despatch")) and "no deviation" not in low:
                # Ignore inspection/works address declarations
                if not any(k in low for k in ("inspection", "workshop")):
                    devs.append(f"Deviations table: `{re.sub(r'\\s+', ' ', line).strip()[:110]}`")

    offers_dir = root / "bidder_offers"
    if offers_dir.is_dir():
        for opath in sorted(offers_dir.glob("*_offer.md")):
            for line in _read(opath).splitlines():
                low = line.lower()
                if any(k in low for k in ("f.o.r", "ex-works", "station of despatch")) and (
                    "ex-works" in low or "ex works" in low or "station of despatch" in low
                ):
                    devs.append(f"{opath.name}: `{re.sub(r'\\s+', ' ', line).strip()[:110]}`")

    if "destination" in for_term.lower():
        devs.extend(_attached_dev_msgs(root, tech_md, "for"))

    if devs:
        out.append(f"- **F.O.R. Delivery Compliance**: **⚠️ {len(devs)} DEVIATION(S) DETECTED**: " + "; ".join(devs[:6]))
    elif for_map:
        out.append(f"- **F.O.R. Delivery Compliance**: **PASS — All `{len(for_map)}` bidders confirmed `Complied=Yes` (`{for_term}`)**")

    return out


def _check_guarantee_warranty(nit_text: str, tech_md: str, root: Path) -> list[str]:
    """Extract Guarantee/Warranty requirements from NIT/Special Conditions and check bidder compliance."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    reqs: list[str] = []
    m_item_war = re.search(r"Warranty\s*Period\s*:\s*([^\]\n]+)", plain_nit, re.I)
    if m_item_war:
        reqs.append(f"NIT Item Details=`{m_item_war.group(1).strip()[:100]}`")

    if nit_text:
        for sec, no, txt in _extract_nit_clauses(plain_nit):
            low_t = txt.lower()
            if ("technical" in sec.lower() or "special condition" in sec.lower()) and any(
                k in low_t for k in ("guarantee", "warranty")
            ):
                m_sub = re.search(r"(?:Guarantee\s*/\s*Warranty|Warranty|Guarantee)\s*[:\s-]+([^\n]{10,160})", txt, re.I)
                snippet = re.sub(r"\s+", " ", m_sub.group(1)).strip()[:140] if m_sub else txt[:140]
                reqs.append(f"{sec} #{no}: `{snippet}`")

    if not reqs:
        ext_dir = root / "_extracted"
        if ext_dir.is_dir():
            for md_p in sorted(ext_dir.glob("*.md")):
                if md_p.name.startswith(("viewNitPdf", "eoffice_")):
                    continue
                if any(k in md_p.name.lower() for k in ("special", "ratecontract", "spec", "guidelines")):
                    m_gw = re.search(r"Guarantee\s*/\s*Warranty\s*[:|-]\s*([^\n]{10,180})", _read(md_p), re.I)
                    if m_gw:
                        reqs.append(f"{md_p.stem}: `{re.sub(r'\\s+', ' ', m_gw.group(1)).strip()[:140]}`")
                        break

    req_months: int | None = None
    for r_item in reqs:
        pm = _parse_warranty_months(r_item)
        if pm is not None:
            req_months = pm if req_months is None else min(req_months, pm)
    if req_months is None and tech_md:
        for t_line in tech_md.splitlines():
            if "warranty" in t_line.lower() or "guarantee" in t_line.lower():
                pm = _parse_warranty_months(t_line)
                if pm is not None:
                    req_months = pm if req_months is None else min(req_months, pm)

    if not reqs:
        if req_months is None:
            req_months = 30
        out.append(
            "- **Guarantee / Warranty Requirement**: Not explicitly specified in NIT/Spec — "
            "**Default: SR Part B Para `11.0(b)` (30 months from delivery; 60-day rectification/replacement SLA per Para `11.0(c)`)**"
        )
    else:
        if req_months is None:
            req_months = 30
        out.append("- **Guarantee / Warranty Requirement** (`Part B Para 11.0(b)`): " + " | ".join(reqs[:3]))

    if not tech_md:
        return out

    # Parse Guarantee/Warranty compliance tables in ireps_tech_tabulation.md
    gw_clauses: list[tuple[str, dict[str, tuple[str, str]]]] = []
    cur_label = ""
    cur_map: dict[str, tuple[str, str]] = {}
    for line in tech_md.splitlines():
        s = line.strip()
        low = s.lower()
        m_cl = re.match(r"^\|\s*(\d{1,2})\s*\|\s*(.+)$", s)
        if m_cl:
            if cur_label and cur_map:
                gw_clauses.append((cur_label, cur_map))
            cur_map = {}
            is_emd_or_sd_bg = (
                any(k in low for k in ("earnest money", "bid security", "security deposit", "bank guarantee"))
                and "warranty" not in low
            )
            if ("guarantee" in low or "warranty" in low) and not is_emd_or_sd_bg:
                cur_label = f"Clause #{m_cl.group(1)}"
            else:
                cur_label = ""
            continue
        if cur_label and s.startswith("|"):
            m_row = re.match(r"^\|\s*([^|]+\[\d+\])\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", s)
            if m_row:
                firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
                cur_map[firm] = (m_row.group(2).strip(), m_row.group(3).strip())
    if cur_label and cur_map:
        gw_clauses.append((cur_label, cur_map))

    deviations: list[str] = []
    total_bidders = 0
    for cl_label, fmap in gw_clauses:
        total_bidders = max(total_bidders, len(fmap))
        for firm, (comp, rem) in sorted(fmap.items()):
            rem_low = rem.lower()
            q_months = _parse_warranty_months(rem)
            downward = (
                q_months is not None
                and req_months is not None
                and q_months < req_months
                and "as per tender" not in rem_low
                and "no deviation" not in rem_low
            )
            if downward:
                deviations.append(
                    f"{cl_label} `{firm}` DOWNWARD WARRANTY DEVIATION (`{q_months}m` < `{req_months}m` required per Part B Para `11.0(b)`; Remarks=`{rem}`)"
                )
            elif comp.lower() not in ("yes", "y") or (
                any(k in rem_low for k in ("deviation", "instead", "except", "not agreed", "months only"))
                and "no deviation" not in rem_low
            ):
                deviations.append(f"{cl_label} `{firm}` (Complied=`{comp}`, Remarks=`{rem}`)")

    # Also check Deviations table via _extract_bidder_deviations & bidder_offers/
    for d in _extract_bidder_deviations(tech_md):
        det_low = d["detail"].lower()
        if "warranty" in det_low or "guarantee" in det_low:
            q_months = _parse_warranty_months(d["detail"])
            if q_months is not None and req_months is not None and q_months < req_months:
                deviations.append(
                    f"Deviations ({d['bidder']} `{d['bid_id']}`): DOWNWARD WARRANTY DEVIATION (`{q_months}m` < `{req_months}m` required per Part B Para `11.0(b)`)"
                )
            else:
                deviations.append(f"Deviations ({d['bidder']} `{d['bid_id']}`): `{d['detail'][:120]}`")

    offers_dir = root / "bidder_offers"
    if offers_dir.is_dir():
        for opath in sorted(offers_dir.glob("*_offer.md")):
            for line in _read(opath).splitlines():
                low = line.lower()
                if ("warranty" in low or "guarantee" in low) and ("not agreed" in low or ("deviation" in low and "no deviation" not in low and "nil" not in low)):
                    deviations.append(f"{opath.name}: `{re.sub(r'\\s+', ' ', line).strip()[:120]}`")

    deviations.extend(_attached_dev_msgs(root, tech_md, "warranty"))
    if deviations:
        out.append(f"- **Guarantee / Warranty Compliance**: **⚠️ {len(deviations)} DEVIATION(S) DETECTED**" + _format_multi_items(deviations, indent="  ", limit=6))
    elif gw_clauses:
        out.append(f"- **Guarantee / Warranty Compliance**: **PASS — All `{total_bidders}` bidders confirmed `Complied=Yes` across `{len(gw_clauses)}` warranty clause(s); 0 deviations**")
    else:
        out.append("- **Guarantee / Warranty Compliance**: **PASS — 0 deviations from default IRS Conditions warranty found in Deviations tab / bidder offers**")

    return out


def _check_inspection_clauses(nit_text: str, tech_md: str, root: Path) -> list[str]:
    """Verify NIT Inspection Agency / Stage Inspection clauses and flag any bidder deviations."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    m_ag = re.search(r"Inspection\s*Agency\s*\|\s*([^|\n]+)", plain_nit, re.I)
    m_st = re.search(r"Stage\s*Inspection\s*([^\n|]+)", plain_nit, re.I)
    agency = m_ag.group(1).strip() if m_ag else "?"
    stage = m_st.group(1).strip() if m_st else "?"

    other_insp: list[str] = []
    if nit_text:
        for sec, no, txt in _extract_nit_clauses(plain_nit):
            if ("other condition" in sec.lower() or "special condition" in sec.lower()) and "inspection" in txt.lower():
                other_insp.append(f"{sec} #{no}: `{txt[:120]}`")

    req_str = f"Agency=`{agency}`, Stage Inspection=`{stage}`"
    if other_insp:
        req_str += " | " + " | ".join(other_insp[:2])
    out.append(f"- **NIT Inspection Clause**: {req_str}")

    if not tech_md:
        return out

    # 1. Check Custom/Other Compliance inspection table for explicit 'No' / deviation
    agency_devs: list[str] = []
    insp_mode = False
    for line in tech_md.splitlines():
        s = line.strip()
        low = s.lower()
        if re.match(r"^\|\s*\d{1,2}\s*\|", s):
            insp_mode = "inspection by" in low or "inspection agency" in low
            continue
        if insp_mode and s.startswith("|"):
            m_row = re.match(r"^\|\s*([^|]+\[\d+\])\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", s)
            if m_row:
                firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
                comp = m_row.group(2).strip()
                rem = m_row.group(3).strip()
                if comp.lower() in ("no", "n", "not complied") or (
                    rem.lower() not in ("nil", "n/a", "na", "noted", "complied", "accepted")
                    and any(k in rem.lower() for k in ("deviation", "instead", "consignee", "rites", "rdso"))
                ):
                    agency_devs.append(f"`{firm}` (Complied=`{comp}`, Remarks=`{rem[:80]}`)")

    # 2. Scan Deviations table in ireps_tech_tabulation.md per bidder
    addr_decls: list[str] = []
    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        dev_block = re.split(
            r"\n\s*\|\s*(?:1\.\s*\|\s*I am aware|Checklist|Performance Statement)\b",
            tech_md[dev_idx:],
            maxsplit=1,
            flags=re.I,
        )[0]
        cur_firm = ""
        for line in dev_block.splitlines():
            s = line.strip()
            m_hdr = re.match(r"^\|\s*([A-Z0-9][^|\n]+?\(\d+\))\s*$", s)
            if m_hdr:
                cur_firm = m_hdr.group(1).strip()
                continue
            low = s.lower()
            if cur_firm and ("inspection" in low or "tpi" in low) and "no deviation" not in low:
                # Check if bidder is changing inspection agency/stage vs declaring inspection/works address
                ag_low = agency.lower()
                changes_agency = (
                    ("tpi" in ag_low and any(k in low for k in ("consignee inspection", "inspection by consignee", "inspection by rites", "inspection by rdso")))
                    or ("stage" in low and ("required" in low or "waived" in low))
                )
                snippet = re.sub(r"\s+", " ", s.replace("|", " ")).strip()[:110]
                if changes_agency:
                    agency_devs.append(f"`{cur_firm}`: `{snippet}`")
                else:
                    addr_decls.append(f"`{cur_firm.split('-')[0].strip()}` (`{snippet[:75]}`)")

    agency_devs.extend(_attached_dev_msgs(root, tech_md, "inspection"))
    if agency_devs:
        out.append(f"- **Inspection Clause Compliance**: **⚠️ {len(agency_devs)} DEVIATION(S) DETECTED**" + _format_multi_items(agency_devs, indent="  "))
    else:
        out.append("- **Inspection Clause Compliance**: **PASS — 0 inspection agency or stage-inspection deviations found**")
    if addr_decls:
        out.append(f"  - Inspection/Works Addresses in Deviations Tab ({len(addr_decls)} bidder(s), cross-checked vs. UVAM in Sec. 3):" + _format_multi_items(addr_decls, indent="    "))

    return out


def _check_min_quoted_quantity(fin_text: str) -> list[str]:
    """Check SR Tender Condition Para 4.2: bidders must quote >= 50% of tendered quantity."""
    if not fin_text:
        return []
    out: list[str] = []

    # Determine total tendered quantity from ItemCode row or consignee headers
    total_tender_qty = 0.0
    m_item = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,.]+)", fin_text)
    if m_item:
        total_tender_qty = _parse_num(m_item.group(1))
    if total_tender_qty <= 0:
        total_tender_qty = sum(_parse_num(x) for x in re.findall(r"Qty\s*\(Consignee\)\s*-\s*([\d,.]+)", fin_text, re.I))
    if total_tender_qty <= 0:
        return []

    bidder_qty: dict[str, float] = defaultdict(float)
    bidder_name: dict[str, str] = {}
    row_re = re.compile(
        r"\|\s*([^|/]+?)\s*/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|",
        re.I,
    )
    for m in row_re.finditer(fin_text):
        name, _, bid_id, qty_s = m.group(1).strip(), m.group(2), m.group(3), m.group(4)
        bidder_name[bid_id] = name.split("-")[0].strip()
        bidder_qty[bid_id] += _parse_num(qty_s)

    if not bidder_qty:
        return []

    threshold = 0.50 * total_tender_qty
    short_bidders: list[str] = []
    for bid_id, q in sorted(bidder_qty.items()):
        if q + 1e-6 < threshold:
            pct = round(q / total_tender_qty * 100.0, 1)
            short_bidders.append(f"`{bidder_name[bid_id]} [{bid_id}]` quoted `{int(q)}/{int(total_tender_qty)}` (`{pct}%`)")

    if short_bidders:
        out.append(
            f"- **Min 50% Quoted Quantity (`SR Tender Condition Para 4.2`)**: **⚠️ DEVIATION — {len(short_bidders)}/{len(bidder_qty)} bidder(s) quoted < 50% (`{threshold:.0f}` nos.)**"
            + _format_multi_items(short_bidders, indent="  ")
        )
    else:
        full_cnt = sum(1 for q in bidder_qty.values() if abs(q - total_tender_qty) < 1e-6)
        out.append(
            f"- **Min 50% Quoted Quantity (`SR Tender Condition Para 4.2`)**: **PASS** — All `{len(bidder_qty)}` bidders quoted >= 50% of `{int(total_tender_qty)}` nos. (`{full_cnt}/{len(bidder_qty)}` quoted 100%)"
        )
    return out


def _check_nit_and_eligibility(
    root: Path,
    nit_text: str,
    fin_text: str,
    parsed_ireps: ParsedIreps | None = None,
) -> list[str]:
    """Check NIT attachments vs _common_docs, diff NIT clauses, and enforce sacrosanct eligibility."""
    out: list[str] = []
    if not nit_text:
        return ["- NIT PDF (`viewNitPdf_*.md`) not found."]

    common_dir = _find_common_docs_dir(root)

    # 1. Attached documents vs _common_docs/manifest.json
    docs_md = _read(_find_file(root, ["ireps_03_viewDocsDetails.md"])) or nit_text
    manifest_entries: list[dict] = []
    tech_patterns: list[str] = [
        r"\bdrawing\b",
        r"\birs\s+specification\b",
        r"\brdso\s+specification\b",
        r"\bguidelines\s+and\s+str\b",
        r"\bstr\b",
    ]
    if common_dir and (common_dir / "manifest.json").is_file():
        try:
            manifest_data = json.loads((common_dir / "manifest.json").read_text(encoding="utf-8"))
            manifest_entries = manifest_data.get("common_attachments", [])
            if "technical_attachment_patterns" in manifest_data:
                tech_patterns = manifest_data["technical_attachment_patterns"]
        except (OSError, ValueError, json.JSONDecodeError):
            manifest_entries = []

    attached_rows: list[tuple[str, str]] = []
    for line in docs_md.splitlines():
        if ".pdf" not in line.lower() or "|" not in line:
            continue
        cols = [c.strip() for c in line.split("|") if c.strip()]
        pdf_col = next((c for c in cols if c.lower().endswith(".pdf") and "viewnitpdf" not in c.lower()), None)
        if not pdf_col:
            continue
        desc = " ".join(c for c in cols if c != pdf_col and not c.isdigit())
        if desc:
            attached_rows.append((pdf_col, desc))

    if attached_rows:
        std_docs: list[str] = []
        tech_docs: list[str] = []
        non_std_docs: list[str] = []
        for fname, desc in attached_rows:
            matched = None
            for entry in manifest_entries:
                if any(re.search(pat, desc, re.I) for pat in entry.get("match_patterns", [])):
                    matched = entry.get("canonical_file")
                    break
            if matched:
                common_pdf = root.parent / "_common_docs" / matched
                local_pdf = root / fname
                if local_pdf.is_file():
                    std_docs.append(f"[`{fname}` ({desc})]({fname})")
                elif common_pdf.is_file():
                    std_docs.append(f"[`{fname}` ({desc})](../_common_docs/{matched})")
                else:
                    std_docs.append(f"`{fname}` ({desc} -> `_common_docs/{matched}`)")
            elif any(re.search(pat, desc, re.I) or re.search(pat, fname, re.I) for pat in tech_patterns):
                local_pdf = root / fname
                tech_docs.append(f"[`{fname}` ({desc})]({fname})" if local_pdf.is_file() else f"`{fname}` ({desc})")
            else:
                local_pdf = root / fname
                non_std_docs.append(f"[`{fname}` ({desc})]({fname})" if local_pdf.is_file() else f"`{fname}` ({desc})")
        out.append(
            f"- **NIT Attached Documents**: `{len(std_docs)}` standard in `_common_docs/`, "
            f"`{len(tech_docs)}` technical/spec, `{len(non_std_docs)}` tender-specific/new"
        )
        if std_docs:
            out.append(f"  - Standard: {', '.join(std_docs)}")
        if tech_docs:
            out.append(f"  - ℹ️ Technical / Spec: {', '.join(tech_docs)}")
        for nd in non_std_docs:
            out.append(f"  - **⚠️ NON-STANDARD NIT ATTACHMENT — Manual Review Required**: {nd}")

    # 2. Sacrosanct Header & Eligibility Conditions (Section 4)
    clean_nit = _clean_nit_text(nit_text)
    plain_nit = clean_nit.replace("**", "")
    flat_nit = re.sub(r"\s+", " ", plain_nit)

    sac_params: list[str] = []
    for label, pat in [
        ("Approved Sources", r"Procure\s*From\s*Approved\s*Sources\s*\|\s*([^|\n]+)"),
        ("Approving Agency", r"Approving\s*Agency\s*\|\s*([^|\n]+)"),
        ("Inspection Agency", r"Inspection\s*Agency\s*\|\s*([^|\n]+)"),
        ("Stage Inspection", r"Stage\s*Inspection\s*([^\n|]+)"),
        ("MII Class-I", r"Reserved\s*for\s*Class\s*I\s*Suppliers\s*\|\s*([^|\n]+)"),
        ("MII LCT-I", r"Local\s*Content\s*Threshold[^|\n]*\|\s*(\d+%?)"),
        ("MSE Pref %", r"Purchase\s*Preference\s*Quantity\s*\(%\)\s*\|\s*([^|\n]+)"),
        ("Validity", r"Validity\s*of\s*Offer\s*\(\s*Days\)\s*\|\s*(\d+)"),
        ("EMD", r"Earnest\s*Money\s*\(INR\)\s*\|\s*([\d,.]+)"),
        ("UVAM Item ID", r"Item\s*Id\s*[:-]+\s*(\d+)"),
    ]:
        m = re.search(pat, plain_nit, re.I)
        if m:
            sac_params.append(f"{label}=`{m.group(1).strip()[:50]}`")
    if sac_params:
        out.append(f"- **Sacrosanct NIT Parameters**: {', '.join(sac_params)}")

    clauses = _extract_nit_clauses(clean_nit)
    elig_clauses = [(sec, no, txt) for sec, no, txt in clauses if "ELIGIBILITY" in sec.upper()]
    if elig_clauses:
        out.append(f"- **Sacrosanct Eligibility Conditions (`Section 4`, `{len(elig_clauses)}` clauses — MUST be enforced)**:")
        for _, no, txt in elig_clauses:
            out.append(f"  - `{no}.` {txt[:260]}")
        # Cross-check Developmental vendor condition if mentioned
        elig_blob = " ".join(t for _, _, t in elig_clauses).lower()
        if "developmental" in elig_blob and "without any condition" in elig_blob:
            uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
            dev_cnt = sum(1 for v in uvam_status.values() if v == "Developmental")
            app_cnt = sum(1 for v in uvam_status.values() if v == "Approved")
            out.append(
                f"  - **Eligibility Cross-Check (Source UVAM)**: `Approved`=`{app_cnt}`, `Developmental`=`{dev_cnt}` "
                "(verify Developmental bidders are listed on UVAM *without any condition* per RB lr. 09/05/2025)"
            )

    # 3. NIT Clause Diffing against _common_docs/standard_nit_clauses.json
    baseline: dict = {}
    if common_dir and (common_dir / "standard_nit_clauses.json").is_file():
        try:
            baseline = json.loads((common_dir / "standard_nit_clauses.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            baseline = {}

    if baseline:
        nit_pdfs = sorted(root.glob("viewNitPdf*.pdf"))
        nit_pdf_name = nit_pdfs[0].name if nit_pdfs else ""
        baseline_link = (
            "[`standard_nit_clauses.json`](../_common_docs/standard_nit_clauses.json)"
            if (common_dir / "standard_nit_clauses.json").is_file()
            else "`_common_docs/standard_nit_clauses.json`"
        )

        def _nit_clause_page(clause_txt: str) -> int:
            needle = re.sub(r"\s+", " ", clause_txt).strip()[:40].lower()
            cur_p = 1
            for ln in nit_text.splitlines():
                mp = re.match(r"^<!--\s*Page\s+(\d+)\s*-->$", ln.strip())
                if mp:
                    cur_p = int(mp.group(1))
                    continue
                if needle and needle in re.sub(r"<br>|\*+", " ", ln).lower():
                    return cur_p
            return 1

        checkable = [(sec, no, txt) for sec, no, txt in clauses if "ELIGIBILITY" not in sec.upper()]
        non_standard: list[tuple[str, str, str]] = []
        for sec, no, txt in checkable:
            if not _is_standard_clause(sec, txt, baseline):
                non_standard.append((sec, no, txt))
        out.append(
            f"- **NIT Clause Baseline Diff**: Checked `{len(checkable)}` clauses against {baseline_link}; "
            f"`{len(checkable) - len(non_standard)}` standard, `{len(non_standard)}` non-standard/new"
        )
        for sec, no, txt in non_standard[:12]:
            pg_n = _nit_clause_page(txt)
            c_ref = f"[{sec} #{no} (p.{pg_n})]({nit_pdf_name}#page={pg_n})" if nit_pdf_name else f"{sec} #{no} (p.{pg_n})"
            out.append(f"  - **⚠️ NON-STANDARD / NEW NIT CLAUSE [{c_ref}] — Manual Review Required**: {txt[:220]}")

    # 4. Non-Stock Consignee-wise Delivery Schedule vs Item Details
    consignee_qtys: dict[str, float] = {}
    for line in plain_nit.splitlines():
        m_con = re.search(r"(SSE/[^,|]+|SR\.DMM/[^,|]+|DY\.?CMM/[^,|]+|AMM/[^,|]+|CSD/[^,|]+|DMM/[^,|]+|GSD/[^,|]+).*?([\d,.]+)\s*Numbers", line, re.I)
        if m_con:
            cname = re.sub(r"\s+", "", m_con.group(1)).strip().upper()
            consignee_qtys[cname] = _parse_num(m_con.group(2))

    for sec, no, txt in clauses:
        if "non-stock" in txt.lower() and "consignee" in txt.lower() and "delivery" in txt.lower():
            # Parse numbered/dotted sub-items like "1.SSE / DLX / CW / PER:220 nos-..." or ". SSE / AC / GOC -20 Nos..."
            sub_items = re.findall(r"(?:^|\d+\s*\.|\.\s+)(SSE\s*/[^-:]+?)\s*[-:]\s*(.+?)(?=(?:\d+\s*\.|\.\s+)SSE\s*/|$)", txt, re.I)
            if sub_items and consignee_qtys:
                sched_map: dict[str, float] = {}
                for raw_name, body in sub_items:
                    cname = re.sub(r"\s+", "", raw_name).upper()
                    m_tot = re.match(r"^\s*(\d+)\s*nos?\s*[-:]", body, re.I)
                    if m_tot:
                        qty = float(m_tot.group(1))
                    else:
                        qty = sum(float(x) for x in re.findall(r"(\d+)\s*nos?\b", body, re.I))
                    sched_map[cname] = qty
                sched_sum = sum(sched_map.values())
                ns_consignees = {k: v for k, v in consignee_qtys.items() if k.startswith("SSE/")}
                ns_sum = sum(ns_consignees.values())
                missing = [f"{k} ({int(v)})" for k, v in ns_consignees.items() if k not in sched_map]
                gap_flag = ""
                if missing or abs(sched_sum - ns_sum) > 0.01:
                    gap_flag = f" **⚠️ CONSIGNEE SCHEDULE GAP**: `{int(sched_sum)}/{int(ns_sum)}` Non-Stock nos. covered; unlisted/differing: {', '.join(missing)}"
                out.append(f"- **Non-Stock Delivery Schedule (`{sec} #{no}`)**: {len(sched_map)} consignees (`{int(sched_sum)}` nos.){gap_flag}")
            break

    # 5. MII > Rs. 10 Cr CA Certificate Trigger & SD / LD / Fall Clause / Land Border / Integrity Checks
    m_sd = re.search(r"security deposit[^.\n]*?(\d+%)", flat_nit, re.I)
    if m_sd:
        out.append(f"- **Security Deposit (NIT)**: `{m_sd.group(1)}` required (check exemption/applicability in TCM & draft PO)")

    tech_md = _read(root / "ireps_tech_tabulation.md")

    # 5a. Liquidated Damages (LD) Check (Part B Para 7.7.1.1 / IRS Clause 7.5(b))
    ld_blocks = [m.group(0) for m in re.finditer(r"liquidated\s+damages[^\n]{0,220}", flat_nit, re.I)]
    ld_rates = [
        m.group(1)
        for blk in ld_blocks
        for m in re.finditer(r"(\d+(?:\.\d+)?|1/2)\s*%\s*(?:per\s*week|/\s*week|per\s*wk)", blk, re.I)
    ]
    ld_caps = [
        m.group(1)
        for blk in ld_blocks
        for m in re.finditer(r"(?:max(?:imum)?|upper\s+limit|capped\s+at|subject\s+to)[^.\n]{0,40}?(\d+(?:\.\d+)?)\s*%", blk, re.I)
    ]
    non_std_ld_rate = [r for r in ld_rates if r not in ("0.5", "0.50", "1/2")]
    non_std_ld_cap = [c for c in ld_caps if c not in ("10", "10.0")]
    ld_bidder_dev = bool(
        tech_md
        and re.search(r"(?:liquidated\s+damages|failure\s+consequences)[^\n]{0,160}\bNo\b", tech_md, re.I)
    )
    if non_std_ld_rate or non_std_ld_cap or ld_bidder_dev:
        reasons = []
        if non_std_ld_rate:
            reasons.append(f"rate={','.join(non_std_ld_rate)}%/wk")
        if non_std_ld_cap:
            reasons.append(f"cap={','.join(non_std_ld_cap)}%")
        if ld_bidder_dev:
            reasons.append("bidder deviation in TechTab")
        out.append(
            f"- **Liquidated Damages (Part B Para 7.7.1.1 / IRS 7.5(b))**: **⚠️ NON-STANDARD / DEVIATION — Manual Review Required** ({'; '.join(reasons)})"
        )
    elif ld_rates or ld_caps:
        out.append(
            "- **Liquidated Damages (Part B Para 7.7.1.1 / IRS 7.5(b))**: **PASS** (NIT explicit `0.5%/wk, max 10%`)"
        )
    else:
        out.append(
            "- **Liquidated Damages (Part B Para 7.7.1.1 / IRS 7.5(b))**: **PASS** (Governed by IRS Clause `7.5(b)` / SR Part B Para `7.7.1.1` — `0.5%/wk, max 10%`)"
        )

    # 5b. Fall Clause Applicability Check (Part B Para 9.1.1 / 9.1.2 / 9.1.3)
    rc_pdfs = sorted(root.glob("*RateContract*.pdf")) + sorted(root.glob("*rate_contract*.pdf"))
    is_rate_contract = bool(
        rc_pdfs
        or re.search(r"\bRate\s+Contract\b", flat_nit, re.I)
    )
    rc_pdf_txt = ""
    for rcp in rc_pdfs[:2]:
        c_rc = root / "_extracted" / f"{rcp.stem}.md"
        if c_rc.is_file():
            rc_pdf_txt += "\n" + _read(c_rc)
    fall_in_nit = bool(re.search(r"\bfall\s+clause\b", flat_nit, re.I))
    fall_in_rc_pdf = bool(re.search(r"\bfall\s+clause\b", rc_pdf_txt, re.I))
    fall_not_app = bool(re.search(r"\bfall\s+clause\b[^.\n]{0,60}\bnot\s+applicable\b", flat_nit, re.I))
    if is_rate_contract:
        if fall_in_nit or fall_in_rc_pdf:
            out.append(
                "- **Fall Clause (Part B Para 9.1.1–9.1.3)**: **PASS** (Rate Contract — Fall Clause present; enforce Para `9.1.3` price-reduction certificate with each bill)"
            )
        else:
            out.append(
                "- **Fall Clause (Part B Para 9.1.1–9.1.3)**: **⚠️ REVIEW** (Rate Contract — Fall Clause not detected in NIT text; verify Para `9.1.2` inclusion in attached Rate Contract Conditions & PO)"
            )
    else:
        if fall_in_nit and not fall_not_app:
            out.append(
                "- **Fall Clause (Part B Para 9.1.1)**: **⚠️ NON-COMPLIANT** (Fixed Quantity Contract — Fall Clause must NOT be applied per Part B Para `9.1.1`)"
            )
        else:
            out.append(
                "- **Fall Clause (Part B Para 9.1.1)**: **PASS** (N/A — Fixed Quantity Contract per Part B Para `9.1.1`)"
            )

    # 5c. EMD Statutory Slab Verification (Part A Para 2.1, 2.3)
    m_adv = re.search(r"Advertised\s*Value\s*\|\s*([\d,]+(?:\.\d+)?)", tech_md or "", re.I) or re.search(
        r"Advertised\s*Value\s*[:|]\s*([\d,]+(?:\.\d+)?)", flat_nit, re.I
    )
    m_emd = re.search(r"Earnest\s*Money\s*\(INR\)\s*[:|]\s*([\d,]+(?:\.\d+)?)", tech_md or "", re.I) or re.search(
        r"Earnest\s*Money\s*\(INR\)\s*[:|]\s*([\d,]+(?:\.\d+)?)", flat_nit, re.I
    )
    if m_adv and m_emd:
        adv_val = _parse_num(m_adv.group(1))
        nit_emd = _parse_num(m_emd.group(1))
        emd_info = _compute_sr_emd(adv_val)
        expected = emd_info["emd_amount"]
        slab = emd_info["slab"]
        if abs(nit_emd - expected) < 1.0:
            out.append(
                f"- **EMD Statutory Check (Part A Para 2.3)**: **PASS** — NIT EMD `Rs. {nit_emd:,.0f}` "
                f"matches statutory slab ({slab}) on Advertised Value `Rs. {adv_val:,.0f}`"
            )
        else:
            out.append(
                f"- **EMD Statutory Check (Part A Para 2.3)**: **⚠️ MISMATCH** — NIT EMD `Rs. {nit_emd:,.0f}` "
                f"vs statutory `Rs. {expected:,.0f}` ({slab}) on Advertised Value `Rs. {adv_val:,.0f}` "
                "(verify Para `2.1(a)(ii)` / `2.4` competent authority approval)"
            )

    # 5d. Option Clause Check (Part B Para 2.4 / 2.5)
    opt_ctx = ""
    if tech_md:
        m_opt_t = re.search(r"\|\s*Option\s+Clause\s*\|.*?(?=\n\s*#{1,3}\s|\Z)", tech_md, re.S | re.I)
        if m_opt_t:
            opt_ctx += " " + m_opt_t.group(0)
    for m_opt_n in re.finditer(r"option\s+clause[^\n]{0,220}|increase\s+the\s+contract\s+quantity\s+up\s+to\s+\d+\s*%", flat_nit, re.I):
        opt_ctx += " " + m_opt_n.group(0)
    if opt_ctx.strip():
        opt_pcts = re.findall(r"(\d+(?:\.\d+)?)\s*%", opt_ctx)
        if any(p in ("30", "30.0") for p in opt_pcts):
            out.append(
                "- **Option Clause (Part B Para 2.4)**: **PASS** — Standard `+30%` quantity option clause "
                "incorporated in NIT (exercisable within Delivery Period with reasonable notice per Para `2.5.1`)"
            )
        elif opt_pcts:
            out.append(
                f"- **Option Clause (Part B Para 2.4)**: **⚠️ NON-STANDARD** — Option Clause specifies `{opt_pcts[0]}%` (standard is `30%`)"
            )
        else:
            out.append(
                "- **Option Clause (Part B Para 2.4)**: **INFO** — Option Clause mentioned without explicit percentage"
            )
    else:
        out.append(
            "- **Option Clause (Part B Para 2.4)**: **INFO** — Not incorporated in NIT (applicable only where specifically mentioned per Para `2.4`)"
        )

    # 5e. Statement of Deviations Check (Part A Para 9.0)
    all_devs = _extract_bidder_deviations(tech_md, include_non_substantive=True)
    devs = [d for d in all_devs if d.get("substantive", "true") == "true"]
    non_sub_bidders = sorted({f"{d['bidder']} ({d['bid_id']})" for d in all_devs if d.get("substantive") == "false"})
    non_sub_note = (
        f" (non-substantive administrative/reiterative remarks in Deviations tab ignored per IREPS confirmation: {', '.join(non_sub_bidders[:4])})"
        if non_sub_bidders
        else ""
    )
    if not devs:
        out.append(
            f"- **Statement of Deviations (Part A Para 9.0)**: **PASS** — 0 substantive Commercial/Technical deviations quoted across bidders{non_sub_note}"
        )
    else:
        by_bid = defaultdict(list)
        for d in devs:
            by_bid[(d["bidder"], d["bid_id"])].append(f"[{d['kind']}] {d['detail']}")
        previews = [f"{b} ({bid}): {'; '.join(items[:2])}" for (b, bid), items in list(by_bid.items())[:4]]
        out.append(
            f"- **Statement of Deviations (Part A Para 9.0)**: **⚠️ {len(by_bid)} BIDDER(S) WITH SUBSTANTIVE DEVIATIONS** — "
            f"{'; '.join(previews)} (offers with IRS/Special Condition deviations liable to be ignored per Para `9.0(3)`){non_sub_note}"
        )

    # 5f. Allied / Sister Concerns & Code of Integrity Cross-Check (Part B Para 22.0–24.0)
    allied = _check_allied_sister_concerns(root, tech_md, parsed_ireps=parsed_ireps)
    if allied["bidders_checked"] > 0:
        if not allied["flags"]:
            out.append(
                f"- **Allied / Sister Concerns (Part B Para 22.0–24.0)**: **PASS** — "
                f"0 cross-bidder collisions across PAN/GSTIN root, Bid IP, Email, Phone, Address, and UVAM Sister Concerns "
                f"(`{allied['bidders_checked']}` bidders checked; `{allied['pan_bidders']}` with PAN/GSTIN, `{allied['ip_bidders']}` with DSC/IP)"
            )
        else:
            previews = [
                f"{f['kind']}=`{f['value']}` ({', '.join(f['bidders'])})"
                for f in allied["flags"][:6]
            ]
            out.append(
                f"- **Allied / Sister Concerns (Part B Para 22.0–24.0)**: **⚠️ {len(allied['flags'])} CROSS-BIDDER MATCH(ES) — REVIEW** — "
                f"{'; '.join(previews)} "
                "(verify Para `22.0(c)/(e)/(f)` & `23.0(a)` Code of Integrity disclosures; offers from allied/sister concerns liable to be ignored)"
            )

    if fin_text and consignee_qtys:
        total_qty = sum(consignee_qtys.values())
        m_l1_tur = re.search(r"\bL1(?:/L\d+)*\s*\|[^|]*\|[^|]*\|[^|]*\|[^|]*\|[^|]*\|\s*([\d,]+\.\d{2})\s*\|", fin_text)
        if m_l1_tur and total_qty > 0:
            est_po_val = _parse_num(m_l1_tur.group(1)) * total_qty
            if est_po_val > 1e8:  # > Rs. 10 Crore
                out.append(
                    f"- **MII > Rs. 10 Cr Trigger**: Est. L1 value `Rs. {est_po_val:,.0f}` (`> Rs. 10 Cr`) — "
                    "CA/Cost Accountant local content certificate mandatory within 21 days of last supply / first bill (`Clause 16.1(c)`)"
                )

    if tech_md:
        from .checks_bidder_docs import _extract_bidder_docs_map
        _dmap = _extract_bidder_docs_map(root, fin_text, nit_text)
        elig_res = _evaluate_special_eligibility(root, nit_text, tech_md, fin_text, docs_map=_dmap)
        elig_findings = elig_res["findings"]
        if elig_findings:
            out.append(
                "- **Special Eligibility Criteria & OEM Authorization (`NIT Sec 4` / `Para 3.4 Part B`)**"
                + _format_multi_items(elig_findings, indent="  ")
            )
        else:
            out.append("- **Special Eligibility Criteria & OEM Authorization (`NIT Sec 4` / `Para 3.4 Part B`)**: **PASS — All bidders confirmed eligibility & direct OEM status**")


    lb_present = bool(re.search(r"F\.No\.6/18/2019-PPD|land border", flat_nit, re.I))
    ci_present = bool(re.search(r"Code of Integrity|Clause 20", flat_nit, re.I))
    lb_s = "Yes" if lb_present else "No"
    ci_s = "Yes" if ci_present else "No"
    out.append(f"- **NIT Statutory Declarations**: Land Border (`OM 23.07.2020`)=`{lb_s}`, IRS Clause 20 Code of Integrity=`{ci_s}`")

    return out


def _check_payment_terms(nit_text: str, tech_md: str, tc_text: str, root: Path | None = None) -> list[str]:
    """Verify whether tender payment terms are standard and whether all bidders complied."""
    out: list[str] = []
    tender_pt = ""
    if tech_md:
        m_pt = re.search(
            r"\|\s*Payment Terms\s*\n.*?\|\s*1\s*\|\s*([^\n]+(?:\n(?!\|\s*The payment terms selected).*)*)",
            tech_md,
            re.I,
        )
        if m_pt:
            tender_pt = re.sub(r"\s+", " ", m_pt.group(1)).strip()

    if not tender_pt or ("payment" not in tender_pt.lower() and "%" not in tender_pt):
        if nit_text:
            m_nit_pt = re.search(r"Payment\s*Terms\s*:\s*([^\n|]+)", _clean_nit_text(nit_text), re.I)
            if m_nit_pt:
                tender_pt = re.sub(r"\s+", " ", m_nit_pt.group(1)).strip()
    if not tender_pt and nit_text:
        m_nit_pt = re.search(r"#\s*\*?\*?Payment Terms\*?\*?.*?\n-\s*1\s+([^\n]+)", nit_text, re.I | re.S)
        if m_nit_pt:
            tender_pt = re.sub(r"\s+", " ", m_nit_pt.group(1)).strip()

    if not tender_pt:
        return ["- **Payment Terms**: Could not locate tender payment terms in `ireps_tech_tabulation.md` or NIT."]

    is_std, std_label = _is_standard_payment_terms(tender_pt)
    flag = "" if is_std else " **⚠️ NON-STANDARD TENDER PAYMENT TERMS — Manual Review Required**"
    out.append(f"- **Tender Payment Terms**: `{std_label}`{flag}")
    out.append(f"  - Text: `{tender_pt[:220]}`")

    # Compare every bidder's selected payment terms in ireps_tech_tabulation.md
    if tech_md and "the payment terms selected by the bidders" in tech_md.lower():
        after_hdr = re.split(r"The payment terms selected by the bidders are as follows:", tech_md, flags=re.I)[-1]
        # Stop before next major table/section (Payment Mode, Delivery Schedule, etc.)
        block = re.split(
            r"\n\s*\|\s*(?:Payment Mode|Delivery Schedule|Commercial-Compliance|Check List|Eligibility)\b",
            after_hdr,
            maxsplit=1,
            flags=re.I,
        )[0]
        bidder_pts: list[tuple[str, str]] = []
        cur_firm = ""
        cur_pt_parts: list[str] = []

        def flush_pt() -> None:
            nonlocal cur_firm, cur_pt_parts
            if cur_firm and cur_pt_parts:
                bidder_pts.append((cur_firm, re.sub(r"\s+", " ", " ".join(cur_pt_parts)).strip()))
            cur_firm = ""
            cur_pt_parts = []

        for line in block.splitlines():
            s = line.strip()
            if not s or "Firm's Name (Bid ID)" in s:
                continue
            m_row = re.match(r"^\|\s*([^|]+\[\d+\])\s*\|\s*(.+)$", s)
            if m_row:
                flush_pt()
                cur_firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
                cur_pt_parts = [m_row.group(2).strip()]
            elif cur_firm and not s.startswith("|"):
                cur_pt_parts.append(s)
        flush_pt()

        if bidder_pts:
            norm_tender = re.sub(r"\s+", " ", tender_pt.lower())
            non_complying: list[str] = []
            for firm, b_pt in bidder_pts:
                norm_b = re.sub(r"\s+", " ", b_pt.lower())
                if norm_b != norm_tender and difflib.SequenceMatcher(None, norm_tender, norm_b).ratio() < 0.92:
                    non_complying.append(f"`{firm}` -> `{b_pt[:120]}`")
            non_complying.extend(_attached_dev_msgs(root, tech_md, "payment"))
            if non_complying:
                out.append(
                    f"- **Bidder Payment Terms Compliance**: `{len(bidder_pts) - len(non_complying)}/{len(bidder_pts)}` complied; "
                    f"**⚠️ {len(non_complying)} DEVIATION(S)**"
                    + _format_multi_items(non_complying, indent="  ")
                )
            else:
                out.append(f"- **Bidder Payment Terms Compliance**: **PASS — `{len(bidder_pts)}/{len(bidder_pts)}` bidders selected exact tender payment terms**")

    return out


def _check_pvc_vs_earlier_tender(root: Path, nit_text: str, tech_md: str, eo_text: str) -> list[str]:
    """Compare current tender PVC status/formula against earlier tender/POs in eOffice and flag any change."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    cur_blob = plain_nit + "\n" + (tech_md or "")

    # 1. Determine current tender PVC status
    m_cur_pvc = re.search(
        r"(?:Price\s*Variation\s*Clause|PVC\s*(?:Clause|Formula|Applicable))\s*[:|\-]\s*([^\n]{5,180})",
        cur_blob,
        re.I,
    )
    if re.search(r"PVC\s*[:\-]?\s*NOT\s*APPLICABLE", cur_blob, re.I):
        cur_pvc_status = "Not Applicable"
        cur_pvc_detail = "PVC: NOT APPLICABLE"
    elif m_cur_pvc and "not applicable" not in m_cur_pvc.group(1).lower():
        cur_pvc_status = "Applicable"
        cur_pvc_detail = re.sub(r"\s+", " ", m_cur_pvc.group(1)).strip()[:140]
    elif re.search(r"\bPrice\s*Variation\s*Clause\b", cur_blob, re.I):
        cur_pvc_status = "Applicable"
        cur_pvc_detail = "Price Variation Clause present in NIT/Tabulation"
    else:
        cur_pvc_status = "Not Applicable"
        cur_pvc_detail = "Not in NIT (Firm Price)"

    out.append(f"- **Current Tender PVC**: `{cur_pvc_status}` (`{cur_pvc_detail}`)")

    # 2. Check earlier tender / previous PO PVC in eOffice correspondence/complete PDF
    complete_pdf = _find_eoffice_correspondence_pdf(root)
    if not complete_pdf:
        out.append("- **Earlier Tender / PO PVC**: **SKIPPED — eOffice unavailable; eOffice comparison not performed.**")
        return out

    prev_app_hits: list[str] = []
    prev_na_hits: list[str] = []
    target_pages: list[int] = []
    if eo_text:
        pvc_toc_re = re.compile(r"(history\s*sheet|\bpo\b|reference\s*po|\blpr\b|\bpvc\b)", re.I)
        for line in eo_text.splitlines():
            if not pvc_toc_re.search(line):
                continue
            m_pg = re.search(r"\b(\d{1,4})(?:-(\d{1,4}))?\b", line)
            if m_pg:
                ps = int(m_pg.group(1))
                pe = int(m_pg.group(2)) if m_pg.group(2) else ps
                for p in range(max(1, ps), min(pe, ps + 15) + 1):
                    if p not in target_pages:
                        target_pages.append(p)
    doc = pymupdf.open(complete_pdf)
    try:
        if not target_pages:
            target_pages = list(range(1, min(16, len(doc) + 1)))
        for pno in target_pages[:40]:
            if pno < 1 or pno > len(doc):
                continue
            txt = doc[pno - 1].get_text("text") or ""
            if "pvc" not in txt.lower() and "price variation" not in txt.lower():
                continue
            for m_pvc in re.finditer(r"PVC\s*:\s*(NOT\s*APPLICABLE|APPLICABLE)", txt, re.I):
                val = re.sub(r"\s+", " ", m_pvc.group(1)).strip().upper()
                if val == "NOT APPLICABLE":
                    prev_na_hits.append(f"p.{pno}")
                else:
                    prev_app_hits.append(f"p.{pno}")
            if not prev_app_hits and re.search(r"Price\s*Variation\s*Clause\b", txt, re.I):
                if any(k in txt.lower() for k in ("p.o.no", "purchase order", "history sheet", "note #")):
                    prev_app_hits.append(f"p.{pno}")
    finally:
        doc.close()

    zp_cache = root / "_extracted" / "zonal_pos_cache.json"
    if zp_cache.is_file():
        try:
            zp_data = json.loads(zp_cache.read_text(encoding="utf-8"))
            for zk, zv in zp_data.items():
                if not isinstance(zv, str):
                    continue
                for m_pvc in re.finditer(r"PVC\s*[:|=]\s*(NOT\s*APPLICABLE|APPLICABLE)", zv, re.I):
                    val = re.sub(r"\s+", " ", m_pvc.group(1)).strip().upper()
                    if val == "NOT APPLICABLE":
                        prev_na_hits.append(f"ZonalPO F/{zk}")
                    else:
                        prev_app_hits.append(f"ZonalPO F/{zk}")
                if not prev_app_hits and re.search(r"Price\s*Variation\s*Clause\b", zv, re.I):
                    if any(k in zv.lower() for k in ("p.o.no", "purchase order", "history sheet")):
                        prev_app_hits.append(f"ZonalPO F/{zk}")
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("Failed to read zonal_pos_cache in %s: %s", root, exc)

    zp_cache = root / "_extracted" / "zonal_pos_cache.json"
    if zp_cache.is_file():
        try:
            zp_data = json.loads(zp_cache.read_text(encoding="utf-8"))
            for zk, zv in zp_data.items():
                if not isinstance(zv, str):
                    continue
                for m_pvc in re.finditer(r"PVC\s*[:|=]\s*(NOT\s*APPLICABLE|APPLICABLE)", zv, re.I):
                    val = re.sub(r"\s+", " ", m_pvc.group(1)).strip().upper()
                    if val == "NOT APPLICABLE":
                        prev_na_hits.append(f"ZonalPO F/{zk}")
                    else:
                        prev_app_hits.append(f"ZonalPO F/{zk}")
                if not prev_app_hits and re.search(r"Price\s*Variation\s*Clause\b", zv, re.I):
                    if any(k in zv.lower() for k in ("p.o.no", "purchase order", "history sheet")):
                        prev_app_hits.append(f"ZonalPO F/{zk}")
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("Failed to read %s: %s", zp_cache, exc)

    if prev_app_hits and prev_na_hits:
        prev_status = "Mixed (some POs Applicable, some Not Applicable)"
        prev_ref = f"Applicable at {', '.join(prev_app_hits[:3])}; Not Applicable at {', '.join(prev_na_hits[:3])}"
    elif prev_app_hits:
        prev_status = "Applicable"
        prev_ref = f"Applicable at {', '.join(prev_app_hits[:4])}"
    elif prev_na_hits:
        prev_status = "Not Applicable"
        prev_ref = f"Not Applicable across {len(prev_na_hits)} History Sheet/PO ref(s) (e.g. {', '.join(prev_na_hits[:4])})"
    else:
        out.append("- **Earlier Tender / PO PVC**: No explicit `PVC` / `Price Variation Clause` status found in targeted eOffice pages.")
        return out

    if prev_status != cur_pvc_status:
        out.append(
            f"- **PVC vs. Earlier Tender/PO**: **⚠️ PVC CHANGE DETECTED — Human Review Required (verify reason for change in eOffice Notings)** "
            f"(Current=`{cur_pvc_status}` vs. Earlier=`{prev_status}` — {prev_ref})"
        )
    else:
        out.append(f"- **PVC vs. Earlier Tender/PO**: **PASS — Consistent (`{cur_pvc_status}`)** ({prev_ref})")

    return out


def _check_responsiveness_svc_pvc(nit_text: str, tech_md: str, root: Path) -> list[str]:
    """Verify Responsiveness, SVC, and PVC clauses (non-deviable) and flag any bidder deviations."""
    out: list[str] = []
    flat_nit = re.sub(r"\s+", " ", _clean_nit_text(nit_text).replace("**", "")) if nit_text else ""

    # 1. Responsiveness clauses & confirmation
    resp_ok = False
    if tech_md and "all bidders confirmed their acceptance to these responsiveness clauses" in tech_md.lower():
        resp_ok = True
    resp_dev_hits: list[str] = []
    if tech_md:
        for line in tech_md.splitlines():
            low = line.lower()
            if ("responsiveness" in low or "validity of offer" in low) and (
                "| no |" in low
                or "not complied" in low
                or (
                    "deviation" in low
                    and "no deviation" not in low
                    and "may lead to summary rejection" not in low
                    and "shall lead to summary rejection" not in low
                    and "ignoring any such deviation" not in low
                )
            ):
                resp_dev_hits.append(re.sub(r"\s+", " ", line).strip()[:120])

    if resp_dev_hits:
        out.append(f"- **Responsiveness Clauses (Non-Deviable)**: **⚠️ DEVIATION DETECTED** — {'; '.join(resp_dev_hits[:4])}")
    elif resp_ok:
        out.append("- **Responsiveness Clauses (Non-Deviable)**: **PASS** — All bidders confirmed acceptance (IRS Clause 20 Code of Integrity + Offer Validity)")
    else:
        out.append("- **Responsiveness Clauses (Non-Deviable)**: Incorporated in NIT; verify bidder confirmation in `ireps_tech_tabulation.md`")

    # 2. SVC & PVC presence and non-deviation
    svc_present = bool(re.search(r"Statutory Variation Clause|Statutory Variation in taxes", flat_nit + "\n" + tech_md, re.I))
    pvc_present = bool(re.search(r"\bPrice Variation Clause\b|\bPVC\b(?:\s*formula|\s*clause|\s*applicable)", flat_nit + "\n" + tech_md, re.I))

    svc_pvc_devs: list[str] = []
    for src_name, src_txt in [("ireps_tech_tabulation.md", tech_md)]:
        if not src_txt:
            continue
        for line in src_txt.splitlines():
            low = line.lower()
            if ("statutory variation" in low or "price variation" in low or re.search(r"\bpvc\b", low)) and (
                "| no |" in low or "not agreed" in low or "not accepted" in low or ("deviation" in low and "no deviation" not in low)
            ):
                svc_pvc_devs.append(f"{src_name}: `{re.sub(r'\\s+', ' ', line).strip()[:120]}`")

    offers_dir = root / "bidder_offers"
    if offers_dir.is_dir():
        for opath in sorted(offers_dir.glob("*_offer.md")):
            otxt = _read(opath)
            for line in otxt.splitlines():
                low = line.lower()
                if ("statutory variation" in low or "price variation" in low or re.search(r"\bpvc\b", low)) and (
                    "not agreed" in low or "not accepted" in low or ("deviation" in low and "no deviation" not in low and "nil" not in low)
                ):
                    svc_pvc_devs.append(f"{opath.name}: `{re.sub(r'\\s+', ' ', line).strip()[:120]}`")

    svc_pvc_devs.extend(_attached_dev_msgs(root, tech_md, "pvc"))
    svc_pvc_devs.extend(_attached_dev_msgs(root, tech_md, "validity"))
    svc_s = "Incorporated" if svc_present else "Not in NIT"
    pvc_s = "Incorporated" if pvc_present else "Not in NIT"
    if svc_pvc_devs:
        out.append(f"- **SVC / PVC (Non-Deviable)**: SVC=`{svc_s}`, PVC=`{pvc_s}` — **⚠️ DEVIATION DETECTED**: {'; '.join(svc_pvc_devs[:4])}")
    else:
        out.append(f"- **SVC / PVC (Non-Deviable)**: **PASS** — SVC=`{svc_s}`, PVC=`{pvc_s}`; 0 bidder deviations found")

    return out


def _check_supplier_class_and_local_content(
    nit_text: str,
    tech_md: str,
    root: Path | None = None,
    fin_text: str = "",
) -> list[str]:
    """Verify supplier class restrictions (MII Class-I, MSE Reserved) and local content % compliance."""
    if not nit_text and not tech_md:
        return []
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    # 1. Detect restrictions from NIT
    m_mii_res = re.search(r"Reserved\s*for\s*Class\s*I\s*Suppliers\s*\|\s*(Yes|No)", plain_nit, re.I)
    m_lct = re.search(r"Local\s*Content\s*Threshold[^|\n]*\|\s*(\d+)", plain_nit, re.I)
    m_mii_clause = re.search(
        r"restricted\s+to\s+(?:only\s+)?Class-I\s+Local\s+suppliers\s+with\s+minimum\s+local\s+content\s+of\s*(\d+)\s*%",
        plain_nit,
        re.I,
    )
    m_mse_res = re.search(r"MSE\s*Reserved\s*Item\s*\|\s*(Yes|No)", plain_nit, re.I)
    m_app_src = re.search(r"Procure\s*From\s*Approved\s*Sources\s*\|\s*(Yes|No)", plain_nit, re.I)
    m_app_ag = re.search(r"Approving\s*Agency\s*\|\s*([^|\n]+)", plain_nit, re.I)

    mii_restricted = bool((m_mii_res and m_mii_res.group(1).lower() == "yes") or m_mii_clause)
    lct_threshold = (
        int(m_lct.group(1))
        if (m_lct and int(m_lct.group(1)) > 0)
        else (int(m_mii_clause.group(1)) if m_mii_clause else (50 if mii_restricted else 0))
    )
    mse_restricted = bool(m_mse_res and m_mse_res.group(1).lower() == "yes")
    app_restricted = bool(m_app_src and m_app_src.group(1).lower() == "yes")
    app_agency = m_app_ag.group(1).strip() if m_app_ag else ""

    restr_parts = [
        f"MII Class-I Only=`{'Yes' if mii_restricted else 'No'}` (LCT-I=`{lct_threshold}%`)",
        f"MSE Reserved=`{'Yes' if mse_restricted else 'No'}`",
        f"Approved Sources=`{'Yes (' + app_agency + ')' if app_restricted else 'No'}`",
    ]
    out.append(f"- **Procurement Class Restrictions**: {', '.join(restr_parts)}")

    if not tech_md:
        return out

    # 2. Parse Local Content compliance & percentage tables from ireps_tech_tabulation.md
    lc_decl_complied: dict[str, str] = {}
    lc_pct_map: dict[str, int] = {}
    lines = tech_md.splitlines()
    mode = ""
    for line in lines:
        s = line.strip()
        low = s.lower()
        if re.match(r"^\|\s*\d+\s*\|", s):
            if "restricted to local suppliers" in low or "minimum local content" in low:
                mode = "DECL"
                continue
            elif "enter the percentage of local content" in low:
                mode = "PCT"
                continue
            else:
                mode = ""
        if mode and s.startswith("|"):
            m_row = re.match(r"^\|\s*([^|]+\[\d+\])\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", s)
            if m_row:
                firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
                comp = m_row.group(2).strip()
                rem = m_row.group(3).strip()
                if mode == "DECL":
                    lc_decl_complied[firm] = comp
                elif mode == "PCT":
                    m_num = re.search(r"\b(\d{1,3})\b", rem)
                    if m_num:
                        val = int(m_num.group(1))
                        if 0 <= val <= 100:
                            lc_pct_map[firm] = val

    # 3. Evaluate each bidder against MII Class-I / Local Content rules (cross-checking uploaded PDFs)
    docs_map = _extract_bidder_docs_map(root, fin_text, nit_text)
    attached_for_devs = _scan_attached_commercial_deviations(root) if (root and fin_text) else {}
    all_firms = sorted(set(lc_decl_complied) | set(lc_pct_map))
    if all_firms:
        deviations: list[str] = []
        missing_pct: list[str] = []
        pdf_mismatches: list[str] = []
        lc_summary: list[str] = []
        for firm in all_firms:
            comp = lc_decl_complied.get(firm, "?")
            pct = lc_pct_map.get(firm)
            m_bid = re.search(r"\[(\d+)\]", firm)
            bid_id = m_bid.group(1) if m_bid else ""
            pdf_pct_raw = str(docs_map.get(bid_id, {}).get("lc_pct", ""))
            m_pdf_pct = re.match(r"(\d+)", pdf_pct_raw)
            pdf_pct = int(m_pdf_pct.group(1)) if m_pdf_pct else None

            if mii_restricted and comp.lower() not in ("yes", "y", "?"):
                deviations.append(f"`{firm}` (Class-I declaration Complied=`{comp}`)")
            if pct is None:
                missing_pct.append(f"`{firm}`")
            else:
                if pct >= lct_threshold:
                    cls_label = "Class-I"
                elif pct >= 20:
                    cls_label = "Class-II"
                else:
                    cls_label = "Non-Local"
                short_nm = firm.split("[")[0].strip()[:22]
                if pdf_pct is not None and pdf_pct != pct:
                    lc_summary.append(f"{short_nm}={pct}% (IREPS) / {pdf_pct}% (PDF OCR ⚠️)")
                    pdf_mismatches.append(f"`{firm}` (IREPS=`{pct}%` vs. PDF OCR=`{pdf_pct}%` — verify scan)")
                else:
                    lc_summary.append(f"{short_nm}={pct}% ({cls_label})")
                if mii_restricted and pct < lct_threshold:
                    deviations.append(f"`{firm}` declared `{pct}%` (`{cls_label}` < `{lct_threshold}%` Class-I threshold)")

        if deviations:
            out.append(
                f"- **Local Content & MII Class Compliance**: **⚠️ {len(deviations)} DEVIATION(S) — Ineligible / Review Required**"
                + _format_multi_items(deviations, indent="  ")
            )
        elif missing_pct:
            out.append(
                f"- **Local Content & MII Class Compliance**: **⚠️ {len(missing_pct)} bidder(s) missing numeric Local Content %**"
                + _format_multi_items(missing_pct, indent="  ")
            )
        elif pdf_mismatches:
            out.append(
                f"- **Local Content & MII Class Compliance**: **⚠️ REVIEW — All `{len(all_firms)}` bidders declared Class-I (`>= {lct_threshold}%`) in IREPS, "
                f"but `{len(pdf_mismatches)}` uploaded PDF/OCR mismatch(es) require verification**"
                + _format_multi_items(pdf_mismatches, indent="  ")
            )
        else:
            out.append(
                f"- **Local Content & MII Class Compliance**: **PASS — All `{len(all_firms)}` bidders declared Class-I (`>= {lct_threshold}%`) and complied with MII clauses**"
            )
        if lc_summary:
            out.append(f"  - Declared Local Content %: {', '.join(lc_summary)}")

    # 4. If MSE Reserved = Yes, check for non-MSE bidders in ireps_tech_tabulation.md
    if mse_restricted:
        non_mse = [
            re.sub(r"\s+", " ", l).strip()[:90]
            for l in lines
            if re.search(r"\[\d+\]", l) and any(k in l.lower() for k in ("others (non-mse)", "medium or large industry"))
        ]
        if non_mse:
            out.append(f"- **MSE-Reserved Tender Check**: **⚠️ {len(non_mse)} Non-MSE bidder(s) participated in MSE-Reserved tender**" + _format_multi_items(non_mse, indent="  ", limit=5))
        else:
            out.append("- **MSE-Reserved Tender Check**: **PASS** — No Non-MSE bidders detected")

    # 5. Land Border Declaration (OM F.No.6/18/2019-PPD dt. 23.07.2020) per-bidder check
    lb_results: dict[str, tuple[str, str]] = {}
    lb_mode = False
    for line in lines:
        s = line.strip()
        low = s.lower()
        if re.match(r"^\|\s*\d+\s*\|", s):
            lb_mode = "land border" in low or "f.no.6/18/2019-ppd" in low
            continue
        if lb_mode and s.startswith("|"):
            m_row = re.match(r"^\|\s*([^|]+\[\d+\])\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", s)
            if m_row:
                firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
                lb_results[firm] = (m_row.group(2).strip(), m_row.group(3).strip())
    if lb_results:
        lb_bad = [
            f"`{f}` (Complied=`{c}`, Remarks=`{r}`)"
            for f, (c, r) in sorted(lb_results.items())
            if c.lower() not in ("yes", "y") or ("shares a land border" in r.lower() and "not from" not in r.lower())
        ]
        if lb_bad:
            out.append(f"- **Land Border Declaration (`OM 23.07.2020`)**: **⚠️ {len(lb_bad)} NON-COMPLIANCE / REVIEW**" + _format_multi_items(lb_bad, indent="  "))
        else:
            out.append(f"- **Land Border Declaration (`OM 23.07.2020`)**: **PASS — All `{len(lb_results)}` bidders confirmed `Complied=Yes`**")

    return out


_PAN_STRICT_RE = re.compile(r"\b([A-Z]{3}[CPHFATBLJG][A-Z]\d{4}[A-Z])\b")
_GSTIN_STRICT_RE = re.compile(r"\b(\d{2}[A-Z]{3}[CPHFATBLJG][A-Z]\d{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b")
_BIDDER_DOC_ALLOW_RE = re.compile(r"(?:gst|pan|udyam|nsic|msme|reg(?:n|istration)?)", re.I)
_BIDDER_DOC_SKIP_RE = re.compile(r"(?:^|[^a-z])(?:ca|auditor|rdso|pvc|approval|letter|po|order|localcontent|landborder)(?:[^a-z]|$)", re.I)


def _normalize_address_key(addr: str) -> str:
    """Normalize a postal address for cross-bidder equality checks."""
    s = re.sub(r"[^a-z0-9\s]", " ", addr.lower())
    s = re.sub(r"\bindia\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _normalize_phone_key(raw: str) -> str:
    """Normalize Indian phone/mobile numbers to their last 10 digits (if valid)."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 10:
        return ""
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) > 10 and digits.startswith("0"):
        digits = digits.lstrip("0")
    if len(digits) != 10:
        return ""
    if len(set(digits)) <= 2:
        return ""
    return digits


def _check_allied_sister_concerns(
    root: Path,
    tech_md: str,
    parsed_ireps: ParsedIreps | None = None,
) -> dict[str, Any]:
    """Cross-check bidders for Allied/Sister Concern indicators (Part B Para 22.0–24.0).

    Checks shared PAN / GSTIN root (10-char PAN slice), Bid IP address, Email,
    Phone/Mobile number, and normalized PO Address across distinct bidders.
    """
    bid_to_label: dict[str, str] = {}
    bkey_to_firm: dict[str, str] = {}
    name_to_key: dict[str, str] = {}
    vid_to_bkey: dict[str, str] = {}
    all_keys: set[str] = set()

    pan_map: dict[str, set[str]] = defaultdict(set)
    ip_map: dict[str, set[str]] = defaultdict(set)
    email_map: dict[str, set[str]] = defaultdict(set)
    phone_map: dict[str, set[str]] = defaultdict(set)
    addr_map: dict[str, set[str]] = defaultdict(set)

    def _norm_firm(name: str) -> str:
        base = re.sub(r"\s*\[\d+\]\s*$|\s*\(\d+\)\s*$", "", name).strip()
        return re.sub(r"[^a-z0-9]+", "", base.lower())

    # 1. PO to be placed table -> BidId, Firm Name, PO Address
    if tech_md and "| PO to be placed" in tech_md:
        po_blk = re.split(
            r"\n\s*\|\s*(?:GST Jurisdictional|Industry and Ownership|Digital Certificates Used)\b",
            tech_md.split("| PO to be placed", 1)[1],
            maxsplit=1,
            flags=re.I,
        )[0]
        for line in po_blk.splitlines():
            m = re.match(
                r"^\s*\|\s*\d+\s*\|\s*([^|\n]+?)\s*\[(\d+)\]\s*\|\s*[^|\n]*\|\s*([^|\n]+)",
                line,
            )
            if not m:
                continue
            firm = re.sub(r"\s+", " ", m.group(1)).strip()
            bid_id = m.group(2).strip()
            addr = re.sub(r"\s+", " ", m.group(3)).strip()
            label = f"{firm} [{bid_id}]"
            bid_to_label[bid_id] = label
            bkey_to_firm[bid_id] = firm
            name_to_key[_norm_firm(firm)] = bid_id
            all_keys.add(bid_id)
            addr_key = _normalize_address_key(addr)
            if len(addr_key) >= 20:
                addr_map[addr_key].add(bid_id)

    # 2. Digital Certificates Used table -> Bid IP, Email, Phone/Cell
    ip_bidders: set[str] = set()
    parsed_dscs = [
        d for d in (parsed_ireps.digital_certificates if parsed_ireps is not None else []) if d.vendor_code and d.bid_ip
    ]
    if parsed_dscs:
        for dsc in parsed_dscs:
            firm = re.sub(r"\s+", " ", dsc.bidder_name).strip()
            vendor_id = dsc.vendor_code.strip()
            bid_ip = dsc.bid_ip.strip()
            nk = _norm_firm(firm)
            bkey = name_to_key.get(nk, f"v:{vendor_id}")
            vid_to_bkey[vendor_id] = bkey
            if bkey not in bid_to_label:
                bid_to_label[bkey] = f"{firm} ({vendor_id})"
            if bkey not in bkey_to_firm:
                bkey_to_firm[bkey] = firm
            all_keys.add(bkey)
            ip_bidders.add(bkey)

            if bid_ip not in ("127.0.0.1", "0.0.0.0"):
                ip_map[bid_ip].add(bkey)

            blob = f"{dsc.user_details}\n{dsc.certificate_details}"
            for em in re.findall(r"(?:Email|EMAILADDRESS)\s*[:=]\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", blob, re.I):
                email_map[em.strip().lower()].add(bkey)

            for ph in re.findall(r"(?:Cell\s*No|Phone\s*No)\s*:\s*([+\d\-\s]{8,18})", blob, re.I):
                pk = _normalize_phone_key(ph)
                if pk:
                    phone_map[pk].add(bkey)
    elif tech_md and "| Digital Certificates Used" in tech_md:
        dsc_blk = tech_md.split("| Digital Certificates Used", 1)[1]
        dsc_blk = re.split(r"\|\s*---End Of Report---", dsc_blk, maxsplit=1, flags=re.I)[0]
        # Each bidder entry starts with "| FIRM NAME (vendor_id)\nIP\nDD/MM/YYYY HH:MM:SS | Name:" 
        entries = re.split(r"(?=\n\s*\|\s*[A-Z0-9][^|\n]*\(\d+\)\s*\n)", dsc_blk)
        for entry in entries:
            m_hdr = re.match(
                r"\s*\|\s*([^|\n]+?)\s*\((\d+)\)\s*\n\s*(\d{1,3}(?:\.\d{1,3}){3})\b",
                entry,
            )
            if not m_hdr:
                continue
            firm = re.sub(r"\s+", " ", m_hdr.group(1)).strip()
            vendor_id = m_hdr.group(2).strip()
            bid_ip = m_hdr.group(3).strip()
            nk = _norm_firm(firm)
            bkey = name_to_key.get(nk, f"v:{vendor_id}")
            vid_to_bkey[vendor_id] = bkey
            if bkey not in bid_to_label:
                bid_to_label[bkey] = f"{firm} ({vendor_id})"
            if bkey not in bkey_to_firm:
                bkey_to_firm[bkey] = firm
            all_keys.add(bkey)
            ip_bidders.add(bkey)

            if bid_ip not in ("127.0.0.1", "0.0.0.0"):
                ip_map[bid_ip].add(bkey)

            for em in re.findall(r"(?:Email|EMAILADDRESS)\s*[:=]\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", entry, re.I):
                email_map[em.strip().lower()].add(bkey)

            for ph in re.findall(r"(?:Cell\s*No|Phone\s*No)\s*:\s*([+\d\-\s]{8,18})", entry, re.I):
                pk = _normalize_phone_key(ph)
                if pk:
                    phone_map[pk].add(bkey)

    # 3. _extracted_bidder/*.md -> PAN & GSTIN (10-char PAN root)
    pan_bidders: set[str] = set()
    ext_dir = root / "_extracted_bidder"
    if ext_dir.is_dir():
        for md_file in sorted(ext_dir.glob("*.md")):
            m_fn = re.match(r"^(\d+)_(.+)\.md$", md_file.name)
            if not m_fn:
                continue
            bid_id = m_fn.group(1)
            doc_slug = m_fn.group(2)
            if _BIDDER_DOC_SKIP_RE.search(doc_slug) and not _BIDDER_DOC_ALLOW_RE.search(doc_slug):
                continue
            if not _BIDDER_DOC_ALLOW_RE.search(doc_slug):
                continue
            try:
                txt = md_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            found_pans: set[str] = set()
            for g in _GSTIN_STRICT_RE.findall(txt):
                found_pans.add(g[2:12])
            for p in _PAN_STRICT_RE.findall(txt):
                found_pans.add(p)
            if found_pans:
                all_keys.add(bid_id)
                if bid_id not in bid_to_label:
                    bid_to_label[bid_id] = f"BidId [{bid_id}]"
                pan_bidders.add(bid_id)
                for p in found_pans:
                    pan_map[p].add(bid_id)

    # 4. UVAM Vendor Directory -> Declared Allied / Sister Concerns
    def _uvam_firm_matches(part_firm: str, cand_firm: str) -> bool:
        bt = _core_firm_tokens(part_firm.split("-")[0])
        tt = _core_firm_tokens(cand_firm.split("-")[0])
        if not bt or not tt:
            return False
        ratio = difflib.SequenceMatcher(None, " ".join(bt), " ".join(tt)).ratio()
        overlap = len(set(bt) & set(tt)) / max(len(set(bt)), len(set(tt)))
        return ratio >= 0.78 or overlap >= 0.8

    tech_html = root / "ireps_tech_tabulation.html"
    if tech_html.is_file():
        try:
            html_txt = tech_html.read_text(encoding="utf-8", errors="ignore")
            for vid, vname in re.findall(
                r"viewVendordetails\s*\(\s*['\"](\d+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)",
                html_txt,
            ):
                if vid in vid_to_bkey:
                    continue
                vnk = _norm_firm(vname)
                if vnk in name_to_key:
                    vid_to_bkey[vid] = name_to_key[vnk]
                else:
                    for bk, pfirm in bkey_to_firm.items():
                        if _uvam_firm_matches(pfirm, vname):
                            vid_to_bkey[vid] = bk
                            break
        except OSError:
            pass

    def _clean_sister_entry(raw: str) -> str:
        s = raw.strip()
        s = re.sub(r"^M/s\.?\s+", "", s, flags=re.I)
        s = re.sub(
            r"[,;\s]+\b(?:regd\.?\s+)?office(?:\s*(?:&|and)?\s*(?:works?))?\s+(?:at|in)\b.*$",
            "",
            s,
            flags=re.I,
        )
        return s.strip(" .,;:-\t\r\n")

    uvam_pairs: dict[tuple[str, str], str] = {}
    _, uvam_txt = _best_uvam_md(root)
    if uvam_txt and bkey_to_firm:
        norm_uvam = uvam_txt.replace("\xa0", " ")
        vendor_hdrs = list(
            re.finditer(r"(?:^|\n)\s*M/s\s+([^\n]+?)\s*(?:\n\s*)?\(ID-\s*(\d+)\)", norm_uvam, re.I)
        )
        for idx, m_vh in enumerate(vendor_hdrs):
            v_name = re.sub(r"\s+", " ", m_vh.group(1)).strip()
            v_id = m_vh.group(2).strip()
            blk_end = vendor_hdrs[idx + 1].start() if idx + 1 < len(vendor_hdrs) else len(norm_uvam)
            v_blk = norm_uvam[m_vh.end():blk_end]

            src_bkey = vid_to_bkey.get(v_id) or name_to_key.get(_norm_firm(v_name))
            if not src_bkey:
                for bk, pfirm in bkey_to_firm.items():
                    if _uvam_firm_matches(pfirm, v_name):
                        src_bkey = bk
                        break
            if not src_bkey:
                continue

            m_rem = re.search(
                r"(?:General\s+)?Remarks\s*:\s*(.+?)(?=\n\s*(?:Last\s+Quality\s+Audit|View\s+BoM|Current\s+status|Capacity)\b|$)",
                v_blk,
                re.I | re.S,
            )
            if not m_rem:
                continue
            rem_flat = re.sub(r"\s+", " ", m_rem.group(1)).strip()
            if "sister" not in rem_flat.lower():
                continue

            declared_sisters: list[str] = []
            m_allied = re.search(
                r"(?:^|\s)ii\s*[\)\.]?\s*Allied\s*/?\s*Sister\s+concerns?\b"
                r"(?:\s*\(?\s*Updated\s+on\s+[\d./-]+\s*\)?)?\s*[:\-]?\s*(.+?)"
                r"(?=\s+(?:iii|iv|v)\s*[\)\.]|\s+(?:iii|iv|v)\s+(?:Firm|Production|Capacity|Prototype|Valid)\b|$)",
                rem_flat,
                re.I,
            )
            if m_allied:
                raw_clause = m_allied.group(1).strip()
                if not re.fullmatch(r"(?:nil|none|n/?a|not\s+applicable)\.?", raw_clause, re.I):
                    parts = re.split(r"(?:^|\s+)\d+\s*[\)\.]\s+(?=[A-Z]|M/s\b)", raw_clause)
                    for part in parts:
                        for sub in part.split(";"):
                            cleaned = _clean_sister_entry(sub)
                            if cleaned and not re.fullmatch(r"(?:nil|none|n/?a)\.?", cleaned, re.I):
                                declared_sisters.append(cleaned)
            else:
                for m_prose in re.finditer(
                    r"\bsister\s+concern(?:\s+firm|\s+unit|\s+company)?\s+(?:of|to)\s+([^.;\n]+)",
                    rem_flat,
                    re.I,
                ):
                    cleaned = _clean_sister_entry(m_prose.group(1))
                    if cleaned and not re.fullmatch(r"(?:nil|none|n/?a)\.?", cleaned, re.I):
                        declared_sisters.append(cleaned)

            for sis_name in declared_sisters:
                for dst_bkey, dst_firm in bkey_to_firm.items():
                    if dst_bkey == src_bkey:
                        continue
                    if _uvam_firm_matches(dst_firm, sis_name):
                        pair = (src_bkey, dst_bkey) if src_bkey < dst_bkey else (dst_bkey, src_bkey)
                        if pair not in uvam_pairs:
                            uvam_pairs[pair] = f"UVAM ID-{v_id} lists {sis_name}"

    flags: list[dict[str, Any]] = []
    for kind, bucket in (
        ("Shared PAN/GSTIN Root", pan_map),
        ("Shared Bid IP", ip_map),
        ("Shared Email", email_map),
        ("Shared Phone", phone_map),
        ("Shared PO Address", addr_map),
    ):
        for val, bkeys in sorted(bucket.items()):
            if len(bkeys) > 1:
                flags.append(
                    {
                        "kind": kind,
                        "value": val,
                        "bidders": sorted(bid_to_label.get(k, k) for k in bkeys),
                    }
                )
    for (b1, b2), evidence in sorted(uvam_pairs.items()):
        flags.append(
            {
                "kind": "UVAM Declared Sister Concern",
                "value": evidence,
                "bidders": sorted(bid_to_label.get(k, k) for k in (b1, b2)),
            }
        )

    return {
        "bidders_checked": len(all_keys),
        "pan_bidders": len(pan_bidders),
        "ip_bidders": len(ip_bidders),
        "flags": flags,
    }


def _is_standard_clause(section: str, text: str, baseline: dict) -> bool:
    """Return True if clause text matches any standard NIT clause signature in baseline."""
    cleaned = re.sub(
        r"\b(?:Normal|Mandatory|Optional)\s+(?:Applicable\s+to\s+all\s+bidders|Not\s+Allowed|Allowed)\b.*$",
        "",
        text,
        flags=re.I | re.S,
    )
    cleaned = re.sub(r"\b(?:Yes|No)\s+(?:Not\s+Allowed|Allowed)\b.*$", "", cleaned, flags=re.I | re.S)
    norm = re.sub(r"\s+", " ", cleaned.lower()).strip()

    # Guard: custom/phased delivery schedules are tender-specific and must stay flagged
    if "delivery schedule" in norm and re.search(
        r"(?:\d+\s*%.*?(?:month|day|week)|commence\s+on|phased\s+delivery|within\s+(?:\d+|one|two|three|four|six|nine|twelve)\s+(?:month|day|week)s?)",
        norm,
    ):
        return False

    norm_alnum = re.sub(r"[^a-z0-9]+", "", norm)
    std_map: dict[str, list[str]] = baseline.get("standard_clauses", {})
    # Check matching section first, then all standard sections as fallback
    candidate_lists: list[tuple[bool, list[str]]] = []
    for k, v in std_map.items():
        is_same_sec = k.lower() in section.lower() or section.lower() in k.lower()
        if is_same_sec:
            candidate_lists.insert(0, (True, v))
        else:
            candidate_lists.append((False, v))

    for is_same_sec, sigs in candidate_lists:
        for sig in sigs:
            sig_l = sig.lower()
            # Prevent short cross-section keywords (e.g. 'free delivery') from swallowing long special clauses
            if not is_same_sec and len(sig_l) < 25 and len(norm) > 180:
                continue
            if sig_l in norm:
                return True
            sig_alnum = re.sub(r"[^a-z0-9]+", "", sig_l)
            if len(sig_alnum) >= 18 and sig_alnum in norm_alnum:
                return True
            if len(norm) >= 30 and difflib.SequenceMatcher(None, sig_l, norm[: max(len(sig_l) + 40, 120)]).ratio() >= 0.72:
                return True
    return False


def _is_standard_payment_terms(pt_text: str) -> tuple[bool, str]:
    """Check whether tender payment terms match standard Railway / SR Para 15.0 Part-A patterns."""
    norm = re.sub(r"\s+", " ", pt_text.lower())
    if re.search(r"95%\s*payment\s*against\s*inspection\s*certificate.*?(?:balance\s*5%|5%\s*after\s*receipt)", norm) and "para 15.0 part-a" in norm:
        return True, "Standard 95%/5% (Para 15.0 Part-A of SR Tender Condition)"
    if re.search(r"95%\s*payment\s*against\s*inspection\s*certificate.*?(?:balance\s*5%|5%\s*after\s*receipt)", norm):
        return True, "Standard 95%/5% against IC + Proof of Delivery / Consignee Acceptance"
    if re.search(r"100%\s*payment\s*(?:against|after)\s*receipt", norm):
        return True, "Standard 100% against Receipt & Acceptance"
    if re.search(r"98%\s*payment.*?(?:balance\s*2%|2%)", norm):
        return True, "Standard 98%/2%"
    return False, "Deviating / Non-Standard Payment Terms"

