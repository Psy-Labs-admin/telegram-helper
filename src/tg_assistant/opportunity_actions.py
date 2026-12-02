"""Owner annotations on live, validated offers; no content or model feedback sends."""
import hashlib
import json
import time
import unicodedata

STATUSES = ('new', 'interested', 'applied', 'replied', 'closed')
FEEDBACK = ('', 'useful', 'not_fit', 'duplicate', 'noise')
REASONS = ('', 'direction', 'conditions', 'application', 'other')


class ActionError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def ensure_schema(store):
    store.db.execute('''CREATE TABLE IF NOT EXISTS opportunity_actions(
      action_key TEXT PRIMARY KEY, report_id TEXT NOT NULL, row_id TEXT NOT NULL,
      status TEXT NOT NULL, feedback TEXT NOT NULL, reason TEXT NOT NULL,
      revision INTEGER NOT NULL, updated REAL NOT NULL, expires_at REAL NOT NULL,
      topic_id INTEGER NOT NULL DEFAULT 0)''')
    if 'topic_id' not in {row[1] for row in store.db.execute('PRAGMA table_info(opportunity_actions)')}:
        store.db.execute('ALTER TABLE opportunity_actions ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 0')


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def _normal(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value or '')).casefold().split())


def _keys(report, sources):
    """Conservative identity: source versions + grounded offer, never model rank.

    Multiple indistinguishable offers and legacy ungrounded findings deliberately
    stay report-local. We do not guess which of them the owner annotated.
    """
    from .report_results import STRICT_SOURCE_POLICY, DIRECT_SOURCE_POLICY
    policy = report.get('source_policy', STRICT_SOURCE_POLICY)
    if policy not in (STRICT_SOURCE_POLICY, DIRECT_SOURCE_POLICY):
        raise ActionError('Правила проверки сводки неизвестны. Обновите результаты.', 409)
    fields = ('chat_id', 'id', 'text', 'date', 'edit_date', 'sender_id',
              'sender_name', 'sender_username', 'forwarded', 'forward_chat_id',
              'forum_topic_id', 'reply_to')
    if policy == DIRECT_SOURCE_POLICY:
        fields = tuple(key for key in fields if key != 'edit_date')
    versions = {f"{s['chat_id']}:{s['id']}": _hash({key: s.get(key) for key in fields})
                for s in sources}
    candidates = {}
    for row in report['rows']:
        refs = sorted({s['source_id'] for s in row['source_links']})
        if not refs or any(ref not in versions for ref in refs):
            raise ActionError('Источники предложения изменились. Обновите результаты.', 409)
        facts = {key: _normal(row.get(key)) for key in
                 ('company', 'position', 'offer', 'stages', 'application', 'agency')}
        # Both identity and substantive terms must be evidenced. A title alone
        # can describe several different offers inside the same post.
        if all(facts[key] for key in ('company', 'position', 'offer')):
            identity = [report['topic_id'], row['category'], facts,
                        [(ref, versions[ref]) for ref in refs]]
            # Keep legacy keys byte-for-byte; new direct reports explicitly
            # version the identity that tolerates edit timestamp-only updates.
            candidate = _hash([policy, *identity] if policy == DIRECT_SOURCE_POLICY else identity)
        else:
            candidate = None
        candidates[row['row_id']] = candidate
    counts = {}
    for candidate in candidates.values():
        if candidate:
            counts[candidate] = counts.get(candidate, 0) + 1
    return {row_id: candidate if candidate and counts[candidate] == 1 else
            _hash(['report-local', report['report_id'], row_id])
            for row_id, candidate in candidates.items()}


def _public(row=None):
    return {key: row[key] for key in ('status', 'feedback', 'reason', 'revision')} if row else {
        'status': 'new', 'feedback': '', 'reason': '', 'revision': 0}


def annotate(store, validated, now=None):
    """Attach local annotations to an already validated report in the read transaction."""
    report, _items, sources = validated
    current = time.time() if now is None else now
    keys = _keys(report, sources)
    result = dict(report, rows=[])
    for row in report['rows']:
        action = store.db.execute('SELECT * FROM opportunity_actions WHERE action_key=? AND expires_at>?',
                                  (keys[row['row_id']], current)).fetchone()
        result['rows'].append(dict(row, action=_public(action)))
    return result


