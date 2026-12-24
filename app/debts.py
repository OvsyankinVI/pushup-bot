"""Collector endpoints. Only signed Telegram identities and the configured chat."""
import asyncio
import logging
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt

from app.miniapp import authenticate

router = APIRouter(prefix='/api/debts')
log = logging.getLogger(__name__)


class Appointment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    user_id: StrictInt
    appoint: StrictBool


class Action(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['paid', 'mistake', 'reminded']
    request_id: UUID


def access(request, authorization, *, admin_only=False):
    uid, chat, db = authenticate(request, authorization)
    admin = uid == request.app.state.settings.admin_telegram_id
    if not admin:
        if admin_only or not (db.member(chat, uid) or {}).get('active'):
            raise HTTPException(403, 'Недостаточно прав')
        assigned = (db.client.table('debt_collectors').select('telegram_user_id')
                    .eq('chat_id', chat).eq('telegram_user_id', uid).execute().data)
        if not assigned:
            raise HTTPException(403, 'Недостаточно прав')
    return db, chat, uid, admin


def rpc(db, name, chat, **kwargs):
    try:
        return db.client.rpc(name, {'p_chat_id': chat, **kwargs}).execute().data
    except Exception as exc:
        error = getattr(exc, 'message', '')
        log.warning('Debt RPC failed method=%s chat=%s type=%s', name, chat, type(exc).__name__)
        if error in ('cannot resolve own debt', 'not authorized'):
            raise HTTPException(403, 'Недостаточно прав для этого действия') from None
        if error in ('debt already closed', 'request id already used', 'debt not found',
                     'collector must be an active member'):
            raise HTTPException(409, 'Данные изменились, обнови список') from None
        raise HTTPException(503, 'Не удалось обновить долги') from None


def reconcile(db, chat):
    result = rpc(db, 'process_debt_days', chat)
    if result.get('checked'):
        log.info('Debt calculation chat=%s checked=%s changed=%s waiting=%s',
                 chat, result['checked'], result['changes'], result['waiting'])
    return result


async def catch_up(db, chat):
    try:
        return await asyncio.to_thread(reconcile, db, chat)
    except Exception as exc:
        # A failed calculation must not interrupt the existing summary or webhook.
        log.warning('Debt calculation deferred chat=%s type=%s', chat, type(exc).__name__)
        return {}


async def debt_loop(db, chat):
    while True:
        result = await catch_up(db, chat)
        await asyncio.sleep(30 if result.get('active') else 300)


@router.get('')
def overview(request: Request, authorization: str | None = Header(None)):
    db, chat, uid, admin = access(request, authorization)
    state = reconcile(db, chat)
    collectors = (db.client.table('debt_collectors').select('telegram_user_id')
                  .eq('chat_id', chat).execute().data)
    debts = []
    if state['active']:
        while True:
            page = (db.client.table('pushup_debts')
                    .select('id,telegram_user_id,report_date,daily_norm,actual_count,members(display_name)')
                    .eq('chat_id', chat).eq('status', 'open').order('report_date').order('id')
                    .range(len(debts), len(debts)+499).execute().data)
            debts.extend(page)
            if len(page) < 500:
                break
    return {'active': state['active'], 'is_admin': admin, 'user_id': uid,
            'collectors': [r['telegram_user_id'] for r in collectors], 'debts': debts}


@router.post('/collectors')
def appoint(body: Appointment, request: Request, authorization: str | None = Header(None)):
    db, chat, uid, _ = access(request, authorization, admin_only=True)
    changed = rpc(db, 'set_debt_collector', chat, p_user_id=body.user_id,
                  p_actor_id=uid, p_appoint=body.appoint)
    log.info('Collector chat=%s actor=%s user=%s appoint=%s changed=%s',
             chat, uid, body.user_id, body.appoint, changed)
    return {'changed': changed}


@router.post('/{debt_id}/actions')
def act(debt_id: int, body: Action, request: Request, authorization: str | None = Header(None)):
    db, chat, uid, admin = access(request, authorization)
    if not reconcile(db, chat)['active']:
        raise HTTPException(409, 'Учёт долгов пока выключен')
    event = rpc(db, 'act_on_pushup_debt', chat, p_debt_id=debt_id, p_actor_id=uid,
                p_is_admin=admin, p_action=body.action, p_request_id=str(body.request_id))
    log.info('Debt action chat=%s actor=%s debt=%s action=%s request=%s',
             chat, uid, debt_id, body.action, body.request_id)
    return {'event': event}
