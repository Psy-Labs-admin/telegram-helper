"""Explicit, finite continuation grants over frozen direct-topic evidence."""
import json
import secrets
import time
from . import approval as a, retention, topic_summary


def evidence_review_mode(manifest, seq):
    """Only an explicit review grant authorizes the bounded local fallback."""
    from .extraction_correction import REVIEW_UNQUOTED_EVIDENCE_V1
    grant = manifest.get('continuation', {})
    return (grant.get('correction_policy') == REVIEW_UNQUOTED_EVIDENCE_V1
            and seq in grant.get('sequences', ()))


def dispatch_request(manifest, seq):
    """Derive a granted corrected request; lineage always keeps original bytes."""
    grant = manifest.get('continuation', {})
    original = manifest['requests'][seq]
    if 'correction_policy' not in grant or seq not in grant['sequences']:
        return original
    from . import extraction_correction
    try:
        return extraction_correction.request(original, grant['correction_policy'], max_chars=topic_summary.BATCH_CHARS)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        raise a.ApprovalError('Корректирующий запрос недействителен или превышает лимит.') from None


def _grant(parent, original, rows, failed, attempts, correction_policy):
    grant = {'parent_packet_id': parent['id'], 'parent_integrity': parent['integrity'],
             'parent_batches_hash': a._hash(a._json(rows)), 'sequences': failed,
             'max_attempts': attempts, 'max_calls': len(failed) * attempts}
    if correction_policy is not None:
        if any(rows[seq]['failure_code'] != 'invalid_extraction' for seq in failed):
            raise a.ApprovalError('Корректирующий запрос доступен только после ошибки извлечения.')
        grant['correction_policy'] = correction_policy
    manifest = {**original, 'continuation': grant}
    requests = {seq: dispatch_request(manifest, seq) for seq in failed}
    if correction_policy is not None:
        grant['corrected_request_hashes'] = {str(seq): a._hash(requests[seq]) for seq in failed}
    grant['max_serialized_chars'] = sum(map(len, requests.values())) * attempts
    return grant


def _batches(store, packet_id):
    return [dict(row) for row in store.db.execute(
        'SELECT * FROM approval_batches WHERE packet_id=? ORDER BY seq', (packet_id,))]


def _parent(store, parent_id, owner_id, bot_id, seen=()):
    row = store.db.execute('SELECT * FROM approval_packets WHERE id=?', (parent_id,)).fetchone()
    packet = dict(row) if row else None
    if (not packet or packet['owner_id'] != owner_id or packet['bot_id'] != bot_id
            or packet['authorization_mode'] != 'direct' or packet['state'] != 'unknown'):
        raise a.ApprovalError('Нужен завершённый частичный прямой запрос владельца.')
    job = store.db.execute('SELECT * FROM jobs WHERE update_id=?', (packet['update_id'],)).fetchone()
    if not job or job['status'] not in ('ready', 'done'):
        raise a.ApprovalError('Исходная сводка ещё выполняется или отменена.')
    a.validate_content(store, packet, _continuation_seen=seen)
    manifest = json.loads(packet['body'])
    rows = _batches(store, parent_id)
    if (manifest.get('type') != 'topic_summary_v1' or
            [row['seq'] for row in rows] != list(range(len(manifest['requests']))) or
            any(row['state'] not in ('sent', 'failed') for row in rows)):
        raise a.ApprovalError('Продолжение недоступно: есть незавершённые попытки.')
    failed = [row['seq'] for row in rows if row['state'] == 'failed']
    if not failed or any(rows[seq]['failure_code'] not in a._RETRY_CODES for seq in failed):
        raise a.ApprovalError('Нет безопасно повторяемых неудачных пакетов.')
    for row in rows:
        if row['state'] == 'sent':
            try:
                topic_summary.parse(a._json({'items': json.loads(row['items'])}), manifest['requests'][row['seq']])
            except (ValueError, TypeError):
                raise a.ApprovalError('Сохранённый успешный результат повреждён.') from None
    return packet, manifest, rows, failed


