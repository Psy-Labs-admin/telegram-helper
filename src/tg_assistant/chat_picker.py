"""Owner-only Telegram inline editors. Drafts contain chat metadata, never messages."""
import json
import secrets
import sqlite3
import time

from . import chat_settings as settings
from .backend import approval_required

PAGE_SIZE = 8
SESSION_TTL = 1800
CHAT_TYPES = ('all', 'communities', 'private')
TYPE_LABELS = {'all': 'Все чаты', 'communities': 'Группы и каналы', 'private': 'Личные чаты'}


def _chunks(text, limit=3500):
    """Telegram limits text in UTF-16 code units, including emoji pairs."""
    chunk, units = '', 0
    for char in text:
        size = len(char.encode('utf-16-le')) // 2
        if units + size > limit:
            yield chunk
            chunk, units = '', 0
        chunk += char
        units += size
    if chunk:
        yield chunk


def _clip(text, limit):
    first = next(_chunks(text, limit), '')
    return first + ('…' if len(first) < len(text) else '')


def _schema(store):
    settings.ensure_schema(store)
    store.db.executescript('''
    CREATE TABLE IF NOT EXISTS picker_sessions(
      nonce TEXT PRIMARY KEY, owner INTEGER NOT NULL, message_id INTEGER NOT NULL,
      expires REAL NOT NULL, state TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS picker_inputs(
      owner INTEGER NOT NULL, message_id INTEGER NOT NULL, nonce TEXT NOT NULL,
      kind TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(owner,message_id));
    ''')


def _notice(bot, text):
    try:
        bot.send(text)
    except RuntimeError:
        pass


def _private(message, owner):
    return (message.get('from', {}).get('id') == owner and
            message.get('chat', {}).get('id') == owner and
            message.get('chat', {}).get('type') == 'private')


def _save(store, state):
    store.db.execute('INSERT OR REPLACE INTO picker_sessions VALUES(?,?,?,?,?)',
                     (state['nonce'], state['owner'], state['message_id'],
                      state['expires'], json.dumps(state, ensure_ascii=False)))
    store.db.commit()


def _load(store, nonce):
    row = store.db.execute('SELECT state FROM picker_sessions WHERE nonce=?', (nonce,)).fetchone()
    return json.loads(row[0]) if row else None


def _cancel(store, owner):
    store.db.execute('DELETE FROM picker_sessions WHERE owner=?', (owner,))
    store.db.execute('UPDATE picker_inputs SET used=1 WHERE owner=?', (owner,))
    store.db.commit()


def _chats(store, state, bot_id):
    allowed = set(store.allowed_chats())
    included = allowed if state['scope'] == 'auto' else None
    if state.get('selected_only'):
        included = set(state['draft']) if included is None else included.intersection(state['draft'])
    chats = store.search_chat_metadata(state.get('search', ''), excluded=(777000, bot_id), included=included)
    chat_type = state.get('chat_type', 'all')
    if chat_type == 'communities':
        return [chat for chat in chats if chat['kind'] in ('group', 'supergroup', 'channel')]
    if chat_type == 'private':
        return [chat for chat in chats if chat['kind'] in ('private', 'user')]
    return chats


def _button(state, label, action, index=''):
    data = f"picker:{state['nonce']}:{state['version']}:{action}"
    if index != '':
        data += ':' + str(index)
    assert len(data.encode('utf-8')) <= 64
    return {'text': label, 'callback_data': data}


def _topic_picker(store, state, topic_id, *, search='', page=0):
    ids = list(settings.topic_chat_ids(store, topic_id))
    state.update(topic_id=topic_id, scope='topic', screen='picker',
                 initial=ids, draft=ids[:], page=page, search=search, selected_only=False)


def _storage_review(state, new_ids):
    return dict(topic_id=state['topic_id'], selected=sorted(state['draft']),
                new_ids=sorted(new_ids), access=state['access'],
                preferences=state['preferences'], version=state['version'])


