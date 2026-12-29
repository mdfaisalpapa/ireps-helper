"""Stdlib unittest regression suite for tender_audit.checks."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pymupdf

from tender_audit import checks, checks_common  # noqa: E402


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

    def test_decode_pdf_qr_url_prioritizes_udyam_and_skips_plain_text(self) -> None:
        import pymupdf

        gst_qr = "Legal Name: TEST\nGSTIN:27AEEPJ5919D1ZM"
        nsic_url = "http://www.nsicspronline.com/appAdministrator/QRScan.aspx?c=1"
        udyam_url = "https://udyamregistration.gov.in/verifyudyambarcode.aspx?verifyudrn=abc"

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "bundle.pdf"
            doc = pymupdf.open()
            for idx in range(8):
                page = doc.new_page(width=200, height=200)
                if idx == 7:
                    page.draw_rect(page.rect, color=(0, 0, 1), fill=(0, 0, 1))
                    page.insert_text((20, 40), "UDYAM REGISTRATION CERTIFICATE")
                else:
                    page.draw_rect(page.rect, color=(1, 0, 0), fill=(1, 0, 0))
                    page.insert_text((20, 40), "GSTIN CERTIFICATE")
            doc.save(pdf_path)
            doc.close()

            seen_blue: list[bool] = []

            def _udyam_after_gst_and_nsic(img, _det):
                if img.ndim == 3:
                    seen_blue.append(bool(img[0, 0, 0] > img[0, 0, 2]))
                seq = [gst_qr, nsic_url, udyam_url]
                idx = getattr(_udyam_after_gst_and_nsic, "n", 0)
                _udyam_after_gst_and_nsic.n = idx + 1
                return seq[idx] if idx < len(seq) else ""

            with mock.patch("tender_audit.checks_bidder_docs._try_decode_qr_image", side_effect=_udyam_after_gst_and_nsic):
                res = checks._decode_pdf_qr_url(pdf_path, max_pages=1)
            self.assertEqual(res, udyam_url)
            self.assertTrue(seen_blue and seen_blue[0])

            seq_fallback = iter([gst_qr, nsic_url])
            with mock.patch("tender_audit.checks_bidder_docs._try_decode_qr_image", side_effect=lambda _i, _d: next(seq_fallback, "")):
                self.assertEqual(checks._decode_pdf_qr_url(pdf_path, max_pages=1), nsic_url)

            with mock.patch("tender_audit.checks_bidder_docs._try_decode_qr_image", return_value=gst_qr):
                self.assertEqual(checks._decode_pdf_qr_url(pdf_path, max_pages=1), "")

    def test_verify_udyam_qr_cached_redecodes_legacy_non_url_non_official(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            cache_dir.mkdir()
            pdf_path = Path(tmp) / "bundle.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n")

            qcache = cache_dir / "20750047_bundle.qr.json"
            qcache.write_text(
                json.dumps({"status": "non_official", "host": "unknown", "qr_url": "GSTIN:27AEEPJ5919D1ZM"}),
                encoding="utf-8",
            )
            with mock.patch("tender_audit.checks_bidder_docs._decode_pdf_qr_url", return_value="") as m_dec:
                res = checks._verify_udyam_qr_cached(pdf_path, cache_dir, "20750047")
            self.assertEqual(m_dec.call_count, 1)
            self.assertEqual(res["status"], "no_qr")

            nsic_url = "http://www.nsicspronline.com/appAdministrator/QRScan.aspx?c=1"
            qcache.write_text(
                json.dumps({"status": "non_official", "host": "www.nsicspronline.com", "qr_url": nsic_url}),
                encoding="utf-8",
            )
            with mock.patch("tender_audit.checks_bidder_docs._decode_pdf_qr_url") as m_dec2:
                res2 = checks._verify_udyam_qr_cached(pdf_path, cache_dir, "20750047")
            m_dec2.assert_not_called()
            self.assertEqual(res2["status"], "non_official")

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
        joined_bad = "\n".join(res_bad)
        self.assertTrue(res_bad and "⚠️" in joined_bad)
        self.assertIn("03255635A", joined_bad)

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
                joined_r_bad = "\n".join(r_bad)
                self.assertIn("⚠️", joined_r_bad)
                self.assertIn("80.0", joined_r_bad)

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

    def test_extract_udin_ocr_noise(self) -> None:
        self.assertEqual(checks._extract_udin("UDIn: 26Y4o|0 SYOuAWIT2838"), "26Y4O0SYOUAWIT2838")

    def test_extract_udin_blank_line_before_real_udin(self) -> None:
        txt = "UDIN:\nDate: 12/05/2026\nSome text\nUDIn: 26Y4o|0 SYOuAWIT2838"
        self.assertEqual(checks._extract_udin(txt), "26Y4O0SYOUAWIT2838")

    def test_extract_bidder_docs_map_ca_cgrsp_local_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "bidder_docs" / "1234567"
            bdir.mkdir(parents=True)
            pdf = bdir / "82015652-CA-CGRSP.pdf"
            pdf.write_bytes(b"%PDF-1.4")
            fin = "| ACME / (L1) / [1234567] | 100 |"
            ocr_txt = "The bidder is using 100% Local Content for this item."
            with mock.patch("tender_audit.checks_bidder_docs._extract_pdf_cached", return_value=ocr_txt):
                bmap = checks._extract_bidder_docs_map(root, fin, "")
            self.assertEqual(bmap["1234567"]["lc_pct"], "100%")

    def test_extract_bidder_docs_map_ocr_local_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "bidder_docs" / "1234567"
            bdir.mkdir(parents=True)
            pdf = bdir / "local_content_cert.pdf"
            pdf.write_bytes(b"%PDF-1.4")
            fin = "| ACME / (L1) / [1234567] | 100 |"
            ocr_txt = "Local content is minimum 50o/o. Our local content in percent is lOOo/9."
            with mock.patch("tender_audit.checks_bidder_docs._extract_pdf_cached", return_value=ocr_txt):
                bmap = checks._extract_bidder_docs_map(root, fin, "")
            self.assertEqual(bmap["1234567"]["lc_pct"], "100%")

    def test_eoffice_performance_multipage_folio(self) -> None:
        import pymupdf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eo_dir = root / "_extracted"
            eo_dir.mkdir(parents=True)
            pdf_path = root / "eoffice_correspondence.pdf"
            doc = pymupdf.open()
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Digitally Signed by Authorized Signatory\n" + ("Header line\n" * 6))
            p2 = doc.new_page()
            p2.insert_text((72, 72), "Supply of Bearing Adapter Drawing T-32145 for LHB coaches\n" + ("Detail line\n" * 6))
            doc.save(pdf_path)
            doc.close()

            nit = "Tender Title | Bearing Adapter\nItem Description | Adapter as per T-32145"
            eo_toc = "1 | Performance Statement | 1-2"
            res = checks._check_eoffice_performance_vs_eligibility(root, nit, eo_toc, "")
            self.assertEqual(len(res), 1)
            self.assertIn("PASS", res[0])

    def test_extract_nit_pl_skips_tender_no(self) -> None:
        nit_upl = "Tender No: 03267025\n|1|60110089002|Goods (Y)|Non Stock|\n"
        self.assertEqual(checks._extract_nit_pl(nit_upl), "60110089002")
        nit_pl = "Tender No: 11261008B\n|1|45178604|Goods (Y)|Stock|\n"
        self.assertEqual(checks._extract_nit_pl(nit_pl), "45178604")

    def test_eoffice_performance_no_spill_past_pe_plus_1(self) -> None:
        import pymupdf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "_extracted").mkdir(parents=True)
            pdf_path = root / "eoffice_correspondence.pdf"
            doc = pymupdf.open()
            for idx in range(1, 5):
                pg = doc.new_page()
                if idx == 4:
                    pg.insert_text((72, 72), "Next folio: Bearing Adapter Drawing T-32145\n" + ("Line\n" * 6))
                else:
                    pg.insert_text((72, 72), f"Unrelated folio content page {idx}\n" + ("Line\n" * 6))
            doc.save(pdf_path)
            doc.close()

            nit = "Tender Title | Bearing Adapter\nItem Description | Adapter as per T-32145"
            eo_toc = "1 | Performance Statement | 1-2"
            res = checks._check_eoffice_performance_vs_eligibility(root, nit, eo_toc, "")
            self.assertEqual(len(res), 1)
            self.assertNotIn("PASS", res[0])

    def test_extract_nit_clauses_undertakings_section(self) -> None:
        nit = (
            "## Special Conditions\n"
            "1 | Custom delivery schedule for this tender.\n"
            "# **6. Bidders shall confirm and certify on the behalf of the tenderer including its constituents as under:**\n"
            "1 | I/we the tenderer (s) am/are signing this document after carefully reading the contents.\n"
            "8 | I/we understand that if the contents of the certificate submitted by us are found to be forged/false at any time during process for evaluation of tenders.\n"
        )
        clauses = checks._extract_nit_clauses(nit)
        self.assertEqual(len(clauses), 3)
        self.assertEqual(clauses[0][0], "Special Conditions")
        self.assertEqual(clauses[1][0], "Undertakings")
        self.assertEqual(clauses[2][0], "Undertakings")

    def test_technical_attachment_tiering(self) -> None:
        import json as _json
        from tender_audit import checks_ireps

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cdir = base / "_common_docs"
            cdir.mkdir()
            (cdir / "manifest.json").write_text(_json.dumps({"common_attachments": []}), encoding="utf-8")
            tdir = base / "03267025"
            tdir.mkdir()
            (tdir / "ireps_03_viewDocsDetails.md").write_text(
                "| 1 | 12Drawing.pdf | Drawing |\n"
                "| 2 | 13IRSSpecificationT-55-2025.pdf | IRS Specification T 55 2025 |\n"
                "| 3 | RateContractConditions.pdf | Rate Contract conditions |\n"
                "| 4 | SpecialConditionsofContract.pdf | Special Conditions of Contract |\n",
                encoding="utf-8",
            )
            out = checks_ireps._check_nit_and_eligibility(tdir, "Tender No: 03267025", "")
            joined = "\n".join(out)
            self.assertIn("`0` standard in `_common_docs/`, `2` technical/spec, `2` tender-specific/new", joined)
            self.assertIn("ℹ️ Technical / Spec:", joined)
            self.assertIn("12Drawing.pdf", joined)
            self.assertIn("13IRSSpecificationT-55-2025.pdf", joined)
            self.assertIn("⚠️ NON-STANDARD NIT ATTACHMENT — Manual Review Required**: `RateContractConditions.pdf`", joined)
            self.assertIn("⚠️ NON-STANDARD NIT ATTACHMENT — Manual Review Required**: `SpecialConditionsofContract.pdf`", joined)

    def test_extract_lc_pct_spaceless_rapidocr(self) -> None:
        from tender_audit import checks_bidder_docs

        self.assertEqual(
            checks_bidder_docs._extract_lc_pct("asaproportionof the total value,inpercent is83%", is_ded_lc=True),
            83,
        )

    def test_rapidocr_mismatch_fallback(self) -> None:
        from tender_audit import checks_bidder_docs

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lc_pdf = root / "lc.pdf"
            lc_pdf.write_bytes(b"%PDF-1.4")
            fin_md = (
                "| ACME / (L1) / [20987438] | 100 | "
                "Basic Rate- Rs.100, Uncond. Discount- 0%, Packing Charges- Rs.0, Forwarding- Rs.0 "
                "Freight- Rs.0, GST- Extra 18% | 118 |\n"
            )
            tech_md = "| 1 | Enter the percentage of local content |\n| ACME [20987438] | Yes | 83 |\n"
            docs_map = {
                "20987438": {
                    "lc_pct": "33%",
                    "lc_src_pdf": str(lc_pdf),
                    "udin": "26Y4O0SYOUAWIT2838",
                    "udin_url": "https://example.com/lc.pdf",
                    "lc_name_badge": "✅",
                    "udyam": "Small",
                    "udyam_url": "https://example.com/udyam.pdf",
                    "qr_badge": "✅",
                    "qr_status": "verified",
                    "qr_ent_type": "Small",
                    "pdf_ent_type": "Small",
                }
            }
            with mock.patch("tender_audit.checks_bidder_docs._extract_bidder_docs_map", return_value=docs_map):
                with mock.patch("tender_audit.checks_bidder_docs._ocr_pdf_rapidocr", return_value="inpercent is83%"):
                    res_ok = "\n".join(checks_bidder_docs._check_financial_tabulation(root, fin_md, tech_md, ""))
                self.assertIn("| 83% |", res_ok)
                self.assertNotIn("LC % mismatch", res_ok)

                with mock.patch("tender_audit.checks_bidder_docs._ocr_pdf_rapidocr", return_value=""):
                    res_empty = "\n".join(checks_bidder_docs._check_financial_tabulation(root, fin_md, tech_md, ""))
                self.assertIn("PDF OCR ⚠️", res_empty)
                self.assertIn("LC % mismatch", res_empty)

                with mock.patch("tender_audit.checks_bidder_docs._ocr_pdf_rapidocr", return_value="inpercent is40%"):
                    res_bad = "\n".join(checks_bidder_docs._check_financial_tabulation(root, fin_md, tech_md, ""))
                self.assertIn("PDF OCR ⚠️", res_bad)
                self.assertIn("LC % mismatch", res_bad)

    def test_compute_sr_security_deposit_slabs(self) -> None:
        from tender_audit import checks_eoffice

        s_ex = checks_eoffice._compute_sr_security_deposit(2_500_000)
        self.assertEqual(s_ex["sd_amount"], 0)
        self.assertFalse(s_ex["capped"])
        self.assertIn("Exempt", s_ex["slab"])

        s_1cr = checks_eoffice._compute_sr_security_deposit(10_000_000)
        self.assertEqual(s_1cr["sd_amount"], 500_000)
        self.assertFalse(s_1cr["capped"])

        s_17cr = checks_eoffice._compute_sr_security_deposit(171_300_000)
        self.assertEqual(s_17cr["sd_amount"], 5_000_000)
        self.assertTrue(s_17cr["capped"])
        self.assertEqual(s_17cr["uncapped_5pct"], 8_565_000)

        s_60cr = checks_eoffice._compute_sr_security_deposit(600_000_000)
        self.assertEqual(s_60cr["sd_amount"], 10_000_000)
        self.assertTrue(s_60cr["capped"])
        self.assertEqual(s_60cr["uncapped_5pct"], 30_000_000)

    def test_fall_clause_applicability(self) -> None:
        from tender_audit import checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rc_with = "\n".join(checks_ireps._check_nit_and_eligibility(root, "Rate Contract for supply. Fall Clause applies.", ""))
            self.assertIn("Fall Clause (Part B Para 9.1.1–9.1.3)**: **PASS**", rc_with)

            rc_without = "\n".join(checks_ireps._check_nit_and_eligibility(root, "Rate Contract for supply.", ""))
            self.assertIn("Fall Clause (Part B Para 9.1.1–9.1.3)**: **⚠️ REVIEW**", rc_without)

            fq_without = "\n".join(checks_ireps._check_nit_and_eligibility(root, "Open Tender for fixed quantity supply.", ""))
            self.assertIn("Fall Clause (Part B Para 9.1.1)**: **PASS**", fq_without)

            fq_with = "\n".join(checks_ireps._check_nit_and_eligibility(root, "Open Tender for fixed quantity. Fall Clause applies.", ""))
            self.assertIn("Fall Clause (Part B Para 9.1.1)**: **⚠️ NON-COMPLIANT**", fq_with)

    def test_liquidated_damages_check(self) -> None:
        from tender_audit import checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            std_nit = "\n".join(
                checks_ireps._check_nit_and_eligibility(
                    root,
                    "Liquidated Damages at 0.5% per week, maximum 10% of contract value.",
                    "",
                )
            )
            self.assertIn("Liquidated Damages (Part B Para 7.7.1.1 / IRS 7.5(b))**: **PASS**", std_nit)

            bad_nit = "\n".join(
                checks_ireps._check_nit_and_eligibility(
                    root,
                    "Liquidated Damages at 1.0% per week, maximum 15% of contract value.",
                    "",
                )
            )
            self.assertIn("Liquidated Damages (Part B Para 7.7.1.1 / IRS 7.5(b))**: **⚠️ NON-STANDARD", bad_nit)

    def test_compute_sr_emd_slabs(self) -> None:
        from tender_audit import checks_ireps

        e_ex = checks_ireps._compute_sr_emd(2_500_000)
        self.assertEqual(e_ex["emd_amount"], 0)
        self.assertIn("Exempt", e_ex["slab"])

        e_5cr = checks_ireps._compute_sr_emd(50_000_000)
        self.assertEqual(e_5cr["emd_amount"], 1_000_000)

        e_17cr = checks_ireps._compute_sr_emd(171_300_000)
        self.assertEqual(e_17cr["emd_amount"], 2_000_000)

        e_60cr = checks_ireps._compute_sr_emd(600_000_000)
        self.assertEqual(e_60cr["emd_amount"], 5_000_000)

    def test_option_clause_check(self) -> None:
        from tender_audit import checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            opt_30 = "\n".join(
                checks_ireps._check_nit_and_eligibility(
                    root,
                    "Option Clause: Purchaser reserves the right to increase the contract quantity up to 30%.",
                    "",
                )
            )
            self.assertIn("Option Clause (Part B Para 2.4)**: **PASS**", opt_30)

            opt_25 = "\n".join(
                checks_ireps._check_nit_and_eligibility(
                    root,
                    "Option Clause: Quantity may be increased by 25%.",
                    "",
                )
            )
            self.assertIn("Option Clause (Part B Para 2.4)**: **⚠️ NON-STANDARD**", opt_25)

            opt_abs = "\n".join(checks_ireps._check_nit_and_eligibility(root, "Open Tender for supply.", ""))
            self.assertIn("Option Clause (Part B Para 2.4)**: **INFO**", opt_abs)

    def test_extract_bidder_deviations(self) -> None:
        from tender_audit import checks_ireps

        tech_md = (
            "| Deviations |\n"
            "| ACME LTD (1001) |\n"
            "Commercial Deviation\n"
            "| 1 | NIT | Payment | NO |\n"
            "| 2 | NIT | Delivery | NIL |\n"
            "| 3 | NIT | Warranty | AS PER TENDER |\n"
            "| 4 | NIT | Terms | No Deviation |\n"
            "| 5 | NIT | Spec | NO COMMERCIAL DEVAIATION |\n"
            "| BETA CORP (1002) |\n"
            "No Commercial or Technical deviation submitted by the bidder.\n"
            "| DELTA IND (1004) |\n"
            "No Technical deviation submitted by the bidder.\n"
            "| AVADH RAIL INFRA LIMITED-Lucknow (1005) |\n"
            "Commercial Deviation\n"
            "| NIL | NIL | NIL | 1.PVC shall be applicable 2.SVC shall be applicable 3. UDYAM enclosed 4. Inspection as per tender condition 5. Our HSN code is - 86080010 6. Please mention our GST No. 09AACCM8669A1ZB while issuing our Purchase order, certificate enclosed 7. Bank Details enclosed for NEFT payment 8. RDSO approval letter, RDSO UVAM Vendor Directory and Pooled BG are enclosed 9.BID- Border-GST-HSN Local content Declaration enclosed 10. Variation in Taxes/Duties/Or Govt. Levies-If there is any change at the time of despatch the same shall be to your account |\n"
            "| MIXED BIDDER (1006) |\n"
            "Commercial Deviation\n"
            "| NIL | NIL | NIL | 1. PVC shall be applicable 2. Payment 100% advance against proforma invoice |\n"
            "| GAMMA IND (1003) |\n"
            "Technical Deviation\n"
            "| 4 | Spec | Material | Offered grade IS:2062 instead of IRS M41 |\n"
            "All Bidders while submitting their offer have confirmed the following:\n"
            "| Performance Statement |\n"
            "| 1 | PO123 | Supply of Rail Pads | 1000 |\n"
        )
        devs = checks_ireps._extract_bidder_deviations(tech_md)
        self.assertEqual(len(devs), 2)
        self.assertEqual([d["bid_id"] for d in devs], ["1006", "1003"])
        self.assertEqual(devs[1]["bidder"], "GAMMA IND")
        self.assertEqual(devs[1]["kind"], "Technical")
        self.assertIn("IS:2062", devs[1]["detail"])
        all_devs = checks_ireps._extract_bidder_deviations(tech_md, include_non_substantive=True)
        avadh = [d for d in all_devs if d["bid_id"] == "1005"]
        self.assertEqual(len(avadh), 1)
        self.assertEqual(avadh[0]["substantive"], "false")

    def test_compute_sr_splitting_rule_regimes(self) -> None:
        from tender_audit import checks_tcm

        r1 = checks_tcm._compute_sr_splitting_rule(100.0, 102.5)
        self.assertEqual(r1["min_l1_pct"], 60.0)
        self.assertTrue(r1["allow_split"])

        r2 = checks_tcm._compute_sr_splitting_rule(100.0, 104.0)
        self.assertEqual(r2["min_l1_pct"], 65.0)
        self.assertEqual(r2["ratio"], "65:35 (Para 5.2.2)")

        r3 = checks_tcm._compute_sr_splitting_rule(100.0, 110.0)
        self.assertEqual(r3["min_l1_pct"], 65.0)
        self.assertEqual(r3["ratio"], ">=65% on L1 (Para 5.2.2)")

        r4 = checks_tcm._compute_sr_splitting_rule(100.0, 120.0)
        self.assertEqual(r4["min_l1_pct"], 100.0)
        self.assertFalse(r4["allow_split"])

        with tempfile.TemporaryDirectory() as td:
            fin_ml = (
                "| ACME / (L1) / [1001] | 100 | Basic Rate- Rs.76.00,\nGST- Extra 18.00% | 90.5650 |\n"
                "| BETA / (L2) / [1002] | 100 | Basic Rate- Rs.76.15,\nGST- Extra 18.00% | 90.7420 |\n"
            )
            res = "\n".join(checks_tcm._check_sr_tender_condition_rules(Path(td), tc_text="7.0\n", fin_text=fin_ml, tech_md="", nit_text="Split Clause applies"))
            self.assertIn("Pre-Decided Splitting (`Part B Para 5.0 / 5.2.2`)", res)
            self.assertIn("60:40 (Para 5.2.2)", res)

    def test_split_share_handles_restriction_and_cascade(self) -> None:
        from tender_audit import checks_tcm

        fin = "".join(
            f"| F{i} / (L{i}) / [100{i}] | 100 | Basic Rate- Rs.76.00,\nGST- Extra 18.00% | {tur} |\n"
            for i, tur in ((1, "90.5650"), (2, "90.7420"), (3, "93.2200"))
        )

        def split_line(quantities: list[str], note: str = "") -> str:
            rows = "".join(f"| F [BidId : 100{i}] | L{i} | Accept | {q} |\n" for i, q in enumerate(quantities, 1))
            with tempfile.TemporaryDirectory() as td:
                out = checks_tcm._check_sr_tender_condition_rules(
                    Path(td), tc_text=f"7.0\n{rows}{note}", fin_text=fin, tech_md="", nit_text="Split Clause applies"
                )
            return next(line for line in out if "Pre-Decided Splitting" in line)

        note = (
            "Though this firm is eligible for 8,96,240 numbers of NPQ, it is considered only for 50% "
            "of this quantity i.e. 4,48,120 numbers only."
        )
        restricted = split_line(["4,48,120", "8,66,366", "5,77,514"], note)
        self.assertIn("REVIEW", restricted)
        self.assertNotIn("VIOLATION", restricted)
        self.assertIn("VIOLATION", split_line(["4,48,120", "8,66,366", "5,77,514"]))
        self.assertIn("PASS", split_line(["8,96,240", "5,97,494", "3,98,266"]))
        self.assertIn("VIOLATION", split_line(["30", "70"]))
        # A later pair can break the band even when L1:L2 is fine, with or without a restriction
        self.assertIn("VIOLATION", split_line(["8,96,240", "3,98,266", "5,97,494"]))
        self.assertIn("VIOLATION", split_line(["4,48,120", "5,77,514", "8,66,366"], note))
        # The performance cut may fall on any firm, not only the lowest
        second_cut = "Firm is eligible for 5,97,494 numbers, considered only for 50% of this i.e. 2,98,747 numbers."
        self.assertIn("REVIEW", split_line(["11,03,074", "2,98,747", "4,90,179"], second_cut))
        self.assertIn("VIOLATION", split_line(["11,03,074", "2,98,747", "4,90,179"]))

    def test_folio_check_separates_unconfirmed_from_errors(self) -> None:
        import pymupdf
        from tender_audit import checks_tcm

        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "eoffice_correspondence.pdf"
            doc = pymupdf.open()
            for _ in range(10):
                doc.new_page()
            doc.save(pdf)
            doc.close()
            toc = "E R1 BANK SOLVENCY STATEMENT 01/12/26 10:00 AM 3-4"
            with mock.patch("tender_audit.checks_tcm._find_eoffice_correspondence_pdf", return_value=pdf):
                unsure = "\n".join(checks_tcm._verify_tcm_folio_references(Path(td), "Freight figure F/3", toc))
                wrong = "\n".join(checks_tcm._verify_tcm_folio_references(Path(td), "Freight figure F/9", toc))
        self.assertIn("Not auto-confirmed", unsure)
        self.assertNotIn("⚠️", unsure)
        self.assertIn("⚠️ 1 ISSUE", wrong)

    def test_parse_warranty_months_and_compliance(self) -> None:
        from tender_audit import checks_ireps

        self.assertEqual(checks_ireps._parse_warranty_months("60 months from commissioning or 72 months from supply"), 60)
        self.assertEqual(checks_ireps._parse_warranty_months("8 years"), 96)
        self.assertEqual(checks_ireps._parse_warranty_months("30 months"), 30)
        self.assertIsNone(checks_ireps._parse_warranty_months("As per IRS conditions"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tech_md = (
                "| 1 | Guarantee / Warranty: 60 months from commissioning |\n"
                "| ACME [1001] | Yes | As per tender |\n"
                "| BETA [1002] | Yes | 12 months only |\n"
            )
            res = "\n".join(checks_ireps._check_guarantee_warranty("", tech_md, root))
            self.assertIn("DOWNWARD WARRANTY DEVIATION (`12m` < `60m`", res)
            self.assertNotIn("ACME [1001]", res)

    def test_allied_sister_concerns_detection(self) -> None:
        from tender_audit import checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ext = root / "_extracted_bidder"
            ext.mkdir()
            # Bidder 1001 (WB GSTIN) and Bidder 1002 (MH GSTIN) share embedded PAN AABCA1234E
            (ext / "1001_10-GSTCERT.md").write_text("Registration Number : 19AABCA1234E1Z5", encoding="utf-8")
            (ext / "1002_20-GSTCERT.md").write_text("Registration Number : 27AABCA1234E2Z3", encoding="utf-8")
            # Bidder 1003 has distinct PAN
            (ext / "1003_30-PANCARD.md").write_text("Permanent Account Number: AAFCB9876K", encoding="utf-8")

            tech_md = (
                "| PO to be placed |\n"
                "| S.No | Bidder's Name | In the name of | At Address |\n"
                "| 1 | ALPHA CORP-KOLKATA [1001] | Bidder | Plot 42, Industrial Area Phase II, Kolkata, 700001 |\n"
                "| 2 | BETA ALLIED-MUMBAI [1002] | Bidder | Plot 42, Industrial Area Phase II, Kolkata, 700001 |\n"
                "| 3 | GAMMA WORKS-DELHI [1003] | Bidder | 99 Okhla Industrial Estate Phase III, New Delhi, 110020 |\n"
                "| Digital Certificates Used |\n"
                "| Bidder's Name | Bidder User Details | Certificate Details | Issuer Details | Expiry Date |\n"
                "| ALPHA CORP-KOLKATA (501)\n"
                "103.21.44.10\n"
                "29/09/2026 10:00:00 | Name: RAVI SHARMA, Email:common@alphagroup.in, Cell No:919811112222 | CN=RAVI | CA | 2027 |\n"
                "| BETA ALLIED-MUMBAI (502)\n"
                "103.21.44.10\n"
                "29/09/2026 10:05:00 | Name: AMIT SHARMA, Email:common@alphagroup.in, Cell No:09811112222 | CN=AMIT | CA | 2027 |\n"
                "| GAMMA WORKS-DELHI (503)\n"
                "49.37.12.88\n"
                "29/09/2026 11:00:00 | Name: SURESH VERMA, Email:sales@gammaworks.in, Cell No:919822223333 | CN=SURESH | CA | 2027 |\n"
                "| ---End Of Report--- |\n"
            )

            res = checks_ireps._check_allied_sister_concerns(root, tech_md)
            self.assertEqual(res["bidders_checked"], 3)
            kinds = {f["kind"]: f for f in res["flags"]}
            self.assertIn("Shared PAN/GSTIN Root", kinds)
            self.assertEqual(kinds["Shared PAN/GSTIN Root"]["value"], "AABCA1234E")
            self.assertIn("Shared Bid IP", kinds)
            self.assertEqual(kinds["Shared Bid IP"]["value"], "103.21.44.10")
            self.assertIn("Shared Email", kinds)
            self.assertIn("Shared Phone", kinds)
            self.assertIn("Shared PO Address", kinds)
            for f in res["flags"]:
                self.assertEqual(len(f["bidders"]), 2)
                self.assertNotIn("GAMMA WORKS-DELHI [1003]", f["bidders"])

    def test_uvam_declared_sister_concerns(self) -> None:
        from tender_audit import checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ireps_tech_tabulation.html").write_text(
                "<a onclick=\"viewVendordetails('12341', 'HOLDWELL. COMPONENTS PVT LTD-RAIPUR');\">\n"
                "<a onclick=\"viewVendordetails('26312', 'ROYAL ELASTOMERS PVT. LTD.-RAIPUR');\">\n"
                "<a onclick=\"viewVendordetails('54126', 'RAVINDRA INDUSTRIES-BAHADURGARH');\">\n"
                "<a onclick=\"viewVendordetails('79010', 'DISHITA ENTERPRISES PVT LTD-KOLKATA');\">\n"
                "<a onclick=\"viewVendordetails('20993808', 'ELECTRONIC EQUIPMENT COMPANY PVT.LTD.-KOLKATA');\">\n",
                encoding="utf-8",
            )
            tech_md = (
                "| PO to be placed |\n"
                "| S.No | Bidder's Name | In the name of | At Address |\n"
                "| 1 | HOLDWELL. COMPONENTS PVT LTD-RAIPUR [101] | Bidder | Plot 1, Raipur, 492003 |\n"
                "| 2 | ROYAL ELASTOMERS PVT. LTD.-RAIPUR [102] | Bidder | Plot 2, Raipur, 492003 |\n"
                "| 3 | RAVINDRA INDUSTRIES-BAHADURGARH [103] | Bidder | Plot 3, Bahadurgarh, 124507 |\n"
                "| 4 | DISHITA ENTERPRISES PVT LTD-KOLKATA [104] | Bidder | Plot 4, Kolkata, 700001 |\n"
                "| 5 | ELECTRONIC EQUIPMENT COMPANY PVT.LTD.-KOLKATA [105] | Bidder | Plot 5, Kolkata, 700001 |\n"
                "| 6 | SHAKTI INDUSTRIES-HARIDWAR [106] | Bidder | Plot 6, Haridwar, 249401 |\n"
                "| ---End Of Report--- |\n"
            )
            (root / "uvam_directory_3100584.md").write_text(
                "M/s HOLDWELL. COMPONENTS PVT LTD-RAIPUR\n"
                " (ID- 12341)\n"
                "Remarks:  i)Prototypes approved: 6 mm NCR GRSP ii) Allied/Sister concern 1. Royal Elastomers Pvt. Ltd. 2. Royal Fasteners NE Pvt. Ltd iii) Firm compliant\n\n"
                "M/s ROYAL ELASTOMERS PVT. LTD.-RAIPUR\n"
                " (ID- 26312)\n"
                "General Remarks: i) Prototypes approved: 6mm NCR GRSP ii) Allied/Sister concern : 1) Holdwell Components Pvt Ltd 2) M/s Royal Fastners (NE) Pvt Ltd iii) Firm compliant\n\n"
                "M/s RAVINDRA INDUSTRIES-BAHADURGARH\n"
                " (ID- 54126)\n"
                "General Remarks: i) Prototypes approved ii) Allied/Sister concern (Updated on 05/01/2024): Parul Rubber Products Pvt.Ltd. office & works at Howrah iii) Firm compliant\n\n"
                "M/s DISHITA ENTERPRISES PVT LTD-KOLKATA\n"
                " (ID- 79010)\n"
                "General Remarks: This firm is sister concern firm of Electronic Equipment Company PVT LTD.\n\n"
                "M/s SHAKTI INDUSTRIES-HARIDWAR\n"
                " (ID- 1029573)\n"
                "General Remarks: i) Prototypes approved ii) Allied/Sister concern (Updated on 05/01/2024): Nil iii) Firm compliant\n",
                encoding="utf-8",
            )

            res = checks_ireps._check_allied_sister_concerns(root, tech_md)
            uvam_flags = [f for f in res["flags"] if f["kind"] == "UVAM Declared Sister Concern"]
            # Mutual HOLDWELL <-> ROYAL deduplicated into 1 flag + DISHITA -> ELECTRONIC EQUIPMENT = 2 flags total
            self.assertEqual(len(uvam_flags), 2)
            self.assertEqual(
                uvam_flags[0]["bidders"],
                ["HOLDWELL. COMPONENTS PVT LTD-RAIPUR [101]", "ROYAL ELASTOMERS PVT. LTD.-RAIPUR [102]"],
            )
            self.assertEqual(
                uvam_flags[1]["bidders"],
                ["DISHITA ENTERPRISES PVT LTD-KOLKATA [104]", "ELECTRONIC EQUIPMENT COMPANY PVT.LTD.-KOLKATA [105]"],
            )

    def test_is_standard_clause_delivery_schedule_guard(self) -> None:
        from tender_audit import checks_ireps

        baseline = {
            "standard_clauses": {
                "Check List": ["free delivery"],
                "Special Conditions": ["part quantity supply, inspection and payment are allowed"],
            }
        }
        custom_sched = (
            "i) Delivery Terms: FOR Free delivery up to destination by Road. "
            "ii) DELIVERY SCHEDULE: Delivery shall commence on the date of the purchase order. "
            "25% of the LOA quantity shall be supplied by the end of 3 months from the date of issue of LOA."
        )
        self.assertFalse(checks_ireps._is_standard_clause("Special Conditions", custom_sched, baseline))
        self.assertTrue(
            checks_ireps._is_standard_clause(
                "Special Conditions",
                "Part quantity supply, inspection and payment are allowed. Normal Applicable to all bidders",
                baseline,
            )
        )

    def test_eoffice_zonal_po_and_ma_auto_fetch_fallback(self) -> None:
        from tender_audit import checks_eoffice

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            po_pdf = root / "06220007203074.pdf"
            ma_pdf = root / "06220007203074_005106.pdf"
            po_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 1500)
            ma_pdf.write_bytes(b"%PDF-1.4\n" + b"1" * 1500)

            corr_entries = [
                ("101/2026", "SR REFERENCE PO 06220007203074 dated 21-OCT-22", "01/11/2026 10:00 AM", "10-12"),
            ]
            po_text = (
                "P.O.No.: 06220007203074 dated 21-OCT-22\n"
                "PL No: 60110089\n"
                "Total Order Value: Rs. 1,18,000.00\n"
                "Item Qty : 1000 Nos.\n"
                "Basic Rate: Rs. 100.00\n"
                "GST @ 18 %\n"
                "PVC: NOT APPLICABLE\n"
                "F.O.R. Destination\n"
                "Inspection agency: RITES\n"
            )

            def _fake_dl_po(po_no: str, **kwargs: object) -> dict[str, object]:
                return {
                    "status": "downloaded",
                    "po_no": po_no,
                    "path": str(po_pdf),
                    "url": "https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO/2022/06/06220007203074.pdf",
                    "year": 2022,
                    "rly_code": "06",
                    "size_bytes": 1508,
                    "sha256": "abc",
                    "error": "",
                }

            with (
                mock.patch("tender_audit.ireps_po.download_po_pdf", side_effect=_fake_dl_po),
                mock.patch("tender_audit.ireps_po.extract_pdf_text_with_ocr", return_value=(po_text, "pymupdf")),
            ):
                row, bullets = checks_eoffice._analyse_zonal_po_references(
                    root,
                    None,
                    corr_entries,
                    0,
                    nit_text="PL No: 60110089 | Price Variation Clause (PVC) | No",
                    fin_text="| ACME / (L1) / [1001] | 1000 | Basic Rate- Rs.100.00, Uncond. Discount- 0%, Packing Charges- Rs.0, Forwarding- Rs.0 Freight- Rs.0, GST- Extra 18% | 118.00 | 118000.00 |",
                )
            self.assertIsNotNone(row)
            assert row is not None
            self.assertIn("1/1", row[1])
            self.assertIn("Rs.118", row[1])
            self.assertIn("06220007203074.pdf", row[2])
            self.assertTrue(bullets and "Rs.118" in bullets[0])

    def test_pvc_po_rate_pairing(self) -> None:
        from tender_audit import checks_tcm

        def eq(p0: str) -> str:
            return f"P1 = ({p0} / 100) x [50 + (50 x 100 / 100)]\n"

        tc = (
            "LPR SR PO No. 03265469202523\n" + eq("78.25")
            + "1) PO.NO. 26265053102754\n" + eq("82.30")
            + "2) PO.NO. 26265053102755 - the updated Basic rate would also be the same\n"
            + "3) SCR PO 60260000105137\n" + eq("78.89")
        )
        rates = {"03265469202523": 78.25, "26265053102754": 82.30, "26265053102755": 78.80, "60260000105137": 78.89}
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("tender_audit.ireps_po.download_po_pdf", side_effect=lambda po, **_: {"status": "cached", "path": po}),
            mock.patch("tender_audit.ireps_po.parse_po_pdf_rates", side_effect=lambda po: {"basic_rate": rates[po]}),
        ):
            res = "\n".join(checks_tcm._check_tcm_pvc_updation_math(tc, "", tender_dir=Path(td)))
        self.assertIn("4/4", res)
        self.assertEqual(res.count("PDF Basic"), 1)
        self.assertIn("PO `26265053102755`: PDF Basic `78.8`", res)

    def test_tcm_pvc_ma_rate_and_pvc_amendment_check(self) -> None:
        from tender_audit import checks_tcm

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc_text = (
                "6.2 PVC Updation\n"
                "Reference PO No. 06220007203074 dt. 21-OCT-22 on SR with M.A. No. 005106.\n"
                "P1 = (100.00 / 100) x [50 + (50 x 100 / 100)] = 100.00\n"
            )
            fake_po_res = {
                "status": "cached",
                "po_no": "06220007203074",
                "path": str(root / "po.pdf"),
                "url": "https://example.com/po.pdf",
                "year": 2022,
                "rly_code": "06",
            }
            fake_parsed_po = {
                "po_no": "06220007203074",
                "basic_rate": 100.0,
                "freight": 0.0,
                "all_in_rate": 118.0,
                "tender_no": "03255635A",
                "tender_open_date": "05/06/2026",
            }
            fake_ma_res = {
                "status": "downloaded",
                "po_no": "06220007203074",
                "ma_id": "005106",
                "text": "001 | Basic Rate amended to Rs. 95.00 and PVC deleted / not applicable",
                "ocr_method": "tesseract",
                "parsed": {"ma_id": "005106"},
            }
            with (
                mock.patch("tender_audit.ireps_po.download_po_pdf", return_value=fake_po_res),
                mock.patch("tender_audit.ireps_po.parse_po_pdf_rates", return_value=fake_parsed_po),
                mock.patch("tender_audit.ireps_po.download_ma_pdf", return_value=fake_ma_res),
            ):
                res = "\n".join(checks_tcm._check_tcm_pvc_updation_math(tc_text, "", tender_dir=root))
            self.assertIn("MA `005106`: amended rate `95.0` != TCM P0 `100.0`", res)
            self.assertIn("MA `005106` amends PVC terms", res)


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

    def test_verified_facts_eoffice_unavailable_notes_skipped_checks(self) -> None:
        from tender_audit import auditor

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "01_TC_Minutes_Page.md").write_text("# TC Minutes\n1.0 Item: Test item\n", encoding="utf-8")
            (root / "ireps_fin_tabulation.md").write_text("# Financial Tabulation\n", encoding="utf-8")
            (root / "ireps_tech_tabulation.md").write_text("# Tech Tabulation\n", encoding="utf-8")
            out_md = checks.build_verified_facts(root)
            md_text = out_md.read_text(encoding="utf-8")
            html_text = auditor.render_markdown_html(md_text, title="Test")
            self.assertIn("eOffice Unavailable", md_text)
            self.assertIn("skipped", md_text.lower())
            self.assertIn("eOffice Unavailable", html_text)
            self.assertIn("skipped", html_text.lower())

    def test_group_wise_tabulation_pipe_sanitization_and_bid_rigging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fin_md = (
                "# ireps_fin_tabulation\n"
                "| Admin Unit/ Department | STORES/SOUTHERN RLY | Tender No. | 16265019 | Closing Date/Time | 01/12/2026 14:30\n"
                "| Evaluation Criteria | Group Wise | Total value | 205854714.54\n"
                "| Group : G1 | SSE/C&W/ED\n"
                "| HYT ENGINEERING COMPANY PVT LTD-PUNE | Bid ID/ Date/Time- [21066090]/ 01/12/2026 12:27 Hrs | Rank\n"
                "| All Inclusive Value (Group) ( Rs.) 102927357.27 | (L1)\n"
                "| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI | Bid ID/ Date/Time- [21065612]/ 01/12/2026 12:30 Hrs | Rank\n"
                "| All Inclusive Value (Group) ( Rs.) 2793110834.57 | (L2)\n"
                "| Group : G2 | SSE/CW/BG/TPJ\n"
            )
            tech_md = (
                "# ireps_tech_tabulation\n"
                "| HYT ENGINEERING COMPANY PVT LTD-PUNE [21066090] | ... |\n"
                "| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI [21065612] | ... |\n"
                "| HYT ENGINEERING COMPANY PVT LTD-PUNE (12345)\n"
                "| SERIAL NUMBER=1D0DFBEF0DC673F239B7B30842AD087480EBBD37, CN=KIRAN GUPTA | IP 182.74.70.34 | Mobile No: 9999210151 | Email: tender.mngr3@hytengineering.com | Dy.CMM Contact 9003060403\n"
                "| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI (67890)\n"
                "| SERIAL NUMBER=6F8297D1160D63493982E8390622CB431B9BA525, CN=VIVIAN JOSE | IP 115.97.6.32 | Mobile No: 8939203070 | Email: vivian.vivente@gmail.com | Dy.CMM Contact 9003060403\n"
            )
            nit_md = "| Tender Title | CNC Under Floor Pit Wheel L|athe\n| Evaluation Criteria | Group Wise\n"
            offers_dir = root / "bidder_offers"
            offers_dir.mkdir()
            (offers_dir / "21066090_offer.md").write_text(
                "SERIAL NUMBER=1D0DFBEF0DC673F239B7B30842AD087480EBBD37, CN=KIRAN GUPTA IP 182.74.70.34 Mobile No: 9999210151 Email: tender.mngr3@hytengineering.com",
                encoding="utf-8",
            )
            (offers_dir / "21065612_offer.md").write_text(
                "SERIAL NUMBER=6F8297D1160D63493982E8390622CB431B9BA525, CN=VIVIAN JOSE IP 115.97.6.32 Mobile No: 8939203070 Email: vivian.vivente@gmail.com",
                encoding="utf-8",
            )
            overview = "\n".join(checks._build_tender_overview(root, fin_md, nit_md, ""))
            self.assertIn("CNC Under Floor Pit Wheel Lathe", overview)
            self.assertNotIn("L|athe", overview)
            self.assertIn("Groups: G1, G2", overview)
            self.assertIn("2 Group(s)", overview)

            fin_out = "\n".join(checks._check_financial_tabulation(root, fin_md, tech_md, nit_md))
            self.assertIn("| L1 |", fin_out)
            self.assertIn("102,927,357.27", fin_out)
            self.assertIn("| L2 |", fin_out)
            self.assertIn("Group Total", fin_out)

            rig_out = "\n".join(checks._check_bid_rigging(root, fin_md, tech_md))
            self.assertIn("PASS — 0 shared", rig_out)
            self.assertNotIn("OVERLAP(S) DETECTED", rig_out)

    def test_bid_rigging_corroboration_partner_relative_and_pdf_metadata(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ext = root / "_extracted_bidder"
            ext.mkdir()
            b1 = root / "bidder_docs" / "1001"
            b2 = root / "bidder_docs" / "1002"
            b1.mkdir(parents=True)
            b2.mkdir(parents=True)

            fin_md = (
                "| ALPHA WORKS - DELHI / (L1) / [1001] |\n"
                "| BETA CORP - DELHI / (L2) / [1002] |\n"
            )
            tech_md = (
                "| ALPHA WORKS (1001)\n"
                "IP Address: 122.160.197.160 SERIAL NUMBER: 1111 Email: alpha@alpha.in\n"
                "| BETA CORP (1002)\n"
                "IP Address: 122.160.197.160 SERIAL NUMBER: 2222 Email: beta@beta.in\n"
            )
            (ext / "1001_9001-GSTCERTIFICATEPN.md").write_text(
                "Annexure B\nDetails of Managing / Authorized Partners\n"
                "1\nName   ANAND KUMAR JAIN\nDesignation/Status  Partner\n"
                "2\nName   SARITA JAIN\nDesignation/Status  Partner\n",
                encoding="utf-8",
            )
            (ext / "1001_9002-PDEED.md").write_text(
                "SMT. SARITA JAIN W/o Shri Deepak Kumar Jain R/o 31 Rajindra Park",
                encoding="utf-8",
            )
            (ext / "1002_9003-GSTCERTIFICATE.md").write_text(
                "Annexure B\nDetails of Managing / Authorized Partners\n"
                "1\nName   Deepak Kumar Jain\nDesignation/Status  Partner\n",
                encoding="utf-8",
            )
            (ext / "1001_9004-LOCALCONTENTSR16HVNT-3706PN.md").write_text(
                "M. NO. 533455 Email: ca.shared@example.com",
                encoding="utf-8",
            )
            (ext / "1002_9005-LOCALCONTENTSR16HVNT-3706AD.md").write_text(
                "M. NO. 533455 Email: ca.shared@example.com",
                encoding="utf-8",
            )

            for pth, cdate in (
                (b1 / "9006-MAKEININDIASR16HVNT-3706PN.pdf", "D:20261030105210+05'30'"),
                (b2 / "9007-MAKEININDIASR16HVNT-3706AD.pdf", "D:20261030105314+05'30'"),
            ):
                doc = pymupdf.open()
                doc.new_page()
                doc.set_metadata({"creator": "HP Scan", "creationDate": cdate})
                doc.save(pth)
                doc.close()

            out = "\n".join(checks._check_bid_rigging(root, fin_md, tech_md))
            self.assertIn("SHARED IP ADDRESS", out)
            self.assertIn("CORROBORATING SHARED DOC EMAIL", out)
            self.assertIn("CORROBORATING SHARED CA M. NO.", out)
            self.assertIn("CORROBORATING RELATED-PARTY PARTNER LINK", out)
            self.assertIn("SARITA JAIN", out)
            self.assertIn("DEEPAK KUMAR JAIN", out)
            self.assertIn("CORROBORATING FILENAME PATTERN", out)
            self.assertIn("CORROBORATING PDF METADATA PROXIMITY", out)
            self.assertIn("creator=HP Scan", out)
            self.assertIn("(bidder_docs/1001/9006-MAKEININDIASR16HVNT-3706PN.pdf)", out)
            self.assertIn("(_extracted_bidder/1001_9002-PDEED.md)", out)
            self.assertIn("Bid-Rigging / Sister-Concern Inference (ALPHA WORKS ↔ BETA CORP)", out)

    def test_bid_rigging_uncorroborated_subnet_downgraded_to_info(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fin_md = (
                "| GAMMA IND - KOLKATA / (L1) / [2001] |\n"
                "| DELTA TRADERS - KOLKATA / (L2) / [2002] |\n"
            )
            tech_md = (
                "| GAMMA IND (2001)\n"
                "IP Address: 106.219.133.130 SERIAL NUMBER: 3333 Email: gamma@gamma.in\n"
                "| DELTA TRADERS (2002)\n"
                "IP Address: 106.219.133.136 SERIAL NUMBER: 4444 Email: delta@delta.in\n"
            )
            out = "\n".join(checks._check_bid_rigging(root, fin_md, tech_md))
            self.assertIn("PASS — 0 corroborated bid-rigging overlaps detected", out)
            self.assertIn("INFO — SHARED IP /24 SUBNET (UNCORROBORATED)", out)
            self.assertNotIn("OVERLAP(S) DETECTED", out)

    def test_bid_rigging_subnet_corroborated_by_doc_email(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ext = root / "_extracted_bidder"
            ext.mkdir()
            (ext / "3001_01-GST.md").write_text("Contact: shared.bidder@example.com", encoding="utf-8")
            (ext / "3002_01-GST.md").write_text("Contact: shared.bidder@example.com", encoding="utf-8")
            fin_md = "| EPSILON IND - CHENNAI / (L1) / [3001] |\n| ZETA TRADERS - CHENNAI / (L2) / [3002] |\n"
            tech_md = "| EPSILON IND (3001)\nIP Address: 106.219.133.140 SERIAL NUMBER: 5555 Email: eps@eps.in\n| ZETA TRADERS (3002)\nIP Address: 106.219.133.149 SERIAL NUMBER: 6666 Email: zeta@zeta.in\n"
            out = "\n".join(checks._check_bid_rigging(root, fin_md, tech_md))
            self.assertIn("OVERLAP(S) DETECTED", out)
            self.assertIn("CORROBORATING SHARED DOC EMAIL", out)
            self.assertNotIn("INFO — SHARED IP /24 SUBNET (UNCORROBORATED)", out)

    def test_allied_sister_concerns_shared_phone_and_po_address(self) -> None:
        from tender_audit import checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tech_md = chr(10).join([
                '| PO to be placed |',
                "| S.No | Bidder's Name | In the name of | At Address |",
                '| 1 | OMEGA SYSTEMS [4001] | Bidder | Plot 18, Ambattur Industrial Estate, Chennai, 600058 |',
                '| 2 | SIGMA CONTROLS [4002] | Bidder | Plot 18, Ambattur Industrial Estate, Chennai, 600058 |',
                '| Digital Certificates Used |',
                '| OMEGA SYSTEMS (4001)',
                '103.10.20.1',
                '15/12/2026 10:00:00 | Cell No: +91-98401-12233 | Email: omega@omega.in',
                '| SIGMA CONTROLS (4002)',
                '103.10.20.2',
                '15/12/2026 10:05:00 | Phone No: 9840112233 | Email: sigma@sigma.in',
                '| ---End Of Report---',
            ])
            res = checks_ireps._check_allied_sister_concerns(root, tech_md)
            kinds = {f['kind'] for f in res['flags']}
            self.assertIn('Shared Phone', kinds)
            self.assertIn('Shared PO Address', kinds)


    def test_detect_tender_profile_mp_vs_stores(self) -> None:
        from tender_audit import checks_common

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mp_res = checks_common.detect_tender_profile(
                root,
                nit_text="Bid Document Part-I and Bid Document Part-II for CNC Under Floor Pit Wheel Lathe with CAMC and Proving Test Certificate (Annexure L).",
                tc_text="60% Payment on receipt, 20% Intermediate, 20% after 30 days and 5% Warranty Bank Guarantee.",
            )
            self.assertEqual(mp_res["profile"], "mp_turnkey")
            self.assertEqual(mp_res["confidence"], "high")

            st_res = checks_common.detect_tender_profile(
                root,
                nit_text="Item Code/PL No- 30350123 UVAM Approved Vendor Item Id 3100584 Developmental Order Pre-decided splitting PVC applicable.",
            )
            self.assertEqual(st_res["profile"], "stores_stock")
            self.assertEqual(st_res["confidence"], "high")

    def test_tcm_annexure_completeness_matrix(self) -> None:
        from tender_audit import checks_tcm

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            b1 = root / "bidder_docs" / "21066090"
            b2 = root / "bidder_docs" / "21065612"
            b1.mkdir(parents=True)
            b2.mkdir(parents=True)
            for fn in (
                "1001-Annex_1-Coveringletter.pdf",
                "1002-Annex_2_EMD.pdf",
                "1003-Annex_8_SecIV.pdf",
                "1004-Annex_9_SecV.pdf",
                "1005-Annex_10_SecVI.pdf",
                "1006-Annex_11-N_ListofDrgs.pdf",
                "1007-Annex_13_CommentsonCls0500.pdf",
                "1008-Annex_40_PriceBidAnnexure.pdf",
            ):
                (b1 / fn).write_bytes(b"%PDF-1.4\n")
            (b2 / "2001-COMPANYPAN.pdf").write_bytes(b"%PDF-1.4\n")

            tc_md = (
                "Proving Test Certificate (Annexure L) and 5% Warranty Bank Guarantee under IRS Conditions of Contract, 2025.\n"
                "Annex_1, Annex_2, Annex_8, Annex_9, Annex_10, Annex_11-N, Annex_13, Annex_40_PriceBidAnnexure.pdf"
            )
            tech_md = "HYT ENGINEERING [21066090]\nVIVENTE PRESTIGE [21065612]\n"
            lines = checks_tcm._check_tcm_annexure_completeness(root, tc_md, tech_md, "")
            joined = "\n".join(lines)
            self.assertIn("Core Annexures Present", joined)
            self.assertIn("Missing core", joined)
            self.assertIn("21065612", joined)
            self.assertIn("Manual Technical Review Routing", joined)


    def test_paid_emd_receipt_linking_and_verification(self) -> None:
        from tender_audit import checks_bidder_docs, checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            import pymupdf

            b1 = root / "bidder_docs" / "21066090"
            b1.mkdir(parents=True)
            pdf_path = b1 / "84503382-Annex_2_EMDUFWLSRE-Receipt.pdf"
            doc = pymupdf.open()
            page = doc.new_page()
            page.insert_text(
                (72, 72),
                "E-Receipt Of IREPS Payment Transaction\n"
                "Purpose of Payment: Earnest Money Deposit\n"
                "Transaction Amount: 2000000\n"
                "IREPS Ref. No.: NE972533410935\n"
                "Bank Transaction Id: CK00TMPCK4\n"
                "Transaction Status: SUCCESS\n",
            )
            doc.save(str(pdf_path))
            doc.close()
            fin_md = (
                "| HYT ENGINEERING COMPANY PVT LTD-PUNE | Bid ID/ Date/Time- [21066090] 01/12/2026 | Rank \n"
                "| All Inclusive Value (Group) (Rs.) 102927357.27 | (L1) \n"
            )
            nit_md = "| Earnest Money (INR) | 2000000 |\n"
            tech_md = (
                "| Bidder's Name / ID |\n"
                "| HYT ENGINEERING COMPANY PVT LTD-PUNE [21066090] | Non-MSE |\n"
                "| 8 | Earnest Money Deposit may be submitted as Bank Guarantee or online |\n"
                "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
                "| HYT ENGINEERING COMPANY PVT LTD-PUNE [21066090] | No | we have submitted online EMD payment | N/A |\n"
            )

            dmap = checks_bidder_docs._extract_bidder_docs_map(root, fin_md, nit_md)
            self.assertEqual(dmap["21066090"]["emd_amt"], "2000000.00")
            self.assertEqual(dmap["21066090"]["emd_ref"], "NE972533410935")
            self.assertTrue(dmap["21066090"]["emd_url"].endswith("84503382-Annex_2_EMDUFWLSRE-Receipt.pdf"))

            sec3 = "\n".join(
                checks_ireps._check_emd_and_bid_securing_declaration(root, nit_md, tech_md, fin_md, docs_map=dmap)
            )
            self.assertIn("Paid Rs. 2,000,000, Ref `NE972533410935`", sec3)
            self.assertIn("PASS (all bidders covered", sec3)

            gw_lines = "\n".join(checks_ireps._check_guarantee_warranty(nit_md, tech_md, root))
            self.assertNotIn("online EMD payment", gw_lines)

    def test_mse_emd_exemption_rejects_services_only_udyam_in_goods_tender(self) -> None:
        from tender_audit import checks_bidder_docs, checks_ireps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            import pymupdf

            b2 = root / "bidder_docs" / "21065612"
            b2.mkdir(parents=True)
            udyam_pdf = b2 / "84522690-UdyamCertificate.pdf"
            doc = pymupdf.open()
            page = doc.new_page()
            page.insert_text(
                (72, 72),
                "UDYAM REGISTRATION CERTIFICATE\n"
                "UDYAM-TN-02-0478174\n"
                "NAME OF ENTERPRISE: VIVENTE PRESTIGE GLOBAL LLP\n"
                "TYPE OF ENTERPRISE: Micro\n"
                "MAJOR ACTIVITY\nSERVICES\n"
                "NIC 5 Digit: 74109 - Other specialized design activities n.e.c. | Activity: Services\n",
            )
            doc.save(str(udyam_pdf))
            doc.close()

            fin_md = (
                "| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI | Bid ID/ Date/Time- [21065612] 01/12/2026 | Rank \n"
                "| All Inclusive Value (Group) (Rs.) 2793110834.57 | (L2) \n"
            )
            nit_md = "| Earnest Money (INR) | 2000000 |\nSupply of CNC Under Floor Pit Wheel Lathe\n"
            tech_md = (
                "| S.No | Bidder's Name / ID | Industry Type | SC/ST | Women |\n"
                "| 1 | VIVENTE PRESTIGE GLOBAL LLP-CHENNAI [21065612] | MSE | No | No |\n"
                "| Bid Security Exemption Declaration |\n"
                "| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI [21065612] |\n"
                "| Statutory Variation |\n"
            )

            dmap = checks_bidder_docs._extract_bidder_docs_map(root, fin_md, nit_md)
            self.assertEqual(dmap["21065612"]["udyam_major_activity"], "Services")
            self.assertEqual(dmap["21065612"]["udyam_has_mfg"], "")
            self.assertIn("[Services-only!]", dmap["21065612"]["udyam"])

            fin_sec = "\n".join(checks_bidder_docs._check_financial_tabulation(root, fin_md, tech_md, nit_md))
            self.assertIn("⚠️ Decl. (Ineligible: Services Udyam)", fin_sec)
            self.assertIn("EMD exemption invalid: Services Udyam (not Manufacturing)", fin_sec)

            sec3 = "\n".join(
                checks_ireps._check_emd_and_bid_securing_declaration(root, nit_md, tech_md, fin_md, docs_map=dmap)
            )
            self.assertIn("Udyam is Services-only — no Manufacturing NIC", sec3)
            self.assertNotIn("PASS (all bidders covered", sec3)

            # In a Service/Works tender, Services Udyam IS eligible for MSE EMD exemption
            nit_srv = "| Earnest Money (INR) | 2000000 |\nGeneral Conditions of Contract Housekeeping Manpower Services\n"
            sec3_srv = "\n".join(
                checks_ireps._check_emd_and_bid_securing_declaration(root, nit_srv, tech_md, fin_md, docs_map=dmap)
            )
            self.assertIn("PASS (all bidders covered", sec3_srv)

    def test_special_eligibility_criteria_and_trader_oem_auth(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "bidder_docs" / "21066090").mkdir(parents=True)
            (root / "bidder_docs" / "21065612").mkdir(parents=True)
            (root / "bidder_docs" / "21065999").mkdir(parents=True)

            auth_pdf = root / "bidder_docs" / "21065999" / "auth.pdf"
            doc = pymupdf.open()
            pg = doc.new_page()
            pg.insert_text((72, 72), "TO WHOMSOEVER IT MAY CONCERN\nWe hereby appoint M/s Trader Corp as our Authorized Dealer for CNC machines.\n")
            doc.save(str(auth_pdf))
            doc.close()

            tech_md = (
                "| Tender No | 16265019 | Closing Date/Time | 01/12/2026 14:30 |\n"
                "| Special Eligibility Criteria |\n"
                "| 1 | Supply to be strictly as per enclosed technical Specification in Bid Document Part-I & II attached with this tender. |\n"
                "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
                "| HYT ENGINEERING [21066090] | Yes | Complied | N/A |\n"
                "| VIVENTE PRESTIGE [21065612] | Yes | NIL | N/A |\n"
                "| TRADER CORP [21065999] | Yes | NIL | N/A |\n"
                "| 2 | Preferably manufacturers should participate. Participating traders/agents must attach authorization letter issued by the OEM along with their offer. Authorization letter should preferably be tender specific. In case of general authorization letter, it must clearly indicate the validity period/expiry date. |\n"
                "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
                "| HYT ENGINEERING [21066090] | Yes | Complied, We are OEM | NIL |\n"
                "| VIVENTE PRESTIGE [21065612] | Yes | NIL | NIL |\n"
                "| TRADER CORP [21065999] | Yes | NIL | ( Auth ) |\n"
                "| 3 | As per para 0500-Qualifying requirement of tenderers vide clause 0501 to 0504 of Section-I of Bid Document Part-I attached with this tender. |\n"
                "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
                "| HYT ENGINEERING [21066090] | Yes | Complied | ( Compliance 0500 ) |\n"
                "| VIVENTE PRESTIGE [21065612] | Yes | NIL | NIL |\n"
                "| TRADER CORP [21065999] | Yes | NIL | ( Para0500 ) |\n"
                "| Make Brand |\n"
                "| HYT ENGINEERING [21066090] | OEM |\n"
                "| VIVENTE PRESTIGE [21065612] | approved make |\n"
                "| TRADER CORP [21065999] | approved make |\n"
            )

            res = checks_common._evaluate_special_eligibility(root, "Supply of CNC Wheel Lathe", tech_md)
            joined = "\n".join(res["findings"])
            self.assertIn("MISSING OEM AUTHORIZATION", joined)
            self.assertIn("VIVENTE PRESTIGE [21065612]", joined)
            self.assertIn("INVALID OEM AUTHORIZATION", joined)
            self.assertIn("SILENT on validity/expiry date", joined)
            self.assertIn("0 eligibility/performance docs attached", joined)
            self.assertIn("Missing OEM authorization", " ".join(res["per_bidder_notes"]["21065612"]))
            self.assertIn("OEM auth invalid", " ".join(res["per_bidder_notes"]["21065999"]))

    def test_profile_dynamic_bid_doc_para0500_extraction_and_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "_extracted").mkdir()
            (root / "bidder_docs" / "21066090").mkdir(parents=True)
            (root / "bidder_docs" / "21065612").mkdir(parents=True)

            (root / "ireps_03_viewDocsDetails.md").write_text(
                "| S.No | File Name | Document Description |\n"
                "| 1 | 5904881.pdf | Bid Document Part-I |\n"
                "| 2 | 5887981.pdf | Bid Document Part-II |\n",
                encoding="utf-8",
            )
            (root / "_extracted" / "5904881.md").write_text(
                "# SPECIAL CONDITIONS FOR M&P PROCUREMENT BID DOCUMENT - PART I\n"
                "|0501| (b) audited Annual financial statements for the last 3 years |\n"
                "|0502| (a) A performance statement as in Annexure-1 in last 5 years (c) Annexure-2 |\n"
                "|0503| actual visit to his works/office |\n"
                "|0504| notarized affidavit on a non-judicial stamp paper enclosed as Annexure-A |\n",
                encoding="utf-8",
            )
            (root / "_extracted" / "5887981.md").write_text(
                "CNC Under Floor Wheel Lathe as per specification no. COFMOW/IR/CNC-UFWL (BG)/WITH WORKS/2019\n"
                "Note: NO DEVIATION SHALL BE PERMITTED AGAINST MAJOR PARAMETERS\n"
                "Qualifying Requirement of Tenderers - Clause 0501 (e)\n"
                "1. valid ISO 9001 certificate on the date of closing of tender\n"
                "2. List of past supplies made in last 10 years\n"
                "5. Performance certificate of at least 01 no. of such machine\n"
                "SECTION-VI ANNEXURE-A\n",
                encoding="utf-8",
            )

            for fn in (
                "84499657-Annex_4-E_AffidavitAnnexA.pdf",
                "84499719-Annex_5-A_SupplyList10years.pdf",
                "84500396-Annex_8_SecIVClausewiseSR-EDTP.pdf",
                "84500968-Annex_14_ISO9001Cert.pdf",
                "84501165-Annex_20_TurnoverCertificate.pdf",
            ):
                (root / "bidder_docs" / "21066090" / fn).write_bytes(b"%PDF-1.4\n")

            for fn in (
                "84522690-UdyamCertificate.pdf",
                "84522724-COMPLETEDORDERS-14.11.26.pdf",
            ):
                (root / "bidder_docs" / "21065612" / fn).write_bytes(b"%PDF-1.4\n")

            tech_md = (
                "| Tender No | 16265019 | Closing Date/Time | 01/12/2026 14:30 |\n"
                "| Special Eligibility Criteria |\n"
                "| 1 | Supply to be strictly as per enclosed technical Specification in Bid Document Part-I & II attached with this tender. |\n"
                "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
                "| HYT ENGINEERING [21066090] | Yes | Complied | ( Annex_8 ) |\n"
                "| VIVENTE PRESTIGE [21065612] | Yes | NIL | N/A |\n"
                "| 3 | As per para 0500-Qualifying requirement of tenderers vide clause 0501 to 0504 of Section-I of Bid Document Part-I attached with this tender. |\n"
                "| Bidder's Name | Complied | Bidder's Remarks | Docs. Attached |\n"
                "| HYT ENGINEERING [21066090] | Yes | Complied | ( Annex_13 ) |\n"
                "| VIVENTE PRESTIGE [21065612] | Yes | NIL | NIL |\n"
                "| Make Brand |\n"
                "| HYT ENGINEERING [21066090] | OEM |\n"
                "| VIVENTE PRESTIGE [21065612] | OEM |\n"
            )

            res = checks_common._evaluate_special_eligibility(root, "Bid Document Part-I and Bid Document Part-II", tech_md)
            joined = "\n".join(res["findings"])
            self.assertIn("Extracted Bid Document Requirements", joined)
            self.assertIn("COFMOW/IR/CNC-UFWL (BG)/WITH WORKS/2019", joined)
            self.assertIn("Verified all `5` `Para 0500 / Bid Doc` evidence categories", joined)
            self.assertIn("Missing `Para 0500 / Bid Doc` evidence", joined)
            self.assertIn("Notarized Affidavit", " ".join(res["per_bidder_notes"]["21065612"]))

    def test_profile_bid_doc_criteria_stores_service_and_iso_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "_extracted").mkdir()
            (root / "bidder_docs" / "3001").mkdir(parents=True)
            (root / "bidder_docs" / "3002").mkdir(parents=True)
            (root / "ireps_03_viewDocsDetails.md").write_text(
                "| S.No | File Name | Document Description |\n"
                "| 1 | spec.pdf | Technical Specification |\n",
                encoding="utf-8",
            )
            (root / "_extracted" / "spec.md").write_text("STR / Technical Specification", encoding="utf-8")

            for prof in ("stores_stock", "stores_non_stock"):
                res_st = checks_common._evaluate_profile_bid_doc_criteria(
                    root,
                    prof,
                    "Technical Specification",
                    "",
                    {"3001": "ALPHA STORES", "3002": "BETA STORES"},
                    False,
                    docs_map={"3001": {"uvam_status": "Approved"}, "3002": {}},
                )
                self.assertIn("3002", res_st["per_bidder_notes"])
                self.assertNotIn("3001", res_st["per_bidder_notes"])

            (root / "bidder_docs" / "3001" / "turnover_exp.pdf").write_bytes(b"%PDF-1.4\n")
            (root / "_extracted" / "turnover_exp.md").write_text(
                "Audited balance sheet and turnover certificate; work completion experience certificate",
                encoding="utf-8",
            )
            (root / "bidder_docs" / "3002" / "only_quote.pdf").write_bytes(b"%PDF-1.4\n")
            res_srv = checks_common._evaluate_profile_bid_doc_criteria(
                root,
                "service_works",
                "Service contract with mandatory EPF and ESIC registration",
                "",
                {"3001": "ALPHA SERVICES", "3002": "BETA SERVICES"},
                False,
            )
            self.assertIn("EPF/ESIC Registration", " ".join(res_srv["per_bidder_notes"]["3001"]))
            self.assertIn("Financial Turnover/CA Cert", " ".join(res_srv["per_bidder_notes"]["3002"]))

            (root / "_extracted" / "5904881.md").write_text("|0501| (b) audited financial statements |", encoding="utf-8")
            (root / "_extracted" / "iso_exp.md").write_text(
                "ISO 9001 certificate valid till 15/10/2026", encoding="utf-8"
            )
            (root / "bidder_docs" / "3002" / "iso_exp.pdf").write_bytes(b"%PDF-1.4\n")
            res_iso = checks_common._evaluate_profile_bid_doc_criteria(
                root,
                "mp_turnkey",
                "Bid Document Part-I",
                "| Closing Date/Time | 01/12/2026 14:30 |",
                {"3002": "BETA TURNTKEY"},
                True,
            )
            self.assertTrue(any("ISO 9001 expired" in f for f in res_iso["findings"]))

    def test_eligibility_subcriteria_section_markdown_and_html(self) -> None:
        from tender_audit import auditor

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "_extracted").mkdir()
            (root / "bidder_docs" / "21065612").mkdir(parents=True)
            (root / "ireps_03_viewDocsDetails.md").write_text(
                "| 1 | 5904881.pdf | Bid Document Part-I |\n",
                encoding="utf-8",
            )
            (root / "viewNitPdf_test.md").write_text(
                "Bid Document Part-I and Bid Document Part-II enclosed. Para 0500 qualifying requirement applies.",
                encoding="utf-8",
            )
            (root / "_extracted" / "5904881.md").write_text(
                "# SPECIAL CONDITIONS FOR M&P PROCUREMENT BID DOCUMENT - PART I\n"
                "|0501| (b) audited Annual financial statements for the last 3 years |\n"
                "|0504| notarized affidavit on a non-judicial stamp paper enclosed as Annexure-A |\n",
                encoding="utf-8",
            )
            (root / "bidder_docs" / "21065612" / "84522690-UdyamCertificate.pdf").write_bytes(
                b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj 3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\nxref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n178\n%%EOF"
            )
            tech_md = (
                "| Special Eligibility Criteria |\n"
                "| 3 | As per para 0500-Qualifying requirement of tenderers vide clause 0501 to 0504 of Section-I of Bid Document Part-I attached with this tender. |\n"
                "| VIVENTE PRESTIGE [21065612] | Yes | NIL | NIL |\n"
            )
            (root / "ireps_tech_tabulation.md").write_text(tech_md, encoding="utf-8")
            out_md = checks.build_verified_facts(root)
            md_text = out_md.read_text(encoding="utf-8")
            html_text = auditor.render_markdown_html(md_text, title="Test")
            self.assertIn("## 3A. Eligibility Criteria & Sub-Criteria Breakdown (Para 0500 & Bid Documents)", md_text)
            self.assertIn("| **Para 0500 — Clause `0501`** |", md_text)
            self.assertIn("Eligibility Criteria &amp; Sub-Criteria Breakdown", html_text)

    def test_perf_cert_age_thresholds_and_missing_unreadable_dates(self) -> None:
        from tender_audit.checks_common import _check_iso9001_and_perf_dates, _parse_ddmmyyyy_date

        tech_md = "| Closing Date/Time | 01/12/2026 14:30 |"
        stale_notes = _check_iso9001_and_perf_dates(
            "Performance certificate issued on 01/05/2019 for CNC lathe supply",
            tech_md,
        )
        self.assertTrue(any("5 years" in n.lower() or "older" in n.lower() or "2019" in n for n in stale_notes))

        recent_notes = _check_iso9001_and_perf_dates(
            "Performance certificate issued on 15/06/2023 for CNC lathe supply",
            tech_md,
        )
        self.assertFalse(any("older than 5 years" in n.lower() or "stale" in n.lower() for n in recent_notes))

        missing_date_notes = _check_iso9001_and_perf_dates(
            "Performance certificate enclosed with no date field mentioned",
            tech_md,
        )
        self.assertEqual(missing_date_notes, [])

        self.assertIsNone(_parse_ddmmyyyy_date("not-a-date"))
        self.assertIsNone(_parse_ddmmyyyy_date(""))

    def test_perf_item_relevance_flags_unrelated_equipment(self) -> None:
        from tender_audit.checks_common import _check_perf_item_relevance

        tech_md = "| Item Description | CNC Underfloor Wheel Lathe for Coaching Depot |"
        nit_text = "Supply, installation and commissioning of CNC Underfloor Wheel Lathe."
        unrelated = "Performance certificate for supply of 100 KVA Distribution Transformer and Switchgear."
        warns = _check_perf_item_relevance(unrelated, nit_text, tech_md)
        self.assertEqual(len(warns), 1)
        self.assertIn("⚠️", warns[0])
        self.assertIn("transformer", warns[0].lower())

        related = "Performance certificate for supply and commissioning of Underfloor Wheel Lathe."
        self.assertEqual(_check_perf_item_relevance(related, nit_text, tech_md), [])

    def test_brand_offered_skips_service_items_and_deduplicates_bidders(self) -> None:
        from tender_audit.checks_ireps import _check_brand_offered

        tech_md = """
