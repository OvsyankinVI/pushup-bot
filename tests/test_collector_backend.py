import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime, date, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.debts import router
from app.summaries import video_report_date


class Dates(unittest.TestCase):
    def test_midnight(self):
        for hour, day in [(20, 24), (21, 25)]:
            msg = SimpleNamespace(date=datetime(2026, 12, 24, hour, 59, tzinfo=timezone.utc))
            self.assertEqual(video_report_date(msg), date(2026, 12, day))

    def test_forward(self):
        msg = SimpleNamespace(date=datetime(2026, 12, 25), forward_origin=SimpleNamespace(
            date=datetime(2026, 12, 24, 20, 59)))
        self.assertEqual(video_report_date(msg), date(2026, 12, 24))
        msg.forward_date, msg.forward_origin = msg.forward_origin.date, None
        self.assertEqual(video_report_date(msg), date(2026, 12, 24))


class Routes(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.state.telegram = MagicMock()
        app.include_router(router)
        app.state.settings = SimpleNamespace(telegram_bot_token='test', telegram_chat_id=-42,
                                             admin_telegram_id=1)
        self.db = app.state.db = MagicMock()
        self.db.member.return_value = {'active': True}
        self.assigned = self.db.client.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value
        self.assigned.data = [{'telegram_user_id': 2}]
        self.result = self.db.client.rpc.return_value.execute.return_value
        self.result.data = {'active': True}
        self.client = TestClient(app)
        self.body = {'action': 'paid', 'request_id': str(uuid4())}

    def headers(self, uid):
        fields = {'auth_date': str(int(time.time())), 'user': json.dumps({'id': uid})}
        key = hmac.digest(b'WebAppData', b'test', hashlib.sha256)
        signed = '\n'.join(f'{k}={v}' for k,v in sorted(fields.items()))
        fields['hash'] = hmac.new(key, signed.encode(), hashlib.sha256).hexdigest()
        return {'Authorization': 'tma ' + urlencode(fields)}

    def test_auth(self):
        self.assertEqual(self.client.get('/api/debts').status_code, 401)
        self.assigned.data = []
        self.assertEqual(self.client.get('/api/debts', headers=self.headers(2)).status_code, 403)
        self.db.client.rpc.assert_not_called()

    def test_inactive_member(self):
        self.db.member.return_value = {'active': False}
        self.assertEqual(self.client.get('/api/debts', headers=self.headers(2)).status_code, 403)

    def test_appointments(self):
        for value in (True, False):
            body = {'user_id': 3, 'appoint': value}
            for uid, code in [(2, 403), (1, 200)]:
                r = self.client.post('/api/debts/collectors', headers=self.headers(uid), json=body)
                self.assertEqual(r.status_code, code)
            self.db.client.rpc.assert_called_with('set_debt_collector', {
                'p_chat_id': -42, 'p_actor_id': 1, 'p_user_id': 3, 'p_appoint': value})

    def test_disabled(self):
        self.result.data = {'active': False}
        r = self.client.post('/api/debts/7/actions', headers=self.headers(1), json=self.body)
        self.assertEqual(r.status_code, 409)
        self.db.client.rpc.assert_called_once_with('process_debt_days', {'p_chat_id': -42})

    def test_action(self):
        for uid in (1, 2):
            r = self.client.post('/api/debts/7/actions', headers=self.headers(uid), json=self.body)
            self.assertEqual(r.status_code, 200)
            self.db.client.rpc.assert_called_with('act_on_pushup_debt', {
                'p_chat_id': -42, 'p_actor_id': uid, 'p_debt_id': 7, 'p_is_admin': uid == 1,
                'p_action': 'paid', 'p_request_id': self.body['request_id']})

    def test_injected_admin(self):
        r = self.client.post('/api/debts/7/actions', headers=self.headers(2),
                             json={**self.body, 'p_is_admin': True})
        self.assertEqual(r.status_code, 422)
        self.db.client.rpc.assert_not_called()
