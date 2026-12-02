"""Bounded validated report snapshots. Reads never create schema or persist content.

Only finalization writes findings. Source text and prompts are never copied here.
Fragment lineage records hashes/offsets/refs of the originally validated requests;
it is not reconstructed by treating full source text as a validated fragment.
"""
import hashlib
import json
import sqlite3
import time

from . import chat_settings, forum, opportunities, retention

STRICT_SOURCE_POLICY = 'strict_v1'
DIRECT_SOURCE_POLICY = 'direct_content_v1'


def _check_source_policy(source_policy):
    if source_policy not in (STRICT_SOURCE_POLICY, DIRECT_SOURCE_POLICY):
        raise ValueError('Unknown source policy')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def ensure_schema(store):
    store.db.execute('''CREATE TABLE IF NOT EXISTS report_results(
        report_id TEXT PRIMARY KEY,topic_id INTEGER NOT NULL,origin TEXT NOT NULL,
        generated_at REAL NOT NULL,expires_at REAL NOT NULL,payload TEXT NOT NULL,integrity TEXT NOT NULL)''')


def _exists(store, table):
    return store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _topic(store, topic_id):
    row = store.db.execute('SELECT id,name,prompt,revision FROM chat_topics WHERE id=?', (topic_id,)).fetchone()
    return dict(row, chat_ids=chat_settings.topic_chat_ids(store, topic_id)) if row else None


def _scope(store, topic_id):
    topic = _topic(store, topic_id)
    if topic is None:
        return None
    return _hash(dict(topic=topic, access_revision=store.access_revision(),
                      bot_id=store.meta('collector_bot_id', '0'),
                      forums=[dict(forum.source(store, cid) or {}) for cid in topic['chat_ids']]))


def _source(store, chat_id, message_id):
    row = store.db.execute('''SELECT m.*,c.title,c.username,c.kind,c.is_channel FROM messages m
        JOIN chats c ON c.id=m.chat_id WHERE m.chat_id=? AND m.id=?''', (chat_id, message_id)).fetchone()
    if row is None:
        return None
    value = dict(row)
    restricted = forum.source(store, chat_id)
    if restricted:
        value['title'] = (value.get('title') or '') + ' › ' + (restricted.get('verified_title') or restricted.get('title') or '')
    return value


def source_version(source, source_policy=STRICT_SOURCE_POLICY):
    _check_source_policy(source_policy)
    return _hash({key: source.get(key) for key in (
        'chat_id', 'id', 'text', 'date', 'edit_date', 'deleted', 'sender_id', 'sender_name', 'sender_username',
        'forwarded', 'forward_chat_id', 'forum_topic_id', 'reply_to', 'media', 'title', 'username', 'kind', 'is_channel')
        if source_policy != DIRECT_SOURCE_POLICY or key != 'edit_date'})


def request_lineage(requests):
    result = []
    for request in requests:
        body = json.loads(request)
        fragments = json.loads(body['messages'][1]['content'])['fragments']
        result.append([dict(source_ids=f.get('source_ids', [f['source_id']]), offset=f.get('offset'),
                            length=len(f['text']), text_hash=hashlib.sha256(f['text'].encode()).hexdigest())
                       for f in fragments])
    return result


def save_report(store, *, report_id, origin, topic, since, until, items, sources, coverage,
                state, lineage, packet_id=None, slot=None, now=None, source_policy=STRICT_SOURCE_POLICY):
    """Call only with validated complete-source findings, within finalization transaction."""
    _check_source_policy(source_policy)
    ensure_schema(store)
    now = time.time() if now is None else now
    current_topic = _topic(store, topic['id'])
    if current_topic is None:
        return
    versions = []
    for source in sources:
        current = _source(store, source['chat_id'], source['id'])
        if current is None or current['deleted'] or any(
                current.get(key) != value for key, value in source.items()
                if key in current and key != 'fingerprint'
                and (source_policy != DIRECT_SOURCE_POLICY or key != 'edit_date')):
            return
        versions.append(dict(chat_id=current['chat_id'], id=current['id'], date=current['date'],
                             version=source_version(current, source_policy)))
    hours = retention.hours(store) or 72
    expiry = min([now] + [s['date'] for s in versions]) + hours * 3600
    payload = dict(schema=1, report_id=report_id, topic_id=topic['id'], origin=origin, state=state,
                   since=since, until=until, generated_at=now, expires_at=expiry,
                   coverage=coverage, items=items, sources=versions, lineage=lineage,
                   scope=_scope(store, topic['id']), packet_id=packet_id, slot=slot,
                   source_policy=source_policy)
    store.db.execute('INSERT OR REPLACE INTO report_results VALUES(?,?,?,?,?,?,?)',
                     (report_id, topic['id'], origin, now, expiry, _json(payload), _hash(payload)))


