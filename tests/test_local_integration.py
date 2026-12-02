import asyncio
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from tg_assistant import backend, bot, credentials, macos, macos_model, voice
from tg_assistant.store import Store


class LocalIntegrationTests(TestCase):
    def test_mac_cannot_select_cloud_backend_even_with_override(self):
        with patch.object(backend.sys, 'platform', 'darwin'), patch.dict(os.environ, {'TG_ANALYSIS_BACKEND': 'amp'}), \
                patch('tg_assistant.local_model.ask', return_value=('local', [])) as local, \
                patch('tg_assistant.amp_model.ask', side_effect=AssertionError('cloud request')):
            self.assertTrue(backend.local_only())
            self.assertEqual(backend.ask('/synthetic/db', None, 'question', 1), ('local', []))
            local.assert_called_once()

    def test_cloud_requires_explicit_legacy_linux_opt_in(self):
        with patch.object(backend.sys, 'platform', 'linux'), patch.dict(os.environ, {}, clear=True):
            self.assertTrue(backend.local_only())
            with patch.dict(os.environ, {'TG_ANALYSIS_BACKEND': 'amp'}):
                self.assertFalse(backend.local_only())
                with patch.dict(os.environ, {'TG_VAULT_REQUIRED': '1'}):
                    self.assertTrue(backend.local_only())

    def test_cloud_transcription_has_no_client_access_in_local_mode(self):
        client = AsyncMock()
        store = MagicMock()
        event = MagicMock()
        with patch.object(voice, 'cloud_transcription_enabled', return_value=False):
            with self.assertRaises(RuntimeError):
                asyncio.run(voice.transcribe(client, store, 1, 1))
            asyncio.run(voice.transcribe_live(client, store, event))
            ready = AsyncMock()
            asyncio.run(voice.transcriber(client, store, ready))
            voice.on_transcribed(store, event)
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(store.mock_calls, [])
        ready.wait.assert_not_awaited()

    def test_local_status_help_and_pending_voice_are_truthful(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'synthetic.sqlite3')
            self.addCleanup(store.db.close)
            store.db.execute("INSERT INTO jobs(update_id,status,created) VALUES(1,'voice',0)")
            store.db.execute('INSERT INTO voice_jobs VALUES(1,0,0)'); store.db.commit()
            with patch.object(bot, 'local_only', return_value=True):
                self.assertIn('локальной моделью', bot.help_text())
                self.assertNotIn('OpenRouter', bot.help_text())
                self.assertIn('локальная модель', bot.status_text(store))
                status = MagicMock(ids={})
                bot.resolve_voice(MagicMock(), store, status, 9)
            row = store.db.execute('SELECT status,answer FROM jobs WHERE update_id=1').fetchone()
            self.assertEqual(row['status'], 'ready')
            self.assertIn('отключена', row['answer'])

    def test_low_disk_prevents_install_or_any_model_process(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = macos.Layout(Path(directory) / 'app', Path(directory) / 'project')
            with patch.object(macos, 'free_bytes', return_value=2 * 1024**3), \
                    patch.object(macos_model.subprocess, 'run') as run, patch.object(macos_model, 'OwnedServer') as server:
                with self.assertRaises(RuntimeError):macos_model.install(layout, Path(directory) / 'models')
                run.assert_not_called(); server.assert_not_called()

    def test_model_and_archive_disk_space_checked_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = macos.Layout(Path(directory) / 'app')
            for amounts in ([30 * 1024**3, 2 * 1024**3], [2 * 1024**3, 30 * 1024**3]):
                with patch.object(macos, 'free_bytes', side_effect=amounts):
                    with self.assertRaises(RuntimeError):
                        macos.require_storage(layout, download=True, models=Path(directory) / 'external')

    def test_install_uses_only_local_synthetic_smoke_and_no_credential_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = macos.Layout(Path(directory) / 'app')
            with patch.object(macos, 'find_ollama', return_value='/synthetic/ollama'):
                macos.prepare(layout)
            with patch.object(macos, 'require_storage'), patch.object(macos, 'status', return_value={'unlocked': False}), \
                    patch.object(macos, 'find_ollama', return_value='/synthetic/ollama'), \
                    patch.object(macos_model, 'OwnedServer'), patch.object(macos_model, 'Client') as client, \
                    patch.object(macos_model.subprocess, 'run') as run, \
                    patch.object(credentials, 'bot_config', side_effect=AssertionError('secret access')), patch('builtins.print'):
                client.return_value.__enter__.return_value.chat.side_effect = [
                    {'message': {'role': 'assistant', 'tool_calls': [{'function': {'name': 'read_demo_record', 'arguments': {}}}]}},
                    {'message': {'content': 'LOCAL-731'}}]
                macos_model.install(layout, Path(directory) / 'models')
            self.assertEqual(run.call_args.args[0], ['/synthetic/ollama', 'pull', 'qwen3:14b'])
            self.assertEqual(run.call_args.kwargs['env']['OLLAMA_NO_CLOUD'], '1')
            self.assertEqual(macos._read_settings(layout)['analysis_backend'], 'ollama')

    def test_install_smoke_rejects_unexpected_tool_without_execution(self):
        client=MagicMock()
        client.chat.return_value={'message': {'tool_calls': [{'function': {'name': 'execute', 'arguments': {}}}]}}
        with self.assertRaises(RuntimeError):macos_model.smoke_test(client)
        self.assertEqual(client.chat.call_count, 1)
