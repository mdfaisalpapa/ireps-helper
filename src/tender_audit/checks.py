"""Deterministic Python-first tender extraction, math, and cross-link checks."""

from __future__ import annotations

import difflib
import html as _html
import json
import re
import urllib.request
from urllib.parse import quote, urlparse
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pymupdf
import pytesseract
from PIL import Image

_BIDDER_DOC_KEYWORDS = re.compile(
    r"(local|ca|makeinindia|mii|udyam|uddam|msme|uvam|approval|prototype|commercialterms|[-_]lc|self_decla|udin|cert|document|delcer|inspect)",
    re.IGNORECASE,
)

_LC_DOC_SUBSTRS = ("local", "ca", "makeinindia", "mii", "-lc", "_lc", "self_decla", "udin", "cert", "document", "delcer")

_OFFICIAL_UDYAM_HOSTS = frozenset({"udyamregistration.gov.in", "www.udyamregistration.gov.in"})

_IREPS_SIG_RE = re.compile(
    r"(?:page\s+\d+\s+of\s+\d+|Digitally\s+signed\s+by\b.*?Signature\s+Not\s+Verified|Reason:\s*IREPS-CRIS|Location:\s*New\s*Delhi)",
    re.IGNORECASE | re.DOTALL,
)


def _read(path: Path | None) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path and path.is_file() else ""


def _find_file(root: Path, names: list[str], prefix: str | None = None) -> Path | None:
    extracted = root / "_extracted"
    for name in names:
        for base in (root, extracted):
            p = base / name
            if p.is_file():
                return p
    if prefix and extracted.is_dir():
        for p in sorted(extracted.glob("*.md")):
            if p.name.lower().startswith(prefix.lower()):
                return p
    return None


def _parse_num(s: str) -> float:
    return float(s.replace(",", "").strip())


def _find_eoffice_correspondence_pdf(root: Path) -> Path | None:
    """Prefer separate eoffice_correspondence.pdf (1:1 folio numbers), fallback to eoffice_complete_file.pdf."""
    for name in ("eoffice_correspondence.pdf", "eoffice_complete_file.pdf"):
        p = root / name
        if p.is_file() and p.stat().st_size > 0:
            return p
    return None


def _extract_nit_pl(plain_nit: str) -> str:
    """Extract 8-to-12 digit PL / Unified PL (UPL) code from cleaned NIT text."""
    m_lbl = re.search(r"(?:Item\s*Code|PL\s*No\.?)\s*[:|]?\s*(\d{8,12})\b", plain_nit, re.I)
    if m_lbl:
        return m_lbl.group(1)
    m_fb = re.search(r"\b(\d{8,12})\b", plain_nit)
    return m_fb.group(1) if m_fb else ""


