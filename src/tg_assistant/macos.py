"""Mac paths and manual unlock lifecycle; secrets are never read by offline checks."""
import argparse
import json
import os
import plistlib
import resource
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SERVICES = ('collector', 'bot')
MODEL = 'qwen3:14b'
MODEL_DIGEST = 'bdbd181c33f2ed1b31c972991882db3cf4d192569092138a7d29e973cd9debe8'
MIN_DATA_FREE = 5 * 1024**3
MIN_DOWNLOAD_FREE = 20 * 1024**3


class Layout:
    def __init__(self, root=None, project=None):
        self.root = Path(root or os.environ.get('TG_MAC_HOME') or Path.home() / 'Library/Application Support/Telegram Reader').expanduser().resolve()
        self.project = Path(project or Path(__file__).resolve().parents[2]).expanduser().resolve()
        self.config = self.root / 'config'
        self.data = self.root / 'data'
        self.logs = self.root / 'logs'
        self.vault = self.config / 'credentials.vault'
        # Legacy paths are used only by the user's explicit interactive migration.
        self.env_file = self.config / 'telegram.env'
        self.bot_file = self.config / 'bot.json'
        self.amp_key = self.config / 'amp.key'
        self.openrouter_key = self.config / 'openrouter.key'
        self.settings = self.root / 'local.json'
        self.launchagents = self.root / 'launchagents'
        self.python = self.project / '.venv/bin/python'


def _read_settings(layout):
    if not layout.settings.exists():
        return {}
    value = json.loads(layout.settings.read_text())
    if not isinstance(value, dict):
        raise ValueError('Invalid local settings')
    return value


def _private_write(path, content):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _label(service):
    if service not in SERVICES:
        raise ValueError('Unknown service')
    return 'local.telegram-reader.' + service


def legacy_paths(layout):
    return [path for path in (layout.env_file, layout.bot_file, layout.amp_key,
                             layout.openrouter_key, layout.project / '.env') if path.exists()]



def find_ollama():
    found = shutil.which('ollama')
    candidates = [found, '/opt/homebrew/bin/ollama', '/usr/local/bin/ollama',
                  '/Applications/Ollama.app/Contents/Resources/ollama']
    for value in candidates:
        if value and Path(value).is_file() and os.access(value, os.X_OK):
            return str(Path(value).resolve())
    return ''


def free_bytes(path):
    path = Path(path)
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def require_storage(layout, download=False, models=None):
    if free_bytes(layout.data) < MIN_DATA_FREE:
        raise RuntimeError('Для архива и работы Mac освободите минимум 5 ГБ на диске с данными.')
    model_path = Path(models or _read_settings(layout).get('ollama_models', layout.root / 'models'))
    if not model_path.is_absolute():
        raise RuntimeError('Для модели нужен абсолютный путь.')
    if download and free_bytes(model_path) < MIN_DOWNLOAD_FREE:
        raise RuntimeError('Для скачивания модели освободите минимум 20 ГБ на выбранном диске.')


def prepare(layout=None, *, analysis_backend=None):
    layout = layout or Layout()
    for directory in (layout.root, layout.config, layout.data, layout.logs):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    previous = _read_settings(layout)
    backend = analysis_backend or previous.get('analysis_backend', 'glm_approved')
    if backend not in ('glm_approved', 'ollama'):
        raise ValueError('Unsupported Mac analytics mode')
    settings = {'analysis_backend': backend,
                'ollama_binary': previous.get('ollama_binary') or find_ollama(),
                'ollama_models': previous.get('ollama_models', str(layout.root / 'models')),
                'ollama_model': previous.get('ollama_model', MODEL),
                'ollama_digest': previous.get('ollama_digest', MODEL_DIGEST),
                'timezone': previous.get('timezone', 'Europe/Moscow')}
    _private_write(layout.settings, (json.dumps(settings, indent=2) + '\n').encode())
    for service in (*SERVICES, 'supervisor'):
        for stream in ('stdout', 'stderr'):
            path = layout.logs / (service + '.' + stream + '.log')
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            os.close(fd)
            path.chmod(0o600)
    # Old staged files have no secrets. They must not advertise unattended startup.
    for service in SERVICES:
        path = layout.launchagents / (_label(service) + '.plist')
        if path.exists() and _installed_owned(path, layout):
            path.unlink()
    return layout


def environment(layout):
    settings = _read_settings(layout)
    env = os.environ.copy()
    for name in ('tg_phone_number', 'tg_app_id', 'tg_api_hash', 'tg_session',
                 'TG_CONFIG_FILE', 'TG_BOT_CONFIG', 'AMP_KEY_FILE', 'OPENROUTER_KEY_FILE',
                 'AMP_API_KEY', 'OPENROUTER_API_KEY', 'TG_SECRET_FD', 'TG_CREDENTIAL_FD',
                 'TG_AMP_BINARY', 'TG_AMP_MODEL_MAPPING', 'ZAI_API_KEY', 'ZAI_KEY_FILE', 'GLM_API_KEY', 'OPENAI_API_KEY'):
        env.pop(name, None)
    env.update(TG_MAC_HOME=str(layout.root), TG_DATA_DIR=str(layout.data), TG_VAULT_REQUIRED='1',
               TG_TIMEZONE=settings.get('timezone', 'Europe/Moscow'),
               TG_ANALYSIS_BACKEND=settings.get('analysis_backend', 'glm_approved'), TG_OLLAMA_HOST='http://127.0.0.1:11435',
               TG_OLLAMA_BINARY=settings.get('ollama_binary', ''),
               TG_OLLAMA_MODELS=settings.get('ollama_models', str(layout.root / 'models')),
               TG_OLLAMA_MODEL=settings.get('ollama_model', MODEL),
               TG_OLLAMA_DIGEST=settings.get('ollama_digest', MODEL_DIGEST),
               PATH='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin')
    return env


