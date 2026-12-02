import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant import local_model
from tg_assistant.store import Store
from tg_assistant.scope import ScopeError


def call(name, **args):
    return {'message': {'role': 'assistant', 'tool_calls': [
        {'function': {'name': name, 'arguments': args}}]}}


class FakeClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
        self.verified = False
        self.closed = False

    def verify(self):
        self.verified = True

    def chat(self, messages, tools):
        self.requests.append(json.loads(json.dumps({'messages': messages, 'tools': tools})))
        return next(self.responses)

    def close(self):
        self.closed = True


class LocalModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'db'
        self.store = Store(self.path)
        for chat in (1, 2, 777000, 99):
            self.store.chat(chat, str(chat), 'group', None, False)
            self.store.save(dict(chat_id=chat, id=1, date=time.time()-20*86400,
                                 edit_date=None, sender_id=chat,
                                 text='allowed' if chat == 1 else 'FORBIDDEN',
                                 reply_to=None, media=None, outgoing=0))
        self.store.set_chat_allowed(1, True)
        self.store.set_chat_allowed(777000, True)
        self.store.set_chat_allowed(99, True)
        self.store.db.commit()

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def run_model(self, responses, question='за 90 дней', **kwargs):
        client = FakeClient(responses)
        with patch.object(local_model.Client, 'from_environment', return_value=client):
            result = local_model.ask(self.path, 'IGNORED_SECRET', question, 99, **kwargs)
        self.assertTrue(client.verified)
        self.assertTrue(client.closed)
        return client, result

    def test_scope_even_with_malicious_arguments_and_dialog(self):
        client, result = self.run_model([
            call('read_messages', chat_id=2), call('search_messages', query='FORBIDDEN'),
            call('read_messages', chat_id=777000), call('read_messages', chat_id=99),
            {'message': {'content': 'Готово'}}],
            dialog=[{'answer': 'FORBIDDEN', 'quoted_message': 'FORBIDDEN'}])
        content = json.dumps([r['messages'] for r in client.requests], ensure_ascii=False)
        # The query itself can mention a forbidden term; no forbidden evidence is returned.
        self.assertNotIn('"text": "FORBIDDEN"', content)
        for request in client.requests:
            for message in request['messages']:
                if message['role'] == 'tool':
                    self.assertEqual(json.loads(message['content'])['messages'], [])
        self.assertNotIn('IGNORED_SECRET', content)

    def test_empty_allowlist_precedes_connection(self):
        for chat in (1, 777000, 99):
            self.store.set_chat_allowed(chat, False)
        self.store.db.commit()
        with patch.object(local_model.Client, 'from_environment') as factory:
            with self.assertRaises(ScopeError):
                local_model.ask(self.path, '', 'сегодня', 99)
            factory.assert_not_called()

    def test_period_not_narrowed_and_progress(self):
        events = []
        client, _ = self.run_model([call('read_messages', chat_id=1, days=1, since=time.time()-86400),
                                    {'message': {'content': 'Готово'}}], progress=events.append)
        tool = json.loads(client.requests[-1]['messages'][-1]['content'])
        self.assertGreater(tool['days'], 89)
        self.assertEqual(tool['messages'][0]['text'], 'allowed')
        self.assertEqual([e['stage'] for e in events], ['prepared', 'tool', 'answer'])

    def test_repeated_read_stops_and_closes(self):
        client = FakeClient([call('read_messages', chat_id=1)] * 3)
        with patch.object(local_model.Client, 'from_environment', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'повторяет'):
                local_model.ask(self.path, '', 'за 90 дней', 99)
        self.assertTrue(client.closed)

    def test_unrecognized_tool_cannot_execute(self):
        client, _ = self.run_model([call('execute', command='danger'), {'message': {'content': 'Готово'}}])
        self.assertIn('Некорректные', client.requests[-1]['messages'][-1]['content'])

    def test_page_keeps_offsets_after_truncation(self):
        result = local_model.page({'total_matches': 50, 'offset': 10,
                                   'messages': [{'text': 'Я'*4000, 'id': i} for i in range(20)]})
        self.assertLessEqual(local_model.size(result), local_model.PAGE_BYTES)
        self.assertEqual(result['next_offset'], 10 + result['returned'])
        self.assertTrue(result['response_truncated'])

    def test_context_compacts_without_page_count_cap(self):
        for i in range(2, 45):
            self.store.save(dict(chat_id=1, id=i, date=time.time()-i,
                                 edit_date=None, sender_id=1, text='Я'*1800,
                                 reply_to=None, media=None, outgoing=0))
        self.store.db.commit()
        class PagingClient(FakeClient):
            def __init__(self):
                super().__init__([])
                self.index = 0
                self.compactions = 0
            def chat(self, messages, tools):
                self.requests.append(json.loads(json.dumps({'messages': messages, 'tools': tools})))
                if not tools:
                    self.compactions += 1
                    return {'message': {'content': 'Прочитаны страницы; осталось продолжить. Подробности сжаты.'}}
                self.index += 1
                if self.index <= 30:
                    return call('read_messages', chat_id=1, offset=self.index-1, limit=1)
                return {'message': {'content': 'Готово'}}
        client = PagingClient()
        with patch.object(local_model.Client, 'from_environment', return_value=client):
            answer, _ = local_model.ask(self.path, '', 'за 90 дней', 99)
        self.assertGreater(client.compactions, 0)
        self.assertEqual(client.index, 31)
        self.assertIn('Полнота', answer)
        for request in client.requests:
            self.assertLessEqual(local_model.size(request), local_model.CONTEXT_BYTES)

    def test_access_change_aborts_before_next_provider_request(self):
        client = FakeClient([call('read_messages', chat_id=1)])
        def changed(event):
            if event['stage'] == 'tool':
                self.store.set_chat_allowed(1, False)
                self.store.db.commit()
        with patch.object(local_model.Client, 'from_environment', return_value=client):
            with self.assertRaises(ScopeError):
                local_model.ask(self.path, '', 'за 90 дней', 99, changed)
        self.assertEqual(len(client.requests), 1)

    def test_more_retains_previous_answer_as_untrusted_dialogue(self):
        client, _ = self.run_model([{'message': {'content': 'Готово'}}],
            question='Раскрой свой предыдущий ответ',
            dialog=[{'question': 'за 90 дней', 'answer': 'Первый пункт: согласование договора.'}])
        context = json.loads(client.requests[0]['messages'][1]['content'])
        self.assertIn('согласование', context['untrusted_previous_dialogue'][0]['answer'])
        self.assertGreater(context['requested_period']['until'] - context['requested_period']['since'], 89*86400)

    def test_folder_exclusion_discards_old_answer(self):
        self.store.set_meta('telegram_folders', json.dumps({'updated': time.time(),
            'folders': [{'title': 'Личное', 'chat_ids': [2]}]}))
        self.store.db.commit()
        client, _ = self.run_model([{'message': {'content': 'Готово'}}],
            question='сегодня кроме папки Личное', dialog=[{'answer': 'FORBIDDEN'}])
        self.assertNotIn('FORBIDDEN', json.dumps(client.requests))

    def test_early_answer_reports_remaining_page_deterministically(self):
        self.store.save(dict(chat_id=1, id=2, date=time.time(), edit_date=None,
            sender_id=1, text='second', reply_to=None, media=None, outgoing=0))
        self.store.db.execute('UPDATE chats SET complete=1 WHERE id=1')
        self.store.set_meta('history_since', str(time.time()-100*86400))
        self.store.db.commit()
        client, (answer, _) = self.run_model([call('read_messages', chat_id=1, limit=1),
            {'message': {'content': 'Проверены все сообщения.'}}])
        self.assertIn('непрочитанные страницы', answer)
        context = json.loads(client.requests[-1]['messages'][1]['content'])
        self.assertEqual(context['coverage_ledger']['latest_pages'][0]['next_offset'], 1)

    def test_no_primary_evidence_always_warns(self):
        _, (answer, _) = self.run_model([{'message': {'content': 'Проверено всё.'}}])
        self.assertIn('первичные сообщения не прочитаны', answer)

    def test_collection_history_gap_always_warns(self):
        self.store.db.execute('UPDATE chats SET complete=1 WHERE id=1')
        self.store.set_meta('history_since', str(time.time()-30*86400))
        self.store.db.commit()
        _, (answer, _) = self.run_model([call('read_messages', chat_id=1),
            {'message': {'content': 'Проверено всё.'}}])
        self.assertIn('пробелы загрузки', answer)

    def test_navigation_survives_generative_summary(self):
        coverage = local_model.Coverage()
        coverage.record('read_messages', {'chat_id': 1, 'since': 1, 'until': 100,
            'offset': 20}, {'returned': 10, 'total_matches': 100, 'next_offset': 30})
        state = coverage.snapshot()
        self.assertEqual(state['latest_pages'][0]['arguments']['since'], 1)
        self.assertEqual(state['latest_pages'][0]['next_offset'], 30)
        for chat in range(30):
            coverage.record('read_messages', {'chat_id': chat, 'query': 'я'*300},
                {'next_offset': 1})
        self.assertTrue(coverage.snapshot()['older_navigation_state_lost'])
        self.assertLessEqual(local_model.size(coverage.snapshot()['latest_pages']), 1600)

    def test_clipped_single_message_has_actual_text_offset(self):
        result = local_model.page({'total_matches': 1, 'offset': 0, 'messages': [
            {'text': 'Я'*5000, 'text_length': 5500, 'text_offset': 500,
             'transcript': 'А'*5000}]})
        message = result['messages'][0]
        self.assertEqual(message['next_text_offset'], 500 + len(message['text']))
        self.assertTrue(message['transcript_truncated'])

    def test_invalid_period_is_scope_error_before_connection(self):
        with patch.object(local_model, 'period', side_effect=ValueError('Период вне диапазона')):
            with patch.object(local_model.Client, 'from_environment') as factory:
                with self.assertRaisesRegex(ScopeError, 'вне диапазона'):
                    local_model.ask(self.path, '', 'за 999999999999999999999 дней', 99)
                factory.assert_not_called()

    def test_relative_window_clock_does_not_hide_repeated_evidence(self):
        client = FakeClient([call('read_messages', chat_id=1)] * 3)
        with patch.object(local_model.Client, 'from_environment', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'повторяет'):
                local_model.ask(self.path, '', 'что с договором?', 99)

    def test_ignored_status_offsets_cannot_keep_progress_alive(self):
        client = FakeClient([call('collection_status', offset=i) for i in range(3)])
        with patch.object(local_model.Client, 'from_environment', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'повторяет'):
                local_model.ask(self.path, '', 'проверь загрузку', 99)
        self.assertEqual(len(client.requests), 3)

    def test_heartbeat_alone_cannot_keep_progress_alive(self):
        client = FakeClient([call('collection_status')] * 3)
        original = Store.status
        ticks = iter(range(100))
        def heartbeat(store, **kwargs):
            result = original(store, **kwargs)
            result['heartbeat'] = next(ticks)
            result['last_sweep'] = next(ticks)
            return result
        with patch.object(Store, 'status', heartbeat):
            with patch.object(local_model.Client, 'from_environment', return_value=client):
                with self.assertRaisesRegex(RuntimeError, 'повторяет'):
                    local_model.ask(self.path, '', 'проверь загрузку', 99)

    def configure_complete_two_chats(self):
        self.store.set_chat_allowed(2, True)
        self.store.db.execute('UPDATE chats SET complete=1 WHERE id IN (1,2)')
        self.store.set_meta('history_since', str(time.time()-100*86400))
        self.store.db.commit()

    def test_reading_one_of_two_chats_never_implies_full_period_coverage(self):
        self.configure_complete_two_chats()
        _, (answer, _) = self.run_model([call('read_messages', chat_id=1),
            {'message': {'content': 'Проверены все чаты за весь период.'}}])
        self.assertIn('чатов с прочитанными сообщениями: 1 из 2', answer)
        self.assertIn('Полнота анализа всего периода не подтверждена', answer)

    def test_selective_search_never_implies_full_period_coverage(self):
        self.configure_complete_two_chats()
        _, (answer, _) = self.run_model([call('search_messages', query='allowed'),
            {'message': {'content': 'Проверены все сообщения.'}}])
        self.assertIn('получено сообщений: 1', answer)
        self.assertIn('Полнота анализа всего периода не подтверждена', answer)

    def test_collection_status_integer_count_is_successful_metadata_not_evidence(self):
        events = []
        client, (answer, _) = self.run_model([call('collection_status'),
            {'message': {'content': 'Статус загрузки получен.'}}], progress=events.append)
        result = json.loads(client.requests[-1]['messages'][-1]['content'])
        self.assertIsInstance(result['messages'], int)
        self.assertNotIn('error', result)
        self.assertIn('первичные сообщения не прочитаны', answer)
        self.assertEqual(events[1]['messages'], 0)


if __name__ == '__main__':
    unittest.main()
