"""Stdlib unittest regression suite for tender_audit.checks."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tender_audit import checks  # noqa: E402


class TestUnitHelpers(unittest.TestCase):
    def test_fmt_rate(self) -> None:
        self.assertEqual(checks._fmt_rate(90.565), "90.565")
        self.assertEqual(checks._fmt_rate(74.75), "74.75")
        self.assertEqual(checks._fmt_rate(0.9), "0.90")
        self.assertEqual(checks._fmt_rate(352820.0), "352,820")
        self.assertEqual(checks._fmt_rate(1234.5), "1,234.50")

    def test_is_standard_payment_terms(self) -> None:
        ok1, _ = checks._is_standard_payment_terms("100% payment against receipt and acceptance")
        ok2, _ = checks._is_standard_payment_terms("100% payment after receipt and acceptance")
        self.assertTrue(ok1)
        self.assertTrue(ok2)

    def test_extract_udin(self) -> None:
        self.assertEqual(checks._extract_udin("UDIN: 2627005ZZ8N45WLQ15"), "2627005ZZ8N45WLQ15")
        self.assertIsNone(checks._extract_udin("no udin here"))

    def test_firm_name_matches(self) -> None:
        self.assertTrue(checks._firm_name_matches("SURYA ALLOY INDUSTRIES LTD", "M/s Surya Alloy Industries Limited"))
        self.assertFalse(checks._firm_name_matches("ABC ENGINEERING", "XYZ POLYMERS"))

    def test_verify_udyam_qr_cached_cv2_missing_not_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            pdf_path = Path(tmp) / "dummy.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n")
            with mock.patch("tender_audit.checks_bidder_docs._decode_pdf_qr_url", return_value="__CV2_MISSING__"):
                res = checks._verify_udyam_qr_cached(pdf_path, cache_dir, "123456")
            self.assertEqual(res["status"], "cv2_missing")
            self.assertFalse((cache_dir / "123456_dummy.qr.json").exists())

    def test_pvc_updation_math(self) -> None:
        ok_tc = (
            "P1 = (82.30/100) X [20 + (46 X 28126/23783) + (14 X 105.9/107.3) + (10 X 153.2/149.9) + (10 X 105.2/111)] "
            "P1 = 0.8230 X 107.915 = 88.8141"
        )
        res_ok = checks._check_tcm_pvc_updation_math(ok_tc, "")
        self.assertTrue(res_ok and "PASS" in res_ok[0])

        bad_tc = (
            "P1 = (78.25/100) X [25 + (46 X 28126/23783) + (14 X 105.9/107.3) + (10 X 153.2/149.9) + (10 X 105.2/111)] P1 = 99.0000\n"
            "Tender 03255635A opened on 05.06.2026\nTender 03255635A opened on 24.06.2026"
        )
        res_bad = checks._check_tcm_pvc_updation_math(bad_tc, "")
        self.assertTrue(res_bad and "⚠️" in res_bad[0])
        self.assertIn("03255635A", res_bad[0])

    def test_pvc_po_pdf_crosscheck(self) -> None:
        tc = "SR PO No. 03265469202523 dated 28-JUN-26\nP1 = (78.25/100) X [20 + (46 X 28126/23783) + (14 X 105.9/107.3) + (10 X 153.2/149.9) + (10 X 105.2/111)] P1 = 84.4435"
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            with mock.patch("tender_audit.ireps_po.download_po_pdf", return_value={"status": "cached", "path": "x.pdf"}), \
                 mock.patch("tender_audit.ireps_po.parse_po_pdf_rates", return_value={"basic_rate": 78.25}):
                r_ok = checks._check_tcm_pvc_updation_math(tc, "", tender_dir=tdir)
                self.assertIn("1/1` PO PDFs verified", r_ok[0])
                self.assertIn("PASS", r_ok[0])

            with mock.patch("tender_audit.ireps_po.download_po_pdf", return_value={"status": "cached", "path": "x.pdf"}), \
                 mock.patch("tender_audit.ireps_po.parse_po_pdf_rates", return_value={"basic_rate": 80.00}):
                r_bad = checks._check_tcm_pvc_updation_math(tc, "", tender_dir=tdir)
                self.assertIn("⚠️", r_bad[0])
                self.assertIn("80.0", r_bad[0])

            with mock.patch("tender_audit.ireps_po.download_po_pdf", return_value={"status": "not_found", "path": ""}):
                r_nf = checks._check_tcm_pvc_updation_math(tc, "", tender_dir=tdir)
                self.assertIn("0/1` PO PDFs verified", r_nf[0])

    def test_split_ratio_math(self) -> None:
        ok_tc = "SPLIT CLAUSE\n1) L2 = (9/(9+6+4) x 100) = 47.37%\n50% of 8,96,240 = 4,48,120\n597494 + 268872 = 8,66,366 numbers\n25% on NPQ i.e. 18,92,000 = 4,73,000"
        res_ok = checks._check_tcm_split_ratio_math(ok_tc, "")
        self.assertTrue(res_ok and "PASS" in res_ok[0])

        bad_tc = "SPLIT CLAUSE\n1) L2 = (9/(9+6+4) x 100) = 55.00%\n50% of 8,96,240 = 4,00,000\n597494 + 268872 = 9,00,000 numbers"
        res_bad = checks._check_tcm_split_ratio_math(bad_tc, "")
        self.assertTrue(res_bad and "⚠️" in res_bad[0])


class TestIntegrationTenders(unittest.TestCase):
    T032 = Path("~/tenders/03267025").expanduser()
    T112 = Path("~/tenders/11261008B").expanduser()

    @unittest.skipUnless(T032.is_dir(), "03267025 dataset not present")
    def test_03267025_invariants(self) -> None:
        md = (self.T032 / "VERIFIED_FACTS.md").read_text(encoding="utf-8")
        data = json.loads((self.T032 / "verified_facts.json").read_text(encoding="utf-8"))
        self.assertIn("60110089002", data["tender"].get("Item / PL Code", ""))
        self.assertIn("PASS — All `20/20` bidder rows verified", md)
        self.assertIn("90.565", md)
        self.assertIn("90.742", md)
        self.assertIn("-2.89%", md)
        self.assertIn("1,892,000/1,892,000", md)
        self.assertIn("PASS — Consistent (`Applicable`)", md)
        self.assertIn("Quality Audit expired", md)
        self.assertIn("Severable vs Non-Severable conflict", md)
        self.assertIn("Warranty Period=`Not Specified` conflicts with Warranty Clause", md)
        self.assertIn("`20775316`: Place of Insp. missing", md)
        self.assertIn("`20772877`: Place of Insp. missing", md)
        self.assertIn("`20771329`: Exempted from Security Money despite poor-performance", md)
        for bid in ("20774745", "20775025", "20761420"):
            row = next((ln for ln in md.splitlines() if f"`{bid}`" in ln and ln.startswith("| L")), "")
            self.assertIn("QR ✅", row, f"Expected QR ✅ for {bid}")
        self.assertIn("TCM Section 6.2 PVC Updation Math", md)
        self.assertIn("`3` eqs, `3` comparison row(s)", md)
        self.assertIn("PO PDFs verified", md)
        self.assertIn("03255635A", md)
        self.assertNotIn("0.8230", md)
        self.assertNotIn("0.7889", md)
        self.assertIn("TCM Section 6.3 Split-Ratio & Discharge Math", md)
        self.assertNotIn("`20775316`: Exempted from Security Money despite poor-performance", md)
        self.assertNotIn("`20772877`: Exempted from Security Money despite poor-performance", md)

    @unittest.skipUnless(T112.is_dir(), "11261008B dataset not present")
    def test_11261008B_invariants(self) -> None:
        md = (self.T112 / "VERIFIED_FACTS.md").read_text(encoding="utf-8")
        data = json.loads((self.T112 / "verified_facts.json").read_text(encoding="utf-8"))
        self.assertIn("45178604", data["tender"].get("Item / PL Code", ""))
        self.assertIn("PASS — All `180/180` bidder rows verified", md)
        self.assertIn("Rs.352,820", md)
        self.assertIn("+11.30%", md)
        self.assertIn("+13.14%", md)
        self.assertIn("`329` + `429` = `758`", md)
        self.assertIn("F/2184", md)
        self.assertIn("F/282-285", md)
        self.assertNotIn("TCM Section 6.2 PVC Updation Math", md)
        self.assertNotIn("TCM Section 6.3 Split-Ratio & Discharge Math", md)


if __name__ == "__main__":
    unittest.main()
