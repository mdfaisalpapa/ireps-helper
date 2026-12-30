"""TCM cross-verification checks."""


from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pymupdf
import pytesseract
from PIL import Image


from tender_audit.checks_common import (
    _bidder_cache_dirs,
    _clean_nit_text,
    _extract_nit_pl,
    _find_eoffice_correspondence_pdf,
    _find_file,
    _fmt_rate,
    _format_multi_items,
    _parse_num,
    _read,
)

from tender_audit.checks_bidder_docs import (
    _resolve_uvam_details_by_bid_id,
    _resolve_uvam_status_by_bid_id,
    _scan_attached_commercial_deviations,
)


from tender_audit.checks_eoffice import (
    _check_bid_rigging,
    _extract_ma_ids_for_po,
)

_logger = logging.getLogger(__name__)


def _find_sec7_idx(tc_text: str) -> int:
    """Locate Section 7 start in ascending section order using anchored headings."""
    for pat in (
        r"(?:^|\n)\s*7\.0\b",
        r"(?:^|\n)\s*7\.1\b",
        r"(?:^|\n)\s*7\.2\b",
        r"(?:^|\n)\s*(?:\d+\.\d+\s+)?RECOMMENDATIONS?\b",
    ):
        m = re.search(pat, tc_text)
        if m:
            return m.start() + (1 if m.group(0).startswith("\n") else 0)
    return -1


def _has_valid_date_token(text: str) -> bool:
    """Return True if text contains a realistic DD.MM.YY(YY) or DDMMYY(YY) date token."""
    for m in re.finditer(r"\b(\d{2})[./-](\d{2})[./-](\d{2}|\d{4})\b", text):
        dd, mm = int(m.group(1)), int(m.group(2))
        if 1 <= dd <= 31 and 1 <= mm <= 12:
            return True
    for m in re.finditer(r"\b(\d{2})(\d{2})(20\d{2}|\d{2})\b", text):
        dd, mm = int(m.group(1)), int(m.group(2))
        if 1 <= dd <= 31 and 1 <= mm <= 12:
            return True
    return False


def _ma_amends_pvc(ma_txt: str) -> bool:
    """Return True only when MA text appears to modify/delete/waive PVC (skip boilerplate)."""
    for m_pvc_ma in re.finditer(r"\bPVC\b[^\n.]{0,80}", ma_txt, re.I):
        seg = m_pvc_ma.group(0)
        if re.search(r"(?:as\s+per\s+(?:original\s+)?po|remains?\s+unchanged|no\s+change|same\s+as\s+po)", seg, re.I):
            continue
        if re.search(
            r"\b(?:not\s+applicable|deleted|withdrawn|waived|removed|amended\s+to|revised\s+to|changed\s+to|modified\s+to|new\s+pvc)\b",
            seg,
            re.I,
        ):
            return True
    return False


def _documented_half_restriction(tc_text: str, awarded_qty: float) -> float:
    """Eligible qty if the TCM records that `awarded_qty` is a 50% restriction of it, else 0."""
    for m in re.finditer(
        r"eligible\s+for\s+([\d,]+)\s*numbers.{0,160}?only\s+for\s+50\s*%.{0,80}?i\.?\s*e\.?\s*([\d,]+)\s*numbers",
        tc_text.replace("*", ""),
        re.I | re.S,
    ):
        eligible, restricted = _parse_num(m.group(1)), _parse_num(m.group(2))
        if abs(restricted - awarded_qty) <= 2.0 and abs(eligible * 0.5 - restricted) <= 2.0:
            return eligible
    return 0.0


def _split_chain_status(tc_text: str, bid_turs: list[tuple[str, float]], rec_by_bid: dict[str, float]) -> str:
    """Part B Para 5.2.2: each adjacent pair of awarded firms splits by the band for their own rate difference."""
    chain = [(b, r) for b, r in bid_turs if rec_by_bid.get(b, 0.0) > 0]
    if len(chain) < 2:
        return "**PASS**"
    qtys = [rec_by_bid.get(b, 0.0) for b, _ in chain]
    total = sum(rec_by_bid.values())
    # If leading bidder(s) received a documented 20% Developmental Order, evaluate Para 5.2.2 on the remaining bulk pair
    if (
        len(chain) >= 3
        and total > 0
        and qtys[0] <= 0.205 * total
        and re.search(r"developmental\s+(?:order|quantity)\s+(?:for|of)\s+20\s*%", tc_text, re.I)
    ):
        chain = chain[1:]
        qtys = qtys[1:]
        total = sum(qtys)
    cut, eligible = next(((k, e) for k, q in enumerate(qtys) if (e := _documented_half_restriction(tc_text, q))), (-1, 0.0))
    if eligible and total > qtys[cut] and eligible <= total:
        # Compare the quantities as they stood before the cut was redistributed to the other firms
        scale = (total - eligible) / (total - qtys[cut])
        qtys = [eligible if k == cut else q * scale for k, q in enumerate(qtys)]
    for i in range(len(chain) - 1):
        rule = _compute_sr_splitting_rule(chain[i][1], chain[i + 1][1])
        pair_qty = qtys[i] + qtys[i + 1]
        share = round(qtys[i] / pair_qty * 100.0, 1) if pair_qty > 0 else 0.0
        if share < rule["min_l1_pct"] - 0.1:
            label = "VIOLATION" if rule["allow_split"] else "REVIEW"
            return (
                f"**⚠️ {label}** (BidId `{chain[i][0]}` has `{share}%` of its pair with `{chain[i + 1][0]}`; "
                f"Para `5.2.2` minimum is `{rule['min_l1_pct']}%` at `{rule['diff_pct']:.2f}%` rate difference)"
            )
    if eligible:
        return (
            f"**⚠️ REVIEW** (pair ratios meet Para `5.2.2` before a documented 50% restriction on BidId `{chain[cut][0]}`, "
            f"eligible `{eligible:,.0f}` nos. Verify the justification)"
        )
    return "**PASS**"


def _compute_sr_splitting_rule(l1_rate: float, l2_rate: float) -> dict[str, Any]:
    """Compute statutory Southern Railway Pre-Decided Splitting band per Part B Para 5.2.2."""
    raw_diff_pct = (l2_rate - l1_rate) / l1_rate * 100.0 if l1_rate > 0 else 0.0
    diff_pct = round(raw_diff_pct, 2)
    if raw_diff_pct <= 3.0:
        return {"diff_pct": diff_pct, "min_l1_pct": 60.0, "max_l2_pct": 40.0, "allow_split": True, "ratio": "60:40 (Para 5.2.2)"}
    if raw_diff_pct <= 5.0:
        return {"diff_pct": diff_pct, "min_l1_pct": 65.0, "max_l2_pct": 35.0, "allow_split": True, "ratio": "65:35 (Para 5.2.2)"}
    if raw_diff_pct <= 15.0:
        return {"diff_pct": diff_pct, "min_l1_pct": 65.0, "max_l2_pct": 35.0, "allow_split": True, "ratio": ">=65% on L1 (Para 5.2.2)"}
    return {"diff_pct": diff_pct, "min_l1_pct": 100.0, "max_l2_pct": 0.0, "allow_split": False, "ratio": "No splitting normally (>15%, Para 5.2.2)"}


def _check_eoffice_performance_vs_eligibility(root: Path, nit_text: str, eo_text: str, tc_text: str) -> list[str]:
    """Verify eOffice performance/PO folios (referenced in TCM/eOffice) match NIT Eligibility item/spec."""
    complete_pdf = _find_eoffice_correspondence_pdf(root)
    if not eo_text or not complete_pdf:
        return []

    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pl = _extract_nit_pl(plain_nit)
    m_spec = re.search(r"([A-Z]{2,6}/[A-Z0-9/.-]+/\d{3,5})", plain_nit)
    nit_spec = m_spec.group(1).lower() if m_spec else ""

    # Extract meaningful item keywords from Tender Title + Item Description plus drawing/spec tokens
    m_title = re.search(r"Tender\s*Title\s*\|\s*([^\n|]+)", plain_nit, re.I)
    title_str = m_title.group(1).strip() if m_title else ""
    m_desc = re.search(r"Item\s*Description\s*\|\s*([^\n|]+)", plain_nit, re.I)
    desc_str = m_desc.group(1).strip() if m_desc else ""
    item_blob = f"{title_str} {desc_str}".strip()
    stop = {
        "for", "and", "the", "with", "cum", "type", "item", "supply", "goods", "lhb", "coaches", "as", "per",
        "rate", "contract", "manufacture", "use", "plate", "rdso",
    }
    item_kws = list(dict.fromkeys(
        w.lower() for w in re.findall(r"[A-Za-z0-9.]{3,}", item_blob) if w.lower() not in stop
    ))[:8]
    draw_spec_tokens = list(dict.fromkeys(
        t.lower() for t in re.findall(r"\b(?:T-\d{3,5}|T-\d{2}-\d{4}|[A-Z]{2,6}/[A-Z0-9/.-]+/\d{3,5})\b", plain_nit)
    ))

    perf_toc: list[tuple[str, int, int]] = []
    for line in eo_text.splitlines():
        if not re.search(r"(performance|credential)", line, re.I):
            continue
        m_pg = re.search(r"\b(\d{1,4})-(\d{1,4})\b", line)
        if not m_pg:
            continue
        p_s, p_e = int(m_pg.group(1)), int(m_pg.group(2))
        cols = [c.strip() for c in re.split(r"\t+|\s{2,}", line.strip()) if c.strip()]
        ttl = next((c for c in cols if re.search(r"(performance|credential)", c, re.I)), line.strip()[:70])
        perf_toc.append((ttl, p_s, p_e))

    if not perf_toc:
        return []

    cache_dir = root / "_extracted_bidder"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out: list[str] = []
    doc = pymupdf.open(complete_pdf)
    try:
        total_pages = len(doc)
        if total_pages == 0:
            return []
        has_cover_offset = 1 if (total_pages > 1 and "File No." in (doc[0].get_text("text") or "")) else 0
        for ttl, p_s, p_e in perf_toc[:5]:
            # Aggregate up to 3 non-empty content pages in [start_p, min(total_pages, p_e + has_cover_offset)]
            start_p = min(total_pages, max(1, p_s + has_cover_offset))
            matched_pages: list[str] = []
            used_p = start_p
            for pno in range(start_p, min(total_pages, max(start_p, p_e + has_cover_offset)) + 1):
                raw_t = (doc[pno - 1].get_text("text") or "").strip()
                # Strip standard eOffice footer before checking length
                body_t = re.sub(r"File No\..*Generated from eOffice[^\n]*\n?\d*\s*$", "", raw_t, flags=re.S | re.I).strip()
                if len(body_t) >= 80:
                    if not matched_pages:
                        used_p = pno
                    matched_pages.append(body_t)
                    if len(matched_pages) >= 3:
                        break
            matched_txt = "\n".join(matched_pages)
            if not matched_txt:
                # OCR the first content page (clamped to [1, total_pages]) and cache it
                ocr_p = min(total_pages, max(1, p_s + has_cover_offset))
                cfile = cache_dir / f"eo_perf_p{ocr_p}.txt"
                if cfile.is_file() and cfile.stat().st_size > 20:
                    matched_txt = cfile.read_text(encoding="utf-8", errors="replace")
                else:
                    pix = doc[ocr_p - 1].get_pixmap(dpi=180)
                    img = Image.frombytes("RGBA" if pix.alpha else "RGB", [pix.width, pix.height], pix.samples)
                    matched_txt = (pytesseract.image_to_string(img) or "").strip()
                    cfile.write_text(matched_txt, encoding="utf-8")
                used_p = ocr_p

            low_m = f"{ttl}\n{matched_txt}".lower()
            kw_hits = [k for k in item_kws if k in low_m]
            draw_hits = [t for t in draw_spec_tokens if t in low_m]
            pl_hit = bool(nit_pl and nit_pl in matched_txt)
            spec_hit = bool((nit_spec and nit_spec in low_m) or draw_hits)

            if pl_hit or spec_hit or len(kw_hits) >= max(2, len(item_kws) // 2):
                folio_lbl = f"[{ttl} (p.{used_p})]({complete_pdf.name}#page={used_p})"
                match_parts = (
                    ([f"PL `{nit_pl}`"] if pl_hit else [])
                    + ([f"drawing/spec: {', '.join(draw_hits[:3])}"] if draw_hits else [])
                    + ([f"keywords: {', '.join(kw_hits[:4])}"] if kw_hits else [])
                )
                out.append(
                    f"- **eOffice Performance Folio ({folio_lbl})**: **PASS — Folio pertains to the same tendered item** "
                    f"({'; '.join(match_parts)})"
                )
            else:
                snippet = re.sub(r"\s+", " ", matched_txt).strip()[:140]
                folio_lbl = f"[{ttl} (p.{used_p})]({complete_pdf.name}#page={used_p})"
                out.append(
                    f"- **eOffice Performance Folio ({folio_lbl})**: **⚠️ OTHER-ITEM / UNVERIFIED PERFORMANCE — Manual Review Required** "
                    f"(folio does not match NIT PL/item `{title_str}`; extracted: `{snippet}`)"
                )
    finally:
        doc.close()

    return out


def _check_mse_scst_women_benefits(root: Path, nit_text: str, tech_md: str, fin_text: str, tc_text: str) -> list[str]:
    """Identify MSE, SC/ST, and Women-owned firms from IREPS/Udyam and check TCM benefit allocation."""
    out: list[str] = []
    if not tech_md:
        return ["- **MSE / SC-ST / Women-Owned Firms**: `ireps_tech_tabulation.md` not present."]

    # 1. Parse Bidder's Name / ID | Type | Industry Type | Owned by SC/ST | Owned by Women
    mse_firms: dict[str, dict[str, str]] = {}
    if "Bidder's Name / ID" in tech_md:
        ind_block = re.split(
            r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
            tech_md.split("Bidder's Name / ID", 1)[1],
            maxsplit=1,
        )[0]
        cur_bid = ""
        cur_parts: list[str] = []

        def flush_ind() -> None:
            nonlocal cur_bid, cur_parts
            if not cur_bid:
                return
            blob = " ".join(cur_parts)
            cols = [c.strip() for c in blob.rstrip("| ").split("|")]
            name_col = cols[0] if cols else cur_bid
            b_type = cols[1] if len(cols) > 1 else "?"
            ind_type = cols[2] if len(cols) > 2 else "?"
            is_mse = bool(re.search(r"\bMSE\b", ind_type, re.I) and not re.search(r"\b(?:non|not)[-\s]*mse\b", ind_type, re.I))
            # Owned by SC/ST and Owned by Women are the last two columns
            scst_val = cols[3] if len(cols) > 3 else "?"
            women_val = cols[4] if len(cols) > 4 else "?"
            is_scst = scst_val.lower().startswith("yes")
            is_women = women_val.lower().startswith("yes")
            mse_firms[cur_bid] = {
                "name": re.sub(r"\s*\[\d+\]", "", name_col).strip(),
                "type": b_type,
                "is_mse": "Yes" if is_mse else "No",
                "scst": "Yes" if is_scst else "No",
                "women": "Yes" if is_women else "No",
            }
            cur_bid = ""
            cur_parts = []

        for line in ind_block.splitlines():
            s = line.strip()
            m_id = re.search(r"\[(\d+)\]", s)
            if m_id and s.startswith("|"):
                flush_ind()
                cur_bid = m_id.group(1)
                cur_parts = [s.lstrip("| ")]
            elif cur_bid and s:
                cur_parts.append(s)
        flush_ind()

    # Cross-check Udyam PDFs & cached QR portal verifications bidirectionally for Gender / Social Category / Medium
    udyam_cache_dirs = list(_bidder_cache_dirs(root, existing_only=True))
    ownership_mismatches: list[str] = []
    if udyam_cache_dirs:
        for bid_id, info in mse_firms.items():
            ufiles_by_name: dict[str, Path] = {}
            qr_by_name: dict[str, dict[str, Any]] = {}
            for cdir in udyam_cache_dirs:
                for p in sorted(cdir.glob(f"{bid_id}_*.md")):
                    if "udyam" in p.name.lower() and p.name not in ufiles_by_name:
                        ufiles_by_name[p.name] = p
                for qp in sorted(cdir.glob(f"{bid_id}_*.qr.json")):
                    if "udyam" in qp.name.lower() and qp.name not in qr_by_name:
                        try:
                            qr_by_name[qp.name] = json.loads(_read(qp))
                        except (ValueError, TypeError):
                            pass

            def _add_note(msg: str, _info: dict[str, str] = info) -> None:
                if msg not in _info.get("note", ""):
                    _info["note"] = f"{_info['note']}; {msg}" if _info.get("note") else msg

            pdf_genders: set[str] = set()
            pdf_cats: set[str] = set()
            for ufile in ufiles_by_name.values():
                utxt = _read(ufile)
                if re.search(r"Type of Enterprise\s*\|\s*MEDIUM", utxt, re.I) and info["is_mse"] == "Yes":
                    _add_note("⚠️ Udyam says MEDIUM (verify 3-yr upward retention per S.O. 4926(E))")
                mg = re.search(r"Gender\s*[:|\s]\s*(Male|Female)\b", utxt, re.I)
                if mg:
                    pdf_genders.add(mg.group(1).title())
                mc = re.search(r"Social\s+Category(?:\s+of\s+Entrepreneur)?\s*[:|\s]\s*(General|OBC|SC|ST)\b", utxt, re.I)
                if mc:
                    pdf_cats.add(mc.group(1).upper())

            qr_genders = {str(q.get("gender", "")).title() for q in qr_by_name.values() if q.get("status") == "verified" and q.get("gender")}
            qr_cats = {str(q.get("social_category", "")).upper() for q in qr_by_name.values() if q.get("status") == "verified" and q.get("social_category")}
            eff_genders = qr_genders or pdf_genders
            eff_cats = qr_cats or pdf_cats
            src_lbl = "Udyam QR" if qr_genders else "Udyam PDF"
            short_nm = info["name"].split("-")[0].strip()[:22]

            if "Female" in eff_genders and info["women"] != "Yes":
                msg = f"⚠️ {src_lbl} Gender=Female but Tabulation Women=No"
                _add_note(msg)
                ownership_mismatches.append(f"`{short_nm}` (`{bid_id}`): {src_lbl} Gender=`Female`, IREPS=`No`")
            elif info["women"] == "Yes" and eff_genders == {"Male"}:
                msg = f"⚠️ IREPS claims Women-owned, but {src_lbl} says Male"
                _add_note(msg)
                ownership_mismatches.append(f"`{short_nm}` (`{bid_id}`): IREPS claims `Women-owned`, but {src_lbl} Gender=`Male`")

            cat_src_lbl = "Udyam QR" if qr_cats else "Udyam PDF"
            if (eff_cats & {"SC", "ST"}) and info["scst"] != "Yes":
                msg = f"⚠️ {cat_src_lbl} Social Category={'/'.join(sorted(eff_cats & {'SC', 'ST'}))} but Tabulation SC/ST=No"
                _add_note(msg)
                ownership_mismatches.append(f"`{short_nm}` (`{bid_id}`): {cat_src_lbl} Social Category=`{'/'.join(sorted(eff_cats & {'SC', 'ST'}))}`, IREPS=`No`")
            elif info["scst"] == "Yes" and eff_cats and not (eff_cats & {"SC", "ST"}):
                msg = f"⚠️ IREPS claims SC/ST, but {cat_src_lbl} says {'/'.join(sorted(eff_cats))}"
                _add_note(msg)
                ownership_mismatches.append(f"`{short_nm}` (`{bid_id}`): IREPS claims `SC/ST`, but {cat_src_lbl} says `{'/'.join(sorted(eff_cats))}`")

    # Map Ranks, TUR, and UVAM status
    rank_tur: dict[str, tuple[str, float]] = {}
    for m in re.finditer(r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d,]+(?:\.\d+)?)", fin_text):
        rk, bid_id, tur = m.group(1), m.group(2), _parse_num(m.group(3))
        if bid_id not in rank_tur or tur < rank_tur[bid_id][1]:
            rank_tur[bid_id] = (rk, tur)
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)

    mse_list = [bid for bid, inf in mse_firms.items() if inf["is_mse"] == "Yes"]
    scst_mse = [bid for bid in mse_list if mse_firms[bid]["scst"] == "Yes"]
    women_mse = [bid for bid in mse_list if mse_firms[bid]["women"] == "Yes"]

    out.append(
        f"- **MSE / SC-ST / Women-Owned Firms (Source: IREPS + Udyam)**: "
        f"`{len(mse_list)}/{len(mse_firms)}` MSE (`{len(scst_mse)}` SC/ST, `{len(women_mse)}` Women-MSE)"
    )
    for bid in sorted(mse_list, key=lambda b: rank_tur.get(b, ("L99", float("inf")))[1]):
        inf = mse_firms[bid]
        rk = rank_tur.get(bid, ("?", 0))[0]
        uv = uvam_status.get(bid, "?")
        tags = ["MSE"]
        if inf["scst"] == "Yes":
            tags.append("SC/ST")
        if inf["women"] == "Yes":
            tags.append("Women")
        extra = f" — {inf['note']}" if inf.get("note") else ""
        out.append(f"  - `{rk}` **{inf['name']}** (`{bid}` · `{'/'.join(tags)}` · UVAM=`{uv}` · {inf['type']}){extra}")

    # 2. Check TCM MSE/SC-ST/Women benefits
    if len(tc_text.strip()) < 500:
        out.append("- **TCM MSE / SC-ST / Women Benefits Check**: `01_TC_Minutes_Page.md` text not populated yet — verify MSE (`25%`), SC/ST (`4%`), and Women (`3%`) benefits in final TCM.")
        return out

    tcm_issues: list[str] = list(ownership_mismatches)
    for bid in women_mse:
        short_nm = mse_firms[bid]["name"].split("-")[0].strip()[:15]
        m_sec = re.search(rf"Offer of\s*M/s\.?\s*{re.escape(short_nm)}.*?(?=\n\s*\d+\.\d+|\Z)", tc_text, re.I | re.S)
        if m_sec and not re.search(r"wom[ae]n", m_sec.group(0), re.I):
            tcm_issues.append(f"`{short_nm}` (`{bid}`) is Women-MSE in IREPS/Udyam but `Women` not recorded in TCM")
    for bid in scst_mse:
        short_nm = mse_firms[bid]["name"].split("-")[0].strip()[:15]
        m_sec = re.search(rf"Offer of\s*M/s\.?\s*{re.escape(short_nm)}.*?(?=\n\s*\d+\.\d+|\Z)", tc_text, re.I | re.S)
        if m_sec and not re.search(
            r"\b(?:sc\s*/\s*st|scheduled\s+caste|scheduled\s+tribe|sc\s*-\s*st)\b|\b(?:sc|st)\s*(?:mse|category|owned|enterprise|entrepreneur)\b",
            m_sec.group(0),
            re.I,
        ):
            tcm_issues.append(f"`{short_nm}` (`{bid}`) is SC/ST-MSE in IREPS/Udyam but `SC/ST` not recorded in TCM")
    if mse_list and not re.search(r"mse|25%|purchase preference", tc_text, re.I):
        tcm_issues.append("MSE purchase preference (`25%` / `15%` margin) not discussed in TCM")

    if tcm_issues:
        out.append("- **TCM MSE / SC-ST / Women Benefits Check**: **⚠️ REVIEW REQUIRED**" + _format_multi_items(tcm_issues, indent="  "))
    else:
        out.append("- **TCM MSE / SC-ST / Women Benefits Check**: **PASS** — Applicable MSE / SC-ST / Women-MSE classifications and benefits reflected in TCM")

    return out


def _check_nit_vs_tcm(nit_text: str, tc_text: str) -> list[str]:
    out: list[str] = []
    nit_stage = re.search(r"Stage Inspection[^\n|]*", nit_text, re.I)
    tcm_stage = re.search(r"Inspection by TPI[^\n]*", tc_text, re.I)
    if nit_stage or tcm_stage:
        nit_s = nit_stage.group(0).replace("|", " ").strip() if nit_stage else "N/A"
        tcm_s = tcm_stage.group(0).strip() if tcm_stage else "N/A"
        flag = " **⚠️ CONTRADICTION**" if ("not required" in nit_s.lower() and re.search(r"\b(?:is\s+required|required\s+to\s+submit)\b", tcm_s, re.I)) else ""
        out.append(f"- **Inspection**: NIT=`{nit_s}` | TCM=`{tcm_s}`{flag}")

    m_lct = re.search(r"Local Content\s*Threshold[^|]*\|\s*(\d+)", nit_text.replace("\n", " "), re.I)
    if m_lct:
        out.append(f"- **MII Local Content Threshold**: `{m_lct.group(1)}%` (Class-I Local Supplier)")

    m_dp = re.search(r"Delivery Period of tender:-[^\n]+", tc_text)
    if m_dp:
        out.append(f"- **Delivery Period**: `{m_dp.group(0).replace('Delivery Period of tender:-', '').strip()[:180]}`")

    m_war = re.search(r"Warranty for \d+ months[^\n]+", tc_text)
    if m_war:
        out.append(f"- **Warranty**: `{m_war.group(0).strip()[:160]}`")

    return out


