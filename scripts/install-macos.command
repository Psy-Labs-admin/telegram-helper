#!/bin/zsh
set -eu
cd "${0:A:h:h}"
if [[ -x .venv/bin/python ]]; then
  python=.venv/bin/python
elif [[ -z "${PYTHON:-}" ]] && command -v python3.13 >/dev/null; then
  python=python3.13
else
  python="${PYTHON:-python3}"
fi
if ! "$python" -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' 2>/dev/null; then
  print -u2 'Нужен Python 3.10 или новее с python.org. После установки снова запустите эту команду.'
  exit 1
fi
if ! "$python" -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE probe USING fts5(text)")'; then
  print -u2 'В этой сборке Python отсутствует полнотекстовый поиск SQLite. Установите Python с python.org.'
  exit 1
fi
if [[ ! -x .venv/bin/python ]]; then
  if ! "$python" -m venv .venv; then
    print -u2 'Python не смог подготовить окружение. Установите Python 3.13 с python.org и повторите установку в новой копии проекта.'
    exit 1
  fi
fi
if ! .venv/bin/python -m pip --version >/dev/null; then
  print -u2 'В окружении нет pip. Установите Python 3.13 с python.org и запустите установщик в новой копии проекта.'
  exit 1
fi
.venv/bin/python -m pip install -e .
.venv/bin/python -c 'from tg_assistant import macos_setup, panel'
print 'Установлено. Откройте scripts/setup-macos.command, чтобы подключить свой Telegram и создать бота.'
