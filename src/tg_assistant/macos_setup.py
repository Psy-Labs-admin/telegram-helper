"""Local password-vault setup. No plaintext credential files are created."""
import argparse
import asyncio
from contextlib import closing, contextmanager
import copy
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import resource
import sqlite3
import sys
import time
import warnings

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

from . import credentials, macos, vault
from .bot import Bot
from .bot_commands import COMMANDS


class SetupError(Exception):
    """Only deliberately secret-free messages may be displayed to the user."""


def hidden_input(label):
    if not sys.stdin.isatty():
        raise SetupError('Откройте мастер в Terminal для локального ввода секретов.')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            return getpass.getpass(label)
        except getpass.GetPassWarning:
            raise SetupError('Скрытый ввод недоступен. Откройте мастер в Terminal.') from None


def new_password():
    print('Задайте отдельный пароль хранилища: минимум 12 символов. Восстановить его приложение не сможет.')
    password = hidden_input('Новый пароль хранилища: ')
    vault.validate_new_password(password)
    if password != hidden_input('Повторите пароль: '):
        raise SetupError('Пароли не совпали.')
    return password


def unlock_existing(layout):
    if not layout.vault.is_file():
        raise SetupError('Сначала запустите setup-macos.command для создания хранилища.')
    password = hidden_input('Пароль хранилища Telegram Reader: ')
    return vault.load(layout.vault, password), password


@contextmanager
def configured_environment(layout):
    old = dict(os.environ)
    configured = macos.environment(layout)
    os.environ.clear(); os.environ.update(configured)
    try:
        yield
    finally:
        os.environ.clear(); os.environ.update(old)


@contextmanager
def stopped_services(layout):
    locks = []
    try:
        if any(macos.status(layout).values()):
            raise SetupError('Сначала откройте stop-macos.command, затем повторите настройку.')
        for service in ('collector', 'bot'):
            lock = (layout.data / (service + '.lock')).open('a'); locks.append(lock)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SetupError('Другой мастер настройки или процесс бота уже открыт. '
                                 'В прежнем окне мастера нажмите Ctrl+C; '
                                 'для работающего бота откройте stop-macos.command. '
                                 'Затем запустите мастер ещё раз.') from None
        yield
    finally:
        for lock in locks:
            lock.close()


def ask_value(label, existing=''):
    suffix = ' (Enter — оставить сохранённое)' if existing else ''
    value = hidden_input(label + suffix + ': ').strip() or existing
    if not value or any(char in value for char in '\n\r\0'):
        raise SetupError('Поле не заполнено или содержит перенос строки. Повторите настройку.')
    return value


def migrate_plaintext(layout, payload, password):
    """Called only after explicit consent in the user's local interactive wizard."""
    paths = macos.legacy_paths(layout)
    if not paths:
        return payload
    result = copy.deepcopy(payload)
    sources = {}
    for path in paths:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > vault.MAX_FILE_SIZE:
            raise SetupError('Старый файл настроек имеет неподдерживаемый формат. Перенос отменён.')
        raw = path.read_bytes()
        sources[path] = raw
        if path in (layout.env_file, layout.project / '.env'):
            values = {}
            for line in raw.decode().splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                key, separator, value = line.partition('=')
                key = key.strip()
                if not separator or key not in ('tg_phone_number', 'tg_app_id', 'tg_api_hash', 'tg_session'):
                    raise SetupError('Старый .env содержит дополнительные настройки. Автоматический перенос '
                                     'отменён, чтобы не потерять их; исходный файл сохранён.')
                value = value.strip().strip('\'"')
                if key in values and values[key] != value:
                    raise SetupError('Старый .env содержит противоречащие значения. Исходный файл сохранён.')
                values[key] = value
            if not values:
                raise SetupError('В старом .env нет настроек Telegram. Исходный файл сохранён.')
            previous = result.setdefault('telegram', {})
            for key, value in values.items():
                if previous.get(key) and previous[key] != value:
                    raise SetupError('Настройки из старого файла и хранилища различаются. Перенос отменён.')
                previous[key] = value
        elif path == layout.bot_file:
            value = json.loads(raw)
            if not isinstance(value, dict) or set(value) != {'token', 'owner_id', 'bot_id'}:
                raise SetupError('Неверный формат старой конфигурации бота.')
            if result.get('bot') and result['bot'] != value:
                raise SetupError('Старый бот не совпадает с ботом в хранилище. Перенос отменён.')
            result['bot'] = value
        else:
            key = 'amp_key' if path == layout.amp_key else 'openrouter_key'
            value = raw.decode().strip()
            if result.get(key) and result[key] != value:
                raise SetupError('Старый ключ не совпадает с ключом в хранилище. Перенос отменён.')
            result[key] = value
    vault.save(layout.vault, result, password)
    if vault.load(layout.vault, password) != result:
        raise SetupError('Проверка переноса не прошла. Старые файлы сохранены.')
    # Recheck all sources before deleting any; never remove concurrently changed data.
    if any(path.read_bytes() != raw for path, raw in sources.items()):
        raise SetupError('Старые настройки изменились во время переноса. Исходные файлы сохранены.')
    for path in paths:
        path.unlink()
    print('Перенос проверен: исходные файлы удалены. Прежние резервные копии могут сохранять их содержимое.')
    return result



