import json
from datetime import datetime, timezone
from unittest import TestCase

from tg_assistant import digest_content as content, opportunities
from tg_assistant.glm_api import MODEL


def message(chat_id=-10012345, id=1, text='Нужна разработка сайта за 100000 рублей', **kwargs):
    return {'chat_id': chat_id, 'id': id, 'date': '2026-10-13T12:00:00+00:00',
            'text': text, 'title': 'Синтетический чат', 'username': 'synthetic_chat',
            'is_channel': True, **kwargs}


def item(refs, **kwargs):
    return {'category': 'project', 'title': 'Разработка сайта',
            'detail': 'Бюджет 100000 рублей', 'source_ids': refs, **kwargs}


class BatchTests(TestCase):
    topic = {'id': 'synthetic', 'name': 'Агентство', 'prompt': 'Ищи проекты и вакансии.'}

    def test_all_messages_and_all_long_text_characters_are_sent(self):
        messages = [message(id=n, text=f'Сообщение {n}: ' + ('😀 "\\\n ' * 150)) for n in range(1, 25)]
        messages.append(message(id=25, text='Начало' + ('длинный текст\n' * 1500) + 'Конец'))
        batches = content.plan_batches(messages, self.topic, max_chars=3500)
        recovered = {}
        for batch in batches:
            decoded = batch['body'].decode('utf-8')
            self.assertLessEqual(len(decoded), 3500)
            payload = json.loads(decoded)
            self.assertEqual(payload['model'], MODEL)
            self.assertIs(payload['stream'], False)
            self.assertNotIn('tools', payload)
            for fragment in json.loads(payload['messages'][1]['content'])['fragments']:
                recovered.setdefault(fragment['source_id'], '')
                recovered[fragment['source_id']] += fragment['text']
                self.assertIn(fragment['source_id'], batch['fragment_ids'])
            self.assertEqual(set(batch['fragment_ids']),
                             {f'{s["chat_id"]}:{s["id"]}' for s in batch['sources']})
        self.assertEqual(recovered, {f'{m["chat_id"]}:{m["id"]}': m['text'] for m in messages})
        self.assertGreater(len(batches), 1)

    def test_blank_text_is_excluded_but_surrounding_whitespace_preserved(self):
        batches = content.plan_batches([message(id=1, text=' \n '), message(id=2, text='  useful\n')], self.topic)
        fragments = json.loads(json.loads(batches[0]['body'])['messages'][1]['content'])['fragments']
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]['source_id'], '-10012345:2')
        self.assertEqual(fragments[0]['text'], '  useful\n')
        self.assertEqual(fragments[0]['date'], '2026-10-13T12:00:00+00:00')
        self.assertEqual(fragments[0]['chat_id'], -10012345)
        self.assertEqual(content.plan_batches([], self.topic), [])

    def test_prompt_budget_and_invalid_source_fail_before_sending(self):
        with self.assertRaises(ValueError):
            content.plan_batches([message()], {**self.topic, 'prompt': 'x' * 15000})
        for bad in (0, -1, True, None):
            with self.assertRaises(ValueError):
                content.plan_batches([message(id=bad)], self.topic)

    def test_exact_crossposts_analyzed_once_aliases_rehydrated_from_persisted_sources(self):
        messages = [message(), message(chat_id=-10054321, id=8)]
        batch = content.plan_batches(messages, self.topic)[0]
        fragments = json.loads(json.loads(batch['body'])['messages'][1]['content'])['fragments']
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]['source_ids'], ['-10012345:1', '-10054321:8'])
        restored = {'body': batch['body'], 'sources': messages,
                    'fragment_ids': [f'{m["chat_id"]}:{m["id"]}' for m in messages]}
        items = content.parse_result(json.dumps({'items': [item(['-10012345:1'])]}), restored)
        self.assertEqual(items[0]['source_ids'], ['-10012345:1', '-10054321:8'])
        self.assertEqual(batch['fragment_ids'], restored['fragment_ids'])

    def test_thousands_of_duplicate_source_ids_still_fit_serialized_budget(self):
        messages = [message(chat_id=-10012345 - n, id=n + 1, text='Синтетический проект')
                    for n in range(1000)]
        batches = content.plan_batches(messages, self.topic, max_chars=3500)
        self.assertEqual({ref for batch in batches for ref in batch['fragment_ids']},
                         {f'{m["chat_id"]}:{m["id"]}' for m in messages})
        self.assertTrue(all(len(b['body'].decode()) <= 3500 for b in batches))

    def test_identical_words_from_different_authors_keep_their_context(self):
        messages=[message(id=1,text='Полезная мысль',sender_id=11,sender_name='Анна',forwarded=0),
                  message(id=2,text='Полезная мысль',sender_id=12,sender_name='Иван',forwarded=0)]
        batch=content.plan_batches(messages,self.topic)[0]
        fragments=json.loads(json.loads(batch['body'])['messages'][1]['content'])['fragments']
        self.assertEqual([f['author'] for f in fragments],['Анна','Иван'])
        self.assertEqual([f['source_id'] for f in fragments],['-10012345:1','-10012345:2'])


