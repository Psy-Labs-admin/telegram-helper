"""Pure compact Telegram view tests, using synthetic messages only."""
import copy
import json
import unittest
from zoneinfo import ZoneInfo

from tg_assistant import compact_offers, digest_content, formatting, opportunities, report_coverage, topic_summary


class CompactOffersTests(unittest.TestCase):
    def setUp(self):
        self.topic = {'id': 1, 'name': 'Agency'}
        self.start, self.end = 1234567800, 1234567900
        self.zone = ZoneInfo('UTC')
        self.sources, self.items = [], []
        for index in range(11):
            ref = f'-100123:{index + 1}'
            text = f'Acme Role{index} Offer{index} Two stages Agency allowed Apply @recruiter'
            self.sources.append(dict(chat_id=-100123, id=index + 1, text=text, date=self.start,
                                     title='Synthetic', is_channel=True, username='synthetic', forwarded=0))
            self.items.append(dict(category='project' if index % 2 == 0 else 'vacancy',
                title=f'Role{index}', detail=f'Offer{index}', priority=index % 4, role='backend',
                source_ids=[ref], contacts=['@recruiter'], risk_signals=[], opportunity=dict(
                    decision='shortlist' if index % 3 == 0 else 'clarify', reason='Synthetic assessment',
                    evidence=dict(source_id=ref, company='Acme', position=f'Role{index}',
                                  offer=f'Offer{index}', stages='Two stages', application='Apply @recruiter',
                                  agency='Agency allowed'))))
        self.coverage = report_coverage.normalize(dict(total=11, analyzed=11, collection_complete=True))

    def render(self, items=None, **changes):
        args = dict(topic=self.topic, start=self.start, end=self.end,
                    items=self.items if items is None else items, sources=self.sources,
                    coverage=self.coverage, timezone=self.zone)
        args.update(changes)
        return compact_offers.render(**args)

    def test_top_five_total_ranked_then_grouped_without_changing_full_items(self):
        original = copy.deepcopy(self.items)
        text, shown = self.render()
        ranked = sorted(range(11), key=lambda i: (self.items[i]['opportunity']['decision'] != 'shortlist',
                                                  -self.items[i]['priority']))[:5]
        self.assertEqual(set(shown), set(ranked))
        self.assertEqual(len(shown), 5)
        self.assertEqual(self.items, original)
        self.assertIn('Показано 5 из 11', text)
        self.assertLess(text.index('\nПроекты и заказы\n'), text.index('\nВакансии\n'))
        self.assertLessEqual(compact_offers.units(text), 2800)
        self.assertEqual(len(formatting.formatted_parts(text)), 1)
        self.assertEqual(len(digest_content._chunks(text)), 1)
        self.assertEqual(len(opportunities.rows(self.items, self.sources)), 11)

    def test_reserve_review_and_risk_excluded_with_counts_and_no_minimum_padding(self):
        self.items[0]['opportunity']['decision'] = 'reserve'
        self.items[1]['opportunity']['reason'] = opportunities.REVIEW_NOTICE
        self.items[2]['risk_signals'] = ['Acme']
        for item in self.items[4:]:
            item.pop('opportunity')
        text, shown = self.render()
        self.assertEqual(shown, [3])
        self.assertIn('резерв 1; требуют проверки 1; с сигналами риска 1', text)
        self.assertIn('без оценки 7', text)
        self.assertIn('Показано 1 из 11', text)
        self.items[3]['opportunity']['decision'] = 'reserve'
        text, shown = self.render()
        self.assertEqual(shown, [])
        self.assertIn('Подходящих предложений', text)

    def test_contacts_are_paired_with_preferred_evidence_source_not_other_citation(self):
        item = copy.deepcopy(self.items[0])
        item['source_ids'].append('-100123:2')
        self.sources[0]['text'] = self.sources[0]['text'].replace('@recruiter', '@source_one')
        self.sources[1]['text'] += ' @source_two'
        item['contacts'] = ['@source_one', '@source_two']
        text, _ = self.render([item])
        self.assertIn('https://t.me/synthetic/1', text)
        self.assertIn(' · @source_one', text)
        self.assertNotIn('@source_two', text)
        self.assertIn('Другие контакты — в таблице', text)
        item['opportunity']['evidence']['source_id'] = '-100123:2'
        text, _ = self.render([item])
        self.assertIn('https://t.me/synthetic/2', text)
        self.assertIn('@source_two', text)
        self.assertNotIn('@source_one', text)

    def test_missing_link_and_contact_do_not_invent_author_contact(self):
        self.sources[0].update(is_channel=False, username=None, sender_username='author_name')
        item = copy.deepcopy(self.items[0]); item['contacts'] = []
        text, _ = self.render([item])
        self.assertIn('Прямая ссылка недоступна', text)
        self.assertIn('контакт отклика не подтверждён', text)
        self.assertNotIn('author_name', text)

    def test_complete_offer_omitted_as_whole_when_long_and_emoji_bound_holds(self):
        for item in self.items:
            item['title'] = '😀' * 200
            item['opportunity']['evidence'].update(position='😀' * 200,
                offer='😀' * 250 + ' IMPORTANT CAVEAT', stages='😀' * 100, agency='😀' * 100)
        text, shown = self.render()
        self.assertEqual(len(shown), 5)
        self.assertNotIn('😀', text)
        self.assertIn('Этапы: в таблице', text)
        self.assertLessEqual(compact_offers.units(text), 2800)
        self.assertEqual(len(formatting.formatted_parts(text)), 1)

    def test_long_contacts_or_links_omit_whole_cards_without_cutting_tokens(self):
        long_contact = 'a' * 2600 + '@example.com'
        self.sources[0]['text'] += ' ' + long_contact
        self.items[0]['contacts'] = [long_contact]
        text, shown = self.render()
        self.assertNotIn(0, shown)
        self.assertNotIn(long_contact[:100], text)
        self.assertEqual(len(shown), 5)
        self.assertLessEqual(compact_offers.units(text), 2800)

    def test_metadata_cannot_create_markdown_links_or_html(self):
        self.topic['name'] = '[click](https://evil.example) **bold** `code` <tag>'
        self.items[0]['opportunity']['evidence']['position'] = '[link](bad) **bad** `bad`'
        text, _ = self.render([self.items[0]])
        html = formatting.formatted_parts(text)[0]
        self.assertNotIn('<a ', html)
        self.assertNotIn('<b>', html)
        self.assertNotIn('<code>', html)
        self.assertIn('&lt;tag&gt;', html)
        self.assertNotIn('[click](', text)

    def test_coverage_actual_period_partial_remaining_and_unknown_collection(self):
        coverage = report_coverage.normalize(dict(total=11, analyzed=7))
        text, _ = self.render(coverage=coverage)
        self.assertIn('7/11', text)
        self.assertIn('обработка частичная; осталось 4', text)
        self.assertIn('Полнота загрузки Telegram не подтверждена', text)
        self.assertIn('13.02 23:30', text)
        self.assertIn('Результаты → сводка по дате', text)

    def test_failed_processing_and_expired_period_are_explicit(self):
        coverage = report_coverage.normalize(dict(total=11, analyzed=0), failed=True)
        text, shown = self.render([], coverage=coverage)
        self.assertIn('обработка не завершена; осталось 11', text)
        self.assertEqual(shown, [])
        coverage = report_coverage.normalize(dict(total=11, analyzed=11, unavailable_before=self.start))
        text, _ = self.render(coverage=coverage)
        self.assertIn('обработка частичная', text)
        self.assertIn('Часть запрошенного периода уже вне срока хранения', text)

    def test_mixed_topic_findings_counted_in_table_nonoffer_topic_legacy(self):
        useful = dict(category='useful', title='Hidden useful', detail='Useful detail', source_ids=['-100123:1'])
        text, _ = self.render(self.items + [useful], topic={'name': 'Mixed'})
        self.assertIn('Другие находки: 1', text)
        self.assertNotIn('Hidden useful', text)
        self.assertTrue(compact_offers.enabled({'name': 'aGeNcY'}, []))
        self.assertFalse(compact_offers.enabled({'name': 'Other'}, [useful]))
        parts = digest_content.render_digest({'name': 'Other'}, self.start, self.end, [useful], self.sources,
                                            dict(total=11, analyzed=11), 'UTC')
        self.assertIn('Hidden useful', ''.join(parts))

    def test_display_numbers_contacts_hidden_source_validation_and_russian_empty_topic(self):
        import re
        text, shown = self.render()
        self.assertEqual(re.findall(r'^(\d+)\. ', text, re.MULTILINE), ['1', '2', '3', '4', '5'])
        self.assertIn('Заказы: 6 · Вакансии: 5', text)
        self.assertNotIn('резерв 0', text)
        item = copy.deepcopy(self.items[0])
        item['contacts'] = ['@source_one', '@source_two', '@source_three']
        self.sources[0]['text'] += ' ' + ' '.join(item['contacts'])
        text, _ = self.render([item])
        self.assertIn('@source_one, @source_two', text)
        self.assertNotIn('@source_three', text)
        self.assertIn('Другие контакты — в таблице', text)
        item['opportunity']['decision'] = 'reserve'
        item['source_ids'] = ['-100123:999']
        with self.assertRaises(ValueError):
            self.render([item])
        self.assertTrue(compact_offers.enabled({'name': 'АГЕНТСТВО'}, []))
        text, shown = self.render([], topic={'name': 'Агентство'})
        self.assertEqual(shown, [])
        self.assertIn('Заказы: 0 · Вакансии: 0', text)
        legacy = copy.deepcopy(self.items[0]); legacy.pop('risk_signals')
        text, _ = self.render([legacy])
        self.assertIn('сигналы риска не оценены', text)

    def test_scheduled_receipts_only_selected_original_indices_and_manual_single_part(self):
        parts, receipts = digest_content.render_digest_with_receipts(self.topic, self.start, self.end,
            self.items, self.sources, dict(total=11, analyzed=11), 'UTC')
        _, selected = self.render()
        self.assertEqual(len(parts), 1)
        self.assertEqual(receipts, [{'item_index': i, 'end_part': 0} for i in sorted(selected)])
        coverage = dict(saved_messages_in_period=11, since=self.start, until=self.end, excluded_reasons={})
        text = topic_summary.render(self.items, self.sources, coverage,
                                    {f'-100123:{i + 1}' for i in range(11)}, topic=self.topic)
        self.assertEqual(len(formatting.formatted_parts(text)), 1)
        self.assertIn('Показано 5 из 11', text)
        self.assertEqual(len(self.items), 11)
