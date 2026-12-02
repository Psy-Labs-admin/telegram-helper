"""Immutable, topic-only collection restrictions for newly selected forums."""
import time
import unicodedata

from . import chat_settings as settings


def ensure_schema(store):
    store.db.execute('''CREATE TABLE IF NOT EXISTS forum_sources(
      chat_id INTEGER PRIMARY KEY,topic_id INTEGER NOT NULL CHECK(typeof(topic_id)='integer' AND topic_id>1),
      title TEXT NOT NULL,verified_title TEXT,state TEXT NOT NULL CHECK(state IN ('pending','verified','error')),
      requested_at REAL NOT NULL,verified_at REAL,error TEXT)''')
    store.db.execute('''CREATE TRIGGER IF NOT EXISTS forum_source_immutable
      BEFORE UPDATE OF chat_id,topic_id,title ON forum_sources
      WHEN new.chat_id IS NOT old.chat_id OR new.topic_id IS NOT old.topic_id OR new.title IS NOT old.title
      BEGIN SELECT RAISE(ABORT,'Forum restriction is immutable'); END''')
    store.db.execute('''CREATE TRIGGER IF NOT EXISTS forum_source_no_delete BEFORE DELETE ON forum_sources
      BEGIN SELECT RAISE(ABORT,'Forum restriction is immutable'); END''')
    for operation in ('INSERT', 'UPDATE'):
        scrub = ''
        if operation == 'UPDATE':
            unchanged = ' AND '.join(
                f'new.{r[1]} IS old.{r[1]}' for r in store.db.execute('PRAGMA table_info(messages)')
                if r[1] not in ('text', 'media', 'deleted'))
            scrub = f"""AND NOT (new.deleted=1 AND new.text='' AND new.media IS NULL
              AND {unchanged} AND EXISTS(SELECT 1 FROM forum_sources f
                WHERE f.chat_id=old.chat_id AND old.forum_topic_id=f.topic_id))"""
        store.db.execute(f'''CREATE TRIGGER IF NOT EXISTS forum_messages_{operation.lower()}
          BEFORE {operation} ON messages
          WHEN EXISTS(SELECT 1 FROM forum_sources WHERE chat_id=new.chat_id)
          AND NOT EXISTS(SELECT 1 FROM forum_sources f WHERE f.chat_id=new.chat_id AND f.state='verified'
            AND typeof(new.forum_topic_id)='integer' AND new.forum_topic_id=f.topic_id)
          {scrub}
          BEGIN SELECT RAISE(IGNORE); END''')
        for table in ('transcripts', 'deletions'):
            live = 'AND m.deleted=0' if table == 'transcripts' else ''
            store.db.execute(f'''CREATE TRIGGER IF NOT EXISTS forum_{table}_{operation.lower()}
              BEFORE {operation} ON {table}
              WHEN EXISTS(SELECT 1 FROM forum_sources WHERE chat_id=new.chat_id)
              AND NOT EXISTS(SELECT 1 FROM messages m JOIN forum_sources f ON f.chat_id=m.chat_id
                WHERE m.chat_id=new.chat_id AND m.id=new.id AND f.state='verified'
                AND typeof(m.forum_topic_id)='integer' AND m.forum_topic_id=f.topic_id {live})
              BEGIN SELECT RAISE(IGNORE); END''')


def source(store, chat_id):
    row = store.db.execute('SELECT * FROM forum_sources WHERE chat_id=?', (chat_id,)).fetchone()
    return dict(row) if row else None


def sources(store):
    return [dict(r) for r in store.db.execute('SELECT * FROM forum_sources ORDER BY chat_id')]


def pending_sources(store):
    return [dict(r) for r in store.db.execute("SELECT * FROM forum_sources WHERE state='pending' ORDER BY chat_id")]


def _unused(store, chat_id):
    chat = store.db.execute('SELECT kind FROM chats WHERE id=?', (chat_id,)).fetchone()
    if (chat is None or chat['kind'] not in ('group', 'supergroup')
            or chat_id in (777000, int(store.meta('collector_bot_id', '0')))):
        raise settings.SettingsError('Forum source must be a known nonsystem group.')
    for table in ('allowed_chats', 'messages', 'transcripts', 'deletions', 'topic_chats', 'auto_chat_preferences'):
        if store.db.execute(f'SELECT 1 FROM {table} WHERE chat_id=? LIMIT 1', (chat_id,)).fetchone():
            raise settings.SettingsError('Forum source requires a fresh, unused parent group.')


