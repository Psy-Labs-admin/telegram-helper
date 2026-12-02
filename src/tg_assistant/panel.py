"""Open the local metadata/settings panel without unlocking or reading credentials."""
import argparse
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from zoneinfo import ZoneInfo

from .macos import Layout

LIFETIME = 12 * 60 * 60
APP = 'telegram-reader-panel'


class PanelError(RuntimeError):
    pass


def directory(layout):
    path = layout.root / 'panel'
    if not layout.root.is_dir():
        raise PanelError('Сначала настройте бота через setup-macos.command.')
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PanelError('Не удалось проверить доступ к папке панели.')
    return path


def _open_private(path, *, create=False):
    flags = (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY) | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        os.close(fd)
        raise PanelError('Не удалось проверить служебный файл панели.')
    return fd


def build_id():
    root = Path(__file__).parent
    files = [root / name for name in ('panel.py', 'panel_server.py', 'chat_settings.py', 'forum.py', 'store.py',
                                    'opportunity_view.py', 'opportunities.py', 'approval.py', 'topic_summary.py', 'digest_content.py',
                                    'report_results.py', 'report_coverage.py', 'opportunity_actions.py', 'retention.py', 'digests.py',
                                    'summary_continuation.py', 'extraction_correction.py', 'compact_offers.py')]
    files += sorted((root / 'panel_static').glob('*'))
    digest = hashlib.sha256()
    for path in files:
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def read_session(path):
    try:
        fd = _open_private(path)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise PanelError('Служебный файл панели повреждён.')
    try:
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get('app') != APP or value.get('version') != 1
                or type(value.get('port')) is not int or not 0 < value['port'] < 65536
                or not isinstance(value.get('token'), str) or len(value['token']) != 64
                or any(c not in '0123456789abcdef' for c in value['token'])
                or not isinstance(value.get('build'), str)):
            raise ValueError()
        return value
    except (ValueError, TypeError):
        raise PanelError('Служебный файл панели повреждён. Удалите его после закрытия панели.') from None


def _write_session(path, session):
    fd, temporary = tempfile.mkstemp(prefix='.session-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(session, stream)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _request(session, *, close=False):
    connection = http.client.HTTPConnection('127.0.0.1', session['port'], timeout=2)
    try:
        origin = f"http://127.0.0.1:{session['port']}"
        headers = {'Authorization': 'Bearer ' + session['token']}
        if close:
            headers.update({'Origin': origin, 'Content-Type': 'application/json'})
        connection.request('POST' if close else 'GET', '/api/close' if close else '/api/health',
                           body=b'{}' if close else None, headers=headers)
        response = connection.getresponse()
        body = response.read(4097)
        if response.status != 200 or len(body) > 4096:
            return False
        data = json.loads(body)
        return (data == {'ok': True} if close else data == {'ok': True, 'app': APP, 'version': 1})
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _acquire(fd, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise PanelError('Панель уже запускается. Повторите открытие через несколько секунд.') from None
            time.sleep(.1)


def _timezone(layout):
    # local.json holds public runtime options; never read the vault or .env.
    value = json.loads(layout.settings.read_text(encoding='utf-8')) if layout.settings.exists() else {}
    timezone = value.get('timezone', 'Europe/Moscow')
    ZoneInfo(timezone)
    return timezone


def ensure_running(layout):
    folder = directory(layout)
    fd = _open_private(folder / 'launch.lock', create=True)
    try:
        _acquire(fd)
        session = read_session(folder / 'session.json')
        if session and _request(session):
            if session['build'] == build_id():
                return session
            if not _request(session, close=True):
                raise PanelError('Не удалось закрыть прежнюю панель для обновления.')
        # A lifetime lock prevents duplicate listeners even if a startup was interrupted.
        child = subprocess.Popen([str(layout.python), '-m', 'tg_assistant.panel', 'serve',
                                  '--root', str(layout.root), '--project', str(layout.project)],
                                 cwd=layout.project, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, close_fds=True,
                                 env={'PATH': '/usr/bin:/bin', 'LANG': 'en_US.UTF-8',
                                      'PYTHONPATH': str(layout.project / 'src')})
        # Reap the child when embedded in a long-lived caller; the short launcher
        # can still exit without stopping the detached panel.
        threading.Thread(target=child.wait, daemon=True).start()
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            time.sleep(.15)
            candidate = read_session(folder / 'session.json')
            if candidate and candidate['build'] == build_id() and _request(candidate):
                return candidate
            if child.poll() is not None:
                raise PanelError('Процесс панели завершился при запуске '
                                 f'(код {child.returncode}). Повторите установку через install-macos.command.')
        raise PanelError('Процесс панели не ответил на локальную проверку за 12 секунд. '
                         'Повторите открытие панели.')
    finally:
        os.close(fd)


def serve(layout):
    from .panel_server import make_server
    folder = directory(layout)
    fd = _open_private(folder / 'lifetime.lock', create=True)
    server = None
    timer = None
    session = None
    try:
        _acquire(fd, timeout=5)
        token = secrets.token_hex(32)
        server = make_server(layout.data / 'messages.sqlite3', token, timezone=_timezone(layout))
        session = {'app': APP, 'version': 1, 'port': server.server_address[1],
                   'token': token, 'build': build_id()}
        _write_session(folder / 'session.json', session)
        timer = threading.Timer(LIFETIME, server.shutdown)
        timer.daemon = True
        timer.start()
        server.serve_forever(poll_interval=.2)
    finally:
        if timer:
            timer.cancel()
        if server:
            server.server_close()
        if session:
            current = read_session(folder / 'session.json')
            if current and current['token'] == session['token']:
                (folder / 'session.json').unlink(missing_ok=True)
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('open', 'serve', 'stop'), nargs='?', default='open')
    parser.add_argument('--root')
    parser.add_argument('--project')
    args = parser.parse_args(argv)
    os.umask(0o077)
    layout = Layout(root=args.root, project=args.project)
    try:
        if args.command == 'serve':
            serve(layout)
        elif args.command == 'stop':
            session = read_session(directory(layout) / 'session.json')
            if session and _request(session) and not _request(session, close=True):
                raise PanelError('Не удалось закрыть панель.')
            print('Панель закрыта. Бот продолжает работать.')
        else:
            session = ensure_running(layout)
            url = f"http://127.0.0.1:{session['port']}/#token={session['token']}"
            if not webbrowser.open(url, new=2):
                raise PanelError('Панель запущена, но браузер не открылся. Повторите open-panel.command.')
            print('Панель открыта в браузере. Это окно можно закрыть.')
        return 0
    except KeyboardInterrupt:
        return 0
    except PanelError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print('Не удалось открыть панель. Проверьте настройку бота и повторите запуск.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
