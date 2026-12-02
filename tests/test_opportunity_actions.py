"""Synthetic end-to-end report annotations, retention and HTTP permissions."""
import http.client
import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from tg_assistant import (approval, chat_settings, opportunity_actions as actions,
                          panel_server, report_results, retention)
from tg_assistant.store import Store


class OpportunityActionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.store.require_selected_storage(999)
        self.store.chat(-10010, 'Synthetic jobs', 'channel', 'synthetic_jobs', True)
        self.store.set_chat_allowed(-10010, True)
        self.topic = chat_settings.create_topic(self.store, 'Synthetic agency', 'Backend offers')
        chat_settings.set_topic_chats(self.store, self.topic, [-10010])
        retention.ensure_policy(self.store, 72)
        self.now = time.time(); self.next_job = 1
        self.store.save(dict(chat_id=-10010, id=1, date=self.now-60, edit_date=None,
                             sender_id=7, text='Acme Backend Go 2 interviews @synthetic_hr PRIVATE_RAW_TAIL',
                             reply_to=None, media=None, outgoing=0, forwarded=0))
        self.store.db.commit(); approval.ensure_schema(self.store)

    def item(self, title='Backend в Acme'):
        return dict(category='vacancy', title=title, detail='Разработка на Go',
                    source_ids=['-10010:1'], role='backend', priority=2, contacts=['@synthetic_hr'],
                    risk_signals=[], opportunity=dict(decision='clarify', reason='Уточнить оплату.',
                      evidence=dict(source_id='-10010:1', company='Acme', position='Backend', offer='Go',
                                    stages='2 interviews', application='@synthetic_hr', agency='')))

    def report(self, items=None, since=None):
        job = self.next_job; self.next_job += 1
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(?,'Сводка','queued',?)", (job,self.now))
        topic = chat_settings.get_topic(self.store,self.topic)
        self.store.db.execute('''INSERT INTO analysis_job_topics
          (update_id,topic_id,topic_revision,since,until,dispatch_mode,owner_id,bot_id)
          VALUES(?,?,?,?,?,'direct',7,999)''', (job,self.topic,str(topic['revision']),self.now-86400 if since is None else since,self.now))
        self.store.db.commit()
        with patch.object(approval.glm_api,'send',return_value=(json.dumps({'items':items or [self.item()]}),{})):
            approval.execute_direct_topic(self.path,'synthetic-key',job,7,999)
        self.store.db.execute("UPDATE jobs SET status='done' WHERE update_id=?",(job,)); self.store.db.commit()
        packet = self.store.db.execute('SELECT id FROM approval_packets WHERE update_id=?',(job,)).fetchone()[0]
        return report_results.get_report(self.store,f'manual:{packet}')

    def body(self, report, index=0, **changes):
        return dict(report_id=report['report_id'],row_id=report['rows'][index]['row_id'],
                    status='interested',feedback='useful',reason='',expected_revision=0,**changes)

    def view(self, report):
        return actions.annotate(self.store,report_results.get_validated(self.store,report['report_id']))

    def test_annotations_survive_reopen_and_repeat_without_model_wording_identity(self):
        first=self.report(); result=actions.update(self.store,self.body(first))
        self.assertEqual(result['action']['revision'],1)
        second=self.report([self.item('Иной заголовок модели')])
        self.assertEqual(self.view(second)['rows'][0]['action']['status'],'interested')
        reopened=Store(self.path)
        try:
            result=actions.annotate(reopened,report_results.get_validated(reopened,second['report_id']))
            self.assertEqual(result['rows'][0]['action']['feedback'],'useful')
        finally:
            reopened.db.close()
        payload=' '.join(str(tuple(r)) for r in self.store.db.execute('SELECT * FROM opportunity_actions'))
        self.assertNotIn('PRIVATE_RAW_TAIL',payload); self.assertNotIn('Acme',payload)

    def test_status_and_feedback_are_independent_and_conflicts_do_not_overwrite(self):
        report=self.report(); body=self.body(report); actions.update(self.store,body)
        body.update(status='applied',feedback='not_fit',reason='conditions',expected_revision=1)
        actions.update(self.store,body)
        with self.assertRaises(actions.ActionError) as raised:
            actions.update(self.store,body)
        self.assertEqual(raised.exception.status,409)
        row=self.view(report)['rows'][0]['action']
        self.assertEqual((row['status'],row['feedback'],row['reason'],row['revision']),
                         ('applied','not_fit','conditions',2))

    def test_two_ambiguous_offers_in_same_post_do_not_share_status(self):
        report=self.report([self.item('Первое предложение'),self.item('Второе предложение')])
        self.assertEqual(len(report['rows']),2)
        actions.update(self.store,self.body(report))
        self.assertEqual([r['action']['status'] for r in self.view(report)['rows']],['interested','new'])
        repeated=self.report([self.item('Первое предложение'),self.item('Второе предложение')])
        self.assertEqual([r['action']['status'] for r in self.view(repeated)['rows']],['new','new'])

    def test_unrelated_old_source_expiry_keeps_annotation_in_newer_report(self):
        self.store.save(dict(chat_id=-10010,id=2,date=self.now-3600,edit_date=None,sender_id=7,
                             text='Unrelated older discussion',reply_to=None,media=None,outgoing=0,forwarded=0))
        self.store.db.commit()
        first=self.report(); actions.update(self.store,self.body(first))
        second=self.report(since=self.now-600)
        expiry=self.store.db.execute('SELECT expires_at FROM opportunity_actions').fetchone()[0]
        self.assertEqual(expiry,self.now-60+72*3600)
        self.assertGreater(expiry,first['expires_at'])
        # The older report expires along with unrelated source #2. Source #1,
        # the second report, and the owner's annotation must remain available.
        future=first['expires_at']+1
        retention.prune(self.store,now=future,force=True)
        valid=report_results.get_validated(self.store,second['report_id'],now=future)
        self.assertIsNotNone(valid)
        self.assertEqual(actions.annotate(self.store,valid,now=future)['rows'][0]['action']['status'],'interested')
        self.assertEqual(self.store.db.execute('SELECT report_id FROM opportunity_actions').fetchone()[0],second['report_id'])

    def test_source_edit_and_revocation_reject_writes_and_clear_derived_storage(self):
        report=self.report(); actions.update(self.store,self.body(report))
        self.store.db.execute("UPDATE messages SET text=text || ' Changed conditions',edit_date=1 WHERE id=1"); self.store.db.commit()
        with self.assertRaises(actions.ActionError):
            actions.update(self.store,dict(self.body(report),expected_revision=1))
        self.store.set_chat_allowed(-10010,False)
        for table in ('opportunity_actions','report_results'):
            self.assertEqual(self.store.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],0)

    def test_timestamp_only_refresh_keeps_annotation_identity_revision_and_expiry(self):
        report=self.report(); actions.update(self.store,self.body(report))
        key,expiry=self.store.db.execute('SELECT action_key,expires_at FROM opportunity_actions').fetchone()
        row_id=report['rows'][0]['row_id']
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1',(self.now,)); self.store.db.commit()
        refreshed=self.view(report)
        self.assertEqual(refreshed['rows'][0]['row_id'],row_id)
        self.assertEqual(refreshed['rows'][0]['action'],
                         {'status':'interested','feedback':'useful','reason':'','revision':1})
        actions.update(self.store,dict(self.body(report),expected_revision=1,status='applied'))
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1',(self.now+1,)); self.store.db.commit()
        retention.prune(self.store,now=time.time(),force=True)
        self.assertEqual(tuple(self.store.db.execute('SELECT action_key,expires_at,revision FROM opportunity_actions').fetchone()),
                         (key,expiry,2))
        reopened=Store(self.path)
        try:
            valid=report_results.get_validated(reopened,report['report_id'])
            self.assertEqual(actions.annotate(reopened,valid)['rows'][0]['action']['status'],'applied')
        finally: reopened.db.close()
        repeated=self.report([self.item('Новая формулировка той же вакансии')])
        self.assertEqual(self.view(repeated)['rows'][0]['action']['revision'],2)
        self.assertEqual(self.view(repeated)['rows'][0]['action']['status'],'applied')
        self.assertEqual(self.store.db.execute('SELECT expires_at FROM opportunity_actions').fetchone()[0],expiry)

    def test_legacy_report_actions_remain_strict_and_readable_without_policy_marker(self):
        report=self.report()
        record=self.store.db.execute('SELECT payload FROM report_results WHERE report_id=?',(report['report_id'],)).fetchone()
        payload=json.loads(record[0]); payload.pop('source_policy',None)
        sources=report_results.get_validated(self.store,report['report_id'])[2]
        current={(s['chat_id'],s['id']):s for s in sources}
        for saved in payload['sources']:
            saved['version']=report_results.source_version(current[(saved['chat_id'],saved['id'])])
        self.store.db.execute('UPDATE report_results SET payload=?,integrity=? WHERE report_id=?',
                             (report_results._json(payload),report_results._hash(payload),report['report_id']))
        self.store.db.commit()
        # Insert a historical annotation with the old algorithm, without using
        # the new _keys/update implementation to manufacture its identity.
        fields=('chat_id','id','text','date','edit_date','sender_id','sender_name',
                'sender_username','forwarded','forward_chat_id','forum_topic_id','reply_to')
        def legacy_hash(value):
            return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,
                separators=(',',':')).encode()).hexdigest()
        version=legacy_hash({field:sources[0].get(field) for field in fields})
        facts=dict(company='acme',position='backend',offer='go',stages='2 interviews',
                   application='@synthetic_hr',agency='')
        historical_key=legacy_hash([self.topic,'vacancy',facts,[('-10010:1',version)]])
        self.store.db.execute('''INSERT INTO opportunity_actions
            (action_key,report_id,row_id,status,feedback,reason,revision,updated,expires_at,topic_id)
            VALUES(?,?,?,'interested','useful','',1,?,?,?)''',
            (historical_key,report['report_id'],report['rows'][0]['row_id'],self.now,
             report['expires_at'],self.topic))
        self.store.db.commit()
        retention.prune(self.store,now=time.time(),force=True)
        self.assertEqual(self.view(report)['rows'][0]['action']['revision'],1)
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1',(self.now,)); self.store.db.commit()
        self.assertIsNone(report_results.get_validated(self.store,report['report_id']))
        with self.assertRaises(actions.ActionError):
            actions.update(self.store,dict(self.body(report),expected_revision=1))

    def test_expiry_physically_prunes_reports_and_actions_without_extension(self):
        report=self.report(); actions.update(self.store,self.body(report))
        expiry=self.store.db.execute('SELECT expires_at FROM opportunity_actions').fetchone()[0]
        actions.update(self.store,dict(self.body(report),expected_revision=1,status='closed'))
        self.assertEqual(self.store.db.execute('SELECT expires_at FROM opportunity_actions').fetchone()[0],expiry)
        retention.prune(self.store,now=expiry+1,force=True)
        for table in ('opportunity_actions','report_results'):
            self.assertEqual(self.store.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],0)

    def test_idle_cleanup_does_not_rewrite_annotations_or_compact_database(self):
        report=self.report(); actions.update(self.store,self.body(report))
        before=self.store.db.total_changes
        with patch.object(self.store,'_compact_selected_storage') as compact:
            retention.prune(self.store,now=time.time(),force=True)
        compact.assert_not_called()
        # Only retention's two watermark rows are updated on an idle sweep.
        self.assertEqual(self.store.db.total_changes-before,2)

    def test_strict_action_schema_and_unknown_row_are_rejected(self):
        report=self.report(); baseline=self.body(report)
        for changes in ({'status':'send'}, {'feedback':'<script>'}, {'reason':'conditions'},
                        {'expected_revision':True}, {'expected_revision':-1}, {'extra':'raw'},
                        {'row_id':'invented'}):
            with self.subTest(changes=changes), self.assertRaises(actions.ActionError):
                actions.update(self.store,dict(baseline,**changes))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM opportunity_actions').fetchone()[0],0)

    def test_authenticated_http_list_detail_and_origin_protected_actions(self):
        report=self.report(); token='s'*64
        server=panel_server.make_server(self.path,token)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            def request(path,body=None,auth=True,origin=True):
                conn=http.client.HTTPConnection('127.0.0.1',server.server_address[1],timeout=3)
                headers={'Authorization':'Bearer '+token} if auth else {}
                if body is not None:
                    headers['Content-Type']='application/json'
                    if origin: headers['Origin']=server.origin
                try:
                    conn.request('POST' if body is not None else 'GET',path,
                                 body=json.dumps(body) if body is not None else None,headers=headers)
                    response=conn.getresponse()
                    return response.status,json.loads(response.read()),dict(response.getheaders())
                finally: conn.close()
            path='/api/reports?topic_id='+str(self.topic)
            self.assertEqual(request(path,auth=False)[0],401)
            code,data,headers=request(path)
            self.assertEqual(code,200); self.assertEqual(data['reports'][0]['report_id'],report['report_id'])
            self.assertEqual(headers['Cache-Control'],'no-store')
            for malformed in ('/api/reports','/api/reports?topic_id=1&topic_id=2',
                              '/api/report?report_id=x&extra=1','/api/report?report_id=../../private'):
                self.assertEqual(request(malformed)[0],400)
            path='/api/report?report_id='+quote(report['report_id'])
            code,data,_=request(path)
            self.assertEqual(code,200); self.assertEqual(data['rows'][0]['action']['revision'],0)
            self.assertNotIn('PRIVATE_RAW_TAIL',json.dumps(data))
            body=self.body(report)
            self.assertEqual(request('/api/opportunity-action',body,origin=False)[0],400)
            self.assertEqual(request('/api/opportunity-action',body,auth=False)[0],401)
            self.assertEqual(request('/api/opportunity-action',body)[0],200)
            self.assertEqual(request('/api/opportunity-action',body)[0],409)
            self.assertEqual(request(path)[1]['rows'][0]['action']['status'],'interested')
        finally:
            server.shutdown(); thread.join(timeout=3); server.server_close()


if __name__ == '__main__':
    unittest.main()