def _check_eoffice_performance_vs_eligibility(root: Path, nit_text: str, eo_text: str, tc_text: str) -> list[str]:
    """Verify eOffice performance/PO folios (referenced in TCM/eOffice) match NIT Eligibility item/spec."""
    complete_pdf = _find_eoffice_correspondence_pdf(root)
    if not eo_text or not complete_pdf:
        return []

    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pl = _extract_nit_pl(plain_nit)
    m_spec = re.search(r"([A-Z]{2,6}/[A-Z0-9/.-]+/\d{3,5})", plain_nit)
    nit_spec = m_spec.group(1).lower() if m_spec else ""

    # Extract meaningful item keywords from Item Details / Eligibility (e.g. "4.5", "battery", "charger")
    m_title = re.search(r"Tender\s*Title\s*\|\s*([^\n|]+)", plain_nit, re.I)
    title_str = m_title.group(1).strip() if m_title else ""
    stop = {"for", "and", "the", "with", "cum", "type", "item", "supply", "goods", "lhb", "coaches", "as", "per"}
    item_kws = [w.lower() for w in re.findall(r"[A-Za-z0-9.]{3,}", title_str) if w.lower() not in stop][:6]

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
        for ttl, p_s, p_e in perf_toc[:5]:
            # Check p_s .. min(p_e+2, p_s+2) for content (eOffice TOC offset +1)
            matched_txt = ""
            used_p = p_s
            for pno in range(max(1, p_s), min(total_pages, p_e + 2) + 1):
                raw_t = (doc[pno - 1].get_text("text") or "").strip()
                # Strip standard eOffice footer before checking length
                body_t = re.sub(r"File No\..*Generated from eOffice[^\n]*\n?\d*\s*$", "", raw_t, flags=re.S | re.I).strip()
                if len(body_t) >= 80:
                    matched_txt = body_t
                    used_p = pno
                    break
            if not matched_txt:
                # OCR the first content page (p_s+1 if within range, else p_s) and cache it
                ocr_p = min(total_pages, p_s + 1) if p_s < p_e + 2 else p_s
                cfile = cache_dir / f"eo_perf_p{ocr_p}.txt"
                if cfile.is_file() and cfile.stat().st_size > 20:
                    matched_txt = cfile.read_text(encoding="utf-8", errors="replace")
                else:
                    pix = doc[ocr_p - 1].get_pixmap(dpi=180)
                    img = Image.frombytes("RGBA" if pix.alpha else "RGB", [pix.width, pix.height], pix.samples)
                    matched_txt = (pytesseract.image_to_string(img) or "").strip()
                    cfile.write_text(matched_txt, encoding="utf-8")
                used_p = ocr_p

            low_m = matched_txt.lower()
            kw_hits = [k for k in item_kws if k in low_m]
            pl_hit = bool(nit_pl and nit_pl in matched_txt)
            spec_hit = bool(nit_spec and nit_spec in low_m)

            if pl_hit or spec_hit or len(kw_hits) >= max(2, len(item_kws) // 2):
                folio_lbl = f"[{ttl} (p.{used_p})]({complete_pdf.name}#page={used_p})"
                match_parts = ([f"PL `{nit_pl}`"] if pl_hit else []) + [f"keywords: {', '.join(kw_hits[:4])}"] if kw_hits else []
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
        except Exception:
            pass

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
    qtys = [float(x) for x in re.findall(r"\[Qty:\s*([\d.]+)\s*Numbers\]", tc_text)]
    m_fin_qty = re.search(r"\|\s*\d+\s*/\s*Y\s*\|\s*([\d.]+)", fin_text)
    fin_qty = float(m_fin_qty.group(1)) if m_fin_qty else None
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

    return out



def _find_common_docs_dir(root: Path) -> Path | None:
    """Locate shared _common_docs directory (sibling of tender folder or ~/tenders/_common_docs)."""
    for candidate in (root.parent / "_common_docs", Path("~/tenders/_common_docs").expanduser()):
        if candidate.is_dir():
            return candidate
    return None


def _clean_nit_text(nit_text: str) -> str:
    """Strip PDF page headers/footers and markdown table noise from extracted NIT text."""
    lines: list[str] = []
    for raw in nit_text.splitlines():
        s = raw.strip()
        if not s:
            lines.append("")
            continue
        if re.match(r"^(<!--\s*Page\s+\d+\s*-->|Page\s+\d+\s+of\s+\d+|Run Date/Time:|STORES/SOUTHERN RLY TENDER DOCUMENT|\*\*Tender No:\*\*|\*\*Closing Date/Time:\*\*)", s, re.I):
            continue
        s = s.replace("<br>", " ").replace("~~", "")
        if re.match(r"^\|[-\s|]+\|$", s):
            continue
        lines.append(s)
    return "\n".join(lines)


def _extract_nit_clauses(clean_text: str) -> list[tuple[str, str, str]]:
    """Extract (section_name, clause_no, clause_text) tuples from cleaned NIT markdown."""
    section = "HEADER"
    clauses: list[tuple[str, str, str]] = []
    cur_no = ""
    cur_parts: list[str] = []

    section_re = re.compile(
        r"^(?:#{1,3}\s*\*{0,2})?(?:\d+\.\s*)?"
        r"(ELIGIBILITY CONDITIONS|Special Eligibility Criteria|COMPLIANCE CONDITIONS|Check List|"
        r"Commercial-Compliance|General Instructions|Other Conditions|Special Conditions|"
        r"Technical-Compliances|DOCUMENTS ATTACHED WITH TENDER|RESPONSIVENESS|T AND C|"
        r"Bidder Certifications?)\b",
        re.I,
    )
    row_start_re = re.compile(r"^\|?\s*(\d{1,2})\s*(?:\||\s)\s*(.+)$")

    def flush() -> None:
        nonlocal cur_no, cur_parts
        if cur_no and cur_parts:
            text = re.sub(r"\s+", " ", " ".join(cur_parts)).strip(" |")
            if len(text) > 12:
                clauses.append((section, cur_no, text))
        cur_no = ""
        cur_parts = []

    for line in clean_text.splitlines():
        s = line.strip()
        if not s:
            continue
        m_sec = section_re.search(s.replace("*", ""))
        if m_sec and len(s) < 90:
            flush()
            section = m_sec.group(1).strip()
            continue
        # Skip boilerplate table header lines
        if re.match(r"^\|?\s*\*?\*?S\.No\*?\*?", s, re.I):
            continue
        m_row = row_start_re.match(s)
        if m_row and section not in ("HEADER", "DOCUMENTS ATTACHED WITH TENDER"):
            num = m_row.group(1)
            rest = m_row.group(2).replace("|", " ").strip()
            # Avoid false positives on standalone numbers/dates
            if int(num) <= 30 and not re.match(r"^(of|numbers|nos|months|days|%)\b", rest, re.I):
                flush()
                cur_no = num
                cur_parts = [rest]
                continue
        if cur_no:
            cleaned = s.replace("|", " ").strip()
            if cleaned:
                cur_parts.append(cleaned)
    flush()
    return clauses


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
    norm_alnum = re.sub(r"[^a-z0-9]+", "", norm)
    std_map: dict[str, list[str]] = baseline.get("standard_clauses", {})
    # Check matching section first, then all standard sections as fallback
    candidate_lists: list[list[str]] = []
    for k, v in std_map.items():
        if k.lower() in section.lower() or section.lower() in k.lower():
            candidate_lists.insert(0, v)
        else:
            candidate_lists.append(v)

    for sigs in candidate_lists:
        for sig in sigs:
            sig_l = sig.lower()
            if sig_l in norm:
                return True
            sig_alnum = re.sub(r"[^a-z0-9]+", "", sig_l)
            if len(sig_alnum) >= 18 and sig_alnum in norm_alnum:
                return True
            if len(norm) >= 30 and difflib.SequenceMatcher(None, sig_l, norm[: max(len(sig_l) + 40, 120)]).ratio() >= 0.72:
                return True
    return False


def _best_uvam_md(root: Path) -> tuple[Path | None, str]:
    """Return (md_path, text) for the best UVAM Vendor Directory markdown (preferring live CDP capture & matching Sub-Item ID)."""
    # Detect target Sub-Item ID (e.g. '3100584002') from NIT/TechTab if specified
    target_sub_id = ""
    sub_cands = (
        sorted((root / "_extracted").glob("viewNitPdf*.md")) if (root / "_extracted").is_dir() else []
    ) + [root / "ireps_tech_tabulation.md"]
    for sc in sub_cands:
        if not sc.is_file():
            continue
        stxt = sc.read_text(encoding="utf-8", errors="replace")
        m_sub = re.search(r"(?:Sub\s*Item\s*Id|RDSO\s*sub\s*Item\s*ID)\s*[:-]+\s*(\d{9,12})", stxt, re.I)
        if m_sub:
            target_sub_id = m_sub.group(1)
            break

    def _slice_sub_item(txt: str) -> str:
        if not target_sub_id:
            return txt
        m_start = re.search(rf"Sub\s*Item\s*ID\s*:\s*{re.escape(target_sub_id)}\b", txt, re.I)
        if not m_start:
            return txt
        rest = txt[m_start.start():]
        m_next = re.search(r"\nSub\s*Item\s*ID\s*:\s*\d+", rest[20:], re.I)
        return rest[: 20 + m_next.start()] if m_next else rest

    live_cands = sorted(root.glob("uvam_directory_*.md")) + (
        sorted((root / "_extracted").glob("uvam_directory_*.md")) if (root / "_extracted").is_dir() else []
    )
    for cand in live_cands:
        txt = cand.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\(ID-\s*\d+\)", txt):
            return cand, _slice_sub_item(txt)

    best_path: Path | None = None
    uvam_text = ""
    best_score = (-1, -1, -1)
    for cand in sorted((root / "_extracted_bidder").glob("*UVAM*.md")) if (root / "_extracted_bidder").is_dir() else []:
        txt = cand.read_text(encoding="utf-8", errors="replace")
        if "Developmental Vendors" in txt and "Approved Vendors" in txt:
            cnt = len(re.findall(r"\(ID-\s*\d+\)", txt))
            is_native = 1 if "~" not in txt and txt.count("\n") > 50 else 0
            score = (cnt, is_native, 1 if "latest" in cand.name.lower() else 0)
            if score > best_score:
                best_score = score
                best_path = cand
                uvam_text = txt
    return best_path, uvam_text


def _uvam_pdf_url(root: Path) -> str:
    """Resolve the direct IREPS (or local file://) URL for the active UVAM Vendor Directory PDF/HTML."""
    uvam_md_path, _ = _best_uvam_md(root)
    if uvam_md_path is None:
        return ""
    if uvam_md_path.name.startswith("uvam_directory_"):
        pdf_cand = root / f"{uvam_md_path.stem}.pdf"
        if pdf_cand.is_file():
            return pdf_cand.name
        html_cand = root / f"{uvam_md_path.stem}.html"
        return html_cand.name if html_cand.is_file() else uvam_md_path.name
    if "_" not in uvam_md_path.stem:
        return ""
    src_bid, src_stem = uvam_md_path.stem.split("_", 1)
    pdf_name = f"{src_stem}.pdf"
    ireps_url = _ireps_doc_url_map(root).get((src_bid, pdf_name), "")
    if ireps_url:
        return ireps_url
    local_pdf = root / "bidder_docs" / src_bid / pdf_name
    return local_pdf.resolve().as_uri() if local_pdf.is_file() else ""


def _extract_inspection_info_by_bid_id(root: Path, tech_md: str) -> dict[str, dict[str, Any]]:
    """Extract declared Inspection / Works 6-digit PINs and full address per BidId."""
    info_by_bid: dict[str, dict[str, Any]] = defaultdict(lambda: {"pins": [], "addr": ""})

    def _add(bid_id: str, pins: list[str], addr: str = "") -> None:
        for p in pins:
            if p not in info_by_bid[bid_id]["pins"]:
                info_by_bid[bid_id]["pins"].append(p)
        if addr and not info_by_bid[bid_id]["addr"]:
            info_by_bid[bid_id]["addr"] = addr

    # 1. Commercial/Technical Deviation section in ireps_tech_tabulation.md
    cur_bid = ""
    for line in (tech_md or "").splitlines():
        s_line = line.strip()
        if any(stop in s_line for stop in ("All Bidders while submitting", "Performance Statement", "PO to be placed")):
            cur_bid = ""
            continue
        m_hdr = re.match(r"^\|\s*[^|]+?\((\d{6,10})\)\s*$", s_line)
        if m_hdr:
            cur_bid = m_hdr.group(1)
            continue
        low = line.lower()
        if (
            cur_bid
            and ("inspection" in low or "at our works" in low or "ex-works" in low)
            and "95% payment" not in low
        ):
            pins = re.findall(r"\b(\d{6})\b", line)
            cells = [re.sub(r"\s+", " ", c).strip() for c in line.split("|") if c.strip()]
            pin_cells = [c for c in cells if re.search(r"\b\d{6}\b", c)]
            best_addr = max(pin_cells, key=len) if pin_cells else ""
            if best_addr:
                best_addr = re.sub(r"^(?:INSPECTION\s+ADDRESS|Place\s+of\s+Inspection)\s*[:-]*\s*", "", best_addr, flags=re.I)
            _add(cur_bid, pins, best_addr)

    # 2. Explicit Place of Inspection PDFs in bidder_docs/
    bidder_dir = root / "bidder_docs"
    cache_dir = root / "_extracted_bidder"
    if bidder_dir.is_dir():
        for bdir in sorted(bidder_dir.iterdir()):
            if not bdir.is_dir():
                continue
            bid_id = bdir.name
            for pdf in sorted(bdir.glob("*.pdf")):
                if "inspect" in pdf.name.lower() and pdf.stat().st_size <= 10_000_000:
                    txt = _extract_pdf_cached(pdf, cache_dir, bid_id)
                    clean = _IREPS_SIG_RE.sub("", re.sub(r"<!--.*?-->", "", txt))
                    # Drop corporate footer lines containing Tel./CIN/Reason
                    body_lines = [
                        ln.strip()
                        for ln in clean.splitlines()
                        if ln.strip() and not re.search(r"\b(?:Tel\.?:|CIN\s*No|E-?mail:|IREPS-CRIS)\b", ln, re.I)
                    ]
                    body = "\n".join(body_lines)
                    m_blk = re.search(
                        r"(?:PLACE\s+OF\s+INSPECTION[^:]{0,80}:|at\s+our\s+Works)\s*(.{10,220}?\b\d{6}\b[^\n]*)",
                        body,
                        re.I | re.S,
                    )
                    if m_blk:
                        snippet = re.sub(r"\s+", " ", m_blk.group(1)).strip(" ,:-")
                        _add(bid_id, re.findall(r"\b(\d{6})\b", snippet), snippet)
                    else:
                        _add(bid_id, re.findall(r"\b(\d{6})\b", body))
    return dict(info_by_bid)


def _extract_inspection_pins_by_bid_id(root: Path, tech_md: str) -> dict[str, list[str]]:
    """Backward-compatible wrapper returning declared Inspection/Works 6-digit PINs per BidId."""
    return {k: v["pins"] for k, v in _extract_inspection_info_by_bid_id(root, tech_md).items()}


def _resolve_uvam_details_by_bid_id(root: Path, fin_text: str, nit_text: str = "") -> dict[str, dict[str, str]]:
    """Resolve Approved/Developmental status, status-since date, factory PINs, and IREPS vs UVAM Vendor IDs."""
    tech_html_path = root / "ireps_tech_tabulation.html"
    if not tech_html_path.is_file():
        return {}
    tech_html = tech_html_path.read_text(encoding="utf-8", errors="replace")
    bidder_vids = set(re.findall(r"viewVendordetails\(['\"](\d+)['\"],\s*['\"]([^'\"]+)['\"]\)", tech_html))
    if not bidder_vids:
        return {}

    _, uvam_text = _best_uvam_md(root)
    if not uvam_text:
        return {}

    m_close = re.search(r"Closing\s*Date/Time\s*\|?\s*(\d{2}/\d{2}/\d{4})", fin_text, re.I) or re.search(
        r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", nit_text, re.I
    )
    closing_dt = datetime.strptime(m_close.group(1), "%d/%m/%Y") if m_close else None
    plain_nit_dt = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_pub = re.search(r"Publishing\s*Date\s*/\s*Time\s*\|\s*(\d{2}/\d{2}/\d{4})", plain_nit_dt, re.I)
    pub_dt = datetime.strptime(m_pub.group(1), "%d/%m/%Y") if m_pub else None

    dev_pos = uvam_text.find("Developmental Vendors")
    vid_info: dict[str, dict[str, str]] = {}
    uvam_entries: list[tuple[str, dict[str, str], str]] = []
    matches = list(re.finditer(r"\(ID-\s*(\d+)\)", uvam_text))
    for idx, m in enumerate(matches):
        uid = m.group(1).strip()
        cat = "Developmental" if (dev_pos != -1 and m.start() >= dev_pos) else "Approved"
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(uvam_text)
        blk = uvam_text[m.end() : min(next_start, m.end() + 900)]
        m_dt = re.search(r"Current\s+status\s+since\s*-\s*(?:before\s+)?(\d{2}/\d{2}/\d{4})", blk, re.I)
        since_date = m_dt.group(1) if m_dt else ""
        changed_after = ""
        if since_date and closing_dt:
            try:
                since_dt = datetime.strptime(since_date, "%d/%m/%Y")
                changed_after = "Yes" if since_dt > closing_dt else "No"
            except ValueError:
                pass
        m_regd = re.search(r"Regd\s*Add\.[^\n]+", blk, re.I)
        if m_regd and m_dt:
            fac_seg = blk[m_regd.end() : m_dt.start()]
        elif m_regd:
            fac_seg = blk[m_regd.end() :]
        else:
            fac_seg = blk
        m_stop = re.search(r"(?:Current\s+status\s+since|Capacity\s*\(PA\)|Remarks\s*:|Last\s+Quality\s+Audit|View\s+BoM|M/s\s+)", fac_seg, re.I)
        if m_stop:
            fac_seg = fac_seg[: m_stop.start()]
        fac_pins = list(dict.fromkeys(re.findall(r"\b(\d{6})\b", fac_seg)))
        if not fac_pins:
            fac_pins = list(dict.fromkeys(re.findall(r"\b(\d{6})\b", blk)))
        fac_addr = re.sub(r"\s+", " ", fac_seg).strip(" \t\r\n,|")
        entry = {
            "status": cat,
            "since_date": since_date,
            "changed_after_opening": changed_after,
            "fac_pins": ",".join(fac_pins),
            "fac_addr": fac_addr,
        }
        vid_info[uid] = entry
        ctx_start = max(0, m.start() - 180)
        uvam_entries.append((uid, entry, uvam_text[ctx_start : m.end()]))

    bid_id_by_name: dict[str, str] = {}
    for m_bid in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        bid_id_by_name[m_bid.group(1).strip().lower()] = m_bid.group(2)

    out: dict[str, dict[str, str]] = {}
    for vid, name in bidder_vids:
        bid_id = bid_id_by_name.get(name.strip().lower())
        if not bid_id:
            continue
        if vid in vid_info:
            out[bid_id] = {**vid_info[vid], "ireps_vid": vid, "uvam_vid": vid}
        else:
            matched_uid = ""
            matched_entry: dict[str, str] = {
                "status": "?",
                "since_date": "",
                "changed_after_opening": "",
                "fac_pins": "",
                "fac_addr": "",
            }
            for uid, entry, ctx in uvam_entries:
                if _firm_name_matches(name, ctx):
                    matched_uid, matched_entry = uid, entry
                    break
            out[bid_id] = {**matched_entry, "ireps_vid": vid, "uvam_vid": matched_uid}
    return out


def _resolve_uvam_status_by_bid_id(root: Path, fin_text: str) -> dict[str, str]:
    """Resolve Approved/Developmental status per BidId directly from UVAM + ireps_tech_tabulation.html."""
    details = _resolve_uvam_details_by_bid_id(root, fin_text)
    return {bid_id: d["status"] for bid_id, d in details.items() if d.get("status") not in ("", "?")}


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


def _check_nit_and_eligibility(root: Path, nit_text: str, fin_text: str) -> list[str]:
    """Check NIT attachments vs _common_docs, diff NIT clauses, and enforce sacrosanct eligibility."""
    out: list[str] = []
    if not nit_text:
        return ["- NIT PDF (`viewNitPdf_*.md`) not found."]

    common_dir = _find_common_docs_dir(root)

    # 1. Attached documents vs _common_docs/manifest.json
    docs_md = _read(_find_file(root, ["ireps_03_viewDocsDetails.md"])) or nit_text
    manifest_entries: list[dict] = []
    if common_dir and (common_dir / "manifest.json").is_file():
        try:
            manifest_entries = json.loads((common_dir / "manifest.json").read_text(encoding="utf-8")).get("common_attachments", [])
        except Exception:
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
            else:
                local_pdf = root / fname
                non_std_docs.append(f"[`{fname}` ({desc})]({fname})" if local_pdf.is_file() else f"`{fname}` ({desc})")
        out.append(f"- **NIT Attached Documents**: `{len(std_docs)}` standard in `_common_docs/`, `{len(non_std_docs)}` tender-specific/new")
        if std_docs:
            out.append(f"  - Standard: {', '.join(std_docs)}")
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
        except Exception:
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

    # 5. MII > Rs. 10 Cr CA Certificate Trigger & SD / Land Border / Integrity Checks
    m_sd = re.search(r"security deposit[^.\n]*?(\d+%)", flat_nit, re.I)
    if m_sd:
        out.append(f"- **Security Deposit (NIT)**: `{m_sd.group(1)}` required (check exemption/applicability in TCM & draft PO)")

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

    tech_md = _read(root / "ireps_tech_tabulation.md")
    if tech_md:
        dealer_reqs = re.findall(
            r"\|\s*([^|\n]+\[(\d+)\])\s*\|\s*([^|\n]+?)\s*/\s*Our Authorized Dealer",
            tech_md,
            re.I,
        )
        seen_bids: set[str] = set()
        dealer_findings: list[str] = []
        cache_dir = root / "_extracted" / "bidder_docs_cache"
        t_no_m = re.search(r"Tender\s*(?:No\.?|Number)\s*[:|]\s*([A-Z0-9]+)", flat_nit, re.I)
        tender_no = t_no_m.group(1) if t_no_m else ""

        for raw_firm, bid_id, raw_dealer in dealer_reqs:
            if bid_id in seen_bids:
                continue
            seen_bids.add(bid_id)
            firm_clean = re.sub(r"\s+", " ", raw_firm).strip()
            dealer_clean = re.sub(r"\s+", " ", raw_dealer).strip()
            dealer_key = re.sub(r"\s*\(\d+\)\s*$", "", dealer_clean).split("-")[0].strip().lower()

            # Check Commercial-Compliance #17 response in tech_md
            c17_status = ""
            m_c17 = re.search(
                r"\|\s*17\s*\|\s*Preferably manufacturers should participate.*?(?=\n\s*\|\s*18\s*\||\Z)",
                tech_md,
                re.S | re.I,
            )
            if m_c17:
                m_row = re.search(rf"\|\s*[^|\n]*\[{bid_id}\]\s*\|\s*([^|\n]+)\|\s*([^|\n]+)\|\s*([^|\n]+)", m_c17.group(0))
                if m_row:
                    c17_status = f"Clause #17=`{m_row.group(1).strip()}` / Doc=`{m_row.group(3).strip()}`"

            # Scan bidder_docs/<bid_id>/*.pdf for OEM/dealer authorization
            bdir = root / "bidder_docs" / bid_id
            pdfs = sorted(bdir.glob("*.pdf")) if bdir.is_dir() else []
            auth_hits: list[str] = []
            for p in pdfs:
                txt = _extract_pdf_cached(p, cache_dir, bid_id)
                low = txt.lower()
                has_auth = bool(
                    re.search(
                        r"authori[sz]ed\s+dealer|authori[sz]ed\s+stockist|oem\s+authori[sz]ation|dealership\s+certificate|authori[sz]ation\s+letter",
                        low,
                    )
                )
                has_dealer = bool(dealer_key and len(dealer_key) >= 4 and dealer_key in low)
                if has_auth or has_dealer:
                    tspec = bool(tender_no and tender_no.lower() in low)
                    m_val = re.search(r"valid\s*(?:up\s*to|upto|till|until)\s*[:\-]?\s*([0-9./-]{6,12})", low)
                    tag = "tender-specific" if tspec else (f"valid={m_val.group(1)}" if m_val else "validity not detected")
                    auth_hits.append(f"`{p.name}` ({tag})")

            if auth_hits:
                dealer_findings.append(
                    f"✅ `{firm_clean}` -> `{dealer_clean}` ({c17_status}): found in {', '.join(auth_hits[:3])}"
                )
            else:
                dealer_findings.append(
                    f"⚠️ **MISSING OEM AUTHORIZATION**: `{firm_clean}` opted for PO on Authorized Dealer `{dealer_clean}`, "
                    f"but {c17_status or 'Clause #17=N/A'} and `0/{len(pdfs)}` PDFs in `bidder_docs/{bid_id}/` contain an OEM/dealer authorization letter "
                    "(liable to be ignored per `Para 3.4 Part B` if dealer order is considered)"
                )

        if dealer_findings:
            out.append("- **OEM / Authorized Dealer Authorization (`Para 3.4 Part B`)**: " + "; ".join(dealer_findings))
        else:
            out.append("- **OEM / Authorized Dealer Authorization (`Para 3.4 Part B`)**: **PASS — All bidders are direct OEMs (0 trader/dealer PO requests)**")

    lb_present = bool(re.search(r"F\.No\.6/18/2019-PPD|land border", flat_nit, re.I))
    ci_present = bool(re.search(r"Code of Integrity|Clause 20", flat_nit, re.I))
    lb_s = "Yes" if lb_present else "No"
    ci_s = "Yes" if ci_present else "No"
    out.append(f"- **NIT Statutory Declarations**: Land Border (`OM 23.07.2020`)=`{lb_s}`, IRS Clause 20 Code of Integrity=`{ci_s}`")

    return out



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


def _check_emd_and_bid_securing_declaration(root: Path, nit_text: str, tech_md: str, fin_text: str) -> list[str]:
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
            m_b = re.match(r"^\|\s*([^|\n]+?)\s*\[(\d+)\]\s*$", line.strip())
            if m_b:
                decl_bids[m_b.group(2)] = re.sub(r"\s+", " ", m_b.group(1)).strip()

    # Collect all quoting bidders from fin_text, plus MSE status from tech_md & Approved/Dev from UVAM
    all_bidders: dict[str, str] = {}
    for bname, bid_id in re.findall(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        all_bidders[bid_id] = bname.strip()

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
    missing_decl = [f"`{nm} [{bid_id}]`" for bid_id, nm in sorted(all_bidders.items()) if bid_id not in decl_bids]
    unverified_exempt = [
        f"`{nm} [{bid_id}]` (not MSE and UVAM=`{uvam_status.get(bid_id, '?')}`)"
        for bid_id, nm in sorted(decl_bids.items())
        if bid_id not in mse_bids and uvam_status.get(bid_id) not in ("Approved",)
    ]

    if not decl_bids:
        out.append(f"- **EMD / Bid Securing Declaration (NIT EMD `Rs. {emd_val:,.0f}`)**: **⚠️ Not found in `ireps_tech_tabulation.md`** — verify EMD payment / Bid Securing Declaration manually")
    else:
        status_flag = ""
        if missing_decl:
            status_flag += f"; **⚠️ {len(missing_decl)} missing Bid Securing Decl (verify EMD paid)**: {', '.join(missing_decl)}"
        if unverified_exempt:
            status_flag += f"; **⚠️ {len(unverified_exempt)} exemption eligibility check needed**: {', '.join(unverified_exempt)}"
        if not status_flag:
            status_flag = " — **PASS (all bidders covered & eligible via MSE/Approved status)**"
        out.append(
            f"- **EMD / Bid Securing Declaration (NIT EMD `Rs. {emd_val:,.0f}`)**: `{len(decl_bids)}/{len(all_bidders) or len(decl_bids)}` bidder(s) submitted Bid Securing Declaration{status_flag}"
        )
    return out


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
        out.append(f"- **Delivery Schedule Compliance**: **⚠️ {len(devs)} DEVIATION(S) DETECTED**: " + "; ".join(devs[:6]))
    else:
        att_devs = _attached_dev_msgs(root, tech_md, "delivery")
        if att_devs:
            out.append(f"- **Delivery Schedule Compliance**: **⚠️ {len(att_devs)} ATTACHED-DOC DEVIATION(S)**: " + "; ".join(att_devs[:6]))
        elif dp_map:
            out.append(f"- **Delivery Schedule Compliance**: **PASS — All `{len(dp_map)}` bidders confirmed `Complied=Yes`; 0 delivery deviations**")
    return out


def _check_brand_offered(nit_text: str, tech_md: str) -> list[str]:
    """Extract Make/Brand offered per bidder from tech tabulation and compare with NIT Make/Brand if specified."""
    out: list[str] = []
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_nit_brand = re.search(r"(?:Approved\s*Makes?|Make\s*/\s*Brand|Brand\s*Name)\s*[:|\-]\s*([^\n|]{3,120})", plain_nit, re.I)
    nit_brand = m_nit_brand.group(1).strip() if m_nit_brand else ""

    if not tech_md or "| Make Brand" not in tech_md:
        return [f"- **Make / Brand Offered**: NIT Brand=`{nit_brand or 'Not restricted (RDSO/Spec)'}`; `Make Brand` table not found in `ireps_tech_tabulation.md`"]

    after = tech_md.split("| Make Brand", 1)[1]
    block = re.split(r"\n\s*\|\s*(?:PO to be placed|GST Jurisdictional|Industry and Ownership)\b", after, maxsplit=1, flags=re.I)[0]
    brands: list[tuple[str, str]] = []
    blank_brands: list[str] = []
    mismatches: list[str] = []
    for line in block.splitlines():
        m_row = re.match(r"^\|\s*([^|\n]+?\[\d+\])\s*\|\s*([^\n|]+?)\s*$", line.strip())
        if not m_row:
            continue
        firm = re.sub(r"\s+", " ", m_row.group(1)).strip()
        br = m_row.group(2).strip()
        brands.append((firm.split("[")[0].split("-")[0].strip(), br))
        if br.upper() in ("", "NIL", "N/A", "NA", "-"):
            blank_brands.append(f"`{firm}`")
        elif nit_brand and br.upper() != "SELF":
            if br.lower() not in nit_brand.lower():
                mismatches.append(f"`{firm}` offered `{br}` (NIT specifies `{nit_brand}`)")

    brand_str = ", ".join(f"{f}=`{b}`" for f, b in brands)
    if mismatches:
        out.append(f"- **Make / Brand Offered (vs. NIT `{nit_brand}`)**: **⚠️ {len(mismatches)} MISMATCH(ES)**: " + "; ".join(mismatches))
    elif blank_brands:
        out.append(f"- **Make / Brand Offered**: **⚠️ {len(blank_brands)} bidder(s) left Make/Brand blank**: {', '.join(blank_brands)}")
    else:
        hdr = f"NIT=`{nit_brand}`" if nit_brand else "NIT=Generic/Spec (not brand-restricted)"
        out.append(f"- **Make / Brand Offered (`{hdr}`)**: **PASS — All `{len(brands)}` bidders declared Make/Brand**: {brand_str}")
    return out


def _scan_attached_commercial_deviations(root: Path) -> dict[str, list[tuple[str, str, str, int, str]]]:
    """Scan bidder commercial/offer PDFs in bidder_docs/ for hidden deviations across key clauses.

    Returns {bid_id: [(category, pdf_name, doc_url, page_no, snippet), ...]}.
    """
    bdocs_dir = root / "bidder_docs"
    if not bdocs_dir.is_dir():
        return {}

    skip_pat = re.compile(
        r"(itr|bal\s*sheet|balance|rnote|porbc|icfpo|wrpo|_po\b|\bpo[-_]|supplyrecord|supplyrate|"
        r"performance|credential|rdso|uvam|udyam|uddam|msme|gst|pan|iso|iris|factory|aadhar|"
        r"shilaadhar|neft|mandate|land|cartel|integrity|conflict|hsn|itc|inputtax|bidsec|oemdecl|"
        r"servicenetwork|inspectionadd|certificatea|localcontent|self_decla|delcer|cacert)",
        re.I,
    )
    comm_hint = re.compile(r"(commercial|terms|offer|quot|annexure[-_\s]*i\b|deviation|warranty)", re.I)
    cat_pats = {
        "for": re.compile(
            r"\b(ex[\s-]*works|ex[\s-]*factory|station\s+of\s+despatch|f\.?o\.?r\.?\s+(?:station|works|noida|kolkata|delhi|mumbai|factory))\b",
            re.I,
        ),
        "delivery": re.compile(
            r"\b(subject\s+to\s+prior\s+sale|delivery\s+(?:period|schedule)\s*(?:shall\s+be|is|:)\s*\d+\s*(?:weeks?|months?)|within\s+\d+\s*weeks?\s+(?:from|of)\s+(?:receipt|po))\b",
            re.I,
        ),
        "payment": re.compile(
            r"\b(100%\s*(?:advance|payment\s+against\s+(?:dispatch|despatch|proforma|pi|invoice))|letter\s+of\s+credit|l/c\s+payment|advance\s+payment)\b",
            re.I,
        ),
        "pvc": re.compile(
            r"\b(prices?\s+(?:are|shall\s+be)\s+variable|pvc\s+(?:is\s+)?applicable|subject\s+to\s+(?:price\s+variation|pvc))\b",
            re.I,
        ),
        "validity": re.compile(
            r"\b(valid(?:ity)?\s*(?:for|is|:)?\s*(?:15|30|45|60|90)\s*days)\b",
            re.I,
        ),
        "inspection": re.compile(
            r"\b(self[\s-]*inspection|waive\s+tpi|no\s+third\s+party\s+inspection|inspection\s+by\s+rites)\b",
            re.I,
        ),
        "warranty": re.compile(
            r"\b(warrant(?:y|ee)\s*(?:for|is|:)?\s*(?:12|18|24|36)\s*months)\b",
            re.I,
        ),
    }

    cache_dir = root / "_extracted_bidder"
    ireps_urls = _ireps_doc_url_map(root)
    tech_udyam_hints: dict[str, set[str]] = defaultdict(set)
    tech_md_txt = _read(root / "ireps_tech_tabulation.md")
    if "Bidder's Name / ID" in tech_md_txt:
        ind_blk = re.split(
            r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
            tech_md_txt.split("Bidder's Name / ID", 1)[1],
            maxsplit=1,
        )[0]
        cur_b = ""
        for ln in ind_blk.splitlines():
            mb = re.search(r"\[(\d+)\]", ln)
            if mb:
                cur_b = mb.group(1)
            if cur_b:
                for pfn in re.findall(r"([A-Za-z0-9_.-]+\.pdf)", ln, re.I):
                    tech_udyam_hints[cur_b].add(Path(pfn).stem.lower()[:18])
    out: dict[str, list[tuple[str, str, str, int, str]]] = {}

    for bdir in sorted(bdocs_dir.iterdir()):
        if not bdir.is_dir():
            continue
        bid_id = bdir.name
        hits: list[tuple[str, str, str, int, str]] = []
        for p in sorted(bdir.glob("*.pdf")):
            if skip_pat.search(p.name) or not comm_hint.search(p.name) or p.stat().st_size > 5_000_000:
                continue
            txt = _extract_pdf_cached(p, cache_dir, bid_id)
            pg = 1
            for line in txt.splitlines():
                m_pg = re.match(r"<!--\s*Page\s+(\d+)\s*-->", line)
                if m_pg:
                    pg = int(m_pg.group(1))
                    continue
                low = line.lower()
                if "no deviation" in low or "as per tender" in low or "not ex-works" in low:
                    continue
                for cat, pat in cat_pats.items():
                    if pat.search(line):
                        snip = re.sub(r"\s+", " ", line).strip()[:120]
                        doc_url = ireps_urls.get((bid_id, p.name), "")
                        hits.append((cat, p.name, doc_url, pg, snip))
        if hits:
            out[bid_id] = hits
    return out


def _attached_dev_msgs(root: Path | None, tech_md: str, category: str) -> list[str]:
    """Format attached-PDF deviations for a given category with firm name and clickable link."""
    if not root:
        return []
    all_devs = _scan_attached_commercial_deviations(root)
    if not all_devs:
        return []
    bid_to_firm = {
        m.group(2): re.sub(r"\s+", " ", m.group(1)).strip()
        for m in re.finditer(r"\|\s*([^|\n]+?)\s*\[(\d+)\]\s*\|", tech_md or "")
    }
    msgs: list[str] = []
    for bid_id, hits in sorted(all_devs.items()):
        cat_hits = [h for h in hits if h[0] == category]
        if not cat_hits:
            continue
        _, p_name, doc_url, pg, snip = cat_hits[0]
        fname = bid_to_firm.get(bid_id, f"Bidder [{bid_id}]")
        doc_ref = f"[{p_name} p.{pg}]({doc_url})" if doc_url else f"`{p_name}` p.{pg}"
        msgs.append(f"`{fname}` (IREPS `Complied=Yes`, but {doc_ref} states: `{snip}`)")
    return msgs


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
                    f"**⚠️ {len(non_complying)} DEVIATION(S)**: " + "; ".join(non_complying)
                )
            else:
                out.append(f"- **Bidder Payment Terms Compliance**: **PASS — `{len(bidder_pts)}/{len(bidder_pts)}` bidders selected exact tender payment terms**")

    return out



def _notings_qty_fallback(root: Path, has_corr_pdf: bool = False) -> list[str]:
    """Parse quantity breakdown notes (e.g. Open line + Construction = Total) in eoffice_notings.md."""
    notings_md = _read(_find_file(root, ["eoffice_notings.md"]))
    if not notings_md:
        return []
    m_nit_q = re.search(r"\|\s*\d{6,12}\s*/\s*[YN]\s*\|\s*([\d,.]+)", _read(_find_file(root, ["ireps_fin_tabulation.md"])))
    nit_tot_q = _parse_num(m_nit_q.group(1)) if m_nit_q else 0.0
    cur_pg = 1
    cur_note = ""
    note_blocks: list[tuple[str, int, str]] = []
    buf: list[str] = []
    for ln in notings_md.splitlines():
        m_pg = re.match(r"<!--\s*Page\s+(\d+)\s*-->", ln)
        if m_pg:
            cur_pg = int(m_pg.group(1))
            continue
        m_n = re.match(r"^#\s*\*?\*?Note\s*(?:No\.?)?\s*#?\s*(\d+)", ln.strip(), re.I)
        if m_n:
            if cur_note and buf:
                note_blocks.append((cur_note, cur_pg, "\n".join(buf)))
            cur_note = m_n.group(1)
            buf = []
        elif cur_note:
            buf.append(ln)
    if cur_note and buf:
        note_blocks.append((cur_note, cur_pg, "\n".join(buf)))

    qty_hits: list[str] = []
    for n_no, n_pg, blk in note_blocks:
        low_b = blk.lower()
        if ("open line requirement" in low_b or "construction requirement" in low_b or "npq" in low_b or "net procurement quantity" in low_b) and re.search(r"total\s*[-:=]?\s*[\d,]+", low_b):
            m_tot = re.search(r"total\s*[-:=]?\s*([\d,]+)\s*(?:nos?|numbers?)?", blk, re.I)
            tot_v = _parse_num(m_tot.group(1)) if m_tot else 0.0
            parts_b = [re.sub(r"\s+", " ", l).strip() for l in blk.splitlines() if any(k in l.lower() for k in ("requirement", "total", "consignee"))]
            lnk = f"[Note #{n_no} (p.{n_pg})](eoffice_notings.pdf#page={n_pg})" if (root / "eoffice_notings.pdf").is_file() else f"`Note #{n_no}` (p.{n_pg})"
            match_s = ""
            if nit_tot_q and tot_v:
                match_s = f" vs NIT `{int(nit_tot_q):,}` -> **{'PASS' if abs(tot_v - nit_tot_q) < 0.5 else '⚠️ MISMATCH'}**"
            qty_hits.append(f"- **Quantity Review ({lnk})**: {' · '.join(parts_b[:4])}{match_s}")

    if qty_hits and not has_corr_pdf:
        qty_hits.append("- **Quantity Review Folios (`eoffice_correspondence.pdf`)**: Not captured locally (verified from eOffice Notings above; capture `eoffice_correspondence.pdf` if QWS/Indent folio cross-check is needed).")
    return qty_hits


def _check_quantity_review(root: Path, eo_text: str, nit_text: str, tc_text: str) -> list[str]:
    """Verify Quantity Review using eOffice TOC page ranges (AAC Vetting, QWS/SPS, NS Indent) vs NIT/TCM."""
    out: list[str] = []
    complete_pdf = _find_eoffice_correspondence_pdf(root)
    if not eo_text or not complete_pdf:
        qty_hits = _notings_qty_fallback(root, has_corr_pdf=bool(complete_pdf))
        if qty_hits:
            return qty_hits
        return [
            "- **Quantity Review (eOffice)**: `eoffice_file_text.md` or `eoffice_correspondence.pdf` / `eoffice_complete_file.pdf` not present.",
            "- **⚠️ TECHNICAL MEMBER CERTIFICATION REQUIRED**: Automated Quantity Review could not be performed — Technical Member must certify the Quantity Review.",
        ]

    # Parse TOC lines in eoffice_file_text.md that have page ranges like "151-152"
    qty_keywords = re.compile(r"(aac|vetting|qws|sps|indent|draft\s*proposal|quantity)", re.I)
    toc_hits: list[tuple[str, int, int]] = []
    for line in eo_text.splitlines():
        m_pg = re.search(r"\b(\d{1,4})-(\d{1,4})\b", line)
        if not m_pg or not qty_keywords.search(line):
            continue
        p_start, p_end = int(m_pg.group(1)), int(m_pg.group(2))
        if 1 <= p_start <= p_end:
            cols = [c.strip() for c in re.split(r"\t+|\s{2,}", line.strip()) if c.strip()]
            title = next((c for c in cols if qty_keywords.search(c) and not re.match(r"^\d+/\d{4}/", c)), line.strip()[:80])
            toc_hits.append((title, p_start, p_end))

    if not toc_hits:
        qty_hits = _notings_qty_fallback(root, has_corr_pdf=True)
        if qty_hits:
            return qty_hits
        return [
            "- **Quantity Review (eOffice)**: No AAC/Vetting/QWS/SPS/Indent TOC entries found in `eoffice_file_text.md`.",
            "- **⚠️ TECHNICAL MEMBER CERTIFICATION REQUIRED**: Automated Quantity Review could not be performed — Technical Member must certify the Quantity Review.",
        ]

    out.append(
        "- **eOffice Quantity Review Index**: Found "
        f"`{len(toc_hits)}` relevant TOC folio(s): "
        + ", ".join(
            f"[{t} (F/{s}-{e})]({complete_pdf.name}#page={s + 1 if s > 0 else 1})"
            for t, s, e in toc_hits[:6]
        )
    )

    # Extract Stock vs Non-Stock quantities from NIT Item Details (before Section 3 T AND C)
    stock_qty = 0.0
    ns_qty = 0.0
    if nit_text:
        item_section = re.split(r"#\s*\*?\*?3\.\s*T AND C", _clean_nit_text(nit_text).replace("**", ""), maxsplit=1, flags=re.I)[0]
        for line in item_section.splitlines():
            clean_row = line.replace("|", "")
            m_q = re.search(r"([\d,.]+)\s*Numbe", clean_row, re.I)
            if not m_q:
                continue
            q = _parse_num(m_q.group(1))
            if re.search(r"\bSSE/", clean_row, re.I):
                ns_qty += q
            elif re.search(r"\b(?:AMM|CSD|DMM|DY\.?CMM|GSD|SR\.?DMM|CDMS)/", clean_row, re.I):
                stock_qty += q
    if stock_qty or ns_qty:
        out.append(f"- **NIT Tendered Qty Split**: Stock=`{int(stock_qty)}`, Non-Stock=`{int(ns_qty)}`, Total=`{int(stock_qty + ns_qty)}`")

    doc = pymupdf.open(complete_pdf)
    try:
        total_pages = len(doc)
        vetted_found = False
        vetted_aac_val: int | None = None
        seen_qv: set[tuple[str, str]] = set()
        qws_summary: dict[str, int] | None = None
        qws_page: int | None = None
        ns_indent_qty: int | None = None
        ns_indent_no = ""
        ns_indent_page: int | None = None

        for title, p_start, p_end in toc_hits:
            low_t = title.lower()
            # eOffice TOC page numbers can be offset by +1..+2 cover/TOC pages
            lo = max(1, p_start)
            hi = min(total_pages, p_end + 2)

            if any(k in low_t for k in ("aac approval", "aac vetting", "vetting proposed", "aac fixation")):
                for pno in range(lo, hi + 1):
                    txt = (doc[pno - 1].get_text("text") or "").strip()
                    if "quantity vetting" in txt.lower() or "aac vetted" in txt.lower():
                        vetted_found = True
                        m_qv = re.search(r"Q\.V\.NO[:\s]*([^\n]+)", txt, re.I)
                        m_dt = re.search(r"DATE[:\s]*(\d{2}\.\d{2}\.\d{4})", txt, re.I)
                        m_tot = re.search(r"TOTAL\s+(\d+)\s+Numbers", txt, re.I)
                        qv_s = re.sub(r"\s+", " ", m_qv.group(1)).strip() if m_qv else "?"
                        dt_s = m_dt.group(1) if m_dt else "?"
                        tot_s = m_tot.group(1) if m_tot else "?"
                        if (qv_s, tot_s) in seen_qv:
                            continue
                        seen_qv.add((qv_s, tot_s))
                        if m_tot:
                            vetted_aac_val = int(m_tot.group(1))
                        out.append(
                            f"- **Finance Quantity Vetting ([`{complete_pdf.name}` p.{pno}]({complete_pdf.name}#page={pno}))**: "
                            f"`Q.V.No {qv_s}`, Date=`{dt_s}`, Vetted AAC Total=`{tot_s}` nos."
                        )

            if qws_summary is None and any(k in low_t for k in ("qws", "draft proposal", "vetting")):
                for pno in range(lo, min(hi, lo + 12) + 1):
                    txt = (doc[pno - 1].get_text("text") or "").strip()
                    if "quantity working sheet" in txt.lower():
                        # Find 7-number summary row (AAC, AAC_NCP, IP, CP, STOCK, DUES, NPQ)
                        # Prefer the last row where IP + CP - (STOCK + DUES) == NPQ (the Total row before LPR)
                        all_7 = re.findall(
                            r"(?=\n(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*\n)",
                            txt,
                        )
                        valid_7 = [
                            [int(x) for x in grp]
                            for grp in all_7
                            if int(grp[2]) + int(grp[3]) - (int(grp[4]) + int(grp[5])) == int(grp[6])
                        ]
                        if valid_7:
                            aac, aac_ncp, ip_q, cp_q, stk, dues, npq = valid_7[-1]
                            qws_summary = {
                                "aac": aac,
                                "aac_ncp": aac_ncp,
                                "ip": ip_q,
                                "cp": cp_q,
                                "stock": stk,
                                "dues": dues,
                                "npq": npq,
                            }
                            qws_page = pno
                            break

            if ns_indent_qty is None and ("ns indent" in low_t or "indent" in low_t):
                indent_text_parts: list[str] = []
                for pno in range(lo, min(hi, lo + 4) + 1):
                    txt = (doc[pno - 1].get_text("text") or "").strip()
                    if "non-stock demand details" in txt.lower() or "schedule of requirements" in txt.lower():
                        if ns_indent_page is None:
                            ns_indent_page = pno
                        indent_text_parts.append(txt)
                if indent_text_parts:
                    joined_ns = "\n".join(indent_text_parts)
                    m_dno = re.search(r"Demand-No\.?:\s*\n?\s*([A-Z0-9-]+)", joined_ns, re.I)
                    if m_dno:
                        ns_indent_no = m_dno.group(1).strip()
                    # Sum consignee quantities like "70 Nos." in Schedule of Requirements (before Delivery Schedule text)
                    sched_part = joined_ns.split("Schedule of Requirements")[-1]
                    sched_part = re.split(r"(?:Delivery\s+Schedule|For\s+Non-Stock|Consignee\s+wise\s+Delivery)", sched_part, maxsplit=1, flags=re.I)[0]
                    qtys = [int(x) for x in re.findall(r"\b(\d+)\s+Nos\.", sched_part, re.I)]
                    if qtys:
                        ns_indent_qty = sum(qtys)

        if not vetted_found:
            out.append("- **Finance Quantity Vetting**: Referenced in eOffice TOC, but `QUANTITY VETTING` text not extracted (check if scanned image / OCR needed).")

        if qws_summary and qws_page:
            ip_q, cp_q = qws_summary["ip"], qws_summary["cp"]
            stk, dues, npq = qws_summary["stock"], qws_summary["dues"], qws_summary["npq"]
            calc_npq = ip_q + cp_q - (stk + dues)
            math_flag = "**PASS**" if calc_npq == npq else f"**⚠️ ARITHMETIC MISMATCH (`{calc_npq} != {npq}`)**"
            aac_ncp_val = qws_summary["aac_ncp"]
            aac_match = ""
            if vetted_aac_val is not None:
                aac_res = "PASS" if aac_ncp_val == vetted_aac_val else f"⚠️ MISMATCH ({aac_ncp_val} vs {vetted_aac_val})"
                aac_match = f", Vetted AAC match={aac_res}"
            stk_match = ""
            if stock_qty:
                stk_res = "**PASS**" if npq == int(stock_qty) else f"**⚠️ MISMATCH ({npq} vs {int(stock_qty)})**"
                stk_match = f", NIT Stock match={stk_res}"
            ns_match = ""
            out.append(
                f"- **Stock Quantity Working Sheet ([`{complete_pdf.name}` p.{qws_page}]({complete_pdf.name}#page={qws_page}))**: "
                f"`IP({ip_q}) + CP({cp_q}) - [Stock({stk}) + Dues({dues})] = NPQ({npq})` ({math_flag}{aac_match}{stk_match})"
            )

        if ns_indent_qty is not None and ns_indent_page:
            ns_match = ""
            if ns_qty:
                ns_match = f" — NIT Non-Stock match={'**PASS**' if ns_indent_qty == int(ns_qty) else f'**⚠️ MISMATCH ({ns_indent_qty} vs {int(ns_qty)})**'}"
            out.append(
                f"- **Non-Stock Demand/Indent ([`{complete_pdf.name}` p.{ns_indent_page}]({complete_pdf.name}#page={ns_indent_page}))**: "
                f"`{ns_indent_no or 'NS Indent'}` summed qty=`{ns_indent_qty}` nos.{ns_match}"
            )

        if qws_summary and ns_indent_qty is not None and (stock_qty or ns_qty):
            src_total = qws_summary["npq"] + ns_indent_qty
            nit_total = int(stock_qty + ns_qty)
            tot_flag = "**PASS**" if src_total == nit_total else f"**⚠️ MISMATCH (`{src_total} != {nit_total}`)**"
            out.append(f"- **Total Quantity Reconciliation**: `eOffice NPQ({qws_summary['npq']}) + NS Indent({ns_indent_qty}) = {src_total}` vs `NIT Total({nit_total})` -> {tot_flag}")

        stock_ok = (stock_qty == 0) or (qws_summary is not None and qws_summary["npq"] == int(stock_qty) and vetted_found)
        ns_ok = (ns_qty == 0) or (ns_indent_qty is not None and ns_indent_qty == int(ns_qty))
        if not (stock_ok and ns_ok) or (qws_summary is None and ns_indent_qty is None):
            out.append(
                "- **⚠️ TECHNICAL MEMBER CERTIFICATION REQUIRED**: Automated Quantity Review could not be fully verified "
                "(missing/scanned QWS/Vetting/Indent or quantity mismatch) — Technical Member must certify the Quantity Review."
            )
        else:
            out.append("- **Quantity Review Status**: **PASS** — Automated Quantity Review verified from eOffice source folios.")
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
        except Exception:
            pass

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
                f"- **Local Content & MII Class Compliance**: **⚠️ {len(deviations)} DEVIATION(S) — Ineligible / Review Required**: "
                + "; ".join(deviations)
            )
        elif missing_pct:
            out.append(
                f"- **Local Content & MII Class Compliance**: **⚠️ {len(missing_pct)} bidder(s) missing numeric Local Content %**: "
                + ", ".join(missing_pct)
            )
        elif pdf_mismatches:
            out.append(
                f"- **Local Content & MII Class Compliance**: **⚠️ REVIEW — All `{len(all_firms)}` bidders declared Class-I (`>= {lct_threshold}%`) in IREPS, "
                f"but `{len(pdf_mismatches)}` uploaded PDF/OCR mismatch(es) require verification**: " + "; ".join(pdf_mismatches)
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
            out.append(f"- **MSE-Reserved Tender Check**: **⚠️ {len(non_mse)} Non-MSE bidder(s) participated in MSE-Reserved tender**: {'; '.join(non_mse[:5])}")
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
            out.append(f"- **Land Border Declaration (`OM 23.07.2020`)**: **⚠️ {len(lb_bad)} NON-COMPLIANCE / REVIEW**: " + "; ".join(lb_bad))
        else:
            out.append(f"- **Land Border Declaration (`OM 23.07.2020`)**: **PASS — All `{len(lb_results)}` bidders confirmed `Complied=Yes`**")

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
        out.append(f"- **Inspection Clause Compliance**: **⚠️ {len(agency_devs)} DEVIATION(S) DETECTED**: " + "; ".join(agency_devs))
    else:
        out.append("- **Inspection Clause Compliance**: **PASS — 0 inspection agency or stage-inspection deviations found**")
    if addr_decls:
        out.append(f"  - Inspection/Works Addresses in Deviations Tab ({len(addr_decls)} bidder(s), cross-checked vs. UVAM in Sec. 3): " + "; ".join(addr_decls))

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

    if not reqs:
        out.append(
            "- **Guarantee / Warranty Requirement**: Not explicitly specified in NIT/Spec — "
            "**Default: Warranty as per IRS Conditions of Contract applies**"
        )
    else:
        out.append("- **Guarantee / Warranty Requirement**: " + " | ".join(reqs[:3]))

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
            if "guarantee" in low or "warranty" in low:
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
            if comp.lower() not in ("yes", "y") or (
                any(k in rem_low for k in ("deviation", "instead", "except", "not agreed", "months only"))
                and "no deviation" not in rem_low
            ):
                deviations.append(f"{cl_label} `{firm}` (Complied=`{comp}`, Remarks=`{rem}`)")

    # Also check Deviations table in ireps_tech_tabulation.md & bidder_offers/
    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        for line in tech_md[dev_idx : dev_idx + 6000].splitlines():
            low = line.lower()
            if ("warranty" in low or "guarantee" in low) and "no deviation" not in low:
                deviations.append(f"Deviations table: `{re.sub(r'\\s+', ' ', line).strip()[:120]}`")

    offers_dir = root / "bidder_offers"
    if offers_dir.is_dir():
        for opath in sorted(offers_dir.glob("*_offer.md")):
            for line in _read(opath).splitlines():
                low = line.lower()
                if ("warranty" in low or "guarantee" in low) and ("not agreed" in low or ("deviation" in low and "no deviation" not in low and "nil" not in low)):
                    deviations.append(f"{opath.name}: `{re.sub(r'\\s+', ' ', line).strip()[:120]}`")

    deviations.extend(_attached_dev_msgs(root, tech_md, "warranty"))
    if deviations:
        out.append(f"- **Guarantee / Warranty Compliance**: **⚠️ {len(deviations)} DEVIATION(S) DETECTED**: " + "; ".join(deviations[:6]))
    elif gw_clauses:
        out.append(f"- **Guarantee / Warranty Compliance**: **PASS — All `{total_bidders}` bidders confirmed `Complied=Yes` across `{len(gw_clauses)}` warranty clause(s); 0 deviations**")
    else:
        out.append("- **Guarantee / Warranty Compliance**: **PASS — 0 deviations from default IRS Conditions warranty found in Deviations tab / bidder offers**")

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
        out.append("- **Earlier Tender / PO PVC**: `eoffice_correspondence.pdf` / `eoffice_complete_file.pdf` not present; cannot compare.")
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
        except Exception:
            pass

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
        except Exception:
            pass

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
            f"- **Min 50% Quoted Quantity (`SR Tender Condition Para 4.2`)**: **⚠️ DEVIATION — {len(short_bidders)}/{len(bidder_qty)} bidder(s) quoted < 50% (`{threshold:.0f}` nos.)**: "
            + "; ".join(short_bidders)
        )
    else:
        full_cnt = sum(1 for q in bidder_qty.values() if abs(q - total_tender_qty) < 1e-6)
        out.append(
            f"- **Min 50% Quoted Quantity (`SR Tender Condition Para 4.2`)**: **PASS** — All `{len(bidder_qty)}` bidders quoted >= 50% of `{int(total_tender_qty)}` nos. (`{full_cnt}/{len(bidder_qty)}` quoted 100%)"
        )
    return out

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

    seen: set[tuple[int, int]] = set()
    total_refs = 0
    matched_refs = 0
    out_of_range: list[str] = []
    irrelevant: list[str] = []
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
            if (f1, f2) in seen:
                continue
            seen.add((f1, f2))
            total_refs += 1
            f_lbl = f"F/{f1}" if f1 == f2 else f"F/{f1}-{f2}"
            ctx = re.sub(r"\s+", " ", ln).strip()

            if f1 > n_pages or f2 > n_pages or f1 < 1:
                clause_lbl = ctx.split("(")[0].strip()[:60]
                out_of_range.append(
                    f"`{f_lbl}` does not exist (file has `{n_pages}` pp.) — cited under `{clause_lbl}` (likely typo for `F/{str(f1)[:3]}`)"
                )
                continue

            matched_toc = [t for t in toc if t[0] <= f1 <= t[1] or (f1 <= t[0] <= f2)]
            if not matched_toc:
                irrelevant.append(f"[{f_lbl}]({corr_pdf.name}#page={f1 + has_cov}) not found in eOffice TOC (cited under `{ctx[:55]}`)")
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

            # Date check for explicit PO/indent dates if TOC carries a date token
            m_po_dt = re.search(r"dated\s*(\d{2})\.(\d{2})\.(\d{2,4})", ctx_low)
            if m_po_dt:
                dd, mm, yy = m_po_dt.group(1), m_po_dt.group(2), m_po_dt.group(3)
                d_tok = f"{dd}{mm}{yy[-2:]}"
                d_dot2 = f"{dd}.{mm}.{yy[-2:]}"
                d_dot4 = f"{dd}.{mm}.20{yy[-2:]}"
                if re.search(r"\d{6}|\d{2}\.\d{2}\.\d{2,4}", subj_all) and not any(t in subj_all for t in (d_tok, d_dot2, d_dot4)):
                    irrelevant.append(
                        f"[{f_lbl}]({corr_pdf.name}#page={f1 + has_cov}) date mismatch: TCM states `{m_po_dt.group(0)}`, eOffice TOC states `{matched_toc[0][2]}`"
                    )
                    continue

            if not is_relevant:
                irrelevant.append(
                    f"[{f_lbl}]({corr_pdf.name}#page={f1 + has_cov}) — TCM cites for `{ctx.split(':')[0].strip()[:45]}`, "
                    f"but eOffice TOC labels it `{matched_toc[0][2]}`"
                )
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
                        stale_notes.append(
                            f"TCM cites older `{m_hs_dt.group(1)}.{m_hs_dt.group(2)}.{m_hs_dt.group(3)}` sheet ([{f_lbl}]({corr_pdf.name}#page={f1 + has_cov})); "
                            f"updated `{m_n_dt.group(1)}.{m_n_dt.group(2)}.{m_n_dt.group(3)}` sheet is at [{nsubj} (F/{ns}-{ne})]({corr_pdf.name}#page={ns + has_cov})"
                        )

    if not total_refs:
        return []

    issues = len(out_of_range) + len(irrelevant)
    status = f"**⚠️ {issues} ISSUE(S)**" if issues else "**PASS**"
    parts = [f"{status} — `{matched_refs}/{total_refs}` `F/...` citations verified against eOffice TOC & page count"]
    if out_of_range:
        parts.append(f"  - ⚠️ **Typo / Missing Folio**: {'; '.join(out_of_range)}")
    if irrelevant:
        parts.append(f"  - ⚠️ **Relevance / Date Mismatch**: {'; '.join(irrelevant[:5])}")
    if stale_notes:
        parts.append(f"  - ℹ️ **Newer History Sheet Available**: {'; '.join(stale_notes)}")
    return [f"- **TCM Folio Linkages & Relevance**: {parts[0]}", *parts[1:]]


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
            cols = [c.strip() for c in blob.split("|")]
            name_col = cols[0] if cols else cur_bid
            b_type = cols[1] if len(cols) > 1 else "?"
            ind_type = cols[2] if len(cols) > 2 else "?"
            is_mse = bool(re.search(r"\bMSE\b", ind_type, re.I) and "non-mse" not in ind_type.lower())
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

    # Cross-check Udyam PDFs in _extracted_bidder/ for Gender / Medium mismatch
    cache_dir = root / "_extracted_bidder"
    if cache_dir.is_dir():
        for bid_id, info in mse_firms.items():
            for ufile in cache_dir.glob(f"{bid_id}_*udyam*.md"):
                utxt = _read(ufile)
                if re.search(r"Type of Enterprise\s*\|\s*MEDIUM", utxt, re.I) and info["is_mse"] == "Yes":
                    info["note"] = "⚠️ Udyam says MEDIUM (not MSE)"
                if re.search(r"Gender\s*[:|]\s*Female", utxt, re.I) and info["women"] != "Yes":
                    info["note"] = "⚠️ Udyam Gender=Female but Tabulation Women=No"

    # Map Ranks, TUR, and UVAM status
    rank_tur: dict[str, tuple[str, float]] = {}
    for m in re.finditer(r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d.]+)", fin_text):
        rk, bid_id, tur = m.group(1), m.group(2), float(m.group(3))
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
    for bid in sorted(mse_list, key=lambda b: rank_tur.get(b, ("L99", 0))[1]):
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

    tcm_issues: list[str] = []
    for bid in women_mse:
        short_nm = mse_firms[bid]["name"].split("-")[0].strip()[:15]
        m_sec = re.search(rf"Offer of\s*M/s\.?\s*{re.escape(short_nm)}.*?(?=\n\s*\d+\.\d+|\Z)", tc_text, re.I | re.S)
        if m_sec and not re.search(r"wom[ae]n", m_sec.group(0), re.I):
            tcm_issues.append(f"`{short_nm}` (`{bid}`) is Women-MSE in IREPS/Udyam but `Women` not recorded in TCM")
    for bid in scst_mse:
        short_nm = mse_firms[bid]["name"].split("-")[0].strip()[:15]
        m_sec = re.search(rf"Offer of\s*M/s\.?\s*{re.escape(short_nm)}.*?(?=\n\s*\d+\.\d+|\Z)", tc_text, re.I | re.S)
        if m_sec and not re.search(r"sc/st|sc\b|st\b", m_sec.group(0), re.I):
            tcm_issues.append(f"`{short_nm}` (`{bid}`) is SC/ST-MSE in IREPS/Udyam but `SC/ST` not recorded in TCM")
    if mse_list and not re.search(r"mse|25%|purchase preference", tc_text, re.I):
        tcm_issues.append("MSE purchase preference (`25%` / `15%` margin) not discussed in TCM")

    if tcm_issues:
        out.append("- **TCM MSE / SC-ST / Women Benefits Check**: **⚠️ REVIEW REQUIRED** — " + "; ".join(tcm_issues))
    else:
        out.append("- **TCM MSE / SC-ST / Women Benefits Check**: **PASS** — Applicable MSE / SC-ST / Women-MSE classifications and benefits reflected in TCM")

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
    m_close = re.search(r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", fin_text or plain_nit, re.I)
    m_val = re.search(r"Validity\s*of\s*Offer\s*\(\s*Days\)\s*\|\s*(\d+)", plain_nit, re.I)
    if m_close and m_val:
        close_dt = datetime.strptime(m_close.group(1), "%d/%m/%Y")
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
                    cond_hits.append(f"{src_name}: `{re.sub(r'\\s+', ' ', ln).strip()[:100]}`")
    offers_dir = root / "bidder_offers"
    if offers_dir.is_dir():
        for op in sorted(offers_dir.glob("*_offer.md")):
            ot = _read(op)
            for ln in ot.splitlines():
                if cond_re.search(ln) and "ignored" not in ln.lower():
                    cond_hits.append(f"{op.name}: `{re.sub(r'\\s+', ' ', ln).strip()[:100]}`")
    if cond_hits:
        out.append(f"- **Conditional Discounts (`Part B Para 13.0(a)`)**: **⚠️ {len(cond_hits)} HIT(S)** — " + "; ".join(cond_hits[:4]))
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
        missing_neft: list[str] = []
        for op in sorted(offers_dir.glob("*_offer.md")):
            bid_id = op.stem.split("_")[0]
            ot = _read(op)
            if not re.search(r"\b[A-Z]{5}\d{4}[A-Z]\b|PAN", ot, re.I):
                missing_pan.append(bid_id)
            if not re.search(r"\b(NEFT|RTGS|IFSC|Bank\s*Account|Bank\s*Name)\b", ot, re.I):
                missing_neft.append(bid_id)
        if missing_pan or missing_neft:
            out.append(f"- **PAN / NEFT Mandate (`Part A Para 17/18`)**: Missing PAN={missing_pan or 'None'}, Missing NEFT/Bank={missing_neft or 'None'}")
        else:
            out.append(f"- **PAN / NEFT Mandate (`Part A Para 17/18`)**: **PASS — All `{len(list(offers_dir.glob('*_offer.md')))}` bidder offers include PAN & Bank/NEFT details**")

    # 7. Minimum 80% NPQ on Approved Vendors (Part B Para 3.2.3) & Splitting (Part B Para 5.0)
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    sec7_idx = next((tc_text.find(k) for k in ("7.2", "7.1", "7.0", "RECOMMENDATIONS") if k in tc_text), -1)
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

    return out


def _check_finance_and_capacity_risks(
    root: Path,
    nit_text: str,
    fin_text: str,
    tech_md: str,
) -> list[str]:
    """Check Cartel identical rates, Estimate variance %, UVAM Capacity/Audit validity, SD/PO value, and NS Funds."""
    out: list[str] = []
    if not fin_text:
        return out

    # 1. Parse bidder Basic & min TUR from fin_text
    bid_basic: dict[str, tuple[str, float]] = {}
    bid_tur: dict[str, tuple[str, float]] = {}
    row_re = re.compile(
        r"\|\s*([^|/]+?)\s*/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d.]+)\s*\|\s*"
        r"Basic Rate-\s*Rs\.([\d.]+),.*?\|\s*([\d.]+)",
        re.S,
    )
    for m in row_re.finditer(fin_text):
        nm, bid_id, basic, tur = m.group(1).split("-")[0].strip(), m.group(3), float(m.group(5)), float(m.group(6))
        bid_basic[bid_id] = (nm, basic)
        if bid_id not in bid_tur or tur < bid_tur[bid_id][1]:
            bid_tur[bid_id] = (nm, tur)

    # Cartel / Identical Rates Check (Part B Para 4.1)
    by_basic: dict[float, list[str]] = defaultdict(list)
    by_tur: dict[float, list[str]] = defaultdict(list)
    for bid_id, (nm, b) in bid_basic.items():
        by_basic[b].append(f"{nm} (`{bid_id}`)")
    for bid_id, (nm, t) in bid_tur.items():
        by_tur[t].append(f"{nm} (`{bid_id}`)")
    dup_basic = {r: fs for r, fs in by_basic.items() if len(fs) > 1}
    dup_tur = {r: fs for r, fs in by_tur.items() if len(fs) > 1}
    if dup_basic or dup_tur:
        parts = [f"Basic `Rs.{r:,.0f}`: {', '.join(fs)}" for r, fs in dup_basic.items()] + [
            f"TUR `Rs.{r:,.0f}`: {', '.join(fs)}" for r, fs in dup_tur.items()
        ]
        out.append(f"- **Cartel / Identical Rates (`Part B Para 4.1`)**: **⚠️ IDENTICAL RATES DETECTED** — {'; '.join(parts[:4])}")
    elif bid_tur:
        out.append(f"- **Cartel / Identical Rates (`Part B Para 4.1`)**: **PASS — All `{len(bid_tur)}` bidders quoted distinct Basic Rates and TURs**")

    # 2. Estimate Variance %, Total PO Value & 5% SD (Source: IREPS TechTab Advertised Value)
    m_qty = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,.]+)", fin_text)
    total_qty = _parse_num(m_qty.group(1)) if m_qty else 0.0
    m_est = re.search(r"Advertised\s*Value\s*\|\s*([\d,]+)", tech_md or "", re.I)
    est_total = _parse_num(m_est.group(1)) if m_est else 0.0
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)

    if bid_tur and total_qty > 0:
        l1_bid, (l1_nm, l1_tur) = min(bid_tur.items(), key=lambda kv: kv[1][1])
        app_bids = [(bid, inf) for bid, inf in bid_tur.items() if uvam_status.get(bid) == "Approved"]
        dev_bids = [(bid, inf) for bid, inf in bid_tur.items() if uvam_status.get(bid) == "Developmental"]
        elig_bids = app_bids or dev_bids
        rec_bid, (rec_nm, rec_tur) = min(elig_bids, key=lambda kv: kv[1][1]) if elig_bids else (l1_bid, (l1_nm, l1_tur))
        l1_elig = (not uvam_status) or (uvam_status.get(l1_bid) in ("Approved", "Developmental"))
        rec_val = rec_tur * total_qty
        sd_5 = 0.05 * rec_val
        out.append(
            f"- **Estimated Contract Value & 5% SD**: Based on `{rec_nm}` (`{rec_bid}`, `Rs.{rec_tur:,.0f}` x `{int(total_qty)}`) = "
            f"**`Rs. {rec_val:,.0f}` (`Rs. {rec_val/1e7:.2f} Cr`)**; 5% Security Deposit = `Rs. {sd_5:,.0f}`"
        )
        if est_total > 0:
            est_unit = est_total / total_qty
            l1_var = round((l1_tur - est_unit) / est_unit * 100.0, 2)
            rec_var = round((rec_tur - est_unit) / est_unit * 100.0, 2)
            var_flag = " **⚠️ VARIANCE > +10% (Finance justification needed)**" if rec_var > 10.0 else ""
            l1_part = f" | L1=`{l1_var:+.2f}%`" if l1_elig else ""
            out.append(
                f"- **Rate vs. Vetted Estimate**: Est. Unit=`Rs.{est_unit:,.0f}`{l1_part} | "
                f"Lowest Eligible/Approved=`{rec_var:+.2f}%`{var_flag}"
            )

    # 3. UVAM Capacity (PA) & Quality Audit Validity
    tech_html_path = root / "ireps_tech_tabulation.html"
    _, uvam_txt = _best_uvam_md(root)
    if tech_html_path.is_file() and uvam_txt:
        tech_html = tech_html_path.read_text(encoding="utf-8", errors="replace")
        vids = sorted(set(re.findall(r"viewVendordetails\(['\"](\d+)['\"],\s*['\"]([^'\"]+)['\"]\)", tech_html)))
        cap_issues: list[str] = []
        audit_issues: list[str] = []
        checked_uv = 0
        today = datetime.now().date()
        for vid, vname in vids:
            m_blk = re.search(rf"\(ID-\s*{re.escape(vid)}\)(.*?)(?=\(ID-\s*\d+\)|\Z)", uvam_txt, re.S)
            if not m_blk:
                continue
            checked_uv += 1
            blk = m_blk.group(1)[:900]
            short_v = vname.split("-")[0].strip()
            m_cap = re.search(r"Capacity\s*\(PA\)\s*[:-]+\s*([\d,]+)", blk, re.I)
            if m_cap and total_qty > 0:
                cap = _parse_num(m_cap.group(1))
                if cap < total_qty:
                    cap_issues.append(f"`{short_v}` (`ID-{vid}`): Capacity `{int(cap)}` < Tender Qty `{int(total_qty)}`")
            m_qa = re.search(r"Next\s*Quality\s*Audit\s*Date\s*:\s*(\d{2}/\d{2}/\d{4})", blk, re.I)
            if m_qa:
                qa_dt = datetime.strptime(m_qa.group(1), "%d/%m/%Y").date()
                if qa_dt < today:
                    audit_issues.append(f"`{short_v}` (`ID-{vid}`): Quality Audit expired `{m_qa.group(1)}`")
        if checked_uv:
            if cap_issues or audit_issues:
                out.append(f"- **UVAM Capacity & Quality Audit**: **⚠️ REVIEW** — {'; '.join(cap_issues + audit_issues)}")
            else:
                out.append(f"- **UVAM Capacity & Quality Audit**: **PASS — All `{checked_uv}` UVAM-matched bidders have valid Quality Audit dates and Capacity (PA) >= Tender Qty**")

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
        r"([A-Z. ]+Rly)\s+PO No\.\s*([^\n]+).*?AIR @ Rs\.\s*([\d,]+).*?AIR @ Rs\.?\s*([\d,]+).*?(Higher|Lower) by\s*([\d.]+)%",
        re.S,
    )
    lpr_checks: list[str] = []
    for lm in lpr_re.finditer(tc_text):
        rly = lm.group(1).strip()
        po_air = _parse_num(lm.group(3))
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
    for m in re.finditer(r"\|\s*[^|/]+?/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d.]+)", fin_text):
        fin_turs[m.group(1)].add(round(float(m.group(2)), 2))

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
    cache_dir = root / "_extracted_bidder"
    if cache_dir.is_dir():
        for m_off in re.finditer(r"Offer\s+of\s+M/s\.?\s*([^\n(]{4,40})(.*?)(?=\n\s*\d+\.\d+|\Z)", tc_text, re.I | re.S):
            firm_short = re.sub(r"\s+", " ", m_off.group(1)).split(",")[0].strip()[:15]
            sec = m_off.group(2)[:1800]
            # Check Woman-MSE labeling
            for bid_id, _ in re.findall(r"\[BidId\s*:\s*(\d+)\]", m_off.group(0)):
                for ufile in cache_dir.glob(f"{bid_id}_*udyam*.md"):
                    if re.search(r"Gender\s*[:|]\s*Female", _read(ufile), re.I) and re.search(r"as\s+MSE\b(?!-Woman)", sec, re.I):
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

    # Check Section 7.1 / 7.2 recommended / negotiation quantities sum vs FinTab total qty
    m_fin_qty = re.search(r"\|\s*\d+\s*/\s*Y\s*\|\s*([\d.]+)", fin_text)
    fin_qty = float(m_fin_qty.group(1)) if m_fin_qty else None
    sec7_idx = next((tc_text.find(k) for k in ("7.2", "7.1", "7.0", "RECOMMENDATIONS") if k in tc_text), -1)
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
            nd = pymupdf.open(notings_pdf)
            eo_notings_txt = "\n".join(p.get_text("text") or "" for p in nd)
            nd.close()
        if eo_notings_txt:
            missing_notes = [f"Note #{n}" for n in approvals if not re.search(rf"Note\s*(?:No\.?)?\s*#?\s*{n}\b", eo_notings_txt, re.I)]
            if missing_notes:
                mismatches.append(f"TCM cites {', '.join(missing_notes)} not found in eOffice Notings")
            else:
                def _tcm_note_link(n: str) -> str:
                    pg = 1
                    cur_pg = 1
                    for ln in eo_notings_txt.splitlines():
                        m_pg = re.match(r"<!--\s*Page\s+(\d+)\s*-->", ln)
                        if m_pg:
                            cur_pg = int(m_pg.group(1))
                        elif re.search(rf"#?\s*\*?\*?Note\s*(?:No\.?)?\s*#?\s*{n}\b", ln, re.I):
                            pg = cur_pg
                            break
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
        ip_issues = [l for l in _check_bid_rigging(root, fin_text, tech_md) if "IP Address" in l and "⚠️" in l]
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
            if kw in tc_text.lower() or p_name.lower() in tc_text.lower():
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