class ValidationTests(TestCase):
    def setUp(self):
        self.batch = content.plan_batches([message()], BatchTests.topic)[0]

    def test_validated_exact_refs_and_no_extra_fields(self):
        parsed = content.parse_result(json.dumps({'items': [item(['-10012345:1', '-10012345:1'])]}), self.batch)
        self.assertEqual(parsed[0]['source_ids'], ['-10012345:1'])
        self.assertEqual(content.parse_result('{"items": []}', self.batch), [])

    def test_malformed_invented_sources_categories_urls_fail_entire_batch(self):
        invalid = [None, 'not json', '```json\n{"items":[]}\n```', '{}', '{"items":null}']
        for bad in (item(['-10012345:999']), item([]), item(['-10012345:1'], category='other'),
                    item(['-10012345:1'], title='https://evil.invalid/'),
                    item(['-10012345:1'], detail='tg://resolve?domain=evil'),
                    item(['-10012345:1'], url='https://evil.invalid/'),
                    item(['-10012345:1'], title=''), item(['-10012345:1'], detail='x' * 6001)):
            invalid.append(json.dumps({'items': [item(['-10012345:1']), bad]}))
        for answer in invalid:
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                content.parse_result(answer, self.batch)

    def test_optional_vacancy_contacts_role_and_risk_are_grounded(self):
        source = message(text='Компания Example, Backend Python. Пишите @real_hiring, '
                         'hr@example.org или https://t.me/actual_recruiter. Предоплата за доступ 5000.')
        batch = content.plan_batches([source], BatchTests.topic)[0]
        vacancy = item(['-10012345:1'], category='vacancy', role='backend',
                       contacts=['@real_hiring', 'hr@example.org', 'https://t.me/actual_recruiter'],
                       risk_signals=['Предоплата за доступ 5000.'])
        parsed = content.parse_result(json.dumps({'items': [vacancy]}), batch)[0]
        self.assertEqual(parsed['contacts'], vacancy['contacts'])
        self.assertEqual(parsed['risk_signals'], vacancy['risk_signals'])
        for changes in ({'contacts': ['@real_hirin']}, {'contacts': ['@imaginary_hiring']},
                        {'contacts': ['https://t.me/actual_recruiter/12']},
                        {'contacts': ['hr@other.org']}, {'role': 'certified_safe'},
                        {'risk_signals': ['Это точно мошенники']}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                content.parse_result(json.dumps({'items': [{**vacancy, **changes}]}), batch)


class DeduplicationTests(TestCase):
    def test_crossposts_and_split_facts_merge_all_evidence(self):
        messages = [message(), message(chat_id=-10054321, id=8,
                                      text='  НУЖНА разработка сайта за 100000 рублей\n')]
        items = [item(['-10012345:1']), item(['-10054321:8']), item(['-10012345:1'])]
        merged = content.deduplicate(items, messages)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['source_ids'], ['-10012345:1', '-10054321:8'])
        self.assertEqual(items[0]['source_ids'], ['-10012345:1'])

    def test_different_terms_or_different_facts_do_not_merge(self):
        messages = [message(), message(id=2, text='Нужна разработка сайта за 200000 рублей')]
        self.assertEqual(len(content.deduplicate(
            [item(['-10012345:1']), item(['-10012345:2'])], messages)), 2)
        self.assertEqual(len(content.deduplicate(
            [item(['-10012345:1']), item(['-10012345:1'], detail='Другая задача')], messages)), 2)

    def test_fingerprints_ignore_ids_keep_budget_and_category(self):
        messages = [message(), message(chat_id=-10054321, id=8),
                    message(id=2, text='Нужна разработка сайта за 200000 рублей')]
        first = content.item_fingerprints(item(['-10012345:1']), messages)
        self.assertEqual(first, content.item_fingerprints(item(['-10054321:8']), messages))
        self.assertNotEqual(first, content.item_fingerprints(item(['-10012345:2']), messages))
        self.assertNotEqual(first, content.item_fingerprints(item(['-10012345:1'], category='vacancy'), messages))
        self.assertEqual(len(first[0]), 64)
        self.assertNotIn('100000', first[0])
        with self.assertRaises(ValueError):
            content.item_fingerprints(item(['-10012345:999']), messages)

    def test_same_source_category_distinct_facts_have_distinct_fingerprints(self):
        messages = [message(text='Два проекта: сайт и приложение. Бюджеты разные.')]
        first = item(['-10012345:1'], title='Сайт', detail='Нужно сделать сайт')
        second = item(['-10012345:1'], title='Приложение', detail='Нужно сделать приложение')
        self.assertNotEqual(content.item_fingerprints(first, messages),
                            content.item_fingerprints(second, messages))
        normalized = {**first, 'title': '  САЙТ\n', 'detail': 'нужно  сделать сайт'}
        self.assertEqual(content.item_fingerprints(first, messages),
                         content.item_fingerprints(normalized, messages))

    def test_optional_fact_fields_participate_in_fingerprint(self):
        source = message(text='Пишите @first_person или @second_person')
        base = item(['-10012345:1'], category='vacancy', role='backend', contacts=['@first_person'])
        for changes in ({'role': 'frontend'}, {'contacts': ['@second_person']},
                        {'risk_signals': ['Пишите @first_person']}):
            self.assertNotEqual(content.item_fingerprints(base, [source]),
                                content.item_fingerprints({**base, **changes}, [source]))