def migrate_local_payload(layout, payload, password):
    """Runs only in the user's unlocked wizard; obsolete cloud keys never reach workers."""
    if not isinstance(payload, dict) or set(payload) - {'telegram', 'bot', 'zai', 'amp_key', 'openrouter_key'}:
        raise SetupError('Неподдерживаемый формат хранилища. Исходные настройки сохранены.')
    result = {k: copy.deepcopy(v) for k, v in payload.items() if k in ('telegram', 'bot', 'zai')}
    vault.save(layout.vault, result, password)
    if vault.load(layout.vault, password) != result:
        raise SetupError('Не удалось проверить обновлённое хранилище.')
    if set(payload) & {'amp_key', 'openrouter_key'}:
        print('Ключи Amp/OpenRouter удалены из локального хранилища. '
              'Это не отзывает ключи или настройки, ранее переданные этим сервисам.')
    return result

def open_for_setup(layout):
    if layout.vault.exists():
        payload, password = unlock_existing(layout)
    else:
        password = new_password(); payload = {}
    if macos.legacy_paths(layout):
        print('Обнаружены старые незашифрованные файлы настроек. Их содержимое не показывается.')
        answer = input('Перенести их в зашифрованное хранилище и после проверки удалить исходники? Введите ПЕРЕНЕСТИ: ')
        if answer.strip() != 'ПЕРЕНЕСТИ':
            raise SetupError('Перенос отменён. Существующие файлы не изменены.')
        payload = migrate_plaintext(layout, payload, password)
    payload = migrate_local_payload(layout, payload, password)
    return payload, password


def save_telegram_config(layout, payload):
    previous = payload.get('telegram', {})
    print('\nДоступ к Telegram: https://my.telegram.org/apps → API development tools.')
    phone = re.sub(r'[\s()-]', '', ask_value('Телефон (+7…)', previous.get('tg_phone_number', '')))
    app_id = ask_value('API ID', previous.get('tg_app_id', ''))
    api_hash = ask_value('API hash', previous.get('tg_api_hash', ''))
    if not re.fullmatch(r'\+[1-9][0-9]{6,14}', phone):
        raise SetupError('Телефон должен начинаться с + и кода страны.')
    if not app_id.isascii() or not app_id.isdecimal() or int(app_id) <= 0 or not re.fullmatch(r'[a-fA-F0-9]{32}', api_hash):
        raise SetupError('Проверьте API ID и API hash на my.telegram.org/apps.')
    values = {'tg_phone_number': phone, 'tg_app_id': app_id, 'tg_api_hash': api_hash}
    changed = any(previous.get(key) and previous[key] != value for key, value in values.items())
    if changed and (layout.data / 'messages.sqlite3').exists():
        raise SetupError('Для другого Telegram-аккаунта нужна отдельная папка данных (TG_MAC_HOME).')
    if not changed and previous.get('tg_session'):
        values['tg_session'] = previous['tg_session']
    payload['telegram'] = values


async def telegram_identity(values, authorize=False):
    client = TelegramClient(StringSession(values.get('tg_session', '')), int(values['tg_app_id']), values['tg_api_hash'],
                            device_model='Telegram Reader Mac Setup')
    try:
        await asyncio.wait_for(client.connect(), 30)
        authorized = await asyncio.wait_for(client.is_user_authorized(), 30)
        if not authorized:
            if not authorize:
                raise SetupError('Telegram-сессия не авторизована. Запустите мастер настройки.')
            await asyncio.wait_for(client.send_code_request(values['tg_phone_number']), 30)
            code = (await asyncio.to_thread(hidden_input, 'Код входа из Telegram: ')).strip()
            try:
                await asyncio.wait_for(client.sign_in(phone=values['tg_phone_number'], code=code), 30)
            except SessionPasswordNeededError:
                password = await asyncio.to_thread(hidden_input, 'Пароль двухэтапной защиты Telegram: ')
                await asyncio.wait_for(client.sign_in(password=password), 30)
        me = await asyncio.wait_for(client.get_me(), 30)
        if not me or me.bot or str(me.phone).lstrip('+') != values['tg_phone_number'].lstrip('+'):
            raise SetupError('Вход выполнен в другой Telegram-аккаунт.')
        if authorize:
            values['tg_session'] = client.session.save()
        return me.id
    finally:
        await client.disconnect()