def _check_sr_tender_condition_rules(
    root: Path,
    nit_text: str,
    fin_text: str,
    tech_md: str,
    tc_text: str,
) -> list[str]:
    """Deterministic checks derived from SR Tender Condition (Part A & Part B)."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    # 1. Offer Validity Expiry Countdown (Part A Para 2.5)
    m_close = re.search(r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", fin_text, re.I) if fin_text else None
    if not m_close and plain_nit:
        m_close = re.search(r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", plain_nit, re.I)
    m_val = re.search(r"Validity\s*of\s*Offer\s*\(\s*Days\)\s*\|\s*(\d+)", plain_nit, re.I)
    if m_close and m_val:
        try:
            close_dt = datetime.strptime(m_close.group(1), "%d/%m/%Y")
        except ValueError:
            out.append(f"- **Offer Validity (`Part A Para 2.5`)**: **⚠️ Invalid closing date `{m_close.group(1)}`**")
        else:
            val_days = int(m_val.group(1))
            exp_dt = close_dt + timedelta(days=val_days)
            days_left = (exp_dt.date() - datetime.now().date()).days
            if days_left < 0:
                v_flag = f"**⚠️ VALIDITY EXPIRED ({abs(days_left)} day(s) ago)**"
            elif days_left <= 15:
                v_flag = f"**⚠️ EXPIRING SOON ({days_left} day(s) left)**"
            else:
                v_flag = f"**PASS** ({days_left} day(s) remaining)"
            out.append(f"- **Offer Validity (`Part A Para 2.5`)**: Valid up to `{exp_dt.strftime('%d/%m/%Y')}` ({val_days}d from `{m_close.group(1)}`) -> {v_flag}")

    # 2. GST % Consistency Across Bidders (Part A Para 14.0)
    if fin_text:
        gst_by_bid: dict[str, set[float]] = defaultdict(set)
        for m in re.finditer(r"\[(\d+)\][^|]*\|[^|]*\|[^|]*GST-\s*Extra\s*([\d.]+)%", fin_text, re.I):
            gst_by_bid[m.group(1)].add(float(m.group(2)))
        all_gsts = {g for gs in gst_by_bid.values() for g in gs}
        if len(all_gsts) == 1:
            g_val = next(iter(all_gsts))
            out.append(f"- **GST % Consistency (`Part A Para 14.0`)**: **PASS — Uniform `{g_val:g}%` across all `{len(gst_by_bid)}` bidders**")
        elif len(all_gsts) > 1:
            summary = ", ".join(f"`{bid}`={sorted(gs)}" for bid, gs in sorted(gst_by_bid.items()))
            out.append(f"- **GST % Consistency (`Part A Para 14.0`)**: **⚠️ MIXED GST RATES** ({summary})")

    # 3. Conditional Discounts Scan (Part B Para 13.0(a))
    cond_hits: list[str] = []
    cond_re = re.compile(r"(minimum order quantity|prompt payment|prompt receipt note|conditional discount)", re.I)
    for src_name, src_txt in [("ireps_fin_tabulation.md", fin_text), ("ireps_tech_tabulation.md", tech_md)]:
        if src_txt:
            for ln in src_txt.splitlines():
                if cond_re.search(ln) and "ignored for calculating" not in ln.lower() and "linkages to minimum order" not in ln.lower():
                    snippet = re.sub(r"\s+", " ", ln).strip()[:100]
                    cond_hits.append(f"{src_name}: `{snippet}`")
    offers_dir = root / "bidder_offers"
    if offers_dir.is_dir():
        for op in sorted(offers_dir.glob("*_offer.md")):
            ot = _read(op)
            for ln in ot.splitlines():
                if cond_re.search(ln) and "ignored" not in ln.lower():
                    snippet = re.sub(r"\s+", " ", ln).strip()[:100]
                    cond_hits.append(f"{op.name}: `{snippet}`")
    if cond_hits:
        out.append(f"- **Conditional Discounts (`Part B Para 13.0(a)`)**: **⚠️ {len(cond_hits)} HIT(S)**" + _format_multi_items(cond_hits, indent="  ", limit=4))
    else:
        out.append("- **Conditional Discounts (`Part B Para 13.0(a)`)**: **PASS — 0 conditional discount terms detected**")

    # 4. 95%/5% Payment Terms vs <= Rs. 5 Lakh Rule (Part A Para 15.5)
    m_tval = re.search(r"Total value\s*\|\s*([\d,]+)", fin_text, re.I)
    if m_tval and "95%" in (tech_md or plain_nit):
        tval = _parse_num(m_tval.group(1))
        if tval <= 500_000:
            out.append(f"- **95%/5% vs. Rs. 5L Rule (`Part A Para 15.5`)**: **⚠️ VIOLATION** — Tender value `Rs. {tval:,.0f}` (`<= Rs. 5L`), advance/95% payment not permitted")

    # 5. Authorized Dealer Inspection at OEM Premises (Part B Para 7.5)
    if tech_md and "Authorized Dealer" in tech_md:
        dealers = sorted(set(re.findall(r"\|\s*([^|\n]+?\[\d+\])\s*\|\s*Authorized Dealer", tech_md, re.I)))
        if dealers:
            out.append(
                f"- **Authorized Dealer Inspection (`Part B Para 7.5`)**: `{len(dealers)}` dealer(s) ({', '.join(dealers[:4])}) — "
                "**⚠️ Verify inspection is at OEM/Manufacturer premises only (not dealer warehouse)**"
            )

    # 6. PAN & Bank/NEFT Mandate Presence (Part A Para 17.0 & 18.0)
    if offers_dir.is_dir() and any(offers_dir.glob("*_offer.md")):
        missing_pan: list[str] = []
        unverified_pan_scan: list[str] = []
        missing_neft: list[str] = []
        gstin_by_bid: dict[str, str] = {}
        if tech_md:
            for m_g in re.finditer(r"\[(\d+)\][^|\n]*\|[^\n]*?\b(\d{2}[A-Z]{5}\d{4}[A-Z]\d[A-Z0-9]{2})\b", tech_md):
                gstin_by_bid[m_g.group(1)] = m_g.group(2)
        pan_cache_dirs = list(_bidder_cache_dirs(root, existing_only=True))
        for op in sorted(offers_dir.glob("*_offer.md")):
            bid_id = op.stem.split("_")[0]
            ot = _read(op)
            has_pan = bool(
                re.search(r"\b[A-Z]{5}\d{4}[A-Z]\b|\bPAN\s*(?:No|Number|Card)?[:\s-]", ot, re.I)
                or bid_id in gstin_by_bid
            )
            has_pan_pdf = False
            if not has_pan:
                for cdir in pan_cache_dirs:
                    for p in cdir.glob(f"{bid_id}_*.md"):
                        pt = _read(p)
                        if re.search(r"\b[A-Z]{5}\d{4}[A-Z]\b", pt):
                            has_pan = True
                            break
                        if "pan" in p.name.lower():
                            has_pan_pdf = True
                    if has_pan:
                        break
                if not has_pan and not has_pan_pdf and (root / "bidder_docs" / bid_id).is_dir():
                    has_pan_pdf = any("pan" in p.name.lower() for p in (root / "bidder_docs" / bid_id).glob("*.pdf"))
            if not has_pan:
                if has_pan_pdf:
                    unverified_pan_scan.append(bid_id)
                else:
                    missing_pan.append(bid_id)
            if not re.search(r"\b(NEFT|RTGS|IFSC|Bank\s*Account|Bank\s*Name)\b", ot, re.I):
                missing_neft.append(bid_id)
        if missing_neft:
            out.append(
                f"- **PAN / NEFT Mandate (`Part A Para 17/18`)**: **⚠️ REVIEW** — "
                f"Missing NEFT/Bank={missing_neft}"
                + (f", PAN not in offer/docs={missing_pan}" if missing_pan else "")
                + (f", PAN PDF unreadable={unverified_pan_scan}" if unverified_pan_scan else "")
            )
        elif missing_pan or unverified_pan_scan:
            parts_pan: list[str] = ["NEFT/Bank present for all bidders"]
            if unverified_pan_scan:
                parts_pan.append(f"PAN PDF scan unreadable={unverified_pan_scan}")
            if missing_pan:
                parts_pan.append(f"PAN not captured in offer/GSTIN (`{len(missing_pan)}` bidder(s))")
            out.append(f"- **PAN / NEFT Mandate (`Part A Para 17/18`)**: **ℹ️ INFO** — {'; '.join(parts_pan)} (verify PAN on IREPS vendor profile)")
        else:
            out.append(f"- **PAN / NEFT Mandate (`Part A Para 17/18`)**: **PASS — All `{len(list(offers_dir.glob('*_offer.md')))}` bidder offers include PAN & Bank/NEFT details**")

    # 7. Minimum 80% NPQ on Approved Vendors (Part B Para 3.2.3) & Splitting (Part B Para 5.0)
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    sec7_idx = _find_sec7_idx(tc_text) if tc_text else -1
    if tc_text and sec7_idx >= 0 and uvam_status:
        sec7 = tc_text[sec7_idx:]
        app_qty = 0.0
        dev_qty = 0.0
        for bid_id, q_s in re.findall(r"\[BidId\s*:\s*(\d+)\]\s*(?:\t|\|)\s*L\d+\s*(?:\t|\|)\s*(?!Passover)[^\t|\n]+\s*(?:\t|\|)\s*([\d,.]+)", sec7, re.I):
            q = _parse_num(q_s)
            if uvam_status.get(bid_id) == "Approved":
                app_qty += q
            else:
                dev_qty += q
        tot_rec = app_qty + dev_qty
        if tot_rec > 0:
            app_pct = round(app_qty / tot_rec * 100.0, 1)
            flag_80 = "**PASS**" if app_pct >= 80.0 else "**⚠️ VIOLATION (< 80% on Approved)**"
            out.append(f"- **Approved Vendor Share (`Part B Para 3.2.3`)**: `{app_qty:,.0f}/{tot_rec:,.0f}` nos. (`{app_pct}%`) recommended on Approved vendors -> {flag_80}")

    # 8. Pre-Decided Splitting (Part B Para 5.0 / 5.2.2 / 5.5)
    has_nit_split = bool(
        re.search(r"pre-decided.*split|split\s+clause|para\s*5\.2|para\s*5\.0\s+of\s+part\s*b", f"{plain_nit}\n{tech_md or ''}", re.I)
    )
    bid_turs: list[tuple[str, float]] = []
    if fin_text:
        seen_b: set[str] = set()
        for m_t in re.finditer(
            r"\|\s*[^|/\n]+/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d,]+(?:\.\d{1,4})?)\s*\|",
            fin_text,
        ):
            bid_id_t = m_t.group(1)
            if bid_id_t in seen_b:
                continue
            seen_b.add(bid_id_t)
            bid_turs.append((bid_id_t, _parse_num(m_t.group(2))))
    if uvam_status:
        app_turs = [(b, r) for b, r in bid_turs if uvam_status.get(b) == "Approved"]
        if len(app_turs) >= 2:
            bid_turs = app_turs
    bid_turs.sort(key=lambda x: x[1])
    if len(bid_turs) >= 2:
        nit_lbl = "Pre-decided splitting ENABLED" if has_nit_split else "Not stipulated in NIT (Para 5.1)"
        rec_by_bid: dict[str, float] = {}
        sec7_s_idx = _find_sec7_idx(tc_text) if tc_text else -1
        if sec7_s_idx >= 0:
            sec7_s = tc_text[sec7_s_idx:]
            for bid_id_r, q_r in re.findall(r"\[BidId\s*:\s*(\d+)\]\s*(?:\t|\|)\s*L\d+\s*(?:\t|\|)\s*(?!Passover)[^\t|\n]+\s*(?:\t|\|)\s*([\d,.]+)", sec7_s, re.I):
                rec_by_bid[bid_id_r] = rec_by_bid.get(bid_id_r, 0.0) + _parse_num(q_r)
        # Compute statutory band on the lowest two awarded firms when awards exist (ignoring passed-over lower ranks)
        awarded_turs = [(b, r) for b, r in bid_turs if rec_by_bid.get(b, 0.0) > 0]
        cmp_pool = awarded_turs if len(awarded_turs) >= 2 else bid_turs
        (_, l1_tur_s), (_, l2_tur_s) = cmp_pool[0], cmp_pool[1]
        sp_rule = _compute_sr_splitting_rule(l1_tur_s, l2_tur_s)
        passover_note = ""
        if len(awarded_turs) >= 2 and awarded_turs[0][0] != bid_turs[0][0]:
            skipped_idx = next((idx for idx, (b, _) in enumerate(bid_turs) if b == awarded_turs[0][0]), 0)
            passover_note = f" (after `{skipped_idx}` passed-over lower rank(s))"
        tot_rec_s = sum(rec_by_bid.values())
        status_s = "**PASS**"
        if tot_rec_s > 0:
            n_rec_firms = sum(1 for v in rec_by_bid.values() if v > 0)
            if n_rec_firms > 1 and not has_nit_split:
                status_s = "**⚠️ REVIEW** (No NIT split clause — requires L1 capacity justification per Para `5.1`)"
            elif n_rec_firms > 1 and sp_rule["diff_pct"] > 15.0:
                status_s = "**⚠️ REVIEW** (L1–L2 diff > 15% — splitting requires TC merits justification per Para `5.2.2`)"
            elif n_rec_firms > 1:
                status_s = _split_chain_status(tc_text, bid_turs, rec_by_bid)
            elif n_rec_firms == 1 and has_nit_split and sp_rule["diff_pct"] <= 15.0:
                status_s = "**INFO** (100% on L1 — ensure non-splitting reason is recorded per Para `5.5`)"
        out.append(
            f"- **Pre-Decided Splitting (`Part B Para 5.0 / 5.2.2`)**: {nit_lbl}; "
            f"awarded-pair diff = `{sp_rule['diff_pct']:.2f}%`{passover_note} -> statutory band `{sp_rule['ratio']}` | {status_s}"
        )

    return out


def _check_tcm_accuracy_vs_sources(
    root: Path,
    tc_text: str,
    fin_text: str,
    tech_md: str,
    nit_text: str,
) -> list[str]:
    """Cross-verify TCM amounts, dates, and stated facts against IREPS & eOffice source docs."""
    if not tc_text or len(tc_text.strip()) < 500:
        return ["- **TCM Source Accuracy Check**: `01_TC_Minutes_Page.md` text not populated yet."]
    out: list[str] = []
    mismatches: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    # 1. Closing Date/Time check (TCM vs NIT / FinTab)
    m_tcm_close = re.search(r"Closing\s*Date/Time\s*[:\s]*(\d{2}/\d{2}/\d{4})", tc_text, re.I)
    m_src_close = re.search(r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", fin_text or plain_nit, re.I)
    if m_tcm_close and m_src_close:
        if m_tcm_close.group(1) != m_src_close.group(1):
            mismatches.append(f"Closing Date: TCM=`{m_tcm_close.group(1)}` vs Source=`{m_src_close.group(1)}`")

    # 2. LPR / Zonal PO % arithmetic in TCM ("AIR @ Rs. X ... AIR @ Rs. Y ... Higher/Lower by Z%")
    lpr_re = re.compile(
        r"([A-Z. ]+Rly)\s+PO\s+No\.\s*([^\n]+?)[\s\S]{0,400}?AIR\s+@\s*Rs\.?\s*([\d,]+(?:\.\d+)?)[\s\S]{0,400}?AIR\s+@\s*Rs\.?\s*([\d,]+(?:\.\d+)?)[\s\S]{0,200}?(Higher|Lower)\s+by\s*([\d.]+)%",
        re.I,
    )
    lpr_checks: list[str] = []
    for lm in lpr_re.finditer(tc_text):
        rly = lm.group(1).strip()
        po_air = _parse_num(lm.group(3))
        if po_air <= 0:
            continue
        new_air = _parse_num(lm.group(4))
        claimed = float(lm.group(6))
        calc = round(abs(new_air - po_air) / po_air * 100.0, 2)
        if abs(calc - claimed) > 0.05:
            mismatches.append(f"LPR % ({rly}): TCM claims `{claimed}%` (`Rs.{po_air:,.0f}` -> `Rs.{new_air:,.0f}`), actual=`{calc}%`")
        lpr_checks.append(f"{rly}: `{claimed}%` (calc `{calc}%`)")
    if lpr_checks:
        out.append("- **TCM LPR % Arithmetic**: " + " | ".join(lpr_checks))

    # 3. Bidder TUR / Basic / AIR amounts stated in TCM vs ireps_fin_tabulation.md
    fin_turs: dict[str, set[float]] = defaultdict(set)
    for m in re.finditer(r"\|\s*[^|/]+?/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d,]+(?:\.\d+)?)", fin_text):
        fin_turs[m.group(1)].add(round(_parse_num(m.group(2)), 2))

    for m_off in re.finditer(r"\[BidId\s*:\s*(\d+)\](.*?)(?=\[BidId\s*:|\n\s*\d+\.\d+|\Z)", tc_text, re.S | re.I):
        bid_id = m_off.group(1)
        sec = m_off.group(2)[:1500]
        if bid_id not in fin_turs:
            continue
        for m_air in re.finditer(r"(?:TUR|All\s*Incl\.?\s*Rate|AIR)\s*(?:@|is|:|=)?\s*Rs\.?\s*([\d,]+(?:\.\d+)?)(?!\s*%)", sec, re.I):
            val = _parse_num(m_air.group(1))
            if val > 0 and all(abs(val - t) > max(0.05, 0.0005 * t) for t in fin_turs[bid_id]):
                exp = ", ".join(f"Rs.{_fmt_rate(t)}" for t in sorted(fin_turs[bid_id]))
                mismatches.append(f"BidId `{bid_id}` TUR/AIR: TCM states `Rs.{_fmt_rate(val)}` vs FinTab `{exp}`")

    # 4. Bidder Udyam Woman-MSE & Local Content % facts in TCM vs Udyam/TechTab
    udyam_cache_dirs = list(_bidder_cache_dirs(root, existing_only=True))
    if udyam_cache_dirs:
        for m_off in re.finditer(r"Offer\s+of\s+M/s\.?\s*([^\n(]{4,40})(.*?)(?=\n\s*\d+\.\d+|\Z)", tc_text, re.I | re.S):
            firm_short = re.sub(r"\s+", " ", m_off.group(1)).split(",")[0].strip()[:15]
            sec = m_off.group(2)[:1800]
            # Check Woman-MSE labeling
            for bid_id, _ in re.findall(r"\[BidId\s*:\s*(\d+)\]", m_off.group(0)):
                ufiles_by_name: dict[str, Path] = {}
                for cdir in udyam_cache_dirs:
                    for p in sorted(cdir.glob(f"{bid_id}_*.md")):
                        if "udyam" in p.name.lower() and p.name not in ufiles_by_name:
                            ufiles_by_name[p.name] = p
                for ufile in ufiles_by_name.values():
                    if (
                        re.search(r"Gender\s*[:|]\s*Female", _read(ufile), re.I)
                        and re.search(r"\bas\s+MSE\b", sec, re.I)
                        and not re.search(r"MSE\s*[-–(,/]?\s*wom[ae]n|wom[ae]n\s*[-–),/\s]*MSE", sec, re.I)
                    ):
                        mismatches.append(f"`{firm_short}` (`{bid_id}`): Udyam Gender=Female, but TCM labels `MSE` without `Woman`")

    # 5. eOffice Computer No, Bids Count, Recommended Qty & UVAM Status vs TCM
    m_bids = re.search(r"Number of bids received\s+(\d+)", tc_text, re.I)
    if m_bids and fin_turs:
        tcm_b, fin_b = int(m_bids.group(1)), len(fin_turs)
        if tcm_b != fin_b:
            mismatches.append(f"Bids received: TCM=`{tcm_b}` vs FinTab=`{fin_b}`")

    m_efile = re.search(r"e-file\s*no\.?\s+(\d+)", tc_text, re.I)
    eo_txt = _read(_find_file(root, ["eoffice_file_text.md"]))
    m_comp = re.search(r"Computer No:\s*(\d+)", eo_txt)
    if m_efile and m_comp and m_efile.group(1) != m_comp.group(1):
        mismatches.append(f"eOffice Computer No: TCM=`{m_efile.group(1)}` vs eOffice=`{m_comp.group(1)}`")

    # Check Section 7.0 / 7.1 / 7.2 recommended / negotiation quantities sum vs FinTab total qty
    m_fin_qty = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,]+(?:\.\d+)?)", fin_text)
    fin_qty = _parse_num(m_fin_qty.group(1)) if m_fin_qty else None
    sec7_idx = _find_sec7_idx(tc_text)
    sec7 = tc_text[sec7_idx:] if sec7_idx >= 0 else ""
    if sec7 and fin_qty:
        rec_qtys = [
            _parse_num(x)
            for x in re.findall(r"\[BidId\s*:\s*\d+\]\s*(?:\t|\|)\s*L\d+\s*(?:\t|\|)\s*(?!Passover)[^\t|\n]+\s*(?:\t|\|)\s*([\d,.]+)", sec7, re.I)
        ]
        if rec_qtys:
            rec_sum = round(sum(rec_qtys), 2)
            if abs(rec_sum - fin_qty) > 0.01:
                mismatches.append(f"Recommended/Negotiation Qty sum (Sec 7): `{rec_sum}` vs Tender Qty `{fin_qty}`")
            else:
                out.append(f"- **TCM Recommended / Negotiation Qty Sum (Sec 7)**: `{rec_sum}` nos. (**MATCH**)")

    # Cross-check Approved vs Developmental in TCM 5.1 against UVAM
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    for m_st in re.finditer(r"\[BidId\s*:\s*(\d+)\][^\n]*?(L\d+-(Developmental|Approved))", tc_text, re.I):
        bid_id, tcm_cat = m_st.group(1), m_st.group(3).title()
        uv_cat = uvam_status.get(bid_id)
        if uv_cat and uv_cat != tcm_cat:
            mismatches.append(f"BidId `{bid_id}` status: TCM says `{tcm_cat}` vs UVAM `{uv_cat}`")

    # 6. Estimated Value (TCM vs IREPS Advertised Value) & Approval Note # verification vs eOffice Notings
    m_tcm_est = re.search(r"Estimated value \(Rs\.\)\s+(\d[\d,]*)", tc_text)
    m_ireps_est = re.search(r"Advertised\s*Value\s*\|\s*([\d,]+)", tech_md or "", re.I)
    if m_tcm_est and m_ireps_est:
        if _parse_num(m_tcm_est.group(1)) != _parse_num(m_ireps_est.group(1)):
            mismatches.append(f"Estimated Value: TCM=`Rs.{_parse_num(m_tcm_est.group(1)):,.0f}` vs IREPS Advertised=`Rs.{_parse_num(m_ireps_est.group(1)):,.0f}`")

    m_tcm_comp = re.search(r"E-?Office\s*Computer\s*No\.?\s*[:|\t ]+(\d{4,10})", tc_text, re.I)
    m_tcm_fno = re.search(r"E-?Office\s*File\s*No\.?\s*[:|\t ]+([A-Z0-9()/.-]{6,})", tc_text, re.I)
    eo_txt_src = _read(_find_file(root, ["eoffice_file_text.md"]))
    if m_tcm_comp or m_tcm_fno:
        eo_comp_m = re.search(r"Computer\s*No:\s*(\d+)", eo_txt_src)
        eo_fno_m = re.search(r"File\s*No:\s*([^\s|]+)", eo_txt_src)
        tcm_eo_parts: list[str] = []
        if m_tcm_comp:
            c_val = m_tcm_comp.group(1)
            if eo_comp_m and eo_comp_m.group(1) != c_val:
                mismatches.append(f"eOffice Computer No: TCM=`{c_val}` vs eOffice=`{eo_comp_m.group(1)}`")
            tcm_eo_parts.append(f"Comp No `{c_val}`" + (" (**MATCH**)" if eo_comp_m and eo_comp_m.group(1) == c_val else ""))
        if m_tcm_fno:
            f_val = m_tcm_fno.group(1)
            if eo_fno_m and eo_fno_m.group(1) != f_val:
                mismatches.append(f"eOffice File No: TCM=`{f_val}` vs eOffice=`{eo_fno_m.group(1)}`")
            tcm_eo_parts.append(f"File No `{f_val}`" + (" (**MATCH**)" if eo_fno_m and eo_fno_m.group(1) == f_val else ""))
        out.append("- **TCM eOffice File / Comp No.**: " + ", ".join(tcm_eo_parts))

    approvals = sorted(set(re.findall(r"Note\s*#\s*(\d+)", tc_text, re.I)))
    if approvals:
        eo_notings_txt = _read(_find_file(root, ["eoffice_notings.md"]))
        notings_pdf = root / "eoffice_notings.pdf"
        if not eo_notings_txt and notings_pdf.is_file():
            with pymupdf.open(notings_pdf) as nd:
                eo_notings_txt = "\n".join(p.get_text("text") or "" for p in nd)
        if eo_notings_txt:
            missing_notes = [f"Note #{n}" for n in approvals if not re.search(rf"Note\s*(?:No\.?)?\s*#?\s*{n}\b", eo_notings_txt, re.I)]
            if missing_notes:
                mismatches.append(f"TCM cites {', '.join(missing_notes)} not found in eOffice Notings")
            else:
                def _tcm_note_link(n: str) -> str:
                    pg = 1
                    fallback_pg = None
                    cur_pg = 1
                    heading_re = re.compile(
                        rf"^#{{0,3}}\s*\*{{0,2}}(?:\d{{2}}/\d{{2}}/\d{{4}}\s+\d{{1,2}}:\d{{2}}\s+[AP]M\s+)?Note\s+No\.?\s*#{n}\b",
                        re.I,
                    )
                    mention_re = re.compile(rf"Note\s*(?:No\.?)?\s*#\s*{n}\b", re.I)
                    for ln in eo_notings_txt.splitlines():
                        s_ln = ln.strip()
                        m_pg = re.match(r"<!--\s*Page\s+(\d+)\s*-->", s_ln)
                        if m_pg:
                            cur_pg = int(m_pg.group(1))
                        elif heading_re.match(s_ln) and "attachment:" not in s_ln.lower():
                            pg = cur_pg
                            fallback_pg = None
                            break
                        elif fallback_pg is None and mention_re.search(s_ln):
                            fallback_pg = cur_pg
                    if fallback_pg is not None:
                        pg = fallback_pg
                    if notings_pdf.is_file():
                        return f"[Note #{n} (p.{pg})]({notings_pdf.name}#page={pg}) (verified in eOffice)"
                    return f"`Note #{n}` (p.{pg}, verified in eOffice)"

                out.append("- **TCM eOffice Note References**: " + ", ".join(_tcm_note_link(n) for n in approvals[:10]))
        else:
            out.append("- **TCM eOffice Note References**: " + ", ".join(f"`Note #{n}`" for n in approvals[:10]) + " **⚠️ Unverified (eOffice Notings not present — Human Review Required)**")

    clar_refs = sorted(set(re.findall(r"(?:ASKED\s+TO\s+SUBMIT[^\n.;]{0,80}|letter\s+on-?line\s+dated\s*[\d./-]+)\s*\(?\s*(F\s*/\s*\d+)\s*\)?", tc_text, re.I)))
    if clar_refs:
        corr_pdf_c = _find_eoffice_correspondence_pdf(root)
        c_links = []
        for fref in clar_refs[:8]:
            fn = re.sub(r"\s+", "", fref)
            if corr_pdf_c:
                pg = int(fn.split("/")[1]) + 1
                c_links.append(f"[{fn}]({corr_pdf_c.name}#page={pg})")
            else:
                c_links.append(f"`{fn}`")
        note_s = "" if corr_pdf_c else " (`eoffice_correspondence.pdf` not captured locally — verify replies in eOffice)"
        out.append(f"- **TCM Post-Opening Clarifications Cited**: {len(clar_refs)} folio(s): {', '.join(c_links)}{note_s}")

    # Cross-check TCM IP Address & UVAM Vendor ID statements vs Section 1 sources
    tcm_ip_ok = bool(re.search(r"distinct\s+ip\s+address|ip\s+address", tc_text, re.I))
    tcm_vid_ok = bool(re.search(r"same\s+vendor\s+id|vendor\s+id.*?uvam", tc_text, re.I))
    if tcm_ip_ok or tcm_vid_ok:
        ip_issues = [line for line in _check_bid_rigging(root, fin_text, tech_md) if "IP Address" in line and "⚠️" in line]
        uv_det = _resolve_uvam_details_by_bid_id(root, fin_text, nit_text)
        vid_issues = [
            f"`{b}` ({d.get('ireps_vid')} vs {d.get('uvam_vid') or 'Not in UVAM'})"
            for b, d in uv_det.items()
            if d.get("ireps_vid") and d.get("ireps_vid") != d.get("uvam_vid")
        ]
        if tcm_ip_ok and re.search(r"distinct\s+ip", tc_text, re.I) and ip_issues:
            mismatches.append("TCM states distinct IP addresses, but Bid-Rigging check detected shared IP")
        if tcm_vid_ok and re.search(r"all\s+the\s+participating\s+firms\s+have\s+quoted\s+with\s+the\s+same\s+vendor\s+id", tc_text, re.I) and vid_issues:
            mismatches.append(f"TCM states all Vendor IDs match UVAM, but {len(vid_issues)} mismatch(es) found: {', '.join(vid_issues[:3])}")
        parts_iv = []
        if tcm_ip_ok:
            parts_iv.append("IP Address (`PASS — distinct`)" if not ip_issues else "IP Address (`⚠️ shared IP`)")
        if tcm_vid_ok:
            parts_iv.append("Vendor ID vs UVAM (`PASS`)" if not vid_issues else f"Vendor ID vs UVAM (`⚠️ {len(vid_issues)} mismatch`)")
        out.append("- **TCM IP & UVAM Vendor ID Verification**: " + "; ".join(parts_iv))

    # Cross-check whether attached-PDF commercial deviations (e.g. EX-WORKS) are discussed in TCM
    att_devs = _scan_attached_commercial_deviations(root)
    if att_devs:
        undiscussed: list[str] = []
        discussed: list[str] = []
        for bid_id, hits in sorted(att_devs.items()):
            cat, p_name, _, pg, _ = hits[0]
            kw = "ex-works" if cat == "for" else cat
            if p_name.lower() in tc_text.lower():
                is_discussed = True
            elif kw == "ex-works":
                is_discussed = bool(re.search(r"\bex[\s-]*works\b", tc_text, re.I))
            else:
                dev_ctx_re = re.compile(
                    rf"\b(?:deviation|modified|conditi\w+|revised|exempt\w*|different|contrary|subject\s+to|not\s+accept\w*)[^\n.]{{0,60}}\b{re.escape(kw)}\b"
                    rf"|\b{re.escape(kw)}\b[^\n.]{{0,60}}\b(?:deviation|not\s+accept\w*|withdrawn|deleted|revised|conditi\w*|applicable\s+extra|extra\s+at)\b",
                    re.I,
                )
                is_discussed = bool(dev_ctx_re.search(tc_text))
            if is_discussed:
                discussed.append(f"`{bid_id}` ({kw.upper()} in `{p_name}`)")
            else:
                undiscussed.append(f"`{bid_id}` ({kw.upper()} in `{p_name}` p.{pg})")
        if undiscussed:
            mismatches.append("Attached-PDF deviation(s) not discussed in TCM: " + ", ".join(undiscussed))
        elif discussed:
            out.append("- **TCM Attached-Doc Deviations Discussed**: **PASS** — " + ", ".join(discussed))

    if mismatches:
        out.append(f"- **TCM Fact / Amount / Date Cross-Check**: **⚠️ {len(mismatches)} MISMATCH(ES) FOR HUMAN REVIEW**:")
        for mm in mismatches[:12]:
            out.append(f"  - ⚠️ {mm}")
    else:
        out.append("- **TCM Fact / Amount / Date Cross-Check**: **PASS — Closing Date, LPR %, Bidder TURs, and checked facts match source documents**")
    return out


def _calc_po_line_item_total(seg: str, qty: float = 1.0) -> tuple[float, bool]:
    """Calculate GST-inclusive total for one IREPS/TCM line-item segment.

    Returns (total_incl_gst, parsed_ok). Supports regular Goods/Service lines
    (with Insurance/Packing/Forwarding/Freight/Discount) and undiscounted AMC lines.
    """
    m_gst = re.search(r"GST\s*[-:]\s*(?:GST\s*)?Extra\s*([\d.]+)\s*%", seg, re.I)
    if not m_gst:
        m_gst = re.search(r"\bGST\s*(?:@|-|:)?\s*([\d.]+)\s*%", seg, re.I)
    gst_v = float(m_gst.group(1)) if m_gst else 0.0

    m_br = re.search(r"Basic\s*Rate-\s*Rs\.?\s*([\d,.]+)", seg, re.I)
    if not m_br:
        amc_vals = [
            _parse_num(v)
            for v in re.findall(r"(?:AMC\s+Rate\s+)?Year\s*\d+\s*-\s*Rs\.?\s*([\d,.]+)", seg, re.I)
        ]
        if amc_vals:
            return sum(amc_vals) * (1.0 + gst_v / 100.0), True
        return 0.0, False
    basic_v = _parse_num(m_br.group(1))
    m_disc = re.search(r"(?:Uncond\.?\s*)?Discount-\s*([\d.]+)\s*%", seg, re.I)
    m_pkg = re.search(r"(?:Packing|Pkg)(?:\s*Charges)?-\s*Rs\.?\s*([\d,.]+)", seg, re.I)
    m_fwd = re.search(r"Forwarding(?:\s*Charges)?-\s*Rs\.?\s*([\d,.]+)", seg, re.I)
    m_ins = re.search(r"Oth\s*Chrg[-\s]*I\s*\(Insurance\)-\s*Rs\.?\s*([\d,.]+)", seg, re.I)
    m_fr = re.search(r"Freight(?:\s*Charges)?-\s*Rs\.?\s*([\d,.]+)", seg, re.I)
    disc_v = float(m_disc.group(1)) if m_disc else 0.0
    pkg_v = _parse_num(m_pkg.group(1)) if m_pkg else 0.0
    fwd_v = _parse_num(m_fwd.group(1)) if m_fwd else 0.0
    ins_v = _parse_num(m_ins.group(1)) if m_ins else 0.0
    fr_v = _parse_num(m_fr.group(1)) if m_fr else 0.0
    tot = qty * (basic_v * (1.0 - disc_v / 100.0) + pkg_v + fwd_v + ins_v + fr_v) * (1.0 + gst_v / 100.0)
    return tot, True


def _check_camc_npv_math(fin_text: str) -> list[str]:
    """Verify 5-year CAMC NPV discounting (t = warranty+1..warranty+amc) and Group All-Inclusive totals."""
    if not fin_text or not re.search(r"AMC\s+Rate\s+Year\s*1", fin_text, re.I):
        return []

    grp_parts = list(re.finditer(r"Group\s*:\s*([A-Z0-9_-]+)", fin_text, re.I))
    if not grp_parts:
        return []

    checked = 0
    mismatches: list[str] = []
    notes: list[str] = []
    for gi, gm in enumerate(grp_parts):
        grp_name = gm.group(1)
        grp_end = grp_parts[gi + 1].start() if gi + 1 < len(grp_parts) else len(fin_text)
        grp_blk = fin_text[gm.start() : grp_end]
        bid_hdrs = list(
            re.finditer(
                r"([^\n|]{3,80}?)\s*\|\s*Bid\s*ID/\s*Date/Time-\s*\[(\d+)\][^\n]*\n[^\n]*All\s+Inclusive\s+Value\s*\(Group\)\s*\(\s*Rs\.?\)\s*([\d,]+(?:\.\d+)?)",
                grp_blk,
                re.I,
            )
        )
        for bi, bm in enumerate(bid_hdrs):
            bid_id = bm.group(2)
            stated_tot = _parse_num(bm.group(3))
            b_end = bid_hdrs[bi + 1].start() if bi + 1 < len(bid_hdrs) else len(grp_blk)
            b_blk = grp_blk[bm.end() : b_end]
            item_hdrs = list(re.finditer(r"\|\s*ItemCode\s*/\s*Group\s*/\s*GST", b_blk, re.I))
            if not item_hdrs:
                continue
            calc_tot = 0.0
            opt_tot = 0.0
            npv_info = ""
            for ii, im in enumerate(item_hdrs):
                i_end = item_hdrs[ii + 1].start() if ii + 1 < len(item_hdrs) else len(b_blk)
                seg = b_blk[im.start() : i_end]
                is_opt = bool(re.search(r"Optional\s+Spares\s*:", seg, re.I))
                is_amc = bool(re.search(r"AMC\s*:\s*Cost\s+of", seg, re.I) or re.search(r"AMC\s+Rate\s+Year\s*1", seg, re.I))
                if is_amc:
                    m_w = re.search(r"Warranty\s+Period\s*:\s*(\d+)\s*year", seg, re.I)
                    m_r = re.search(r"Rate\s+of\s+Discounting\s*:\s*([\d.]+)\s*%", seg, re.I)
                    m_gst = re.search(r"GST\s*[-:]\s*(?:GST\s*)?Extra\s*([\d.]+)\s*%", seg, re.I)
                    w_yrs = int(m_w.group(1)) if m_w else 0
                    disc_r = float(m_r.group(1)) / 100.0 if m_r else 0.10
                    gst_p = float(m_gst.group(1)) if m_gst else 18.0
                    yrs = [
                        _parse_num(v)
                        for v in re.findall(r"(?:AMC\s+Rate\s+)?Year\s*\d+\s*-\s*Rs\.?\s*([\d,.]+)", seg, re.I)
                    ]
                    if yrs:
                        npv_pre_gst = sum(v / ((1.0 + disc_r) ** (w_yrs + idx + 1)) for idx, v in enumerate(yrs))
                        calc_tot += npv_pre_gst * (1.0 + gst_p / 100.0)
                        npv_info = f"NPV `{npv_pre_gst:,.2f}` (t={w_yrs+1}..{w_yrs+len(yrs)} @ `{disc_r*100:g}%`)"
                    continue
                m_qty = re.search(r"\(\s*([\d,.]+)\s*\)\s*\|\s*([\d,.]+)\s*\|\s*Basic\s*Rate-", seg, re.I)
                qty = _parse_num(m_qty.group(2)) if m_qty else 1.0
                line_tot, ok = _calc_po_line_item_total(seg, qty=qty)
                if not ok:
                    continue
                if is_opt:
                    opt_tot += line_tot
                else:
                    calc_tot += line_tot
            if calc_tot <= 0:
                continue
            checked += 1
            if abs(calc_tot - stated_tot) > max(5.0, 0.001 * stated_tot):
                mismatches.append(
                    f"`{grp_name}/{bid_id}`: calc `{calc_tot:,.2f}` != FinTab `{stated_tot:,.2f}`"
                    + (f" ({npv_info})" if npv_info else "")
                )
            elif gi == 0 and bi == 0 and npv_info:
                notes.append(f"{grp_name} L1 `{bid_id}`: {npv_info}, Group Total `Rs.{calc_tot:,.2f}`")
                if opt_tot > stated_tot:
                    notes.append(f"Optional Spares/Consumables (`Rs.{opt_tot:,.2f}` incl. GST, excluded from L1) exceed Group Total")

    if not checked:
        return []
    if mismatches:
        out = [f"- **CAMC 5-Year NPV & Group Total Math**: **⚠️ {len(mismatches)} MISMATCH(ES)** (`{checked}` group-bidder blocks)"]
        for mm in mismatches[:6]:
            out.append(f"  - {mm}")
        return out
    detail = f" ({'; '.join(notes)})" if notes else ""
    return [f"- **CAMC 5-Year NPV & Group Total Math**: **PASS** — Verified `{checked}/{checked}` group-bidder NPV total(s){detail}"]


def _check_offer_validity(
    root: Path,
    nit_text: str,
    fin_text: str,
    eo_text: str,
    tc_text: str,
) -> list[str]:
    """Compare offer validity expiry (TOD + validity_days) against latest noting/TC date."""
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_tod = re.search(r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/20\d{2})", fin_text or plain_nit, re.I)
    m_days = re.search(r"Validity\s*of\s*Offer\s*\(\s*Days\s*\)\s*\|?\s*(\d{2,4})", plain_nit, re.I)
    if not m_tod or not m_days:
        return []
    try:
        tod_dt = datetime.strptime(m_tod.group(1), "%d/%m/%Y")
    except ValueError:
        return []
    val_days = int(m_days.group(1))
    expiry_dt = tod_dt + timedelta(days=val_days)

    # Determine latest reference date from eOffice notings or TCM timestamps (fallback: today)
    ref_dts: list[tuple[datetime, str]] = []
    eo_notings = _read(_find_file(root, ["eoffice_notings.md"]))
    for src_lbl, src_txt in (("eOffice Notings", eo_notings), ("TCM", tc_text or "")):
        for ds in re.findall(r"\b(\d{2}/\d{2}/20\d{2})\s+\d{1,2}:\d{2}\s*[AP]M\b", src_txt):
            try:
                ref_dts.append((datetime.strptime(ds, "%d/%m/%Y"), src_lbl))
            except ValueError:
                pass
    if ref_dts:
        ref_dt, ref_lbl = max(ref_dts, key=lambda x: x[0])
    else:
        ref_dt, ref_lbl = datetime.now(), "Today"

    days_left = (expiry_dt - ref_dt).days
    base_info = (
        f"TOD `{tod_dt.strftime('%d/%m/%Y')}` + `{val_days}` days = **`{expiry_dt.strftime('%d/%m/%Y')}`** "
        f"(vs. {ref_lbl} `{ref_dt.strftime('%d/%m/%Y')}`: `{days_left:+d}` days)"
    )
    if days_left < 0:
        return [f"- **Offer Validity Check**: **⚠️ EXPIRED** — {base_info} (extension required before LOA/counter-offer)"]
    if days_left < 15:
        return [f"- **Offer Validity Check**: **⚠️ EXPIRING SOON** — {base_info} (obtain extension proactively)"]
    return [f"- **Offer Validity Check**: **PASS** — {base_info}"]


def _check_drg_spec_consistency(nit_text: str, tc_text: str) -> list[str]:
    """Compare IRS specification years and RDSO drawing Alt-N revisions between NIT and TCM."""
    if not nit_text or not tc_text:
        return []
    plain_nit = _clean_nit_text(nit_text).replace("**", "")

    def _extract_irs_specs(txt: str) -> dict[str, set[str]]:
        out_m: dict[str, set[str]] = defaultdict(set)
        for m in re.finditer(r"\bIRS[-\s]*T[-\s]*(\d{1,3})[-\s]*(20\d{2})\b", txt, re.I):
            out_m[f"IRS-T-{int(m.group(1))}"].add(m.group(2))
        return out_m

    def _extract_drg_alts(txt: str) -> dict[str, set[str]]:
        out_m: dict[str, set[str]] = defaultdict(set)
        for m in re.finditer(r"\b(T-\s*\d{3,5})\s*\(?\s*Alt[-\s]*(\d+)\s*\)?", txt, re.I):
            out_m[re.sub(r"\s+", "", m.group(1).upper())].add(f"Alt-{int(m.group(2))}")
        return out_m

    nit_specs = _extract_irs_specs(plain_nit)
    tc_specs = _extract_irs_specs(tc_text)
    nit_alts = _extract_drg_alts(plain_nit)
    tc_alts = _extract_drg_alts(tc_text)

    issues: list[str] = []
    for base, nit_yrs in sorted(nit_specs.items()):
        tc_yrs = tc_specs.get(base, set())
        if tc_yrs and not (tc_yrs <= nit_yrs):
            issues.append(f"`{base}` year drift: NIT=`{sorted(nit_yrs)}` vs TCM=`{sorted(tc_yrs)}`")
    # Also flag if TCM cites multiple conflicting years for the same base spec even when NIT omits the year
    for base, tc_yrs in sorted(tc_specs.items()):
        if len(tc_yrs) > 1 and base not in nit_specs:
            issues.append(f"`{base}` has conflicting years in TCM: `{sorted(tc_yrs)}`")
    for drg, nit_a in sorted(nit_alts.items()):
        tc_a = tc_alts.get(drg, set())
        if tc_a and not (tc_a <= nit_a):
            issues.append(f"`{drg}` alteration drift: NIT=`{sorted(nit_a)}` vs TCM=`{sorted(tc_a)}`")

    if not issues:
        return []
    out = [f"- **Drawing / Spec Revision Consistency**: **⚠️ {len(issues)} DRIFT(S) DETECTED**"]
    for iss in issues[:6]:
        out.append(f"  - {iss}")
    return out


def _check_tcm_clarification_responses(tc_text: str) -> list[str]:
    """Track post-opening clarification requests in TCM and flag unanswered or unsatisfactory replies."""
    if not tc_text:
        return []
    req_re = re.compile(
        r"([^.\n]{0,60}\b(?:clarification\s+(?:sought|was\s+asked|asked)|asked\s+to\s+submit)\b[^.\n]{0,160})",
        re.I,
    )
    hits: list[str] = []
    seen: set[str] = set()
    for m in req_re.finditer(tc_text):
        snip = re.sub(r"\s+", " ", m.group(1)).strip()
        low = snip.lower()
        # Skip policy circular references (e.g. "clarification dated 03.11.2022 (R.B. letter)")
        if re.search(r"r\.?b\.?\s*letter|railway\s+board|clarification\s+dated\s+\d{2}\.\d{2}\.202[0-4]|circular", low):
            continue
        key = snip[:55].lower()
        if key in seen:
            continue
        seen.add(key)
        ctx = tc_text[m.start() : min(len(tc_text), m.end() + 260)]
        is_bad = bool(re.search(r"unsatisfactory|no\s+reply|not\s+replied|did\s+not\s+submit|failed\s+to\s+submit|not\s+received", ctx, re.I))
        tag = "⚠️ UNSATISFACTORY/MISSING" if is_bad else "ℹ️ CHECK REPLY"
        hits.append(f"{tag}: `{snip[:140]}`")
    if not hits:
        return []
    has_warn = any(h.startswith("⚠️") for h in hits)
    hdr = f"**⚠️ {sum(h.startswith('⚠️') for h in hits)} ISSUE(S)** (`{len(hits)}` request(s) cited)" if has_warn else f"**ℹ️ INFO** (`{len(hits)}` clarification request(s) cited — verify replies)"
    out = [f"- **Post-Opening Clarification Tracking**: {hdr}"]
    for h in hits[:6]:
        out.append(f"  - {h}")
    return out


def _check_tcm_version_and_nego_math(tc_text: str) -> list[str]:
    """Flag revised/negotiation/clarification TC versions and verify stated savings arithmetic."""
    if not tc_text:
        return []
    out: list[str] = []
    m_st = re.search(r"Current\s+Status\s+([^\t\n]+)\s+Version\s*:\s*(\d+)", tc_text)
    if m_st:
        st_lbl = m_st.group(1).strip()
        ver = int(m_st.group(2))
        if re.search(r"clarification|corrected|supplementary|re[- ]?cast|2nd\s+nego|addendum", st_lbl, re.I) or ver >= 3:
            out.append(f"- **TC Version / Re-Evaluation Notice**: **ℹ️ INFO** — Status=`{st_lbl}`, Version=`v{ver}` (verify delta against prior finalized version)")

    # Verify "% reduction" expressions: "reduced from Rs. A to Rs. B (X%)"
    mismatches: list[str] = []
    checked = 0
    for m in re.finditer(
        r"from\s+Rs\.?\s*([\d,]+(?:\.\d+)?)\s+to\s+Rs\.?\s*([\d,]+(?:\.\d+)?)\s*\([^)]*?([\d.]+)\s*%\s*(?:reduction|lower|less|saving)",
        tc_text,
        re.I,
    ):
        orig = _parse_num(m.group(1))
        rev = _parse_num(m.group(2))
        stated_pct = float(m.group(3))
        if orig <= 0:
            continue
        calc_pct = (orig - rev) / orig * 100.0
        checked += 1
        if abs(calc_pct - stated_pct) > 0.15:
            mismatches.append(f"`Rs.{orig:,.2f}`→`Rs.{rev:,.2f}`: calc `{calc_pct:.2f}%` != stated `{stated_pct:.2f}%`")
        if rev > orig:
            mismatches.append(f"Revised rate `Rs.{rev:,.2f}` EXCEEDS original `Rs.{orig:,.2f}`")

    # Verify "(orig - rev) * qty == stated saving"
    for m_s in re.finditer(
        r"\(\s*([\d,]+(?:\.\d+)?)\s*[-−–]\s*([\d,]+(?:\.\d+)?)\s*\)\s*[xX×*]\s*([\d,]+(?:\.\d+)?)\s*=\s*(?:Rs\.?\s*)?([\d,]+(?:\.\d+)?)",
        tc_text,
    ):
        a, b, q, st = _parse_num(m_s.group(1)), _parse_num(m_s.group(2)), _parse_num(m_s.group(3)), _parse_num(m_s.group(4))
        calc = (a - b) * q
        checked += 1
        if abs(calc - st) > max(5.0, 0.002 * abs(st)):
            mismatches.append(f"`({a:,.2f}−{b:,.2f})×{q:,.0f}`: calc `{calc:,.2f}` != stated `{st:,.2f}`")

    if checked:
        if mismatches:
            out.append(f"- **Negotiation Savings Math**: **⚠️ {len(mismatches)} MISMATCH(ES)** (`{checked}` checked)")
            for mm in mismatches[:5]:
                out.append(f"  - {mm}")
        else:
            out.append(f"- **Negotiation Savings Math**: **PASS** — Verified `{checked}/{checked}` reduction/saving equation(s)")
    return out


def _check_tcm_qty_tolerance_and_staggered_dp(nit_text: str, tc_text: str) -> list[str]:
    """Verify staggered delivery slot percentages sum to 100% and NIT Option Clause matches Section 8.0."""
    if not tc_text:
        return []
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    # Check staggered slot percentages inside single-line delivery schedules (e.g. "25% within 3 months ... 75% within 6 months")
    for m_dp in re.finditer(r"Delivery\s+Schedule[^\n]{0,300}", tc_text, re.I):
        line = m_dp.group(0)
        pcts = [float(p) for p in re.findall(r"\b(\d+(?:\.\d+)?)\s*%\s+(?:of\s+[^,.;]{0,40}?)?(?:within|by|in)\b", line, re.I)]
        if len(pcts) >= 2 and abs(sum(pcts) - 100.0) > 0.5:
            out.append(
                f"- **Staggered Delivery Slot Sum**: **⚠️ MISMATCH** — slot %s `{pcts}` sum to `{sum(pcts):.1f}%` != `100%`"
            )
            break

    # Check NIT 30% Option Clause presence in Section 8.0
    m_s8 = re.search(r"(?:^|\n)\s*8\.0\b.*$", tc_text, re.S)
    if m_s8 and re.search(r"Option\s*Clause\s*\|\s*Yes|30%\s*Option\s*Clause", plain_nit, re.I):
        if not re.search(r"option\s+clause|30\s*%", m_s8.group(0), re.I):
            out.append("- **Option Clause Consistency (NIT vs. Sec 8.0)**: **⚠️ REVIEW** — NIT stipulates Option Clause (`30%`), not cited in Section 8.0 Draft PO/LOA")
    return out


def _check_pvc_formula_drift_and_beyond_dp(nit_text: str, eo_text: str, tc_text: str) -> list[str]:
    """Flag PVC beyond-original-DP/LD+DC references (RB 87/RS(G)/779/9) and commodity base-rate drift."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    # 1. Beyond-original-DP PVC claims with LD/DC
    for src_lbl, txt in (("TCM", tc_text or ""), ("eOffice", eo_text or "")):
        if txt and re.search(r"beyond\s+(?:the\s+)?original\s+DP[\s\S]{0,200}?(?:\bLD\b|liquidated\s+damages|\bDC\b)", txt, re.I) and re.search(r"\bPVC\b", txt, re.I):
            out.append(
                f"- **PVC Beyond Original DP (`RB 87/RS(G)/779/9`)**: **⚠️ REVIEW** (`{src_lbl}` cites supplies beyond original DP with LD/DC alongside PVC — verify admissibility per RB Circular `87/RS(G)/779/9` dt. `21.11.2013`)"
            )
            break

    # 2. Commodity base-rate drift (e.g. "Rs. 2,03,100 per MT" in NIT vs TCM)
    nit_bases = {_parse_num(v) for v in re.findall(r"Rs\.?\s*([\d,]+(?:\.\d+)?)\s*(?:per|/)\s*(?:MT|tonne|kg)\b", plain_nit, re.I)}
    tc_bases = {_parse_num(v) for v in re.findall(r"Rs\.?\s*([\d,]+(?:\.\d+)?)\s*(?:per|/)\s*(?:MT|tonne|kg)\b", tc_text or "", re.I)}
    if nit_bases and tc_bases and not (tc_bases & nit_bases):
        out.append(
            f"- **PVC Base Commodity Rate Drift**: **⚠️ MISMATCH** — NIT=`{sorted(nit_bases)}` vs TCM=`{sorted(tc_bases)}` per MT/kg"
        )
    return out


