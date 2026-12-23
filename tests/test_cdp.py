import json
import tempfile
import unittest
from pathlib import Path

from tender_audit import cdp


class TestCdpPureHelpers(unittest.TestCase):
    def test_html_to_text_extracts_tables_and_strips_scripts(self) -> None:
        html = (
            "<html><head><style>.x{color:red}</style><script>alert(1)</script></head>"
            "<body><h1>Tender</h1><table><tr><th>Bidder</th><th>Rate</th></tr>"
            "<tr><td>ACME LTD</td><td>1250.00</td></tr></table>"
            "<noscript>hidden</noscript></body></html>"
        )
        text = cdp._html_to_text(html)
        self.assertIn("Tender", text)
        self.assertIn("| Bidder", text)
        self.assertIn("| ACME LTD", text)
        self.assertIn("| 1250.00", text)
        self.assertNotIn("alert(1)", text)
        self.assertNotIn("color:red", text)
        self.assertNotIn("hidden", text)

    def test_filename_from_response_prefers_content_disposition(self) -> None:
        name = cdp._filename_from_response(
            "https://www.ireps.gov.in/download.do?id=42",
            {"content-disposition": 'attachment; filename="NIT Copy (2026).pdf"'},
            1,
        )
        self.assertEqual(name, "NIT_Copy__2026_.pdf")

        utf8_name = cdp._filename_from_response(
            "https://www.ireps.gov.in/download.do",
            {"content-disposition": "attachment; filename*=UTF-8''Annex%205%20Doc.pdf"},
            2,
        )
        self.assertEqual(utf8_name, "Annex_5_Doc.pdf")

    def test_filename_from_response_falls_back_to_url_or_index(self) -> None:
        self.assertEqual(
            cdp._filename_from_response("https://example.org/files/PO%20123.pdf", {}, 3),
            "PO_123.pdf",
        )
        self.assertEqual(
            cdp._filename_from_response("https://example.org/", {}, 7),
            "document_7",
        )

    def test_safe_stem_sanitizes_url_path(self) -> None:
        self.assertEqual(
            cdp._safe_stem("https://www.ireps.gov.in/epsr/viewNitPdf.do?nitId=12", "fallback"),
            "viewNitPdf",
        )
        self.assertEqual(
            cdp._safe_stem("https://www.ireps.gov.in/", "fallback_name"),
            "fallback_name",
        )

    def test_common_nit_attachments_to_skip_matches_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            common_dir = base / "_common_docs"
            common_dir.mkdir()
            (common_dir / "IRS_Conditions_of_Contract.pdf").write_bytes(b"%PDF-1.4")
            manifest = {
                "version": 1,
                "common_attachments": [
                    {
                        "canonical_file": "IRS_Conditions_of_Contract.pdf",
                        "match_patterns": [r"irs\s+conditions\s+of\s+contract"],
                    }
                ],
            }
            (common_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            tender_dir = base / "03269001"
            tender_dir.mkdir()

            md_text = (
                "| 1 | 5887981.pdf | IRS Conditions of Contract 2025 |\n"
                "| 2 | 5887982.pdf | Special Technical Specification |\n"
            )
            skipped = cdp._common_nit_attachments_to_skip(md_text, tender_dir)
            self.assertEqual(skipped, {"5887981.pdf"})

    def test_extract_uvam_item_id_prefers_nit_over_tech_tab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "_extracted").mkdir()
            (root / "_extracted" / "viewNitPdf_100.md").write_text(
                "UVAM Item ref. Item Id: 3100584\nSub Item Id: 310058401\n",
                encoding="utf-8",
            )
            (root / "ireps_tech_tabulation.md").write_text(
                "RDSO Item ID: 9999999\n",
                encoding="utf-8",
            )
            self.assertEqual(cdp.extract_uvam_item_id(root), "3100584")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ireps_tech_tabulation.md").write_text(
                "Eligibility: U-VAM ID - 4100222",
                encoding="utf-8",
            )
            self.assertEqual(cdp.extract_uvam_item_id(root), "4100222")


if __name__ == "__main__":
    unittest.main()
