"""Local topic settings and inactive auto-analysis preferences. No dispatch."""
from contextlib import contextmanager
import sqlite3
import time
import unicodedata

from .glm_api import ENDPOINT, MODEL


class SettingsError(RuntimeError):
    pass


DEFAULT_TOPICS = (
    ('Агентство', 'Раздели проекты и вакансии. Указывай подтверждения из сообщений. Если критерии неизвестны, не утверждай, что предложение подходит.'),
    ('Личное', 'Кратко выдели задачи, решения и то, что требует внимания. Не придумывай сроки; опирайся на сообщения.'),
    ('Бизнес', 'Кратко выдели действия и возможности для бизнеса. Подкрепляй выводы фактами из сообщений.'),
)
DEFAULT_PROMPT = 'Кратко выдели важное по теме, опираясь на сообщения. Не придумывай факты и сроки.'


def bump_revision(store):
    store.db.execute("INSERT INTO meta VALUES('chat_settings_revision','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")


def ensure_schema(store):
    # Individual statements deliberately avoid executescript's implicit commit.
    store.db.execute('CREATE TABLE IF NOT EXISTS chat_topics(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,name_key TEXT NOT NULL UNIQUE,prompt TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1)')
    store.db.execute('CREATE TABLE IF NOT EXISTS topic_chats(topic_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,PRIMARY KEY(topic_id,chat_id))')
    store.db.execute("CREATE TABLE IF NOT EXISTS auto_chat_preferences(chat_id INTEGER PRIMARY KEY,enabled_from REAL NOT NULL,endpoint TEXT NOT NULL,model TEXT NOT NULL,revision INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'configured_inactive')")
    if not store.meta('chat_settings_seeded'):
        for name, prompt in DEFAULT_TOPICS:
            store.db.execute('INSERT OR IGNORE INTO chat_topics(name,name_key,prompt) VALUES(?,?,?)', (name, _name_key(name), prompt))
        store.db.execute("INSERT INTO meta VALUES('chat_settings_seeded','1')")


def revision(store):
    return store.meta('chat_settings_revision', '0')


def _name_key(name):
    return unicodedata.normalize('NFKC', name).casefold().replace('ё', 'е')


def _name(name):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise SettingsError('Название темы должно содержать от 1 до 60 символов.')
    return name.strip()


def _prompt(prompt):
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 3000:
        raise SettingsError('Инструкция темы должна содержать от 1 до 3000 символов.')
    return prompt.strip()


@contextmanager
def _mutation(store, expected_revision):
    if store.db.in_transaction:
        raise SettingsError('Завершите текущую операцию и повторите изменение настроек.')
    try:
        with store.db:
            store.db.execute('BEGIN IMMEDIATE')
            if expected_revision is not None and str(expected_revision) != revision(store):
                raise SettingsError('Настройки изменились. Откройте выбор заново.')
            if store.settings_busy():
                raise SettingsError('Дождитесь завершения текущего анализа или отправки.')
            yield
    except sqlite3.IntegrityError:
        raise SettingsError('Тема с таким названием уже существует.') from None


def list_topics(store):
    return [dict(r) for r in store.db.execute('SELECT id,name,prompt,revision FROM chat_topics ORDER BY id')]


def get_topic(store, id):
    row = store.db.execute('SELECT id,name,prompt,revision FROM chat_topics WHERE id=?', (id,)).fetchone()
    return dict(row) if row else None


def _require_topic(store, id):
    topic = get_topic(store, id)
    if topic is None:
        raise SettingsError('Тема больше не существует. Откройте список заново.')
    return topic


def create_topic(store, name, prompt=None, *, expected_revision=None):
    name, prompt = _name(name), _prompt(DEFAULT_PROMPT if prompt is None else prompt)
    with _mutation(store, expected_revision):
        if store.db.execute('SELECT count(*) FROM chat_topics').fetchone()[0] >= 30:
            raise SettingsError('Можно создать не более 30 тем.')
        id = store.db.execute('INSERT INTO chat_topics(name,name_key,prompt) VALUES(?,?,?)', (name, _name_key(name), prompt)).lastrowid
        bump_revision(store)
    return id


def update_topic(store, id, *, name=None, prompt=None, expected_revision=None):
    with _mutation(store, expected_revision):
        topic = _require_topic(store, id)
        name = topic['name'] if name is None else _name(name)
        prompt = topic['prompt'] if prompt is None else _prompt(prompt)
        if (name, prompt) != (topic['name'], topic['prompt']):
            store.db.execute('UPDATE chat_topics SET name=?,name_key=?,prompt=?,revision=revision+1 WHERE id=?', (name, _name_key(name), prompt, id))
            bump_revision(store)