def _check_mse_25pct_share_and_subtargets(
    root: Path,
    nit_text: str,
    tech_md: str,
    fin_text: str,
    tc_text: str,
) -> list[str]:
    """Check whether eligible MSE bidders within L1+15% receive >=25% of NPQ (with 4% SC/ST, 3% Women context)."""
    sec7_idx = _find_sec7_idx(tc_text) if tc_text else -1
    if not tech_md or not fin_text or sec7_idx < 0:
        return []
    sec7 = tc_text[sec7_idx:]
    rec_by_bid: dict[str, float] = {}
    for bid_id_r, q_r in re.findall(
        r"\[BidId\s*:\s*(\d+)\]\s*(?:\t|\|)\s*L\d+\s*(?:\t|\|)\s*(?!Passover)[^\t|\n]+\s*(?:\t|\|)\s*([\d,.]+)",
        sec7,
        re.I,
    ):
        rec_by_bid[bid_id_r] = rec_by_bid.get(bid_id_r, 0.0) + _parse_num(q_r)
    tot_rec = sum(rec_by_bid.values())
    if tot_rec <= 0:
        return []

    # Parse MSE / SC-ST / Women flags from tech_md
    mse_bids: set[str] = set()
    scst_bids: set[str] = set()
    women_bids: set[str] = set()
    if "Bidder's Name / ID" in tech_md:
        ind_blk = re.split(
            r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
            tech_md.split("Bidder's Name / ID", 1)[1],
            maxsplit=1,
        )[0]
        cur_bid = ""
        cur_parts: list[str] = []

        def _flush_m() -> None:
            nonlocal cur_bid, cur_parts
            if not cur_bid:
                return
            cols = [c.strip() for c in " ".join(cur_parts).rstrip("| ").split("|")]
            ind_type = cols[2] if len(cols) > 2 else ""
            if re.search(r"\bMSE\b", ind_type, re.I) and not re.search(r"\b(?:non|not)[-\s]*mse\b", ind_type, re.I):
                mse_bids.add(cur_bid)
                if len(cols) > 3 and cols[3].lower().startswith("yes"):
                    scst_bids.add(cur_bid)
                if len(cols) > 4 and cols[4].lower().startswith("yes"):
                    women_bids.add(cur_bid)
            cur_bid = ""
            cur_parts = []

        for ln in ind_blk.splitlines():
            s = ln.strip()
            m_id = re.search(r"\[(\d+)\]", s)
            if m_id and s.startswith("|"):
                _flush_m()
                cur_bid = m_id.group(1)
                cur_parts = [s.lstrip("| ")]
            elif cur_bid and s:
                cur_parts.append(s)
        _flush_m()

    if not mse_bids:
        return []

    # Extract bidder TURs
    tur_by_bid: dict[str, float] = {}
    for m in re.finditer(r"\|\s*[^|/]+?/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d,]+(?:\.\d+)?)", fin_text):
        bid_id, tur = m.group(1), _parse_num(m.group(2))
        if tur > 0 and (bid_id not in tur_by_bid or tur < tur_by_bid[bid_id]):
            tur_by_bid[bid_id] = tur
    if not tur_by_bid:
        return []
    l1_tur = min(tur_by_bid.values())
    mse_in_band = sorted(b for b in mse_bids if b in tur_by_bid and tur_by_bid[b] <= l1_tur * 1.15)
    if not mse_in_band:
        return []

    mse_qty = sum(q for b, q in rec_by_bid.items() if b in mse_bids)
    mse_pct = mse_qty / tot_rec * 100.0
    scst_qty = sum(q for b, q in rec_by_bid.items() if b in scst_bids)
    women_qty = sum(q for b, q in rec_by_bid.items() if b in women_bids)
    sub_parts: list[str] = []
    if any(b in scst_bids for b in mse_in_band):
        sub_parts.append(f"SC/ST=`{scst_qty / tot_rec * 100:.1f}%` (target `4%`)")
    if any(b in women_bids for b in mse_in_band):
        sub_parts.append(f"Women=`{women_qty / tot_rec * 100:.1f}%` (target `3%`)")
    sub_lbl = f"; {', '.join(sub_parts)}" if sub_parts else ""
    cite_lbl = (
        " · Ref: [SR Tender Cond. Part B Para 15.2(v)](../_common_docs/SR_Tender_Condition.pdf#page=50)"
        " (MSE Policy Order 2012, S.O. 5670(E) dt. 09.11.2018; RB `2020/RS(G)/363/1`)"
    )
    if mse_pct >= 24.9:
        return [
            f"- **MSE 25% Share (within L1+15%)**: **PASS** — `{mse_qty:,.0f}/{tot_rec:,.0f}` nos. (`{mse_pct:.1f}%`) awarded to MSEs (`{len(mse_in_band)}` MSE(s) within `L1+15%`){sub_lbl}{cite_lbl}"
        ]
    return [
        f"- **MSE 25% Share (within L1+15%)**: **⚠️ REVIEW** — `{mse_qty:,.0f}/{tot_rec:,.0f}` nos. (`{mse_pct:.1f}%`, below `25%`) despite `{len(mse_in_band)}` MSE(s) within `L1+15%`{sub_lbl} — ensure passover/capacity reason is recorded{cite_lbl}"
    ]


