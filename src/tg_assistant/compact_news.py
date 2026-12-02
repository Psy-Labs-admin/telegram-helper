"""One short, grounded news edition for manual and scheduled topic results."""
from datetime import datetime

from . import report_coverage, opportunities
from .compact_offers import _plain, units
from .digest_content import message_link

MAX_UNITS = 3400
MAX_ITEMS = 5

INSTRUCTIONS = (
    'Для useful/thought пиши как редактор короткой сводки новостей. '
    'Выбирай значимые события, применимые идеи, изменения, решения и сроки по теме. '
    'Флуд, рекламу без пользы и повтор одной мысли пропускай. '
    'title — конкретный заголовок до 80 символов. detail — до 240 символов: '
    'что произошло, почему важно владельцу и какое действие следует из текста. '
    'Если действие или срок не указаны, не придумывай их. '
    'Объединяй повторные сообщения об одном событии, сохраняя источники. '
    'priority — целое 0–3 по полезности теме, 3 самое важное. '
    'Не заполняй выпуск малозначимыми пунктами ради количества. '
)


def _short(value, limit):
    value = _plain(str(value or ''))
    if units(value) <= limit:
        return value
    while units(value) > limit - 1:
        value = value[:-1]
    return value.rstrip() + '…'


def render(topic, start, end, items, sources, coverage, zone):
    """Return a bounded edition plus original item indices actually delivered."""
    from .topic_summary import author, source_id
    lookup = {source_id(source): source for source in sources}
    for item in items:
        if not item['source_ids'] or any(ref not in lookup for ref in item['source_ids']):
            raise ValueError('Неизвестный источник пункта.')
    def date(value):
        if isinstance(value, datetime):
            return value.astimezone(zone).strftime('%d.%m %H:%M')
        return datetime.fromtimestamp(value, zone).strftime('%d.%m %H:%M')
    header = f"{_short((topic or {}).get('name', 'Сводка'), 80)} · главное\n{date(start)} — {date(end)} ({zone})"
    if coverage['processing'] == 'complete':
        footer = (f"\n\nПокрытие: проанализировано {coverage['analyzed']} из {coverage['eligible']}. "
                  f"Сохранено {coverage['stored']}, исключено {coverage['excluded']}.")
        footer += (' Синхронизация Telegram подтверждена.' if coverage['collection'] == 'synced' else
                   ' Полнота загрузки Telegram не подтверждена.')
    else:
        footer = '\n\nПокрытие: ' + report_coverage.render(coverage)
    if coverage.get('skipped_windows'):
        footer += f" Пропущено выпусков: {coverage['skipped_windows']}."

    if coverage.get('unavailable_before') is not None:
        footer += ' Часть периода вышла за срок локального хранения. Полная сводка запрошенного периода невозможна.'
    if coverage['processing'] != 'complete':
        footer += ' Частичный результат.'
    if coverage.get('repeated'):
        footer += f" Ранее показанные повторы: {coverage['repeated']}."
    offers = [item for item in items if item['category'] in ('project', 'vacancy')]
    review_count = sum(opportunities._needs_review(item) for item in offers)
    risky_count = sum(bool(item.get('risk_signals')) for item in offers)
    unassessed_count = sum(item.get('opportunity', {}).get('decision') not in
                          ('shortlist', 'clarify', 'reserve') for item in offers)
    notices = [f'{label} {count}' for label, count in
               (('требуют проверки', review_count), ('с сигналами риска', risky_count),
                ('без оценки', unassessed_count)) if count]
    if notices:
        footer += '\nПредложения в таблице: ' + '; '.join(notices) + '.'
    footer += '\nПодробности и все источники — Панель → Результаты.'
    ranked = sorted(enumerate(items), key=lambda pair: pair[1].get('priority', 0), reverse=True)
    cards, displayed, seen = [], [], set()
    for index, item in ranked:
        is_offer = item['category'] in ('project', 'vacancy')
        if is_offer and (opportunities._needs_review(item) or item.get('risk_signals') or
                         item.get('opportunity', {}).get('decision') not in ('shortlist', 'clarify')):
            continue
        key = (' '.join(item['title'].casefold().split()), ' '.join(item['detail'].casefold().split()))
        if key in seen:
            continue
        seen.add(key)
        source = lookup[item['source_ids'][0]]
        link = message_link(source)
        people = list(dict.fromkeys(author(lookup[ref]) for ref in item['source_ids']))
        evidence = _short('; '.join(people), 180) + ' · ' + _short(source.get('title', ''), 60)
        evidence += '\n' + (link or f"Сообщение {source['id']} · прямая ссылка недоступна")
        card = f"{len(cards) + 1}. {_short(item['title'], 80)}\n{_short(item['detail'], 240)}\n{evidence}"
        if is_offer:
            card += '\nОценка по объявлению; компания не проверена.'
        candidate = header + '\n\n' + '\n\n'.join(cards + [card]) + footer
        if units(candidate) > MAX_UNITS:
            break
        cards.append(card)
        displayed.append(index)
        if len(cards) == MAX_ITEMS:
            break
    if not cards:
        cards.append('Полезных находок в обработанных сообщениях нет.' if coverage['processing'] == 'complete'
                     else 'Пока нет подтверждённых находок. Обработка периода не завершена.')
    return header + '\n\n' + '\n\n'.join(cards) + footer, displayed