def missing_configuration(layout):
    """Metadata only. Does not decrypt the vault or read legacy credentials."""
    missing = []
    try:
        settings = _read_settings(layout)
    except (ValueError, OSError):
        settings = {}; missing.append('local.json')
    if not layout.vault.is_file():
        missing.append('credentials.vault')
    if legacy_paths(layout):
        missing.append('legacy_plaintext_migration')
    try:
        ZoneInfo(settings.get('timezone', 'Europe/Moscow'))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        missing.append('timezone')
    backend = settings.get('analysis_backend')
    if backend not in ('glm_approved', 'ollama'):
        missing.append('analysis_setup')
    if backend == 'ollama':
        if settings.get('ollama_model') != MODEL or settings.get('ollama_digest') != MODEL_DIGEST:
            missing.append('approved_local_model')
        models = settings.get('ollama_models')
        if not isinstance(models, str) or not Path(models).is_absolute() or not Path(models).is_dir():
            missing.append('local_model_directory')
        binary = settings.get('ollama_binary')
        if not isinstance(binary, str) or not Path(binary).is_absolute() or not Path(binary).is_file() or not os.access(binary, os.X_OK):
            missing.append('ollama_binary')
    if not layout.python.is_file() or not os.access(layout.python, os.X_OK):
        missing.append('python')
    return missing


def _launchctl(*args):
    return subprocess.run(['/bin/launchctl', *args], capture_output=True, text=True, timeout=15)


def _domain():
    return 'gui/' + str(os.getuid())


def legacy_status(layout=None):
    if sys.platform != 'darwin':
        return {service: False for service in SERVICES}
    return {service: _launchctl('print', _domain() + '/' + _label(service)).returncode == 0 for service in SERVICES}


def status(layout=None):
    from . import secure_runtime
    layout = layout or Layout()
    return {'unlocked': secure_runtime.running(layout), **{'legacy_' + key: value for key, value in legacy_status(layout).items()}}


def _installed_owned(path, layout):
    try:
        data = plistlib.loads(path.read_bytes())
        return data.get('EnvironmentVariables', {}).get('TG_MAC_HOME') == str(layout.root)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False


def stop_legacy(layout):
    """Remove only attributable old plaintext services; never inspect their secrets."""
    installed = Path.home() / 'Library/LaunchAgents'
    loaded = legacy_status(layout)
    plans = []
    for service in SERVICES:
        path = installed / (_label(service) + '.plist')
        if (path.exists() or loaded[service]) and not _installed_owned(path, layout):
            raise RuntimeError('Legacy LaunchAgent ownership cannot be verified')
        plans.append((path, _domain() + '/' + _label(service), loaded[service]))
    for path, target, is_loaded in plans:
        if is_loaded and _launchctl('bootout', target).returncode:
            raise RuntimeError('Legacy LaunchAgent stop failed; ownership file retained')
        path.unlink(missing_ok=True)


def start(layout=None, payload=None):
    from . import secure_runtime
    layout = layout or Layout()
    missing = missing_configuration(layout)
    if missing:
        raise RuntimeError('Complete encrypted setup first: ' + ', '.join(missing))
    if any(legacy_status(layout).values()):
        raise RuntimeError('Stop legacy services before unlocking')
    require_storage(layout)
    if payload is None:
        from .macos_setup import unlock_existing
        payload, _ = unlock_existing(layout)
    return secure_runtime.start(layout, payload)


def stop(layout=None):
    from . import secure_runtime
    layout = layout or Layout()
    secure_runtime.stop(layout)
    stop_legacy(layout)


def run(layout, service):
    # Old installed launchd jobs must fail closed until replaced by manual unlock.
    _label(service)
    print('Password unlock required; use start-macos.command.', file=sys.stderr)
    return 0


def main(argv=None):
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'doctor', 'start', 'stop', 'status', 'run'))
    parser.add_argument('service', nargs='?', choices=SERVICES)
    args = parser.parse_args(argv)
    layout = Layout()
    try:
        if args.command == 'prepare':
            prepare(layout); print('Encrypted setup prepared; password required to start')
        elif args.command == 'doctor':
            missing = missing_configuration(layout)
            print('Missing configuration: ' + ', '.join(missing) if missing else 'Vault present; password and online checks still required')
            return int(bool(missing))
        elif args.command == 'start':
            start(layout); print('Бот разблокирован и запущен. Окно можно закрыть.')
        elif args.command == 'stop':
            stop(layout); print('Бот остановлен. Для запуска снова потребуется пароль.')
        elif args.command == 'status':
            print(json.dumps(status(layout), sort_keys=True))
        elif args.command == 'run':
            if args.service is None:
                parser.error('run requires a service')
            return run(layout, args.service)
    except (KeyboardInterrupt, EOFError):
        print('Операция отменена.', file=sys.stderr); return 1
    except Exception as error:
        # Do not echo network errors, secret values, or arbitrary exception reprs.
        from .vault import VaultError
        print(str(error) if isinstance(error, VaultError) else 'Операция не завершена: ' + type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
