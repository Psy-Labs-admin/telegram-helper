"""Synthetic topic-only collector checks; no live session or runtime archive."""
import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.errors import FloodWaitError
from telethon.tl.functions.messages import GetForumTopicsByIDRequest
from telethon.tl.types import ForumTopic, MessageActionTopicCreate, PeerChannel
from tg_assistant import forum
from tg_assistant.collector import (forum_topic_id, record, save_event,
                                    save_incremental, selected_messages, verify_pending_sources)
from tg_assistant.store import Store

CHAT = -1001246902558
TOPIC = 70001
TITLE = 'Vacancy – Example jobs'


def message(id=50000, topic=TOPIC):
    return SimpleNamespace(chat_id=CHAT, id=id, date=datetime.now(timezone.utc),
        edit_date=None, sender_id=7, raw_text='synthetic topic content',
        reply_to_msg_id=topic, reply_to=SimpleNamespace(forum_topic=True,
        reply_to_top_id=topic, reply_to_msg_id=id-1, reply_to_peer_id=None),
        media=None, out=False)


def metadata_topic(id=TOPIC, title=TITLE):
    # Concrete TL type matters: deleted/unsupported forum placeholders are rejected.
    return ForumTopic(id=id, date=None, peer=PeerChannel(1246902558), title=title,
        icon_color=0, top_message=50000, read_inbox_max_id=0, read_outbox_max_id=0,
        unread_count=0, unread_mentions_count=0, unread_reactions_count=0,
        unread_poll_votes_count=0, from_id=PeerChannel(1246902558), notify_settings=None)


