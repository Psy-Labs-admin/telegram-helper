import unittest
from zoneinfo import ZoneInfo

from tg_assistant import compact_news, digest_content, report_coverage, topic_summary


class CompactNewsTests(unittest.TestCase):
    def setUp(self):
        self.sources = [dict(chat_id=-10012345, id=n, text='Text', title='Selected',
                             username='synthetic_chat', sender_name=f'Author {n}',
                             forwarded=0, date=1, is_channel=True) for n in range(1, 9)]
        self.items = [dict(category='useful', title=f'Finding {n}', detail='😀' * 1500,
                           priority=n % 4, source_ids=[f'-10012345:{n}']) for n in range(1, 9)]
        self.coverage = dict(total=8, analyzed=8, collection_complete=True,
                             since=1, until=100, excluded_reasons={})
        self.topic = dict(id='business', name='Business', prompt='Useful events')

    def test_manual_and_scheduled_share_bounded_news_format(self):
        manual = topic_summary.render(self.items, self.sources, self.coverage,
                                      {f'-10012345:{n}' for n in range(1, 9)}, topic=self.topic)
        parts, receipts = digest_content.render_digest_with_receipts(
            self.topic, 1, 100, self.items, self.sources, self.coverage, 'Europe/Moscow')
        self.assertEqual(len(parts), 1)
        for text in (manual, parts[0]):
            self.assertLessEqual(compact_news.units(text), 3400)
            self.assertIn('Business · главное', text)
            self.assertIn('https://t.me/synthetic_chat/3', text)
            self.assertIn('Author 3', text)
            self.assertIn('8 из 8', text)
            self.assertIn('Панель → Результаты', text)
        self.assertLessEqual(len(receipts), 5)
        self.assertEqual(self.items[0]['detail'], '😀' * 1500)
        self.assertTrue(all(r['end_part'] == 0 for r in receipts))

    def test_duplicate_findings_delivered_once_with_receipts_for_displayed_items(self):
        items = [self.items[0], dict(self.items[0])]
        text, displayed = compact_news.render(self.topic, 1, 100, items, self.sources,
            report_coverage.normalize(self.coverage), ZoneInfo('Europe/Moscow'))
        self.assertEqual(displayed, [0])
        self.assertEqual(text.count('Finding 1'), 1)

    def test_invalid_evidence_is_rejected_even_for_hidden_item(self):
        self.items[-1]['source_ids'] = ['unknown']
        with self.assertRaises(ValueError):
            compact_news.render(self.topic, 1, 100, self.items, self.sources,
                report_coverage.normalize(self.coverage), ZoneInfo('Europe/Moscow'))

    def test_empty_partial_result_does_not_claim_no_news(self):
        coverage = report_coverage.normalize(dict(total=8, analyzed=2))
        text, displayed = compact_news.render(self.topic, 1, 100, [], self.sources,
                                               coverage, ZoneInfo('Europe/Moscow'))
        self.assertIn('не завершена', text)
        self.assertIn('Осталось без анализа: 6', text)
        self.assertEqual(displayed, [])

    def test_mixed_topic_keeps_news_alongside_vacancy_in_both_paths(self):
        items = [dict(self.items[0], title='Important news', detail='A useful event', priority=3),
                 dict(self.items[1], category='vacancy', title='Backend role', detail='Python role', priority=2, opportunity={'decision':'clarify'})]
        manual = topic_summary.render(items, self.sources, self.coverage,
            {f'-10012345:{n}' for n in range(1, 9)}, topic=self.topic)
        scheduled, receipts = digest_content.render_digest_with_receipts(
            self.topic, 1, 100, items, self.sources, self.coverage, 'Europe/Moscow')
        for text in (manual, scheduled[0]):
            self.assertIn('Important news', text)
            self.assertIn('Backend role', text)
            self.assertIn('Business · главное', text)
        self.assertEqual(len(receipts), 2)

    def test_offer_only_custom_topic_and_agency_keep_offer_format(self):
        from tg_assistant.compact_offers import enabled
        offer = dict(self.items[0], category='vacancy')
        self.assertTrue(enabled(self.topic, [offer]))
        self.assertFalse(enabled(self.topic, [offer, self.items[1]]))
        self.assertTrue(enabled(dict(name='Агентство'), [offer, self.items[1]]))

    def test_skipped_editions_visible_in_news_and_offer_outputs(self):
        coverage = dict(self.coverage, skipped_windows=2)
        parts, _ = digest_content.render_digest_with_receipts(
            self.topic, 1, 100, self.items, self.sources, coverage, 'Europe/Moscow')
        self.assertIn('Пропущено выпусков: 2', parts[0])
        parts, _ = digest_content.render_digest_with_receipts(
            dict(name='Агентство'), 1, 100, [], self.sources, coverage, 'Europe/Moscow')
        self.assertIn('Пропущено выпусков: 2', parts[0])

    def test_mixed_topic_hides_unverified_offer_and_shows_uncertainty(self):
        from tg_assistant import opportunities
        items = [dict(self.items[0], detail='A useful event'),
                 dict(self.items[1], category='vacancy', title='UNVERIFIED_TITLE',
                      detail=opportunities.REVIEW_NOTICE, opportunity={'decision':'clarify'})]
        parts, receipts = digest_content.render_digest_with_receipts(
            self.topic, 1, 100, items, self.sources, self.coverage, 'Europe/Moscow')
        self.assertIn('требуют проверки 1', parts[0])
        self.assertNotIn('UNVERIFIED_TITLE', parts[0])
        self.assertEqual(receipts, [{'item_index':0, 'end_part':0}])
