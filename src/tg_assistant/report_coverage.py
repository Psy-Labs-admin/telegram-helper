"""Safe historical coverage shared by Telegram summaries and local results."""


def _count(value):
    return max(0, value) if type(value) is int else 0


def normalize(coverage, *, eligible=None, analyzed=None, failed=False, execution=None):
    """Normalize existing manual/scheduled counters without inventing collection certainty."""
    execution = execution or {}
    stored = _count(coverage.get('stored', coverage.get('saved_messages_in_period', coverage.get('total', 0))))
    excluded_reasons = coverage.get('excluded_reasons', {})
    excluded = _count(coverage.get('excluded', sum(_count(v) for v in excluded_reasons.values())))
    eligible = _count(eligible if eligible is not None else coverage.get('eligible', stored - excluded))
    analyzed = min(eligible, _count(analyzed if analyzed is not None else coverage.get('analyzed', 0)))
    remaining = max(0, eligible - analyzed)
    failure = _count(execution.get('failed_batches', coverage.get('failed_batches', 0)))
    unattempted = _count(execution.get('unattempted_batches', coverage.get('unattempted_batches', 0)))
    processing = ('failed' if failed and not analyzed else 'partial' if failed or remaining or failure or unattempted
                  or coverage.get('unavailable_before') is not None else 'complete')
    stop = execution.get('stop_reason', coverage.get('stop_reason'))
    if stop not in ('budget', 'fatal', 'internal'):
        stop = None
    chats = []
    for chat in coverage.get('chat_info', []):
        chats.append({key: _count(chat.get(key, 0)) for key in ('total', 'analyzed', 'excluded', 'failed')} |
                     {'id': chat.get('id'), 'title': str(chat.get('title') or '')[:200],
                      'collection': 'synced' if chat.get('collection_complete') is True else 'unconfirmed'})
    result = dict(stored=stored, eligible=eligible, analyzed=analyzed, excluded=excluded, remaining=remaining,
                processing=processing, collection='synced' if coverage.get('collection_complete') is True else 'unconfirmed',
                chats=chats, failed_batches=failure, unattempted_batches=unattempted, stop_reason=stop,
                repeated=_count(coverage.get('repeated', 0)),
                skipped_windows=_count(coverage.get('skipped_windows', 0)),
                unavailable_before=coverage.get('unavailable_before'))
    result['summary'] = render(result)
    result['details'] = [f"{chat['title']}: сохранено {chat['total']}, проанализировано {chat['analyzed']}, исключено {chat['excluded']}." for chat in chats]
    return result


def render(coverage):
    """Plain, concise footer; provider error strings never enter this interface."""
    text = (f"Сохранено: {coverage['stored']}. Подходит для анализа: {coverage['eligible']}. "
            f"проанализировано {coverage['analyzed']} из {coverage['eligible']}. Исключено: {coverage['excluded']}. "
            f"Осталось без анализа: {coverage['remaining']}.")
    labels = {'complete': 'завершена', 'partial': 'частичная', 'failed': 'не завершена', 'pending': 'ожидается'}
    text += ' Обработка: ' + labels.get(coverage['processing'], 'ожидается') + '.'
    text += (' Выбранные чаты синхронизированы к концу периода.' if coverage['collection'] == 'synced' else
             ' Полнота загрузки Telegram не подтверждена.')
    if coverage['failed_batches'] or coverage['unattempted_batches']:
        text += (f" Порций без результата: {coverage['failed_batches']}; "
                 f"не отправлено: {coverage['unattempted_batches']}.")
    reasons = {'budget': 'Достигнут лимит запросов.', 'fatal': 'Запросы остановлены из-за ошибки доступа или настроек.',
               'internal': 'Обработка остановлена из-за технической ошибки.'}
    if coverage.get('stop_reason') in reasons:
        text += ' ' + reasons[coverage['stop_reason']]
    return text