class HeaderTests(unittest.TestCase):
    def test_direct_nested_and_ordinary_replies(self):
        direct = message()
        direct.reply_to.reply_to_top_id = None
        direct.reply_to.reply_to_msg_id = TOPIC
        self.assertEqual(forum_topic_id(direct), TOPIC)
        nested = message()
        self.assertEqual(forum_topic_id(nested), TOPIC)
        for malformed in (True, 0, -1, '70001'):
            nested.reply_to.reply_to_top_id = malformed
            nested.reply_to.reply_to_msg_id = TOPIC
            self.assertIsNone(forum_topic_id(nested))
        nested.reply_to.reply_to_top_id = TOPIC
        for marker in (False, None, 1):
            nested.reply_to.forum_topic = marker
            self.assertIsNone(forum_topic_id(nested))
        del nested.reply_to
        self.assertIsNone(forum_topic_id(nested))

    def test_general_foreign_and_creation_service(self):
        self.assertIsNone(forum_topic_id(message(topic=1)))
        foreign = message()
        foreign.reply_to.reply_to_peer_id = PeerChannel(123)
        self.assertIsNone(forum_topic_id(foreign))
        foreign.reply_to.reply_to_peer_id = PeerChannel(1246902558)
        self.assertEqual(forum_topic_id(foreign), TOPIC)
        created = message(id=TOPIC, topic=None)
        created.action = MessageActionTopicCreate(TITLE, 0)
        self.assertEqual(forum_topic_id(created), TOPIC)
        created.action = SimpleNamespace(title=TITLE)
        created.reply_to = None
        self.assertIsNone(forum_topic_id(created))
        self.assertEqual(record(message())['forum_topic_id'], TOPIC)


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.store.chat(CHAT, 'Synthetic forum', 'group', None, True)
        self.store.require_selected_storage(999)
        forum.request_source(self.store, CHAT, TOPIC, TITLE)

    def tearDown(self):
        self.store.db.close()

    def activate(self):
        forum.verify_source(self.store, CHAT, TOPIC, TITLE)
        # Activation itself is covered by storage tests. Establish a synthetic
        # allowed parent without exercising owner-facing settings flows here.
        self.store.db.execute('INSERT INTO allowed_chats VALUES(?)', (CHAT,))
        self.store.db.commit()

    async def collect(self, client, **kwargs):
        return [m async for m in selected_messages(client, self.store, CHAT, None, **kwargs)]

    def client(self, messages, on_request=None):
        calls = []
        class Client:
            def iter_messages(inner, entity, **kwargs):
                calls.append(kwargs)
                async def values():
                    if on_request:
                        on_request()
                    for item in messages:
                        yield item
                return values()
        return Client(), calls

    async def test_pending_verified_unactivated_and_revoked_never_fetch(self):
        client, calls = self.client([message()])
        self.assertEqual(await self.collect(client), [])
        forum.verify_source(self.store, CHAT, TOPIC, TITLE)
        self.assertEqual(await self.collect(client), [])
        self.activate()
        self.store.set_chat_allowed(CHAT, False)
        self.assertEqual(await self.collect(client), [])
        self.assertEqual(calls, [])

    async def test_all_history_modes_use_topic_and_filter_mismatches(self):
        self.activate()
        good = message()
        for kwargs in ({'limit': 1}, {'limit': None, 'offset_id': 0, 'max_id': 50001},
                       {'limit': None, 'min_id': 40000, 'max_id': 50001, 'reverse': True},
                       {'limit': 100}, {'limit': 100, 'reply_to': 123}):
            client, calls = self.client([message(topic=123), message(topic=1), good])
            self.assertEqual(await self.collect(client, **kwargs), [good])
            self.assertEqual(calls[0]['reply_to'], TOPIC)
            self.assertEqual(len(calls), 1)

    async def test_inflight_revocation_and_metadata_change_drop_payload(self):
        self.activate()
        client, calls = self.client([message()], lambda: self.store.set_chat_allowed(CHAT, False))
        self.assertEqual(await self.collect(client), [])
        self.assertEqual(len(calls), 1)
        self.store.db.execute('INSERT INTO allowed_chats VALUES(?)', (CHAT,))
        self.store.db.commit()
        client, calls = self.client([message()], lambda: forum.fail_source(self.store, CHAT))
        self.assertEqual(await self.collect(client), [])
        self.assertEqual(len(calls), 1)

    async def test_stop_before_next_fetch_after_revoke(self):
        self.activate()
        seen = []
        class Client:
            def iter_messages(inner, entity, **kwargs):
                async def values():
                    for id in (50000, 50001):
                        seen.append(id)
                        yield message(id=id)
                return values()
        async for item in selected_messages(Client(), self.store, CHAT, None):
            self.store.set_chat_allowed(CHAT, False)
        self.assertEqual(seen, [50000])

    async def test_wrong_live_message_never_looks_up_chat_or_saves(self):
        self.activate()
        event = SimpleNamespace(chat_id=CHAT, message=message(topic=123), get_chat=AsyncMock())
        with patch('tg_assistant.collector.transcribe_live', new_callable=AsyncMock) as transcribe:
            await save_event(None, self.store, event)
        event.get_chat.assert_not_awaited()
        transcribe.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)

    async def test_valid_live_message_saved_with_topic_id(self):
        self.activate()
        event = SimpleNamespace(chat_id=CHAT, message=message(), get_chat=AsyncMock())
        with patch('tg_assistant.collector.cloud_transcription_enabled', return_value=False):
            await save_event(None, self.store, event)
        self.assertEqual(self.store.db.execute('SELECT forum_topic_id FROM messages').fetchone()[0], TOPIC)
        event.get_chat.assert_not_awaited()

    async def test_live_revocation_during_chat_lookup_discards_payload(self):
        self.activate()
        self.store.db.execute('DELETE FROM chats WHERE id=?', (CHAT,))
        self.store.db.commit()
        async def lookup():
            self.store.set_chat_allowed(CHAT, False)
            return SimpleNamespace(title='Synthetic forum')
        event = SimpleNamespace(chat_id=CHAT, message=message(), get_chat=AsyncMock(side_effect=lookup))
        await save_event(None, self.store, event)
        event.get_chat.assert_awaited_once()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM chats WHERE id=?', (CHAT,)).fetchone())

    async def test_pending_live_gate_survives_accidental_parent_allow(self):
        self.store.db.execute('INSERT INTO allowed_chats VALUES(?)', (CHAT,))
        self.store.db.execute('DELETE FROM chats WHERE id=?', (CHAT,))
        self.store.db.commit()
        event = SimpleNamespace(chat_id=CHAT, message=message(), get_chat=AsyncMock())
        await save_event(None, self.store, event)
        event.get_chat.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)

    async def test_rejected_incremental_payload_advances_cursor_without_storage(self):
        self.activate()
        self.assertTrue(save_incremental(self.store, CHAT, message(topic=123)))
        self.assertEqual(self.store.db.execute('SELECT cursor FROM chats').fetchone()[0], 50000)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)

    async def test_verifier_uses_metadata_rpc_discards_incidental_messages(self):
        result = SimpleNamespace(topics=[metadata_topic()], messages=[message(topic=123)])
        class Client:
            async def get_input_entity(inner, chat):
                self.assertEqual(chat, CHAT)
                return 'synthetic peer'
            async def __call__(inner, request):
                self.assertIsInstance(request, GetForumTopicsByIDRequest)
                self.assertEqual(request.topics, [TOPIC])
                self.assertEqual(request.peer, 'synthetic peer')
                return result
        await verify_pending_sources(Client(), self.store)
        self.assertEqual(result.messages, [])
        self.assertEqual(forum.source(self.store, CHAT)['state'], 'verified')
        self.assertFalse(self.store.collection_allowed(CHAT))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)

    async def test_verifier_rejects_missing_wrong_and_placeholder_topics(self):
        wrong_peer = metadata_topic()
        wrong_peer.peer = PeerChannel(123)
        for topics in ([], [metadata_topic(id=123)], [SimpleNamespace(id=TOPIC, title=TITLE)],
                       [metadata_topic(title='Other topic')], [wrong_peer]):
            self.store.db.execute("UPDATE forum_sources SET state='pending' WHERE chat_id=?", (CHAT,))
            self.store.db.commit()
            class Client:
                async def get_input_entity(inner, chat): return 'synthetic peer'
                async def __call__(inner, request):
                    return SimpleNamespace(topics=topics, messages=[message(topic=123)])
            await verify_pending_sources(Client(), self.store)
            self.assertEqual(forum.source(self.store, CHAT)['state'], 'error')
            self.assertFalse(self.store.collection_allowed(CHAT))

    async def test_flood_wait_sleeps_once_and_stays_pending(self):
        class Client:
            calls = 0
            async def get_input_entity(inner, chat): return 'synthetic peer'
            async def __call__(inner, request):
                inner.calls += 1
                raise FloodWaitError(request=request, capture=3)
        client = Client()
        with patch('tg_assistant.collector.asyncio.sleep', new_callable=AsyncMock) as sleep:
            await verify_pending_sources(client, self.store)
        sleep.assert_awaited_once_with(5)
        self.assertEqual(client.calls, 1)
        self.assertEqual(forum.source(self.store, CHAT)['state'], 'pending')


if __name__ == '__main__':
    unittest.main()
