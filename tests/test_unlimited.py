import json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from tg_assistant import amp_model, credentials
from tg_assistant.store import Store

class Unlimited(unittest.TestCase):
    def setUp(self):
        platform=patch.object(credentials.sys, 'platform', 'linux')
        platform.start();self.addCleanup(platform.stop)

    def test_twenty_reads_and_turns_over_old_context_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);db=base/'db.sqlite';s=Store(db)
            s.chat(123,'Test','user',None,False)
            s.set_chat_allowed(123,True)
            import time
            for i in range(1,21):s.save(dict(chat_id=123,id=i,date=time.time(),edit_date=None,sender_id=123,text='x'*2000,reply_to=None,media=None,outgoing=0))
            s.db.commit();s.db.close()
            binary=base/'fake_amp';binary.write_text('''#!/usr/bin/python3
import os,json,urllib.request,sys
sys.stdin.read()
print(json.dumps({'type':'system','subtype':'init','tools':['list_chats','search_messages','read_messages','collection_status'],'session_id':'T-test'}),flush=True)
for i in range(1,21):
 data=json.dumps({'name':'read_messages','arguments':{'chat_id':123,'message_id':i,'radius':0,'text_limit':2000}}).encode()
 req=urllib.request.Request(os.environ['TG_TOOL_URL'],data=data,headers={'Authorization':'Bearer '+os.environ['TG_TOOL_TOKEN']})
 result=json.load(urllib.request.urlopen(req))
 assert len(result['messages'][0]['text'])==2000,result
 assert 'remaining_tool_calls' not in result
 print(json.dumps({'type':'assistant','message':{'content':[]}}),flush=True)
print(json.dumps({'type':'result','result':'success'}),flush=True)
''');binary.chmod(0o700)
            key=base/'key';key.write_text('test')
            response=SimpleNamespace(status_code=200,json=lambda:{'data':{'status':'active','slug':'tg-assistant','designated_version':{'system_prompt':'test'}}})
            amp_model._routing['at']=0.0
            events=[];run=patch.object(amp_model,'private_run',return_value=json.dumps([{'active':True,'config':{'modelMapping':amp_model.MAPPING}}]))
            with patch.dict(os.environ,{'AMP_KEY_FILE':str(key),'TG_PLUGIN_FILE':str(Path(amp_model.__file__).resolve().parent/'plugins/telegram.js')}),patch.object(amp_model,'BINARY',str(binary)),run as private,patch.object(amp_model.requests,'get',return_value=response) as preset:
                answer,_=amp_model.ask(db,'test','test',999,events.append)
                self.assertEqual(amp_model.ask(db,'test','test',999)[0],'success')
            self.assertEqual(answer,'success')
            # Routing and preset are verified once and reused by the next request.
            self.assertEqual(sum(1 for c in private.call_args_list if c.args[0][0]=='config'),1)
            self.assertEqual(preset.call_count,1)
            self.assertEqual(events[0],{'stage':'prepared','scope':'activity','messages':0,'chats':1,'chars':events[0]['chars']})
            tools=[e for e in events if e['stage']=='tool']
            self.assertEqual(len(tools),20)
            self.assertEqual({(e['name'],e['title'],e['chat_id']) for e in tools},{('read_messages','Test',123)})
            self.assertEqual(events[-1],{'stage':'answer'})
            audit=json.loads((base/'amp/audit.jsonl').read_text().splitlines()[0])
            self.assertEqual(len(audit['calls']),20)
            self.assertEqual(audit['turns'],20)
            self.assertGreater(sum(c['result_chars'] for c in audit['calls']),35000)
