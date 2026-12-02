"""Large manual summaries use synthetic sources and mocked transport only."""
import json
import unittest
from unittest.mock import patch
from tg_assistant import approval, topic_summary, glm_api
import test_topic_recovery as recovery


class LargeTopicSummaryTests(unittest.TestCase):
    setUp = recovery.TopicRecoveryTests.setUp
    add = recovery.TopicRecoveryTests.add
    queue = recovery.TopicRecoveryTests.queue
    execute = recovery.TopicRecoveryTests.execute
    packet = recovery.TopicRecoveryTests.packet
    batches = recovery.TopicRecoveryTests.batches
    successful = recovery.TopicRecoveryTests.successful

    def test_large_direct_plan_preserves_all_text_and_reports_safe_counts(self):
        self.add(size=400000); self.queue(); sent=[]; events=[]
        def send(body, key):
            sent.append(body.decode()); return self.successful(body, key)
        with patch.object(approval.glm_api, 'send', side_effect=send):
            answer, _ = approval.execute_direct_topic(self.path, 'synthetic', 1, 7, 99, events.append)
        manifest=json.loads(self.packet()['body']); count=len(sent); size=sum(map(len,sent))
        self.assertGreater(count,24); self.assertGreater(size,300000)
        self.assertEqual(sent,manifest['requests'])
        fragments=[f for body in sent for f in json.loads(json.loads(body)['messages'][1]['content'])['fragments']]
        self.assertEqual(''.join(f['text'] for f in fragments),manifest['sources'][0]['text'])
        self.assertTrue(all(len(body)<=12000 for body in sent))
        self.assertEqual(manifest['limits'],approval._direct_plan_limits(sent))
        self.assertEqual(manifest['recovery']['max_calls'],count+24)
        self.assertEqual(manifest['recovery']['max_serialized_chars'],size+300000)
        self.assertEqual(events[0],{'stage':'summary_plan','batches':count,'messages':1})
        self.assertEqual(len(events),count+1)
        self.assertEqual(events[-1],{'stage':'summary_batch','completed':count,'total':count,'attempts':count,'retries':0})
        self.assertEqual(self.packet()['state'],'sent'); self.assertIn('1 из 1',answer)
        approval.validate_content(self.store,self.packet())

    def test_large_plan_first_pass_precedes_retries_with_three_attempt_bound(self):
        self.add(size=400000); self.queue(); sent=[]; counts={}
        def send(body,key):
            request=body.decode(); sent.append(request); counts[request]=counts.get(request,0)+1
            if request==json.loads(self.packet()['body'])['requests'][0]:
                raise glm_api.GLMError('Synthetic transport',code='transport')
            return self.successful(body,key)
        with patch.object(approval.glm_api,'send',side_effect=send),patch.object(approval.time,'sleep'):
            self.execute()
        requests=json.loads(self.packet()['body'])['requests']
        self.assertEqual(sent,requests+[requests[0],requests[0]])
        self.assertEqual(self.batches()[0]['attempts'],3)
        self.assertTrue(all(row['attempts']==1 for row in self.batches()[1:]))

    def test_hundreds_of_separate_messages_include_final_source_finding(self):
        for ident in range(1,401): self.add(ident,size=1000)
        self.queue(); sent=[]
        def send(body,key):
            request=body.decode(); sent.append(request)
            fragments=json.loads(json.loads(request)['messages'][1]['content'])['fragments']
            items=[]
            if any(f['source_id']=='10:400' for f in fragments):
                items=[{'category':'thought','title':'Последняя синтетическая находка',
                        'detail':'Полезная мысль из последнего сообщения.', 'source_ids':['10:400']}]
            return json.dumps({'items':items}),{}
        with patch.object(approval.glm_api,'send',side_effect=send): answer,_=self.execute()
        self.assertGreater(len(sent),24); self.assertGreater(sum(map(len,sent)),300000)
        self.assertIn('400 из 400',answer)
        self.assertIn('Последняя синтетическая находка',answer)
        self.assertIn('Synthetic author 400',answer)
        manifest=json.loads(self.packet()['body']); actual={}
        for body in sent:
            for fragment in json.loads(json.loads(body)['messages'][1]['content'])['fragments']:
                ref=fragment['source_id']; accumulated=actual.get(ref,'')
                self.assertEqual(fragment['offset'],len(accumulated))
                actual[ref]=accumulated+fragment['text']
        self.assertEqual(actual,{topic_summary.source_id(s):s['text'] for s in manifest['sources']})

    def test_oversize_preview_still_rejects_before_send(self):
        self.add(size=400000)
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError):
                approval.create_packet(self.store,1,'Сводка',99,7,topic_id=self.topic)
            send.assert_not_called()

    def test_recomputed_integrity_does_not_authorize_expanded_policy(self):
        self.add(size=20); self.queue(); prepare=approval._create_packet
        def mutate(*args,**kwargs):
            packet=prepare(*args,**kwargs); manifest=json.loads(packet['body'])
            manifest['recovery']['max_calls']+=1
            packet['body']=approval._json(manifest); packet['hash']=approval._hash(packet['body'])
            packet['integrity']=approval._integrity(packet)
            self.store.db.execute('UPDATE approval_packets SET body=?,hash=?,integrity=? WHERE id=?',
                                  (packet['body'],packet['hash'],packet['integrity'],packet['id']))
            self.store.db.commit(); return packet
        with patch.object(approval,'_create_packet',side_effect=mutate),patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_not_called()

    def test_legacy_completed_direct_manifest_still_validates(self):
        self.add(size=20); self.queue()
        with patch.object(approval.glm_api,'send',side_effect=self.successful): self.execute()
        packet=self.packet(); manifest=json.loads(packet['body'])
        manifest['limits']=dict(topic_summary.LIMITS); manifest['coverage']['limits']=dict(topic_summary.LIMITS)
        manifest['recovery']=dict(approval.RECOVERY)
        packet['body']=approval._json(manifest); packet['coverage']=approval._json(manifest['coverage'])
        packet['hash']=approval._hash(packet['body']); packet['integrity']=approval._integrity(packet)
        approval.validate_content(self.store,packet)
