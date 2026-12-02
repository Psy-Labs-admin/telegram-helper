import json
import os
from pathlib import Path
import signal
import socket
import tempfile
import subprocess
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

from tg_assistant.local_ollama import Client, OwnedServer, LocalOllamaError, HOST, MAX_RESPONSE, server_environment

DIGEST = 'a' * 64
TAGS = {'models': [{'name': 'qwen3:14b', 'digest': DIGEST}]}
SHOW = {'capabilities': ['completion', 'tools'], 'model_info': {'general.architecture': 'qwen3', 'qwen3.context_length': 40960}}


class ClientTests(unittest.TestCase):
    def client(self):
        return Client('qwen3:14b', DIGEST)

    def test_external_hosts_and_cloud_tags_rejected(self):
        for host in ['https://example.com', 'http://localhost:11435', HOST + '/', 'http://127.0.0.1:11434', 'http://127.0.0.1:11435@evil.com']:
            with self.assertRaises(LocalOllamaError):
                Client('qwen3:14b', DIGEST, host)
        for model in ['qwen3:cloud', 'alias-cloud:latest', 'qwen3', '../qwen:14b', 'host/qwen:14b']:
            with self.assertRaises(LocalOllamaError):
                Client(model, DIGEST)
        with self.assertRaises(LocalOllamaError):
            Client('qwen3:14b', '')

    def test_environment_and_no_proxy_netrc(self):
        with patch.dict(os.environ, {'TG_OLLAMA_MODEL': 'qwen3:14b', 'TG_OLLAMA_DIGEST': 'sha256:' + DIGEST, 'HTTPS_PROXY': 'https://example.com', 'TG_OLLAMA_HOST': HOST}):
            with Client.from_environment() as client:
                self.assertFalse(client.session.trust_env)
                self.assertEqual(client.digest, DIGEST)

    def test_verify_and_chat_options(self):
        with self.client() as client, patch.object(client, '_request', side_effect=[TAGS, SHOW, TAGS, {'done': True, 'message': {'role': 'assistant', 'content': 'ok'}}]) as request:
            result = client.chat([{'role': 'user', 'content': 'synthetic'}], [])
            self.assertEqual(result['message']['content'], 'ok')
            payload = request.call_args.args[2]
            self.assertEqual(payload['options']['num_ctx'], 32768)
            self.assertEqual(payload['options']['num_predict'], 2048)
            self.assertFalse(payload['think'])
            self.assertFalse(payload['stream'])
            self.assertEqual(request.call_count, 4)

    def test_verify_rejects_alias_remote_digest_and_capabilities(self):
        bad_tags = [
            {'models': []},
            {'models': None},
            {'models': [{'name': 'alias:latest', 'digest': DIGEST}]},
            {'models': [{'name': 'qwen3:14b', 'digest': 'b' * 64}]},
            {'models': [{'name': 'qwen3:14b', 'digest': DIGEST, 'remote_host': 'cloud.example'}]},
        ]
        for tags in bad_tags:
            with self.client() as client, patch.object(client, '_request', return_value=tags):
                with self.assertRaises(LocalOllamaError):
                    client.verify()
        for show in [{'capabilities': ['completion'], 'model_info': SHOW['model_info']}, {'capabilities': ['completion', 'tools'], 'model_info': {'general.architecture': 'qwen3', 'qwen3.context_length': 4096}}]:
            with self.client() as client, patch.object(client, '_request', side_effect=[TAGS, show]):
                with self.assertRaises(LocalOllamaError):
                    client.verify()
        with self.client() as client, patch.object(client, '_request', side_effect=[TAGS, SHOW, bad_tags[3]]):
            with self.assertRaises(LocalOllamaError):
                client.verify()

    def response(self, status=200, payload=None, chunks=None):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = status
        response.iter_content.return_value = chunks if chunks is not None else [json.dumps(payload).encode()]
        return response

    def test_redirects_limits_remote_and_secret_free_errors(self):
        for response in [self.response(302, {}), self.response(500, {'error': 'SECRET'}), self.response(payload={'remote_model': 'cloud'}), self.response(chunks=[b'x' * (MAX_RESPONSE + 1)]), self.response(chunks=[b'not json SECRET'])]:
            with self.client() as client, patch.object(client.session, 'request', return_value=response) as request:
                with self.assertRaises(LocalOllamaError) as error:
                    client._request('GET', '/api/tags')
                self.assertNotIn('SECRET', str(error.exception))
                self.assertFalse(request.call_args.kwargs['allow_redirects'])
                self.assertEqual(request.call_args.kwargs['timeout'], (1, 2))
        with self.client() as client, patch.object(client.session, 'request') as request:
            with self.assertRaises(LocalOllamaError):
                client._request('POST', '/api/chat', {'data': 'a' * 24001})
            request.assert_not_called()


