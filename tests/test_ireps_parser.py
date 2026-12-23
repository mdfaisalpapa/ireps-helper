"""Tests for typed IREPS models and HTML-first ireps_parser."""

from __future__ import annotations

import json
from pathlib import Path

from tender_audit.ireps_parser import parse_ireps_folder, write_parsed_ireps
from tender_audit.models import (
    BrandDeclaration,
    DigitalCertificate,
    FinancialQuote,
    ParsedIreps,
)


def test_parsed_ireps_roundtrip() -> None:
    orig = ParsedIreps(
        schema_version=1,
        tender_dir="/tmp/t1",
        fin_source="ireps_fin_tabulation.html",
        tech_source="ireps_tech_tabulation.html",
        is_group_tender=False,
        financial_quotes=[
            FinancialQuote(
                bid_id="20924366",
                bidder_name="ADINATH INDUSTRIES-DELHI",
                rank="L1",
                qty=100.0,
                basic_rate=10.5,
                discount_pct=0.0,
                packing=0.0,
                forwarding=0.0,
                freight=0.0,
                gst_pct=18.0,
                tur=12.39,
                group_value=None,
                is_group=False,
            )
        ],
        brand_declarations=[
            BrandDeclaration(
                bid_id="20924366",
                bidder_name="ADINATH INDUSTRIES-DELHI",
                item_code="60110569022",
                item_type="Goods",
                brand="Self",
            )
        ],
        digital_certificates=[
            DigitalCertificate(
                bidder_name="ADINATH INDUSTRIES-DELHI",
                vendor_code="1015620",
                user_details="Name: GAURAV JAIN",
                serial_number="BBF67A18",
                issuer="CN=XtraTrust",
                expiry_date="May 26, 2029",
            )
        ],
    )
    restored = ParsedIreps.from_dict(orig.to_dict())
    assert restored == orig


def test_checks_consume_parsed_ireps_directly(tmp_path: Path) -> None:
    from tender_audit.checks_bidder_docs import _check_financial_tabulation
    from tender_audit.checks_ireps import _check_brand_offered

    parsed = ParsedIreps(
        is_group_tender=False,
        financial_quotes=[
            FinancialQuote(
                bid_id="20924366",
                bidder_name="ADINATH INDUSTRIES-DELHI",
                rank="L1",
                qty=100.0,
                basic_rate=10.5,
                freight=0.0,
                gst_pct=18.0,
                tur=12.39,
                is_group=False,
            )
        ],
        brand_declarations=[
            BrandDeclaration(
                bid_id="20924366",
                bidder_name="ADINATH INDUSTRIES-DELHI",
                item_code="60110569022",
                item_type="Goods",
                brand="Self",
            ),
            BrandDeclaration(
                bid_id="20924366",
                bidder_name="ADINATH INDUSTRIES-DELHI",
                item_code="6528SER1",
                item_type="Service",
                brand="",
            ),
        ],
    )
    brand_lines = _check_brand_offered("", "", parsed_ireps=parsed)
    assert any("All `1` bidders declared Make/Brand" in ln and "excluded `1` Service" in ln for ln in brand_lines)

    fin_lines = _check_financial_tabulation(tmp_path, "", "", "", parsed_ireps=parsed)
    assert any("20924366" in ln and "12.39" in ln for ln in fin_lines)


def test_dsc_br_ip_extraction_and_allied_check(tmp_path: Path) -> None:
    from tender_audit.checks_ireps import _check_allied_sister_concerns

    (tmp_path / "ireps_tech_tabulation.html").write_text(
        """
        <table>
          <tr><th>Bidder Name</th><th>User Details</th><th>Certificate Details</th><th>Issuer</th><th>Expiry</th></tr>
          <tr>
            <td>FIRM ALPHA-DELHI (101)<br>122.160.197.160<br>30/10/2026 13:14:30</td>
            <td>Name: A , Email:shared@example.com , Cell No:919821898540</td>
            <td>SERIAl NUMBER= AAA111,CN=A</td>
            <td>eMudhra</td>
            <td>2027</td>
          </tr>
          <tr>
            <td>FIRM BETA-DELHI (202)<br>122.160.197.160<br>30/10/2026 13:20:00</td>
            <td>Name: B , Email:shared@example.com , Cell No:919821898540</td>
            <td>SERIAl NUMBER= BBB222,CN=B</td>
            <td>eMudhra</td>
            <td>2027</td>
          </tr>
        </table>
        """,
        encoding="utf-8",
    )
    parsed = parse_ireps_folder(tmp_path)
    assert len(parsed.digital_certificates) == 2
    assert parsed.digital_certificates[0].bid_ip == "122.160.197.160"
    res = _check_allied_sister_concerns(tmp_path, "", parsed_ireps=parsed)
    assert res["ip_bidders"] == 2
    kinds = {f["kind"] for f in res["flags"]}
    assert {"Shared Bid IP", "Shared Email", "Shared Phone"} <= kinds