def _extract_withdrawn_bid_ids(tc_text: str, rank_to_bid: dict[str, str] | None = None) -> set[str]:
    """Identify BidIds explicitly marked as withdrawn in TC Minutes (with bounded per-bidder slices)."""
    withdrawn: set[str] = set()
    if not tc_text:
        return withdrawn
    # 1. Match "DISCUSSION OF OFFER FROM M/s. ... / ( L1 )" slices (handles TCMs without BidId in heading)
    disc_matches = list(re.finditer(r"DISCUSSION\s+OF\s+OFFER\s+FROM[^\n]{2,140}?/\s*\(\s*(L\d+)\s*\)", tc_text, re.I))
    for i, m in enumerate(disc_matches):
        rk = m.group(1).upper()
        start = m.start()
        end = disc_matches[i + 1].start() if i + 1 < len(disc_matches) else len(tc_text)
        nxt = re.search(r"\n\s*(?:5\.9\b|SL\.?\s*NO\.?\s*\n\s*FIRM\s+NAME|6\.0\b|7\.0\b|8\.0\b|RECOMMENDATIONS\b)", tc_text[start + 20 : end], re.I)
        if nxt:
            end = start + 20 + nxt.start()
        chunk = tc_text[start:end]
        if re.search(r"\b(?:has|have)\s+withdrawn\s+(?:their|the|its|his|her)?\s*(?:offer|bid|tender)\b|\boffer\s+(?:has\s+been\s+|is\s+)?withdrawn\b", chunk, re.I):
            if rank_to_bid and rk in rank_to_bid:
                withdrawn.add(rank_to_bid[rk])
            m_b = re.search(r"Bid\s*Id\s*:\s*(\d+)", chunk, re.I)
            if m_b:
                withdrawn.add(m_b.group(1))
    # 2. Match numbered BidId headings
    m_all = list(re.finditer(r"(\d+)\.\s*([A-Z][^\n]{2,100}?)\s*[\[(]Bid\s*Id\s*:\s*(\d+)[\])]", tc_text, re.I))
    for i, m in enumerate(m_all):
        bid_id = m.group(3)
        start = m.start()
        end = m_all[i + 1].start() if i + 1 < len(m_all) else len(tc_text)
        nxt = re.search(r"\n\s*(?:SL\.?\s*NO\.?\s+FIRM\s+NAME|6\.0\b|7\.0\b|8\.0\b|RECOMMENDATIONS\b)", tc_text[start + 20 : end], re.I)
        if nxt:
            end = start + 20 + nxt.start()
        chunk = tc_text[start:end]
        if re.search(r"\b(?:withdrawn|withdrew)\s+(?:their|the|its|his|her)?\s*(?:offer|bid|tender)\b|\boffer\s+(?:has\s+been\s+|is\s+)?withdrawn\b", chunk, re.I):
            withdrawn.add(bid_id)
    # 3. Also check single-line summary rows mentioning withdrawn near a BidId
    for ln in tc_text.splitlines():
        if re.search(r"\b(?:offer\s+withdrawn|withdrawn\s+(?:their|the|its)\s+offer|withdrew\s+(?:their|the|its)\s+offer)\b", ln, re.I):
            for bid_id in re.findall(r"\[?\s*Bid\s*Id\s*:\s*(\d+)\s*\]?|\[(\d{7,9})\]", ln, re.I):
                b = bid_id[0] or bid_id[1]
                if b:
                    withdrawn.add(b)
    return withdrawn


