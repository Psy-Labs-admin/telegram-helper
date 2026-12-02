import json
from unittest import TestCase
from unittest.mock import MagicMock, patch
from tg_assistant import glm_api


class GLMTests(TestCase):
    def setUp(self):
        self.body = json.dumps({'model': glm_api.MODEL, 'stream': False, 'messages': []}).encode()
        self.session = MagicMock(); self.session.__enter__.return_value = self.session
        self.response = MagicMock(status_code=200); self.response.__enter__.return_value = self.response
        self.response.iter_content.return_value = [json.dumps({'choices':[{'finish_reason':'stop', 'message':{'content':'synthetic'}}], 'usage': {'total_tokens':3, 'secret':'excluded'}}).encode()]
        self.session.post.return_value = self.response

    def test_fixed_endpoint_exact_bytes_no_proxy_redirect_or_retry(self):
        with patch.object(glm_api.requests, 'Session', return_value=self.session):
            self.assertEqual(glm_api.send(self.body, 'synthetic-key'), ('synthetic', {'total_tokens': 3}))
        self.assertFalse(self.session.trust_env)
        args, kwargs = self.session.post.call_args
        self.assertEqual(args, (glm_api.ENDPOINT,)); self.assertIs(kwargs['data'], self.body)
        self.assertFalse(kwargs['allow_redirects']); self.assertTrue(kwargs['stream'])
        adapter = self.session.mount.call_args.args[1]
        self.assertEqual(adapter.max_retries.total, 0)

    def test_errors_never_contain_provider_body_or_key(self):
        for code in (302, 401, 500):
            self.response.status_code = code
            with patch.object(glm_api.requests, 'Session', return_value=self.session):
                with self.assertRaises(glm_api.GLMError) as error: glm_api.send(self.body, 'PRIVATE-KEY')
            self.assertNotIn('PRIVATE-KEY', str(error.exception))
            self.response.iter_content.assert_not_called()

    def test_bounded_response_and_tools_fail_closed(self):
        for data in ([b'x' * (glm_api.MAX_RESPONSE_BYTES + 1)], [b'{"choices":[{"finish_reason":"tool_calls","message":{"content":"ok","tool_calls":[1]}}]}']):
            self.response.iter_content.return_value = data
            with patch.object(glm_api.requests, 'Session', return_value=self.session):
                with self.assertRaises(glm_api.GLMError): glm_api.send(self.body, 'key')
        self.assertEqual(self.session.post.call_count, 2)

    def test_incomplete_filtered_missing_and_length_outputs(self):
        for reason in (None, 'content_filter', 'tool_calls'):
            self.response.iter_content.return_value = [json.dumps({'choices': [{'finish_reason': reason, 'message': {'content': 'partial'}}]}).encode()]
            with patch.object(glm_api.requests, 'Session', return_value=self.session):
                with self.assertRaises(glm_api.GLMError): glm_api.send(self.body, 'key')
        self.response.iter_content.return_value = [json.dumps({'choices': [{'finish_reason': 'length', 'message': {'content': 'partial'}}]}).encode()]
        with patch.object(glm_api.requests, 'Session', return_value=self.session):
            answer, usage = glm_api.send(self.body, 'key')
        self.assertTrue(answer.startswith('partial'))
        self.assertIn('неполный ответ', answer)
        self.assertEqual(self.session.post.call_count, 4)

    def test_structured_truncation_rejected_even_if_json_prefix_is_valid_or_empty(self):
        body = json.loads(self.body)
        body['response_format'] = {'type': 'json_object'}
        for content in ('{"items":[]}', ''):
            self.response.iter_content.return_value = [json.dumps({'choices': [
                {'finish_reason': 'length', 'message': {'content': content}}]}).encode()]
            with patch.object(glm_api.requests, 'Session', return_value=self.session):
                with self.assertRaises(glm_api.GLMError) as error:
                    glm_api.send(json.dumps(body).encode(), 'PRIVATE-KEY')
            self.assertEqual(error.exception.code, 'truncated')
            self.assertTrue(error.exception.retryable)
            self.assertNotIn('PRIVATE-KEY', str(error.exception))

    def test_safe_http_classification_and_bounded_retry_after(self):
        for status, code, retryable, fatal in ((401,'auth',False,True), (403,'forbidden',False,True),
                (400,'invalid_request',False,True), (404,'model_unavailable',False,True),
                (429,'rate_limit',True,False), (503,'provider_unavailable',True,False),
                (302,'invalid_request',False,True)):
            self.response.status_code = status
            self.response.headers = {'Retry-After': '999999999'}
            with patch.object(glm_api.requests, 'Session', return_value=self.session):
                with self.assertRaises(glm_api.GLMError) as error:
                    glm_api.send(self.body, 'PRIVATE-KEY')
            self.assertEqual((error.exception.code, error.exception.retryable, error.exception.fatal),
                             (code, retryable, fatal))
            self.assertEqual(error.exception.retry_after, 30)
            self.assertNotIn('PRIVATE-KEY', str(error.exception))
        self.response.iter_content.assert_not_called()

    def test_transport_and_malformed_responses_are_safe_and_separate(self):
        self.session.post.side_effect = glm_api.requests.Timeout('PRIVATE-ERROR')
        with patch.object(glm_api.requests, 'Session', return_value=self.session):
            with self.assertRaises(glm_api.GLMError) as error:
                glm_api.send(self.body, 'PRIVATE-KEY')
        self.assertEqual(error.exception.code, 'transport')
        self.assertTrue(error.exception.outcome_unknown)
        self.assertNotIn('PRIVATE', str(error.exception))
        self.session.post.side_effect = None
        self.response.iter_content.return_value = [b'PRIVATE-MALFORMED-RESPONSE']
        with patch.object(glm_api.requests, 'Session', return_value=self.session):
            with self.assertRaises(glm_api.GLMError) as error:
                glm_api.send(self.body, 'PRIVATE-KEY')
        self.assertEqual(error.exception.code, 'invalid_response')
        self.assertNotIn('PRIVATE', str(error.exception))

    def test_unknown_error_code_is_not_retryable(self):
        error = glm_api.GLMError('safe message', code='PRIVATE-UNKNOWN', retry_after='PRIVATE')
        self.assertEqual(error.code, 'unknown')
        self.assertFalse(error.retryable)
        self.assertEqual(error.retry_after, 0)
