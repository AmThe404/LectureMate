import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]


class NoteDetailExportTemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = (ROOT / "templates" / "note_detail.html").read_text(encoding="utf-8")
        cls.script = (ROOT / "static" / "js" / "note_detail.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")

    def test_look_detail_keeps_the_four_result_sections_without_raw_entries(self):
        for section in ("lookAnalysisSection", "lookNoticesSection", "lookMarkdown", "lookSlidesSection"):
            self.assertIn(f'id="{section}"', self.template)
        for entry in ("lookTimeline", "lookTranscript", "原始转写", "时间线"):
            self.assertNotIn(entry, self.template)
        self.assertNotIn("renderTimeline", self.script)
        self.assertNotIn("/transcript`", self.script)

    def test_export_control_is_in_heading_and_reports_errors_accessibly(self):
        self.assertLess(self.template.index('id="lookExportButton"'), self.template.index('id="lookAnalysisSection"'))
        self.assertEqual(self.template.count('id="lookExportButton"'), 1)
        self.assertIn('id="lookEditLink"', self.template)
        self.assertIn('id="lookReturnLink"', self.template)
        self.assertNotIn('返回笔记列表', self.template)
        from app import app
        with app.test_request_context():
            rendered = app.jinja_env.get_template("note_detail.html").render(note_id="note")
        self.assertNotIn("返回课程", rendered)
        self.assertIn('id="lookExportState"', self.template)
        self.assertIn('aria-live="polite"', self.template)
        self.assertIn("/export?format=zip", self.script)
        for status in ("401", "403", "409", "410", "422"):
            self.assertIn(status, self.script)

    def test_export_layout_adapts_to_narrow_screens(self):
        self.assertIn(".note-detail-actions", self.css)
        self.assertIn("@media (max-width: 720px)", self.css)
        self.assertIn("body[data-page=\"note-detail\"] .look-note-heading", self.css)


if __name__ == "__main__":
    unittest.main()
