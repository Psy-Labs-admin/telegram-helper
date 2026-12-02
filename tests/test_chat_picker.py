import json
import unittest
from unittest.mock import patch

from tg_assistant import chat_picker as ui, chat_settings as settings
from tg_assistant.store import Store

OWNER, BOT = 42, 99


class FakeBot:
    def __init__(self):
        self.config = {'owner_id': OWNER, 'bot_id': BOT}
        self.calls = []
        self.last_id = 100
        self.menu_id = None
        self.text = ''
        self.keyboard = {}

    def send(self, text, formatted=False, keyboard=None, reply_to=None):
        self.last_id += 1
        self.calls.append(('send', text, keyboard))
        if keyboard and 'inline_keyboard' in keyboard:
            self.menu_id = self.last_id
            self.text, self.keyboard = text, keyboard
        return {'message_id': self.last_id}

    def call(self, method, **payload):
        self.calls.append((method, payload))
        if method == 'editMessageText':
            self.text, self.keyboard = payload['text'], payload['reply_markup']
        return True

    def toast(self, query_id, text=''):
        self.calls.append(('toast', text))


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.bot = FakeBot()
        self.store.set_meta('collector_bot_id', BOT)
        self.store.db.executemany('INSERT INTO chats(id,title,kind) VALUES(?,?,?)',
            [(i, f'Чат {i:02}', 'group') for i in range(1, 23)] +
            [(30, 'Ёлка %_SQL', 'channel'), (31, 'Ёлка %_SQL', 'private'),
             (BOT, 'Бот', 'private'), (777000, 'Telegram', 'private')])
        self.store.db.commit()

    def tearDown(self):
        self.store.db.close()

    def message(self, text=None, reply=None, **overrides):
        m = {'from': {'id': OWNER}, 'chat': {'id': OWNER, 'type': 'private'}, 'message_id': 5}
        if text is not None:
            m['text'] = text
        if reply is not None:
            m['reply_to_message'] = {'message_id': reply}
        m.update(overrides)
        return ui.handle_message(self.bot, self.store, m, OWNER, BOT)

    def storage(self, text='/chats'):
        self.message(text)
        self.callback('storage')

    def data(self, action, index=None):
        for row in self.bot.keyboard['inline_keyboard']:
            for b in row:
                parts = b['callback_data'].split(':')
                if parts[3] == action and (index is None or parts[4:] == [str(index)]):
                    return b['callback_data']
        self.fail('Missing button ' + action)

    def callback(self, action=None, index=None, data=None, **overrides):
        q = {'id': 'query', 'from': {'id': OWNER}, 'data': data or self.data(action, index),
             'message': {'message_id': self.bot.menu_id, 'from': {'id': BOT},
                         'chat': {'id': OWNER, 'type': 'private'}}}
        q.update(overrides)
        return ui.handle_callback(self.bot, self.store, q, OWNER, BOT)

    def state(self):
        return json.loads(self.store.db.execute('SELECT state FROM picker_sessions').fetchone()[0])

    def apply(self):
        self.callback('review')
        self.callback('apply')

    def toggle_chat(self, chat_id):
        self.callback('toggle', self.state()['choices'].index(chat_id))

    def test_type_filter_keeps_draft_and_combines_with_search(self):
        self.storage()
        self.toggle_chat(1)
        self.callback('next')
        self.callback('kind')
        self.assertEqual(self.state()['page'], 0)
        self.assertEqual(self.state()['draft'], [1])
        self.assertEqual(self.state()['chat_type'], 'communities')
        self.callback('search')
        reply_id = self.bot.last_id
        self.message('Ёлка', reply=reply_id)
        self.assertEqual(self.state()['choices'], [30])
        self.toggle_chat(30)
        self.callback('kind')
        self.assertEqual(self.state()['choices'], [31])
        self.assertEqual(set(self.state()['draft']), {1, 30})
        self.callback('all')
        self.callback('review')
        self.assertIn('Добавить (3)', self.bot.text)
        self.callback('apply')
        self.assertEqual(self.store.allowed_chats(), (1, 30, 31))

    def visible_chat_labels(self):
        return [button['text'] for row in self.bot.keyboard['inline_keyboard'] for button in row
                if ':toggle:' in button['callback_data']]

    def test_old_session_defaults_to_all_chat_types(self):
        self.storage()
        self.assertNotIn('chat_type', self.state())
        self.callback('search')
        self.message('Ёлка', reply=self.bot.last_id)
        self.assertEqual(self.state()['choices'], [30, 31])
        self.callback('kind')
        self.assertEqual(self.state()['choices'], [30])

    def test_topic_first_preserves_storage_auto_and_other_topics(self):
        self.store.set_allowed_chats([1, 2, 3])
        settings.ensure_schema(self.store)
        self.store.db.commit()
        first, second = settings.list_topics(self.store)[:2]
        settings.set_topic_chats(self.store, first['id'], [1])
        settings.set_topic_chats(self.store, second['id'], [2])
        settings.set_auto_chats(self.store, [1])
        self.message('/chats')
        self.assertEqual(self.state()['screen'], 'choose_topic')
        self.assertIn('Сначала выберите тему', self.bot.text)
        self.callback('topic', 0)
        self.assertEqual(self.state()['screen'], 'picker')
        self.assertEqual(self.state()['draft'], [1])
        self.assertIn(30, self.state()['choices'])  # Metadata also includes unallowed chats.
        self.assertIn('Чаты темы: Агентство', self.bot.text)
        self.toggle_chat(1)
        self.toggle_chat(2)
        self.callback('review')
        self.assertIn('Тема: Агентство', self.bot.text)
        self.assertNotIn('очистит', self.bot.text)
        self.assertEqual(settings.topic_chat_ids(self.store, first['id']), (1,))
        self.callback('apply')
        self.assertIn('Тема «Агентство»: сохранено чатов — 1', self.bot.text)
        self.assertEqual(settings.topic_chat_ids(self.store, first['id']), (2,))
        self.assertEqual(settings.topic_chat_ids(self.store, second['id']), (2,))
        self.assertEqual(self.store.allowed_chats(), (1, 2, 3))
        self.assertEqual(settings.auto_chat_ids(self.store), (1,))

    def test_topic_first_search_and_custom_topics(self):
        self.store.set_allowed_chats([1, 30])
        settings.ensure_schema(self.store)
        self.store.db.commit()
        topic_id = settings.create_topic(self.store, 'Исследования')
        self.message('/chats елка')
        self.assertIn('Поиск после выбора: елка', self.bot.text)
        self.callback('topic', self.state()['choices'].index(topic_id))
        self.assertEqual(self.state()['choices'], [30, 31])
        self.assertIn('Чаты темы: Исследования', self.bot.text)
        self.toggle_chat(30)
        self.apply()
        self.assertEqual(settings.topic_chat_ids(self.store, topic_id), (30,))
        self.assertEqual(self.store.allowed_chats(), (1, 30))
        self.assertEqual(settings.auto_chat_ids(self.store), ())

    def test_switch_topic_discards_draft_and_rejects_old_buttons_and_search(self):
        self.store.set_allowed_chats([1, 2])
        self.message('/chats')
        first, second = settings.list_topics(self.store)[:2]
        self.callback('topic', 0)
        self.toggle_chat(1)
        self.callback('search')
        prompt = self.bot.last_id
        old = self.data('toggle', 1)
        self.callback('choose_topic')
        self.callback('topic', 1)
        self.callback(data=old)
        self.assertEqual(self.message('Старый поиск', reply=prompt), {})
        self.assertEqual(self.state()['draft'], [])
        self.assertEqual(self.state()['search'], '')
        self.assertIn('Чаты темы: Личное', self.bot.text)
        self.toggle_chat(2)
        self.apply()
        self.assertEqual(settings.topic_chat_ids(self.store, first['id']), ())
        self.assertEqual(settings.topic_chat_ids(self.store, second['id']), (2,))

    def test_empty_topic_can_reach_storage_then_return_to_topic(self):
        self.message('/chats')
        self.callback('topic', 0)
        self.assertTrue(self.state()['choices'])
        self.assertIn('Новое хранение', self.bot.text)
        self.callback('choose_topic')
        self.callback('storage')
        selected = self.state()['choices'][0]
        self.callback('toggle', 0)
        self.apply()
        self.message('/chats')
        self.callback('topic', 0)
        self.assertIn(selected, self.state()['choices'])
        self.assertEqual(self.state()['draft'], [])

    def test_create_topic_from_chat_chooser_keeps_prompt_then_chat_flow(self):
        self.store.set_allowed_chats([1])
        self.message('/chats')
        self.callback('new')
        self.message('Новая тема', reply=self.bot.last_id)
        topic_id = self.state()['topic_id']
        self.message('Мои критерии', reply=self.bot.last_id)
        self.callback('members')
        self.assertIn('Чаты темы: Новая тема', self.bot.text)
        self.toggle_chat(1)
        self.apply()
        self.assertEqual(settings.topic_chat_ids(self.store, topic_id), (1,))
        self.assertEqual(settings.get_topic(self.store, topic_id)['prompt'], 'Мои критерии')

    def test_topic_chooser_rejects_forged_save_and_stale_selection(self):
        self.message('/chats')
        select = self.data('topic', 0)
        self.callback(data=select.rsplit(':', 2)[0] + ':apply')
        self.assertEqual(self.store.allowed_chats(), ())
        settings.create_topic(self.store, 'Ещё тема')
        self.callback(data=select)
        self.assertEqual(self.state()['screen'], 'choose_topic')

    def test_new_chat_search_is_visible_and_only_review_apply_grants_storage(self):
        self.store.chat(50, 'Synthetic DAO', 'group', None, False)
        self.store.set_allowed_chats([1])
        self.message('/chats')
        self.callback('topic', 0)
        topic_id = self.state()['topic_id']
        self.callback('search')
        old_id, old_button = self.bot.menu_id, self.data('toggle', 0)
        self.message('Synthetic DAO', reply=self.bot.last_id)
        self.assertNotEqual(self.bot.menu_id, old_id)
        self.assertEqual(self.state()['choices'], [50])
        self.assertIn('новое хранение', self.visible_chat_labels()[0])
        self.callback(data=old_button, message={'message_id': old_id, 'from': {'id': BOT},
                                              'chat': {'id': OWNER, 'type': 'private'}})
        self.assertEqual(self.state()['draft'], [])
        self.toggle_chat(50)
        self.assertEqual(self.store.allowed_chats(), (1,))
        self.callback('review')
        self.assertIn('ID 50', self.bot.text)
        self.assertIn('загрузка истории', self.bot.text)
        self.assertIn('общих запросов анализа', self.bot.text)
        self.assertEqual(self.store.allowed_chats(), (1,))
        self.callback('apply')
        self.assertEqual(self.store.allowed_chats(), (1, 50))
        self.assertEqual(settings.topic_chat_ids(self.store, topic_id), (50,))
        self.assertEqual(settings.auto_chat_ids(self.store), ())

    def test_legacy_or_changed_topic_review_cannot_grant_storage(self):
        for alteration in ('missing', 'draft', 'version'):
            with self.subTest(alteration=alteration):
                self.message('/chats')
                self.callback('topic', 0)
                self.toggle_chat(1)
                self.callback('review')
                state = self.state()
                if alteration == 'missing':
                    state.pop('topic_storage_review')
                elif alteration == 'draft':
                    state['draft'].append(2)
                else:
                    state['topic_storage_review']['version'] -= 1
                ui._save(self.store, state)
                self.callback('apply')
                self.assertEqual(self.store.allowed_chats(), ())

    def large_new_chat_review(self):
        ids = list(range(1000, 1060))
        self.store.db.executemany('INSERT INTO chats(id,title,kind) VALUES(?,?,?)',
            [(i, 'GRANTS ' + '😀' * 80, 'group') for i in ids])
        self.store.db.commit()
        self.message('/chats GRANTS')
        self.callback('topic', 0)
        for page in range((len(ids) + ui.PAGE_SIZE - 1) // ui.PAGE_SIZE):
            self.callback('all')
            if page < (len(ids) - 1) // ui.PAGE_SIZE:
                self.callback('next')
        return ids

    def test_large_storage_review_discloses_every_id_before_apply(self):
        ids = self.large_new_chat_review()
        before = len(self.bot.calls)
        self.callback('review')
        sent = [c for c in self.bot.calls[before:] if c[0] == 'send']
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(c[2] is None for c in sent[:-1]))
        for chat_id in ids:
            self.assertIn(f'ID {chat_id}', ''.join(c[1] for c in sent))
        self.assertTrue(all(len(c[1].encode('utf-16-le')) // 2 <= 4096 for c in sent))
        self.assertEqual(self.store.allowed_chats(), ())
        self.callback('apply')
        self.assertEqual(self.store.allowed_chats(), tuple(ids))

    def test_partial_review_delivery_leaves_no_grant_or_usable_apply(self):
        self.large_new_chat_review()
        original = self.bot.send
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('Synthetic send failure')
            return original(*args, **kwargs)
        with patch.object(self.bot, 'send', side_effect=fail_second):
            self.callback('review')
        state = self.state()
        self.assertNotIn('topic_storage_review', state)
        self.callback(data=f"picker:{state['nonce']}:{state['version']}:apply")
        self.assertEqual(self.store.allowed_chats(), ())
        self.assertEqual(settings.topic_chat_ids(self.store, state['topic_id']), ())

    def test_cancel_or_back_from_storage_review_does_not_grant_access(self):
        self.message('/chats')
        self.callback('topic', 0)
        self.toggle_chat(1)
        self.callback('review')
        old_apply = self.data('apply')
        self.callback('back')
        self.assertNotIn('topic_storage_review', self.state())
        self.callback(data=old_apply)
        self.callback('cancel')
        self.assertEqual(self.store.allowed_chats(), ())

    def test_direct_name_query_opens_filtered_checkboxes(self):
        self.storage('/chats ёлка')
        self.assertEqual(set(self.state()['choices']), {30, 31})
        self.assertIn('Поиск: ёлка', self.bot.text)
        self.callback('all'); self.apply()
        self.assertEqual(self.store.allowed_chats(), (30, 31))
        self.message('/workchats елка')
        self.assertEqual(set(self.state()['choices']), {30, 31})
        self.assertEqual(settings.auto_chat_ids(self.store), ())

    def test_paginated_draft_bulk_and_apply(self):
        self.storage()
        self.assertIn('Страница 1/3', self.bot.text)
        self.callback('all')
        self.assertEqual(self.store.allowed_chats(), ())
        self.callback('next')
        self.callback('all')
        self.callback('prev')
        self.callback('clear')
        selected = tuple(sorted(self.state()['draft']))
        self.assertEqual(len(selected), 8)
        self.apply()
        self.assertEqual(self.store.allowed_chats(), selected)

    def test_search_username_id_and_fuzzy_draft_safety(self):
        self.store.chat(50, 'Разработка сайтов', 'group', 'dev_team', False)
        self.store.chat(51, None, 'private', 'anna', False)
        for query, expected in (('@dev_te', [50]), ('50', [50]), ('разрабтка', [50]), ('@anna', [51])):
            with self.subTest(query=query):
                self.storage()
                self.callback('search')
                self.message(query, reply=self.bot.last_id)
                self.assertEqual(self.state()['choices'], expected)
                self.assertEqual(self.state()['draft'], [])
                self.assertEqual(self.store.allowed_chats(), ())
                if query == 'разрабтка':
                    self.assertIn('Похожие названия', self.bot.text)
                if query == '@anna':
                    self.assertIn('@anna', self.visible_chat_labels()[0])

    def test_search_is_literal_casefold_and_duplicate_labels_distinct(self):
        self.storage()
        self.callback('search')
        prompt = self.bot.last_id
        self.message('елКА %_', reply=prompt)
        self.assertEqual(set(self.state()['choices']), {30, 31})
        labels = self.visible_chat_labels()[:2]
        self.assertNotEqual(labels[0], labels[1])
        self.assertIn('канал', labels[0])
        self.assertIn('личный', labels[1])
        self.assertNotIn(BOT, self.state()['choices'])

    def test_selected_filter_uses_draft(self):
        self.storage()
        self.callback('toggle', 0)
        selected = self.state()['draft']
        self.callback('filter')
        self.assertEqual(self.state()['choices'], selected)
        self.assertEqual(self.store.allowed_chats(), ())

    def test_replay_malformed_wrong_message_and_unknown_namespace(self):
        self.storage()
        old = self.data('toggle', 0)
        self.callback(data=old)
        draft = self.state()['draft']
        self.callback(data=old)
        self.callback(data='picker:bad')
        self.callback(data=self.data('toggle', 1), message={'message_id': 444,
            'from': {'id': BOT}, 'chat': {'id': OWNER, 'type': 'private'}})
        self.assertEqual(self.state()['draft'], draft)
        self.assertIsNone(self.callback(data='other:foo'))
        for row in self.bot.keyboard['inline_keyboard']:
            for button in row:
                self.assertLessEqual(len(button['callback_data'].encode()), 64)

    def test_unauthorized_never_reads_database(self):
        class NoStore:
            def __getattribute__(self, name):
                raise AssertionError('Unauthorized database access')
        message = {'from': {'id': 7}, 'chat': {'id': OWNER, 'type': 'private'}}
        self.assertIsNone(ui.handle_message(self.bot, NoStore(), message, OWNER, BOT))
        query = {'id': 'q', 'from': {'id': 7}, 'data': 'picker:x', 'message': message}
        self.assertEqual(ui.handle_callback(self.bot, NoStore(), query, OWNER, BOT), {})
        message = {'from': {'id': OWNER}, 'chat': {'id': OWNER, 'type': 'group'}, 'text': '/chats'}
        self.assertIsNone(ui.handle_message(self.bot, NoStore(), message, OWNER, BOT))

    def test_stale_access_and_preferences_cannot_clobber(self):
        self.storage()
        self.callback('all')
        self.callback('review')
        old = self.data('apply')
        self.store.set_allowed_chats([22])
        self.callback(data=old)
        self.assertEqual(self.store.allowed_chats(), (22,))
        self.storage()
        self.callback('all')
        self.callback('review')
        old = self.data('apply')
        settings.create_topic(self.store, 'Новая')
        self.callback(data=old)
        self.assertEqual(self.store.allowed_chats(), (22,))

    def test_expired_callback_and_input_are_consumed(self):
        self.storage()
        self.callback('search')
        prompt = self.bot.last_id
        with patch.object(ui.time, 'time', return_value=10**12):
            self.assertEqual(self.message('не вопрос ИИ', reply=prompt), {})
            self.assertEqual(self.callback('all'), {})
        self.assertEqual(self.store.allowed_chats(), ())

    def test_cancel_and_restart_keep_input_tombstones(self):
        self.storage()
        self.callback('search')
        prompt = self.bot.last_id
        self.message('/cancel')
        self.assertEqual(self.message(reply=prompt), {})
        self.assertEqual(self.message('старый ответ', reply=prompt), {})
        self.message('/topics')
        self.callback('new')
        other = self.bot.last_id
        self.storage()
        self.assertEqual(self.message('старое имя', reply=other), {})
        self.assertEqual(len(settings.list_topics(self.store)), 3)

    def test_bare_text_not_input_and_commands_never_prompt(self):
        self.message('/topics')
        self.callback('topic', 0)
        self.callback('prompt')
        prompt = self.bot.last_id
        before = settings.get_topic(self.store, self.state()['topic_id'])['prompt']
        self.assertIsNone(self.message('Обычный вопрос'))
        self.assertIsNone(self.message('/help', reply=prompt))
        self.assertEqual(settings.get_topic(self.store, self.state()['topic_id'])['prompt'], before)
        self.assertEqual(self.message('устаревший ответ', reply=prompt), {})

    def test_topic_create_edit_rename_and_summary(self):
        self.message('/topics')
        self.assertEqual([t['name'] for t in settings.list_topics(self.store)], ['Агентство', 'Личное', 'Бизнес'])
        self.callback('new')
        self.message('Моя тема', reply=self.bot.last_id)
        topic_id = self.state()['topic_id']
        self.assertEqual(self.message('а' * 3001, reply=self.bot.last_id), {})
        prompt = self.bot.last_id
        # Validation notice is not a new ForceReply; use the persisted form ID.
        prompt = self.store.db.execute("SELECT message_id FROM picker_inputs WHERE used=0").fetchone()[0]
        self.message('Свой промпт', reply=prompt)
        self.assertEqual(settings.get_topic(self.store, topic_id)['prompt'], 'Свой промпт')
        self.callback('rename')
        self.message('Переименовано', reply=self.bot.last_id)
        self.assertEqual(settings.get_topic(self.store, topic_id)['name'], 'Переименовано')
        self.assertEqual(self.callback('summary'), {'topic_id': topic_id})

    def test_topic_memberships_can_overlap_without_new_storage(self):
        self.store.set_allowed_chats([1, 2])
        for index in (0, 1):
            self.message('/topics')
            self.callback('topic', index)
            topic_id = self.state()['topic_id']
            self.callback('members')
            self.toggle_chat(1)
            self.toggle_chat(2)
            self.assertEqual(settings.topic_chat_ids(self.store, topic_id), ())
            self.apply()
            self.assertEqual(settings.topic_chat_ids(self.store, topic_id), (1, 2))

    def test_auto_independent_opt_in_and_inactive(self):
        self.store.set_allowed_chats([1, 2])
        self.message('/workchats')
        self.assertEqual(self.state()['draft'], [])
        self.assertEqual(self.state()['choices'], [1, 2])
        self.callback('all')
        self.callback('review')
        self.assertIn('GLM / Z.ai', self.bot.text)
        self.assertEqual(settings.auto_chat_ids(self.store), ())
        self.callback('apply')
        self.assertEqual(settings.auto_chat_ids(self.store), (1, 2))
        self.assertEqual(self.store.allowed_chats(), (1, 2))
        self.assertEqual({r[0] for r in self.store.db.execute('SELECT state FROM auto_chat_preferences')}, {'configured_inactive'})
        self.assertIn('/digests on', self.bot.text)

    def test_removal_review_warns_and_apply_replay_safe(self):
        self.store.set_allowed_chats([1])
        self.message('/allowed')
        self.callback('clear')
        self.callback('review')
        self.assertIn('локальный архив и прежние ответы', self.bot.text)
        data = self.data('apply')
        self.assertEqual(self.store.allowed_chats(), (1,))
        self.callback(data=data)
        self.assertEqual(self.store.allowed_chats(), ())
        revision = self.store.access_revision()
        self.callback(data=data)
        self.assertEqual(self.store.access_revision(), revision)

    def test_busy_apply_and_cleanup_warning(self):
        self.storage()
        self.callback('all')
        self.callback('review')
        with patch.object(self.store, 'set_allowed_chats', return_value=None):
            self.callback('apply')
        self.assertEqual(self.store.allowed_chats(), ())
        self.storage()
        self.callback('all')
        self.store.set_meta('cleanup_pending', '1')
        self.apply()
        self.assertIn('очистка требует завершения', self.bot.text)

    def test_cleared_cleanup_marker_does_not_warn(self):
        self.store.set_meta('cleanup_pending', '0')
        self.storage()
        self.callback('all')
        self.apply()
        self.assertTrue(self.bot.text.startswith('Выбор сохранён.'))
        self.assertNotIn('очистка требует', self.bot.text)


    def test_nontext_reply_and_oversize_search_safe(self):
        self.storage()
        self.callback('search')
        prompt = self.bot.last_id
        self.assertEqual(self.message(reply=prompt), {})
        self.assertEqual(self.message('x' * 121, reply=prompt), {})
        self.assertEqual(self.state()['search'], '')
        self.assertIsNone(self.message('/findchat Работа'))

    def test_emoji_prompt_full_view_and_review_fit_telegram(self):
        self.message('/topics')
        self.callback('topic', 0)
        self.callback('prompt')
        self.message('😀' * 3000, reply=self.bot.last_id)
        self.assertLessEqual(len(self.bot.text.encode('utf-16-le')) // 2, 4096)
        before = len(self.bot.calls)
        self.callback('view')
        chunks = [call[1] for call in self.bot.calls[before:] if call[0] == 'send']
        self.assertEqual(''.join(chunks), '😀' * 3000)
        self.assertTrue(all(len(c.encode('utf-16-le')) // 2 <= 3500 for c in chunks))
        self.store.db.execute('UPDATE chats SET title=?', ('😀' * 40,))
        self.store.db.commit()
        self.store.set_allowed_chats(range(1, 13))
        self.storage()
        self.callback('clear')
        self.callback('next')
        self.callback('all')
        self.callback('review')
        self.assertLessEqual(len(self.bot.text.encode('utf-16-le')) // 2, 4096)
        self.assertIn('локальный архив', self.bot.text)

    def test_duplicate_name_shows_friendly_error_and_can_retry(self):
        self.message('/topics')
        self.callback('new')
        prompt = self.bot.last_id
        self.message('Агентство', reply=prompt)
        self.assertIn('таким названием', self.bot.calls[-1][1])
        self.assertEqual(len(settings.list_topics(self.store)), 3)
        self.message('Новое название', reply=prompt)
        self.assertEqual(len(settings.list_topics(self.store)), 4)

    def test_saved_mutation_survives_render_failure_with_accurate_notice(self):
        self.message('/topics')
        self.callback('topic', 0)
        topic_id = self.state()['topic_id']
        self.callback('prompt')
        with patch.object(self.bot, 'call', side_effect=RuntimeError('sensitive transport data')):
            self.message('Сохранённый промпт', reply=self.bot.last_id)
        self.assertEqual(settings.get_topic(self.store, topic_id)['prompt'], 'Сохранённый промпт')
        self.assertIn('сохранено', self.bot.calls[-1][1])
        self.assertNotIn('sensitive', str(self.bot.calls[-1]))
        self.storage()
        self.callback('all')
        self.callback('review')
        with patch.object(self.bot, 'call', side_effect=RuntimeError('sensitive')):
            self.callback('apply')
        self.assertTrue(self.store.allowed_chats())
        self.assertIn('сохранён', self.bot.calls[-1][1])

    def test_storage_apply_passes_both_revisions(self):
        self.storage()
        self.callback('all')
        self.callback('review')
        state = self.state()
        with patch.object(self.store, 'set_allowed_chats', return_value=False) as mutation:
            self.callback('apply')
        self.assertEqual(mutation.call_args.kwargs['expected_revision'], state['access'])
        self.assertEqual(mutation.call_args.kwargs['expected_settings_revision'], state['preferences'])

    def test_noncanonical_index_or_version_cannot_toggle(self):
        self.storage()
        data = self.data('toggle', 0)
        self.callback(data=data[:-1] + '00')
        parts = data.split(':')
        parts[2] = '00'
        self.callback(data=':'.join(parts))
        self.assertEqual(self.state()['draft'], [])

    def test_navigation_invalidates_prompt_and_rename_for_previous_topic(self):
        for action in ('prompt', 'rename'):
            with self.subTest(action=action):
                self.message('/topics')
                topics = settings.list_topics(self.store)
                before = [(t['name'], t['prompt']) for t in topics]
                self.callback('topic', 0)
                self.callback(action)
                prompt = self.bot.last_id
                self.callback('topics')
                self.callback('topic', 1)
                self.assertEqual(self.message('Ответ старой формы', reply=prompt), {})
                after = [(t['name'], t['prompt']) for t in settings.list_topics(self.store)]
                self.assertEqual(after, before)

    def test_parent_commands_pass_through_active_closed_and_expired_forms(self):
        for status in ('active', 'closed', 'expired'):
            with self.subTest(status=status):
                self.message('/topics')
                self.callback('topic', 0)
                self.callback('prompt')
                prompt = self.bot.last_id
                topic = settings.get_topic(self.store, self.state()['topic_id'])
                if status == 'closed':
                    self.message('/cancel')
                elif status == 'expired':
                    state = self.state()
                    state['expires'] = 0
                    ui._save(self.store, state)
                for command in ('/deny 1', '/allow 2', '/findchat Работа', '/help', '/ask явный вопрос'):
                    self.assertIsNone(self.message(command, reply=prompt))
                self.assertEqual(settings.get_topic(self.store, topic['id'])['prompt'], topic['prompt'])
                self.assertEqual(self.message('Поздний ответ', reply=prompt), {})


if __name__ == '__main__':
    unittest.main()
