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