def _eligible(store):
    return {r[0] for r in store.db.execute('SELECT a.chat_id FROM allowed_chats a JOIN chats c ON c.id=a.chat_id WHERE a.chat_id NOT IN (777000,?)', (int(store.meta('collector_bot_id', '0')),))}


def _ids(chat_ids):
    try:
        result = set(chat_ids)
    except TypeError:
        raise SettingsError('Некорректный список чатов.') from None
    if any(type(id) is not int for id in result):
        raise SettingsError('Некорректный список чатов.')
    return result


def topic_chat_ids(store, id):
    eligible = _eligible(store)
    return tuple(r[0] for r in store.db.execute('SELECT chat_id FROM topic_chats WHERE topic_id=? ORDER BY chat_id', (id,)) if r[0] in eligible)


def set_topic_chats(store, id, chat_ids, *, expected_revision=None):
    selected = _ids(chat_ids)
    with _mutation(store, expected_revision):
        _require_topic(store, id)
        if not selected <= _eligible(store):
            raise SettingsError('Сначала разрешите выбранные чаты в списке доступа.')
        current = {r[0] for r in store.db.execute('SELECT chat_id FROM topic_chats WHERE topic_id=?', (id,))}
        if current != selected:
            store.db.execute('DELETE FROM topic_chats WHERE topic_id=?', (id,))
            store.db.executemany('INSERT INTO topic_chats VALUES(?,?)', [(id, chat) for chat in sorted(selected)])
            store.db.execute('UPDATE chat_topics SET revision=revision+1 WHERE id=?', (id,))
            bump_revision(store)


def _reviewed_ids(chat_ids):
    # Validate before deduplicating: True and 1 compare equal in a set.
    try:
        values = list(chat_ids)
    except TypeError:
        raise SettingsError('Некорректный список чатов.') from None
    if any(type(id) is not int for id in values):
        raise SettingsError('Некорректный список чатов.')
    return set(values)


def set_topic_chats_with_storage(store, id, chat_ids, *, expected_revision,
                                 expected_access_revision, approved_new_chat_ids):
    """Apply a reviewed topic selection and its new storage permissions together."""
    if (type(id) is not int or not isinstance(expected_revision, str)
            or not isinstance(expected_access_revision, str)):
        raise SettingsError('Некорректные параметры выбора темы.')
    selected = _reviewed_ids(chat_ids)
    approved = _reviewed_ids(approved_new_chat_ids)
    with _mutation(store, expected_revision):
        _require_topic(store, id)
        if expected_access_revision != store.access_revision():
            raise SettingsError('Список доступа изменился. Откройте выбор заново.')
        known = {r[0] for r in store.db.execute('SELECT id FROM chats')}
        banned = {777000, int(store.meta('collector_bot_id', '0'))}
        if selected & banned or not selected <= known:
            raise SettingsError('Можно разрешить только известные несистемные чаты.')
        allowed = set(store.allowed_chats())
        if approved != selected - allowed:
            raise SettingsError('Список новых разрешений изменился. Откройте выбор заново.')
        store._apply_allowed_chats(allowed | selected)
        current = {r[0] for r in store.db.execute('SELECT chat_id FROM topic_chats WHERE topic_id=?', (id,))}
        if current != selected:
            store.db.execute('DELETE FROM topic_chats WHERE topic_id=?', (id,))
            store.db.executemany('INSERT INTO topic_chats VALUES(?,?)', [(id, chat) for chat in sorted(selected)])
            store.db.execute('UPDATE chat_topics SET revision=revision+1 WHERE id=?', (id,))
            bump_revision(store)


def auto_chat_ids(store):
    eligible = _eligible(store)
    return tuple(r[0] for r in store.db.execute('SELECT chat_id FROM auto_chat_preferences ORDER BY chat_id') if r[0] in eligible)


def set_auto_chats(store, chat_ids, *, expected_revision=None):
    selected = _ids(chat_ids)
    with _mutation(store, expected_revision):
        if not selected <= _eligible(store):
            raise SettingsError('Сначала разрешите выбранные чаты в списке доступа.')
        current = {r[0] for r in store.db.execute('SELECT chat_id FROM auto_chat_preferences')}
        if current != selected:
            store.db.executemany('DELETE FROM auto_chat_preferences WHERE chat_id=?', [(id,) for id in current - selected])
            bump_revision(store)
            store.db.executemany('INSERT INTO auto_chat_preferences(chat_id,enabled_from,endpoint,model,revision) VALUES(?,?,?,?,?)', [(id, time.time(), ENDPOINT, MODEL, int(revision(store))) for id in sorted(selected - current)])


