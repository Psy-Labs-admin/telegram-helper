"""Full topic plans use synthetic local data and a mocked cloud boundary only."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant import approval, chat_settings, topic_summary, retention, opportunities
from tg_assistant.store import Store


class FullTopicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.store.chat(10, 'Selected', 'supergroup', 'selected_chat', True)
        self.store.set_chat_allowed(10, True)
        self.topic = chat_settings.create_topic(self.store, 'Synthetic Business', 'Не больше пяти полезных находок; кто что сказал.')
        chat_settings.set_topic_chats(self.store, self.topic, [10])
        self.now = time.time()

    def add(self, ident, text='finding', **values):
        record = dict(chat_id=10, id=ident, date=self.now-60, edit_date=None, sender_id=ident,
                      sender_name=f'Author {ident}', sender_username=None, forwarded=0,
                      forward_chat_id=None, text=text, reply_to=None, media=None, outgoing=0)
        record.update(values); self.store.save(record); self.store.db.commit()

    def packet(self, **kwargs):
        p = approval.create_packet(self.store, 1, 'Сводка', 99, 7, topic_id=self.topic, **kwargs)
        approval.mark_preview_delivered(self.store, p['id']); return p

    def execute(self, p):
        return approval.execute_approved(self.path, 'synthetic', p['id'], p['token'], 7, 99)

    def response(self, body, key):
        data = json.loads(json.loads(body)['messages'][1]['content'])
        ref = data['fragments'][0]['source_id']
        return json.dumps({'items':[{'category':'useful','title':'Finding','detail':'Useful fact',
                                     'source_ids':[ref]}]}), {'total_tokens':1}

    def test_all_sources_long_text_exact_requests_and_once_only(self):
        for ident in range(1, 16): self.add(ident, f'SOURCE{ident} ' + 'text ' * 400)
        self.add(16, '🙂' * 22000)
        p = self.packet(); manifest = json.loads(p['body'])
        self.assertEqual(len(manifest['sources']), 16)
        self.assertGreater(len(manifest['requests']), 1)
        preview = ''.join(p['preview_parts'])
        for request in manifest['requests']:
            self.assertIn(request, preview)
        self.assertIn('Author 16', preview)
        recovered = {}
        for request in manifest['requests']:
            self.assertLessEqual(len(request), topic_summary.BATCH_CHARS)
            for f in json.loads(json.loads(request)['messages'][1]['content'])['fragments']:
                recovered.setdefault(f['source_id'], []).append((f['offset'], f['text']))
        for source in manifest['sources']:
            self.assertEqual(''.join(t for _, t in sorted(recovered[topic_summary.source_id(source)])), source['text'])
        with patch.object(approval.glm_api, 'send', side_effect=self.response) as send:
            self.assertIn('16 из 16', self.execute(p)[0])
            self.assertEqual([c.args[0] for c in send.call_args_list], [r.encode() for r in manifest['requests']])
            with self.assertRaises(approval.ApprovalError): self.execute(p)
            self.assertEqual(send.call_count, len(manifest['requests']))

    def test_identical_words_preserve_authors_and_unknown_publisher(self):
        self.add(1); self.add(2); self.add(3, forwarded=None, sender_name=None)
        p = self.packet(); manifest = json.loads(p['body'])
        refs = [topic_summary.source_id(s) for s in manifest['sources']]
        items = [{'category':'thought','title':'Idea','detail':'Same words','source_ids':refs}]
        result = topic_summary.render(items, manifest['sources'], manifest['coverage'], set(refs))
        self.assertIn('Author 1', result); self.assertIn('Author 2', result)
        self.assertIn('Публикатор: Selected', result); self.assertNotIn('Author 3', result)

    def test_period_boundary_and_exclusion_counts(self):
        self.add(1, date=self.now-100); self.add(2, date=self.now)
        self.add(3, ' '); self.add(4, forwarded=1); self.add(5, forwarded=1, forward_chat_id=50)
        p = self.packet(since=self.now-100, until=self.now)
        coverage = json.loads(p['coverage'])
        self.assertEqual(coverage['included_fragments'], 1)
        self.assertEqual(coverage['excluded_reasons']['blank_or_media'], 1)
        self.assertEqual(coverage['excluded_reasons']['unknown_forward_origin'], 1)
        self.assertEqual(coverage['excluded_reasons']['forwarded_outside'], 1)

    def test_edit_after_first_response_stops_before_second_send(self):
        self.add(1, 'x'*22000); p = self.packet()
        def edit(body, key):
            self.store.db.execute("UPDATE messages SET sender_name='Changed' WHERE id=1")
            self.store.db.commit(); return self.response(body, key)
        with patch.object(approval.glm_api, 'send', side_effect=edit) as send:
            with self.assertRaises(approval.ApprovalError): self.execute(p)
            self.assertEqual(send.call_count, 1)

    def test_expired_row_blocks_after_response_even_without_prune(self):
        self.add(1); retention.ensure_policy(self.store, 72); p = self.packet()
        def expire(body, key):
            self.store.set_meta('retention_watermark', self.now)
            return self.response(body, key)
        with patch.object(approval.glm_api, 'send', side_effect=expire):
            with self.assertRaises(approval.ApprovalError): self.execute(p)
        self.assertNotEqual(approval.get_packet(self.store, p['id'])['state'], 'sent')

    def test_failure_is_partial_and_never_retried_or_complete_long_source(self):
        self.add(1, 'x'*22000); p = self.packet()
        attempts = 0
        def fail(body, key):
            nonlocal attempts
            attempts += 1
            if attempts == 2: raise RuntimeError('synthetic ambiguous failure')
            return self.response(body, key)
        with patch.object(approval.glm_api, 'send', side_effect=fail) as send:
            answer, _ = self.execute(p)
            self.assertIn('0 из 1', answer); self.assertIn('Частичный', answer)
            self.assertEqual(send.call_count, 2)
            with self.assertRaises(approval.ApprovalError): self.execute(p)

    def test_invalid_source_is_not_rendered(self):
        self.add(1); p = self.packet()
        bad = '{"items":[{"category":"useful","title":"bad","detail":"bad","source_ids":["10:999"]}]}'
        with patch.object(approval.glm_api, 'send', return_value=(bad, {})):
            answer, _ = self.execute(p)
            self.assertIn('0 из 1', answer); self.assertNotIn('• bad', answer)

    def test_preflight_limit_rejects_without_packet_or_send(self):
        self.add(1, 'x' * 300000)
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError): self.packet()
            send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_author_identity_is_present_in_outgoing_context_and_forward_publisher(self):
        self.add(1, sender_name='Alice', sender_username='alice_owner')
        self.add(2, forwarded=1, forward_chat_id=10, sender_name='Bob', sender_username='bob_owner')
        p = self.packet(); manifest = json.loads(p['body'])
        fragments = [f for r in manifest['requests'] for f in json.loads(json.loads(r)['messages'][1]['content'])['fragments']]
        self.assertEqual(fragments[0]['author_label'], 'Alice (@alice_owner)')
        self.assertEqual(fragments[1]['author_label'], 'Публикатор: Bob (@bob_owner)')
        self.assertEqual(fragments[0]['chat_title'], 'Selected')
        self.assertIn('Публикатор: Bob', ''.join(p['preview_parts']))

    def test_agency_fields_validated_and_local_contact_fallback(self):
        self.add(1, 'Backend work, respond @real_contact, requires upfront fee', sender_name='Alice')
        p = self.packet(); manifest = json.loads(p['body']); request = manifest['requests'][0]
        item = {'category':'vacancy', 'title':'Role', 'detail':'Backend work', 'source_ids':['10:1'],
                'role':'backend', 'contacts':['@real_contact'], 'risk_signals':['upfront fee']}
        parsed = topic_summary.parse(json.dumps({'items':[item]}), request)
        result = topic_summary.render(parsed, manifest['sources'], manifest['coverage'], {'10:1'})
        self.assertIn('с сигналами риска 1', result)
        self.assertNotIn('@real_contact', result)
        row = opportunities.rows(parsed, manifest['sources'])[0]
        self.assertEqual(row['contacts'], ['@real_contact'])
        self.assertEqual(row['role'], 'Backend'); self.assertEqual(row['risk_signals'], ['upfront fee'])
        item['contacts'] = ['@invented_contact']
        with self.assertRaises(ValueError): topic_summary.parse(json.dumps({'items':[item]}), request)
        del item['contacts']; del item['risk_signals']
        result = topic_summary.render(topic_summary.parse(json.dumps({'items':[item]}), request),
                                      manifest['sources'], manifest['coverage'], {'10:1'})
        self.assertIn('без оценки 1', result); self.assertNotIn('@real_contact', result)
        item['contacts'] = []
        result = topic_summary.render([item], manifest['sources'], manifest['coverage'], {'10:1'})
        self.assertIn('Показано 0 из 1', result)
        self.assertEqual(manifest['sources'][0]['sender_name'], 'Alice')
        self.assertNotIn('Контакт из объявления', result)

    def test_requested_period_before_retention_has_unavailable_notice(self):
        self.add(1); retention.ensure_policy(self.store, 72)
        p = self.packet(since=self.now-7*86400, until=self.now)
        manifest = json.loads(p['body'])
        self.assertFalse(manifest['coverage']['sample_complete'])
        self.assertIsNotNone(manifest['coverage']['unavailable_before'])
        with patch.object(approval.glm_api, 'send', side_effect=self.response):
            self.assertIn('Полная сводка запрошенного периода невозможна', self.execute(p)[0])

    def test_cancel_during_first_send_discards_response_and_stops_next_batch(self):
        self.add(1, 'x'*22000); p = self.packet()
        def cancel(body, key):
            self.assertTrue(approval.reject_packet(self.store, p['id'], p['token'], 7))
            return self.response(body, key)
        with patch.object(approval.glm_api, 'send', side_effect=cancel) as send:
            with self.assertRaises(approval.ApprovalError): self.execute(p)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(approval.get_packet(self.store, p['id'])['state'], 'cancelled')
        rows = self.store.db.execute('SELECT state,items FROM approval_batches WHERE packet_id=?', (p['id'],)).fetchall()
        self.assertTrue(all(r['state'] == 'cancelled' and r['items'] == '[]' for r in rows))

    def test_preview_ttl_does_not_abort_already_approved_execution(self):
        self.add(1, 'x'*22000); p = self.packet(); clock = [self.now]
        def advance(body, key):
            clock[0] += approval.TTL + 1
            return self.response(body, key)
        with patch.object(approval.time, 'time', side_effect=lambda: clock[0]):
            with patch.object(approval.glm_api, 'send', side_effect=advance) as send:
                self.assertIn('1 из 1', self.execute(p)[0])
                self.assertGreater(send.call_count, 1)
        self.assertEqual(approval.get_packet(self.store, p['id'])['state'], 'sent')

    def test_empty_sources_reject_before_packet_with_exclusions_and_retention_notice(self):
        self.add(1, ' '); retention.ensure_policy(self.store, 72)
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError) as error:
                self.packet(since=self.now-7*86400, until=self.now)
            self.assertIn('Нет подходящих', str(error.exception)); self.assertIn('без текста: 1', str(error.exception))
            self.assertIn('Часть периода недоступна', str(error.exception)); send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_late_high_priority_is_ranked_before_early_low_priority_across_batches(self):
        for ident in range(1, 7): self.add(ident, 'x'*5000)
        p = self.packet()
        def findings(body, key):
            fragments = json.loads(json.loads(body)['messages'][1]['content'])['fragments']
            refs = list(dict.fromkeys(f['source_id'] for f in fragments))
            return json.dumps({'items':[{'category':'useful','title':f'Item {ref}', 'detail':'Useful fact',
                                         'source_ids':[ref], 'priority':3 if ref == '10:6' else 0} for ref in refs]}), {}
        with patch.object(approval.glm_api, 'send', side_effect=findings) as send:
            answer, _ = self.execute(p)
            self.assertGreater(send.call_count, 1)
        self.assertLess(answer.index('Item 10:6'), answer.index('Item 10:1'))
        self.assertNotIn('Item 10:5', answer)
        request = json.loads(p['body'])['requests'][0]
        bad = {'category':'useful','title':'Bad','detail':'Bad','source_ids':['10:1'],'priority':True}
        with self.assertRaises(ValueError): topic_summary.parse(json.dumps({'items':[bad]}), request)

    def test_concurrent_approval_and_cancel_use_two_connections_and_cancel_wins(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        self.add(1)
        for attempt in range(8):
            p = self.packet(); ready = Barrier(2)
            trace = []
            def approve():
                store = Store(self.path)
                try:
                    ready.wait(timeout=5)
                    try:
                        approval.approve_packet(store, p['id'], p['token'], 7, 99)
                    except approval.ApprovalError:
                        pass
                finally:
                    store.db.close()
            def cancel():
                store = Store(self.path)
                try:
                    store.db.set_trace_callback(trace.append)
                    ready.wait(timeout=5)
                    return approval.reject_packet(store, p['id'], p['token'], 7)
                finally:
                    store.db.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                accepted = executor.submit(approve)
                cancelled = executor.submit(cancel)
                self.assertTrue(cancelled.result(timeout=10)); accepted.result(timeout=10)
            read_index = next(i for i, sql in enumerate(trace) if sql.startswith('SELECT * FROM approval_packets WHERE id='))
            self.assertIn('BEGIN IMMEDIATE', trace[:read_index])
            self.assertEqual(approval.get_packet(self.store, p['id'])['state'], 'cancelled')

    def test_exclusions_summary_is_localized_and_omits_zero_counts(self):
        text = topic_summary.exclusions_summary({'blank_or_media':2, 'expired':1, 'forwarded_outside':0})
        self.assertEqual(text, 'Исключено: без текста: 2; срок хранения истёк: 1.')
        self.assertEqual(topic_summary.exclusions_summary({}), '')

    def test_generic_empty_selection_under_retention_is_local_error_no_packet(self):
        retention.ensure_policy(self.store, 72)
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError) as error:
                approval.create_packet(self.store, 1, 'Сводка за сутки', 99, 7)
            self.assertIn('Нет сохранённых сообщений', str(error.exception)); send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)
