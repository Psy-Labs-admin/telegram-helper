"""Synthetic-only coverage of explicit grants over existing direct results."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant import approval, chat_settings, topic_summary, retention
from tg_assistant.store import Store


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.store.chat(10, 'Synthetic', 'group', None, False); self.store.set_chat_allowed(10, True)
        self.topic = chat_settings.create_topic(self.store, 'Synthetic', 'Useful facts.')
        chat_settings.set_topic_chats(self.store, self.topic, [10]); now = time.time()
        approval.ensure_schema(self.store)
        retention.ensure_policy(self.store,72)
        for ident in range(1, 102):
            self.store.save(dict(chat_id=10,id=ident,date=now-60,edit_date=None,sender_id=ident,
                text=f'Synthetic {ident} '+ 'x'*250, reply_to=None,media=None,outgoing=0,forwarded=0))
        snap = chat_settings.topic_snapshot(self.store, self.topic)
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(1,'Сводка','queued',?)", (now,))
        self.store.db.execute("""INSERT INTO analysis_job_topics(update_id,topic_id,topic_revision,since,until,dispatch_mode,owner_id,bot_id)
            VALUES(1,?,?,?,?,'direct',7,99)""", (self.topic,str(snap['revision']),now-86400,now))
        self.store.db.commit()
        counts = {}
        def send(body,key):
            counts[body] = counts.get(body, 0) + 1
            seq = json.loads(self.packet(1)['body'])['requests'].index(body.decode())
            fragments = json.loads(json.loads(body)['messages'][1]['content'])['fragments']
            good = json.dumps({'items': [{'category':'useful','title':'Retained finding','detail':'Synthetic useful detail',
                                         'source_ids':[fragments[0]['source_id']]}]})
            return ('private malformed' if seq in (0, 1) else good), {}
        with patch.object(approval.glm_api, 'send', side_effect=send), patch.object(approval.time, 'sleep'):
            approval.execute_direct_topic(self.path, 'synthetic', 1, 7, 99)
        self.parent = self.packet(1)
        self.store.db.execute("UPDATE jobs SET status='done',delivery_part=8 WHERE update_id=1"); self.store.db.commit()
        self.history = self.rows(self.parent['id'])

    def packet(self, update_id):
        return dict(self.store.db.execute('SELECT * FROM approval_packets WHERE update_id=?', (update_id,)).fetchone())

    def rows(self, packet_id):
        return [dict(r) for r in self.store.db.execute('SELECT * FROM approval_batches WHERE packet_id=? ORDER BY seq', (packet_id,))]

    def queue(self, **kwargs):
        return approval.queue_continuation(self.store, self.parent['id'], 2, 7, 99, **kwargs)

    def execute(self, send=None):
        with patch.object(approval.glm_api,'send',side_effect=send or (lambda b,k: ('{"items":[]}', {}))) as mocked, patch.object(approval.time,'sleep'):
            result = approval.execute_direct_topic(self.path, 'synthetic', 2, 7, 99)
        return result, mocked

    def test_only_failed_exact_requests_reuse_success_history_and_fresh_delivery(self):
        child = self.queue(); manifest = json.loads(child['body']); original = json.loads(self.parent['body'])
        self.assertEqual(manifest['requests'], original['requests']); self.assertEqual(manifest['sources'], original['sources'])
        (answer,_), send = self.execute()
        self.assertEqual([call.args[0] for call in send.call_args_list], [original['requests'][i].encode() for i in (0,1)])
        self.assertIn('101 из 101', answer)
        self.assertIn('Retained finding', answer)
        self.assertEqual(self.rows(self.parent['id']), self.history)
        self.assertEqual(self.packet(1), self.parent)
        self.assertEqual(self.store.db.execute('SELECT delivery_part FROM jobs WHERE update_id=2').fetchone()[0], 0)
        stats = json.loads(self.packet(2)['execution'])
        self.assertEqual(stats['attempts'],2); self.assertEqual(stats['cumulative_attempts'], sum(r['attempts'] for r in self.history)+2)
        self.assertIsNotNone(self.store.db.execute('SELECT 1 FROM report_results WHERE report_id=?', (f"manual:{child['id']}",)).fetchone())
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
            send.assert_not_called()

    def test_one_attempt_grant_safe_diagnostics_and_chain_only(self):
        child = self.queue(max_attempts=1)
        self.execute(lambda b,k: ('PRIVATE_BAD_RESPONSE', {}))
        self.assertEqual(sum(r['attempts'] for r in self.rows(child['id'])),2)
        diagnostics = [dict(r) for r in self.store.db.execute('SELECT * FROM approval_batch_attempts WHERE packet_id=?',(child['id'],))]
        self.assertTrue(all(r['diagnostic_code']=='answer_json' for r in diagnostics))
        self.assertNotIn('PRIVATE_BAD_RESPONSE', str(diagnostics))
        self.store.db.execute("UPDATE jobs SET status='done' WHERE update_id=2"); self.store.db.commit()
        with self.assertRaises(approval.ApprovalError): self.queue()
        next_child = approval.queue_continuation(self.store,child['id'],3,7,99,max_attempts=1)
        self.assertEqual(json.loads(next_child['body'])['continuation']['parent_packet_id'],child['id'])

    def test_duplicate_owner_invalid_budget_and_unknown_attempt_rejected(self):
        for budget in (0,4,True):
            with self.assertRaises(approval.ApprovalError): self.queue(max_attempts=budget)
        with self.assertRaises(approval.ApprovalError): approval.queue_continuation(self.store,self.parent['id'],2,8,99)
        self.queue()
        with self.assertRaises(approval.ApprovalError): self.queue()

    def test_parent_result_corruption_prevents_dispatch(self):
        self.queue()
        self.store.db.execute("UPDATE approval_batches SET items='[{}]' WHERE packet_id=? AND state='sent'",(self.parent['id'],)); self.store.db.commit()
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
            send.assert_not_called()

    def test_revoked_old_success_source_aborts_and_cancellation_restart_never_send(self):
        child = self.queue()
        self.store.db.execute('UPDATE messages SET text=? WHERE id=101',('changed synthetic',)); self.store.db.commit()
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
            send.assert_not_called()
        approval.cancel_direct_job(self.store,2,7,99)
        approval.recover_packets(self.store)
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
            send.assert_not_called()

    def test_finite_three_attempt_grant_and_no_old_attempt_reset(self):
        child = self.queue()
        (_, _), send = self.execute(lambda b,k: ('malformed synthetic', {}))
        self.assertEqual(send.call_count,6)
        rows = self.rows(child['id'])
        self.assertEqual([r['attempts'] for r in rows[:2]], [3,3])
        self.assertTrue(all(r['attempts']==0 and r['state']=='sent' for r in rows[2:]))
        self.assertEqual(self.rows(self.parent['id']), self.history)
        self.assertEqual(len(list(self.store.db.execute('SELECT 1 FROM approval_batch_attempts WHERE packet_id=?',(child['id'],)))),6)

    def test_scope_and_retention_invalidated_between_dispatches(self):
        for revoke in ('scope','retention'):
            with self.subTest(revoke=revoke):
                # Independent synthetic databases so grants remain single-use.
                other = ContinuationTests(); other.setUp()
                try:
                    other.queue()
                    def send(body,key):
                        if revoke=='scope': other.store.set_chat_allowed(10,False)
                        else: other.store.set_meta('retention_watermark',time.time())
                        other.store.db.commit()
                        return '{"items":[]}', {}
                    with patch.object(approval.glm_api,'send',side_effect=send) as mocked:
                        with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(other.path,'synthetic',2,7,99)
                        mocked.assert_called_once()
                finally: other.doCleanups()

    def test_unknown_parent_batch_never_eligible(self):
        self.store.db.execute("UPDATE approval_batches SET state='unknown' WHERE packet_id=? AND seq=0",(self.parent['id'],)); self.store.db.commit()
        with self.assertRaises(approval.ApprovalError): self.queue()
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM jobs WHERE update_id=2').fetchone())

    def test_reused_child_corruption_fails_closed_and_restart_closes_grant(self):
        child = self.queue()
        self.store.db.execute("UPDATE approval_batches SET items='[{}]' WHERE packet_id=? AND state='sent'",(child['id'],)); self.store.db.commit()
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
            send.assert_not_called()
        from tg_assistant.bot import recover_approval_jobs
        recover_approval_jobs(self.store)
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
            send.assert_not_called()
        with self.assertRaises(approval.ApprovalError): approval.queue_continuation(self.store,self.parent['id'],3,7,99)

    def test_cancellation_during_send_prevents_next_batch_and_report(self):
        child = self.queue()
        def send(body,key):
            self.assertTrue(approval.cancel_direct_job(self.store,2,7,99))
            return '{"items":[]}', {}
        with patch.object(approval.glm_api,'send',side_effect=send) as mocked:
            with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
            mocked.assert_called_once()
        self.assertEqual(self.packet(2)['state'],'cancelled')
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM report_results WHERE report_id=?',(f"manual:{child['id']}",)).fetchone())

    def test_inherited_missing_state_charge_and_items_corruption_fail_before_send(self):
        child = self.queue()
        inherited = self.rows(child['id'])[2]
        mutations = ("DELETE FROM approval_batches WHERE packet_id=? AND seq=2",
                     "UPDATE approval_batches SET state='pending' WHERE packet_id=? AND seq=2",
                     "UPDATE approval_batches SET charged_chars=1 WHERE packet_id=? AND seq=2",
                     "UPDATE approval_batches SET items='[]' WHERE packet_id=? AND seq=2")
        for sql in mutations:
            with self.subTest(sql=sql):
                self.store.db.execute(sql,(child['id'],)); self.store.db.commit()
                with patch.object(approval.glm_api,'send') as send:
                    with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
                    send.assert_not_called()
                self.store.db.execute('DELETE FROM approval_batches WHERE packet_id=? AND seq=2',(child['id'],))
                keys=list(inherited)
                self.store.db.execute('INSERT INTO approval_batches('+','.join(keys)+') VALUES('+','.join('?' for _ in keys)+')',tuple(inherited[k] for k in keys))
                self.store.db.execute("UPDATE jobs SET status='queued' WHERE update_id=2")
                self.store.db.execute("UPDATE approval_packets SET state='pending' WHERE id=?",(child['id'],)); self.store.db.commit()

    def test_scrubbed_unrelated_packet_does_not_break_queue(self):
        self.store.db.execute("INSERT INTO approval_packets(update_id,owner_id,bot_id,token,hash,body,revision,sources,created,state,authorization_mode) VALUES(99,7,99,'','','','','[]',0,'expired','direct')")
        self.store.db.commit()
        self.assertEqual(self.queue()['state'],'pending')

    def test_corrective_grant_sends_only_failed_system_overrides_and_saves_nonempty_report(self):
        from tg_assistant.summary_continuation import dispatch_request
        original=json.loads(self.parent['body'])
        child=self.queue(max_attempts=1,correction_policy='exact_evidence_v1')
        manifest=json.loads(child['body']); grant=manifest['continuation']
        self.assertEqual(manifest['requests'],original['requests'])
        self.assertEqual(set(grant['corrected_request_hashes']),{'0','1'})
        actuals=[dispatch_request(manifest,seq) for seq in grant['sequences']]
        self.assertEqual(grant['max_serialized_chars'],sum(map(len,actuals)))
        for seq,actual in zip(grant['sequences'],actuals):
            self.assertEqual(grant['corrected_request_hashes'][str(seq)],approval._hash(actual))
            old=json.loads(original['requests'][seq]); new=json.loads(actual)
            new['messages'][0]['content']=old['messages'][0]['content']
            self.assertEqual(new,old)
        def send(body,key):
            request=json.loads(body); fragments=json.loads(request['messages'][1]['content'])['fragments']
            item={'category':'vacancy','title':'Corrected qualifying finding','detail':'Synthetic concrete finding',
                  'source_ids':[fragments[0]['source_id']],
                  'opportunity':{'decision':'clarify','reason':'Synthetic unknown company',
                    'evidence':{'source_id':fragments[0]['source_id'],'company':'','position':'',
                                'offer':fragments[0]['text'][:40],'stages':'','application':'','agency':''}}}
            return json.dumps({'items':[item]}),{}
        (answer,_),mocked=self.execute(send)
        self.assertEqual([call.args[0] for call in mocked.call_args_list],[r.encode() for r in actuals])
        self.assertIn('проанализировано 101 из 101',answer)
        rows=self.rows(child['id'])
        self.assertEqual([rows[seq]['charged_chars'] for seq in (0,1)],list(map(len,actuals)))
        self.assertTrue(all(rows[seq]['items']==self.history[seq]['items'] for seq in range(2,len(rows))))
        payload=json.loads(self.store.db.execute('SELECT payload FROM report_results WHERE report_id=?',(f"manual:{child['id']}",)).fetchone()[0])
        self.assertEqual(len(payload['sources']),101)
        self.assertTrue(any(item['title']=='Corrected qualifying finding' for item in payload['items']))
        self.assertEqual(self.packet(1),self.parent)
        self.assertEqual(self.rows(self.parent['id']),self.history)

    def test_corrected_unknown_oversize_and_nonparse_failures_reject_queue(self):
        with self.assertRaises(approval.ApprovalError): self.queue(correction_policy='unknown')
        with patch.object(topic_summary,'BATCH_CHARS',100):
            with self.assertRaises(approval.ApprovalError): self.queue(correction_policy='exact_evidence_v1')
        self.store.db.execute("UPDATE approval_batches SET failure_code='transport' WHERE packet_id=? AND seq=0",(self.parent['id'],)); self.store.db.commit()
        with self.assertRaises(approval.ApprovalError): self.queue(correction_policy='exact_evidence_v1')
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM jobs WHERE update_id=2').fetchone())

    def test_corrected_hash_budget_policy_tampering_rejects_even_rehashed_packet(self):
        child=self.queue(max_attempts=1,correction_policy='exact_evidence_v1')
        saved=json.loads(child['body'])
        for field in ('hash','budget','policy'):
            with self.subTest(field=field):
                manifest=json.loads(child['body']); grant=manifest['continuation']
                if field=='hash': grant['corrected_request_hashes']['0']='corrupted'
                elif field=='budget': grant['max_serialized_chars']+=1
                else: grant['correction_policy']='unknown'
                body=approval._json(manifest)
                self.store.db.execute('UPDATE approval_packets SET body=?,hash=? WHERE id=?',(body,approval._hash(body),child['id']))
                packet=self.packet(2)
                self.store.db.execute('UPDATE approval_packets SET integrity=? WHERE id=?',(approval._integrity(packet),child['id'])); self.store.db.commit()
                with patch.object(approval.glm_api,'send') as send:
                    with self.assertRaises(approval.ApprovalError): approval.execute_direct_topic(self.path,'synthetic',2,7,99)
                    send.assert_not_called()
                self.store.db.execute("UPDATE jobs SET status='queued' WHERE update_id=2")
                self.store.db.execute("UPDATE approval_packets SET state='pending' WHERE id=?",(child['id'],)); self.store.db.commit()

    def test_corrected_partial_child_chain_keeps_ancestors_and_reuses_new_success(self):
        first=self.queue(max_attempts=1,correction_policy='exact_evidence_v1')
        sent=[]
        def send(body,key):
            sent.append(body)
            return ('{"items":[]}' if len(sent)==1 else 'synthetic invalid'),{}
        self.execute(send)
        first_saved=self.packet(2); first_rows=self.rows(first['id'])
        self.store.db.execute("UPDATE jobs SET status='done' WHERE update_id=2"); self.store.db.commit()
        second=approval.queue_continuation(self.store,first['id'],3,7,99,max_attempts=1,correction_policy='exact_evidence_v1')
        grant=json.loads(second['body'])['continuation']
        self.assertEqual(grant['sequences'],[1]); self.assertEqual(set(grant['corrected_request_hashes']),{'1'})
        with patch.object(approval.glm_api,'send',return_value=('{"items":[{"category":"useful","title":"Final finding","detail":"Synthetic detail","source_ids":["10:40"]}]}',{})) as mocked:
            # Bind a valid source from this exact failed fragment rather than guessing a range.
            fragments=json.loads(json.loads(json.loads(second['body'])['requests'][1])['messages'][1]['content'])['fragments']
            mocked.return_value=(json.dumps({'items':[{'category':'useful','title':'Final finding','detail':'Synthetic detail','source_ids':[fragments[0]['source_id']]}]}),{})
            answer,_=approval.execute_direct_topic(self.path,'synthetic',3,7,99)
            mocked.assert_called_once()
        self.assertIn('101 из 101',answer)
        self.assertEqual(self.packet(2),first_saved); self.assertEqual(self.rows(first['id']),first_rows)
        self.assertEqual(self.packet(1),self.parent); self.assertEqual(self.rows(self.parent['id']),self.history)

    def test_review_policy_canonical_strict_read_preserves_scope_and_visible_uncertainty(self):
        from tg_assistant import report_results, opportunities
        child=self.queue(max_attempts=1,correction_policy='review_unquoted_evidence_v1')
        grant=json.loads(child['body'])['continuation']
        self.assertEqual(grant['correction_policy'],'review_unquoted_evidence_v1')
        def send(body,key):
            fragments=json.loads(json.loads(body)['messages'][1]['content'])['fragments']
            item={'category':'vacancy','title':'PRIVATE_UNVERIFIED_TITLE','detail':'PRIVATE_UNVERIFIED_DETAIL',
                  'priority':3,'source_ids':[fragments[0]['source_id']],
                  'opportunity':{'decision':'shortlist','reason':'PRIVATE_UNVERIFIED_REASON',
                    'evidence':{'source_id':fragments[0]['source_id'],'company':'PRIVATE_UNVERIFIED_COMPANY','position':'',
                                'offer':fragments[0]['text'][:40],'stages':'PRIVATE_UNVERIFIED_STAGES','application':'','agency':''}}}
            return json.dumps({'items':[item]}),{}
        (answer,_),mocked=self.execute(send)
        self.assertEqual(mocked.call_count,2)
        self.assertIn('проанализировано 101 из 101',answer)
        self.assertNotIn('PRIVATE_UNVERIFIED',answer)
        self.assertNotIn(opportunities.REVIEW_NOTICE,answer)
        self.assertIn('требуют проверки 2',answer)
        rows=self.rows(child['id'])
        for seq in (0,1):
            items=json.loads(rows[seq]['items']); self.assertEqual(len(items),1)
            item=items[0]; self.assertEqual(item['priority'],0)
            self.assertEqual(item['opportunity']['decision'],'clarify')
            self.assertEqual(item['opportunity']['evidence']['company'],'')
            self.assertEqual(item['opportunity']['evidence']['stages'],'')
            self.assertTrue(item['opportunity']['evidence']['offer'])
            canonical=topic_summary.parse(json.dumps({'items':items}),json.loads(child['body'])['requests'][seq])
            self.assertEqual(canonical,items)
            self.assertNotIn('PRIVATE_UNVERIFIED',json.dumps(items))
        diagnostics=[dict(r) for r in self.store.db.execute('SELECT * FROM approval_batch_attempts WHERE packet_id=?',(child['id'],))]
        self.assertEqual([r['unverified_opportunities'] for r in diagnostics],[1,1])
        self.assertTrue(all(json.loads(r['unverified_evidence_fields'])==['company','stages'] for r in diagnostics))
        self.assertNotIn('PRIVATE_UNVERIFIED',str(diagnostics))
        self.assertEqual(self.packet(1),self.parent); self.assertEqual(self.rows(self.parent['id']),self.history)
        for seq in range(2,len(rows)): self.assertEqual(rows[seq]['items'],self.history[seq]['items'])
        report=report_results.get_report(self.store,f"manual:{child['id']}")
        self.assertIsNotNone(report)
        self.assertEqual(report['coverage']['analyzed'],101)
        self.assertEqual(report['coverage']['remaining'],0)
        self.assertTrue(any(opportunities.REVIEW_NOTICE in row['reason'] for row in report['rows']))
        self.assertNotIn('PRIVATE_UNVERIFIED',json.dumps(report))

    def test_review_policy_does_not_recover_invalid_nonquote_fields(self):
        child=self.queue(max_attempts=1,correction_policy='review_unquoted_evidence_v1')
        def send(body,key):
            fragments=json.loads(json.loads(body)['messages'][1]['content'])['fragments']
            return json.dumps({'items':[{'category':'vacancy','title':'Synthetic','detail':'Synthetic',
                'source_ids':[fragments[0]['source_id']],'contacts':['@invented_contact'],
                'opportunity':{'decision':'clarify','reason':'Synthetic','evidence':{
                    'source_id':fragments[0]['source_id'],'company':'unmatched synthetic','position':'','offer':'',
                    'stages':'','application':'','agency':''}}}]}),{}
        (_, _),mocked=self.execute(send)
        self.assertEqual(mocked.call_count,2); self.assertEqual(self.packet(2)['state'],'unknown')
        rows=self.rows(child['id']); self.assertTrue(all(rows[seq]['state']=='failed' for seq in (0,1)))
        for row in self.store.db.execute('SELECT * FROM approval_batch_attempts WHERE packet_id=?',(child['id'],)):
            self.assertEqual(row['unverified_opportunities'],0)
            self.assertEqual(json.loads(row['unverified_evidence_fields']),[])
