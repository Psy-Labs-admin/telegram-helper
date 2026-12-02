"""Synthetic opportunity evidence, duplicate and parser checks; no API or DB."""
import json
import unittest

from tg_assistant import digest_content, opportunities, topic_summary


TEXT = 'Acme Backend Python 100 USD Three interviews Apply @recruiter Agency allowed'
REF = '-100123:1'


def source(ident=1, text=TEXT):
    return {'chat_id': -100123, 'id': ident, 'text': text, 'date': '2026-10-14T00:00:00+00:00',
            'title': 'Synthetic', 'is_channel': True, 'username': 'synthetic', 'forwarded': 0}


def assessment(ref=REF, decision='clarify'):
    return {'decision': decision, 'reason': 'Уточнить сроки проекта.',
            'evidence': {'source_id': ref, 'company': 'Acme', 'position': 'Backend',
                         'offer': 'Python 100 USD', 'stages': 'Three interviews',
                         'application': 'Apply @recruiter', 'agency': 'Agency allowed'}}


def offer(ident=1, **changes):
    value = {'category': 'vacancy', 'title': 'Backend', 'detail': 'Python 100 USD',
             'source_ids': [f'-100123:{ident}'], 'role': 'backend', 'contacts': ['@recruiter'],
             'risk_signals': [], 'opportunity': assessment(f'-100123:{ident}')}
    value.update(changes)
    return value


