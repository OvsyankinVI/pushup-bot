"""Shared calculation, reporting and Telegram delivery for collector events."""
import asyncio
import logging
from datetime import datetime, timezone, timedelta, date

from fastapi import HTTPException
from app.mentions import display

log = logging.getLogger(__name__)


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


def open_debts(db, chat, state):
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
    return debts


async def summary_debts(db, chat):
    state = await catch_up(db, chat)
    if not state:
        return None
    try:
        return await asyncio.to_thread(open_debts, db, chat, state)
    except Exception as exc:
        log.warning('Debt list unavailable chat=%s type=%s', chat, type(exc).__name__)
        return None


def event_text(event, debt, actor):
    name = display(debt['members']['display_name'], debt['telegram_user_id'])
    day = date.fromisoformat(debt['report_date']).strftime('%d.%m.%Y')
    if event['event_type'] == 'paid':
        return (f'💰 {name}, взнос за {day} в общей кассе!\n'
                '😇 Штраф оплачен, грехи отпущены. Снова в строю! 💪')
    return (f'🕵️ Коллектор {display(actor)} на связи!\n'
            f'{name}, за {day} в зачёте {debt["actual_count"]} из {debt["daily_norm"]} отжиманий. '
            'Общая касса скучает по твоим деньгам. Пора закрыть долг! 💸')


def claim(db, chat, event):
    """Compare-and-swap prevents two Render workers sending the same event."""
    now = datetime.now(timezone.utc)
    details = dict(event['details'] or {})
    if details.get('retry_after') and datetime.fromisoformat(details['retry_after']) > now:
        return None
    attempt = event['delivery_attempts'] + 1
    details['retry_after'] = (now + timedelta(seconds=min(3600, 120 * 2**min(attempt-1, 5)))).isoformat()
    rows = (db.client.table('debt_events')
            .update({'delivery_attempts': attempt, 'details': details})
            .eq('chat_id', chat).eq('id', event['id']).eq('delivery_attempts', attempt-1)
            .is_('delivered_at', 'null').execute().data)
    if not rows:
        return None
    debt = (db.client.table('pushup_debts')
            .select('telegram_user_id,report_date,status,actual_count,daily_norm,members(display_name)')
            .eq('chat_id', chat).eq('id', event['debt_id']).execute().data[0])
    actor = ''
    if event['event_type'] == 'reminded':
        if debt['status'] != 'open':
            return attempt, details, None
        actor = (db.member(chat, event['actor_id']) or {}).get('display_name', 'Администратор')
    return attempt, details, event_text(event, debt, actor)


def mark_done(db, chat, event, attempt, details):
    (db.client.table('debt_events')
     .update({'delivered_at': datetime.now(timezone.utc).isoformat(), 'details': details})
     .eq('chat_id', chat).eq('id', event['id']).eq('delivery_attempts', attempt).execute())


async def deliver_events(db, chat, bot):
    def pending():
        return (db.client.table('debt_events').select('*').eq('chat_id', chat)
                .in_('event_type', ['paid', 'reminded']).is_('delivered_at', 'null')
                .order('delivery_attempts').order('id').limit(30).execute().data)
    try:
        events = await asyncio.to_thread(pending)
    except Exception as exc:
        log.warning('Debt delivery lookup failed chat=%s type=%s', chat, type(exc).__name__)
        return
    for event in events:
        try:
            job = await asyncio.to_thread(claim, db, chat, event)
            if not job:
                continue
            attempt, details, text = job
            if text:
                message = await bot.send_message(chat_id=chat, text=text, parse_mode='HTML')
                details['message_id'] = message.message_id
            else:
                details['skipped'] = 'already_closed'
            details.pop('retry_after', None)
            await asyncio.to_thread(mark_done, db, chat, event, attempt, details)
            log.info('Debt notification chat=%s event=%s attempt=%s sent=%s',
                     chat, event['id'], attempt, bool(text))
        except Exception as exc:
            log.warning('Debt notification failed chat=%s event=%s type=%s',
                        chat, event['id'], type(exc).__name__)


async def debt_loop(db, chat, bot):
    while True:
        result = await catch_up(db, chat)
        if result.get('active'):
            await deliver_events(db, chat, bot)
        await asyncio.sleep(30 if result.get('active') else 300)
