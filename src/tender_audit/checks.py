"""Deterministic Python-first tender extraction, math, and cross-link facade."""


from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from collections.abc import Callable
from urllib.parse import quote


from tender_audit import checks_common
from tender_audit.ireps_parser import parse_ireps_folder, write_parsed_ireps
from tender_audit.logging_utils import attach_tender_log


from tender_audit.checks_common import (
    _BIDDER_DOC_KEYWORDS,
    _FIRM_STOP_WORDS,
    _IREPS_SIG_RE,
    _LC_DOC_SUBSTRS,
    _OFFICIAL_UDYAM_HOSTS,
    _atomic_write_text,
    _clean_nit_text,
    _collapse_ws,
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
    detect_tender_profile,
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

from tender_audit.checks_ireps import (
    _analyse_delivery_schedule,
    _apply_corrigenda_to_nit,
    _check_10_point_certificate,
    _check_brand_offered,
    _check_delivery_schedule_compliance,
    _check_eligibility_mode_and_performance,
    _check_emd_and_bid_securing_declaration,
    _check_for_delivery,
    _check_guarantee_warranty,
    _check_inspection_clauses,
    _check_min_quoted_quantity,
    _check_nit_and_eligibility,
    _check_payment_terms,
    _check_pvc_vs_earlier_tender,
    _check_responsiveness_svc_pvc,
    _check_supplier_class_and_local_content,
    _is_standard_clause,
    _is_standard_payment_terms,
)

from tender_audit.checks_eoffice import (
    _analyse_zonal_po_references,
    _build_rate_justification_section,
    _check_bid_rigging,
    _check_eoffice,
    _check_finance_and_capacity_risks,
    _check_freight_outliers,
    _check_quantity_review,
    _extract_complete_eoffice_highlights,
    _hidden_eoffice_notings_digest,
    _notings_qty_fallback,
)

from tender_audit.checks_tcm import (
    _build_tentative_mse_allocation_plan,
    _check_camc_npv_math,
    _check_drg_spec_consistency,
    _check_eoffice_performance_vs_eligibility,
    _check_epc_works_rules,
    _check_fall_clause_consistency,
    _check_field_failure_and_representations,
    _check_mse_25pct_share_and_subtargets,
    _check_mse_scst_women_benefits,
    _check_nit_vs_tcm,
    _check_offer_validity,
    _check_offer_withdrawal_and_counteroffer,
    _check_partial_retender_balance,
    _check_plan_head_and_dop,
    _check_post_opening_banning,
    _check_pvc_formula_drift_and_beyond_dp,
    _check_service_and_refurb_rules,
    _check_sr_tender_condition_rules,
    _check_stqc_and_cybersec,
    _check_tcm_accuracy_vs_sources,
    _check_conditional_offportal_rate_offers,
    _check_tcm_annexure_completeness,
    _check_tcm_executed_qty_math,
    _check_tcm_place_of_inspection,
    _check_tcm_bid_capacity,
    _check_tcm_clarification_responses,
    _check_tcm_header_and_quantities,
    _check_tcm_pvc_updation_math,
    _check_tcm_qty_tolerance_and_staggered_dp,
    _check_tcm_section8_draft_po,
    _check_tcm_split_ratio_math,
    _check_tcm_version_and_nego_math,
    _verify_tcm_folio_references,
)
from tender_audit.policy_circulars import _check_policy_circulars

__all__ = [
    "_BIDDER_DOC_KEYWORDS",
    "_FIRM_STOP_WORDS",
    "_IREPS_SIG_RE",
    "_LC_DOC_SUBSTRS",
    "_OFFICIAL_UDYAM_HOSTS",
    "_atomic_write_text",
    "_clean_nit_text",
    "_collapse_ws",
    "_core_firm_tokens",
    "_extract_nit_clauses",
    "_extract_nit_pl",
    "_extract_pdf_cached",
    "_extract_udin",
    "_find_common_docs_dir",
    "_find_eoffice_correspondence_pdf",
    "_find_file",
    "_firm_name_matches",
    "_fmt_rate",
    "_ireps_doc_url_map",
    "_parse_num",
    "_read",
    "clear_run_cache",
    "detect_tender_profile",
    "_attached_dev_msgs",
    "_best_uvam_md",
    "_check_bidder_docs",
    "_check_financial_tabulation",
    "_check_rdso_vendor_and_factory",
    "_check_tech_deviations",
    "_decode_pdf_qr_url",
    "_extract_bidder_docs_map",
    "_extract_inspection_info_by_bid_id",
    "_extract_inspection_pins_by_bid_id",
    "_parse_mse_ownership_map",
    "_parse_tech_tab_summary",
    "_resolve_uvam_details_by_bid_id",
    "_resolve_uvam_status_by_bid_id",
    "_scan_attached_commercial_deviations",
    "_try_decode_qr_image",
    "_uvam_pdf_url",
    "_verify_udyam_qr_cached",
    "_analyse_delivery_schedule",
    "_apply_corrigenda_to_nit",
    "_check_10_point_certificate",
    "_check_brand_offered",
    "_check_delivery_schedule_compliance",
    "_check_eligibility_mode_and_performance",
    "_check_emd_and_bid_securing_declaration",
    "_check_for_delivery",
    "_check_guarantee_warranty",
    "_check_inspection_clauses",
    "_check_min_quoted_quantity",
    "_check_nit_and_eligibility",
    "_check_payment_terms",
    "_check_pvc_vs_earlier_tender",
    "_check_responsiveness_svc_pvc",
    "_check_supplier_class_and_local_content",
    "_is_standard_clause",
    "_is_standard_payment_terms",
    "_analyse_zonal_po_references",
    "_build_rate_justification_section",
    "_check_bid_rigging",
    "_check_eoffice",
    "_check_finance_and_capacity_risks",
    "_check_freight_outliers",
    "_check_quantity_review",
    "_extract_complete_eoffice_highlights",
    "_hidden_eoffice_notings_digest",
    "_notings_qty_fallback",
    "_build_tentative_mse_allocation_plan",
    "_check_camc_npv_math",
    "_check_drg_spec_consistency",
    "_check_eoffice_performance_vs_eligibility",
    "_check_epc_works_rules",
    "_check_fall_clause_consistency",
    "_check_field_failure_and_representations",
    "_check_mse_25pct_share_and_subtargets",
    "_check_mse_scst_women_benefits",
    "_check_nit_vs_tcm",
    "_check_offer_validity",
    "_check_offer_withdrawal_and_counteroffer",
    "_check_partial_retender_balance",
    "_check_plan_head_and_dop",
    "_check_post_opening_banning",
    "_check_pvc_formula_drift_and_beyond_dp",
    "_check_service_and_refurb_rules",
    "_check_sr_tender_condition_rules",
    "_check_stqc_and_cybersec",
    "_check_tcm_accuracy_vs_sources",
    "_check_tcm_annexure_completeness",
    "_check_tcm_bid_capacity",
    "_check_tcm_clarification_responses",
    "_check_tcm_header_and_quantities",
    "_check_tcm_pvc_updation_math",
    "_check_tcm_qty_tolerance_and_staggered_dp",
    "_check_tcm_section8_draft_po",
    "_check_tcm_split_ratio_math",
    "_check_tcm_version_and_nego_math",
    "_verify_tcm_folio_references",
]

_EMBEDDED_LLM_PROMPT = """<!--
AUDIT INSTRUCTIONS FOR LLM (hidden in rendered HTML/Markdown view):
You are advising the Finance Member of an Indian Railways Tender Committee.
The facts below are derived PRIMARILY from IREPS & eOffice source documents, then cross-verified against the TC Minutes (TCM).
Based ONLY on these verified facts, provide a concise, actionable audit report:
1. Source-Document Summary (NIT criteria, Financial/Tech Tabulation, Bidder Docs, RDSO/UVAM Vendor IDs & Factory addresses).
2. History of the Case (chronological bulleted timeline built ONLY from EOFFICE_NOTINGS_DIGEST at the end of this file, citing Note #N, page, date, and officer).
3. TCM Cross-Verification (Where TCM matches source documents vs. where TCM has mismatches/typos/omissions).
4. Red Flags & Discrepancies (Inspection contradiction, Estimate variance, post-opening certs, Woman-MSE label, prior PO delivery).
5. Recommendation on Signing TCM (Yes / Yes with remarks / Return, listing exact remarks to record).
Note: 'Approved' vendors are eligible for Bulk orders; 'Developmental' vendors are eligible for Developmental orders only.
Respond strictly in English and quote exact figures and BidIds verbatim.
-->"""


def _build_tender_overview(root: Path, fin_text: str, nit_text: str, eo_text: str, profile_info: dict[str, Any] | None = None) -> list[str]:
    """Build a compact basic-information summary block for the tender being evaluated."""
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    def _pick(pat: str, src: str, default: str = "?") -> str:
        m = re.search(pat, src, re.I)
        return re.sub(r"\s+", " ", m.group(1)).strip(" |:") if m else default

    tender_no = _pick(r"Tender\s*No\.?\s*\|\s*([A-Z0-9/-]+)", fin_text, "") or _pick(
        r"Tender\s*No\.?\s*[:|-]*\s*([A-Z0-9/-]+)", plain_nit, root.name
    )
    admin_unit = _pick(r"Admin\s*Unit/\s*Department\s*\|\s*([^|\n]+)", fin_text, "") or _pick(
        r"([A-Z]+/[A-Z\s]+RLY)\s+TENDER DOCUMENT", plain_nit, "?"
    )
    closing = _pick(r"Closing\s*Date/Time\s*\|\s*([^|\n]+)", fin_text, "") or _pick(
        r"Closing\s*Date\s*Time\s*\|\s*([^|\n]+)", plain_nit, "?"
    )
    publishing = _pick(r"Publishing\s*Date\s*/\s*Time\s*\|\s*([^|\n]+)", plain_nit, "?")
    tender_type = _pick(r"Tender\s*Type\s*\|\s*([^|\n]+)", plain_nit, "?")
    bid_sys = _pick(r"Bidding\s*System\s*\|\s*([^|\n]+)", plain_nit, "?")
    eval_crit = _pick(r"Evaluation\s*Criteria\s*\|\s*([^|\n]+)", fin_text, "") or _pick(
        r"Evaluation\s*Criteria\s*\|\s*([^|\n]+)", plain_nit, "?"
    )
    pl_code = _pick(r"Item\s*Code/PL\s*No-\s*(\d+)", fin_text, "") or _pick(
        r"\|\s*1\s*\|\s*(\d{6,12})\s*\|", plain_nit, "?"
    )
    uvam_id = _pick(r"(?<!Sub\s)(?<!sub\s)Item\s*Id\s*[:|\s-]+(\d{5,12})", plain_nit, "") or _pick(
        r"RDSO\s*Item\s*ID\s*[:|\s-]*(\d{5,12})", plain_nit, "?"
    )
    sub_uvam = _pick(r"(?:Sub\s*Item\s*Id|RDSO\s*sub\s*Item\s*ID)\s*[:|\s-]+(\d{7,12})", plain_nit, "")
    if (not uvam_id or uvam_id == "?") and len(sub_uvam) >= 10:
        uvam_id = sub_uvam[:7]
    uvam_lbl = f"`{uvam_id}` (Sub `{sub_uvam}`)" if (sub_uvam and sub_uvam != uvam_id) else f"`{uvam_id}`"
    qty = _pick(r"\|\s*\d{6,12}\s*/\s*[YN]\s*\|\s*([\d.,]+)", fin_text, "?")
    grp_codes = sorted(set(re.findall(r"Group\s*:\s*([A-Z0-9]+)", fin_text)))
    if pl_code == "?" and grp_codes:
        pl_code = "Groups: " + ", ".join(grp_codes)
    if qty == "?" and grp_codes:
        qty = f"{len(grp_codes)} Group(s)"
    m_desc = re.search(r"Goods:\s*([^\n\[]+)", fin_text)
    item_desc = re.sub(r"\s+", " ", m_desc.group(1)).strip() if m_desc else _pick(
        r"Tender\s*Title\s*\|\s*([^\n]+)", plain_nit, "?"
    )
    item_desc = re.sub(r"\s+", " ", item_desc.replace("|", "")).strip()
    approving = _pick(r"Approving\s*Agency\s*\|\s*([^|\n]+)", plain_nit, "?")
    insp_ag = _pick(r"Inspection\s*Agency\s*\|\s*([^|\n]+)", plain_nit, "?")
    validity = _pick(r"Validity\s*of\s*Offer\s*\(\s*Days\s*\)\s*\|\s*(\d+)", plain_nit, "?")
    emd_raw = _pick(r"Earnest\s*Money\s*\(INR\)\s*\|\s*([\d.,]+)", plain_nit, "")
    if emd_raw:
        try:
            emd_lbl = f"Rs.{float(emd_raw.replace(',', '')):,.0f}"
        except ValueError:
            emd_lbl = emd_raw
    else:
        emd_lbl = "?"
    lct = _pick(r"Local\s*Content\s*Threshold\s*-\s*Class\s*I\s*\(LCT-I\)\s*\|\s*([1-9]\d*)", plain_nit, "") or _pick(
        r"restricted\s+to\s+(?:only\s+)?Class-I\s+Local\s+suppliers\s+with\s+minimum\s+local\s+content\s+of\s*(\d+)\s*%",
        plain_nit,
        "",
    )
    mii_lbl = f"Class-I (>={lct}% LC)" if lct else "?"
    comp_no = _pick(r"Computer\s*No:\s*(\d+)", eo_text, "")
    file_no = _pick(r"File\s*No:\s*([^\s|]+)", eo_text, "")
    eo_lnk = " · [Notings PDF](eoffice_notings.pdf)" if (root / "eoffice_notings.pdf").is_file() else ""
    eo_lbl = f"File `{file_no}` (Comp `{comp_no}`){eo_lnk}" if (file_no or comp_no) else "N/A"

    return [
        "## Tender Basic Information",
        "",
        "| Field | Value | Field | Value |",
        "| :--- | :--- | :--- | :--- |",
        f"| **Tender No.** | `{tender_no}` ({admin_unit}) | **Closing / Opening** | `{closing}` (Published: `{publishing}`) |",
        f"| **Item / PL Code** | `{pl_code}` · UVAM ID {uvam_lbl} · Qty `{qty}` | **Type / System** | {tender_type} / {bid_sys} ({eval_crit}) |",
        f"| **Approving / Insp.** | {approving} / {insp_ag} | **Validity / EMD** | `{validity} Days` / `{emd_lbl}` |",
        f"| **MII** | {mii_lbl} | **eOffice Ref.** | {eo_lbl} |",
        f"| **Item Description** | {item_desc} | **Folder** | `{root.name}` |",
        *(
            [
                f"| **Tender Profile** | **{profile_info['label']}** (`{profile_info['profile']}`, `{profile_info['confidence']}` confidence) | **Profile Signals** | {', '.join(profile_info.get('signals') or ['Default fallback'])} |"
            ]
            if profile_info
            else []
        ),
    ]


def _tabulate_section_lines(
    lines: list[str],
    root: Path,
    header_col: str = "NIT / Compliance Check",
    tcm_mode: bool = False,
) -> list[str]:
    """Convert flat '- **Check**: Status' bullets (+ sub-bullets) into a structured Markdown table with source links."""
    nit_pdfs = sorted(root.glob("viewNitPdf*.pdf"))
    nit_link = f"[NIT PDF]({nit_pdfs[0].name})" if nit_pdfs else "NIT PDF"
    tech_link = "[TechTab](ireps_tech_tabulation.html)" if (root / "ireps_tech_tabulation.html").is_file() else "TechTab"
    fin_link = "[FinTab](ireps_fin_tabulation.html)" if (root / "ireps_fin_tabulation.html").is_file() else "FinTab"
    uvam_url = _uvam_pdf_url(root)
    uvam_link = f"[UVAM]({uvam_url})" if uvam_url else "UVAM"
    tcm_base = (
        "01_TC_Minutes_Page.html"
        if ((root / "01_TC_Minutes_Page.html").is_file() or (root / "01_TC_Minutes_Page.md").is_file())
        else ""
    )
    tcm_link = f"[TCM]({tcm_base})" if tcm_base else "TCM"

    def _guess_src(lbl: str, val: str) -> str:
        low = f"{lbl} {val}".lower()
        if tcm_mode:
            tcm_ref = tcm_link
            if tcm_base:
                m_note = re.search(r"\bnote\s*#?(\d+)\b", low)
                m_sec = re.search(r"(?:\b(?:section|sec\.?)\s*|§\s*)(6\.2|6\.3|6\.4|7\.0|8\.0)\b", low, re.I)
                if m_note:
                    tcm_ref = f"[TCM Note #{m_note.group(1)}]({tcm_base}#tcm-note-{m_note.group(1)})"
                elif m_sec:
                    tcm_ref = f"[TCM §{m_sec.group(1)}]({tcm_base}#tcm-sec-{m_sec.group(1).replace('.', '-')})"
            if "eoffice note" in low:
                eo_n_ref = "[eOffice Notings](eoffice_notings.pdf)" if (root / "eoffice_notings.pdf").is_file() else "eOffice Notings"
                return f"{tcm_ref} · {eo_n_ref}"
            if "performance folio" in low or "tcm folio" in low:
                eo_c_ref = "[eOffice Corr.](eoffice_correspondence.pdf)" if (root / "eoffice_correspondence.pdf").is_file() else "eOffice Corr."
                return f"{tcm_ref} · {eo_c_ref}"
            if "lpr" in low or "estimated value" in low or "recommended" in low:
                return f"{tcm_ref} · {fin_link}"
            if "mse" in low:
                return f"{tcm_ref} · {tech_link}"
            if "inspection" in low or "delivery" in low or "warranty" in low or "qty" in low or "stock/ns" in low:
                return f"{tcm_ref} · {nit_link}"
            return tcm_ref
        if "uvam" in low or "agency verification" in low:
            return f"{uvam_link} · {tech_link}"
        if any(k in low for k in ("estimated contract", "rate vs. vetted", "cartel", "gst %", "gst%", "min 50%", "conditional discount", "approved vendor share")):
            return fin_link
        if any(k in low for k in ("compliance", "complied", "emd", "10-point", "make / brand", "oem / trader", "performance statement", "authorized dealer", "pan / neft", "responsiveness", "svc / pvc")):
            return f"{tech_link} · {nit_link}"
        return nit_link

    grouped: list[tuple[str, str, list[str]]] = []
    for raw in lines:
        if not raw.strip():
            continue
        m_top = re.match(r"^- \*\*(.+?)\*\*([^:\n]{0,80}):\s*(.*)$", raw, re.S)
        if m_top:
            lbl_base = m_top.group(1).strip()
            lbl_sfx = m_top.group(2).strip()
            lbl = f"{lbl_base} {lbl_sfx}".strip() if lbl_sfx else lbl_base
            val = m_top.group(3).strip()
            grouped.append((lbl, val, []))
        elif raw.startswith("  -") and grouped:
            sub = raw.lstrip(" -").strip()
            grouped[-1][2].append(sub)
        elif grouped:
            for ln_part in raw.splitlines():
                p_s = ln_part.strip()
                if not p_s:
                    continue
                if re.match(r"^[-*+•]\s+", p_s):
                    p_s = re.sub(r"^[-*+•]\s+", "", p_s).strip()
                grouped[-1][2].append(p_s)

    if not grouped:
        return lines

    out = [
        "",
        f"| {header_col} | Finding & Status | Source |",
        "| :--- | :--- | :--- |",
    ]
    for lbl, val, subs in grouped:
        clean_lbl = re.sub(r"[\r\n]+", " ", lbl.replace("|", "/")).strip()
        cell = re.sub(r"[\r\n]+", "<br>", val.replace("|", "/")).strip()
        if subs:
            clean_subs = [
                re.sub(
                    r"^(?:[-*+•]\s+)+",
                    "",
                    re.sub(r"\r?\n\s*-\s*", "<br>• ", s.replace("|", "/")),
                )
                .replace("\r\n", "<br>")
                .replace("\n", "<br>")
                .strip()
                for s in subs
                if s.strip()
            ]
            if clean_subs:
                cell += "<br>" + "<br>".join(f"• {s}" for s in clean_subs if s)
        out.append(f"| **{clean_lbl}** | {cell} | {_guess_src(clean_lbl, cell)} |")
    return out


def _build_eligibility_subcriteria_section(
    root: Path,
    nit_text: str,
    tech_md: str,
    fin_text: str = "",
    docs_map: dict[str, dict[str, str]] | None = None,
    elig_res: dict[str, Any] | None = None,
) -> list[str]:
    if elig_res is not None:
        res = elig_res
    else:
        if docs_map is None:
            docs_map = _extract_bidder_docs_map(root, fin_text, nit_text)
        res = checks_common._evaluate_special_eligibility(root, nit_text, tech_md, fin_text, docs_map=docs_map)
    rows = res.get("sub_criteria_rows") or []
    ext = res.get("extracted_requirements") or {}
    if not rows:
        return []
    per_bidder = res.get("per_bidder_notes") or {}
    all_bids = sorted(
        {
            b
            for r in rows
            for b in re.findall(r"`(\d{5,12})`:", r.get("bidders", ""))
        }
        | set(per_bidder.keys())
    )
    clause_keywords: dict[str, tuple[str, ...]] = {
        "0501": ("0501", "financial", "turnover", "iso", "qap", "plant", "manufacturer", "technical clause"),
        "0502": ("0502", "performance", "annexure-1", "annexure-2", "oem", "0501(e)"),
        "0503": ("0503", "works", "capacity", "office", "premises", "visit"),
        "0504": ("0504", "affidavit", "annexure-a", "stamp", "notarized", "oem"),
    }

    lines = [
        "## 3A. Eligibility Criteria & Sub-Criteria Breakdown (Para 0500 & Bid Documents)",
    ]
    clauses = ext.get("clauses") or {}

    def _clean_bidder_name(raw: str) -> str:
        s = re.sub(r"^(?:Bid\s*ID\s*(?:/\s*Date/Time)?\s*[-:/]?\s*|Date/Time\s*[-:/]?\s*|\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\s*[-:/]?\s*)+", "", raw, flags=re.I)
        s = re.sub(r"\s+", " ", s).strip(" -:/\t")
        if not s or re.fullmatch(r"[\d/:.\-\s]+", s) or s.lower() in {"bid id", "bid", "rank"}:
            return ""
        return s

    bidder_ranks: dict[str, str] = {}
    bidder_names: dict[str, str] = {}
    for m in re.finditer(r"\|\s*(L\d+(?:/L\d+)*)\s*\|[^|\n]*\|\s*([^|\n]+?)\s*\[\s*(\d{5,})\s*\]", fin_text or ""):
        bidder_ranks[m.group(3)] = m.group(1)
        cleaned = _clean_bidder_name(m.group(2))
        if cleaned:
            bidder_names[m.group(3)] = cleaned
    for m in re.finditer(r"\|\s*([^|\n]+?)\s*\|\s*Bid\s*ID[^|\n]*\[\s*(\d{5,})\s*\]", fin_text or "", flags=re.I):
        cleaned = _clean_bidder_name(m.group(1))
        if cleaned:
            bidder_names.setdefault(m.group(2), cleaned)
    for src_txt in (tech_md or "", fin_text or ""):
        for m in re.finditer(r"([^|\n\[]+?)\s*\[\s*(\d{5,})\s*\]", src_txt):
            cleaned = _clean_bidder_name(m.group(1))
            if cleaned:
                bidder_names.setdefault(m.group(2), cleaned)

    def _bidder_header(b: str) -> str:
        name = bidder_names.get(b, "")
        rank = bidder_ranks.get(b, "")
        if name and rank:
            return f"{name} ({b}, {rank})"
        if name:
            return f"{name} ({b})"
        if rank:
            return f"Bidder {b} ({rank})"
        return f"Bidder {b}"

    nit_pdfs = sorted(root.glob("viewNitPdf*.pdf"))
    nit_ref = f"[{nit_pdfs[0].name}]({nit_pdfs[0].name})" if nit_pdfs else "`viewNitPdf*.pdf`"
    tech_ref = "[ireps_tech_tabulation.html](ireps_tech_tabulation.html)" if (root / "ireps_tech_tabulation.html").is_file() else "`ireps_tech_tabulation.md`"

    _bdir_files_cache: dict[str, list[Path]] = {}
    _warn_tokens = (
        "⚠️", "missing", "mismatch", "fail", "not ", "deviation", "older", "stale",
        "invalid", "expired", "complied=`no", "complied=`blank", ">5 yrs", "no vendor",
        "unverified", "0 pdf",
    )

    def _is_warning_note(note: str) -> bool:
        low = note.lower()
        low = re.sub(r"\bnot\s+(?:applicable|required|specified)\b", "", low)
        return any(tok in low for tok in _warn_tokens)

    def _bidder_ev_link(b: str, kws: tuple[str, ...] = (), rule_tokens: list[str] | None = None) -> str:
        bdir = root / "bidder_docs" / b
        if bdir.is_dir():
            if b not in _bdir_files_cache:
                _bdir_files_cache[b] = sorted(f for f in bdir.iterdir() if f.is_file())
            bfiles = _bdir_files_cache[b]
            tokens = [t.lower() for t in (*kws, *(rule_tokens or [])) if len(t) >= 3]
            if tokens and bfiles:
                scored: list[tuple[int, Path]] = []
                for f in bfiles:
                    fn_low = f.name.lower()
                    score = sum(1 for t in tokens if t in fn_low)
                    if score > 0:
                        scored.append((score, f))
                if scored:
                    scored.sort(key=lambda x: (-x[0], x[1].name))
                    return " · ".join(
                        f"[{f.name}](bidder_docs/{b}/{quote(f.name, safe='._-')})"
                        for _, f in scored[:2]
                    )
            return f"[bidder_docs/{b}/](bidder_docs/{b}/)"
        return tech_ref

    def _cell_status(b: str, kws: tuple[str, ...], rule_tokens: list[str]) -> str:
        b_notes = [_collapse_ws(str(n)).replace("|", "\\|") for n in (per_bidder.get(b) or []) if str(n).strip()]
        matched = [n for n in b_notes if any(k in n.lower() for k in kws) or any(tok in n.lower() for tok in rule_tokens)]
        warn_notes = [n for n in matched if _is_warning_note(n)]
        ev = _bidder_ev_link(b, kws, rule_tokens)
        if warn_notes:
            short_note = warn_notes[0][:60] + ("…" if len(warn_notes[0]) > 60 else "")
            more = f" (+{len(warn_notes) - 1} more)" if len(warn_notes) > 1 else ""
            return f"⚠️ {short_note}{more}<br>{ev}"
        return f"✅ OK<br>{ev}"

    if all_bids and len(all_bids) <= 8:
        hdr_cols = [_bidder_header(b) for b in all_bids]
        lines.extend([
            "",
            "| Clause / Particular | Requirement Summary | Source / Reference Docs | " + " | ".join(hdr_cols) + " |",
            "|---|---|---|" + "|".join("---" for _ in hdr_cols) + "|",
        ])
        for cid in sorted(clauses.keys()):
            clean_rule = re.sub(r"\s+", " ", str(clauses[cid] or "")).strip().replace("|", "\\|")
            short_rule = clean_rule[:120] + ("…" if len(clean_rule) > 120 else "")
            kws = clause_keywords.get(cid, (cid.lower(),))
            rule_tokens = [w.lower() for w in re.findall(r"[a-z0-9]{4,}", clean_rule) if w.lower() not in {"para", "clause", "with", "from", "that", "this"}]
            cells = [_cell_status(b, kws, rule_tokens) for b in all_bids]
            lines.append(f"| **Para 0500 — Clause `{cid}`** | {short_rule} | {nit_ref} · {tech_ref} | " + " | ".join(cells) + " |")
        for r in rows:
            clean_parent = re.sub(r"\s+", " ", str(r.get("parent") or "")).strip().replace("|", "\\|")
            clean_sub = re.sub(r"\s+", " ", str(r.get("sub_criterion") or "")).strip().replace("|", "\\|")
            clean_rule = re.sub(r"\s+", " ", str(r.get("rule") or "")).strip().replace("|", "\\|")
            short_rule = clean_rule[:120] + ("…" if len(clean_rule) > 120 else "")
            rule_tokens = [w.lower() for w in re.findall(r"[a-z0-9]{4,}", f"{clean_parent} {clean_sub} {clean_rule}") if w.lower() not in {"para", "clause", "with", "from", "that", "this"}]
            cells = [_cell_status(b, (), rule_tokens) for b in all_bids]
            lines.append(f"| **{clean_parent}** ({clean_sub}) | {short_rule} | {nit_ref} · {tech_ref} | " + " | ".join(cells) + " |")
    elif all_bids:
        lines.extend([
            "",
            f"*Compact summary ({len(all_bids)} bidders — matrix omitted for readability):*",
            "",
            "| Bidder (ID & Rank) | Status | Findings | Evidence |",
            "|---|---|---|---|",
        ])
        for b in all_bids:
            b_notes = [_collapse_ws(str(n)).replace("|", "\\|") for n in (per_bidder.get(b) or []) if str(n).strip()]
            has_warn = any(_is_warning_note(n) for n in b_notes)
            status = "⚠️ Review" if has_warn else "✅ OK"
            findings = "; ".join(b_notes) if b_notes else "All checked eligibility criteria satisfied"
            label = f"Bidder {b} ({bidder_ranks[b]})" if b in bidder_ranks else f"Bidder `{b}`"
            lines.append(f"| {label} | {status} | {findings} | {_bidder_ev_link(b)} |")
    return lines


def _pipe_dump_to_html(md_text: str, title: str = "") -> str:
    """Render IREPS pipe-delimited text dumps (no GFM separators) into clean variable-column HTML tables."""
    import html as _html

    lines = md_text.splitlines()
    out: list[str] = []
    tbl_rows: list[list[str]] = []

    def _flush_table() -> None:
        if not tbl_rows:
            return
        max_cols = max(len(r) for r in tbl_rows)
        out.append("<table><tbody>")
        for r in tbl_rows:
            if len(r) == 1:
                out.append(f'<tr><th colspan="{max_cols}">{_html.escape(r[0])}</th></tr>')
            else:
                tds = "".join(f"<td>{_html.escape(c)}</td>" for c in r)
                if len(r) < max_cols:
                    tds += f'<td colspan="{max_cols - len(r)}"></td>'
                out.append(f"<tr>{tds}</tr>")
        out.append("</tbody></table>")
        tbl_rows.clear()

    for ln in lines:
        s = ln.strip()
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            cells = [c for c in cells if c]
            if cells:
                tbl_rows.append(cells)
        else:
            _flush_table()
            if not s:
                continue
            if s.startswith("# "):
                out.append(f"<h1>{_html.escape(s[2:].strip())}</h1>")
            elif s.startswith("## "):
                out.append(f"<h2>{_html.escape(s[3:].strip())}</h2>")
            elif s.startswith("Source: http"):
                url = s[len("Source:") :].strip()
                esc_url = _html.escape(url, quote=True)
                out.append(f'<p>Source: <a href="{esc_url}" target="_blank" rel="noopener noreferrer">{_html.escape(url)}</a></p>')
            else:
                out.append(f"<p>{_html.escape(s)}</p>")
    _flush_table()

    body = "\n".join(out)
    esc_title = _html.escape(title)
    return (
        "<!-- pipe_table_v1 -->\n"
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{esc_title}</title>\n"
        "  <style>\n"
        "    body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; line-height: 1.45; max-width: 1200px; margin: 1.5rem auto; padding: 0 1.25rem; color: #1f2937; }\n"
        "    h1, h2 { color: #111827; border-bottom: 1px solid #d1d5db; padding-bottom: 0.3rem; }\n"
        "    table { border-collapse: collapse; width: 100%; margin: 0.9rem 0; font-size: 0.88rem; }\n"
        "    th, td { border: 1px solid #d1d5db; padding: 0.4rem 0.55rem; text-align: left; vertical-align: top; }\n"
        "    th { background: #eff6ff; color: #1e3a8a; font-weight: 600; }\n"
        "    tr:nth-child(even) td { background: #f9fafb; }\n"
        "    a { color: #1d4ed8; }\n"
        "    p { margin: 0.5rem 0; font-size: 0.9rem; }\n"
        "  </style>\n</head>\n<body>\n"
        f"{body}\n</body>\n</html>\n"
    )


def _ensure_rendered_html(md_path: Path, title: str = "") -> Path:
    """Render a markdown file to a sibling human-readable HTML file if missing or stale."""
    html_path = md_path.with_suffix(".html")
    if html_path.is_file() and html_path.stat().st_mtime_ns >= md_path.stat().st_mtime_ns:
        if not md_path.name.endswith("_offer.md") or "<!-- pipe_table_v1 -->" in html_path.read_text(encoding="utf-8", errors="ignore")[:100]:
            return html_path
    md_text = md_path.read_text(encoding="utf-8", errors="replace")
    eff_title = title or md_path.stem.replace("_", " ")
    pipe_lines = sum(1 for ln in md_text.splitlines() if ln.strip().startswith("|"))
    has_gfm_sep = bool(re.search(r"^\s*\|[\s:|-]*-{3,}[\s:|-]*\|", md_text, re.M))
    if pipe_lines >= 5 and not has_gfm_sep:
        html_text = _pipe_dump_to_html(md_text, title=eff_title)
    else:
        from .auditor import render_markdown_html

        html_text = render_markdown_html(md_text, title=eff_title)
    _atomic_write_text(html_path, html_text)
    return html_path


def _auto_link_review_docs(md_text: str, root: Path) -> str:
    """Turn bare bidder offer views, bidder PDF names, and BidIds on warning/review lines into clickable HTML/PDF links."""
    offers_dir = root / "bidder_offers"
    offer_ids: set[str] = set()
    if offers_dir.is_dir():
        for p in offers_dir.glob("*_offer.md"):
            bid = p.name.split("_", 1)[0]
            if bid.isdigit():
                offer_ids.add(bid)

    bid_pdfs: dict[str, str] = {}
    bdir = root / "bidder_docs"
    if bdir.is_dir():
        for sub in sorted(bdir.iterdir()):
            if not sub.is_dir() or not sub.name.isdigit():
                continue
            for pdf in sorted(sub.glob("*.pdf")):
                bid_pdfs.setdefault(pdf.name, f"bidder_docs/{sub.name}/{pdf.name}")

    _link_split_re = re.compile(r"(\[[^\]]+\]\([^)]+\))")
    _offer_re = re.compile(r"`?(\d{6,10}_offer\.md)`?")
    _pdf_re = re.compile(r"`?([A-Za-z0-9._()+-]+\.pdf)`?")
    _bid_re = re.compile(r"(`)(\d{6,10})(`)|(\[)(\d{6,10})(\])|(\()(\d{6,10})(\))")
    _code_wrap_link_re = re.compile(r"`([^`\n]*\[[^\]]+\]\([^)]+\)[^`\n]*)`")
    _warn_re = re.compile(r"⚠️|REVIEW|DEVIATION|INVALID|Missing|mismatch|expired|offer\.md", re.I)

    def _offer_href(bid_id: str) -> str:
        md_p = offers_dir / f"{bid_id}_offer.md"
        if md_p.is_file():
            _ensure_rendered_html(md_p, title=f"Bid Offer {bid_id}")
            return f"bidder_offers/{bid_id}_offer.html"
        return f"bidder_offers/{bid_id}_offer.md"

    def _link_chunk(chunk: str) -> str:
        chunk = _offer_re.sub(
            lambda m: f"[{m.group(1)}]({_offer_href(m.group(1).split('_', 1)[0])})"
            if m.group(1).split("_", 1)[0] in offer_ids
            else m.group(0),
            chunk,
        )
        chunk = _pdf_re.sub(
            lambda m: f"[{m.group(1)}]({bid_pdfs[m.group(1)]})" if m.group(1) in bid_pdfs else m.group(0),
            chunk,
        )

        def _repl_bid(m: re.Match[str]) -> str:
            if m.group(2) and m.group(2) in offer_ids:
                return f"[`{m.group(2)}`]({_offer_href(m.group(2))})"
            if m.group(5) and m.group(5) in offer_ids:
                return f"[[{m.group(5)}]({_offer_href(m.group(5))})]"
            if m.group(8) and m.group(8) in offer_ids:
                return f"([{m.group(8)}]({_offer_href(m.group(8))}))"
            return m.group(0)

        return _bid_re.sub(_repl_bid, chunk)

    # Also upgrade already-linked local .md targets (bidder_offers/*_offer.md, 01_TC_Minutes_Page.md, eoffice_file_text.md) to HTML
    def _upgrade_md_link(m: re.Match[str]) -> str:
        label, target = m.group(1), m.group(2)
        if target.startswith(("http://", "https://", "file://", "#")) or not target.endswith(".md"):
            return m.group(0)
        src_md = root / target
        if not src_md.is_file():
            return m.group(0)
        html_p = _ensure_rendered_html(src_md)
        return f"[{label}]({html_p.relative_to(root).as_posix()})"

    out_lines: list[str] = []
    for ln in md_text.splitlines():
        if not ln.startswith("| L") and _warn_re.search(ln) and (offer_ids or bid_pdfs):
            parts = _link_split_re.split(ln)
            for i in range(0, len(parts), 2):
                parts[i] = _link_chunk(parts[i])
            ln = _code_wrap_link_re.sub(r"\1", "".join(parts))
        ln = re.sub(r"\[([^\]]+)\]\(([^)]+\.md)\)", _upgrade_md_link, ln)
        out_lines.append(ln)
    return "\n".join(out_lines)


def build_verified_facts(root: Path, on_progress: Callable[[str], None] | None = None) -> Path:
    """Run Source-First deterministic Python checks (IREPS + eOffice) and cross-verify TCM."""
    resolved = Path(root).expanduser().resolve()
    with attach_tender_log(resolved):
        return _build_verified_facts_impl(resolved, on_progress=on_progress)


def _build_verified_facts_impl(root: Path, on_progress: Callable[[str], None] | None = None) -> Path:
    def _emit(msg: str) -> None:
        if on_progress is not None:
            on_progress(msg)

    _emit("Loading tender inputs & profile...")
    parsed_ireps = None
    if any((root / fn).is_file() for fn in ("ireps_fin_tabulation.html", "ireps_fin_tabulation.md", "ireps_tech_tabulation.html", "ireps_tech_tabulation.md")):
        parsed_ireps = parse_ireps_folder(root)
        write_parsed_ireps(root, parsed=parsed_ireps)
    tc_path = _find_file(root, ["01_TC_Minutes_Page.md"])
    fin_path = _find_file(root, ["ireps_fin_tabulation.md"])
    nit_path = _find_file(root, [], prefix="viewNitPdf")
    eo_path = _find_file(root, ["eoffice_file_text.md"])
    notings_path = _find_file(root, ["eoffice_notings.md"])

    tc_text = _read(tc_path)
    if tc_text:
        from tender_audit.auditor import render_tcm_anchored_html

        _atomic_write_text(
            root / "01_TC_Minutes_Page.html",
            render_tcm_anchored_html(tc_text, title=f"{root.name} - TC Minutes"),
        )
    fin_text = _read(fin_path)
    raw_nit_text = _read(nit_path)
    nit_text, corrigendum_lines = _apply_corrigenda_to_nit(root, raw_nit_text)
    eo_text = _read(eo_path)
    notings_text = _read(notings_path)

    tech_md = _read(root / "ireps_tech_tabulation.md")
    profile_info = detect_tender_profile(root, nit_text=nit_text, fin_text=fin_text, tech_md=tech_md, tc_text=tc_text)

    eoffice_available = bool(
        eo_text.strip()
        or notings_text.strip()
        or (root / "_extracted" / "eoffice_notings.md").is_file()
        or any(
            (root / fn).is_file() and (root / fn).stat().st_size > 0
            for fn in ("eoffice_notings.pdf", "eoffice_correspondence.pdf", "eoffice_complete_file.pdf")
        )
    )
    if eoffice_available:
        _emit("Running eOffice & quantity checks...")
        qty_lines = _check_quantity_review(root, eo_text, nit_text, tc_text)
        eoffice_lines = _check_eoffice(root, eo_text, notings_text, qty_lines=qty_lines, nit_text=nit_text, fin_text=fin_text)
        if not (root / "_extracted" / "eoffice_notings.md").is_file():
            eoffice_lines.extend(_extract_complete_eoffice_highlights(root))
        eoffice_lines.extend(qty_lines)
    else:
        qty_lines = []
        eoffice_lines = [
            "- **eOffice Status**: **UNAVAILABLE — No eOffice file, notings, or correspondence found in tender folder.**",
            "- **eOffice Checks Skipped**: eOffice file/notings summary, correspondence cross-checks, quantity-review eOffice checks, and eOffice performance-vs-eligibility checks were **not performed** because eOffice was not available.",
        ]

    fin_html_link = "[Financial Tabulation](ireps_fin_tabulation.html)" if (root / "ireps_fin_tabulation.html").is_file() else "Financial Tabulation"
    m_fin_src = re.search(r"^Source:\s*(https?://\S+)", fin_text, re.M)
    fin_ireps_link = f" · [IREPS Live]({m_fin_src.group(1)})" if m_fin_src else ""
    tech_html_link = (
        "[Techno-Commercial Tabulation](ireps_tech_tabulation.html)"
        if (root / "ireps_tech_tabulation.html").is_file()
        else "Techno-Commercial Tabulation"
    )

    nit_pdfs = sorted(root.glob("viewNitPdf*.pdf"))
    nit_hdr_link = f"[NIT PDF]({nit_pdfs[0].name})" if nit_pdfs else "NIT"
    _emit("Extracting bidder documents...")
    docs_map = _extract_bidder_docs_map(root, fin_text, nit_text, on_progress=on_progress)
    _emit("Running deterministic NIT, eligibility & commercial checks...")
    nit_label = nit_path.name if nit_path is not None else "viewNitPdf*.md"
    fin_label = fin_path.name if fin_path is not None else "ireps_fin_tabulation.md"
    tech_label = "ireps_tech_tabulation.md"
    tc_label = tc_path.name if tc_path is not None else "01_TC_Minutes_Page.md"
    eo_label = eo_path.name if eo_path is not None else "eoffice_file_text.md"
    sec3_raw: list[str] = [*corrigendum_lines]
    _emit("Evaluating special eligibility & OEM authorization...")
    elig_res = (
        checks_common._evaluate_special_eligibility(root, nit_text, tech_md, fin_text, docs_map=docs_map, on_progress=on_progress)
        if tech_md
        else None
    )
    check_steps: list[tuple[str, str, Callable[[], list[str]]]] = [
        ("NIT & eligibility", f"{nit_label}, {fin_label}", lambda: _check_nit_and_eligibility(root, nit_text, fin_text, parsed_ireps=parsed_ireps, docs_map=docs_map, elig_res=elig_res, on_progress=on_progress)),
        ("eligibility mode & performance", f"{nit_label}, {tech_label}, {fin_label}", lambda: _check_eligibility_mode_and_performance(root, nit_text, tech_md, fin_text)),
        ("supplier class & local content", f"{nit_label}, {tech_label}, {fin_label}", lambda: _check_supplier_class_and_local_content(nit_text, tech_md, root=root, fin_text=fin_text, docs_map=docs_map)),
        ("EMD & bid securing declaration", f"{nit_label}, {tech_label}, {fin_label}, bidder_docs/", lambda: _check_emd_and_bid_securing_declaration(root, nit_text, tech_md, fin_text, docs_map=docs_map)),
        ("10-point certificate", tech_label, lambda: _check_10_point_certificate(tech_md)),
        ("FOR delivery", f"{nit_label}, {tech_label}", lambda: _check_for_delivery(nit_text, tech_md, root)),
        ("delivery schedule compliance", f"{nit_label}, {tech_label}, {fin_label}", lambda: _check_delivery_schedule_compliance(nit_text, tech_md, root, fin_text=fin_text, qty_lines=qty_lines)),
        ("brand offered", f"{nit_label}, {tech_label}", lambda: _check_brand_offered(nit_text, tech_md, parsed_ireps=parsed_ireps)),
        ("payment terms", f"{nit_label}, {tech_label}, {tc_label}", lambda: _check_payment_terms(nit_text, tech_md, tc_text, root=root)),
        ("inspection clauses", f"{nit_label}, {tech_label}", lambda: _check_inspection_clauses(nit_text, tech_md, root)),
        ("guarantee & warranty", f"{nit_label}, {tech_label}", lambda: _check_guarantee_warranty(nit_text, tech_md, root)),
        ("responsiveness, SVC & PVC", f"{nit_label}, {tech_label}", lambda: _check_responsiveness_svc_pvc(nit_text, tech_md, root)),
        ("PVC vs earlier tender", f"{nit_label}, {tech_label}, {eo_label}", lambda: _check_pvc_vs_earlier_tender(root, nit_text, tech_md, eo_text)),
        ("minimum quoted quantity", fin_label, lambda: _check_min_quoted_quantity(fin_text, parsed_ireps=parsed_ireps)),
        ("freight outliers", fin_label, lambda: _check_freight_outliers(fin_text)),
        ("SR tender condition rules", f"{nit_label}, {fin_label}, {tech_label}, {tc_label}", lambda: _check_sr_tender_condition_rules(root, nit_text, fin_text, tech_md, tc_text)),
        ("finance & capacity risks", f"{nit_label}, {fin_label}, {tech_label}", lambda: _check_finance_and_capacity_risks(root, nit_text, fin_text, tech_md)),
    ]
    for idx, (label, src_files, fn) in enumerate(check_steps, start=1):
        _emit(f"[check {idx}/{len(check_steps)}] {label} ({src_files})...")
        sec3_raw.extend(fn())

    bdocs_hdr_link = "[bidder_docs/](bidder_docs/)" if (root / "bidder_docs").is_dir() else "`bidder_docs/`"
    eo_hdr_parts = [
        f"[{fn}]({fn})"
        for fn in ("eoffice_notings.pdf", "eoffice_correspondence.pdf", "eoffice_complete_file.pdf", "eoffice_file_text.md")
        if (root / fn).is_file()
    ]
    eo_hdr_str = " · ".join(eo_hdr_parts) if eo_hdr_parts else ("`eoffice_complete_file.pdf` / `eoffice_file_text.md`" if eoffice_available else "eOffice Unavailable — Checks Skipped")
    tcm_hdr_parts = [
        f"[{fn}]({fn})"
        for fn in ("01_TC_Minutes_Page.html", "01_TC_Minutes_Page.md")
        if (root / fn).is_file()
    ]
    tcm_hdr_str = " · ".join(tcm_hdr_parts) if tcm_hdr_parts else "`01_TC_Minutes_Page.md`"

    eo_perf_lines = _check_eoffice_performance_vs_eligibility(root, nit_text, eo_text, tc_text) if eoffice_available else []
    sec5_raw = [
        *_check_tcm_header_and_quantities(tc_text, fin_text),
        *_check_tcm_version_and_nego_math(tc_text),
        *_check_offer_validity(root, nit_text, fin_text, eo_text, tc_text),
        *_check_nit_vs_tcm(nit_text, tc_text),
        *_check_drg_spec_consistency(nit_text, tc_text),
        *_check_tcm_qty_tolerance_and_staggered_dp(nit_text, tc_text),
        *_check_tcm_clarification_responses(tc_text),
        *_check_tcm_bid_capacity(nit_text, tech_md, tc_text),
        *_check_post_opening_banning(root, eo_text, tc_text),
        *_check_pvc_formula_drift_and_beyond_dp(nit_text, eo_text, tc_text),
        *_check_tcm_accuracy_vs_sources(root, tc_text, fin_text, tech_md, nit_text),
        *_check_camc_npv_math(fin_text),
        *_check_tcm_pvc_updation_math(tc_text, fin_text, tender_dir=root),
        *_check_tcm_split_ratio_math(tc_text, fin_text),
        *_verify_tcm_folio_references(root, tc_text, eo_text),
        *_check_tcm_section8_draft_po(root, tc_text, nit_text, fin_text=fin_text),
        *_check_conditional_offportal_rate_offers(tc_text),
        *_check_tcm_annexure_completeness(root, tc_text, tech_md, nit_text),
        *_check_tcm_executed_qty_math(nit_text, tc_text, fin_text),
        *_check_tcm_place_of_inspection(tc_text),
        *_check_mse_scst_women_benefits(root, nit_text, tech_md, fin_text, tc_text),
        *_check_mse_25pct_share_and_subtargets(root, nit_text, tech_md, fin_text, tc_text),
        *_check_service_and_refurb_rules(nit_text, fin_text, tc_text),
        *_check_epc_works_rules(nit_text, tc_text),
        *_check_plan_head_and_dop(nit_text, eo_text, fin_text, tc_text),
        *_check_stqc_and_cybersec(nit_text, tech_md, tc_text),
        *_check_offer_withdrawal_and_counteroffer(tc_text),
        *_check_field_failure_and_representations(tc_text),
        *_check_fall_clause_consistency(nit_text, tc_text),
        *_check_partial_retender_balance(tc_text, fin_text),
        *_check_policy_circulars(root, nit_text, fin_text, tech_md, tc_text),
        *eo_perf_lines,
    ]
    if not eoffice_available:
        sec5_raw.append("- **eOffice Cross-Verification**: **SKIPPED — eOffice unavailable; eOffice-dependent TCM checks were not performed.**")

    eoffice_banner = (
        []
        if eoffice_available
        else [
            "> **Notice — eOffice Unavailable:** eOffice documents were not available for this audit. **eOffice-related checks were skipped** and are excluded from verification findings below.",
            "",
        ]
    )

    sections = [
        _EMBEDDED_LLM_PROMPT,
        "",
        "# Source-First Pre-Audit Verification Facts (IREPS + eOffice -> TCM Cross-Check)",
        "",
        *eoffice_banner,
        *_build_tender_overview(root, fin_text, nit_text, eo_text, profile_info=profile_info),
        "",
        f"## 1. Source: {fin_html_link}{fin_ireps_link} · {tech_html_link} & Evaluated Bidder Docs ({bdocs_hdr_link})",
        *_check_financial_tabulation(root, fin_text, tech_md, nit_text, parsed_ireps=parsed_ireps, docs_map=docs_map, elig_res=elig_res),
        *_check_bid_rigging(root, fin_text, tech_md),
        "",
        f"## 2. Source: eOffice File, Notings & Quantity Review ({eo_hdr_str})",
        *eoffice_lines,
        "",
        f"## 3. {nit_hdr_link} Baseline Diff, Sacrosanct Eligibility, Payment Terms & Additional NIT Checks",
        *_tabulate_section_lines(sec3_raw, root),
        "",
        *_build_eligibility_subcriteria_section(root, nit_text, tech_md, fin_text, docs_map=docs_map, elig_res=elig_res),
        "",
        "## 4. Rate Justification (Vetted Estimate, History Sheet & Comparable Zonal POs)",
        *_build_rate_justification_section(root, fin_text, nit_text, eo_text, tech_md=tech_md),
        "",
        f"## 5. TCM Cross-Verification vs. NIT & Source Documents ({tcm_hdr_str})",
        *_tabulate_section_lines(sec5_raw, root, header_col="TCM Verification Check", tcm_mode=True),
        "",
        *_build_tentative_mse_allocation_plan(root, nit_text, tech_md, fin_text, tc_text),
        "",
        _hidden_eoffice_notings_digest(root) if eoffice_available else "<!-- eoffice_notings_digest: skipped (eOffice unavailable) -->",
        "",
    ]

    facts_path = root / "VERIFIED_FACTS.md"
    facts_text = _auto_link_review_docs("\n".join(sections), root)
    _atomic_write_text(facts_path, facts_text)

    # Export structured verified_facts.json
    checks_dict: dict[str, str] = {}
    warnings_list: list[str] = []
    bidders_list: list[dict[str, Any]] = []
    cur_section = ""
    for ln in sections:
        if ln.startswith("## "):
            cur_section = ln[3:].strip()
            continue
        if ln.startswith("| **") and "|" in ln[4:]:
            parts = [re.sub(r"<[^>]+>", " ", c).strip() for c in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]
            parts = [p.replace("\\|", "|") for p in parts]
            if cur_section.startswith("3A."):
                if any("⚠️" in c for c in parts):
                    warnings_list.append(" | ".join(p for p in parts if p))
                continue
            if cur_section == "Tender Basic Information" and len(parts) >= 4:
                k1 = parts[0].strip("* ").strip()
                v1 = _collapse_ws(parts[1])
                k2 = parts[2].strip("* ").strip()
                v2 = _collapse_ws(parts[3])
                if k1:
                    checks_dict[k1] = v1
                if k2:
                    checks_dict[k2] = v2
                if any("⚠️" in c for c in parts):
                    warnings_list.append(f"{k1}: {v1} | {k2}: {v2}")
            elif len(parts) >= 2:
                k = parts[0].strip("* ").strip()
                v = _collapse_ws(parts[1])
                checks_dict[k] = v
                if any("⚠️" in c for c in parts):
                    warnings_list.append(f"{k}: {v}")
        elif ln.startswith("| L") and "`" in ln:
            parts = [re.sub(r"<[^>]+>", " ", c).strip() for c in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]
            parts = [p.replace("\\|", "|") for p in parts]
            if len(parts) >= 15:
                bidders_list.append({
                    "ranks": parts[0],
                    "uvam_status": parts[1],
                    "name": parts[2],
                    "bid_id": parts[3].strip("` "),
                    "mse": parts[4],
                    "lc_pct": parts[7],
                    "udin": parts[8],
                    "udyam": parts[9],
                    "basic": parts[10],
                    "freight": parts[11],
                    "gst": parts[12],
                    "tur": parts[13],
                    "remarks": parts[14],
                })
                if any("⚠️" in c for c in parts):
                    warnings_list.append(f"{parts[0]} ({parts[3].strip('` ')}): {parts[14]}")

    tender_meta: dict[str, str] = {}
    for k in ("Tender No.", "Item / PL Code", "Approving / Insp.", "MII", "eOffice Ref.", "Tender Profile"):
        if k in checks_dict:
            tender_meta[k] = checks_dict[k]

    _atomic_write_text(
        root / "verified_facts.json",
        json.dumps(
            {
                "tender": tender_meta,
                "checks": checks_dict,
                "bidders": bidders_list,
                "warnings": warnings_list,
            },
            indent=2,
            ensure_ascii=False,
        ),
    )
    return facts_path

