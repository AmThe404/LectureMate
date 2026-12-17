"""Real confirmation-card interaction with synthetic Look/model boundaries."""
import threading
import unittest
from unittest.mock import patch

from tests import test_agent_lecture_processing as processing
from tests.test_voice_agent import FakeClient, reply, tool


class LectureProcessingBrowserTests(unittest.TestCase):
    setUp = processing.LectureProcessingActionTests.setUp
    conversation = processing.LectureProcessingActionTests.conversation
    headers = processing.LectureProcessingActionTests.headers
    empty = processing.LectureProcessingActionTests.empty

    def test_confirmation_card_cancel_and_confirm_on_desktop_and_mobile(self):
        from playwright.sync_api import sync_playwright, expect
        from werkzeug.serving import make_server
        from services.voice_agent_service import run_voice_agent
        self.empty()

        provider = FakeClient([
            reply([tool('list_lectures', {**self.source, 'time_scope': 'past', 'limit': 1})]),
            reply(content='最新课次为2026-10-26。'),
            reply([tool('process_lecture', self.source)]), reply(content='已处理完成'),
            reply([tool('process_lecture', self.source)]), reply(content='已处理完成'),
        ])
        server = make_server('127.0.0.1', 0, self.app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch('routes.voice_agent_routes.run_voice_agent', side_effect=
                       lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={'width': 1280, 'height': 800})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.context.add_cookies([{'name': 'session', 'value': self.client.get_cookie('session').value,
                                               'url': f'http://127.0.0.1:{server.server_port}'}])
                    page.goto(f'http://127.0.0.1:{server.server_port}/notes')
                    page.get_by_role('button', name='学习助手').click()
                    page.locator('#agentInput').fill('最新一次课次是什么时候')
                    page.locator('[data-agent-send]').click()
                    expect(page.locator('[data-agent-send]')).to_be_enabled()
                    page.locator('#agentInput').fill('需要')
                    page.locator('[data-agent-send]').click()
                    card = page.locator('[data-action-id]').last
                    expect(card.get_by_role('button', name='确认开始处理')).to_be_visible()
                    for label in ('线性代数B', '2026-10-26', '语音转写', 'API'):
                        expect(card).to_contain_text(label)
                    self.assertEqual(self.service.list_owned(self.owner), [])
                    card.get_by_role('button', name='取消', exact=True).click()
                    expect(card).to_contain_text('已取消')
                    self.assertEqual(self.service.list_owned(self.owner), [])
                    page.set_viewport_size({'width': 375, 'height': 800})
                    page.locator('#agentInput').fill('开始处理这次课')
                    page.locator('[data-agent-send]').click()
                    card = page.locator('[data-action-id]').last
                    expect(card.get_by_role('button', name='确认开始处理')).to_be_visible()
                    card.get_by_role('button', name='确认开始处理').click()
                    expect(card).to_contain_text('已提交后台队列')
                    self.assertEqual(len(self.service.list_owned(self.owner)), 1)
                    self.assertEqual(self.enqueued, [self.service.list_owned(self.owner)[0]['id']])
                    self.assertEqual(errors, [])
                finally:
                    browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