def request_source(store, chat_id, topic_id, title):
    if type(chat_id) is not int or type(topic_id) is not int or topic_id <= 1 or not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
        raise settings.SettingsError('Invalid forum source.')
    title = title.strip()
    with settings._mutation(store, None):
        existing = source(store, chat_id)
        if existing:
            if existing['topic_id'] != topic_id or existing['title'] != title:
                raise settings.SettingsError('Forum restriction cannot be changed.')
            expired = (existing['state'] == 'verified' and existing['verified_at'] is not None
                       and time.time() - existing['verified_at'] > 900)
            if existing['state'] != 'error' and not expired:
                return existing
            _unused(store, chat_id)
            store.db.execute("""UPDATE forum_sources SET state='pending',requested_at=?,
              verified_title=NULL,verified_at=NULL,error=NULL WHERE chat_id=?""", (time.time(), chat_id))
        else:
            _unused(store, chat_id)
            store.db.execute("INSERT INTO forum_sources(chat_id,topic_id,title,state,requested_at) VALUES(?,?,?,'pending',?)", (chat_id, topic_id, title, time.time()))
        settings.bump_revision(store)
        store.db.execute("INSERT INTO meta VALUES('access_revision','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
    return source(store, chat_id)


def _title(value):
    if not isinstance(value, str):
        return None
    normalized = unicodedata.normalize('NFKC', value).casefold()
    return ' '.join(''.join('-' if unicodedata.category(c) == 'Pd' or c == '\u2212' else c for c in normalized).split())


def verify_source(store, chat_id, topic_id, actual_title):
    existing = source(store, chat_id)
    if existing is None:
        return False
    valid = type(topic_id) is int and topic_id == existing['topic_id'] and _title(actual_title) == _title(existing['title'])
    store.db.execute('UPDATE forum_sources SET verified_title=?,state=?,verified_at=?,error=? WHERE chat_id=?',
                     (actual_title[:200] if valid else None, 'verified' if valid else 'error', time.time() if valid else None,
                      None if valid else 'topic_verification_failed', chat_id))
    store.db.commit()
    return valid


def fail_source(store, chat_id, error=None):
    # Exception text may contain Telegram payloads or credentials; never persist it.
    store.db.execute("UPDATE forum_sources SET state='error',verified_at=NULL,error='topic_verification_failed' WHERE chat_id=?", (chat_id,))
    store.db.commit()


def activate_source(store, chat_id, analysis_topic_id, expected_revision, expected_access_revision):
    if (type(chat_id) is not int or type(analysis_topic_id) is not int
            or not isinstance(expected_revision, str) or not isinstance(expected_access_revision, str)):
        raise settings.SettingsError('Invalid forum activation.')
    with settings._mutation(store, expected_revision):
        if expected_access_revision != store.access_revision():
            raise settings.SettingsError('Access changed; review the source again.')
        if store.meta('selected_storage') != '1':
            raise settings.SettingsError('Selected storage is required.')
        settings._require_topic(store, analysis_topic_id)
        existing = source(store, chat_id)
        now = time.time()
        if (not existing or existing['state'] != 'verified' or existing['verified_at'] is None
                or not 0 <= now - existing['verified_at'] <= 900):
            raise settings.SettingsError('Recent forum verification is required.')
        _unused(store, chat_id)
        store._apply_allowed_chats(set(store.allowed_chats()) | {chat_id})
        store.db.execute('INSERT INTO topic_chats VALUES(?,?)', (analysis_topic_id, chat_id))
        store.db.execute('UPDATE chat_topics SET revision=revision+1 WHERE id=?', (analysis_topic_id,))
        settings.bump_revision(store)
    return True


def message_allowed(store, chat_id, forum_topic_id):
    existing = source(store, chat_id)
    return existing is None or (existing['state'] == 'verified' and type(forum_topic_id) is int and forum_topic_id == existing['topic_id'])


def existing_message_allowed(store, chat_id, message_id, *, undeleted=False):
    if source(store, chat_id) is None:
        return True
    row = store.db.execute('SELECT forum_topic_id,deleted FROM messages WHERE chat_id=? AND id=?', (chat_id, message_id)).fetchone()
    return bool(row and (not undeleted or not row['deleted']) and message_allowed(store, chat_id, row['forum_topic_id']))


def display_title(store, chat_id, base_title):
    existing = source(store, chat_id)
    if existing is None:
        return base_title
    return f"{base_title or chat_id} › {existing['verified_title'] or existing['title']}"