def check_bot(config):
    bot = Bot(config); me = bot.call('getMe')
    if not me.get('is_bot') or me['id'] != config['bot_id']:
        raise SetupError('Токен принадлежит другому боту.')
    if bot.call('getWebhookInfo').get('url'):
        raise SetupError('У бота настроен webhook. Используйте нового бота от BotFather.')
    return bot, me


def validate_bot_reuse(layout, previous, config):
    if (layout.data / 'messages.sqlite3').exists() and previous.get('bot_id') != config['bot_id']:
        raise SetupError('Для другого бота нужна отдельная папка данных (TG_MAC_HOME). Токен того же бота можно обновить.')


def commands(bot, configure=False):
    scope = {'type': 'chat', 'chat_id': bot.config['owner_id']}
    for language in ('', 'ru'):
        if configure:
            bot.call('setMyCommands', commands=COMMANDS, scope=scope, language_code=language)
        if bot.call('getMyCommands', scope=scope, language_code=language) != COMMANDS:
            raise SetupError('Меню команд не совпадает с приложением. Повторите настройку.')


def model_check(layout, payload=None, provision=False):
    """No inference/download/network outside the owned local model server."""
    from .local_ollama import Client, OwnedServer
    macos.require_storage(layout)
    with OwnedServer.from_environment(layout.root / 'ollama-runtime'):
        with Client.from_environment() as client:
            client.verify()



def save_zai_config(payload):
    print('\nGLM-5.3 Flash: создайте обычный API-ключ Z.ai на https://z.ai/manage-apikey/apikey-list .')
    print('Ключ вводится только здесь и хранится в зашифрованном хранилище. '
          'Запросов к модели при настройке не будет.')
    value = ask_value('API-ключ Z.ai', payload.get('zai', {}).get('api_key', ''))
    candidate = dict(payload, zai={'api_key': value})
    try:
        credentials.validate(candidate, require_zai=True)
    except ValueError:
        raise SetupError('Проверьте формат API-ключа Z.ai. Ключ не должен содержать пробелы.') from None
    payload['zai'] = candidate['zai']


def selected_archive_setup(layout, bot_id, *, consent=False):
    """Only the user's local wizard can authorize migration of an old archive."""
    from .store import Store
    store = Store(layout.data / 'messages.sqlite3')
    try:
        if store.selected_migration_needed(bot_id):
            if not consent:
                raise SetupError('Архив требует перехода на выбранные чаты. Откройте setup-macos.command.')
            print('\nДля нового режима нужно удалить из локального архива сообщения невыбранных чатов, '
                  'а также прежние сохранённые вопросы, ответы, предпросмотры и напоминания. '
                  'Сообщения выбранных чатов сохранятся. Если чаты ещё не выбраны, будут удалены все сообщения архива.')
            print('Это не удаляет сообщения в Telegram и старые резервные копии Mac. '
                  'Копия старого архива автоматически не создаётся.')
            if input('Для очистки и продолжения введите ОЧИСТИТЬ: ').strip() != 'ОЧИСТИТЬ':
                raise SetupError('Очистка отменена; сборщик не запущен, архив сохранён.')
            store.migrate_selected_storage(bot_id)
        store.require_selected_storage(bot_id)
    finally:
        store.db.close()


def online_check(layout, payload, provision_model=False):
    from .backend import approval_required
    credentials.validate(payload, require_zai=approval_required())
    owner = asyncio.run(telegram_identity(payload['telegram']))
    if owner != payload['bot']['owner_id']:
        raise SetupError('Владелец бота не совпадает с аккаунтом Telegram.')
    bot, me = check_bot(payload['bot'])
    commands(bot)
    if approval_required():
        selected_archive_setup(layout, payload['bot']['bot_id'])
    else:
        model_check(layout, payload, provision=provision_model)
    return me


