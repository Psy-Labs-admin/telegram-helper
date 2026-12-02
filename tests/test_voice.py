from unittest.mock import patch
import asyncio,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace
from telethon.errors import RPCError
from telethon.tl.types import PeerUser
from tg_assistant.store import Store
from tg_assistant.scope import period_bundle
from tg_assistant import voice


def message(store,chat,id,media,text='',when=None):
    store.save(dict(chat_id=chat,id=id,date=when or time.time()-60,edit_date=None,sender_id=chat,text=text,reply_to=None,media=media,outgoing=0))


class FakeClient:
    def __init__(self,result=None,error=None,kinds=None):
        self.result=result;self.error=error;self.kinds=kinds or {};self.asked=[]
    async def get_input_entity(self,chat):return chat
    async def __call__(self,request):
        self.asked.append((request.peer,request.msg_id))
        if self.error:raise self.error
        return self.result
    async def get_messages(self,chat,ids):
        return [SimpleNamespace(id=i,media=object(),voice=self.kinds.get(i)=='voice',video_note=self.kinds.get(i)=='video_note') for i in ids]


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('tg_assistant.voice.cloud_transcription_enabled', return_value=True))
        self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'db')
        self.s.chat(5,'Агент Индия','private',None,False)
        self.s.set_chat_allowed(5,True)
    def tearDown(self):self.s.db.close();self.tmp.cleanup()

    def test_media_kind_tells_voice_and_video_notes_apart(self):
        self.assertIsNone(voice.media_kind(SimpleNamespace(media=None)))
        self.assertEqual(voice.media_kind(SimpleNamespace(media=object(),voice=True,video_note=None)),'voice')
        self.assertEqual(voice.media_kind(SimpleNamespace(media=object(),voice=None,video_note=True)),'video_note')
        self.assertEqual(voice.media_kind(SimpleNamespace(media=1.5,voice=None,video_note=None)),'float')

    def test_transcription_done_pending_and_final_update(self):
        message(self.s,5,1,'voice');message(self.s,5,2,'voice');self.s.db.commit()
        done=FakeClient(SimpleNamespace(pending=False,text='Пополню баланс до вечера',transcription_id=11))
        asyncio.run(voice.transcribe(done,self.s,5,1))
        pending=FakeClient(SimpleNamespace(pending=True,text='',transcription_id=12))
        asyncio.run(voice.transcribe(pending,self.s,5,2))
        self.assertEqual([tuple(r) for r in self.s.voice_queue()],[])
        voice.on_transcribed(self.s,SimpleNamespace(pending=False,peer=PeerUser(5),msg_id=2,text='Сеттлмент в пятницу',transcription_id=12))
        rows=self.s.db.execute('SELECT id,text,status FROM transcripts ORDER BY id').fetchall()
        self.assertEqual([tuple(r) for r in rows],[(1,'Пополню баланс до вечера','done'),(2,'Сеттлмент в пятницу','done')])
        self.assertEqual(self.s.voice_status(),{'total':2,'done':2,'failed':0})

    def test_stale_pending_requests_are_asked_again(self):
        message(self.s,5,3,'voice');self.s.transcript(5,3,None,'pending',13);self.s.db.commit()
        self.assertEqual(self.s.voice_queue(),[])
        self.s.db.execute('UPDATE transcripts SET updated=0');self.s.db.commit()
        self.assertEqual([tuple(r) for r in self.s.voice_queue()],[(5,3)])

    def test_failures_and_missing_premium(self):
        message(self.s,5,4,'voice');self.s.db.commit()
        asyncio.run(voice.transcribe(FakeClient(error=RPCError(None,'TRANSCRIPTION_FAILED',400)),self.s,5,4))
        self.assertEqual(self.s.voice_status()['failed'],1)
        with self.assertRaises(voice.PremiumRequired):
            asyncio.run(voice.transcribe(FakeClient(error=RPCError(None,'PREMIUM_ACCOUNT_REQUIRED',400)),self.s,5,4))

    def test_archived_documents_are_classified_once(self):
        for i in (1,2,3):message(self.s,5,i,'MessageMediaDocument')
        self.s.db.commit()
        asyncio.run(voice.classify_documents(FakeClient(kinds={1:'voice',2:'video_note'}),self.s))
        kinds=[r[0] for r in self.s.db.execute('SELECT media FROM messages ORDER BY id')]
        self.assertEqual(kinds,['voice','video_note','object'])

    def test_transcripts_are_searchable_readable_and_in_period_bundles(self):
        message(self.s,5,1,'voice');message(self.s,5,2,'MessageMediaPhoto',text='фото чека')
        self.s.transcript(5,1,'Агент обещал прислать UTR до вечера','done',1);self.s.db.commit()
        found=self.s.tools('search_messages',{'query':'utr'})['messages']
        self.assertEqual([(m['id'],m['transcript']) for m in found],[(1,'Агент обещал прислать UTR до вечера')])
        read={m['id']:m for m in self.s.tools('read_messages',{'chat_id':5})['messages']}
        self.assertIn('UTR',read[1]['transcript']);self.assertNotIn('transcript',read[2])
        bundle=period_bundle(self.s,'что было за сутки',{'excluded':(777000,0),'excluded_folders':[]})
        self.assertIn('UTR',{m['id']:m for m in bundle['messages']}[1]['transcript'])
        # A resync of the message text keeps the transcript.
        message(self.s,5,1,'voice');self.s.db.commit()
        self.assertEqual(self.s.voice_status()['done'],1)
