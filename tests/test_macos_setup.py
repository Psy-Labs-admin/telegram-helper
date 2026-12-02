import asyncio
import copy
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tg_assistant import macos, macos_setup as setup, vault
from tg_assistant.bot import status_text
from tg_assistant.store import Store


class MacSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.layout = macos.Layout(root=Path(self.temp.name) / 'Private App', project=Path(self.temp.name) / 'Project')
        self.layout.config.mkdir(parents=True)
        self.layout.data.mkdir()
        self.layout.project.mkdir()

    def test_environment_preserves_shell_and_restores_after_failure(self):
        with patch.dict(os.environ, {'KEEP_TEST': 'original', 'tg_session': 'wrong-shell-account'}):
            with patch.object(macos, 'environment', return_value={'KEEP_TEST': 'configured'}):
                with self.assertRaises(RuntimeError):
                    with setup.configured_environment(self.layout):
                        self.assertEqual(os.environ['KEEP_TEST'], 'configured')
                        self.assertNotIn('tg_session', os.environ)
                        raise RuntimeError()
            self.assertEqual(os.environ['KEEP_TEST'], 'original')
            self.assertEqual(os.environ['tg_session'], 'wrong-shell-account')

    def test_running_service_blocks_session_access(self):
        with patch.object(macos, 'status', return_value={'collector': True, 'bot': False}):
            with self.assertRaises(setup.SetupError):
                with setup.stopped_services(self.layout):
                    self.fail('running collector must not share its session')

    def test_menu_contains_access_commands_and_is_owner_scoped(self):
        bot = Mock(config={'owner_id': 987})
        bot.call.return_value = setup.COMMANDS
        setup.commands(bot, configure=True)
        self.assertTrue({'chats', 'allowed', 'allow', 'deny'} <= {c['command'] for c in setup.COMMANDS})
        self.assertEqual(bot.call.call_count, 4)
        for call in bot.call.call_args_list:
            self.assertEqual(call.kwargs['scope'], {'type': 'chat', 'chat_id': 987})
            self.assertIn(call.args[0], ('setMyCommands', 'getMyCommands'))

    def test_existing_webhook_is_rejected_without_deleting(self):
        bot = Mock()
        bot.call.side_effect = [{'id': 12, 'is_bot': True}, {'url': 'https://existing.example'}]
        with patch.object(setup, 'Bot', return_value=bot):
            with self.assertRaises(setup.SetupError):
                setup.check_bot({'bot_id': 12})
        self.assertEqual([call.args[0] for call in bot.call.call_args_list], ['getMe', 'getWebhookInfo'])

    def test_existing_archive_cannot_change_bot_but_can_rotate_token(self):
        (self.layout.data / 'messages.sqlite3').touch()
        with self.assertRaises(setup.SetupError):
            setup.validate_bot_reuse(self.layout, {'bot_id': 1}, {'bot_id': 2})
        with self.assertRaises(setup.SetupError):
            setup.validate_bot_reuse(self.layout, {}, {'bot_id': 2})
        setup.validate_bot_reuse(self.layout, {'bot_id': 1, 'token': 'old'}, {'bot_id': 1, 'token': 'new'})

    def test_model_preflight_uses_owned_local_server(self):
        from tg_assistant import local_ollama
        with patch.object(macos, 'require_storage'), patch.object(local_ollama.OwnedServer, 'from_environment') as server, \
                patch.object(local_ollama.Client, 'from_environment') as client:
            setup.model_check(self.layout)
            server.assert_called_once_with(self.layout.root / 'ollama-runtime')
            client.return_value.__enter__.return_value.verify.assert_called_once()

    def test_local_vault_migration_removes_cloud_keys_preserves_telegram(self):
        payload = {'telegram': {'tg_app_id': '123'}, 'amp_key': 'synthetic-amp', 'openrouter_key': 'synthetic-router'}
        with patch('builtins.print'):
            result = setup.migrate_local_payload(self.layout, payload, 'synthetic password long')
        self.assertEqual(result, {'telegram': {'tg_app_id': '123'}})
        self.assertEqual(vault.load(self.layout.vault, 'synthetic password long'), result)

    def test_low_storage_blocks_before_unlock_or_telegram(self):
        with patch.object(setup.sys.stdin, 'isatty', return_value=True), patch.object(macos, 'stop_legacy'), \
                patch.object(macos, 'status', return_value={'unlocked': False}), patch.object(macos, 'require_storage', side_effect=setup.SetupError('Low storage')), \
                patch.object(setup, 'open_for_setup') as unlock, patch.object(setup, 'telegram_identity') as telegram, patch('builtins.print'):
            with self.assertRaises(setup.SetupError): setup.setup(self.layout)
            unlock.assert_not_called(); telegram.assert_not_called()

    def test_read_only_check_never_sends_login_code_for_expired_session(self):
        values = {'tg_phone_number': '+1234567890', 'tg_app_id': '1', 'tg_api_hash': 'hash'}
        client = Mock(connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=False))
        with patch.object(setup, 'TelegramClient', return_value=client):
            with self.assertRaises(setup.SetupError):
                asyncio.run(setup.telegram_identity(values))
        client.disconnect.assert_awaited_once()
        client.send_code_request.assert_not_called()

    def test_errors_do_not_display_token_bearing_urls(self):
        with patch.object(macos, 'prepare', return_value=self.layout), \
                patch.object(setup, 'setup', side_effect=RuntimeError('https://api.telegram.org/botSECRET/getMe')), \
                patch('builtins.print') as output:
            self.assertEqual(setup.main([]), 1)
        self.assertNotIn('SECRET', str(output.call_args_list))

    def test_start_health_requires_fresh_signals_from_both_services(self):
        db = sqlite3.connect(self.layout.data / 'messages.sqlite3')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)')
        db.executemany('INSERT INTO meta VALUES (?,?)', [('heartbeat', '101'), ('bot_heartbeat', '99')])
        db.commit()
        with patch.object(setup.time, 'monotonic', side_effect=[0, 0, 2]), patch.object(setup.time, 'sleep'):
            self.assertFalse(setup.wait_healthy(self.layout, started=100, timeout=1))
        db.execute("UPDATE meta SET value='102' WHERE key='bot_heartbeat'"); db.commit()
        self.assertTrue(setup.wait_healthy(self.layout, started=100, timeout=1))

    def test_status_displays_configured_timezone(self):
        store = Store(self.layout.data / 'messages.sqlite3')
        self.addCleanup(store.db.close)
        with patch.dict(os.environ, {'TG_TIMEZONE': 'Europe/Moscow'}):
            self.assertIn('Часовой пояс: Europe/Moscow', status_text(store))
        with patch.dict(os.environ, {'TG_TIMEZONE': 'Asia/Tokyo'}):
            self.assertIn('Часовой пояс: Asia/Tokyo', status_text(store))

    def test_legacy_migration_verifies_vault_before_removing_sources(self):
        self.layout.env_file.write_text('tg_app_id=123456\ntg_api_hash=synthetic-telegram-secret\n')
        self.layout.amp_key.write_text('synthetic-amp-secret')
        result = setup.migrate_plaintext(self.layout, {}, 'a synthetic long password')
        self.assertEqual(vault.load(self.layout.vault, 'a synthetic long password'), result)
        self.assertFalse(self.layout.env_file.exists())
        self.assertFalse(self.layout.amp_key.exists())
        self.assertNotIn(b'synthetic-telegram-secret', self.layout.vault.read_bytes())

    def test_migration_failure_preserves_plaintext_source(self):
        self.layout.amp_key.write_text('synthetic-amp-secret')
        with patch.object(vault, 'save', side_effect=vault.VaultError('synthetic failure')):
            with self.assertRaises(vault.VaultError):
                setup.migrate_plaintext(self.layout, {}, 'a synthetic long password')
        self.assertEqual(self.layout.amp_key.read_text(), 'synthetic-amp-secret')
        with patch.object(vault, 'load', side_effect=vault.VaultError('verification failure')):
            with self.assertRaises(vault.VaultError):
                setup.migrate_plaintext(self.layout, {}, 'a synthetic long password')
        self.assertTrue(self.layout.amp_key.exists())

    def test_migration_rejects_unrelated_dotenv_fields_without_loss(self):
        source = self.layout.project / '.env'
        original = 'tg_app_id=123456\nUNRELATED_SETTING=preserve-this\n'
        source.write_text(original)
        self.layout.amp_key.write_text('synthetic-amp-secret')
        with self.assertRaises(setup.SetupError):
            setup.migrate_plaintext(self.layout, {}, 'a synthetic long password')
        self.assertEqual(source.read_text(), original)
        self.assertEqual(self.layout.amp_key.read_text(), 'synthetic-amp-secret')
        self.assertFalse(self.layout.vault.exists())

    def test_migration_requires_explicit_local_consent_before_reading(self):
        self.layout.amp_key.write_text('synthetic-amp-secret')
        with patch.object(setup, 'new_password', return_value='a synthetic long password'), \
                patch('builtins.input', return_value=''), patch('builtins.print'), \
                patch.object(Path, 'read_bytes', side_effect=AssertionError('must not read secrets')):
            with self.assertRaises(setup.SetupError):
                setup.open_for_setup(self.layout)
        self.assertFalse(self.layout.vault.exists())

    def test_full_setup_persists_only_encrypted_credentials(self):
        password = 'a synthetic long password'
        inputs = [password, password, '+12345678900', '123456', 'a' * 32,
                  '456:synthetic-new-bot-token', 'synthetic-zai-secret']
        async def identity(values, authorize=False):
            if authorize:
                values['tg_session'] = 'synthetic-telegram-session'
            return 123
        captured = []
        with patch.object(setup.sys.stdin, 'isatty', return_value=True), \
                patch.object(setup, 'hidden_input', side_effect=inputs), \
                patch.object(macos, 'stop_legacy'), patch.object(macos, 'status', return_value={'unlocked': False}), \
                patch.object(setup, 'telegram_identity', side_effect=identity), \
                patch.object(setup, 'check_bot', return_value=(Mock(), {'username': 'synthetic_bot'})), \
                patch.object(setup, 'commands'), patch.object(setup, 'online_check'), patch.object(setup, 'model_check'), patch.object(macos, 'require_storage'), \
                patch.object(macos, 'start', side_effect=lambda layout, payload: captured.append(copy.deepcopy(payload))), \
                patch.object(setup, 'wait_healthy', return_value=True), patch('builtins.input', return_value=''), \
                patch('builtins.print') as output:
            setup.setup(self.layout)
        saved = vault.load(self.layout.vault, password)
        self.assertEqual(saved, captured[0])
        self.assertEqual(set(saved), {'telegram', 'bot', 'zai'})
        self.assertEqual(saved['telegram']['tg_session'], 'synthetic-telegram-session')
        self.assertEqual(saved['telegram']['tg_app_id'], '123456')
        self.assertEqual([p.name for p in self.layout.config.iterdir()], ['credentials.vault'])
        for secret in ('synthetic-zai-secret', 'synthetic-telegram-session', 'synthetic-new-bot-token', 'synthetic-amp-secret', 'synthetic-router-secret', 'a' * 32):
            self.assertNotIn(secret.encode(), self.layout.vault.read_bytes())
            self.assertNotIn(secret, str(output.call_args_list))


if __name__ == '__main__':
    unittest.main()
