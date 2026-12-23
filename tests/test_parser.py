import json
import tempfile
import unittest
from pathlib import Path

import pymupdf

from tender_audit import parser


def _make_text_pdf(path: Path, text: str) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.save(path)
    doc.close()


class TestCommonDocsDeduplication(unittest.TestCase):
    def test_extract_folder_reuses_common_docs_and_refreshes_once_on_force(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            common_dir = base / "_common_docs"
            common_dir.mkdir()
            _make_text_pdf(
                common_dir / "IRS_Conditions_of_Contract.pdf",
                "Clause 20 Code of Integrity standard railway conditions text exceeding fifty characters.",
            )
            _make_text_pdf(
                common_dir / "Annexure-E.pdf",
                "Annexure E Integrity Pact declaration text exceeding fifty characters for extraction.",
            )
            manifest = {
                "version": 1,
                "common_attachments": [
                    {
                        "canonical_file": "IRS_Conditions_of_Contract.pdf",
                        "match_patterns": [r"irs\s+conditions\s+of\s+contract"],
                    },
                    {
                        "canonical_file": "Annexure-E.pdf",
                        "match_patterns": [r"^annexure[-\s]*e$"],
                    },
                ],
            }
            (common_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            tender_dir = base / "03269999"
            tender_dir.mkdir()
            # Dummy 1-byte PDFs in tender folder to prove parser reuses _common_docs instead of opening local file
            (tender_dir / "IRS Conditions of Contract_2025.pdf").write_bytes(b"%PDF-1.4 dummy")
            (tender_dir / "Annexure_E.pdf").write_bytes(b"%PDF-1.4 dummy")

            outputs = parser.extract_folder(tender_dir, force=True)
            self.assertEqual(len(outputs), 2)

            irs_md = (tender_dir / "_extracted" / "IRS Conditions of Contract_2025.md").read_text(encoding="utf-8")
            ann_md = (tender_dir / "_extracted" / "Annexure_E.md").read_text(encoding="utf-8")
            self.assertTrue(irs_md.startswith("<!-- Shared from _common_docs/IRS_Conditions_of_Contract.pdf -->"))
            self.assertIn("Clause 20 Code of Integrity", irs_md)
            self.assertTrue(ann_md.startswith("<!-- Shared from _common_docs/Annexure-E.pdf -->"))
            self.assertIn("Annexure E Integrity Pact", ann_md)

            summary_path = tender_dir / "_extracted" / parser.SUMMARY_FILENAME
            self.assertTrue(summary_path.is_file())
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["total_pdfs_found"], 2)
            self.assertEqual(summary["counts"]["reused_common_docs"], 2)
            self.assertEqual(summary["counts"]["failed"], 0)

    def test_common_docs_refresh_only_extracts_matched_canonical_pdf(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            common_dir = base / "_common_docs"
            common_dir.mkdir()
            _make_text_pdf(
                common_dir / "Annexure-E.pdf",
                "Annexure E Integrity Pact declaration text exceeding fifty characters for extraction.",
            )
            # Unreferenced corrupt PDF should never be touched when only Annexure-E is matched
            (common_dir / "Unused_Heavy.pdf").write_bytes(b"not a valid pdf")
            manifest = {
                "version": 1,
                "common_attachments": [
                    {
                        "canonical_file": "Annexure-E.pdf",
                        "match_patterns": [r"^annexure[-\s]*e$"],
                    }
                ],
            }
            (common_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            tender_dir = base / "03267777"
            tender_dir.mkdir()
            (tender_dir / "Annexure_E.pdf").write_bytes(b"%PDF-1.4 dummy")

            outputs = parser.extract_folder(tender_dir, force=False)
            self.assertEqual([p.name for p in outputs], ["Annexure_E.md"])
            self.assertTrue((common_dir / "_extracted" / "Annexure-E.md").is_file())
            self.assertFalse((common_dir / "_extracted" / "Unused_Heavy.md").exists())
            self.assertFalse((common_dir / "_extracted" / parser.SUMMARY_FILENAME).exists())

    def test_extract_folder_records_boilerplate_cached_and_failed_pdfs(self):
        with tempfile.TemporaryDirectory() as td:
            tender_dir = Path(td) / "03268888"
            tender_dir.mkdir()
            _make_text_pdf(
                tender_dir / "valid_doc.pdf",
                "Valid tender document text exceeding fifty characters for extraction test.",
            )
            (tender_dir / "AboutUs.pdf").write_bytes(b"%PDF-1.4 boilerplate")
            (tender_dir / "corrupt_doc.pdf").write_bytes(b"not a valid pdf file")

            outputs = parser.extract_folder(tender_dir, force=True)
            self.assertEqual([p.name for p in outputs], ["valid_doc.md"])

            summary_path = tender_dir / "_extracted" / parser.SUMMARY_FILENAME
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["total_pdfs_found"], 3)
            self.assertEqual(
                summary["counts"],
                {"extracted": 1, "cached": 0, "reused_common_docs": 0, "ignored_boilerplate": 1, "failed": 1},
            )
            self.assertEqual(summary["ignored_boilerplate"], ["AboutUs.pdf"])
            self.assertEqual(summary["failed"][0]["file"], "corrupt_doc.pdf")

            # Second pass without force should mark valid_doc.pdf as cached
            parser.extract_folder(tender_dir, force=False)
            summary2 = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary2["counts"]["cached"], 1)
            self.assertEqual(summary2["counts"]["extracted"], 0)


if __name__ == "__main__": 
    unittest.main()