def wait_healthy(layout, started, timeout=55):
    deadline = time.monotonic() + timeout
    database = layout.data / 'messages.sqlite3'
    while time.monotonic() < deadline:
        if database.exists():
            try:
                with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                    signals = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('heartbeat','bot_heartbeat')"))
                if all(float(signals.get(key, 0)) >= started for key in ('heartbeat', 'bot_heartbeat')):
                    return True
            except (sqlite3.Error, ValueError):
                pass
        time.sleep(1)
    return False


def setup(layout):
    if not sys.stdin.isatty():
        raise SetupError('Откройте scripts/setup-macos.command в Terminal.')
    print('Telegram Reader: ключи и сессия будут сохранены в хранилище с паролем.')
    print('Ни пароль, ни секреты не отображаются. После перезагрузки Mac потребуется разблокировка.')
    macos.stop_legacy(layout)
    with stopped_services(layout), configured_environment(layout):
        from .backend import approval_required
        if approval_required():
            macos.require_storage(layout)
            print('Выбранные чаты хранятся на Mac. Сводка отправляет текст темы в Z.ai по вашей команде '
                  'или по подтверждённому расписанию. Для отдельного вопроса бот покажет предпросмотр.')
        else:
            try:
                model_check(layout)
            except Exception:
                raise SetupError('Сначала установите локальную модель через setup-local-model.command.') from None
        payload, password = open_for_setup(layout)
        save_telegram_config(layout, payload); vault.save(layout.vault, payload, password)
        owner = asyncio.run(telegram_identity(payload['telegram'], authorize=True))
        vault.save(layout.vault, payload, password)
        previous = payload.get('bot', {})
        if previous.get('owner_id', owner) != owner and (layout.data / 'messages.sqlite3').exists():
            raise SetupError('Архив принадлежит другому владельцу; используйте отдельную папку данных.')
        print('Создайте нового бота: https://t.me/BotFather → /newbot.')
        token = ask_value('Токен бота от BotFather', previous.get('token', ''))
        if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
            raise SetupError('Неверный формат токена бота.')
        config = {'token': token, 'owner_id': owner, 'bot_id': int(token.partition(':')[0])}
        validate_bot_reuse(layout, previous, config)
        bot, me = check_bot(config)
        payload['bot'] = config; vault.save(layout.vault, payload, password)
        if approval_required():
            save_zai_config(payload); vault.save(layout.vault, payload, password)
            selected_archive_setup(layout, config['bot_id'], consent=True)
        print(f'Откройте https://t.me/{me["username"]} и нажмите «Запустить» (Start).')
        input('После этого нажмите Enter здесь: ')
        bot.call('getChat', chat_id=owner); commands(bot, configure=True)
        print('Проверяю подключение. Запрос к модели не отправляется.')
        online_check(layout, payload)
        del password
    started = time.time(); macos.start(layout, payload=payload)
    payload.clear()
    print('Проверяю подключение сборщика и получение обновлений ботом…')
    if not wait_healthy(layout, started):
        raise SetupError('Бот запущен, но за 55 секунд не подтвердил работу. Проверьте /status и logs/unlocked.log.')
    print(f'Готово: https://t.me/{me["username"]}. Отправьте /start и выберите тему и группы.')
    if macos._read_settings(layout).get('analysis_backend', 'glm_approved') == 'glm_approved':
        print('Первую сводку можно запросить командой /summary после загрузки выбранных чатов.')
    print('Теперь окно можно закрыть. После перезагрузки откройте start-macos.command и введите пароль.')
    print('stop-macos.command останавливает приложение. Во время сна Mac бот недоступен.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true', help='Unlock and check online without changing settings')
    group.add_argument('--change-password', action='store_true', help='Change vault password locally')
    args = parser.parse_args(argv)
    os.umask(0o077); resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        layout = macos.prepare(analysis_backend='glm_approved') if not (args.check or args.change_password) else macos.prepare()
        if args.check or args.change_password:
            with stopped_services(layout), configured_environment(layout):
                payload, password = unlock_existing(layout)
                if args.change_password:
                    vault.save(layout.vault, payload, new_password())
                    print('Пароль хранилища изменён.')
                else:
                    online_check(layout, payload)
                    print('Telegram, команды и конфигурация проверены; запрос к модели не отправлялся.')
        else:
            setup(layout)
        return 0
    except (KeyboardInterrupt, EOFError):
        print('\nОтменено. Уже сохранённые поля остаются в зашифрованном хранилище.'); return 1
    except (SetupError, vault.VaultError) as error:
        print('Настройка не завершена: ' + str(error)); return 1
    except Exception as error:
        print('Проверка не завершена (' + type(error).__name__ + '). Проверьте подключение и введённые данные.'); return 1


if __name__ == '__main__':
    raise SystemExit(main())