| Make Brand |

| ItemCode / Group |
| Bidder's Name | Make Brand
| 6528NS01
	(Goods) |
| HYT ENGINEERING COMPANY PVT LTD-PUNE [21066090] | OEM
| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI [21065612] | approved make
| 652802930017
	(Goods) |
| HYT ENGINEERING COMPANY PVT LTD-PUNE [21066090] | Self
| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI [21065612] | approved make
| 823120420010
	(Service) |
| HYT ENGINEERING COMPANY PVT LTD-PUNE [21066090] | -
| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI [21065612] | -
| 823503050010
	(Service) |
| HYT ENGINEERING COMPANY PVT LTD-PUNE [21066090] | -
| VIVENTE PRESTIGE GLOBAL LLP-CHENNAI [21065612] | -
| PO to be placed on |
"""
        out = _check_brand_offered("", tech_md)
        self.assertEqual(len(out), 1)
        self.assertIn("PASS — All `2` bidders declared Make/Brand", out[0])
        self.assertIn("excluded `2` Service item(s)", out[0])
        self.assertNotIn("left Make/Brand blank", out[0])

        # Multi-item Goods blank should count distinct bidders, not raw row count
        tech_blank = """
| Make Brand |
| 6528NS01 (Goods) |
| ALPHA LTD [1001] | -
| BETA LTD [1002] | Self
| 6528NS03 (Goods) |
| ALPHA LTD [1001] | -
| BETA LTD [1002] | Self
"""
        out_blank = _check_brand_offered("", tech_blank)
        self.assertEqual(len(out_blank), 1)
        self.assertIn("⚠️ 1 bidder(s) left Make/Brand blank", out_blank[0])
        self.assertEqual(out_blank[0].count("ALPHA LTD [1001]"), 1)
        self.assertIn("6528NS01", out_blank[0])
        self.assertIn("6528NS03", out_blank[0])

    def test_build_verified_facts_emits_on_progress_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bidder_docs" / "21065612").mkdir(parents=True)
            (root / "viewNitPdf_123.md").write_text("NIT text", encoding="utf-8")
            (root / "ireps_fin_tabulation.md").write_text("| Rank | Bidder |\n| L1 | TEST [21065612] |\n", encoding="utf-8")
            (root / "ireps_tech_tabulation.md").write_text("| Bidder |\n| TEST [21065612] |\n", encoding="utf-8")
            (root / "bidder_docs" / "21065612" / "84522690-UdyamCertificate.pdf").write_bytes(
                b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj 3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\nxref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n178\n%%EOF"
            )
            progress: list[str] = []
            out_md = checks.build_verified_facts(root, on_progress=progress.append)
            self.assertTrue(out_md.is_file())
            self.assertTrue(any("Loading tender inputs" in m for m in progress))
            self.assertTrue(any("Extracting bidder documents" in m for m in progress))
            self.assertTrue(any("84522690-UdyamCertificate.pdf" in m for m in progress))
            self.assertTrue(any("Running deterministic NIT" in m for m in progress))
            self.assertTrue(any("[check 1/17] NIT & eligibility (" in m for m in progress))
            self.assertTrue(any("[check 17/17] finance & capacity risks" in m for m in progress))


if __name__ == '__main__':
    unittest.main()
