import unittest

from services.note_rewrite_target import (
    TargetError, resolve_target, validate_edit_replacement, validate_replacement,
)


class NoteEditTargetTests(unittest.TestCase):
    def test_numbered_standalone_titles_and_explicit_numbers(self):
        source = '# 线性代数\n\n一、基础\n\n基础。\n\n**六、范德蒙德行列式**\n\n原文。\n\n七、应用\n\n应用。'
        target = resolve_target(source, 'section', section_title='六、范德蒙德行列式')
        self.assertEqual(target['text'], '原文。')
        self.assertEqual(target, resolve_target(source, 'section', section_index=6))
        self.assertEqual(source[target['start']:target['end']], target['text'])

    def test_numbered_titles_inside_opaque_blocks_are_not_targets(self):
        source = ('```md\n六、代码标题\n```\n\n- 列表\n\n  六、嵌套标题\n\n'
                  '$$\n六、公式标题\n$$\n\n正文。')
        for title in ['六、代码标题', '六、嵌套标题', '六、公式标题']:
            with self.subTest(title=title), self.assertRaises(TargetError):
                resolve_target(source, 'section', section_title=title)

    def test_duplicate_title_and_number_are_ambiguous(self):
        for source, args in [
            ('六、公式\n\n甲。\n\n六、公式\n\n乙。', {'section_title': '六、公式'}),
            ('## 六、公式\n\n甲。\n\n## 六、例子\n\n乙。', {'section_index': 6}),
        ]:
            with self.subTest(source=source), self.assertRaises(TargetError) as error:
                resolve_target(source, 'section', **args)
            self.assertEqual(error.exception.code, 'NOTE_SECTION_AMBIGUOUS')

    def test_edit_accepts_expansion_but_cannot_escape_parent_section(self):
        target = resolve_target('## 六、公式\n\n原文。\n\n## 七、其他\n\n后文。', 'section', section_index=6)
        expansion = '先解释。\n\n$$x_i^2$$\n\n### 计算示例\n\n例子。'
        validate_edit_replacement(target, expansion)
        with self.assertRaises(TargetError):
            validate_replacement(target, expansion)
        for text in ['## 新章节\n\n内容。', '# 新文档\n\n内容。', '七、越界\n\n内容。', '```py\nx=1']:
            with self.subTest(text=text), self.assertRaises(TargetError):
                validate_edit_replacement(target, text)

    def test_paragraph_edit_can_expand_to_multiple_blocks(self):
        target = resolve_target('原文。\n\n其他。', 'paragraph', paragraph_index=1)
        validate_edit_replacement(target, '解释。\n\n$$x=1$$\n\n```py\nx=1\n```')
        with self.assertRaises(TargetError):
            validate_replacement(target, '解释。\n\n第二段。')

    def test_paragraph_inside_section_cannot_introduce_parent_heading(self):
        target = resolve_target('## 课程\n\n原文。', 'paragraph', paragraph_index=1)
        validate_edit_replacement(target, '解释。\n\n### 例子\n\n例子。')
        with self.assertRaises(TargetError):
            validate_edit_replacement(target, '## 越界章节\n\n内容。')
