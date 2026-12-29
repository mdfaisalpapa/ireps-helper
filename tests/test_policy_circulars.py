"""Unit tests for offline-cached SR Stores Policy Circulars sync & matching."""

from __future__ import annotations

import json
from pathlib import Path

from tender_audit import policy_circulars

SAMPLE_HTML = """
<table border="1">
  <tr><td>Sr.No</td><td>Policy Circular No</td><td>Letter No</td><td>Letter Date</td><td>Subject</td></tr>
  <tr>
    <td>1</td>
    <td><a href=004-2026.pdf>004-2026</a></td>
    <td>S.Policy05/RB/SR/504</td>
    <td>8/1/2026</td>
    <td>Process Inspection of Rail Pads by RITES</td>
  <tr>
    <td>2</td>
    <td><a href=002-2025.pdf>002-2025</a></td>
    <td>S.Policy05/RB/SR/402</td>
    <td>9/1/2025</td>
    <td>Debarment of M/s.Uttam Udyog,345/18,Bharat CHS and its allied firms</td>
</table>
"""


def test_parse_circular_list_html_handles_unclosed_tr() -> None:
    items = policy_circulars.parse_circular_list_html(SAMPLE_HTML, year=2026)
    assert len(items) == 2
    assert items[0]["circular_no"] == "004-2026"
    assert items[0]["pdf_url"] == "http://10.185.80.93/circulars/004-2026.pdf"
    assert "rail_pad" in items[0]["tags"]
    assert "tpi" in items[0]["tags"]
    assert items[1]["debarred_firm"] == "Uttam Udyog"


def test_check_policy_circulars_matches_debarred_and_topics(tmp_path: Path) -> None:
    common = tmp_path / "_common_docs"
    common.mkdir()
    tdir = tmp_path / "03267025"
    tdir.mkdir()
    (common / "policy_circulars.json").write_text(
        json.dumps({"circulars": policy_circulars.parse_circular_list_html(SAMPLE_HTML, year=2026)}),
        encoding="utf-8",
    )
    out = "\n".join(
        policy_circulars._check_policy_circulars(
            tdir,
            nit_text="10mm CGRSP Rail Pad T-55",
            fin_text="| UTTAM UDYOG-MUMBAI / (L1) / [12345678] | 100 |",
            tech_md="",
            tc_text="",
        )
    )
    assert "POSSIBLE MATCH" in out and "002-2025" in out
    assert "004-2026" in out


def test_parse_rb_circulars_and_rs_letter_crosscheck(tmp_path: Path) -> None:
    rb_html = """
    <table>
      <tr><td>Letter No.</td><td>Subject</td><td>Date</td></tr>
      <tr>
        <td>87/RS(G)/779/9 (E 3372475)</td>
        <td>Price Variation Clause for Procurement of Items.- reg.</td>
        <td>04.11.2026</td>
        <td><a href="/railwayboard/uploads/directorate/stores/2026/pvc.pdf">PDF</a></td>
      </tr>
      <tr>
        <td>2022/RS(G)/779/8</td>
        <td>&rsquo;Inspection&rsquo; of Safety Items by RDSO: Exclusion from TPI policy</td>
        <td>&nbsp;25.11.2026</td>
        <td><a href="/railwayboard/uploads/directorate/stores/2026/tpi.pdf">PDF</a></td>
      </tr>
      <tr>
        <td>2022/RS(L)/709/1(SER-VHFSets)</td>
        <td>Exemption for procurement of VHF sets from Make in India</td>
        <td>10.02.2025</td>
        <td><a href="/railwayboard/uploads/directorate/stores/2025/vhf.pdf">PDF</a></td>
      </tr>
    </table>
    """
    rb_items = policy_circulars.parse_rb_circulars_html(rb_html)
    assert len(rb_items) == 3
    assert rb_items[0]["source"] == "RB"
    assert rb_items[0]["year"] == 2026
    assert rb_items[0]["pdf_url"].endswith("/railwayboard/uploads/directorate/stores/2026/pvc.pdf")
    assert "pvc" in rb_items[0]["tags"]
    assert "&rsquo;" not in rb_items[1]["subject"]
    assert rb_items[1]["letter_date"] == "25.11.2026"
    assert "vhf" in rb_items[2]["tags"]

    common = tmp_path / "_common_docs"
    common.mkdir()
    tdir = tmp_path / "03267016"
    tdir.mkdir()
    (common / "policy_circulars.json").write_text(json.dumps({"circulars": rb_items}), encoding="utf-8")
    out = "\n".join(
        policy_circulars._check_policy_circulars(
            tdir,
            nit_text="Tender Title | HVN Liner\nRef 87/RS(G)/779/9 PVC Make in India local content",
            fin_text="",
            tech_md="",
            tc_text="",
        )
    )
    assert "Cited Railway Board Apex Circulars" in out
    assert "87/RS(G)/779/9" in out
    assert "04.11.2026" in out
    assert "VHF sets" not in out