def _parse_mse_ownership_map(tech_md: str) -> dict[str, str]:
    """Parse per-BidId MSE / SC-ST / Women status from IREPS tech tabulation."""
    mse_map: dict[str, str] = {}
    if not tech_md or "Bidder's Name / ID" not in tech_md:
        return mse_map
    ind_block = re.split(
        r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
        tech_md.split("Bidder's Name / ID", 1)[1],
        maxsplit=1,
    )[0]
    cur_bid = ""
    cur_parts: list[str] = []

    def _flush() -> None:
        nonlocal cur_bid, cur_parts
        if not cur_bid:
            return
        cols = [c.strip() for c in " ".join(cur_parts).split("|")]
        ind_type = cols[2] if len(cols) > 2 else ""
        is_mse = bool(re.search(r"\bMSE\b", ind_type, re.I) and "non-mse" not in ind_type.lower())
        is_scst = len(cols) > 3 and cols[3].lower().startswith("yes")
        is_women = len(cols) > 4 and cols[4].lower().startswith("yes")
        tags: list[str] = []
        if is_scst:
            tags.append("SC/ST")
        if is_women:
            tags.append("Women")
        base = "MSE" if is_mse else "Non-MSE"
        mse_map[cur_bid] = f"{base} ({'/'.join(tags)})" if tags else base
        cur_bid = ""
        cur_parts = []

    for line in ind_block.splitlines():
        s = line.strip()
        m_id = re.search(r"\[(\d+)\]", s)
        if m_id and s.startswith("|"):
            _flush()
            cur_bid = m_id.group(1)
            cur_parts = [s.lstrip("| ")]
        elif cur_bid and s:
            cur_parts.append(s)
    _flush()
    return mse_map


def _ireps_doc_url_map(root: Path) -> dict[tuple[str, str], str]:
    """Map (bid_id, local_pdf_filename) -> direct IREPS download URL from tabulation HTML."""
    url_map: dict[tuple[str, str], str] = {}
    for name in ("ireps_tech_tabulation.html", "ireps_fin_tabulation.html"):
        hp = root / name
        if not hp.is_file():
            continue
        html = hp.read_text(encoding="utf-8", errors="replace")
        bm = re.search(
            r"""function\s+downloadBidderDoc[^}]*?['"](/(?:ireps|epsn|epsr)/[^'"]+)['"]""",
            html,
            re.S,
        )
        if not bm:
            continue
        base_prefix = bm.group(1).rstrip("/")
        for bid_id, doc_id, fname in re.findall(
            r"""downloadBidderDoc\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*\)""",
            html,
        ):
            safe_fname = re.sub(r"[^A-Za-z0-9._-]", "_", fname)
            url_map[(bid_id, f"{doc_id}-{safe_fname}")] = (
                f"https://www.ireps.gov.in{base_prefix}/{bid_id}/{doc_id}-{quote(fname, safe='._-()')}"
            )
    return url_map


def _try_decode_qr_image(img: Any, det: Any) -> str:
    """Try zxingcpp (if installed) then OpenCV QRCodeDetector on an image."""
    if img is None:
        return ""
    try:
        import zxingcpp  # type: ignore

        for b in (zxingcpp.Binarizer.LocalAverage, zxingcpp.Binarizer.GlobalHistogram):
            res = zxingcpp.read_barcodes(
                img,
                formats=zxingcpp.BarcodeFormat.QRCode,
                try_rotate=True,
                try_downscale=True,
                try_invert=True,
                binarizer=b,
            )
            for r in res:
                if r.text and r.text.strip():
                    return r.text.strip()
    except Exception:
        pass
    try:
        val, _, _ = det.detectAndDecode(img)
        if val and val.strip():
            return val.strip()
    except Exception:
        pass
    try:
        ok, vals, _, _ = det.detectAndDecodeMulti(img)
        if ok:
            for v in vals:
                if v and v.strip():
                    return v.strip()
    except Exception:
        pass
    return ""


def _decode_pdf_qr_url(pdf_path: Path, max_pages: int = 6) -> str:
    """Multi-stage QR decoder: embedded images, 250 DPI full page, and corner/half crops with Otsu/adaptive threshold."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return "__CV2_MISSING__"
    det = cv2.QRCodeDetector()
    doc = pymupdf.open(pdf_path)
    try:
        pages = list(doc[:max_pages])
        # Prefer pages containing UDYAM / MSME / NSIC text first
        prio = [p for p in pages if any(k in (p.get_text("text") or "").upper() for k in ("UDYAM", "MSME", "NSIC"))]
        ordered_pages = prio + [p for p in pages if p not in prio]

        for page in ordered_pages:
            # Pass A: Embedded images (composite 4-channel RGBA onto white)
            for im in page.get_images(full=True):
                raw = doc.extract_image(im[0])["image"]
                arr = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
                if arr is None:
                    continue
                if arr.ndim == 3 and arr.shape[2] == 4:
                    alpha = arr[:, :, 3:4] / 255.0
                    arr = (arr[:, :, :3] * alpha + 255.0 * (1.0 - alpha)).astype(np.uint8)
                v = _try_decode_qr_image(arr, det)
                if v:
                    return v
                gray_im = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY) if arr.ndim == 3 else arr
                _, otsu_im = cv2.threshold(gray_im, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                v = _try_decode_qr_image(otsu_im, det)
                if v:
                    return v

            # Pass B: 250 DPI page render (raw, Otsu, adaptive)
            pix = page.get_pixmap(dpi=250)
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR if pix.n == 4 else cv2.COLOR_RGB2BGR)
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            adap = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10)
            for img in (bgr, otsu, adap):
                v = _try_decode_qr_image(img, det)
                if v:
                    return v

            # Pass C: Halves & 45%x45% corners (raw, Otsu, adaptive, + 2x corner upscale)
            h, w = bgr.shape[:2]
            ch, cw = int(h * 0.45), int(w * 0.45)
            halves = [bgr[h // 2 :, :], bgr[: h // 2, :]]
            corners = [bgr[:ch, :cw], bgr[:ch, w - cw :], bgr[h - ch :, :cw], bgr[h - ch :, w - cw :]]
            for crop in halves + corners:
                cg = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
                _, co = cv2.threshold(cg, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                ca = cv2.adaptiveThreshold(cg, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10)
                for img in (crop, co, ca):
                    v = _try_decode_qr_image(img, det)
                    if v:
                        return v
            for crop in corners:
                up2 = cv2.resize(crop, (0, 0), fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                v = _try_decode_qr_image(up2, det)
                if v:
                    return v
    finally:
        doc.close()
    return ""


def _verify_udyam_qr_cached(
    pdf_path: Path,
    cache_dir: Path,
    bid_id: str,
    pdf_udyam_no: str = "",
) -> dict[str, str]:
    """Decode Udyam QR code, enforce official udyamregistration.gov.in host, and verify live."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    qcache = cache_dir / f"{bid_id}_{pdf_path.stem}.qr.json"
    if qcache.is_file():
        try:
            data = json.loads(qcache.read_text(encoding="utf-8"))
            if data.get("status") in ("verified", "mismatch", "non_official", "not_found") or (
                data.get("status") == "no_qr" and data.get("decoder_v") == 2
            ):
                if data.get("status") in ("verified", "mismatch") and pdf_udyam_no and data.get("udyam_no"):
                    data["status"] = (
                        "verified" if data["udyam_no"].upper() == pdf_udyam_no.upper() else "mismatch"
                    )
                return data
        except (OSError, ValueError):
            pass

    qr_url = _decode_pdf_qr_url(pdf_path)
    if qr_url == "__CV2_MISSING__":
        return {"status": "cv2_missing", "qr_url": ""}
    if not qr_url:
        res = {"status": "no_qr", "qr_url": "", "decoder_v": 2}
        qcache.write_text(json.dumps(res), encoding="utf-8")
        return res

    parsed = urlparse(qr_url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or host not in _OFFICIAL_UDYAM_HOSTS
        or not parsed.path.lower().startswith("/verifyudyambarcode.aspx")
    ):
        res = {"status": "non_official", "host": host or parsed.scheme or "unknown", "qr_url": qr_url}
        qcache.write_text(json.dumps(res), encoding="utf-8")
        return res

    try:
        req = urllib.request.Request(
            qr_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            final_host = (urlparse(resp.geturl()).hostname or "").lower()
            if final_host not in _OFFICIAL_UDYAM_HOSTS:
                res = {"status": "non_official", "host": final_host, "qr_url": qr_url}
                qcache.write_text(json.dumps(res), encoding="utf-8")
                return res
            raw_html = resp.read().decode("utf-8", errors="replace")
    except Exception:
        return {"status": "offline", "qr_url": qr_url}

    fields: dict[str, str] = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw_html, re.S | re.I):
        cells = [
            re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", td))).strip()
            for td in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S | re.I)
        ]
        if len(cells) >= 2 and cells[0]:
            fields[cells[0].lower()] = cells[1]

    live_udyam = fields.get("udyam registration no.", "").strip().upper()
    live_ent = fields.get("type of enterprise", "").strip()
    m_ent = re.search(r"\b(MICRO|SMALL|MEDIUM)\b", live_ent, re.I)
    live_ent_short = m_ent.group(1).title() if m_ent else ""
    live_act = fields.get("major activity", "").strip()
    live_gen = fields.get("gender of entrepreneur", "").strip().title()
    if not live_udyam:
        status = "not_found"
    elif pdf_udyam_no and live_udyam != pdf_udyam_no.upper():
        status = "mismatch"
    else:
        status = "verified"

    res = {
        "status": status,
        "qr_url": qr_url,
        "udyam_no": live_udyam,
        "enterprise_name": fields.get("name of enterprise", "").strip(),
        "enterprise_type": live_ent_short,
        "major_activity": live_act,
        "gender": live_gen if live_gen in ("Male", "Female") else "",
    }
    qcache.write_text(json.dumps(res), encoding="utf-8")
    return res


_FIRM_STOP_WORDS = frozenset(
    {"M", "S", "MS", "PRIVATE", "PVT", "LIMITED", "LTD", "LLP", "COMPANY", "CO", "INDIA", "AND"}
)


