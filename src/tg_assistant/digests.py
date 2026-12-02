"""Scheduled, permission-scoped daily digests. No implicit retries or model tools."""
import json
import secrets
import re
import time
from datetime import datetime, timedelta

from . import chat_settings, glm_api
from .dates import get_timezone
from .store import Store

HOUR = 21
MAX_CALLS = 24
MAX_INPUT_CHARS = 300_000
MAX_OUTPUT_TOKENS = 4096
SYNC_GRACE = 1800
REVIEW_TTL = 900


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def ensure_schema(store):
    statements = [
        "CREATE TABLE IF NOT EXISTS digest_schedule(id INTEGER PRIMARY KEY CHECK(id=1),times TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS digest_config(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL DEFAULT 0,grant_json TEXT NOT NULL DEFAULT '{}',activated REAL,reason TEXT)",
        'CREATE TABLE IF NOT EXISTS digest_reviews(token TEXT PRIMARY KEY,owner INTEGER,message_id INTEGER,created REAL,payload TEXT)',
        'CREATE TABLE IF NOT EXISTS digest_runs(slot REAL PRIMARY KEY,start REAL,snapshot TEXT,state TEXT,created REAL,skipped INTEGER DEFAULT 0)',
        "CREATE TABLE IF NOT EXISTS digest_batches(slot REAL,seq INTEGER,topic_id INTEGER,body TEXT,sources TEXT,state TEXT,items TEXT DEFAULT '[]',PRIMARY KEY(slot,seq))",
        'CREATE TABLE IF NOT EXISTS digest_parts(slot REAL,seq INTEGER,text TEXT,state TEXT,PRIMARY KEY(slot,seq))',
        'CREATE TABLE IF NOT EXISTS digest_budget(day TEXT PRIMARY KEY,calls INTEGER,chars INTEGER)',
        'CREATE TABLE IF NOT EXISTS digest_seen(topic_id INTEGER,fingerprint TEXT,slot REAL,PRIMARY KEY(topic_id,fingerprint))',
        'CREATE TABLE IF NOT EXISTS digest_pending_seen(slot REAL,topic_id INTEGER,fingerprint TEXT,end_part INTEGER DEFAULT 2147483647,PRIMARY KEY(slot,topic_id,fingerprint))',
    ]
    for statement in statements:
        store.db.execute(statement)
    if 'lineage' not in {row[1] for row in store.db.execute('PRAGMA table_info(digest_batches)')}:
        store.db.execute("ALTER TABLE digest_batches ADD COLUMN lineage TEXT NOT NULL DEFAULT '[]'")
    store.db.execute('INSERT OR IGNORE INTO digest_config(id) VALUES(1)')
    store.db.execute("INSERT OR IGNORE INTO digest_schedule VALUES(1,'[\"21:00\"]')")
    if 'end_part' not in {row[1] for row in store.db.execute('PRAGMA table_info(digest_pending_seen)')}:
        store.db.execute('ALTER TABLE digest_pending_seen ADD COLUMN end_part INTEGER DEFAULT 2147483647')


def proposal(store):
    """A canonical grant. Names/prompts/permissions, never conversation bodies."""
    work = set(chat_settings.auto_chat_ids(store))
    topics = []
    for topic in chat_settings.list_topics(store):
        ids = sorted(work.intersection(chat_settings.topic_chat_ids(store, topic['id'])))
        if ids:
            topics.append(dict(topic, chat_ids=ids))
    grant = dict(topics=topics, work_chats=sorted(work),
                access_revision=store.access_revision(), settings_revision=chat_settings.revision(store),
                timezone=get_timezone().key, hour=HOUR, endpoint=glm_api.ENDPOINT, model=glm_api.MODEL,
                max_calls=MAX_CALLS, max_input_chars=MAX_INPUT_CHARS, max_output_tokens=MAX_OUTPUT_TOKENS,
                period='previous_24_hours', first_period='previous_24_hours', schema=1)
    times = schedule_times(store)
    if times != ['21:00']:
        grant.update(times=times, period='between_scheduled_boundaries',
                     first_period='between_scheduled_boundaries', schema=2)
    return grant


