"""Read-only projection of one completed topic summary, never a second archive."""
import json

from . import approval, chat_settings, forum, opportunities, topic_summary


def latest(store, topic_id):
    """Called inside the panel's read transaction; no model calls or writes."""
    topic = chat_settings.get_topic(store, topic_id)
    if topic is None:
        raise ValueError('Тема не найдена.')
    result = dict(state='empty', topic_id=topic_id, topic_name=topic['name'],
                  since=None, until=None, generated_at=None, rows=[],
                  counts={'project': 0, 'vacancy': 0},
                  message='Запросите /summary в боте и выберите эту тему. После завершения обновите таблицу.')
    tables = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'approval_packets', 'approval_batches', 'analysis_job_topics'} <= tables:
        return result
    row = store.db.execute('''SELECT p.* FROM approval_packets p
      JOIN analysis_job_topics a ON a.update_id=p.update_id
      WHERE a.topic_id=? ORDER BY p.created DESC,p.id DESC LIMIT 1''', (topic_id,)).fetchone()
    if row is None:
        return result
    packet = dict(row)
    job = store.db.execute('SELECT status,question FROM jobs WHERE update_id=?', (packet['update_id'],)).fetchone()
    if packet['state'] != 'sent' or job is None or job['status'] not in ('ready', 'done'):
        result['message'] = 'Последняя сводка ещё не завершена полностью. Дождитесь результата или запросите новую /summary.'
        return result
    try:
        # This validates content/access only; it cannot authorize another send.
        approval.validate_content(store, packet)
        manifest = json.loads(packet['body'])
        snapshot = json.loads(packet['topic'])
        if manifest.get('type') != 'topic_summary_v1' or snapshot['id'] != topic_id:
            raise ValueError('Unsupported result')
        if packet['bot_id'] != int(store.meta('collector_bot_id', '0')):
            raise ValueError('Different bot')
        if packet.get('authorization_mode', 'preview') == 'direct':
            origin = store.db.execute('SELECT * FROM analysis_job_topics WHERE update_id=?', (packet['update_id'],)).fetchone()
            if (origin['dispatch_mode'] != 'direct' or origin['owner_id'] != packet['owner_id']
                    or origin['bot_id'] != packet['bot_id'] or job['question'] != packet['question']
                    or {field: origin[field] for field in approval._DIRECT_FIELDS}
                    != json.loads(packet['authorization_context'])):
                raise ValueError('Changed job')
        elif not packet.get('preview_delivered'):
            raise ValueError('Unconfirmed result')
        sources = manifest['sources']
        for source in sources:
            metadata = store.db.execute('SELECT forum_topic_id FROM messages WHERE chat_id=? AND id=?',
                                        (source['chat_id'], source['id'])).fetchone()
            if metadata is None or not forum.message_allowed(store, source['chat_id'], metadata[0]):
                raise ValueError('Source restriction changed')
        requests = manifest['requests']
        batches = store.db.execute('SELECT seq,state,items FROM approval_batches WHERE packet_id=? ORDER BY seq',
                                   (packet['id'],)).fetchall()
        if len(batches) != len(requests) or any(row['seq'] != index or row['state'] != 'sent'
                                               for index, row in enumerate(batches)):
            raise ValueError('Incomplete result')
        items, covered = [], set()
        for batch, request in zip(batches, requests):
            # Revalidate only the stored findings, not the model's raw response.
            items.extend(topic_summary.parse(json.dumps({'items': json.loads(batch['items'])}), request))
            fragments = json.loads(json.loads(request)['messages'][1]['content'])['fragments']
            covered.update(fragment['source_id'] for fragment in fragments)
        if covered != {topic_summary.source_id(source) for source in sources}:
            raise ValueError('Incomplete sources')
        # rows prepares exactly once, matching the manual Telegram renderer.
        rows = opportunities.rows(items, sources)
        result.update(state='ready', rows=rows, since=manifest['coverage']['since'],
                      until=manifest['coverage']['until'], generated_at=packet['created'],
                      counts={category: sum(row['category'] == category for row in rows)
                              for category in ('project', 'vacancy')},
                      message='Предложения из последней завершённой /summary. Оценка основана на объявлениях; компании не проверены. Данные доступны, пока исходные сообщения хранятся локально (72 часа).')
        return result
    except (approval.ApprovalError, ValueError, TypeError, KeyError, AttributeError):
        result.update(state='stale', message='Результат больше не доступен: изменились источники, настройки темы или срок хранения. Запросите новую /summary.')
        return result
