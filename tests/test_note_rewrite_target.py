import unittest

from services.note_rewrite_target import TargetError, resolve_target, validate_replacement


class RewriteTargetTests(unittest.TestCase):
    def test_paragraphs_follow_blocks_and_preserve_exact_offsets(self):
        source = '# 标题\r\n\r\n首段\r\n软换行。\r\n\r\n- 列表\r\n  续行\r\n\r\n  列表第二段\r\n\r\n```md\r\n假段落\r\n# 假标题\r\n```\r\n\r\n$$\r\nx=1\r\n\r\ny=2\r\n$$\r\n\r\n第二段。\r\n\r\n末段。\r\n'
        for index, text in [(1, '首段\r\n软换行。'), (2, '第二段。'), (-1, '末段。')]:
            target = resolve_target(source, 'paragraph', paragraph_index=index)
            self.assertEqual(target['text'], text)
            self.assertEqual(source[target['start']:target['end']], text)
        with self.assertRaises(TargetError):
            resolve_target(source, 'paragraph', paragraph_index=4)

    def test_opaque_blocks_are_not_paragraphs(self):
        source = ('Title\n=====\n\n> quote\ncontinued quote\n\n'
                  '| A | B |\n| --- | --- |\n| 1 | 2 |\n\n'
                  '    code\n\n    more code\n\n<div>\nhtml\n</div>\n\n'
                  '[ref]: https://example.test\n\n---\n\n正文。')
        self.assertEqual(resolve_target(source, 'paragraph', paragraph_index=1)['text'], '正文。')
        with self.assertRaises(TargetError):
            resolve_target(source, 'paragraph', paragraph_index=2)

    def test_repeated_text_and_unicode_selection_uses_offsets(self):
        source = '😀重复。\n\n重复。'
        target = resolve_target(source, 'selection', selection={'start': 6, 'end': 9, 'text': '重复。'})
        self.assertEqual(target['start'], 6)
        with self.assertRaises(TargetError):
            resolve_target(source, 'selection', selection={'start': 8, 'end': 11, 'text': '重复。'})

    def test_cross_paragraph_selection_and_stale_or_complex_rejection(self):
        source = '首段内容。\n\n第二段。\n\n```py\nprint(1)\n```'
        target = resolve_target(source, 'selection', selection={'start': 2, 'end': 10, 'text': source[2:10]})
        self.assertEqual(target['text'], source[2:10])
        for start, end in [(0, len(source)), (19, 24)]:
            with self.assertRaises(TargetError):
                resolve_target(source, 'selection', selection={'start': start, 'end': end, 'text': source[start:end]})
        with self.assertRaises(TargetError):
            resolve_target('**重点**', 'selection', selection={'start': 1, 'end': 4, 'text': '*重点'})

    def test_sections_keep_heading_and_follow_hierarchy(self):
        source = '# 文档\n\n开场。\n\n## 系统设计\n\n正文。\n\n### 子节\n\n子内容。\n\n## 实验结果\n\n结果。\n'
        target = resolve_target(source, 'section', section_title='系统设计')
        self.assertEqual(target['text'], '正文。\n\n### 子节\n\n子内容。')
        self.assertEqual(resolve_target(source, 'section', section_index=2)['text'], '结果。')
        validate_replacement(target, '新的正文。\n\n### 子节\n\n新的内容。')
        with self.assertRaises(TargetError):
            validate_replacement(target, '丢失子标题。')
        with self.assertRaises(TargetError):
            resolve_target(source + '\n## 系统设计\n\n其他。', 'section', section_title='系统设计')

    def test_replacement_cannot_create_new_markdown_blocks_for_paragraph(self):
        target = resolve_target('正文。', 'paragraph', paragraph_index=1)
        validate_replacement(target, '更好的正文。')
        for value in ['# 新标题', '```\n代码\n```', '新段。\n\n额外段落。', '$$\nx=1\n$$']:
            with self.assertRaises(TargetError):
                validate_replacement(target, value)
        self.assertIsNone(resolve_target('正文', 'note'))

    def test_nested_list_headings_and_fences_are_not_document_targets(self):
        source = '- 项目\n\n  ## 嵌套标题\n\n  ```py\n  代码\n  ```\n\n正文。\n    缩进软换行。\n\n末段。'
        self.assertEqual(resolve_target(source, 'paragraph', paragraph_index=1)['text'], '正文。\n    缩进软换行。')
        self.assertEqual(resolve_target(source, 'paragraph', paragraph_index=2)['text'], '末段。')
        with self.assertRaises(TargetError):
            resolve_target(source, 'section', section_title='嵌套标题')


if __name__ == '__main__':
    unittest.main()
