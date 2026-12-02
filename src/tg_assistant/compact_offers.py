"""Pure Telegram offer selection; full reports and analysis remain caller-owned."""
from zoneinfo import ZoneInfo

from . import digest_content, opportunities

MAX_UNITS = 2800
MAX_OFFERS = 5
_TABLE = 'Полная таблица: Панель → тема → Результаты → сводка по дате.'
_MARKUP = str.maketrans({'[': '［', ']': '］', '(': '（', ')': '）', '*': '＊',
                         '`': '｀', '#': '＃'})


def units(text):
    return len(text.encode('utf-16-le')) // 2


def enabled(topic, items):
    return (str((topic or {}).get('name', '')).casefold() in ('agency', 'агентство') or
            bool(items) and all(item['category'] in ('project', 'vacancy') for item in items))


def _plain(value):
    # The manual adapter subsequently parses a Markdown subset. Model/source
    # metadata must never supply that markup, particularly links with a new URL.
    return ' '.join(digest_content._clean(value).split()).translate(_MARKUP)


def _short(value, limit):
    value = _plain(value)
    return value if units(value) <= limit else ''


def _card(index, item, catalog):
    assessment = item.get('opportunity', {})
    evidence = assessment.get('evidence', {})
    refs = item['source_ids']
    ref = evidence.get('source_id')
    if ref not in refs:
        ref = refs[0]
    source = catalog[ref]
    title = (_short(evidence.get('position') or item['title'], 85) or
             ('Проект' if item['category'] == 'project' else 'Вакансия'))
    company = _short(evidence.get('company', ''), 35)
    lines = [f'{index + 1}. {title}' + (' · ' + company if company else '')]
    offer = _short(evidence.get('offer', ''), 150)
    if offer:
        lines.append(offer)
    label = 'откликнуться' if assessment.get('decision') == 'shortlist' else 'уточнить'
    conditions = ['Оценка: ' + label]
    for key, label in (('stages', 'Этапы'), ('agency', 'Агентство')):
        value = evidence.get(key, '')
        conditions.append(label + ': ' + (_short(value, 65) or ('в таблице' if value else 'не указано')))
    lines.append(' · '.join(conditions))
    link = digest_content.message_link(source)
    available = set(digest_content._contacts(source.get('text') or ''))
    contacts = list(dict.fromkeys(item.get('contacts', [])))
    paired = [contact for contact in contacts if contact in available and
              not any(char in contact for char in '`*[]')][:2]
    source_contact = link or 'Прямая ссылка недоступна; источник — в таблице'
    source_contact += ' · ' + (', '.join(paired) if paired else 'контакт отклика не подтверждён')
    lines.append(source_contact)
    if len(paired) < len(contacts):
        lines.append('Другие контакты — в таблице; проверяйте их источник.')
    return '\n'.join(lines)


def render(topic, start, end, items, sources, coverage, timezone):
    """Return one bounded plain message and indices in the caller's item list.

    coverage is already normalized by report_coverage. No preparation, mutation,
    I/O, or delivery fingerprints occur here.
    """
    timezone = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    catalog = {digest_content._source_id(source): source for source in sources}
    for item in items:
        if not item['source_ids'] or any(ref not in catalog for ref in item['source_ids']):
            raise ValueError('Неизвестный источник пункта.')
    offers = [(index, item) for index, item in enumerate(items)
              if item['category'] in ('project', 'vacancy')]
    reserved = sum(item.get('opportunity', {}).get('decision') == 'reserve' for _, item in offers)
    reviewed = sum(opportunities._needs_review(item) for _, item in offers)
    risky = sum(bool(item.get('risk_signals')) for _, item in offers)
    unassessed = sum(item.get('opportunity', {}).get('decision') not in ('shortlist', 'clarify', 'reserve')
                     for _, item in offers)
    candidates = [(index, item) for index, item in offers
                  if item.get('opportunity', {}).get('decision') in ('shortlist', 'clarify')
                  and not opportunities._needs_review(item) and not item.get('risk_signals')]
    candidates.sort(key=lambda pair: (
        0 if pair[1].get('opportunity', {}).get('decision') == 'shortlist' else 1,
        -pair[1].get('priority', 0)))
    name = _short((topic or {}).get('name') or 'Предложения', 70) or 'Предложения'
    header = (f'Сводка: {name}\n{digest_content._date(start, timezone)} — {digest_content._date(end, timezone)} ({timezone})'
              f'\nЗаказы: {sum(item["category"] == "project" for _, item in offers)} · '
              f'Вакансии: {sum(item["category"] == "vacancy" for _, item in offers)}')
    status = {'complete': 'завершена', 'partial': 'частичная',
              'failed': 'не завершена', 'pending': 'ожидается'}.get(coverage['processing'], 'ожидается')
    footer = (f"Проанализировано {coverage['analyzed']}/{coverage['eligible']}; обработка {status}; "
              f"осталось {coverage['remaining']}.\n" +
              ('Синхронизация Telegram подтверждена.' if coverage['collection'] == 'synced' else
               'Полнота загрузки Telegram не подтверждена.'))
    if coverage.get('skipped_windows'):
        footer += f"\nПропущено выпусков: {coverage['skipped_windows']}."
    if coverage.get('unavailable_before') is not None:
        footer += '\nЧасть запрошенного периода уже вне срока хранения.'
    counts = '; '.join(label + ' ' + str(count) for label, count in (
        ('резерв', reserved), ('требуют проверки', reviewed), ('с сигналами риска', risky),
        ('без оценки', unassessed)) if count)
    if counts:
        counts = 'В таблице: ' + counts + '.'
    other_count = len(items) - len(offers)
    if other_count:
        counts += f' Другие находки: {other_count}.'

    def assemble(selected):
        blocks = [header, 'Рекомендации — оценка по объявлению.']
        ordered = [(index, item) for category in ('project', 'vacancy')
                   for index, item in selected if item['category'] == category]
        cards = [(item, _card(number, item, catalog)) for number, (_, item) in enumerate(ordered)]
        for category, label in (('project', 'Проекты и заказы'), ('vacancy', 'Вакансии')):
            grouped = [card for item, card in cards if item['category'] == category]
            if grouped:
                blocks.extend([label, '\n\n'.join(grouped)])
        if not selected:
            blocks.append('Подходящих предложений для короткой сводки нет; проверьте полную таблицу.')
        if any('risk_signals' not in item for _, item in selected):
            blocks.append('Для части предложений сигналы риска не оценены; компания не проверена.')
        blocks.extend([f'Показано {len(selected)} из {len(offers)} предложений.' +
                       (' ' + counts.strip() if counts else ''), footer, _TABLE])
        return '\n\n'.join(blocks)

    selected = []
    for index, item in candidates:
        trial = selected + [(index, item)]
        if units(assemble(trial)) <= MAX_UNITS:
            selected = trial
        if len(selected) == MAX_OFFERS:
            break
    text = assemble(selected)
    # All metadata fields are bounded; no source URL or contact is ever cut.
    if units(text) > MAX_UNITS:
        raise ValueError('Метаданные краткой сводки превышают лимит Telegram.')
    return text, [index for category in ('project', 'vacancy')
                  for index, item in selected if item['category'] == category]
