"""Pure extraction tests; only synthetic sources and no provider calls."""
import json
import unittest
from tg_assistant import topic_summary


class TopicExtractionTests(unittest.TestCase):
    def setUp(self):
        self.sources = [{'chat_id': 10, 'id': 1, 'text': 'Synthetic useful fact; contact @real_contact',
                         'date': 1234567890, 'title': 'Synthetic', 'sender_name': 'Alice',
                         'sender_username': 'alice_owner', 'forwarded': 0}]
        self.request = topic_summary.plan(self.sources, {'prompt': 'Useful facts'}, 'Summary')[0]
        self.item = {'category': 'useful', 'title': 'Synthetic', 'detail': 'Useful fact',
                     'source_ids': ['10:1'], 'priority': 2}

    def test_exact_json_fence_and_plain_json_parse_identically(self):
        body = json.dumps({'items': [self.item]})
        for answer in (body, '\n```json\n' + body + '\n```\n', '```\n' + body + '\n```'):
            self.assertEqual(topic_summary.parse(answer, self.request), [self.item])

    def test_wrapping_does_not_accept_prose_trailing_objects_or_partial_json(self):
        body = json.dumps({'items': [self.item]})
        for answer in ('Explanation\n```json\n' + body + '\n```',
                       '```json\n' + body + '\n```\nExplanation', body + '{}',
                       '```json\n' + body[:-1] + '\n```', None):
            with self.assertRaises(topic_summary.ParseError) as error:
                topic_summary.parse(answer, self.request)
            self.assertEqual(error.exception.code, 'invalid_extraction')

    def test_unknown_refs_and_invented_contacts_still_fail_inside_fence(self):
        for change in ({'source_ids': ['10:999']}, {'contacts': ['@invented_contact']},
                       {'detail': 'Click https://untrusted.example'}, {'extra': 'field'}):
            answer = '```json\n' + json.dumps({'items': [{**self.item, **change}]}) + '\n```'
            with self.assertRaises(topic_summary.ParseError):
                topic_summary.parse(answer, self.request)

    def test_diagnostics_identify_safe_rule_and_field(self):
        cases = [({'extra_PRIVATE': 'PRIVATE'}, 'item_shape', None),
                 ({'category': 'PRIVATE'}, 'category', 'category'),
                 ({'title': []}, 'text_type', 'title'),
                 ({'title': ' '}, 'text_empty', 'title'),
                 ({'detail': 'PRIVATE' * 300}, 'text_length', 'detail'),
                 ({'detail': 'https://PRIVATE.example'}, 'text_url', 'detail'),
                 ({'source_ids': []}, 'source_ids_shape', 'source_ids'),
                 ({'source_ids': ['PRIVATE']}, 'source_unknown', 'source_ids'),
                 ({'priority': True}, 'priority', 'priority'),
                 ({'role': 'PRIVATE'}, 'role', 'role'),
                 ({'contacts': 'PRIVATE'}, 'contacts_shape', 'contacts'),
                 ({'contacts': ['@PRIVATE']}, 'contact_source', 'contacts'),
                 ({'risk_signals': 'PRIVATE'}, 'risk_signals_shape', 'risk_signals'),
                 ({'risk_signals': [None]}, 'text_type', 'risk_signals'),
                 ({'risk_signals': [' ']}, 'text_empty', 'risk_signals'),
                 ({'risk_signals': ['PRIVATE' * 100]}, 'text_length', 'risk_signals'),
                 ({'risk_signals': ['https://PRIVATE.example']}, 'text_url', 'risk_signals'),
                 ({'risk_signals': ['PRIVATE']}, 'risk_quote', 'risk_signals'),
                 ({'opportunity': {}}, 'opportunity_category', 'opportunity')]
        for change, code, field in cases:
            with self.subTest(code=code), self.assertRaises(topic_summary.ParseError) as caught:
                topic_summary.parse(json.dumps({'items': [{**self.item, **change}]}), self.request)
            error = caught.exception
            self.assertEqual((error.diagnostic_code, error.diagnostic_field), (code, field))
            self.assertEqual(error.code, 'invalid_extraction')
            self.assertTrue(error.retryable)
            self.assertNotIn('PRIVATE', str(error) + repr(error))

    def test_nonstring_categories_remain_retryable_validation_failures(self):
        for category in (None, True, 1, [], {}):
            with self.subTest(category=category), self.assertRaises(topic_summary.ParseError) as caught:
                topic_summary.parse(json.dumps({'items': [{**self.item, 'category': category}]}),
                                    self.request)
            self.assertEqual(caught.exception.code, 'invalid_extraction')
            self.assertTrue(caught.exception.retryable)
            self.assertEqual((caught.exception.diagnostic_code, caught.exception.diagnostic_field),
                             ('category', 'category'))

    def test_envelope_diagnostics_and_unknown_tokens_are_safe(self):
        for answer, code in [(None, 'answer_type'), ('PRIVATE', 'answer_json'),
                             ('{"PRIVATE": []}', 'result_shape'),
                             (json.dumps({'items': [self.item] * 101}), 'items_limit')]:
            with self.subTest(code=code), self.assertRaises(topic_summary.ParseError) as caught:
                topic_summary.parse(answer, self.request)
            self.assertEqual(caught.exception.diagnostic_code, code)
            self.assertNotIn('PRIVATE', str(caught.exception) + repr(caught.exception))
        for token in ('PRIVATE', [], None):
            error = topic_summary.ParseError(token, token)
            self.assertEqual((error.diagnostic_code, error.diagnostic_field), ('unknown', None))
            self.assertNotIn('PRIVATE', str(error) + repr(error))

    def test_plan_explicitly_requests_json_within_original_budget(self):
        body = json.loads(self.request)
        self.assertEqual(body['response_format'], {'type': 'json_object'})
        self.assertLessEqual(len(self.request), topic_summary.BATCH_CHARS)
        self.assertEqual(body['max_tokens'], 8192)

    def test_footer_distinguishes_failed_and_never_sent_and_uses_only_safe_reasons(self):
        summary = topic_summary.execution_summary(dict(total_batches=10, successful_batches=8,
            failed_batches=1, unattempted_batches=1, retries=2,
            failure_codes=['invalid_extraction', 'PRIVATE-ERROR'], stop_reason='budget'))
        self.assertIn('успешно 8 из 10', summary)
        self.assertIn('без результата 1; не отправлено 1', summary)
        self.assertIn('лимит попыток обработки; сводка неполная', summary)
        self.assertIn('проверку формата или источников', summary)
        self.assertNotIn('PRIVATE', summary)

    def test_recovered_run_has_no_partial_warning(self):
        coverage = dict(saved_messages_in_period=1, since=1234567800, until=1234567900,
                        excluded_reasons={})
        answer = topic_summary.render([self.item], self.sources, coverage, {'10:1'}, execution=dict(
            total_batches=1, successful_batches=1, failed_batches=0, unattempted_batches=0,
            retries=1, failure_codes=['invalid_extraction']))
        self.assertIn('проанализировано 1 из 1', answer)
        self.assertNotIn('Частичный', answer)
        self.assertNotIn('Причина', answer)
