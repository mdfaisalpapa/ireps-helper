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
