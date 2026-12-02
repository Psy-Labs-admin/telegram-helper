import json,os,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tg_assistant import amp_model, credentials
from tg_assistant.store import Store
from tg_assistant.bot import StatusMessages


def job(store,update_id,question,answer):
    store.db.execute('INSERT INTO jobs(update_id,question,status,answer,created) VALUES(?,?,?,?,0)',(update_id,question,'done',answer))


class DialogTests(unittest.TestCase):
    def setUp(self):
        platform=patch.object(credentials.sys, 'platform', 'linux')
        platform.start();self.addCleanup(platform.stop)
        self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'db')
    def tearDown(self):self.s.db.close();self.tmp.cleanup()

    def test_reply_to_any_message_of_a_question_continues_its_whole_dialog(self):
        job(self.s,1,'Что с мерчантом А?','Ждёт сеттлмент.');job(self.s,2,'А когда срок?','До пятницы.')
        job(self.s,9,'Другая тема','Другой ответ.')
        self.s.link_message(100,1);self.s.link_message(101,1);self.s.link_message(200,2)
        self.assertTrue(self.s.continue_dialog(2,{'message_id':101}))
        self.assertTrue(self.s.continue_dialog(3,{'message_id':200}))
        self.assertEqual(self.s.dialog(3),[{'question':'Что с мерчантом А?','answer':'Ждёт сеттлмент.'},
          {'question':'А когда срок?','answer':'До пятницы.'}])
        self.assertIsNone(self.s.dialog(9))
        self.assertFalse(self.s.continue_dialog(10,None))
        self.assertFalse(self.s.continue_dialog(11,{'message_id':999}))

    def test_reply_to_a_message_from_before_linking_keeps_its_text(self):
        self.assertTrue(self.s.continue_dialog(5,{'message_id':42,'text':'Старый ответ бота'}))
        self.assertEqual(self.s.dialog(5),[{'quoted_message':'Старый ответ бота'}])

    def test_long_dialogs_keep_the_newest_turns_and_stop_on_cycles(self):
        for i in range(1,8):
            job(self.s,i,f'q{i}','a'*5000);self.s.link_message(100+i,i)
            if i>1:self.s.continue_dialog(i,{'message_id':100+i-1})
        self.s.continue_dialog(1,{'message_id':107})  # A cycle must not loop forever.
        dialog=self.s.dialog(8) if self.s.continue_dialog(8,{'message_id':107}) else None
        self.assertEqual([e['question'] for e in self.s.dialog(8,chars=12000)],['q6','q7'])
        self.assertEqual(len(dialog),7)
        self.assertEqual(dialog[-1]['question'],'q7')


class DialogPromptTests(unittest.TestCase):
    def setUp(self):
        platform=patch.object(credentials.sys, 'platform', 'linux')
        platform.start();self.addCleanup(platform.stop)

    def test_only_a_reply_carries_earlier_answers(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);db=base/'db.sqlite';s=Store(db)
            s.chat(123,'Test','group',None,False);s.set_chat_allowed(123,True)
            job(s,1,'Несвязанный вопрос','Несвязанный ответ');s.db.commit();s.db.close()
            seen=base/'prompt.txt'
            binary=base/'fake_amp';binary.write_text(f'''#!/usr/bin/python3
import json,sys
open({str(seen)!r},'w').write(sys.stdin.read())
print(json.dumps({{'type':'system','subtype':'init','tools':['list_chats','search_messages','read_messages','collection_status'],'session_id':'T-dialog'}}),flush=True)
print(json.dumps({{'type':'result','result':'ok'}}),flush=True)
''');binary.chmod(0o700)
            key=base/'key';key.write_text('test')
            response=SimpleNamespace(status_code=200,json=lambda:{'data':{'status':'active','slug':'tg-assistant','designated_version':{'system_prompt':'test'}}})
            amp_model._routing['at']=0.0
            with patch.dict(os.environ,{'AMP_KEY_FILE':str(key),'TG_PLUGIN_FILE':str(Path(amp_model.__file__).resolve().parent/'plugins/telegram.js')}),patch.object(amp_model,'BINARY',str(binary)),patch.object(amp_model,'private_run',return_value=json.dumps([{'active':True,'config':{'modelMapping':amp_model.MAPPING}}])),patch.object(amp_model.requests,'get',return_value=response):
                amp_model.ask(db,'test','а подробнее?',999,dialog=[{'question':'Что с мерчантом А?','answer':'Ждёт сеттлмент.'}])
                follow_up=seen.read_text()
                amp_model.ask(db,'test','новая тема',999)
                fresh=seen.read_text()
            self.assertIn('продолжение диалога',follow_up)
            self.assertIn('Ждёт сеттлмент.',follow_up)
            self.assertNotIn('Несвязанный ответ',follow_up)
            self.assertNotIn('Карта активности',follow_up)
            # A new message is a new topic: no earlier answers at all.
            self.assertNotIn('Несвязанный ответ',fresh)
            self.assertNotIn('продолжение диалога',fresh)
            self.assertIn('Карта активности',fresh)


class StatusTextTests(unittest.TestCase):
    def test_continued_dialog_is_named_in_the_status(self):
        sent=[];bot=SimpleNamespace(send=lambda text:sent.append(text) or {'message_id':len(sent)})
        status=StatusMessages(bot)
        self.assertEqual(status.queued(1,0,True),1)
        self.assertEqual(sent,['🕓 Продолжаю диалог. Начинаю.'])
