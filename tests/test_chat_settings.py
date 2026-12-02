import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_assistant.store import Store
from tg_assistant import chat_settings as settings
from tg_assistant.glm_api import ENDPOINT, MODEL


class ChatSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path)
        for id in (1, 2, 3, 777000, 999):
            self.store.chat(id, 'Synthetic ' + str(id), 'group', None, False)
        self.store.set_allowed_chats((1, 2))
        self.store.require_selected_storage(999)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def topic(self):
        return settings.list_topics(self.store)[0]['id']

    def reviewed_topic(self, chat_ids, approved_new_chat_ids=(), **overrides):
        options = dict(expected_revision=settings.revision(self.store),
                       expected_access_revision=self.store.access_revision(),
                       approved_new_chat_ids=approved_new_chat_ids)
        options.update(overrides)
        settings.set_topic_chats_with_storage(self.store, self.topic(), chat_ids, **options)

    def selection_state(self):
        return {table: sorted(tuple(r) for r in self.store.db.execute(f'SELECT * FROM {table}'))
                for table in ('allowed_chats', 'chat_topics', 'topic_chats',
                              'auto_chat_preferences', 'chats', 'messages', 'meta')}

    def test_reviewed_topic_unions_storage_and_preserves_other_settings_and_content(self):
        other_topic = settings.list_topics(self.store)[1]['id']
        settings.set_topic_chats(self.store, self.topic(), [1])
        settings.set_topic_chats(self.store, other_topic, [2])
        settings.set_auto_chats(self.store, [1])
        for chat in (1, 2):
            self.store.db.execute('INSERT INTO messages(chat_id,id,text) VALUES(?,1,?)', (chat, 'Synthetic'))
        self.store.db.execute('UPDATE chats SET complete=1,cursor=100,backfill_offset=80,initial_high=120,last_sync=123,error=?', ('Synthetic error',))
        self.store.db.commit()
        before = self.selection_state()
        access = int(self.store.access_revision())
        topic_revision = settings.get_topic(self.store, self.topic())['revision']
        with patch.object(self.store, 'set_allowed_chats', side_effect=AssertionError('nested public mutation')), patch.object(settings, 'set_topic_chats', side_effect=AssertionError('nested public mutation')):
            self.reviewed_topic([1, 3], [3])
        self.assertEqual(self.store.allowed_chats(), (1, 2, 3))
        self.assertEqual(settings.topic_chat_ids(self.store, self.topic()), (1, 3))
        self.assertEqual(settings.topic_chat_ids(self.store, other_topic), (2,))
        after = self.selection_state()
        self.assertEqual(after['auto_chat_preferences'], before['auto_chat_preferences'])
        self.assertEqual(after['messages'], before['messages'])
        self.assertEqual(after['chat_topics'][1:], before['chat_topics'][1:])
        self.assertEqual(settings.get_topic(self.store, self.topic())['revision'], topic_revision + 1)
        self.assertEqual(int(self.store.access_revision()), access + 1)
        self.assertEqual(tuple(self.store.db.execute('SELECT complete,cursor,backfill_offset,initial_high,last_sync,error FROM chats WHERE id=3').fetchone()), (0, 0, 0, 0, None, None))
        for chat in (1, 2):
            self.assertEqual(tuple(self.store.db.execute('SELECT complete,cursor FROM chats WHERE id=?', (chat,)).fetchone()), (1, 100))

    def test_reviewed_topic_noop_and_removal_do_not_revoke_storage(self):
        self.reviewed_topic([1, 3], [3])
        before = self.selection_state()
        self.reviewed_topic([3, 1, 3])
        self.assertEqual(self.selection_state(), before)
        access = self.store.access_revision()
        self.reviewed_topic([])
        self.assertEqual(settings.topic_chat_ids(self.store, self.topic()), ())
        self.assertEqual(self.store.allowed_chats(), (1, 2, 3))
        self.assertEqual(self.store.access_revision(), access)
        before = self.selection_state()
        self.reviewed_topic([])
        self.assertEqual(self.selection_state(), before)

    def test_reviewed_topic_rejects_invalid_ids_and_inexact_approval(self):
        before = self.selection_state()
        cases = (([123456], [123456]), ([777000], [777000]), ([999], [999]),
                 ([True], []), ([1, True], []), (['3'], []), (None, []),
                 ([[3]], []), ([3], [True]), ([1], [1, True]),
                 ([3], []), ([1], [1]), ([3], [1, 3]), ([1], [123456]),
                 ([3], [777000]), ([3], None))
        for selected, approved in cases:
            with self.subTest(selected=selected, approved=approved):
                with self.assertRaises(settings.SettingsError):
                    self.reviewed_topic(selected, approved)
                self.assertEqual(self.selection_state(), before)
                self.assertFalse(self.store.db.in_transaction)
        for topic in (123456, True, '1'):
            with self.subTest(topic=topic), self.assertRaises(settings.SettingsError):
                settings.set_topic_chats_with_storage(self.store, topic, [3],
                    expected_revision=settings.revision(self.store),
                    expected_access_revision=self.store.access_revision(), approved_new_chat_ids=[3])
            self.assertEqual(self.selection_state(), before)

    def test_reviewed_topic_requires_explicit_revision_strings_and_approval(self):
        for omitted in ('expected_revision', 'expected_access_revision', 'approved_new_chat_ids'):
            options = dict(expected_revision=settings.revision(self.store),
                           expected_access_revision=self.store.access_revision(), approved_new_chat_ids=[])
            del options[omitted]
            with self.subTest(omitted=omitted), self.assertRaises(TypeError):
                settings.set_topic_chats_with_storage(self.store, self.topic(), [1], **options)
        before = self.selection_state()
        for key in ('expected_revision', 'expected_access_revision'):
            for value in (None, 0, True):
                with self.subTest(key=key, value=value), self.assertRaises(settings.SettingsError):
                    self.reviewed_topic([1], **{key: value})
                self.assertEqual(self.selection_state(), before)

    def test_reviewed_topic_rejects_both_stale_revisions_from_other_connection(self):
        other = Store(self.path)
        try:
            stale_settings = settings.revision(self.store)
            settings.set_auto_chats(other, [1])
            before = self.selection_state()
            with self.assertRaises(settings.SettingsError):
                self.reviewed_topic([3], [3], expected_revision=stale_settings)
            self.assertEqual(self.selection_state(), before)
            stale_access = self.store.access_revision()
            other.set_allowed_chats([1, 2, 3])
            before = self.selection_state()
            with self.assertRaises(settings.SettingsError):
                self.reviewed_topic([3], [], expected_access_revision=stale_access)
            self.assertEqual(self.selection_state(), before)
        finally:
            other.db.close()

    def test_reviewed_topic_rejects_busy_analysis_and_sending(self):
        for state in ('running', 'ready'):
            self.store.db.execute('INSERT INTO jobs(update_id,question,status) VALUES(1,?,?)', ('Synthetic', state))
            self.store.db.commit()
            before = self.selection_state()
            with self.assertRaises(settings.SettingsError):
                self.reviewed_topic([3], [3])
            self.assertEqual(self.selection_state(), before)
            self.store.db.execute('DELETE FROM jobs')
            self.store.db.commit()
        self.store.db.execute('CREATE TABLE approval_packets(state TEXT)')
        self.store.db.execute("INSERT INTO approval_packets VALUES('sending')")
        self.store.db.commit()
        before = self.selection_state()
        with self.assertRaises(settings.SettingsError):
            self.reviewed_topic([3], [3])
        self.assertEqual(self.selection_state(), before)

    def test_reviewed_topic_rolls_back_access_and_membership_on_database_failure(self):
        settings.set_topic_chats(self.store, self.topic(), [1])
        self.store.db.execute('UPDATE chats SET complete=1,cursor=100 WHERE id=3')
        self.store.db.execute("CREATE TRIGGER fail_synthetic_membership BEFORE INSERT ON topic_chats BEGIN SELECT RAISE(ABORT,'Synthetic failure'); END")
        self.store.db.commit()
        before = self.selection_state()
        with patch.object(self.store, '_apply_allowed_chats', wraps=self.store._apply_allowed_chats) as apply:
            with self.assertRaises(settings.SettingsError):
                self.reviewed_topic([3], [3])
            apply.assert_called_once_with({1, 2, 3})
        self.assertFalse(self.store.db.in_transaction)
        self.assertEqual(self.selection_state(), before)

    def test_reviewed_topic_preserves_outer_transaction_and_legacy_selection(self):
        self.store.db.execute('INSERT INTO deletions VALUES(1,123)')
        with self.assertRaises(settings.SettingsError):
            self.reviewed_topic([3], [3])
        self.assertTrue(self.store.db.in_transaction)
        other = sqlite3.connect(self.path)
        try:
            self.assertEqual(other.execute('SELECT count(*) FROM deletions').fetchone()[0], 0)
        finally:
            other.close()
        self.store.db.rollback()
        self.assertEqual(self.store.allowed_chats(), (1, 2))
        self.store.set_meta('selected_storage', '0')
        self.reviewed_topic([1])
        before = self.selection_state()
        self.reviewed_topic([1])
        self.assertEqual(self.selection_state(), before)
        self.assertEqual(self.store.meta('selected_storage'), '0')

    def test_defaults_reopen_and_migration_do_not_enable_auto(self):
        self.assertEqual([t['name'] for t in settings.list_topics(self.store)], ['Агентство', 'Личное', 'Бизнес'])
        settings.update_topic(self.store, self.topic(), name='Изменено')
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(settings.list_topics(self.store)[0]['name'], 'Изменено')
        self.assertEqual(settings.auto_chat_ids(self.store), ())
        self.store.migrate_selected_storage(999)
        self.assertEqual(settings.auto_chat_ids(self.store), ())

    def test_create_edit_validation_and_many_to_many(self):
        id = settings.create_topic(self.store, 'Прочее')
        settings.update_topic(self.store, id, prompt='Только факты')
        settings.set_topic_chats(self.store, id, [1, 2])
        settings.set_topic_chats(self.store, self.topic(), [1])
        self.assertEqual(settings.topic_chat_ids(self.store, id), (1, 2))
        self.assertEqual(settings.topic_chat_ids(self.store, self.topic()), (1,))
        self.assertEqual(settings.get_topic(self.store, id)['prompt'], 'Только факты')
        for name in ('', 'x' * 61):
            with self.assertRaises(settings.SettingsError):
                settings.create_topic(self.store, name)
        settings.create_topic(self.store, 'Ёлка')
        with self.assertRaises(settings.SettingsError):
            settings.create_topic(self.store, ' елКА ')
        for prompt in ('', 'x' * 3001):
            with self.assertRaises(settings.SettingsError):
                settings.update_topic(self.store, id, prompt=prompt)

    def test_allowlist_enforced_without_partial_mutation(self):
        for ids in ([3], [777000], [999], [123456], [True]):
            with self.assertRaises(settings.SettingsError):
                settings.set_topic_chats(self.store, self.topic(), ids)
            with self.assertRaises(settings.SettingsError):
                settings.set_auto_chats(self.store, ids)
        old = self.store.allowed_chats()
        for ids in ([1, 123456], [1, 777000], [1, 999], [True]):
            with self.assertRaises(ValueError):
                self.store.set_allowed_chats(ids)
            self.assertEqual(self.store.allowed_chats(), old)

    def test_revisions_noops_and_cross_connection_staleness(self):
        rev = settings.revision(self.store)
        settings.update_topic(self.store, self.topic())
        settings.set_topic_chats(self.store, self.topic(), [])
        settings.set_auto_chats(self.store, [])
        self.assertEqual(settings.revision(self.store), rev)
        access = self.store.access_revision()
        self.assertFalse(self.store.set_allowed_chats([1, 2], expected_revision=access))
        self.assertFalse(self.store.set_chat_allowed(1, True))
        self.assertEqual(self.store.access_revision(), access)
        other = Store(self.path)
        try:
            settings.set_auto_chats(other, [1], expected_revision=rev)
            with self.assertRaises(settings.SettingsError):
                settings.create_topic(self.store, 'Устарело', expected_revision=rev)
            other.set_allowed_chats([1])
            with self.assertRaises(ValueError):
                self.store.set_allowed_chats([1, 2], expected_revision=access)
            self.assertEqual(self.store.allowed_chats(), (1,))
        finally:
            other.db.close()

    def test_busy_guard_including_sending_without_running_job(self):
        for state in ('running', 'ready'):
            self.store.db.execute('INSERT INTO jobs(update_id,question,status) VALUES(1,?,?)', ('Synthetic', state))
            self.store.db.commit()
            with self.assertRaises(settings.SettingsError):
                settings.set_auto_chats(self.store, [1])
            self.assertIsNone(self.store.set_allowed_chats([1], reject_busy=True))
            self.assertIsNone(self.store.set_chat_allowed(1, False, reject_busy=True))
            self.store.db.execute('DELETE FROM jobs')
            self.store.db.commit()
        self.store.db.execute('CREATE TABLE approval_packets(state TEXT)')
        self.store.db.execute("INSERT INTO approval_packets VALUES('sending')")
        self.store.db.commit()
        with self.assertRaises(settings.SettingsError):
            settings.create_topic(self.store, 'Занято')
        self.assertIsNone(self.store.set_allowed_chats([1], reject_busy=True))
        self.assertIsNone(self.store.set_chat_allowed(1, False, reject_busy=True))

    def test_batch_purges_once_and_preserves_retained_content(self):
        self.store.set_allowed_chats([1, 2, 3])
        for id in (1, 2, 3):
            self.store.db.execute('INSERT INTO messages(chat_id,id,text) VALUES(?,1,?)', (id, 'Synthetic'))
            self.store.transcript(id, 1, 'Synthetic voice', 'done')
            self.store.db.execute('INSERT INTO deletions VALUES(?,2)', (id,))
        self.store.db.execute('CREATE TABLE analysis_job_topics(update_id INTEGER)')
        self.store.db.execute('INSERT INTO analysis_job_topics VALUES(1)')
        self.store.db.execute('UPDATE chats SET complete=1,cursor=100')
        self.store.db.commit()
        revision = int(self.store.access_revision())
        with patch.object(self.store, '_clear_derived', wraps=self.store._clear_derived) as clear, patch.object(self.store, '_compact_selected_storage', wraps=self.store._compact_selected_storage) as compact:
            self.assertTrue(self.store.set_allowed_chats([3]))
            clear.assert_called_once()
            compact.assert_called_once()
        self.assertEqual(int(self.store.access_revision()), revision + 1)
        for table in ('messages', 'transcripts', 'deletions'):
            self.assertEqual([r[0] for r in self.store.db.execute(f'SELECT chat_id FROM {table}')], [3])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM analysis_job_topics').fetchone()[0], 0)
        self.assertEqual(tuple(self.store.db.execute('SELECT complete,cursor FROM chats WHERE id=1').fetchone()), (0, 0))
        self.assertEqual(tuple(self.store.db.execute('SELECT complete,cursor FROM chats WHERE id=3').fetchone()), (1, 100))

    def test_auto_inactive_retained_timestamp_and_reallow_no_resurrection(self):
        settings.set_auto_chats(self.store, [1])
        row = dict(self.store.db.execute('SELECT * FROM auto_chat_preferences WHERE chat_id=1').fetchone())
        self.assertEqual((row['endpoint'], row['model'], row['state']), (ENDPOINT, MODEL, 'configured_inactive'))
        settings.set_auto_chats(self.store, [1, 2])
        self.assertEqual(self.store.db.execute('SELECT enabled_from FROM auto_chat_preferences WHERE chat_id=1').fetchone()[0], row['enabled_from'])
        settings.set_topic_chats(self.store, self.topic(), [1, 2])
        before = settings.topic_snapshot(self.store, self.topic())
        self.store.set_chat_allowed(1, False)
        self.store.set_chat_allowed(1, True)
        self.assertEqual(settings.auto_chat_ids(self.store), (2,))
        after = settings.topic_snapshot(self.store, self.topic())
        self.assertEqual(after['chat_ids'], (2,))
        self.assertGreater(after['revision'], before['revision'])

    def test_compaction_failure_keeps_applied_selection(self):
        old = int(self.store.access_revision())
        with patch.object(self.store, '_compact_selected_storage', side_effect=sqlite3.OperationalError('synthetic')):
            self.assertTrue(self.store.set_allowed_chats([2]))
        self.assertEqual(self.store.allowed_chats(), (2,))
        self.assertEqual(int(self.store.access_revision()), old + 1)
        self.assertEqual(self.store.meta('cleanup_pending'), '1')
        self.assertFalse(self.store.set_allowed_chats([2]))

    def test_legacy_denial_always_revokes_settings_and_orphans_can_be_removed(self):
        settings.set_auto_chats(self.store, [1])
        settings.set_topic_chats(self.store, self.topic(), [1])
        self.store.set_meta('selected_storage', '0')
        self.store.set_chat_allowed(1, False)
        self.assertEqual(settings.auto_chat_ids(self.store), ())
        self.assertEqual(settings.topic_chat_ids(self.store, self.topic()), ())
        self.store.set_chat_allowed(123456, True)
        self.assertTrue(self.store.set_allowed_chats([2]))

    def test_pending_transaction_is_not_committed_by_new_settings_api(self):
        self.store.db.execute('INSERT INTO deletions VALUES(1,123)')
        with self.assertRaises(settings.SettingsError):
            settings.set_auto_chats(self.store, [1])
        with self.assertRaises(ValueError):
            self.store.set_allowed_chats([2])
        self.assertTrue(self.store.db.in_transaction)
        self.store.db.rollback()
        self.assertEqual(self.store.allowed_chats(), (1, 2))

    def test_snapshot_in_existing_transaction_preserves_owner_transaction(self):
        settings.set_topic_chats(self.store, self.topic(), [1])
        self.store.db.execute('BEGIN IMMEDIATE')
        try:
            snapshot = settings.topic_snapshot(self.store, self.topic())
            self.assertEqual(snapshot['chat_ids'], (1,))
            self.assertTrue(self.store.db.in_transaction)
        finally:
            self.store.db.rollback()

    def test_seed_once_and_topic_limit(self):
        revision = settings.revision(self.store)
        self.store.require_selected_storage(999)
        self.assertEqual(settings.revision(self.store), revision)
        for index in range(27):
            settings.create_topic(self.store, 'Synthetic topic ' + str(index))
        with self.assertRaises(settings.SettingsError):
            settings.create_topic(self.store, 'Over limit')
        self.assertEqual(len(settings.list_topics(self.store)), 30)

    def test_migration_removes_banned_preferences_and_memberships(self):
        topic = self.topic()
        for id in (777000, 999):
            self.store.db.execute('INSERT INTO topic_chats VALUES(?,?)', (topic, id))
            self.store.db.execute('INSERT INTO auto_chat_preferences(chat_id,enabled_from,endpoint,model,revision) VALUES(?,0,?,?,1)', (id, ENDPOINT, MODEL))
        self.store.db.commit()
        self.store.migrate_selected_storage(999)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM topic_chats').fetchone()[0], 0)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM auto_chat_preferences').fetchone()[0], 0)

    def test_batch_rejects_stale_settings_without_any_writes(self):
        rev = settings.revision(self.store)
        access = self.store.access_revision()
        settings.set_auto_chats(self.store, [1])
        new_revision = settings.revision(self.store)
        with patch.object(self.store, '_clear_derived') as clear, patch.object(self.store, '_compact_selected_storage') as compact:
            with self.assertRaises(ValueError):
                self.store.set_allowed_chats([2], expected_revision=access, expected_settings_revision=rev)
            clear.assert_not_called()
            compact.assert_not_called()
        self.assertEqual(self.store.allowed_chats(), (1, 2))
        self.assertEqual(self.store.access_revision(), access)
        self.assertEqual(settings.revision(self.store), new_revision)
        self.assertEqual(settings.auto_chat_ids(self.store), (1,))
