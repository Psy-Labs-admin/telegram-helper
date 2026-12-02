"""Explicit local model installation, separate from credentials and Telegram."""
import json
import os
from pathlib import Path
import subprocess
import sys

from . import macos
from .local_ollama import Client, LocalOllamaError, OwnedServer, server_environment


def smoke_test(client):
    tools = [{'type': 'function', 'function': {'name': 'read_demo_record',
              'description': 'Read one synthetic demonstration record.',
              'parameters': {'type': 'object', 'properties': {}, 'required': []}}}]
    messages = [{'role': 'user', 'content': 'Проверь инструмент read_demo_record. Сначала вызови его '
                 'с пустыми аргументами. После получения результата ответь только значением поля code.'}]
    first = client.chat(messages, tools)['message']
    calls = first.get('tool_calls', [])
    if not isinstance(calls, list) or len(calls) != 1:
        raise LocalOllamaError('Модель не прошла проверку вызова инструмента.')
    function = calls[0].get('function', {})
    if function.get('name') != 'read_demo_record' or function.get('arguments') not in ({}, '{}'):
        raise LocalOllamaError('Модель запросила неожиданный инструмент или аргументы.')
    # No model-directed code is executed: this single synthetic result is fixed.
    messages.extend([first, {'role': 'tool', 'tool_name': 'read_demo_record',
                            'content': '{"code":"LOCAL-731"}'}])
    second = client.chat(messages, tools)['message']
    if second.get('tool_calls') or 'LOCAL-731' not in second.get('content', ''):
        raise LocalOllamaError('Модель не смогла использовать результат пробного инструмента.')


def install(layout, models):
    """Invoked by the user; never opened automatically by the bot or setup."""
    models = Path(models).expanduser()
    if not models.is_absolute():
        raise LocalOllamaError('Укажите полный путь к папке для модели.')
    macos.require_storage(layout, download=True, models=models)
    if any(macos.status(layout).values()):
        raise LocalOllamaError('Сначала остановите бота через stop-macos.command.')
    binary = macos.find_ollama()
    if not binary:
        brew = next((str(p) for p in (Path('/opt/homebrew/bin/brew'), Path('/usr/local/bin/brew'))
                     if p.is_file() and os.access(p, os.X_OK)), None)
        if not brew:
            raise LocalOllamaError('Сначала установите Ollama с https://ollama.com/download/mac и повторите.')
        print('Устанавливаю Ollama через Homebrew. Ключи Telegram для этого не используются.', flush=True)
        subprocess.run([brew, 'install', 'ollama'], check=True,
                       env={'HOME': str(Path.home()), 'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin',
                            'HOMEBREW_NO_AUTO_UPDATE': '1'}, timeout=1800)
        binary = macos.find_ollama()
        if not binary:
            raise LocalOllamaError('После установки не найден исполняемый файл Ollama.')
    models.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime_dir = layout.root / 'ollama-runtime'
    print('Скачиваю локальную модель Qwen3 14B — примерно 9,3 ГБ.', flush=True)
    with OwnedServer(binary, models, runtime_dir):
        subprocess.run([binary, 'pull', macos.MODEL], check=True,
                       env=server_environment(models, runtime_dir), timeout=7200)
        with Client(macos.MODEL, macos.MODEL_DIGEST) as client:
            client.verify()
            print('Проверяю ответ и инструменты на вымышленном примере. Telegram не подключается.', flush=True)
            smoke_test(client)
    settings = macos._read_settings(layout)
    settings.update(analysis_backend='ollama', ollama_binary=binary, ollama_models=str(models),
                    ollama_model=macos.MODEL, ollama_digest=macos.MODEL_DIGEST)
    macos._private_write(layout.settings, (json.dumps(settings, indent=2) + '\n').encode())
    macos.require_storage(layout)


def main():
    os.umask(0o077)
    if not sys.stdin.isatty():
        print('Откройте scripts/setup-local-model.command в Terminal.')
        return 1
    try:
        layout = macos.prepare()
        print('Локальная аналитика: для скачивания нужно 20 ГиБ свободного места, для архива — 5 ГиБ.')
        default = macos._read_settings(layout)['ollama_models']
        value = input(f'Папка модели (Enter — {default}): ').strip()
        install(layout, value or default)
        print('Локальная модель проверена. Теперь откройте setup-macos.command.')
        return 0
    except (KeyboardInterrupt, EOFError):
        print('Установка остановлена. Частично скачанные данные можно докачать повторным запуском.')
    except (LocalOllamaError, RuntimeError) as error:
        print(str(error))
    except Exception:
        print('Установка не завершена. Проверьте место на диске и подключение к интернету.')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
