"""Synthetic-only checks of the Mac approval-mode boundary and key isolation."""
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from tg_assistant import backend, credentials, macos, macos_setup, secure_runtime
from tg_assistant.store import Store
from test_credentials import bundle


def cloud_bundle():
    return dict(bundle(), zai={'api_key': 'synthetic-zai-key'})


class HybridRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.layout = macos.Layout(Path(self.tmp.name)/'app', Path(self.tmp.name)/'project')
        macos.prepare(self.layout, analysis_backend='glm_approved')
        self.enterContext(patch.dict(os.environ, {'TG_ANALYSIS_BACKEND': 'glm_approved', 'TG_VAULT_REQUIRED': '1'}))
        self.addCleanup(credentials.clear)

    def test_generic_inference_cannot_bypass_approval_or_enable_transcription(self):
        with patch('tg_assistant.local_model.ask') as local, patch('tg_assistant.amp_model.ask') as cloud:
            self.assertTrue(backend.approval_required())
            self.assertFalse(backend.local_only())
            self.assertFalse(backend.cloud_transcription_enabled())
            with self.assertRaisesRegex(RuntimeError, 'approved packet'):
                backend.ask('/synthetic/db', 'synthetic', 'question', 2)
            local.assert_not_called(); cloud.assert_not_called()

    def test_zai_key_has_no_disk_or_environment_fallback(self):
        with patch.dict(os.environ, {'ZAI_API_KEY': 'synthetic-env'}), patch.object(Path, 'read_text', side_effect=AssertionError('file read')):
            with self.assertRaises(RuntimeError): credentials.key('zai')
            with credentials.using(cloud_bundle()):
                self.assertEqual(credentials.key('zai'), 'synthetic-zai-key')
                with self.assertRaises(RuntimeError): credentials.key('amp')
        for invalid in ('has space', 'line\nbreak', ''):
            payload = cloud_bundle(); payload['zai']['api_key'] = invalid
            with self.assertRaises(ValueError): credentials.validate(payload, require_zai=True)
        with self.assertRaises(ValueError): credentials.validate(bundle(), require_zai=True)

    def test_anonymous_worker_packets_have_only_their_own_credentials(self):
        packets = []
        def capture(fd, payload): packets.append(payload); os.close(fd)
        with patch.object(secure_runtime.subprocess, 'Popen', return_value=MagicMock(pid=99999999)) as spawn, \
                patch.object(secure_runtime, 'write_packet', side_effect=capture):
            for role in ('collector', 'bot'):
                worker = secure_runtime._spawn_worker(role, cloud_bundle(), self.layout)
                os.close(worker['watch'])
            self.assertNotIn('synthetic-zai-key', str(spawn.call_args_list))
        self.assertEqual(set(packets[0]), {'telegram', 'collector_bot_id'})
        self.assertEqual(set(packets[1]), {'bot', 'zai'})
        self.assertEqual(packets[0]['collector_bot_id'], 2)
        for role, payload in zip(('collector', 'bot'), packets): credentials.validate_worker(payload, role)
        with self.assertRaises(ValueError): credentials.validate_worker(dict(packets[0], zai=cloud_bundle()['zai']), 'collector')

    def test_mac_cloud_config_needs_neither_model_nor_plaintext_keys(self):
        self.layout.vault.write_bytes(b'synthetic opaque encrypted file')
        self.layout.python.parent.mkdir(parents=True); self.layout.python.touch(); self.layout.python.chmod(0o700)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('vault read')):
            self.assertEqual(macos.missing_configuration(self.layout), [])
        with patch.dict(os.environ, {'ZAI_API_KEY': 'synthetic-key', 'GLM_API_KEY': 'synthetic-key'}):
            environment = macos.environment(self.layout)
        self.assertNotIn('synthetic-key', str(environment))
        self.assertEqual(environment['TG_TIMEZONE'], 'Europe/Moscow')
        self.assertEqual(environment['TG_ANALYSIS_BACKEND'], 'glm_approved')

    def test_cloud_supervisor_never_starts_local_model(self):
        directory = secure_runtime.control_directory(self.layout)
        read, write = os.pipe(); ack_read, ack_write = os.pipe()
        secure_runtime.write_packet(write, {'layout': secure_runtime._layout_values(self.layout), 'credentials': cloud_bundle()})
        fake = MagicMock(); fake.poll.return_value = None
        with patch.object(secure_runtime, '_no_core'), patch.object(secure_runtime.signal, 'signal'), \
                patch.object(secure_runtime, '_spawn_worker', return_value={'process': fake, 'watch': -1}) as spawn, \
                patch.object(secure_runtime, '_kill_worker'), patch('tg_assistant.local_ollama.OwnedServer') as local, \
                patch('tg_assistant.glm_api.send') as api:
            thread = threading.Thread(target=secure_runtime._supervisor, args=(read, ack_write)); thread.start()
            try:
                self.assertEqual(os.read(ack_read, 256), b'OK\n')
                self.assertTrue(secure_runtime.status(self.layout))
                self.assertTrue(secure_runtime.stop(self.layout))
                thread.join(3); self.assertFalse(thread.is_alive())
                self.assertEqual(spawn.call_count, 2)
                local.assert_not_called(); api.assert_not_called()
            finally:
                os.close(ack_read)
                (directory/'lifetime.lock').unlink(missing_ok=True); directory.rmdir()

    def test_migration_refusal_preserves_archive_and_explicit_local_acceptance_purges(self):
        path = self.layout.data/'messages.sqlite3'
        store = Store(path)
        store.chat(3, 'Synthetic unselected', 'private', None, False)
        store.db.execute("INSERT INTO messages(chat_id,id,date,text) VALUES(3,1,1,'synthetic archive')")
        store.db.commit(); store.db.close()
        with patch('builtins.input', return_value=''), patch('builtins.print'):
            with self.assertRaises(macos_setup.SetupError):
                macos_setup.selected_archive_setup(self.layout, 2, consent=True)
        store = Store(path)
        self.assertEqual(store.db.execute('SELECT count(*) FROM messages').fetchone()[0], 1)
        store.db.close()
        with patch('builtins.input', return_value='ОЧИСТИТЬ'), patch('builtins.print'):
            macos_setup.selected_archive_setup(self.layout, 2, consent=True)
        store = Store(path)
        self.assertEqual(store.db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)
        self.assertEqual(store.meta('selected_storage'), '1'); store.db.close()

    def test_cloud_online_check_does_not_request_inference(self):
        with patch.object(macos_setup, 'telegram_identity', return_value=1), \
                patch.object(macos_setup, 'check_bot', return_value=(MagicMock(), {'username': 'synthetic'})), \
                patch.object(macos_setup, 'commands'), patch.object(macos_setup, 'model_check') as local, \
                patch('tg_assistant.glm_api.send') as cloud:
            # asyncio.run expects an awaitable; use the real coroutine shape.
            async def identity(*_): return 1
            with patch.object(macos_setup, 'telegram_identity', side_effect=identity):
                macos_setup.online_check(self.layout, cloud_bundle())
            local.assert_not_called(); cloud.assert_not_called()