def test_extract_pdf_cached_honors_ocr_done_marker(tmp_path: Path) -> None:
    from tender_audit.checks_common import _OCR_DONE_MARKER, _extract_pdf_cached

    cache_dir = tmp_path / "_extracted_bidder"
    cache_dir.mkdir()
    fake_pdf = tmp_path / "missing_doc.pdf"
    cached_md = cache_dir / "20924101_missing_doc.md"
    cached_md.write_text(f"<!-- Page 1 -->\nSignature Not Verified\n{_OCR_DONE_MARKER}\n", encoding="utf-8")

    out = _extract_pdf_cached(fake_pdf, cache_dir, "20924101")
    assert _OCR_DONE_MARKER in out


def test_parse_standard_and_group_financial_html(tmp_path: Path) -> None:
    std_dir = tmp_path / "std"
    std_dir.mkdir()
    (std_dir / "ireps_fin_tabulation.html").write_text(
        """
        <table>
          <tr><th>Bid ID</th><th>Rank</th><th>Qty</th><th>Basic Rate</th><th>Uncond. Discount</th><th>Packing Charges</th><th>Forwarding</th><th>Freight</th><th>GST</th><th>TUR</th></tr>
          <tr><td>ACME CORP [111111]</td><td>L1</td><td>50</td><td>100.00</td><td>5</td><td>0</td><td>0</td><td>2.5</td><td>18</td><td>115.05</td></tr>
        </table>
        """,
        encoding="utf-8",
    )
    std_parsed = parse_ireps_folder(std_dir)
    assert std_parsed.is_group_tender is False
    assert len(std_parsed.financial_quotes) == 1
    q = std_parsed.financial_quotes[0]
    assert q.bid_id == "111111"
    assert q.rank == "L1"
    assert q.basic_rate == 100.0
    assert q.tur == 115.05

    grp_dir = tmp_path / "grp"
    grp_dir.mkdir()
    (grp_dir / "ireps_fin_tabulation.html").write_text(
        """
        <table>
          <tr><th>Bid ID</th><th>Rank</th><th>All Inclusive Value (Group)</th></tr>
          <tr><td>HYT ENGINEERING [21066090]</td><td>L1</td><td>205854714.54</td></tr>
        </table>
        """,
        encoding="utf-8",
    )
    grp_parsed = parse_ireps_folder(grp_dir)
    assert grp_parsed.is_group_tender is True
    assert len(grp_parsed.financial_quotes) == 1
    gq = grp_parsed.financial_quotes[0]
    assert gq.is_group is True
    assert gq.group_value == 205854714.54

    hdr_dir = tmp_path / "grp_hdr"
    hdr_dir.mkdir()
    (hdr_dir / "ireps_fin_tabulation.html").write_text(
        """
        <table>
          <tr><td>Evaluation Criteria</td><td>Group Wise</td></tr>
          <tr><td>HYT ENGINEERING CO-PUNE</td><td>Bid ID/ Date/Time- [21066090]/ 01/12/2026 12:27 Hrs</td><td>Rank</td></tr>
          <tr><td>All Inclusive Value (Group) ( Rs.) 102927357.27</td><td>(L1)</td></tr>
          <tr><td>SSE/CnW/ED, SR (1.00)</td><td>1.00</td><td>Basic Rate- Rs.100.00</td></tr>
          <tr><td>VIVENTE GLOBAL-CHENNAI</td><td>Bid ID/ Date/Time- [21065612]/ 01/12/2026 11:23 Hrs</td><td>Rank</td></tr>
          <tr><td>All Inclusive Value (Group) ( Rs.) 2793110834.58</td><td>(L2)</td></tr>
        </table>
        """,
        encoding="utf-8",
    )
    hdr_parsed = parse_ireps_folder(hdr_dir)
    assert hdr_parsed.is_group_tender is True
    assert len(hdr_parsed.financial_quotes) == 2
    assert {q.bid_id for q in hdr_parsed.financial_quotes} == {"21066090", "21065612"}
    hq = hdr_parsed.financial_quotes[0]
    assert hq.bid_id == "21066090"
    assert hq.bidder_name == "HYT ENGINEERING CO-PUNE"
    assert hq.rank == "L1"
    assert hq.group_value == 102927357.27


