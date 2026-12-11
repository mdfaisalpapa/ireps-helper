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

    def test_build_ma_pdf_url(self) -> None:
        self.assertEqual(
            ireps_po.build_ma_pdf_url("06220007203074", "005106", 2022, "06"),
            "https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074_005106.pdf",
        )
        self.assertEqual(
            ireps_po.build_ma_pdf_url("06220007203074", "5106", 2022, "6"),
            "https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074_005106.pdf",
        )
        self.assertEqual(
            ireps_po.build_ma_pdf_url("06220007203074", "06220007203074_000265", 2022, "06"),
            "https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074_000265.pdf",
        )

    def test_download_ma_pdf_with_ocr_fallback_and_cache(self) -> None:
        fake_ma_pdf = b"%PDF-1.4\n" + b"2" * 1500
        ocr_sample = (
            "MODIFICATION ADVICE\n"
            "M.A.No: 005106 dated 09/11/22 [P.O.No. 06220007203074 dt. 21/10/22]\n"
            "001 | Remarks : Place of Inspection | Amended as At Manufacturer Premises\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch("urllib.request.urlopen", return_value=_FakeResp(fake_ma_pdf)) as m_open,
                mock.patch("tender_audit.ireps_po.extract_pdf_text_with_ocr", return_value=(ocr_sample, "tesseract")) as m_ocr,
            ):
                res1 = ireps_po.download_ma_pdf("06220007203074", "005106", cache_dir=tmp, year=2022, rly_code="SR")
                self.assertEqual(res1["status"], "downloaded")
                self.assertEqual(res1["ma_id"], "005106")
                self.assertEqual(res1["ocr_method"], "tesseract")
                self.assertEqual(res1["parsed"]["po_no"], "06220007203074")
                self.assertEqual(len(res1["parsed"]["amendments"]), 1)
                self.assertEqual(m_open.call_count, 1)
                self.assertEqual(m_ocr.call_count, 1)

                # Second call uses cached PDF + cached .txt without re-fetching or re-running OCR
                res2 = ireps_po.download_ma_pdf("06220007203074", "005106", cache_dir=tmp, year=2022, rly_code="SR")
                self.assertEqual(res2["status"], "cached")
                self.assertEqual(res2["ocr_method"], "tesseract")
                self.assertEqual(m_open.call_count, 1)
                self.assertEqual(m_ocr.call_count, 1)

    def test_extract_pdf_text_with_ocr_fallback_path(self) -> None:
        import pymupdf

        with tempfile.TemporaryDirectory() as tmp:
            blank_pdf = Path(tmp) / "raster_ma.pdf"
            doc = pymupdf.open()
            doc.new_page(width=200, height=200)
            doc.save(blank_pdf)
            doc.close()

            with (
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": None}),
                mock.patch("pytesseract.image_to_string", return_value="M.A.No: 005106 dated 09/11/22"),
            ):
                txt, method = ireps_po.extract_pdf_text_with_ocr(blank_pdf)
            self.assertEqual(method, "tesseract")
            self.assertIn("005106", txt)

    def test_parse_poview_html(self) -> None:
        html = (
            "<html><head><title>View P.O. and Amendments</title></head><body>"
            "<a href='/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074.pdf'>P.O. No. 06220007203074 dt. 21-OCT-22</a>"
            "<a href='/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074_005106.pdf'>M.A. No. 06220007203074_005106 dt. 09-NOV-22</a>"
            "<a href='/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074_003114.pdf'>M.A. No. 06220007203074_003114 dt. 05-JUN-25</a>"
            "</body></html>"
        )
        pv = ireps_po.parse_poview_html(html)
        self.assertEqual(pv["po_no"], "06220007203074")
        self.assertEqual(pv["po_date"], "21-OCT-22")
        self.assertEqual(pv["year"], 2022)
        self.assertEqual(pv["rly_code"], "06")
        self.assertEqual(
            pv["po_url"],
            "https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074.pdf",
        )
        self.assertEqual(len(pv["mas"]), 2)
        self.assertEqual(pv["mas"][0]["ma_id"], "005106")
        self.assertEqual(pv["mas"][0]["ma_date"], "09-NOV-22")
        self.assertEqual(pv["mas"][1]["ma_id"], "003114")
        self.assertEqual(pv["mas"][1]["ma_date"], "05-JUN-25")

    def test_cli_fetch_po_ma_and_poview(self) -> None:
        from typer.testing import CliRunner
        from tender_audit.cli import app

        runner = CliRunner()
        fake_pdf = b"%PDF-1.4\n" + b"3" * 1500
        poview_html = (
            "<a href='/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074.pdf'>P.O. No. 06220007203074 dt. 21-OCT-22</a>"
            "<a href='/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074_005106.pdf'>M.A. No. 06220007203074_005106 dt. 09-NOV-22</a>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pv_file = Path(tmp) / "poview.html"
            pv_file.write_text(poview_html, encoding="utf-8")
            with (
                mock.patch("urllib.request.urlopen", side_effect=lambda *a, **kw: _FakeResp(fake_pdf)),
                mock.patch("tender_audit.ireps_po.extract_pdf_text_with_ocr", return_value=("M.A.No: 005106", "tesseract")),
            ):
                res_pv = runner.invoke(app, ["fetch-po", "--poview", str(pv_file), "--out", tmp])
                self.assertEqual(res_pv.exit_code, 0, res_pv.output)
                self.assertIn("PO", res_pv.output)
                self.assertIn("MA", res_pv.output)

                res_ma = runner.invoke(app, ["fetch-po", "06220007203074", "--ma", "005106", "--year", "2022", "--rly", "SR", "--out", tmp])
                self.assertEqual(res_ma.exit_code, 0, res_ma.output)
                self.assertIn("CACHED", res_ma.output)

    def test_eoffice_rate_justification_resolves_poview_and_ma(self) -> None:
        from tender_audit import checks_eoffice

        fake_pdf = b"%PDF-1.4\n" + b"4" * 1500
        poview_html = (
            "<a href='/ireps/etender/pdfdocs/MMIS/PO/2026/04/26265053102754.pdf'>P.O. No. 26265053102754 dt. 14-AUG-26</a>"
            "<a href='/ireps/etender/pdfdocs/MMIS/PO/2026/04/26265053102754_000112.pdf'>M.A. No. 26265053102754_000112 dt. 16-SEP-26</a>"
        )
        po_pdf_txt = (
            "P.O.No.: 26265053102754 dated 14-AUG-26\n"
            "Total Order Value: Rs. 2,70,86,648.42\nItem Qty: 278916 Nos.\n"
            "Basic Rate: Rs. 82.30\nGST @ 18%\nPVC: APPLICABLE\nFOR Destination\nInspection agency: RITES\n"
            "PL No: 60110089"
        )
        ma_pdf_txt = "M.A.No: 000112 dated 16/09/26\n001 Basic Rate amended to Rs. 88.81"

        def _fake_urlopen(req, timeout=20.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "poview" in url.lower():
                return _FakeResp(poview_html.encode("utf-8"))
            return _FakeResp(fake_pdf)

        def _fake_ocr(pdf_path, max_pages=5):
            if "_000112" in str(pdf_path):
                return ma_pdf_txt, "pymupdf"
            return po_pdf_txt, "pymupdf"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eo_text = (
                "E\t7503174/2026/o/ocmm/hq/per\tNER REFERENCE PO MA DETAILS "
                "https://www.ireps.gov.in/ireps/etender/poview?po=26265053102754\t03/12/26 05:38 PM\t2610-2617\n"
            )
            fin_text = (
                "| 101 / (L1) / [1001] | 1000 | Basic Rate- Rs.75.00, Uncond. Discount- 0.0%, "
                "Packing Charges- Rs.0.00, Forwarding- Rs.0.00 Freight- Rs.0.00, GST- Extra 18.0% | 88.50 | 88,500.00 |\n"
            )
            nit_text = "PL No: 60110089 Price Variation Clause is applicable"
            with (
                mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen),
                mock.patch("tender_audit.ireps_po.extract_pdf_text_with_ocr", side_effect=_fake_ocr),
            ):
                out_lines = checks_eoffice._build_rate_justification_section(
                    root, fin_text, nit_text, eo_text
                )
            joined = "\n".join(out_lines)
            self.assertIn("NER REFERENCE PO MA DETAILS", joined)
            self.assertNotIn("PVC=?", joined)

    def test_rate_justification_rechecks_cached_entry_and_parses_ma_and_vp(self) -> None:
        import json
        from tender_audit import checks_eoffice

        fake_pdf = b"%PDF-1.4\n" + b"5" * 1500
        po_pdf_txt = (
            "P.O.No.: 03265394203357 dated 02-AUG-26\n"
            "Basic Rate: Rs. 35.40\nGST @ 18%\nPVC: APPLICABLE\nFOR Destination\nInspection agency: RITES\n"
            "Item Qty: 73620 Nos.\nPL No: 6009N032"
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext_dir = root / "_extracted"
            ext_dir.mkdir(parents=True)
            cache_data = {
                "2610-2617": "M.A.No: 003513 dated 16/09/26\n001 Basic Rate amended to Rs. 88.81\nNew PVC applicable",
                "2564-2564": "VENDOR PERFORMANCE\n03265394203357 35.40 | 001 | 38209 - 23.09.27",
            }
            (ext_dir / "zonal_pos_cache.json").write_text(json.dumps(cache_data), encoding="utf-8")
            eo_text = (
                "E\t7503174/2026/o/ocmm/hq/per\tNER REFERENCE PO MA DETAILS\t03/12/26 05:38 PM\t2610-2617\n"
                "E\t7418120/2026/o/ocmm/hq/per\tSR PO 03357 DETAILS\t11/11/26 05:02 PM\t2564-2564\n"
            )
            fin_text = (
                "| 101 / (L1) / [1001] | 1000 | Basic Rate- Rs.75.00, Uncond. Discount- 0.0%, "
                "Packing Charges- Rs.0.00, Forwarding- Rs.0.00 Freight- Rs.0.00, GST- Extra 18.0% | 88.50 | 88,500.00 |\n"
            )
            nit_text = "PL No: 6009N032 Price Variation Clause is applicable"
            with (
                mock.patch("urllib.request.urlopen", return_value=_FakeResp(fake_pdf)),
                mock.patch("tender_audit.ireps_po.extract_pdf_text_with_ocr", return_value=(po_pdf_txt, "pymupdf")),
            ):
                out_lines = checks_eoffice._build_rate_justification_section(
                    root, fin_text, nit_text, eo_text
                )
            joined = "\n".join(out_lines)
            self.assertIn("NER REFERENCE PO MA DETAILS", joined)
            self.assertIn("SR PO 03357 DETAILS", joined)
            self.assertNotIn("PVC=?", joined)
            self.assertIn("Rs.35", joined)

    def test_mismatched_thickness_and_drawing_marked_non_comparable(self) -> None:
        import json
        from tender_audit import checks_eoffice

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext_dir = root / "_extracted"
            ext_dir.mkdir(parents=True)
            cache_data = {
                "2564-2564": (
                    "VENDOR PERFORMANCE\n"
                    "SR 03265394203357 dated 02-AUG-26 6009N032 35.40 | 001 | 38209 - 23.09.27\n"
                    "6.2mm thick Composite Grooved Rubber Sole Plates to RDSO Drg.No.T-8327 "
                    "SPEC: T-55-2025 PVC: APPLICABLE FOR Destination Inspection agency: RITES"
                )
            }
            (ext_dir / "zonal_pos_cache.json").write_text(json.dumps(cache_data), encoding="utf-8")
            eo_text = "E\t7418120/2026/o/ocmm/hq/per\tSR PO 03357 DETAILS\t11/11/26 05:02 PM\t2564-2564\n"
            fin_text = (
                "| 101 / (L1) / [1001] | 1000 | Basic Rate- Rs.75.00, Uncond. Discount- 0.0%, "
                "Packing Charges- Rs.0.00, Forwarding- Rs.0.00 Freight- Rs.0.00, GST- Extra 18.0% | 88.50 | 88,500.00 |\n"
            )
            nit_text = (
                "PL No: 6009N032 10mm thick Composite Grooved Rubber Sole Plate to RDSO Drg.No.T-8747 "
                "SPEC: T-55-2025 Price Variation Clause is applicable"
            )
            out_lines = checks_eoffice._build_rate_justification_section(root, fin_text, nit_text, eo_text)
            joined = "\n".join(out_lines)
            self.assertIn("⚠️ SR PO 03357 DETAILS", joined)
            self.assertIn("Diff Item/Spec", joined)
            self.assertNotIn("Rate Reasonableness & Quantity Scale Inference", joined)


if __name__ == "__main__":
    unittest.main()
