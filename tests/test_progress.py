import unittest
from unittest.mock import patch
from tg_assistant.progress import Progress
from tg_assistant.bot import StatusMessages


class ProgressTests(unittest.TestCase):
    def test_status_reports_last_step_counts_and_time(self):
        clock=[0];p=Progress(clock=lambda:clock[0])
        self.assertIn('Сейчас: собираю сообщения',p.text())
        p({'stage':'prepared','scope':'24h','messages':812})
        self.assertIn('собрано 812 сообщений за сутки',p.text())
        p({'stage':'tool','name':'read_messages','chat_id':5,'title':'Очень длинное название рабочего чата с мерчантом по Индии','messages':30})
        p({'stage':'tool','name':'read_messages','chat_id':5,'title':'Тот же чат','messages':10})
        p({'stage':'tool','name':'search_messages','query':'сеттлмент','messages':4})
        clock[0]=75
        text=p.text()
        self.assertIn('⏳ Готовлю ответ · 1 мин 15 с',text)
        self.assertIn('Последний шаг: поиск «сеттлмент»',text)
        self.assertIn('чатов: 1, сообщений: 856, поисков: 1',text)
        p({'stage':'answer'})
        self.assertIn('Сейчас: оформляю ответ',p.text())
        self.assertEqual(p.final(True),'✅ Ответ готов за 1 мин 15 с · чатов: 1, сообщений: 856, поисков: 1')
        self.assertTrue(p.final(False).startswith('⚠️'))

    def test_long_titles_are_shortened(self):
        p=Progress()
        p({'stage':'tool','name':'read_messages','chat_id':1,'title':'x'*100})
        self.assertIn('«'+'x'*39+'…»',p.text())

    def test_summary_counts_successful_parts_without_claiming_all_messages_read(self):
        p=Progress(clock=lambda:0)
        p({'stage':'summary_plan','batches':40,'messages':197})
        self.assertIn('В плане: 197 сообщений · 40 частей',p.text())
        self.assertIn('Успешно обработано частей: 0 из 40',p.text())
        self.assertNotIn('Просмотрено',p.text())
        p({'stage':'summary_batch','completed':39,'total':40,'attempts':40,'retries':0})
        self.assertIn('39 из 40',p.text())
        self.assertIn('готова частично',p.final(True))
        p({'stage':'summary_batch','completed':40,'total':40,'attempts':41,'retries':1})
        self.assertIn('Повторных попыток: 1',p.text())
        self.assertIn('повторяю части',p.text())
        self.assertEqual(p.final(True),'✅ Сводка готова за 0 с · частей: 40 из 40')
        self.assertIn('Не удалось',p.final(False))


class FakeBot:
    def __init__(self):self.sent=[];self.edits=[]
    def send(self,text,formatted=False):
        self.sent.append(text);return {'message_id':len(self.sent)}
    def edit(self,message_id,text):self.edits.append((message_id,text))


class StatusMessageTests(unittest.TestCase):
    def test_one_message_goes_from_queue_to_progress_to_final_line(self):
        bot=FakeBot();status=StatusMessages(bot)
        status.queued(10,0);status.queued(11,1)
        self.assertEqual(bot.sent,['🕓 Принял запрос. Начинаю.','🕓 Принял запрос. В очереди перед ним: 1.'])
        progress=status.start(10)
        status.refresh(10)
        self.assertEqual(bot.edits[-1][0],1);self.assertIn('Готовлю ответ',bot.edits[-1][1])
        progress({'stage':'tool','name':'list_chats'})
        status.refresh(10)
        self.assertEqual(len(bot.edits),1)  # Edits are spaced out.
        with patch('tg_assistant.bot.time.monotonic',return_value=10**9):status.refresh(10)
        self.assertIn('список чатов',bot.edits[-1][1])
        status.finish(10,True)
        self.assertTrue(bot.edits[-1][1].startswith('✅ Ответ готов'))
        status.refresh(10);status.finish(10,True)
        self.assertEqual(len(bot.edits),3)