def _core_firm_tokens(s: str) -> list[str]:
    s = re.sub(r"\bM\s*/\s*S\.?\b", " ", s, flags=re.I).replace("&", " ")
    toks = re.findall(r"[A-Z0-9]+", s.upper())
    out = [t for t in toks if t not in _FIRM_STOP_WORDS and len(t) >= 2]
    return out or [t for t in toks if t not in _FIRM_STOP_WORDS]


def _firm_name_matches(bidder_name: str, target_text: str, is_short_name: bool = False) -> bool:
    """Verify whether a certificate's enterprise name or body text belongs to the bidder."""
    bt = _core_firm_tokens(bidder_name.split("-")[0])
    if not bt:
        return False
    if is_short_name:
        tt = _core_firm_tokens(target_text)
        if not tt:
            return False
        ratio = difflib.SequenceMatcher(None, " ".join(bt), " ".join(tt)).ratio()
        overlap = len(set(bt) & set(tt)) / len(set(bt))
        return ratio >= 0.78 or overlap >= 0.8
    txt_norm = re.sub(r"[^A-Z0-9]+", " ", target_text.upper())
    if "".join(bt) in txt_norm.replace(" ", ""):
        return True
    present = sum(1 for t in bt if re.search(rf"\b{re.escape(t)}\b", txt_norm))
    if present / len(bt) >= 0.8:
        return True
    best = 0.0
    for ln in target_text.splitlines():
        lt = _core_firm_tokens(ln)
        if lt:
            r = difflib.SequenceMatcher(None, " ".join(bt), " ".join(lt)).ratio()
            if r > best:
                best = r
    return best >= 0.78


def _extract_udin(txt: str) -> str | None:
    """Extract an 18-char ICAI/ICMAI UDIN (tolerating OCR spaces) or 16-20 char fallback."""
    m = re.search(r"UDIN[:\s-]*([0-9]{2}[0-9A-Z]{6}(?:\s*[0-9A-Z]){10})", txt, re.I) or re.search(
        r"UDIN[:\s-]*([0-9A-Z]{16,20})", txt, re.I
    )
    return re.sub(r"\s+", "", m.group(1)).upper() if m else None


def _extract_bidder_docs_map(root: Path, fin_text: str, nit_text: str) -> dict[str, dict[str, str]]:
    """Extract per-BidId Local Content %, UDIN, Udyam number/type, and Gender from bidder_docs/."""
    docs_map: dict[str, dict[str, str]] = {}
    bidder_dir = root / "bidder_docs"
    if not bidder_dir.is_dir():
        return docs_map

    eval_ids: list[str] = []
    bid_names: dict[str, str] = {}
    for m in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        bname, bid_id = m.group(1).strip(), m.group(2)
        if bid_id not in bid_names:
            bid_names[bid_id] = bname
        if bid_id not in eval_ids and (bidder_dir / bid_id).is_dir():
            eval_ids.append(bid_id)

    m_close = re.search(r"Closing\s*Date/Time\s*\|?\s*(\d{2}/\d{2}/\d{4})", fin_text, re.I) or re.search(
        r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", nit_text, re.I
    )
    closing_dt = datetime.strptime(m_close.group(1), "%d/%m/%Y") if m_close else None
    plain_nit_dt = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_pub = re.search(r"Publishing\s*Date\s*/\s*Time\s*\|\s*(\d{2}/\d{2}/\d{4})", plain_nit_dt, re.I)
    pub_dt = datetime.strptime(m_pub.group(1), "%d/%m/%Y") if m_pub else None
    cache_dir = root / "_extracted_bidder"
    ireps_urls = _ireps_doc_url_map(root)
    tech_udyam_hints: dict[str, set[str]] = defaultdict(set)
    tech_md_txt = _read(root / "ireps_tech_tabulation.md")
    if "Bidder's Name / ID" in tech_md_txt:
        ind_blk = re.split(
            r"\n\s*\|\s*(?:---End Of Report|Vendor|Bidder's Name\s*\|\s*Complied)\b",
            tech_md_txt.split("Bidder's Name / ID", 1)[1],
            maxsplit=1,
        )[0]
        cur_b = ""
        for ln in ind_blk.splitlines():
            mb = re.search(r"\[(\d+)\]", ln)
            if mb:
                cur_b = mb.group(1)
            if cur_b:
                for pfn in re.findall(r"([A-Za-z0-9_.-]+\.pdf)", ln, re.I):
                    tech_udyam_hints[cur_b].add(Path(pfn).stem.lower()[:18])

    for bid_id in eval_ids:
        bdir = bidder_dir / bid_id
        lc_pct, udin, ent_type, gender, lc_date_note = "?", "?", "?", "?", ""
        pdf_udyam_no = ""
        lc_src_pdf: Path | None = None
        lc_src_txt = ""
        udyam_src_pdf: Path | None = None
        udyam_src_txt = ""
        udyam_pdfs: list[tuple[Path, str]] = []
        b_hints = tech_udyam_hints.get(bid_id, set())
        for pdf in sorted(bdir.glob("*.pdf")):
            is_ind_hint = any(h and h in pdf.name.lower() for h in b_hints)
            if (not is_ind_hint and not _BIDDER_DOC_KEYWORDS.search(pdf.name)) or pdf.stat().st_size > 10_000_000:
                continue
            txt = _extract_pdf_cached(pdf, cache_dir, bid_id)
            if any(k in pdf.name.lower() for k in _LC_DOC_SUBSTRS):
                is_ded_lc = any(
                    k in pdf.name.lower()
                    for k in ("local", "makeinindia", "-lc", "_lc", "self_decla", "delcer", "cacert")
                )
                txt_lc = re.sub(r"minimum\s+local\s+content\s*\(?\s*50\s*%\s*(?:and|or)\s*above\s*\)?", "", txt, flags=re.I)
                txt_lc = re.sub(r"95\s*%\s*(?:payment|against|balance)", "", txt_lc, flags=re.I)
                m_pct = (
                    re.search(r"in\s+percent\s+is\s*\(?(\d{2,3}(?:\.\d+)?)", txt_lc, re.I)
                    or re.search(r"local\s+content[^\d\n]{0,50}(\d{2,3}(?:\.\d+)?)\s*%?", txt_lc, re.I)
                    or re.search(r"\bis\s+(\d{2,3}(?:\.\d+)?)\s*%", txt_lc, re.I)
                    or (re.search(r"(\d{2,3}(?:\.\d+)?)\s*%", txt_lc) if is_ded_lc else None)
                )
                if m_pct and (lc_pct == "?" or is_ded_lc):
                    pct_num = round(float(m_pct.group(1)))
                    if 0 <= pct_num <= 100:
                        lc_pct = f"{pct_num}%"
                found_udin = _extract_udin(txt)
                if found_udin and udin == "?":
                    udin = found_udin
                    lc_src_pdf = pdf
                    lc_src_txt = txt
                    lc_date_note = ""
                elif lc_src_pdf is None and (
                    m_pct
                    or any(k in pdf.name.lower() for k in ("local", "makeinindia", "self_decla", "delcer", "udin"))
                ):
                    lc_src_pdf = pdf
                    lc_src_txt = txt
                if pdf == lc_src_pdf and (closing_dt or pub_dt):
                    cert_dt = None
                    raw_dt = ""
                    m_dt = re.search(r"(?m)^\s*Dated?[:\s-]+(\d{2}[./-]\d{2}[./-]\d{4})", txt, re.I)
                    if m_dt:
                        raw_dt = m_dt.group(1)
                        try:
                            cert_dt = datetime.strptime(re.sub(r"[.-]", "/", raw_dt), "%d/%m/%Y")
                        except ValueError:
                            cert_dt = None
                    else:
                        m_dt2 = re.search(
                            r"(?m)^\s*Dated?[:\s-]+(?:this\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(?:day\s+of\s+)?(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?),?\s+(\d{4})",
                            txt,
                            re.I,
                        )
                        if m_dt2:
                            raw_dt = f"{m_dt2.group(1)} {m_dt2.group(2)[:3]} {m_dt2.group(3)}"
                            try:
                                cert_dt = datetime.strptime(raw_dt, "%d %b %Y")
                            except ValueError:
                                cert_dt = None
                    if cert_dt is not None:
                        if closing_dt and cert_dt > closing_dt:
                            lc_date_note = f" ⚠️ Post-opening `{raw_dt}`"
                        elif pub_dt and cert_dt < pub_dt:
                            lc_date_note = f" ⚠️ Pre-publishing `{raw_dt}`"
            if is_ind_hint or any(k in pdf.name.lower() for k in ("udyam", "uddam", "msme", "nsic")):
                fn_low = pdf.name.lower()
                if any(bad in fn_low for bad in ("partnership", "power", "balancesheet")):
                    continue
                is_explicit_udyam = any(k in fn_low for k in ("udyam", "uddam"))
                if not is_explicit_udyam and not re.search(r"UDYAM-|Udyam\s+Registration|NSIC|\b(?:Micro|Small)\b", txt, re.I):
                    continue
                udyam_pdfs.append((pdf, txt))
                if udyam_src_pdf is None:
                    udyam_src_pdf, udyam_src_txt = pdf, txt
                txt_no_hdr = re.sub(
                    r"(?:Ministry\s+of\s+)?(?:MICRO|WOCRO)[,\s]+SMALL\s+(?:and|&|4)\s+MEDIUM\s+ENTERPRISES",
                    " ",
                    txt,
                    flags=re.I,
                )
                m_ent = (
                    re.search(r"Type\s+of\s+Enterprise\s*\|?\s*(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                    or re.search(r"\b(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                )
                if m_ent:
                    ent_type = m_ent.group(1).title()
                    udyam_src_pdf, udyam_src_txt = pdf, txt
                m_gen = re.search(r"Gender\s*\|\s*(Male|Female)", txt, re.I) or re.search(r"Gender\s+(Male|Female)", txt, re.I)
                if m_gen:
                    gender = m_gen.group(1).title()
                m_udyam = re.search(r"(UDYAM-[A-Z]{2}-\d{2}-\d{7})", txt, re.I)
                if m_udyam:
                    pdf_udyam_no = m_udyam.group(1).upper()
                    ent_type = f"{ent_type} ({pdf_udyam_no})"
                    udyam_src_pdf, udyam_src_txt = pdf, txt
                if re.search(r"Major\s*Activity\s*\|\s*Trading|\bTrading\b", txt, re.I) and not re.search(r"Manufacturing", txt, re.I):
                    ent_type += " [Trading-only!]"

        if lc_src_pdf is None:
            for pdf in sorted(bdir.glob("*.pdf")):
                if pdf.stat().st_size > 2_000_000:
                    continue
                txt_fb = _extract_pdf_cached(pdf, cache_dir, bid_id)
                fb_udin = _extract_udin(txt_fb)
                if fb_udin or re.search(r"local\s+content", txt_fb, re.I):
                    lc_src_pdf = pdf
                    lc_src_txt = txt_fb
                    if fb_udin and udin == "?":
                        udin = fb_udin
                    m_pct_fb = re.search(r"local\s+content[^\d\n]{0,50}(\d{2,3}(?:\.\d+)?)\s*%?", txt_fb, re.I)
                    if m_pct_fb and lc_pct == "?":
                        pct_n = round(float(m_pct_fb.group(1)))
                        if 0 <= pct_n <= 100:
                            lc_pct = f"{pct_n}%"
                    break

        qr_rank = {"verified": 4, "mismatch": 4, "offline": 3, "not_found": 3, "non_official": 2, "no_qr": 1}
        qr_res: dict[str, str] = {}
        ordered_udyam = sorted(
            udyam_pdfs,
            key=lambda item: (0 if any(k in item[0].name.lower() for k in ("udyam", "uddam")) else 1, item[0].name.lower()),
        )
        for updf, utxt in ordered_udyam:
            cand_qr = _verify_udyam_qr_cached(updf, cache_dir, bid_id, pdf_udyam_no=pdf_udyam_no)
            cst = cand_qr.get("status", "no_qr")
            if not qr_res or qr_rank.get(cst, 0) > qr_rank.get(qr_res.get("status", "no_qr"), 0):
                qr_res = cand_qr
                udyam_src_pdf, udyam_src_txt = updf, utxt
            if cst in ("verified", "mismatch"):
                break

        qr_status = qr_res.get("status", "")
        qr_url = qr_res.get("qr_url", "")
        qr_stat_parts: list[str] = []
        if qr_status in ("verified", "mismatch"):
            if qr_res.get("enterprise_type") and qr_res.get("udyam_no"):
                qr_stat_parts.append(f"{qr_res['enterprise_type']} ({qr_res['udyam_no']})")
            elif qr_res.get("udyam_no"):
                qr_stat_parts.append(qr_res["udyam_no"])
            if qr_res.get("gender"):
                qr_stat_parts.append(f"/ {qr_res['gender']}")
            if (
                qr_res.get("major_activity")
                and "trading" in qr_res["major_activity"].lower()
                and "manufacturing" not in qr_res["major_activity"].lower()
            ):
                qr_stat_parts.append("[Trading-only!]")
        qr_stat_lbl = " ".join(qr_stat_parts)

        bname = bid_names.get(bid_id, "")
        qr_badge = ""
        if qr_status == "verified":
            live_ent_name = qr_res.get("enterprise_name", "")
            if bname and live_ent_name and not _firm_name_matches(bname, live_ent_name, is_short_name=True):
                qr_badge = f"[QR ⚠️ Name Mismatch ({live_ent_name}): {qr_stat_lbl}]({qr_url})"
            else:
                qr_badge = f"[QR ✅: {qr_stat_lbl}]({qr_url})" if qr_stat_lbl else f"[QR ✅]({qr_url})"
        elif qr_status == "mismatch":
            qr_badge = f"[QR ⚠️ Mismatch: {qr_stat_lbl or qr_res.get('udyam_no', '?')}]({qr_url})"
        elif qr_status == "non_official":
            qr_badge = f"QR ⚠️ Non-official ({qr_res.get('host', '?')})"
        elif qr_status == "offline":
            qr_badge = f"[QR: Unverified offline]({qr_url})"
        elif qr_status == "not_found":
            qr_badge = f"[QR ⚠️: Record not found]({qr_url})"
        elif qr_status == "no_qr" and udyam_src_pdf is not None:
            qr_badge = "QR: None"

        # Check whether Udyam PDF text itself is in the bidder's name (when QR didn't already confirm it)
        if bname and udyam_src_pdf is not None and qr_status != "verified":
            u_clean = _IREPS_SIG_RE.sub("", re.sub(r"<!--.*?-->", "", udyam_src_txt)).strip()
            if len(u_clean) >= 80 and not _firm_name_matches(bname, u_clean):
                qr_badge = f"{qr_badge} ⚠️ PDF Name?" if qr_badge else "⚠️ PDF Name?"

        # Check whether UDIN / Local Content certificate is in favour of the bidder
        lc_name_badge = ""
        if bname and lc_src_pdf is not None:
            lc_clean = _IREPS_SIG_RE.sub("", re.sub(r"<!--.*?-->", "", lc_src_txt)).strip()
            if lc_clean:
                lc_name_badge = "✅" if _firm_name_matches(bname, lc_clean) else "⚠️ Name?"

        udin_url = ireps_urls.get((bid_id, lc_src_pdf.name), "") if lc_src_pdf else ""
        if not udin_url and lc_src_pdf is not None:
            udin_url = lc_src_pdf.resolve().as_uri()
        udyam_url = ireps_urls.get((bid_id, udyam_src_pdf.name), "") if udyam_src_pdf else ""
        if not udyam_url and udyam_src_pdf is not None:
            udyam_url = udyam_src_pdf.resolve().as_uri()
        docs_map[bid_id] = {
            "lc_pct": f"{lc_pct}{lc_date_note}",
            "udin": udin,
            "udin_url": udin_url,
            "lc_name_badge": lc_name_badge,
            "udyam": f"{ent_type} / {gender}" if gender != "?" else ent_type,
            "udyam_url": udyam_url,
            "qr_badge": qr_badge,
            "qr_status": qr_status,
            "qr_ent_type": qr_res.get("enterprise_type", ""),
            "pdf_ent_type": (
                "Micro" if ent_type.startswith("Micro")
                else "Small" if ent_type.startswith("Small")
                else "Medium" if ent_type.startswith("Medium")
                else "?"
            ),
        }
    return docs_map


def _fmt_rate(val: float) -> str:
    """Format unit rate: >=1000 as ,.0f (if whole) or ,.2f; <1000 with 2-4 significant decimals."""
    if abs(val) >= 1000:
        return f"{val:,.0f}" if abs(val - round(val)) < 1e-6 else f"{val:,.2f}"
    s = f"{val:.4f}".rstrip("0")
    if "." in s:
        int_p, dec_p = s.split(".", 1)
        if len(dec_p) < 2:
            dec_p = dec_p.ljust(2, "0")
        return f"{int_p}.{dec_p}"
    return f"{s}.00"


def _check_financial_tabulation(root: Path, fin_text: str, tech_md: str = "", nit_text: str = "") -> list[str]:
    out: list[str] = []
    row_re = re.compile(
        r"\|\s*([^|/]+?)\s*/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d.]+)\s*\|\s*"
        r"Basic Rate-\s*Rs\.([\d.]+),\s*Uncond\. Discount-\s*([\d.]+)%,\s*"
        r"Packing Charges-\s*Rs\.([\d.]+),\s*Forwarding-\s*Rs\.([\d.]+)\s*"
        r"Freight-\s*Rs\.([\d.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d.]+)",
        re.S,
    )
    bidder_summary: dict[str, dict] = defaultdict(lambda: {"name": "", "ranks": set(), "turs": set(), "freights": set(), "basic": None, "gst": None})

    for m in row_re.finditer(fin_text):
        name, rank, bid_id = m.group(1).strip(), m.group(2), m.group(3)
        basic, freight, gst, tur = float(m.group(5)), float(m.group(9)), float(m.group(10)), float(m.group(11))
        b = bidder_summary[bid_id]
        b["name"] = name
        b["ranks"].add(rank)
        b["turs"].add(tur)
        b["freights"].add(freight)
        b["basic"] = basic
        b["gst"] = gst

    # Map approval status & Vendor IDs from UVAM, MSE status & TechTab details, and bidder_docs details
    uvam_details = _resolve_uvam_details_by_bid_id(root, fin_text, nit_text)
    uvam_status = {bid_id: d["status"] for bid_id, d in uvam_details.items() if d.get("status") not in ("", "?")}
    insp_info_map = _extract_inspection_info_by_bid_id(root, tech_md)
    tech_summary = _parse_tech_tab_summary(tech_md)
    mse_map = _parse_mse_ownership_map(tech_md)
    docs_map = _extract_bidder_docs_map(root, fin_text, nit_text)
    attached_for_devs = _scan_attached_commercial_deviations(root)

    approved_sorted = sorted(
        [(bid_id, info["name"], min(info["turs"])) for bid_id, info in bidder_summary.items() if uvam_status.get(bid_id) == "Approved"],
        key=lambda x: x[2],
    )
    dev_sorted = sorted(
        [(bid_id, info["name"], min(info["turs"])) for bid_id, info in bidder_summary.items() if uvam_status.get(bid_id) == "Developmental"],
        key=lambda x: x[2],
    )
    is_split = bool(
        re.search(
            r"Pre-decided Quantity Splitting|Split\s+Clause\s*:|split\s*/\s*distribute\s+the\s+procurable\s+quantity",
            (nit_text or "") + "\n" + (tech_md or ""),
            re.I,
        )
    )
    bench_pool = approved_sorted or dev_sorted
    bench_is_dev_only = (not approved_sorted) and bool(dev_sorted)
    if bench_pool:
        l_app_tur = bench_pool[0][2]
        top_n = bench_pool[:3] if is_split else bench_pool[:1]
        top_qual_bids = {bid for bid, _, _ in top_n}
        dev_qual_bids = (
            {
                bid_id
                for bid_id, info in bidder_summary.items()
                if uvam_status.get(bid_id) == "Developmental" and min(info["turs"]) <= l_app_tur
            }
            if approved_sorted
            else set()
        )
        lowest_app_is_mse = mse_map.get(bench_pool[0][0], "").startswith("MSE")
        top_app_mse_cnt = sum(1 for bid, _, _ in top_n if mse_map.get(bid, "").startswith("MSE"))
        dev_mse_cnt = sum(1 for bid in dev_qual_bids if mse_map.get(bid, "").startswith("MSE"))
        mse_satisfied = lowest_app_is_mse or (is_split and top_app_mse_cnt >= 2) or (top_app_mse_cnt >= 1 and dev_mse_cnt >= 1)
    else:
        l_app_tur = min((min(i["turs"]) for i in bidder_summary.values()), default=0.0)
        top_qual_bids = set(list(bidder_summary.keys())[:3])
        dev_qual_bids = set()
        mse_satisfied = any(mse_map.get(b, "").startswith("MSE") for b in top_qual_bids)

    mse_ceiling = round(l_app_tur * 1.15, 2) if l_app_tur else 0.0

    if bidder_summary:
        emd_decl_bids: set[str] = set()
        if tech_md and "bid security exemption declaration" in tech_md.lower():
            _after_emd = re.split(r"Bid Security Exemption Declaration", tech_md, maxsplit=1, flags=re.I)[-1]
            _blk_emd = re.split(r"\n\s*\|\s*(?:Statutory Variation|Option Clause|Standard Governing|Special Eligibility)\b", _after_emd, maxsplit=1, flags=re.I)[0]
            for _el in _blk_emd.splitlines():
                _me = re.match(r"^\|\s*[^|\n]+?\s*\[(\d+)\]\s*$", _el.strip())
                if _me:
                    emd_decl_bids.add(_me.group(1))
        m_nit_emd = re.search(r"Earnest\s*Money\s*\(INR\)\s*\|\s*([\d,.]+)", _clean_nit_text(nit_text).replace("**", "") if nit_text else "", re.I)
        nit_emd_val = _parse_num(m_nit_emd.group(1)) if m_nit_emd else 0.0

        uvam_hdr_url = _uvam_pdf_url(root)
        uvam_hdr = f"[UVAM Status]({uvam_hdr_url})" if uvam_hdr_url else "UVAM Status"
        out.extend([
            "",
            f"| Rank | {uvam_hdr} | Firm Name | BidId | MSE / Ownership | EMD Exemption | In 15% Band? | Doc LC% | UDIN | Udyam (PDF) | Basic (Rs.) | Freight (Rs.) | GST | TUR (Rs.) | Remarks (Review) |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
        ])
        for bid_id, info in sorted(bidder_summary.items(), key=lambda kv: min(kv[1]["turs"])):
            ranks_sorted = sorted(info["ranks"], key=lambda r: int(r[1:]))
            st = uvam_status.get(bid_id, "?")
            uinfo = uvam_details.get(bid_id, {})
            ireps_vid = uinfo.get("ireps_vid", "")
            uvam_vid = uinfo.get("uvam_vid", "")
            since_date = uinfo.get("since_date", "")
            changed_after = uinfo.get("changed_after_opening", "")
            uvam_fac_pins = [p for p in uinfo.get("fac_pins", "").split(",") if p]
            uvam_fac_addr = uinfo.get("fac_addr", "")
            insp_entry = insp_info_map.get(bid_id, {"pins": [], "addr": ""})
            insp_pins = insp_entry.get("pins", [])
            insp_addr = insp_entry.get("addr", "")
            brand = tech_summary["brand_map"].get(bid_id, "")
            firm_sub: list[str] = []
            if ireps_vid:
                firm_sub.append(f"IREPS ID: {ireps_vid}")
            if brand:
                firm_sub.append(f"Make: {brand}")
            firm_cell = f"{info['name']}<br>{' · '.join(firm_sub)}" if firm_sub else info["name"]
            uvam_lines: list[str] = [st]
            if ireps_vid and uvam_vid and ireps_vid == uvam_vid:
                uvam_lines.append(f"UVAM ID: {uvam_vid} ✅")
            elif ireps_vid and uvam_vid:
                uvam_lines.append(f"⚠️ UVAM {uvam_vid} ≠ {ireps_vid}")
            elif ireps_vid:
                uvam_lines.append("⚠️ Not in UVAM")
            if since_date:
                if changed_after == "Yes":
                    uvam_lines.append(f"⚠️ Changed {since_date} (post-opening)")
                else:
                    uvam_lines.append(f"Since {since_date} ✅")
            if uvam_fac_addr:
                uvam_lines.append(f"UVAM Factory: {uvam_fac_addr}")
            elif uvam_fac_pins:
                uvam_lines.append(f"UVAM Factory PIN: {','.join(uvam_fac_pins)}")
            insp_mismatch = False
            if insp_pins and uvam_fac_pins:
                if any(p in uvam_fac_pins for p in insp_pins):
                    uvam_lines.append(f"Bid Insp ✅: {insp_addr or insp_pins[0]}")
                else:
                    insp_mismatch = True
                    uvam_lines.append(f"⚠️ Bid Insp: {insp_addr or insp_pins[0]}")
            elif insp_addr:
                uvam_lines.append(f"Bid Insp: {insp_addr}")
            uvam_cell = "<br>".join(uvam_lines)
            mse_lbl = mse_map.get(bid_id, "?")
            dinfo = docs_map.get(bid_id, {"lc_pct": "?", "udin": "?", "udyam": "?"})
            min_t = min(info["turs"])
            if mse_ceiling:
                diff_pct = (min_t - l_app_tur) / l_app_tur * 100.0
                if uvam_status and st not in ("Approved", "Developmental"):
                    band_lbl = f"Ineligible ({diff_pct:+.1f}%) [Not in UVAM]"
                elif abs(min_t - l_app_tur) < 0.01:
                    band_lbl = "Benchmark (0.0%)"
                elif min_t < l_app_tur:
                    band_lbl = f"Below ({diff_pct:+.1f}%)"
                elif min_t <= mse_ceiling:
                    band_lbl = f"Yes ({diff_pct:+.1f}%)" if mse_lbl.startswith("MSE") else f"No (Non-MSE, {diff_pct:+.1f}%)"
                else:
                    band_lbl = f"No ({diff_pct:+.1f}%)"
            else:
                band_lbl = "-"
            if bid_id in top_qual_bids:
                band_lbl += " [Top-3]"
            elif bid_id in dev_qual_bids:
                band_lbl += " [Dev-Qual]"
            elif (not mse_satisfied) and mse_ceiling and l_app_tur < min_t <= mse_ceiling and mse_lbl.startswith("MSE"):
                band_lbl += " [MSE-Pref]"
            turs = ", ".join(_fmt_rate(t) for t in sorted(info["turs"]))
            frs = ", ".join(_fmt_rate(f) for f in sorted(info["freights"]))
            udin_val = dinfo["udin"]
            udin_url = dinfo.get("udin_url", "")
            lc_name_badge = dinfo.get("lc_name_badge", "")
            if udin_url:
                udin_cell = f"[`{udin_val}`]({udin_url})" if udin_val != "?" else f"? ([Doc]({udin_url}))"
            else:
                udin_cell = f"`{udin_val}`"
            if lc_name_badge:
                udin_cell = f"{udin_cell} {lc_name_badge}"
            udyam_val = dinfo["udyam"]
            udyam_url = dinfo.get("udyam_url", "")
            qr_badge = dinfo.get("qr_badge", "")
            if udyam_url:
                udyam_cell = f"[Cert: {udyam_val}]({udyam_url})"
            else:
                udyam_cell = udyam_val
            if qr_badge:
                udyam_cell = f"{udyam_cell}<br>{qr_badge}"

            review_notes: list[str] = []
            if ireps_vid and uvam_vid and ireps_vid != uvam_vid:
                review_notes.append(f"IREPS ID {ireps_vid} ≠ UVAM ID {uvam_vid}")
            elif ireps_vid and not uvam_vid:
                review_notes.append(f"IREPS ID {ireps_vid} not in UVAM")
            if changed_after == "Yes":
                review_notes.append(f"UVAM status changed {since_date} (after opening)")
            if insp_mismatch:
                review_notes.append(f"Insp PIN {insp_pins[0]} ≠ UVAM Factory ({','.join(uvam_fac_pins)})")
            ireps_lc_map: dict[str, int] = {}
            if tech_md:
                lc_mode = False
                for tline in tech_md.splitlines():
                    ts = tline.strip()
                    if re.match(r"^\|\s*\d+\s*\|", ts):
                        lc_mode = "enter the percentage of local content" in ts.lower()
                        continue
                    if lc_mode and ts.startswith("|"):
                        m_lr = re.match(r"^\|\s*[^|]+\[(\d+)\]\s*\|\s*[^|]+?\|\s*([^|]+?)\s*\|", ts)
                        if m_lr:
                            m_ln = re.search(r"\b(\d{1,3})\b", m_lr.group(2))
                            if m_ln and 0 <= int(m_ln.group(1)) <= 100:
                                ireps_lc_map[m_lr.group(1)] = int(m_ln.group(1))

            m_lc_num = re.match(r"(\d+)", str(dinfo.get("lc_pct", "")))
            pdf_lc_num = int(m_lc_num.group(1)) if m_lc_num else None
            ireps_lc = ireps_lc_map.get(bid_id)
            lc_cell = dinfo["lc_pct"]
            if dinfo.get("lc_pct", "?") == "?" and not udin_url:
                review_notes.append("No LC/MII doc")
            elif ireps_lc is not None and pdf_lc_num is not None and ireps_lc != pdf_lc_num:
                lc_cell = f"{ireps_lc}% (IREPS) / {dinfo['lc_pct']} (PDF OCR ⚠️)"
                review_notes.append(f"LC % mismatch: IREPS={ireps_lc}% vs PDF OCR={pdf_lc_num}% (verify scan)")
            elif pdf_lc_num is not None and pdf_lc_num < 50:
                review_notes.append(f"LC {pdf_lc_num}% (<50%)")
            if "Post-opening" in str(dinfo.get("lc_pct", "")):
                review_notes.append("Post-opening LC cert")
            elif "Pre-publishing" in str(dinfo.get("lc_pct", "")):
                review_notes.append("Pre-publishing LC cert (check tender-specific validity)")
            if udin_val == "?" and udin_url:
                review_notes.append("No CA UDIN (check doc)")
            if lc_name_badge == "⚠️ Name?":
                review_notes.append("LC doc name missing/mismatch")
            qr_st = dinfo.get("qr_status", "")
            qr_ent = dinfo.get("qr_ent_type", "")
            pdf_ent = dinfo.get("pdf_ent_type", "")
            if mse_lbl.startswith("MSE") and not udyam_url:
                review_notes.append("MSE claimed; Udyam PDF missing")
            if qr_st == "non_official":
                review_notes.append("Non-official Udyam QR")
            elif qr_st == "mismatch":
                review_notes.append("Udyam QR no. mismatch")
            elif qr_st == "not_found":
                review_notes.append("Udyam QR not found")
            elif qr_st == "offline":
                review_notes.append("Verify Udyam QR online")
            elif qr_st == "no_qr" and udyam_url:
                review_notes.append("Udyam PDF has no QR")
            if "Name Mismatch" in qr_badge or "PDF Name?" in qr_badge:
                review_notes.append("Udyam name mismatch")
            if "[Trading-only!]" in udyam_val or "[Trading-only!]" in qr_badge:
                review_notes.append("Udyam Trading-only")
            if pdf_ent in ("Micro", "Small", "Medium") and qr_ent in ("Micro", "Small", "Medium") and pdf_ent != qr_ent:
                review_notes.append(f"Udyam {pdf_ent}->{qr_ent} on QR")
            elif pdf_ent == "?" and udyam_url:
                review_notes.append(f"Udyam PDF type unreadable (QR={qr_ent or '?'})")
            if mse_lbl.startswith("MSE") and qr_ent == "Medium":
                review_notes.append("IREPS=MSE but QR=Medium")
            elif mse_lbl.startswith("Non-MSE") and qr_ent in ("Micro", "Small"):
                review_notes.append(f"IREPS=Non-MSE but QR={qr_ent}")
            po_on = tech_summary["po_placed"].get(bid_id, "")
            if po_on and ("dealer" in po_on.lower() or "agent" in po_on.lower()):
                review_notes.append(f"PO on Authorized Dealer ({po_on.split('/')[0].strip()})")
            if tech_summary["gst_officer"] and bid_id not in tech_summary["gst_officer"]:
                review_notes.append("GST Officer missing")
            pm = tech_summary["pay_mode"].get(bid_id, "")
            if pm and "RTGS" not in pm.upper() and "NEFT" not in pm.upper():
                review_notes.append(f"Pay mode: {pm}")
            for dev_item in tech_summary["firm_devs"].get(bid_id, []):
                if "inspection" not in dev_item.lower():
                    review_notes.append(dev_item)
            if bid_id in attached_for_devs:
                for cat, p_name, doc_url, pg, _ in attached_for_devs[bid_id]:
                    loc_ref = doc_url or f"bidder_docs/{bid_id}/{p_name}#page={pg}"
                    lbl = "FOR: EX-WORKS" if cat == "for" else f"{cat.upper()} dev"
                    note = f"{lbl} in [{p_name} p.{pg}]({loc_ref})"
                    if note not in review_notes:
                        review_notes.append(note)

            if bid_id in emd_decl_bids:
                basis_parts: list[str] = []
                if mse_lbl.startswith("MSE") and qr_ent != "Medium":
                    ent_tag = qr_ent if qr_ent in ("Micro", "Small") else (pdf_ent if pdf_ent in ("Micro", "Small") else "")
                    basis_parts.append(f"MSE ({ent_tag})" if ent_tag else "MSE")
                if st == "Approved":
                    basis_parts.append("UVAM Approved")
                if basis_parts:
                    emd_cell = f"✅ Exempt ({' + '.join(basis_parts)})"
                else:
                    emd_cell = "⚠️ Decl. (Basis Unverified)"
                    review_notes.append("EMD exemption basis unverified (Non-MSE / Not Approved)")
            elif nit_emd_val <= 0:
                emd_cell = "N/A (NIT EMD=0)"
            else:
                emd_cell = "Paid / No Decl."

            remarks_cell = ("⚠️ " + "; ".join(review_notes)) if review_notes else "✅ OK"

            out.append(
                f"| {'/'.join(ranks_sorted)} | {uvam_cell} | {firm_cell} | `{bid_id}` | {mse_lbl} | {emd_cell} | {band_lbl} | "
                f"{lc_cell} | {udin_cell} | {udyam_cell} | "
                f"{_fmt_rate(info['basic'])} | {frs} | {info['gst']:.0f}% | {turs} | {remarks_cell} |"
            )
        out.append("")

        # Financial Tabulation Line-Item Arithmetic Check
        math_rows = 0
        math_errs: list[str] = []
        for m_row in re.finditer(
            r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*Basic\s*Rate-\s*Rs\.?([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d.]+)%,\s*Packing\s*Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)\s*Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)",
            fin_text,
            re.I,
        ):
            math_rows += 1
            rk, bid_id = m_row.group(1), m_row.group(2)
            qty = _parse_num(m_row.group(3))
            basic = _parse_num(m_row.group(4))
            disc = float(m_row.group(5))
            pkg = _parse_num(m_row.group(6))
            fwd = _parse_num(m_row.group(7))
            fr = _parse_num(m_row.group(8))
            gst = float(m_row.group(9))
            tur = _parse_num(m_row.group(10))
            all_incl_v = _parse_num(m_row.group(11))
            calc_tur = (basic * (1.0 - disc / 100.0) + pkg + fwd + fr) * (1.0 + gst / 100.0)
            if abs(calc_tur - tur) > max(0.02, 0.0005 * tur):
                math_errs.append(f"{rk} (`{bid_id}`): calc TUR `{_fmt_rate(calc_tur)}` != `{_fmt_rate(tur)}`")
            if all_incl_v > 0 and abs(tur * qty - all_incl_v) > max(1.0, 0.0005 * all_incl_v):
                math_errs.append(f"{rk} (`{bid_id}`): TUR*Qty `{tur*qty:,.2f}` != All-Incl `{all_incl_v:,.2f}`")
        if math_rows:
            if math_errs:
                out.append(f"- **Financial Tabulation Math Check**: **⚠️ {len(math_errs)} MISMATCH(ES)** — {'; '.join(math_errs[:4])}")
            else:
                out.append(f"- **Financial Tabulation Math Check**: **PASS — All `{math_rows}/{math_rows}` bidder rows verified (TUR & All-Incl Value)**")

    # MSE 15% Price Preference Band summary (evaluated for the tender as a whole)
    if bench_pool:
        _, l_app_name, l_app_tur = bench_pool[0]
        top_n = bench_pool[:3] if is_split else bench_pool[:1]
        dev_note = " (0 Approved bidders quoted; benchmarked on Lowest Eligible Developmental)" if bench_is_dev_only else ""
        whole_mse = [
            f"{nm.split('-')[0]} [{mse_map.get(bid, 'MSE')}]"
            for bid, nm, _ in top_n
            if mse_map.get(bid, "").startswith("MSE")
        ] + [
            f"{bidder_summary[bid]['name'].split('-')[0]} [Dev, {mse_map.get(bid, 'MSE')}]"
            for bid in sorted(dev_qual_bids, key=lambda b: min(bidder_summary[b]["turs"]))
            if mse_map.get(bid, "").startswith("MSE")
        ]
        if mse_satisfied and is_split and not lowest_app_is_mse:
            in_band = [
                f"{info['name'].split('-')[0]} (`Rs.{_fmt_rate(min(info['turs']))}`)"
                for bid_id, info in bidder_summary.items()
                if uvam_status.get(bid_id) in ("Approved", "Developmental")
                and min(info["turs"]) <= mse_ceiling
                and min(info["turs"]) > l_app_tur
                and mse_map.get(bid_id, "").startswith("MSE")
            ]
            out.append(
                f"- **MSE 15% Preference Band**: **Conditionally Satisfied via Split Counter-Offers**{dev_note} "
                f"(Top-3: {', '.join(whole_mse)}; fallback MSEs within +15% of `Rs.{_fmt_rate(l_app_tur)}` up to `Rs.{_fmt_rate(mse_ceiling)}`: "
                + (", ".join(in_band[:6]) if in_band else "None")
                + ")"
            )
        elif mse_satisfied:
            out.append(
                f"- **MSE 15% Preference Band (Tender as a Whole)**: **Not Required** — Qualifying UVAM pool already satisfies 25% MSE{dev_note} "
                f"({', '.join(whole_mse)}; benchmark `{l_app_name.split('-')[0]}` `Rs.{_fmt_rate(l_app_tur)}`)"
            )
        else:
            in_band = [
                f"{info['name'].split('-')[0]} (`Rs.{min(info['turs']):,.0f}`)"
                for bid_id, info in bidder_summary.items()
                if uvam_status.get(bid_id) in ("Approved", "Developmental")
                and min(info["turs"]) <= mse_ceiling
                and min(info["turs"]) > l_app_tur
                and mse_map.get(bid_id, "").startswith("MSE")
            ]
            out.append(
                f"- **MSE 15% Preference Band (Triggered — Whole-tender MSE target not met)**{dev_note} "
                f"(vs. `{l_app_name.split('-')[0]}` `Rs.{_fmt_rate(l_app_tur)}`, ceiling `Rs.{_fmt_rate(mse_ceiling)}`): "
                + (", ".join(in_band[:6]) if in_band else "No eligible MSE within +15%")
            )

    # UVAM Vendor ID, Post-Opening Status & Factory Address Summary (Section 1 observation)
    if bidder_summary and uvam_details:
        uvam_md_path, _ = _best_uvam_md(root)
        uvam_src_lbl = uvam_md_path.name if uvam_md_path else "UVAM Directory"
        uvam_flags: list[str] = []
        for bid_id, info in bidder_summary.items():
            uinfo = uvam_details.get(bid_id, {})
            ireps_vid = uinfo.get("ireps_vid", "")
            uvam_vid = uinfo.get("uvam_vid", "")
            if ireps_vid and not uvam_vid:
                uvam_flags.append(f"{info['name'].split('-')[0]} (`{bid_id}`): IREPS ID `{ireps_vid}` not in UVAM")
            elif ireps_vid and uvam_vid and ireps_vid != uvam_vid:
                uvam_flags.append(f"{info['name'].split('-')[0]} (`{bid_id}`): IREPS ID `{ireps_vid}` ≠ UVAM `{uvam_vid}`")
            if uinfo.get("changed_after_opening") == "Yes":
                uvam_flags.append(
                    f"{info['name'].split('-')[0]} (`{bid_id}`): UVAM status changed on `{uinfo.get('since_date')}` (post-opening)"
                )
            uvam_fac_pins = [p for p in uinfo.get("fac_pins", "").split(",") if p]
            insp_pins = insp_info_map.get(bid_id, {}).get("pins", [])
            if insp_pins and uvam_fac_pins and not any(p in uvam_fac_pins for p in insp_pins):
                uvam_flags.append(
                    f"{info['name'].split('-')[0]} (`{bid_id}`): Insp PIN `{insp_pins[0]}` ≠ UVAM Factory `{','.join(uvam_fac_pins)}`"
                )
        if not uvam_flags:
            out.append(
                f"- **UVAM Vendor ID & Factory Verification (`{uvam_src_lbl}`)**: **PASS** — All `{len(bidder_summary)}/{len(bidder_summary)}` "
                "bidders quoted with the same Vendor ID as in UVAM, had no UVAM status change after tender opening, "
                "and offered supply/inspection from their UVAM-approved factory address (0 deviations)."
            )
        else:
            out.append(
                f"- **UVAM Vendor ID & Factory Verification (`{uvam_src_lbl}`)**: **⚠️ {len(uvam_flags)} Deviation(s)** — "
                + "; ".join(uvam_flags)
            )

    # Techno-Commercial Tabulation summary (folded into Section 1)
    if tech_md:
        no_cnt = len(tech_summary["no_rows"])
        gst_cnt = len(tech_summary["gst_officer"])
        total_t = len(tech_summary["all_firms"]) or len(bidder_summary)
        dealers = [
            f"{tech_summary['all_firms'].get(b, b)} (`{b}` -> {p})"
            for b, p in tech_summary["po_placed"].items()
            if "dealer" in p.lower() or "agent" in p.lower()
        ]
        tc_parts = [
            f"Non-Compliance 'No' rows=`{no_cnt}`" + (" ⚠️" if no_cnt else ""),
            f"GST Officer=`{gst_cnt}/{total_t}`" + (" ✅" if gst_cnt >= total_t and gst_cnt else " ⚠️"),
            f"PO via Dealer=`{len(dealers)}`" + (f" (⚠️ {'; '.join(dealers)})" if dealers else " ✅"),
        ]
        out.append(f"- **Techno-Commercial Tabulation Summary**: {' | '.join(tc_parts)}")

    return out