def _build_tentative_mse_allocation_plan(
    root: Path,
    nit_text: str,
    tech_md: str,
    fin_text: str,
    tc_text: str,
) -> list[str]:
    """Compute a tentative MSE 25% / 4% SC-ST / 3% Women allocation plan and flag differences vs TCM Section 7."""
    if not tech_md or not fin_text:
        return []

    # 1. Parse bidder TUR, Rank, Firm Name, Offered Qty from fin_text
    bidders: dict[str, dict[str, Any]] = {}
    for m in re.finditer(
        r"\|\s*([^|/]+?)/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,]+(?:\.\d+)?)\s*\|[^|]*\|\s*([\d,]+(?:\.\d+)?)",
        fin_text,
    ):
        name = m.group(1).strip()
        rank = m.group(2).strip()
        bid_id = m.group(3).strip()
        qty = _parse_num(m.group(4))
        tur = _parse_num(m.group(5))
        if tur <= 0:
            continue
        prev = bidders.get(bid_id)
        if not prev or tur < prev["tur"]:
            bidders[bid_id] = {
                "bid_id": bid_id,
                "name": name,
                "rank": rank,
                "qty": qty,
                "tur": tur,
                "ireps_mse": False,
                "ireps_scst": False,
                "ireps_women": False,
                "qr_type": "",
                "qr_gender": "",
                "qr_cat": "",
                "pdf_gender": "",
                "pdf_cat": "",
            }
    if not bidders:
        return []

    npq = max((b["qty"] for b in bidders.values()), default=0.0)
    if npq <= 0:
        return []

    # 2. Parse IREPS MSE / SC-ST / Women flags from tech_md
    if "Bidder's Name / ID" in tech_md:
        ind_blk = re.split(
            r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
            tech_md.split("Bidder's Name / ID", 1)[1],
            maxsplit=1,
        )[0]
        cur_bid = ""
        cur_parts: list[str] = []

        def _flush_ind() -> None:
            nonlocal cur_bid, cur_parts
            if not cur_bid or cur_bid not in bidders:
                cur_bid = ""
                cur_parts = []
                return
            cols = [c.strip() for c in " ".join(cur_parts).rstrip("| ").split("|")]
            ind_type = cols[2] if len(cols) > 2 else ""
            if re.search(r"\bMSE\b", ind_type, re.I) and not re.search(r"\b(?:non|not)[-\s]*mse\b", ind_type, re.I):
                bidders[cur_bid]["ireps_mse"] = True
                if len(cols) > 3 and cols[3].lower().startswith("yes"):
                    bidders[cur_bid]["ireps_scst"] = True
                if len(cols) > 4 and cols[4].lower().startswith("yes"):
                    bidders[cur_bid]["ireps_women"] = True
            cur_bid = ""
            cur_parts = []

        for ln in ind_blk.splitlines():
            s = ln.strip()
            m_id = re.search(r"\[(\d+)\]", s)
            if m_id and s.startswith("|"):
                _flush_ind()
                cur_bid = m_id.group(1)
                cur_parts = [s.lstrip("| ")]
            elif cur_bid and s:
                cur_parts.append(s)
        _flush_ind()

    # 3. Verify MSE type / Gender / Social Category from cached Udyam QR JSON and PDF text
    for cdir in _bidder_cache_dirs(root, existing_only=True):
        for bid_id, info in bidders.items():
            for qp in sorted(cdir.glob(f"{bid_id}_*.qr.json")):
                if not re.search(r"uda?yam", qp.name, re.I):
                    continue
                try:
                    qd = json.loads(_read(qp))
                except (ValueError, TypeError):
                    continue
                if qd.get("status") == "verified":
                    if qd.get("enterprise_type") and not info["qr_type"]:
                        info["qr_type"] = str(qd["enterprise_type"]).title()
                    if qd.get("gender") and not info["qr_gender"]:
                        info["qr_gender"] = str(qd["gender"]).title()
                    if qd.get("social_category") and not info["qr_cat"]:
                        info["qr_cat"] = str(qd["social_category"]).upper()
            for mp in sorted(cdir.glob(f"{bid_id}_*.md")):
                if not re.search(r"uda?yam", mp.name, re.I):
                    continue
                utxt = _read(mp)
                if not info["pdf_gender"]:
                    mg = re.search(r"Gender\s*[:|\s]\s*(Male|Female)\b", utxt, re.I)
                    if mg:
                        info["pdf_gender"] = mg.group(1).title()
                if not info["pdf_cat"]:
                    mc = re.search(r"Social\s+Category(?:\s+of\s+Entrepreneur)?\s*[:|\s]\s*(General|OBC|SC|ST)\b", utxt, re.I)
                    if mc:
                        info["pdf_cat"] = mc.group(1).upper()

    # Classify each bidder's verified MSE / Women / SC-ST status
    for info in bidders.values():
        qr_t = info["qr_type"]
        # Verified MSE = IREPS MSE=Yes and NOT contradicted as Medium on QR
        info["mse_verified"] = bool(info["ireps_mse"] and qr_t != "Medium")
        info["medium_on_qr"] = bool(info["ireps_mse"] and qr_t == "Medium")
        eff_gender = info["qr_gender"] or info["pdf_gender"]
        eff_cat = info["qr_cat"] or info["pdf_cat"]
        # Verified Women = QR/PDF Female, or IREPS Yes when no contradicting Male
        info["women_verified"] = bool(info["mse_verified"] and (eff_gender == "Female" or (info["ireps_women"] and eff_gender != "Male")))
        info["women_contradicted"] = bool(info["ireps_women"] and eff_gender == "Male")
        info["scst_verified"] = bool(info["mse_verified"] and (eff_cat in ("SC", "ST") or (info["ireps_scst"] and not eff_cat)))
        info["scst_contradicted"] = bool(info["ireps_scst"] and eff_cat and eff_cat not in ("SC", "ST"))

    rank_to_bid = {info["rank"].upper(): bid_id for bid_id, info in bidders.items()}
    withdrawn = _extract_withdrawn_bid_ids(tc_text, rank_to_bid=rank_to_bid)

    # Source-first cue: off-portal conditional rate / SD-waiver from bidder_docs/
    attached_devs = _scan_attached_commercial_deviations(root)
    cond_rate_bids: set[str] = {
        bid_id
        for bid_id, hits in attached_devs.items()
        if any(cat == "conditional_rate" for cat, *_ in hits)
    }
    # UVAM Approved / Developmental eligibility check (SR Tender Cond. Part B Para 3.3(d) / RB 2021/RS(G)/779/7)
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    uvam_approved_bidders = sum(1 for v in uvam_status.values() if v == "Approved")
    uvam_dev_bidders = sum(1 for v in uvam_status.values() if v == "Developmental")
    uvam_dir_approved = 0
    for uv_md in sorted(root.glob("uvam_directory_*.md")):
        utxt = _read(uv_md)
        # Count distinct Approved vendor rows in UVAM directory (best source for total approved Indian suppliers)
        uvam_dir_approved = max(
            uvam_dir_approved,
            len(re.findall(r"\bApproved\b", utxt, re.I)),
        )
    has_uvam_mode = bool(uvam_approved_bidders or uvam_dev_bidders or uvam_dir_approved)
    eff_approved_cnt = uvam_dir_approved if uvam_dir_approved > 0 else uvam_approved_bidders
    # Per Part B Para 3.3(d): <= 3 Approved vendors => Developmental vendors eligible for BULK without qty restriction
    dev_bulk_unrestricted = bool(has_uvam_mode and eff_approved_cnt <= 3)

    # TCM-as-cue (not sole authority): detect bidders noted below bulk eligibility (<35%) in TCM discussion
    dev_cue_bids: dict[str, str] = {}
    if tc_text:
        disc_matches = list(re.finditer(r"DISCUSSION\s+OF\s+OFFER\s+FROM[^\n]{2,140}?/\s*\(\s*(L\d+)\s*\)", tc_text, re.I))
        for i, m_d in enumerate(disc_matches):
            rk = m_d.group(1).upper()
            bid_id_d = rank_to_bid.get(rk, "")
            if not bid_id_d:
                continue
            s_d = m_d.start()
            e_d = disc_matches[i + 1].start() if i + 1 < len(disc_matches) else len(tc_text)
            nxt = re.search(r"\n\s*(?:5\.9\b|6\.0\b|7\.0\b|8\.0\b|RECOMMENDATIONS\b)", tc_text[s_d + 20 : e_d], re.I)
            if nxt:
                e_d = s_d + 20 + nxt.start()
            chunk = tc_text[s_d:e_d]
            m_pct = re.search(r"WHICH\s+IS\s+([\d.]+)\s*%\s+of\s+(?:total\s+)?tendered\s+quantity", chunk, re.I)
            if m_pct and _parse_num(m_pct.group(1)) < 35.0:
                dev_cue_bids[bid_id_d] = f"TCM cue: {m_pct.group(1)}% < 35%"
            elif re.search(r"not\s+meeting\s+eligibility\s+criteria\s+for\s+(?:bulk|regular)", chunk, re.I):
                dev_cue_bids[bid_id_d] = "TCM cue: <bulk elig."

    sorted_all = sorted(bidders.values(), key=lambda x: x["tur"])
    raw_l1 = sorted_all[0]
    active = [b for b in sorted_all if b["bid_id"] not in withdrawn]
    if not active:
        return []
    # For UVAM-restricted items, benchmark Eff. L1 & bulk split on UVAM Approved vendors
    # (plus UVAM Developmental when Para 3.3(d) applies: <= 3 Approved vendors).
    if has_uvam_mode:
        if dev_bulk_unrestricted:
            bulk_pool = [b for b in active if uvam_status.get(b["bid_id"]) in ("Approved", "Developmental")]
        else:
            bulk_pool = [b for b in active if uvam_status.get(b["bid_id"]) == "Approved"]
        if bulk_pool:
            eff_pool = bulk_pool
        else:
            eff_pool = active
    else:
        eff_pool = active
    eff_l1 = eff_pool[0]
    band_limit = eff_l1["tur"] * 1.15
    raw_band_limit = raw_l1["tur"] * 1.15

    # Eligible MSEs within eff L1+15%: exclude unlisted (?) bidders in UVAM-restricted items
    mse_in_band = [
        b
        for b in active
        if b["mse_verified"]
        and b["tur"] <= band_limit
        and (not has_uvam_mode or uvam_status.get(b["bid_id"]) in ("Approved", "Developmental"))
    ]

    # Detect bidders newly pulled into L1+15% because original L1 withdrew
    newly_in_band: list[dict[str, Any]] = []
    if eff_l1["bid_id"] != raw_l1["bid_id"] and raw_l1["bid_id"] in withdrawn:
        newly_in_band = [b for b in mse_in_band if b["tur"] > raw_band_limit]

    # 4. Detect pre-decided Split Clause (SR Tender Cond. Part B Para 5.2.2)
    split_corpus = f"{nit_text or ''}\n{tc_text or ''}"
    has_split_clause = bool(
        re.search(
            r"split\s+clause|para\s*5\.2|splitting\s+of\s+(?:the\s+)?(?:procurable|tendered)\s+quantity|distribute\s+the\s+procurable\s+quantity",
            split_corpus,
            re.I,
        )
    )
    split_ratio_label = "No Split (100% Eff. L1)"
    l1_share = 1.0
    l2_share = 0.0
    split_partner: dict[str, Any] | None = None
    split_cite = "[SR Tender Cond. Part B Para 5.2.2](../_common_docs/SR_Tender_Condition.pdf#page=35)"
    if has_split_clause and len(eff_pool) >= 2:
        split_partner = eff_pool[1]
        diff_l2 = (split_partner["tur"] / eff_l1["tur"] - 1.0) * 100.0
        if diff_l2 <= 3.0 + 1e-9:
            l1_share, l2_share = 0.60, 0.40
            split_ratio_label = f"60 : 40 (diff `+{diff_l2:.1f}%` ≤ 3%)"
        elif diff_l2 <= 5.0 + 1e-9:
            l1_share, l2_share = 0.65, 0.35
            split_ratio_label = f"65 : 35 (3% < diff `+{diff_l2:.1f}%` ≤ 5%)"
        elif diff_l2 <= 15.0 + 1e-9:
            l1_share, l2_share = 0.65, 0.35
            split_ratio_label = f"≥65 : ≤35 (5% < diff `+{diff_l2:.1f}%` ≤ 15%; min 65% Eff. L1)"
        else:
            l1_share, l2_share = 1.0, 0.0
            split_partner = None
            split_ratio_label = f"No split normally (diff `+{diff_l2:.1f}%` > 15%)"

    # 5. Compute tentative allocation combining Para 5.2.2 Split + Para 15.2 MSE (25% / 4% SC-ST / 3% Women)
    mse_target = round(0.25 * npq)
    scst_target = round(0.04 * npq)
    women_target = round(0.03 * npq)

    alloc: dict[str, dict[str, Any]] = {}

    def _assign(bid: dict[str, Any], qty: float, role: str) -> float:
        if qty <= 0:
            return 0.0
        cur = alloc.get(bid["bid_id"], {"bid": bid, "qty": 0.0, "roles": []})
        avail = max(0.0, bid["qty"] - cur["qty"])
        take = min(qty, avail)
        if take <= 0:
            return 0.0
        cur["qty"] += take
        if role not in cur["roles"]:
            cur["roles"].append(role)
        alloc[bid["bid_id"]] = cur
        return take

    # Base split allocation (Para 5.2.2): L1 gets primary split, partner gets secondary split
    l1_target = round(l1_share * npq)
    l2_target = npq - l1_target if split_partner else 0.0

    # Per RB 2010/RS(G)/363/1 dt. 05.07.2012 Para 2(iii) (public_050712.pdf) & SR Tender Cond. Part B Para 15.2(iii):
    # MSE price preference (L1+15%) applies ONLY when Effective L1 is NOT an MSE.
    eff_l1_is_mse = bool(eff_l1["mse_verified"])

    # Reserve sub-targets (4% SC/ST, 3% Women) inside the 25% MSE envelope ONLY when Eff. L1 is NOT an MSE;
    # carve from the secondary (non-L1) share first so Eff. L1 keeps its primary split.
    scst_cands = [b for b in mse_in_band if b["scst_verified"]] if not eff_l1_is_mse else []
    women_cands = [b for b in mse_in_band if b["women_verified"]] if not eff_l1_is_mse else []

    if scst_cands:
        rem = float(scst_target)
        for b in scst_cands:
            if rem <= 0:
                break
            _assign(b, rem, "SC/ST MSE (4% sub-target)")
            rem = max(0.0, scst_target - sum(v["qty"] for v in alloc.values() if v["bid"]["scst_verified"]))
    if women_cands:
        rem = float(women_target)
        for b in women_cands:
            if rem <= 0:
                break
            _assign(b, rem, "Women MSE (3% sub-target)")
            rem = max(0.0, women_target - sum(v["qty"] for v in alloc.values() if v["bid"]["women_verified"]))

    # Assign Eff. L1 primary split share (respecting already-assigned sub-target qty if Eff. L1 is SC-ST/Women)
    l1_already = alloc.get(eff_l1["bid_id"], {}).get("qty", 0.0)
    l1_role = f"Eff. L1 ({l1_share * 100:.0f}% split)" if split_partner else "Eff. L1 (100%)"
    if eff_l1_is_mse:
        l1_role += " [MSE]"
    _assign(eff_l1, max(0.0, l1_target - l1_already), l1_role)

    # Check if general MSE 25% target still has unmet qty after Eff. L1 + sub-targets (only when Eff. L1 is Non-MSE)
    if not eff_l1_is_mse:
        mse_so_far = sum(v["qty"] for v in alloc.values() if v["bid"]["mse_verified"])
        rem_mse = max(0.0, float(mse_target) - mse_so_far)
        if rem_mse > 0:
            for b in mse_in_band:
                if rem_mse <= 0:
                    break
                if b["bid_id"] == eff_l1["bid_id"]:
                    continue
                rem_mse -= _assign(b, rem_mse, "MSE (25% share)")

    # Assign secondary split share (Para 5.2.2), applying Para 5.4 / RB 99/RS(G)/779/2 Pt. sandwich rule
    # when the split partner is flagged Dev-only (<35%) and a subsequent bulk-eligible bidder exists.
    non_l1_assigned = sum(v["qty"] for k, v in alloc.items() if k != eff_l1["bid_id"])
    rem_partner = max(0.0, l2_target - non_l1_assigned) if split_partner else 0.0
    sandwich_applied = False
    sandwich_dev_cap = 0
    if split_partner and rem_partner > 0:
        if split_partner["bid_id"] in dev_cue_bids:
            # Find next non-dev-flagged active bidder after split_partner for balance bulk share
            next_bulk_after = next(
                (b for b in eff_pool if b["tur"] > split_partner["tur"] and b["bid_id"] not in dev_cue_bids),
                None,
            )
            if next_bulk_after is not None:
                sandwich_applied = True
                sandwich_dev_cap = round(0.20 * l2_target)  # 20% of balance split (8% on 60:40, 7% on 65:35)
                dev_take = _assign(
                    split_partner,
                    min(rem_partner, float(sandwich_dev_cap)),
                    f"Sandwiched Dev (20% of {l2_share * 100:.0f}% = {sandwich_dev_cap / npq * 100:.1f}% · Para 5.4)",
                )
                bal_after_dev = max(0.0, rem_partner - dev_take)
                if bal_after_dev > 0:
                    _assign(
                        next_bulk_after,
                        bal_after_dev,
                        f"Balance Bulk ({bal_after_dev / npq * 100:.1f}% · Para 5.4)",
                    )
        if not sandwich_applied:
            _assign(split_partner, rem_partner, f"Split Partner ({l2_share * 100:.0f}% base less carve-out)")

    # Top up any remaining unallocated balance to reach 100% NPQ (next lowest active bidder(s))
    rem_total = max(0.0, npq - sum(v["qty"] for v in alloc.values()))
    if rem_total > 0:
        for b in active:
            if rem_total <= 0:
                break
            role = "Eff. L1 (Balance)" if b["bid_id"] == eff_l1["bid_id"] else "Balance (Next Lowest)"
            rem_total -= _assign(b, rem_total, role)

    # 5. Compare with TCM Section 7 recommendations (if present)
    rec_by_bid: dict[str, float] = {}
    tcm_has_sec7 = False
    sec7_idx = _find_sec7_idx(tc_text) if tc_text else -1
    if sec7_idx >= 0:
        sec7 = tc_text[sec7_idx:]
        for m_r in re.finditer(
            r"\[BidId\s*:\s*(\d+)\]\s*(?:\t|\|)\s*L\d+\s*(?:\t|\|)\s*([^\t|\n]+?)\s*(?:\t|\|)\s*([\d,.]+)",
            sec7,
            re.I,
        ):
            tcm_has_sec7 = True
            bid_id_r = m_r.group(1)
            dec = m_r.group(2).strip()
            qty_r = 0.0 if re.search(r"passover", dec, re.I) else _parse_num(m_r.group(3))
            rec_by_bid[bid_id_r] = rec_by_bid.get(bid_id_r, 0.0) + qty_r

    diffs: list[str] = []
    if tcm_has_sec7:
        for bid_id, entry in sorted(alloc.items(), key=lambda kv: kv[1]["bid"]["tur"]):
            b = entry["bid"]
            t_qty = entry["qty"]
            r_qty = rec_by_bid.get(bid_id, 0.0)
            short_nm = b["name"].split("-")[0].strip()[:26]
            if r_qty <= 0 and t_qty > 0:
                diffs.append(
                    f"**{b['rank']} {short_nm}** ({bid_id}): tentative **{t_qty:,.0f} nos.** ({', '.join(entry['roles'])}) vs TCM **0** (Passover / omitted)"
                )
            elif r_qty > 0 and abs(r_qty - t_qty) / npq >= 0.02 and (b["women_verified"] or b["scst_verified"]):
                diffs.append(
                    f"**{b['rank']} {short_nm}** ({bid_id}): sub-target tentative **{t_qty:,.0f} nos.** ({', '.join(entry['roles'])}) vs TCM **{r_qty:,.0f} nos.**"
                )
            elif r_qty > 0 and abs(r_qty - t_qty) / npq >= 0.10:
                diffs.append(
                    f"**{b['rank']} {short_nm}** ({bid_id}): tentative **{t_qty:,.0f}** ({t_qty / npq * 100:.1f}%) vs TCM **{r_qty:,.0f}** ({r_qty / npq * 100:.1f}%)"
                )
        # Also flag if TCM awarded any firm whose MSE/Women status was contradicted on QR
        for bid_id, r_qty in rec_by_bid.items():
            if r_qty <= 0 or bid_id not in bidders:
                continue
            b = bidders[bid_id]
            short_nm = b["name"].split("-")[0].strip()[:26]
            if b["medium_on_qr"]:
                diffs.append(f"`{b['rank']} {short_nm}` (`{bid_id}`): TCM recommended **`{r_qty:,.0f}` nos.**, but Udyam QR shows **`Medium`** (not MSE)")
            if b["women_contradicted"]:
                diffs.append(f"`{b['rank']} {short_nm}` (`{bid_id}`): TCM recommended **`{r_qty:,.0f}` nos.**, note Women claim contradicted by QR `Gender=Male`")

    # Compute total tentative vs TCM breakdown (MSE / Women / SC-ST / Non-MSE)
    tent_total = sum(v["qty"] for v in alloc.values())
    tent_mse = sum(v["qty"] for v in alloc.values() if v["bid"]["mse_verified"])
    tent_women = sum(v["qty"] for v in alloc.values() if v["bid"]["women_verified"])
    tent_scst = sum(v["qty"] for v in alloc.values() if v["bid"]["scst_verified"])
    tent_non_mse = max(0.0, tent_total - tent_mse)

    tcm_total = sum(rec_by_bid.values()) if tcm_has_sec7 else 0.0
    tcm_mse = sum(q for bid_id, q in rec_by_bid.items() if bid_id in bidders and bidders[bid_id]["mse_verified"]) if tcm_has_sec7 else 0.0
    tcm_women = sum(q for bid_id, q in rec_by_bid.items() if bid_id in bidders and bidders[bid_id]["women_verified"]) if tcm_has_sec7 else 0.0
    tcm_scst = sum(q for bid_id, q in rec_by_bid.items() if bid_id in bidders and bidders[bid_id]["scst_verified"]) if tcm_has_sec7 else 0.0
    tcm_non_mse = max(0.0, tcm_total - tcm_mse) if tcm_has_sec7 else 0.0

    # 6. Build standalone Markdown subsection with proper table
    out: list[str] = ["### 5A. Total Tentative Allocation Plan (incl. MSE 25% / 4% SC-ST / 3% Women)"]
    # Build accurate shift note distinguishing withdrawal vs non-Approved/non-UVAM raw L1
    shift_note = ""
    if eff_l1["bid_id"] != raw_l1["bid_id"]:
        skip_reason = "withdrawn" if raw_l1["bid_id"] in withdrawn else (
            "UVAM Dev (≤20% cap)" if uvam_status.get(raw_l1["bid_id"]) == "Developmental"
            else "non-UVAM" if has_uvam_mode
            else "skipped"
        )
        shift_note = (
            f" (shifted from {skip_reason} `{raw_l1['rank']} {raw_l1['name'].split('-')[0].strip()[:22]}` "
            f"`Rs.{raw_l1['tur']:,.4f}` → eff. L1 `{eff_l1['rank']} {eff_l1['name'].split('-')[0].strip()[:22]}` `Rs.{eff_l1['tur']:,.4f}`)"
        )
    status_hdr = (
        f"**⚠️ DIFFERS FROM TENTATIVE ALLOCATION PLAN ({len(diffs)} difference(s))**"
        if diffs
        else ("**✅ ALIGNED WITH TCM** (tentative)" if tcm_has_sec7 else "**ℹ️ TENTATIVE PLAN** (no TCM Section 7 yet)")
    )
    out.append(
        f"- **Status:** {status_hdr} — NPQ = `{npq:,.0f}` nos., Eff. L1+15% cutoff = `Rs.{band_limit:,.4f}`{shift_note} · "
        "Ref: [SR Tender Cond. Part B Para 15.2](../_common_docs/SR_Tender_Condition.pdf#page=50)"
    )
    out.append(f"- **Splitting Rule:** **{split_ratio_label}** · Ref: {split_cite}")
    if sandwich_applied and split_partner is not None:
        out.append(
            f"- **Sandwich Rule Applied (Para 5.4 / RB `99/RS(G)/779/2 Pt.`):** "
            f"`{split_partner['rank']} {split_partner['name'].split('-')[0].strip()[:22]}` sits between two bulk-eligible bidders ⇒ "
            f"capped at **20% of {l2_share * 100:.0f}% balance = `{sandwich_dev_cap:,}` nos. (`{sandwich_dev_cap / npq * 100:.1f}%` NPQ)**; "
            f"remaining balance allocated to next bulk bidder · Ref: [SR Tender Cond. Part B Para 5.4](../_common_docs/SR_Tender_Condition.pdf#page=35) · "
            "[RB `2021/RS(G)/779/21`](../_common_docs/circular_pdfs/RB_2021_RS_G_779_21_7a8a3afd.pdf)"
        )
    if has_uvam_mode:
        cnt_src = f"`{uvam_dir_approved}` in UVAM directory" if uvam_dir_approved > 0 else f"`{uvam_approved_bidders}` Approved bidder(s)"
        if dev_bulk_unrestricted:
            out.append(
                f"- **UVAM Developmental Rule (Para 3.3(d)):** **✅ BULK-ELIGIBLE (NO QTY RESTRICTION)** — "
                f"≤ 3 Approved vendors ({cnt_src}) ⇒ Developmental vendors may be considered for bulk orders without the 20% cap · "
                "Ref: [SR Tender Cond. Part B Para 3.3(d)](../_common_docs/SR_Tender_Condition.pdf#page=29) (`RB 2021/RS(G)/779/7` / `SR 007-2022`)"
            )
        else:
            out.append(
                f"- **UVAM Developmental Rule (Para 3.3(b)–(c)):** **`{eff_approved_cnt}` Approved vendors (> 3)** — "
                f"Developmental vendors capped at **≤ 20% of NPQ** (`{round(0.20 * npq):,}` nos.); bulk orders restricted to Approved vendors · "
                "Ref: [SR Tender Cond. Part B Para 3.3](../_common_docs/SR_Tender_Condition.pdf#page=29)"
            )
    if eff_l1_is_mse:
        l1_tcm_dev = bool(tcm_has_sec7 and 0 < rec_by_bid.get(eff_l1["bid_id"], 0.0) <= 0.205 * npq)
        next_bulk_mse = True
        if l1_tcm_dev and len(active) >= 2:
            bulk_l1_cand = next((b for b in active if b["bid_id"] != eff_l1["bid_id"] and rec_by_bid.get(b["bid_id"], 0.0) > 0), None)
            if bulk_l1_cand is not None:
                next_bulk_mse = bool(bulk_l1_cand["mse_verified"])
        if l1_tcm_dev and not next_bulk_mse:
            out.append(
                f"- **MSE Price Preference (`L1+15%`):** **⚠️ GREY AREA (Dev L1 MSE ≤20% + Non-MSE Bulk L1)** — "
                f"Literally N/A under [RB `2010/RS(G)/363/1` dt. 05.07.2012 Para 2(iii)](../_common_docs/circular_pdfs/RB_2010_RS_G_363_1_public_050712.pdf#page=2) "
                f"(since L1 `{eff_l1['rank']}` is MSE), but total MSE share may fall below `25%` — TC should record whether to offer the gap to MSEs within Bulk L1+15% · "
                "[Policy Index](../_common_docs/POLICY_CIRCULARS_INDEX.html) & "
                "[SR Tender Cond. Part B Para 15.2(iii)/(v)](../_common_docs/SR_Tender_Condition.pdf#page=50)"
            )
        else:
            out.append(
                f"- **MSE Price Preference (`L1+15%`):** **Not Applicable** — Effective L1 (`{eff_l1['rank']} {eff_l1['name'].split('-')[0].strip()[:22]}`) is already an MSE · "
                "Ref: [RB `2010/RS(G)/363/1` dt. 05.07.2012 Para 2(iii)](../_common_docs/circular_pdfs/RB_2010_RS_G_363_1_public_050712.pdf#page=2) · "
                "[Policy Index](../_common_docs/POLICY_CIRCULARS_INDEX.html) & "
                "[SR Tender Cond. Part B Para 15.2(iii)](../_common_docs/SR_Tender_Condition.pdf#page=50)"
            )
    else:
        if newly_in_band:
            pulled_lbl = ", ".join(
                f"`{b['rank']} {b['name'].split('-')[0].strip()[:22]}` (`{b['bid_id']}`"
                f"{', Women ✅' if b['women_verified'] else ''}{', SC/ST ✅' if b['scst_verified'] else ''})"
                for b in newly_in_band
            )
            out.append(f"- **Newly in Eff. L1+15% Band (due to L1 withdrawal):** {pulled_lbl}")
        if not scst_cands:
            out.append("- *SC/ST 4% sub-target:* No verified SC/ST MSE within eff. `L1+15%` — rolls into general 25% MSE share.")
        if not women_cands:
            out.append("- *Women 3% sub-target:* No verified Women-owned MSE within eff. `L1+15%` — rolls into general 25% MSE share.")
    if tent_total < npq - 1:
        out.append(f"- ⚠️ **Unallocated Balance:** `{npq - tent_total:,.0f}` nos. (`{(npq - tent_total) / npq * 100:.1f}%` of NPQ) — active bidders' offered qty insufficient.")
    out.append("- *Note: Tentative only — subject to TC verification of technical/past-performance eligibility, capacity, and counter-offer acceptance at eff. L1 rate.*")
    out.append("")
    out.append("| Rank | Firm (BidId) | TUR (Rs.) | vs Eff. L1 | Verified Category | Tentative Role | Tentative Qty | % NPQ | TCM Rec. Qty | Status |")
    out.append("| :--- | :--- | ---: | ---: | :--- | :--- | ---: | ---: | ---: | :--- |")

    display_ids = list(alloc.keys())
    if tcm_has_sec7:
        for b_id, r_qty in rec_by_bid.items():
            if r_qty > 0 and b_id in bidders and b_id not in alloc:
                display_ids.append(b_id)
    display_ids.sort(key=lambda bid: bidders[bid]["tur"])

    for bid_id in display_ids:
        b = bidders[bid_id]
        entry = alloc.get(bid_id)
        t_qty = entry["qty"] if entry else 0.0
        roles = ", ".join(entry["roles"]) if entry else "Not in tentative MSE plan"
        r_qty = rec_by_bid.get(bid_id, 0.0) if tcm_has_sec7 else 0.0
        diff_pct = (b["tur"] / eff_l1["tur"] - 1.0) * 100.0
        cats: list[str] = []
        if b["mse_verified"]:
            cats.append(f"MSE ({b['qr_type'] or 'PDF'})")
        elif b["medium_on_qr"]:
            cats.append("Medium on QR ⚠️")
        else:
            cats.append("Non-MSE")
        if b["scst_verified"]:
            cats.append("SC/ST ✅")
        if b["women_verified"]:
            cats.append("Women ✅")
        elif b["women_contradicted"]:
            cats.append("Women? (QR=Male ⚠️)")
        if bid_id in cond_rate_bids:
            cats.append("⚠️ Cond. rate/SD-waiver")
        if bid_id in dev_cue_bids:
            cats.append(f"⚠️ {dev_cue_bids[bid_id]}")
        uv_st = uvam_status.get(bid_id, "")
        if uv_st == "Approved":
            cats.append("UVAM Approved")
        elif uv_st == "Developmental":
            cats.append("UVAM Dev (bulk OK · Para 3.3(d))" if dev_bulk_unrestricted else "UVAM Dev (≤20% cap)")
        tcm_cell = f"{r_qty:,.0f}" if tcm_has_sec7 else "—"
        if not tcm_has_sec7:
            st_cell = "Tentative"
        elif r_qty <= 0 and t_qty > 0:
            st_cell = "⚠️ Differs (TCM=0)"
        elif r_qty > 0 and t_qty <= 0:
            st_cell = "⚠️ Added in TCM"
        elif r_qty > 0 and abs(r_qty - t_qty) / npq >= 0.02 and (b["women_verified"] or b["scst_verified"]):
            st_cell = "⚠️ Sub-target diff"
        elif r_qty > 0 and abs(r_qty - t_qty) / npq >= 0.10:
            st_cell = f"⚠️ Qty diff ({r_qty / npq * 100:.0f}% vs {t_qty / npq * 100:.0f}%)"
        else:
            st_cell = "✅ Covered"
        short_nm = b["name"].split("-")[0].strip()[:26]
        out.append(
            f"| {b['rank']} | {short_nm} (`{bid_id}`) | {b['tur']:,.4f} | +{diff_pct:.1f}% | "
            f"{', '.join(cats)} | {roles} | {t_qty:,.0f} | {t_qty / npq * 100:.1f}% | {tcm_cell} | {st_cell} |"
        )

    tcm_tot_cell = f"**{tcm_total:,.0f}** ({tcm_total / npq * 100:.1f}%)" if tcm_has_sec7 else "—"
    breakdown = (
        f"MSE {tent_mse / npq * 100:.1f}% (Women {tent_women / npq * 100:.1f}%, SC/ST {tent_scst / npq * 100:.1f}%), "
        f"Non-MSE {tent_non_mse / npq * 100:.1f}%"
    )
    tcm_breakdown = (
        f"TCM: MSE {tcm_mse / npq * 100:.1f}% (Women {tcm_women / npq * 100:.1f}%, SC/ST {tcm_scst / npq * 100:.1f}%), "
        f"Non-MSE {tcm_non_mse / npq * 100:.1f}%"
        if tcm_has_sec7
        else "—"
    )
    out.append(
        f"| **Total** | **All Allocated Bidders** | — | — | {breakdown} | {tcm_breakdown} | "
        f"**{tent_total:,.0f}** | **{tent_total / npq * 100:.1f}%** | {tcm_tot_cell} | "
        f"{'⚠️ Diff' if diffs else ('✅ Aligned' if tcm_has_sec7 else 'Tentative')} |"
    )
    out.append("")

    for d in diffs:
        out.append(f"- ⚠️ **TCM Difference:** {d}")

    # 7. Developmental-Order Scenario Comparison:
    # (a) Leading L1 gets a documented 20% Developmental Order, remaining 80% split per Para 5.2.2 among bulk bidders
    # (b) Intermediate bidder(s) between Eff. L1 and next bulk-awarded bidder per Para 5.4 (20% of 35% = 7.0% NPQ)
    if has_split_clause and tcm_has_sec7:
        dev_lead = next(
            (
                b
                for b in active
                if 0 < rec_by_bid.get(b["bid_id"], 0.0) <= 0.205 * npq
                and (
                    (b["bid_id"] == eff_l1["bid_id"] and re.search(r"developmental\s+(?:order|quantity)\s+(?:for|of)\s+20\s*%", tc_text, re.I))
                    or (has_uvam_mode and not dev_bulk_unrestricted and uvam_status.get(b["bid_id"]) == "Developmental")
                )
            ),
            None,
        )
        if dev_lead is not None:
            bulk_awarded = [b for b in active if b["bid_id"] != dev_lead["bid_id"] and rec_by_bid.get(b["bid_id"], 0.0) > 0]
            if len(bulk_awarded) >= 2:
                b0, b1 = bulk_awarded[0], bulk_awarded[1]
                d_bulk = (b1["tur"] / b0["tur"] - 1.0) * 100.0
                if d_bulk <= 3.0 + 1e-9:
                    b0_sh, b1_sh, ratio_lbl = 0.60, 0.40, f"60:40 (diff +{d_bulk:.1f}% ≤ 3%)"
                elif d_bulk <= 5.0 + 1e-9:
                    b0_sh, b1_sh, ratio_lbl = 0.65, 0.35, f"65:35 (diff +{d_bulk:.1f}% ≤ 5%)"
                elif d_bulk <= 15.0 + 1e-9:
                    b0_sh, b1_sh, ratio_lbl = 0.65, 0.35, f"≥65:≤35 (diff +{d_bulk:.1f}%)"
                else:
                    b0_sh, b1_sh, ratio_lbl = 1.0, 0.0, f"100:0 (diff +{d_bulk:.1f}% > 15%)"
                dev_q = round(0.20 * npq)
                rem_80 = int(round(npq - dev_q))
                b0_q = round(b0_sh * rem_80)
                b1_q = rem_80 - b0_q
                out.append("")
                out.append(
                    f"#### Scenario Comparison (Developmental `20%` + Remaining `80%` Bulk Split `{ratio_lbl}`)"
                )
                out.append(
                    f"- *If `{dev_lead['rank']} {dev_lead['name'].split('-')[0].strip()[:22]}` is capped at `20%` Developmental Order "
                    f"(`{dev_q:,}`), remaining `80%` (`{rem_80:,}`) splits between bulk-eligible bidders per "
                    "[SR Tender Cond. Part B Para 5.2.2](../_common_docs/SR_Tender_Condition.pdf#page=35) · "
                    "[Para 3.3(c)](../_common_docs/SR_Tender_Condition.pdf#page=29)*"
                )
                out.append("")
                out.append("| Bidder | Role | Formula Qty (20% Dev + 80% Split) | % NPQ | TCM Rec. Qty | Match? |")
                out.append("| :--- | :--- | ---: | ---: | ---: | :--- |")
                for row_b, row_role, row_q in (
                    (dev_lead, "Developmental (20% cap)", dev_q),
                    (b0, f"Bulk L1 ({b0_sh * 100:.0f}% of 80%)", b0_q),
                    (b1, f"Bulk Split ({b1_sh * 100:.0f}% of 80%)", b1_q),
                ):
                    rq = rec_by_bid.get(row_b["bid_id"], 0.0)
                    match_lbl = "✅ Exact" if abs(rq - row_q) <= 1 else f"⚠️ Diff ({rq:,.0f})"
                    out.append(
                        f"| **{row_b['rank']}** {row_b['name'].split('-')[0].strip()[:24]} | {row_role} | "
                        f"{row_q:,} | {row_q / npq * 100:.1f}% | {rq:,.0f} | {match_lbl} |"
                    )
                out.append(
                    f"| **Total** | | **{npq:,.0f}** | **100.0%** | **{tcm_total:,.0f}** | {'✅ Exact' if abs(tcm_total - npq) <= 1 else '⚠️ Diff'} |"
                )
                out.append("")

    if has_split_clause and split_partner and tcm_has_sec7:
        bulk_next = next(
            (b for b in active if b["tur"] > eff_l1["tur"] and rec_by_bid.get(b["bid_id"], 0.0) > 0),
            None,
        )
        intermediates = (
            [b for b in active if eff_l1["tur"] < b["tur"] < bulk_next["tur"] and rec_by_bid.get(b["bid_id"], 0.0) <= 0]
            if bulk_next is not None
            else []
        )
        if intermediates and bulk_next is not None:
            q60 = round(0.60 * npq)
            q65 = round(0.65 * npq)
            q35 = int(round(npq - q65))
            dev_cap = round(0.20 * q35)  # Para 5.4 / RB 99/RS(G)/779/2 Pt.: 20% of 35% balance NPQ = 7.0% of NPQ
            # Allocate dev_cap across intermediate bidders per Para 5.4(a) (price-differential inverse split)
            dev_alloc: list[tuple[dict[str, Any], int]] = []
            if len(intermediates) == 1:
                dev_alloc.append((intermediates[0], dev_cap))
            else:
                d_pair = (intermediates[1]["tur"] / intermediates[0]["tur"] - 1.0) * 100.0
                if d_pair <= 3.0 + 1e-9:
                    r0 = round(0.60 * dev_cap)
                elif d_pair <= 5.0 + 1e-9:
                    r0 = round(0.65 * dev_cap)
                elif d_pair <= 15.0 + 1e-9:
                    r0 = round(0.65 * dev_cap)
                else:
                    r0 = dev_cap
                dev_alloc.append((intermediates[0], r0))
                dev_alloc.append((intermediates[1], dev_cap - r0))
                for extra in intermediates[2:]:
                    dev_alloc.append((extra, 0))

            w_qty = round(0.03 * npq) if women_cands else 0
            s_qty = round(0.04 * npq) if scst_cands else 0
            sub_lbl_parts: list[str] = []
            if women_cands:
                w0 = women_cands[0]
                sub_lbl_parts.append(f"Women 3% = `{w0['rank']} {w0['name'].split('-')[0].strip()[:20]}` (`{w_qty:,}`)")
            if scst_cands:
                s0 = scst_cands[0]
                sub_lbl_parts.append(f"SC/ST 4% = `{s0['rank']} {s0['name'].split('-')[0].strip()[:20]}` (`{s_qty:,}`)")
            sub_tot = w_qty + s_qty
            l1_nm = eff_l1["name"].split("-")[0].strip()[:22]
            bn_nm = bulk_next["name"].split("-")[0].strip()[:22]
            inter_lbl = ", ".join(f"`{b['rank']} {b['name'].split('-')[0].strip()[:20]}`" for b in intermediates)
            bn_diff = (bulk_next["tur"] / eff_l1["tur"] - 1.0) * 100.0
            base_l1_60 = int(q60 if bn_diff <= 3.0 + 1e-9 else q65)
            base_rem_60 = int(round(npq - base_l1_60))
            out.append("")
            out.append(
                f"#### Scenario Comparison (Para 5.4 / RB `99/RS(G)/779/2 Pt.` Developmental Ceiling: `20% of 35% = {dev_cap:,}` nos. / `7.0%` NPQ)"
            )
            out.append(
                f"- *Intermediate bidder(s) between `{eff_l1['rank']} {l1_nm}` and `{bulk_next['rank']} {bn_nm}` (`+{bn_diff:.1f}%`):* "
                f"{inter_lbl}"
                + (f" · Sub-target: {', '.join(sub_lbl_parts)}" if sub_lbl_parts else "")
                + " · Ref: [SR Tender Cond. Part B Para 5.4](../_common_docs/SR_Tender_Condition.pdf#page=35) · "
                "[RB `2021/RS(G)/779/21` dt. 30.08.2023](../_common_docs/circular_pdfs/RB_2021_RS_G_779_21_7a8a3afd.pdf)"
                " *(ensure sufficient qty for effective trials)*"
            )
            out.append("")
            out.append("| Bidder | Role | A: Passed Over (no sub-target) | A: Passed Over (+ sub-target) | B: Dev Order 60:40 (+ sub-target) | B: Dev Order 65:35 literal (+ sub-target) |")
            out.append("| :--- | :--- | ---: | ---: | ---: | ---: |")
            out.append(
                f"| **{eff_l1['rank']}** {l1_nm} | Eff. L1 (Bulk) | {base_l1_60:,} ({base_l1_60 / npq * 100:.1f}%) | "
                f"{base_l1_60:,} ({base_l1_60 / npq * 100:.1f}%) | {base_l1_60:,} ({base_l1_60 / npq * 100:.1f}%) | {q65:,} ({q65 / npq * 100:.1f}%) |"
            )
            for ib, iqty in dev_alloc:
                inm = ib["name"].split("-")[0].strip()[:22]
                out.append(
                    f"| **{ib['rank']}** {inm} | Developmental (≤7% pool) | 0 (0.0%) | 0 (0.0%) | "
                    f"{iqty:,} ({iqty / npq * 100:.1f}%) | {iqty:,} ({iqty / npq * 100:.1f}%) |"
                )
            bal_b60 = max(0, base_rem_60 - dev_cap - sub_tot)
            bal_b65 = max(0, q35 - dev_cap - sub_tot)
            bal_asub = max(0, base_rem_60 - sub_tot)
            out.append(
                f"| **{bulk_next['rank']}** {bn_nm} | Balance Bulk | {base_rem_60:,} ({base_rem_60 / npq * 100:.1f}%) | "
                f"{bal_asub:,} ({bal_asub / npq * 100:.1f}%) | "
                f"{bal_b60:,} ({bal_b60 / npq * 100:.1f}%) | "
                f"{bal_b65:,} ({bal_b65 / npq * 100:.1f}%) |"
            )
            if women_cands:
                w0 = women_cands[0]
                out.append(
                    f"| **{w0['rank']}** {w0['name'].split('-')[0].strip()[:22]} | Women MSE (3%) | 0 (0.0%) | "
                    f"{w_qty:,} ({w_qty / npq * 100:.1f}%) | {w_qty:,} ({w_qty / npq * 100:.1f}%) | {w_qty:,} ({w_qty / npq * 100:.1f}%) |"
                )
            if scst_cands:
                s0 = scst_cands[0]
                out.append(
                    f"| **{s0['rank']}** {s0['name'].split('-')[0].strip()[:22]} | SC/ST MSE (4%) | 0 (0.0%) | "
                    f"{s_qty:,} ({s_qty / npq * 100:.1f}%) | {s_qty:,} ({s_qty / npq * 100:.1f}%) | {s_qty:,} ({s_qty / npq * 100:.1f}%) |"
                )
            out.append(
                f"| **Total** | | **{npq:,.0f}** (100.0%) | **{npq:,.0f}** (100.0%) | **{npq:,.0f}** (100.0%) | **{npq:,.0f}** (100.0%) |"
            )
            out.append("")

    return out


def _check_tcm_header_and_quantities(tc_text: str, fin_text: str) -> list[str]:
    out: list[str] = []
    m_ver = re.search(r"Current Status\s+([^\t\n]+)\s+Version\s*:\s*(\d+)", tc_text)
    if m_ver:
        out.append(f"- **TCM Status**: `{m_ver.group(1).strip()}`, Version `{m_ver.group(2)}`")
    m_noting = re.search(r"Latest Notings\s*\n([^\n]+)", tc_text)
    if m_noting:
        out.append(f"- **Latest Noting**: `{m_noting.group(1).strip()[:160]}`")

    m_est = re.search(r"Estimated value \(Rs\.\)\s+(\d[\d,]*)", tc_text)
    if m_est:
        est_val = int(_parse_num(m_est.group(1)))
        out.append(f"- **S.N.4 Estimated Value**: `Rs. {est_val:,}`")
    m_cese_est = re.search(r"estimated value.*?corrected as\s*Rs\.?\s*([\d,]+)\s*\(([^)]+)\)", tc_text, re.I)
    if m_cese_est:
        out.append(f"- **Revised/Corrected Estimate Note**: `Rs. {m_cese_est.group(1)}` (`{m_cese_est.group(2)}`)")

    # Sum consignee quantities from Section 3.1 ("...[Qty: X.XX Numbers]")
    qtys = [_parse_num(x) for x in re.findall(r"\[Qty:\s*([\d,]+(?:\.\d+)?)\s*Numbers\]", tc_text)]
    m_fin_qty = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,]+(?:\.\d+)?)", fin_text)
    fin_qty = _parse_num(m_fin_qty.group(1)) if m_fin_qty else None
    if qtys:
        total_q = round(sum(qtys), 2)
        status = "MATCH" if (fin_qty is None or abs(total_q - fin_qty) < 0.01) else f"MISMATCH (FinTab={fin_qty})"
        out.append(f"- **Consignee Qty Sum ({len(qtys)} consignees)**: `{total_q}` nos. — **{status}**")

    m_split = re.search(r"entire tender quantity of\s*(\d+)\s*nos\.\s*\(stock-(\d+)\s*nos\.\s*and\s*NS-(\d+)\s*nos\.\)", tc_text, re.I)
    if m_split:
        t, s, ns = int(m_split.group(1)), int(m_split.group(2)), int(m_split.group(3))
        ok = "MATCH" if s + ns == t else "MISMATCH"
        out.append(f"- **Stock/NS Split**: Total `{t}` = Stock `{s}` + NS `{ns}` — **{ok}**")

    m_opt = re.search(
        r"supplied\s+only\s+(\d+)\s+nos\.\s+so\s+far.*?quantity\s+of\s+(\d+)\s+nos\.",
        tc_text,
        re.I | re.S,
    )
    if m_opt:
        sup, ord_q = int(m_opt.group(1)), int(m_opt.group(2))
        pct = round(sup / ord_q * 100.0, 1) if ord_q else 0.0
        flag = (
            " **⚠️ Stated in TCM — Verify against eOffice SPS / History Sheet by human review (delivery <50%)**"
            if pct < 50.0
            else " *(stated in TCM — verify against eOffice SPS)*"
        )
        out.append(f"- **30% Option Clause on Prior PO (TCM statement)**: `{sup}/{ord_q}` nos. supplied (`{pct}%`){flag}")

    # Net Procurement Qty subtraction check: Revised/Gross Req - Option Clause Qty = NPQ
    m_npq = re.search(
        r"(?:Revised|Total|Gross)\s+requirement[^\n=]{0,80}=\s*([\d,]+)\s*Nos?\.?"
        r"[\s\S]{0,120}?option\s+clause\s+(?:quantity|qty)[^\n=]{0,40}=\s*([\d,]+)\s*Nos?\.?"
        r"[\s\S]{0,120}?Net\s+Procurement\s+Qt(?:y|uantity)[^\n=]{0,40}=\s*([\d,]+)\s*Nos?\.?",
        tc_text,
        re.I,
    )
    if m_npq:
        gross_q = int(_parse_num(m_npq.group(1)))
        opt_q = int(_parse_num(m_npq.group(2)))
        npq_q = int(_parse_num(m_npq.group(3)))
        calc_npq = gross_q - opt_q
        npq_sts = "**MATCH**" if calc_npq == npq_q else f"**⚠️ MISMATCH** (calc `{calc_npq:,}`)"
        out.append(
            f"- **NPQ Deduction Math**: Gross `{gross_q:,}` − Option `{opt_q:,}` = Stated NPQ `{npq_q:,}` nos. — {npq_sts}"
        )

    # Rate Contract validity end-date consistency (TCM narrative vs Section 8.0 Completion date)
    rc_dates = sorted(set(re.findall(r"Validity\s+of\s+Rate\s+Contract[^\n]{0,60}?till\s+(\d{2}/\d{2}/20\d{2})", tc_text, re.I)))
    s8_dates = sorted(set(re.findall(r"Completion\s*:\s*On\s+or\s+Before\s+(\d{2}/\d{2}/20\d{2})", tc_text, re.I)))
    if rc_dates:
        if s8_dates and set(rc_dates) != set(s8_dates):
            out.append(
                f"- **Rate Contract Validity Date**: **⚠️ MISMATCH** — TCM states `{', '.join(rc_dates)}` vs Sec 8.0 Completion `{', '.join(s8_dates)}`"
            )
        else:
            out.append(
                f"- **Rate Contract Validity Date**: `{'/'.join(rc_dates)}`"
                + (" (**MATCH** with Sec 8.0)" if s8_dates else "")
            )

    return out


