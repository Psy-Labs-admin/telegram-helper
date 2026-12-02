import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tg_assistant import bot, credentials
from tg_assistant.bot_commands import COMMANDS
from tg_assistant.store import Store


class ChatSearchBotTests(unittest.TestCase):
    def test_owner_search_is_a_command_not_an_ai_question(self):
        class FakeBot:
            def __init__(self):
                self.config = {'token': 'synthetic', 'owner_id': 7, 'bot_id': 999}
                self.sent = []; self.menus = []; self.polled = False
            def call(self, method, **payload):
                if method == 'getMe': return {'id': 999}
                if method == 'getWebhookInfo': return {}
                if method == 'setMyCommands': self.menus.append(payload); return True
                if method == 'getUpdates':
                    if self.polled: raise KeyboardInterrupt()
                    self.polled = True
                    return [{'update_id': who, 'message': {'message_id': who, 'from': {'id': who},
                             'chat': {'id': who, 'type': 'private'}, 'text': '/findchat проект'}}
                            for who in (7, 8)]
                raise AssertionError(method)
            def send(self, text, **kwargs):
                self.sent.append(text); return {'message_id': 100 + len(self.sent)}
        fake = FakeBot()
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            store = Store(data / 'messages.sqlite3')
            try:
                store.chat(42, 'Проект Север', 'group', None, False)
                store.require_selected_storage(999)
                payload = {'bot': fake.config, 'zai': {'api_key': 'synthetic-key'}}
                with (data / 'bot.lock').open('w') as lock, patch.object(Path, 'open', return_value=lock), \
                        credentials.using(payload), patch.dict(os.environ, {'TG_ANALYSIS_BACKEND': 'glm_approved'}), \
                        patch.object(bot, 'data_dir', return_value=data), patch.object(bot, 'Store', return_value=store), \
                        patch.object(bot, 'Bot', return_value=fake), patch.object(bot, 'ThreadPoolExecutor') as pool, \
                        patch('tg_assistant.glm_api.send') as ai:
                    with self.assertRaises(KeyboardInterrupt): bot.main()
                    ai.assert_not_called(); pool.return_value.submit.assert_not_called()
                self.assertEqual(len(fake.sent), 1)
                self.assertIn('42 · Проект Север · запрещён', fake.sent[0])
                self.assertEqual(store.allowed_chats(), ())
                self.assertEqual(store.db.execute('SELECT count(*) FROM jobs WHERE question IS NOT NULL').fetchone()[0], 0)
                self.assertEqual(store.db.execute('SELECT count(*) FROM jobs WHERE update_id=8').fetchone()[0], 0)
                self.assertIn('findchat', {c['command'] for c in COMMANDS})
                self.assertEqual(len(fake.menus), 2)
                for menu in fake.menus:
                    self.assertEqual(menu['scope'], {'type': 'chat', 'chat_id': 7})
            finally:
                store.db.close()
