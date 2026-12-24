from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from app.mentions import display

MOSCOW = ZoneInfo('Europe/Moscow')
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
          'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')


def today_moscow(now: datetime | None = None) -> date:
    if now is not None and now.tzinfo is None:
        raise ValueError('Требуется datetime с часовым поясом')
    return (now or datetime.now(MOSCOW)).astimezone(MOSCOW).date()


def video_report_date(message) -> date:
    """Use Telegram send time, even when the relay crosses midnight."""
    origin = getattr(message, 'forward_origin', None)
    sent = (getattr(origin, 'date', None) or getattr(message, 'forward_date', None)
            or message.date)
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return today_moscow(sent)


def midnight_report_date(now: datetime | None = None) -> date:
    return today_moscow(now) - timedelta(days=1)


MEDALS = ('🥇', '🥈', '🥉')


def leaderboard(members: list[dict], totals: dict[int, int]) -> list[tuple[dict, int, int | None]]:
    """Competition ranking: equal scores share a place; zero scores are unranked."""
    ordered = sorted(
        members,
        key=lambda member: (
            -(totals.get(member['telegram_user_id'], 0) or 0),
            member['display_name'].casefold(),
            member['telegram_user_id'],
        ),
    )
    result = []
    last_score = None
    place = 0
    for member in ordered:
        score = max(0, int(totals.get(member['telegram_user_id'], 0) or 0))
        if score > 0:
            if score != last_score:
                place += 1
            last_score = score
            result.append((member, score, place))
        else:
            result.append((member, 0, None))
    return result


def rank_for_user(members: list[dict], totals: dict[int, int], user_id: int) -> int | None:
    return next((place for member, _, place in leaderboard(members, totals)
                 if member['telegram_user_id'] == user_id), None)


def promotion_message(before: int | None, after: int | None) -> str | None:
    """Only congratulate when entering a medal tier or improving its rank."""
    if after is None or after > 3 or (before is not None and before <= after):
        return None
    messages = {
        1: '🥇 Ты на первом месте сегодня! Пока никто не отжался больше тебя 😎',
        2: '🥈 Поздравляю, ты на втором месте сегодня! Так держать 💪',
        3: '🥉 Поздравляю, ты на третьем месте сегодня! Есть шанс подняться выше 💪',
    }
    return messages[after]


def report_footer(members, sick, debts, *, html=False, notify_day=None):
    lines = []
    for m in members:
        leave = sick.get(m['telegram_user_id'])
        if leave:
            if not lines:
                lines.extend(['', '🏥 На больничном'])
            patient = display(m['display_name']) if html else m['display_name']
            lines.append(f"• {patient} — {leave['starts_on']}–{leave['ends_on']}")
    if debts is None:
        lines.extend(['', '⚠️ Список долгов временно недоступен.'])
    elif debts:
        grouped = {}
        for debt in debts:
            name, days = grouped.setdefault(debt['telegram_user_id'], (debt['members']['display_name'], []))
            days.append(date.fromisoformat(debt['report_date']).strftime('%d.%m.%y'))
        lines.extend(['', '💸 Должники · неоплаченные штрафы'])
        notify = {d['telegram_user_id'] for d in debts if d['report_date'] == notify_day}
        for uid, (name, days) in grouped.items():
            if html:
                name = display(name, uid if uid in notify else None)
            dates = ', '.join(days[:5])
            if len(days) > 5:
                dates += f' и ещё {len(days)-5}'
            lines.append(f'• {name} — {dates}')
    return lines


def message_parts(text):
    while len(text) > 3900:
        end = text.rfind('\n', 0, 3901)
        if end <= 0:
            end = 3900
        yield text[:end]
        text = text[end:].lstrip('\n')
    if text:
        yield text


def skip_midnight(kind, members, totals, norm, sick, debts):
    return kind == 'midnight' and debts == [] and all(
        m['telegram_user_id'] in sick or totals.get(m['telegram_user_id'], 0) >= norm
        for m in members)