class ServerTests(unittest.TestCase):
    def test_server_from_environment_and_safe_env(self):
        with patch.dict(os.environ, {'TG_OLLAMA_BINARY': '/synthetic/ollama', 'TG_OLLAMA_MODELS': '/synthetic/models', 'TG_OLLAMA_HOST': HOST, 'OLLAMA_API_KEY': 'SECRET'}):
            server = OwnedServer.from_environment(Path('/synthetic/runtime'))
            self.assertEqual(server.binary, Path('/synthetic/ollama'))
            self.assertEqual(server.models, Path('/synthetic/models'))
            self.assertEqual(server.env['OLLAMA_HOST'], HOST)
            self.assertNotIn('SECRET', str(server.env))

    def test_server_environment_has_no_inherited_keys(self):
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'SECRET', 'HTTPS_PROXY': 'SECRET', 'OLLAMA_API_KEY': 'SECRET'}):
            environment = server_environment(Path('/synthetic/models'), Path('/synthetic/runtime'))
        self.assertNotIn('SECRET', str(environment))
        self.assertEqual(environment['OLLAMA_NO_CLOUD'], '1')
        self.assertEqual(environment['OLLAMA_HOST'], HOST)
        self.assertEqual(environment['OLLAMA_NUM_PARALLEL'], '1')
        self.assertEqual(environment['HOME'], '/synthetic/runtime')

    def test_busy_port_never_attaches_or_spawns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'ollama'; binary.write_text('synthetic'); binary.chmod(0o700)
            server = OwnedServer(binary, root, root / 'runtime')
            with patch('tg_assistant.local_ollama.socket.socket') as socket_mock, patch('tg_assistant.local_ollama.subprocess.Popen') as popen:
                socket_mock.return_value.__enter__.return_value.bind.side_effect = OSError('busy')
                with self.assertRaises(LocalOllamaError):
                    server.start()
                popen.assert_not_called()

    def test_start_owned_wrapper_and_stop_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'ollama'; binary.write_text('synthetic'); binary.chmod(0o700)
            process = MagicMock(pid=999999)
            process.poll.return_value = None
            response = MagicMock(status_code=200)
            response.__enter__.return_value = response
            with patch('tg_assistant.local_ollama.subprocess.Popen', return_value=process) as popen, patch('tg_assistant.local_ollama.socket.socket'), patch('tg_assistant.local_ollama.requests.Session') as session, patch('tg_assistant.local_ollama.os.killpg') as kill:
                session.return_value.get.return_value = response
                server = OwnedServer(binary, root, root / 'runtime').start()
                watch = server._watch
                self.assertTrue(popen.call_args.kwargs['start_new_session'])
                self.assertEqual(popen.call_args.kwargs['env']['OLLAMA_NO_CLOUD'], '1')
                self.assertFalse(session.return_value.trust_env)
                self.assertFalse(session.return_value.get.call_args.kwargs['allow_redirects'])
                server.stop()
                self.assertEqual(kill.call_args_list[0].args, (999999, signal.SIGTERM))
                self.assertEqual(kill.call_args_list[1].args, (999999, signal.SIGKILL))
                with self.assertRaises(OSError):
                    os.fstat(watch)

    def test_parent_eof_kills_synthetic_daemon_and_descendant(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pidfile = root / 'pid'
            binary = root / 'synthetic-ollama'
            script = '#!' + sys.executable + '\nimport subprocess,time\nfrom pathlib import Path\nchild=subprocess.Popen(["/bin/sleep","60"])\nPath(' + repr(str(pidfile)) + ').write_text(str(child.pid))\ntime.sleep(60)\n'
            binary.write_text(script); binary.chmod(0o700)
            read, write = os.pipe()
            process = subprocess.Popen([sys.executable, '-m', 'tg_assistant.local_ollama', '--watch', str(read), str(binary)], env=server_environment(root, root), pass_fds=(read,), start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.close(read)
            try:
                deadline = time.monotonic() + 5
                while not pidfile.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(pidfile.exists(), 'Synthetic daemon did not start')
                descendant = int(pidfile.read_text())
                os.close(write); write = None
                self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(descendant)], capture_output=True, text=True).stdout.strip()
                    if not state or state.startswith('Z'):
                        break
                    time.sleep(.02)
                else:
                    self.fail('Synthetic model runner survived owner EOF')
            finally:
                if write is not None:
                    os.close(write)
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)

    def test_symlink_runtime_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'ollama'; binary.write_text('synthetic'); binary.chmod(0o700)
            link = root / 'runtime'; link.symlink_to(root, target_is_directory=True)
            with self.assertRaises(LocalOllamaError):
                OwnedServer(binary, root, link).start()


if __name__ == '__main__':
    unittest.main()