def validate(store, packet, manifest, seen=()):
    """Bind every recheck to the parent manifest AND unchanged local results."""
    if packet['id'] in seen or len(seen) >= 16:
        raise a.ApprovalError('Цепочка продолжений повреждена или слишком длинная.')
    seen = (*seen, packet['id'])
    grant = manifest['continuation']
    if type(grant['parent_packet_id']) is not int or grant['parent_packet_id'] >= packet['id']:
        raise a.ApprovalError('Неверная связь исходного запроса.')
    parent, original, rows, failed = _parent(store, grant['parent_packet_id'], packet['owner_id'], packet['bot_id'], seen)
    expected = {**original, 'continuation': grant}
    attempts = grant['max_attempts']
    if (type(attempts) is not int or not 1 <= attempts <= 3 or
            grant != _grant(parent, original, rows, failed, attempts, grant.get('correction_policy'))
            or manifest != expected or any(packet[k] != parent[k] for k in ('question', 'sources', 'topic', 'coverage', 'revision'))):
        raise a.ApprovalError('Разрешение продолжения или исходный результат изменились.')
    binding = store.db.execute('SELECT continuation_packet_id FROM analysis_job_topics WHERE update_id=?', (packet['update_id'],)).fetchone()
    if not binding or binding[0] != packet['id']:
        raise a.ApprovalError('Продолжение не связано с новым запросом.')
    link = store.db.execute('SELECT child_packet_id FROM summary_continuation_grants WHERE parent_packet_id=?', (parent['id'],)).fetchone()
    if not link or link[0] != packet['id']:
        raise a.ApprovalError('Разрешение продолжения уже использовано или повреждено.')
    child_rows = _batches(store, packet['id'])
    if [row['seq'] for row in child_rows] != list(range(len(rows))):
        raise a.ApprovalError('Неполный план продолжения.')
    for row in child_rows:
        seq = row['seq']
        if seq not in failed:
            expected_items = topic_summary.parse(a._json({'items': json.loads(rows[seq]['items'])}), original['requests'][seq])
            if (row['state'] != 'sent' or row['attempts'] != 0 or row['charged_chars'] != 0 or
                    row['failure_code'] or json.loads(row['items']) != expected_items or
                    store.db.execute('SELECT 1 FROM approval_batch_attempts WHERE packet_id=? AND seq=?',
                                     (packet['id'], seq)).fetchone()):
                raise a.ApprovalError('Повторно используемый результат изменился.')
        elif (type(row['attempts']) is not int or not 0 <= row['attempts'] <= attempts or
                row['charged_chars'] != row['attempts'] * len(dispatch_request(manifest, seq))):
            raise a.ApprovalError('Учёт попыток продолжения повреждён.')
        if row['state'] == 'sent':
            topic_summary.parse(a._json({'items': json.loads(row['items'])}), original['requests'][seq])
    return grant


def queue_continuation(store, parent_id, new_update_id, owner_id, bot_id, *, max_attempts=3, correction_policy=None):
    """Queue an explicit owner grant; successful requests never receive a grant."""
    a.ensure_schema(store)
    if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
        raise a.ApprovalError('Продолжение допускает от одной до трёх попыток.')
    try:
        store.db.execute('BEGIN IMMEDIATE')
        if store.db.execute("SELECT 1 FROM jobs WHERE status IN ('queued','preparing','awaiting_approval','running')").fetchone():
            raise a.ApprovalError('Дождитесь завершения текущих запросов.')
        if store.db.execute('SELECT 1 FROM jobs WHERE update_id=?', (new_update_id,)).fetchone():
            raise a.ApprovalError('Этот запрос уже использован.')
        if store.db.execute('SELECT 1 FROM summary_continuation_grants WHERE parent_packet_id=?', (parent_id,)).fetchone():
            raise a.ApprovalError('Продолжение уже создано; используйте его частичный результат.')
        parent, original, rows, failed = _parent(store, parent_id, owner_id, bot_id)
        grant = _grant(parent, original, rows, failed, max_attempts, correction_policy)
        manifest = {**original, 'continuation': grant}
        topic = json.loads(parent['topic']); coverage = original['coverage']
        context = dict(topic_id=topic['id'], topic_revision=str(topic['revision']),
                       since=coverage['since'], until=coverage['until'], dispatch_mode='direct', owner_id=owner_id, bot_id=bot_id)
        store.db.execute("INSERT INTO jobs(update_id,question,status,created,delivery_part) VALUES(?,?,'queued',?,0)",
                         (new_update_id, parent['question'], time.time()))
        body = a._json(manifest)
        cursor = store.db.execute("""INSERT INTO approval_packets(update_id,owner_id,bot_id,token,hash,body,revision,sources,
            created,state,question,coverage,topic,authorization_mode,authorization_context)
            VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,?,'direct',?)""",
            (new_update_id, owner_id, bot_id, secrets.token_hex(12), a._hash(body), body, parent['revision'], parent['sources'],
             time.time(), parent['question'], parent['coverage'], parent['topic'], a._json(context)))
        child_id = cursor.lastrowid
        store.db.execute('INSERT INTO summary_continuation_grants VALUES(?,?)', (parent_id, child_id))
        store.db.execute('''INSERT INTO analysis_job_topics(update_id,topic_id,topic_revision,since,until,dispatch_mode,owner_id,bot_id,continuation_packet_id)
            VALUES(?,?,?,?,?,?,?,?,?)''', (new_update_id, *[context[k] for k in a._DIRECT_FIELDS], child_id))
        packet = dict(store.db.execute('SELECT * FROM approval_packets WHERE id=?', (child_id,)).fetchone())
        store.db.execute('UPDATE approval_packets SET integrity=? WHERE id=?', (a._integrity(packet), child_id))
        for row in rows:
            reused = row['state'] == 'sent'
            items = topic_summary.parse(a._json({'items': json.loads(row['items'])}), original['requests'][row['seq']]) if reused else []
            store.db.execute('INSERT INTO approval_batches(packet_id,seq,state,items) VALUES(?,?,?,?)',
                             (child_id, row['seq'], 'sent' if reused else 'pending', a._json(items)))
        if not retention.register_sources(store, new_update_id, original['sources']):
            raise a.ApprovalError('Источники вышли за срок хранения.')
        store.db.commit()
        return a.get_packet(store, child_id)
    except Exception:
        store.db.rollback()
        raise
