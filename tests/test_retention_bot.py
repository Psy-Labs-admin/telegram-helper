"""Expiry at actual bot delivery boundaries; only synthetic content."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_assistant import bot, retention
from tg_assistant.store import Store


class RetentionDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'synthetic.sqlite');self.addCleanup(self.store.db.close)
        self.now=2_000_000_000
        self.clock=patch('time.time',side_effect=lambda:self.now);self.clock.start();self.addCleanup(self.clock.stop)
        retention.ensure_policy(self.store)
        self.store.chat(1,'Synthetic','group',None,False);self.store.set_chat_allowed(1,True)
        self.store.save(dict(chat_id=1,id=1,date=self.now-72*3600+1,edit_date=None,
                             sender_id=7,text='Synthetic evidence',reply_to=None,media=None,outgoing=0))
        self.store.db.execute("INSERT INTO jobs(update_id,question,answer,status,created) VALUES(1,'Synthetic question',?,'ready',?)",
                              ('Synthetic answer '*700,self.now))
        self.store.db.commit()
        with self.store.db:
            retention.register_sources(self.store,1,[{'chat_id':1,'id':1}])

    def test_source_expiry_between_parts_stops_delivery_without_sweep(self):
        sent=[]
        class Sender:
            def send(inner,text,**kwargs):
                sent.append(text);self.now+=2
                return {'message_id':100}
        bot.deliver(Sender(),self.store)
        self.assertEqual(len(sent),1)
        self.assertFalse(retention.job_live(self.store,1))
        bot.deliver(Sender(),self.store)
        self.assertEqual(len(sent),1)
        self.assertNotEqual(self.store.db.execute('SELECT status FROM jobs').fetchone()[0],'done')

    def test_collector_purge_during_send_cannot_restore_answer_or_next_part(self):
        sent=[]
        class Sender:
            def send(inner,text,**kwargs):
                sent.append(text);self.now+=2;retention.prune(self.store,force=True)
                return {'message_id':100}
        bot.deliver(Sender(),self.store)
        self.assertEqual(len(sent),1)
        self.assertEqual(tuple(self.store.db.execute('SELECT status,answer,question FROM jobs').fetchone()),
                         ('expired',None,None))

    def test_expired_reminder_is_not_sent_before_sweep(self):
        self.store.remind(1,100,self.now);self.store.db.commit();self.now+=2
        with patch.object(bot.Bot,'send') as send:
            bot.send_reminders(bot.Bot({'token':'synthetic','owner_id':7}),self.store)
            send.assert_not_called()