def _check_tcm_section8_draft_po(root: Path, tc_text: str, nit_text: str, fin_text: str = "") -> list[str]:
    """Check Section 8.0 (Draft PO / LOA Terms) in TCM for internal conflicts and contract-drafting risks."""
    if not tc_text:
        return []
    m_s8 = re.search(r"(?:^|\n)\s*8\.0\b.*$", tc_text, re.S)
    if not m_s8:
        return []
    sec8 = m_s8.group(0)
    pre_s8 = tc_text[: m_s8.start()]
    blocks = list(re.finditer(r"([^\n]{3,80}?)\s*-\s*\[Bid\s*Id\s*:\s*(\d+)\](.*?)(?=[^\n]{3,80}?\s*-\s*\[Bid\s*Id\s*:|\Z)", sec8, re.S | re.I))
    if not blocks:
        return []

    issues: list[str] = []
    tot_s8_qty = 0.0
    has_insp_any = any(re.search(r"Place\s+of\s+Insp\b", b.group(3), re.I) for b in blocks)
    for m_b in blocks:
        firm_hdr = m_b.group(1).strip()
        bid_id = m_b.group(2)
        blk = m_b.group(3)
        core_words = [w for w in re.findall(r"[A-Za-z0-9]{2,}", firm_hdr) if w.lower() not in ("m/s", "ms", "ltd", "pvt")][:2]
        firm_tok = r"\s+".join(re.escape(w) for w in core_words) if len(core_words) >= 2 else re.escape(bid_id)
        if re.search(r"\[Non-Severable\]", blk, re.I) and re.search(r"(?<!non[-\s])(?<!non)\bseverable\s+contract", blk, re.I):
            issues.append(f"`{bid_id}`: Severable vs Non-Severable conflict (`[Non-Severable]` header vs `severable contract` in Delivery Schedule)")
        if re.search(r"Warranty\s*Period\b.{0,120}?Not\s*Specified", blk, re.I | re.S) and re.search(r"Warranty\s*Clause\b[^\n]*(?:300\s*GMT|months?|years?)", blk, re.I):
            issues.append(f"`{bid_id}`: Warranty Period=`Not Specified` conflicts with Warranty Clause")
        if has_insp_any and not re.search(r"Place\s+of\s+Insp\b", blk, re.I):
            issues.append(f"`{bid_id}`: Place of Insp. missing in Section 8.0 Draft PO/Counter-Offer")
        if re.search(r"Security\s*Money\b[^\n]*exempt", blk, re.I):
            m_p5 = re.search(rf"(?:Discussion\s+of\s+offer\s+from|Offer\s+of)\s+M/s\.?[^\n]*{firm_tok}.*?(?=\n\s*5\.\d+|\n\s*6\.0|\Z)", pre_s8, re.I | re.S)
            p5_blk = m_p5.group(0) if m_p5 else ""
            sd_poor = bool(
                (p5_blk and re.search(r"poor[\s-]+perform|unsatisfactory\s+performance|considered\s+only\s+for\s+50%|restrict(?:ed|ing)\s+[^\n.]*50%", p5_blk, re.I))
                or re.search(rf"{firm_tok}[^\n.]*(?:poor[\s-]+perform|unsatisfactory\s+performance|considered\s+only\s+for\s+50%|restrict(?:ed|ing)\s+[^\n.]*50%)", pre_s8, re.I)
            )
            if sd_poor:
                issues.append(f"`{bid_id}`: Exempted from Security Money despite poor-performance / 50% quantity restriction in TCM — Finance review required")
        m_q = re.search(r"([\d,]+(?:\.\d+)?)\s*Numbers", blk, re.I)
        if m_q:
            q_val = _parse_num(m_q.group(1))
            tot_s8_qty += q_val
            m_pv = re.search(r"Purchase\s*Value\s*[:|\t]?\s*Rs\.?\s*([\d,]+\.\d{2})", blk, re.I)
            basic_hits = re.findall(r"Basic\s*Rate-\s*Rs\.?\s*([\d,.]+)", blk, re.I)
            # Single-line or multi-line Purchase Value verification
            if m_pv and len(basic_hits) == 1:
                pv_val = _parse_num(m_pv.group(1))
                calc_pv, ok = _calc_po_line_item_total(blk, qty=q_val)
                if ok and abs(calc_pv - pv_val) > max(5.0, 0.001 * pv_val):
                    issues.append(f"`{bid_id}`: Purchase Value `{pv_val:,.2f}` != calc `{calc_pv:,.2f}`")
            elif m_pv and len(basic_hits) > 1:
                pv_val = _parse_num(m_pv.group(1))
                items_blk = blk[: m_pv.start()]
                item_hdrs = list(re.finditer(r"(?:^|\n)\s*[A-Z0-9]{6,14}\s*-\s*\[", items_blk))
                if item_hdrs:
                    sum_pv = 0.0
                    opt_pv = 0.0
                    parsed_cnt = 0
                    for ii, im in enumerate(item_hdrs):
                        i_end = item_hdrs[ii + 1].start() if ii + 1 < len(item_hdrs) else len(items_blk)
                        seg = items_blk[im.start() : i_end]
                        m_iq = re.search(r"\t([\d,]+(?:\.\d+)?)\s*(?:Numbers|Set|Nos\.?|Metres?|Kgs?)\b", seg, re.I)
                        iq = _parse_num(m_iq.group(1)) if m_iq else 1.0
                        ltot, ok = _calc_po_line_item_total(seg, qty=iq)
                        if ok:
                            parsed_cnt += 1
                            sum_pv += ltot
                            if re.search(r"optional\s+accessor|consumables\s+as\s+per", seg, re.I):
                                opt_pv += ltot
                    if parsed_cnt > 1:
                        if abs(sum_pv - pv_val) > max(10.0, 0.001 * pv_val):
                            issues.append(
                                f"`{bid_id}`: Multi-line Purchase Value `{pv_val:,.2f}` != sum of `{parsed_cnt}` items `{sum_pv:,.2f}`"
                            )
                        elif opt_pv > 0.25 * pv_val:
                            issues.append(
                                f"`{bid_id}`: PO Purchase Value `{pv_val:,.2f}` includes Optional Spares/Consumables `{opt_pv:,.2f}` ({opt_pv / pv_val * 100:.1f}% of PO — verify optional items are excluded from firm commitment)"
                            )

    # MII > Rs. 10 Cr: verify Section 8.0 Draft PO / LOA mandates CA/Cost Accountant LCC at supply / 21 days
    est_contract_val = 0.0
    m_tval = re.search(r"Total\s+value\s*\|\s*([\d,]+(?:\.\d+)?)", fin_text or "", re.I)
    if m_tval:
        est_contract_val = _parse_num(m_tval.group(1))
    if est_contract_val <= 0:
        m_est_v = re.search(r"Estimated\s+value\s*\(Rs\.?\)\s*([\d,]+(?:\.\d+)?)", tc_text, re.I)
        if m_est_v:
            est_contract_val = _parse_num(m_est_v.group(1))
    if est_contract_val > 100_000_000:
        has_lcc_clause = bool(
            re.search(
                r"local\s+content[\s\S]{0,180}?(?:chartered\s+accountant|cost\s+accountant|auditor|ca\s+cert)"
                r"|(?:chartered\s+accountant|cost\s+accountant|auditor)[\s\S]{0,180}?local\s+content",
                sec8,
                re.I,
            )
        )
        if not has_lcc_clause:
            issues.append(
                f"MII > Rs. 10 Cr (`Rs. {est_contract_val:,.0f}`): Mandatory CA/Cost Accountant Local Content Certificate clause (Clause 16.1(c), within 21 days / at supply) not cited in Section 8.0"
            )

    # Governance clause checks in Section 8.0 (Madras HC jurisdiction, LD, GST anti-profiteering/ITC, M&P Warranty BG)
    is_sr_tender = bool(re.search(r"SOUTHERN\s+RLY|SOUTHERN\s+RAILWAY|\bSR\b", f"{nit_text or ''}\n{tc_text[:1500]}", re.I))
    if is_sr_tender and not re.search(r"High\s+Court\s+of\s+Madras|Chennai", sec8, re.I):
        issues.append("Governance: Madras High Court / Chennai jurisdiction clause not found in Section 8.0")
    if not re.search(r"liquidated\s+damages|0\.5%|\bLD\b", sec8, re.I):
        issues.append("Governance: Liquidated Damages (LD) clause not cited in Section 8.0")
    if not re.search(r"input\s+tax\s+credit|anti[- ]?profiteer|\bITC\b", sec8, re.I):
        issues.append("Governance: GST anti-profiteering / ITC pass-through clause not cited in Section 8.0")
    is_mp_camc = bool(re.search(r"AMC\s+Rate\s+Year\s*1|CAMC|Concomitant\s+accessories", f"{fin_text or ''}\n{sec8}", re.I))
    if is_mp_camc:
        if not re.search(r"(?:5|10)\s*%\s*Warranty\s+Bank\s+Guarantee", sec8, re.I):
            issues.append("M&P: 5%/10% Warranty Bank Guarantee not cited in Section 8.0")
        if not re.search(r"Proving\s+Test\s+Certificate|Annexure\s*[- ]?L", sec8, re.I):
            issues.append("M&P: Proving Test Certificate (Annexure L) not cited in Section 8.0")

    if issues:
        lines_out = [f"- **TCM Section 8.0 (Draft PO / LOA Terms)**: **⚠️ {len(issues)} DRAFTING RISK(S)** (checked `{len(blocks)}` vendor blocks, total Qty `{tot_s8_qty:,.0f}`)"]
        for iss in issues[:15]:
            lines_out.append(f"  - {iss}")
        return lines_out
    return [f"- **TCM Section 8.0 (Draft PO / LOA Terms)**: **PASS** — `{len(blocks)}` vendor blocks checked (total Qty `{tot_s8_qty:,.0f}`)"]


def _verify_tcm_folio_references(root: Path, tc_text: str, eo_text: str) -> list[str]:
    """Verify every F/... folio & date reference in TCM against eOffice TOC and correspondence PDF."""
    corr_pdf = _find_eoffice_correspondence_pdf(root)
    if not tc_text or not eo_text or not corr_pdf or not corr_pdf.is_file():
        return []

    cdoc = pymupdf.open(corr_pdf)
    try:
        n_pages = len(cdoc)
        has_cov = 1 if (n_pages > 1 and "File No." in (cdoc[0].get_text("text") or "")) else 0
    finally:
        cdoc.close()

    toc: list[tuple[int, int, str, str]] = []
    for ln in eo_text.splitlines():
        m = re.match(r"^\s*[EP]\s+([^\t\s]+)\s+(.+?)\s+(\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M)\s+(\d+)(?:-(\d+))?\b", ln)
        if m:
            s, e = int(m.group(4)), int(m.group(5) or m.group(4))
            toc.append((s, e, re.sub(r"\s+", " ", m.group(2)).strip(), m.group(3)))
    if not toc:
        return []

    seen: set[tuple[int, int, str]] = set()
    total_refs = 0
    matched_refs = 0
    out_of_range: list[str] = []
    irrelevant: list[str] = []
    unconfirmed: list[tuple[str, str]] = []
    stale_notes: list[str] = []

    stop_words = {
        "the", "and", "for", "with", "that", "this", "from", "have", "has", "been", "submitted",
        "uploaded", "agreed", "abide", "stated", "observed", "noted", "offer", "firm", "tender",
        "dated", "document", "conditions", "clause", "declaration", "certificate", "local",
    }

    cur_section_ctx = ""
    for ln in tc_text.splitlines():
        s_ln = ln.strip()
        if re.match(r"^(?:\d+\.\d+(?:\.\d+)?\s+|Discussion\s+of\s+offer\s+from\s+M/s|Offer\s+of\s+M/s)", s_ln, re.I):
            cur_section_ctx = re.sub(r"\s+", " ", s_ln)[:140]
        for m in re.finditer(r"\bF\s*/\s*(\d{1,5})(?:\s*-\s*(?:F\s*/\s*)?(\d{1,5}))?", ln):
            f1 = int(m.group(1))
            f2 = int(m.group(2)) if m.group(2) else f1
            ctx = re.sub(r"\s+", " ", ln).strip()
            ctx_key = (cur_section_ctx or ctx[:60]).lower()[:60]
            if (f1, f2, ctx_key) in seen:
                continue
            seen.add((f1, f2, ctx_key))
            total_refs += 1
            f_lbl = f"F/{f1}" if f1 == f2 else f"F/{f1}-{f2}"

            if f1 < 1 or f2 < f1 or f1 > n_pages or f2 > n_pages:
                clause_lbl = ctx.split("(")[0].strip()[:60]
                if f2 < f1:
                    out_of_range.append(
                        f"`{f_lbl}` is an inverted page range — cited under `{clause_lbl}`"
                    )
                else:
                    out_of_range.append(
                        f"`{f_lbl}` does not exist (file has `{n_pages}` pp.) — cited under `{clause_lbl}` (likely typo for `F/{str(f1)[:3]}`)"
                    )
                continue

            pg_clamped = min(n_pages, max(1, f1 + has_cov))
            matched_toc = [t for t in toc if t[0] <= f1 <= t[1] or (f1 <= t[0] <= f2)]
            if not matched_toc:
                irrelevant.append(f"[{f_lbl}]({corr_pdf.name}#page={pg_clamped}) not found in eOffice TOC (cited under `{ctx[:55]}`)")
                continue

            subj_all = " ".join(t[2] for t in matched_toc).lower()
            # Relevance check: check firm/PO/key nouns against TOC subject
            ctx_low = (cur_section_ctx + " " + ctx).lower()
            # Map common TCM terms to TOC subjects
            is_relevant = False
            if ("tender schedule" in subj_all or re.search(r"\bnit\b", subj_all)) and any(
                k in ctx_low
                for k in (
                    "payment", "option", "governing", "for ", "public procurement", "land border",
                    "split", "inspection", "failure", "responsiveness", "warranty", "eligibility",
                    "statutory", "pvc", "fall clause", "jurisdiction", "price variation", "allied",
                    "sister", "mse", "local content", "class-i", "delivery", "corrigendum",
                    "special condition", "rate contract", "gst", "bid securing", "make in india",
                    "rdso", "guarantee",
                )
            ):
                is_relevant = True
            elif ("emd" in subj_all and ("tdc" in ctx_low or "emd" in ctx_low)):
                is_relevant = True
            elif ("sps, fin bid, techno bid" in subj_all or "techno commercial" in subj_all or "techno-commercial" in subj_all) and any(
                k in ctx_low for k in ("tabulation", "uvam", "vendor", "emd", "mse", "approved", "bid securing", "validity", "for condition", "payment", "rate", "offer", "l1", "l2")
            ):
                is_relevant = True
            elif (
                ("qws" in subj_all and "quantity" in ctx_low)
                or ("ns indent" in subj_all and "non stock" in ctx_low)
                or ("finance vetting of estimates" in subj_all and (bool(re.search(r"\b[a-z]{2}-\d{4,}", ctx_low)) or "estimate" in ctx_low or "sanction" in ctx_low))
                or ("ca certificate" in subj_all and "local content" in ctx_low)
                or (any(k in subj_all for k in ("rdso vd", "vendor directory", "uvam")) and any(k in ctx_low for k in ("rdso", "uvam", "approved", "developmental", "capacity", "vendor", "allied")))
                or (any(k in subj_all for k in ("udyam", "udin")) and any(k in ctx_low for k in ("udyam", "mse", "udin", "local content", "ca ")))
                or (any(k in subj_all for k in ("clarification", "online letter", "fresh")) and any(k in ctx_low for k in ("clarification", "fresh", "udin", "local content", "letter")))
                or ("vendor performance" in subj_all and any(k in ctx_low for k in ("performance", "supply", "po", "delivery", "offer")))
                or ("pvc" in subj_all and any(k in ctx_low for k in ("pvc", "price variation", "index")))
                or (any(k in subj_all for k in ("cn/ms", "cn/ers", "dy.ce/ts", "cte", "requirement")) and any(k in ctx_low for k in ("requirement", "cn/", "qty", "quantity", "ers", "tvc", "ms", "rate", "freight")))
                or (any(k in subj_all for k in ("lpr", "reference po", "purchase order", "zonal po")) and any(k in ctx_low for k in ("lpr", "rate", "rs.", "po ", "dated", "zonal")))
            ):
                is_relevant = True
            elif any(
                w in subj_all
                for w in re.findall(r"[a-z0-9]{2,}", ctx_low)
                if (len(w) >= 4 or w in {"ers", "tvc", "goc", "ms", "tbm", "pvc", "nit", "lpr", "sr", "ner", "scr", "ncr"})
                and w not in stop_words
            ):
                is_relevant = True
            elif any(k in ctx_low for k in ("uydam", "udyam", "udin", "land border", "local content", "deviations", "technical remarks", "responsiveness")):
                # Individual firm offer sub-pages inside firm's offer TOC range
                if "m/s" in subj_all or "offer" in subj_all:
                    is_relevant = True

            # Date check for explicit PO/indent dates if TOC carries a real date token
            m_po_dt = re.search(r"dated\s*(\d{2})\.(\d{2})\.(\d{2,4})", ctx_low)
            if m_po_dt:
                dd, mm, yy = m_po_dt.group(1), m_po_dt.group(2), m_po_dt.group(3)
                d_tok = f"{dd}{mm}{yy[-2:]}"
                d_dot2 = f"{dd}.{mm}.{yy[-2:]}"
                d_dot4 = f"{dd}.{mm}.20{yy[-2:]}"
                subj_norm = re.sub(r"(\d{2})[-/](\d{2})[-/](\d{2,4})", r"\1.\2.\3", subj_all)
                if _has_valid_date_token(subj_all) and not any(t in subj_norm for t in (d_tok, d_dot2, d_dot4)):
                    irrelevant.append(
                        f"[{f_lbl}]({corr_pdf.name}#page={pg_clamped}) date mismatch: TCM states `{m_po_dt.group(0)}`, eOffice TOC states `{matched_toc[0][2]}`"
                    )
                    continue

            if not is_relevant:
                # A missed keyword match is not evidence of a wrong citation, so keep it apart from errors
                link = f"[{f_lbl}]({corr_pdf.name}#page={pg_clamped})"
                near = " ".join(ln[max(0, m.start() - 60) : m.start()].split())
                unconfirmed.append((link, f"{link} cited after `{near}`; eOffice TOC labels it `{matched_toc[0][2]}`"))
                continue

            matched_refs += 1
            if "history sheet" in subj_all:
                m_hs_dt = re.search(r"(\d{2})(\d{2})(20\d{2})", subj_all)
                if m_hs_dt:
                    cur_hs_d = f"{m_hs_dt.group(3)}{m_hs_dt.group(2)}{m_hs_dt.group(1)}"
                    newer_hs = []
                    for t in toc:
                        if "history sheet" not in t[2].lower():
                            continue
                        m_n_dt = re.search(r"(\d{2})(\d{2})(20\d{2})", t[2])
                        if m_n_dt:
                            cand_d = f"{m_n_dt.group(3)}{m_n_dt.group(2)}{m_n_dt.group(1)}"
                            if cand_d > cur_hs_d:
                                newer_hs.append((cand_d, m_n_dt, t))
                    if newer_hs:
                        _, m_n_dt, (ns, ne, nsubj, _) = max(newer_hs, key=lambda x: x[0])
                        ns_pg = min(n_pages, max(1, ns + has_cov))
                        stale_notes.append(
                            f"TCM cites older `{m_hs_dt.group(1)}.{m_hs_dt.group(2)}.{m_hs_dt.group(3)}` sheet ([{f_lbl}]({corr_pdf.name}#page={pg_clamped})); "
                            f"updated `{m_n_dt.group(1)}.{m_n_dt.group(2)}.{m_n_dt.group(3)}` sheet is at [{nsubj} (F/{ns}-{ne})]({corr_pdf.name}#page={ns_pg})"
                        )

    if not total_refs:
        return []

    issues = len(out_of_range) + len(irrelevant)
    status = f"**⚠️ {issues} ISSUE(S)**" if issues else "**ℹ️ CHECK BY HAND**" if unconfirmed else "**PASS**"
    parts = [f"{status} — `{matched_refs}/{total_refs}` `F/...` citations verified against eOffice TOC & page count"]
    if unconfirmed:
        parts[0] += f", `{len(unconfirmed)}` not auto-confirmed"
    out_lines = [f"- **TCM Folio Linkages & Relevance**: {parts[0]}"]
    if out_of_range:
        for it in out_of_range:
            out_lines.append(f"  - ⚠️ Typo / Missing Folio: {it.lstrip()}")
    if irrelevant:
        for it in irrelevant[:5]:
            out_lines.append(f"  - ⚠️ Relevance / Date Mismatch: {it.lstrip()}")
    if unconfirmed:
        for _, detail in unconfirmed[:5]:
            out_lines.append(f"  - ℹ️ Not auto-confirmed: {detail}")
        if len(unconfirmed) > 5:
            out_lines.append(f"  - ℹ️ Also check: {', '.join(link for link, _ in unconfirmed[5:])}")
    if stale_notes:
        for it in stale_notes:
            out_lines.append(f"  - ℹ️ Newer History Sheet Available: {it.lstrip()}")
    return out_lines



def _pair_pos_with_p0(norm: str, matches: list[re.Match[str]]) -> list[tuple[float, list[tuple[str, str, bool]]]]:
    """Pair each PO with its P0: the equation that follows it, or the previous one if the TCM reuses that rate.

    Returns (p0, [(po_no, context, reused), ...]) groups.
    """
    same_rate = re.compile(r"updated\s+basic\s+rate\s+(?:would|will)\s+(?:also\s+)?be\s+(?:the\s+)?same", re.I)
    groups: list[tuple[float, list[tuple[str, str, bool]]]] = []
    prev_end, prev_p0 = 0, None
    for m in [*matches, None]:
        end = m.start() if m else len(norm)
        hits = list(re.compile(r"\b\d{14}\b").finditer(norm, prev_end, end))
        for i, hit in enumerate(hits):
            seg_end = hits[i + 1].start() if i + 1 < len(hits) else end
            if prev_p0 is not None and same_rate.search(norm, hit.end(), seg_end):
                ctx = norm[max(prev_end, hit.start() - 300) : seg_end]
                groups.append((prev_p0, [(hit.group(0), ctx, True)]))
            elif m is not None and i == len(hits) - 1 and end - hit.start() <= 2500:
                ctx = norm[max(prev_end, m.start() - 2500) : m.start() + 300]
                groups.append((float(m.group(1)), [(hit.group(0), ctx, False)]))
        if m is not None:
            prev_end, prev_p0 = m.end(), float(m.group(1))
    return groups


