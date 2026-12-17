import unittest
from pathlib import Path
from unittest.mock import patch

from services.llm.business import generate_lecture_notes


PROJECT_ROOT = Path(__file__).parents[1]


class NoteDetailMarkdownRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = (PROJECT_ROOT / "templates" / "note_detail.html").read_text(encoding="utf-8")
        cls.script = (PROJECT_ROOT / "static" / "js" / "note_detail.js").read_text(encoding="utf-8")
        cls.renderer = (PROJECT_ROOT / "static" / "js" / "markdown_math.js").read_text(encoding="utf-8")

    def test_template_loads_markdown_and_katex_before_note_detail_script(self):
        marked = self.template.index("marked.umd.js")
        purifier = self.template.index("purify.min.js")
        katex = self.template.index("katex.min.js")
        shared_renderer = self.template.index("js/markdown_math.js")
        note_detail = self.template.index("js/note_detail.js")

        self.assertLess(marked, purifier)
        self.assertLess(purifier, katex)
        self.assertLess(katex, shared_renderer)
        self.assertLess(shared_renderer, note_detail)

    def test_dynamic_note_rendering_uses_shared_math_token_renderer(self):
        request_note = self.script.index("request(`/api/notes/${encodeURIComponent(noteId)}`)")
        render_look = self.script.index("if (note.source_type === \"look\") renderLook(note)")
        self.assertLess(request_note, render_look)
        self.assertIn("renderMarkdown(note.content || note.notes_markdown)", self.script)
        self.assertIn("window.LectureMateMarkdownMath.render(target, source", self.script)
        self.assertIn('left: "$$", right: "$$", display: true', self.renderer)
        self.assertIn('left: "$", right: "$", display: false', self.renderer)
        self.assertIn('left: "\\\\(", right: "\\\\)"', self.renderer)
        self.assertIn('left: "\\\\[", right: "\\\\]"', self.renderer)
        sanitize = self.renderer.index("window.DOMPurify.sanitize(parser.parse(source)")
        render_math = self.renderer.index("window.katex.render(")
        self.assertLess(sanitize, render_math)
        self.assertIn("trust: false", self.renderer)

    def test_iddots_uses_ascending_dots_macro_without_rewriting_markdown(self):
        self.assertIn('"\\\\iddots": "\\\\mathinner{\\\\text{⋰}}"', self.script)
        self.assertIn('const source = typeof markdown === "string" ? markdown : "";', self.script)
        self.assertNotIn('.replace(/\\\\iddots', self.script)

    def test_markdown_math_styles_scroll_only_block_formulas(self):
        css = (PROJECT_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".markdown-content .katex-display", css)
        self.assertIn("overflow-x: auto", css)
        self.assertIn(".markdown-content .katex-display > .katex", css)
        self.assertIn("white-space: nowrap", css)
        self.assertIn('body[data-page="note-detail"] .app-navbar', css)
        self.assertIn("flex-wrap: wrap", css)

    def test_code_blocks_and_inline_code_are_excluded_from_math_rendering(self):
        self.assertIn('target.closest("pre, code, kbd, textarea, script, style, noscript, option")', self.renderer)

    @patch("services.llm.business._llm_text_completion", return_value="# 笔记")
    def test_notes_prompt_separates_knowledge_from_student_notifications(self, completion):
        transcript = "考试例题讲解行列式。第一章作业周五提交，在课堂派交。"
        result = generate_lecture_notes(transcript, "课堂讲解")
        prompt, content = completion.call_args.args
        self.assertIn("只保留课程知识", prompt)
        self.assertIn("不得生成“课堂通知与作业提醒”", prompt)
        self.assertIn("重要通知", prompt)
        self.assertIn("作业题或考试例题", prompt)
        self.assertIn("不能因出现“作业”“考试”", prompt)
        self.assertIn(transcript, content)
        self.assertEqual(result, "# 笔记")

    @patch("services.llm.business._llm_text_completion", return_value="# 笔记")
    def test_lecture_note_prompt_omits_slide_reference_hints(self, completion):
        transcript = "老师说可以参考五分钟前后的幻灯片，并讲解了矩阵乘法。"
        timeline = "00:00:00-00:05:00：矩阵乘法"
        generate_lecture_notes(transcript, timeline)

        prompt, content = completion.call_args.args
        self.assertIn("省略按时间提示查阅幻灯片或课件的语句", prompt)
        self.assertEqual(content, f"## 时间线\n{timeline}\n\n## 转写\n{transcript}")

    @patch("services.llm.business._llm_text_completion", return_value="# 笔记")
    def test_lecture_note_prompt_prioritizes_paragraphs_and_reserves_lists_for_independent_items(self, completion):
        generate_lecture_notes("课堂转写", "课堂讲解")

        prompt = completion.call_args.args[0]
        self.assertIn("正文以自然段落为主体", prompt)
        self.assertIn("逻辑相连的句子整合为连贯的一个或多个自然段", prompt)
        self.assertIn("列表只用于多个相互独立的知识要点", prompt)
        self.assertIn("操作流程或解题步骤", prompt)
        self.assertIn("完整保留重要概念、定义、公式及推导", prompt)

    @patch("services.llm.business._llm_text_completion", return_value="# 笔记")
    def test_lecture_note_prompt_requires_standard_math_delimiters(self, completion):
        generate_lecture_notes("课堂转写", "00:00:00-00:05:00：内容")

        prompt = completion.call_args.args[0]
        self.assertIn("行内公式使用 $...$", prompt)
        self.assertIn("独立公式使用 $$...$$", prompt)
        self.assertIn("不得使用 \\(...\\) 或 \\[...\\]", prompt)


if __name__ == "__main__":
    unittest.main()
