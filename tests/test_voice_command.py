from unittest.mock import patch
import tempfile,time,unittest
from pathlib import Path
from tg_assistant.store import Store
from tg_assistant.bot import resolve_voice,StatusMessages
from tg_assistant.progress import Progress

BOT=999


class FakeBot:
    def __init__(self):self.sent=[];self.edits=[]
    def send(self,text,formatted=False,keyboard=None,reply_to=None):
        self.sent.append(text);return {'message_id':len(self.sent)}
    def edit(self,message_id,text):self.edits.append((message_id,text))


class VoiceCommandTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('tg_assistant.bot.cloud_transcription_enabled', return_value=True))
        self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'db')
        self.bot=FakeBot();self.status=StatusMessages(self.bot);self.now=time.time()
        self.s.chat(BOT,'Example assistant','private','example_bot',False)
    def tearDown(self):self.s.db.close();self.tmp.cleanup()
    def voice_job(self,update_id,date,created=None):
        self.s.db.execute("INSERT INTO jobs(update_id,status,created) VALUES(?,'voice',?)",(update_id,self.now))
        self.s.db.execute('INSERT INTO voice_jobs VALUES(?,?,?)',(update_id,date,created or self.now))
        self.status.ids[update_id]=self.bot.send('🎤 Расшифровываю голосовое…')['message_id'];self.s.db.commit()
    def spoken(self,id,date,text,status='done'):
        self.s.save(dict(chat_id=BOT,id=id,date=date,edit_date=None,sender_id=1,text='',reply_to=None,media='voice',outgoing=1))
        self.s.transcript(BOT,id,text,status);self.s.db.commit()

    def test_transcribed_voice_becomes_a_question_and_stays_visible(self):
        self.voice_job(10,self.now)
        resolve_voice(self.bot,self.s,self.status,BOT)
        self.assertEqual(self.s.db.execute('SELECT status FROM jobs WHERE update_id=10').fetchone()[0],'voice')
        self.spoken(77,self.now+1,'Что горит у мерчантов сегодня?')
        resolve_voice(self.bot,self.s,self.status,BOT)
        job=self.s.db.execute('SELECT question,status FROM jobs WHERE update_id=10').fetchone()
        self.assertEqual(tuple(job),('Что горит у мерчантов сегодня?','queued'))
        self.assertEqual(self.bot.edits[-1],(1,'🎤 «Что горит у мерчантов сегодня?»\n🕓 Принял запрос. Начинаю.'))
        progress=self.status.start(10)
        self.assertTrue(progress.text().startswith('🎤 «Что горит у мерчантов сегодня?»\n⏳ Готовлю ответ'))
        self.assertTrue(progress.final(True).startswith('🎤 «Что горит у мерчантов сегодня?»\n✅ Ответ готов'))

    def test_voice_far_in_time_or_in_another_chat_is_not_taken(self):
        self.voice_job(11,self.now)
        self.spoken(78,self.now-60,'Старое голосовое')
        self.s.save(dict(chat_id=5,id=79,date=self.now,edit_date=None,sender_id=1,text='',reply_to=None,media='voice',outgoing=1))
        self.s.transcript(5,79,'Голосовое в другом чате','done');self.s.db.commit()
        resolve_voice(self.bot,self.s,self.status,BOT)
        self.assertEqual(self.s.db.execute('SELECT status FROM jobs WHERE update_id=11').fetchone()[0],'voice')

    def test_failed_missing_premium_and_timeout_explain_themselves(self):
        self.voice_job(12,self.now);self.spoken(80,self.now,None,'failed')
        self.voice_job(13,self.now+100)
        self.voice_job(14,self.now+200,created=self.now-500)
        resolve_voice(self.bot,self.s,self.status,BOT)
        answers=dict(self.s.db.execute("SELECT update_id,answer FROM jobs WHERE status='ready'").fetchall())
        self.assertIn('не смог расшифровать',answers[12]);self.assertIn('Не дождался',answers[14])
        self.assertNotIn(13,answers)
        self.s.set_meta('telegram_premium',0);resolve_voice(self.bot,self.s,self.status,BOT)
        self.assertIn('Telegram Premium',self.s.db.execute('SELECT answer FROM jobs WHERE update_id=13').fetchone()[0])
        self.assertIn((1,'🎤 Голосовое не распознано.'),self.bot.edits)

    def test_a_voice_reply_continues_the_dialog(self):
        self.s.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(5,'Что с мерчантом А?','done','Ждёт сеттлмент.',0)")
        self.s.link_message(300,5);self.voice_job(15,self.now)
        self.assertTrue(self.s.continue_dialog(15,{'message_id':300}))
        self.spoken(81,self.now,'А когда срок?');resolve_voice(self.bot,self.s,self.status,BOT)
        self.assertTrue(self.bot.edits[-1][1].endswith('🕓 Продолжаю диалог. Начинаю.'))
        self.assertEqual(self.s.dialog(15),[{'question':'Что с мерчантом А?','answer':'Ждёт сеттлмент.'}])


class ProgressHeaderTests(unittest.TestCase):
    def test_header_is_optional(self):
        self.assertTrue(Progress().text().startswith('⏳'))
