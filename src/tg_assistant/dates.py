"""Configured local dates and explicit recent periods."""

import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def get_timezone():
    """Read the current IANA timezone setting, defaulting to Moscow."""
    name = os.environ.get('TG_TIMEZONE', 'Europe/Moscow')
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f'Invalid TG_TIMEZONE {name!r}; use an IANA timezone such as Europe/Moscow.'
        ) from exc


def _positive_count(amount, unit):
    try:
        count = int(amount)
    except ValueError as exc:
        raise ValueError(f'Requested period ({amount} {unit}) exceeds the supported date range.') from exc
    if count <= 0:
        raise ValueError('Period length must be a positive integer.')
    return count


def _start(now, count, unit):
    try:
        if unit == 'hours':
            # Hours measure elapsed time, including through a daylight-saving change.
            return (now.astimezone(timezone.utc) - timedelta(hours=count)).astimezone(now.tzinfo)
        return now - timedelta(days=count)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f'Requested period ({count} {unit}) exceeds the supported date range.') from exc


def period(question, now=None):
    """Return (label, start, end) for a recent Russian period, or None.

    Hours are elapsed hours. Days and weeks subtract local calendar days while
    preserving the local clock time, so DST days can contain 23 or 25 hours.
    Aware ``now`` is converted to TG_TIMEZONE; naive ``now`` is local to it.
    """
    tz = get_timezone()
    if now is None:
        now = datetime.now(tz)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    else:
        now = now.astimezone(tz)
    q = question.casefold()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = re.search(r'\bсегодня\b', q)
    yesterday = re.search(r'\bвчера\b', q)
    if today and yesterday:
        return 'yesterday-today', _start(midnight, 1, 'days'), now
    if yesterday:
        return 'yesterday', _start(midnight, 1, 'days'), midnight
    if today:
        return 'today', midnight, now
    number = r'(?:за|последн\w*)\s+(?:последн\w*\s+)?([+-]?\d+)\s*'
    if match := re.search(number + r'(?:час|ч\b)', q):
        hours = _positive_count(match.group(1), 'hours')
        return f'{hours}h', _start(now, hours, 'hours'), now
    if match := re.search(number + r'(?:дн|день|сут)', q):
        days = _positive_count(match.group(1), 'days')
        return f'{days}d', _start(now, days, 'days'), now
    if match := re.search(number + r'недел', q):
        days = 7 * _positive_count(match.group(1), 'weeks')
        return f'{days}d', _start(now, days, 'days'), now
    if re.search(r'сутк|сутки|24\s*час', q):
        return '24h', _start(now, 24, 'hours'), now
    if re.search(r'недел', q):
        return '7d', _start(now, 7, 'days'), now
    return None


def summary_window(text='', now=None):
    """Strict command suffix, returned as frozen UTC seconds [start, end)."""
    now = datetime.now(get_timezone()) if now is None else datetime.fromtimestamp(now, get_timezone())
    text = ' '.join(text.casefold().split())
    if not text:
        text = 'за последние сутки'
    dates = re.fullmatch(r'с (\d{4}-\d{2}-\d{2}) по (\d{4}-\d{2}-\d{2})', text)
    if dates:
        start = datetime.fromisoformat(dates[1]).replace(tzinfo=get_timezone())
        last = datetime.fromisoformat(dates[2]).replace(tzinfo=get_timezone())
        if last < start:
            raise ValueError('Начало периода должно быть раньше его конца.')
        end = min(last + timedelta(days=1), now)
    else:
        valid = re.fullmatch(
            r'(?:сегодня|вчера|вчера и сегодня|(?:за\s+)?(?:последн\w*\s+)?'
            r'(?:[+-]?\d+\s*(?:час(?:а|ов)?|ч|день|дня|дней|суток|сутки|недели|недель|неделю)|сутки|неделю))', text)
        if not valid:
            raise ValueError('Укажите период: за 24 часа, за 48 часов, вчера или с 2026-10-12 по 2026-10-13.')
        result = period(text if text.startswith(('за ', 'последн')) or text in ('сегодня', 'вчера', 'вчера и сегодня') else 'за '+text, now)
        if result is None:
            raise ValueError('Не удалось определить период сводки.')
        _, start, end = result
    if start >= end:
        raise ValueError('Период должен включать уже прошедшее время.')
    return start.timestamp(), end.timestamp()
