"""Offline unittest suite for tender_audit.ireps_po."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tender_audit import ireps_po  # noqa: E402


class _FakeResp:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestIrepsPo(unittest.TestCase):
    def test_normalize_rly_code(self) -> None:
        self.assertEqual(ireps_po.normalize_rly_code("SR"), "06")
        self.assertEqual(ireps_po.normalize_rly_code("Southern Railway"), "06")
        self.assertEqual(ireps_po.normalize_rly_code("6"), "06")
        self.assertEqual(ireps_po.normalize_rly_code("NER"), "04")
        self.assertEqual(ireps_po.normalize_rly_code("SCR"), "07")
        self.assertIsNone(ireps_po.normalize_rly_code("UNKNOWN_RLY"))

    def test_build_url_preserves_leading_zeros(self) -> None:
        url = ireps_po.build_po_pdf_url("03265469202523", 2026, "06")
        self.assertEqual(url, "https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO/2026/06/03265469202523.pdf")

    def test_extract_po_year_formats(self) -> None:
        self.assertEqual(ireps_po.extract_po_year("28-JUN-26"), [2026])
        self.assertEqual(ireps_po.extract_po_year("06.10.2026"), [2026])
        self.assertEqual(ireps_po.extract_po_year("2026-08-14"), [2026])
        self.assertEqual(ireps_po.extract_po_year(po_no="03265469202523"), [2026, 2027])

    def test_download_cache_hit_and_validation(self) -> None:
        fake_pdf = b"%PDF-1.4\n" + b"0" * 1500
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("urllib.request.urlopen", return_value=_FakeResp(fake_pdf)) as m_open:
                res1 = ireps_po.download_po_pdf("03265469202523", cache_dir=tmp, year=2026, rly_code="SR")
                self.assertEqual(res1["status"], "downloaded")
                self.assertEqual(res1["rly_code"], "06")
                self.assertEqual(m_open.call_count, 1)

                res2 = ireps_po.download_po_pdf("03265469202523", cache_dir=tmp, year=2026, rly_code="SR")
                self.assertEqual(res2["status"], "cached")
                self.assertEqual(m_open.call_count, 1)

    def test_rejects_html_and_handles_404_fallback(self) -> None:
        fake_pdf = b"%PDF-1.4\n" + b"1" * 1500
        calls: list[str] = []

        def _fake_open(req: object, timeout: float = 20.0) -> _FakeResp:
            url = getattr(req, "full_url", str(req))
            calls.append(url)
            if "/2026/" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
            if "/2025/" in url:
                return _FakeResp(b"<html><body>Error</body></html>")
            return _FakeResp(fake_pdf)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("urllib.request.urlopen", side_effect=_fake_open):
                res = ireps_po.download_po_pdf("03265469202523", cache_dir=tmp, year=2026, rly_code="SR")
            self.assertEqual(res["status"], "downloaded")
            self.assertEqual(res["year"], 2027)
            self.assertEqual(len(calls), 3)

    def test_parse_po_pdf_text(self) -> None:
        sample = (
            "P.O.No.: 26265053102754 dated 14-AUG-26\n"
            "Tender No.26265053A opened on 08/06/26\n"
            "Total Order Value: Rs.2,70,86,648.42\n"
            "Item Qty : 278916 Nos.\n"
            "Basic Rate: Rs. 82.30\n"
            "Freight: NIL\n"
            "GST @ 18 %\n"
        )
        parsed = ireps_po.parse_po_pdf_text(sample)
        self.assertEqual(parsed["po_no"], "26265053102754")
        self.assertEqual(parsed["tender_no"], "26265053A")
        self.assertEqual(parsed["tender_open_date"], "08/06/2026")
        self.assertEqual(parsed["basic_rate"], 82.30)
        self.assertEqual(parsed["freight"], 0.0)
        self.assertEqual(parsed["gst_pct"], 18.0)
        self.assertAlmostEqual(parsed["all_in_rate"], 97.114, places=3)


if __name__ == "__main__":
    unittest.main()