class RenderTests(TestCase):
    start = datetime(2026, 10, 12, 18, tzinfo=timezone.utc)
    end = datetime(2026, 10, 13, 18, tzinfo=timezone.utc)

    def assessed(self, refs, **kwargs):
        value = item(refs, **kwargs)
        value['opportunity'] = dict(decision='clarify', reason='Synthetic assessment', evidence=dict(
            source_id=refs[0], company='', position='', offer='', stages='', application='', agency=''))
        return value

    def render(self, items, messages, **coverage):
        return content.render_digest(BatchTests.topic, self.start, self.end,
                                     items, messages, {'total': len(messages), 'analyzed': len(messages),
                                                      'collection_complete': True, **coverage}, 'Europe/Moscow')

    def test_sections_local_links_and_full_table_crosspost_evidence(self):
        messages = [message(), message(chat_id=-10054321, id=8, username=None, title='Второй чат'), message(id=2)]
        items = [self.assessed(['-10012345:1', '-10054321:8']),
                 self.assessed(['-10012345:2'], category='vacancy', title='Python разработчик')]
        rendered = '\n'.join(self.render(items, messages))
        self.assertIn('12.10 21:00 — 13.10 21:00', rendered)
        self.assertIn('Проекты и заказы', rendered); self.assertIn('Вакансии', rendered)
        self.assertIn('https://t.me/synthetic_chat/1', rendered)
        self.assertEqual(rendered.count('1. Разработка сайта'), 1)
        rows = opportunities.rows(items, messages)
        self.assertEqual([link['url'] for link in rows[0]['source_links']],
                         ['https://t.me/synthetic_chat/1', 'https://t.me/c/54321/8'])

    def test_private_and_basic_group_links_never_invented(self):
        for source in (message(chat_id=123, is_channel=False, kind='private'),
                       message(chat_id=-123, is_channel=False, kind='group')):
            self.assertIsNone(content.message_link(source))
            rendered = '\n'.join(self.render([self.assessed([f'{source["chat_id"]}:1'])], [source]))
            self.assertIn('Прямая ссылка недоступна', rendered)
            self.assertNotIn('tg://openmessage', rendered)

    def test_missing_risk_assessment_differs_from_checked_and_risky_stays_in_table(self):
        source = message(text='Требуется предоплата за доступ')
        vacancy = self.assessed(['-10012345:1'], category='vacancy')
        unknown = '\n'.join(self.render([vacancy], [source]))
        self.assertIn('сигналы риска не оценены', unknown)
        checked = '\n'.join(self.render([dict(vacancy, risk_signals=[])], [source]))
        self.assertNotIn('сигналы риска не оценены', checked)
        self.assertNotIn('компания проверена', checked)
        project = self.assessed(['-10012345:1'], risk_signals=['предоплата за доступ'])
        rendered = '\n'.join(self.render([project], [source]))
        self.assertIn('с сигналами риска 1', rendered); self.assertIn('Показано 0 из 1', rendered)
        self.assertEqual(opportunities.rows([project], [source])[0]['risk_signals'], ['предоплата за доступ'])

    def test_unsafe_username_never_enters_link(self):
        self.assertEqual(content.message_link(message(username='evil.invalid/path')), 'https://t.me/c/12345/1')
        self.assertIsNone(content.message_link(message(chat_id=-123, username='evil/')))

    def test_partial_coverage_never_claims_no_useful_for_whole_day(self):
        rendered = '\n'.join(self.render([], [message()], total=10, analyzed=1, failed=2,
                                         repeated=3, skipped_windows=1, collection_complete=False))
        self.assertIn('обработка частичная', rendered)
        self.assertIn('Проанализировано 1/10', rendered)
        self.assertIn('Полнота загрузки Telegram не подтверждена', rendered)
        self.assertIn('полную таблицу', rendered)
        self.assertNotIn('за весь день', rendered)

    def test_empty_day_and_astral_details_keep_bounded_message_and_full_table(self):
        empty = '\n'.join(self.render([], []))
        self.assertIn('Показано 0 из 0', empty)
        value = self.assessed(['-10012345:1'], detail='😀' * 6000)
        chunks = self.render([value], [message()])
        self.assertEqual(len(chunks), 1)
        self.assertLessEqual(len(chunks[0].encode('utf-16-le')) // 2, 2800)
        self.assertEqual(opportunities.rows([value], [message()])[0]['detail'], '😀' * 6000)

    def test_unknown_source_fails_closed(self):
        with self.assertRaises(ValueError): self.render([self.assessed(['-10012345:999'])], [message()])

    def test_empty_unconfirmed_collection_is_explicit(self):
        chunks = content.render_digest(BatchTests.topic, self.start.timestamp(), self.end.timestamp(), [], [],
            {'total': 0, 'analyzed': 0, 'collection_complete': False,
             'chat_info': [{'id': -10012345, 'title': 'Пустой выбранный чат', 'total': 0,
                            'analyzed': 0, 'collection_complete': False}]}, content.ZoneInfo('Europe/Moscow'))
        rendered = '\n'.join(chunks)
        self.assertIn('Проанализировано 0/0', rendered)
        self.assertIn('Полнота загрузки Telegram не подтверждена', rendered)
        self.assertNotIn('за весь день', rendered)

    def test_receipts_cover_only_selected_cards_and_table_retains_long_crosspost_items(self):
        messages = [message(), message(id=2), message(chat_id=-10054321, id=8, title='Второй чат')]
        items = [self.assessed(['-10012345:1', '-10054321:8']),
                 self.assessed(['-10012345:2'], title='Длинный пункт', detail='😀' * 5000)]
        coverage = {'total': 3, 'analyzed': 3, 'collection_complete': True}
        parts, receipts = content.render_digest_with_receipts(BatchTests.topic, self.start, self.end,
            items, messages, coverage, 'Europe/Moscow')
        self.assertEqual(parts, self.render(items, messages))
        self.assertEqual(receipts, [{'item_index':0,'end_part':0}, {'item_index':1,'end_part':0}])
        self.assertIn('https://t.me/synthetic_chat/1', parts[0]); self.assertIn('https://t.me/synthetic_chat/2', parts[0])
        rows=opportunities.rows(items,messages)
        self.assertEqual(rows[1]['detail'], '😀'*5000)
        self.assertEqual(len(rows[0]['source_links']),2)
        self.assertLessEqual(len(parts[0].encode('utf-16-le'))//2,2800)

    def test_selected_item_receipts_complete_with_single_compact_part(self):
        messages=[message(),message(id=2)]
        items=[self.assessed(['-10012345:1']),self.assessed(['-10012345:2'],title='Другой проект',detail='😀'*5000)]
        parts,receipts=content.render_digest_with_receipts(BatchTests.topic,self.start,self.end,items,messages,
            {'total':2,'analyzed':2,'collection_complete':True},'Europe/Moscow')
        self.assertEqual(len(parts),1); self.assertEqual([r['end_part'] for r in receipts],[0,0])
        self.assertIn('https://t.me/synthetic_chat/1',parts[0]); self.assertIn('https://t.me/synthetic_chat/2',parts[0])

    def test_empty_digest_has_no_item_receipts(self):
        parts,receipts=content.render_digest_with_receipts(BatchTests.topic,self.start,self.end,[],[],
            {'total':0,'analyzed':0,'collection_complete':True},'Europe/Moscow')
        self.assertTrue(parts); self.assertEqual(receipts,[])

    def test_risky_vacancy_direction_contact_and_quotes_remain_in_table(self):
        source=message(text='Backend Python, @real_hiring. Предоплата за доступ 5000.')
        vacancy=self.assessed(['-10012345:1'],category='vacancy',role='backend',contacts=['@real_hiring'],
                              risk_signals=['Предоплата за доступ 5000.'])
        rendered=''.join(self.render([vacancy],[source]))
        self.assertIn('с сигналами риска 1',rendered); self.assertNotIn('@real_hiring',rendered)
        row=opportunities.rows([vacancy],[source])[0]
        self.assertEqual(row['role'],'Backend'); self.assertEqual(row['contacts'],['@real_hiring'])
        self.assertEqual(row['risk_signals'],['Предоплата за доступ 5000.'])

    def test_missing_contact_does_not_promote_author_or_chat_username_to_hiring_contact(self):
        source=message(sender_username='posting_author',sender_name='Автор')
        vacancy=self.assessed(['-10012345:1'],category='vacancy')
        rendered=''.join(self.render([vacancy],[source]))
        self.assertIn('контакт отклика не подтверждён',rendered)
        self.assertNotIn('https://t.me/posting_author',rendered)
        self.assertNotIn('Отклик: https://t.me/synthetic_chat',rendered)
        self.assertIn('компания не проверена',rendered)
        self.assertEqual(source['sender_username'],'posting_author')

    def test_local_mentions_are_not_promoted_to_confirmed_contacts(self):
        source=message(text='Упоминание @random_person; почта hr@example.org; https://t.me/recruiter_name')
        rendered=''.join(self.render([self.assessed(['-10012345:1'],category='vacancy')],[source]))
        for contact in ('@random_person','hr@example.org','https://t.me/recruiter_name'):
            self.assertNotIn(contact,rendered)
        self.assertIn('контакт отклика не подтверждён',rendered)

    def test_explicit_no_hiring_contact_respects_model_selection(self):
        source=message(text='Новости компании @company_channel',sender_username='posting_author')
        rendered=''.join(self.render([self.assessed(['-10012345:1'],category='vacancy',contacts=[])],[source]))
        self.assertNotIn('@company_channel',rendered); self.assertNotIn('https://t.me/posting_author',rendered)
        self.assertIn('контакт отклика не подтверждён',rendered)

    def test_legacy_unassessed_offer_stays_in_table_without_recommendation_receipt(self):
        value=item(['-10012345:1']); sources=[message()]
        parts,receipts=content.render_digest_with_receipts(BatchTests.topic,self.start,self.end,[value],sources,
            {'total':1,'analyzed':1},'Europe/Moscow')
        self.assertEqual(receipts,[]); self.assertIn('без оценки 1',parts[0])
        self.assertEqual(opportunities.rows([value],sources)[0]['decision'],'unknown')
