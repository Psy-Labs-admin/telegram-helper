import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tg_assistant import amp_model, bot, runtime, credentials
from tg_assistant.config import Settings


class Runtime(unittest.TestCase):
    def test_platform_data_defaults_and_override(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, 'home', return_value=Path('/home/test')):
            with patch.object(runtime.sys, 'platform', 'darwin'):
                self.assertEqual(runtime.data_dir(), Path('/home/test/Library/Application Support/Telegram Reader/data'))
                self.assertFalse(runtime.data_dir().exists())
            with patch.object(runtime.sys, 'platform', 'linux'):
                self.assertEqual(runtime.data_dir(), Path('/var/lib/telegram-helper'))
            with patch.dict(os.environ, {'TG_DATA_DIR': '~/custom', 'HOME': '/home/test'}):
                self.assertEqual(runtime.data_dir(), Path('/home/test/custom'))

    def test_binary_discovery_and_explicit_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'amp'; binary.write_text('#!/bin/sh\n'); binary.chmod(0o700)
            with patch.dict(os.environ, {}, clear=True), patch.object(runtime.shutil, 'which', return_value=str(binary)):
                self.assertEqual(runtime.amp_binary(), binary.resolve())
                with patch.dict(os.environ, {'TG_AMP_BINARY': str(root / 'missing')}):
                    with self.assertRaisesRegex(RuntimeError, 'TG_AMP_BINARY'):
                        runtime.amp_binary()
                with patch.dict(os.environ, {'TG_AMP_BINARY': str(binary)}):
                    self.assertEqual(runtime.amp_binary(fallback=root / 'missing'), binary.resolve())
            home_binary = root / '.amp/bin/amp'
            home_binary.parent.mkdir(parents=True); home_binary.write_text('#!/bin/sh\n'); home_binary.chmod(0o700)
            with patch.dict(os.environ, {}, clear=True), patch.object(Path, 'home', return_value=root), patch.object(runtime.shutil, 'which', return_value=None):
                self.assertEqual(runtime.amp_binary(), home_binary.resolve())

    def test_child_environment_and_shared_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            binary = base / 'bin/amp'; binary.parent.mkdir(); binary.write_text('#!/bin/sh\n'); binary.chmod(0o700)
            node = base / 'node/bin/node'; node.parent.mkdir(parents=True); node.touch()
            with patch.dict(os.environ, {'SECRET_TOKEN': 'must-not-pass', 'PATH': '/untrusted/path'}, clear=True), patch.object(amp_model, 'BINARY', str(binary)), patch.object(runtime.shutil, 'which', return_value=str(node)):
                env = amp_model.child_env(base / 'run', 'key')
                cleanup = amp_model.child_env(base, 'key', profile_base=base)
                self.assertEqual(env['XDG_CONFIG_HOME'], cleanup['XDG_CONFIG_HOME'])
                self.assertEqual(env['XDG_CACHE_HOME'], cleanup['XDG_CACHE_HOME'])
                self.assertEqual(env['HOME'], str(base / 'run'))
                self.assertEqual(env['AMP_API_KEY'], 'key')
                self.assertNotIn('SECRET_TOKEN', env)
                self.assertNotIn('/untrusted/path', env['PATH'])
                self.assertIn(str(binary.resolve().parent), env['PATH'].split(os.pathsep))
                self.assertIn(str(node.resolve().parent), env['PATH'].split(os.pathsep))
                self.assertIn('/opt/homebrew/bin', env['PATH'].split(os.pathsep))

    def test_bot_creates_data_before_opening_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / 'new/data'
            locks = []
            def stop(lock, flags):
                locks.append(lock)
                raise RuntimeError('stop-before-config')
            with patch.object(bot, 'data_dir', return_value=data), patch.object(bot, 'get_timezone'), patch.dict(os.environ, {}, clear=True), patch.object(bot.fcntl, 'flock', side_effect=stop):
                with self.assertRaisesRegex(RuntimeError, 'stop-before-config'):
                    bot.main()
            for lock in locks:
                lock.close()
            self.assertTrue((data / 'bot.lock').exists())

    def test_custom_mapping_cache_and_wrong_mapping(self):
        response = SimpleNamespace(status_code=200, json=lambda: {'data': {'status': 'active', 'slug': 'tg-assistant', 'designated_version': {'system_prompt': 'prompt'}}})
        custom = 'telegram-helper/tg-assistant -> @preset/tg-assistant'
        env = {'XDG_CONFIG_HOME': '/profile'}
        routing = json.dumps([{'active': True, 'config': {'modelMapping': custom}}])
        with patch.dict(os.environ, {'TG_AMP_MODEL_MAPPING': custom}, clear=True), patch.dict(amp_model._routing, {'at': 0.0, 'prompt': '', 'marker': None}, clear=True), patch.object(amp_model, 'resolved_binary', return_value=Path('/amp')), patch.object(amp_model, 'private_run', return_value=routing) as private, patch.object(amp_model.requests, 'get', return_value=response) as get, patch.object(amp_model.time, 'monotonic', return_value=1.0):
            self.assertEqual(amp_model.verified_prompt(Path('/work'), env, 'key'), 'prompt')
            self.assertEqual(amp_model.verified_prompt(Path('/work'), env, 'key'), 'prompt')
            self.assertEqual(private.call_count, 1)
            self.assertEqual(get.call_count, 1)
            amp_model.verified_prompt(Path('/work'), env, 'new-key')
            self.assertEqual(private.call_count, 2)
            with patch.dict(os.environ, {'TG_AMP_MODEL_MAPPING': 'wrong'}):
                with self.assertRaisesRegex(RuntimeError, 'routing not verified'):
                    amp_model.verified_prompt(Path('/work'), env, 'key')
            self.assertEqual(get.call_count, 2)

    def test_login_saves_to_input_config_only(self):
        for name in ('login', 'login_qr'):
            with self.subTest(script=name), tempfile.TemporaryDirectory() as directory:
                spec = importlib.util.spec_from_file_location('test_' + name, Path(__file__).resolve().parents[1] / 'scripts' / (name + '.py'))
                module = importlib.util.module_from_spec(spec)
                # The QR dependency is optional; fake it rather than requiring it for tests.
                with patch.dict(sys.modules, {'qrcode': SimpleNamespace(make=None)}):
                    spec.loader.exec_module(module)
                config = Path(directory) / 'selected.env'; config.write_text('other=value\n')
                client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True), get_me=AsyncMock(return_value=SimpleNamespace(phone='123')), session=SimpleNamespace(save=lambda: 'session-secret'))
                qr = SimpleNamespace(url='tg://secret', expires=SimpleNamespace(isoformat=lambda: 'date'), wait=AsyncMock())
                client.qr_login = AsyncMock(return_value=qr)
                with patch.object(credentials.sys, 'platform', 'linux'), patch.dict(os.environ, {'TG_CONFIG_FILE': str(config)}), patch.object(module, 'load_settings', return_value=Settings('+123', 1, 'hash', '')) as load, patch.object(module, 'TelegramClient', return_value=client), patch('builtins.print') as output:
                    if name == 'login_qr':
                        with patch.object(module.qrcode, 'make', return_value=SimpleNamespace(save=lambda path: Path(path).write_bytes(b'qr'))):
                            asyncio.run(module.main())
                    else:
                        asyncio.run(module.main())
                    load.assert_called_once_with(config)
                    self.assertFalse(any('session-secret' in str(call) for call in output.call_args_list))
                self.assertEqual(config.read_text(), 'other=value\ntg_session=session-secret\n')
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