def update(store, body, now=None):
    required = {'report_id', 'row_id', 'status', 'feedback', 'reason', 'expected_revision'}
    if (not isinstance(body, dict) or set(body) != required or
            any(not isinstance(body[key], str) or not 1 <= len(body[key]) <= 160
                for key in ('report_id', 'row_id')) or
            not isinstance(body['status'], str) or body['status'] not in STATUSES or
            not isinstance(body['feedback'], str) or body['feedback'] not in FEEDBACK or
            not isinstance(body['reason'], str) or body['reason'] not in REASONS or
            (body['feedback'] != 'not_fit' and body['reason']) or
            type(body['expected_revision']) is not int or not 0 <= body['expected_revision'] <= 2**31):
        raise ActionError('Некорректный статус или оценка предложения.')
    from . import report_results
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        current = time.time() if now is None else now
        valid = report_results.get_validated(store, body['report_id'], now=current)
        if valid is None:
            raise ActionError('Сводка устарела или недоступна. Обновите результаты.', 409)
        report, _items, sources = valid
        keys = _keys(report, sources)
        if body['row_id'] not in keys or report.get('state') not in ('ready', 'partial'):
            raise ActionError('Предложение недоступно. Обновите результаты.', 409)
        key = keys[body['row_id']]
        existing = store.db.execute('SELECT * FROM opportunity_actions WHERE action_key=?', (key,)).fetchone()
        if existing and existing['expires_at'] <= current:
            raise ActionError('Срок хранения предложения истёк. Обновите результаты.', 409)
        revision = existing['revision'] if existing else 0
        if body['expected_revision'] != revision:
            raise ActionError('Оценка уже изменена в другом окне. Обновите результаты.', 409)
        from . import retention
        row = next(row for row in report['rows'] if row['row_id'] == body['row_id'])
        cited = {s['source_id'] for s in row['source_links']}
        dates = [s['date'] for s in sources if f"{s['chat_id']}:{s['id']}" in cited]
        expiry = min([current] + dates) + (retention.hours(store) or 72) * 3600
        if not isinstance(expiry, (int, float)) or not current < expiry <= current + 72 * 3600:
            raise ActionError('Срок хранения предложения истёк. Обновите результаты.', 409)
        if existing:
            expiry = min(expiry, existing['expires_at'])
        action = {name: body[name] for name in ('status', 'feedback', 'reason')}
        action['revision'] = revision + 1
        store.db.execute('''INSERT INTO opportunity_actions
          (action_key,report_id,row_id,status,feedback,reason,revision,updated,expires_at,topic_id)
          VALUES(?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(action_key) DO UPDATE SET report_id=excluded.report_id,row_id=excluded.row_id,
          status=excluded.status,feedback=excluded.feedback,reason=excluded.reason,
          revision=excluded.revision,updated=excluded.updated,expires_at=MIN(expires_at,excluded.expires_at)''',
          (key, body['report_id'], body['row_id'], action['status'], action['feedback'], action['reason'],
           action['revision'], current, expiry, report['topic_id']))
        return {'action': action}


def prune(store, now=None):
    """Called in retention's transaction, after pruning report snapshots."""
    from . import report_results
    current = time.time() if now is None else now
    store.db.execute('DELETE FROM opportunity_actions WHERE expires_at<=?', (current,))
    # A report may expire because of an unrelated older source. Preserve an
    # annotation when a newer valid report still contains the exact same offer.
    live = {}
    for action in store.db.execute('SELECT * FROM opportunity_actions').fetchall():
        topic = action['topic_id']
        if topic not in live:
            matches = {}
            reports = store.db.execute('SELECT report_id FROM report_results WHERE topic_id=? ORDER BY generated_at', (topic,)).fetchall()
            for row in reports:
                valid = report_results.get_validated(store, row['report_id'], now=current)
                if valid is None:
                    continue
                report, _items, sources = valid
                if report['state'] not in ('ready', 'partial'):
                    continue
                for row_id, key in _keys(report, sources).items():
                    matches[key] = (report['report_id'], row_id)
            live[topic] = matches
        match = live[topic].get(action['action_key'])
        if match:
            if (action['report_id'], action['row_id']) != match:
                store.db.execute('UPDATE opportunity_actions SET report_id=?,row_id=? WHERE action_key=?', (*match,action['action_key']))
        else:
            store.db.execute('DELETE FROM opportunity_actions WHERE action_key=?', (action['action_key'],))
