"""Panel lifecycle uses a temporary synthetic installation, never real credentials."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tg_assistant import panel
from tg_assistant.macos import Layout
from tg_assistant.store import Store


class PanelLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.layout = Layout(root=self.tmp.name)
        self.folder = panel.directory(self.layout)
        self.session = dict(app=panel.APP, version=1, port=12345, token='a'*64, build='synthetic')

    def test_atomic_session_is_private_and_round_trips(self):
        path = self.folder / 'session.json'
        panel._write_session(path, self.session)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(panel.read_session(path), self.session)
        self.assertEqual(list(self.folder.glob('.session-*')), [])

    def test_refuses_symlink_world_readable_hardlink_or_malformed_session(self):
        path = self.folder / 'session.json'
        target = self.folder / 'target'
        panel._write_session(target, self.session)
        path.symlink_to(target)
        with self.assertRaises(OSError): panel.read_session(path)
        path.unlink()
        os.link(target, path)
        with self.assertRaises(panel.PanelError): panel.read_session(path)
        path.unlink()
        panel._write_session(path, self.session)
        path.chmod(0o644)
        with self.assertRaises(panel.PanelError): panel.read_session(path)
        path.chmod(0o600)
        path.write_text('{"token":"SYNTHETIC_PRIVATE"}')
        with self.assertRaises(panel.PanelError) as error: panel.read_session(path)
        self.assertNotIn('SYNTHETIC_PRIVATE', str(error.exception))

    def test_refuses_symlink_runtime_directory(self):
        self.folder.rmdir()
        target = Path(self.tmp.name) / 'elsewhere'
        target.mkdir(mode=0o700)
        self.folder.symlink_to(target, target_is_directory=True)
        with self.assertRaises(panel.PanelError): panel.directory(self.layout)

    def test_open_uses_browser_fragment_without_printing_token(self):
        with patch.object(panel, 'ensure_running', return_value=self.session), \
             patch.object(panel.webbrowser, 'open', return_value=True) as browser, \
             patch('builtins.print') as output:
            self.assertEqual(panel.main(['open', '--root', self.tmp.name]), 0)
        self.assertEqual(browser.call_args.args[0], 'http://127.0.0.1:12345/#token='+'a'*64)
        self.assertNotIn('a'*64, str(output.call_args_list))

    def test_simultaneous_launches_reuse_one_authenticated_listener(self):
        store = Store(self.layout.data / 'messages.sqlite3')
        store.require_selected_storage(999)
        store.db.close()
        sessions = []
        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                sessions = list(executor.map(lambda _: panel.ensure_running(self.layout), range(2)))
            self.assertEqual(sessions[0], sessions[1])
            self.assertTrue(panel._request(sessions[0]))
            self.assertEqual(panel.ensure_running(self.layout), sessions[0])
            invalid = dict(sessions[0], token='b'*64)
            self.assertFalse(panel._request(invalid))
        finally:
            if sessions:
                panel._request(sessions[0], close=True)
                deadline = time.monotonic()+5
                while (self.folder/'session.json').exists() and time.monotonic()<deadline:
                    time.sleep(.05)
        self.assertFalse((self.folder/'session.json').exists())

    def test_health_never_accepts_a_different_app(self):
        from unittest.mock import MagicMock
        connection = MagicMock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = json.dumps(
            {'ok': True, 'app': 'unrelated', 'version': 1}).encode()
        with patch.object(panel.http.client, 'HTTPConnection', return_value=connection):
            self.assertFalse(panel._request(self.session))
        self.assertEqual(connection.call_args_list, [])
        connection.close.assert_called_once()

    def test_startup_failure_shows_only_exit_code(self):
        from unittest.mock import MagicMock
        child = MagicMock(returncode=1)
        child.poll.return_value = 1
        with patch.object(panel.subprocess, 'Popen', return_value=child) as spawn, \
             patch.object(panel.time, 'sleep'):
            with self.assertRaisesRegex(panel.PanelError, 'код 1') as error:
                panel.ensure_running(self.layout)
        self.assertNotIn('token', str(error.exception))
        self.assertEqual(set(spawn.call_args.kwargs['env']), {'PATH', 'LANG', 'PYTHONPATH'})

    def test_startup_timeout_is_distinct_from_process_exit(self):
        from unittest.mock import MagicMock
        child = MagicMock()
        child.poll.return_value = None
        with patch.object(panel.subprocess, 'Popen', return_value=child), \
             patch.object(panel.time, 'monotonic', side_effect=[0, 13]), \
             patch.object(panel, '_acquire'):
            with self.assertRaisesRegex(panel.PanelError, '12 секунд'):
                panel.ensure_running(self.layout)

    def test_loopback_server_startup_does_not_resolve_hostname(self):
        from tg_assistant import panel_server
        store = Store(self.layout.data / 'messages.sqlite3')
        store.require_selected_storage(999)
        store.db.close()
        with patch('socket.getfqdn', side_effect=AssertionError('Reverse DNS must not run')):
            server = panel_server.make_server(self.layout.data / 'messages.sqlite3', 'synthetic-token-' * 4)
        try:
            self.assertEqual(server.server_name, '127.0.0.1')
            self.assertEqual(server.server_port, server.server_address[1])
        finally:
            server.server_close()

    def test_installed_panel_imports_in_scrubbed_environment(self):
        probe = (
            'import sys\n'
            'try:\n'
            ' from tg_assistant import panel, panel_server\n'
            'except BaseException as error:\n'
            ' print(type(error).__name__)\n'
            ' sys.exit(1)\n'
        )
        # Keep the venv executable spelling. Resolving its symlink would launch
        # base Python and lose the installation's site-packages.
        result = subprocess.run([sys.executable, '-c', probe], cwd=self.tmp.name,
                                env={'PATH': '/usr/bin:/bin', 'LANG': 'en_US.UTF-8'},
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, timeout=12)
        self.assertEqual(result.returncode, 0,
                         'Panel dependency import failed in scrubbed environment: ' + result.stdout.strip())
