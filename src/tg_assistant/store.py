import json
import math
import re
import sqlite3
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path


PAGES = {'list_chats': (100, 300), 'search_messages': (10, 50), 'read_messages': (30, 100)}


def _chat_search_text(value):
    return ' '.join(unicodedata.normalize('NFKC', value or '').casefold().replace('ё', 'е').split())


class SelectedStorageMigrationNeeded(RuntimeError):
    """Existing archive needs an explicit local privacy migration."""

    def __init__(self):
        super().__init__('Local archive migration required before selected-only collection')


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        from .retention import register_connection
        register_connection(self.db)
        self.db.create_function('casefold',1,lambda s:(s or '').casefold())
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        PRAGMA busy_timeout=30000;
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS chats(
          id INTEGER PRIMARY KEY,title TEXT,kind TEXT,username TEXT,is_channel INTEGER,
          active INTEGER DEFAULT 1,discovered REAL,complete INTEGER DEFAULT 0,
          cursor INTEGER DEFAULT 0,backfill_offset INTEGER DEFAULT 0,
          initial_high INTEGER DEFAULT 0,last_sync REAL,error TEXT);
        CREATE TABLE IF NOT EXISTS messages(
          chat_id INTEGER,id INTEGER,date REAL,edit_date REAL,sender_id INTEGER,
          text TEXT,reply_to INTEGER,media TEXT,outgoing INTEGER,deleted INTEGER DEFAULT 0,
          PRIMARY KEY(chat_id,id));
        CREATE INDEX IF NOT EXISTS messages_date ON messages(date);
        CREATE INDEX IF NOT EXISTS messages_chat_date ON messages(chat_id,date);
        CREATE TABLE IF NOT EXISTS deletions(chat_id INTEGER,id INTEGER,PRIMARY KEY(chat_id,id));
        CREATE TABLE IF NOT EXISTS jobs(
          update_id INTEGER PRIMARY KEY,question TEXT,status TEXT,answer TEXT,error TEXT,
          created REAL,delivery_part INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS dialog_messages(message_id INTEGER PRIMARY KEY,update_id INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS dialogs(update_id INTEGER PRIMARY KEY,parent_id INTEGER,quoted TEXT);
        CREATE TABLE IF NOT EXISTS allowed_chats(chat_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS job_access(update_id INTEGER PRIMARY KEY,revision TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY AUTOINCREMENT,update_id INTEGER NOT NULL,
          message_id INTEGER NOT NULL,due REAL NOT NULL,sent INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS transcripts(chat_id INTEGER,id INTEGER,text TEXT,status TEXT NOT NULL,
          transcription_id INTEGER,updated REAL,PRIMARY KEY(chat_id,id));
        CREATE TABLE IF NOT EXISTS voice_jobs(update_id INTEGER PRIMARY KEY,date REAL NOT NULL,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS reminder_requests(prompt_id INTEGER PRIMARY KEY,update_id INTEGER NOT NULL,
          message_id INTEGER NOT NULL,created REAL NOT NULL);
        ''')
        # Collector and bot can start together: serialize the schema check and ALTER.
        self.db.execute('BEGIN IMMEDIATE')
        try:
            message_columns = {r[1] for r in self.db.execute('PRAGMA table_info(messages)')}
            for column, kind in (('forwarded', 'INTEGER'), ('forward_chat_id', 'INTEGER'),
                                 ('sender_username', 'TEXT'), ('sender_name', 'TEXT'),
                                 ('forum_topic_id', 'INTEGER')):
                if column not in message_columns:
                    # NULL preserves unknown provenance for archived messages.
                    self.db.execute(f'ALTER TABLE messages ADD COLUMN {column} {kind} DEFAULT NULL')
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        self.db.executescript('''
        CREATE VIRTUAL TABLE IF NOT EXISTS message_search USING fts5(text,content='messages',content_rowid='rowid',tokenize='unicode61 remove_diacritics 2');
        CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
          INSERT INTO message_search(rowid,text) VALUES(new.rowid,new.text); END;
        CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
          INSERT INTO message_search(message_search,rowid,text) VALUES('delete',old.rowid,old.text); END;
        CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE OF text ON messages BEGIN
          INSERT INTO message_search(message_search,rowid,text) VALUES('delete',old.rowid,old.text);
          INSERT INTO message_search(rowid,text) VALUES(new.rowid,new.text); END;
        CREATE VIRTUAL TABLE IF NOT EXISTS transcript_search USING fts5(text,content='transcripts',content_rowid='rowid',tokenize='unicode61 remove_diacritics 2');
        CREATE TRIGGER IF NOT EXISTS transcripts_fts_insert AFTER INSERT ON transcripts BEGIN
          INSERT INTO transcript_search(rowid,text) VALUES(new.rowid,new.text); END;
        CREATE TRIGGER IF NOT EXISTS transcripts_fts_delete AFTER DELETE ON transcripts BEGIN
          INSERT INTO transcript_search(transcript_search,rowid,text) VALUES('delete',old.rowid,old.text); END;
        CREATE TRIGGER IF NOT EXISTS transcripts_fts_update AFTER UPDATE OF text ON transcripts BEGIN
          INSERT INTO transcript_search(transcript_search,rowid,text) VALUES('delete',old.rowid,old.text);
          INSERT INTO transcript_search(rowid,text) VALUES(new.rowid,new.text); END;
        ''')
        if not self.meta('fts_ready'):
            self.db.execute("INSERT INTO message_search(message_search) VALUES('rebuild')")
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('fts_ready','1')")
        # SQL triggers enforce selection even when another process revokes access
        # between an awaited Telegram response and persistence.
        for table in ('messages', 'transcripts', 'deletions'):
            for operation in ('INSERT', 'UPDATE'):
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS selected_{table}_{operation.lower()}
                  BEFORE {operation} ON {table}
                  WHEN EXISTS(SELECT 1 FROM meta WHERE key='selected_storage' AND value='1')
                  AND (new.chat_id=777000 OR new.chat_id=CAST((SELECT value FROM meta WHERE key='collector_bot_id') AS INTEGER)
                    OR NOT EXISTS(SELECT 1 FROM allowed_chats WHERE chat_id=new.chat_id))
                  BEGIN SELECT RAISE(IGNORE); END""")
        from .chat_settings import ensure_schema
        ensure_schema(self)
        from .retention import ensure_schema as ensure_retention_schema
        ensure_retention_schema(self)
        from .forum import ensure_schema as ensure_forum_schema
        ensure_forum_schema(self)
        from .report_results import ensure_schema as ensure_report_schema
        ensure_report_schema(self)
        from .opportunity_actions import ensure_schema as ensure_action_schema
        ensure_action_schema(self)
        self.db.commit()

    def meta(self, key, default=None):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, str(value)))
        self.db.commit()

    def allowed_chats(self):
        return tuple(r[0] for r in self.db.execute('SELECT chat_id FROM allowed_chats ORDER BY chat_id'))

    def access_revision(self):
        return self.meta('access_revision', '0')

    def settings_busy(self):
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='digest_batches'").fetchone():
            if self.db.execute("SELECT 1 FROM digest_batches WHERE state='sending' LIMIT 1").fetchone():
                return True
        if self.db.execute("SELECT 1 FROM jobs WHERE status IN ('running','ready') AND question IS NOT NULL LIMIT 1").fetchone():
            return True
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(approval_packets)')}
        return ('state' in columns and bool(self.db.execute(
            "SELECT 1 FROM approval_packets WHERE state='sending' LIMIT 1").fetchone()))

    def _compact_after_access_change(self):
        try:
            self._compact_selected_storage()
        except (sqlite3.Error, OSError):
            # The permission change has already committed. Report cleanup debt,
            # never make callers believe it rolled back or retry the mutation.
            self.db.rollback()
            self.set_meta('cleanup_pending', '1')
        else:
            if self.meta('cleanup_pending') == '1':
                self.set_meta('cleanup_pending', '0')

    def _apply_allowed_chats(self, selected):
        from .chat_settings import bump_revision, revoke_chats
        current = set(self.allowed_chats())
        added, removed = selected - current, current - selected
        from .forum import source
        for chat_id in added:
            restriction = source(self, chat_id)
            if restriction is not None and restriction['state'] != 'verified':
                from .chat_settings import SettingsError
                raise SettingsError('Forum verification is required before allowing the source.')
        if not added and not removed:
            return False, False
        self.db.executemany('DELETE FROM allowed_chats WHERE chat_id=?', [(id,) for id in removed])
        self.db.executemany('INSERT INTO allowed_chats VALUES(?)', [(id,) for id in added])
        revoke_chats(self, removed, bump=False)
        gated = self.meta('selected_storage') == '1'
        if gated:
            self.db.executemany('UPDATE chats SET complete=0,cursor=0,backfill_offset=0,initial_high=0,last_sync=NULL,error=NULL WHERE id=?', [(id,) for id in added | removed])
            if removed:
                self.db.execute('PRAGMA secure_delete=ON')
                for table in ('messages', 'transcripts', 'deletions'):
                    self.db.executemany(f'DELETE FROM {table} WHERE chat_id=?', [(id,) for id in removed])
                self._clear_derived()
        self.db.execute("INSERT INTO meta VALUES('access_revision','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
        bump_revision(self)
        return True, bool(gated and removed)

    def set_allowed_chats(self, chat_ids, *, expected_revision=None,
                          expected_settings_revision=None, reject_busy=False):
        """Atomically replace selection; new entries must be discovered chats."""
        if self.db.in_transaction:
            raise ValueError('Завершите текущую операцию и повторите изменение доступа.')
        try:
            selected = set(chat_ids)
        except TypeError:
            raise ValueError('Некорректный список чатов.') from None
        if any(type(id) is not int for id in selected):
            raise ValueError('Некорректный список чатов.')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if expected_revision is not None and str(expected_revision) != self.access_revision():
                raise ValueError('Список доступа изменился. Откройте выбор заново.')
            from .chat_settings import revision as settings_revision
            if expected_settings_revision is not None and str(expected_settings_revision) != settings_revision(self):
                raise ValueError('Настройки изменились. Откройте выбор заново.')
            if reject_busy and self.settings_busy():
                return None
            banned = {777000, int(self.meta('collector_bot_id', '0'))}
            current = set(self.allowed_chats())
            known = {r[0] for r in self.db.execute('SELECT id FROM chats')}
            if selected & banned or not (selected - current) <= known:
                raise ValueError('Можно разрешить только известные несистемные чаты.')
            changed, compact = self._apply_allowed_chats(selected)
        if compact:
            self._compact_after_access_change()
        return changed

    def set_chat_allowed(self, chat_id, allowed, *, reject_busy=False):
        # Preserve legacy callers that allow an ID before discovery or have
        # buffered writes. New pickers use the stricter batch API above.
        with self.db:
            if not self.db.in_transaction:
                self.db.execute('BEGIN IMMEDIATE')
            if reject_busy and self.settings_busy():
                return None
            if allowed and chat_id in (777000, int(self.meta('collector_bot_id', '0'))):
                return False
            selected = set(self.allowed_chats())
            if allowed:
                selected.add(chat_id)
            else:
                selected.discard(chat_id)
                from .chat_settings import revoke_chats
                if chat_id not in self.allowed_chats():
                    revoke_chats(self, (chat_id,))
            changed, compact = self._apply_allowed_chats(selected)
        if compact:
            self._compact_after_access_change()
        return changed

    def collection_allowed(self, chat_id):
        if chat_id is None or chat_id == 777000:
            return False
        if self.meta('selected_storage') != '1':
            return True  # Explicit legacy mode only; new collectors activate the gate.
        return (chat_id != int(self.meta('collector_bot_id', '0')) and
                bool(self.db.execute('SELECT 1 FROM allowed_chats WHERE chat_id=?', (chat_id,)).fetchone()))

    def _derived_tables(self):
        standard = ('jobs', 'dialogs', 'dialog_messages', 'job_access', 'reminders',
                    'reminder_requests', 'voice_jobs', 'analysis_job_topics',
                    'digest_batches', 'digest_parts', 'digest_seen', 'digest_pending_seen', 'digest_reviews',
                    'report_results', 'opportunity_actions')
        # Approval packets are additional local copies of message evidence.
        names = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return tuple(name for name in standard if name in names) + tuple(
            sorted(name for name in names if name.startswith('approval_')))

    def selected_migration_needed(self, bot_id):
        for table in ('messages', 'transcripts', 'deletions'):
            if self.db.execute(f"SELECT 1 FROM {table} WHERE chat_id IN (777000,?) "
                'OR chat_id NOT IN (SELECT chat_id FROM allowed_chats) LIMIT 1', (bot_id,)).fetchone():
                return True
        if self.meta('selected_storage') != '1':
            return any(self.db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
                       for table in self._derived_tables())
        return (self.meta('selected_storage') == '1' and
                self.meta('collector_bot_id') != str(bot_id))

    def require_selected_storage(self, bot_id):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if self.selected_migration_needed(bot_id):
                raise SelectedStorageMigrationNeeded()
            policy_changed = (self.meta('selected_storage') != '1' or
                              self.meta('collector_bot_id') != str(bot_id))
            self.db.executemany('INSERT OR REPLACE INTO meta VALUES(?,?)',
                [('selected_storage', '1'), ('collector_bot_id', str(bot_id))])
            removed = self.db.execute('DELETE FROM allowed_chats WHERE chat_id IN (777000,?)', (bot_id,)).rowcount
            from .chat_settings import revoke_chats, bump_revision
            settings_removed = revoke_chats(self, (777000, bot_id), bump=False)
            if removed:
                self.db.execute("INSERT INTO meta VALUES('access_revision','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
            if policy_changed or removed or settings_removed:
                bump_revision(self)

    def _clear_derived(self):
        for table in self._derived_tables():
            self.db.execute(f'DELETE FROM "{table}"')
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_config' AND type='table'").fetchone():
            self.db.execute("UPDATE digest_config SET enabled=0,grant_json='{}',reason='Изменились разрешения. Подтвердите /digests заново.'")
            self.db.execute("UPDATE digest_runs SET snapshot='{}',state='cancelled' WHERE state IN ('preparing','running','ready')")

    def _compact_selected_storage(self):
        # Rebuild discards old FTS segments; VACUUM and a truncated WAL remove
        # freed SQLite pages. This does not make filesystem/Time Machine guarantees.
        self.db.execute("INSERT INTO message_search(message_search) VALUES('rebuild')")
        self.db.execute("INSERT INTO transcript_search(transcript_search) VALUES('rebuild')")
        self.db.commit()
        checkpoint = self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if checkpoint and checkpoint[0]:
            raise sqlite3.OperationalError('SQLite checkpoint busy; physical cleanup pending')
        self.db.execute('VACUUM')
        checkpoint = self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if checkpoint and checkpoint[0]:
            raise sqlite3.OperationalError('SQLite checkpoint busy; physical cleanup pending')

    def migrate_selected_storage(self, bot_id):
        self.db.execute('PRAGMA secure_delete=ON')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            for table in ('messages', 'transcripts', 'deletions'):
                self.db.execute(f'DELETE FROM {table} WHERE chat_id IN (777000,?) '
                    'OR chat_id NOT IN (SELECT chat_id FROM allowed_chats)', (bot_id,))
            self._clear_derived()
            self.db.execute('UPDATE chats SET complete=0,cursor=0,backfill_offset=0,initial_high=0,last_sync=NULL,error=NULL')
            self.db.execute('DELETE FROM allowed_chats WHERE chat_id IN (777000,?)', (bot_id,))
            from .chat_settings import revoke_chats, bump_revision
            revoke_chats(self, (777000, bot_id), bump=False)
            bump_revision(self)
            self.db.executemany('INSERT OR REPLACE INTO meta VALUES(?,?)',
                [('selected_storage', '1'), ('collector_bot_id', str(bot_id))])
            self.db.execute("INSERT INTO meta VALUES('access_revision','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
        self._compact_after_access_change()

    def chat_filter(self, excluded=(), allowed=None):
        """SQL predicate for alias c; an omitted allowlist uses the persistent selection."""
        selected = set(self.allowed_chats() if allowed is None else allowed) - set(excluded) - {777000}
        ids = sorted(selected)
        return ('c.id IN (' + ','.join('?' for _ in ids) + ')' if ids else '0'), ids

    def record_job_access(self, update_id):
        self.db.execute('INSERT OR REPLACE INTO job_access VALUES(?,?)', (update_id, self.access_revision()))

    def job_access_matches(self, update_id):
        row = self.db.execute('SELECT revision FROM job_access WHERE update_id=?', (update_id,)).fetchone()
        return bool(row and row['revision'] == self.access_revision())

    def set_media(self, chat_id, id, kind):
        self.db.execute('UPDATE messages SET media=? WHERE chat_id=? AND id=?', (kind, chat_id, id))

    def transcript(self, chat_id, id, text, status, transcription_id=None):
        """Stores a Telegram voice transcription apart from the message text, which
        every resync rewrites."""
        from .forum import existing_message_allowed
        if not self.collection_allowed(chat_id) or not existing_message_allowed(self, chat_id, id, undeleted=True):
            return False
        self.db.execute('''INSERT INTO transcripts VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id,id) DO UPDATE SET
          text=excluded.text,status=excluded.status,transcription_id=excluded.transcription_id,updated=excluded.updated''',
          (chat_id, id, text, status, transcription_id, time.time()))

    def voice_queue(self, limit=20, retry_after=600):
        """Voice and video messages without a transcription, newest first; a request
        still pending after retry_after seconds is asked again."""
        return self.db.execute('''SELECT m.chat_id,m.id FROM messages m LEFT JOIN transcripts t
          ON t.chat_id=m.chat_id AND t.id=m.id WHERE m.deleted=0 AND m.media IN ('voice','video_note')
          AND (t.status IS NULL OR (t.status='pending' AND t.updated<?)) ORDER BY m.date DESC LIMIT ?''',
          (time.time() - retry_after, limit)).fetchall()

    def spoken_command(self, bot_chat, date, window=3):
        """Transcript of the owner's voice message to the bot. The bot and the owner's
        account number the same message differently, so it is found by send time."""
        return self.db.execute('''SELECT t.text,t.status FROM messages m JOIN transcripts t ON t.chat_id=m.chat_id AND t.id=m.id
          WHERE m.chat_id=? AND m.outgoing=1 AND m.media IN ('voice','video_note') AND abs(m.date-?)<=?
          ORDER BY abs(m.date-?) LIMIT 1''', (bot_chat, date, window, date)).fetchone()

    def voice_status(self):
        return dict(self.db.execute('''SELECT count(*) total,COALESCE(SUM(t.status='done'),0) done,
          COALESCE(SUM(t.status='failed'),0) failed FROM messages m LEFT JOIN transcripts t
          ON t.chat_id=m.chat_id AND t.id=m.id WHERE m.deleted=0 AND m.media IN ('voice','video_note')''').fetchone())

    def link_message(self, message_id, update_id):
        """Remembers which question a message in the bot chat belongs to."""
        self.db.execute('INSERT OR REPLACE INTO dialog_messages VALUES(?,?)', (message_id, update_id))

    def _retained_job(self, update_id, now=None):
        from .retention import hours, job_live
        return hours(self) is None or job_live(self, update_id, now)

    def _inherit_dialog_retention(self, update_id, parent_id):
        from .retention import hours
        if hours(self) is None:
            return True
        if not self._retained_job(update_id) or not self._retained_job(parent_id):
            return False
        parent = self.db.execute('SELECT created FROM jobs WHERE update_id=?', (parent_id,)).fetchone()
        deadline = self.db.execute('SELECT expires FROM retention_jobs WHERE update_id=?', (parent_id,)).fetchone()
        oldest = min(parent['created'], deadline['expires']) if deadline else parent['created']
        self.db.execute('INSERT INTO retention_jobs VALUES(?,?) ON CONFLICT(update_id) DO UPDATE SET expires=MIN(expires,excluded.expires) WHERE excluded.expires<expires',
                        (update_id, oldest))
        return True

    def continue_dialog(self, update_id, reply):
        """Links a question sent as a reply to an earlier question, or keeps the
        replied text when that message predates the link table."""
        if not reply or not self._retained_job(update_id):
            return False
        row = self.db.execute('SELECT update_id FROM dialog_messages WHERE message_id=?',
          (reply.get('message_id'),)).fetchone()
        if row and not self._inherit_dialog_retention(update_id, row[0]):
            return False
        quoted = None if row else (reply.get('text') or '')[:4000] or None
        if not row and not quoted:
            return False
        self.db.execute('INSERT OR REPLACE INTO dialogs VALUES(?,?,?)', (update_id, row[0] if row else None, quoted))
        return True

    def follow_up(self, update_id, parent_id):
        """Links a question created from a button under an earlier answer."""
        if not self._inherit_dialog_retention(update_id, parent_id):
            return False
        self.db.execute('INSERT OR REPLACE INTO dialogs VALUES(?,?,NULL)', (update_id, parent_id))
        return True

    def remind(self, update_id, message_id, due):
        if not self._retained_job(update_id):
            return False
        self.db.execute('INSERT INTO reminders(update_id,message_id,due) VALUES(?,?,?)', (update_id, message_id, due))
        return True

    def request_reminder(self, prompt_id, update_id, message_id):
        """The bot asked how long to wait before reminding about an answer."""
        if not self._retained_job(update_id):
            return False
        self.db.execute('INSERT OR REPLACE INTO reminder_requests VALUES(?,?,?,?)', (prompt_id, update_id, message_id, time.time()))
        return True

    def reminder_request(self, reply_to, since):
        """The request a message answers: the prompt it replies to, else the latest recent one."""
        row = self.db.execute('SELECT * FROM reminder_requests WHERE prompt_id=?', (reply_to,)).fetchone()
        if row:
            return row if self._retained_job(row['update_id']) else None
        rows = self.db.execute('''SELECT * FROM reminder_requests WHERE created>=?
          ORDER BY created DESC''', (since,)).fetchall()
        return next((r for r in rows if self._retained_job(r['update_id'])), None)

    def drop_reminder_request(self, prompt_id):
        self.db.execute('DELETE FROM reminder_requests WHERE prompt_id=?', (prompt_id,))

    def due_reminders(self, now):
        rows = self.db.execute('''SELECT r.id,r.update_id,r.message_id,j.question FROM reminders r
          LEFT JOIN jobs j ON j.update_id=r.update_id WHERE r.sent=0 AND r.due<=? ORDER BY r.due''', (now,)).fetchall()
        return [r for r in rows if self._retained_job(r['update_id'], now)]

    def dialog(self, update_id, turns=10, chars=60000, required_revision=None):
        """Earlier questions and answers of the dialog this question continues, oldest
        first and newest kept within `chars`; None when it is not a reply."""
        if not self._retained_job(update_id):
            return None
        link = self.db.execute('SELECT parent_id,quoted FROM dialogs WHERE update_id=?', (update_id,)).fetchone()
        if not link:
            return None
        newest_first, seen = [], {update_id}
        while link:
            parent = link['parent_id']
            if link['quoted'] and required_revision is None:
                newest_first.append({'quoted_message': link['quoted']})
            if parent is None or parent in seen or len(newest_first) >= turns or not self._retained_job(parent):
                break
            seen.add(parent)
            if required_revision is not None:
                access = self.db.execute('SELECT revision FROM job_access WHERE update_id=?', (parent,)).fetchone()
                if not access or access['revision'] != required_revision:
                    break
            row = self.db.execute('SELECT question,answer FROM jobs WHERE update_id=?', (parent,)).fetchone()
            if row and row['question'] and row['answer']:
                newest_first.append({'question': row['question'][:4000], 'answer': row['answer'][:20000]})
            link = self.db.execute('SELECT parent_id,quoted FROM dialogs WHERE update_id=?', (parent,)).fetchone()
        kept, total = [], 0
        for entry in newest_first[:turns]:
            size = len(json.dumps(entry, ensure_ascii=False))
            if kept and total + size > chars:
                break
            kept.append(entry); total += size
        return kept[::-1]

    def chat(self, id, title, kind, username, is_channel):
        self.db.execute('''INSERT INTO chats(id,title,kind,username,is_channel,discovered)
          VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,
          kind=excluded.kind,username=excluded.username,is_channel=excluded.is_channel,active=1''',
          (id, title, kind, username, int(is_channel), time.time()))
        self.db.commit()

    def search_chat_metadata(self, query='', *, excluded=(), included=None):
        """Rank only catalog metadata. Typo suggestions never change access."""
        rows = [dict(r) for r in self.db.execute(
            'SELECT id,title,kind,username,active FROM chats')
                if r['id'] not in excluded and (included is None or r['id'] in included)]
        from .forum import display_title
        for row in rows:
            row['title'] = display_title(self, row['id'], row['title'])
        query = _chat_search_text(str(query)[:120])
        if not query:
            return sorted(rows, key=lambda r: (_chat_search_text(r['title']), r['id']))
        username_query = query.lstrip('@')
        if not username_query:
            return []
        direct, fuzzy = [], []
        query_tokens = re.findall(r'[^\W_]+', query)
        for row in rows:
            title, username = _chat_search_text(row['title']), _chat_search_text(row['username'])
            rank = None
            if query == str(row['id']):
                rank = 0
            elif query == title or (username and username_query == username):
                rank = 1
            elif title.startswith(query) or (username and username.startswith(username_query)):
                rank = 2
            elif query in title or (username and username_query in username) or (query.lstrip('-').isdigit() and query in str(row['id'])):
                rank = 3
            elif len(query_tokens) > 1 and all(token in title for token in query_tokens):
                rank = 4
            if rank is not None:
                direct.append((rank, title, row['id'], row | {'search_match': 'direct'}))
                continue
            # Avoid fuzzy suggestions for IDs, punctuation and very short input.
            if not query_tokens or any(len(token) < 4 for token in query_tokens) or query.lstrip('-').isdigit():
                continue
            targets = re.findall(r'[^\W_]+', title) + ([username] if username else [])
            scores = [max((SequenceMatcher(None, token, target, autojunk=False).ratio()
                           for target in targets), default=0) for token in query_tokens]
            if min(scores) >= .8:
                fuzzy.append((-sum(scores) / len(scores), title, row['id'], row | {'search_match': 'similar'}))
        matches = direct if direct else fuzzy
        return [item[3] for item in sorted(matches)]

    def save(self, m):
        from .forum import message_allowed
        if not self.collection_allowed(m['chat_id']) or not message_allowed(self, m['chat_id'], m.get('forum_topic_id')):
            return False
        from .retention import cutoff, _stamp
        boundary = cutoff(self)
        if boundary is not None and (_stamp(m.get('date')) is None or _stamp(m.get('date')) < boundary):
            return False
        m = dict(m, forum_topic_id=m.get('forum_topic_id'), forwarded=m.get('forwarded'), forward_chat_id=m.get('forward_chat_id'),
                 sender_username_supplied=int('sender_username' in m), sender_name_supplied=int('sender_name' in m),
                 sender_username=m.get('sender_username'), sender_name=m.get('sender_name'))
        self.db.execute('''INSERT INTO messages(chat_id,id,date,edit_date,sender_id,text,
          reply_to,media,outgoing,deleted,forwarded,forward_chat_id,sender_username,sender_name,forum_topic_id) VALUES(:chat_id,:id,:date,:edit_date,:sender_id,
          :text,:reply_to,:media,:outgoing,0,:forwarded,:forward_chat_id,:sender_username,:sender_name,:forum_topic_id)
          ON CONFLICT(chat_id,id) DO UPDATE SET date=MIN(messages.date,excluded.date),edit_date=excluded.edit_date,
          sender_id=excluded.sender_id,text=excluded.text,reply_to=excluded.reply_to,
          media=excluded.media,outgoing=excluded.outgoing,forum_topic_id=excluded.forum_topic_id,
          forwarded=COALESCE(excluded.forwarded,messages.forwarded),
          forward_chat_id=CASE WHEN excluded.forwarded IS NULL THEN messages.forward_chat_id ELSE excluded.forward_chat_id END,
          sender_username=CASE WHEN :sender_username_supplied THEN excluded.sender_username ELSE messages.sender_username END,
          sender_name=CASE WHEN :sender_name_supplied THEN excluded.sender_name ELSE messages.sender_name END
          WHERE COALESCE(excluded.edit_date,excluded.date)>=COALESCE(messages.edit_date,messages.date)
          AND messages.deleted=0''', m)
        self.db.execute('''UPDATE messages SET deleted=1,text='',media=NULL WHERE chat_id=? AND id=?
          AND EXISTS(SELECT 1 FROM deletions WHERE chat_id=? AND id=?)''',
          (m['chat_id'], m['id'], m['chat_id'], m['id']))
        return self.collection_allowed(m['chat_id']) and bool(self.db.execute(
            'SELECT 1 FROM messages WHERE chat_id=? AND id=?', (m['chat_id'], m['id'])).fetchone())

    def delete(self, chat_id, ids):
        from .forum import existing_message_allowed
        for id in ids:
            if chat_id is None:
                peers = [r[0] for r in self.db.execute('''SELECT m.chat_id FROM messages m
                  JOIN chats c ON c.id=m.chat_id WHERE m.id=? AND c.is_channel=0''', (id,))]
            else:
                peers = [chat_id]
            for peer in peers:
                if not self.collection_allowed(peer) or not existing_message_allowed(self, peer, id):
                    continue
                self.db.execute('INSERT OR IGNORE INTO deletions VALUES(?,?)', (peer, id))
                self.db.execute("UPDATE messages SET deleted=1,text='',media=NULL WHERE chat_id=? AND id=?", (peer, id))
        self.db.commit()

    def status(self, *, scoped=False, excluded=(), allowed=None):
        predicate, params = self.chat_filter(excluded, allowed) if scoped else ('1', [])
        return dict(self.db.execute('''SELECT COUNT(*) chats,COALESCE(SUM(complete),0) backfilled,
          COALESCE(SUM(error IS NOT NULL),0) errors FROM chats c WHERE active=1 AND ''' + predicate, params).fetchone()) | {
          'messages': self.db.execute('SELECT COUNT(*) FROM messages m JOIN chats c ON c.id=m.chat_id WHERE m.deleted=0 AND ' + predicate, params).fetchone()[0],
          'last_sweep': self.meta('last_sweep'), 'heartbeat': self.meta('heartbeat'),
          'history_since': self.meta('history_since')}

    def tools(self, name, args, excluded=(), allowed=None):
        days = float(args.get('days', 30))
        if not math.isfinite(days) or days < 0 or (days == 0 and not {'since','until'} <= args.keys()) or not math.isfinite(days * 86400):
            raise ValueError('Period must be a positive finite number of days')
        since = time.time() - days * 86400
        # Explicit boundaries preserve calendar periods such as yesterday in any timezone.
        since = float(args.get('since', since))
        until = float(args.get('until', time.time()))
        from .retention import cutoff
        boundary = cutoff(self)
        if boundary is not None:
            since = max(since, boundary)
        if not math.isfinite(since) or not math.isfinite(until) or since > until:
            raise ValueError('Invalid period boundaries')
        if 'since' in args or 'until' in args:
            days = (until - since) / 86400
        # Page sizes, not research limits: bigger pages mean fewer model rounds.
        default, maximum = PAGES[name] if name in PAGES else (10, 50)
        limit = max(1, min(int(args.get('limit', default)), maximum))
        offset = max(0, int(args.get('offset', 0)))
        predicate, selected = self.chat_filter(excluded, allowed)
        exclude = ' AND ' + predicate
        if name == 'list_chats':
            where = " WHERE c.active=1" + exclude
            params = list(selected)
            query = args.get('query', '')[:200]
            if query:
                where += ' AND (instr(casefold(c.title),casefold(?))>0 OR instr(casefold(COALESCE(c.username,\'\')),casefold(?))>0)'
                params += [query,query]
            total=self.db.execute('SELECT count(*) FROM chats c'+where,params).fetchone()[0]
            rows = self.db.execute('''SELECT c.id,c.title,c.kind,c.complete history_complete,
              c.error,(SELECT COUNT(*) FROM messages m WHERE m.chat_id=c.id AND m.date>=? AND m.date<?
              AND m.deleted=0) recent_messages FROM chats c''' + where +
              ' ORDER BY recent_messages DESC,c.id LIMIT ? OFFSET ?', [since,until]+params+[limit,offset]).fetchall()
            # Compact rows let one page cover every chat; an error is listed only when present.
            chats=[{k:v for k,v in dict(r).items() if k!='error' or v} for r in rows]
            return {'total_chats':total,'offset':offset,'limit':limit,'days':days,'chats':chats}
        if name not in ('search_messages','read_messages'):
            raise ValueError('Unknown read-only tool')
        where=' WHERE m.deleted=0 AND m.date>=? AND m.date<?' + exclude
        params=[since,until]+list(selected)
        if args.get('chat_id') is not None:
            where+=' AND m.chat_id=?';params.append(int(args['chat_id']))
        elif name=='read_messages':
            raise ValueError('chat_id required')
        if name=='read_messages' and args.get('message_id') is not None:
            center=int(args['message_id']);radius=max(0,min(int(args.get('radius',2)),10));where+=' AND m.id BETWEEN ? AND ?';params.extend([max(0,center-radius),center+radius])
        query=args.get('query','')[:300]
        if name=='search_messages':
            if not query.strip():raise ValueError('query required')
            # Casefold in Python supports Russian consistently with stock SQLite.
            tokens=re.findall(r'[^\W_]+',query.casefold())[:12]
            expression=' AND '.join('"'+t+'"*' for t in tokens)
            if expression:
                where+=''' AND (m.rowid IN (SELECT rowid FROM message_search WHERE message_search MATCH ?)
                  OR EXISTS(SELECT 1 FROM transcripts t WHERE t.chat_id=m.chat_id AND t.id=m.id
                  AND t.rowid IN (SELECT rowid FROM transcript_search WHERE transcript_search MATCH ?)))'''
                params+=[expression,expression]
            else:
                where+=''' AND (instr(casefold(m.text),casefold(?))>0 OR EXISTS(SELECT 1 FROM transcripts t
                  WHERE t.chat_id=m.chat_id AND t.id=m.id AND instr(casefold(t.text),casefold(?))>0))'''
                params+=[query,query]
        total=self.db.execute('SELECT count(*) FROM messages m JOIN chats c ON c.id=m.chat_id'+where,params).fetchone()[0]
        rows=self.db.execute('''SELECT m.*,c.title,c.username,c.is_channel,t.text transcript FROM messages m
          JOIN chats c ON c.id=m.chat_id LEFT JOIN transcripts t ON t.chat_id=m.chat_id AND t.id=m.id AND t.status=?'''+where+' ORDER BY m.date DESC,m.id DESC LIMIT ? OFFSET ?',['done']+params+[limit,offset]).fetchall()
        result=[]
        for row in rows:
            r=dict(row);id=r['id'];chat=r['chat_id']
            text=r['text'] or ''
            text_limit=max(200,min(int(args.get('text_limit',1800)),6000)) if name=='read_messages' else 500
            start=max(0,int(args.get('text_offset',0))) if name=='read_messages' else max(0,text.casefold().find(query.casefold())-100)
            r['text']=text[start:start+text_limit]
            r['text_offset']=start;r['text_length']=len(text)
            r['text_truncated']=start>0 or start+text_limit<len(text)
            r['link']=(f"https://t.me/{r['username']}/{id}" if r['username'] and r['is_channel'] else
              f'https://t.me/c/{str(chat)[4:]}/{id}' if r['is_channel'] and str(chat).startswith('-100') else None)
            spoken=r['transcript']
            r={k:r[k] for k in ('id','chat_id','title','date','sender_id','text','text_offset','text_length','text_truncated','reply_to','link','media')}
            if spoken:
                # Recognised speech of a voice or video message, cut like message text.
                begin=0 if name=='read_messages' else max(0,spoken.casefold().find(query.casefold())-100)
                r['transcript']=spoken[begin:begin+(text_limit if name=='read_messages' else 500)]
            r['source_version']=row['edit_date'] or row['date']
            result.append(r)
        return {'total_matches':total,'offset':offset,'limit':limit,'days':days,'since':since,'until':until,'returned':len(result),'next_offset':offset+len(result) if offset+len(result)<total else None,'messages':result}
