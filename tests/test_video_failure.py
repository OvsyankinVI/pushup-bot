import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.analysis_worker import process_attempt


@patch('app.analysis_worker.log_exception')
class Failure(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = AsyncMock()
        self.bot.get_file.side_effect = RuntimeError('private detail')
        self.db = Mock()
        self.db.member.return_value = {'display_name': 'Иван <А> & Б'}
        self.attempt = dict(id=17, chat_id=-42, telegram_user_id=99, telegram_message_id=5,
                            telegram_file_id='x', report_date='2026-12-24', status='processing')

    async def process(self):
        await process_attempt(SimpleNamespace(bot=self.bot),
                              SimpleNamespace(admin_telegram_id=10), self.db, self.attempt)

    async def test_only_final_transition(self, log):
        for result in ([], [{'status':'processing'}], [{'status':'accepted'}]):
            self.db.retry_or_fail_pushup_attempt.return_value = result
            await self.process()
        self.bot.send_message.assert_not_awaited()
        self.db.retry_or_fail_pushup_attempt.return_value = [{'status':'failed'}]
        await self.process()
        group, admin = self.bot.send_message.await_args_list
        self.assertEqual(group.kwargs['chat_id'], -42)
        self.assertEqual(group.kwargs['reply_to_message_id'], 5)
        self.assertTrue(group.kwargs['allow_sending_without_reply'])
        self.assertEqual(group.kwargs['parse_mode'], 'HTML')
        text = group.kwargs['text']
        self.assertIn('<a href="tg://user?id=99">Иван &lt;А&gt; &amp; Б</a>', text)
        self.assertEqual(len(text.splitlines()),4)
        self.assertIn('24.12.2026', text)
        self.assertIn('администратора', text)
        self.assertNotIn('RuntimeError', text)
        self.assertEqual(admin.kwargs['chat_id'], 10)
        self.assertIn('RuntimeError', admin.kwargs['text'])

    async def test_expired_job_not_reprocessed(self, log):
        self.attempt['status'] = 'failed'
        await self.process()
        self.bot.get_file.assert_not_awaited()
        self.db.retry_or_fail_pushup_attempt.assert_not_called()
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_group_failure_preserves_admin_alert(self, log):
        self.db.retry_or_fail_pushup_attempt.return_value = [{'status':'failed'}]
        self.db.member.side_effect = TimeoutError()
        self.bot.send_message.side_effect = [TimeoutError(), None]
        await self.process()
        self.assertIn('tg://user?id=99',self.bot.send_message.await_args_list[0].kwargs['text'])
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],10)