def _delivery(store, payload):
    if payload['origin'] == 'scheduled':
        row = store.db.execute('SELECT state FROM digest_runs WHERE slot=?', (payload['slot'],)).fetchone()
        state = row['state'] if row else 'unknown'
        return {'delivered': 'sent', 'delivery_unknown': 'unknown', 'ready': 'pending',
                          'cancelled': 'cancelled'}.get(state, 'unknown')
    if _exists(store, 'approval_packets'):
        packet = store.db.execute('SELECT update_id FROM approval_packets WHERE id=?', (payload['packet_id'],)).fetchone()
        row = store.db.execute('SELECT status FROM jobs WHERE update_id=?', (packet['update_id'],)).fetchone() if packet else None
        state = row['status'] if row else 'unknown'
        return {'sent': 'sent', 'done': 'sent', 'ready': 'pending', 'cancelled': 'cancelled',
                          'delivery_unknown': 'unknown'}.get(state, 'unknown')
    return 'unknown'


def _load(store, report_id, now):
    if not _exists(store, 'report_results'):
        return None
    row = store.db.execute('SELECT * FROM report_results WHERE report_id=?', (report_id,)).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row['payload'])
        source_policy = payload.get('source_policy', STRICT_SOURCE_POLICY)
        _check_source_policy(source_policy)
        if (payload.get('schema') != 1 or _hash(payload) != row['integrity'] or payload['report_id'] != row['report_id']
                or payload['expires_at'] <= now or payload['scope'] != _scope(store, payload['topic_id'])
                or payload['state'] not in ('ready', 'partial', 'failed', 'pending')):
            return None
        topic = _topic(store, payload['topic_id'])
        globally_allowed = set(store.allowed_chats())
        allowed = globally_allowed.intersection(topic['chat_ids'])
        bot_id = int(store.meta('collector_bot_id', '0'))
        allowed.difference_update((777000, bot_id))
        sources = []
        boundary = retention.cutoff(store, now)
        for saved in payload['sources']:
            source = _source(store, saved['chat_id'], saved['id'])
            if (source is None or source['deleted'] or source['chat_id'] not in allowed
                    or source_version(source, source_policy) != saved['version']
                    or not forum.message_allowed(store, source['chat_id'], source.get('forum_topic_id'))
                    or (boundary is not None and saved['date'] < boundary)
                    or source['date'] + (retention.hours(store) or 72) * 3600 <= now
                    or (source.get('forwarded') == 1 and (source.get('forward_chat_id') not in globally_allowed
                        or forum.source(store, source.get('forward_chat_id')) is not None))):
                return None
            sources.append(source)
        refs = {f"{s['chat_id']}:{s['id']}" for s in sources}
        for item in payload['items']:
            if (item['category'] not in ('useful', 'thought', 'project', 'vacancy') or not item['source_ids']
                    or not set(item['source_ids']) <= refs or not isinstance(item['title'], str)
                    or not isinstance(item['detail'], str)):
                return None
        _validate_items(payload['items'], sources, payload['lineage'])
        return payload, sources
    except (ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return None


def _validate_items(items, sources, lineage):
    """Schema and original fragment grounding; never expand evidence to full text."""
    from .digest_content import _URL, _clean, _contacts, _ROLES
    catalog = {f"{s['chat_id']}:{s['id']}": s for s in sources}
    visible = {}
    for batch in lineage:
        for fragment in batch:
            offset, length = fragment['offset'], fragment['length']
            if type(offset) is not int or type(length) is not int or offset < 0 or length <= 0:
                raise ValueError('Invalid fragment lineage')
            for ref in fragment['source_ids']:
                text = catalog[ref]['text'][offset:offset + length]
                if len(text) != length or hashlib.sha256(text.encode()).hexdigest() != fragment['text_hash']:
                    raise ValueError('Changed fragment')
                visible.setdefault(ref, []).append(text)
    if not isinstance(items, list):
        raise ValueError('Invalid findings')
    for item in items:
        required = {'category', 'title', 'detail', 'source_ids'}
        if not isinstance(item, dict) or not required <= set(item) or set(item) - required - {'priority', 'role', 'contacts', 'risk_signals', 'opportunity'}:
            raise ValueError('Invalid finding schema')
        if item['category'] not in ('project', 'vacancy', 'useful', 'thought'):
            raise ValueError('Invalid category')
        for key, limit in (('title', 300), ('detail', 6000)):
            if not isinstance(item[key], str) or not item[key].strip() or len(item[key]) > limit or _URL.search(_clean(item[key])):
                raise ValueError('Invalid finding text')
        refs = item['source_ids']
        if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or r not in visible for r in refs):
            raise ValueError('Invalid references')
        fragments = [text for ref in refs for text in visible[ref]]
        if 'priority' in item and (type(item['priority']) is not int or not 0 <= item['priority'] <= 3):
            raise ValueError('Invalid priority')
        if 'role' in item and item['role'] not in _ROLES:
            raise ValueError('Invalid role')
        for key, limit in (('contacts', 20), ('risk_signals', 10)):
            if key not in item:
                continue
            values = item[key]
            if not isinstance(values, list) or len(values) > limit or any(not isinstance(v, str) for v in values):
                raise ValueError('Invalid evidence')
            if key == 'contacts' and any(v not in {c for text in fragments for c in _contacts(text)} for v in values):
                raise ValueError('Invalid contact')
            if key == 'risk_signals' and any(not v.strip() or len(v) > 300 or _URL.search(_clean(v)) or not any(v in t for t in fragments) for v in values):
                raise ValueError('Invalid quote')
        if 'opportunity' in item:
            if item['category'] not in ('project', 'vacancy'):
                raise ValueError('Invalid assessment category')
            opportunities.validate(item['opportunity'], {r: visible[r] for r in refs})


