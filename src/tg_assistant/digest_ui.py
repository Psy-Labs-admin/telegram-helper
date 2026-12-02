"""Owner-only review and controls for scheduled cloud analysis."""
import time
from datetime import datetime

from . import digests
from .approval import _preview_parts
from .dates import get_timezone


def status_text(store):
    config = store.db.execute('SELECT * FROM digest_config WHERE id=1').fetchone()
    active = bool(digests.active_grant(store))
    text = ('Вечерние сводки: ' + ('включены' if active else 'выключены') + '.\n'
            'Ежедневно в ' + ', '.join(digests.schedule_times(store)) + ' (' + get_timezone().key + ').\n'
            + ('За предыдущие 24 часа.\n' if digests.schedule_times(store) == ['21:00'] else 'С предыдущей плановой границы до текущей, без пересечения выпусков.\n')
            + 'Отдельные темы и чаты; заказы и вакансии — разными списками.\n')
    if config and config['reason']:
        text += config['reason'] + '\n'
    elif config and config['enabled'] and not active:
        text += 'Настройки изменились. Нужно новое подтверждение.\n'
    if active:
        text += 'Следующий выпуск: ' + datetime.fromtimestamp(digests.next_slot(time.time(), digests.schedule_times(store)), get_timezone()).strftime('%d.%m %H:%M') + '.\n'
    last = store.db.execute('SELECT slot,state FROM digest_runs ORDER BY slot DESC LIMIT 1').fetchone()
    if last:
        labels = {'delivered': 'доставлен', 'delivery_unknown': 'доставка не подтверждена; автоматического повтора нет',
                  'running': 'обрабатывается', 'ready': 'готов к отправке', 'cancelled': 'отменён',
                  'skipped': 'пропущен', 'failed': 'не завершён'}
        text += 'Последний выпуск: ' + labels.get(last['state'], last['state']) + '.\n'
    return text + '\n/digests on — проверить и включить\n/digests off — отключить\n/digests time 09:00 21:00 — задать время выпусков\n/workchats — рабочие чаты\n/topics — темы и их промпты'


def _review_text(store, grant):
    times = grant.get('times', ['21:00'])
    period = ('Каждый выпуск включает предыдущие 24 часа, в том числе первый.' if times == ['21:00'] else
              'Каждый выпуск, включая первый, охватывает сообщения с предыдущего времени расписания до текущего. '
              'Например, при 09:00 и 21:00 окна идут 21:00–09:00 и 09:00–21:00. Начальная граница включена, конечная входит в следующий выпуск.')
    lines = ['Разрешение на автоматический анализ',
             f"Каждый день в {', '.join(times)} ({grant['timezone']}).", period,
             'При переводе часов неоднозначное время используется один раз, первое вхождение. '
             'Несуществующее время переносится на первую доступную минуту.',
             f"Получатель текста: Z.ai / {grant['model']}.",
             'Будет отправляться текст только перечисленных рабочих чатов в рамках каждой темы. '
             'Один чат в нескольких темах может отправляться несколько раз. '
             'Модель не получает доступ к Telegram, базе или ключам.',
             f"Общий лимит автоматического анализа в сутки: {grant['max_calls']} запросов, "
             f"{grant['max_input_chars']} символов пакетов и до {grant['max_output_tokens']} токенов ответа на запрос. "
             'Это ограничение объёма, не гарантия фиксированной цены. При лимите выпуск будет помечен неполным.',
             'Голосовые, вложения без текста и пересылки с неизвестным или неразрешённым источником пропускаются. '
             'Старые сообщения без сведений о пересылке тоже пропускаются до обновления сборщиком.',
             'Мак должен быть включён, приложение разблокировано. После сна обрабатывается только последний выпуск; '
             'пропущенные окна не отправляются автоматически.',
             'Изменение тем, промптов или рабочих чатов приостанавливает сводки до нового подтверждения.',
             'Остальные запросы сохраняют ручной предпросмотр. Результаты хранятся также в Telegram.']
    for topic in grant['topics']:
        names = []
        for chat_id in topic['chat_ids']:
            row = store.db.execute('SELECT title FROM chats WHERE id=?', (chat_id,)).fetchone()
            names.append(f"• {(row['title'] if row else '') or 'Чат'} · {chat_id}")
        lines.extend(['\nТема: ' + topic['name'], 'Промпт:\n' + topic['prompt'], 'Чаты:\n' + '\n'.join(names)])
    assigned = {id for topic in grant['topics'] for id in topic['chat_ids']}
    unused = len(set(grant['work_chats']) - assigned)
    if unused:
        lines.append(f'Рабочих чатов без темы: {unused}. Они не войдут в сводки.')
    return '\n\n'.join(lines)


def handle_message(bot, store, message, owner, available=True):
    text = message.get('text', '').strip()
    if not text or text.split()[0].split('@')[0] != '/digests':
        return False
    if message.get('from', {}).get('id') != owner or message.get('chat', {}).get('id') != owner or message.get('chat', {}).get('type') != 'private':
        return True
    if not available:
        bot.send('Вечерние сводки доступны при подключении GLM. /help — текущий режим.')
        return True
    argument = text.partition(' ')[2].strip().lower()
    if argument in ('off', 'stop', 'выкл'):
        digests.disable(store)
        bot.send('Вечерние сводки отключены. Новые пакеты не отправятся. Уже отправленный запрос отменить нельзя.')
    elif argument in ('on', 'вкл') or argument.startswith('time '):
        try:
            if argument.startswith('time '):
                digests.set_schedule(store, argument[5:])
            token, grant = digests.create_review(store, owner)
        except ValueError as error:
            bot.send(str(error))
            return True
        try:
            for part in _preview_parts(_review_text(store, grant)):
                bot.send(part, formatted=False)
            result = bot.send('Проверьте все условия выше. Включить автоматические сводки? Подтверждение действует 15 минут.',
                              keyboard={'inline_keyboard': [[{'text': 'Включить вечерние сводки' if grant.get('times', ['21:00']) == ['21:00'] else 'Включить сводки', 'callback_data': 'digest:on:' + token}]]})
            with store.db:
                store.db.execute('UPDATE digest_reviews SET message_id=? WHERE token=?', (result['message_id'], token))
        except Exception:
            with store.db:
                store.db.execute('DELETE FROM digest_reviews WHERE token=?', (token,))
            raise
    else:
        bot.send(status_text(store))
    return True


def handle_callback(bot, store, query, owner, available=True):
    data = query.get('data', '')
    if not data.startswith('digest:'):
        return False
    message = query.get('message') or {}
    if (not available or query.get('from', {}).get('id') != owner or
            message.get('chat', {}).get('id') != owner or message.get('chat', {}).get('type') != 'private'):
        bot.toast(query['id'], 'Недоступно.')
        return True
    try:
        if not data.startswith('digest:on:'):
            raise ValueError('Откройте /digests заново.')
        digests.activate(store, data.removeprefix('digest:on:'), owner, message.get('message_id'))
        bot.toast(query['id'], 'Включено')
        bot.send(status_text(store))
    except ValueError as error:
        bot.toast(query['id'], str(error))
    return True
