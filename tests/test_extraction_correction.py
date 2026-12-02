"""Pure corrective-wire tests: synthetic fragments, no I/O."""
import hashlib
import json
import unittest
from tg_assistant import extraction_correction as correction, topic_summary


class ExtractionCorrectionTests(unittest.TestCase):
    def original(self, *, pretty=False):
        body = topic_summary._body([{'source_id':'10:1','text':'Synthetic exact company\nSynthetic exact role',
                                    'offset':17}], {'prompt':'Synthetic owner criteria'}, 'Synthetic question')
        if pretty: return json.dumps(json.loads(body), ensure_ascii=True, indent=4)
        return body

    def test_only_system_serialized_value_changes_even_with_pretty_escaped_json(self):
        for pretty in (False,True):
            original = self.original(pretty=pretty)
            actual = correction.request(original, 'exact_evidence_v1', max_chars=12000)
            before=json.loads(original); after=json.loads(actual)
            old = before['messages'][0]['content']; new = after['messages'][0]['content']
            self.assertNotEqual(old,new)
            after['messages'][0]['content']=old
            self.assertEqual(before,after)
            old_wire=json.dumps(old,ensure_ascii=pretty)
            new_wire=json.dumps(new,ensure_ascii=False)
            self.assertEqual(original.replace(old_wire,'SYSTEM_VALUE',1),actual.replace(new_wire,'SYSTEM_VALUE',1))
            self.assertEqual(before['messages'][1]['content'],json.loads(actual)['messages'][1]['content'])

    def test_frozen_version_prompt_hash(self):
        system=json.loads(correction.request(self.original(),'exact_evidence_v1',max_chars=12000))['messages'][0]['content']
        self.assertEqual(hashlib.sha256(system.encode()).hexdigest(),
                         'a817e03dde78eb467fb66d6bce3adb9e399186d2ca6b8a913b2c01cfc71fb018')

    def test_unknown_policy_and_oversize_are_rejected(self):
        for policy in ('future_v2','',None):
            with self.assertRaises(ValueError): correction.request(self.original(),policy,max_chars=12000)
        with self.assertRaises(ValueError): correction.request(self.original(),'exact_evidence_v1',max_chars=100)

    def test_strict_evidence_validation_still_rejects_inferred_company(self):
        original=self.original(); request=correction.request(original,'exact_evidence_v1',max_chars=12000)
        item={'category':'vacancy','title':'Synthetic job','detail':'Synthetic finding','source_ids':['10:1'],
              'opportunity':{'decision':'clarify','reason':'Synthetic assessment',
                             'evidence':{'source_id':'10:1','company':'Invented company','position':'',
                                         'offer':'','stages':'','application':'','agency':''}}}
        with self.assertRaises(topic_summary.ParseError) as caught:
            topic_summary.parse(json.dumps({'items':[item]}),request)
        self.assertEqual((caught.exception.diagnostic_code,caught.exception.diagnostic_field),('evidence_quote','company'))
        item['opportunity']['evidence']['company']=''
        parsed=topic_summary.parse(json.dumps({'items':[item]}),request)
        self.assertEqual(parsed[0]['title'],'Synthetic job')
        self.assertEqual(parsed[0]['opportunity']['evidence']['company'],'')

    def test_ambiguous_duplicate_system_content_rejected(self):
        original=self.original()
        original=original.replace('"role":"system",','"role":"system","content":"decoy",',1)
        with self.assertRaises(ValueError): correction.request(original,'exact_evidence_v1',max_chars=12000)

    def test_historical_full_request_fits_without_clipping_user_content(self):
        payload=json.loads(self.original())
        payload['messages'][0]['content']='S'*2682
        payload['messages'][1]['content']='Synthetic exact fragments and offsets retained: '
        original=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
        payload['messages'][1]['content']+='x'*(12000-len(original))
        original=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
        self.assertEqual(len(original),12000)
        actual=correction.request(original,'exact_evidence_v1',max_chars=12000)
        self.assertLessEqual(len(actual),12000)
        before=json.loads(original); after=json.loads(actual)
        self.assertEqual(after['messages'][1],before['messages'][1])
        after['messages'][0]['content']=before['messages'][0]['content']
        self.assertEqual(after,before)
        self.assertEqual(original.replace(json.dumps(before['messages'][0]['content']),'SYSTEM_VALUE',1),
                         actual.replace(json.dumps(correction._EXACT_EVIDENCE_V1_SYSTEM),'SYSTEM_VALUE',1))

    def test_review_policy_reuses_exact_frozen_wire_with_separate_explicit_mode(self):
        from tg_assistant.summary_continuation import evidence_review_mode
        original=self.original()
        exact=correction.request(original,'exact_evidence_v1',max_chars=12000)
        review=correction.request(original,'review_unquoted_evidence_v1',max_chars=12000)
        self.assertEqual(exact,review)
        manifest={'requests':[original], 'continuation':{'sequences':[0], 'correction_policy':'review_unquoted_evidence_v1'}}
        self.assertTrue(evidence_review_mode(manifest,0)); self.assertFalse(evidence_review_mode(manifest,1))
        manifest['continuation']['correction_policy']='exact_evidence_v1'
        self.assertFalse(evidence_review_mode(manifest,0))
        self.assertFalse(evidence_review_mode({'requests':[original]},0))