def format_summary(members: list[dict], reported: set[int], report_date: date,
                   kind: str = 'today', pushup_totals: dict[int, int] | None = None,
                   manual_totals: dict[int, int] | None = None, daily_norm: int | None = None, sick_leaves: dict[int, dict] | None = None, debts=(), *, scheduled=False) -> str:
    titles = {
        'today': '🏋️ Сегодня',
        'evening': '🏋️ Промежуточная сводка',
        'midnight': f'🏁 Итоги {report_date.day} {MONTHS[report_date.month - 1]}',
    }
    lines = [titles[kind], '']
    totals = pushup_totals or {}
    sick_leaves = sick_leaves or {}
    ranking = leaderboard([m for m in members if m['telegram_user_id'] not in sick_leaves], totals)
    ranking.extend((m, max(0, int(totals.get(m['telegram_user_id'], 0) or 0)), None) for m in members if m['telegram_user_id'] in sick_leaves)
    manual_totals = manual_totals or {}
    if not members:
        lines.append('Пока нет активных участников. Зарегистрируйтесь через /join.')
    for member, score, place in ranking:
        if member['telegram_user_id'] in sick_leaves:
            continue
        icon = MEDALS[place - 1] if place is not None and place <= 3 else ('✅' if score else '❌')
        manual = manual_totals.get(member['telegram_user_id'], 0)
        suffix = f' — {score-manual} (+{manual}) отж.' if manual else (f' — {score} отж.' if score else '')
        name = member['display_name']
        if scheduled:
            notify = kind == 'evening' and daily_norm is not None and score < daily_norm
            name = display(name, member['telegram_user_id'] if notify else None)
        lines.append(f"{icon} {name}{suffix}")
    completed = sum(score > 0 for m, score, _ in ranking if m['telegram_user_id'] not in sick_leaves)
    total = sum(score for _, score, _ in ranking)
    manual_sum = sum(manual_totals.get(m['telegram_user_id'], 0) for m in members)
    eligible = [m for m in members if m['telegram_user_id'] not in sick_leaves]
    lines.extend(['', f'Отжались: {completed}/{len(eligible)}',
                  f'🏋️ Всего отжиманий: {total-manual_sum} (+{manual_sum}) = {total}' if manual_sum else f'🏋️ Всего отжиманий: {total}'])
    # Daily quota is based on accepted pushups, including manual adjustments.
    incomplete = ([m for m in eligible if totals.get(m['telegram_user_id'], 0) < daily_norm]
                  if daily_norm is not None else
                  [m for m in eligible if m['telegram_user_id'] not in reported])
    if daily_norm is not None:
        lines.append(f'🎯 Суточная норма: {daily_norm} отж.')
        lines.append(f'✅ Выполнили норму: {len(eligible) - len(incomplete)}/{len(eligible)}')
    if kind != 'today' and incomplete:
        lines.extend(['', '👀 Кажется, кто-то филонит.' if kind == 'evening'
                      else '📋 По текущим результатам не все выполнили норму.'])
    notify_day = report_date.isoformat() if scheduled and kind == 'midnight' else None
    lines.extend(report_footer(members, sick_leaves, debts, html=scheduled, notify_day=notify_day))
    return '\n'.join(lines)


def weekly_summary(members: list[dict], totals: dict[int, int], week_start: date,
                   manual_totals: dict[int, int] | None = None, sick_leaves: dict[int, list[dict]] | None = None,
                   daily_totals: dict[date, dict[int, int]] | None = None,
                   daily_norm: int | None = None, through_date: date | None = None) -> str:
    manual_totals = manual_totals or {}
    sick_leaves = sick_leaves or {}
    end = week_start + timedelta(days=6)
    lines = [f'🏆 Итоги недели {week_start:%d.%m}–{end:%d.%m}', '']
    for member, score, place in leaderboard(members, totals):
        if not score:
            continue
        icon = MEDALS[place - 1] if place <= 3 else '✅'
        manual = manual_totals.get(member['telegram_user_id'], 0)
        lines.append(f"{icon} {member['display_name']} — {score-manual} (+{manual}) отж." if manual else f"{icon} {member['display_name']} — {score} отж.")
    for member in members:
        periods = sick_leaves.get(member['telegram_user_id'], [])
        if isinstance(periods, dict):
            periods = [periods]
        for sick in periods:
            begin = max(week_start, date.fromisoformat(sick['starts_on']))
            finish = min(end, date.fromisoformat(sick['ends_on']))
            if begin <= finish:
                days = (finish - begin).days + 1
                lines.append(f"🏥 {member['display_name']} — больняк {begin:%d.%m}–{finish:%d.%m} ({days} дн.); остальные дни недели учитываются обычно")
    if daily_totals is not None and daily_norm is not None:
        # Only completed/current days count; never charge future days.
        last_day = min(end, through_date or end)
        for member in members:
            uid = member['telegram_user_id']
            periods = sick_leaves.get(uid, [])
            if isinstance(periods, dict):
                periods = [periods]
            eligible_days = [
                week_start + timedelta(days=i)
                for i in range(max(0, (last_day - week_start).days + 1))
                if not any(s['starts_on'] <= (week_start + timedelta(days=i)).isoformat()
                           <= s['ends_on'] for s in periods)
            ]
            completed = sum(
                int(daily_totals.get(d, {}).get(uid, 0) or 0) >= daily_norm
                for d in eligible_days
            )
            lines.append(f"🎯 {member['display_name']} — норма {completed}/{len(eligible_days)} дн.")
    if len(lines) == 2:
        lines.append('Пока нет засчитанных отжиманий.')
    week_total = sum(max(0, int(v)) for v in totals.values())
    week_manual = sum(manual_totals.values())
    lines.extend(['', f'🏋️ Всего за неделю: {week_total-week_manual} (+{week_manual}) = {week_total}' if week_manual else f'🏋️ Всего за неделю: {week_total}'])
    return '\n'.join(lines)


