import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tg_assistant.bot import button, schedule
from tg_assistant.prefetch import prefetch
from tg_assistant.scope import activity_map, period_bundle, resolve_scope
from tg_assistant.store import Store


class PolicyRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'db'
        self.store = Store(self.path)
        self.zone = patch.dict(os.environ, {'TG_TIMEZONE': 'Europe/Moscow'})
        self.zone.start()
        self.now = datetime(2026, 10, 11, 12, tzinfo=timezone.utc)
        for chat in (11, 22):
            self.store.chat(chat, f'chat{chat}', 'group', None, False)

    def tearDown(self):
        self.zone.stop()
        self.store.db.close()
        self.temp.cleanup()

    def message(self, chat, id, when, text='protocol', transcript=None):
        self.store.save(dict(chat_id=chat, id=id, date=when, edit_date=None,
                            sender_id=chat, text=text, reply_to=None,
                            media='voice' if transcript else None, outgoing=0))
        if transcript:
            self.store.transcript(chat, id, transcript, 'done')
        self.store.db.commit()

    def test_existing_archive_defaults_to_no_model_access_and_selection_persists(self):
        self.message(11, 1, self.now.timestamp() - 60)
        self.assertEqual(self.store.tools('list_chats', {})['total_chats'], 0)
        self.assertEqual(self.store.tools('read_messages', {'chat_id': 11})['messages'], [])
        self.store.set_chat_allowed(11, True)
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.allowed_chats(), (11,))
        self.assertEqual(self.store.tools('list_chats', {})['total_chats'], 1)

    def test_folder_exclusion_overrides_allowlist_in_every_prefetch(self):
        for chat in (11, 22):
            self.store.set_chat_allowed(chat, True)
            self.message(chat, 1, self.now.timestamp() - 60)
        import time
        self.store.set_meta('telegram_folders', json.dumps({'updated': time.time(),
            'folders': [{'title': 'Private', 'chat_ids': [22]}]}))
        question = 'найди «protocol» за 90 дней, исключи папку Private'
        scope = resolve_scope(self.store, question, 99)
        self.assertEqual(scope['allowed'], (11,))
        for result in (period_bundle(self.store, question, scope, self.now),
                       prefetch(self.store, question, 99, scope, self.now)):
            self.assertEqual({m['chat_id'] for m in result['messages']}, {11})
        self.assertEqual([c['id'] for c in activity_map(self.store, scope, days=365)['chats']], [11])

    def test_full_period_is_retained_by_bundle_search_and_tool_continuation(self):
        self.store.set_chat_allowed(11, True)
        for id, days in enumerate((1, 40, 80, 99, 365, 3999), 1):
            self.message(11, id, self.now.timestamp() - days * 86400)
        scope = resolve_scope(self.store, '', 99)
        for question, expected in [('за 30 дней', 1), ('за 90 дней', 3),
                                   ('за 100 дней', 4), ('за 20 недель', 4),
                                   ('за 4000 дней', 6)]:
            with self.subTest(question=question):
                bundle = period_bundle(self.store, question, scope, self.now)
                self.assertEqual(bundle['total_messages'], expected)
                found = prefetch(self.store, 'найди «protocol» ' + question, 99, scope, self.now)
                self.assertEqual(found['total_matches'], expected)
                self.assertEqual((found['since'], found['until']), (bundle['since'], bundle['until']))
                continued = self.store.tools('read_messages', {'chat_id': 11,
                    'since': bundle['since'], 'until': bundle['until']})
                self.assertEqual(continued['total_matches'], expected)
        with patch('tg_assistant.store.time.time', return_value=self.now.timestamp()):
            self.assertEqual(self.store.tools('read_messages', {'chat_id': 11, 'days': 4000})['total_matches'], 6)

    def test_midnight_is_exclusive_for_yesterday_and_timezone_controls_all_outputs(self):
        self.store.set_chat_allowed(11, True)
        # Moscow midnight is 21:00 UTC, Tokyo midnight is 15:00 UTC.
        now = datetime(2026, 10, 10, 22, tzinfo=timezone.utc)
        for id, hour in enumerate((20, 21), 1):
            self.message(11, id, datetime(2026, 10, 10, hour, tzinfo=timezone.utc).timestamp())
        scope = resolve_scope(self.store, '', 99)
        today = period_bundle(self.store, 'сегодня', scope, now)
        yesterday = prefetch(self.store, 'найди «protocol» вчера', 99, scope, now)
        self.assertEqual([m['id'] for m in today['messages']], [2])
        self.assertEqual([m['id'] for m in yesterday['messages']], [1])
        self.assertEqual(today['timezone'], 'Europe/Moscow')
        self.assertTrue(today['messages'][0]['date'].endswith('+03:00'))
        with patch.dict(os.environ, {'TG_TIMEZONE': 'Asia/Tokyo'}):
            tokyo = period_bundle(self.store, 'сегодня', scope, now)
            self.assertEqual([m['id'] for m in tokyo['messages']], [1, 2])
            self.assertTrue(activity_map(self.store, scope, days=365)['chats'][0]['last'].endswith('+09:00'))

    def test_midnight_empty_search_does_not_change_the_requested_range(self):
        self.store.set_chat_allowed(11, True)
        now = datetime(2026, 10, 10, 21, tzinfo=timezone.utc)
        result = prefetch(self.store, 'найди «protocol» сегодня', 99, now=now)
        self.assertEqual(result['since'], result['until'])
        self.assertEqual(result['messages'], [])

    def test_reminder_display_uses_timezone_but_delay_is_unchanged(self):
        with patch('tg_assistant.bot.time.time', return_value=self.now.timestamp()):
            self.assertEqual(schedule(self.store, 1, 1, 1), '16:00')
            with patch.dict(os.environ, {'TG_TIMEZONE': 'Asia/Tokyo'}):
                self.assertEqual(schedule(self.store, 2, 2, 1), '22:00')
        self.assertEqual([r[0] for r in self.store.db.execute('SELECT due FROM reminders')],
                         [self.now.timestamp() + 3600] * 2)

    def job(self, id, answer, parent=None, stamped=True):
        self.store.db.execute("INSERT INTO jobs(update_id,question,answer,status,created) VALUES(?,?,?,'done',0)",
                              (id, f'question{id}', answer))
        if parent:
            self.store.follow_up(id, parent)
        if stamped:
            self.store.record_job_access(id)
        self.store.db.commit()

    def test_permission_change_discards_old_answers_even_after_reallowing(self):
        self.store.set_chat_allowed(11, True)
        self.job(1, 'OLD_SECRET')
        self.store.follow_up(2, 1)
        self.assertIn('OLD_SECRET', json.dumps(self.store.dialog(2, required_revision=self.store.access_revision())))
        self.store.set_chat_allowed(11, False)
        self.store.set_chat_allowed(11, True)
        self.assertEqual(self.store.dialog(2, required_revision=self.store.access_revision()), [])
        self.job(2, 'CURRENT', parent=1)
        self.store.follow_up(3, 2)
        context = self.store.dialog(3, required_revision=self.store.access_revision())
        self.assertEqual([entry['answer'] for entry in context], ['CURRENT'])

    def test_unversioned_answers_and_quotes_never_enter_model_context(self):
        self.job(1, 'OLD_SECRET', stamped=False)
        self.store.follow_up(2, 1)
        self.assertEqual(self.store.dialog(2, required_revision=self.store.access_revision()), [])
        self.store.continue_dialog(3, {'message_id': 999, 'text': 'QUOTED_SECRET'})
        self.assertEqual(self.store.dialog(3, required_revision=self.store.access_revision()), [])

    def test_more_button_cannot_reuse_an_answer_from_old_permissions(self):
        self.job(1, 'OLD_SECRET')
        self.store.set_chat_allowed(11, True)
        toasts = []
        bot = SimpleNamespace(toast=lambda id, text='': toasts.append(text))
        query = {'id': 'q', 'from': {'id': 7}, 'data': 'more:1',
                 'message': {'message_id': 10, 'chat': {'id': 7}}}
        button(bot, self.store, None, 2, query, 7)
        self.assertIn('Задай вопрос заново', toasts[0])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)

