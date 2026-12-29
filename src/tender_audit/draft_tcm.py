"""Ideal TC Minutes generator and finalized-TCM knowledge-base learner."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from tender_audit.auditor import render_markdown_html
from tender_audit.checks import (
    _clean_nit_text,
    _find_common_docs_dir,
    _find_file,
    _read,
    _resolve_uvam_status_by_bid_id,
    build_verified_facts,
)
from tender_audit.checks_common import _atomic_write_text, _parse_num
from tender_audit.ireps_parser import parse_ireps_folder
from tender_audit.logging_utils import attach_tender_log, get_logger

logger = get_logger(__name__)


def _kb_path(root: Path) -> Path:
    cdir = _find_common_docs_dir(root) or (Path.home() / "tenders" / "_common_docs")
    cdir.mkdir(parents=True, exist_ok=True)
    return cdir / "tcm_knowledge_base.json"


def _load_kb(root: Path) -> dict:
    p = _kb_path(root)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load TCM knowledge base %s: %s", p, exc)
    return {"version": 1, "tenders": {}, "lessons_learned": []}


def generate_draft_tcm(root: Path) -> Path:
    """Generate an Ideal Streamlined TC Minutes draft (DRAFT_TCM.md & .html) from source docs."""
    root = Path(root).expanduser().resolve()
    with attach_tender_log(root):
        return _generate_draft_tcm_impl(root)


def _rank_sort_key(rank: str) -> tuple[int, str]:
    m = re.fullmatch(r"L(\d+)", rank.strip(), re.I)
    return (int(m.group(1)), rank) if m else (9999, rank)


def _fmt_qty(qty: float) -> str:
    return f"{int(qty)}" if abs(qty - round(qty)) < 1e-6 else f"{qty:g}"


def _generate_draft_tcm_impl(root: Path) -> Path:
    facts_path = build_verified_facts(root)
    facts_text = _read(facts_path)

    nit_text = _read(_find_file(root, [], prefix="viewNitPdf"))
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    fin_text = _read(_find_file(root, ["ireps_fin_tabulation.md"]))
    tech_md = _read(_find_file(root, ["ireps_tech_tabulation.md"]))
    eo_text = _read(_find_file(root, ["eoffice_file_text.md"]))

    # Extract core NIT / eOffice fields
    def _m(pat: str, src: str, default: str = "?") -> str:
        m = re.search(pat, src, re.I)
        return re.sub(r"\s+", " ", m.group(1)).strip() if m else default

    tender_no = _m(r"Tender\s*No\s*\|\s*([A-Z0-9-]+)", plain_nit, root.name)
    title = _m(r"Tender\s*Title\s*\|\s*([^|\n]+)", plain_nit)
    pl_code = _m(r"\|\s*1\s*\|\s*(\d{8,12})\s*\|", plain_nit)
    closing = _m(r"Closing\s*Date\s*Time\s*\|\s*([^|\n]+)", plain_nit)
    uvam_id = _m(r"Item\s*Id\s*[:-]+\s*(\d+)", plain_nit)
    comp_no = _m(r"Computer No:\s*(\d+)", eo_text)
    file_no = _m(r"File No:\s*([^\s]+)", eo_text)

    facts_data: dict = {}
    vf_json = root / "verified_facts.json"
    if vf_json.is_file():
        try:
            facts_data = json.loads(vf_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load %s: %s", vf_json, exc)
            facts_data = {}

    # Pull pre-verified lines from verified_facts.json or VERIFIED_FACTS.md
    def _fact_line(prefix: str) -> str:
        key = prefix.lstrip("- ").strip("* :").strip()
        if key in facts_data.get("checks", {}):
            return f"- **{key}**: {facts_data['checks'][key]}"
        for ln in facts_text.splitlines():
            s = ln.strip()
            if s.startswith(prefix):
                return s
            if s.startswith(f"| **{key}** |"):
                parts = [c.strip() for c in s.strip("| ").split("|")]
                if len(parts) >= 2:
                    return f"- **{key}**: {parts[1]}"
        return ""

    # Parse bidders via HTML-first ParsedIreps (handles group tenders & commas), fallback to MD regex
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    bidders: dict[str, dict] = {}
    parsed = parse_ireps_folder(root)
    if parsed.financial_quotes:
        for q in parsed.financial_quotes:
            if not q.bid_id:
                continue
            val = q.group_value if (q.is_group and q.group_value is not None) else (q.tur if q.tur is not None else 0.0)
            b = bidders.setdefault(
                q.bid_id,
                {
                    "name": q.bidder_name,
                    "ranks": set(),
                    "qty": 0.0,
                    "basic": q.basic_rate or 0.0,
                    "freights": set(),
                    "gst": q.gst_pct or 0.0,
                    "turs": set(),
                    "is_group": q.is_group,
                },
            )
            if q.rank:
                b["ranks"].add(q.rank)
            if q.qty is not None:
                b["qty"] += q.qty
            if q.freight is not None:
                b["freights"].add(q.freight)
            if val > 0:
                b["turs"].add(val)
    if not bidders:
        row_re = re.compile(
            r"\|\s*([^|/]+?)\s*/\s*\(\s*(L\d+(?:/L\d+)*)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*"
            r"Basic\s*Rate-\s*Rs\.?\s*([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d,.]+)%,\s*"
            r"(?:Packing\s*Charges-\s*Rs\.?\s*([\d,.]+),\s*)?"
            r"(?:Forwarding-\s*Rs\.?\s*([\d,.]+)[,]?\s*)?"
            r"(?:Freight-\s*Rs\.?\s*([\d,.]+),\s*)?"
            r"GST-\s*(?:Extra\s*)?([\d,.]+)%\s*\|\s*([\d,.]+)",
            re.S | re.I,
        )
        for m in row_re.finditer(fin_text):
            nm, rk, bid_id = m.group(1).strip(), m.group(2), m.group(3)
            qty = _parse_num(m.group(4))
            basic = _parse_num(m.group(5))
            fr = _parse_num(m.group(9)) if m.group(9) else 0.0
            gst = _parse_num(m.group(10))
            tur = _parse_num(m.group(11))
            b = bidders.setdefault(
                bid_id,
                {"name": nm, "ranks": set(), "qty": 0.0, "basic": basic, "freights": set(), "gst": gst, "turs": set(), "is_group": False},
            )
            b["ranks"].add(rk)
            b["qty"] += qty
            b["freights"].add(fr)
            b["turs"].add(tur)

    sorted_bidders = sorted(
        bidders.items(),
        key=lambda kv: min(kv[1]["turs"]) if kv[1]["turs"] else float("inf"),
    )

    # Map Make/Brand from tech_md (stop before PO to be placed table)
    brand_map: dict[str, str] = {}
    if "| Make Brand" in tech_md:
        mb_block = re.split(r"\n\s*\|\s*(?:PO to be placed|GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| Make Brand", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in mb_block.splitlines():
            mb = re.match(r"^\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^\n|]+)", ln.strip())
            if mb:
                brand_map[mb.group(1)] = mb.group(2).strip()

    # Map per-bidder Udyam/UDIN/LocalContent and UVAM VendorID/PIN directly from verified facts
    bid_doc_details: dict[str, str] = {}
    bid_uvam_details: dict[str, str] = {}
    for ln in facts_text.splitlines():
        m_doc = re.search(r"\(`?BidId\s+(\d+)`?[^)]*\):\s*(.+)$", ln)
        if m_doc:
            bid_doc_details[m_doc.group(1)] = m_doc.group(2).strip()
        m_uv = re.search(r"Quote\s+`BidId\s+(\d+)`,\s*([^)]+)\):\s*(.+)$", ln)
        if m_uv:
            bid_uvam_details[m_uv.group(1)] = f"{m_uv.group(2).strip()}; {m_uv.group(3).strip()}"

    # Check Knowledge Base for prior tenders on same PL Code / UVAM Item ID
    kb = _load_kb(root)
    prior_matches: list[str] = []
    for tno, tinfo in kb.get("tenders", {}).items():
        if tno != tender_no and (tinfo.get("pl_code") == pl_code or (uvam_id != "?" and tinfo.get("uvam_id") == uvam_id)):
            prior_matches.append(
                f"- Prior Tender `{tno}` (`{tinfo.get('closing_date', '?')}`): LPR=`{tinfo.get('lpr_summary', 'N/A')}`, "
                f"Recommended=`{', '.join(tinfo.get('recommended_firms', [])[:3]) or 'N/A'}`"
            )

    lines: list[str] = [
        f"# DRAFT TC MINUTES — Tender No. {tender_no}",
        f"*Auto-generated from verified IREPS & eOffice source documents on {datetime.now().strftime('%d-%m-%Y %H:%M')} (fill `[TC Decision]` fields before signing).*",
        "",
        "## 1. Tender & NIT Snapshot",
        "| Field | Verified Source Value |",
        "| :--- | :--- |",
        f"| **Tender No. / PL Code / UVAM ID** | `{tender_no}` / PL `{pl_code}` / UVAM `{uvam_id}` |",
        f"| **Item Description** | {title} |",
        f"| **Closing Date & Corrigenda** | `{closing}` \\| {_fact_line('- **Corrigenda Issued').replace('- **Corrigenda Issued**: ', '') or 'Check NIT'} |",
        f"| **eOffice File** | Computer No. `{comp_no}`, File No. `{file_no}` |",
        f"| **Tendered Quantity Split** | {_fact_line('- **NIT Tendered Qty Split').replace('- **NIT Tendered Qty Split**: ', '') or '?'} |",
        f"| **Eligibility Basis** | {_fact_line('- **NIT Eligibility Basis').replace('- **NIT Eligibility Basis**: ', '') or '?'} |",
        f"| **MII / MSE Parameters** | {_fact_line('- **Procurement Class Restrictions').replace('- **Procurement Class Restrictions**: ', '') or '?'} |",
        f"| **Payment / F.O.R. / Inspection** | {_fact_line('- **Tender Payment Terms').replace('- **Tender Payment Terms**: ', '')} \\| {_fact_line('- **NIT F.O.R. Delivery Condition').replace('- **NIT F.O.R. Delivery Condition**: ', '')} \\| {_fact_line('- **NIT Inspection Clause').replace('- **NIT Inspection Clause**: ', '')} |",
        f"| **Delivery & Warranty** | {_fact_line('- **NIT Delivery Schedule').replace('- **NIT Delivery Schedule**: ', '')} \\| {_fact_line('- **Guarantee / Warranty Requirement').replace('- **Guarantee / Warranty Requirement**: ', '')} |",
        "",
        "## 2. Quantity Review & Funds / Indent Verification",
    ]
    for pref in ("- **Finance Quantity Vetting", "- **Stock Quantity Working Sheet", "- **Non-Stock Demand/Indent", "- **Total Quantity Reconciliation", "- **Quantity Review Status", "- **⚠️ TECHNICAL MEMBER CERTIFICATION"):
        fl = _fact_line(pref)
        if fl:
            lines.append(fl)

    lines.extend([
        "",
        "## 3. Summary of Offers Received & Pre-Evaluation Compliance",
        "| Rank | Firm (`BidId`) | UVAM Status | Qty | Basic (Rs.) | GST% | TUR (Rs.) | Make/Brand |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
    ])
    for bid_id, info in sorted_bidders:
        rks = "/".join(sorted(info["ranks"], key=_rank_sort_key))
        st = uvam_status.get(bid_id, "?")
        turs = ", ".join(f"{t:,.0f}" for t in sorted(info["turs"]))
        qty_str = "Group" if info.get("is_group") and info["qty"] == 0 else _fmt_qty(info["qty"])
        basic_str = "—" if info.get("is_group") and info["basic"] == 0 else f"{info['basic']:,.0f}"
        gst_str = "—" if info.get("is_group") and info["gst"] == 0 else f"{info['gst']:.0f}%"
        lines.append(
            f"| {rks} | {info['name']} (`{bid_id}`) | {st} | {qty_str} | {basic_str} | {gst_str} | {turs or '?'} | {brand_map.get(bid_id, '?')} |"
        )

    lines.append("")
    lines.append("**Pre-Evaluation Compliance Checks:**")
    for pref in (
        "- **Financial Tabulation Math",
        "- **Min 50% Quoted Quantity",
        "- **Local Content & MII Class Compliance",
        "- **Land Border Declaration",
        "- **EMD / Bid Securing Declaration",
        "- **10-Point Bidder Certificate",
        "- **F.O.R. Delivery Compliance",
        "- **Delivery Schedule Compliance",
        "- **Bidder Payment Terms Compliance",
        "- **Inspection Clause Compliance",
        "- **Guarantee / Warranty Compliance",
        "- **Responsiveness Clauses",
        "- **Bid-Rigging & Sister-Concern Check",
    ):
        fl = _fact_line(pref)
        if fl:
            lines.append(fl)

    lines.extend([
        "",
        "## 4. Deliberation on Shortlisted / Zone-of-Consideration Offers",
    ])
    # Include top 4 offers + first Approved offer + any MSE within 15% band
    min_tur = min((min(i["turs"]) for i in bidders.values() if i["turs"]), default=0.0)
    shortlist_ids: list[str] = [bid_id for bid_id, _ in sorted_bidders[:4]]
    for bid_id, _info in sorted_bidders:
        if bid_id in shortlist_ids:
            continue
        if uvam_status.get(bid_id, "") == "Approved":
            shortlist_ids.append(bid_id)
            break
    for bid_id, info in sorted_bidders:
        if bid_id in shortlist_ids:
            continue
        if min_tur > 0 and info["turs"] and min(info["turs"]) <= min_tur * 1.15:
            shortlist_ids.append(bid_id)
    shortlist = [(bid_id, bidders[bid_id]) for bid_id in shortlist_ids]
    # Pull actual per-bidder remarks from VERIFIED_FACTS.md instead of hardcoding compliance
    bid_land_border: dict[str, str] = {}
    bid_deviations: dict[str, str] = {}
    for ln in facts_text.splitlines():
        if not ln.startswith("| L"):
            continue
        parts = [c.strip() for c in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]
        if len(parts) >= 15:
            m_bid = re.search(r"`(\d{5,12})`", parts[3])
            if m_bid:
                bid_deviations[m_bid.group(1)] = parts[14] or "[Verify]"
    lb_line = _fact_line("- **Land Border Declaration")
    default_lb = lb_line.replace("- **Land Border Declaration**: ", "") if lb_line else "[Verify]"
    for idx, (bid_id, info) in enumerate(shortlist, 1):
        rks = "/".join(sorted(info["ranks"], key=_rank_sort_key))
        st = uvam_status.get(bid_id, "?")
        uv_info = bid_uvam_details.get(bid_id, f"UVAM=`{st}`")
        doc_info = bid_doc_details.get(bid_id, "See attached Udyam / Local Content certificates")
        lb_val = bid_land_border.get(bid_id, default_lb)
        dev_val = bid_deviations.get(bid_id, "[Verify from Tech Tabulation]")
        lines.extend([
            f"### 4.{idx} Offer of M/s. {info['name']} (`BidId: {bid_id}`, `{rks}`, UVAM: `{st}`)",
            f"- **Eligibility / UVAM / Make**: {uv_info} | Make/Brand=`{brand_map.get(bid_id, '?')}` | Land Border: {lb_val} | Deviations/Remarks: {dev_val}.",
            f"- **MII / Udyam / UDIN**: {doc_info}.",
            "- **TC Conclusion**: `[TC Decision: Recommended for Bulk / Developmental / MSE order / Passover]`",
            "",
        ])
    if len(sorted_bidders) > len(shortlist):
        lines.append(f"*Remaining {len(sorted_bidders) - len(shortlist)} higher offer(s) not deliberated being costlier.*")

    lines.extend([
        "",
        "## 5. Rate Reasonability (LPR & Earlier POs)",
        _fact_line("- **Current Tender PVC") or "- **Current Tender PVC**: Check NIT",
        _fact_line("- **PVC vs. Earlier Tender/PO") or "- **PVC vs. Earlier Tender/PO**: Check eOffice",
    ])
    if prior_matches:
        lines.append("**Learned Precedents from Finalized TCM Knowledge Base (`tcm_knowledge_base.json`):**")
        lines.extend(prior_matches)
    else:
        lines.append("- **Rate Justification**: `[TC Decision: Record LPR / Zonal PO comparison & rate reasonability]`")

    lines.extend([
        "",
        "## 6. Recommendation & Consignee-Wise Allocation",
        "| Consignee | Tender Qty | Recommended Firm (`BidId`) | Allocated Qty | Rate (AIR) |",
        "| :--- | ---: | :--- | ---: | ---: |",
    ])
    for cm in re.finditer(r"\|\s*Consignee\s*-\s*([^|\n]+?)\s*\|\s*Qty\s*\(Consignee\)\s*-\s*([\d.]+)\s*Numbers", fin_text, re.I):
        lines.append(f"| {cm.group(1).strip()} | {cm.group(2).strip()} | `[TC Decision]` | `[Qty]` | `[Rate]` |")

    lines.extend([
        "",
        "## 7. Undertaking & Signatures",
        "Undertaking by TC Members: *None of the Tender Committee members have any personal interest in any companies/agencies participating in the tender process.*",
        "",
        "| Convenor | Technical Member | Finance Member |",
        "| :--- | :--- | :--- |",
        "| `[Name / Designation / Date]` | `[Name / Designation / Date]` | `[Name / Designation / Date]` |",
        "",
    ])

    md_out = root / "DRAFT_TCM.md"
    md_text = "\n".join(lines)
    _atomic_write_text(md_out, md_text)
    html_out = root / "DRAFT_TCM.html"
    _atomic_write_text(html_out, render_markdown_html(md_text, title=f"Draft TC Minutes — {tender_no}"))
    return md_out


def learn_from_tcm(root: Path) -> Path:
    """Extract precedents, rationales, and recurring audit flags from finalized TCM into tcm_knowledge_base.json."""
    root = Path(root).expanduser().resolve()
    with attach_tender_log(root):
        return _learn_from_tcm_impl(root)


def _learn_from_tcm_impl(root: Path) -> Path:
    tc_text = _read(_find_file(root, ["01_TC_Minutes_Page.md"]))
    if not tc_text or len(tc_text.strip()) < 300:
        raise FileNotFoundError(f"Finalized/populated 01_TC_Minutes_Page.md not found in {root}")

    facts_text = _read(root / "VERIFIED_FACTS.md")
    nit_text = _read(_find_file(root, [], prefix="viewNitPdf"))
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    def _m(pat: str, src: str, default: str = "") -> str:
        m = re.search(pat, src, re.I)
        return re.sub(r"\s+", " ", m.group(1)).strip() if m else default

    tender_no = _m(r"Tender\s*No\s*[\t|:]+\s*([A-Z0-9-]+)", tc_text) or root.name
    pl_code = _m(r"\|\s*1\s*\|\s*(\d{8,12})\s*\|", plain_nit)
    uvam_id = _m(r"Item\s*Id\s*[:-]+\s*(\d+)", plain_nit)
    closing_dt = _m(r"Closing\s*Date/Time\s*[\t|:]+\s*(\d{2}/\d{2}/\d{4})", tc_text)
    tcm_status = _m(r"Current Status\s+([^\t\n]+)", tc_text)
    lpr_summary = _m(r"LPR Details\s+([^\n]{10,220})", tc_text)

    rec_firms = sorted(set(re.findall(r"([A-Z0-9 .,&()-]{4,50}\s*\[BidId\s*:\s*\d+\])\tL\d+\t(?!Passover)[^\t\n]+\t[\d.]+", tc_text, re.I)))
    warnings = [ln.strip() for ln in facts_text.splitlines() if "⚠️" in ln][:15]

    kb = _load_kb(root)
    kb["tenders"][tender_no] = {
        "tender_no": tender_no,
        "pl_code": pl_code,
        "uvam_id": uvam_id,
        "closing_date": closing_dt,
        "tcm_status": tcm_status,
        "lpr_summary": lpr_summary,
        "recommended_firms": rec_firms,
        "learned_at": datetime.now().isoformat(timespec="seconds"),
    }
    existing_lessons: list[str] = list(kb.get("lessons_learned", []))
    seen_lessons = set(existing_lessons)
    for w in warnings:
        entry = f"[{tender_no}] {w}"
        if entry not in seen_lessons:
            existing_lessons.append(entry)
            seen_lessons.add(entry)
    kb["lessons_learned"] = existing_lessons[-50:]

    kb_file = _kb_path(root)
    _atomic_write_text(kb_file, json.dumps(kb, indent=2))
    return kb_file


def scan_tcm_minutes_folder(
    minutes_dir: Path,
    out_dir: Path | None = None,
    max_pages: int = 25,
) -> tuple[Path, Path, dict[str, Any]]:
    """Scan a folder of TC Minute PDFs (incremental cache) and write a Markdown/HTML summary."""
    import pymupdf

    from tender_audit.policy_circulars import _RS_LETTER_RE, _classify_circular

    minutes_dir = Path(minutes_dir).expanduser().resolve()
    common_dir = Path(out_dir).expanduser().resolve() if out_dir else (Path.home() / "tenders" / "_common_docs")
    common_dir.mkdir(parents=True, exist_ok=True)
    cache_path = common_dir / "tcm_minutes_scan_cache.json"
    cache: dict[str, dict[str, Any]] = {}
    if cache_path.is_file():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cache = loaded
        except (OSError, ValueError):
            cache = {}

    pdfs = sorted(minutes_dir.rglob("*.pdf")) if minutes_dir.is_dir() else []
    new_count = 0
    skipped_count = 0
    rows: list[dict[str, Any]] = []
    for pdf in pdfs:
        try:
            st = pdf.stat()
        except OSError:
            continue
        key = str(pdf)
        prev = cache.get(key)
        if prev and prev.get("size") == st.st_size and prev.get("mtime") == int(st.st_mtime):
            rows.append(prev)
            skipped_count += 1
            continue
        try:
            doc = pymupdf.open(pdf)
            try:
                pages = len(doc)
                txt = "\n".join((pg.get_text("text") or "") for pg in doc[:max_pages])
            finally:
                doc.close()
        except (OSError, RuntimeError, ValueError) as exc:
            entry = {
                "file": str(pdf.relative_to(minutes_dir)),
                "size": st.st_size,
                "mtime": int(st.st_mtime),
                "pages": 0,
                "chars": 0,
                "scanned": False,
                "error": type(exc).__name__,
                "topics": [],
                "rs_letters": [],
            }
            cache[key] = entry
            rows.append(entry)
            new_count += 1
            continue

        rs_letters = sorted({m.group(1).upper() for m in _RS_LETTER_RE.finditer(txt)})[:10]
        topics = _classify_circular(txt[:15000])
        entry = {
            "file": str(pdf.relative_to(minutes_dir)),
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "pages": pages,
            "chars": len(txt.strip()),
            "scanned": len(txt.strip()) < 50,
            "error": "",
            "topics": topics,
            "rs_letters": rs_letters,
        }
        cache[key] = entry
        rows.append(entry)
        new_count += 1

    cache_path.write_text(json.dumps(cache, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Cross-check RS letters against cached Railway Board circulars if available
    rb_cached_letters: set[str] = set()
    pc_path = common_dir / "policy_circulars.json"
    if pc_path.is_file():
        try:
            pc_data = json.loads(pc_path.read_text(encoding="utf-8"))
            for c in pc_data.get("circulars") or []:
                if c.get("source") == "RB":
                    m_l = _RS_LETTER_RE.search(str(c.get("letter_no") or ""))
                    if m_l:
                        rb_cached_letters.add(m_l.group(1).upper())
        except (OSError, ValueError):
            pass

    scanned_cnt = sum(1 for r in rows if r.get("scanned"))
    err_cnt = sum(1 for r in rows if r.get("error"))
    lines = [
        "# TC Minutes Folder Scan Summary",
        "",
        f"Source folder: `{minutes_dir}`  ",
        f"Total PDFs: **{len(rows)}** · Newly scanned: **{new_count}** · Cached/unchanged: **{skipped_count}** · Image-only/scanned: **{scanned_cnt}** · Errors: **{err_cnt}**",
        "",
        "| File | Pages | Text | Topics | Cited RB Letters |",
        "|---|---:|---:|---|---|",
    ]
    for r in rows:
        fname = str(r["file"]).replace("|", "\\|")
        status = f"ERR ({r['error']})" if r.get("error") else ("*Scanned (<50c)*" if r.get("scanned") else f"{r.get('chars', 0):,}c")
        t_str = ", ".join(r.get("topics") or []) or "—"
        rs_parts = []
        for lno in r.get("rs_letters") or []:
            rs_parts.append(f"`{lno}` ✓" if lno in rb_cached_letters else f"`{lno}`")
        rs_str = ", ".join(rs_parts) or "—"
        lines.append(f"| {fname} | {r.get('pages', 0)} | {status} | `{t_str}` | {rs_str} |")

    md_text = "\n".join(lines) + "\n"
    md_out = common_dir / "TCM_MINUTES_SCAN.md"
    html_out = common_dir / "TCM_MINUTES_SCAN.html"
    _atomic_write_text(md_out, md_text)
    _atomic_write_text(html_out, render_markdown_html(md_text, title="TC Minutes Folder Scan Summary"))
    stats = {
        "total": len(rows),
        "new": new_count,
        "skipped": skipped_count,
        "scanned": scanned_cnt,
        "errors": err_cnt,
    }
    return md_out, html_out, stats
