import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant.store import Store
from tg_assistant.evidence import deduplicate,remember
from tg_assistant.prefetch import prefetch
from tg_assistant.bot import authorized
from tg_assistant.model import ask, PRESET

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'db';self.s=Store(self.path)
        self.s.chat(1,'Личный','private','alice',False)
        self.s.chat(-100123,'Работа','group',None,True)
        self.s.set_chat_allowed(1,True);self.s.set_chat_allowed(-100123,True)
    def tearDown(self):self.s.db.close();self.tmp.cleanup()
    def msg(self,id=1,chat=1,text='МЕРЧАНТ сегодня',edited=None):
        return dict(chat_id=chat,id=id,date=time.time(),edit_date=edited,sender_id=7,text=text,reply_to=None,media=None,outgoing=0)
    def test_upsert_and_old_edit(self):
        m=self.msg(edited=time.time()+100);self.s.save(m)
        self.s.save(self.msg(text='старое'));self.s.db.commit()
        self.assertEqual(self.s.tools('read_messages',{'chat_id':1})['messages'][0]['text'],m['text'])
        self.assertEqual(self.s.status()['messages'],1)
    def test_delete_not_resurrected(self):
        self.s.delete(1,[9]);self.s.save(self.msg(id=9));self.s.db.commit()
        self.assertEqual(self.s.status()['messages'],0)
    def test_delete_ambiguous_nonchannel_only(self):
        self.s.save(self.msg());self.s.save(self.msg(chat=-100123));self.s.db.commit();self.s.delete(None,[1])
        self.assertEqual(self.s.status()['messages'],1)
    def test_russian_search_and_private_links(self):
        self.s.save(self.msg());self.s.save(self.msg(chat=-100123));self.s.db.commit()
        result=self.s.tools('search_messages',{'query':'мерчант'})
        self.assertEqual(result['total_matches'],2)
        self.assertEqual({r['link'] for r in result['messages']},{None,'https://t.me/c/123/1'})
        self.assertEqual(self.s.tools('list_chats',{'query':'работа'})['total_chats'],1)
    def test_limits_exclusions_and_no_cursor_from_live(self):
        self.s.save(self.msg());self.s.db.commit()
        self.assertEqual(self.s.tools('read_messages',{'chat_id':1},excluded=(1,))['total_matches'],0)
        self.assertEqual(self.s.db.execute('SELECT cursor FROM chats WHERE id=1').fetchone()[0],0)
        self.assertEqual(self.s.tools('list_chats',{'limit':999})['limit'],300)
        with self.assertRaises(ValueError):self.s.tools('send_message',{})
    def test_compact_search_and_full_text_paging(self):
        self.s.save(self.msg(text='x'*2000+' МЕРЧАНТ '+'y'*2000));self.s.db.commit()
        r=self.s.tools('search_messages',{'query':'мерчант'})['messages'][0]
        self.assertIn('МЕРЧАНТ',r['text']);self.assertLessEqual(len(r['text']),500)
        self.assertTrue(r['text_truncated'])
        exact=self.s.tools('read_messages',{'chat_id':1,'message_id':1,'radius':0,'text_offset':1800,'text_limit':1000})
        self.assertEqual(exact['total_matches'],1);self.assertIn('МЕРЧАНТ',exact['messages'][0]['text'])
    def test_compact_pagination(self):
        for i in range(25):self.s.save(self.msg(id=i+1))
        self.s.db.commit()
        r=self.s.tools('search_messages',{'query':'мерчант'})
        self.assertEqual(r['returned'],10);self.assertEqual(r['next_offset'],10);self.assertEqual(r['total_matches'],25)
    def test_index_live_insert_edit_delete(self):
        self.s.save(self.msg(text='старый термин'));self.s.db.commit()
        self.assertEqual(self.s.tools('search_messages',{'query':'старый'})['total_matches'],1)
        self.s.save(self.msg(text='новый термин',edited=time.time()+10));self.s.db.commit()
        self.assertEqual(self.s.tools('search_messages',{'query':'старый'})['total_matches'],0)
        self.assertEqual(self.s.tools('search_messages',{'query':'новый'})['total_matches'],1)
        self.s.delete(1,[1]);self.assertEqual(self.s.tools('search_messages',{'query':'новый'})['total_matches'],0)
    def test_overlap_and_new_revision(self):
        seen={};base={'chat_id':1,'id':1,'source_version':1,'text_offset':0,'text':'abcdef'}
        remember({'messages':[base]},seen)
        overlap=base|{'text_offset':2,'text':'cde'}
        self.assertTrue(deduplicate({'messages':[overlap]},seen)['messages'][0]['already_provided'])
        longer=base|{'text':'abcdefgh'}
        self.assertEqual(deduplicate({'messages':[longer]},seen)['messages'][0]['text'],'abcdefgh')
        edited=overlap|{'source_version':2}
        self.assertEqual(deduplicate({'messages':[edited]},seen)['messages'][0]['text'],'cde')
    def test_general_prefetch_and_unknown_scope(self):
        self.s.save(self.msg(text='проверка провайдера'));self.s.db.commit()
        r=prefetch(self.s,'Найди последние 3 сообщения с упоминанием провайдера за последние 7 дней.',999)
        self.assertEqual(r['retrieval_query'],'провайдер');self.assertEqual(r['total_matches'],1)
        self.assertIsNone(prefetch(self.s,'Что сегодня требует моего внимания?',999))
    def test_login_codes_not_stored(self):
        self.s.save(self.msg(chat=777000));self.s.db.commit();self.assertEqual(self.s.status()['messages'],0)
    def test_owner_only(self):
        self.assertTrue(authorized({'chat':{'type':'private','id':7},'from':{'id':7}},7))
        self.assertFalse(authorized({'chat':{'type':'group','id':7},'from':{'id':7}},7))
        self.assertFalse(authorized({'chat':{'type':'private','id':8},'from':{'id':8}},7))
    def test_model_preset_and_tools(self):
        sent=[]
        class Response:
            status_code=200
            def __init__(self,data):self.data=data
            def json(self):return self.data
        def post(url,**kwargs):
            sent.append(kwargs['json'])
            if len(sent)==1:return Response({'choices':[{'message':{'role':'assistant','content':None,'tool_calls':[{'id':'1','type':'function','function':{'name':'list_chats','arguments':'{}'}}]}}]})
            return Response({'choices':[{'message':{'role':'assistant','content':'Готово'},'finish_reason':'stop'}]})
        with patch('tg_assistant.model.requests.post',post):
            answer,_=ask(self.path,'fake','Что нового?',999)
        self.assertEqual(answer,'Готово');self.assertEqual(sent[0]['model'],PRESET)
        self.assertFalse(any(m['role']=='system' for m in sent[0]['messages']))
        self.assertEqual(sent[1]['messages'][-1]['role'],'tool')
        self.assertEqual(json.loads(sent[1]['messages'][-1]['content'])['total_chats'],2)

if __name__=='__main__':unittest.main()

class PageTests(unittest.TestCase):
    def test_pages_cover_many_chats_and_messages_per_call(self):
        with tempfile.TemporaryDirectory() as directory:
            s=Store(Path(directory)/'db')
            for chat in range(1,251):
                s.chat(chat,'chat'+str(chat),'group',None,False);s.set_chat_allowed(chat,True)
            for i in range(1,121):s.save(dict(chat_id=1,id=i,date=time.time()-i,edit_date=None,sender_id=1,text='t',reply_to=None,media=None,outgoing=0))
            s.db.commit()
            self.assertEqual(len(s.tools('list_chats',{})['chats']),100)
            self.assertEqual(len(s.tools('list_chats',{'limit':300})['chats']),250)
            self.assertNotIn('error',s.tools('list_chats',{'limit':1})['chats'][0])
            self.assertEqual(len(s.tools('read_messages',{'chat_id':1})['messages']),30)
            self.assertEqual(len(s.tools('read_messages',{'chat_id':1,'limit':500})['messages']),100)
            self.assertEqual(len(s.tools('search_messages',{'query':'t','limit':500})['messages']),50)
            s.db.close()
