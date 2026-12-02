#!/bin/zsh
set -eu
project_dir="${0:A:h:h}"
cd "$project_dir"
if [[ ! -x "$project_dir/.venv/bin/python" ]]; then
  print 'Python-окружение проекта не установлено. См. docs/macos.md.'
else
  "$project_dir/.venv/bin/python" -m tg_assistant.macos_model || true
fi
read '?Нажмите Enter, чтобы закрыть окно…'
