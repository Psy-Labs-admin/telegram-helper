"""Forum evidence boundaries, using only a synthetic archive and no AI calls."""
import json
import time
import unittest

from tg_assistant import approval, chat_settings, digests, forum, panel_server
from tg_assistant.store import Store


class ForumAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.db.close)
        self.store.chat(-10099, 'Synthetic forum', 'group', 'synthetic_forum', True)
        self.store.chat(10, 'Selected ordinary chat', 'group', None, False)
        self.store.require_selected_storage(999)
        self.store.set_chat_allowed(10, True)
        self.topic = chat_settings.list_topics(self.store)[0]['id']
        chat_settings.set_topic_chats(self.store, self.topic, [10])
        forum.request_source(self.store, -10099, 70001, 'Vacancy – Example jobs')
        forum.verify_source(self.store, -10099, 70001, 'Vacancy - Example jobs')
        forum.activate_source(self.store, -10099, self.topic,
                              chat_settings.revision(self.store), self.store.access_revision())
        self.now = time.time()

    def save(self, id, **changes):
        message = dict(chat_id=-10099, id=id, date=self.now-60, edit_date=None,
                       sender_id=7, sender_name='Synthetic author', text='Selected example vacancy',
                       reply_to=70001, media=None, outgoing=0, forwarded=0,
                       forum_topic_id=70001)
        message.update(changes)
        result = self.store.save(message)
        self.store.db.commit()
        return result

    def test_packet_contains_only_selected_topic_with_author_and_original_link(self):
        self.assertTrue(self.save(500))
        self.assertFalse(self.save(501, forum_topic_id=70002, text='PRIVATE_NEIGHBOUR_TOPIC'))
        self.assertFalse(self.save(502, forum_topic_id=None, text='PRIVATE_GENERAL_TOPIC'))
        packet = approval.create_packet(self.store, 1, 'Сводка за сутки', 999, 7,
                                        topic_id=self.topic, since=self.now-86400, until=self.now)
        manifest = json.loads(packet['body'])
        self.assertEqual([(s['chat_id'], s['id']) for s in manifest['sources']], [(-10099, 500)])
        self.assertIn('Example jobs', manifest['sources'][0]['title'])
        self.assertIn('Synthetic author', packet['body'])
        from tg_assistant.digest_content import message_link
        self.assertEqual(message_link(manifest['sources'][0]), 'https://t.me/synthetic_forum/500')
        self.assertNotIn('PRIVATE_', packet['body'])
        messages = digests._messages(self.store, {'chat_ids': [-10099, 10]}, self.now-86400, self.now)
        self.assertEqual(len(messages), 1)
        self.assertTrue(digests._eligible(messages[0], {'work_chats': [-10099, 10]}, self.store))
        self.assertIn('Example jobs', messages[0]['title'])

    def test_parent_forward_does_not_prove_originating_topic(self):
        self.save(500)
        self.save(600, chat_id=10, forum_topic_id=None, forwarded=1,
                  forward_chat_id=-10099, text='UNVERIFIED_FORWARDED_TOPIC')
        packet = approval.create_packet(self.store, 2, 'Сводка за сутки', 999, 7,
                                        topic_id=self.topic, since=self.now-86400, until=self.now)
        self.assertNotIn('UNVERIFIED_FORWARDED_TOPIC', packet['body'])
        generic = approval.create_packet(self.store, 3, 'Что нового?', 999, 7)
        self.assertNotIn('UNVERIFIED_FORWARDED_TOPIC', generic['body'])
        messages = digests._messages(self.store, {'chat_ids': [-10099, 10]}, self.now-86400, self.now)
        forwarded = next(m for m in messages if m['chat_id'] == 10)
        self.assertFalse(digests._eligible(forwarded, {'work_chats': [-10099, 10]}, self.store))

    def test_restricted_source_label_and_fingerprint_in_panel_and_picker(self):
        chat = next(c for c in panel_server._catalog(self.store) if c['id'] == -10099)
        self.assertEqual(chat['forum_topic'], {'id': 70001, 'title': 'Vacancy - Example jobs', 'state': 'verified'})
        review = chat_settings.panel_chat_metadata(self.store, [-10099])[0]
        self.assertEqual(review['forum_topic'], chat['forum_topic'])
        found = self.store.search_chat_metadata('Example jobs')
        self.assertEqual([c['id'] for c in found], [-10099])
        self.assertIn('Example jobs', found[0]['title'])
