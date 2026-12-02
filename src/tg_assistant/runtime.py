"""Runtime locations for the Linux service and local macOS installation."""
import os
import shutil
import sys
from pathlib import Path


def data_dir() -> Path:
    configured = os.environ.get('TG_DATA_DIR')
    if configured:
        return Path(configured).expanduser()
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/Telegram Reader/data'
    return Path('/var/lib/telegram-helper')


def amp_binary(fallback=None) -> Path:
    """Resolve an executable at call time; explicit configuration fails closed."""
    configured = os.environ.get('TG_AMP_BINARY')
    if configured:
        candidates = [Path(configured).expanduser()]
    elif fallback is not None:
        candidates = [Path(fallback).expanduser()]
    else:
        found = shutil.which('amp')
        candidates = ([Path(found)] if found else []) + [
            Path.home() / '.amp/bin/amp', Path('/opt/telegram-helper/amp')]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise RuntimeError('Amp executable unavailable; install Amp or set TG_AMP_BINARY to its executable path')


def amp_path(binary=None) -> str:
    """Include installed runtimes without forwarding the caller's entire PATH."""
    paths = [str(Path(binary).resolve().parent if binary is not None else amp_binary().parent)]
    node = shutil.which('node')
    if node:
        paths.append(str(Path(node).resolve().parent))
    paths.extend(['/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin'])
    if Path('/opt/telegram-helper-node/bin').is_dir():
        paths.append('/opt/telegram-helper-node/bin')
    return os.pathsep.join(dict.fromkeys(paths))