def _rows(items, sources):
    """Project already prepared findings once; no second deduplication pass."""
    from .digest_content import _clean, _ROLES, message_link
    catalog = {f"{s['chat_id']}:{s['id']}": s for s in sources}
    rows = []
    for item in items:
        if item['category'] not in ('project', 'vacancy'):
            continue
        assessment = item.get('opportunity', {})
        evidence = assessment.get('evidence', {})
        row = {key: _clean(item.get(key, '')) for key in ('category', 'title', 'detail')}
        row['role'] = _ROLES.get(item.get('role'), _ROLES['other'])
        row.update(decision=assessment.get('decision', 'unknown'), reason=assessment.get('reason', ''))
        row.update({key: evidence.get(key, '') for key in opportunities.FIELDS})
        row.update({key: [_clean(v) for v in item.get(key, [])] for key in ('contacts', 'risk_signals')})
        row['source_links'] = [dict(label=_clean(catalog[r].get('title') or r), url=message_link(catalog[r]), source_id=r) for r in item['source_ids']]
        rows.append(row)
    return rows


def get_validated(store, report_id, now=None):
    now = time.time() if now is None else now
    loaded = _load(store, report_id, now)
    if loaded is None:
        return None
    payload, sources = loaded
    public = {key: payload[key] for key in ('report_id', 'topic_id', 'origin', 'state', 'since', 'until',
                                          'generated_at', 'expires_at', 'coverage')}
    public['delivery'] = _delivery(store, payload)
    public['source_policy'] = payload.get('source_policy', STRICT_SOURCE_POLICY)
    prepared = payload['items']
    public['rows'] = _rows(prepared, sources)
    for row in public['rows']:
        row['row_id'] = _hash(row)
    catalog = {f"{s['chat_id']}:{s['id']}": s for s in sources}
    from .digest_content import message_link
    public['findings'] = [dict(category=i['category'], title=i['title'], detail=i['detail'],
                               source_links=[dict(source_id=r, url=message_link(catalog[r]), label=catalog[r].get('title') or r) for r in i['source_ids']])
                          for i in payload['items'] if i['category'] in ('useful', 'thought')]
    public['counts'] = {category: sum(row['category'] == category for row in public['rows']) for category in ('project', 'vacancy')}
    return public, payload['items'], sources


def get_report(store, report_id, now=None):
    validated = get_validated(store, report_id, now)
    if validated:
        return validated[0]
    # An existing invalid content snapshot must never fall back to stale content.
    if _exists(store, 'report_results') and store.db.execute('SELECT 1 FROM report_results WHERE report_id=?', (report_id,)).fetchone():
        return None
    now = time.time() if now is None else now
    if not _exists(store, 'chat_topics'):
        return None
    for topic in store.db.execute('SELECT id FROM chat_topics'):
        for report in _metadata_reports(store, topic['id'], now):
            if report['report_id'] == report_id:
                return report
    return None


def list_reports(store, topic_id, now=None):
    now = time.time() if now is None else now
    result, stored_ids = [], set()
    if _exists(store, 'report_results'):
        for row in store.db.execute('SELECT report_id FROM report_results WHERE topic_id=? ORDER BY generated_at DESC LIMIT 100', (topic_id,)):
            stored_ids.add(row['report_id'])
            report = get_report(store, row['report_id'], now)
            if report:
                result.append({k: v for k, v in report.items() if k not in ('rows', 'findings')})
    if _exists(store, 'chat_topics'):
        result.extend({k: v for k, v in report.items() if k not in ('rows', 'findings')}
                      for report in _metadata_reports(store, topic_id, now) if report['report_id'] not in stored_ids)
    return sorted(result, key=lambda report: report['generated_at'], reverse=True)[:100]


