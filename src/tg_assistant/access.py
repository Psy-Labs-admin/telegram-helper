"""Owner-facing commands for the persistent chat allowlist.

The caller must authorize the owner before invoking this helper.
"""

import re


PAGE_SIZE = 20
TITLE_LENGTH = 80
SEARCH_LENGTH = 120
SEARCH_HELP = ('Укажите название, имя, @username или ID: /findchat Работа. '
               'Следующая страница: /findchat Работа --page 2.')


def _title(value):
    title = ' '.join((value or 'Без названия').split()) or 'Без названия'
    return title if len(title) <= TITLE_LENGTH else title[:TITLE_LENGTH - 1] + '…'


def access_command(store, text, bot_id):
    """Return a plain-text command response, or None for another command."""
    parts = (text or '').split()
    if not parts:
        return None
    command = parts[0].split('@', 1)[0].lower()
    if command not in ('/chats', '/findchat', '/allowed', '/allow', '/deny'):
        return None
    if not re.fullmatch(r'/[a-z]+(?:@[A-Za-z0-9_]+)?', parts[0], re.IGNORECASE):
        return 'Некорректная команда. Используйте /chats, /findchat название, /allowed, /allow ID или /deny ID.'

    if command in ('/chats', '/findchat', '/allowed'):
        query = None
        if command == '/findchat':
            words = parts[1:]
            page = 1
            if '--page' in words:
                if (len(words) < 3 or words[-2] != '--page' or words.count('--page') != 1
                        or not re.fullmatch(r'[0-9]{1,10}', words[-1]) or int(words[-1]) < 1):
                    return SEARCH_HELP
                page = int(words[-1]); words = words[:-2]
            query = ' '.join(words)
            if not query:
                return SEARCH_HELP
            if len(query) > SEARCH_LENGTH:
                return f'Сократите название для поиска до {SEARCH_LENGTH} символов.'
        elif len(parts) > 2 or (len(parts) == 2 and
                (not re.fullmatch(r'[0-9]{1,10}', parts[1]) or int(parts[1]) < 1)):
            return f'Укажите положительный номер страницы: {command} 1.'
        else:
            page = int(parts[1]) if len(parts) == 2 else 1
        if command in ('/chats', '/findchat'):
            source = 'chats c LEFT JOIN allowed_chats a ON a.chat_id=c.id'
            id_column = 'c.id'
        else:
            source = 'allowed_chats a LEFT JOIN chats c ON c.id=a.chat_id'
            id_column = 'a.chat_id'
        where = f' WHERE {id_column} NOT IN (?,?)'
        params = [777000, bot_id]
        matches = store.search_chat_metadata(query, excluded=(777000, bot_id)) if query is not None else None
        total = len(matches) if matches is not None else store.db.execute('SELECT count(*) FROM ' + source + where, params).fetchone()[0]
        if not total:
            if query is not None:
                return (f'Чаты по названию «{query}» не найдены. Попробуйте более короткую часть названия. '
                        'Новые чаты появятся после синхронизации; /chats — весь список.')
            if command == '/allowed':
                return 'Разрешённых чатов пока нет. Откройте /chats и добавьте нужный чат: /allow ID.'
            return 'Известных чатов пока нет. Повторите /chats после синхронизации.'
        pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
        page_command = f'/findchat {query} --page' if query is not None else command
        if page > pages:
            return f'Страницы {page} нет. Всего страниц: {pages}. Используйте {page_command} {pages}.'
        if matches is not None:
            allowed = set(store.allowed_chats())
            rows = [r | {'allowed': r['id'] in allowed} for r in matches[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]]
        else:
            rows = store.db.execute(
                f'SELECT {id_column} AS id,substr(c.title,1,200) AS title,c.active,'
                'a.chat_id IS NOT NULL AS allowed FROM ' + source + where +
                f' ORDER BY {id_column} LIMIT ? OFFSET ?',
                [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        heading = 'Чаты' if command == '/chats' else 'Разрешённые чаты'
        if query is not None:
            heading = f'Поиск «{query}»'
        lines = [f'{heading}: страница {page}/{pages}, всего {total}.']
        if matches and matches[0]['search_match'] == 'similar':
            lines.append('Точных совпадений нет. Похожие названия — проверьте перед выбором.')
        for row in rows:
            status = 'разрешён' if row['allowed'] else 'запрещён'
            inactive = ' · неактивен' if not row['active'] else ''
            title = row['title'] or ('@' + row.get('username') if isinstance(row, dict) and row.get('username') else None)
            lines.append(f"{row['id']} · {_title(title)} · {status}{inactive}")
        if page < pages:
            lines.append(f'Следующая страница: {page_command} {page + 1}.')
        if command == '/chats':
            lines.append('Найти по названию: /findchat название.')
        lines.append('Изменить доступ: /allow ID или /deny ID.')
        return '\n'.join(lines)

    if len(parts) != 2 or not re.fullmatch(r'-?[0-9]{1,19}', parts[1]):
        return f'Укажите один числовой ID чата: {command} -1001234567890.'
    chat_id = int(parts[1])
    if not -(2 ** 63) <= chat_id < 2 ** 63 or chat_id == 0:
        return 'Некорректный ID чата. Выберите ID из /chats.'
    if chat_id in (777000, bot_id):
        return 'Доступ к служебному чату Telegram и чату этого бота запрещён.'
    allowed = chat_id in store.allowed_chats()
    known = store.db.execute('SELECT 1 FROM chats WHERE id=?', (chat_id,)).fetchone()
    if not known and not (command == '/deny' and allowed):
        return 'Неизвестный ID чата. Выберите ID из /chats.'
    desired = command == '/allow'
    if allowed == desired:
        return f'Чат {chat_id} уже ' + ('разрешён.' if desired else 'запрещён.')
    changed = store.set_chat_allowed(chat_id, desired, reject_busy=True)
    if changed is None:
        return 'Сейчас обрабатывается или отправляется ответ. Дождитесь доставки ответа и повторите команду.'
    result = f'Чат {chat_id} ' + ('разрешён.' if desired else 'запрещён.')
    if not desired and store.meta('selected_storage') == '1':
        result += ' Локальные сообщения этого чата и сохранённые пакеты подтверждения удалены.'
    if desired and store.meta('selected_storage') == '1':
        result += ' Сбор сообщений начнётся при следующей синхронизации.'
    if not desired and not store.allowed_chats():
        result += ' Разрешённых чатов больше нет. Откройте /chats и добавьте нужный чат: /allow ID.'
    return result
