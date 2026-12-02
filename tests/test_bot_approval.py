import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_assistant import approval
from tg_assistant.bot import (StatusMessages, answer_keyboard, button, help_text,
                              prepare_preview, recover_approval_jobs, request_error)
from tg_assistant.store import Store


class FakeBot:
    def __init__(self, fail_at=None):
        self.sent=[];self.toasts=[];self.fail_at=fail_at
    def send(self,text,formatted=False,keyboard=None,reply_to=None):
        if len(self.sent)==self.fail_at:raise RuntimeError('synthetic delivery failure')
        self.sent.append({'text':text,'formatted':formatted,'keyboard':keyboard})
        return {'message_id':100+len(self.sent)}
    def toast(self,query_id,text=''):self.toasts.append(text)
    def edit(self,*args):pass


def tap(packet,kind='approve',owner=7,private=True):
    return {'id':'q','from':{'id':owner},'data':f"{kind}:{packet['id']}:{packet['token']}",
            'message':{'message_id':100,'chat':{'id':7,'type':'private' if private else 'group'}}}


class ApprovalBotTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{'TG_ANALYSIS_BACKEND':'glm_approved'});self.env.start();self.addCleanup(self.env.stop)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'synthetic.sqlite3';self.store=Store(self.path);self.addCleanup(self.store.db.close)
        self.store.chat(123,'Synthetic chat','group',None,False);self.store.set_chat_allowed(123,True)
        self.store.db.execute("INSERT INTO messages(chat_id,id,date,text) VALUES(123,1,1,'<b>synthetic</b> https://example.invalid')")
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(10,'Synthetic question','queued',0)")
        self.store.db.commit();self.config={'owner_id':7,'bot_id':999}
        self.row=self.store.db.execute('SELECT * FROM jobs WHERE update_id=10').fetchone()
    def preview(self,bot=None):
        self.bot=bot or FakeBot();return prepare_preview(self.bot,self.store,self.row,self.config)
    def test_preview_all_parts_before_buttons_and_zero_provider_calls(self):
        with patch.object(approval.glm_api,'send') as send:
            packet=self.preview()
            send.assert_not_called()
        self.assertEqual(''.join(x['text'].partition('\n\n')[2] for x in self.bot.sent[1:-1]),''.join(packet['preview_parts']))
        self.assertIn('Ничего не отправлено в Z.ai',self.bot.sent[0]['text'])
        self.assertIn('15 мин',self.bot.sent[0]['text'])
        for index,item in enumerate(self.bot.sent[1:-1],1):
            self.assertTrue(item['text'].startswith(f"Предпросмотр №{packet['id']}, часть {index}/"))
        self.assertIn(packet['hash'][:12],self.bot.sent[-1]['text'])
        self.assertTrue(all(not x['formatted'] for x in self.bot.sent))
        self.assertTrue(all(x['keyboard'] is None for x in self.bot.sent[:-1]))
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs WHERE update_id=10').fetchone()[0],'awaiting_approval')
        self.assertEqual(approval.get_packet(self.store,packet['id'])['preview_delivered'],1)
        callbacks=[x['callback_data'] for x in self.bot.sent[-1]['keyboard']['inline_keyboard'][0]]
        self.assertTrue(all(len(x.encode())<=64 for x in callbacks))
    def test_partial_preview_failure_cancels_and_cannot_approve(self):
        self.assertIsNone(self.preview(FakeBot(fail_at=1)))
        packet=approval.get_packet(self.store,1)
        self.assertEqual(packet['state'],'cancelled')
        self.assertIsNone(button(self.bot,self.store,StatusMessages(self.bot),20,tap(packet),7))
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs WHERE update_id=10').fetchone()[0],'ready')
    def test_owner_private_approval_and_once_only_api(self):
        packet=self.preview();status=StatusMessages(self.bot)
        self.assertIsNone(button(self.bot,self.store,status,20,tap(packet,owner=666),7))
        self.assertIsNone(button(self.bot,self.store,status,21,tap(packet,private=False),7))
        self.assertIsNone(button(self.bot,self.store,status,22,tap(packet),7,running=True))
        picked=button(self.bot,self.store,status,23,tap(packet),7)
        self.assertEqual(picked,(packet['id'],packet['token'],10))
        self.store.db.execute("UPDATE jobs SET status='running' WHERE update_id=10");self.store.db.commit()
        self.assertIsNone(button(self.bot,self.store,status,24,tap(packet),7))
        with patch.object(approval.glm_api,'send',return_value=('Synthetic answer',{})) as send:
            answer,usage=approval.execute_approved(self.path,'synthetic-key',*picked[:2],7,999)
            self.assertTrue(answer.startswith('Synthetic answer'))
            self.assertEqual(usage,{})
            with self.assertRaises(approval.ApprovalError):approval.execute_approved(self.path,'synthetic-key',*picked[:2],7,999)
            send.assert_called_once_with(packet['body'].encode(), 'synthetic-key')
    def test_cancel_blocks_send_and_replay(self):
        packet=self.preview();status=StatusMessages(self.bot)
        button(self.bot,self.store,status,20,tap(packet,'cancel'),7)
        self.assertIsNone(button(self.bot,self.store,status,21,tap(packet),7))
        with patch.object(approval.glm_api,'send') as send:
            with self.assertRaises(approval.ApprovalError):approval.execute_approved(self.path,'synthetic',packet['id'],packet['token'],7,999)
            send.assert_not_called()
    def test_restart_invalidates_packets_and_queued_jobs(self):
        packet=self.preview()
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(11,'legacy pending','queued',0)");self.store.db.commit()
        recover_approval_jobs(self.store)
        self.assertEqual(approval.get_packet(self.store,packet['id'])['state'],'expired')
        self.assertEqual([r[0] for r in self.store.db.execute('SELECT status FROM jobs')],['ready','ready'])
    def test_history_and_more_cannot_smuggle_previous_answers(self):
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(1,'old question','done','PRIVATE OLD ANSWER',0)")
        self.store.follow_up(10,1);self.store.db.commit()
        packet=self.preview()
        self.assertNotIn('PRIVATE OLD ANSWER',packet['body'])
        before=self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0]
        button(self.bot,self.store,StatusMessages(self.bot),20,{'id':'q','from':{'id':7},'data':'more:1','message':{'chat':{'id':7}}},7)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0],before)
        self.assertNotIn('more:',str(answer_keyboard(1)))
        self.assertIn('Каждый вопрос независим',help_text())

    def test_sanitized_provider_errors_visible_but_arbitrary_exceptions_hidden(self):
        from tg_assistant.glm_api import GLMError
        problem='Z.ai отклонил ключ. Проверьте ключ в локальном мастере.'
        self.assertEqual(request_error(GLMError(problem)),problem)
        self.assertNotIn('SECRET',request_error(RuntimeError('SECRET conversation and token')))
        self.assertIn('Автоматического повтора нет',request_error(RuntimeError('SECRET')))