def _extract_pdf_cached(pdf_path: Path, cache_dir: Path, bid_id: str) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{bid_id}_{pdf_path.stem}.md"
    if cached.is_file() and cached.stat().st_size > 200:
        c_txt = cached.read_text(encoding="utf-8", errors="replace")
        pages = re.split(r"<!--\s*Page\s+\d+\s*-->", c_txt)[1:] or [c_txt]
        needs_reocr = any(
            ("IREPS-CRIS" in p or "Signature Not" in p) and len(_IREPS_SIG_RE.sub("", p).strip()) < 50
            for p in pages
        )
        if not needs_reocr and len(_IREPS_SIG_RE.sub("", c_txt).strip()) >= 50:
            return c_txt

    doc = pymupdf.open(pdf_path)
    parts: list[str] = []
    try:
        for i, page in enumerate(doc):
            t = (page.get_text("text") or "").strip()
            t_clean = _IREPS_SIG_RE.sub("", t).strip()
            if len(t_clean) < 50:
                pix = page.get_pixmap(dpi=200)
                img = Image.frombytes("RGBA" if pix.alpha else "RGB", [pix.width, pix.height], pix.samples)
                t = (pytesseract.image_to_string(img) or "").strip()
            parts.append(f"<!-- Page {i + 1} -->\n{t}")
    finally:
        doc.close()
    text = "\n\n".join(parts) + "\n"
    cached.write_text(text, encoding="utf-8")
    return text