def active_grant(store):
    row = store.db.execute('SELECT * FROM digest_config WHERE id=1').fetchone()
    if row is None or not row['enabled']:
        return None
    grant = json.loads(row['grant_json'])
    return grant if encoded(proposal(store)) == encoded(grant) else None


def disable(store, reason='Отключено владельцем.'):
    # A currently accepted network request cannot be recalled. Everything else
    # is revoked immediately; this deliberately bypasses settings_busy().
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        store.db.execute('UPDATE digest_config SET enabled=0,reason=? WHERE id=1', (reason,))
        store.db.execute("UPDATE digest_runs SET state='cancelled' WHERE state IN ('preparing','running','ready')")
        store.db.execute('DELETE FROM digest_batches')
        store.db.execute('DELETE FROM digest_parts')
        store.db.execute('DELETE FROM digest_pending_seen')
        store.db.execute('DELETE FROM digest_reviews')


def create_review(store, owner, now=None):
    now = time.time() if now is None else now
    grant = proposal(store)
    if not grant['topics']:
        raise ValueError('Сначала выберите рабочие чаты через /workchats и назначьте их темам через /topics.')
    token = secrets.token_hex(12)
    with store.db:
        store.db.execute('DELETE FROM digest_reviews WHERE owner=? OR created<?', (owner, now - REVIEW_TTL))
        store.db.execute('INSERT INTO digest_reviews VALUES(?,?,NULL,?,?)', (token, owner, now, encoded(grant)))
    return token, grant


def activate(store, token, owner, message_id, now=None):
    now = time.time() if now is None else now
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        review = store.db.execute('SELECT * FROM digest_reviews WHERE token=?', (token,)).fetchone()
        if (not review or review['owner'] != owner or review['message_id'] != message_id or
                not 0 <= now - review['created'] < REVIEW_TTL or
                review['payload'] != encoded(proposal(store))):
            raise ValueError('Настройки изменились или подтверждение устарело. Откройте /digests заново.')
        store.db.execute('UPDATE digest_config SET enabled=1,grant_json=?,activated=?,reason=NULL WHERE id=1',
                         (review['payload'], now))
        store.db.execute('DELETE FROM digest_reviews')


def schedule_times(store):
    row = store.db.execute('SELECT times FROM digest_schedule WHERE id=1').fetchone()
    return json.loads(row[0]) if row else ['21:00']


