"""Unit tests for offline-cached SR Stores Policy Circulars sync & matching."""

from __future__ import annotations

from datetime import date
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


def test_parse_debarment_details_and_offline_matching(tmp_path: Path) -> None:
    sample_pdf_text = (
        "Debarment order of M/s. Example Rail Works Pvt Ltd, Pune.\n"
        "PAN: ABCDE1234F, GSTIN: 27ABCDE1234F1Z5, DIN No: 01234567.\n"
        "The firm and its allied firms M/s. Sister Polymers Pvt Ltd are debarred "
        "from 10.01.2025 to 09.01.2027."
    )
    details = policy_circulars.parse_debarment_details(
        sample_pdf_text,
        subject="Debarment of M/s. Example Rail Works Pvt Ltd",
        letter_date="10.01.2025",
    )
    assert "ABCDE1234F" in details["pans"]
    assert "27ABCDE1234F1Z5" in details["gstins"]
    assert "01234567" in details["dins"]
    assert any("Sister Polymers" in f for f in details["allied_firms"])
    assert details["period_from"] == "2025-01-10"
    assert details["period_to"] == "2027-01-09"

    # Duration-based fallback ("for a period of 2 years")
    d2 = policy_circulars.parse_debarment_details(
        "Debarred for a period of 2 years from date of issue.",
        subject="Debarment of M/s. Legacy Works",
        letter_date="15/05/2022",
    )
    assert d2["period_to"] == "2024-05-15"

    # Offline matching against allied firm + PAN in bidder_docs_cache + ACTIVE vs EXPIRED
    common = tmp_path / "_common_docs"
    common.mkdir()
    tdir = tmp_path / "03267099"
    bd_cache = tdir / "_extracted" / "bidder_docs_cache"
    bd_cache.mkdir(parents=True)
    (bd_cache / "99999999_PAN.md").write_text("Income Tax PAN ABCDE1234F", encoding="utf-8")

    circs = [
        {
            "source": "SR",
            "year": 2025,
            "circular_no": "099-2025",
            "letter_date": "10/01/2025",
            "subject": "Debarment of M/s. Example Rail Works Pvt Ltd",
            "pdf_url": "http://10.185.80.93/circulars/099-2025.pdf",
            "local_text": "circular_texts/SR_099-2025.txt",
            "tags": ["debarment"],
            "debarred_firm": "Example Rail Works Pvt Ltd",
            "debarment_details": details,
        },
        {
            "source": "SR",
            "year": 2022,
            "circular_no": "010-2022",
            "letter_date": "15/05/2022",
            "subject": "Debarment of M/s. Legacy Works",
            "pdf_url": "http://10.185.80.93/circulars/010-2022.pdf",
            "local_text": "circular_texts/SR_010-2022.txt",
            "tags": ["debarment"],
            "debarred_firm": "Legacy Works",
            "debarment_details": d2,
        },
    ]
    (common / "policy_circulars.json").write_text(json.dumps({"circulars": circs}), encoding="utf-8")
    out = "\n".join(
        policy_circulars._check_policy_circulars(
            tdir,
            nit_text="",
            fin_text="| SISTER POLYMERS-PUNE / (L1) / [99999999] | 100 |\n| LEGACY WORKS-DELHI / (L2) / [88888888] | 120 |",
            tech_md="",
            tc_text="",
            today=date(2026, 12, 29),
        )
    )
    assert "POSSIBLE MATCH" in out
    assert "allied firm" in out
    assert "ABCDE1234F" in out
    assert "ACTIVE till 2027-01-09" in out
    assert "*(Expired)*" in out and "EXPIRED 2024-05-15" in out


def test_select_circulars_for_fetch_scopes() -> None:
    circs = [
        {"source": "SR", "year": 2023, "tags": ["debarment"], "pdf_url": "http://x/1.pdf"},
        {"source": "RB", "year": 2025, "tags": ["mii"], "pdf_url": "http://x/2.pdf"},
        {"source": "SR", "year": 2022, "tags": ["mii"], "pdf_url": "http://x/3.pdf"},
        {"source": "SR", "year": 2025, "tags": ["pvc"], "pdf_url": "http://x/4.pdf"},
    ]
    assert len(policy_circulars._select_circulars_for_fetch(circs, "debarment")) == 1
    assert len(policy_circulars._select_circulars_for_fetch(circs, "priority")) == 3
    assert len(policy_circulars._select_circulars_for_fetch(circs, "all")) == 4


def test_parse_rb_banning_html() -> None:
    html_sample = """
    <table>
      <tr><td>Letter No.</td><td>Subject</td><td>Date</td></tr>
      <tr>
        <td>2026/CE-I/CBL/05/ M/s Ecologies India Private Limited-Gurugram</td>
        <td>Banning of business dealings with M/s Ecologies India Private Limited-Gurugram for 2 years</td>
        <td>07.09.2026</td>
        <td><a href="/railwayboard/uploads/directorate/civil_engg/2026/eco.pdf">PDF</a></td>
      </tr>
      <tr>
        <td>2024/CE-I/CBL/12/M/s A&amp;P Enterpsises</td>
        <td>Banning of businees dealings with M/s A &amp; P Enterprises, Pandu, Sadilapur</td>
        <td>11.02.2026</td>
        <td><a href="/railwayboard/uploads/directorate/civil_engg/2026/ap.pdf">PDF</a></td>
      </tr>
    </table>
    """
    items = policy_circulars.parse_rb_banning_html(html_sample)
    assert len(items) == 2
    assert items[0]["source"] == "RB_BAN"
    assert items[0]["tags"] == ["debarment"]
    assert "Ecologies India" in items[0]["debarred_firm"]
    assert items[1]["debarred_firm"] == "A & P Enterprises"
    assert items[1]["year"] == 2026


