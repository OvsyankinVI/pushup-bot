import re
import unittest
from datetime import date
from unittest.mock import Mock

from app.debt_service import event_text
from app.sick_leave import _event_text
from app.summaries import format_summary, format_daily_debt, overtaken_message, message_parts


class Mentions(unittest.TestCase):
    def setUp(self):
        self.members = [dict(telegram_user_id=i, display_name='Иван <А> & Б') for i in range(1, 6)]
        self.day = date(2026, 12, 24)
        self.sick = {3: dict(patient_id=3, starts_on='2026-12-22', ends_on='2026-12-25')}
        self.debts = [dict(telegram_user_id=uid, members=self.members[uid-1],
                           report_date=f'2026-12-{day}', actual_count=55, daily_norm=56)
                      for uid, day in [(2, 20), (1, 23), (1, 24)]]
        self.totals = {1:55, 2:56, 3:0, 4:58}

    def tags(self, text):
        return re.findall(r'<a href="tg://user\?id=(\d+)">', text)

    def report(self, kind, scheduled=True):
        return format_summary(self.members, set(), self.day, kind, self.totals,
                              {1:22}, 56, self.sick, self.debts, scheduled=scheduled)

    def test_evening(self):
        self.assertEqual(self.tags(self.report('evening')), ['1', '5'])
        self.assertNotIn('<А>', self.report('evening'))

    def test_midnight_only_open_for_completed_day(self):
        self.assertEqual(self.tags(self.report('midnight')), ['1'])

    def test_commands_and_manual_reports_stay_plain(self):
        for kind in ('today', 'evening', 'midnight'):
            self.assertIn('Иван <А> & Б', self.report(kind, False))
            self.assertFalse(self.tags(self.report(kind, False)))
        self.assertFalse(self.tags(format_daily_debt(self.members, self.totals, 56, self.sick, self.debts)))

    def test_illness_events(self):
        db = Mock()
        db.member.side_effect = lambda chat, uid: self.members[uid-1]
        for kind in ('created','updated','deleted','recovered'):
            state = self.sick[3]
            text = _event_text(db, dict(chat_id=-1, actor_id=4, event_type=kind,
                                       before_state=state, after_state=None if kind=='deleted' else state))
            self.assertEqual(self.tags(text), ['3'])
            self.assertNotIn('<А>', text)

    def test_collector_events(self):
        for kind in ('reminded','paid'):
            text = event_text(dict(event_type=kind), self.debts[0], '<Врач>')
            self.assertEqual(self.tags(text), ['2'])
            self.assertNotIn('<Врач>', text)
            self.assertIn('Иван &lt;А&gt; &amp; Б</a>', text)

    def test_takeover(self):
        msg = overtaken_message({1:5, 2:4}, {1:5, 2:6}, self.members, 2, mention=True)
        self.assertEqual(self.tags(msg), ['1'])
        self.assertIsNone(overtaken_message({1:5}, {1:5, 2:5}, self.members, 2, mention=True))

    def test_long_summary(self):
        self.members = [dict(telegram_user_id=i, display_name='Антон') for i in range(100, 220)]
        parts = list(message_parts(self.report('evening')))
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertEqual(part.count('<a '), part.count('</a>'))
        self.assertEqual(len(self.tags(''.join(parts))), 120)
