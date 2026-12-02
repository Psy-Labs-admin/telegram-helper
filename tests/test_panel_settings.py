"""Atomic panel selections use synthetic catalog/settings only."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant import chat_settings as settings
from tg_assistant.store import Store


class PanelSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'synthetic.sqlite3'); self.addCleanup(self.store.db.close)
        for id in (1,2,3,4,999,777000): self.store.chat(id,f'Synthetic {id}','group',None,False)
        self.store.set_allowed_chats([1,2]); self.store.require_selected_storage(999)
        self.topic=settings.list_topics(self.store)[0]['id']; self.other=settings.list_topics(self.store)[1]['id']
        settings.set_topic_chats(self.store,self.topic,[1]); settings.set_topic_chats(self.store,self.other,[2])
        settings.set_auto_chats(self.store,[1,2])

    def draft(self, selected=(2,3),auto=(2,3),**changes):
        involved=set(selected)|set(auto)|set(settings.topic_chat_ids(self.store,self.topic))|set(settings.auto_chat_ids(self.store))
        draft=dict(expected_revision=settings.revision(self.store),expected_access_revision=self.store.access_revision(),
                   approved_new_chat_ids=sorted(set(selected)-set(self.store.allowed_chats())),
                   expected_metadata=settings.panel_chat_metadata(self.store,involved))
        draft.update(changes); return draft

    def snapshot(self):
        return {table:[tuple(r) for r in self.store.db.execute('SELECT * FROM '+table+' ORDER BY 1')] for table in
                ('allowed_chats','chat_topics','topic_chats','auto_chat_preferences','meta')}

    def test_combined_apply_preserves_other_topics_and_storage_removals(self):
        draft=self.draft()
        with patch.object(self.store,'set_allowed_chats',side_effect=AssertionError('public setter')),patch.object(settings,'set_topic_chats',side_effect=AssertionError('public setter')),patch.object(settings,'set_auto_chats',side_effect=AssertionError('public setter')):
            settings.apply_panel_selection(self.store,self.topic,[2,3],[2,3],**draft)
        self.assertEqual(self.store.allowed_chats(),(1,2,3)); self.assertEqual(settings.topic_chat_ids(self.store,self.topic),(2,3))
        self.assertEqual(settings.topic_chat_ids(self.store,self.other),(2,)); self.assertEqual(settings.auto_chat_ids(self.store),(2,3))
        row=self.store.db.execute('SELECT state FROM auto_chat_preferences WHERE chat_id=3').fetchone()
        self.assertEqual(row[0],'configured_inactive')

    def test_rollback_after_storage_change_reverts_every_setting(self):
        before=self.snapshot(); draft=self.draft(); bump=settings.bump_revision; calls=[0]
        def fail(store):
            calls[0]+=1
            if calls[0]==2: raise sqlite3.OperationalError('synthetic failure')
            bump(store)
        with patch.object(settings,'bump_revision',side_effect=fail):
            with self.assertRaises(sqlite3.OperationalError): settings.apply_panel_selection(self.store,self.topic,[2,3],[2,3],**draft)
        self.assertEqual(self.snapshot(),before)

    def test_stale_second_tab_or_access_revision_has_no_partial_effect(self):
        draft=self.draft(); settings.update_topic(self.store,self.other,prompt='Changed')
        before=self.snapshot()
        with self.assertRaises(settings.SettingsError): settings.apply_panel_selection(self.store,self.topic,[2,3],[2,3],**draft)
        self.assertEqual(self.snapshot(),before)
        draft=self.draft(); self.store.set_chat_allowed(4,True); before=self.snapshot()
        with self.assertRaises(settings.SettingsError): settings.apply_panel_selection(self.store,self.topic,[2,3],[2,3],**draft)
        self.assertEqual(self.snapshot(),before)

    def test_metadata_changed_without_revision_requires_new_review(self):
        draft=self.draft(); self.store.chat(3,'Renamed','group',None,False); before=self.snapshot()
        with self.assertRaises(settings.SettingsError): settings.apply_panel_selection(self.store,self.topic,[2,3],[2,3],**draft)
        self.assertEqual(self.snapshot(),before)

    def test_busy_and_invalid_ids_are_rejected(self):
        for selected,auto in (([True,1],[]),([999],[]),([777000],[]),([800],[]),([1],[4])):
            with self.assertRaises(settings.SettingsError): settings.apply_panel_selection(self.store,self.topic,selected,auto,**self.draft())
        self.store.db.execute("INSERT INTO jobs(update_id,question,status) VALUES(1,'Synthetic','running')"); self.store.db.commit()
        before=self.snapshot()
        with self.assertRaises(settings.SettingsError): settings.apply_panel_selection(self.store,self.topic,[2,3],[2,3],**self.draft())
        self.assertEqual(self.snapshot(),before)

    def test_unreviewed_storage_addition_and_noop(self):
        with self.assertRaises(settings.SettingsError): settings.apply_panel_selection(self.store,self.topic,[2,3],[2,3],**self.draft(approved_new_chat_ids=[]))
        before=self.snapshot()
        settings.apply_panel_selection(self.store,self.topic,[1],[1,2],**self.draft([1],[1,2]))
        self.assertEqual(self.snapshot(),before)