def rival_challenge(members: list[dict], totals: dict[int, int], user_id: int) -> str | None:
    ranked = leaderboard(members, totals)
    current = next(((score, place) for m, score, place in ranked
                    if m['telegram_user_id'] == user_id), None)
    if current is None or current[0] <= 0 or current[1] == 1:
        return None
    better = [(m, score) for m, score, _ in ranked if score > current[0]]
    if not better:
        return None
    rival, score = min(better, key=lambda item: (item[1], item[0]['display_name'].casefold()))
    return f"🎯 Ещё {score - current[0] + 1} отж. — и обгонишь {rival['display_name']}!"


def overtaken_message(before: dict[int, int], after: dict[int, int],
                      members: list[dict], user_id: int, *, mention=False) -> str | None:
    """Only notify the previous sole leader if a new leader strictly surpasses them."""
    old_leaders = [uid for uid, score in before.items() if score > 0 and score == max(before.values())]
    new_score = after.get(user_id, 0)
    if len(old_leaders) != 1 or old_leaders[0] == user_id:
        return None
    former_id = old_leaders[0]
    if new_score <= before[former_id] or sum(v == new_score for v in after.values()) != 1:
        return None
    names = {m['telegram_user_id']: m['display_name'] for m in members}
    if former_id not in names or user_id not in names:
        return None
    name = display(names[former_id], former_id) if mention else names[former_id]
    return (f"👀 {name}, тебя обогнали! "
            f"Ещё {new_score - after.get(former_id, 0) + 1} отж. — и вернёшь первое место!")


def format_daily_debt(members: list[dict], totals: dict[int, int], norm: int, sick_leaves: dict[int, dict] | None = None, debts=()) -> str:
    sick_leaves = sick_leaves or {}
    eligible = [m for m in members if m['telegram_user_id'] not in sick_leaves]
    progress = sorted(
        ((m['display_name'], max(0, int(totals.get(m['telegram_user_id'], 0))))
         for m in eligible),
        key=lambda item: (item[1] >= norm, -(max(0, norm - item[1])), item[0].casefold()))
    pending = [(name, done, norm - done) for name, done in progress if done < norm]
    footer = report_footer(members, sick_leaves, debts)
    if not pending:
        return '\n'.join([f'🎯 Суточная норма: {norm} отж.', '✅ Все участники выполнили норму!', *footer])
    lines = [f'💸 До выполнения суточной нормы ({norm} отж.):', '']
    for name, done in progress:
        if done < norm:
            lines.append(f'❌ {name} — {done}/{norm} (осталось {norm - done})')
        else:
            lines.append(f'✅ {name} — {done}/{norm} (норма выполнена)')
    lines.extend(['', f'👥 Не выполнили: {len(pending)}/{len(eligible)}',
                  f'🏋️ Всего осталось: {sum(x[2] for x in pending)} отж.'])
    lines.extend(footer)
    return '\n'.join(lines)