def parse_times(value):
    times = value.split()
    if not 1 <= len(times) <= 4 or any(not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', t) for t in times):
        raise ValueError('Укажите от 1 до 4 времён в формате HH:MM. Например /digests time 09:00 21:00')
    if len(set(times)) != len(times):
        raise ValueError('Время выпусков не должно повторяться.')
    return sorted(times)


def set_schedule(store, value):
    times = parse_times(value)
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        store.db.execute('UPDATE digest_config SET enabled=0,reason=? WHERE id=1',
                         ('Расписание изменено. Подтвердите новые условия.',))
        store.db.execute('UPDATE digest_schedule SET times=? WHERE id=1', (encoded(times),))
        store.db.execute("UPDATE digest_runs SET state='cancelled' WHERE state IN ('preparing','running','ready')")
        for table in ('digest_batches', 'digest_parts', 'digest_pending_seen', 'digest_reviews'):
            store.db.execute(f'DELETE FROM {table}')
    return times


def _day_slots(day, times):
    zone = get_timezone()
    slots = set()
    for value in times:
        hour, minute = map(int, value.split(':'))
        wall = datetime(day.year, day.month, day.day, hour, minute)
        # Missing DST times advance to the first real minute. An ambiguous
        # wall time uses the earlier occurrence once, avoiding duplicate sends.
        for _ in range(1441):
            candidate = wall.replace(tzinfo=zone, fold=0)
            if datetime.fromtimestamp(candidate.timestamp(), zone).replace(tzinfo=None) == wall:
                slots.add(candidate.timestamp())
                break
            wall += timedelta(minutes=1)
    return sorted(slots)


def _near_slots(now, times):
    day = datetime.fromtimestamp(now, get_timezone()).date()
    return sorted({slot for offset in range(-2, 3)
                   for slot in _day_slots(day + timedelta(days=offset), times)})


def scheduled_slot(now, times=None):
    return max(slot for slot in _near_slots(now, times or ['21:00']) if slot <= now)


def next_slot(now, times=None):
    return min(slot for slot in _near_slots(now, times or ['21:00']) if slot > now)


def window_start(slot, times):
    # Preserve the previously approved rolling 24-hour default exactly.
    return slot - 86400 if times == ['21:00'] else scheduled_slot(slot - 1, times)


def _skipped_slots(baseline, slot, times):
    start = datetime.fromtimestamp(baseline, get_timezone()).date()
    end = datetime.fromtimestamp(slot, get_timezone()).date()
    return sum(baseline < candidate < slot
               for day in range((end - start).days + 1)
               for candidate in _day_slots(start + timedelta(days=day), times))


def recover(store):
    ensure_schema(store)
    with store.db:
        store.db.execute("UPDATE digest_batches SET state='unknown',body='' WHERE state='sending'")
        store.db.execute("UPDATE digest_parts SET state='unknown' WHERE state='sending'")
        store.db.execute("UPDATE digest_runs SET state='running' WHERE state='preparing'")


def _fresh(store, ids, slot):
    for id in ids:
        row = store.db.execute('SELECT complete,last_sync,error FROM chats WHERE id=?', (id,)).fetchone()
        if not row or not row['complete'] or row['error'] or (row['last_sync'] or 0) < slot:
            return False
    return True


def due_run(store, now=None):
    now = time.time() if now is None else now
    config = store.db.execute('SELECT * FROM digest_config WHERE id=1').fetchone()
    if not config or not config['enabled']:
        return None
    grant = active_grant(store)
    if not grant:
        disable(store, 'Изменились темы, рабочие чаты, модель или разрешения. Подтвердите /digests заново.')
        return None
    times = schedule_times(store)
    slot = scheduled_slot(now, times)
    # Enabling never dispatches an already elapsed slot or silently backfills days.
    if slot < next_slot(config['activated'], times):
        return None
    existing = store.db.execute('SELECT state FROM digest_runs WHERE slot=?', (slot,)).fetchone()
    if existing:
        return slot if existing['state'] in ('preparing', 'running') else None
    ids = set(id for topic in grant['topics'] for id in topic['chat_ids'])
    if now - slot < SYNC_GRACE and not _fresh(store, ids, slot):
        return None
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        if not active_grant(store):
            return None
        last = store.db.execute('SELECT max(slot) FROM digest_runs').fetchone()[0]
        baseline = max(last or 0, scheduled_slot(config['activated'], times))
        skipped = _skipped_slots(baseline, slot, times)
        store.db.execute("UPDATE digest_runs SET state='skipped' WHERE slot<? AND state IN ('preparing','running','ready')", (slot,))
        store.db.execute('DELETE FROM digest_batches WHERE slot<?', (slot,))
        store.db.execute('DELETE FROM digest_parts WHERE slot<?', (slot,))
        store.db.execute('DELETE FROM digest_pending_seen WHERE slot<?', (slot,))
        store.db.execute("INSERT OR IGNORE INTO digest_runs VALUES(?,?,?,'running',?,?)",
                         (slot, window_start(slot, times), encoded(grant), now, skipped))
    return slot


def _valid_run(store, slot):
    if slot < scheduled_slot(time.time(), schedule_times(store)):
        return None
    row = store.db.execute('SELECT * FROM digest_runs WHERE slot=?', (slot,)).fetchone()
    grant = active_grant(store)
    if not row or not grant or row['snapshot'] != encoded(grant) or row['state'] not in ('running', 'ready'):
        return None
    from .retention import cutoff
    boundary = cutoff(store)
    if boundary is not None and row['start'] < boundary:
        return None
    return dict(row)


def _messages(store, topic, start, end):
    ids = topic['chat_ids']
    return [dict(row) for row in store.db.execute(
        "SELECT m.*,CASE WHEN f.chat_id IS NULL THEN c.title ELSE COALESCE(c.title,'') || ' › ' || COALESCE(f.verified_title,f.title) END AS title,"
        'c.username,c.kind,c.is_channel FROM messages m JOIN chats c ON c.id=m.chat_id '
        'LEFT JOIN forum_sources f ON f.chat_id=m.chat_id '
        f"WHERE m.chat_id IN ({','.join('?' for _ in ids)}) AND m.deleted=0 AND m.date>=? AND m.date<? "
        'ORDER BY m.date,m.chat_id,m.id', (*ids, start, end))]


def _eligible(message, grant, store):
    from . import forum
    return bool(forum.message_allowed(store, message['chat_id'], message.get('forum_topic_id')) and
                (message.get('text') or '').strip() and
                (message.get('forwarded') == 0 or
                 (message.get('forwarded') == 1 and message.get('forward_chat_id') in grant['work_chats']
                  and forum.source(store, message.get('forward_chat_id')) is None)))


def source_id(message):
    return f"{message['chat_id']}:{message['id']}"


def _sources_current(store, sources, grant):
    from .retention import sources_live
    if not grant or not sources_live(store, sources):
        return False
    for source in sources:
        current = store.db.execute('SELECT * FROM messages WHERE chat_id=? AND id=?',
                                   (source['chat_id'], source['id'])).fetchone()
        if not current or current['deleted'] or not _eligible(dict(current), grant, store):
            return False
        if any(current[key] != source.get(key) for key in ('text', 'date', 'edit_date', 'forwarded', 'forward_chat_id', 'sender_id', 'sender_username', 'sender_name')):
            return False
    return True


def _prepare(store, run):
    from .digest_content import plan_batches
    grant = json.loads(run['snapshot'])
    # Persist the full plan once. No silent truncation to newest messages.
    if store.db.execute('SELECT 1 FROM digest_batches WHERE slot=?', (run['slot'],)).fetchone():
        return
    batches = []
    for topic in grant['topics']:
        messages = _messages(store, topic, run['start'], run['slot'])
        eligible = [message for message in messages if _eligible(message, grant, store)]
        for batch in plan_batches(eligible, topic):
            payload = json.loads(batch['body'])
            payload['max_tokens'] = MAX_OUTPUT_TOKENS
            batches.append((topic['id'], encoded(payload), encoded(batch['sources'])))
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        if not _valid_run(store, run['slot']):
            return
        for seq, (topic_id, body, sources) in enumerate(batches):
            store.db.execute("INSERT INTO digest_batches(slot,seq,topic_id,body,sources,state) VALUES(?,?,?,?,?,'pending')",
                             (run['slot'], seq, topic_id, body, sources))


def _reserve(store, slot, seq, now):
    """The accepted-dispatch boundary is the committed sending state + budget."""
    day = datetime.fromtimestamp(now, get_timezone()).strftime('%Y-%m-%d')
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        if not _valid_run(store, slot):
            return None
        row = store.db.execute('SELECT * FROM digest_batches WHERE slot=? AND seq=? AND state=\'pending\'', (slot, seq)).fetchone()
        if not row:
            return None
        grant = active_grant(store)
        if not _sources_current(store, json.loads(row['sources']), grant):
            store.db.execute("UPDATE digest_batches SET state='changed',body='' WHERE slot=? AND seq=?", (slot, seq))
            return None
        store.db.execute('INSERT OR IGNORE INTO digest_budget VALUES(?,0,0)', (day,))
        budget = store.db.execute('SELECT * FROM digest_budget WHERE day=?', (day,)).fetchone()
        size = len(row['body'])
        if budget['calls'] >= MAX_CALLS or budget['chars'] + size > MAX_INPUT_CHARS:
            store.db.execute("UPDATE digest_batches SET state='limited',body='' WHERE slot=? AND state='pending'", (slot,))
            return None
        store.db.execute('UPDATE digest_budget SET calls=calls+1,chars=chars+? WHERE day=?', (size, day))
        store.db.execute("UPDATE digest_batches SET state='sending' WHERE slot=? AND seq=?", (slot, seq))
        return dict(row)


def execute(path, key, slot):
    """One sequential worker; the bot remains responsive to immediate disable."""
    from .digest_content import parse_result
    store = Store(path)
    try:
        run = _valid_run(store, slot)
        if not run:
            return
        _prepare(store, run)
        seqs = [row[0] for row in store.db.execute("SELECT seq FROM digest_batches WHERE slot=? AND state='pending' ORDER BY seq", (slot,))]
        for seq in seqs:
            batch = _reserve(store, slot, seq, time.time())
            if batch is None:
                continue
            try:
                answer, _usage = glm_api.send(batch['body'].encode(), key)
                sources = json.loads(batch['sources'])
                items = parse_result(answer, dict(body=batch['body'].encode(), sources=sources,
                                                 fragment_ids=[source_id(m) for m in sources]))
                state = 'done'
            except Exception:
                # Unknown provider outcome, truncated/invalid JSON: no retry and
                # no provider exception/content logged or retained.
                items, state = [], 'unknown'
            with store.db:
                store.db.execute('BEGIN IMMEDIATE')
                if not _valid_run(store, slot):
                    return
                if not _sources_current(store, json.loads(batch['sources']), active_grant(store)):
                    items, state = [], 'changed'
                from .report_results import request_lineage
                lineage = request_lineage([batch['body']]) if state == 'done' else []
                store.db.execute("UPDATE digest_batches SET state=?,items=?,body='',lineage=? WHERE slot=? AND seq=?",
                                 (state, encoded(items), encoded(lineage), slot, seq))
        finalize(store, slot)
    finally:
        store.db.close()


def finalize(store, slot):
    from .digest_content import deduplicate, item_fingerprints, render_digest_with_receipts
    run = _valid_run(store, slot)
    if not run:
        return
    grant = json.loads(run['snapshot'])
    parts, seen, reports = [], [], []
    for topic in grant['topics']:
        messages = _messages(store, topic, run['start'], slot)
        current = {source_id(m): m for m in messages}
        batches = list(store.db.execute('SELECT * FROM digest_batches WHERE slot=? AND topic_id=? ORDER BY seq', (slot, topic['id'])))
        states, items = {}, []
        for batch in batches:
            sources = json.loads(batch['sources'])
            good = batch['state'] == 'done' and _sources_current(store, sources, grant)
            for source in sources:
                sid = source_id(source)
                states[sid] = states.get(sid, True) and good
            if good:
                items.extend(json.loads(batch['items']))
        analyzed = {sid for sid, good in states.items() if good}
        # An incomplete long message cannot contribute a superficially complete finding.
        # The assertion and its evidence are indivisible. Dropping one source
        # could leave a claim justified only by a different, unrelated message.
        items = [item for item in items if item['source_ids'] and
                 all(sid in analyzed and sid in current for sid in item['source_ids'])]
        from .opportunities import prepare
        merged = prepare(deduplicate(items, messages), messages)
        fresh, fresh_fingerprints, repeated = [], [], 0
        for item in merged:
            fingerprints = item_fingerprints(item, messages)
            if fingerprints and all(store.db.execute('SELECT 1 FROM digest_seen WHERE topic_id=? AND fingerprint=? AND slot>=?',
                                    (topic['id'], fingerprint, slot - 30 * 86400)).fetchone() for fingerprint in fingerprints):
                repeated += 1
                continue
            fresh.append(item)
            fresh_fingerprints.append(fingerprints)
        excluded = sum(not _eligible(message, grant, store) for message in messages)
        synced = _fresh(store, topic['chat_ids'], slot)
        chat_info = []
        for id in topic['chat_ids']:
            row = store.db.execute('SELECT title FROM chats WHERE id=?', (id,)).fetchone()
            chat_messages = [message for message in messages if message['chat_id'] == id]
            count = sum(source_id(message) in analyzed for message in chat_messages)
            omitted = sum(not _eligible(message, grant, store) for message in chat_messages)
            chat_info.append(dict(id=id, title=row['title'] if row else '', total=len(chat_messages),
                                  analyzed=count, excluded=omitted, failed=len(chat_messages)-omitted-count,
                                  collection_complete=_fresh(store, [id], slot)))
        coverage = dict(total=len(messages), analyzed=len(analyzed), excluded=excluded,
                        failed=max(0, len(messages) - excluded - len(analyzed)), repeated=repeated,
                        collection_complete=synced, skipped_windows=run['skipped'],
                        partial=not synced or len(analyzed) < len(messages), chat_info=chat_info)
        from . import report_coverage, report_results
        normalized = report_coverage.normalize(coverage, failed=any(b['state'] != 'done' for b in batches),
            execution={'failed_batches': sum(b['state'] != 'done' for b in batches)})
        reports.append(dict(report_id=f"scheduled:{slot}:{topic['id']}", origin='scheduled', topic=topic,
            since=run['start'], until=slot, items=fresh, sources=[m for m in messages if _eligible(m, grant, store)], coverage=normalized,
            state='failed' if normalized['processing'] == 'failed' else 'partial' if normalized['processing'] != 'complete' else 'ready', slot=slot,
            lineage=[part for b in batches if b['state'] == 'done' for part in json.loads(b['lineage'])]))
        topic_parts, receipts = render_digest_with_receipts(topic, run['start'], slot, fresh, messages, coverage, get_timezone())
        for receipt in receipts:
            seen.extend((slot, topic['id'], fingerprint, len(parts) + receipt['end_part'])
                        for fingerprint in fresh_fingerprints[receipt['item_index']])
        parts.extend(topic_parts)
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        if not _valid_run(store, slot):
            return
        for report in reports:
            report_results.save_report(store, **report)
        store.db.execute('DELETE FROM digest_parts WHERE slot=?', (slot,))
        store.db.executemany("INSERT INTO digest_parts VALUES(?,?,?,'pending')", [(slot, index, part) for index, part in enumerate(parts)])
        store.db.executemany('INSERT OR IGNORE INTO digest_pending_seen VALUES(?,?,?,?)', seen)
        store.db.execute("UPDATE digest_runs SET state='ready' WHERE slot=?", (slot,))


def _discard_stale(store):
    cutoff = scheduled_slot(time.time(), schedule_times(store))
    with store.db:
        store.db.execute("UPDATE digest_runs SET state='skipped' WHERE slot<? AND state IN ('running','preparing','ready')", (cutoff,))
        for table in ('digest_batches', 'digest_parts', 'digest_pending_seen'):
            store.db.execute(f'DELETE FROM {table} WHERE slot<?', (cutoff,))


def deliver(bot, store):
    # At most one Telegram send per bot iteration so commands can interrupt a
    # long report. Old ready reports must expire before any external call.
    _discard_stale(store)
    slots = [row[0] for row in store.db.execute("SELECT slot FROM digest_runs WHERE state='ready' ORDER BY slot")]
    for slot in slots:
        if not _valid_run(store, slot):
            continue
        # A crash after send but before receipt persistence is ambiguous. Do not
        # skip that hole and send the rest as though the report were complete.
        uncertain = store.db.execute("SELECT 1 FROM digest_parts WHERE slot=? AND state='unknown'", (slot,)).fetchone()
        if uncertain:
            with store.db:
                store.db.execute("UPDATE digest_runs SET state='delivery_unknown' WHERE slot=?", (slot,))
                store.db.execute('DELETE FROM digest_parts WHERE slot=?', (slot,))
                store.db.execute('DELETE FROM digest_batches WHERE slot=?', (slot,))
                store.db.execute('DELETE FROM digest_pending_seen WHERE slot=?', (slot,))
            continue
        state = None
        rows = list(store.db.execute("SELECT seq,text FROM digest_parts WHERE slot=? AND state='pending' ORDER BY seq LIMIT 1", (slot,)))
        for row in rows:
            with store.db:
                store.db.execute('BEGIN IMMEDIATE')
                if not _valid_run(store, slot):
                    return
                evidence = list(store.db.execute("SELECT sources FROM digest_batches WHERE slot=? AND state='done'", (slot,)))
                if any(not _sources_current(store, json.loads(batch['sources']), active_grant(store)) for batch in evidence):
                    store.db.execute("UPDATE digest_runs SET state='cancelled' WHERE slot=?", (slot,))
                    store.db.execute('DELETE FROM digest_parts WHERE slot=?', (slot,))
                    store.db.execute('DELETE FROM digest_batches WHERE slot=?', (slot,))
                    store.db.execute('DELETE FROM digest_pending_seen WHERE slot=?', (slot,))
                    return
                claimed = store.db.execute("UPDATE digest_parts SET state='sending' WHERE slot=? AND seq=? AND state='pending'", (slot, row['seq'])).rowcount
            if not claimed:
                continue
            try:
                result = bot.send(row['text'], formatted=False)
                state = 'sent' if result and result.get('message_id') else 'unknown'
            except Exception:
                state = 'unknown'
            with store.db:
                store.db.execute('UPDATE digest_parts SET state=? WHERE slot=? AND seq=?', (state, slot, row['seq']))
                if state == 'sent':
                    store.db.execute('INSERT OR REPLACE INTO digest_seen(topic_id,fingerprint,slot) '
                                     'SELECT topic_id,fingerprint,slot FROM digest_pending_seen WHERE slot=? AND end_part<=?', (slot, row['seq']))
            if state == 'unknown':
                # Sending later chunks would make an incomplete report look intact.
                break
        with store.db:
            if store.db.execute("SELECT 1 FROM digest_parts WHERE slot=? AND state='pending'", (slot,)).fetchone() and state != 'unknown':
                return
            pending = store.db.execute("SELECT 1 FROM digest_parts WHERE slot=? AND state!='sent'", (slot,)).fetchone()
            if pending:
                store.db.execute("UPDATE digest_runs SET state='delivery_unknown' WHERE slot=?", (slot,))
            else:
                store.db.execute("UPDATE digest_runs SET state='delivered' WHERE slot=?", (slot,))
            # Derived message bodies are not retained after a delivery attempt.
            store.db.execute('DELETE FROM digest_batches WHERE slot=?', (slot,))
            store.db.execute('DELETE FROM digest_pending_seen WHERE slot=?', (slot,))
            store.db.execute('DELETE FROM digest_parts WHERE slot=?', (slot,))
            store.db.execute('DELETE FROM digest_seen WHERE slot<?', (slot - 30 * 86400,))


def fail_run(store, slot):
    """Surface an internal failure without retrying or exposing exception data."""
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        if not _valid_run(store, slot):
            return
        from . import report_coverage, report_results
        run = _valid_run(store, slot)
        for topic in json.loads(run['snapshot'])['topics']:
            messages = _messages(store, topic, run['start'], slot)
            excluded = sum(not _eligible(m, json.loads(run['snapshot']), store) for m in messages)
            coverage = report_coverage.normalize(dict(total=len(messages), excluded=excluded), failed=True,
                                                 execution={'stop_reason': 'internal'})
            report_results.save_report(store, report_id=f"scheduled:{slot}:{topic['id']}", origin='scheduled',
                topic=topic, since=run['start'], until=slot, items=[], sources=[m for m in messages if _eligible(m, json.loads(run['snapshot']), store)], coverage=coverage,
                state='failed', lineage=[], slot=slot)
        store.db.execute("UPDATE digest_batches SET state='unknown',body='' WHERE slot=? AND state IN ('pending','sending')", (slot,))
        store.db.execute('DELETE FROM digest_parts WHERE slot=?', (slot,))
        store.db.execute("INSERT INTO digest_parts VALUES(?,0,?,'pending')", (slot,
                         'Вечерняя сводка не завершена из-за технической ошибки. '
                         'Это не означает, что полезных сообщений не было. '
                         'Автоматического повтора запросов нет. Состояние: /digests.'))
        store.db.execute("UPDATE digest_runs SET state='ready' WHERE slot=?", (slot,))