def _check_tcm_pvc_updation_math(tc_text: str, fin_text: str, tender_dir: Path | None = None) -> list[str]:
    """Deterministically verify Section 6.2 PVC updation equations and comparison % in TCM."""
    has_eq_hdr = bool(tc_text and re.search(r"P1\s*=|UPDATION\s+OF.*BASIC", tc_text, re.I))
    has_lag_ref = bool(tc_text and re.search(r"index\s+as\s+on\s+[A-Za-z]{3,9}[.,]?\s+20\d{2}\s*\(\s*1\s*month\s+prior\s+to", tc_text, re.I))
    if not tc_text or (not has_eq_hdr and not has_lag_ref):
        return []

    norm = re.sub(r"\s+", " ", tc_text)
    eq_pat = re.compile(r"P1\s*=\s*\(?([\d.]+)\s*/\s*100\)?\s*[xX×]\s*\[([^\]]+)\]")
    matches = list(eq_pat.finditer(norm))
    if not matches and not has_lag_ref:
        return []

    mismatches: list[str] = []
    eq_meta_by_p0: dict[float, dict[str, Any]] = {}
    checked = 0
    for m in matches:
        p0 = float(m.group(1))
        body = m.group(2)
        m_fix = re.match(r"^\s*([\d.]+)\s*\+", body)
        if not m_fix:
            continue
        fixed = float(m_fix.group(1))
        terms = re.findall(r"\(\s*([\d.]+)\s*[xX×]\s*([\d.]+)\s*/\s*([\d.]+)\s*\)", body)
        if not terms:
            continue
        checked += 1
        w_sum = fixed + sum(float(w) for w, _, _ in terms)
        if abs(w_sum - 100.0) > 0.05:
            mismatches.append(f"P0={p0}: weight sum `{w_sum:.2f}` != `100`")
        eq_ctx = norm[max(0, m.start() - 600) : min(len(norm), m.end() + 400)]
        m_by = re.search(r"\b(2011-12|2022-23)\b", eq_ctx)
        eq_meta_by_p0.setdefault(
            p0,
            {
                "fixed_weight": fixed,
                "variable_weights": sorted(float(w) for w, _, _ in terms),
                "base_year": m_by.group(1) if m_by else None,
            },
        )
        factor = fixed + sum(float(w) * (float(n) / float(d)) for w, n, d in terms if float(d) > 0)
        calc_p1 = (p0 / 100.0) * factor
        tail = norm[m.end() : m.end() + 450]
        m_st = re.search(
            r"(?:P1\s*=\s*(?:[\d.]+\s*[xX×]\s*[\d.]+\s*=\s*)?|BASIC\s*RATE\s*(?:IS|Rs\.?)\s*)([\d.]+)(?!\s*[xX×*/+\[])",
            tail,
            re.I,
        )
        if m_st:
            stated_p1 = float(m_st.group(1))
            if abs(calc_p1 - stated_p1) > 0.02:
                mismatches.append(f"P0={p0}: calc P1 `{calc_p1:.4f}` != stated `{stated_p1:.4f}`")

    # Check comparison table % rows: Updated Basic/Freight/GST/AIC ... Lower/Higher by Rs. X i.e. Y% LOWER/HIGHER
    comp_rows = 0
    comp_higher_pcts: list[float] = []
    comp_dirs: list[str] = []
    m_comp_hdr = re.search(r"COMPARI?AS?ION\s+TABULATION", norm, re.I)
    comp_blk = norm[m_comp_hdr.start() :] if m_comp_hdr else norm
    m_pres = re.search(r"AIC\s*Rs\.?\s*([\d,]+(?:\.\d+)?)\s*(?:Lower|Higher)\s+by", comp_blk, re.I)
    present_aic = _parse_num(m_pres.group(1)) if m_pres else 0.0
    for m_c in re.finditer(
        r"UPDD?ATED\s+BASIC\s+RATE\s*RS\.?\s*([\d,]+(?:\.\d+)?)\s+FREIGHT\s*(?:Rs\.?\s*([\d,]+(?:\.\d+)?)|NIL)\s+GST\s*([\d.]+)%\s+(?:AIC|ALL\s*IN\s*COST)\s*Rs\.?\s*([\d,]+(?:\.\d+)?).*?(Lower|Higher)\s+by\s*(?:Rs\.?)?\s*([\d,]+(?:\.\d+)?)\s*i\.e\.?\s*([\d,]+(?:\.\d+)?)\s*%\s*(LOWER|HIGHER)",
        comp_blk,
        re.I,
    ):
        comp_rows += 1
        upd_basic = _parse_num(m_c.group(1))
        freight = _parse_num(m_c.group(2)) if m_c.group(2) else 0.0
        gst = float(m_c.group(3))
        upd_aic = _parse_num(m_c.group(4))
        dir_lbl = m_c.group(5).upper()
        stated_diff_rs = _parse_num(m_c.group(6))
        stated_pct = _parse_num(m_c.group(7))
        dir_lbl2 = m_c.group(8).upper()
        calc_uaic = (upd_basic + freight) * (1.0 + gst / 100.0)
        if abs(calc_uaic - upd_aic) > 0.05:
            mismatches.append(f"PVC table Updated AIC: calc `{calc_uaic:.4f}` != stated `{upd_aic:.4f}`")
        if present_aic > 0 and upd_aic > 0:
            diff_rs = abs(present_aic - upd_aic)
            if abs(diff_rs - stated_diff_rs) > 0.05:
                mismatches.append(f"PVC table diff Rs.: calc `{diff_rs:.4f}` != stated `{stated_diff_rs:.4f}`")
            calc_pct = diff_rs / upd_aic * 100.0
            if abs(calc_pct - stated_pct) > 0.05:
                mismatches.append(f"PVC table %: calc `{calc_pct:.2f}%` != stated `{stated_pct:.2f}%`")
            expected_dir = "LOWER" if present_aic < upd_aic else "HIGHER"
            if dir_lbl != dir_lbl2 or dir_lbl != expected_dir:
                mismatches.append(f"PVC table direction: `{dir_lbl}`/`{dir_lbl2}` != `{expected_dir}`")
            comp_dirs.append(expected_dir)
            if expected_dir == "HIGHER":
                comp_higher_pcts.append(calc_pct)

    po_checked = 0
    po_formula_checked = 0
    po_total = 0
    po_open_dates: dict[str, str] = {}
    if tender_dir is not None:
        from tender_audit import ireps_po

        seen_pos: set[str] = set()
        for p0, paired in _pair_pos_with_p0(norm, matches):
            for po_no, ctx_pre, reused in paired:
                if po_no in seen_pos:
                    continue
                seen_pos.add(po_no)
                po_total += 1
                m_rly = re.search(r"\b(SR|NER|SCR|WR|CR|ER|NR|NFR|SER|ECOR|ECR|NCR|NWR|SECR|SWR|WCR)\b", ctx_pre)
                rly = m_rly.group(1) if m_rly else None
                m_dt = re.search(rf"{po_no}[^\d]{{0,15}}(?:dt\.?|dated)\s*([0-9A-Za-z.-]+)", ctx_pre, re.I)
                po_dt = m_dt.group(1).strip(".") if m_dt else None
                try:
                    res = ireps_po.download_po_pdf(po_no, cache_dir=tender_dir / "_ireps_po_cache", rly_code=rly, po_date=po_dt)
                    if res["status"] in ("downloaded", "cached") and res["path"]:
                        parsed_po = ireps_po.parse_po_pdf_rates(res["path"])
                        po_checked += 1
                        if parsed_po.get("basic_rate") is not None and abs(parsed_po["basic_rate"] - p0) > 0.02:
                            mismatches.append(
                                f"PO `{po_no}`: PDF Basic `{parsed_po['basic_rate']}` (Fr `{parsed_po.get('freight')}`, AIC `{parsed_po.get('all_in_rate')}`) != TCM P0 `{p0}`"
                                + (" (TCM reuses the previous PO's updated rate)" if reused else "")
                            )
                        if parsed_po.get("tender_no") and parsed_po.get("tender_open_date"):
                            po_open_dates[parsed_po["tender_no"]] = parsed_po["tender_open_date"]
                        # Cross-check PO PDF's embedded PVC clause/formula against TCM equation
                        po_pvc = parsed_po.get("pvc") or {}
                        tcm_meta = eq_meta_by_p0.get(p0)
                        if po_pvc.get("pvc_applicable") is False:
                            mismatches.append(f"PO `{po_no}`: PO PDF states `PVC : NOT APPLICABLE` but TCM updates it via PVC")
                        elif po_pvc.get("variable_weights") and tcm_meta:
                            po_formula_checked += 1
                            po_fix = po_pvc.get("fixed_weight")
                            po_vw = sorted(float(x) for x in po_pvc["variable_weights"])
                            tcm_fix = tcm_meta["fixed_weight"]
                            tcm_vw = tcm_meta["variable_weights"]
                            fix_diff = po_fix is not None and abs(po_fix - tcm_fix) > 0.05
                            vw_diff = len(po_vw) != len(tcm_vw) or any(abs(a - b) > 0.05 for a, b in zip(po_vw, tcm_vw, strict=True))
                            if fix_diff or vw_diff:
                                mismatches.append(
                                    f"PO `{po_no}`: PDF PVC weights `[{po_fix}, {po_vw}]` != TCM weights `[{tcm_fix}, {tcm_vw}]`"
                                )
                            if po_pvc.get("base_year") and tcm_meta.get("base_year") and po_pvc["base_year"] != tcm_meta["base_year"]:
                                mismatches.append(
                                    f"PO `{po_no}`: PDF PVC base year `{po_pvc['base_year']}` != TCM `{tcm_meta['base_year']}`"
                                )
                        # Check any Modification Advices cited in TCM context scoped to this PO
                        ma_ids = _extract_ma_ids_for_po(ctx_pre, po_no)
                        for raw_ma in ma_ids:
                            ma_res = ireps_po.download_ma_pdf(
                                po_no,
                                raw_ma,
                                cache_dir=tender_dir / "_ireps_po_cache",
                                year=res.get("year"),
                                rly_code=res.get("rly_code") or rly,
                                po_date=po_dt,
                            )
                            if ma_res.get("status") in ("downloaded", "cached"):
                                ma_txt = ma_res.get("text", "")
                                m_ma_rate = re.search(r"(?:Basic\s*Rate|Unit\s*Rate|Revised\s*Rate)[^\d]{0,20}Rs\.?\s*([\d,]+(?:\.\d+)?)", ma_txt, re.I)
                                if m_ma_rate:
                                    ma_rate = float(m_ma_rate.group(1).replace(",", ""))
                                    if abs(ma_rate - p0) > 0.02:
                                        mismatches.append(
                                            f"PO `{po_no}` MA `{ma_res['ma_id']}`: amended rate `{ma_rate}` != TCM P0 `{p0}`"
                                        )
                                if _ma_amends_pvc(ma_txt):
                                    mismatches.append(
                                        f"PO `{po_no}` MA `{ma_res['ma_id']}` amends PVC terms (review PVC impact)"
                                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    _logger.warning("PO PDF check failed for %s: %s", po_no, exc)

    # Check reference tender opening date consistency
    ref_dates: dict[str, set[str]] = {}
    for m_rd in re.finditer(r"\b([0-9]{7,8}[A-Z]?)\b[^\n]{0,40}?opened\s+on\s+(\d{2})[./](\d{2})[./](\d{2,4})", tc_text, re.I):
        tno = m_rd.group(1)
        yy = m_rd.group(4)
        yr = yy if len(yy) == 4 else f"20{yy}"
        dt_norm = f"{m_rd.group(2)}/{m_rd.group(3)}/{yr}"
        ref_dates.setdefault(tno, set()).add(dt_norm)
    for tno, dts in ref_dates.items():
        if len(dts) > 1:
            po_conf = f" (PO PDF confirms `{po_open_dates[tno]}`)" if tno in po_open_dates else ""
            mismatches.append(f"Ref tender `{tno}` cited with conflicting opening dates: {', '.join(sorted(dts))}{po_conf}")

    # Verify "index as on <Mon> <YYYY> (1 Month Prior to ... <date>)" lag arithmetic
    _mon_map = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }
    for m_lag in re.finditer(
        r"index\s+as\s+on\s+([A-Za-z]{3,9})[.,]?\s+(20\d{2})\s*\(\s*1\s*month\s+prior\s+to[^)\d]{0,40}?(\d{2})[./-](\d{2})[./-](20\d{2}|\d{2})",
        tc_text,
        re.I,
    ):
        idx_mon = _mon_map.get(m_lag.group(1)[:3].lower())
        idx_yr = int(m_lag.group(2))
        ref_mon = int(m_lag.group(4))
        ref_yr = int(m_lag.group(5)) if len(m_lag.group(5)) == 4 else 2000 + int(m_lag.group(5))
        if idx_mon:
            exp_yr, exp_mon = (ref_yr - 1, 12) if ref_mon == 1 else (ref_yr, ref_mon - 1)
            if (idx_yr, idx_mon) != (exp_yr, exp_mon):
                mismatches.append(
                    f"PVC index lag mismatch: cites `{m_lag.group(1)} {idx_yr}` for 1 month prior to `{m_lag.group(3)}/{m_lag.group(4)}/{ref_yr}` (expected `{exp_mon:02d}/{exp_yr}`)"
                )

    # Discharge / rate-unreasonableness alert when ALL updated reference rates are >25% below L1
    if comp_dirs and len(comp_higher_pcts) == len(comp_dirs) and min(comp_higher_pcts) > 25.0:
        mismatches.append(
            f"All `{len(comp_higher_pcts)}` PVC-updated reference rates are >25% lower than L1 (`+{min(comp_higher_pcts):.2f}%` to `+{max(comp_higher_pcts):.2f}%`) — assess negotiation/discharge justification"
        )

    # Verify labeled WPI / CPI-IW index values against offline-cached pvc_indices.json (when populated)
    idx_checked = 0
    if tender_dir is not None:
        from tender_audit.pvc_indices import verify_tcm_indices_against_cache

        idx_checked, idx_mm = verify_tcm_indices_against_cache(tc_text, tender_dir)
        mismatches.extend(idx_mm)

    if not checked and not idx_checked and not mismatches:
        return []
    parts_lbl = [f"`{checked}` eqs"]
    if comp_rows:
        parts_lbl.append(f"`{comp_rows}` comparison row(s)")
    if po_total:
        parts_lbl.append(f"`{po_checked}/{po_total}` PO PDFs verified")
    if po_formula_checked:
        parts_lbl.append(f"`{po_formula_checked}` PO formula(s) checked")
    if idx_checked:
        parts_lbl.append(f"`{idx_checked}` index value(s) checked")
    lbl_str = ", ".join(parts_lbl)
    if mismatches:
        lines_out = [f"- **TCM Section 6.2 PVC Updation Math**: **⚠️ {len(mismatches)} ISSUE(S)** ({lbl_str})"]
        for mm in mismatches[:4]:
            lines_out.append(f"  - {mm}")
        return lines_out
    return [f"- **TCM Section 6.2 PVC Updation Math**: **PASS — Verified `{checked}/{checked}` PVC updation equation(s)** ({lbl_str})"]


def _check_tcm_bid_capacity(nit_text: str, tech_md: str, tc_text: str) -> list[str]:
    """NIT-gated Bid Capacity check (applies only when NIT specifies a bid capacity clause, e.g. ERC clips)."""
    gate_src = f"{_clean_nit_text(nit_text) if nit_text else ''}\n{tech_md or ''}"
    if not re.search(r"available\s+bid\s+capacity|bid\s+capacity\s+calculation|X\s*[*×x]\s*1\.25\s*-\s*Y", gate_src, re.I):
        return []
    if not tc_text:
        return ["- **Bid Capacity Check (ERC / Clause-Gated)**: NIT specifies bid capacity formula; `01_TC_Minutes_Page.md` not present to verify calculations."]

    mismatches: list[str] = []
    checked = 0
    for m in re.finditer(
        r"\(\s*([\d,]+(?:\.\d+)?)\s*[*×x]\s*([\d.]+)\s*\)\s*[-−–]\s*([\d,]+(?:\.\d+)?)\s*=\s*(-?[\d,]+(?:\.\d+)?)(?!\s*%)",
        tc_text,
    ):
        x_val = _parse_num(m.group(1))
        mult = float(m.group(2))
        y_val = _parse_num(m.group(3))
        stated = float(m.group(4).replace(",", ""))
        calc = x_val * mult - y_val
        checked += 1
        if abs(calc - stated) > 1.0:
            mismatches.append(f"`({x_val:,.0f}×{mult:g})−{y_val:,.0f}`: calc `{calc:,.0f}` != stated `{stated:,.0f}`")

    m_req = re.search(
        r"(\d+)\s*%\s+of\s+the?\s*tendered?\s+quantity\s+for\s+(?:an\s+)?approved[\s\S]{0,80}?(\d+)\s*%\s+of\s+the?\s*tendered?\s+quantity\s+for\s+(?:a\s+)?developmental",
        gate_src,
        re.I,
    )
    thr_lbl = f" (thresholds: Approved `{m_req.group(1)}%`, Dev `{m_req.group(2)}%`)" if m_req else ""
    if not checked:
        return [f"- **Bid Capacity Check (NIT-Gated)**: **ℹ️ INFO**{thr_lbl} — NIT includes bid capacity clause; no `(X×1.25)−Y = R` rows parsed in TCM (verify manually)"]
    if mismatches:
        out = [f"- **Bid Capacity Check (NIT-Gated)**: **⚠️ {len(mismatches)} ARITHMETIC MISMATCH(ES)** (`{checked}` rows checked){thr_lbl}"]
        for mm in mismatches[:8]:
            out.append(f"  - {mm}")
        return out
    return [f"- **Bid Capacity Check (NIT-Gated)**: **PASS** — Verified `{checked}/{checked}` bid-capacity calculation(s){thr_lbl}"]


def _check_post_opening_banning(root: Path, eo_text: str, tc_text: str) -> list[str]:
    """Flag non-boilerplate banning/debarment/delisting actions in eOffice notings or TCM."""
    sources: list[tuple[str, str]] = [
        ("TCM", tc_text or ""),
        ("eOffice", eo_text or ""),
        ("eOffice Notings", _read(_find_file(root, ["eoffice_notings.md"]))),
    ]
    boilerplate_re = re.compile(
        r"may\s+(?:also\s+)?lead\s+to|liable\s+(?:for|to\s+be)|shall\s+(?:lead\s+to|be\s+debarred)|"
        r"can\s+be\s+debarred|who\s+has\s+been\s+debarred\s+by\s+any\s+procuring\s+entity|"
        r"banning\s+etc\.?\s+after\s+opening|not\s+(?:been\s+)?(?:banned|debarred|delisted|suspended)|"
        r"neither\s+(?:banned|debarred)|declaration\s+regarding\s+debar|"
        r"non[- ]?debarment|debarment\s+policy|debarred\s+from\s+exemption|whether\s+banned|"
        r"if\s+banned|any\s+banning|business\s+dealing\s+with\s+banned|"
        r"rule\s+151\s*\(?\s*iii\s*\)|violation\s+of\s+this\s+clause",
        re.I,
    )
    action_re = re.compile(
        r"[^.\n]{0,70}\b(?:temporarily\s+delisted|delisted|debarred|banned\s+for|banned\s+w\.?e\.?f|"
        r"holiday\s+listing|suspended\s+from\s+(?:business|the\s+vendor|approved))\b[^.\n]{0,110}",
        re.I,
    )
    hits: list[str] = []
    seen: set[str] = set()
    for src_lbl, txt in sources:
        if not txt:
            continue
        for m in action_re.finditer(txt):
            snip = re.sub(r"\s+", " ", m.group(0)).strip()
            if boilerplate_re.search(snip):
                continue
            key = snip[:60].lower()
            if key in seen:
                continue
            seen.add(key)
            hits.append(f"`{src_lbl}`: `{snip[:160]}`")
    if not hits:
        return []
    out = [f"- **Post-Opening Banning / Debarment / Delisting Alert**: **⚠️ {len(hits)} HIT(S) — Verify vendor eligibility**"]
    for h in hits[:6]:
        out.append(f"  - {h}")
    return out


def _check_service_and_refurb_rules(nit_text: str, fin_text: str, tc_text: str) -> list[str]:
    """Profile-gated checks for Service / Refurbishing tenders (minimum wages, rejected-item split, V/N turnover)."""
    blob = f"{_clean_nit_text(nit_text) if nit_text else ''}\n{fin_text or ''}\n{tc_text or ''}"
    out: list[str] = []

    # 1. Minimum Wages / EPF-ESI statutory labour compliance
    if re.search(r"minimum\s+wages", blob, re.I) and re.search(r"\b(?:EPF|ESI|PF)\b", blob, re.I):
        has_breakup = bool(re.search(r"minimum\s+wages[\s\S]{0,200}?(?:break[- ]?up|EPF|ESI|bonus|statutory)", blob, re.I))
        if not has_breakup:
            out.append("- **Service Minimum Wages / EPF-ESI Check**: **⚠️ REVIEW** — NIT invokes Minimum Wages; verify bidder rate breakup covers statutory PF/ESI floor")
        else:
            out.append("- **Service Minimum Wages / EPF-ESI Check**: **ℹ️ INFO** — Minimum Wages & EPF/ESI referenced (verify quoted labour rate meets notified floor)")

    # 2. Refurbishing / Rejected-item rate split
    if re.search(r"\brefurbish(?:ment|ed|ing)\b", blob, re.I) and re.search(r"\brejected\s+(?:bearing|item|unit)", blob, re.I):
        has_credit = bool(re.search(r"credit\s+value|buy[- ]?back|condemned\s+unit|scrap\s+value", blob, re.I))
        if has_credit:
            out.append("- **Refurbishing / Rejected-Item Split**: **PASS** — Rejected-item rate and credit/buy-back treatment cited")
        else:
            out.append("- **Refurbishing / Rejected-Item Split**: **⚠️ REVIEW** — Verify separate rates for Serviceable vs. Rejected items and condemned-unit credit/buy-back value")

    # 3. Average Annual Contractual Turnover (V/N or V) & completion period mismatch
    if re.search(r"average\s+annual\s+contractual\s+turnover|\bV\s*/\s*N\b", blob, re.I):
        m_prev = re.search(r"completion\s+period\s+of\s+(\d+)\s+months?[^\n.]{0,80}?present\s+tender[^\n.]{0,40}?(\d+)\s+months?", blob, re.I)
        if m_prev and m_prev.group(1) != m_prev.group(2):
            out.append(
                f"- **Service Contractual Turnover / Completion Period**: **⚠️ REVIEW** — prior contract `{m_prev.group(1)}` months vs. current tender `{m_prev.group(2)}` months (verify `V/N` scaling)"
            )
        else:
            out.append("- **Service Contractual Turnover (`V/N` or `V`)**: **ℹ️ INFO** — Turnover formula cited; verify audited contractual receipts across last 3 FYs")
    return out


def _check_epc_works_rules(nit_text: str, tc_text: str) -> list[str]:
    """Profile-gated checks for Works / EPC tenders (Annex-IIIB bid capacity, JV share >=51%, 15% Net Worth)."""
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    blob = f"{plain_nit}\n{tc_text or ''}"
    if not re.search(r"annex[-\s]*iiib|\bEPC\b|joint\s+venture|financial\s+capacity.{0,60}net\s+worth", blob, re.I):
        return []
    out: list[str] = []

    # 1. JV partner share sum & lead >= 51%
    if re.search(r"\bjoint\s+venture\b|\bJV\b", blob, re.I):
        jv_shares = [float(x) for x in re.findall(r"(?:lead\s+(?:member|partner)|JV\s+partner|share\s+holding)[^%\n]{0,30}?(\d{1,3}(?:\.\d+)?)\s*%", blob, re.I)]
        if len(jv_shares) >= 2:
            s_tot = sum(jv_shares)
            lead_ok = max(jv_shares) >= 51.0
            if abs(s_tot - 100.0) > 0.5 or not lead_ok:
                out.append(f"- **EPC JV Share Check**: **⚠️ REVIEW** — parsed shares `{jv_shares}` (sum=`{s_tot:.1f}%`, max=`{max(jv_shares):.1f}%`; expect sum=`100%`, lead `>=51%`)")
            else:
                out.append(f"- **EPC JV Share Check**: **PASS** — shares `{jv_shares}` sum to `100%` (lead `{max(jv_shares):.1f}% >= 51%`)")

    # 2. Financial Capacity (15% Net Worth) & Similar Work threshold
    m_nw = re.search(r"net\s+worth[^%\n]{0,60}?(\d{1,2})\s*%", blob, re.I)
    if m_nw:
        out.append(f"- **EPC Financial Capacity (`{m_nw.group(1)}%` Net Worth)**: **ℹ️ INFO** — Verify audited UDIN Net Worth certificates & single similar work threshold")

    # 3. Annex-IIIB Bid Capacity notice
    if re.search(r"annex[-\s]*iiib", blob, re.I):
        out.append("- **EPC Bid Capacity (`Annex-IIIB`)**: **ℹ️ INFO** — Annex-IIIB formula invoked; verify `A×N×B − C` values and JV weighting in technical evaluation")
    return out


def _check_plan_head_and_dop(nit_text: str, eo_text: str, fin_text: str, tc_text: str) -> list[str]:
    """Verify Plan Head / Detailed Estimate / Acceptance Authority (DoP) references when cited."""
    blob = f"{eo_text or ''}\n{tc_text or ''}"
    ph_hits = sorted(set(re.findall(r"\b(?:PH|Plan\s*Head)[-\s:#]*(\d{2,4})\b", blob, re.I)))
    has_de = bool(re.search(r"detailed\s+estimate|sanctioned\s+estimate|law\s+book", blob, re.I))
    m_dop = re.search(r"(?:competency|acceptance\s+authority|delegation\s+of\s+powers|DoP)[^\n]{0,60}\b(GM|AGM|PCMM|CMM|DRM|CWM|PFA|CE)\b", blob, re.I)
    if not ph_hits and not has_de and not m_dop:
        return []
    parts: list[str] = []
    if ph_hits:
        parts.append(f"Plan Head=`{', '.join(ph_hits[:4])}`")
    if has_de:
        parts.append("Detailed Estimate / Law Book cited")
    if m_dop:
        parts.append(f"Acceptance/DoP=`{m_dop.group(1).upper()}`")
    return [f"- **Fund Allocation & DoP Check**: **ℹ️ INFO** — {'; '.join(parts)}"]


def _check_stqc_and_cybersec(nit_text: str, tech_md: str, tc_text: str) -> list[str]:
    """Profile-gated STQC / Cyber-Security check for VSS / MNVR / SCADA tenders."""
    blob = f"{_clean_nit_text(nit_text) if nit_text else ''}\n{tech_md or ''}\n{tc_text or ''}"
    if not re.search(r"\b(?:STQC|MNVR|cyber\s*security|VAPT|CERT-?In|TI/SPC/RCC/SCADA)\b", blob, re.I):
        return []
    hits = sorted(set(re.findall(r"\b(?:STQC|MNVR|cyber\s*security|VAPT|CERT-?In)\b", blob, re.I)))
    has_missing = bool(
        re.search(r"(?:STQC|cyber\s*security|VAPT)[^\n.]{0,100}?(?:not\s+submitted|not\s+enclosed|not\s+valid|expired|missing|failed|discharge)", blob, re.I)
    )
    if has_missing:
        return [
            f"- **STQC / Cyber-Security Certification Check** ({', '.join(hits[:4])}): **⚠️ REVIEW** — Potential missing/expired certification or discharge linked to STQC/cyber-security requirement"
        ]
    return [
        f"- **STQC / Cyber-Security Certification Check** ({', '.join(hits[:4])}): **ℹ️ INFO** — Verify valid STQC / cyber-security / VAPT certificates for all considered OEMs"
    ]


def _check_offer_withdrawal_and_counteroffer(tc_text: str) -> list[str]:
    """Flag bidder offer withdrawals, back-outs, or declined counter-offers (EMD/BSD forfeiture review)."""
    if not tc_text:
        return []
    # Allow dots inside dates/numbers (e.g. 28.09.26, No. GI/...) without truncating the snippet
    _tok = r"(?:[^.\n]|\.(?=\d)|\bDate\.|\bNo\.|\bM/s\.)"
    pat = re.compile(
        rf"({_tok}{{0,110}}\b(?:withdrawn\s+(?:its?|their)\s+offer|withdrew\s+(?:its?|their)\s+offer|"
        rf"backed\s+out|counter[- ]?offer\s+(?:rejected|not\s+accepted|declined|refused|lapsed)|"
        rf"forfeit\w*\s+(?:of\s+)?EMD)\b{_tok}{{0,120}})",
        re.I,
    )
    # Index bidder discussion headings so snippets include firm name & rank
    headings = [
        (m.start(), re.sub(r"\s+", " ", m.group(1)).strip(), m.group(2).upper())
        for m in re.finditer(
            r"DISCUSSION\s+OF\s+OFFER\s+FROM\s+M/s\.?\s*([^\n(/]+?)\s*(?:/\s*)?\(\s*(L\d+)\s*\)",
            tc_text,
            re.I,
        )
    ]

    def _ctx_label(pos: int, snippet: str) -> str:
        # First check nearby preceding lines (handles summary tables like "| 1 | GOPAL INDUSTRIES | L1 | ...")
        near_prev = tc_text[max(0, pos - 220) : pos]
        m_tbl = re.search(r"([A-Z][A-Z0-9 .,&()\-]{4,60}?)\s+(L\d+)\s+(?:[\d,.]+\s+)?(?:MICRO|SMALL|MEDIUM|NON-MSE)", near_prev, re.I)
        if m_tbl:
            return f"{m_tbl.group(2).upper()} — {re.sub(r'\\s+', ' ', m_tbl.group(1)).strip()}"
        # Prefer explicit L# rank inside the snippet
        m_rk = re.search(r"\b(L\d+)\b", snippet)
        lbl = ""
        for hpos, hfirm, hrk in headings:
            if hpos <= pos:
                lbl = f"{hrk} — {hfirm}"
            else:
                break
        if m_rk and lbl and not lbl.startswith(m_rk.group(1)):
            lbl = m_rk.group(1)
        return lbl

    hits: list[str] = []
    seen: set[str] = set()
    for m in pat.finditer(tc_text):
        s = re.sub(r"\s+", " ", m.group(1)).strip(" ,;:")
        # Exclude generic penalty warnings like "shall lead to forfeiture of the EMD"
        if re.search(r"shall\s+lead\s+to|liable\s+(?:for|to)|in\s+case\s+of", s, re.I):
            continue
        k = re.sub(r"[^a-z0-9]", "", s[:65].lower())
        if k in seen:
            continue
        seen.add(k)
        ctx = _ctx_label(m.start(), s)
        prefix = f"**[{ctx}]** " if ctx else ""
        hits.append(f"{prefix}`{s[:200]}`")
    if not hits:
        return []
    out = [f"- **Offer Withdrawal / Counter-Offer Decline Alert**: **⚠️ {len(hits)} HIT(S) — Verify EMD forfeiture / 6-month BSD debarment**"]
    for h in hits[:6]:
        out.append(f"  - {h}")
    return out