class OpportunityTests(unittest.TestCase):
    def test_unknown_fields_empty_and_no_invented_stages(self):
        value = assessment()
        value['evidence']['agency'] = ''
        parsed = opportunities.validate(value, {REF: [TEXT]})
        self.assertEqual(parsed['evidence']['agency'], '')
        self.assertIn('Этапы отбора: Three interviews', opportunities.lines(offer(opportunity=parsed)))
        parsed['evidence']['stages'] = ''
        self.assertIn('Этапы отбора: не указано', opportunities.lines(offer(opportunity=parsed)))

    def test_wrong_quote_unknown_ref_controls_and_url_rejected(self):
        for key, replacement in [('position', 'Frontend'), ('source_id', '-100123:9'),
                                 ('stages', 'Two interviews'), ('company', 'Acme\x00'),
                                 ('application', 'https://example.com')]:
            value = assessment()
            value['evidence'][key] = replacement
            with self.subTest(key=key), self.assertRaises(ValueError):
                opportunities.validate(value, {REF: [TEXT]})
        value = assessment()
        value['decision'] = []
        with self.assertRaises(ValueError):
            opportunities.validate(value, {REF: [TEXT]})
        # Quotes must fit one visible fragment, never reconstructed hidden text.
        with self.assertRaises(ValueError):
            opportunities.validate(assessment(), {REF: [TEXT[:20], TEXT[20:]]})

    def test_validation_diagnostics_are_typed_safe_and_translated(self):
        request = topic_summary.plan([source()], {'prompt': ''}, '')[0]
        cases = [('decision', [], 'opportunity_decision'),
                 ('source_id', 'PRIVATE', 'opportunity_source'),
                 ('reason', '', 'text_empty'),
                 ('reason', [], 'text_type'),
                 ('reason', 'PRIVATE' * 100, 'text_length'),
                 ('stages', 'PRIVATE\x00', 'text_control'),
                 ('application', 'https://PRIVATE.example', 'text_url'),
                 ('company', 'PRIVATE', 'evidence_quote')]
        for field, replacement, code in cases:
            value = assessment()
            target = value if field in ('decision', 'reason') else value['evidence']
            target[field] = replacement
            with self.subTest(field=field, code=code):
                with self.assertRaises(opportunities.ValidationError) as caught:
                    opportunities.validate(value, {REF: [TEXT]})
                self.assertIsInstance(caught.exception, ValueError)
                self.assertEqual((caught.exception.diagnostic_code, caught.exception.diagnostic_field),
                                 (code, field))
                self.assertNotIn('PRIVATE', str(caught.exception) + repr(caught.exception))
                with self.assertRaises(topic_summary.ParseError) as parsed:
                    topic_summary.parse(json.dumps({'items': [offer(opportunity=value)]}), request)
                self.assertEqual((parsed.exception.diagnostic_code, parsed.exception.diagnostic_field),
                                 (code, field))
                self.assertEqual(parsed.exception.code, 'invalid_extraction')
                self.assertTrue(parsed.exception.retryable)
                self.assertNotIn('PRIVATE', str(parsed.exception) + repr(parsed.exception))

    def test_strict_schema_diagnostics_do_not_include_unknown_field_names(self):
        for value, code, field in [({'PRIVATE': 'secret'}, 'opportunity_shape', None),
                                  ({**assessment(), 'evidence': {'PRIVATE': 'secret'}},
                                   'opportunity_evidence_shape', 'evidence')]:
            with self.assertRaises(opportunities.ValidationError) as caught:
                opportunities.validate(value, {REF: [TEXT]})
            self.assertEqual((caught.exception.diagnostic_code, caught.exception.diagnostic_field),
                             (code, field))
            self.assertNotIn('PRIVATE', str(caught.exception) + repr(caught.exception))
        error = opportunities.ValidationError('PRIVATE', 'PRIVATE')
        self.assertEqual((error.diagnostic_code, error.diagnostic_field), ('unknown', None))

    def test_ascii_quote_layout_restores_exact_source_and_report_validation(self):
        for layout in (' ', '  ', '\n', '\r\n', '\t', ' \n\t '):
            original = TEXT.replace('Python 100 USD', 'Python' + layout + '100 USD')
            for extracted in ('Python 100 USD', 'Python\n100 USD'):
                with self.subTest(layout=repr(layout), extracted=repr(extracted)):
                    value = assessment()
                    value['evidence']['offer'] = extracted
                    diagnostics = {}
                    parsed = opportunities.validate(value, {REF: [original]}, diagnostics=diagnostics)
                    self.assertEqual(parsed['evidence']['offer'], 'Python' + layout + '100 USD')
                    self.assertEqual(value['evidence']['offer'], extracted)
                    expected = int(extracted != 'Python' + layout + '100 USD')
                    self.assertEqual(diagnostics.get('whitespace_quotes_restored', 0), expected)
                    # Canonical persisted evidence validates again as an exact quote.
                    self.assertEqual(opportunities.validate(parsed, {REF: [original]}), parsed)
                    row = opportunities.rows([offer(opportunity=parsed)], [source(text=original)])[0]
                    self.assertEqual(row['decision'], 'clarify')
                    request = topic_summary.plan([source(text=original)], {'prompt': ''}, '')[0]
                    diagnostics = {}
                    items = topic_summary.parse(json.dumps({'items': [offer(opportunity=value)]}),
                                                request, diagnostics=diagnostics)
                    self.assertEqual(items[0]['opportunity'], parsed)
                    self.assertEqual(diagnostics.get('whitespace_quotes_restored', 0), expected)

    def test_quote_repair_counter_is_safe_and_not_added_for_failed_validation(self):
        original = TEXT.replace('Python 100 USD', 'Python\n100 USD')
        for previous in (None, True, 'PRIVATE', -1, 2):
            diagnostics = {'whitespace_quotes_restored': previous}
            opportunities.validate(assessment(), {REF: [original]}, diagnostics=diagnostics)
            self.assertEqual(diagnostics['whitespace_quotes_restored'], 3 if previous == 2 else 1)
            self.assertIs(type(diagnostics['whitespace_quotes_restored']), int)
        bad = assessment()
        bad['evidence']['agency'] = 'PRIVATE'
        diagnostics = {}
        with self.assertRaises(opportunities.ValidationError):
            opportunities.validate(bad, {REF: [original]}, diagnostics=diagnostics)
        self.assertEqual(diagnostics, {})

    def test_quote_layout_keeps_unicode_whitespace_case_words_and_punctuation_exact(self):
        for extracted, original in [('Python 100 USD', 'Python\u00a0100 USD'),
                                    ('Python\u00a0100 USD', 'Python 100 USD'),
                                    ('Python 100 USD', 'Python\u2003100 USD'),
                                    ('python 100 USD', 'Python 100 USD'),
                                    ('Python 200 USD', 'Python 100 USD'),
                                    ('Python ... USD', 'Python 100 USD'),
                                    ('Python 100, USD', 'Python 100 USD')]:
            value = assessment()
            value['evidence']['offer'] = extracted
            with self.subTest(extracted=extracted, original=original):
                with self.assertRaises(opportunities.ValidationError) as caught:
                    opportunities.validate(value, {REF: [TEXT.replace('Python 100 USD', original)]})
                self.assertEqual((caught.exception.diagnostic_code, caught.exception.diagnostic_field),
                                 ('evidence_quote', 'offer'))
        # Unicode whitespace is permitted when quoted exactly, never normalized.
        value = assessment()
        value['evidence']['offer'] = 'Python\u00a0100 USD'
        self.assertEqual(opportunities.validate(value,
            {REF: [TEXT.replace('Python 100 USD', value['evidence']['offer'])]}), value)

    def test_quote_layout_cannot_join_fragments_or_sources(self):
        value = assessment()
        for texts in ({REF: [TEXT[:20], TEXT[20:]]},
                      {REF: ['Acme Backend Python'], '-100123:2': ['100 USD' + TEXT[27:]]}):
            with self.subTest(texts=texts), self.assertRaises(opportunities.ValidationError):
                opportunities.validate(value, texts)

    def test_quote_layout_checks_original_length_urls_and_unsafe_controls(self):
        value = assessment()
        limit = opportunities.FIELDS['offer']
        for padding, allowed in ((limit - 2, True), (limit - 1, False)):
            original = 'A' + ' ' * padding + 'B'
            value['evidence']['offer'] = 'A B'
            if allowed:
                parsed = opportunities.validate(value, {REF: [TEXT + original]})
                self.assertEqual(parsed['evidence']['offer'], original)
                self.assertEqual(len(original), limit)
            else:
                with self.assertRaises(opportunities.ValidationError) as caught:
                    opportunities.validate(value, {REF: [TEXT + original]})
                self.assertEqual(caught.exception.diagnostic_code, 'text_length')
        value['evidence']['offer'] = 'A' + ' ' * limit + 'B'
        with self.assertRaises(opportunities.ValidationError) as caught:
            opportunities.validate(value, {REF: [TEXT + 'A B']})
        self.assertEqual(caught.exception.diagnostic_code, 'text_length')
        for bad in ('https://example.com', 'https://example.com\nPRIVATE',
                    'PRIVATE\x00', 'PRIVATE\v', 'PRIVATE\f', 'PRIVATE\u200b',
                    'PRIVATE\u202e'):
            value['evidence']['offer'] = bad
            with self.subTest(bad=repr(bad)), self.assertRaises(opportunities.ValidationError):
                opportunities.validate(value, {REF: [TEXT + bad]})
        # Ordinary layout remains forbidden in the model's ungrounded reason.
        value = assessment()
        value['reason'] = 'PRIVATE\nreason'
        with self.assertRaises(opportunities.ValidationError) as caught:
            opportunities.validate(value, {REF: [TEXT]})
        self.assertEqual((caught.exception.diagnostic_code, caught.exception.diagnostic_field),
                         ('text_control', 'reason'))

    def test_exact_copies_different_wording_merge_conservatively(self):
        first, second = offer(), offer(2, title='Python role', detail='Different model wording')
        first['opportunity']['decision'] = 'shortlist'
        second['opportunity']['decision'] = 'reserve'
        prepared = opportunities.prepare([first, second], [source(), source(2)])
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0]['source_ids'], [REF, '-100123:2'])
        self.assertEqual(prepared[0]['opportunity']['decision'], 'reserve')
        self.assertIn('Оценки повторов различаются', prepared[0]['opportunity']['reason'])
        self.assertEqual(first['opportunity']['decision'], 'shortlist')

    def test_changed_budget_or_other_facts_remain_separate(self):
        second = offer(2, title='Another wording')
        second['opportunity']['evidence']['offer'] = 'Python 200 USD'
        self.assertEqual(len(opportunities.prepare([offer(), second],
                         [source(), source(2, TEXT.replace('100 USD', '200 USD'))])), 2)
        second = offer(2, title='Another wording')
        second['opportunity']['evidence']['agency'] = ''
        self.assertEqual(len(opportunities.prepare([offer(), second], [source(), source(2)])), 2)

    def test_identical_summary_different_quoted_conditions_are_not_lost(self):
        text = TEXT + ' Python 200 USD'
        second = offer()
        second['opportunity']['evidence']['offer'] = 'Python 200 USD'
        items = [offer(), second]
        sources = [source(text=text)]
        self.assertEqual(len(digest_content.deduplicate(items, sources)), 2)
        self.assertEqual(len(opportunities.prepare(items, sources)), 2)
        first, second = offer(), offer(2)
        first['opportunity']['decision'] = 'shortlist'
        second['opportunity']['decision'] = 'reserve'
        sources = [source(), source(2)]
        preserved = digest_content.deduplicate([first, second], sources)
        self.assertEqual(len(preserved), 2)
        prepared = opportunities.prepare(preserved, sources)
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0]['opportunity']['decision'], 'reserve')

    def test_multi_offer_post_does_not_enable_broader_merge(self):
        offers = [offer(), offer(title='Other offer', detail='Another task'),
                  offer(2, title='Another wording', detail='Other summary')]
        self.assertEqual(len(opportunities.prepare(offers, [source(), source(2)])), 3)

    def test_old_items_generic_slots_and_recommendation_order(self):
        old = offer()
        del old['opportunity']
        frontend = offer(2, role='frontend', title='Frontend')
        frontend['opportunity']['decision'] = 'reserve'
        chosen = offer(3, title='Fullstack')
        chosen['opportunity']['decision'] = 'shortlist'
        generic = {'category': 'useful', 'title': 'Generic', 'detail': 'Fact', 'source_ids': [REF]}
        result = opportunities.prepare([frontend, generic, old, chosen],
                                       [source(), source(2), source(3)])
        self.assertEqual(result[0]['title'], 'Fullstack')
        self.assertEqual(result[1], generic)
        self.assertEqual(result[2]['title'], 'Frontend')
        row = opportunities.rows([old], [source()])[0]
        self.assertEqual(row['decision'], 'unknown')
        self.assertEqual(row['role'], 'Backend')
        self.assertEqual(row['source_links'], [{'label': 'Synthetic', 'url':
                         'https://t.me/synthetic/1', 'source_id': REF}])

    def test_table_uses_only_supplied_item_refs(self):
        with self.assertRaises(ValueError):
            opportunities.rows([offer(2)], [source()])
        value = offer()
        value['opportunity']['evidence']['source_id'] = '-100123:2'
        with self.assertRaises(ValueError):
            opportunities.rows([value], [source(), source(2)])

    def test_both_parsers_validate_roles_and_exact_visible_evidence(self):
        topic = {'id': 1, 'name': 'Agency', 'prompt': 'Prefer development; frontend reserve.'}
        batch = digest_content.plan_batches([source()], topic)[0]
        request = topic_summary.plan([source()], topic, '')[0]
        for role in ('web3', 'data_engineering', 'frontend'):
            value = offer(role=role, priority=1)
            value['opportunity']['decision'] = 'reserve'
            payload = json.dumps({'items': [value]})
            self.assertEqual(digest_content.parse_result(payload, batch)[0]['role'], role)
            self.assertEqual(topic_summary.parse(payload, request)[0]['role'], role)
        for priority in (True, -1, 4, '3'):
            with self.assertRaises(ValueError):
                digest_content.parse_result(json.dumps({'items': [offer(priority=priority)]}), batch)
        for bad in ('wrong quote', '-100123:9'):
            value = offer()
            value['opportunity']['evidence']['position' if bad == 'wrong quote' else 'source_id'] = bad
            payload = json.dumps({'items': [value]})
            with self.assertRaises(ValueError):
                digest_content.parse_result(payload, batch)
            with self.assertRaises(topic_summary.ParseError):
                topic_summary.parse(payload, request)

    def test_scheduled_quote_outside_visible_fragment_rejected(self):
        batch = digest_content.plan_batches([source()], {'id': 1, 'prompt': ''})[0]
        data = json.loads(batch['body'])
        fragment = json.loads(data['messages'][1]['content'])
        fragment['fragments'][0]['text'] = 'Acme Backend'
        data['messages'][1]['content'] = json.dumps(fragment)
        batch['body'] = json.dumps(data).encode()
        with self.assertRaises(ValueError):
            digest_content.parse_result(json.dumps({'items': [offer()]}), batch)

    def test_receipt_indices_remain_caller_indices_after_display_sort(self):
        first, second = offer(), offer(2, title='Priority role')
        first['opportunity']['decision'] = 'reserve'
        second['opportunity']['decision'] = 'shortlist'
        second['opportunity']['evidence']['agency'] = ''
        parts, receipts = digest_content.render_digest_with_receipts(
            {'name': 'Agency'}, '2026-10-14T00:00:00+00:00', '2026-10-14T12:00:00+00:00',
            [first, second], [source(), source(2)], {'total': 2, 'analyzed': 2}, 'UTC')
        text = ''.join(parts)
        self.assertIn('1. Backend', text)
        self.assertIn('https://t.me/synthetic/2', text)
        self.assertNotIn('https://t.me/synthetic/1', text)
        self.assertEqual([r['item_index'] for r in receipts], [1])
        self.assertIn('Вакансии: 2', text)
        self.assertIn('резерв 1', text)
        self.assertEqual(len(opportunities.rows([first, second], [source(), source(2)])), 2)


if __name__ == '__main__':
    unittest.main()
