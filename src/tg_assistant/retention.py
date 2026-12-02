"""Rolling local content retention; operational IDs and configuration survive."""
import json
import math
import sqlite3
import time


def _stamp(value):
    try:
        value = float(value)
        return value if math.isfinite(value) and value > 0 else None
    except (TypeError, ValueError):
        return None


def hours(store):
    value = store.meta('retention_hours')
    return int(value) if value is not None else None


def cutoff(store, now=None):
    period = hours(store)
    if period is None:
        return None
    current = time.time() if now is None else float(now)
    return max(current - period * 3600, float(store.meta('retention_watermark', '0')))


def register_connection(connection):
    """Register the dynamic retention clock once, before any statements run."""
    connection.create_function('retention_now', 0, lambda: time.time())


def ensure_schema(store):
    store.db.execute('CREATE TABLE IF NOT EXISTS retention_jobs(update_id INTEGER PRIMARY KEY,expires REAL NOT NULL)')
    effective = "MAX(retention_now()-CAST((SELECT value FROM meta WHERE key='retention_hours') AS REAL)*3600,CAST(COALESCE((SELECT value FROM meta WHERE key='retention_watermark'),'0') AS REAL))"
    for table in ('messages', 'transcripts'):
        if table == 'messages':
            invalid = f"typeof(new.date) NOT IN ('real','integer') OR new.date<=0 OR new.date>1.7976931348623157e308 OR new.date<{effective} OR EXISTS(SELECT 1 FROM messages WHERE chat_id=new.chat_id AND id=new.id AND date<{effective}) OR EXISTS(SELECT 1 FROM deletions WHERE chat_id=new.chat_id AND id=new.id)"
        else:
            invalid = f"NOT EXISTS(SELECT 1 FROM messages WHERE chat_id=new.chat_id AND id=new.id AND deleted=0 AND typeof(date) IN ('real','integer') AND date>0 AND date<=1.7976931348623157e308 AND date>={effective})"
        for operation in ('INSERT', 'UPDATE'):
            scrub = " AND NOT (new.deleted=1 AND COALESCE(new.text,'')='' AND new.media IS NULL)" if table == 'messages' and operation == 'UPDATE' else ''
            store.db.execute(f"""CREATE TRIGGER IF NOT EXISTS retention_{table}_{operation.lower()}
                BEFORE {operation} ON {table} WHEN EXISTS(SELECT 1 FROM meta WHERE key='retention_hours'){scrub} BEGIN
                INSERT INTO meta(key,value) VALUES('retention_watermark',{effective}) ON CONFLICT(key) DO UPDATE SET value=excluded.value;
                SELECT CASE WHEN {invalid} THEN RAISE(IGNORE) END; END""")
    for operation in ('INSERT', 'UPDATE'):
        store.db.execute(f"""CREATE TRIGGER IF NOT EXISTS retention_jobs_{operation.lower()}
            BEFORE {operation} ON jobs WHEN EXISTS(SELECT 1 FROM meta WHERE key='retention_hours')
            AND new.status IS NOT 'expired' AND (typeof(new.created) NOT IN ('real','integer') OR new.created<=0 OR new.created>1.7976931348623157e308 OR new.created<{effective} OR EXISTS(SELECT 1 FROM jobs WHERE update_id=new.update_id AND status='expired')
              OR EXISTS(SELECT 1 FROM retention_jobs WHERE update_id=new.update_id AND expires<{effective}))
            BEGIN SELECT RAISE(IGNORE); END""")


def ensure_policy(store, hours=72, now=None):
    if hours not in (48, 72):
        raise ValueError('Retention must be 48 or 72 hours')
    with store.db:
        store.db.execute('INSERT OR IGNORE INTO meta VALUES(?,?)', ('retention_hours', str(hours)))
        store.db.execute('INSERT OR IGNORE INTO meta VALUES(?,?)', ('retention_enabled_at', str(time.time() if now is None else now)))
    return prune(store, now=now, force=True)


def set_hours(store, hours, now=None):
    if hours not in (48, 72):
        raise ValueError('Retention must be 48 or 72 hours')
    store.set_meta('retention_hours', hours)
    return prune(store, now=now, force=True)


