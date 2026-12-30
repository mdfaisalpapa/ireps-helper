"""Regression tests for code-review bug fixes across tender_audit."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tender_audit import auditor, checks, checks_bidder_docs, checks_common, checks_eoffice, checks_ireps, checks_tcm, cli, draft_tcm, ireps_parser, ireps_po


def test_ireps_parser_group_names_and_dedup() -> None:
    html = """
    <table>
      <tr><td>Group : G1</td></tr>
      <tr><td>FIRM A</td><td>Bid ID/ Date/Time- [111111] 01/01/2026</td></tr>
      <tr><td>All Inclusive Value (Group) ( Rs.) 1000.00</td><td>(L1)</td></tr>
    </table>
    <table>
      <tr><td>Group : G2</td></tr>
      <tr><td>FIRM A</td><td>Bid ID/ Date/Time- [111111] 01/01/2026</td></tr>
      <tr><td>All Inclusive Value (Group) ( Rs.) 2000.00</td><td>(L1)</td></tr>
    </table>
    <table>
      <tr><td>Group : G2</td></tr>
      <tr><td>FIRM A</td><td>Bid ID/ Date/Time- [111111] 01/01/2026</td></tr>
      <tr><td>All Inclusive Value (Group) ( Rs.) 2000.00</td><td>(L1)</td></tr>
    </table>
    """
    is_group, quotes = ireps_parser._parse_fin_tables(ireps_parser._extract_tables(html))
    assert is_group is True
    assert [(q.group_name, q.bid_id, q.group_value) for q in quotes] == [
        ("G1", "111111", 1000.0),
        ("G2", "111111", 2000.0),
    ]


def test_ireps_parser_md_inline_and_brands() -> None:
    fin_md = "| ACME / (L1) / [123456] | 10 | Basic Rate- Rs.100.00, Uncond. Discount- 0.00%, GST- Extra 18.00% | 118.00 | 1180.00 |"
    _, quotes = ireps_parser._parse_fin_markdown(fin_md)
    assert len(quotes) == 1
    assert quotes[0].bid_id == "123456"
    assert quotes[0].tur == 118.0

    tech_md = """