def _render(bot, store, state, bot_id, *, fresh=False):
    rows = []
    storage_review = None
    state.pop('topic_storage_review', None)
    if state['screen'] in ('topics', 'choose_topic', 'summary_topics'):
        topics = settings.list_topics(store)
        if state['screen'] == 'summary_topics':
            configured = [t for t in topics if settings.topic_chat_ids(store, t['id'])]
            if configured:
                topics = configured
            else:
                state.update(screen='choose_topic', scope='choose_topic')
        state['choices'] = [t['id'] for t in topics]
        if state['screen'] == 'choose_topic':
            text = ('Сначала выберите тему, для которой хотите добавить группы.\n'
                    'На следующем экране можно искать по названию и отмечать сразу несколько чатов. '
                    'Перед загрузкой новых чатов на Mac бот запросит разрешение.')
            if state.get('search'):
                text += '\nПоиск после выбора: ' + state['search'][:120]
        elif state['screen'] == 'summary_topics':
            text = ('Выберите тему для сводки за последние 24 часа. Нажатие отправит тексты выбранных чатов в Z.ai.\n'
                    '/chats — добавить группы · /digests — расписание')
        else:
            text = 'Темы анализа. У каждой темы свой промпт и набор разрешённых чатов.'
        rows = [[_button(state, t['name'][:60], 'topic', i)] for i, t in enumerate(topics)]
        if state['screen'] != 'summary_topics':
            rows.append([_button(state, '＋ Создать тему', 'new')])
        if state['screen'] == 'choose_topic':
            rows.append([_button(state, 'Все чаты · хранение', 'storage')])
    elif state['screen'] == 'topic':
        topic = settings.get_topic(store, state['topic_id'])
        if topic is None:
            raise ValueError('missing topic')
        text = f"Тема: {topic['name']}\nПромпт:\n{_clip(topic['prompt'], 2500)}"
        rows = [[_button(state, 'Показать промпт целиком', 'view')],
                [_button(state, 'Изменить промпт', 'prompt'), _button(state, 'Переименовать', 'rename')],
                [_button(state, 'Выбрать чаты', 'members')],
                [_button(state, 'Сводка за сутки', 'summary')],
                [_button(state, 'Все темы', 'topics')]]
    elif state['screen'] == 'review':
        added = set(state['draft']) - set(state['initial'])
        removed = set(state['initial']) - set(state['draft'])
        titles = {r['id']: r['title'] or str(r['id']) for r in store.search_chat_metadata()}
        def names(ids):
            return _clip(', '.join(f"{titles.get(i, str(i))[:40]} ({i})" for i in sorted(ids)), 800) or 'нет'
        text = f"Проверка изменений\nДобавить ({len(added)}): {names(added)}\nУбрать ({len(removed)}): {names(removed)}"
        label = 'Применить'
        if state['scope'] == 'topic':
            topic = settings.get_topic(store, state['topic_id'])
            new_ids = set(state['draft']) - set(store.allowed_chats())
            storage_review = _storage_review(state, new_ids)
            text = f"Тема: {topic['name']}\n" + text
            if new_ids:
                text += ('\n\nРазрешить локальное хранение и анализ новых чатов:\n' +
                         '\n'.join(f"• {_clip(' '.join(titles.get(i, str(i)).split()), 120)} · ID {i}"
                                   for i in sorted(new_ids)) +
                         '\n\nНачнётся загрузка истории и новых сообщений этих чатов на Mac. '
                         'Они станут доступны и для общих запросов анализа. '
                         'Автоматическая отправка в GLM не включается.')
                label = 'Разрешить хранение и добавить в тему'
            else:
                text += '\nМеняется только состав этой темы.'
            text += '\nУбрать чат из темы — не значит запретить его хранение. Для запрета используйте /allowed.'
        if state['scope'] == 'storage' and removed:
            text += '\nУдаление чатов очистит их локальный архив и прежние ответы.'
        if state['scope'] == 'auto':
            text += ('\nАвтоматический анализ выбранных чатов предназначен для GLM / Z.ai. '
                     'Нажатие кнопки сохраняет отдельное согласие на этот выбор. '
                     'Для включения расписания после сохранения откройте /digests on. '
                     'Изменённый выбор приостанавливает прежнее расписание до нового подтверждения.')
            label = 'Согласен: сохранить для GLM / Z.ai'
        rows = [[_button(state, label, 'apply')], [_button(state, 'Назад', 'back')]]
    else:
        chats = _chats(store, state, bot_id)
        pages = max(1, (len(chats) + PAGE_SIZE - 1) // PAGE_SIZE)
        state['page'] = max(0, min(state['page'], pages - 1))
        visible = chats[state['page'] * PAGE_SIZE:(state['page'] + 1) * PAGE_SIZE]
        state['choices'] = [r['id'] for r in visible]
        title = {'storage': 'Хранение и анализ', 'auto': 'Рабочие чаты для вечерних сводок', 'topic': 'Чаты темы'}[state['scope']]
        if state['scope'] == 'topic':
            title = f"Чаты темы: {settings.get_topic(store, state['topic_id'])['name']}"
        text = (f"{title}\n{TYPE_LABELS[state.get('chat_type', 'all')]} · найдено {len(chats)}. "
                f"Страница {state['page'] + 1}/{pages}.\nВыбрано всего: {len(state['draft'])}. Изменения пока в черновике.")
        allowed = set(store.allowed_chats())
        if state['scope'] == 'topic':
            text += '\n«Новое хранение» — чат ещё не разрешён. Разрешение будет показано перед сохранением.'
        if state.get('search'):
            text += '\nПоиск: ' + state['search'][:120]
            if visible and visible[0].get('search_match') == 'similar':
                text += '\nТочных совпадений нет. Похожие названия — проверьте перед выбором.'
        if not visible:
            text += '\nЧаты не найдены. Попробуйте часть названия, @username или ID; проверьте фильтры типа чата и выбранных.'
            if state['scope'] == 'auto':
                text += '\nДля рабочих чатов сначала разрешите хранение через /chats.'
        search_controls = [_button(state, 'Поиск', 'search')]
        if state.get('search'):
            search_controls.append(_button(state, 'Сбросить поиск', 'reset'))
        rows.append(search_controls)
        rows.append([_button(state, TYPE_LABELS[state.get('chat_type', 'all')] + ' ▾', 'kind'),
                     _button(state, 'Показать все' if state.get('selected_only') else 'Только выбранные', 'filter')])
        for i, chat in enumerate(visible):
            mark = '☑' if chat['id'] in state['draft'] else '☐'
            kind = {'channel': 'канал', 'private': 'личный', 'group': 'группа', 'supergroup': 'группа'}.get(chat['kind'], 'чат')
            name = chat['title'] or ('@' + chat['username'] if chat['username'] else 'Без названия')
            label = f"{mark} {' '.join(name.split())[:36]} · {kind} · {chat['id']}"
            if state['scope'] == 'topic' and chat['id'] not in allowed:
                label += ' · новое хранение'
            rows.append([_button(state, label, 'toggle', i)])
        rows.extend([[_button(state, '‹', 'prev'), _button(state, '›', 'next')],
                     [_button(state, 'Выбрать страницу', 'all'), _button(state, 'Очистить страницу', 'clear')],
                     [_button(state, 'Сохранить', 'review')]])
        if state['scope'] in ('topic', 'storage'):
            rows.append([_button(state, '← К выбору темы', 'choose_topic')])
            text += '\nПереход к выбору темы сбросит несохранённые галочки.'
    rows.append([_button(state, 'Отмена', 'cancel')])
    keyboard = {'inline_keyboard': rows}
    parts = list(_chunks(text, 3200))
    if len(parts) > 1:
        # Disclose every new grant before the only actionable final message.
        # Persist the bound review only once all parts and controls are delivered.
        for index, part in enumerate(parts[:-1], 1):
            bot.send(f"Проверка {state['nonce'][:6]} · часть {index}/{len(parts)}\n\n" + part)
        result = bot.send(f"Проверка {state['nonce'][:6]} · часть {len(parts)}/{len(parts)}\n\n" + parts[-1], keyboard=keyboard)
        state['message_id'] = result['message_id']
    elif fresh:
        result = bot.send(text, keyboard=keyboard)
        state['message_id'] = result['message_id']
    else:
        bot.call('editMessageText', chat_id=state['owner'], message_id=state['message_id'],
                 text=text, reply_markup=keyboard)
    if storage_review is not None:
        state['topic_storage_review'] = storage_review
    _save(store, state)


def _start(bot, store, owner, bot_id, scope, page=0, search='', selected_only=False):
    _cancel(store, owner)
    initial = list(settings.auto_chat_ids(store) if scope == 'auto' else
                   store.allowed_chats() if scope == 'storage' else ())
    state = dict(nonce=secrets.token_hex(6), owner=owner, message_id=0,
                 expires=time.time() + SESSION_TTL, version=0,
                 access=store.access_revision(), preferences=settings.revision(store),
                 scope=scope, screen=scope if scope in ('topics', 'choose_topic', 'summary_topics') else 'picker',
                 page=page, initial=initial, draft=initial[:], selected_only=selected_only, search=search)
    _render(bot, store, state, bot_id, fresh=True)


def _request(bot, store, state, kind):
    labels = {'search': 'Введите имя человека, часть названия, @username или ID чата. Можно с небольшой опечаткой.', 'prompt': 'Введите промпт (до 3000 символов).',
              'new': 'Введите название новой темы (до 60 символов).', 'rename': 'Введите новое название (до 60 символов).'}
    result = bot.send(labels[kind] + '\nОтветьте именно на это сообщение. /cancel — отмена.',
                      keyboard={'force_reply': True, 'selective': True})
    store.db.execute('UPDATE picker_inputs SET used=1 WHERE owner=?', (state['owner'],))
    store.db.execute('INSERT INTO picker_inputs VALUES(?,?,?,?,0)',
                     (state['owner'], result['message_id'], state['nonce'], kind))
    store.db.commit()


def _current(store, state):
    return (state and state['expires'] > time.time() and
            state['access'] == store.access_revision() and
            state['preferences'] == settings.revision(store))


def handle_message(bot, store, message, owner, bot_id):
    if not _private(message, owner):
        return None
    text = message.get('text', '')
    command = text.split(maxsplit=1)[0].split('@')[0] if text else ''
    if command == '/start' and approval_required():
        command, text = '/summary', '/summary'
    recognized = command in ('/chats', '/allowed', '/workchats', '/topics', '/cancel') or (command == '/summary' and len(text.split()) == 1)
    # No schema or archive reads for unrelated incoming messages.
    if not recognized and not message.get('reply_to_message'):
        return None
    _schema(store)
    reply_id = message.get('reply_to_message', {}).get('message_id')
    pending = store.db.execute('SELECT nonce,kind,used FROM picker_inputs WHERE owner=? AND message_id=?',
                               (owner, reply_id)).fetchone()
    applied = False
    try:
        if recognized:
            if command == '/cancel':
                _cancel(store, owner)
                bot.send('Выбор и ввод отменены.')
            else:
                page, search = 0, ''
                if command in ('/chats', '/allowed', '/workchats'):
                    arg = text.split(maxsplit=1)
                    if len(arg) > 1:
                        value = arg[1].strip()
                        # Preserve the old page argument after choosing a topic
                        # or storage. Names/usernames retain their search filter.
                        if command != '/workchats' and value.isdecimal() and len(value) <= 3:
                            page = max(0, int(value) - 1)
                        elif len(value) <= 120:
                            search = value
                        else:
                            raise ValueError('search too long')
                scope = {'/workchats': 'auto', '/topics': 'topics', '/chats': 'choose_topic', '/summary': 'summary_topics'}.get(command, 'storage')
                _start(bot, store, owner, bot_id, scope, page, search, command == '/allowed')
            return {}
        if pending is None:
            return None
        # Explicit commands retain their normal meaning, even on stale forms.
        if command.startswith('/'):
            store.db.execute('UPDATE picker_inputs SET used=1 WHERE owner=? AND message_id=?', (owner, reply_id))
            store.db.commit()
            return None
        state = _load(store, pending['nonce'])
        if pending['used'] or not _current(store, state):
            bot.send('Этот ввод уже закрыт или устарел. Откройте /chats или /topics заново.')
            return {}
        kind = pending['kind']
        limit = 3000 if kind == 'prompt' else 60 if kind in ('new', 'rename') else 120
        if not isinstance(text, str) or not text.strip() or len(text) > limit:
            bot.send(f'Нужен текст от 1 до {limit} символов. Ответьте на сообщение ввода ещё раз.')
            return {}
        if kind == 'search':
            state.update(search=text.strip(), page=0, screen='picker')
        elif kind == 'new':
            state['topic_id'] = settings.create_topic(store, text.strip(), expected_revision=state['preferences'])
            state['screen'] = 'topic'
            applied = True
        else:
            settings.update_topic(store, state['topic_id'], expected_revision=state['preferences'],
                                  **{kind if kind == 'prompt' else 'name': text.strip()})
            applied = True
        store.db.execute('UPDATE picker_inputs SET used=1 WHERE owner=? AND message_id=?', (owner, reply_id))
        store.db.commit()
        state['preferences'] = settings.revision(store)
        state['version'] += 1
        if kind == 'search':
            # Invalidate controls above the reply, including on delivery failure.
            _save(store, state)
        _render(bot, store, state, bot_id, fresh=kind == 'search')
        if kind == 'new':
            _request(bot, store, state, 'prompt')
        return {}
    except settings.SettingsError as error:
        _notice(bot, str(error))
        return {}
    except (ValueError, sqlite3.Error, RuntimeError):
        _notice(bot, 'Изменение сохранено, но меню не обновилось. Откройте его заново.' if applied else
                'Изменение не применено. Данные устарели или заняты; откройте меню заново.')
        return {}


def handle_callback(bot, store, query, owner, bot_id):
    data = query.get('data', '')
    if not isinstance(data, str) or not data.startswith('picker:'):
        return None
    message = query.get('message', {})
    if (query.get('from', {}).get('id') != owner or message.get('chat', {}).get('id') != owner
            or message.get('chat', {}).get('type') != 'private'
            or message.get('from', {}).get('id') != bot_id):
        bot.toast(query.get('id'), 'Меню доступно только владельцу в личном чате.')
        return {}
    _schema(store)
    applied = False
    try:
        parts = data.split(':')
        if len(parts) not in (4, 5) or len(data.encode('utf-8')) > 64:
            raise ValueError('invalid callback')
        _, nonce, version, action = parts[:4]
        state = _load(store, nonce)
        if (not _current(store, state) or state['owner'] != owner or
                state['message_id'] != message.get('message_id') or version != str(state['version'])):
            raise ValueError('stale callback')
        screen = state['screen']
        permitted = {'topics': {'topic', 'new', 'cancel'},
                     'summary_topics': {'topic', 'cancel'},
                     'choose_topic': {'topic', 'new', 'storage', 'cancel'},
                     'topic': {'view', 'prompt', 'rename', 'members', 'summary', 'topics', 'cancel'},
                     'review': {'apply', 'back', 'cancel'},
                     'picker': {'toggle', 'prev', 'next', 'search', 'reset', 'filter', 'kind', 'all', 'clear', 'review', 'cancel', 'choose_topic'}}
        if action not in permitted[screen] or (len(parts) == 5) != (action in ('toggle', 'topic')):
            raise ValueError('invalid action')
        if action == 'choose_topic' and state['scope'] not in ('topic', 'storage'):
            raise ValueError('invalid scope')
        approved_new_ids = []
        if action == 'apply' and state['scope'] == 'topic':
            reviewed = state.get('topic_storage_review') or {}
            approved_new_ids = reviewed.get('new_ids', [])
            if reviewed != _storage_review(state, approved_new_ids):
                raise ValueError('storage review missing or stale')
        if action in ('toggle', 'topic'):
            index = int(parts[4])
            if str(index) != parts[4]:
                raise ValueError('invalid index')
            if index < 0 or index >= len(state['choices']):
                raise ValueError('invalid choice')
            choice = state['choices'][index]
        # Navigation closes older forms before changing the session's topic.
        # Their persistent tombstones still consume any later noncommand replies.
        store.db.execute('UPDATE picker_inputs SET used=1 WHERE owner=?', (owner,))
        state['version'] += 1
        state.pop('topic_storage_review', None)
        # Persist the consumed version before side effects, so retries cannot apply twice.
        _save(store, state)
        if action == 'cancel':
            _cancel(store, owner)
            bot.toast(query.get('id'), 'Отменено')
            return {}
        if action == 'summary':
            _cancel(store, owner)
            bot.toast(query.get('id'), 'Готовлю сводку')
            return {'topic_id': state['topic_id']}
        if action == 'topic' and screen == 'summary_topics':
            _cancel(store, owner)
            bot.toast(query.get('id'), 'Готовлю сводку')
            return {'topic_id': choice}
        if action == 'view':
            _render(bot, store, state, bot_id)
            for part in _chunks(settings.get_topic(store, state['topic_id'])['prompt']):
                bot.send(part)
        elif action in ('search', 'new', 'prompt', 'rename'):
            _render(bot, store, state, bot_id)
            _request(bot, store, state, action)
        else:
            if action == 'topic':
                if screen == 'choose_topic':
                    _topic_picker(store, state, choice, search=state.get('search', ''), page=state['page'])
                else:
                    state.update(topic_id=choice, screen='topic')
            elif action == 'choose_topic':
                state.update(screen='choose_topic', scope='choose_topic', initial=[], draft=[], page=0, selected_only=False)
                state.pop('topic_id', None)
            elif action == 'storage':
                ids = list(store.allowed_chats())
                state.update(scope='storage', screen='picker', initial=ids, draft=ids[:], selected_only=False)
            elif action == 'topics':
                state['screen'] = 'topics'
            elif action == 'members':
                _topic_picker(store, state, state['topic_id'])
            elif action == 'toggle':
                if choice in state['draft']:
                    state['draft'].remove(choice)
                else:
                    state['draft'].append(choice)
            elif action in ('prev', 'next'):
                state['page'] += -1 if action == 'prev' else 1
            elif action == 'reset':
                state.update(search='', page=0)
            elif action == 'kind':
                current = CHAT_TYPES.index(state.get('chat_type', 'all'))
                state.update(chat_type=CHAT_TYPES[(current + 1) % len(CHAT_TYPES)], page=0)
            elif action == 'filter':
                state.update(selected_only=not state['selected_only'], page=0)
            elif action in ('all', 'clear'):
                ids = set(state['draft'])
                ids = ids | set(state['choices']) if action == 'all' else ids - set(state['choices'])
                state['draft'] = sorted(ids)
            elif action in ('review', 'back'):
                state['screen'] = 'review' if action == 'review' else 'picker'
            elif action == 'apply':
                if state['scope'] == 'storage':
                    result = store.set_allowed_chats(state['draft'], expected_revision=state['access'],
                        expected_settings_revision=state['preferences'], reject_busy=True)
                    if result is None:
                        raise ValueError('busy')
                elif state['scope'] == 'auto':
                    settings.set_auto_chats(store, state['draft'], expected_revision=state['preferences'])
                else:
                    settings.set_topic_chats_with_storage(store, state['topic_id'], state['draft'],
                        expected_revision=state['preferences'], expected_access_revision=state['access'],
                        approved_new_chat_ids=approved_new_ids)
                applied = True
                _cancel(store, owner)
                text = ('Выбор сохранён для автоматического анализа. Откройте /digests on, чтобы проверить '
                        'условия и включить вечерние сводки.' if state['scope'] == 'auto' else
                        'Выбор сохранён. Если вечерние сводки были включены, подтвердите обновлённые настройки через /digests on.')
                if state['scope'] == 'topic':
                    topic = settings.get_topic(store, state['topic_id'])
                    text = f"Тема «{topic['name']}»: сохранено чатов — {len(state['draft'])}.\n" + text
                if store.meta('cleanup_pending') == '1':
                    text += '\nИзменения применены; локальная очистка требует завершения.'
                bot.call('editMessageText', chat_id=owner, message_id=state['message_id'], text=text,
                         reply_markup={'inline_keyboard': []})
                bot.toast(query.get('id'), 'Сохранено')
                return {}
            _render(bot, store, state, bot_id)
        bot.toast(query.get('id'))
    except settings.SettingsError as error:
        bot.toast(query.get('id'), str(error))
    except (ValueError, KeyError, TypeError, sqlite3.Error, RuntimeError):
        bot.toast(query.get('id'), 'Выбор сохранён, но меню не обновилось. Откройте его заново.' if applied else
                  'Меню устарело или данные заняты. Откройте его заново.')
    return {}
