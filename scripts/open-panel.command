#!/bin/zsh
set -eu
project_dir="${0:A:h:h}"
cd "$project_dir"
if ! "$project_dir/.venv/bin/python" -m tg_assistant.panel open; then
  read '?Нажмите Enter, чтобы закрыть окно…'
fi