def test_write_policy_circulars_index(tmp_path: Path) -> None:
    payload = {
        "updated_at": "2026-12-29T10:00:00+00:00",
        "circulars": [
            {
                "source": "RB_BAN",
                "year": 2026,
                "circular_no": "2026/CE-I/CBL/05",
                "letter_date": "07.09.2026",
                "subject": "Banning of M/s Eco Ltd",
                "pdf_url": "https://example.com/eco.pdf",
                "local_pdf": "circular_pdfs/eco.pdf",
                "local_text": "circular_texts/eco.txt",
                "extract_method": "pymupdf",
                "tags": ["debarment"],
                "debarred_firm": "Eco Ltd",
                "debarment_details": {"period_to": "2028-02-06"},
            },
            {
                "source": "RB",
                "year": 2026,
                "circular_no": "2025/RS(G)/779/14",
                "letter_date": "27.02.2026",
                "subject": "Fixed Delivery Period Mechanism",
                "pdf_url": "https://example.com/fdp.pdf",
                "tags": ["fixed_dp"],
            },
            {
                "source": "SR",
                "year": 2026,
                "circular_no": "015-2026",
                "letter_date": "10/03/2026",
                "subject": "FDP Mechanism on SR",
                "pdf_url": "http://10.185.80.93/circulars/015-2026.pdf",
                "tags": ["fixed_dp"],
            },
        ],
    }
    (tmp_path / "policy_circulars.json").write_text(json.dumps(payload), encoding="utf-8")
    md_p, html_p = policy_circulars.write_policy_circulars_index(tmp_path, today=date(2026, 12, 29))
    assert md_p.is_file() and html_p.is_file()
    md = md_p.read_text(encoding="utf-8")
    assert "## 1. Debarment & Banning Orders" in md
    assert "## 2. Railway Board Apex Procurement Policy Circulars" in md
    assert "## 3. Southern Railway Stores Policy Circulars" in md
    assert "**ACTIVE** till `2028-02-06`" in md
    assert "circular_texts/eco.txt" in md


def test_download_and_extract_checkpoints_on_interrupt(tmp_path: Path, monkeypatch) -> None:
    circs = [
        {"source": "RB", "year": 2026, "circular_no": "C1", "letter_date": "01.01.2026", "subject": "PVC", "pdf_url": "https://x/1.pdf", "tags": ["pvc"]},
        {"source": "RB", "year": 2026, "circular_no": "C2", "letter_date": "02.01.2026", "subject": "MII", "pdf_url": "https://x/2.pdf", "tags": ["mii"]},
    ]
    (tmp_path / "policy_circulars.json").write_text(json.dumps({"circulars": circs}), encoding="utf-8")

    # Pre-seed PDFs so no network is touched
    pdf_dir = tmp_path / "circular_pdfs"
    pdf_dir.mkdir()
    for c in circs:
        p = pdf_dir / f"{policy_circulars._circular_cache_stem(c)}.pdf"
        p.write_bytes(b"%PDF-1.4 " + b"0" * 300)

    calls = 0

    def _fake_extract(pdf_path: Path, max_pages: int = 12) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return "Sample extracted text", "pymupdf"

    monkeypatch.setattr(policy_circulars, "extract_circular_pdf_text", _fake_extract)
    stats = policy_circulars.download_and_extract_circular_pdfs(tmp_path, scope="all")
    assert stats["interrupted"] is True
    assert stats["extracted"] == 1
    saved = json.loads((tmp_path / "policy_circulars.json").read_text(encoding="utf-8"))
    assert saved["pdfs_indexed"] == 1
    assert saved["circulars"][0]["local_text"].endswith(".txt")
    assert "local_text" not in saved["circulars"][1]


def test_scan_tcm_minutes_folder_incremental(tmp_path: Path) -> None:
    import pymupdf

    from tender_audit.draft_tcm import scan_tcm_minutes_folder

    tcm_dir = tmp_path / "box"
    tcm_dir.mkdir()
    out_dir = tmp_path / "common"
    pdf_path = tcm_dir / "sample_tcm.pdf"
    doc = pymupdf.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), "TC Minutes covering Price Variation Clause and ref 2025/RS(G)/779/14 FDP Mechanism.")
    doc.save(pdf_path)
    doc.close()

    md_p, html_p, st1 = scan_tcm_minutes_folder(tcm_dir, out_dir=out_dir)
    assert md_p.is_file() and html_p.is_file()
    assert st1 == {"total": 1, "new": 1, "skipped": 0, "scanned": 0, "errors": 0}
    md = md_p.read_text(encoding="utf-8")
    assert "2025/RS(G)/779/14" in md
    assert "pvc" in md

    _, _, st2 = scan_tcm_minutes_folder(tcm_dir, out_dir=out_dir)
    assert st2 == {"total": 1, "new": 0, "skipped": 1, "scanned": 0, "errors": 0}
