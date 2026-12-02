"""Bounded direct-topic recovery using exclusively synthetic data and mocked I/O."""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant import approval, chat_settings, retention, topic_summary, glm_api
from tg_assistant.store import Store


class TopicRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.store.chat(10, 'Synthetic', 'group', None, False); self.store.set_chat_allowed(10, True)
        self.topic = chat_settings.create_topic(self.store, 'Synthetic recovery', 'Useful facts.')
        chat_settings.set_topic_chats(self.store, self.topic, [10]); self.now = time.time()
        approval.ensure_schema(self.store)

    def add(self, ident=1, size=30000):
        self.store.save(dict(chat_id=10,id=ident,date=self.now-60,edit_date=None,sender_id=ident,
                             text=f'Synthetic {ident} ' + 'x'*size,reply_to=None,media=None,outgoing=0,
                             forwarded=0,sender_name=f'Synthetic author {ident}'))
        self.store.db.commit()

    def queue(self):
        snapshot = chat_settings.topic_snapshot(self.store, self.topic)
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(1,'Сводка','queued',?)", (self.now,))
        self.store.db.execute("""INSERT INTO analysis_job_topics(update_id,topic_id,topic_revision,since,until,dispatch_mode,owner_id,bot_id)
            VALUES(1,?,?,?,?,'direct',7,99)""", (self.topic,str(snapshot['revision']),self.now-86400,self.now))
        self.store.db.commit()

    def execute(self):
        return approval.execute_direct_topic(self.path, 'synthetic', 1, 7, 99)

    def packet(self):
        return dict(self.store.db.execute('SELECT * FROM approval_packets ORDER BY id DESC LIMIT 1').fetchone())

    def batches(self):
        return [dict(r) for r in self.store.db.execute('SELECT * FROM approval_batches ORDER BY seq')]

    def successful(self, body, key):
        return '{"items":[]}', {'total_tokens':11}

    def test_197_sources_third_batch_invalid_once_all_first_pass_then_exact_retry(self):
        for ident in range(1,198): self.add(ident, 250)
        self.queue(); sent = []; counts = {}
        def send(body,key):
            sent.append(body); counts[body] = counts.get(body,0)+1
            packet = self.packet(); manifest = json.loads(packet['body']); seq = manifest['requests'].index(body.decode())
            batch = self.batches()[seq]
            self.assertEqual(batch['state'],'sending'); self.assertEqual(batch['attempts'],counts[body])
            self.assertEqual(batch['charged_chars'],len(body.decode())*counts[body])
            if seq == 2 and counts[body] == 1: return 'synthetic malformed extraction', {'total_tokens':11}
            return self.successful(body,key)
        with patch.object(approval.glm_api,'send',side_effect=send), patch.object(approval.time,'sleep'):
            answer,usage = self.execute()
        packet = self.packet(); manifest = json.loads(packet['body']); requests = [r.encode() for r in manifest['requests']]
        self.assertGreaterEqual(len(requests),3)
        self.assertEqual(sent[:len(requests)],requests); self.assertEqual(sent[len(requests):],[requests[2]])
        self.assertIn('197 из 197',answer); self.assertEqual(usage['total_tokens'],11*len(sent))
        self.assertEqual(packet['state'],'sent'); self.assertEqual(manifest['recovery'],approval._direct_recovery_policy(manifest['requests']))
        execution = json.loads(packet['execution']); self.assertEqual(execution['retries'],1)
        self.assertEqual(execution['failed_batches'],0); self.assertEqual(execution['failure_codes'],[])
        self.assertTrue(all(row['state']=='sent' for row in self.batches()))
        self.assertEqual(sum(row['charged_chars'] for row in self.batches()),sum(len(body.decode()) for body in sent))

    def test_transport_recovered_after_two_rounds_never_resends_successful_batches(self):
        self.add(); self.queue(); sent=[]; counts={}
        def send(body,key):
            sent.append(body); counts[body]=counts.get(body,0)+1
            first=json.loads(self.packet()['body'])['requests'][0].encode()
            if body==first and counts[body]<3: raise glm_api.GLMError('Synthetic transport',code='transport')
            return self.successful(body,key)
        with patch.object(approval.glm_api,'send',side_effect=send),patch.object(approval.time,'sleep') as sleep:
            answer,_=self.execute()
        manifest=json.loads(self.packet()['body']); bodies=[r.encode() for r in manifest['requests']]
        self.assertEqual(sent,bodies+[bodies[0],bodies[0]])
        self.assertEqual(sleep.call_count,3); self.assertIn('1 из 1',answer)
        self.assertEqual([r['attempts'] for r in self.batches()],[3]+[1]*(len(bodies)-1))

    def test_exhausted_retries_do_not_claim_split_source_complete(self):
        self.add(); self.queue(); counts={}
        def send(body,key):
            counts[body]=counts.get(body,0)+1
            first=json.loads(self.packet()['body'])['requests'][0].encode()
            if body==first: raise glm_api.GLMError('Synthetic provider',code='provider_unavailable')
            fragments=json.loads(json.loads(body)['messages'][1]['content'])['fragments']
            return json.dumps({'items':[{'category':'useful','title':'Finding','detail':'Synthetic detail',
                                        'source_ids':[fragments[0]['source_id']]}]}),{}
        with patch.object(approval.glm_api,'send',side_effect=send),patch.object(approval.time,'sleep'):
            answer,_=self.execute()
        self.assertIn('0 из 1',answer); self.assertNotIn('• Finding',answer)
        self.assertEqual(self.batches()[0]['attempts'],3); self.assertEqual(self.batches()[0]['state'],'failed')
        self.assertTrue(all(row['attempts']==1 for row in self.batches()[1:]))
        execution=json.loads(self.packet()['execution']); self.assertEqual(execution['unattempted_batches'],0)
        self.assertEqual(execution['failed_batches'],1); self.assertEqual(self.packet()['state'],'unknown')
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_not_called()

    def test_rate_limit_global_cooldown_before_next_untouched_batch(self):
        self.add(); self.queue(); events=[]; first=[True]
        def send(body,key):
            events.append(('send',body))
            if first[0]: first[0]=False; raise glm_api.GLMError('Synthetic rate limit',code='rate_limit',retry_after=4)
            return self.successful(body,key)
        engine=[]
        def open_store(path):
            store=Store(path); engine.append(store); return store
        def sleep(seconds):
            self.assertFalse(engine[0].db.in_transaction); events.append(('sleep',seconds))
        with patch.object(approval,'Store',side_effect=open_store),patch.object(approval.glm_api,'send',side_effect=send),patch.object(approval.time,'sleep',side_effect=sleep):
            self.execute()
        next_send=next(i for i,e in enumerate(events[1:],1) if e[0]=='send')
        self.assertEqual(sum(e[1] for e in events[1:next_send] if e[0]=='sleep'),4)
        self.assertEqual(self.packet()['state'],'sent')

    def test_cancel_during_global_cooldown_aborts_before_next_dispatch(self):
        self.add(); self.queue()
        def sleep(seconds): self.assertTrue(approval.cancel_direct_job(self.store,1,7,99))
        with patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('Synthetic rate',code='rate_limit',retry_after=30)) as send,patch.object(approval.time,'sleep',side_effect=sleep) as sleeper:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_called_once(); sleeper.assert_called_once()
        self.assertEqual(self.packet()['state'],'cancelled'); self.assertEqual(sum(r['attempts'] for r in self.batches()),1)

    def test_revocation_during_retry_backoff_aborts_before_redispatch(self):
        self.add(size=20); self.queue()
        def sleep(seconds):
            self.store.db.execute('DELETE FROM allowed_chats WHERE chat_id=10'); self.store.db.commit()
        with patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('Synthetic transport',code='transport')) as send,patch.object(approval.time,'sleep',side_effect=sleep):
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_called_once()
        self.assertNotEqual(self.packet()['state'],'sent')

    def test_retention_expiry_during_retry_backoff_aborts(self):
        self.add(size=20); retention.ensure_policy(self.store,72); self.queue()
        def sleep(seconds): self.store.set_meta('retention_watermark',self.now)
        with patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('Synthetic transport',code='transport')) as send,patch.object(approval.time,'sleep',side_effect=sleep):
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_called_once()
        self.assertNotEqual(self.packet()['state'],'sent')

    def test_fatal_auth_stops_entire_run_and_persists_only_safe_code(self):
        self.add(); self.queue()
        with patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('SYNTHETIC_PRIVATE_ERROR_DETAIL',code='auth')) as send,patch.object(approval.time,'sleep') as sleep:
            answer,_=self.execute(); send.assert_called_once(); sleep.assert_not_called()
        execution=json.loads(self.packet()['execution']); self.assertEqual(execution['stop_reason'],'fatal')
        self.assertEqual(execution['failure_codes'],['auth']); self.assertGreater(execution['unattempted_batches'],0)
        self.assertNotIn('SYNTHETIC_PRIVATE_ERROR_DETAIL',answer+self.packet()['execution']+str(self.batches()))

    def test_nonretryable_model_error_continues_untouched_but_never_retries(self):
        self.add(); self.queue(); called=[]
        def send(body,key):
            called.append(body)
            if len(called)==1: raise glm_api.GLMError('Synthetic tools',code='tools')
            return self.successful(body,key)
        with patch.object(approval.glm_api,'send',side_effect=send),patch.object(approval.time,'sleep') as sleep:
            self.execute(); sleep.assert_not_called()
        self.assertEqual(len(called),len(json.loads(self.packet()['body'])['requests']))
        self.assertTrue(all(r['attempts']==1 for r in self.batches()))
        self.assertEqual(json.loads(self.packet()['execution'])['failure_codes'],['tools'])

    def test_programming_and_database_errors_are_not_classified_by_arbitrary_attributes(self):
        self.add(); self.queue()
        error=RuntimeError('SYNTHETIC_PRIVATE_DETAIL'); error.code='transport'; error.retryable=True
        with patch.object(approval.glm_api,'send',side_effect=error) as send,patch.object(approval.time,'sleep') as sleep:
            answer,_=self.execute(); send.assert_called_once(); sleep.assert_not_called()
        self.assertEqual(json.loads(self.packet()['execution'])['stop_reason'],'internal')
        self.assertEqual(json.loads(self.packet()['execution'])['failure_codes'],['internal'])
        self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL',answer+self.packet()['execution'])

    def test_call_budget_adds_only_24_retry_attempts_to_full_first_pass(self):
        self.add(size=400000); self.queue()
        with patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('Synthetic transport',code='transport')) as send,patch.object(approval.time,'sleep'):
            self.execute(); count=len(json.loads(self.packet()['body'])['requests']); self.assertEqual(send.call_count,count+24)
        rows=self.batches(); self.assertEqual(sum(r['attempts'] for r in rows),count+24)
        policy=json.loads(self.packet()['body'])['recovery']
        self.assertLessEqual(sum(r['charged_chars'] for r in rows),policy['max_serialized_chars'])
        self.assertTrue(all(1<=r['attempts']<=3 for r in rows)); self.assertEqual(json.loads(self.packet()['execution'])['stop_reason'],'budget')

    def test_character_budget_reserves_every_attempt_before_dispatch(self):
        # Larger synthetic request bounds isolate the character guard from the
        # production retry-pool combination of 24 calls * 12000 chars.
        self.add(size=200000); self.queue()
        with patch.object(topic_summary,'BATCH_CHARS',20000),patch.dict(topic_summary.LIMITS,{'max_request_chars':20000}),patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('Synthetic transport',code='transport')) as send,patch.object(approval.time,'sleep'):
            self.execute()
        rows=self.batches(); manifest=json.loads(self.packet()['body'])
        policy=manifest['recovery']
        self.assertLess(send.call_count,policy['max_calls']); self.assertLessEqual(sum(r['charged_chars'] for r in rows),policy['max_serialized_chars'])
        self.assertGreater(sum(r['charged_chars'] for r in rows)+len(manifest['requests'][0]),policy['max_serialized_chars'])
        self.assertEqual(json.loads(self.packet()['execution'])['stop_reason'],'budget')

    def test_preview_failure_still_stops_first_batch_without_recovery(self):
        self.add()
        packet=approval.create_packet(self.store,1,'Сводка',99,7,topic_id=self.topic)
        approval.mark_preview_delivered(self.store,packet['id'])
        self.assertNotIn('recovery',json.loads(packet['body']))
        with patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('Synthetic transport',code='transport')) as send,patch.object(approval.time,'sleep') as sleep:
            answer,_=approval.execute_approved(self.path,'synthetic',packet['id'],packet['token'],7,99)
            send.assert_called_once(); sleep.assert_not_called()
        self.assertIn('0 из 1',answer)

    def test_restart_recovery_does_not_resume_failed_direct_attempts(self):
        self.add(size=20); self.queue()
        with patch.object(approval.glm_api,'send',side_effect=glm_api.GLMError('Synthetic auth',code='auth')):
            self.execute()
        approval.recover_packets(self.store)
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_not_called()

    def test_database_error_at_dispatch_is_internal_and_not_retried(self):
        self.add(); self.queue()
        with patch.object(approval.glm_api,'send',side_effect=sqlite3.OperationalError('SYNTHETIC_DATABASE_DETAIL')) as send,patch.object(approval.time,'sleep') as sleep:
            answer,_=self.execute(); send.assert_called_once(); sleep.assert_not_called()
        self.assertEqual(json.loads(self.packet()['execution'])['stop_reason'],'internal')
        self.assertEqual(json.loads(self.packet()['execution'])['failure_codes'],['internal'])
        self.assertNotIn('SYNTHETIC_DATABASE_DETAIL',answer+self.packet()['execution'])

    def test_recovery_policy_is_immutable_and_cannot_expand_after_preparation(self):
        self.add(size=20); self.queue(); prepare=approval._create_packet
        def mutate(*args,**kwargs):
            packet=prepare(*args,**kwargs); manifest=json.loads(packet['body'])
            manifest['recovery']['max_calls']+=1
            self.store.db.execute('UPDATE approval_packets SET body=? WHERE id=?',(approval._json(manifest),packet['id']))
            self.store.db.commit(); return packet
        with patch.object(approval,'_create_packet',side_effect=mutate),patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_not_called()

    def test_failed_parse_tokens_accumulate_without_exposing_bad_response(self):
        self.add(size=20); self.queue(); calls=[0]
        def send(body,key):
            calls[0]+=1
            if calls[0]==1: return 'SYNTHETIC_BAD_PRIVATE_RESPONSE',{'total_tokens':5}
            return '{"items":[]}',{'total_tokens':7}
        with patch.object(approval.glm_api,'send',side_effect=send),patch.object(approval.time,'sleep'):
            answer,usage=self.execute()
        self.assertEqual(usage['total_tokens'],12); self.assertEqual(self.packet()['state'],'sent')
        self.assertNotIn('SYNTHETIC_BAD_PRIVATE_RESPONSE',answer+str(self.batches()))