def revoke_chats(store, chat_ids, *, bump=True):
    """Called inside the allowlist transaction, including explicit legacy denial."""
    ids = tuple(chat_ids)
    if not ids:
        return False
    placeholders = ','.join('?' for _ in ids)
    topics = [r[0] for r in store.db.execute(f'SELECT DISTINCT topic_id FROM topic_chats WHERE chat_id IN ({placeholders})', ids)]
    store.db.execute(f'DELETE FROM topic_chats WHERE chat_id IN ({placeholders})', ids)
    store.db.executemany('UPDATE chat_topics SET revision=revision+1 WHERE id=?', [(id,) for id in topics])
    removed = store.db.execute(f'DELETE FROM auto_chat_preferences WHERE chat_id IN ({placeholders})', ids).rowcount
    changed = bool(topics or removed)
    if changed and bump:
        bump_revision(store)
    return changed


def topic_snapshot(store, id):
    # One read transaction makes metadata and membership a coherent snapshot.
    if store.db.in_transaction:
        return dict(_require_topic(store, id), chat_ids=topic_chat_ids(store, id))
    with store.db:
        store.db.execute('BEGIN')
        return dict(_require_topic(store, id), chat_ids=topic_chat_ids(store, id))


def panel_chat_metadata(store, chat_ids):
    """Only catalog fields shown in the local review; never messages or errors."""
    ids = _reviewed_ids(chat_ids)
    if not ids:
        return []
    slots = ','.join('?' for _ in ids)
    rows = [dict(row) for row in store.db.execute(
        f'SELECT id,title,kind,username,active FROM chats WHERE id IN ({slots}) ORDER BY id', sorted(ids))]
    from . import forum
    for row in rows:
        restricted = forum.source(store, row['id'])
        if restricted:
            row['forum_topic'] = {'id': restricted['topic_id'],
                                  'title': restricted['verified_title'] or restricted['title'],
                                  'state': restricted['state']}
    return rows


def apply_panel_selection(store, topic_id, chat_ids, auto_chat_ids, *, expected_revision,
                          expected_access_revision, approved_new_chat_ids, expected_metadata):
    """Commit one reviewed topic/storage/complete auto selection transaction."""
    if (type(topic_id) is not int or not isinstance(expected_revision, str)
            or not isinstance(expected_access_revision, str) or not isinstance(expected_metadata, list)):
        raise SettingsError('Некорректные параметры выбора темы.')
    selected, auto, approved = map(_reviewed_ids, (chat_ids, auto_chat_ids, approved_new_chat_ids))
    with _mutation(store, expected_revision):
        if store.meta('selected_storage') != '1' or not store.meta('collector_bot_id'):
            raise SettingsError('Сначала завершите локальную настройку архива.')
        _require_topic(store, topic_id)
        if expected_access_revision != store.access_revision():
            raise SettingsError('Список доступа изменился. Откройте выбор заново.')
        known = {row[0] for row in store.db.execute('SELECT id FROM chats')}
        banned = {777000, int(store.meta('collector_bot_id'))}
        if (selected | auto) & banned or not selected | auto <= known:
            raise SettingsError('Можно выбрать только известные несистемные чаты.')
        allowed = set(store.allowed_chats())
        if approved != selected - allowed or not auto <= allowed | selected:
            raise SettingsError('Список новых разрешений изменился. Откройте выбор заново.')
        current = {r[0] for r in store.db.execute('SELECT chat_id FROM topic_chats WHERE topic_id=?', (topic_id,))}
        current_auto = {r[0] for r in store.db.execute('SELECT chat_id FROM auto_chat_preferences')}
        involved = current | selected | current_auto | auto
        if panel_chat_metadata(store, involved) != expected_metadata:
            raise SettingsError('Данные чатов изменились. Откройте выбор заново.')
        # This private helper joins our transaction and never commits. Only a
        # union is passed, so no stored content or unrelated topics are revoked.
        store._apply_allowed_chats(allowed | selected)
        changed = False
        if current != selected:
            store.db.execute('DELETE FROM topic_chats WHERE topic_id=?', (topic_id,))
            store.db.executemany('INSERT INTO topic_chats VALUES(?,?)', [(topic_id, id) for id in sorted(selected)])
            store.db.execute('UPDATE chat_topics SET revision=revision+1 WHERE id=?', (topic_id,))
            changed = True
        if current_auto != auto:
            store.db.executemany('DELETE FROM auto_chat_preferences WHERE chat_id=?', [(id,) for id in current_auto-auto])
            changed = True
        if changed:
            bump_revision(store)
        store.db.executemany('INSERT INTO auto_chat_preferences(chat_id,enabled_from,endpoint,model,revision) VALUES(?,?,?,?,?)',
                            [(id,time.time(),ENDPOINT,MODEL,int(revision(store))) for id in sorted(auto-current_auto)])