def test_parse_brand_goods_vs_service_and_dsc_html(tmp_path: Path) -> None:
    (tmp_path / "ireps_tech_tabulation.html").write_text(
        """
        <table>
          <tr><td>Item101 (Goods) Make/Brand</td></tr>
          <tr><td><table><tr><td>HYT [21066090]</td><td>OEM</td></tr></table></td></tr>
          <tr><td>Item202 (Service) Make/Brand</td></tr>
          <tr><td><table><tr><td>HYT [21066090]</td><td>Self</td></tr></table></td></tr>
        </table>
        <table>
          <tr><th>Bidder's Name</th><th>Bidder User Details</th><th>Certificate Details</th><th>Issuer Details</th><th>Expiry Date</th></tr>
          <tr><td>HYT [21066090] (55511) 1.2.3.4</td><td>Name: A</td><td>SERIAl NUMBER= ABC123,CN=A</td><td>CN=CA</td><td>Jun 30, 2028</td></tr>
        </table>
        """,
        encoding="utf-8",
    )
    parsed = parse_ireps_folder(tmp_path)
    assert len(parsed.brand_declarations) == 2
    assert parsed.brand_declarations[0].item_type == "Goods"
    assert parsed.brand_declarations[0].brand == "OEM"
    assert parsed.brand_declarations[1].item_type == "Service"
    assert parsed.brand_declarations[1].brand == "Self"
    assert len(parsed.digital_certificates) == 1
    assert parsed.digital_certificates[0].serial_number == "ABC123"


def test_markdown_fallback_and_write_parsed_ireps(tmp_path: Path) -> None:
    (tmp_path / "ireps_fin_tabulation.md").write_text(
        "| Bid ID | Rank | Basic Rate | TUR |\n"
        "|---|---|---|---|\n"
        "| TEST FIRM [998877] | L1 | 250.0 | 295.0 |\n",
        encoding="utf-8",
    )
    out_path = write_parsed_ireps(tmp_path)
    assert out_path == (tmp_path / "_parsed_ireps.json").resolve()
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["fin_source"] == "ireps_fin_tabulation.md"
    assert len(data["financial_quotes"]) == 1
    assert data["financial_quotes"][0]["bid_id"] == "998877"


def test_extract_pdf_cached_reuses_alt_cache_dirs(tmp_path: Path) -> None:
    from tender_audit.checks_common import _OCR_DONE_MARKER, _extract_pdf_cached

    primary = tmp_path / "_extracted_bidder"
    alt = tmp_path / "_extracted_alt"
    alt.mkdir()
    fake_pdf = tmp_path / "missing_alt.pdf"
    (alt / "20924102_missing_alt.md").write_text(
        f"<!-- Page 1 -->\nCached from alt\n{_OCR_DONE_MARKER}\n",
        encoding="utf-8",
    )

    out = _extract_pdf_cached(fake_pdf, primary, "20924102", alt_cache_dirs=(alt,))
    assert "Cached from alt" in out
    assert _OCR_DONE_MARKER in out


def test_extract_pdf_cached_reports_on_progress(tmp_path: Path, monkeypatch) -> None:
    import pymupdf
    import tender_audit.checks_common as cc

    pdf_path = tmp_path / "scan5.pdf"
    doc = pymupdf.open()
    for _ in range(5):
        doc.new_page(width=100, height=100)
    doc.save(pdf_path)
    doc.close()

    monkeypatch.setattr(cc.pytesseract, "image_to_string", lambda _img: "OCR page text")
    events: list[str] = []
    out = cc._extract_pdf_cached(pdf_path, tmp_path / "_extracted", "20924103", on_progress=events.append)
    assert cc._OCR_DONE_MARKER in out
    assert any("OCR scan5.pdf (5/5 scanned pages" in e for e in events)


def test_build_eligibility_subcriteria_section_uses_passed_elig_res(tmp_path: Path, monkeypatch) -> None:
    import tender_audit.checks as checks
    import tender_audit.checks_common as cc

    def _boom(*_a, **_kw):
        raise AssertionError("_evaluate_special_eligibility should not be called when elig_res is provided")

    monkeypatch.setattr(cc, "_evaluate_special_eligibility", _boom)
    out = checks._build_eligibility_subcriteria_section(
        tmp_path,
        "",
        "",
        elig_res={"clauses": [], "bidders": [], "matrix": []},
    )
    assert isinstance(out, list)


def test_extract_pdf_cached_invalidates_stale_mtime(tmp_path: Path, monkeypatch) -> None:
    import os

    import pymupdf
    import tender_audit.checks_common as cc

    cache_dir = tmp_path / "_extracted_bidder"
    cache_dir.mkdir()
    pdf_path = tmp_path / "stale.pdf"
    doc = pymupdf.open()
    doc.new_page(width=100, height=100)
    doc.save(pdf_path)
    doc.close()

    cached = cache_dir / "20924104_stale.md"
    cached.write_text(f"<!-- Page 1 -->\nOld cached text\n{cc._OCR_DONE_MARKER}\n", encoding="utf-8")
    os.utime(cached, (1000, 1000))
    os.utime(pdf_path, (2000, 2000))

    monkeypatch.setattr(cc.pytesseract, "image_to_string", lambda _img: "Fresh OCR text")
    out = cc._extract_pdf_cached(pdf_path, cache_dir, "20924104")
    assert "Fresh OCR text" in out
    assert "Old cached text" not in out
    assert cc._OCR_DONE_MARKER in out


