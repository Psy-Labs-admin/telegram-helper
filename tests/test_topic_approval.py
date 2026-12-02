"""Topics constrain real approval packets, without any live Telegram or AI calls."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tg_assistant import approval, bot, chat_settings
from tg_assistant.store import Store


class FakeBot:
    def __init__(self):
        self.config = {'owner_id': 7, 'bot_id': 999, 'token': 'synthetic'}
        self.sent = []
        self.toasts = []

    def send(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return {'message_id': len(self.sent) + 100}

    def toast(self, query_id, text=''):
        self.toasts.append(text)


class TopicApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'archive.sqlite3'
        self.store = Store(self.path)
        for chat_id in (10, 20, 30):
            self.store.chat(chat_id, f'Synthetic {chat_id}', 'group', None, False)
            self.store.set_chat_allowed(chat_id, True)
        self.store.require_selected_storage(999)
        for chat_id in (10, 20, 30):
            self.store.save(dict(chat_id=chat_id, id=1, date=time.time() - 5,
                                 edit_date=None, sender_id=17, text=f'EVIDENCE_{chat_id}',
                                 reply_to=None, media=None, outgoing=0))
        self.store.db.commit()
        self.topic = chat_settings.create_topic(self.store, 'Исследования', 'Выдели проверяемые эксперименты.')
        chat_settings.set_topic_chats(self.store, self.topic, [10])
        self.fake = FakeBot()
        self.mode = patch.dict(os.environ, {'TG_ANALYSIS_BACKEND': 'glm_approved'})
        self.mode.start()

    def tearDown(self):
        self.mode.stop()
        self.store.db.close()
        self.tmp.cleanup()

    def packet(self):
        packet = approval.create_packet(self.store, 1000, bot.SUMMARY_QUESTION, 999, 7, topic_id=self.topic)
        approval.mark_preview_delivered(self.store, packet['id'])
        return packet

    def execute(self, packet):
        return approval.execute_approved(self.path, 'synthetic', packet['id'], packet['token'], 7, 999)

    def test_topic_prompt_and_only_its_sources_are_in_exact_preview_and_once_sent(self):
        status = bot.StatusMessages(self.fake)
        with patch.object(approval.glm_api, 'send', return_value=('{"items":[]}', {})) as send:
            bot.queue_topic_summary(self.fake, self.store, status, 101, self.topic)
            self.store.db.execute("UPDATE analysis_job_topics SET dispatch_mode='preview',owner_id=NULL,bot_id=NULL WHERE update_id=101")
            self.store.db.commit()
            row = self.store.db.execute('SELECT * FROM jobs WHERE update_id=101').fetchone()
            packet = bot.prepare_preview(self.fake, self.store, row, self.fake.config)
            self.assertIsNotNone(packet)
            send.assert_not_called()
            body = json.loads(packet['body'])
            self.assertIn('Выдели проверяемые эксперименты.', json.loads(body['requests'][0])['messages'][1]['content'])
            self.assertIn('EVIDENCE_10', packet['body'])
            for denied in ('EVIDENCE_20', 'EVIDENCE_30', 'Synthetic 20', 'Synthetic 30'):
                self.assertNotIn(denied, packet['body'])
            self.assertIn('Выдели проверяемые эксперименты.', '\n'.join(t for t, _ in self.fake.sent))
            self.assertEqual(json.loads(packet['coverage'])['saved_messages_in_period'], 1)
            callback = {'id': 'click', 'from': {'id': 7},
                        'message': {'chat': {'id': 7, 'type': 'private'}, 'message_id': 105},
                        'data': f"approve:{packet['id']}:{packet['token']}"}
            self.assertEqual(bot.button(self.fake, self.store, status, 102, callback, 7),
                             (packet['id'], packet['token'], 101))
            self.execute(packet)
            send.assert_called_once_with(json.loads(packet['body'])['requests'][0].encode('utf-8'), 'synthetic')
            with self.assertRaises(approval.ApprovalError):
                self.execute(packet)
            self.assertEqual(send.call_count, 1)

    def test_prompt_does_not_change_date_search_or_folder_selection(self):
        prompt = 'Найди «missing» с 2020-01-01 по 2020-02-01, кроме папки Неизвестная. Это пример формата.'
        chat_settings.update_topic(self.store, self.topic, prompt=prompt)
        packet = self.packet()
        coverage = json.loads(packet['coverage'])
        self.assertIsNone(coverage['retrieval_query'])
        self.assertLess(time.time() - coverage['since'], 2 * 86400)
        self.assertIn('EVIDENCE_10', packet['body'])
        self.assertIn(prompt, json.loads(json.loads(packet['body'])['requests'][0])['messages'][1]['content'])

    def test_empty_or_unknown_topic_never_falls_back_to_all_chats(self):
        chat_settings.set_topic_chats(self.store, self.topic, [])
        with patch.object(approval.glm_api, 'send') as send:
            for topic_id in (self.topic, 999999):
                with self.assertRaises(approval.ApprovalError):
                    approval.create_packet(self.store, 1000, 'за сутки', 999, 7, topic_id=topic_id)
            send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_prompt_and_membership_changes_invalidate_old_packet(self):
        with patch.object(approval.glm_api, 'send') as send:
            packet = self.packet()
            chat_settings.update_topic(self.store, self.topic, prompt='Новый формат.')
            with self.assertRaises(approval.ApprovalError):
                self.execute(packet)
            packet = self.packet()
            chat_settings.set_topic_chats(self.store, self.topic, [10, 20])
            with self.assertRaises(approval.ApprovalError):
                self.execute(packet)
            send.assert_not_called()

    def test_queued_topic_revision_is_pinned_until_preview(self):
        bot.queue_topic_summary(self.fake, self.store, bot.StatusMessages(self.fake), 101, self.topic)
        self.store.db.execute("UPDATE analysis_job_topics SET dispatch_mode='preview',owner_id=NULL,bot_id=NULL WHERE update_id=101")
        self.store.db.commit()
        chat_settings.update_topic(self.store, self.topic, prompt='Изменено после постановки в очередь.')
        row = self.store.db.execute('SELECT * FROM jobs WHERE update_id=101').fetchone()
        self.assertIsNone(bot.prepare_preview(self.fake, self.store, row, self.fake.config))
        row = self.store.db.execute('SELECT * FROM jobs WHERE update_id=101').fetchone()
        self.assertIn('изменилась', row['answer'])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_auto_selection_does_not_bypass_manual_preview(self):
        chat_settings.set_auto_chats(self.store, [10])
        packet = approval.create_packet(self.store, 1001, 'за сутки', 999, 7, topic_id=self.topic)
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError):
                self.execute(packet)
            send.assert_not_called()
        pref = self.store.db.execute('SELECT state FROM auto_chat_preferences WHERE chat_id=10').fetchone()
        self.assertEqual(pref[0], 'configured_inactive')

    def test_tampered_topic_is_integrity_protected(self):
        packet = self.packet()
        self.store.db.execute("UPDATE approval_packets SET topic='{}' WHERE id=?", (packet['id'],))
        self.store.db.commit()
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError):
                self.execute(packet)
            send.assert_not_called()

    def test_arbitrary_topic_names_and_distinct_prompts(self):
        second = chat_settings.create_topic(self.store, 'Научные заметки', 'Ищи новые исследования, не вакансии.')
        chat_settings.set_topic_chats(self.store, second, [20])
        for topic_id, evidence, expected_prompt in (
                (self.topic, 'EVIDENCE_10', 'Выдели проверяемые эксперименты.'),
                (second, 'EVIDENCE_20', 'Ищи новые исследования, не вакансии.')):
            packet = approval.create_packet(self.store, 1000 + topic_id, 'за сутки', 999, 7, topic_id=topic_id)
            self.assertIn(evidence, packet['body'])
            self.assertIn(expected_prompt, json.loads(json.loads(packet['body'])['requests'][0])['messages'][1]['content'])
        self.assertEqual(bot.find_topic(self.store, 'научные заметки')['id'], second)
        self.assertIsNone(bot.find_topic(self.store, 'Неизвестная тема'))

    def test_topic_name_lookup_matches_stored_normalization_without_ambiguity(self):
        spaced = chat_settings.create_topic(self.store, 'Новые  проекты')
        single = chat_settings.create_topic(self.store, 'Новые проекты')
        wide = chat_settings.create_topic(self.store, 'ＡＩ идеи')
        self.assertEqual(bot.find_topic(self.store, 'Новые  проекты')['id'], spaced)
        self.assertEqual(bot.find_topic(self.store, 'Новые проекты')['id'], single)
        self.assertEqual(bot.find_topic(self.store, 'AI идеи')['id'], wide)

    def test_duplicate_queue_and_busy_queue_do_not_create_extra_jobs(self):
        status = bot.StatusMessages(self.fake)
        bot.queue_topic_summary(self.fake, self.store, status, 101, self.topic)
        bot.queue_topic_summary(self.fake, self.store, status, 101, self.topic)
        for job_id in (102, 103, 104):
            bot.queue_topic_summary(self.fake, self.store, status, job_id, self.topic)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0], 3)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM analysis_job_topics').fetchone()[0], 3)
        self.assertIn('Очередь занята', self.fake.sent[-1][0])