| 60110569 (Goods) | Description |
| Make Brand | Brand |
| ACME [123456] | SELF |
| PO to be placed | Details |
| OTHER [999999] | IGNORED |
"""
    brands, _ = ireps_parser._parse_tech_markdown(tech_md)
    assert [(b.bid_id, b.item_code, b.brand) for b in brands] == [("123456", "60110569", "SELF")]


def test_section_3a_renders_warnings_not_ok(tmp_path: Path) -> None:
    elig_res = {
        "sub_criteria_rows": [
            {"parent": "Sec 4 S.No.1", "sub_criterion": "OEM", "rule": "OEM authorization required", "bidders": "`111111`: failed"},
            {"parent": "ISO 9001", "sub_criterion": "ISO", "rule": "Valid ISO 9001 certificate", "bidders": "`111111`: expired"},
            {"parent": "Performance", "sub_criterion": "Perf", "rule": "Performance certificate within 5 yrs", "bidders": "`111111`: old"},
            {"parent": "Vendor Credential", "sub_criterion": "Cred", "rule": "Vendor STR credential PDF", "bidders": "`111111`: none"},
        ],
        "per_bidder_notes": {
            "111111": [
                "Sec 4 S.No.1: Complied=`No` (Remarks: `NIL`)",
                "OEM auth invalid: EXPIRED general auth (valid till 01/01/2020 < closing)",
                "ISO 9001 expired (`01/01/2020` < closing `01/01/2025`)",
                "Performance certificate dated `01/01/2018` (>5 yrs before closing)",
                "No vendor/STR credential PDF attached",
            ],
            "222222": ["Sec 4 S.No.1: Not applicable for this item"],
        },
        "summary_lines": [],
    }
    md = "\n".join(
        checks._build_eligibility_subcriteria_section(
            tmp_path, "", "", "", docs_map={"111111": {}, "222222": {}}, elig_res=elig_res
        )
    )
    assert "⚠️" in md
    for row in md.splitlines():
        if "Sec 4 S.No.1" in row or "ISO 9001" in row or "Perf" in row or "Cred" in row:
            cells = row.split("|")
            # Cell for bidder 111111 must be warning, never OK
            assert "✅ OK" not in cells[3], f"Unexpected OK in row: {row}"


def test_tabulate_preserves_sec3_and_ignores_decimal_tcm_link(tmp_path: Path) -> None:
    lines = checks._tabulate_section_lines(
        ["- **Tax Check**: GST is 6.2% under Sec. 3 of the Act"],
        tmp_path,
    )
    joined = "\n".join(lines)
    assert "Sec. 3" in joined
    assert "Sec. 1" not in joined
    assert "tcm-sec-6-2" not in joined


def test_firm_name_matches_hyphenated_and_udin_strict() -> None:
    assert not checks_common._firm_name_matches("HI-TECH INDUSTRIES", "FROM COMPANY ALPHA")
    assert checks_common._firm_name_matches("HI-TECH INDUSTRIES", "Certificate issued to HI-TECH INDUSTRIES")
    assert not checks_common._firm_name_matches("INDO-GERMAN TOOLS", "Certificate issued to INDO CABLES")
    assert checks_common._firm_name_matches(
        "PARAMOUNT ENTERPRISES-RANGA REDDY",
        "Statutory Auditors of M/s. PARAMOUNT ENTERPRISES, Hyderabad",
    )
    assert checks_common._firm_name_matches(
        "PARAMOUNT ENTERPRISES-RANGA REDDY",
        "PARAMOUNT ENTERPRISES",
        is_short_name=True,
    )
    assert not checks_common._extract_udin("UDIN: VERIFICATIONNUMBER12345")
    assert checks_common._extract_udin("UDIN: 26123456ABCDEF1234 (Date: 12/01/2026)") == "26123456ABCDEF1234"


def test_date_parsing_and_zonal_pvc_negation(tmp_path: Path) -> None:
    assert checks_common._parse_date_flexible("15-Jan-2026") == datetime(2026, 1, 15)
    assert checks_common._parse_date_flexible("31 March 2025") == datetime(2025, 3, 31)
    assert checks_common._parse_ddmmyyyy_date("Valid till 15-Jan-2026") == datetime(2026, 1, 15)

    ext = tmp_path / "_extracted"
    ext.mkdir()
    (ext / "zonal_pos_cache.json").write_text(
        json.dumps({"12": "Purchase Order 12345 Price Variation Clause: Not Applicable"}),
        encoding="utf-8",
    )
    app_hits, na_hits = checks_common._scan_zonal_pos_pvc(tmp_path, has_existing_app_hits=False)
    assert app_hits == []
    assert na_hits == [] or "ZonalPO F/12" in na_hits


def test_bidder_docs_lc_float_single_digit_pin_and_udyam_url() -> None:
    assert checks_bidder_docs._extract_lc_pct("Local content is 49.6%") == 49.6
    assert checks_bidder_docs._extract_lc_pct("Local content is 5%") == 5.0
    assert checks_bidder_docs._extract_lc_pct("Local content order dated 16.09.2020") is None
    assert checks_bidder_docs._fmt_lc_pct(49.6) == "49.6%"
    assert checks_bidder_docs._fmt_lc_pct(50.0) == "50%"

    assert checks_bidder_docs._PIN_RE.findall("PIN 000123, 999999, 600003") == ["600003"]
    assert checks_bidder_docs._is_non_compliance_row("| MSME | No |") is False
    assert checks_bidder_docs._rank_sort_key("NA") > checks_bidder_docs._rank_sort_key("L2")
    assert checks_bidder_docs._safe_float("bad", -1.0) == -1.0

    ok, _ = checks_bidder_docs._validate_official_udyam_url("https://udyamregistration.gov.in/verifyudyambarcode.aspx?x=1")
    assert ok is True
    for bad in (
        "http://udyamregistration.gov.in/verifyudyambarcode.aspx?x=1",
        "https://udyamregistration.gov.in:8443/verifyudyambarcode.aspx?x=1",
        "https://user:pass@udyamregistration.gov.in/verifyudyambarcode.aspx?x=1",
        "https://127.0.0.1/verifyudyambarcode.aspx?x=1",
    ):
        ok_bad, _ = checks_bidder_docs._validate_official_udyam_url(bad)
        assert ok_bad is False, bad


def test_ireps_warranty_payment_lc_and_phone() -> None:
    assert checks_ireps._parse_warranty_months("2.5 years") == 30
    assert checks_ireps._normalize_phone_key("0091-9876543210") == "9876543210"

    std_ok, _ = checks_ireps._is_standard_payment_terms("100% payment against receipt of PO")
    assert std_ok is False
    std_ok2, _ = checks_ireps._is_standard_payment_terms("98% payment in advance, balance 2% after delivery")
    assert std_ok2 is False
    std_ok3, _ = checks_ireps._is_standard_payment_terms("95% payment against inspection certificate and balance 5% after receipt")
    assert std_ok3 is True

    # 95%/5% vs 98%/2% must NOT silently pass 0.92 SequenceMatcher
    nit = "Payment Terms: 95% payment against inspection certificate and proof of dispatch and balance 5% after receipt and acceptance of material by consignee."
    tech = (
        "| Payment Terms |\n"
        "| 1 | 95% payment against inspection certificate and proof of dispatch and balance 5% after receipt and acceptance of material by consignee. |\n"
        "The payment terms selected by the bidders are as follows:\n"
        "| Firm's Name (Bid ID) | Selected Payment Terms |\n"
        "| ACME [111111] | 98% payment against inspection certificate and proof of dispatch and balance 2% after receipt and acceptance of material by consignee. |\n"
    )
    res = checks_ireps._check_payment_terms(nit, tech, "")
    assert any("DEVIATION" in line or "⚠️" in line for line in res), res

    # Calling with root=None must not crash and must not label 0% as Class-I
    lc_res = checks_ireps._check_supplier_class_and_local_content(
        "MII: Not Restricted",
        "| Local Content |\n| ACME [111111] | 0% |\n",
        root=None,
        fin_text="| ACME / (L1) / [111111] |",
    )
    assert "Class-I (>= 0%)" not in "\n".join(lc_res)


def test_eoffice_fin_math_ma_scope_and_pvc() -> None:
    fin = (
        "| ACME / (L1) / [111111] | 10 | Basic Rate- Rs.100.00, Uncond. Discount- 0.00%, "
        "Packing Charges- Rs.0.00, Forwarding- Rs.0.00, Freight- Rs.0.00, GST- Extra 18.00% | 118.00 | 1,180.00 |"
    )
    line = checks_eoffice._check_fin_tab_arithmetic(fin)
    assert line is not None and "PASS" in line

    # Wrapped GST line inside Basic Rate cell (real IREPS Markdown format)
    wrapped_fin = (
        "60110569022 (Goods)\n"
        " | ACME-DELHI / ( L1 ) / [111111]/ 30/10/2026 13:14 Hrs | 10.00 | Basic Rate- Rs.1,000.00, "
        "Uncond. Discount- 0.00%, Packing Charges- Rs.0.00, Forwarding- Rs.0.00 Freight- Rs.0.00, GST- Extra \n"
        "\t\t\t\t18.00% | 1,180.00 | 11,800.00 \n"
        " | BETA-MUMBAI / ( L2 ) / [222222]/ 30/10/2026 14:14 Hrs | 10.00 | Basic Rate- Rs.1,000.00, "
        "Uncond. Discount- 0.00%, Packing Charges- Rs.0.00, Forwarding- Rs.0.00 Freight- Rs.0.00, GST- Extra \n"
        "\t\t\t\t18.00% | 1,180.00 | 11,800.00 \n"
    )
    risk_lines = checks_eoffice._check_finance_and_capacity_risks(Path("."), "", wrapped_fin, "")
    assert any("IDENTICAL RATES DETECTED" in ln for ln in risk_lines), risk_lines

    multi_po = "PO 11111111111111 MA No. 005101\nPO 22222222222222 MA No. 005202"
    assert checks_eoffice._extract_ma_ids_for_po(multi_po, "11111111111111") == ["005101"]
    assert checks_eoffice._parse_pvc_status("Price Variation Clause: Not Applicable") == "NOT APPLICABLE"
    assert checks_eoffice._parse_pvc_status("Price Variation Clause: No deviation is permitted") == "APPLICABLE"
    assert checks_eoffice._parse_pdf_date_aware("D:20261201120000+05'30'") is not None


def test_tcm_non_mse_pan_severable_and_date_token() -> None:
    assert checks_tcm._has_valid_date_token("PO No. 03265469202523") is False
    assert checks_tcm._has_valid_date_token("Sheet dt. 15.04.2026") is True
    # 3.004% must NOT pre-round into <= 3.0% (60:40) band
    split_res = checks_tcm._compute_sr_splitting_rule(100.0, 103.004)
    assert split_res.get("ratio") != "60:40"
    assert split_res.get("l1_pct") != 60


def test_ireps_po_validation_and_poview_order(tmp_path: Path) -> None:
    bad = ireps_po.download_po_pdf("../../evil", cache_dir=tmp_path)
    assert bad["status"] == "not_found"
    parsed = ireps_po.parse_po_pdf_text("GST No. 33AAAGM0289C1Z5\nGST @ 12%\nQuantity: 5 SET")
    assert parsed["gst_pct"] == 12.0
    assert parsed["qty"] == 5.0

    html = (
        '<a href="/MMIS/PO/2026/06/03265469202523_005106.pdf">MA No 005106</a>'
        '<a href="/MMIS/PO/2026/06/03265469202523.pdf">PO No 03265469202523</a>'
    )
    pv = ireps_po.parse_poview_html(html)
    assert pv["po_no"] == "03265469202523"
    assert pv["mas"][0]["ma_no"] == "03265469202523_005106"


def test_auditor_html_escapes_title_and_cli_python_only(tmp_path: Path) -> None:
    html = auditor.render_markdown_html("Hello", title="<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    with patch.object(cli, "check_cmd") as mock_check:
        cli.audit_cmd(tmp_path, python_only=True)
        mock_check.assert_called_once_with(tmp_path, allow_incomplete=False)


def test_draft_tcm_helpers_and_no_hardcoded_deviations() -> None:
    assert draft_tcm._fmt_qty(2.5) == "2.5"
    assert draft_tcm._fmt_qty(10.0) == "10"
    assert draft_tcm._rank_sort_key("NA") > draft_tcm._rank_sort_key("L1")
    src = Path(draft_tcm.__file__).read_text(encoding="utf-8")
    assert "Land Border=`Complied=Yes` | Deviations=`None`" not in src


def test_atomic_write_text_roundtrip(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    checks_common._atomic_write_text(target, json.dumps({"ok": True}))
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


def test_parse_offer_emd_payment_and_exemption() -> None:
    paid_offer = (
        "| Payments Made/ Exemptions Claimed |\n"
        "| Pay Type | Amount (Tender) Rs | Amount Rs | Mode of Payment | IREPS Ref Id / Bank Trans ID / Date |\n"
        "| EMD | 2000000 | 2000000 | Online-NB | PE259532713870 / 2639626600155 / 23/09/2026 16:27 \n |\n"
    )
    info = checks_bidder_docs._parse_offer_emd_payment(paid_offer)
    assert info["amt"] == "2000000.00"
    assert info["mode"] == "Online-NB"
    assert info["ref"] == "PE259532713870"
    assert info["bank_id"] == "2639626600155"

    exempt_offer = (
        "| Payments Made/ Exemptions Claimed |\n"
        "| Pay Type | Amount (Tender) Rs | Amount Rs | Mode of Payment | IREPS Ref Id / Bank Trans ID / Date |\n"
        "| EMD | 2000000 | 2000000 | Exemption | XE475133117590 / - / 26/10/2026 10:48 |\n"
    )
    assert checks_bidder_docs._parse_offer_emd_payment(exempt_offer) == {}


def test_collect_non_compliance_rows_skips_emd_exemption() -> None:
    tech_md = (
        "| 12 | Have you paid the Earnest Money Deposit? If No, have you attached proof for exemption from EMD |\n"
        "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
        "| HYT ENGINEERING [21066090] | No | we have submitted online EMD payment | N/A |\n"
        "| TECHMA [20735027] | No | exempted as being MSME unit | NIL |\n"
        "| 13 | Technical specification compliance |\n"
        "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
        "| BAD FIRM [11111111] | No | Deviating spec | NIL |\n"
    )
    rows = checks_bidder_docs._collect_non_compliance_rows(tech_md)
    assert len(rows) == 1
    assert "BAD FIRM [11111111]" in rows[0]


def test_tabulate_section_lines_preserves_bold_with_suffix(tmp_path: Path) -> None:
    from tender_audit.checks import _tabulate_section_lines

    lines = [
        "- **Inspection Clause Compliance**: **PASS**",
        "- **Guarantee / Warranty Requirement** (`Part B Para 11.0(b)`): 24 months",
        "- **Local Content & MII Class Compliance**: **PASS**",
    ]
    tbl = _tabulate_section_lines(lines, tmp_path)
    joined = "\n".join(tbl)
    assert "**Guarantee / Warranty Requirement (`Part B Para 11.0(b)`)**" in joined
    for ln in tbl:
        assert ln.count("**") % 2 == 0, f"Unbalanced ** in line: {ln}"


def test_split_chain_ignores_passover_l1() -> None:
    # L1 (b1) passed over (0 qty); L2 (b2) and L4 (b4) awarded 60:40 within 3% diff
    bid_turs = [("b1", 30.0), ("b2", 31.93), ("b3", 32.10), ("b4", 32.63)]
    rec_by_bid = {"b2": 5425666.0, "b4": 3617110.0}
    res = checks_tcm._split_chain_status("", bid_turs, rec_by_bid)
    assert res == "**PASS**"


def test_find_sec7_idx_is_anchored() -> None:
    tcm = "1.0 Intro: rate is 7.0% higher.\n6.0 Comparison\n7.0 Recommendations\n"
    idx = checks_tcm._find_sec7_idx(tcm)
    assert tcm[idx:].startswith("7.0 Recommendations")


def test_strip_eoffice_stamp_removes_footer() -> None:
    stamp = (
        "Digitally signed by\nRENJITH\nDate: 2026.11.20\n12:03:54 IST\n"
        "Signature Not\nVerified\n"
        "File No. SR-HQ0MM(MMPW)/14/2026\nReceipt No : 7495254/2026\n"
        "Generated from eOffice by USER on 23/12/26 12:16 PM\n4145\n"
    )
    assert checks_eoffice._strip_eoffice_stamp(stamp) == ""


def test_udyam_medium_3yr_retention_rule() -> None:
    from datetime import datetime

    tod = datetime(2026, 9, 24)
    # Small in 2025-26 -> Medium in 2026-27 (within 3 yrs -> eligible)
    hist_ok = checks_bidder_docs._parse_udyam_class_history(
        "1 2026-27 Medium 22/04/2026\n2 2025-26 Small 01/04/2025\n"
    )
    sts, det = checks_bidder_docs._eval_udyam_medium_retention(hist_ok, tod)
    assert sts == "eligible_3yr"
    assert "01/04/2025" in det

    # Medium continuously since 2022 (JEKAY pattern -> ineligible)
    hist_bad = checks_bidder_docs._parse_udyam_class_history(
        "1 2025-26 Medium 01/04/2025\n2 2022-23 Medium 26/06/2022\n"
    )
    sts_b, det_b = checks_bidder_docs._eval_udyam_medium_retention(hist_bad, tod)
    assert sts_b == "ineligible_medium"
    assert "26/06/2022" in det_b

    # No classification history table -> verify_online
    sts_v, _ = checks_bidder_docs._eval_udyam_medium_retention([], tod)
    assert sts_v == "verify_online"


def test_bidirectional_mse_ownership_catches_male_claiming_women(tmp_path: Path) -> None:
    cache = tmp_path / "_extracted_bidder"
    cache.mkdir()
    (cache / "20924217_udyam.md").write_text("Gender Male\nSocial Category General\n", encoding="utf-8")
    (cache / "20924217_udyam.qr.json").write_text(
        json.dumps({"status": "verified", "gender": "Male", "enterprise_type": "Small"}),
        encoding="utf-8",
    )
    tech_md = (
        "| Bidder's Name / ID | Type | Industry Type | Owned by SC/ST | Owned by Women |\n"
        "| SHETH AND COMPANY-MUMBAI [20924217] | Bidder | MSE | No | Yes |\n"
        "| ---End Of Report |\n"
    )
    tc_text = "x" * 600 + "\nOffer of M/s. SHETH AND COMPANY (Women MSE)\n"
    lines = checks_tcm._check_mse_scst_women_benefits(tmp_path, "", tech_md, "", tc_text)
    joined = "\n".join(lines)
    assert "IREPS claims `Women-owned`, but Udyam QR Gender=`Male`" in joined


def test_npq_deduction_rc_validity_and_sec8_lcc_clause(tmp_path: Path) -> None:
    tc_text = (
        "Revised requirement as per letter at F/633 = 40,20,000 Nos\n"
        "Minus, proposed option clause quantity = 2,22,473 Nos\n"
        "Net Procurement Qty = 37,97,527 Nos.\n"
        "Validity of Rate Contract: till 31/12/2027\n"
        "8.0 TERMS & CONDITIONS\n"
        "FIRM - [Bid Id : 11111111]\n"
        "100 Numbers\n"
        "Completion : On or Before 31/03/2028\n"
    )
    hdr = "\n".join(checks_tcm._check_tcm_header_and_quantities(tc_text, ""))
    assert "NPQ Deduction Math" in hdr and "**MATCH**" in hdr
    assert "Rate Contract Validity Date" in hdr and "MISMATCH" in hdr

    s8 = "\n".join(checks_tcm._check_tcm_section8_draft_po(tmp_path, tc_text, "", fin_text="Total value | 200,000,000"))
    assert "MII > Rs. 10 Cr" in s8 and "Local Content Certificate" in s8


def test_pvc_index_lag_and_discharge_alert() -> None:
    tc_bad_lag = (
        "P1 = (100.00/100) x [20 + (80 x 120 / 100)] = 116.00\n"
        "Item Price index as on Jan 2026 (1 Month Prior to TOD 11/08/2026)\n"
    )
    lines = "\n".join(checks_tcm._check_tcm_pvc_updation_math(tc_bad_lag, ""))
    assert "PVC index lag mismatch" in lines
    assert "expected `07/2026`" in lines

    tc_ok_lag = (
        "P1 = (100.00/100) x [20 + (80 x 120 / 100)] = 116.00\n"
        "Item Price index as on Jul 2026 (1 Month Prior to TOD 11/08/2026)\n"
    )
    assert "PASS" in "\n".join(checks_tcm._check_tcm_pvc_updation_math(tc_ok_lag, ""))

    # Also catches lag mismatch in WPI/index-only text without P1 = (...) equation
    tc_lag_only = "Item Price index as on Feb 2026 (1 Month Prior to opening 11/08/2026)\n"
    assert "PVC index lag mismatch" in "\n".join(checks_tcm._check_tcm_pvc_updation_math(tc_lag_only, ""))


def test_bid_capacity_is_strictly_nit_gated() -> None:
    # Non-ERC tender without bid capacity clause -> skipped completely
    assert checks_tcm._check_tcm_bid_capacity("NIT for HVN liners", "", "some text") == []

    # ERC tender with bid capacity clause -> verifies (X * 1.25) - Y = R
    nit_erc = "Available bid capacity must be >= 5% of the tendered quantity for an approved vendor and 1% of the tendered quantity for a developmental vendor."
    tc_ok = "(13,82,400*1.25) - 0 = 17,28,000"
    assert "PASS" in "\n".join(checks_tcm._check_tcm_bid_capacity(nit_erc, "", tc_ok))

    tc_bad = "(13,82,400*1.25) - 100,000 = 17,28,000"
    res_bad = "\n".join(checks_tcm._check_tcm_bid_capacity(nit_erc, "", tc_bad))
    assert "ARITHMETIC MISMATCH" in res_bad

    # Percentage immediately after '=' (e.g. missing result before "5% of 1,08,00,000") must not be read as stated=5
    tc_pct = "(16,60,777*1.25) - 6,50,000 = 5% of 1,08,00,000"
    assert "!= stated `5`" not in "\n".join(checks_tcm._check_tcm_bid_capacity(nit_erc, "", tc_pct))


def test_post_opening_banning_skips_boilerplate(tmp_path: Path) -> None:
    bp = (
        "Failure to comply may lead to banning etc. after opening. Firm declared neither banned nor debarred. "
        "A bidder can be debarred for upto two years as per Rule 151 (iii) of GFR. "
        "A supplier who has been debarred by any procuring entity for violation of this clause."
    )
    assert checks_tcm._check_post_opening_banning(tmp_path, bp, "") == []

    real = "M/s ABC Ltd was temporarily delisted by RDSO w.e.f. 12.11.2026 for quality failure."
    lines = "\n".join(checks_tcm._check_post_opening_banning(tmp_path, "", real))
    assert "Post-Opening Banning / Debarment / Delisting Alert" in lines
    assert "temporarily delisted" in lines


def test_corroborate_flagged_bidder_docs_detects_shared_din(tmp_path: Path) -> None:
    cache = tmp_path / "_extracted_bidder"
    cache.mkdir()
    (cache / "11111111_800001-MOA.md").write_text("Director: Rajesh Kumar, DIN: 01234567", encoding="utf-8")
    (cache / "22222222_800002-AOA.md").write_text("Director: Rajesh Kumar, DIN: 01234567", encoding="utf-8")
    findings, pairs = checks_eoffice._corroborate_flagged_bidder_docs(
        tmp_path,
        {("FIRM A", "FIRM B")},
        {"11111111": "FIRM A", "22222222": "FIRM B"},
    )
    assert ("FIRM A", "FIRM B") in pairs
    assert any("DIN 01234567" in f for f in findings)


def test_camc_npv_and_multiline_po_total() -> None:
    npv_expected = sum(v / (1.10 ** (2 + i + 1)) for i, v in enumerate([100000, 100000, 100000, 100000, 100000]))
    grp_tot = (1000000 + npv_expected) * 1.18
    fin_md = (
        f"| Group : G1 | LOC |\n"
        f"| FIRM A | Bid ID/ Date/Time- [11111111]/ 01/12/2026 12:00 Hrs | Rank |\n"
        f"| All Inclusive Value (Group) ( Rs.) {grp_tot:.2f} | (L1) |\n"
        f"| ItemCode / Group / GST | Quantity | Basic Machine |\n"
        f"| 1001 / G1 / Y | (Numbers) |\n"
        f"| LOC (1.00) | 1.00 | Basic Rate- Rs.1000000.00, Uncond. Discount- 0.00%, Freight- Rs.0.00, GST- Extra 18.00% |\n"
        f"| ItemCode / Group / GST | Quantity | AMC : Cost of CAMC |\n"
        f"| 1002 / G1 / Y | (Numbers) | Warranty Period : 2 years AMC Period : 5 years Rate of Discounting : 10% |\n"
        f"| LOC (1) | 1 | AMC Rate Year 1 - Rs.100000.00, Year 2 - Rs.100000.00, Year 3 - Rs.100000.00, Year 4 - Rs.100000.00, Year 5 - Rs.100000.00, GST- Extra 18.00% |\n"
        f"| ItemCode / Group / GST | Quantity | Optional Spares : Extra |\n"
        f"| 1003 / G1 / Y | (Set) |\n"
        f"| LOC (1.00) | 1.00 | Basic Rate- Rs.500000.00, Uncond. Discount- 0.00%, Freight- Rs.0.00, GST- Extra 18.00% |\n"
    )
    res = "\n".join(checks_tcm._check_camc_npv_math(fin_md))
    assert "PASS" in res and "t=3..7" in res


def test_offer_validity_freight_outliers_and_drg_spec(tmp_path: Path) -> None:
    nit = "Closing Date/Time | 01/01/2026\nValidity of Offer ( Days) | 60\nSpec IRS-T-56-2025 Drg T-3740 (Alt-2)\n"
    tc_exp = "15/03/2026 10:00 AM\nSpec IRS-T-56-2020 Drg T-3740 (Alt-1)\n"
    val_out = "\n".join(checks_tcm._check_offer_validity(tmp_path, nit, "Closing Date/Time | 01/01/2026", "", tc_exp))
    assert "EXPIRED" in val_out

    drg_out = "\n".join(checks_tcm._check_drg_spec_consistency(nit, tc_exp))
    assert "IRS-T-56" in drg_out and "2020" in drg_out
    assert "T-3740" in drg_out and "Alt-1" in drg_out

    fin_fr = "\n".join([
        "| A / (L1) / [1] | 10 | Freight- Rs.0.20 |",
        "| B / (L2) / [2] | 10 | Freight- Rs.0.25 |",
        "| C / (L3) / [3] | 10 | Freight- Rs.0.25 |",
        "| D / (L4) / [4] | 10 | Freight- Rs.1.50 |",
    ])
    fr_out = "\n".join(checks_eoffice._check_freight_outliers(fin_fr))
    assert "OUTLIER(S)" in fr_out and "D" in fr_out


def test_wave2_clarifications_nego_math_and_pvc_drift() -> None:
    tc_clar = (
        "Clarification Sought & Unsatisfactory Response: common IP observed.\n"
        "See clarification dated 03.11.2022 (R.B. letter No. 2020/RS(G)/363/1).\n"
    )
    cl_out = "\n".join(checks_tcm._check_tcm_clarification_responses(tc_clar))
    assert "UNSATISFACTORY/MISSING" in cl_out
    assert "03.11.2022" not in cl_out

    tc_nego = (
        "Current Status Under Clarification Version : 3\n"
        "Rate reduced from Rs. 100.00 to Rs. 90.00 (10% reduction).\n"
        "(100.00 - 90.00) x 1000 = Rs. 10,000\n"
    )
    n_out = "\n".join(checks_tcm._check_tcm_version_and_nego_math(tc_nego))
    assert "TC Version / Re-Evaluation Notice" in n_out
    assert "Negotiation Savings Math" in n_out and "PASS" in n_out

    tc_bad_nego = "Rate reduced from Rs. 100.00 to Rs. 95.00 (10% reduction).\n"
    assert "MISMATCH" in "\n".join(checks_tcm._check_tcm_version_and_nego_math(tc_bad_nego))

    pvc_out = "\n".join(
        checks_tcm._check_pvc_formula_drift_and_beyond_dp(
            "Lead price Rs. 2,03,100 per MT",
            "Supplies beyond the original DP with LD & DC; PVC claim returned.",
            "Lead price Rs. 2,10,000 per MT",
        )
    )
    assert "87/RS(G)/779/9" in pvc_out
    assert "PVC Base Commodity Rate Drift" in pvc_out


def test_wave2_staggered_dp_and_mse_25pct_share(tmp_path: Path) -> None:
    tc_dp = "Delivery Schedule: 25% within 3 months, 50% within 6 months.\n"
    assert "MISMATCH" in "\n".join(checks_tcm._check_tcm_qty_tolerance_and_staggered_dp("", tc_dp))

    tech_md = (
        "| Bidder's Name / ID | Type | Industry Type | Owned by SC/ST | Owned by Women |\n"
        "| NONMSE [11111111] | Bidder | Non-MSE | No | No |\n"
        "| MSEFIRM [22222222] | Bidder | MSE | No | Yes |\n"
        "| ---End Of Report |\n"
    )
    fin_md = (
        "| NONMSE / (L1) / [11111111] | 100 | x | 100.00 |\n"
        "| MSEFIRM / (L2) / [22222222] | 100 | x | 105.00 |\n"
    )
    tc_share = (
        "7.0 Recommendations\n"
        "NONMSE [BidId : 11111111]\tL1\tOrder\t80.00\n"
        "MSEFIRM [BidId : 22222222]\tL2\tOrder\t20.00\n"
    )
    ms_out = "\n".join(checks_tcm._check_mse_25pct_share_and_subtargets(tmp_path, "", tech_md, fin_md, tc_share))
    assert "REVIEW" in ms_out and "20.0%" in ms_out and "Women=`20.0%`" in ms_out


def test_wave3_all_bidder_din_service_epc_and_dop(tmp_path: Path) -> None:
    cache = tmp_path / "_extracted_bidder"
    cache.mkdir()
    (cache / "10000001_dir.md").write_text("Director DIN: 09876543", encoding="utf-8")
    (cache / "10000002_dir.md").write_text("Director DIN: 09876543", encoding="utf-8")
    din_hits = checks_eoffice._scan_all_bidder_din_and_partners(tmp_path)
    assert len(din_hits) == 1 and "09876543" in din_hits[0]

    # Service / Refurbishing gated checks return [] for stores tenders
    assert checks_tcm._check_service_and_refurb_rules("HVN Liner NIT", "", "") == []
    srv_out = "\n".join(
        checks_tcm._check_service_and_refurb_rules(
            "Refurbishment of bearing. Minimum wages notified with EPF. Average annual contractual turnover V/N.",
            "",
            "Quoted rate for rejected bearing without buy-back.",
        )
    )
    assert "Minimum Wages" in srv_out and "Refurbishing / Rejected-Item Split" in srv_out and "V/N" in srv_out

    # EPC / Works gated checks return [] for stores tenders
    assert checks_tcm._check_epc_works_rules("HVN Liner NIT", "") == []
    epc_out = "\n".join(
        checks_tcm._check_epc_works_rules(
            "EPC tender Annex-IIIB. Financial Capacity Net Worth of 15%. Joint Venture lead member 60%, JV partner 40%.",
            "",
        )
    )
    assert "EPC JV Share Check" in epc_out and "PASS" in epc_out
    assert "15%" in epc_out and "Annex-IIIB" in epc_out

    dop_out = "\n".join(
        checks_tcm._check_plan_head_and_dop("", "PH-42 sanctioned detailed estimate", "", "Competency: PCMM")
    )
    assert "42" in dop_out and "PCMM" in dop_out


def test_wave4_stqc_withdrawal_failure_fall_clause_and_retender() -> None:
    assert checks_tcm._check_stqc_and_cybersec("HVN Liner NIT", "", "") == []
    stqc_out = "\n".join(
        checks_tcm._check_stqc_and_cybersec("SCADA TI/SPC/RCC/SCADA/0130 STQC mandatory", "", "STQC not submitted; discharge")
    )
    assert "STQC / Cyber-Security" in stqc_out and "REVIEW" in stqc_out

    # Withdrawal ignores generic penalty boilerplate & deviation withdrawals, catches real offer withdrawal
    wd_bp = "Failure shall lead to forfeiture of EMD. Firm withdrew the deviation."
    assert checks_tcm._check_offer_withdrawal_and_counteroffer(wd_bp) == []
    wd_real = "M/s ABC: Firm has withdrawn its offer vide their letter dated 28.10.2026."
    assert "Offer Withdrawal" in "\n".join(checks_tcm._check_offer_withdrawal_and_counteroffer(wd_real))

    ff_out = "\n".join(
        checks_tcm._check_field_failure_and_representations(
            "In view of the higher failure rate, RB held a meeting. "
            "The firm has also written representation letter dt 18/05/2026."
        )
    )
    assert "Reliability / Field-Failure" in ff_out
    assert "Bidder Representation / Vigilance Tracking" in ff_out

    fc_out = "\n".join(
        checks_tcm._check_fall_clause_consistency(
            "Railway Standard Fall Clause shall be applicable.",
            "Fall clause is not applicable as it is deleted from IRS conditions.",
        )
    )
    assert "MISMATCH" in fc_out

    ret_out = "\n".join(
        checks_tcm._check_partial_retender_balance(
            "7.0 Recommendations\nFIRM [BidId : 11111111]\tL1\tOrder\t700000.00\n"
            "balance quantity of 26,00,000 Nos was decided for retender.",
            "| 6001 / Y | 3300000 |",
        )
    )
    assert "Partial Retender Balance Math" in ret_out and "**MATCH**" in ret_out


def test_extract_inspection_info_ignores_table_flattened_ocr_bleed(tmp_path: Path) -> None:
    from tender_audit import checks_bidder_docs

    bid_dir = tmp_path / "bidder_docs" / "20802742"
    cache_dir = tmp_path / "_extracted_bidder"
    bid_dir.mkdir(parents=True)
    cache_dir.mkdir(parents=True)

    pdf = bid_dir / "82352246-Placeofinspection.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    (cache_dir / "20802742_82352246-Placeofinspection.md").write_text(
        "<!-- Page 1 -->\n"
        "Name Father's name Address Age\n"
        "Iqbal Singh Nagpal Late Shri Pritam | Place of Inspection: WORKS: 82 years\n"
        "Das Nagpal Survey N0.142/1,38/2 KM,\n"
        "Hyderabad — Vikarabad Road,\n"
        "Kandawada — 501503,Chevella\n"
        "Mandal, R.R. Dist. Telangana.\n\n"
        "WORKS: Survey N0.142/1, 38/2 KM, Hyderabad — Vikarabad Road, Kandawada — 501503\n"
        "Chevella Mandal, R.R. Dist. Telangana\n"
        "<!-- ocr_done:v1 -->\n",
        encoding="utf-8",
    )

    info = checks_bidder_docs._extract_inspection_info_by_bid_id(tmp_path, "")
    assert info["20802742"]["pins"] == ["501503"]
    assert "82 years" not in info["20802742"]["addr"]
    assert "Das Nagpal" not in info["20802742"]["addr"]
    assert info["20802742"]["addr"] == (
        "Survey N0.142/1, 38/2 KM, Hyderabad — Vikarabad Road, Kandawada — 501503"
    )

    # Without a clean standalone WORKS:/FACTORY: line, fall back to PIN only
    bid_dir2 = tmp_path / "bidder_docs" / "20809999"
    bid_dir2.mkdir(parents=True)
    (bid_dir2 / "999-Placeofinspection.pdf").write_bytes(b"%PDF-1.4\n")
    (cache_dir / "20809999_999-Placeofinspection.md").write_text(
        "<!-- Page 1 -->\n"
        "Name | Place of Inspection: Plot 5, Area, City - 500001 | 70 years\n"
        "<!-- ocr_done:v1 -->\n",
        encoding="utf-8",
    )
    info2 = checks_bidder_docs._extract_inspection_info_by_bid_id(tmp_path, "")
    assert info2["20809999"]["pins"] == ["500001"]
    assert info2["20809999"]["addr"] == ""


def test_make_matches_firm_initials_and_qr_hint_text() -> None:
    assert checks_common._make_matches_firm_initials("KUSHAL ENGINEERING COMPANY-MUMBAI", "KEC")
    assert checks_common._make_matches_firm_initials("VAIDEHI INFRA TECHNOLOGY PRIVATE LIMITED-LUCKNOW", "VITPL")
    assert checks_common._make_matches_firm_initials("AVDESH TRACKS PRIVATE LIMITED-MOHALI", "ATL")
    assert checks_common._make_matches_firm_initials("MEERUT TRACK AND FABRICATION PRIVATE LIMITED-MEERUT", "MTF")
    assert checks_common._make_matches_firm_initials("RAHEE TRACK TECHNOLOGIES PRIVATE LIMITED-HOWRAH", "Rahee")
    assert checks_common._make_matches_firm_initials("KSK ENGINEERING INDUSTRIES PRIVATE LIMITED-KUMHARI", "KSK")
    assert not checks_common._make_matches_firm_initials("VIVENTE PRESTIGE", "approved make")
    assert not checks_common._make_matches_firm_initials("ABC ENGINEERS", "SIEMENS")
    assert not checks_common._make_matches_firm_initials("CHAITANYA ENGINEERINGS-MATHURA", "CEB")


def test_decode_pdf_qr_url_uses_ocr_hint_text_for_scanned_pages(tmp_path: Path) -> None:
    import pymupdf
    from unittest import mock
    from tender_audit import checks_bidder_docs

    pdf_path = tmp_path / "scanned.pdf"
    doc = pymupdf.open()
    for idx in range(14):
        pg = doc.new_page(width=120, height=120)
        if idx == 11:
            pg.draw_rect(pg.rect, color=(0, 0, 1), fill=(0, 0, 1))
    doc.save(pdf_path)
    doc.close()

    udyam_url = "https://udyamregistration.gov.in/verifyudyambarcode.aspx?verifyudrn=TNpWS2pgRG124JrG9F9vQg=="
    hint = "<!-- Page 12 -->\nUdyam Registration Certificate\n<!-- Page 13 -->\nUDYAM-MH-18-0047721"

    def _hit_on_blue(img, _det):
        if img.ndim == 3 and img[0, 0, 0] > img[0, 0, 2]:
            return udyam_url
        return ""

    with mock.patch("tender_audit.checks_bidder_docs._try_decode_qr_image", side_effect=_hit_on_blue):
        assert checks_bidder_docs._decode_pdf_qr_url(pdf_path, max_pages=3, hint_text=hint) == udyam_url


def test_addr_tokens_match_and_doc_factory_pins(tmp_path: Path) -> None:
    from tender_audit import checks_bidder_docs

    assert checks_bidder_docs._addr_tokens_match(
        "UNIT-I Survey No. 142, 38/2 Km, Hyderabad - Vikarabad Road, Chevella Mandal, R.R. Hydrabad, Telangana - 500001",
        "Survey N0.142/1, 38/2 KM, Hyderabad — Vikarabad Road, Kandawada — 501503",
    )
    assert not checks_bidder_docs._addr_tokens_match(
        "UNIT-I Survey No. 142, 38/2 Km, Hyderabad - Vikarabad Road, Chevella - 500001",
        "Plot 99, Peenya Industrial Area, Bengaluru - 560058",
    )

    cache_dir = tmp_path / "_extracted_bidder"
    cache_dir.mkdir()
    (cache_dir / "20802742_82353655-GIRJCertificate2028.md").write_text(
        "Research Designs & Standards Organisation\n"
        "Works address\nSurvey No. 142/1, 38/2 Km.,\nChevella Mandal,\nR.R. Distt, -501503 (Telangana)\n",
        encoding="utf-8",
    )
    udyam_txt = (
        "Unit(s) Details\n1 PARAMOUNT Sy.No. 142 Chevella 501503\n"
        "Official address of Enterprise\n4-1-889/16/3 Tilak Road Hyderabad 500001\n"
    )
    pins = checks_bidder_docs._extract_doc_factory_pins(tmp_path, "20802742", udyam_txt)
    assert pins["rdso"] == ["501503"]
    assert pins["udyam"] == ["501503"]


def test_check_tcm_place_of_inspection_catches_pin_lock_and_unit_typos() -> None:
    from tender_audit import checks_tcm

    tc_text = (
        "DISCUSSION OF OFFER FROM M/s. PARAMOUNT ENTERPRISES (L1)\n"
        "Place of Inspection\n"
        "Firm has declared vide F/603 their factory address as \"Sy No 142, Kandawada - 501503, Telangana\".\n"
        "TC noted that the address quoted by the firm in their IREPS bid matches with that of the Unit I address "
        "(Sy No 142, Chevella, Telangana - 500001, India) of the RDSO vendor directory.\n"
        "DISCUSSION OF OFFER FROM M/s. PACHERIA CASTINGS PVT. LTD. (L7)\n"
        "Place of Inspection\n"
        "TC noted that the works (PCPL) address is \"Ranihati - 711322\" while the firm has mentioned 'Regd Add' in their IREPS bid.\n"
        "DISCUSSION OF OFFER FROM M/s. FATEH CHAND JAIN (L18)\n"
        "Place of Inspection\n"
        "TC noted that the works (Unit-I) address is \"Plot 22, Faridabad - 121004\" while the firm has mentioned 'Regd Add' in their IREPS bid.\n"
        "Hence, same will be released with AT address as the address for 'Place of Inspection'.\n"
    )
    out = "\n".join(checks_tcm._check_tcm_place_of_inspection(tc_text))
    assert "3 ISSUE(S)" in out
    assert "501503" in out and "500001" in out
    assert "missing explicit LOA/PO lock sentence" in out
    assert "Unit-I" in out and "released with `AT` address" in out


def test_bid_rigging_ignores_generic_ca_certificate_filenames(tmp_path: Path) -> None:
    from tender_audit import checks_eoffice

    ext = tmp_path / "_extracted_bidder"
    ext.mkdir()
    (ext / "1001_82375137-CACERTIFICATE.md").write_text("M. No. 111111", encoding="utf-8")
    (ext / "1002_82435385-CACERTIFICATEHMF.md").write_text("M. No. 222222", encoding="utf-8")
    fin_md = "| ALPHA CO / (L1) / [1001] |\n| BETA CO / (L2) / [1002] |\n"
    tech_md = (
        "| ALPHA CO (1001)\nIP Address: 182.77.70.100 Email: a@alpha.in\n"
        "| BETA CO (1002)\nIP Address: 182.77.70.152 Email: b@beta.in\n"
    )
    out = "\n".join(checks_eoffice._check_bid_rigging(tmp_path, fin_md, tech_md))
    assert "CORROBORATING FILENAME PATTERN" not in out
    assert "POTENTIAL SISTER CONCERN" not in out
    assert "SHARED IP /24 SUBNET (UNCORROBORATED)" in out


def test_auto_link_review_docs_links_offers_pdfs_and_bids_safely(tmp_path: Path) -> None:
    from tender_audit import checks

    (tmp_path / "bidder_offers").mkdir()
    (tmp_path / "bidder_offers" / "20808439_offer.md").write_text("offer", encoding="utf-8")
    (tmp_path / "bidder_offers" / "20808222_offer.md").write_text("offer", encoding="utf-8")
    (tmp_path / "bidder_docs" / "20808222").mkdir(parents=True)
    (tmp_path / "bidder_docs" / "20808222" / "82397971-2230POECOR.pdf").write_bytes(b"%PDF-1.4\n")

    md = (
        "| **Guarantee / Warranty Compliance** | **⚠️ 2 DEVIATION(S)**: 20808439_offer.md: dev |\n"
        "| **Min 50% Quoted Qty** | ⚠️ CEMFIS [20808222] quoted 48% |\n"
        "| **OEM Auth** | ⚠️ INVALID attached `82397971-2230POECOR.pdf` |\n"
        "| **Already Linked** | ⚠️ [verify scan](bidder_docs/20808222/82397971-2230POECOR.pdf) |\n"
        "| L1 | Approved | FIRM | `20808222` | MSE |\n"
    )
    res = checks._auto_link_review_docs(md, tmp_path)
    assert "[20808439_offer.md](bidder_offers/20808439_offer.html)" in res
    assert "[[20808222](bidder_offers/20808222_offer.html)]" in res
    assert "[82397971-2230POECOR.pdf](bidder_docs/20808222/82397971-2230POECOR.pdf)" in res
    assert res.count("bidder_docs/20808222/82397971-2230POECOR.pdf") == 2
    assert "| L1 | Approved | FIRM | `20808222` | MSE |" in res
    assert (tmp_path / "bidder_offers" / "20808439_offer.html").is_file()
    assert (tmp_path / "bidder_offers" / "20808222_offer.html").is_file()


def test_check_tcm_executed_qty_math_catches_copypaste_and_url_cell() -> None:
    from tender_audit import checks_tcm

    nit = "successful supply of any variant of Metal Liner for at least 35% (cumulatively) of the tendered quantity"
    tc = (
        "35% of tendered quantity : 31,64,971.6 numbers ROUNDED OFF TO 31,64,972 NUMBERS\n"
        "DISCUSSION OF OFFER FROM M/s. SUCHITA STEELS (L2)\n"
        "Vendor performance from 25.09.2023 to 24.09.2024 @ F/3096 Qty : 66,500 numbers\n"
        "Vendor performance from 25.09.2024 to 24.09.2025 @ F/3097 Qty : 66,500 numbers\n"
        "Vendor performance from 25.09.2025 to 24.09.2026 @ F/3098 Qty: 1,23,537 numbers\n"
        "Total quantity supplied to SRLY (variant of metal liner 2,56,537 numbers.\n"
        "3. NWR TS235153200008 sr.eoffice.railnet.gov.in Nos. (F/3101)\n"
        "DISCUSSION OF OFFER FROM M/s. MAK ENGINEERING (L3)\n"
        "Vendor performance from 25.09.2023 to 24.09.2024 @ F/3185 Qty : NIL\n"
        "Vendor performance from 25.09.2024 to 24.09.2025 @ F/3186 Qty : NIL\n"
        "Vendor performance from 25.09.2025 to 24.09.2026 @ F/3187 Qty: NIL\n"
        "Total quantity supplied to SRLY (variant of metal liners) 2,56,537 numbers.\n"
    )
    out = "\n".join(checks_tcm._check_tcm_executed_qty_math(nit, tc))
    assert "2 ISSUE(S)" in out
    assert "sr.eoffice.railnet.gov.in Nos." in out
    assert "256,537" in out and "copy-paste error" in out


def test_check_conditional_offportal_rate_offers() -> None:
    from tender_audit import checks_tcm

    tc = (
        "DISCUSSION OF OFFER FROM M/s. MAK ENGINEERING INDUSTRIES LIMITED (L3)\n"
        "Firm mentioned if SD waiver is not accepted, quoted commercial terms/rates will be revised.\n"
        "TC noted that the rate deviation is not mentioned in the deviation tab.\n"
        "Based on revised rates, based on which their ranking becomes L7.\n"
    )
    out = "\n".join(checks_tcm._check_conditional_offportal_rate_offers(tc))
    assert "1 HIT(S)" in out
    assert "MAK ENGINEERING" in out
    assert "Para 13.0(f)" in out
    assert "re-ranked" in out


def test_scan_attached_commercial_deviations_catches_conditional_sd_letter(tmp_path: Path) -> None:
    from tender_audit import checks_bidder_docs

    bdir = tmp_path / "bidder_docs" / "20756127"
    cdir = tmp_path / "_extracted_bidder"
    bdir.mkdir(parents=True)
    cdir.mkdir(parents=True)
    (bdir / "81962838-DECLARATION-CUM-UNDERTAKING.pdf").write_bytes(b"%PDF-1.4\n")
    (cdir / "20756127_81962838-DECLARATION-CUM-UNDERTAKING.md").write_text(
        "<!-- Page 1 -->\nDeclaration-cum-Undertaking regarding exemption from Security Deposit\n"
        "<!-- Page 2 -->\nWithout prejudice, our quoted commercial terms/rates shall be revised accordingly.\n"
        "The above alternative commercial terms shall be applicable only if SD is insisted.\n"
        "<!-- ocr_done:v1 -->\n",
        encoding="utf-8",
    )
    res = checks_bidder_docs._scan_attached_commercial_deviations(tmp_path)
    assert "20756127" in res
    assert any(cat == "conditional_rate" and pg == 2 for cat, _pn, _url, pg, _sn in res["20756127"])
