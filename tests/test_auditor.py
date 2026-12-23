import unittest

from tender_audit import auditor


class TestAuditorPureHelpers(unittest.TestCase):
    def test_collapse_table_row_subbullets_merges_multiline_cells(self) -> None:
        md = (
            "| Check | Finding |\n"
            "| --- | --- |\n"
            "| **EMD** | Summary"
            "\n  - Bidder A paid"
            "\n  - Bidder B exempt |\n"
            "Normal paragraph"
        )
        collapsed = auditor._collapse_table_row_subbullets(md)
        self.assertIn("| **EMD** | Summary<br>• Bidder A paid<br>• Bidder B exempt |", collapsed)
        self.assertTrue(collapsed.endswith("Normal paragraph"))

    def test_render_markdown_html_links_and_highlight_rows(self) -> None:
        md = (
            "| Rank | Bidder | Link |\n"
            "| --- | --- | --- |\n"
            "| L1 | ACME [Top-3] | [Doc](file:///tmp/a.pdf) |\n"
            "| L2 | BETA [Dev-Qual] | [Web](https://example.org) |\n"
            "| L3 | GAMMA [MSE-Pref] | [Rel](bidder_docs/1.pdf) |\n"
        )
        html = auditor.render_markdown_html(md, title="Sample Report")
        self.assertIn("<title>Sample Report</title>", html)
        self.assertIn('href="file:///tmp/a.pdf" target="_blank" rel="noopener noreferrer"', html)
        self.assertIn('href="https://example.org" target="_blank" rel="noopener noreferrer"', html)
        self.assertIn('<tr class="row-top3">', html)
        self.assertIn('<tr class="row-dev-qual">', html)
        self.assertIn('<tr class="row-mse-pref">', html)

    def test_render_tcm_anchored_html_adds_deduplicated_anchors(self) -> None:
        tc_text = (
            "Section 1.0 Brief History\n"
            "Details here\n"
            "1.0 Repeated heading should not duplicate anchor\n"
            "Note #4 Finance observation\n"
            "Note #4 Repeated note\n"
        )
        html = auditor.render_tcm_anchored_html(tc_text, title="TCM View")
        self.assertIn('<span id="tcm-sec-1-0"></span>', html)
        self.assertEqual(html.count('id="tcm-sec-1-0"'), 1)
        self.assertIn('<span id="tcm-note-4"></span>', html)
        self.assertEqual(html.count('id="tcm-note-4"'), 1)

    def test_build_eval_prompt_strips_html_comments(self) -> None:
        facts = "<!-- internal marker -->\n# Verified Facts\n- L1 rate Rs. 100"
        prompt = auditor._build_eval_prompt(facts)
        self.assertNotIn("internal marker", prompt)
        self.assertIn("<verified_facts>", prompt)
        self.assertIn("- L1 rate Rs. 100", prompt)
        self.assertIn("Finance Member", prompt)


if __name__ == "__main__":
    unittest.main()