def source_live(store, source, now=None):
    boundary = cutoff(store, now)
    if boundary is None:
        return True
    if not isinstance(source, dict):
        return False
    # Prefer the immutable source date in a snapshot, never an edit timestamp.
    date = _stamp(source.get('date'))
    try:
        row = store.db.execute('SELECT date,deleted FROM messages WHERE chat_id=? AND id=?',
                               (source['chat_id'], source['id'])).fetchone()
    except (KeyError, TypeError, sqlite3.Error):
        return False
    if row is None or row['deleted']:
        return False
    original = _stamp(row['date'])
    if 'date' in source and (date is None or date < boundary):
        return False
    return original is not None and original >= boundary


def sources_live(store, sources, now=None):
    if cutoff(store, now) is None:
        return True
    try:
        sources = json.loads(sources) if isinstance(sources, str) else sources
        return isinstance(sources, list) and bool(sources) and all(source_live(store, source, now) for source in sources)
    except (ValueError, TypeError):
        return False


def register_sources(store, update_id, sources, now=None):
    """Persist the earliest source date as an immutable job deadline watermark.

    Must be called in the packet creation transaction. Deadlines compare with
    cutoff, so increasing the retention period cannot restore expired work.
    """
    if hours(store) is None:
        return True
    if not sources_live(store, sources, now):
        _expire_job(store, update_id)
        return False
    sources = json.loads(sources) if isinstance(sources, str) else sources
    dates = [store.db.execute('SELECT date FROM messages WHERE chat_id=? AND id=?',
                             (source['chat_id'], source['id'])).fetchone()[0] for source in sources]
    store.db.execute('INSERT INTO retention_jobs VALUES(?,?) ON CONFLICT(update_id) DO UPDATE SET expires=MIN(expires,excluded.expires) WHERE excluded.expires<expires',
                     (update_id, min(dates)))
    return True