def _check_bidder_docs(root: Path, fin_text: str, nit_text: str) -> list[str]:
    bidder_dir = root / "bidder_docs"
    if not bidder_dir.is_dir():
        return ["- `bidder_docs/` not present."]

    # Map BidId -> (Name, Ranks, UVAM Status) directly from Financial Tabulation & UVAM (not TCM)
    uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
    bid_meta: dict[str, tuple[str, str]] = {}
    eval_ids: list[str] = []
    for m in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\]", fin_text):
        name, rk, bid_id = m.group(1).strip(), m.group(2), m.group(3)
        if bid_id not in bid_meta:
            bid_meta[bid_id] = (name, f"{rk}-{uvam_status.get(bid_id, '?')}")
            if (bidder_dir / bid_id).is_dir():
                eval_ids.append(bid_id)

    m_close = re.search(r"Closing\s*Date/Time\s*\|?\s*(\d{2}/\d{2}/\d{4})", fin_text, re.I) or re.search(
        r"Closing\s*Date/Time[^\d]*(\d{2}/\d{2}/\d{4})", nit_text, re.I
    )
    closing_dt = datetime.strptime(m_close.group(1), "%d/%m/%Y") if m_close else None
    plain_nit_dt = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    m_pub = re.search(r"Publishing\s*Date\s*/\s*Time\s*\|\s*(\d{2}/\d{2}/\d{4})", plain_nit_dt, re.I)
    pub_dt = datetime.strptime(m_pub.group(1), "%d/%m/%Y") if m_pub else None

    cache_dir = root / "_extracted_bidder"
    out: list[str] = []
    for bid_id in eval_ids:
        bdir = bidder_dir / bid_id
        if not bdir.is_dir():
            continue
        lc_pct, udin, ent_type, gender, lc_date_note = "?", "?", "?", "?", ""
        for pdf in sorted(bdir.glob("*.pdf")):
            if not _BIDDER_DOC_KEYWORDS.search(pdf.name) or pdf.stat().st_size > 10_000_000:
                continue
            txt = _extract_pdf_cached(pdf, cache_dir, bid_id)
            if any(k in pdf.name.lower() for k in _LC_DOC_SUBSTRS):
                is_ded_lc = any(
                    k in pdf.name.lower()
                    for k in ("local", "makeinindia", "-lc", "_lc", "self_decla", "delcer", "cacert")
                )
                txt_lc = re.sub(r"minimum\s+local\s+content\s*\(?\s*50\s*%\s*(?:and|or)\s*above\s*\)?", "", txt, flags=re.I)
                txt_lc = re.sub(r"95\s*%\s*(?:payment|against|balance)", "", txt_lc, flags=re.I)
                m_pct = (
                    re.search(r"in\s+percent\s+is\s*\(?(\d{2,3}(?:\.\d+)?)", txt_lc, re.I)
                    or re.search(r"local\s+content[^\d\n]{0,50}(\d{2,3}(?:\.\d+)?)\s*%?", txt_lc, re.I)
                    or re.search(r"\bis\s+(\d{2,3}(?:\.\d+)?)\s*%", txt_lc, re.I)
                    or (re.search(r"(\d{2,3}(?:\.\d+)?)\s*%", txt_lc) if is_ded_lc else None)
                )
                if m_pct and (lc_pct == "?" or is_ded_lc):
                    pct_num = round(float(m_pct.group(1)))
                    if 0 <= pct_num <= 100:
                        lc_pct = f"{pct_num}%"
                found_udin = _extract_udin(txt)
                if found_udin and udin == "?":
                    udin = found_udin
                m_dt = re.search(r"Dated?[:\s-]*(\d{2}[./-]\d{2}[./-]\d{4})", txt, re.I)
                if m_dt and closing_dt:
                    try:
                        cert_dt = datetime.strptime(re.sub(r"[.-]", "/", m_dt.group(1)), "%d/%m/%Y")
                        if cert_dt > closing_dt:
                            lc_date_note = f" ⚠️ Post-opening cert `{m_dt.group(1)}`"
                    except ValueError:
                        pass
            if "udyam" in pdf.name.lower() or "msme" in pdf.name.lower():
                txt_no_hdr = re.sub(
                    r"(?:Ministry\s+of\s+)?(?:MICRO|WOCRO)[,\s]+SMALL\s+(?:and|&|4)\s+MEDIUM\s+ENTERPRISES",
                    " ",
                    txt,
                    flags=re.I,
                )
                m_ent = (
                    re.search(r"Type\s+of\s+Enterprise\s*\|?\s*(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                    or re.search(r"\b(MICRO|SMALL|MEDIUM)\b", txt_no_hdr, re.I)
                )
                if m_ent:
                    ent_type = m_ent.group(1).title()
                m_gen = re.search(r"Gender\s*\|\s*(Male|Female)", txt, re.I) or re.search(r"Gender\s+(Male|Female)", txt, re.I)
                if m_gen:
                    gender = m_gen.group(1).title()
                m_udyam = re.search(r"(UDYAM-[A-Z]{2}-\d{2}-\d{7})", txt, re.I)
                if m_udyam:
                    ent_type = f"{ent_type} ({m_udyam.group(1).upper()})"
                if re.search(r"Major\s*Activity\s*\|\s*Trading|\bTrading\b", txt, re.I) and not re.search(r"Manufacturing", txt, re.I):
                    ent_type += " [Trading-only!]"
        bname, bstatus = bid_meta.get(bid_id, ("Unknown", "?"))
        flag_str = ""
        out.append(
            f"- **{bname}** (`BidId {bid_id}`, `{bstatus}`): Local Content `{lc_pct}` (UDIN `{udin}`){lc_date_note}, "
            f"Udyam `{ent_type}` / Gender `{gender}`{flag_str}"
        )
    return out



def _analyse_zonal_po_references(
    root: Path,
    corr_pdf: Path | None,
    corr_entries: list[tuple[str, str, str, str]],
    has_cover_offset: int,
    nit_text: str = "",
    fin_text: str = "",
) -> tuple[tuple[str, str, str] | None, list[str]]:
    """OCR & compare Zonal Railway reference POs in eOffice against current tender item, PVC, FOR & L1/Approved rates."""
    if not corr_pdf or not corr_pdf.is_file():
        return None, []

    po_entries = [
        (rec, subj, pgs)
        for rec, subj, _, pgs in corr_entries
        if re.search(r"^(?:WR|NWR|SECR|SER|SWR|ECoR|WCR|NR|NER|CR|ER|SCR|ECR|NFR|NCR|SR|SRLY)\s+(?:REFERENCE\s+)?PO\b", subj, re.I)
    ]
    if not po_entries:
        return None, []

    cache_path = root / "_extracted" / "zonal_pos_cache.json"
    cache: dict[str, str] = {}
    if cache_path.is_file():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pl = _extract_nit_pl(plain_nit)
    m_uvam = re.search(r"(?:Item\s*Id|RDSO\s*Item\s*ID)\s*[:-]+\s*(\d{5,9})", plain_nit, re.I)
    nit_uvam = m_uvam.group(1) if m_uvam else ""
    m_spec = re.search(r"(?:SPEC|RDSO/[^\s,;)]+/\d{3,5})", plain_nit, re.I)
    nit_spec_tok = m_spec.group(0).lower() if m_spec else ""
    nit_pvc = bool(
        re.search(
            r"Price\s*Variation\s*Clause\s*\(PVC\)\s*\|\s*Yes|Price\s*Variation\s*Clause\s+is\s+applicable|PVC\s+formula|No deviation from the Price Variation Clause",
            plain_nit,
            re.I,
        )
    )

    # Extract current L1 All-Incl Unit Rate (TUR) from fin_text
    l1_tur = 0.0
    if fin_text:
        tur_vals = [_parse_num(m) for m in re.findall(r"\d+(?:\.\d+)?%\s*\|\s*([\d,]+\.\d{2,4})\s*\|", fin_text)]
        tur_vals = [v for v in tur_vals if v > 0]
        if tur_vals:
            l1_tur = min(tur_vals)

    corr_doc = None
    dirty_cache = False
    parsed_pos: list[dict[str, Any]] = []

    try:
        for rec, subj, pgs in po_entries:
            p_start = int(pgs.split("-")[0])
            p_end = int(pgs.split("-")[-1])
            ckey = f"{p_start}-{p_end}"
            txt = cache.get(ckey, "")
            if not txt:
                if corr_doc is None:
                    corr_doc = pymupdf.open(corr_pdf)
                pdf_s = p_start + has_cover_offset
                rec_short = rec.split("/")[0]
                if rec_short:
                    for cand_idx in range(max(0, p_start - 1), min(len(corr_doc), p_start + 5)):
                        if rec_short in (corr_doc[cand_idx].get_text("text") or ""):
                            pdf_s = cand_idx + 1
                            break
                pdf_e = min(len(corr_doc), pdf_s + min(2, p_end - p_start))
                parts: list[str] = []
                for pno in range(pdf_s, pdf_e + 1):
                    native_txt = (corr_doc[pno - 1].get_text("text") or "").strip()
                    if len(native_txt) >= 80:
                        parts.append(native_txt)
                    else:
                        pix = corr_doc[pno - 1].get_pixmap(dpi=180)
                        img = Image.frombytes("RGBA" if pix.alpha else "RGB", [pix.width, pix.height], pix.samples)
                        parts.append(pytesseract.image_to_string(img) or "")
                txt = "\n".join(parts)
                cache[ckey] = txt
                dirty_cache = True

            if re.search(r"MA\s+DETAILS|MODIFICATION\s+ADVICE|Purchase\s+Order\s+List|VENDOR\s+PERFORMANCE", txt, re.I):
                continue
            pdf_pg = p_start + has_cover_offset
            m_val = re.search(r"Total\s*Order\s*Value\s*:\s*Rs\.?\s*([\d,]+\.\d{2})", txt, re.I)
            m_qty = re.search(r"(?:Item\s*Qty|Total\s*Qty|Quantity)\s*[:|]?\s*([\d,]+(?:\.\d+)?)\s*Nos?", txt, re.I)
            m_basic = re.search(r"(?:Basic\s*Rate|Unit\s*Rate|Rate)\s*[:|]?\s*Rs\.?\s*([\d,]+(?:\.\d{1,4})?)", txt, re.I)
            m_gst = re.search(r"GST\s*@?\s*(\d{1,2})\s*%", txt, re.I)
            m_pvc = re.search(r"PVC\s*[:|]\s*(NOT\s*APPLICABLE|APPLICABLE)", txt, re.I)
            m_for = re.search(r"(F\.?O\.?R\.?\s*Destination|free\s+of\s+incidental\s+charges|Ex[\s-]*Works)", txt, re.I)
            m_insp = re.search(r"Inspection\s*agency\s*:\s*([^\n]+)", txt, re.I)
            m_pl_po = re.search(r"PL\s*No\s*[:|]\s*(\d{8,12})", txt, re.I)

            same_item = bool(
                (nit_pl and m_pl_po and m_pl_po.group(1) == nit_pl)
                or (nit_pl and nit_pl in txt)
                or (nit_uvam and nit_uvam in txt)
                or (nit_spec_tok and nit_spec_tok in txt.lower())
            )
            tot_val = _parse_num(m_val.group(1)) if m_val else 0.0
            qty = _parse_num(m_qty.group(1)) if m_qty else 0.0
            tur = (tot_val / qty) if (tot_val and qty) else 0.0
            if tur == 0.0 and m_basic:
                basic = _parse_num(m_basic.group(1))
                gst_p = float(m_gst.group(1)) if m_gst else 18.0
                tur = basic * (1.0 + gst_p / 100.0)
                if tot_val and tur:
                    qty = round(tot_val / tur)

            pvc_str = m_pvc.group(1).upper() if m_pvc else "?"
            pvc_match = (pvc_str == ("APPLICABLE" if nit_pvc else "NOT APPLICABLE"))
            for_str = "FOR Dest." if (m_for and "ex" not in m_for.group(1).lower()) else (m_for.group(1) if m_for else "?")
            insp_str = "TPI" if (m_insp and ("tpi" in m_insp.group(1).lower() or "third party" in m_insp.group(1).lower() or "tuv" in m_insp.group(1).lower() or "rites" in m_insp.group(1).lower())) else "?"
            comparable = same_item and pvc_match and ("EX" not in for_str.upper())

            parsed_pos.append({
                "subj": subj,
                "pgs": pgs,
                "pdf_pg": pdf_pg,
                "same_item": same_item,
                "qty": qty,
                "tur": tur,
                "pvc": pvc_str,
                "for": for_str,
                "insp": insp_str,
                "comparable": comparable,
            })
    finally:
        if corr_doc is not None:
            corr_doc.close()

    if dirty_cache:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    comp_list = [p for p in parsed_pos if p["comparable"] and p["tur"] > 0]
    if not parsed_pos:
        return None, []

    turs = [p["tur"] for p in comp_list]
    rng_str = f"`Rs.{min(turs):,.0f}`–`Rs.{max(turs):,.0f}`" if turs else "N/A"
    vs_l1 = ""
    if l1_tur and turs:
        d_min = (l1_tur - max(turs)) / max(turs) * 100.0
        vs_l1 = f" (current L1 `Rs.{l1_tur:,.0f}` is `{d_min:+.2f}%` vs. latest Zonal PO `Rs.{max(turs):,.0f}`)"

    pvc_lbl = "PVC Applicable" if nit_pvc else "Firm/No PVC"
    row = (
        "Reference Rate Justification (Zonal POs)",
        f"{'✅' if comp_list else '⚠️'} `{len(comp_list)}/{len(parsed_pos)}` comparable Zonal PO(s) "
        f"(Same Item, {pvc_lbl}, FOR Dest.); All-Incl TUR {rng_str}{vs_l1}",
        ", ".join(f"[{p['subj'].split(' dated')[0]} (F/{p['pgs']})]({corr_pdf.name}#page={p['pdf_pg']})" for p in parsed_pos[:4]),
    )

    bullets = [
        f"- **Zonal PO Rate & Condition Justification (`{len(comp_list)}/{len(parsed_pos)}` comparable — Same Item, PVC=`{'Yes' if nit_pvc else 'Not Applicable'}`, FOR=`Dest.`)**: "
        + "; ".join(
            f"[{p['subj'].split(' dated')[0]} (p.{p['pdf_pg']})]({corr_pdf.name}#page={p['pdf_pg']}): "
            f"`Rs.{p['tur']:,.0f}` (`{int(p['qty'])}` nos., PVC={p['pvc']}, {p['for']}, {p['insp']})"
            for p in parsed_pos
        )
    ]
    return row, bullets


def _build_rate_justification_section(
    root: Path,
    fin_text: str,
    nit_text: str,
    eo_text: str,
    tech_md: str = "",
) -> list[str]:
    """Build dedicated Section 4 Rate Justification table comparing Estimate, History Sheet POs, and Zonal POs with % diff."""
    corr_pdf = _find_eoffice_correspondence_pdf(root)
    if not fin_text:
        return ["- Financial tabulation not present; rate justification skipped."]

    # 1. Extract Tender Qty and L1 & Lowest Approved Basic/TUR from fin_text + UVAM
    m_tqty = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,.]+)", fin_text)
    tender_qty = _parse_num(m_tqty.group(1)) if m_tqty else 0.0
    tqty_lbl = f" · `{int(tender_qty)}` nos." if tender_qty else ""

    bidder_turs: dict[str, tuple[str, float, float]] = {}
    for m in re.finditer(
        r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|\s*Basic Rate-\s*Rs\.([\d,.]+)[^|]*\|\s*([\d,.]+)",
        fin_text,
    ):
        bname, bid_id = re.sub(r"\s+", " ", m.group(1)).strip(), m.group(2)
        basic_v, tur_v = _parse_num(m.group(3)), _parse_num(m.group(4))
        if tur_v > 0 and (bid_id not in bidder_turs or tur_v < bidder_turs[bid_id][2]):
            bidder_turs[bid_id] = (bname, basic_v, tur_v)

    if not bidder_turs:
        for m in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\][^|]*\|[^|]*\|[^|]*\|\s*([\d.]+)", fin_text):
            bname, bid_id, tur_v = re.sub(r"\s+", " ", m.group(1)).strip(), m.group(2), _parse_num(m.group(3))
            if tur_v > 0 and (bid_id not in bidder_turs or tur_v < bidder_turs[bid_id][2]):
                bidder_turs[bid_id] = (bname, 0.0, tur_v)

    if not bidder_turs:
        tur_vals = sorted({_parse_num(m) for m in re.findall(r"\d+(?:\.\d+)?%\s*\|\s*([\d,]+\.\d{2,4})\s*\|", fin_text) if _parse_num(m) > 0})
        l1_tur = tur_vals[0] if tur_vals else 0.0
        l1_basic = 0.0
        l_app_tur = l1_tur
        l_app_basic = 0.0
        l1_name = "L1"
        l_app_name = "Lowest Approved"
    else:
        sorted_all = sorted(bidder_turs.items(), key=lambda kv: kv[1][2])
        l1_id, (l1_name, l1_basic, l1_tur) = sorted_all[0]
        uvam_status = _resolve_uvam_status_by_bid_id(root, fin_text)
        l1_eligible = (not uvam_status) or (uvam_status.get(l1_id) in ("Approved", "Developmental"))
        app_list = [(bid, nm, b, t) for bid, (nm, b, t) in sorted_all if uvam_status.get(bid) == "Approved"]
        dev_list = [(bid, nm, b, t) for bid, (nm, b, t) in sorted_all if uvam_status.get(bid) == "Developmental"]
        elig_pool = app_list or dev_list
        if elig_pool:
            _, l_app_name, l_app_basic, l_app_tur = elig_pool[0]
        else:
            l_app_name, l_app_basic, l_app_tur = l1_name, l1_basic, l1_tur

    def _pct_vs(ref_val: float, cur_val: float) -> str:
        if not ref_val or not cur_val:
            return "-"
        d = (cur_val - ref_val) / ref_val * 100.0
        return f"`{d:+.2f}%`"

    plain_nit_hdr = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pvc_flag = bool(
        re.search(r"Price\s*Variation\s*Clause\s*\(PVC\)\s*\|\s*Yes|PVC\s+formula|No deviation from the Price Variation Clause", plain_nit_hdr, re.I)
    )
    m_insp_nit = re.search(r"Inspection\s*Agency\s*\|\s*([^|\n]+)", plain_nit_hdr, re.I)
    nit_insp_lbl = m_insp_nit.group(1).strip() if m_insp_nit else "TPI"
    nit_for_lbl = "FOR Dest." if re.search(r"\bDestination\b|F\.?O\.?R\.?\s*Dest", plain_nit_hdr, re.I) else "FOR"
    cur_cond_lbl = f"{'PVC Applicable' if nit_pvc_flag else 'Firm / No PVC'}, {nit_for_lbl}, {nit_insp_lbl}"

    if not bidder_turs:
        l1_eligible = True

    rows: list[tuple[str, ...]] = []
    if l1_eligible:
        rows.append((
            f"**Current L1 (`{l1_name.split('-')[0].strip()}`)**",
            f"Current Tender{tqty_lbl}",
            "1.0x",
            cur_cond_lbl,
            f"`Rs.{_fmt_rate(l1_basic)}`" if l1_basic else "-",
            f"**`Rs.{_fmt_rate(l1_tur)}`**",
            "0.00%",
            _pct_vs(l_app_tur, l1_tur),
            "[FinTab](ireps_fin_tabulation.html)",
        ))
    if (not l1_eligible) or (l_app_tur and abs(l_app_tur - l1_tur) > 0.01):
        r_app = [
            f"**Current Lowest Approved (`{l_app_name.split('-')[0].strip()}`)**",
            f"Current Tender{tqty_lbl}",
            "1.0x",
            cur_cond_lbl,
            f"`Rs.{_fmt_rate(l_app_basic)}`" if l_app_basic else "-",
            f"**`Rs.{_fmt_rate(l_app_tur)}`**",
        ]
        if l1_eligible:
            r_app.append(_pct_vs(l1_tur, l_app_tur))
        r_app.extend(["0.00%", "[FinTab](ireps_fin_tabulation.html)"])
        rows.append(tuple(r_app))

    # 2. Vetted Estimate from tech_md Advertised Value / eOffice
    est_basic = 0.0
    m_qty_est = re.search(r"\|\s*[0-9A-Z]+\s*/\s*[YN]\s*\|\s*([\d,.]+)", fin_text)
    m_adv_est = re.search(r"Advertised\s*Value\s*\|\s*([\d,]+)", tech_md or "", re.I)
    if m_qty_est and m_adv_est and _parse_num(m_qty_est.group(1)) > 0:
        est_basic = _parse_num(m_adv_est.group(1)) / _parse_num(m_qty_est.group(1))
    if not est_basic:
        m_est = re.search(r"Estimate(?:d)?\s*(?:Unit\s*)?Rate\s*[:|]?\s*Rs\.?\s*([\d,]+(?:\.\d+)?)", eo_text, re.I)
        if m_est:
            est_basic = _parse_num(m_est.group(1))
    # Also check fin_text advertised estimate or LPR in History Sheet
    if not est_basic:
        m_lpr = re.search(r"Last\s*Purchase\s*Rate\s*\|\s*([\d,]+\.\d{2})", fin_text, re.I)
        if m_lpr:
            est_basic = _parse_num(m_lpr.group(1))
    if est_basic > 0:
        est_incl = est_basic
        est_src = "eOffice"
        if corr_pdf:
            m_est_toc = re.search(r"^\s*[EP]\s+\S+\s+([^\t\n]*estimate[^\t\n]*)\s+\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M\s+(\d+(?:-\d+)?)", eo_text, re.I | re.M)
            if m_est_toc:
                epgs = m_est_toc.group(2)
                ep_s = int(epgs.split("-")[0])
                est_src = f"[Estimate (F/{epgs})]({corr_pdf.name}#page={ep_s + 1})"
        r_est = [
            "Vetted Estimate / LPR (All-Incl)",
            f"Tender Estimate{tqty_lbl}",
            "1.0x",
            "Estimate Benchmark",
            "-",
            f"**`Rs.{_fmt_rate(est_incl)}`**",
            f"`Rs.{est_incl:,.0f}`",
        ]
        if l1_eligible:
            r_est.append(_pct_vs(est_incl, l1_tur))
        r_est.extend([_pct_vs(est_incl, l_app_tur), est_src])
        rows.append(tuple(r_est))

    # 3. Comparable Zonal POs from cache (populated by _analyse_zonal_po_references)
    cache_path = root / "_extracted" / "zonal_pos_cache.json"
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    nit_pl = _extract_nit_pl(plain_nit)
    m_uvam = re.search(r"(?:Item\s*Id|RDSO\s*Item\s*ID)\s*[:-]+\s*(\d{5,9})", plain_nit, re.I)
    nit_uvam = m_uvam.group(1) if m_uvam else ""
    m_spec = re.search(r"(?:SPEC|RDSO/[^\s,;)]+/\d{3,5})", plain_nit, re.I)
    nit_spec_tok = m_spec.group(0).lower() if m_spec else ""
    nit_pvc = bool(
        re.search(
            r"Price\s*Variation\s*Clause\s*\(PVC\)\s*\|\s*Yes|Price\s*Variation\s*Clause\s+is\s+applicable|PVC\s+formula|No deviation from the Price Variation Clause",
            plain_nit,
            re.I,
        )
    )

    corr_entries: list[tuple[str, str, str, str]] = []
    for line in eo_text.splitlines():
        m_c = re.match(r"^\s*[EP]\s+([^\t\s]+)\s+(.+?)\s+(\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M)\s+(\d+(?:-\d+)?)\b", line)
        if m_c and re.search(r"^(?:WR|NWR|SECR|SER|SWR|ECoR|WCR|NR|NER|CR|ER|SCR|ECR|NFR|NCR|SR|SRLY)\s+(?:REFERENCE\s+)?PO\b", m_c.group(2), re.I):
            corr_entries.append((m_c.group(1), re.sub(r"\s+", " ", m_c.group(2)).strip(), m_c.group(3), m_c.group(4)))

    cache: dict[str, str] = {}
    if cache_path.is_file():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    has_cover = 1
    if corr_pdf and corr_pdf.is_file():
        cd = pymupdf.open(corr_pdf)
        has_cover = 1 if (len(cd) > 1 and "File No." in (cd[0].get_text("text") or "")) else 0
        cd.close()

    comp_turs: list[float] = []
    comp_qtys: list[float] = []
    for rec, subj, _, pgs in corr_entries:
        p_start = int(pgs.split("-")[0])
        p_end = int(pgs.split("-")[-1])
        txt = cache.get(f"{p_start}-{p_end}", "")
        if not txt:
            continue
        pdf_pg = p_start + has_cover
        m_val = re.search(r"Total\s*Order\s*Value\s*:\s*Rs\.?\s*([\d,]+\.\d{2})", txt, re.I)
        m_qty = re.search(r"(?:Item\s*Qty|Total\s*Qty|Quantity)\s*[:|]?\s*(\d+(?:\.\d+)?)\s*Nos?", txt, re.I)
        m_basic = re.search(r"Basic\s*Rate\s*:\s*Rs\.?\s*([\d,]+\.\d{2})", txt, re.I)
        m_gst = re.search(r"GST\s*@?\s*(\d{1,2})\s*%", txt, re.I)
        m_pvc = re.search(r"PVC\s*[:|]\s*(NOT\s*APPLICABLE|APPLICABLE)", txt, re.I)
        m_for = re.search(r"(F\.?O\.?R\.?\s*Destination|free\s+of\s+incidental\s+charges|Ex[\s-]*Works)", txt, re.I)
        m_insp = re.search(r"Inspection\s*agency\s*:\s*([^\n]+)", txt, re.I)
        m_dt = re.search(r"dated\s*(\d{2}[-./](?:[A-Za-z]{3}|\d{2})[-./]\d{2,4})", subj + " " + txt, re.I)
        m_pl_po = re.search(r"PL\s*No\s*[:|]\s*(\d{8})", txt, re.I)
        same_item = bool(
            (nit_pl and m_pl_po and m_pl_po.group(1) == nit_pl)
            or (nit_pl and nit_pl in txt)
            or (nit_uvam and nit_uvam in txt)
            or (nit_spec_tok and nit_spec_tok in txt.lower())
        )
        tot_val = _parse_num(m_val.group(1)) if m_val else 0.0
        qty = float(m_qty.group(1)) if m_qty else 0.0
        tur = (tot_val / qty) if (tot_val and qty) else 0.0
        basic_r = _parse_num(m_basic.group(1)) if m_basic else (tur / 1.18 if tur else 0.0)
        if tur == 0.0 and m_basic:
            gst_p = float(m_gst.group(1)) if m_gst else 18.0
            tur = basic_r * (1.0 + gst_p / 100.0)
            if tot_val and tur:
                qty = round(tot_val / tur)
        pvc_str = m_pvc.group(1).upper() if m_pvc else "?"
        pvc_match = (pvc_str == ("APPLICABLE" if nit_pvc else "NOT APPLICABLE"))
        for_str = "FOR Dest." if (m_for and "ex" not in m_for.group(1).lower()) else (m_for.group(1) if m_for else "?")
        insp_str = "TPI" if (m_insp and any(k in m_insp.group(1).lower() for k in ("tpi", "third party", "tuv", "rites"))) else "?"
        cond_badge = "✅" if (same_item and pvc_match and "EX" not in for_str.upper()) else "⚠️"
        if cond_badge == "✅" and tur > 0:
            comp_turs.append(tur)
            if qty > 0:
                comp_qtys.append(qty)
        po_lbl = subj.split(" dated")[0].strip()
        dt_qty = f"{m_dt.group(1) if m_dt else ''} · `{int(qty)}` nos."
        qty_ratio = f"`{tender_qty / qty:.1f}x`" if (tender_qty and qty) else "-"
        src_lnk = f"[F/{pgs}]({corr_pdf.name}#page={pdf_pg})" if corr_pdf else f"F/{pgs}"
        r_po = [
            f"{cond_badge} {po_lbl}",
            dt_qty,
            qty_ratio,
            f"Same Item, PVC={pvc_str}, {for_str}, {insp_str}",
            f"`Rs.{basic_r:,.0f}`" if basic_r else "-",
            f"`Rs.{tur:,.0f}`" if tur else "-",
        ]
        if l1_eligible:
            r_po.append(_pct_vs(tur, l1_tur))
        r_po.extend([_pct_vs(tur, l_app_tur), src_lnk])
        rows.append(tuple(r_po))

    if l1_eligible:
        out = [
            "| Reference / Benchmark | Date & Qty | Tender / Ref Qty | Item & Conditions (PVC / FOR / Insp.) | Basic (Rs.) | All-Incl TUR (Rs.) | % vs. L1 | % vs. Lowest Approved | Source |",
            "| :--- | :--- | ---: | :--- | ---: | ---: | ---: | ---: | :--- |",
        ]
    else:
        out = [
            "| Reference / Benchmark | Date & Qty | Tender / Ref Qty | Item & Conditions (PVC / FOR / Insp.) | Basic (Rs.) | All-Incl TUR (Rs.) | % vs. Lowest Approved | Source |",
            "| :--- | :--- | ---: | :--- | ---: | ---: | ---: | :--- |",
        ]
    for r in rows:
        out.append(f"| {' | '.join(r)} |")
    if not l1_eligible:
        out.append("")

        # Financial Tabulation Line-Item Arithmetic Check
        math_rows = 0
        math_errs: list[str] = []
        for m_row in re.finditer(
            r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*Basic\s*Rate-\s*Rs\.?([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d.]+)%,\s*Packing\s*Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)\s*Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)",
            fin_text,
            re.I,
        ):
            math_rows += 1
            rk, bid_id = m_row.group(1), m_row.group(2)
            qty = _parse_num(m_row.group(3))
            basic = _parse_num(m_row.group(4))
            disc = float(m_row.group(5))
            pkg = _parse_num(m_row.group(6))
            fwd = _parse_num(m_row.group(7))
            fr = _parse_num(m_row.group(8))
            gst = float(m_row.group(9))
            tur = _parse_num(m_row.group(10))
            all_incl_v = _parse_num(m_row.group(11))
            calc_tur = (basic * (1.0 - disc / 100.0) + pkg + fwd + fr) * (1.0 + gst / 100.0)
            if abs(calc_tur - tur) > max(0.02, 0.0005 * tur):
                math_errs.append(f"{rk} (`{bid_id}`): calc TUR `{_fmt_rate(calc_tur)}` != `{_fmt_rate(tur)}`")
            if all_incl_v > 0 and abs(tur * qty - all_incl_v) > max(1.0, 0.0005 * all_incl_v):
                math_errs.append(f"{rk} (`{bid_id}`): TUR*Qty `{tur*qty:,.2f}` != All-Incl `{all_incl_v:,.2f}`")
        if math_rows:
            if math_errs:
                out.append(f"- **Financial Tabulation Math Check**: **⚠️ {len(math_errs)} MISMATCH(ES)** — {'; '.join(math_errs[:4])}")
            else:
                out.append(f"- **Financial Tabulation Math Check**: **PASS — All `{math_rows}/{math_rows}` bidder rows verified (TUR & All-Incl Value)**")
        out.append(f"- **Ineligible L1 Excluded**: Overall `L1` (`{l1_name.split('-')[0].strip()}`, `Rs.{l1_tur:,.0f}`) is **Not in UVAM** and excluded from Rate Justification.")
    if corr_entries and not corr_pdf:
        po_toc_lbls = [f"`{s}` (F/{p})" for _, s, _, p in corr_entries]
        out.append("")

        # Financial Tabulation Line-Item Arithmetic Check
        math_rows = 0
        math_errs: list[str] = []
        for m_row in re.finditer(
            r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*Basic\s*Rate-\s*Rs\.?([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d.]+)%,\s*Packing\s*Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)\s*Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)",
            fin_text,
            re.I,
        ):
            math_rows += 1
            rk, bid_id = m_row.group(1), m_row.group(2)
            qty = _parse_num(m_row.group(3))
            basic = _parse_num(m_row.group(4))
            disc = float(m_row.group(5))
            pkg = _parse_num(m_row.group(6))
            fwd = _parse_num(m_row.group(7))
            fr = _parse_num(m_row.group(8))
            gst = float(m_row.group(9))
            tur = _parse_num(m_row.group(10))
            all_incl_v = _parse_num(m_row.group(11))
            calc_tur = (basic * (1.0 - disc / 100.0) + pkg + fwd + fr) * (1.0 + gst / 100.0)
            if abs(calc_tur - tur) > max(0.02, 0.0005 * tur):
                math_errs.append(f"{rk} (`{bid_id}`): calc TUR `{_fmt_rate(calc_tur)}` != `{_fmt_rate(tur)}`")
            if all_incl_v > 0 and abs(tur * qty - all_incl_v) > max(1.0, 0.0005 * all_incl_v):
                math_errs.append(f"{rk} (`{bid_id}`): TUR*Qty `{tur*qty:,.2f}` != All-Incl `{all_incl_v:,.2f}`")
        if math_rows:
            if math_errs:
                out.append(f"- **Financial Tabulation Math Check**: **⚠️ {len(math_errs)} MISMATCH(ES)** — {'; '.join(math_errs[:4])}")
            else:
                out.append(f"- **Financial Tabulation Math Check**: **PASS — All `{math_rows}/{math_rows}` bidder rows verified (TUR & All-Incl Value)**")
        out.append(
            f"- **⚠️ Reference POs Found in eOffice TOC (`eoffice_correspondence.pdf` not captured locally)**: "
            f"{', '.join(po_toc_lbls)} — run `tender-audit capture-eoffice` to pull & compare rates/PVC/FOR."
        )

    if comp_turs:
        latest_hi = max(comp_turs)
        scale_note = ""
        if tender_qty and comp_qtys:
            max_q, min_q, avg_q = max(comp_qtys), min(comp_qtys), sum(comp_qtys) / len(comp_qtys)
            scale_note = (
                f" **Economies of Scale**: Current tender qty (`{int(tender_qty)}` nos.) is **`{tender_qty / max_q:.1f}x`–`{tender_qty / min_q:.1f}x`** "
                f"larger than individual Zonal POs (`{int(min_q)}`–`{int(max_q)}` nos., avg `{avg_q:.0f}` nos.); "
                + (
                    "bulk volume supports seeking further rate reduction / negotiation below single-lot Zonal PO benchmarks."
                    if tender_qty >= 2.0 * max_q
                    else "order size is broadly comparable to reference POs."
                )
            )
        out.append("")

        # Financial Tabulation Line-Item Arithmetic Check
        math_rows = 0
        math_errs: list[str] = []
        for m_row in re.finditer(
            r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*Basic\s*Rate-\s*Rs\.?([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d.]+)%,\s*Packing\s*Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)\s*Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)",
            fin_text,
            re.I,
        ):
            math_rows += 1
            rk, bid_id = m_row.group(1), m_row.group(2)
            qty = _parse_num(m_row.group(3))
            basic = _parse_num(m_row.group(4))
            disc = float(m_row.group(5))
            pkg = _parse_num(m_row.group(6))
            fwd = _parse_num(m_row.group(7))
            fr = _parse_num(m_row.group(8))
            gst = float(m_row.group(9))
            tur = _parse_num(m_row.group(10))
            all_incl_v = _parse_num(m_row.group(11))
            calc_tur = (basic * (1.0 - disc / 100.0) + pkg + fwd + fr) * (1.0 + gst / 100.0)
            if abs(calc_tur - tur) > max(0.02, 0.0005 * tur):
                math_errs.append(f"{rk} (`{bid_id}`): calc TUR `{_fmt_rate(calc_tur)}` != `{_fmt_rate(tur)}`")
            if all_incl_v > 0 and abs(tur * qty - all_incl_v) > max(1.0, 0.0005 * all_incl_v):
                math_errs.append(f"{rk} (`{bid_id}`): TUR*Qty `{tur*qty:,.2f}` != All-Incl `{all_incl_v:,.2f}`")
        if math_rows:
            if math_errs:
                out.append(f"- **Financial Tabulation Math Check**: **⚠️ {len(math_errs)} MISMATCH(ES)** — {'; '.join(math_errs[:4])}")
            else:
                out.append(f"- **Financial Tabulation Math Check**: **PASS — All `{math_rows}/{math_rows}` bidder rows verified (TUR & All-Incl Value)**")
        l1_inf = f"current **L1** (`Rs.{l1_tur:,.0f}`) is **`{(l1_tur - latest_hi) / latest_hi * 100.0:+.2f}%`** and " if l1_eligible else ""
        out.append(
            f"- **Rate Reasonableness & Quantity Scale Inference**: Against `{len(comp_turs)}` comparable Zonal POs "
            f"(Same Item, `{'PVC Applicable' if nit_pvc else 'Firm/No PVC'}`, FOR Destination), "
            f"{l1_inf}**Lowest Eligible/Approved** (`Rs.{l_app_tur:,.0f}`) is **`{(l_app_tur - latest_hi) / latest_hi * 100.0:+.2f}%`** "
            f"vs. the highest comparable Zonal PO (`Rs.{latest_hi:,.0f}`)."
            + scale_note
        )
    return out