def test_extract_pdf_cached_omits_marker_on_ocr_error(tmp_path: Path, monkeypatch) -> None:
    import threading

    import pymupdf
    import tender_audit.checks_common as cc

    cache_dir = tmp_path / "_extracted_bidder"
    pdf_path = tmp_path / "partial_fail.pdf"
    doc = pymupdf.open()
    doc.new_page(width=100, height=100)
    doc.new_page(width=100, height=100)
    doc.save(pdf_path)
    doc.close()

    lock = threading.Lock()
    calls = 0

    def _flaky_ocr(_img):
        nonlocal calls
        with lock:
            calls += 1
            if calls == 1:
                raise RuntimeError("tesseract failed")
        return "Page two text"

    monkeypatch.setattr(cc.pytesseract, "image_to_string", _flaky_ocr)
    out = cc._extract_pdf_cached(pdf_path, cache_dir, "20924105")
    assert "Page two text" in out
    assert cc._OCR_DONE_MARKER not in out
    cached_txt = (cache_dir / "20924105_partial_fail.md").read_text(encoding="utf-8")
    assert cc._OCR_DONE_MARKER not in cached_txt


def test_extract_pdf_cached_atomic_write_cleans_tmp_on_error(tmp_path: Path, monkeypatch) -> None:
    import os

    import pymupdf
    import pytest
    import tender_audit.checks_common as cc

    cache_dir = tmp_path / "_extracted_bidder"
    cache_dir.mkdir()
    pdf_path = tmp_path / "atomic.pdf"
    doc = pymupdf.open()
    doc.new_page(width=100, height=100)
    doc.save(pdf_path)
    doc.close()

    cached = cache_dir / "20924106_atomic.md"
    cached.write_text("Existing content", encoding="utf-8")
    os.utime(cached, (1000, 1000))
    os.utime(pdf_path, (2000, 2000))

    def _fail_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(cc.pytesseract, "image_to_string", lambda _img: "New OCR text")
    monkeypatch.setattr(cc.os, "replace", _fail_replace)
    with pytest.raises(OSError, match="disk full"):
        cc._extract_pdf_cached(pdf_path, cache_dir, "20924106")
    assert cached.read_text(encoding="utf-8") == "Existing content"
    assert list(cache_dir.glob("*.tmp")) == []


def test_extract_lc_doc_fields_and_parse_cert_date() -> None:
    from datetime import datetime

    from tender_audit.checks_bidder_docs import _extract_lc_doc_fields, _parse_lc_cert_date

    is_ded, pct, udin = _extract_lc_doc_fields("Local_Content_Decl.pdf", "Local content is 85% UDIN: 26123456ABCDEF1234")
    assert is_ded is True
    assert pct == 85
    assert udin == "26123456ABCDEF1234"

    is_ded2, pct2, _ = _extract_lc_doc_fields("general_note.pdf", "80%")
    assert is_ded2 is False
    assert pct2 is None

    assert _parse_lc_cert_date("Dated: 12.08.2026", line_anchored=True) == (datetime(2026, 8, 12), "12.08.2026")
    assert _parse_lc_cert_date("Ref Note Date-05-09-2026", line_anchored=True) == (None, "")
    assert _parse_lc_cert_date("Ref Note Date-05-09-2026", line_anchored=False) == (datetime(2026, 9, 5), "05-09-2026")
    assert _parse_lc_cert_date("Intro\nDated: this 15th day of August, 2026", line_anchored=True) == (datetime(2026, 8, 15), "15 Aug 2026")
    assert _parse_lc_cert_date("Dated: 32.13.2026", line_anchored=True) == (None, "32.13.2026")


def test_bidder_doc_corpus_reads_extracted_bidder(tmp_path: Path) -> None:
    from tender_audit.checks_common import _bidder_doc_corpus

    bdir = tmp_path / "bidder_docs" / "20999999"
    bdir.mkdir(parents=True)
    (bdir / "SampleDoc.pdf").write_bytes(b"%PDF-1.4")
    ext_bid = tmp_path / "_extracted_bidder"
    ext_bid.mkdir()
    (ext_bid / "20999999_SampleDoc.md").write_text("ISO 9001 valid certificate", encoding="utf-8")

    names, corpus = _bidder_doc_corpus(tmp_path, "20999999")
    assert names == ["SampleDoc.pdf"]
    assert "ISO 9001 valid certificate" in corpus