def _tables(store):
    return {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def job_live(store, update_id, now=None):
    row = store.db.execute('SELECT * FROM jobs WHERE update_id=?', (update_id,)).fetchone()
    if row is None or row['status'] == 'expired':
        return False
    boundary = cutoff(store, now)
    if boundary is None:
        return True
    created = _stamp(row['created'])
    if created is None or created < boundary:
        return False
    expiry = store.db.execute('SELECT expires FROM retention_jobs WHERE update_id=?', (update_id,)).fetchone()
    if expiry and expiry[0] < boundary:
        return False
    if 'approval_packets' in _tables(store):
        columns = {r[1] for r in store.db.execute('PRAGMA table_info(approval_packets)')}
        if not {'update_id', 'sources', 'state'} <= columns:
            return not bool(row['answer'])
        packets = store.db.execute('SELECT sources,state FROM approval_packets WHERE update_id=?', (update_id,)).fetchall()
        if packets and any(p['state'] == 'expired' or not sources_live(store, p['sources'], now) for p in packets):
            return False
    return True


def _expire_job(store, update_id):
    store.db.execute("UPDATE jobs SET status='expired',question=NULL,answer=NULL,error=NULL WHERE update_id=?", (update_id,))
    store.db.execute('UPDATE dialogs SET quoted=NULL WHERE update_id=? OR parent_id=?', (update_id, update_id))
    for table in ('reminders', 'reminder_requests', 'voice_jobs'):
        store.db.execute(f'DELETE FROM {table} WHERE update_id=?', (update_id,))


def prune(store, now=None, force=False):
    boundary = cutoff(store, now)
    if boundary is None:
        return 0
    current = time.time() if now is None else float(now)
    last = float(store.meta('retention_last_prune', '0'))
    if not force and 0 <= current-last < 60:
        return 0
    store.db.commit()
    store.db.execute('PRAGMA secure_delete=ON')
    changed = store.db.total_changes
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        boundary = cutoff(store, now)
        store.db.execute("INSERT OR REPLACE INTO meta VALUES('retention_watermark',?)", (str(boundary),))
        tables = _tables(store)
        if 'report_results' in tables:
            from . import report_results
            report_results.prune(store, now=current)
        if 'opportunity_actions' in tables:
            from . import opportunity_actions
            opportunity_actions.prune(store, now=current)
        if 'approval_packets' in tables:
            columns = {r[1] for r in store.db.execute('PRAGMA table_info(approval_packets)')}
            for row in store.db.execute('SELECT rowid AS retention_rowid,* FROM approval_packets').fetchall():
                p = dict(row)
                created = _stamp(p.get('created'))
                expired = p.get('state') == 'expired' or created is None or created < boundary or not sources_live(store, p.get('sources'), now)
                if expired:
                    values = {'state':'expired','body':'','sources':'[]','question':'', 'coverage':'{}','topic':'{}','packet':''}
                    updates = {key:value for key,value in values.items() if key in columns and p.get(key) != value}
                    if updates:
                        store.db.execute('UPDATE approval_packets SET '+','.join(key+'=?' for key in updates)+' WHERE rowid=?', (*updates.values(),p['retention_rowid']))
                    if 'approval_batches' in tables and 'id' in p:
                        store.db.execute("UPDATE approval_batches SET state='expired',items='[]' WHERE packet_id=? AND (state!='expired' OR items!='[]')", (p['id'],))
                    if 'update_id' in p:
                        job = store.db.execute('SELECT status,question,answer,error FROM jobs WHERE update_id=?', (p['update_id'],)).fetchone()
                        if job and (job['status'] != 'expired' or job['question'] or job['answer'] or job['error']):
                            _expire_job(store, p['update_id'])
                elif 'update_id' in p:
                    register_sources(store, p['update_id'], p['sources'], now)
        enabled = float(store.meta('retention_enabled_at', str(current)))
        for job in store.db.execute('SELECT * FROM jobs').fetchall():
            # Existing generated answers without source lineage cannot establish age.
            legacy = job['answer'] and _stamp(job['created']) is not None and job['created'] < enabled and not store.db.execute('SELECT 1 FROM retention_jobs WHERE update_id=?', (job['update_id'],)).fetchone()
            if (legacy or not job_live(store, job['update_id'], now)) and (job['status'] != 'expired' or job['question'] or job['answer'] or job['error']):
                _expire_job(store, job['update_id'])
        if 'digest_runs' in tables:
            for run in store.db.execute('SELECT * FROM digest_runs').fetchall():
                batches = store.db.execute('SELECT sources,body,items FROM digest_batches WHERE slot=?', (run['slot'],)).fetchall()
                if (run['state'] != 'cancelled' or run['snapshot'] != '{}' or any(b['body'] or b['sources'] != '[]' or b['items'] != '[]' for b in batches) or store.db.execute("SELECT 1 FROM digest_parts WHERE slot=? AND text!=''", (run['slot'],)).fetchone()) and (_stamp(run['created']) is None or run['created'] < boundary or any(not sources_live(store,b['sources'],now) for b in batches)):
                    store.db.execute("UPDATE digest_runs SET state='cancelled',snapshot='{}' WHERE slot=?", (run['slot'],))
                    lineage = ",lineage='[]'" if 'lineage' in {r[1] for r in store.db.execute('PRAGMA table_info(digest_batches)')} else ''
                    store.db.execute("UPDATE digest_batches SET body='',sources='[]',items='[]',state='cancelled'" + lineage + " WHERE slot=?", (run['slot'],))
                    store.db.execute("UPDATE digest_parts SET text='',state='cancelled' WHERE slot=?", (run['slot'],))
        if 'digest_reviews' in tables:
            store.db.execute('DELETE FROM digest_reviews WHERE created IS NULL OR created<?', (boundary,))
        store.db.execute('UPDATE dialogs SET quoted=NULL WHERE quoted IS NOT NULL AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.update_id=dialogs.update_id)')
        store.db.execute('DELETE FROM voice_jobs WHERE date<?', (boundary,))
        store.db.execute("INSERT OR IGNORE INTO deletions SELECT chat_id,id FROM messages WHERE typeof(date) NOT IN ('real','integer') OR date<=0 OR date>1.7976931348623157e308 OR date<?", (boundary,))
        store.db.execute("DELETE FROM transcripts WHERE NOT EXISTS(SELECT 1 FROM messages m WHERE m.chat_id=transcripts.chat_id AND m.id=transcripts.id AND typeof(m.date) IN ('real','integer') AND m.date>0 AND m.date<=1.7976931348623157e308 AND m.date>=? AND m.deleted=0)", (boundary,))
        purged = store.db.execute("DELETE FROM messages WHERE typeof(date) NOT IN ('real','integer') OR date<=0 OR date>1.7976931348623157e308 OR date<?", (boundary,)).rowcount
        store.db.execute("INSERT OR REPLACE INTO meta VALUES('retention_last_prune',?)", (str(current),))
    if store.db.total_changes-changed > 2:
        try:
            store._compact_selected_storage()
        except (sqlite3.Error, OSError):
            store.db.rollback()
            store.set_meta('cleanup_pending', '1')
        else:
            store.set_meta('cleanup_pending', '0')
    return purged