def _check_field_failure_and_representations(tc_text: str) -> list[str]:
    """Flag non-boilerplate reliability/field-failure notes and bidder representation/grievance letters."""
    if not tc_text:
        return []
    out: list[str] = []
    # 1. Reliability / higher failure rate
    fail_hits: list[str] = []
    seen_f: set[str] = set()
    for m in re.finditer(
        r"([^.\n]{0,60}\b(?:higher\s+failure\s+rate|reliability\s+issue|excessive\s+failure|failure\s+rate\s+of)\b[^.\n]{0,110})",
        tc_text,
        re.I,
    ):
        s = re.sub(r"\s+", " ", m.group(1)).strip()
        k = s[:50].lower()
        if k not in seen_f:
            seen_f.add(k)
            fail_hits.append(f"`{s[:155]}`")
    if fail_hits:
        out.append(f"- **Reliability / Field-Failure History Alert**: **⚠️ {len(fail_hits)} HIT(S) — Review vendor technical suitability**")
        for h in fail_hits[:4]:
            out.append(f"  - {h}")

    # 2. Bidder representation / grievance / protest letters (exclude "false representation" & "MSE complaint")
    rep_hits: list[str] = []
    seen_r: set[str] = set()
    for m in re.finditer(
        r"([^.\n]{0,60}\b(?:written\s+representation|representation\s+(?:letter|dated|dt\.?)|vigilance\s+(?:complaint|case)|grievance\s+letter)\b[^.\n]{0,110})",
        tc_text,
        re.I,
    ):
        s = re.sub(r"\s+", " ", m.group(1)).strip()
        if re.search(r"false\s+representation|misleading\s+or\s+false", s, re.I):
            continue
        k = s[:50].lower()
        if k not in seen_r:
            seen_r.add(k)
            rep_hits.append(f"`{s[:155]}`")
    if rep_hits:
        out.append(f"- **Bidder Representation / Vigilance Tracking**: **ℹ️ INFO** (`{len(rep_hits)}` letter(s)/reference(s) — verify disposal before finalisation)")
        for h in rep_hits[:4]:
            out.append(f"  - {h}")
    return out


def _check_fall_clause_consistency(nit_text: str, tc_text: str) -> list[str]:
    """Compare Railway Standard Fall Clause applicability between NIT and TCM."""
    if not nit_text or not tc_text:
        return []
    plain_nit = _clean_nit_text(nit_text).replace("**", "")

    def _fc_state(txt: str) -> str:
        has_na = bool(re.search(r"fall\s+clause\s+(?:is\s+)?not\s+applicable|deleted\s+from\s+IRS", txt, re.I))
        has_app = bool(re.search(r"fall\s+clause\s+(?:shall\s+be|is)\s+applicable", txt, re.I))
        if has_app and not has_na:
            return "Applicable"
        if has_na and not has_app:
            return "Not Applicable"
        if has_app and has_na:
            return "Conflicting"
        return ""

    nit_fc = _fc_state(plain_nit)
    tc_fc = _fc_state(tc_text)
    if tc_fc == "Conflicting":
        return ["- **Fall Clause Consistency**: **⚠️ CONFLICT** — TCM contains both `applicable` and `not applicable` Fall Clause statements"]
    if nit_fc and tc_fc and nit_fc != tc_fc:
        return [f"- **Fall Clause Consistency**: **⚠️ MISMATCH** — NIT=`{nit_fc}` vs. TCM=`{tc_fc}`"]
    return []


def _check_partial_retender_balance(tc_text: str, fin_text: str) -> list[str]:
    """Check 'balance quantity of X Nos ... retender' math against awarded qty and NPQ."""
    if not tc_text:
        return []
    m_ret = re.search(
        r"balance\s+quantity\s+of\s+([\d,]+)\s*Nos?\.?\s*[^.\n]{0,60}?\b(?:retender|re[- ]?tender|fresh\s+tender)",
        tc_text,
        re.I,
    )
    if not m_ret:
        return []
    ret_qty = _parse_num(m_ret.group(1))
    sec7_idx = _find_sec7_idx(tc_text)
    m_fin_q = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,]+(?:\.\d+)?)", fin_text or "")
    npq = _parse_num(m_fin_q.group(1)) if m_fin_q else 0.0
    awarded = 0.0
    if sec7_idx >= 0:
        for _, q_s in re.findall(
            r"\[BidId\s*:\s*(\d+)\]\s*(?:\t|\|)\s*L\d+\s*(?:\t|\|)\s*(?!Passover)[^\t|\n]+\s*(?:\t|\|)\s*([\d,.]+)",
            tc_text[sec7_idx:],
            re.I,
        ):
            awarded += _parse_num(q_s)
    if npq > 0 and awarded > 0:
        calc_tot = awarded + ret_qty
        ok = abs(calc_tot - npq) < 1.0
        sts = "**MATCH**" if ok else f"**⚠️ MISMATCH** (NPQ `{npq:,.0f}`)"
        return [
            f"- **Partial Retender Balance Math**: Awarded `{awarded:,.0f}` + Retender `{ret_qty:,.0f}` = `{calc_tot:,.0f}` nos. — {sts}"
        ]
    return [f"- **Partial Retender Notice**: **ℹ️ INFO** — TCM proposes retendering balance quantity of `{ret_qty:,.0f}` nos."]


def _check_tcm_split_ratio_math(tc_text: str, fin_text: str) -> list[str]:
    """Deterministically verify Section 6.3-6.4 Split-Ratio, 50% restriction, redistribution & discharge math."""
    if not tc_text or not re.search(r"CALCULATION\s+OF\s+SPIL?ITTING\s+RATIO|SPLIT\s+CLAUSE|quantity\s+distribution\s+ratio", tc_text, re.I):
        return []

    mismatches: list[str] = []
    # 1. Verify ratio % expressions like (9/(9+6+4) x 100) = 47.37%
    ratio_hits = list(re.finditer(r"\(\s*(\d+)\s*/\s*\(\s*(\d+(?:\s*\+\s*\d+)+)\s*\)\s*[xX×]\s*100\s*\)\s*=\s*([\d.]+)\s*%", tc_text))
    for m in ratio_hits:
        num = int(m.group(1))
        denom = sum(int(x.strip()) for x in m.group(2).split("+"))
        stated_pct = float(m.group(3))
        calc_pct = (num / denom) * 100.0
        if abs(calc_pct - stated_pct) > 0.05:
            mismatches.append(f"Ratio {num}/{denom}: calc `{calc_pct:.2f}%` != stated `{stated_pct:.2f}%`")

    # 2. Verify 50% restriction math: 50% of 8,96,240 = 4,48,120
    for m in re.finditer(r"50%\s*(?:of\s*)?([\d,]+)\s*=\s*([\d,]+)", tc_text, re.I):
        orig = _parse_num(m.group(1))
        rest = _parse_num(m.group(2))
        if orig > 100 and abs(0.5 * orig - rest) > 2.0:
            mismatches.append(f"50% of `{orig:,.0f}`: calc `{0.5*orig:,.0f}` != stated `{rest:,.0f}`")

    # 3. Verify redistribution additions: 597494 + 268872 = 8,66,366
    for m in re.finditer(r"([\d,]+)\s*\+\s*([\d,]+)\s*=\s*([\d,]+)\s*numbers", tc_text, re.I):
        a, b, c = _parse_num(m.group(1)), _parse_num(m.group(2)), _parse_num(m.group(3))
        if abs((a + b) - c) > 2.0:
            mismatches.append(f"Redistribution `{a:,.0f} + {b:,.0f}` = `{a+b:,.0f}` != `{c:,.0f}`")

    # 4. Verify MSE 25% of NPQ: 25% on NPQ i.e. 18,92,000 = 4,73,000
    for m in re.finditer(r"25%\s*(?:on|of)\s*NPQ[^\d]{1,20}([\d,]+)\s*=\s*([\d,]+)", tc_text, re.I):
        npq, mse_q = _parse_num(m.group(1)), _parse_num(m.group(2))
        if abs(0.25 * npq - mse_q) > 2.0:
            mismatches.append(f"MSE 25% of `{npq:,.0f}`: calc `{0.25*npq:,.0f}` != `{mse_q:,.0f}`")

    if not ratio_hits and not mismatches:
        return []
    if mismatches:
        return [f"- **TCM Section 6.3 Split-Ratio & Discharge Math**: **⚠️ {len(mismatches)} MISMATCH(ES)**" + _format_multi_items(mismatches, indent="  ", limit=4)]
    return [f"- **TCM Section 6.3 Split-Ratio & Discharge Math**: **PASS — All split ratios, 50% restriction, redistribution & discharge scenarios verified** (`{len(ratio_hits)}` ratio shares checked)"]


def _normalize_annex_code(raw: str) -> str:
    """Normalize annexure identifiers like 'Annex_10-A_MotorDetails.pdf' or 'Annexure 10A' -> 'ANNEX-10-A'."""
    s = raw.strip()
    m = re.search(r"Annex(?:ure)?[_\s-]*(\d+(?:[_-]?[A-Za-z](?=[_\s.-]|$))?|[A-Za-z](?=[_\s.-]|$))", s, re.I)
    if not m:
        return ""
    token = re.sub(r"(\d)([A-Z])$", r"\1-\2", m.group(1).replace("_", "-").upper())
    return f"ANNEX-{token}"


def _check_tcm_annexure_completeness(
    root: Path,
    tc_text: str,
    tech_md: str = "",
    nit_text: str = "",
) -> list[str]:
    """Check bidder-by-bidder Annex_* file presence, clause-wise compliance markers, and manual-review routing."""
    bdocs_dir = root / "bidder_docs"
    if not bdocs_dir.is_dir():
        return []

    bidder_dirs = sorted([d for d in bdocs_dir.iterdir() if d.is_dir()], key=lambda p: p.name)
    if not bidder_dirs:
        return []

    # Collect required/cited Annex_* codes from TC Minutes, Tech Tabulation, and NIT
    required_codes: dict[str, str] = {}
    for src_name, src_text in (("TCM", tc_text), ("TechTab", tech_md), ("NIT", nit_text)):
        if not src_text:
            continue
        for m in re.finditer(r"Annex(?:ure)?[_\s-]+(\d+(?:[_-]?[A-Za-z](?=[_\s.-]|$))?)", src_text, re.I):
            code = _normalize_annex_code(m.group(0))
            if code and code not in required_codes:
                required_codes[code] = src_name

    if not required_codes:
        return []

    # Parse bidder display names from tech_md if available
    bidder_names: dict[str, str] = {}
    if tech_md:
        for m in re.finditer(r"([A-Z0-9][A-Z0-9 .&()/'-]+?)\s*\[(\d{5,12})\]", tech_md):
            bidder_names[m.group(2)] = re.sub(r"\s+", " ", m.group(1)).strip()

    # Core commercial/compliance annexures expected for M&P / structured bids
    core_codes = [c for c in ("ANNEX-1", "ANNEX-2", "ANNEX-8", "ANNEX-9", "ANNEX-10", "ANNEX-13", "ANNEX-40") if c in required_codes]
    if not core_codes:
        core_codes = sorted(required_codes.keys())[:8]

    manual_review_patterns = (
        ("Motor / Force / Heat Calc", re.compile(r"Annex_10-A|Annex_11-[FI]", re.I)),
        ("Machine Catalogue / Shunter / CNC Safety", re.compile(r"Annex_11(?:-[AB])?_", re.I)),
        ("Drawings / Site Plans", re.compile(r"Annex_11-N|SitePlan|Drawing", re.I)),
        ("Machinery & Manufacturing Process", re.compile(r"Annex_23|Annex_33", re.I)),
        ("Performance / Completed Orders / PTC", re.compile(r"PERFORMANCE|COMPLETEDORDERS|Annex_5-[CDE]", re.I)),
        ("PoA / Self-Declaration / CA Certificate", re.compile(r"Annex_3-A|Annex_6-[AB]", re.I)),
    )

    out: list[str] = []
    bidder_summaries: list[str] = []
    manual_hits: list[str] = []

    for bdir in bidder_dirs:
        bid_id = bdir.name
        bname = bidder_names.get(bid_id, f"BidId {bid_id}")
        pdfs = sorted(bdir.glob("*.pdf"))
        present_codes: set[str] = set()
        for pdf in pdfs:
            code = _normalize_annex_code(pdf.name)
            if code:
                present_codes.add(code)
            for grp_label, pat in manual_review_patterns:
                if pat.search(pdf.name):
                    entry = f"{grp_label} (`{bid_id}`: `{pdf.name}`)"
                    if entry not in manual_hits and len(manual_hits) < 12:
                        manual_hits.append(entry)

        # Also check attachment names listed in ireps_tech_tabulation.md for this bid_id
        if tech_md and bid_id in tech_md:
            for m in re.finditer(rf"\[{re.escape(bid_id)}\][^\n]*", tech_md):
                for am in re.finditer(r"Annex(?:ure)?[_\s-]+(\d+(?:[_-]?[A-Za-z](?=[_\s.-]|$))?)", m.group(0), re.I):
                    c = _normalize_annex_code(am.group(0))
                    if c:
                        present_codes.add(c)

        matched_all = sorted(present_codes & set(required_codes.keys()))
        missing_core = [c for c in core_codes if c not in present_codes]
        if missing_core:
            bidder_summaries.append(
                f"**{bname}** (`{bid_id}`): `{len(pdfs)}` PDFs, matched `{len(matched_all)}/{len(required_codes)}` cited annexures — "
                f"**⚠️ Missing core**: `{', '.join(missing_core[:8])}`"
            )
        else:
            bidder_summaries.append(
                f"**{bname}** (`{bid_id}`): `{len(pdfs)}` PDFs, matched `{len(matched_all)}/{len(required_codes)}` cited annexures — **Core Annexures Present**"
            )

    out.append(
        f"- **Bidder Annexure Completeness Matrix** (`{len(required_codes)}` cited annexures checked):"
        + _format_multi_items(bidder_summaries, indent="  ", limit=10)
    )

    # Clause & Payment Milestone marker verification in TC Minutes
    if tc_text:
        milestone_checks = [
            ("Proving Test Certificate (Annexure L)", bool(re.search(r"Proving\s+Test\s+Certificate.{0,30}Annexure\s*L|Annexure\s*L.{0,30}Proving\s+Test", tc_text, re.I))),
            ("5% Warranty Bank Guarantee", bool(re.search(r"5%\s*Warranty\s+Bank\s+Guarantee", tc_text, re.I))),
            ("IRS Conditions of Contract 2025", bool(re.search(r"IRS\s+Conditions\s+of\s+Contract[,\s]*2025", tc_text, re.I))),
            ("Optional Spares Upper-Limit Cap", bool(re.search(r"Optional\s+Access|upper\s+limit\s+of\s+rates", tc_text, re.I))),
        ]
        present_ms = [lbl for lbl, ok in milestone_checks if ok]
        missing_ms = [lbl for lbl, ok in milestone_checks if not ok]
        if present_ms:
            ms_status = f"Present: `{', '.join(present_ms)}`" + (f" | Not cited: `{', '.join(missing_ms)}`" if missing_ms else "")
            out.append(f"- **TCM Clause & Milestone Markers**: {ms_status}")

    if manual_hits:
        fmt_manual = _format_multi_items(manual_hits, indent="  ", limit=8)
        sep = "" if fmt_manual.startswith("\n") else " "
        out.append(
            f"- **Manual Technical Review Routing (INFO — Drawings, Calculations & Certificates)**:{sep}{fmt_manual}"
        )

    return out


def _check_tcm_place_of_inspection(tc_text: str) -> list[str]:
    """Audit per-bidder Place of Inspection paragraphs in TC Minutes for PIN, PO-lock, and copy-paste defects."""
    if not tc_text:
        return []
    matches = list(
        re.finditer(
            r"DISCUSSION\s+OF\s+OFFER\s+FROM\s+M/s\.?\s*([^\n(]+?)\s*\(\s*(L\d+)\s*\)",
            tc_text,
            re.I,
        )
    )
    if not matches:
        return []

    def _norm_unit(label: str) -> str:
        return re.sub(r"[^A-Z0-9]+", "", (label or "").upper())

    checked = 0
    issues: list[str] = []
    for i, m in enumerate(matches):
        firm = re.sub(r"\s+", " ", m.group(1)).strip()
        rank = m.group(2).upper()
        blk_end = matches[i + 1].start() if i + 1 < len(matches) else len(tc_text)
        blk = tc_text[m.end() : blk_end]
        m_poi = re.search(r"Place\s+of\s+Inspection\b", blk, re.I)
        if not m_poi:
            continue
        checked += 1
        seg = blk[m_poi.end() : m_poi.end() + 1800]
        m_stop = re.search(r"\n\s*(?:In\s+view\s+of\s+all\s+the\s+above|DISCUSSION\s+OF\s+OFFER)\b", seg, re.I)
        if m_stop:
            seg = seg[: m_stop.start()]

        # 1. TC says "matches with" directory address, but quoted PIN != directory PIN
        m_match_line = re.search(
            r"address\s+quoted\s+by\s+the\s+firm[^\n]*?matches\s+with[^\n]*?\(([^)\n]{10,250})\)",
            seg,
            re.I,
        )
        m_decl_line = re.search(r"(?:declared|quoted)\s+[^\n]{0,80}?address\s+as\s+([^\n]{10,260})", seg, re.I)
        if m_match_line and m_decl_line:
            dir_pins = list(dict.fromkeys(re.findall(r"\b[1-8]\d{5}\b", m_match_line.group(1))))
            decl_pins = list(dict.fromkeys(re.findall(r"\b[1-8]\d{5}\b", m_decl_line.group(1))))
            if dir_pins and decl_pins and not any(p in dir_pins for p in decl_pins):
                issues.append(
                    f"**{firm}** (`{rank}`): TC says address matches, but bid PIN `{decl_pins[0]}` ≠ RDSO/UVAM PIN `{','.join(dir_pins)}`"
                )

        # 2. Firm submitted 'Regd Add' — verify explicit LOA/PO lock sentence exists
        has_regd_note = bool(re.search(r"mentioned\s+['\"]?Regd\s*Add", seg, re.I))
        m_lock = re.search(
            r"released\s+with\s+([A-Za-z0-9][A-Za-z0-9 \-_/]{0,25}?)\s+address\s+as\s+the\s+address\s+for\s+['\"]?Place\s+of\s+Inspection",
            seg,
            re.I,
        )
        if has_regd_note and not m_lock:
            issues.append(
                f"**{firm}** (`{rank}`): Bid gave `Regd Add.`; missing explicit LOA/PO lock sentence to RDSO works address"
            )

        # 3. Copy-paste unit label mismatch: works (X) vs "released with Y address"
        m_works_lbl = re.search(r"works\s*\(([^)\n]{1,30})\)\s*address", seg, re.I)
        if m_works_lbl and m_lock:
            w_lbl = re.sub(r"\s+", " ", m_works_lbl.group(1)).strip()
            l_lbl = re.sub(r"\s+", " ", m_lock.group(1)).strip()
            if _norm_unit(w_lbl) and _norm_unit(l_lbl) and _norm_unit(w_lbl) != _norm_unit(l_lbl):
                issues.append(
                    f"**{firm}** (`{rank}`): Copy-paste unit label mismatch — works (`{w_lbl}`) vs. released with `{l_lbl}` address"
                )

    if not checked:
        return []
    if not issues:
        return [
            f"- **TCM Place of Inspection Check**: **PASS** — `{checked}` discussed bidder(s) checked (PIN match, PO-lock clause, unit label consistency)."
        ]
    return [
        f"- **TCM Place of Inspection Check**: **⚠️ {len(issues)} ISSUE(S)** (`{checked}` discussed bidder(s) checked):"
        + _format_multi_items(issues, indent="  ")
    ]


def _check_tcm_executed_qty_math(nit_text: str, tc_text: str, fin_text: str = "") -> list[str]:
    """Cross-check per-bidder 3-year SR/iMMIS executed quantity math, stated totals, and corrupt qty cells in TCM."""
    if not tc_text:
        return []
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
    if not target_qty and req_pct > 0 and fin_text:
        m_fq = re.search(r"\|\s*[\d.]+\s*/\s*[YN]\s*\|\s*([\d,]+(?:\.\d+)?)", fin_text)
        if m_fq:
            target_qty = int(round(_parse_num(m_fq.group(1)) * req_pct / 100.0))

    matches = list(
        re.finditer(
            r"DISCUSSION\s+OF\s+OFFER\s+FROM\s+M/s\.?\s*([^\n(/]+?)\s*(?:/\s*)?\(\s*(L\d+)\s*\)",
            tc_text,
            re.I,
        )
    )
    if not matches:
        return []

    rows: list[str] = []
    issues = 0
    for i, m in enumerate(matches):
        firm = re.sub(r"\s+", " ", m.group(1)).strip()
        rank = m.group(2).upper()
        blk_end = matches[i + 1].start() if i + 1 < len(matches) else len(tc_text)
        blk = tc_text[m.end() : blk_end]
        vp_lines = list(
            re.finditer(
                r"Vendor\s+performance\s+from\s+\d{2}\.\d{2}\.\d{4}\s+to\s+\d{2}\.\d{2}\.\d{4}[^\n]{0,40}?Qty\s*:\s*(NIL|[\d,]+(?:\.\d+)?)",
                blk,
                re.I,
            )
        )
        if not vp_lines:
            continue
        yr_vals = [0 if v.group(1).upper() == "NIL" else int(round(_parse_num(v.group(1)))) for v in vp_lines]
        srly_sum = sum(yr_vals)
        m_tot = re.search(r"Total\s+quantity\s+supplied\s+to\s+SRLY[^\n]{0,40}?([\d,]+)\s*numbers", blk, re.I)
        stated_tot = int(round(_parse_num(m_tot.group(1)))) if m_tot else None

        notes: list[str] = []
        if stated_tot is not None and stated_tot != srly_sum:
            issues += 1
            notes.append(f"⚠️ Stated SR total `{stated_tot:,}` ≠ sum of annual iMMIS `{srly_sum:,}` (copy-paste error?)")
        elif target_qty and srly_sum >= target_qty:
            notes.append(f"✅ SR alone ≥ `{target_qty:,}` (`{req_pct:g}%` met)")

        # Check for corrupt/pasted URL in "QTY. SUPPLIED" cells (e.g. "sr.eoffice.railnet.gov.in Nos.")
        for m_bad in re.finditer(r"([a-z0-9.\-]+\.(?:gov|nic|org|com)\.in[^\n]{0,20}?Nos\.)", blk, re.I):
            issues += 1
            notes.append(f"⚠️ Corrupt qty cell: `{m_bad.group(1).strip()}`")

        # Check if TC noted "orders in numbers only" / excluded "Set" orders
        if re.search(r"orders\s+in\s+numbers\s+only", blk, re.I):
            notes.append("Sets excluded (`Numbers` only)")

        yr_lbl = " + ".join(f"{v:,}" for v in yr_vals)
        suffix = f" — {'; '.join(notes)}" if notes else ""
        rows.append(f"**{firm}** (`{rank}`): SR iMMIS=`{srly_sum:,}` (`{yr_lbl}`){suffix}")

    if not rows:
        return []
    hdr_target = f" (target `{req_pct:g}%` = `{target_qty:,}` nos.)" if (target_qty and req_pct) else ""
    status = f"**⚠️ {issues} ISSUE(S)**" if issues else "**PASS**"
    return [
        f"- **TCM Executed Qty Summation Check**: {status}{hdr_target}"
        + _format_multi_items(rows, indent="  ")
    ]


def _check_conditional_offportal_rate_offers(tc_text: str) -> list[str]:
    """Flag conditional/two-rate offers linked to SD waiver or off-portal letters (Part B Para 13.0(f))."""
    if not tc_text:
        return []
    matches = list(
        re.finditer(
            r"DISCUSSION\s+OF\s+OFFER\s+FROM\s+M/s\.?\s*([^\n(/]+?)\s*(?:/\s*)?\(\s*(L\d+)\s*\)",
            tc_text,
            re.I,
        )
    )
    if not matches:
        return []
    _cond_re = re.compile(
        r"(?:commercial\s+terms\s*/?\s*rates?|quoted\s+rates?|rates?)\s+(?:shall|will)\s+be\s+revised"
        r"|rate\s+deviation\s+is\s+not\s+mentioned\s+in\s+the\s+deviation\s+tab"
        r"|if\s+SD\s+is\s+not\s+waived"
        r"|request\s+of\s+SD\s+waiver\s+is\s+not\s+accepted",
        re.I,
    )
    hits: list[str] = []
    for i, m in enumerate(matches):
        firm = re.sub(r"\s+", " ", m.group(1)).strip()
        rank = m.group(2).upper()
        blk_end = matches[i + 1].start() if i + 1 < len(matches) else len(tc_text)
        blk = tc_text[m.end() : blk_end]
        if not _cond_re.search(blk):
            continue
        reranked = bool(re.search(r"ranking\s+becomes\s+L\d+|revised\s+rates,\s+based\s+on\s+which", blk, re.I))
        note = "TC re-ranked using off-portal revised rate" if reranked else "off-portal conditional rate revision"
        hits.append(
            f"**{firm}** (`{rank}`): {note} — check [SR Tender Cond. Part B Para 13.0(f)](../_common_docs/SR_Tender_Condition.pdf#page=49)"
            " (financial terms outside Financial Rate Page cannot alter inter-se ranking; consider ignoring / rejecting as conditional)"
        )
    if not hits:
        return []
    return [
        f"- **Conditional / Off-Portal Rate Deviation Check**: **⚠️ {len(hits)} HIT(S)**"
        + _format_multi_items(hits, indent="  ")
    ]
