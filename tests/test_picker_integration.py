"""Real bot dispatcher with synthetic updates, temporary storage and mocked network."""
from concurrent.futures import Future
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tg_assistant import approval, bot, chat_settings, credentials
from tg_assistant.store import Store


class ScriptedBot:
    def __init__(self, script):
        self.config = {'token': 'synthetic', 'owner_id': 7, 'bot_id': 999}
        self.script = iter(script)
        self.sent = []
        self.messages = {}
        self.menu_id = None
        self.input_id = None
        self.last_id = 100
        self.update_id = 0

    def send(self, text, **kwargs):
        self.last_id += 1
        record = dict(text=text, **kwargs)
        self.sent.append(record)
        self.messages[self.last_id] = record
        keyboard = kwargs.get('keyboard') or {}
        if 'inline_keyboard' in keyboard:
            self.menu_id = self.last_id
        if keyboard.get('force_reply'):
            self.input_id = self.last_id
        return {'message_id': self.last_id}

    def toast(self, query_id, text=''):
        pass

    def edit(self, message_id, text, keyboard=None):
        self.messages[message_id]['text'] = text
        self.messages[message_id]['keyboard'] = keyboard or {'inline_keyboard':[]}

    def call(self, method, **payload):
        if method == 'getMe':
            return {'id': 999}
        if method == 'getWebhookInfo':
            return {}
        if method in ('setMyCommands', 'answerCallbackQuery'):
            return True
        if method == 'editMessageText':
            record = self.messages[payload['message_id']]
            record['text'] = payload['text']
            record['keyboard'] = payload.get('reply_markup') or {'inline_keyboard':[]}
            return True
        if method == 'getUpdates':
            try:
                step = next(self.script)
            except StopIteration:
                raise KeyboardInterrupt()
            self.update_id += 1
            return [dict(update_id=self.update_id, **step(self))]
        raise AssertionError(method)

    def text(self, text, *, reply=None, owner=7):
        message = {'message_id': 10000 + self.update_id, 'text': text,
                   'from': {'id': owner}, 'chat': {'id': owner, 'type': 'private'}}
        if reply is not None:
            message['reply_to_message'] = {'message_id': reply}
        return {'message': message}

    def click(self, label):
        button = next(item for row in self.messages[self.menu_id]['keyboard']['inline_keyboard']
                      for item in row if item['text'] == label)
        return {'callback_query': {'id': str(self.update_id), 'from': {'id': 7},
                                  'data': button['callback_data'],
                                  'message': {'message_id': self.menu_id, 'from': {'id': 999},
                                              'chat': {'id': 7, 'type': 'private'}}}}


class InlinePool:
    def __init__(self):
        self.calls = []

    def submit(self, function, *args):
        self.calls.append(function)
        future = Future()
        try:
            future.set_result(function(*args))
        except Exception as error:
            future.set_exception(error)
        return future


class PickerDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.store = Store(self.directory / 'messages.sqlite3')
        for chat_id in (10, 20):
            self.store.chat(chat_id, f'Synthetic {chat_id}', 'group', None, False)
            self.store.set_chat_allowed(chat_id, True)
        self.store.require_selected_storage(999)
        for chat_id in (10, 20):
            self.store.save(dict(chat_id=chat_id, id=1, date=time.time() - 5,
                                 edit_date=None, sender_id=17, text=f'ONLY_{chat_id}',
                                 reply_to=None, media=None, outgoing=0))
        self.store.db.commit()
        self.topic = chat_settings.create_topic(self.store, 'Своя тема', 'Только конкретные исследования.')
        chat_settings.set_topic_chats(self.store, self.topic, [10])

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def run_bot(self, script, *, pool=None):
        fake = ScriptedBot(script)
        pool = pool or InlinePool()
        payload = {'bot': fake.config, 'zai': {'api_key': 'synthetic-key'}}
        original_open = Path.open
        def open_file(path, *args, **kwargs):
            return lock if path == self.directory / 'bot.lock' else original_open(path, *args, **kwargs)
        def respond(body,key):
            fragments=json.loads(json.loads(body)['messages'][1]['content'])['fragments']
            return json.dumps({'items':[{'category':'useful','title':'SYNTHETIC_ANALYSIS',
                'detail':'Synthetic fact','source_ids':[fragments[0]['source_id']]}]}),{}
        with (self.directory / 'bot.lock').open('w') as lock, \
                patch.object(Path, 'open', open_file), credentials.using(payload), \
                patch.dict(os.environ, {'TG_ANALYSIS_BACKEND': 'glm_approved'}), \
                patch.object(bot, 'data_dir', return_value=self.directory), \
                patch.object(bot, 'Store', return_value=self.store), \
                patch.object(bot, 'Bot', return_value=fake), \
                patch.object(bot, 'ThreadPoolExecutor', return_value=pool), \
                patch.object(bot.time, 'sleep', side_effect=AssertionError('Unexpected bot retry')), \
                patch.object(bot.log, 'warning') as warning, \
                patch.object(approval.glm_api, 'send', side_effect=respond) as send:
            with self.assertRaises(KeyboardInterrupt):
                bot.main()
            warning.assert_not_called()
        return fake, pool, send

    def test_first_start_opens_chat_selection_and_keeps_storage_opt_in(self):
        chat_settings.set_topic_chats(self.store, self.topic, [])
        def choose_topic(bot):
            self.assertIn('Сначала выберите тему', bot.messages[bot.menu_id]['text'])
            return bot.click('Бизнес')
        fake, _, send = self.run_bot([lambda b: b.text('/start'), choose_topic])
        menu = fake.messages[fake.menu_id]
        self.assertEqual(menu['keyboard']['inline_keyboard'][0][0]['text'], 'Поиск')
        self.assertEqual(chat_settings.topic_chat_ids(self.store, self.topic), ())
        send.assert_not_called()

    def test_returning_start_shows_only_ready_topics_before_sending(self):
        fake, _, send = self.run_bot([lambda b: b.text('/start')])
        menu = fake.messages[fake.menu_id]
        self.assertIn('Z.ai', menu['text'])
        self.assertEqual([row[0]['text'] for row in menu['keyboard']['inline_keyboard']],
                         ['Своя тема', 'Отмена'])
        send.assert_not_called()

    def test_topic_card_runs_summary_once_without_preview_and_delivers(self):
        fake, pool, send = self.run_bot([
            lambda b: b.text('/topics'),
            lambda b: b.click('Своя тема'),
            lambda b: b.click('Сводка за сутки'),
            lambda b: {},
        ])
        self.assertEqual(len(pool.calls), 1)
        send.assert_called_once()
        body = send.call_args.args[0].decode()
        self.assertIn('Только конкретные исследования.', body)
        self.assertIn('ONLY_10', body)
        self.assertNotIn('ONLY_20', body)
        self.assertTrue(any('SYNTHETIC_ANALYSIS' in m['text'] for m in fake.sent))
        self.assertFalse(any(m['text'].startswith('Предпросмотр') for m in fake.sent))
        self.assertTrue(any('✅ Сводка готова' in m['text'] and 'частей: 1 из 1' in m['text']
                            for m in fake.messages.values()))
        packet = self.store.db.execute('SELECT state,body,preview_delivered,authorization_mode FROM approval_packets').fetchone()
        self.assertEqual(packet['state'], 'sent')
        self.assertEqual((packet['preview_delivered'],packet['authorization_mode']),(0,'direct'))
        self.assertEqual(json.loads(packet['body'])['requests'], [body])
        self.assertGreater(float(self.store.meta('bot_menu_updated')), 0)

    def test_named_summary_uses_topic_and_unknown_name_never_expands_scope(self):
        fake, pool, send = self.run_bot([
            lambda b: b.text('/summary Своя тема'),
            lambda b: b.text('/summary Неизвестная'),
        ])
        send.assert_called_once()
        self.assertEqual(pool.calls, [approval.execute_direct_topic])
        self.assertTrue(any('Тема не найдена' in m['text'] for m in fake.sent))
        packets = self.store.db.execute('SELECT body FROM approval_packets').fetchall()
        self.assertEqual(len(packets), 1)
        self.assertIn('ONLY_10', packets[0][0])
        self.assertNotIn('ONLY_20', packets[0][0])

    def test_explicit_topic_period_is_frozen_and_does_not_include_other_chats(self):
        fake,pool,send=self.run_bot([lambda b:b.text('/summary Своя тема за 48 часов'),lambda b:{}])
        since,until=self.store.db.execute('SELECT since,until FROM analysis_job_topics').fetchone()
        self.assertEqual(until-since,48*3600)
        manifest=json.loads(self.store.db.execute('SELECT body FROM approval_packets').fetchone()[0])
        self.assertEqual(manifest['coverage']['since'],since)
        self.assertEqual(manifest['coverage']['until'],until)
        self.assertEqual(self.store.meta('retention_hours'),'72')
        self.assertTrue(all(s['chat_id']==10 for s in manifest['sources']))
        send.assert_called_once()

    def test_exact_topic_name_wins_over_period_suffix_and_invalid_tail_rejected(self):
        special=chat_settings.create_topic(self.store,'Бизнес за 48 часов','Synthetic prompt')
        topic,suffix=bot.summary_target(self.store,'Бизнес за 48 часов')
        self.assertEqual((topic['id'],suffix),(special,''))
        fake,pool,send=self.run_bot([lambda b:b.text('/summary Своя тема всё подряд')])
        self.assertTrue(any('Укажите период' in m['text'] for m in fake.sent))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM analysis_job_topics').fetchone()[0],0)
        send.assert_not_called()

    def test_empty_topic_period_returns_local_notice_without_approval(self):
        self.store.db.execute('DELETE FROM messages');self.store.db.commit()
        fake,pool,send=self.run_bot([lambda b:b.text('/summary Своя тема'),lambda b:{}])
        self.assertTrue(any('нет' in m['text'].casefold() and 'текст' in m['text'].casefold() for m in fake.sent))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0],0)
        self.assertFalse(any('Отправить в GLM' in str(m.get('keyboard')) for m in fake.sent))
        send.assert_not_called()

    def test_only_excluded_topic_text_returns_local_notice_without_approval(self):
        self.store.db.execute('UPDATE messages SET forwarded=1,forward_chat_id=NULL');self.store.db.commit()
        fake,pool,send=self.run_bot([lambda b:b.text('/summary Своя тема'),lambda b:{}])
        self.assertTrue(any('нет' in m['text'].casefold() and 'текст' in m['text'].casefold() for m in fake.sent))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0],0)
        send.assert_not_called()

    def test_cancel_running_summary_cannot_persist_or_deliver_returning_answer(self):
        class PendingPool(InlinePool):
            def submit(inner,function,path,key,job_id,owner,bot_id,progress):
                inner.calls.append(function)
                self.store.db.execute("UPDATE jobs SET status='running' WHERE update_id=?",(job_id,));self.store.db.commit()
                inner.future=Future()
                return inner.future
        pool=PendingPool()
        def finish_cancelled(_):
            pool.future.set_result(('CANCELLED_PRIVATE_RESULT',{}))
            return {}
        fake,pool,send=self.run_bot([
            lambda b:b.text('/summary Своя тема'),lambda b:b.click('Отменить сводку'),finish_cancelled,
        ],pool=pool)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0],0)
        job=self.store.db.execute('SELECT status,answer FROM jobs WHERE question IS NOT NULL').fetchone()
        self.assertEqual(tuple(job),('done',None))
        self.assertFalse(any('CANCELLED_PRIVATE_RESULT' in m['text'] for m in fake.sent))
        send.assert_not_called()

    def test_bare_summary_chooses_topic_before_any_dispatch(self):
        def choose(b):
            self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0],0)
            return b.click('Своя тема')
        fake,pool,send=self.run_bot([lambda b:b.text('/summary'),choose,lambda b:{}])
        send.assert_called_once()
        self.assertTrue(any('Выберите тему для сводки' in m['text'] for m in fake.sent))
        self.assertFalse(any(m['text'].startswith('Предпросмотр') for m in fake.sent))

    def test_large_summary_never_delivers_source_text_or_approval_keyboard(self):
        for ident in range(2,72):
            self.store.save(dict(chat_id=10,id=ident,date=time.time()-5,edit_date=None,sender_id=17,
                text='PRIVATE_SOURCE_TEXT_'+str(ident)+' synthetic '*70,reply_to=None,media=None,outgoing=0,forwarded=0))
        self.store.db.commit()
        fake,pool,send=self.run_bot([lambda b:b.text('/summary Своя тема'),lambda b:{}])
        self.assertGreater(send.call_count,1)
        self.assertLess(len(fake.sent),8)
        self.assertFalse(any('PRIVATE_SOURCE_TEXT_' in m['text'] or m['text'].startswith('Предпросмотр') for m in fake.sent))
        self.assertFalse(any('Отправить в GLM' in str(m.get('keyboard')) for m in fake.sent))
        self.assertTrue(any('71 из 71' in m['text'] for m in fake.sent))

    def test_other_user_cannot_queue_a_direct_summary(self):
        fake,pool,send=self.run_bot([lambda b:b.text('/summary Своя тема',owner=8)])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM analysis_job_topics').fetchone()[0],0)
        send.assert_not_called()

    def test_progress_keeps_cancel_keyboard_until_finished(self):
        real_bot=bot.Bot({'token':'synthetic','owner_id':7,'bot_id':999})
        status=bot.StatusMessages(real_bot)
        with patch.object(real_bot,'call',return_value={'message_id':100}) as api:
            status.summary_queued(42,'Synthetic',0)
            status.start(42);status.refresh(42)
            self.assertEqual(api.call_args.args[0],'editMessageText')
            self.assertEqual(api.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]['callback_data'],'cancel_summary:42')
            status.finish(42,True)
            self.assertEqual(api.call_args.kwargs['reply_markup'],{'inline_keyboard':[]})

    def test_topic_first_search_and_save_without_ai_or_permission_expansion(self):
        fake, pool, send = self.run_bot([
            lambda b: b.text('/chats'),
            lambda b: b.click('Своя тема'),
            lambda b: b.click('Поиск'),
            lambda b: b.text('Synthetic 20', reply=b.input_id),
            lambda b: b.click('☐ Synthetic 20 · группа · 20'),
            lambda b: b.click('Сохранить'),
            lambda b: b.click('Применить'),
        ])
        self.assertEqual(chat_settings.topic_chat_ids(self.store, self.topic), (10, 20))
        self.assertEqual(self.store.allowed_chats(), (10, 20))
        self.assertEqual(chat_settings.auto_chat_ids(self.store), ())
        self.assertIn('Тема «Своя тема»: сохранено чатов — 2', fake.messages[fake.menu_id]['text'])
        send.assert_not_called()
        self.assertEqual(pool.calls, [])

    def test_reply_to_cancelled_search_is_never_an_ai_question(self):
        fake, pool, send = self.run_bot([
            lambda b: b.text('/chats'), lambda b: b.click('Все чаты · хранение'),
            lambda b: b.click('Поиск'),
            lambda b: b.text('/cancel'),
            lambda b: b.text('PRIVATE_FORM_TEXT', reply=b.input_id),
            lambda b: b.text('/topics', owner=8),
        ])
        send.assert_not_called()
        self.assertEqual(pool.calls, [])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs WHERE question IS NOT NULL').fetchone()[0], 0)
        self.assertTrue(any('устарел' in m['text'] for m in fake.sent))

    def test_topic_search_finds_unallowed_chat_and_explicitly_grants_on_apply(self):
        self.store.chat(30, 'Synthetic DAO', 'group', None, False)
        def select_search_result(b):
            self.assertIn('Поиск: Synthetic DAO', b.messages[b.menu_id]['text'])
            self.assertGreater(b.menu_id, b.input_id)
            return b.click('☐ Synthetic DAO · группа · 30 · новое хранение')
        def review_without_mutation(b):
            self.assertEqual(self.store.allowed_chats(), (10, 20))
            return b.click('Разрешить хранение и добавить в тему')
        fake, pool, send = self.run_bot([
            lambda b: b.text('/chats'),
            lambda b: b.click('Своя тема'),
            lambda b: b.click('Поиск'),
            lambda b: b.text('Synthetic DAO', reply=b.input_id),
            select_search_result,
            lambda b: b.click('Сохранить'),
            review_without_mutation,
        ])
        self.assertEqual(self.store.allowed_chats(), (10, 20, 30))
        self.assertEqual(chat_settings.topic_chat_ids(self.store, self.topic), (10, 30))
        self.assertEqual(chat_settings.auto_chat_ids(self.store), ())
        send.assert_not_called()
        self.assertEqual(pool.calls, [])

    def test_known_form_reply_remains_consumed_after_bot_restart(self):
        fake, _, _ = self.run_bot([lambda b: b.text('/chats'), lambda b: b.click('Все чаты · хранение'), lambda b: b.click('Поиск')])
        input_id = fake.input_id
        row = self.store.db.execute('SELECT nonce,state FROM picker_sessions').fetchone()
        state = json.loads(row['state']); state['expires'] = 0
        self.store.db.execute('UPDATE picker_sessions SET expires=0,state=? WHERE nonce=?',
                              (json.dumps(state), row['nonce']))
        self.store.db.commit()
        _, pool, send = self.run_bot([lambda b: b.text('STALE_PROMPT_AFTER_RESTART', reply=input_id)])
        send.assert_not_called()
        self.assertEqual(pool.calls, [])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs WHERE question IS NOT NULL').fetchone()[0], 0)

    def test_deny_command_replied_to_input_still_revokes_access(self):
        fake, pool, send = self.run_bot([
            lambda b: b.text('/chats'), lambda b: b.click('Все чаты · хранение'),
            lambda b: b.click('Поиск'),
            lambda b: b.text('/deny 10', reply=b.input_id),
        ])
        send.assert_not_called()
        self.assertEqual(pool.calls, [])
        self.assertNotIn(10, self.store.allowed_chats())
        self.assertEqual(chat_settings.topic_chat_ids(self.store, self.topic), ())
        self.assertTrue(any('Чат 10 запрещён' in m['text'] for m in fake.sent))
