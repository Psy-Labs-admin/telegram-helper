import tempfile,time,unittest
from pathlib import Path
from tg_assistant.store import Store
from tg_assistant.bot import answer_keyboard,button,deliver,send_reminders,StatusMessages,MORE,custom_reminder

OWNER=7


class FakeBot:
    def __init__(self):self.sent=[];self.toasts=[]
    def send(self,text,formatted=False,keyboard=None,reply_to=None):
        self.sent.append({'text':text,'keyboard':keyboard,'reply_to':reply_to});return {'message_id':1000+len(self.sent)}
    def toast(self,query_id,text=''):self.toasts.append(text)
    def edit(self,message_id,text):pass


def tap(data,user=OWNER,message_id=500):
    return {'id':'q','from':{'id':user},'data':data,'message':{'message_id':message_id,'chat':{'id':OWNER}}}


class ButtonTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'db')
        self.bot=FakeBot();self.status=StatusMessages(self.bot)
        self.s.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(1,'Что с мерчантом А?','done','Ждёт сеттлмент.',0)")
        self.s.record_job_access(1)
        self.s.db.commit()
    def tearDown(self):self.s.db.close();self.tmp.cleanup()

    def test_keyboard_offers_more_two_quick_and_a_custom_reminder_within_telegram_limits(self):
        keyboard=answer_keyboard(123456789)
        data=[b['callback_data'] for row in keyboard['inline_keyboard'] for b in row]
        self.assertEqual(data,['more:123456789','remind:123456789:1','remind:123456789:2','remind:123456789:custom'])
        self.assertTrue(all(len(d.encode())<=64 for d in data))

    def test_reminder_is_stored_and_later_sent_as_a_reply_to_the_answer(self):
        button(self.bot,self.s,self.status,20,tap('remind:1:2'),OWNER)
        self.assertTrue(self.bot.toasts[-1].startswith('Напомню в '))
        row=self.s.db.execute('SELECT * FROM reminders').fetchone()
        self.assertAlmostEqual(row['due'],time.time()+7200,delta=5)
        send_reminders(self.bot,self.s);self.assertEqual(self.bot.sent,[])
        self.s.db.execute('UPDATE reminders SET due=0');self.s.db.commit()
        send_reminders(self.bot,self.s);send_reminders(self.bot,self.s)
        self.assertEqual(len(self.bot.sent),1)
        self.assertEqual(self.bot.sent[0]['reply_to'],500)
        self.assertIn('Что с мерчантом А?',self.bot.sent[0]['text'])
        # A reply to the reminder continues the same dialog.
        self.assertTrue(self.s.continue_dialog(30,{'message_id':1001}))
        self.assertEqual(self.s.dialog(30)[-1]['answer'],'Ждёт сеттлмент.')

    def test_more_queues_one_follow_up_in_the_same_dialog(self):
        button(self.bot,self.s,self.status,21,tap('more:1'),OWNER)
        button(self.bot,self.s,self.status,22,tap('more:1'),OWNER)
        jobs=self.s.db.execute("SELECT update_id,question,status FROM jobs WHERE update_id>1").fetchall()
        self.assertEqual([tuple(j) for j in jobs],[(21,MORE,'queued')])
        self.assertEqual(self.s.dialog(21),[{'question':'Что с мерчантом А?','answer':'Ждёт сеттлмент.'}])
        self.assertEqual(self.bot.toasts,['Готовлю подробный ответ.','Уже готовлю подробный ответ.'])
        self.assertEqual(self.bot.sent[-1]['text'],'🕓 Продолжаю диалог. Начинаю.')

    def test_strangers_and_unknown_buttons_change_nothing(self):
        button(self.bot,self.s,self.status,23,tap('more:1',user=666),OWNER)
        button(self.bot,self.s,self.status,24,tap('remind:1:9'),OWNER)
        button(self.bot,self.s,self.status,25,tap('more:999'),OWNER)
        self.assertEqual(self.s.db.execute('SELECT count(*) FROM jobs').fetchone()[0],1)
        self.assertEqual(self.s.db.execute('SELECT count(*) FROM reminders').fetchone()[0],0)
        self.assertEqual(self.bot.sent,[])

    def test_buttons_only_under_the_last_part_of_a_real_answer(self):
        self.s.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(2,'Длинный вопрос','ready',?,0)",('слово '*800,))
        self.s.db.execute("INSERT INTO jobs(update_id,question,status,answer,error,created) VALUES(3,'Сбой','ready','Ошибка','RuntimeError',0)")
        self.s.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(4,NULL,'ready','Справка',0)")
        self.s.db.commit();deliver(self.bot,self.s)
        keyboards=[m['keyboard'] is not None for m in self.bot.sent]
        self.assertEqual(keyboards,[False,True,False,False])
        self.assertEqual(self.bot.sent[1]['keyboard'],answer_keyboard(2))


class CustomReminderTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'db')
        self.bot=FakeBot();self.status=StatusMessages(self.bot)
        self.s.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(1,'Что с мерчантом А?','done','Ждёт сеттлмент.',0)")
        self.s.db.commit()
        button(self.bot,self.s,self.status,20,tap('remind:1:custom'),OWNER)
        self.prompt=1000+len(self.bot.sent)
    def tearDown(self):self.s.db.close();self.tmp.cleanup()
    def due(self):return [r[0] for r in self.s.db.execute('SELECT due FROM reminders')]

    def test_custom_button_asks_with_a_reply_field(self):
        self.assertIn('Через сколько напомнить',self.bot.sent[-1]['text'])
        self.assertEqual(self.bot.sent[-1]['keyboard']['force_reply'],True)

    def test_fractional_hours_in_reply_to_the_prompt(self):
        handled=custom_reminder(self.bot,self.s,{'reply_to_message':{'message_id':self.prompt}},'0,3')
        self.assertTrue(handled)
        self.assertAlmostEqual(self.due()[0],time.time()+1080,delta=5)
        self.assertRegex(self.bot.sent[-1]['text'],r'^⏰ Напомню в \d\d:\d\d \(через 18 мин\)\.$')
        reminder=self.s.db.execute('SELECT update_id,message_id FROM reminders').fetchone()
        self.assertEqual(tuple(reminder),(1,500))
        # The request is used up: the next number is an ordinary question again.
        self.assertFalse(custom_reminder(self.bot,self.s,{},'2'))

    def test_bare_number_soon_after_the_prompt_and_minutes(self):
        self.assertTrue(custom_reminder(self.bot,self.s,{},'45 мин'))
        self.assertAlmostEqual(self.due()[0],time.time()+2700,delta=5)

    def test_unclear_reply_asks_again_and_questions_pass_through(self):
        self.assertFalse(custom_reminder(self.bot,self.s,{},'Что горит сегодня?'))
        self.assertTrue(custom_reminder(self.bot,self.s,{'reply_to_message':{'message_id':self.prompt}},'завтра'))
        self.assertIn('Не понял время',self.bot.sent[-1]['text'])
        self.assertEqual(self.due(),[])
        retry=1000+len(self.bot.sent)
        self.assertTrue(custom_reminder(self.bot,self.s,{'reply_to_message':{'message_id':retry}},'1.5'))
        self.assertAlmostEqual(self.due()[0],time.time()+5400,delta=5)

    def test_old_three_hour_button_still_works(self):
        button(self.bot,self.s,self.status,21,tap('remind:1:3'),OWNER)
        self.assertAlmostEqual(self.due()[0],time.time()+10800,delta=5)
