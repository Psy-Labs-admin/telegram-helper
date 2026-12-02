"""Synthetic catalog and collector records; never open the owner's archive."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon.tl.types import PeerChannel, PeerUser, User
from tg_assistant.collector import chat_title, record
from tg_assistant.store import Store


class ChatMetadataTests(unittest.TestCase):
    def test_personal_names_and_group_titles(self):
        entity = SimpleNamespace(first_name=' Анна ', last_name=' Иванова ', username='anna')
        self.assertEqual(chat_title(entity, private=True, fallback='Без названия'), 'Анна Иванова')
        self.assertEqual(chat_title(SimpleNamespace(last_name='Иванова'), private=True), 'Иванова')
        self.assertEqual(chat_title(SimpleNamespace(username='anna'), private=True), '@anna')
        self.assertEqual(chat_title(SimpleNamespace(deleted=True), private=True), 'Удалённый аккаунт')
        self.assertEqual(chat_title(SimpleNamespace(title='Разработка'), fallback='wrong'), 'Разработка')
        self.assertEqual(chat_title(SimpleNamespace(), fallback='Диалог'), 'Диалог')

    def test_record_forward_provenance(self):
        message = SimpleNamespace(chat_id=-10042, id=1, date=datetime.now(timezone.utc),
            edit_date=None, sender_id=7, raw_text='synthetic', reply_to_msg_id=None,
            media=None, out=False)
        for source, expected in ((None, None), (PeerChannel(123), -1000000000123), (PeerUser(7), None)):
            message.fwd_from = SimpleNamespace(from_id=source, channel_post=42)
            result = record(message)
            self.assertEqual(result['forwarded'], 1)
            self.assertEqual(result['forward_chat_id'], expected)
        message.fwd_from = None
        self.assertEqual(record(message)['forwarded'], 0)
        self.assertIsNone(record(message)['forward_chat_id'])

    def test_channel_sender_without_channel_post_is_not_origin(self):
        from tg_assistant.digests import _eligible
        store = Store(':memory:')
        self.addCleanup(store.db.close)
        message = SimpleNamespace(chat_id=-10042, id=1, date=datetime.now(timezone.utc),
            edit_date=None, sender_id=7, raw_text='synthetic send-as group post',
            reply_to_msg_id=None, media=None, out=False)
        for post in (None, 0, -1, True, '42'):
            message.fwd_from = SimpleNamespace(from_id=PeerChannel(123), channel_post=post)
            result = record(message)
            self.assertIsNone(result['forward_chat_id'])
            self.assertFalse(_eligible(result, {'work_chats': [-1000000000123]}, store))

    def test_forward_author_permission_does_not_authorize_unknown_origin(self):
        store = Store(':memory:')
        try:
            store.chat(7, 'Synthetic author', 'private', None, False)
            store.set_chat_allowed(7, True)
            message = SimpleNamespace(chat_id=-10042, id=1, date=datetime.now(timezone.utc),
                edit_date=None, sender_id=17, raw_text='synthetic forwarded group text',
                reply_to_msg_id=None, media=None, out=False)
            for origin in (None, SimpleNamespace(channel_id=99)):
                # User attribution is shared by both unknown and group origins;
                # saved_from_peer is intentionally not inferred or consulted.
                message.fwd_from = SimpleNamespace(from_id=PeerUser(7), saved_from_peer=origin)
                forwarded = record(message)
                self.assertEqual(store.allowed_chats(), (7,))
                self.assertEqual(forwarded['forwarded'], 1)
                self.assertIsNone(forwarded['forward_chat_id'])
        finally:
            store.db.close()

    def test_cached_publisher_metadata_without_sender_lookups(self):
        message = SimpleNamespace(chat_id=-10042, id=1, date=datetime.now(timezone.utc),
            edit_date=None, sender_id=7, raw_text='synthetic', reply_to_msg_id=None,
            media=None, out=False, sender=User(id=7, first_name=' Анна ', last_name=' Иванова ', username='anna_dev'))
        message.get_sender = lambda: self.fail('Publisher enrichment must never request Telegram')
        result = record(message)
        self.assertEqual(result['sender_username'], 'anna_dev')
        self.assertEqual(result['sender_name'], 'Анна Иванова')
        self.assertNotIn('phone', result)
        message.sender.username = 'unsafe/contact?'
        self.assertIsNone(record(message)['sender_username'])
        for sender in (None, PeerChannel(42), User(id=8, username='wrong_author')):
            message.sender = sender
            self.assertNotIn('sender_username', record(message))
            self.assertNotIn('sender_name', record(message))

    def test_old_save_callers_preserve_publisher_and_explicit_update_clears_handle(self):
        store = Store(':memory:')
        try:
            value = dict(chat_id=1,id=1,date=100,edit_date=None,sender_id=7,text='synthetic',
                         reply_to=None,media=None,outgoing=0,sender_username='anna_dev',sender_name='Анна Иванова')
            store.save(value)
            value.pop('sender_username'); value.pop('sender_name'); store.save(value)
            self.assertEqual(tuple(store.db.execute('SELECT sender_username,sender_name FROM messages').fetchone()),
                             ('anna_dev', 'Анна Иванова'))
            value.update(sender_username=None, sender_name='Анна')
            store.save(value)
            self.assertEqual(tuple(store.db.execute('SELECT sender_username,sender_name FROM messages').fetchone()),
                             (None, 'Анна'))
        finally:
            store.db.close()

    def test_legacy_provenance_stays_unknown_until_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'synthetic.sqlite3'
            db = sqlite3.connect(path)
            db.execute('''CREATE TABLE messages(chat_id INTEGER,id INTEGER,date REAL,edit_date REAL,
                sender_id INTEGER,text TEXT,reply_to INTEGER,media TEXT,outgoing INTEGER,
                deleted INTEGER DEFAULT 0,PRIMARY KEY(chat_id,id))''')
            db.execute("INSERT INTO messages(chat_id,id,date,text) VALUES(1,1,100,'synthetic')")
            db.commit(); db.close()
            store = Store(path)
            try:
                self.assertEqual(tuple(store.db.execute('SELECT forwarded,forward_chat_id FROM messages').fetchone()), (None, None))
                self.assertEqual(tuple(store.db.execute('SELECT sender_username,sender_name FROM messages').fetchone()), (None, None))
                value = dict(chat_id=1,id=1,date=100,edit_date=None,sender_id=7,text='synthetic',
                             reply_to=None,media=None,outgoing=0,forwarded=0,forward_chat_id=None)
                store.save(value)
                self.assertEqual(tuple(store.db.execute('SELECT forwarded,forward_chat_id FROM messages').fetchone()), (0, None))
                # Old caller compatibility must not erase known provenance.
                value.pop('forwarded'); value.pop('forward_chat_id'); store.save(value)
                self.assertEqual(store.db.execute('SELECT forwarded FROM messages').fetchone()[0], 0)
            finally:
                store.db.close()

    def test_metadata_refresh_repairs_title_without_changing_selection(self):
        store = Store(':memory:')
        try:
            store.chat(1, '', 'private', 'anna', False)
            store.set_chat_allowed(1, True)
            revision = store.access_revision()
            entity = SimpleNamespace(first_name='Анна', last_name='Иванова')
            store.chat(1, chat_title(entity, private=True), 'private', 'anna', False)
            self.assertEqual(store.search_chat_metadata('Иванова')[0]['title'], 'Анна Иванова')
            self.assertEqual(store.allowed_chats(), (1,))
            self.assertEqual(store.access_revision(), revision)
        finally:
            store.db.close()

    def test_ranked_literal_search_and_fuzzy_fallback(self):
        store = Store(':memory:')
        try:
            for args in ((1,'Проект Север','group','north_team',False),
                         (2,'Север','group',None,False),
                         (3,'Разработка сайтов','group',None,False),
                         (4,'Ёлка %_2026','group',None,False)):
                store.chat(*args)
            ids = lambda q: [r['id'] for r in store.search_chat_metadata(q)]
            self.assertEqual(ids('сЕвЕр'), [2, 1])
            self.assertEqual(ids('@north'), [1])
            self.assertEqual(ids('1'), [1])
            self.assertEqual(ids('ЕЛКА'), [4])
            self.assertEqual(ids('%_'), [4])
            self.assertEqual(ids("x' OR 1=1 --"), [])
            self.assertEqual(ids('разрабтка'), [3])
            self.assertEqual(store.search_chat_metadata('разрабтка')[0]['search_match'], 'similar')
            self.assertEqual(ids('Несуществующий чат'), [])
            self.assertEqual(ids('12345'), [])
            self.assertEqual(store.search_chat_metadata('разрабтка', included={1}), [])
            self.assertEqual(store.allowed_chats(), ())
        finally:
            store.db.close()