def prune(store, now=None):
    if not _exists(store, 'report_results'):
        return 0
    now = time.time() if now is None else now
    ids = [r[0] for r in store.db.execute('SELECT report_id FROM report_results') if _load(store, r[0], now) is None]
    store.db.executemany('DELETE FROM report_results WHERE report_id=?', [(r,) for r in ids])
    return len(ids)


def _metadata_reports(store, topic_id, now):
    """Read-only metadata for legacy or unfinished runs; never reconstruct findings."""
    from . import report_coverage
    result = []
    topic = _topic(store, topic_id)
    if topic is None:
        return result
    earliest = max(now - (retention.hours(store) or 72) * 3600, retention.cutoff(store, now) or 0)

    def header(report_id, origin, since, until, generated, state, packet_id=None, slot=None):
        pending = state in ('pending', 'sending', 'preparing', 'running', 'queued', 'awaiting_approval')
        failed = state in ('failed', 'cancelled', 'unknown', 'skipped')
        coverage = report_coverage.normalize({}, failed=failed)
        for key in ('stored', 'eligible', 'analyzed', 'excluded', 'remaining', 'failed_batches', 'unattempted_batches', 'repeated'):
            coverage[key] = None
        coverage['processing'] = 'pending' if pending else 'failed' if failed else 'partial'
        coverage['summary'] = ('Обработка ожидается или продолжается.' if pending else
                               'Исторические показатели анализа недоступны.')
        return dict(report_id=report_id, topic_id=topic_id, origin=origin,
                    state='pending' if pending else 'failed' if failed else 'stale', since=since, until=until,
                    generated_at=generated, expires_at=generated + (retention.hours(store) or 72) * 3600,
                    coverage=coverage, delivery=_delivery(store, dict(origin=origin, packet_id=packet_id, slot=slot)),
                    rows=[], findings=[], counts={'project': 0, 'vacancy': 0}, metadata_only=True,
                    message='Сохранены только сведения о запуске. Содержимое и точное покрытие этого результата недоступны.')

    if _exists(store, 'digest_runs'):
        for run in store.db.execute('SELECT * FROM digest_runs WHERE created>=? ORDER BY slot DESC LIMIT 100', (earliest,)):
            try:
                grant = json.loads(run['snapshot'])
                if str(grant['access_revision']) != str(store.access_revision()):
                    continue
                saved = next((t for t in grant['topics'] if t['id'] == topic_id), None)
                if saved is None or any(saved.get(k) != topic[k] for k in ('id', 'name', 'prompt', 'revision')) or not set(saved['chat_ids']) <= set(topic['chat_ids']):
                    continue
                ident = f"scheduled:{run['slot']}:{topic_id}"
                result.append(header(ident, 'scheduled', run['start'], run['slot'], run['created'], run['state'], slot=run['slot']))
            except (KeyError, TypeError, ValueError):
                continue
    if _exists(store, 'approval_packets'):
        for packet in store.db.execute('SELECT id,topic,created,state,coverage,revision,bot_id FROM approval_packets WHERE created>=? ORDER BY created DESC LIMIT 100', (earliest,)):
            try:
                if (_json(json.loads(packet['topic'])) != _json(topic) or str(packet['revision']) != str(store.access_revision())
                        or (store.meta('collector_bot_id') and packet['bot_id'] != int(store.meta('collector_bot_id')))):
                    continue
                coverage = json.loads(packet['coverage'])
                result.append(header(f"manual:{packet['id']}", 'manual', coverage.get('since'), coverage.get('until'),
                                     packet['created'], packet['state'], packet_id=packet['id']))
            except (KeyError, TypeError, ValueError):
                continue
    if _exists(store, 'analysis_job_topics'):
        for job in store.db.execute('''SELECT j.update_id,j.created,j.status,a.since,a.until,a.topic_revision
            FROM jobs j JOIN analysis_job_topics a ON a.update_id=j.update_id
            WHERE a.topic_id=? AND j.created>=? AND NOT EXISTS
            (SELECT 1 FROM approval_packets p WHERE p.update_id=j.update_id) ORDER BY j.created DESC LIMIT 100''', (topic_id, earliest)):
            if str(job['topic_revision']) != str(topic['revision']):
                continue
            state = job['status'] if job['status'] in ('queued', 'preparing', 'running') else 'failed'
            value = header(f"manual-job:{job['update_id']}", 'manual', job['since'], job['until'], job['created'], state)
            value['delivery'] = 'pending' if state != 'failed' else 'not_sent'
            value['message'] = ('Запрос ожидает обработки.' if state != 'failed' else
                                'Анализ не был завершён. Подтверждённых находок нет; это не означает отсутствие полезных сообщений.')
            result.append(value)
    return result