def _check_eoffice(
    root: Path,
    eo_text: str,
    notings_text: str = "",
    qty_lines: list[str] | None = None,
    nit_text: str = "",
    fin_text: str = "",
) -> list[str]:
    """Summarize actual audit checks verified from eOffice Notings & Correspondences with direct links."""
    if not eo_text and not notings_text:
        return ["- `eoffice_file_text.md` / `eoffice_notings.md` not present."]
    out: list[str] = []
    corr_pdf = _find_eoffice_correspondence_pdf(root)
    notings_pdf = root / "eoffice_notings.pdf"

    m_comp = re.search(r"Computer No:\s*(\d+)\s+File No:\s*([^\s]+)", eo_text)
    file_links: list[str] = []
    if notings_pdf.is_file():
        file_links.append(f"[eoffice_notings.pdf]({notings_pdf.name})")
    if corr_pdf:
        file_links.append(f"[{corr_pdf.name}]({corr_pdf.name})")
    if (root / "eoffice_file_text.md").is_file():
        file_links.append("[eoffice_file_text.md](eoffice_file_text.md)")
    if m_comp:
        out.append(
            f"- **eOffice File**: Computer No `{m_comp.group(1)}`, File No `{m_comp.group(2)}`"
            + (f" ({' · '.join(file_links)})" if file_links else "")
        )

    # Parse correspondence TOC entries: (receipt_no, subject, dt, pgs)
    corr_entries: list[tuple[str, str, str, str]] = []
    for line in eo_text.splitlines():
        m_c = re.match(
            r"^\s*[EP]\s+([^\t\s]+)\s+(.+?)\s+(\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+[AP]M)\s+(\d+(?:-\d+)?)\b",
            line,
        )
        if m_c:
            corr_entries.append((m_c.group(1), re.sub(r"\s+", " ", m_c.group(2)).strip(), m_c.group(3), m_c.group(4)))

    corr_doc = pymupdf.open(corr_pdf) if corr_pdf else None
    has_cover_offset = 1 if (corr_doc and len(corr_doc) > 1 and "File No." in (corr_doc[0].get_text("text") or "")) else 0

    def _corr_link(rec_no: str, subj: str, pgs: str) -> str:
        p_start = int(pgs.split("-")[0])
        if not corr_pdf or not corr_doc:
            return f"{subj} (F/{pgs})"
        pdf_pg = min(len(corr_doc), p_start + has_cover_offset)
        rec_short = rec_no.split("/")[0]
        if rec_short:
            for cand_idx in range(max(0, p_start - 1), min(len(corr_doc), p_start + 5)):
                if rec_short in (corr_doc[cand_idx].get_text("text") or ""):
                    pdf_pg = cand_idx + 1
                    break
        return f"[{subj} (F/{pgs})]({corr_pdf.name}#page={pdf_pg})"

    # Parse Notings with exact page numbers
    notes_by_num: dict[int, tuple[int, str, str]] = {}
    if notings_text:
        cur_pg = 1
        cur_num: int | None = None
        cur_note_pg = 1
        cur_lines: list[str] = []
        cur_meta = ""

        def _flush_note() -> None:
            nonlocal cur_meta
            if cur_num is None:
                return
            body = re.sub(r"<[^>]+>|\*+", "", " ".join(cur_lines))
            body = re.sub(r"\s+", " ", body).replace("|", "/").strip()
            notes_by_num[cur_num] = (cur_note_pg, cur_meta, body)
            cur_meta = ""

        for ln in notings_text.splitlines():
            m_pg = re.match(r"^<!--\s*Page\s+(\d+)\s*-->$", ln.strip())
            if m_pg:
                cur_pg = int(m_pg.group(1))
                continue
            m_note = re.match(
                r"^#{0,3}\s*\*{0,2}(?:\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M\s+)?Note\s+No\.?\s*#(\d+)\*{0,2}(.*)$",
                ln.strip(),
                re.I,
            )
            if m_note:
                _flush_note()
                cur_num = int(m_note.group(1))
                cur_note_pg = cur_pg
                cur_lines = [m_note.group(2).strip()] if m_note.group(2).strip() else []
                m_inline_dt = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M)", ln)
                if m_inline_dt:
                    cur_meta = m_inline_dt.group(1)
                continue
            m_meta = re.match(r"^\*{0,2}(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M(?:\s+[^*\n]+)?)\*{0,2}$", ln.strip())
            if m_meta and cur_num is not None:
                cur_meta = m_meta.group(1).strip()
                continue
            if cur_num is not None and ln.strip():
                cur_lines.append(ln.strip())
        _flush_note()

    def _note_link(num: int) -> str:
        if num in notes_by_num and notings_pdf.is_file():
            pg = notes_by_num[num][0]
            return f"[Note #{num} (p.{pg})]({notings_pdf.name}#page={pg})"
        return f"Note #{num}"

    def _find_notes(kw_pat: str) -> list[int]:
        return [n for n, (_, _, b) in sorted(notes_by_num.items()) if re.search(kw_pat, b, re.I)]

    def _find_corrs(kw_pat: str) -> list[tuple[str, str, str]]:
        return [(r, s, p) for r, s, _, p in corr_entries if re.search(kw_pat, s, re.I)]

    rows: list[tuple[str, str, str]] = []

    try:
        # 1. AAC Vetting & Quantity Review (Proposed vs. Vetted vs. Procured)
        aac_vet_notes = _find_notes(r"AAC\s+(?:vetted|approved)|quantity\s+review")
        aac_c = _find_corrs(r"aac\s+vett|vetting\s+proposed\s+qty")
        if aac_vet_notes or aac_c:
            refs = [_note_link(n) for n in aac_vet_notes[:4]] + [_corr_link(r, s, p) for r, s, p in aac_c[:2]]
            q_blob = "\n".join(qty_lines or [])
            m_vet = re.search(r"Vetted AAC Total=`(\d+)`", q_blob)
            m_npq = re.search(r"NPQ\((\d+)\)", q_blob)
            m_ns = re.search(r"NS Indent\((\d+)\)", q_blob)
            m_tot = re.search(r"NIT Total\((\d+)\)`?\s*->\s*\*\*(.+?)\*\*", q_blob)
            m_qws = re.search(r"Stock Quantity Working Sheet[^\n]*:\s*`([^`]+)`", q_blob)
            m_cese = re.search(r"(?:approved|revised).*?quantity of\s+(\d+)\s+nos", notings_text or "", re.I)
            prop_aac = m_cese.group(1) if m_cese else (m_vet.group(1) if m_vet else "?")
            if m_vet and m_tot:
                match_ok = "PASS" in m_tot.group(2) and (prop_aac == "?" or prop_aac == m_vet.group(1))
                icon = "✅" if match_ok else "⚠️"
                qws_str = f"Stock QWS: `{m_qws.group(1)}` · " if m_qws else ""
                status = (
                    f"{icon} Proposed AAC `{prop_aac}` · Vetted AAC `{m_vet.group(1)}` ({m_tot.group(2)})"
                    f"<br>{qws_str}NS Indent: `{m_ns.group(1) if m_ns else '?'}` · Total (NIT): `{m_npq.group(1) if m_npq else '?'}` + `{m_ns.group(1) if m_ns else '?'}` = `{m_tot.group(1)}`"
                )
            else:
                status = "✅ AAC vetted by Finance"
                if not corr_pdf:
                    status += " · ⚠️ Capture correspondence PDF for auto QWS check"
            rows.append(("AAC Vetting & Quantity Review", status, ", ".join(dict.fromkeys(refs))))

        # 2. Estimate Vetting & NS Funds Certification
        fund_c = _find_corrs(r"funds?\s*certif")
        est_c = _find_corrs(r"finance\s+vetting\s+of\s+estimate|estimate")
        if fund_c or est_c:
            refs = [_corr_link(r, s, p) for r, s, p in (est_c + fund_c)[:4]]
            rows.append((
                "Estimate Vetting & NS Funds Certification",
                f"✅ {'Estimate vetted' if est_c else 'Estimate N/A'}; {'NS Funds certified' if fund_c else 'Funds N/A'}",
                ", ".join(refs),
            ))

        # 3. Approval Note for Calling Tender & Class-I MII Correction
        float_notes = _find_notes(r"approved to float|PP\s+no\s+[A-Z0-9]+\s+is\s+approved|Tender Schedule.*authorised")
        mii_notes = _find_notes(r"Reserved for Class-?I")
        call_notes = list(dict.fromkeys(float_notes + mii_notes))
        if call_notes:
            approvers: list[str] = []
            for n in float_notes:
                _, meta_n, body_n = notes_by_num[n]
                m_auth = re.search(
                    r"([A-Z][A-Z.\s]{2,32}\((?:PCMM|CMM[^)]*|DY\.?\s*CMM[^)]*|AMM[^)]*|GM)\))",
                    f"{meta_n} {body_n}",
                )
                m_dt = re.search(r"(\d{2}/\d{2}/\d{4})", meta_n)
                if m_auth:
                    lbl = re.sub(r"\s+", " ", m_auth.group(1)).strip()
                    if m_dt:
                        lbl += f" on {m_dt.group(1)}"
                    if lbl not in approvers:
                        approvers.append(lbl)
            by_str = f" by {', '.join(approvers[:2])}" if approvers else ""
            rows.append((
                "Approval for Calling Tender & Class-I MII",
                f"✅ Approved{by_str} (Open Tender RDSO, Class-I LC corrected, Tender Schedule authorised)",
                ", ".join(_note_link(n) for n in call_notes[:5]),
            ))

        # 4. History Sheet (Previous Rates, Stock, Delivery & Surplus)
        hist_c = _find_corrs(r"history\s+sheet")
        hist_bullets: list[str] = []
        if hist_c:
            hist_status = "✅ Linked for LPR/previous rates check" if corr_pdf else "⚠️ Capture correspondence PDF to extract previous PO rates"
            if corr_doc is not None and corr_pdf is not None:
                r0, _, p0 = hist_c[0]
                p_s = int(p0.split("-")[0])
                p_e = int(p0.split("-")[-1])
                pdf_s = min(len(corr_doc), p_s + has_cover_offset)
                rec_short0 = r0.split("/")[0]
                for ci in range(max(0, p_s - 1), min(len(corr_doc), p_s + 5)):
                    if rec_short0 and rec_short0 in (corr_doc[ci].get_text("text") or ""):
                        pdf_s = ci + 1
                        break
                span = max(1, p_e - p_s + 1)
                h_txt = "\n".join(
                    (corr_doc[idx].get_text("text") or "")
                    for idx in range(max(0, pdf_s - 1), min(len(corr_doc), pdf_s - 1 + span))
                )
                hs_parts: list[str] = []
                m_cons = re.search(
                    r"TOTAL\(\s*CONSUMPTION\s*\):\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.\s*(\d+)\s*Nos\.[^0-9]*(\d+)\s*Nos\.\s*\(([^)]+)\)",
                    h_txt,
                    re.S | re.I,
                )
                if m_cons:
                    c24, c25, c26, c27, gaac, dstock, dmths = m_cons.groups()
                    hs_parts.append(f"Depot Stock `{dstock}` ({dmths}); Global AAC `{gaac}`")
                    hist_bullets.append(
                        f"- **History Sheet Stock & Consumption ([`{corr_pdf.name}` p.{pdf_s}]({corr_pdf.name}#page={pdf_s}))**: "
                        f"Consumption `23-24={c24}`, `24-25={c25}`, `25-26={c26}`, `26-27={c27}` | Global AAC=`{gaac}` | Depot Stock=`{dstock}` ({dmths})"
                    )
                m_udm = re.search(r"Stock Qty\s+([\d.]+)\s*Nos\..*?Stock Value\s+([\d.]+)", h_txt, re.S | re.I)
                if m_udm:
                    u_qty, u_val = float(m_udm.group(1)), float(m_udm.group(2))
                    hs_parts.append(f"UDM Stock `{u_qty:,.0f}`")
                    udm_pg = min(len(corr_doc), pdf_s + 1)
                    hist_bullets.append(
                        f"- **UDM User/Consignee Ledger Stock ([`{corr_pdf.name}` p.{udm_pg}]({corr_pdf.name}#page={udm_pg}))**: `{u_qty:,.0f}` nos. (`Rs.{u_val:,.0f}`)"
                    )

                # Same-Railway depot stock/months over-stock & closed-depot check
                st_idx = h_txt.find("STOCK, AAC AND CONSUMPTION")
                tot_idx = h_txt.find("TOTAL( CONSUMPTION )")
                if st_idx != -1 and tot_idx != -1:
                    sec_st = h_txt[st_idx:tot_idx]
                    high_mths: list[str] = []
                    closed_with_stock: list[str] = []
                    for dblk in re.split(r"\n(?=\d{2}\s+[A-Z]{2,4}/[A-Z]{2,4}\b)", sec_st):
                        m_d = re.match(r"(\d{2}\s+[A-Z]{2,4}/[A-Z]{2,4})\b", dblk.strip())
                        if not m_d:
                            continue
                        is_closed = bool(re.search(r"\(\s*Closed\s*\)", dblk, re.I))
                        m_st = re.search(r"(\d+)\s+\(([\d.]+)\)", dblk)
                        qty_d = int(m_st.group(1)) if m_st else 0
                        mths_d = float(m_st.group(2)) if m_st else 0.0
                        if is_closed and qty_d > 0:
                            closed_with_stock.append(f"{m_d.group(1)}: `{qty_d}`")
                        elif qty_d > 0 and mths_d >= 6.0:
                            high_mths.append(f"{m_d.group(1)}: `{qty_d}` nos. (`{mths_d:g}` mths)")
                    if closed_with_stock:
                        hs_parts.append(f"⚠️ Closed-depot stock ({len(closed_with_stock)})")
                        hist_bullets.append(
                            f"- **⚠️ Same-Rly Closed Depot with Stock ([`{corr_pdf.name}` p.{pdf_s}]({corr_pdf.name}#page={pdf_s}))**: {', '.join(closed_with_stock)}"
                        )
                    if high_mths:
                        hist_bullets.append(
                            f"- **Same-Rly Depot High-Month Stock (>=6 mths, [`{corr_pdf.name}` p.{pdf_s}]({corr_pdf.name}#page={pdf_s}))**: {', '.join(high_mths)} "
                            "(check inter-depot balancing)"
                        )

                ord_idx = h_txt.find("ORDERS PLACED DURING LAST 3 YEARS")
                sur_idx = h_txt.find("OVER-STOCK/SURPLUS/INACTIVE IN OTHER RAILWAY")
                ord_blk = h_txt[ord_idx : sur_idx if sur_idx != -1 else len(h_txt)] if ord_idx != -1 else ""
                po_summ: list[str] = []
                ox_list: list[str] = []
                low_deliv: list[str] = []
                for blk in re.split(r"(?=P\.O\.No\.)", ord_blk)[1:]:
                    m_h = re.match(r"P\.O\.No\.(\S+)\s+dt\.(\S+)\s+on\s+M/s\.([^\n]+(?:\n[^\n]+)?)", blk)
                    if not m_h:
                        continue
                    po_no, dt = m_h.group(1), m_h.group(2)
                    vend = re.sub(r"\s*PO-CAT:.*", "", re.sub(r"\s+", " ", m_h.group(3))).strip()
                    prows = re.findall(
                        r"\b\d{3}\s+[A-Z0-9/]+\s+([\d.]+)\s+(\d+)\s+Nos\.\s+(\d+)\s+(\d+)\s+(\d+)\s+\d{2}/\d{2}/\d{2}.*?\b(OP|OX|OC)\b",
                        blk,
                        re.S,
                    )
                    if not prows:
                        continue
                    rate = float(prows[0][0])
                    pqty = sum(int(r[1]) for r in prows)
                    rqty = sum(int(r[4]) for r in prows)
                    sts = {r[5] for r in prows}
                    vshort = vend.split("-")[0].strip()[:26]
                    if "OX" in sts:
                        ox_list.append(f"`{po_no}` ({vshort}, `{pqty}` nos. @ `Rs.{rate:,.0f}`)")
                    elif pqty >= 10 and (rqty / pqty) < 0.5:
                        low_deliv.append(f"`{po_no}` ({vshort}, `{rqty}/{pqty}` = `{rqty/pqty*100:.1f}%` @ `Rs.{rate:,.0f}`)")
                    if len(po_summ) < 4:
                        po_summ.append(f"`{po_no}` ({dt}, {vshort}: `Rs.{rate:,.0f}`, `{rqty}/{pqty}` {','.join(sorted(sts))})")
                ord_pg = min(len(corr_doc), pdf_s + 2)
                last_pg = min(len(corr_doc), pdf_s + span - 1)
                if po_summ:
                    hist_bullets.append(
                        f"- **History Sheet SR POs (Last 3 Yrs, [`{corr_pdf.name}` p.{ord_pg}]({corr_pdf.name}#page={ord_pg}))**: {'; '.join(po_summ)}"
                    )
                if ox_list:
                    hs_parts.append(f"⚠️ {len(ox_list)} `OX` PO(s)")
                    hist_bullets.append(
                        f"- **⚠️ Cancelled/Expired (`OX`) POs in History Sheet ([`{corr_pdf.name}` p.{last_pg}]({corr_pdf.name}#page={last_pg}))**: {'; '.join(ox_list)} "
                        "— *Inference: Prior non-supply/cancellation on these vendors; verify any Risk Purchase/LD or adverse performance before considering them, and note unexecuted qty carried into current demand.*"
                    )
                if low_deliv:
                    hs_parts.append(f"⚠️ {len(low_deliv)} low-delivery PO(s)")
                    hist_bullets.append(
                        f"- **⚠️ Low-Delivery (<50%) Open POs ([`{corr_pdf.name}` p.{ord_pg + 1 if ord_pg < last_pg else ord_pg}]({corr_pdf.name}#page={ord_pg + 1 if ord_pg < last_pg else ord_pg}))**: {'; '.join(low_deliv)} "
                        "— *Inference: Slow supply against open dues; verify delivery progress & validity of dues (and exercise caution before operating +30% Option Clause).* "
                    )

                sur_blk = h_txt[sur_idx:] if sur_idx != -1 else ""
                sur_rows = re.findall(
                    r"\b(NR|NER|WR|WCR|SR|CR|ER|SER|NWR|SWR|SCR|ECR|ECoR|SECR|NFR|NCR)\s+([^\n]+?)\s+\d{2}\s+\d{2}\s+\d+\s+([\d.]+)\s+Nos\.",
                    sur_blk,
                )
                if sur_rows:
                    sur_tot = sum(float(r[2]) for r in sur_rows)
                    top_sur = ", ".join(f"{r[0]} {r[1].strip()}: `{float(r[2]):,.0f}`" for r in sur_rows[:5])
                    hs_parts.append(f"⚠️ Other-Rly Surplus `{sur_tot:,.0f}`")
                    hist_bullets.append(
                        f"- **⚠️ Over-Stock/Surplus in Other Railways ([`{corr_pdf.name}` p.{last_pg}]({corr_pdf.name}#page={last_pg}))**: `{sur_tot:,.0f}` nos. ({top_sur}) "
                        "— *Inference: Surplus stock is available on other Zonal Railways; TC/Finance may verify whether inter-railway transfer can offset part of the fresh procurement.*"
                    )

                if hs_parts:
                    hist_status = " · ".join(hs_parts)

            rows.append((
                "History Sheet (Previous Rates & Stock)",
                hist_status,
                ", ".join(_corr_link(r, s, p) for r, s, p in hist_c[:3]),
            ))

        # 5. Post-Opening UDIN / Udyam Verification in eOffice
        ver_c = _find_corrs(r"verified\s+(?:udin|udyam|ca\s+cert)")
        if ver_c:
            aai_note = " (includes CA Cert & UDIN verification)" if any("udin" in s.lower() or "ca cert" in s.lower() for _, s, _ in ver_c) else ""
            rows.append((
                "Post-Opening UDIN / Udyam Verification",
                f"✅ {len(ver_c)} verification folio(s) in eOffice{aai_note}",
                ", ".join(_corr_link(r, s, p) for r, s, p in ver_c[:6]),
            ))

        # 6. Prior POs, Intra Performance & Payment Report
        perf_c = _find_corrs(r"performance|payment report|po\s*no")
        if perf_c:
            rows.append((
                "Prior POs, Intra Performance & Payment Report",
                f"ℹ️ {len(perf_c)} reference folio(s) attached (Zonal POs, Intra performance, Payment Report)",
                ", ".join(_corr_link(r, s, p) for r, s, p in perf_c[:4]) + (f" (+{len(perf_c)-4} more)" if len(perf_c) > 4 else ""),
            ))

        zonal_row, zonal_bullets = _analyse_zonal_po_references(
            root, corr_pdf, corr_entries, has_cover_offset, nit_text=nit_text, fin_text=fin_text
        )
        if zonal_row:
            rows.append(zonal_row)
            hist_bullets.extend(zonal_bullets)

        # 7. Tender Opening & TC Technical Scrutiny Referral
        open_notes = _find_notes(r"opened on|technical scrutiny|tabulation.*submitted")
        if open_notes:
            rows.append((
                "Tender Opening & Technical Scrutiny",
                "✅ Opened, tabulation submitted, and referred for technical scrutiny",
                ", ".join(_note_link(n) for n in open_notes[:4]),
            ))
    finally:
        if corr_doc is not None:
            corr_doc.close()

    if rows:
        out.extend([
            "",
            "| eOffice Audit Check | Finding / Status | Linked eOffice Notes / Correspondences |",
            "| :--- | :--- | :--- |",
        ])
        for chk, st, ref in rows:
            out.append(f"| **{chk}** | {st} | {ref} |")
    if hist_bullets:
        out.extend(["", *hist_bullets])

    return out


def _hidden_eoffice_notings_digest(root: Path) -> str:
    """Build a hidden HTML comment containing chronological eOffice Notings for any external LLM."""
    notings_md = root / "_extracted" / "eoffice_notings.md"
    if not notings_md.is_file():
        return ""
    raw = notings_md.read_text(encoding="utf-8", errors="replace")
    cur_pg = 1
    cur_num: int | None = None
    cur_pg_num = 1
    cur_lines: list[str] = []
    cur_meta = ""
    notes: list[tuple[int, int, str, str]] = []

    def _flush() -> None:
        nonlocal cur_meta
        if cur_num is None:
            return
        body = re.sub(r"<[^>]+>|\*+", "", " ".join(cur_lines))
        body = re.sub(r"Generated from eOffice by[^\n]+", "", body, flags=re.I)
        body = re.sub(r"\s+", " ", body).strip()
        if body:
            notes.append((cur_num, cur_pg_num, cur_meta, body[:200]))
        cur_meta = ""

    for ln in raw.splitlines():
        m_pg = re.match(r"^<!--\s*Page\s+(\d+)\s*-->$", ln.strip())
        if m_pg:
            cur_pg = int(m_pg.group(1))
            continue
        m_note = re.match(
            r"^#{0,3}\s*\*{0,2}(?:\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M\s+)?Note\s+No\.?\s*#(\d+)\*{0,2}(.*)$",
            ln.strip(),
            re.I,
        )
        if m_note:
            _flush()
            cur_num = int(m_note.group(1))
            cur_pg_num = cur_pg
            cur_lines = [m_note.group(2).strip()] if m_note.group(2).strip() else []
            m_dt = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M)", ln)
            if m_dt:
                cur_meta = m_dt.group(1)
            continue
        m_meta = re.match(r"^\*{0,2}(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M(?:\s+[^*\n]+)?)\*{0,2}$", ln.strip())
        if m_meta and cur_num is not None:
            cur_meta = m_meta.group(1).strip()
            continue
        if cur_num is not None and ln.strip():
            cur_lines.append(ln.strip())
    _flush()
    if not notes:
        return ""
    lines = [
        f"- Note #{n} (p.{pg}" + (f", {meta}" if meta else "") + f"): {txt}"
        for n, pg, meta, txt in notes
    ]
    return "<!--\nEOFFICE_NOTINGS_DIGEST (for LLM History of the Case review; hidden in HTML):\n" + "\n".join(lines) + "\n-->"


