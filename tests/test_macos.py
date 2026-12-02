import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tg_assistant import macos


class MacOS(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.layout = macos.Layout(self.base / 'Application Support/Telegram Reader', self.base / 'Project with spaces')
        self.binary = self.base / 'Ollama with spaces/ollama'
        self.binary.parent.mkdir(); self.binary.write_text('#!/bin/sh\n'); self.binary.chmod(0o700)
        self.layout.python.parent.mkdir(parents=True)
        self.layout.python.write_text('#!/bin/sh\n'); self.layout.python.chmod(0o700)
        with patch.object(macos, 'find_ollama', return_value=str(self.binary)):
            macos.prepare(self.layout)
        (self.layout.root/'models').mkdir()
        self.enterContext(patch.object(macos,'free_bytes',return_value=30*1024**3))

    def test_prepare_private_metadata_without_vault_or_unattended_launch(self):
        settings = json.loads(self.layout.settings.read_text())
        self.assertEqual(settings['timezone'], 'Europe/Moscow')
        settings['timezone'] = 'Asia/Tokyo'; self.layout.settings.write_text(json.dumps(settings))
        with patch.object(macos, 'find_ollama', return_value=str(self.binary)):
            macos.prepare(self.layout)
        self.assertEqual(json.loads(self.layout.settings.read_text())['timezone'], 'Asia/Tokyo')
        for directory in (self.layout.root, self.layout.data, self.layout.config, self.layout.logs):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        for path in [self.layout.settings, *self.layout.logs.iterdir()]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.layout.vault.exists())
        self.assertFalse(self.layout.launchagents.exists())

    def test_environment_contains_no_secret_or_plaintext_file_paths(self):
        names = ('tg_phone_number','tg_app_id','tg_api_hash','tg_session','TG_CONFIG_FILE',
                 'TG_BOT_CONFIG','AMP_KEY_FILE','OPENROUTER_KEY_FILE','AMP_API_KEY','OPENROUTER_API_KEY')
        with patch.dict(os.environ, dict.fromkeys(names, 'synthetic-sensitive')):
            env = macos.environment(self.layout)
        self.assertFalse(set(names) & set(env))
        self.assertNotIn('synthetic-sensitive', str(env))
        self.assertEqual(env['TG_VAULT_REQUIRED'], '1')
        self.assertEqual(env['TG_TIMEZONE'], 'Europe/Moscow')
        self.assertEqual(env['TG_ANALYSIS_BACKEND'], 'glm_approved')
        self.assertEqual(env['TG_OLLAMA_MODEL'], 'qwen3:14b')
        self.assertNotIn('TG_AMP_BINARY', env)

    def test_offline_check_never_reads_vault_or_plaintext(self):
        self.layout.vault.write_bytes(b'not-even-a-valid-vault')
        self.layout.env_file.write_text('synthetic-sensitive')
        original = Path.read_text
        def read(path, *args, **kwargs):
            if path != self.layout.settings:
                raise AssertionError('credential file read')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('vault read')), patch.object(Path, 'read_text', read):
            self.assertEqual(macos.missing_configuration(self.layout), ['legacy_plaintext_migration'])

    def test_old_launchd_entry_fails_closed_without_inspecting_secrets(self):
        with patch.object(macos.os, 'execve') as execute, patch.object(Path, 'read_text', side_effect=AssertionError('read')), patch('builtins.print'):
            self.assertEqual(macos.run(self.layout, 'bot'), 0)
            execute.assert_not_called()

    def test_start_requires_vault_before_unlock_or_process_launch(self):
        with patch('tg_assistant.secure_runtime.start') as start:
            with self.assertRaisesRegex(RuntimeError, 'encrypted setup'):
                macos.start(self.layout, payload={'dummy': True})
            start.assert_not_called()

    def test_start_uses_decrypted_memory_payload(self):
        self.layout.vault.touch()
        payload = {'synthetic': True}
        with patch.object(macos, 'legacy_status', return_value={'collector': False, 'bot': False}), patch('tg_assistant.secure_runtime.start', return_value=True) as start:
            self.assertTrue(macos.start(self.layout, payload))
            start.assert_called_once_with(self.layout, payload)

    def test_legacy_stop_preflights_both_owners(self):
        home = self.base / 'home'; installed = home / 'Library/LaunchAgents'; installed.mkdir(parents=True)
        own = installed / (macos._label('collector') + '.plist')
        other = installed / (macos._label('bot') + '.plist')
        own.write_bytes(plistlib.dumps({'EnvironmentVariables': {'TG_MAC_HOME': str(self.layout.root)}}))
        other.write_bytes(plistlib.dumps({'EnvironmentVariables': {'TG_MAC_HOME': '/different'}}))
        with patch.object(Path, 'home', return_value=home), patch.object(macos, 'legacy_status', return_value={'collector': True,'bot': True}), patch.object(macos, '_launchctl') as call:
            with self.assertRaises(RuntimeError):macos.stop_legacy(self.layout)
            call.assert_not_called()
        self.assertTrue(own.exists()); self.assertTrue(other.exists())

    def test_legacy_stop_refuses_missing_ownership_evidence(self):
        with patch.object(Path, 'home', return_value=self.base/'home'), patch.object(macos, 'legacy_status', return_value={'collector': True,'bot': False}), patch.object(macos, '_launchctl') as call:
            with self.assertRaises(RuntimeError):macos.stop_legacy(self.layout)
            call.assert_not_called()

    def test_legacy_owned_stop_removes_only_its_jobs(self):
        home = self.base/'home'; installed = home/'Library/LaunchAgents'; installed.mkdir(parents=True)
        for service in macos.SERVICES:
            (installed/(macos._label(service)+'.plist')).write_bytes(plistlib.dumps({'EnvironmentVariables':{'TG_MAC_HOME':str(self.layout.root)}}))
        (installed/'unrelated.plist').write_text('unrelated')
        with patch.object(Path,'home',return_value=home), patch.object(macos,'legacy_status',return_value={'collector':True,'bot':True}), patch.object(macos,'_launchctl',return_value=SimpleNamespace(returncode=0)) as call:
            macos.stop_legacy(self.layout)
        self.assertEqual(call.call_count,2)
        self.assertEqual([p.name for p in installed.iterdir()],['unrelated.plist'])


if __name__ == '__main__':unittest.main()
