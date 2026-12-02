"""Panel HTTP security and metadata API on a synthetic local archive."""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant import chat_settings,digests,panel_server
from tg_assistant.store import Store


class PanelServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'synthetic.sqlite3'; self.store=Store(self.path); self.addCleanup(self.store.db.close)
        for id,title,username in ((1,'Alpha','alpha_chat'),(2,'Duplicate',None),(3,'Duplicate',None),(4,'Beta','beta_chat'),(999,'Bot',None),(777000,'System',None)):
            self.store.chat(id,title,'group',username,False)
        self.store.set_allowed_chats([1,2]); self.store.require_selected_storage(999)
        self.topic=chat_settings.list_topics(self.store)[0]['id']; chat_settings.set_topic_chats(self.store,self.topic,[1])
        self.store.db.execute("UPDATE chats SET error='SYNTHETIC_PRIVATE_ERROR'"); self.store.db.commit()
        self.token='synthetic_token_for_panel_123456789'
        self.server=panel_server.make_server(self.path,self.token)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(timeout=3)

    def request(self,path='/api/state',method='GET',body=None,headers=None,raw=None):
        opts={'Host':self.server.host,'Authorization':'Bearer '+self.token}
        if method=='POST': opts.update(Origin=self.server.origin,**{'Content-Type':'application/json'})
        if headers is not None:
            for key,value in headers.items():
                if value is None: opts.pop(key,None)
                else: opts[key]=value
        conn=http.client.HTTPConnection(*self.server.server_address,timeout=5)
        try:
            data=raw if raw is not None else json.dumps(body).encode() if body is not None else None
            conn.request(method,path,body=data,headers=opts)
            response=conn.getresponse(); content=response.read()
            try: result=json.loads(content)
            except ValueError: result=content.decode()
            return response.status,result,dict(response.getheaders())
        finally: conn.close()

    def draft(self,**changes):
        state=self.request()[1]
        draft=dict(topic_id=self.topic,chat_ids=[1,4],auto_chat_ids=[1,4],
                   expected_revision=state['revision'],expected_access_revision=state['access_revision'])
        draft.update(changes); return draft

    def test_metadata_only_state_and_authenticated_health_without_store(self):
        status,state,headers=self.request(); self.assertEqual(status,200)
        self.assertEqual({c['id'] for c in state['chats']},{1,2,3,4}); self.assertNotIn('SYNTHETIC_PRIVATE_ERROR',json.dumps(state))
        self.assertEqual(state['schedule'],{'state':'off','hour':21,'timezone':'Europe/Moscow'})
        with patch.object(panel_server,'Store',side_effect=AssertionError('health must not open db')):
            self.assertEqual(self.request('/api/health')[1],{'ok':True,'app':'telegram-reader-panel','version':1})
        self.assertEqual(headers['Cache-Control'],'no-store'); self.assertIn("frame-ancestors 'none'",headers['Content-Security-Policy'])

    def test_api_auth_host_origin_and_json_csrf_boundaries(self):
        for headers,expected in (({'Authorization':None},401),({'Authorization':'Bearer wrong'},401),({'Host':'evil.example'},400),({'Origin':'https://evil.example'},400)):
            self.assertEqual(self.request(headers=headers)[0],expected)
        for headers in ({'Origin':None},{'Origin':'https://evil.example'},{'Content-Type':'text/plain'},{'Content-Type':'application/json; charset=utf-8'}):
            self.assertEqual(self.request('/api/review','POST',self.draft(),headers=headers)[0],400)
        self.assertEqual(self.request('/api/review','POST',raw=b'{not json')[0],400)
        self.assertEqual(self.request('/api/review','POST',raw=b'x'*(panel_server.MAX_BODY+1))[0],400)

    def test_review_is_immutable_one_use_and_apply_does_not_revoke_storage(self):
        draft=self.draft(); status,review,_=self.request('/api/review','POST',draft)
        self.assertEqual(status,200); self.assertEqual([c['id'] for c in review['new_storage']],[4])
        self.assertEqual(self.store.allowed_chats(),(1,2))
        self.assertEqual(self.request('/api/apply','POST',{'review_token':review['review_token'],'chat_ids':[]})[0],400)
        status,state,_=self.request('/api/apply','POST',{'review_token':review['review_token']})
        self.assertEqual(status,200); self.assertEqual(self.store.allowed_chats(),(1,2,4))
        self.assertEqual(next(t for t in state['topics'] if t['id']==self.topic)['chat_ids'],[1,4])
        self.assertEqual(self.request('/api/apply','POST',{'review_token':review['review_token']})[0],409)

    def test_two_tab_stale_review_metadata_change_and_expiry(self):
        first=self.request('/api/review','POST',self.draft())[1]
        second=self.request('/api/review','POST',self.draft())[1]
        self.assertEqual(self.request('/api/apply','POST',{'review_token':first['review_token']})[0],200)
        self.assertEqual(self.request('/api/apply','POST',{'review_token':second['review_token']})[0],409)
        reviewed=self.request('/api/review','POST',self.draft(chat_ids=[1,3],auto_chat_ids=[]))[1]
        self.store.chat(3,'Renamed','group',None,False)
        self.assertEqual(self.request('/api/apply','POST',{'review_token':reviewed['review_token']})[0],409)
        reviewed=self.request('/api/review','POST',self.draft())[1]
        expires,draft=self.server.reviews[reviewed['review_token']]
        self.server.reviews[reviewed['review_token']]=(0,draft)
        self.assertEqual(self.request('/api/apply','POST',{'review_token':reviewed['review_token']})[0],409)

    def test_resolution_is_local_unambiguous_and_private_links_unresolved(self):
        with patch('requests.Session',side_effect=AssertionError('no network')):
            status,resolved,_=self.request('/api/resolve','POST',{'text':'@alpha_chat\nhttps://t.me/beta_chat\nDuplicate\nhttps://t.me/+private_invite\n1\n777000'})
        self.assertEqual(status,200); results=resolved['results']
        self.assertTrue(results[0]['exact']); self.assertEqual(results[1]['matches'][0]['id'],4)
        self.assertFalse(results[2]['exact']); self.assertEqual(len(results[2]['matches']),2)
        self.assertEqual(results[3]['matches'],[]); self.assertTrue(results[4]['exact']); self.assertEqual(results[5]['matches'],[])
        self.assertEqual(self.request('/api/resolve','POST',{'text':'\n'.join(['Alpha']*101)})[0],400)
        self.assertEqual(self.request('/api/search?q=https%3A%2F%2Ft.me%2Falpha_chat')[1]['ids'],[1])

    def test_invalid_boolean_ids_busy_and_topics_revision(self):
        self.assertEqual(self.request('/api/review','POST',self.draft(chat_ids=[True]))[0],400)
        self.assertEqual(self.request('/api/review','POST',self.draft(chat_ids=[999]))[0],400)
        state=self.request()[1]
        self.assertEqual(self.request('/api/topics','POST',dict(name='New topic',prompt='New prompt',expected_revision=state['revision']))[0],200)
        self.assertEqual(self.request('/api/topics','POST',dict(name='Stale',prompt='Prompt',expected_revision=state['revision']))[0],409)
        self.store.db.execute("INSERT INTO jobs(update_id,question,status) VALUES(10,'Synthetic','running')"); self.store.db.commit()
        self.assertTrue(self.request()[1]['busy'])
        self.assertEqual(self.request('/api/review','POST',self.draft())[0],409)

    def test_no_message_queries_or_private_chat_error_columns(self):
        statements=[]
        def tracked(path):
            store=Store(path); store.db.set_trace_callback(statements.append); return store
        with patch.object(panel_server,'Store',side_effect=tracked):
            self.request(); self.request('/api/search?q=Alpha'); self.request('/api/resolve','POST',{'text':'Alpha'})
            self.request('/api/review','POST',self.draft())
        queries=[sql.casefold() for sql in statements if sql.lstrip().casefold().startswith('select')]
        self.assertFalse(any('from messages' in sql or 'from transcripts' in sql or 'select * from chats' in sql for sql in queries))
        self.assertFalse(any('select error' in sql for sql in queries))

    def test_static_traversal_unknown_routes_and_close_without_store(self):
        for path in ('/../chat_settings.py','/%2e%2e/chat_settings.py','/panel.js/../store.py','/unknown'):
            self.assertEqual(self.request(path)[0],404)
        with patch.object(panel_server,'Store',side_effect=AssertionError('close must not open db')):
            self.assertEqual(self.request('/api/close','POST',{})[1],{'ok':True})
        self.thread.join(timeout=3); self.assertFalse(self.thread.is_alive())

    def test_uninitialized_database_is_not_created_or_migrated(self):
        missing=Path(self.tmp.name)/'missing.sqlite3'
        with self.assertRaises(panel_server.PanelError): panel_server.make_server(missing,self.token)
        self.assertFalse(missing.exists())
        uninit=Path(self.tmp.name)/'uninitialized.sqlite3'; store=Store(uninit); store.db.close()
        with self.assertRaises(panel_server.PanelError): panel_server.make_server(uninit,self.token)

    def test_schedule_grant_pauses_naturally_and_no_cloud_activation_occurs(self):
        chat_settings.set_auto_chats(self.store,[1]); digests.ensure_schema(self.store)
        topic=dict(chat_settings.get_topic(self.store,self.topic),chat_ids=[1])
        grant=dict(topics=[topic],work_chats=[1],access_revision=self.store.access_revision(),
                   settings_revision=chat_settings.revision(self.store),timezone=self.server.timezone,hour=21,
                   endpoint=chat_settings.ENDPOINT,model=chat_settings.MODEL,max_calls=digests.MAX_CALLS,
                   max_input_chars=digests.MAX_INPUT_CHARS,max_output_tokens=digests.MAX_OUTPUT_TOKENS,
                   period='previous_24_hours',first_period='previous_24_hours',schema=1)
        self.store.db.execute('UPDATE digest_config SET enabled=1,grant_json=? WHERE id=1',(json.dumps(grant),)); self.store.db.commit()
        self.assertEqual(self.request()[1]['schedule']['state'],'active')
        with patch('tg_assistant.glm_api.send',side_effect=AssertionError('no analysis')),patch.object(digests,'activate',side_effect=AssertionError('no activation')):
            review=self.request('/api/review','POST',self.draft())[1]
            self.assertTrue(review['schedule_will_pause'])
            status,state,_=self.request('/api/apply','POST',{'review_token':review['review_token']})
        self.assertEqual(status,200); self.assertEqual(state['schedule']['state'],'needs_confirmation')
        self.assertEqual(self.store.db.execute('SELECT grant_json FROM digest_config WHERE id=1').fetchone()[0],json.dumps(grant))

    def test_static_named_assets_have_security_headers_and_symlinks_are_not_served(self):
        assets=Path(self.tmp.name)/'panel_static'; assets.mkdir()
        (assets/'index.html').write_text('<!doctype html><script src="/panel.js"></script>')
        (assets/'panel.js').write_text('/* synthetic */')
        (assets/'panel.css').symlink_to(Path(self.tmp.name)/'private.css')
        (Path(self.tmp.name)/'private.css').write_text('SYNTHETIC_PRIVATE_ASSET')
        with patch.object(panel_server,'Path',return_value=Path(self.tmp.name)/'server.py'):
            status,page,headers=self.request('/',headers={'Authorization':None})
            self.assertEqual(status,200); self.assertIn('Content-Security-Policy',headers)
            self.assertEqual(self.request('/panel.js')[0],200)
            status,error,_=self.request('/panel.css'); self.assertEqual(status,404)
            self.assertNotIn('SYNTHETIC_PRIVATE_ASSET',str(error))

    def test_invalid_topic_fields_are_invalid_not_stale(self):
        state=self.request()[1]
        self.assertEqual(self.request('/api/topics','POST',dict(name='',prompt='Prompt',expected_revision=state['revision']))[0],400)
        self.assertEqual(self.request('/api/topics','POST',dict(name='Name',prompt=False,expected_revision=state['revision']))[0],400)
        status,new,_=self.request('/api/topics/'+str(self.topic),'POST',dict(name='Renamed topic',prompt='New prompt',expected_revision=state['revision']))
        self.assertEqual(status,200); self.assertEqual(next(t for t in new['topics'] if t['id']==self.topic)['name'],'Renamed topic')
