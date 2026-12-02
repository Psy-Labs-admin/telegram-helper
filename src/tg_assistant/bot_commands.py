"""Shared owner-only Telegram command menu; contains no credentials."""

COMMANDS = [
    {'command': name, 'description': description} for name, description in [
        ('help', 'Помощь'), ('status', 'Состояние загрузки'),
        ('chats', 'Выбрать тему, затем её чаты'),
        ('topics', 'Свои темы, промпты и сводки'),
        ('workchats', 'Рабочие чаты для вечерних сводок'),
        ('digests', 'Сводки: время, включение и состояние'),
        ('cancel', 'Закрыть форму настройки'),
        ('findchat', 'Найти ID чата по названию: /findchat Работа'),
        ('allowed', 'Разрешённые чаты'),
        ('allow', 'Разрешить чат: /allow ID'), ('deny', 'Запретить чат: /deny ID'),
        ('ask', 'Задать вопрос'), ('summary', 'Выжимка: /summary название темы'),
    ]
]


def configure_menu(bot):
    scope = {'type': 'chat', 'chat_id': bot.config['owner_id']}
    for language in ('', 'ru'):
        bot.call('setMyCommands', commands=COMMANDS, scope=scope, language_code=language)
