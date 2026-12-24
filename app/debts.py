"""Collector endpoints. Only signed Telegram identities and the configured chat."""
import logging
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt

from app.miniapp import authenticate
from app.debt_service import rpc, reconcile, open_debts, deliver_events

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


@router.get('')
def overview(request: Request, authorization: str | None = Header(None)):
    db, chat, uid, admin = access(request, authorization)
    state = reconcile(db, chat)
    collectors = (db.client.table('debt_collectors').select('telegram_user_id')
                  .eq('chat_id', chat).execute().data)
    debts = open_debts(db, chat, state)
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
def act(debt_id: int, body: Action, request: Request, tasks: BackgroundTasks, authorization: str | None = Header(None)):
    db, chat, uid, admin = access(request, authorization)
    if not reconcile(db, chat)['active']:
        raise HTTPException(409, 'Учёт долгов пока выключен')
    rpc(db, 'act_on_pushup_debt', chat, p_debt_id=debt_id, p_actor_id=uid,
                p_is_admin=admin, p_action=body.action, p_request_id=str(body.request_id))
    log.info('Debt action chat=%s actor=%s debt=%s action=%s request=%s',
             chat, uid, debt_id, body.action, body.request_id)
    if body.action in ('paid', 'reminded'):
        tasks.add_task(deliver_events, db, chat, request.app.state.telegram.bot)
    return {'queued': body.action in ('paid', 'reminded')}
