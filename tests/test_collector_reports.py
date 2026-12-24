import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.debt_service import deliver_events, event_text, claim
from app.summaries import format_summary, format_daily_debt, skip_midnight, message_parts


class Reports(unittest.TestCase):
    def setUp(self):
        self.members = [dict(telegram_user_id=1, display_name='Иван'),
                        dict(telegram_user_id=2, display_name='Пётр')]
        self.sick = {2: dict(starts_on='2026-12-23', ends_on='2026-12-25')}
        self.debts = [dict(telegram_user_id=2, members={'display_name': 'Пётр'},
                           report_date=f'2026-12-{day}') for day in (20, 21)]

    def test_footer(self):
        reports = [format_daily_debt(self.members, {1:20}, 20, self.sick, self.debts)]
        for kind in ('today', 'evening', 'midnight'):
            reports.append(format_summary(self.members, {1}, date(2026, 12, 24), kind,
                                          {1:20}, {1:3}, 20, self.sick, self.debts))
        for report in reports:
            self.assertLess(report.index('На больничном'), report.index('Должники'))
            self.assertTrue(report.endswith('Пётр — 20.12.26, 21.12.26'))
            self.assertEqual(report.count('2026-12-25'), 1)

    def test_skip(self):
        for kind, debts, expected in [('midnight', [], True), ('midnight', self.debts, False),
                                      ('evening', [], False), ('midnight', None, False)]:
            self.assertEqual(skip_midnight(kind, self.members, {1:20}, 20, self.sick, debts), expected)

    def test_split(self):
        text = '\n'.join(['💪 Иван']*1000)
        parts = list(message_parts(text))
        self.assertEqual('\n'.join(parts), text)
        self.assertTrue(all(len(p)<=3900 for p in parts))

    def test_copy(self):
        debt = dict(self.debts[0], actual_count=10, daily_norm=20)
        text = event_text({'event_type':'reminded'}, debt, 'Иван')
        for word in ('Иван','Пётр','20.12.2026','10 из 20'):
            self.assertIn(word, text)
        self.assertIn('Штраф оплачен', event_text({'event_type':'paid'}, debt, ''))


class Delivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = MagicMock()
        self.bot = AsyncMock()
        self.event = dict(id=45, event_type='reminded', actor_id=1, debt_id=5,
                          details={}, delivery_attempts=0)
        q = self.db.client.table.return_value
        for method in ('select','eq','in_','is_','order','limit','update'):
            getattr(q,method).return_value = q
        self.response = q.execute.return_value
        self.response.data = [self.event]

    def test_lost_race(self):
        self.response.data = []
        self.assertIsNone(claim(self.db, 1, self.event))

    def test_backoff(self):
        self.event['details']['retry_after']='2099-01-01T00:00:00+00:00'
        self.assertIsNone(claim(self.db, 1, self.event))

    async def test_skip_closed(self):
        self.response.data = [dict(self.event,status='paid')]
        with patch('app.debt_service.mark_done') as done:
            await deliver_events(self.db, 1, self.bot)
            self.bot.send_message.assert_not_awaited()
            self.assertEqual(done.call_args.args[-1]['skipped'],'already_closed')

    async def test_failure_retains_event(self):
        with patch('app.debt_service.claim',return_value=(1, {}, 'test')), patch('app.debt_service.mark_done') as done:
            self.bot.send_message.side_effect = TimeoutError()
            await deliver_events(self.db, 1, self.bot)
            done.assert_not_called()
            self.bot.send_message.side_effect = None
            self.bot.send_message.return_value = SimpleNamespace(message_id=7)
            await deliver_events(self.db, 1, self.bot)
            self.assertEqual(done.call_args.args[-1]['message_id'], 7)