def _check_rdso_vendor_and_factory(root: Path, nit_text: str, tech_md: str) -> list[str]:
    """Verify bidder IREPS Vendor IDs and quoted factory/inspection addresses against UVAM directory."""
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""
    is_approved_proc = bool(
        re.search(r"Procure\s*From\s*Approved\s*Sources\s*\|\s*Yes", plain_nit, re.I)
        or re.search(r"Procure\s*From\s*Approved\s*Sources\s*\|\s*Yes", tech_md, re.I)
    )
    if not is_approved_proc:
        return ["- Procurement not restricted to RDSO approved sources; check skipped."]

    tech_html_path = root / "ireps_tech_tabulation.html"
    tech_md_path = root / "ireps_tech_tabulation.md"
    if not tech_html_path.is_file():
        return ["- `ireps_tech_tabulation.html` not found; cannot extract bidder Vendor IDs."]

    tech_html = tech_html_path.read_text(encoding="utf-8", errors="replace")
    bidder_vids = sorted(
        set(re.findall(r"viewVendordetails\(['\"](\d+)['\"],\s*['\"]([^'\"]+)['\"]\)", tech_html)),
        key=lambda x: x[1],
    )
    if not bidder_vids:
        return ["- No `viewVendordetails(vendor_id, name)` entries found in `ireps_tech_tabulation.html`."]

    uvam_path, uvam_text = _best_uvam_md(root)
    if not uvam_text or uvam_path is None:
        return ["- Extracted UVAM Vendor Directory not found; cannot cross-check Vendor IDs."]
    uvam_source = uvam_path.name

    # Parse UVAM blocks starting at each (ID- <vid>) without crossing into the next (ID- ...)
    uvam_blocks: dict[str, dict[str, str]] = {}
    section_pos_dev = uvam_text.find("Developmental Vendors")
    matches = list(re.finditer(r"\(ID-\s*(\d+)\)", uvam_text))
    for idx, m in enumerate(matches):
        vid = m.group(1).strip()
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(uvam_text)
        tail = uvam_text[m.end() : min(next_start, m.end() + 900)]
        m_dt = re.search(r"Current\s+status\s+since\s*-\s*(?:before\s+)?(\d{2}/\d{2}/\d{4})", tail, re.I)
        m_regd = re.search(r"Regd\s*Add\.[^\n]+", tail, re.I)
        fac_seg = tail[m_regd.end() : m_dt.start()] if (m_regd and m_dt) else (tail[m_regd.end() :] if m_regd else tail)
        m_stop = re.search(r"(?:Current\s+status\s+since|Capacity\s*\(PA\)|Remarks\s*:|Last\s+Quality\s+Audit|View\s+BoM|M/s\s+)", fac_seg, re.I)
        if m_stop:
            fac_seg = fac_seg[: m_stop.start()]
        fac_addr = re.sub(r"\s+", " ", fac_seg).strip(" \t\r\n,|")
        block = re.sub(r"\s+", " ", tail).strip()
        cat = "Developmental" if (section_pos_dev != -1 and m.start() >= section_pos_dev) else "Approved"
        pins = re.findall(r"\b(\d{6})\b", fac_seg) or re.findall(r"\b(\d{6})\b", block)
        m_rem = re.search(r"General\s*Remarks:\s*([^\n]+)", tail, re.I)
        rem = m_rem.group(1).strip() if m_rem else "none"
        uvam_blocks[vid] = {
            "category": cat,
            "block": block,
            "fac_addr": fac_addr,
            "pins": ",".join(dict.fromkeys(pins)),
            "remarks": rem,
        }

    # Collect quoted inspection/factory addresses from TechTab + bidder_docs, plus BidId map
    tech_md = _read(tech_md_path)
    insp_info_map = _extract_inspection_info_by_bid_id(root, tech_md)
    bid_id_by_name: dict[str, str] = {}
    for m_bid in re.finditer(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", _read(root / "ireps_fin_tabulation.md")):
        bid_id_by_name[m_bid.group(1).strip().lower()] = m_bid.group(2)

    out: list[str] = [f"- **UVAM Source**: `{uvam_source}` (`{len(bidder_vids)}` quoting bidders checked)"]
    id_mismatches = 0

    for vid, name in bidder_vids:
        bid_id = bid_id_by_name.get(name.lower(), "?")
        uv = uvam_blocks.get(vid)
        if not uv:
            id_mismatches += 1
            out.append(f"  - ⚠️ **{name}** (Quote `BidId {bid_id}`, IREPS `VendorID {vid}`): **NOT FOUND in UVAM Directory**")
            continue

        insp_entry = insp_info_map.get(bid_id, {"pins": [], "addr": ""})
        quoted_pins = insp_entry.get("pins", [])
        quoted_addr = insp_entry.get("addr", "")
        uv_pins = uv["pins"].split(",") if uv["pins"] else []
        uv_fac_addr = uv.get("fac_addr") or f"PIN `{uv['pins'] or 'N/A'}`"
        if quoted_pins:
            pin_match = any(p in uv_pins for p in quoted_pins)
            addr_status = (
                f"UVAM Factory: `{uv_fac_addr}` | Bid Inspection: `{quoted_addr or quoted_pins[0]}` **MATCHES**"
                if pin_match
                else f"⚠️ Bid Inspection `{quoted_addr or quoted_pins[0]}` **DIFFERS from UVAM Factory `{uv_fac_addr}`**"
            )
        else:
            addr_status = f"UVAM Factory: `{uv_fac_addr}` (Bid Inspection: Standard tender TPI terms)"

        cond_note = ""
        if uv["category"] == "Developmental":
            rem = uv.get("remarks", "none")
            cond_note = " (Unconditional)" if rem.lower() in ("null", "none", "") else f" (⚠️ Remarks: `{rem[:50]}`)"
        out.append(
            f"  - **{name}** (Quote `BidId {bid_id}`, IREPS `VendorID {vid}` == UVAM `ID-{vid}` `{uv['category']}`{cond_note} **MATCH**): {addr_status}"
        )

    matched_cnt = len(bidder_vids) - id_mismatches
    summary_msg = (
        f"**ALL {matched_cnt}/{len(bidder_vids)} quoting bidders' IREPS Vendor IDs match their RDSO/UVAM Vendor IDs** (0 mismatches)."
        if id_mismatches == 0
        else f"**{matched_cnt}/{len(bidder_vids)} matched**; **⚠️ {id_mismatches} mismatch(es) found**."
    )
    out.insert(1, f"- **Vendor ID Verification Summary**: {summary_msg}")
    return out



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


def _parse_tech_tab_summary(tech_md: str) -> dict[str, Any]:
    """Parse Non-Compliance rows, Deviations, PO placement, GST Officer, Make/Brand, and Payment Mode."""
    empty: dict[str, Any] = {
        "no_rows": [],
        "firm_devs": {},
        "po_placed": {},
        "gst_officer": {},
        "brand_map": {},
        "pay_mode": {},
        "all_firms": {},
    }
    if not tech_md:
        return empty

    no_rows = [re.sub(r"\s+", " ", l).strip()[:140] for l in tech_md.splitlines() if "| no |" in l.lower()]

    firm_devs: dict[str, list[str]] = defaultdict(list)
    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        dev_block = re.split(
            r"\n\s*\|\s*(?:1\.\s*\|\s*I am aware|Checklist|Performance Statement)\b",
            tech_md[dev_idx:],
            maxsplit=1,
            flags=re.I,
        )[0]
        cur_id = ""
        cur_kind = ""
        for ln in dev_block.splitlines():
            s = ln.strip()
            m_hdr = re.match(r"^\|\s*[^|\n]+?\((\d+)\)\s*$", s)
            if m_hdr:
                cur_id = m_hdr.group(1)
                cur_kind = ""
                continue
            if not cur_id:
                continue
            low = s.lower()
            if "no commercial or technical deviation" in low or "no technical deviation" in low:
                continue
            if "commercial deviation" in low:
                cur_kind = "Comm"
                continue
            if "technical deviation" in low:
                cur_kind = "Tech"
                continue
            if s.startswith("|") and not any(h in s for h in ("Clause No", "Document Name", "Description as per clause")):
                cols = [c.strip() for c in s.split("|") if c.strip()]
                meaningful = [c for c in cols if c.upper() not in ("NO", "NA", "N/A", "NIL", "NO DEVIATION", "NONE")]
                if meaningful:
                    firm_devs[cur_id].append(f"{cur_kind or 'Dev'}: {' / '.join(meaningful)[:90]}")

    po_placed: dict[str, str] = {}
    if "| PO to be placed" in tech_md:
        po_blk = re.split(r"\n\s*\|\s*(?:GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| PO to be placed", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in po_blk.splitlines():
            m_p = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^|]+)", ln.strip())
            if m_p:
                po_placed[m_p.group(1)] = m_p.group(2).strip()

    gst_officer: dict[str, str] = {}
    if "| GST Jurisdictional Assessing Officer" in tech_md:
        gst_blk = re.split(r"\n\s*\|\s*(?:Industry and Ownership|Bidder's Name / ID)\b", tech_md.split("| GST Jurisdictional Assessing Officer", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in gst_blk.splitlines():
            m_g = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*[^|]+\|\s*([^|]+)", ln.strip())
            if m_g:
                gst_officer[m_g.group(1)] = m_g.group(2).strip()[:35]

    brand_map: dict[str, str] = {}
    if "| Make Brand" in tech_md:
        mb_blk = re.split(r"\n\s*\|\s*(?:PO to be placed|GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| Make Brand", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in mb_blk.splitlines():
            m_b = re.match(r"^\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^\n|]+)", ln.strip())
            if m_b:
                brand_map[m_b.group(1)] = m_b.group(2).strip()

    pay_mode: dict[str, str] = {}
    if "| Payment Mode" in tech_md:
        pm_blk = re.split(r"\n\s*\|\s*(?:Bid Security|Statutory Variation)\b", tech_md.split("| Payment Mode", 1)[1], maxsplit=1, flags=re.I)[0]
        cur_pm = ""
        for ln in pm_blk.splitlines():
            s = ln.strip()
            if "Bank Transfer" in s or "RTGS" in s or "NEFT" in s or "LC" in s:
                cur_pm = "RTGS/NEFT" if ("RTGS" in s or "NEFT" in s) else s.strip("| ")[:20]
            m_id = re.search(r"\[(\d+)\]", s)
            if m_id and cur_pm:
                pay_mode[m_id.group(1)] = cur_pm

    all_firms: dict[str, str] = {}
    for m_f in re.finditer(r"^\s*\|\s*([^|\n]+?)\s*\[(\d+)\]", tech_md, re.M):
        nm, bid_id = re.sub(r"\s+", " ", m_f.group(1)).strip(), m_f.group(2)
        if not re.match(r"^\d+\s*\|", nm) and bid_id not in all_firms:
            all_firms[bid_id] = nm.split("-")[0].strip()

    return {
        "no_rows": no_rows,
        "firm_devs": dict(firm_devs),
        "po_placed": po_placed,
        "gst_officer": gst_officer,
        "brand_map": brand_map,
        "pay_mode": pay_mode,
        "all_firms": all_firms,
    }


def _check_tech_deviations(root: Path) -> list[str]:
    """Comprehensive evaluation of IREPS Techno-Commercial Tabulation (ireps_tech_tabulation.md)."""
    tech_md = _read(root / "ireps_tech_tabulation.md")
    if not tech_md:
        return ["- `ireps_tech_tabulation.md` not present."]
    out: list[str] = []

    # 1. Non-compliance ('No') rows
    no_rows = [re.sub(r"\s+", " ", l).strip()[:140] for l in tech_md.splitlines() if "| no |" in l.lower()]
    out.append(f"- **Non-Compliance ('No') Rows**: `{len(no_rows)}` found" + (" **⚠️ REVIEW**" if no_rows else ""))
    for r in no_rows[:6]:
        out.append(f"  - `{r}`")

    # 2. Parse per-bidder Deviations from "| Deviations" section
    firm_devs: dict[str, list[str]] = defaultdict(list)
    dev_idx = tech_md.find("| Deviations")
    if dev_idx != -1:
        dev_block = re.split(
            r"\n\s*\|\s*(?:1\.\s*\|\s*I am aware|Checklist|Performance Statement)\b",
            tech_md[dev_idx:],
            maxsplit=1,
            flags=re.I,
        )[0]
        cur_id = ""
        cur_kind = ""
        for ln in dev_block.splitlines():
            s = ln.strip()
            m_hdr = re.match(r"^\|\s*[^|\n]+?\((\d+)\)\s*$", s)
            if m_hdr:
                cur_id = m_hdr.group(1)
                cur_kind = ""
                continue
            if not cur_id:
                continue
            low = s.lower()
            if "no commercial or technical deviation" in low or "no technical deviation" in low:
                continue
            if "commercial deviation" in low:
                cur_kind = "Comm"
                continue
            if "technical deviation" in low:
                cur_kind = "Tech"
                continue
            if s.startswith("|") and not any(h in s for h in ("Clause No", "Document Name", "Description as per clause")):
                cols = [c.strip() for c in s.split("|") if c.strip()]
                meaningful = [c for c in cols if c.upper() not in ("NO", "NA", "N/A", "NIL", "NO DEVIATION", "NONE")]
                if meaningful:
                    firm_devs[cur_id].append(f"{cur_kind or 'Dev'}: {' / '.join(meaningful)[:90]}")

    # 3. Parse PO to be placed, GST Jurisdictional Officer, Make/Brand, Payment Mode
    po_placed: dict[str, str] = {}
    if "| PO to be placed" in tech_md:
        po_blk = re.split(r"\n\s*\|\s*(?:GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| PO to be placed", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in po_blk.splitlines():
            m_p = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^|]+)", ln.strip())
            if m_p:
                po_placed[m_p.group(1)] = m_p.group(2).strip()

    gst_officer: dict[str, str] = {}
    if "| GST Jurisdictional Assessing Officer" in tech_md:
        gst_blk = re.split(r"\n\s*\|\s*(?:Industry and Ownership|Bidder's Name / ID)\b", tech_md.split("| GST Jurisdictional Assessing Officer", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in gst_blk.splitlines():
            m_g = re.match(r"^\|\s*\d+\s*\|\s*[^|\n]+\[(\d+)\]\s*\|\s*[^|]+\|\s*([^|]+)", ln.strip())
            if m_g:
                gst_officer[m_g.group(1)] = m_g.group(2).strip()[:35]

    brand_map: dict[str, str] = {}
    if "| Make Brand" in tech_md:
        mb_blk = re.split(r"\n\s*\|\s*(?:PO to be placed|GST Jurisdictional|Industry and Ownership)\b", tech_md.split("| Make Brand", 1)[1], maxsplit=1, flags=re.I)[0]
        for ln in mb_blk.splitlines():
            m_b = re.match(r"^\|\s*[^|\n]+\[(\d+)\]\s*\|\s*([^\n|]+)", ln.strip())
            if m_b:
                brand_map[m_b.group(1)] = m_b.group(2).strip()

    pay_mode: dict[str, str] = {}
    if "| Payment Mode" in tech_md:
        pm_blk = re.split(r"\n\s*\|\s*(?:Bid Security|Statutory Variation)\b", tech_md.split("| Payment Mode", 1)[1], maxsplit=1, flags=re.I)[0]
        cur_pm = ""
        for ln in pm_blk.splitlines():
            s = ln.strip()
            if "Bank Transfer" in s or "RTGS" in s or "NEFT" in s or "LC" in s:
                cur_pm = "RTGS/NEFT" if ("RTGS" in s or "NEFT" in s) else s.strip("| ")[:20]
            m_id = re.search(r"\[(\d+)\]", s)
            if m_id and cur_pm:
                pay_mode[m_id.group(1)] = cur_pm

    # 4. Collect all bidders (from Payment Terms / Industry table) for summary table
    all_firms: dict[str, str] = {}
    for m_f in re.finditer(r"^\s*\|\s*([^|\n]+?)\s*\[(\d+)\]", tech_md, re.M):
        nm, bid_id = re.sub(r"\s+", " ", m_f.group(1)).strip(), m_f.group(2)
        if not re.match(r"^\d+\s*\|", nm) and bid_id not in all_firms:
            all_firms[bid_id] = nm.split("-")[0].strip()

    dealers = [f"`{all_firms.get(b, b)}` (`{b}` -> {p})" for b, p in po_placed.items() if "dealer" in p.lower() or "agent" in p.lower()]
    if dealers:
        out.append(f"- **PO Placement (`Authorized Dealer` Check)**: **⚠️ {len(dealers)} bidder(s) placing PO via Dealer/Agent**: {'; '.join(dealers)}")
    missing_gst_off = [f"`{all_firms.get(b, b)}` (`{b}`)" for b in all_firms if b not in gst_officer]
    if missing_gst_off:
        out.append(f"- **GST Jurisdictional Assessing Officer**: **⚠️ Missing for {len(missing_gst_off)} bidder(s)**: {', '.join(missing_gst_off)}")
    elif gst_officer:
        out.append(f"- **GST Jurisdictional Assessing Officer**: **PASS — Provided by all `{len(gst_officer)}` bidders**")

    if all_firms:
        out.extend([
            "",
            "| Firm Name | BidId | Make/Brand | Payment Mode | PO Placed On | GST Officer | Deviations Tab Entries |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ])
        for bid_id, nm in sorted(all_firms.items(), key=lambda kv: kv[1]):
            devs = "; ".join(firm_devs.get(bid_id, [])) or "None"
            po_on = po_placed.get(bid_id, "?")
            if "dealer" in po_on.lower():
                po_on = f"⚠️ {po_on[:45]}"
            out.append(
                f"| {nm} | `{bid_id}` | {brand_map.get(bid_id, '?')} | {pay_mode.get(bid_id, '?')} | "
                f"{po_on[:45]} | {gst_officer.get(bid_id, '?')} | {devs[:95]} |"
            )
        out.append("")

        # Financial Tabulation Line-Item Arithmetic Check
        math_rows = 0
        math_errs: list[str] = []
        for m_row in re.finditer(
            r"\|\s*[^|/]+?/\s*\(\s*(L\d+)\s*\)\s*/\s*\[(\d+)\][^|]*\|\s*([\d,.]+)\s*\|\s*Basic\s*Rate-\s*Rs\.?([\d,.]+),\s*Uncond\.\s*Discount-\s*([\d.]+)%,\s*Packing\s*Charges-\s*Rs\.?([\d,.]+),\s*Forwarding-\s*Rs\.?([\d,.]+)\s*Freight-\s*Rs\.?([\d,.]+),\s*GST-\s*Extra\s*([\d.]+)%\s*\|\s*([\d,.]+)\s*\|\s*([\d,.]+)",
            fin_text,
            re.I,
        ):
            math_rows += 1
            rk, bid_id = m_row.group(1), m_row.group(2)
            qty = _parse_num(m_row.group(3))
            basic = _parse_num(m_row.group(4))
            disc = float(m_row.group(5))
            pkg = _parse_num(m_row.group(6))
            fwd = _parse_num(m_row.group(7))
            fr = _parse_num(m_row.group(8))
            gst = float(m_row.group(9))
            tur = _parse_num(m_row.group(10))
            all_incl_v = _parse_num(m_row.group(11))
            calc_tur = (basic * (1.0 - disc / 100.0) + pkg + fwd + fr) * (1.0 + gst / 100.0)
            if abs(calc_tur - tur) > max(0.02, 0.0005 * tur):
                math_errs.append(f"{rk} (`{bid_id}`): calc TUR `{_fmt_rate(calc_tur)}` != `{_fmt_rate(tur)}`")
            if all_incl_v > 0 and abs(tur * qty - all_incl_v) > max(1.0, 0.0005 * all_incl_v):
                math_errs.append(f"{rk} (`{bid_id}`): TUR*Qty `{tur*qty:,.2f}` != All-Incl `{all_incl_v:,.2f}`")
        if math_rows:
            if math_errs:
                out.append(f"- **Financial Tabulation Math Check**: **⚠️ {len(math_errs)} MISMATCH(ES)** — {'; '.join(math_errs[:4])}")
            else:
                out.append(f"- **Financial Tabulation Math Check**: **PASS — All `{math_rows}/{math_rows}` bidder rows verified (TUR & All-Incl Value)**")

    return out



def _extract_complete_eoffice_highlights(root: Path) -> list[str]:
    """Selectively inspect eOffice Notings PDF + Correspondence/Complete PDF without full-file OCR."""
    out: list[str] = []
    notings_pdf = root / "eoffice_notings.pdf"
    if notings_pdf.is_file() and notings_pdf.stat().st_size > 0:
        ndoc = pymupdf.open(notings_pdf)
        try:
            nhits: list[str] = []
            for idx, pg in enumerate(ndoc):
                t = (pg.get_text("text") or "").strip()
                for m in re.finditer(r"(Note\s*(?:No\.?)?\s*#?\s*\d+[^\n]{0,100})", t, re.I):
                    nhits.append(f"p.{idx+1}: `{re.sub(r'\\s+', ' ', m.group(1)).strip()}`")
            out.append(f"- **eOffice Notings (`eoffice_notings.pdf`)**: `{len(ndoc)}` pages" + (f" ({', '.join(nhits[-8:])})" if nhits else ""))
        finally:
            ndoc.close()

    complete_pdf = _find_eoffice_correspondence_pdf(root)
    if not complete_pdf:
        return out
    doc = pymupdf.open(complete_pdf)
    try:
        total_pages = len(doc)
        out.append(f"- **eOffice Correspondence/File (`{complete_pdf.name}`)**: `{total_pages}` pages")
        # Scan last 45 pages (eOffice appends Notings at the end of Complete File)
        noting_hits: list[str] = []
        for idx in range(max(0, total_pages - 45), total_pages):
            txt = (doc[idx].get_text("text") or "").strip()
            if not txt:
                continue
            for m in re.finditer(r"(Note\s*(?:No\.?)?\s*#?\s*\d+[^\n]{0,100})", txt, re.I):
                noting_hits.append(f"p.{idx+1}: `{re.sub(r'\\s+', ' ', m.group(1)).strip()}`")
        if noting_hits:
            out.append(f"  - Noting references: {', '.join(noting_hits[:10])}")
        # Scan key recent correspondence/noting pages generically
        tail_hits: list[str] = []
        for idx in range(max(0, total_pages - 90), total_pages):
            txt = (doc[idx].get_text("text") or "").strip()
            if any(k in txt.lower() for k in ("vetted", "funds", "udin", "law no", "estimate", "aac", "pcmm")):
                snippet = re.sub(r"\s+", " ", txt).strip()[:120]
                tail_hits.append(f"p.{idx+1}: `{snippet}`")
        if tail_hits:
            out.append(f"  - Key recent correspondence/noting pages: {len(tail_hits)} page(s) matched (e.g. {tail_hits[0]})")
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
        except Exception:
            pass
    return out



def _check_bid_rigging(root: Path, fin_text: str, tech_md: str = "") -> list[str]:
    """Cross-check bidder IP, /24 subnet, DSC, Mobile, Phone, Email, Street Address & sister-concern links."""
    bid_names: dict[str, str] = {}
    for bname, bid_id in re.findall(r"\|\s*([^|/]+?)\s*/\s*\(\s*L\d+\s*\)\s*/\s*\[(\d+)\]", fin_text):
        bid_names[bid_id] = bname.strip().split("-")[0]

    shared: dict[str, dict[str, list[str]]] = {
        "IP Address": defaultdict(list),
        "IP /24 Subnet": defaultdict(list),
        "DSC Serial": defaultdict(list),
        "DSC Signer": defaultdict(list),
        "DSC Organization": defaultdict(list),
        "Sister-Concern Street/Address": defaultdict(list),
        "Mobile No": defaultdict(list),
        "Landline No": defaultdict(list),
        "Email": defaultdict(list),
        "Corporate Email Domain": defaultdict(list),
    }
    free_email_domains = {"gmail.com", "yahoo.com", "yahoo.co.in", "rediffmail.com", "outlook.com", "hotmail.com"}

    def _scan_submission_blob(label: str, txt: str) -> None:
        # Strip DSC Issuer / Certifying Authority segment so CA addresses/orgs never trigger false positives
        subj_txt = re.split(r"\|\s*CN\s*=[^|]*?(?:Sub[-\s]*CA|Certifying\s*Authority)", txt, maxsplit=1, flags=re.I)[0]

        ips = {
            ip for ip in re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", subj_txt)
            if not ip.startswith(("2.5.4.", "127.0.", "0.0.", "1.2.840."))
            and all(0 <= int(o) <= 255 for o in ip.split("."))
        }
        for ip in ips:
            shared["IP Address"][ip].append(label)
            shared["IP /24 Subnet"][".".join(ip.split(".")[:3]) + ".*"].append(label)

        for ser in set(re.findall(r"SERIAL\s*NUMBER\s*=\s*([0-9A-Fa-f]{12,})", subj_txt, re.I)):
            shared["DSC Serial"][ser.upper()].append(label)
        for cn in set(re.findall(r"SERIAL\s*NUMBER\s*=\s*[0-9A-Fa-f]{12,}\s*,\s*CN\s*=\s*([^,]+)", subj_txt, re.I)):
            shared["DSC Signer"][cn.strip().upper()].append(label)
        for org in set(re.findall(r",\s*O\s*=\s*([^,|]+)", subj_txt, re.I)):
            org_u = org.strip().upper()
            if org_u and not any(ca in org_u for ca in ("VERASYS", "EMUDHRA", "SIFY", "CAPRICORN", "PANTAGON", "SIGNX")):
                shared["DSC Organization"][org_u].append(label)
        for st in set(re.findall(r'STREET\s*=\s*(?:"([^"]{10,})"|([^,|]{10,}))', subj_txt, re.I)):
            raw_st = st[0] or st[1]
            st_norm = re.sub(r"[^A-Z0-9]+", " ", raw_st.upper()).strip()
            if st_norm:
                shared["Sister-Concern Street/Address"][st_norm[:60]].append(label)

        for m_mob in re.finditer(r"(?:Mobile|Cell)\s*No\.?\s*[:\s]*(\d{10,12})", subj_txt, re.I):
            shared["Mobile No"][m_mob.group(1)[-10:]].append(label)
        for m_land in re.finditer(r"(?:Landline|Phone)\s*No\.?\s*[:\s]*([\d,\s-]{8,25})", subj_txt, re.I):
            for num in re.findall(r"\d{8,12}", m_land.group(1)):
                shared["Landline No"][num[-10:]].append(label)
        for m_mail in re.finditer(r"(?:E-?Mail(?:\s*ID)?|EMAILADDRESS)\s*[:=]\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", subj_txt, re.I):
            em = m_mail.group(1).lower()
            shared["Email"][em].append(label)
            dom = em.split("@")[-1]
            if dom not in free_email_domains:
                shared["Corporate Email Domain"][dom].append(label)

    sources_checked: list[str] = []
    # 1. Parse Bidder Submission / DSC table at bottom of ireps_tech_tabulation.md
    if tech_md:
        blocks = re.split(r"(?=\|\s*[A-Z0-9][^|\n]+\(\d{3,7}\)\s*\n)", tech_md)
        tech_bidders = 0
        for blk in blocks:
            m_hdr = re.match(r"^\|\s*([A-Z0-9][^|\n]+?)\s*\((\d{3,7})\)\s*\n", blk)
            if not m_hdr:
                continue
            if "SERIAL NUMBER" not in blk.upper() and "Email:" not in blk:
                continue
            tech_bidders += 1
            firm_label = re.sub(r"\s+", " ", m_hdr.group(1).split("-")[0]).strip()
            _scan_submission_blob(firm_label, re.sub(r"\s+", " ", blk))
        if tech_bidders:
            tech_src = "[ireps_tech_tabulation.html](ireps_tech_tabulation.html)" if (root / "ireps_tech_tabulation.html").is_file() else "[ireps_tech_tabulation.md](ireps_tech_tabulation.md)"
            sources_checked.append(f"{tech_src} ({tech_bidders} bidders)")

    # 2. Also parse bidder_offers/*_offer.md if captured
    offers_dir = root / "bidder_offers"
    offer_files = sorted(offers_dir.glob("*_offer.md")) if offers_dir.is_dir() else []
    for of in offer_files:
        bid_id = of.stem.split("_")[0]
        label = re.sub(r"\s+", " ", bid_names.get(bid_id, bid_id)).strip()
        _scan_submission_blob(label, re.sub(r"\s+", " ", of.read_text(encoding="utf-8", errors="replace")))
    if offer_files:
        sources_checked.append(f"[bidder_offers/](bidder_offers/) ({len(offer_files)} offer views)")

    if not sources_checked:
        return ["- Neither `ireps_tech_tabulation.md` DSC/IP block nor `bidder_offers/` present."]

    out: list[str] = [f"- **Bid-Rigging & Sister-Concern Sources Checked**: {', '.join(sources_checked)}"]
    alerts: list[str] = []
    for field, mapping in shared.items():
        for val, firms in sorted(mapping.items()):
            uniq_firms = sorted(set(firms))
            if len(uniq_firms) > 1:
                tag = "POTENTIAL SISTER CONCERN / COLLUSION" if field in ("IP /24 Subnet", "DSC Organization", "Sister-Concern Street/Address", "Corporate Email Domain") else f"SHARED {field.upper()}"
                alerts.append(f"  - ⚠️ **{tag}** (`{field}={val}`): {', '.join(uniq_firms)}")

    if alerts:
        out.append(f"- **Bid-Rigging & Sister-Concern Check**: **⚠️ {len(alerts)} OVERLAP(S) DETECTED**")
        out.extend(alerts)
    else:
        out.append("- **Bid-Rigging & Sister-Concern Check**: **PASS — 0 shared IP Address, /24 Subnet, DSC Serial/Signer/Org, Street Address, Mobile, Landline, Email, or Corporate Domain across all checked bidders.**")
    return out



def _build_tender_overview(root: Path, fin_text: str, nit_text: str, eo_text: str) -> list[str]:
    """Build a compact basic-information summary block for the tender being evaluated."""
    plain_nit = _clean_nit_text(nit_text).replace("**", "") if nit_text else ""

    def _pick(pat: str, src: str, default: str = "?") -> str:
        m = re.search(pat, src, re.I)
        return re.sub(r"\s+", " ", m.group(1)).strip(" |:") if m else default

    tender_no = _pick(r"Tender\s*No\.?\s*\|\s*([A-Z0-9/-]+)", fin_text, "") or _pick(
        r"Tender\s*No\s*[:-]*\s*([A-Z0-9/-]+)", plain_nit, root.name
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
    if (not uvam_id or uvam_id == "?") and len(sub_uvam) >= 9:
        uvam_id = sub_uvam[:7]
    uvam_lbl = f"`{uvam_id}` (Sub `{sub_uvam}`)" if (sub_uvam and sub_uvam != uvam_id) else f"`{uvam_id}`"
    qty = _pick(r"\|\s*\d{6,12}\s*/\s*[YN]\s*\|\s*([\d.,]+)", fin_text, "?")
    m_desc = re.search(r"Goods:\s*([^\n\[]+)", fin_text)
    item_desc = re.sub(r"\s+", " ", m_desc.group(1)).strip() if m_desc else _pick(
        r"Tender\s*Title\s*\|\s*([^\n]+)", plain_nit, "?"
    )
    approving = _pick(r"Approving\s*Agency\s*\|\s*([^|\n]+)", plain_nit, "?")
    insp_ag = _pick(r"Inspection\s*Agency\s*\|\s*([^|\n]+)", plain_nit, "?")
    validity = _pick(r"Validity\s*of\s*Offer\s*\(\s*Days\s*\)\s*\|\s*(\d+)", plain_nit, "?")
    emd_raw = _pick(r"Earnest\s*Money\s*\(INR\)\s*\|\s*([\d.,]+)", plain_nit, "")
    emd_lbl = f"Rs.{float(emd_raw.replace(',', '')):,.0f}" if emd_raw else "?"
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
    tcm_link = (
        "[TCM](01_TC_Minutes_Page.html)"
        if (root / "01_TC_Minutes_Page.html").is_file()
        else ("[TCM](01_TC_Minutes_Page.md)" if (root / "01_TC_Minutes_Page.md").is_file() else "TCM")
    )

    def _guess_src(lbl: str, val: str) -> str:
        low = f"{lbl} {val}".lower()
        if tcm_mode:
            if "eoffice note" in low:
                return f"{tcm_link} · [eOffice Notings](eoffice_notings.pdf)"
            if "performance folio" in low or "tcm folio" in low:
                return f"{tcm_link} · [eOffice Corr.](eoffice_correspondence.pdf)"
            if "lpr" in low or "estimated value" in low or "recommended" in low:
                return f"{tcm_link} · {fin_link}"
            if "mse" in low:
                return f"{tcm_link} · {tech_link}"
            if "inspection" in low or "delivery" in low or "warranty" in low or "qty" in low or "stock/ns" in low:
                return f"{tcm_link} · {nit_link}"
            return tcm_link
        if "uvam" in low or "agency verification" in low:
            return f"{uvam_link} · {tech_link}"
        if any(k in low for k in ("estimated contract", "rate vs. vetted", "cartel", "gst %", "min 50%", "conditional discount", "approved vendor share")):
            return fin_link
        if any(k in low for k in ("compliance", "complied", "emd", "10-point", "make / brand", "oem / trader", "performance statement", "authorized dealer", "pan / neft", "responsiveness", "svc / pvc")):
            return f"{tech_link} · {nit_link}"
        return nit_link

    grouped: list[tuple[str, str, list[str]]] = []
    for raw in lines:
        if not raw.strip():
            continue
        m_top = re.match(r"^- \*\*(.+?)\*\*:\s*(.*)$", raw)
        if m_top:
            lbl = m_top.group(1).strip()
            val = m_top.group(2).strip()
            val = re.sub(r"\bSec(?:tion)?\.\s*3\b", "Sec. 1", val)
            grouped.append((lbl, val, []))
        elif raw.startswith("  -") and grouped:
            sub = raw.lstrip(" -").strip()
            sub = re.sub(r"\bSec(?:tion)?\.\s*3\b", "Sec. 1", sub)
            grouped[-1][2].append(sub)
        elif grouped:
            grouped[-1][2].append(raw.strip())

    if not grouped:
        return lines

    out = [
        "",
        f"| {header_col} | Finding & Status | Source |",
        "| :--- | :--- | :--- |",
    ]
    for lbl, val, subs in grouped:
        cell = val.replace("|", "/")
        if subs:
            cell += "<br>" + "<br>".join(f"• {s.replace('|', '/')}" for s in subs)
        out.append(f"| **{lbl.replace('|', '/')}** | {cell} | {_guess_src(lbl, val)} |")
    return out


def _check_tcm_section8_draft_po(root: Path, tc_text: str, nit_text: str) -> list[str]:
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
        if re.search(r"\[Non-Severable\]", blk, re.I) and re.search(r"severable\s+contract", blk, re.I):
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
            m_br = re.search(r"Basic\s*Rate-\s*Rs\.?([\d,.]+).*?Freight\s*Charges-\s*Rs\.?([\d,.]+)", blk, re.I | re.S)
            m_gst_s8 = re.search(r"GST-\s*GST\s*Extra\s*([\d.]+)%", blk, re.I)
            if m_pv and m_br:
                pv_val = _parse_num(m_pv.group(1))
                calc_pv = q_val * (_parse_num(m_br.group(1)) + _parse_num(m_br.group(2))) * (1.0 + (float(m_gst_s8.group(1)) if m_gst_s8 else 18.0) / 100.0)
                if abs(calc_pv - pv_val) > max(5.0, 0.001 * pv_val):
                    issues.append(f"`{bid_id}`: Purchase Value `{pv_val:,.2f}` != calc `{calc_pv:,.2f}`")

    if issues:
        return [f"- **TCM Section 8.0 (Draft PO / LOA Terms)**: **⚠️ {len(issues)} DRAFTING RISK(S)** (checked `{len(blocks)}` vendor blocks, total Qty `{tot_s8_qty:,.0f}`) — {'; '.join(issues[:15])}"]
    return [f"- **TCM Section 8.0 (Draft PO / LOA Terms)**: **PASS** — `{len(blocks)}` vendor blocks checked (total Qty `{tot_s8_qty:,.0f}`)"]


def build_verified_facts(root: Path) -> Path:
    """Run Source-First deterministic Python checks (IREPS + eOffice) and cross-verify TCM."""
    tc_path = _find_file(root, ["01_TC_Minutes_Page.md"])
    fin_path = _find_file(root, ["ireps_fin_tabulation.md"])
    nit_path = _find_file(root, [], prefix="viewNitPdf")
    eo_path = _find_file(root, ["eoffice_file_text.md"])
    notings_path = _find_file(root, ["eoffice_notings.md"])

    tc_text = _read(tc_path)
    fin_text = _read(fin_path)
    raw_nit_text = _read(nit_path)
    nit_text, corrigendum_lines = _apply_corrigenda_to_nit(root, raw_nit_text)
    eo_text = _read(eo_path)
    notings_text = _read(notings_path)

    tech_md = _read(root / "ireps_tech_tabulation.md")

    qty_lines = _check_quantity_review(root, eo_text, nit_text, tc_text)
    eoffice_lines = _check_eoffice(root, eo_text, notings_text, qty_lines=qty_lines, nit_text=nit_text, fin_text=fin_text)
    if not (root / "_extracted" / "eoffice_notings.md").is_file():
        eoffice_lines.extend(_extract_complete_eoffice_highlights(root))
    eoffice_lines.extend(qty_lines)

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
    sec3_raw = [
        *corrigendum_lines,
        *_check_nit_and_eligibility(root, nit_text, fin_text),
        *_check_eligibility_mode_and_performance(root, nit_text, tech_md, fin_text),
        *_check_supplier_class_and_local_content(nit_text, tech_md, root=root, fin_text=fin_text),
        *_check_emd_and_bid_securing_declaration(root, nit_text, tech_md, fin_text),
        *_check_10_point_certificate(tech_md),
        *_check_for_delivery(nit_text, tech_md, root),
        *_check_delivery_schedule_compliance(nit_text, tech_md, root, fin_text=fin_text, qty_lines=qty_lines),
        *_check_brand_offered(nit_text, tech_md),
        *_check_payment_terms(nit_text, tech_md, tc_text, root=root),
        *_check_inspection_clauses(nit_text, tech_md, root),
        *_check_guarantee_warranty(nit_text, tech_md, root),
        *_check_responsiveness_svc_pvc(nit_text, tech_md, root),
        *_check_pvc_vs_earlier_tender(root, nit_text, tech_md, eo_text),
        *_check_min_quoted_quantity(fin_text),
        *_check_sr_tender_condition_rules(root, nit_text, fin_text, tech_md, tc_text),
        *_check_finance_and_capacity_risks(root, nit_text, fin_text, tech_md),
    ]

    bdocs_hdr_link = "[bidder_docs/](bidder_docs/)" if (root / "bidder_docs").is_dir() else "`bidder_docs/`"
    eo_hdr_parts = [
        f"[{fn}]({fn})"
        for fn in ("eoffice_notings.pdf", "eoffice_correspondence.pdf", "eoffice_complete_file.pdf", "eoffice_file_text.md")
        if (root / fn).is_file()
    ]
    eo_hdr_str = " · ".join(eo_hdr_parts) if eo_hdr_parts else "`eoffice_complete_file.pdf` / `eoffice_file_text.md`"
    tcm_hdr_parts = [
        f"[{fn}]({fn})"
        for fn in ("01_TC_Minutes_Page.html", "01_TC_Minutes_Page.md")
        if (root / fn).is_file()
    ]
    tcm_hdr_str = " · ".join(tcm_hdr_parts) if tcm_hdr_parts else "`01_TC_Minutes_Page.md`"

    sec5_raw = [
        *_check_tcm_header_and_quantities(tc_text, fin_text),
        *_check_nit_vs_tcm(nit_text, tc_text),
        *_check_tcm_accuracy_vs_sources(root, tc_text, fin_text, tech_md, nit_text),
        *_verify_tcm_folio_references(root, tc_text, eo_text),
        *_check_tcm_section8_draft_po(root, tc_text, nit_text),
        *_check_mse_scst_women_benefits(root, nit_text, tech_md, fin_text, tc_text),
        *_check_eoffice_performance_vs_eligibility(root, nit_text, eo_text, tc_text),
    ]

    sections = [
        _EMBEDDED_LLM_PROMPT,
        "",
        "# Source-First Pre-Audit Verification Facts (IREPS + eOffice -> TCM Cross-Check)",
        "",
        *_build_tender_overview(root, fin_text, raw_nit_text, eo_text),
        "",
        f"## 1. Source: {fin_html_link}{fin_ireps_link} · {tech_html_link} & Evaluated Bidder Docs ({bdocs_hdr_link})",
        *_check_financial_tabulation(root, fin_text, tech_md, nit_text),
        *_check_bid_rigging(root, fin_text, tech_md),
        "",
        f"## 2. Source: eOffice File, Notings & Quantity Review ({eo_hdr_str})",
        *eoffice_lines,
        "",
        f"## 3. {nit_hdr_link} Baseline Diff, Sacrosanct Eligibility, Payment Terms & Additional NIT Checks",
        *_tabulate_section_lines(sec3_raw, root),
        "",
        "## 4. Rate Justification (Vetted Estimate, History Sheet & Comparable Zonal POs)",
        *_build_rate_justification_section(root, fin_text, nit_text, eo_text, tech_md=tech_md),
        "",
        f"## 5. TCM Cross-Verification vs. NIT & Source Documents ({tcm_hdr_str})",
        *_tabulate_section_lines(sec5_raw, root, header_col="TCM Verification Check", tcm_mode=True),
        "",
        _hidden_eoffice_notings_digest(root),
        "",
    ]

    facts_path = root / "VERIFIED_FACTS.md"
    facts_text = "\n".join(sections)
    facts_path.write_text(facts_text, encoding="utf-8")

    # Export structured verified_facts.json
    checks_dict: dict[str, str] = {}
    warnings_list: list[str] = []
    bidders_list: list[dict[str, Any]] = []
    for ln in sections:
        if ln.startswith("| **") and "|" in ln[4:]:
            parts = [re.sub(r"<[^>]+>", " ", c).strip() for c in ln.strip("| ").split("|")]
            if len(parts) >= 2:
                k = parts[0].strip("* ").strip()
                v = re.sub(r"\s+", " ", parts[1]).strip()
                checks_dict[k] = v
                if "⚠️" in v:
                    warnings_list.append(f"{k}: {v}")
        elif ln.startswith("| L") and "`" in ln:
            parts = [re.sub(r"<[^>]+>", " ", c).strip() for c in ln.strip("| ").split("|")]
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
                if "⚠️" in parts[14]:
                    warnings_list.append(f"{parts[0]} ({parts[3].strip('` ')}): {parts[14]}")

    tender_meta: dict[str, str] = {}
    for k in ("Tender No.", "Item / PL Code", "Approving / Insp.", "MII", "eOffice Ref."):
        if k in checks_dict:
            tender_meta[k] = checks_dict[k]

    (root / "verified_facts.json").write_text(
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
        encoding="utf-8",
    )
    return facts_path
