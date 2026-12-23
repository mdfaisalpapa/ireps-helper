import json
import tempfile
import unittest
from pathlib import Path

from tender_audit import draft_tcm


class TestDraftTcm(unittest.TestCase):
    def test_load_kb_returns_default_when_missing_or_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            common_dir = base / "_common_docs"
            common_dir.mkdir()
            (common_dir / "manifest.json").write_text("{}", encoding="utf-8")
            tender_dir = base / "03269991"
            tender_dir.mkdir()

            kb = draft_tcm._load_kb(tender_dir)
            self.assertEqual(kb, {"version": 1, "tenders": {}, "lessons_learned": []})

            (common_dir / "tcm_knowledge_base.json").write_text("{broken json", encoding="utf-8")
            kb_corrupt = draft_tcm._load_kb(tender_dir)
            self.assertEqual(kb_corrupt, {"version": 1, "tenders": {}, "lessons_learned": []})

    def test_generate_draft_tcm_creates_md_and_html(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            common_dir = base / "_common_docs"
            common_dir.mkdir()
            (common_dir / "manifest.json").write_text("{}", encoding="utf-8")
            tender_dir = base / "03269992"
            (tender_dir / "_extracted").mkdir(parents=True)

            (tender_dir / "_extracted" / "viewNitPdf_1.md").write_text(
                "| Tender No | 03269992 |\n"
                "| Tender Title | Supply of Axle Box Bearing |\n"
                "| Closing Date Time | 15/12/2026 14:30 |\n"
                "| 1 | 31005840 | Axle Box Bearing |\n"
                "Item Id: 3100584\n",
                encoding="utf-8",
            )
            (tender_dir / "ireps_fin_tabulation.md").write_text(
                "| S.No | Bidder | Bid ID | Rank | Net Rate |\n"
                "| 1 | ALPHA RAIL LTD [21000111] | 21000111 | L1 | 1000.00 |\n",
                encoding="utf-8",
            )
            (tender_dir / "ireps_tech_tabulation.md").write_text(
                "| Make Brand |\n| 31005840 (Goods) |\n| ALPHA RAIL LTD [21000111] | Self |\n",
                encoding="utf-8",
            )
            (tender_dir / "eoffice_file_text.md").write_text(
                "Computer No: 554433\nFile No: SR-HQ0STORES/2026/01\n",
                encoding="utf-8",
            )

            md_path = draft_tcm.generate_draft_tcm(tender_dir)
            self.assertEqual(md_path, tender_dir / "DRAFT_TCM.md")
            self.assertTrue(md_path.is_file())
            self.assertTrue((tender_dir / "DRAFT_TCM.html").is_file())
            md_content = md_path.read_text(encoding="utf-8")
            self.assertIn("03269992", md_content)
            self.assertIn("Supply of Axle Box Bearing", md_content)
            self.assertIn("## 7. Undertaking & Signatures", md_content)

    def test_learn_from_tcm_validates_and_updates_kb(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            common_dir = base / "_common_docs"
            common_dir.mkdir()
            (common_dir / "manifest.json").write_text("{}", encoding="utf-8")
            tender_dir = base / "03269993"
            (tender_dir / "_extracted").mkdir(parents=True)

            with self.assertRaises(FileNotFoundError):
                draft_tcm.learn_from_tcm(tender_dir)

            (tender_dir / "_extracted" / "viewNitPdf_1.md").write_text(
                "| 1 | 31005840 | Item |\nItem Id: 3100584\n",
                encoding="utf-8",
            )
            (tender_dir / "VERIFIED_FACTS.md").write_text(
                "- **Check A**: **⚠️ REVIEW** sample warning\n",
                encoding="utf-8",
            )
            tc_body = (
                "Tender No: 03269993\n"
                "Closing Date/Time: 15/12/2026\n"
                "Current Status	Approved\n"
                "LPR Details	PO 01250011 dated 01/06/2025 @ Rs. 950 each\n"
                "Recommendations: The Tender Committee recommends placing bulk order on L1 approved vendor "
                "ALPHA RAIL LTD at Rs. 960 each as rates are reasonable compared to LPR and vetted estimate. "
                "All eligibility, Make in India, and financial checks are satisfied.\n"
            )
            (tender_dir / "01_TC_Minutes_Page.md").write_text(tc_body, encoding="utf-8")

            kb_path = draft_tcm.learn_from_tcm(tender_dir)
            self.assertEqual(kb_path, common_dir / "tcm_knowledge_base.json")
            kb = json.loads(kb_path.read_text(encoding="utf-8"))
            self.assertIn("03269993", kb["tenders"])
            entry = kb["tenders"]["03269993"]
            self.assertEqual(entry["uvam_id"], "3100584")
            self.assertEqual(entry["closing_date"], "15/12/2026")


if __name__ == "__main__":
    unittest.main()
