"""Synthetic opt-in quote recovery; no archive, network or credentials."""
import copy
import json
import sqlite3
import unittest
from unittest.mock import patch

from tg_assistant import opportunities, topic_summary


class EvidenceReviewTests(unittest.TestCase):
    def setUp(self):
        self.source = dict(chat_id=10, id=1, text='Acme Backend Python 100 USD Two stages Apply @recruiter Agency',
                           date=1234567890, title='Synthetic', forwarded=0)
        self.request = topic_summary.plan([self.source], {'prompt': ''}, '')[0]
        self.item = dict(category='vacancy', title='Backend', detail='Python 100 USD',
                         source_ids=['10:1'], role='backend', priority=3,
                         contacts=['@recruiter'], risk_signals=[], opportunity=dict(
                             decision='shortlist', reason='Model assessment', evidence=dict(
                                 source_id='10:1', company='Acme', position='Backend',
                                 offer='Python 100 USD', stages='Two stages',
                                 application='Apply @recruiter', agency='Agency')))

    def parse(self, items, **kwargs):
        return topic_summary.parse(json.dumps({'items': items}), self.request, **kwargs)

    def unquoted(self):
        item = copy.deepcopy(self.item)
        item.update(title='UNSUPPORTED_TITLE', detail='UNSUPPORTED_DETAIL')
        item['opportunity']['reason'] = 'UNSUPPORTED_REASON'
        for field in ('company', 'stages', 'agency'):
            item['opportunity']['evidence'][field] = 'UNSUPPORTED_' + field
        return item

    def test_default_rejects_review_clears_all_unquoted_fields_and_localizes_claims(self):
        bad = self.unquoted()
        with self.assertRaises(topic_summary.ParseError) as caught:
            self.parse([bad])
        self.assertEqual(caught.exception.diagnostic_code, 'evidence_quote')
        diagnostics = {}
        reviewed = self.parse([bad, self.item], evidence_review=True, diagnostics=diagnostics)
        first = reviewed[0]
        self.assertEqual(first['title'], 'Backend')
        self.assertEqual(first['detail'], 'Python 100 USD\n' + opportunities.REVIEW_NOTICE)
        self.assertEqual(first['opportunity']['decision'], 'clarify')
        self.assertEqual(first['priority'], 0)
        self.assertIn('компания, этапы отбора, условия для агентства', first['opportunity']['reason'])
        for field in ('company', 'stages', 'agency'):
            self.assertEqual(first['opportunity']['evidence'][field], '')
        self.assertEqual(reviewed[1], self.item)
        self.assertEqual(diagnostics, dict(unverified_opportunities=1,
                         unverified_evidence_fields=['company', 'stages', 'agency']))
        self.assertNotIn('UNSUPPORTED', json.dumps(reviewed))
        self.assertIn('UNSUPPORTED', json.dumps(bad))  # Caller input is never mutated.
        self.assertEqual(self.parse(reviewed), reviewed)

    def test_review_drops_unquoted_position_and_offer_uses_generic_title(self):
        bad = self.unquoted()
        for field in opportunities.FIELDS:
            bad['opportunity']['evidence'][field] = 'UNSUPPORTED_' + field
        diagnostics = {}
        item = self.parse([bad], evidence_review=True, diagnostics=diagnostics)[0]
        self.assertEqual(item['title'], 'Источник требует проверки')
        self.assertEqual(item['detail'], opportunities.REVIEW_NOTICE)
        self.assertEqual(diagnostics['unverified_evidence_fields'], list(opportunities.FIELDS))
        self.assertLessEqual(len(item['opportunity']['reason']), 400)
        self.assertEqual(self.parse([item]), [item])

    def test_entire_response_checks_invariants_before_any_quote_repair(self):
        changes = [({'detail': 'https://PRIVATE.example'}, 'text_url'),
                   ({'contacts': ['@invented']}, 'contact_source'),
                   ({'source_ids': ['10:999']}, 'source_unknown'),
                   ({'risk_signals': ['invented risk']}, 'risk_quote'),
                   ({'title': 'x' * 201}, 'text_length'),
                   ({'priority': True}, 'priority'),
                   ({'opportunity': {**self.item['opportunity'], 'reason': 'PRIVATE\x00'}}, 'text_control'),
                   ({'opportunity': {**self.item['opportunity'], 'extra': 'PRIVATE'}}, 'opportunity_shape')]
        for change, code in changes:
            later = {**self.item, **change}
            diagnostics = {}
            with self.subTest(code=code), patch.object(opportunities, '_grounded_quote',
                    side_effect=AssertionError('Quote recovery started before full validation')):
                with self.assertRaises(topic_summary.ParseError) as caught:
                    self.parse([self.unquoted(), later], evidence_review=True, diagnostics=diagnostics)
            self.assertEqual(caught.exception.diagnostic_code, code)
            self.assertEqual(diagnostics, {})

    def test_review_cannot_hide_later_evidence_url_length_or_controls(self):
        for field, value, code in [('agency', 'https://PRIVATE.example', 'text_url'),
                                   ('agency', 'PRIVATE\x00', 'text_control'),
                                   ('agency', 'PRIVATE' * 100, 'text_length')]:
            bad = self.unquoted()
            bad['opportunity']['evidence'][field] = value
            with self.subTest(code=code), self.assertRaises(topic_summary.ParseError) as caught:
                self.parse([bad], evidence_review=True)
            self.assertEqual((caught.exception.diagnostic_code, caught.exception.diagnostic_field),
                             (code, field))

    def test_review_keeps_exact_and_restored_quotes_and_counts_only_affected_items(self):
        source = {**self.source, 'text': self.source['text'].replace('Python 100', 'Python\n100')}
        self.request = topic_summary.plan([source], {'prompt': ''}, '')[0]
        diagnostics = {}
        items = self.parse([self.unquoted(), self.item], evidence_review=True, diagnostics=diagnostics)
        self.assertEqual(diagnostics['unverified_opportunities'], 1)
        self.assertEqual(diagnostics['whitespace_quotes_restored'], 2)
        self.assertEqual(items[0]['opportunity']['evidence']['offer'], 'Python\n100 USD')
        self.assertEqual(items[1]['title'], self.item['title'])
        self.assertEqual(items[1]['opportunity']['reason'], self.item['opportunity']['reason'])
        self.assertEqual(self.parse(items), items)

    def test_valid_response_is_identical_and_review_does_not_hide_canonical_length_failure(self):
        diagnostics = {}
        self.assertEqual(self.parse([self.item], evidence_review=True, diagnostics=diagnostics),
                         self.parse([self.item]))
        self.assertEqual(diagnostics, {})
        bad = self.unquoted()
        bad['opportunity']['evidence']['offer'] = 'A B'
        source = {**self.source, 'text': self.source['text'] + ' A' + ' ' * 600 + 'B'}
        self.request = topic_summary.plan([source], {'prompt': ''}, '')[0]
        with self.assertRaises(topic_summary.ParseError) as caught:
            self.parse([bad], evidence_review=True, diagnostics=diagnostics)
        self.assertEqual((caught.exception.diagnostic_code, caught.exception.diagnostic_field),
                         ('text_length', 'offer'))
        self.assertEqual(diagnostics, {})

    def test_only_canonical_values_survive_synthetic_storage_and_render(self):
        reviewed = self.parse([self.unquoted()], evidence_review=True)
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE results(items TEXT)')
            db.execute('INSERT INTO results VALUES(?)', (json.dumps(reviewed),))
            persisted = db.execute('SELECT items FROM results').fetchone()[0]
        self.assertNotIn('UNSUPPORTED', persisted)
        items = self.parse(json.loads(persisted))
        coverage = dict(saved_messages_in_period=1, since=1234567800, until=1234567900,
                        excluded_reasons={})
        rendered = topic_summary.render(items, [self.source], coverage, {'10:1'})
        rows = opportunities.rows(items, [self.source])
        self.assertNotIn('UNSUPPORTED', rendered + json.dumps(rows))
        self.assertNotIn(opportunities.REVIEW_NOTICE, rendered)
        self.assertIn('требуют проверки 1', rendered)
        self.assertIn(opportunities.REVIEW_NOTICE, rows[0]['reason'])
        self.assertEqual(rows[0]['decision'], 'clarify')

    def test_review_warning_survives_duplicate_facts_in_both_orders(self):
        bad = copy.deepcopy(self.item)
        bad['opportunity']['evidence']['stages'] = 'UNSUPPORTED_STAGES'
        reviewed = self.parse([bad], evidence_review=True)[0]
        ordinary = copy.deepcopy(self.item)
        ordinary['source_ids'] = ['10:2']
        ordinary['opportunity']['evidence']['source_id'] = '10:2'
        ordinary['opportunity']['evidence']['stages'] = ''
        ordinary['opportunity']['decision'] = 'clarify'
        sources = [self.source, {**self.source, 'id': 2}]
        coverage = dict(saved_messages_in_period=2, since=1234567800, until=1234567900,
                        excluded_reasons={})
        for items in ([ordinary, reviewed], [reviewed, ordinary]):
            with self.subTest(first_reviewed=items[0] is reviewed):
                prepared = opportunities.prepare(items, sources)
                self.assertEqual(len(prepared), 2)
                warnings = [item for item in prepared if opportunities.REVIEW_NOTICE in item['detail']]
                self.assertEqual(len(warnings), 1)
                self.assertIn('этапы отбора', warnings[0]['opportunity']['reason'])
                rows = opportunities.rows(items, sources)
                self.assertEqual(len(rows), 2)
                self.assertTrue(any(opportunities.REVIEW_NOTICE in row['reason'] and
                                    'этапы отбора' in row['reason'] for row in rows))
                rendered = topic_summary.render(items, sources, coverage, {'10:1', '10:2'})
                self.assertNotIn(opportunities.REVIEW_NOTICE, rendered)
                self.assertNotIn('Не подтверждены: этапы отбора.', rendered)
                self.assertIn('требуют проверки 1', rendered)
                self.assertIn('Показано 1 из 2', rendered)
        # Ordinary copies with the same remaining facts still merge normally.
        second = copy.deepcopy(ordinary)
        second['source_ids'] = ['10:1']
        second['opportunity']['evidence']['source_id'] = '10:1'
        self.assertEqual(len(opportunities.prepare([ordinary, second], sources)), 1)
        # Local reason alone also protects a reviewed row if presentation differs.
        reviewed['detail'] = 'Python 100 USD'
        for items in ([ordinary, reviewed], [reviewed, ordinary]):
            self.assertEqual(len(opportunities.prepare(items, sources)), 2)

    def test_diagnostics_counts_bounded_by_response_item_limit(self):
        diagnostics = {}
        items = self.parse([self.unquoted()] * 100, evidence_review=True, diagnostics=diagnostics)
        self.assertEqual(len(items), 100)
        self.assertEqual(diagnostics['unverified_opportunities'], 100)
        with self.assertRaises(topic_summary.ParseError):
            self.parse([self.unquoted()] * 101, evidence_review=True)
