"""Real bot loop with synthetic Telegram updates, archive and mocked model HTTP."""
from concurrent.futures import Future
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tg_assistant import approval, bot, chat_settings, credentials, dates, digests
from tg_assistant.store import Store
from test_picker_integration import InlinePool, ScriptedBot


class PendingPool(InlinePool):
    """Keep the scheduled worker busy while Telegram handles /digests off."""
    def submit(self, function, *args):
        self.calls.append(function)
        # Advance the synthetic worker to its accepted network boundary, then
        # pause the Future to model an in-flight response without any HTTP.
        store = Store(args[0])
        try:
            run = digests._valid_run(store, args[2])
            digests._prepare(store, run)
            seq = store.db.execute('SELECT seq FROM digest_batches ORDER BY seq LIMIT 1').fetchone()[0]
            digests._reserve(store, args[2], seq, args[2] + 10)
        finally:
            store.db.close()
        self.future = Future()
        return self.future


class DigestDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.store = Store(self.directory / 'messages.sqlite3')
        self.addCleanup(self.store.db.close)
        self.slot = datetime(2026, 10, 13, 21, tzinfo=ZoneInfo('Europe/Moscow')).timestamp()
        self.clock = self.slot - 3600
        self.chats = (-1001111, -1002222, -1003333)
        for chat in self.chats:
            self.store.chat(chat, f'Synthetic {chat}', 'group', None, True)
            self.store.set_chat_allowed(chat, True)
        self.store.require_selected_storage(999)
        self.topic = chat_settings.list_topics(self.store)[0]['id']
        self.other_topic = chat_settings.list_topics(self.store)[2]['id']
        chat_settings.update_topic(self.store, self.topic, prompt='SYNTHETIC_AGENCY_PROMPT')
        chat_settings.set_topic_chats(self.store, self.topic, self.chats[:2])
        chat_settings.set_topic_chats(self.store, self.other_topic, self.chats[1:2])
        # Second topic is not work-authorized; third work chat has no topic.
        chat_settings.set_auto_chats(self.store, [self.chats[0], self.chats[2]])
        self.store.db.execute('UPDATE chats SET complete=1,last_sync=?', (self.slot + 5,))
        self.store.db.commit()
        self.zone = patch.dict(os.environ, {'TG_TIMEZONE': 'Europe/Moscow'})
        self.zone.start(); self.addCleanup(self.zone.stop)
        self.message(self.chats[0], 1, 'PROJECT_SELECTED')
        self.message(self.chats[0], 2, 'VACANCY_SELECTED')
        self.message(self.chats[1], 1, 'NON_WORK_FORBIDDEN')
        self.message(self.chats[2], 1, 'NO_TOPIC_FORBIDDEN')

    def message(self, chat, id, text, date=None):
        self.store.save(dict(chat_id=chat, id=id, date=date or self.slot - 60,
                             edit_date=None, sender_id=17, text=text, reply_to=None,
                             media=None, outgoing=0, forwarded=0, forward_chat_id=None))
        self.store.db.commit()

    def after_nine(self, fake):
        self.clock = self.slot + 10
        return fake.text('/digests')

    def response(self, body, key):
        fragments = json.loads(json.loads(body)['messages'][1]['content'])['fragments']
        references = {fragment['text']: fragment['source_id'] for fragment in fragments}
        project = dict(category='project', title='SYNTHETIC_PROJECT', detail='Проект разработки сайта.',
                       source_ids=[references['PROJECT_SELECTED']])
        vacancy = dict(category='vacancy', title='SYNTHETIC_VACANCY', detail='Вакансия разработчика.',
                       source_ids=[references['VACANCY_SELECTED']])
        for item in (project, vacancy):
            item.update(contacts=[], risk_signals=[], opportunity=dict(
                decision='clarify', reason='Уточнить условия.', evidence=dict(
                    source_id=item['source_ids'][0], company='', position='', offer='',
                    stages='', application='', agency='')))
        return json.dumps({'items': [project, dict(project), vacancy]}), {}

    def run_bot(self, script, *, pool=None, response=None):
        fake = ScriptedBot(script)
        pool = pool or InlinePool()
        payload = {'bot': fake.config, 'zai': {'api_key': 'synthetic-key'}}
        original_open = Path.open
        def open_file(path, *args, **kwargs):
            return lock if path == self.directory / 'bot.lock' else original_open(path, *args, **kwargs)
        with (self.directory / 'bot.lock').open('w') as lock, \
                patch.object(Path, 'open', open_file), credentials.using(payload), \
                patch.dict(os.environ, {'TG_ANALYSIS_BACKEND': 'glm_approved'}), \
                patch.object(bot, 'data_dir', return_value=self.directory), \
                patch.object(bot, 'Store', return_value=self.store), \
                patch.object(bot, 'Bot', return_value=fake), \
                patch.object(bot, 'ThreadPoolExecutor', return_value=pool), \
                patch.object(bot.time, 'time', side_effect=lambda: self.clock), \
                patch.object(approval, 'period', side_effect=lambda question: dates.period(
                    question, now=datetime.fromtimestamp(self.clock, ZoneInfo('Europe/Moscow')))), \
                patch.object(bot.time, 'sleep', side_effect=AssertionError('Unexpected bot retry')), \
                patch.object(bot.log, 'warning') as warning, \
                patch.object(digests.glm_api, 'send', side_effect=response or self.response) as send:
            with self.assertRaises(KeyboardInterrupt):
                bot.main()
            warning.assert_not_called()
        return fake, pool, send

    def test_review_does_not_activate_or_send_until_owner_clicks(self):
        fake, pool, send = self.run_bot([lambda b: b.text('/digests on')])
        self.assertIsNone(digests.active_grant(self.store))
        self.assertEqual(pool.calls, [])
        send.assert_not_called()
        review = '\n'.join(message['text'] for message in fake.sent)
        self.assertIn('SYNTHETIC_AGENCY_PROMPT', review)
        self.assertIn('21:00', review)
        self.assertNotIn('NON_WORK_FORBIDDEN', review)
        self.assertTrue(any('Включить вечерние сводки' == button['text']
                            for row in fake.messages[fake.menu_id]['keyboard']['inline_keyboard']
                            for button in row))

    def test_real_scheduler_scopes_full_day_and_delivers_separate_lists(self):
        for id in range(3, 43):
            self.message(self.chats[0], id, f'DAY_MESSAGE_{id}', self.slot - 86000 + id)
        self.message(self.chats[0], 50, 'BEFORE_WINDOW', self.slot - 86401)
        self.message(self.chats[0], 51, 'AFTER_WINDOW', self.slot)
        fake, pool, send = self.run_bot([
            lambda b: b.text('/digests on'),
            lambda b: b.click('Включить вечерние сводки'),
            self.after_nine,
            lambda b: b.text('/digests'),
        ])
        send.assert_called_once()
        self.assertEqual(pool.calls, [digests.execute])
        body = send.call_args.args[0].decode()
        for id in range(3, 43):
            self.assertIn(f'DAY_MESSAGE_{id}', body)
        for forbidden in ('NON_WORK_FORBIDDEN', 'NO_TOPIC_FORBIDDEN', 'BEFORE_WINDOW', 'AFTER_WINDOW'):
            self.assertNotIn(forbidden, body)
        reports = [message['text'] for message in fake.sent if 'SYNTHETIC_PROJECT' in message['text']]
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertIn('\nПроекты и заказы\n', report)
        self.assertIn('\nВакансии\n', report)
        self.assertIn('SYNTHETIC_VACANCY', report)
        self.assertEqual(report.count('SYNTHETIC_PROJECT'), 1)
        self.assertIn('https://t.me/c/1111/1', report)
        self.assertIn('https://t.me/c/1111/2', report)
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'delivered')
        grant = digests.active_grant(self.store)
        self.assertEqual([topic['id'] for topic in grant['topics']], [self.topic])
        self.assertEqual(grant['timezone'], 'Europe/Moscow')

    def test_off_is_dispatched_while_worker_is_busy(self):
        pool = PendingPool()
        def disable_busy(fake):
            self.assertTrue(self.store.settings_busy())
            self.assertFalse(pool.future.done())
            return fake.text('/digests off')
        fake, pool, send = self.run_bot([
            lambda b: b.text('/digests on'),
            lambda b: b.click('Включить вечерние сводки'),
            self.after_nine,
            disable_busy,
        ], pool=pool)
        self.assertEqual(pool.calls, [digests.execute])
        send.assert_not_called()
        self.assertIsNone(digests.active_grant(self.store))
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'cancelled')
        self.assertTrue(any('Вечерние сводки отключены' in message['text'] for message in fake.sent))

    def test_manual_question_still_needs_its_own_preview_and_approval(self):
        # The manual end is frozen at the command time (20:00); these fixtures
        # were otherwise dated 20:59 for the scheduled 21:00 run.
        self.store.db.execute('UPDATE messages SET date=?',(self.clock-60,));self.store.db.commit()
        fake, pool, send = self.run_bot([
            lambda b: b.text('/digests on'),
            lambda b: b.click('Включить вечерние сводки'),
            lambda b: b.text('/ask Сводка за сутки'),
            lambda b: b.click('Отправить в GLM'),
        ], response=lambda *args: ('SYNTHETIC_MANUAL_ANALYSIS', {}))
        send.assert_called_once()
        self.assertEqual(len(pool.calls), 1)
        self.assertNotEqual(pool.calls[0], digests.execute)
        self.assertTrue(any(message['text'].startswith('Предпросмотр') for message in fake.sent))
        self.assertTrue(any('SYNTHETIC_MANUAL_ANALYSIS' in message['text'] for message in fake.sent))
        self.assertEqual(self.store.db.execute('SELECT state FROM approval_packets').fetchone()[0], 'sent')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM digest_runs').fetchone()[0], 0)
