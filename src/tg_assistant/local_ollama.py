"""Strict loopback-only Ollama transport and application-owned server.

No model pulls or cloud fallback occur here. The watchdog wrapper gives the
server the lifetime of its owning setup process or application supervisor.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time

import requests

HOST = 'http://127.0.0.1:11435'
CONTEXT = 32768
MAX_RESPONSE = 2 * 1024 * 1024
MAX_REQUEST = 24000


class LocalOllamaError(RuntimeError):
    """User-facing error without prompts, credentials, or response bodies."""


def _host(value):
    if value != HOST:
        raise LocalOllamaError('Локальная модель должна использовать 127.0.0.1:11435.')
    return value


def _model(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]+:[a-zA-Z0-9_.-]+', value) or 'cloud' in value.lower():
        raise LocalOllamaError('Разрешена только явно выбранная локальная модель.')
    return value


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch(r'(sha256:)?[0-9a-f]{64}', value):
        raise LocalOllamaError('Не задан проверенный SHA256 локальной модели.')
    return value.removeprefix('sha256:')


def _remote(value):
    if isinstance(value, dict):
        return any((key in {'remote_host', 'remote_model'} and bool(item)) or _remote(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_remote(item) for item in value)
    return False


class Client:
    def __init__(self, model, digest, host=HOST):
        self.host = _host(host)
        self.model = _model(model)
        self.digest = _digest(digest)
        self.session = requests.Session()
        self.session.trust_env = False  # Disable proxies and .netrc credentials.

    @classmethod
    def from_environment(cls):
        return cls(os.environ.get('TG_OLLAMA_MODEL', 'qwen3:14b'), os.environ.get('TG_OLLAMA_DIGEST', ''), os.environ.get('TG_OLLAMA_HOST', HOST))

    def _request(self, method, path, payload=None):
        encoded = None if payload is None else json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if encoded is not None and len(encoded) > MAX_REQUEST:
            raise LocalOllamaError('Запрос превышает размер контекста локальной модели.')
        inference = path == '/api/chat'
        deadline = time.monotonic() + (180 if inference else 3)
        try:
            with self.session.request(method, self.host + path, data=encoded, headers={'Content-Type': 'application/json'}, timeout=(3, 180) if inference else (1, 2), stream=True, allow_redirects=False) as response:
                if response.status_code != 200:
                    raise LocalOllamaError('Локальная модель вернула ошибку; облачный сервис не используется.')
                parts, size = [], 0
                for chunk in response.iter_content(16384):
                    if time.monotonic() > deadline:
                        raise LocalOllamaError('Локальная модель не ответила вовремя.')
                    size += len(chunk)
                    if size > MAX_RESPONSE:
                        raise LocalOllamaError('Ответ локальной модели слишком большой.')
                    parts.append(chunk)
                result = json.loads(b''.join(parts))
                if not isinstance(result, dict) or 'error' in result or _remote(result):
                    raise LocalOllamaError('Некорректный ответ локальной модели.')
                return result
        except (requests.RequestException, ValueError, UnicodeError) as exc:
            raise LocalOllamaError('Локальная модель недоступна или вернула некорректный ответ.') from None

    def verify(self):
        tags = self._request('GET', '/api/tags')
        entries = tags.get('models')
        if not isinstance(entries, list):
            raise LocalOllamaError('Некорректный список локальных моделей.')
        candidates = [entry for entry in entries if isinstance(entry, dict) and entry.get('name') == self.model]
        if len(candidates) != 1 or _remote(candidates[0]) or _digest(candidates[0].get('digest')) != self.digest:
            raise LocalOllamaError('Локальная модель отсутствует или её SHA256 изменился.')
        metadata = self._request('POST', '/api/show', {'model': self.model})
        capabilities = metadata.get('capabilities', [])
        info = metadata.get('model_info', {})
        architecture = info.get('general.architecture') if isinstance(info, dict) else None
        length = info.get(str(architecture) + '.context_length', 0) if isinstance(info, dict) else 0
        if not isinstance(capabilities, list) or not {'completion', 'tools'}.issubset(capabilities) or not isinstance(length, int) or length < CONTEXT:
            raise LocalOllamaError('Модель не поддерживает необходимые инструменты и контекст 32K.')
        # Recheck the tag after show: no switch to an alias during verification.
        check = self._request('GET', '/api/tags')
        entries = check.get('models')
        if not isinstance(entries, list):
            raise LocalOllamaError('Некорректный список локальных моделей.')
        matches = [entry for entry in entries if isinstance(entry, dict) and entry.get('name') == self.model]
        if len(matches) != 1 or _digest(matches[0].get('digest')) != self.digest:
            raise LocalOllamaError('Локальная модель изменилась во время проверки.')
        return metadata

    def chat(self, messages, tools):
        self.verify()
        result = self._request('POST', '/api/chat', {'model': self.model, 'messages': messages, 'tools': tools, 'stream': False, 'think': False, 'keep_alive': '5m', 'options': {'num_ctx': CONTEXT, 'num_predict': 2048, 'temperature': 0.2}})
        if not isinstance(result.get('message'), dict) or result.get('done') is not True:
            raise LocalOllamaError('Локальная модель вернула неполный ответ.')
        return result

    def close(self):
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def server_environment(models, runtime_dir):
    """Fresh, non-secret environment; never inherit cloud auth or proxies."""
    return {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'HOME': str(runtime_dir), 'TMPDIR': str(runtime_dir), 'OLLAMA_HOST': HOST, 'OLLAMA_MODELS': str(models), 'OLLAMA_NO_CLOUD': '1', 'OLLAMA_NUM_PARALLEL': '1', 'OLLAMA_MAX_LOADED_MODELS': '1', 'OLLAMA_CONTEXT_LENGTH': str(CONTEXT), 'OLLAMA_KEEP_ALIVE': '5m'}


class OwnedServer:
    def __init__(self, binary, models, runtime_dir, host=HOST):
        self.host = _host(host)
        self.binary = Path(binary)
        self.models = Path(models)
        self.runtime_dir = Path(runtime_dir)
        self.process = None
        self._watch = None

    @classmethod
    def from_environment(cls, runtime_dir):
        return cls(os.environ.get('TG_OLLAMA_BINARY', ''), os.environ.get('TG_OLLAMA_MODELS', ''), runtime_dir, os.environ.get('TG_OLLAMA_HOST', HOST))

    @property
    def env(self):
        return server_environment(self.models, self.runtime_dir)

    def start(self, timeout=30):
        if self.process is not None:
            raise LocalOllamaError('Локальный сервер уже запущен этим приложением.')
        if not self.binary.is_absolute() or not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            raise LocalOllamaError('Установите локальный исполняемый файл Ollama.')
        if not self.models.is_absolute() or not self.models.is_dir() or not self.runtime_dir.is_absolute():
            raise LocalOllamaError('Не задан каталог локальных моделей.')
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.runtime_dir.is_symlink() or self.runtime_dir.stat().st_uid != os.getuid():
            raise LocalOllamaError('Небезопасный каталог локального сервера.')
        self.runtime_dir.chmod(0o700)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(('127.0.0.1', 11435))
        except OSError:
            raise LocalOllamaError('Порт локальной модели занят; подключение к чужому серверу запрещено.') from None
        read_fd, write_fd = os.pipe()
        try:
            self.process = subprocess.Popen([sys.executable, '-m', __name__, '--watch', str(read_fd), str(self.binary)], env=self.env, pass_fds=(read_fd,), start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._watch = write_fd
        except BaseException:
            os.close(write_fd)
            raise
        finally:
            os.close(read_fd)
        session = requests.Session()
        session.trust_env = False
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise LocalOllamaError('Не удалось запустить локальный сервер Ollama.')
                try:
                    with session.get(self.host + '/api/version', timeout=(1, 1), allow_redirects=False, stream=True) as response:
                        if response.status_code == 200:
                            time.sleep(0.15)
                            if self.process.poll() is None:
                                return self
                except requests.RequestException:
                    pass
                time.sleep(0.1)
            raise LocalOllamaError('Локальный сервер Ollama не запустился вовремя.')
        except BaseException:
            self.stop()
            raise
        finally:
            session.close()

    def stop(self):
        process, self.process = self.process, None
        if process is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    pass
                if sig == signal.SIGTERM:
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
            process.wait(timeout=3)
        if self._watch is not None:
            os.close(self._watch)
            self._watch = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *args):
        self.stop()


def _watch_server(fd, binary):
    def watch():
        try:
            while os.read(fd, 1):
                pass
        finally:
            os.killpg(os.getpgrp(), signal.SIGKILL)
    threading.Thread(target=watch, daemon=True).start()
    try:
        daemon = subprocess.Popen([binary, 'serve'], stdin=subprocess.DEVNULL)
        return daemon.wait()
    finally:
        # Runner descendants must not survive a failed server either.
        os.killpg(os.getpgrp(), signal.SIGKILL)


if __name__ == '__main__':
    if len(sys.argv) != 4 or sys.argv[1] != '--watch':
        raise SystemExit(2)
    raise SystemExit(_watch_server(int(sys.argv[2]), sys.argv[3]))
