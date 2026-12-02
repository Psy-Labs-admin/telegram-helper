import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from tg_assistant import chat_settings as settings, forum
from tg_assistant.store import Store


def message(chat=100, id=1, topic=70001):
    return dict(chat_id=chat, id=id, date=time.time(), edit_date=None, sender_id=2,
                text='synthetic content', reply_to=None, media='voice', outgoing=0,
                forum_topic_id=topic)


class ForumStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path)
        self.store.chat(100, 'Synthetic group', 'group', 'synthetic', False)
        self.store.require_selected_storage(999)
        self.topic = settings.list_topics(self.store)[0]['id']

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def request(self):
        return forum.request_source(self.store, 100, 70001, 'Vacancy – Example jobs')

    def verify(self):
        self.request()
        self.assertTrue(forum.verify_source(self.store, 100, 70001, ' VACANCY -  example jobs '))

    def activate(self):
        self.verify()
        forum.activate_source(self.store, 100, self.topic, settings.revision(self.store), self.store.access_revision())

    def count(self, table):
        return self.store.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def test_request_is_metadata_only_idempotent_and_immutable(self):
        revisions = (settings.revision(self.store), self.store.access_revision())
        requested = self.request()
        self.assertNotEqual(revisions, (settings.revision(self.store), self.store.access_revision()))
        self.assertEqual(self.request(), requested)
        self.assertEqual(self.store.allowed_chats(), ())
        self.assertEqual(forum.pending_sources(self.store), [requested])
        self.assertEqual(settings.topic_chat_ids(self.store, self.topic), ())
        with self.assertRaises(settings.SettingsError):
            forum.request_source(self.store, 100, 99, 'Other')
        for sql in ('DELETE FROM forum_sources', 'UPDATE forum_sources SET topic_id=99', "UPDATE forum_sources SET title='Other'"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.db.execute(sql)
            self.store.db.rollback()
        with self.assertRaises(settings.SettingsError):
            self.store.set_chat_allowed(100, True)
        self.assertIsNotNone(forum.source(self.store, 100))

    def test_request_refuses_nonfresh_parent_and_general(self):
        for field in (True, 1, 0, -1, '70001'):
            with self.assertRaises(settings.SettingsError):
                forum.request_source(self.store, 100, field, 'Title')
        for table, sql in (
            ('allowed_chats', 'INSERT INTO allowed_chats VALUES(100)'),
            ('messages', 'INSERT INTO messages(chat_id,id) VALUES(100,1)'),
            ('transcripts', "INSERT INTO transcripts(chat_id,id,status) VALUES(100,1,'done')"),
            ('deletions', 'INSERT INTO deletions VALUES(100,1)'),
            ('topic_chats', f'INSERT INTO topic_chats VALUES({self.topic},100)'),
            ('auto_chat_preferences', "INSERT INTO auto_chat_preferences VALUES(100,0,'endpoint','model',1,'configured_inactive')"),
        ):
            # Selected triggers intentionally block unallowed content; legacy
            # synthetic setup represents an archive predating selected storage.
            self.store.set_meta('selected_storage', '0')
            self.store.db.execute(sql)
            self.store.db.commit()
            with self.assertRaises(settings.SettingsError):
                self.request()
            self.store.db.execute(f'DELETE FROM {table} WHERE chat_id=100')
            self.store.db.commit()
        self.store.chat(101, 'Channel', 'channel', None, True)
        with self.assertRaises(settings.SettingsError):
            forum.request_source(self.store, 101, 2, 'Title')

    def test_verification_exact_normalized_and_safe_failure(self):
        self.request()
        for topic, title in ((1, 'Vacancy – Example jobs'), (70001, 'Vacancy Example jobs'), (70001, None)):
            self.assertFalse(forum.verify_source(self.store, 100, topic, title))
            self.assertEqual(forum.source(self.store, 100)['state'], 'error')
        self.assertTrue(forum.verify_source(self.store, 100, 70001, 'vacancy — example jobs'))
        self.assertEqual(self.store.allowed_chats(), ())
        forum.fail_source(self.store, 100, 'private secret content')
        self.assertEqual(forum.source(self.store, 100)['error'], 'topic_verification_failed')
        self.assertIsNone(forum.source(self.store, 100)['verified_at'])

    def test_same_source_rerequest_recovers_failure_and_expiry(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                self.verify()
                if expired:
                    self.store.db.execute('UPDATE forum_sources SET verified_at=?', (time.time()-901,))
                    self.store.db.commit()
                else:
                    forum.fail_source(self.store, 100, 'transient private failure')
                before = (settings.revision(self.store), self.store.access_revision())
                renewed = self.request()
                self.assertEqual(renewed['state'], 'pending')
                for field in ('verified_title', 'verified_at', 'error'):
                    self.assertIsNone(renewed[field])
                self.assertEqual((renewed['topic_id'], renewed['title']), (70001, 'Vacancy – Example jobs'))
                self.assertNotEqual(before, (settings.revision(self.store), self.store.access_revision()))
                after = (settings.revision(self.store), self.store.access_revision())
                self.assertEqual(self.request(), renewed)
                self.assertEqual(after, (settings.revision(self.store), self.store.access_revision()))
                with self.assertRaises(settings.SettingsError):
                    forum.request_source(self.store, 100, 99, 'Other')
                self.assertTrue(forum.verify_source(self.store, 100, 70001, renewed['title']))
                forum.activate_source(self.store, 100, self.topic, settings.revision(self.store), self.store.access_revision())
                self.assertIn(100, self.store.allowed_chats())
                self.store.set_chat_allowed(100, False)

    def test_active_source_cannot_reset_verification(self):
        self.activate()
        for expired in (False, True):
            with self.subTest(expired=expired):
                if expired:
                    self.store.db.execute("UPDATE forum_sources SET state='verified',verified_at=?", (time.time()-901,))
                    self.store.db.commit()
                else:
                    forum.fail_source(self.store, 100)
                before = forum.source(self.store, 100)
                revisions = (settings.revision(self.store), self.store.access_revision())
                with self.assertRaises(settings.SettingsError):
                    self.request()
                self.assertEqual(forum.source(self.store, 100), before)
                self.assertEqual((settings.revision(self.store), self.store.access_revision()), revisions)

    def test_activation_atomic_preserves_other_selections(self):
        others = set(range(1, 17))
        for id in others:
            self.store.chat(id, f'Synthetic {id}', 'group', None, False)
        self.store.set_allowed_chats(others)
        settings.set_topic_chats(self.store, self.topic, others)
        settings.set_auto_chats(self.store, others)
        self.verify()
        revisions = settings.revision(self.store), self.store.access_revision()
        before_auto = [tuple(r) for r in self.store.db.execute('SELECT * FROM auto_chat_preferences ORDER BY chat_id')]
        with self.assertRaises(settings.SettingsError):
            forum.activate_source(self.store, 100, self.topic, revisions[0], 'stale')
        self.assertEqual(set(self.store.allowed_chats()), others)
        self.assertEqual((settings.revision(self.store), self.store.access_revision()), revisions)
        forum.activate_source(self.store, 100, self.topic, *revisions)
        self.assertEqual(set(self.store.allowed_chats()), others | {100})
        self.assertEqual(set(settings.topic_chat_ids(self.store, self.topic)), others | {100})
        self.assertEqual([tuple(r) for r in self.store.db.execute('SELECT * FROM auto_chat_preferences ORDER BY chat_id')], before_auto)
        self.assertEqual(tuple(self.store.db.execute('SELECT complete,cursor,backfill_offset,initial_high FROM chats WHERE id=100').fetchone()), (0, 0, 0, 0))

    def test_activation_refuses_pending_expired_nonselected_and_existing(self):
        self.request()
        def activate():
            return forum.activate_source(self.store, 100, self.topic, settings.revision(self.store), self.store.access_revision())
        with self.assertRaises(settings.SettingsError): activate()
        self.verify()
        self.store.db.execute('UPDATE forum_sources SET verified_at=?', (time.time()-901,))
        self.store.db.commit()
        with self.assertRaises(settings.SettingsError): activate()
        self.verify()
        self.store.set_meta('selected_storage', '0')
        with self.assertRaises(settings.SettingsError): activate()
        self.store.set_meta('selected_storage', '1')
        activate()
        with self.assertRaises(settings.SettingsError): activate()

    def test_python_and_crossconnection_sql_guard_all_content(self):
        self.activate()
        other = Store(self.path)
        try:
            for topic in (None, 1, 99, True, '70001'):
                self.assertFalse(other.save(message(topic=topic)))
            for topic in (None, 1, 99):
                other.db.execute('INSERT INTO messages(chat_id,id,text,forum_topic_id) VALUES(100,1,?,?)', ('blocked', topic))
            other.db.execute("INSERT INTO transcripts(chat_id,id,text,status) VALUES(100,1,'blocked','done')")
            other.db.execute('INSERT INTO deletions VALUES(100,1)')
            other.db.commit()
            for table in ('messages', 'transcripts', 'deletions'): self.assertEqual(self.count(table), 0)
            self.assertTrue(other.save(message()))
            other.db.execute("UPDATE messages SET text='blocked',forum_topic_id=NULL WHERE chat_id=100")
            other.db.commit()
            self.assertEqual(self.store.db.execute('SELECT text,forum_topic_id FROM messages').fetchone()['forum_topic_id'], 70001)
            other.transcript(100, 1, 'permitted', 'done')
            other.db.commit()
            self.assertEqual(self.count('transcripts'), 1)
            other.delete(100, [1, 2])
            self.assertEqual(self.count('deletions'), 1)
            self.assertEqual(tuple(self.store.db.execute('SELECT deleted,text,media FROM messages').fetchone()), (1, '', None))
            self.assertFalse(other.transcript(100, 1, 'blocked', 'done'))
            other.db.execute("UPDATE transcripts SET text='blocked' WHERE chat_id=100")
            other.db.commit()
            self.assertEqual(self.store.db.execute('SELECT text FROM transcripts').fetchone()[0], 'permitted')
            other.delete(100, [1])
            self.assertEqual(self.count('deletions'), 1)
            forum.fail_source(self.store, 100, 'secret')
            self.assertFalse(other.save(message(id=2)))
            other.db.execute("INSERT INTO messages(chat_id,id,text,forum_topic_id) VALUES(100,2,'blocked',70001)")
            other.db.commit()
            self.assertEqual(self.count('messages'), 1)
            # A lost verifier must still allow safe deletion scrubbing.
            other.db.execute("UPDATE messages SET text='',media=NULL,deleted=1 WHERE chat_id=100")
            other.db.execute("UPDATE messages SET text='blocked' WHERE chat_id=100")
            other.db.commit()
            self.assertEqual(self.store.db.execute('SELECT text FROM messages').fetchone()[0], '')
        finally:
            other.db.close()

    def test_failed_verification_allows_only_scrubbing_existing_topic(self):
        self.activate()
        self.assertTrue(self.store.save(message()))
        self.store.db.commit()
        forum.fail_source(self.store, 100)
        self.store.db.execute("UPDATE messages SET deleted=1,text='',media=NULL,sender_name='new payload' WHERE chat_id=100")
        self.assertEqual(self.store.db.execute('SELECT deleted FROM messages').fetchone()[0], 0)
        self.store.db.execute("UPDATE messages SET deleted=1,text='',media=NULL WHERE chat_id=100")
        self.store.db.commit()
        self.assertEqual(tuple(self.store.db.execute('SELECT deleted,text,media FROM messages').fetchone()), (1, '', None))
        self.store.db.execute("INSERT INTO transcripts(chat_id,id,text,status) VALUES(100,1,'blocked','done')")
        self.store.db.execute('INSERT INTO deletions VALUES(100,1)')
        self.store.db.commit()
        self.assertEqual(self.count('transcripts'), 0)
        self.assertEqual(self.count('deletions'), 0)

    def test_activation_rechecks_fresh_parent_and_revision(self):
        self.verify()
        rev, access = settings.revision(self.store), self.store.access_revision()
        with self.assertRaises(settings.SettingsError):
            forum.activate_source(self.store, 100, self.topic, 'stale', access)
        self.store.db.execute('INSERT INTO topic_chats VALUES(?,100)', (self.topic,))
        self.store.db.commit()
        with self.assertRaises(settings.SettingsError):
            forum.activate_source(self.store, 100, self.topic, rev, access)
        self.assertEqual(self.store.allowed_chats(), ())
        self.assertEqual(settings.revision(self.store), rev)

    def test_scoped_metadata_title_and_search(self):
        self.request()
        rows = self.store.search_chat_metadata('Example jobs')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['title'], 'Synthetic group › Vacancy – Example jobs')
        self.assertEqual(forum.display_title(self.store, 101, 'Other'), 'Other')

    def test_revoke_reallow_retains_restriction(self):
        self.activate()
        self.assertTrue(self.store.save(message()))
        self.store.db.commit()
        self.store.set_chat_allowed(100, False)
        self.assertEqual(self.count('messages'), 0)
        self.store.set_chat_allowed(100, True)
        self.assertFalse(self.store.save(message(topic=None)))
        self.assertTrue(self.store.save(message(id=2)))
        self.store.db.commit()
        self.assertEqual(forum.source(self.store, 100)['topic_id'], 70001)


if __name__ == '__main__':
    unittest.main()
