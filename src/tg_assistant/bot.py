import fcntl
import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import requests
from .store import Store
from .runtime import data_dir
from .backend import ask, local_only, approval_required, cloud_transcription_enabled
from .formatting import formatted_parts
from .scope import ScopeError
from .progress import Progress
from .dates import get_timezone, summary_window
from .access import access_command
from .bot_commands import configure_menu
from . import chat_picker, chat_settings, digests, digest_ui, retention

log=logging.getLogger('bot')
HELP=('Я анализирую сохранённую историю разрешённых чатов.\n\n'
 'Напиши вопрос обычным сообщением или используй:\n'
 '/summary — выжимка за последние сутки\n'
 '/status — состояние загрузки\n'
 '/chats — сначала тема, затем чаты галочками\n'
 '/topics — темы, их чаты и отдельные промпты\n'
 '/workchats — рабочие чаты для вечерних сводок\n'
 '/digests — вечерние сводки и их включение\n'
 '/findchat название — найти ID чата по названию\n'
 '/allow ID — разрешить анализ чата\n'
 '/deny ID — запретить анализ чата\n'
 '/allowed — разрешённые чаты\n'
 '/ask вопрос — задать вопрос\n\n'
 'Чтобы уточнить ответ, ответь (reply) на моё сообщение: я продолжу тот же разговор с его контекстом. '
 'Кнопки под ответом: «Подробнее» раскрывает его детальнее, «⏰» напоминает о нём через 1 или 2 часа '
 'либо через своё время — можно дробное, например 0,3 часа. '
 'Новое сообщение без ответа — новая тема: прежние ответы я не учитываю.\n\n'
 'История хранится за последние 72 часа и очищается автоматически. '
 'По умолчанию чаты не разрешены. Разрешить хранение можно через /chats → «Все чаты · хранение» или /allow ID. '
 'Сборщик хранит сообщения разрешённых чатов. '
 'После изменения разрешений прежний контекст ответов не передаётся модели. '
 'Тексты файлов пока не распознаются.')

LOCAL_VOICE='Облачная расшифровка отключена. Локальная пока не подключена; напиши вопрос текстом.'

APPROVAL_HELP=('Сообщения только выбранных чатов сохраняются в SQL на этом Mac.\n'
 '/chats — сначала выбери тему, затем её чаты галочками. Есть поиск по названию.\n'
 'В теме можно найти новый чат и явно разрешить его хранение при сохранении. /allowed — общий доступ к чатам.\n'
 '/topics — создай любую тему, задай её промпт и выбери чаты. Один чат может входить в несколько тем.\n'
 'В карточке темы нажми «Сводка за сутки» или напиши /summary название темы.\n'
 '/summary без названия — выбрать тему. Запрос сводки сразу разрешает отправку её выбранных чатов в GLM / Z.ai за указанный период, без предпросмотра. '
 'Под сообщением о ходе обработки есть кнопка «Отменить сводку».\n'
 'Сводка охватывает все подходящие сохранённые тексты темы за период; лимита в 12 сообщений нет. '
 'Другой период: /summary Бизнес за 48 часов или /summary Бизнес вчера. '
 'Имена авторов и ссылки берутся из метаданных сообщений.\n'
 '/workchats — отдельный выбор рабочих чатов для вечерних сводок. '
 '/digests on — проверить и включить сводки (по умолчанию в 21:00 за сутки); /digests time 09:00 21:00 — своё расписание; /digests off — выключить. '
 'Автоматическая отправка возможна только после отдельного включения расписания.\n'
 '/cancel — закрыть форму настройки. Команды /allow ID и /deny ID тоже работают.\n'
 'Найти ID по названию: /findchat Работа — подходит и часть названия.\n'
 'Команда /deny удаляет сообщения чата из локальной базы, прежние ответы и напоминания.\n'
 'Для обычного вопроса или /ask я покажу пакет для GLM-5.3 Flash, затем кнопки отправки и отмены. '
 'Обычный вопрос отправляется в Z.ai после нажатия «Отправить в GLM». '
 'Предпросмотр и ответы хранятся также в Telegram.\n'
 'История на Mac хранится 72 часа; более старые сообщения и локальные копии в ответах удаляются автоматически. '
 'Это не удаляет уже отправленные сообщения из Telegram.\n'
 'Для поиска: Найди «договор» за 48 часов. Обычный вопрос без темы содержит самые свежие подходящие сообщения: '
 'до 12 фрагментов и 12000 символов текста. Период не сокращается; неполная выборка отмечается в предпросмотре.\n'
 'Каждый вопрос независим: для уточнения напиши вопрос полностью; прежние ответы автоматически не добавляются.\n'
 '/status — состояние загрузки. /help — помощь. '+LOCAL_VOICE)


def help_text():
    if approval_required():return APPROVAL_HELP
    privacy=('Анализ выполняется локальной моделью на Mac. Вопросы и ответы проходят через Telegram. '+LOCAL_VOICE
             if local_only() else 'Режим Amp: выбранные сообщения передаются через Amp и OpenRouter; голосовые расшифровывает Telegram Premium.')
    return HELP+'\n\n'+privacy


MORE=('Раскрой свой предыдущий ответ подробнее: по каждому пункту добавь детали и контекст, кто что сказал и когда, '
  'и источники. Дочитай переписку, если в прошлый раз была прочитана только выборка.')
REMIND_HOURS=(1,2,3)  # 3 stays valid for answers sent before the custom button.
CUSTOM_WINDOW=600  # A bare number this soon after the prompt answers it.
VOICE_WAIT=120  # Seconds to wait for the collector's Telegram Premium transcription.
SUMMARY_QUESTION=('Сделай короткую выжимку за последние сутки по выбранной теме. '
  'Следуй её критериям, выдели конкретные полезные факты и действия. '
  'Не заполняй ответ шумом и честно укажи ограничения выборки.')


def answer_keyboard(update_id):
    if approval_required():
        return {'inline_keyboard':[[{'text':f'⏰ {hours} ч','callback_data':f'remind:{update_id}:{hours}'} for hours in (1,2)],
          [{'text':'⏰ Своё время…','callback_data':f'remind:{update_id}:custom'}]]}
    return {'inline_keyboard':[[{'text':'🔎 Подробнее','callback_data':f'more:{update_id}'}],
      [*({'text':f'⏰ {hours} ч','callback_data':f'remind:{update_id}:{hours}'} for hours in (1,2)),
       {'text':'⏰ Своё время…','callback_data':f'remind:{update_id}:custom'}]]}


def parse_delay(text):
    """Hours from «0,3», «1.5 ч», «2 часа»; minutes from «45 мин». None when it is not a delay."""
    match=re.fullmatch(r'\s*(\d+(?:[.,]\d+)?)\s*(ч|час|часа|часов|h|м|мин|минут|минуты|min)?\.?\s*',text.casefold())
    if not match:return None
    value=float(match.group(1).replace(',','.'))
    hours=value/60 if (match.group(2) or '').startswith(('м','min')) else value
    return hours if 0<hours<=168 else None


def human_delay(hours):
    minutes=max(1,round(hours*60))
    if minutes<60:return f'{minutes} мин'
    whole,rest=divmod(minutes,60)
    return f'{whole} ч'+(f' {rest} мин' if rest else '')


def schedule(store,update_id,message_id,hours):
    due=time.time()+hours*3600
    store.remind(update_id,message_id,due);store.db.commit()
    return datetime.fromtimestamp(due,get_timezone()).strftime('%H:%M')


ASK_DELAY=('⏰ Через сколько напомнить? Напиши число часов — можно дробное: 0,3 (это 18 мин), 1,5 — '
  'или минуты: 45 мин.')


def ask_delay(bot,store,update_id,message_id,text=ASK_DELAY):
    prompt=bot.send(text,keyboard={'force_reply':True,'input_field_placeholder':'например 0,5'})
    store.request_reminder(prompt['message_id'],update_id,message_id);store.db.commit()


def custom_reminder(bot,store,message,text):
    """The owner's answer to «через сколько напомнить»: a reply to the prompt or a bare
    number soon after it. Returns False for anything that is an ordinary question."""
    reply=(message.get('reply_to_message') or {}).get('message_id')
    request=store.reminder_request(reply,time.time()-CUSTOM_WINDOW)
    if not request:return False
    if not retention.job_live(store,request['update_id']):
        store.drop_reminder_request(request['prompt_id']);store.db.commit()
        bot.send('Срок хранения этого ответа истёк. Задай новый вопрос.');return True
    hours=parse_delay(text)
    if hours is None:
        if request['prompt_id']!=reply:return False
        store.drop_reminder_request(request['prompt_id'])
        ask_delay(bot,store,request['update_id'],request['message_id'],
          'Не понял время. Напиши число часов, например 0,5 или 2, или минуты: 45 мин.')
        return True
    at=schedule(store,request['update_id'],request['message_id'],hours)
    store.drop_reminder_request(request['prompt_id']);store.db.commit()
    bot.send(f'⏰ Напомню в {at} (через {human_delay(hours)}).')
    return True


def authorized(message,owner):
    return (message.get('chat',{}).get('type')=='private' and
      message.get('chat',{}).get('id')==owner and message.get('from',{}).get('id')==owner)


class Bot:
    def __init__(self,config):
        self.config=config
        self.url='https://api.telegram.org/bot'+config['token']+'/'
    def call(self,method,**payload):
        try:r=requests.post(self.url+method,json=payload,timeout=(10,40))
        except requests.RequestException:raise RuntimeError('Telegram connection failed') from None
        if not r.ok:raise RuntimeError('Telegram HTTP '+str(r.status_code))
        value=r.json()
        if not value.get('ok'):raise RuntimeError('Telegram API error')
        return value['result']
    def send(self,text,formatted=False,keyboard=None,reply_to=None):
        extra={'parse_mode':'HTML'} if formatted else {}
        if keyboard:extra['reply_markup']=keyboard
        if reply_to:extra['reply_parameters']={'message_id':reply_to,'allow_sending_without_reply':True}
        return self.call('sendMessage',chat_id=self.config['owner_id'],text=text,
          link_preview_options={'is_disabled':True},**extra)
    def toast(self,query_id,text=''):
        try:self.call('answerCallbackQuery',callback_query_id=query_id,text=text)
        except RuntimeError:pass
    def edit(self,message_id,text,keyboard=None):
        # Status edits are best effort: an unchanged or deleted message must not stop the bot.
        try:self.call('editMessageText',chat_id=self.config['owner_id'],message_id=message_id,text=text,
          reply_markup=keyboard or {'inline_keyboard':[]},link_preview_options={'is_disabled':True})
        except RuntimeError:pass


class StatusMessages:
    """One editable status message per question: queued, live progress, final line."""
    INTERVAL=3
    def __init__(self,bot):
        self.bot=bot;self.ids={};self.headers={};self.progress=None;self.shown=None;self.edited=0.0;self.active_id=None;self.summary_jobs=set()
    def listening(self,update_id):
        self.ids[update_id]=self.bot.send('🎤 Расшифровываю голосовое…')['message_id']
        return self.ids[update_id]
    def recognized(self,update_id,text,ahead,continued=False):
        """Shows what was heard; the line stays on top of the status until the end."""
        spoken=' '.join(text.split());spoken=spoken if len(spoken)<=300 else spoken[:299]+'…'
        self.headers[update_id]=f'🎤 «{spoken}»'
        line=('🕓 Продолжаю диалог.' if continued else '🕓 Принял запрос.')+(f' В очереди перед ним: {ahead}.' if ahead else ' Начинаю.')
        if update_id in self.ids:self.bot.edit(self.ids[update_id],self.headers[update_id]+'\n'+line)
    def queued(self,update_id,ahead,continued=False):
        text=('🕓 Продолжаю диалог.' if continued else '🕓 Принял запрос.')+(f' В очереди перед ним: {ahead}.' if ahead else ' Начинаю.')
        self.ids[update_id]=self.bot.send(text)['message_id']
        return self.ids[update_id]
    def summary_queued(self,update_id,name,ahead,period_text=''):
        period_label=period_text or 'за последние 24 часа'
        text=f'🕓 Готовлю сводку «{name}» {period_label} через GLM.'
        if ahead:text+=f' В очереди перед ней: {ahead}.'
        self.ids[update_id]=self.bot.send(text,keyboard={'inline_keyboard':[[
            {'text':'Отменить сводку','callback_data':f'cancel_summary:{update_id}'}]]})['message_id']
        self.summary_jobs.add(update_id)
        return self.ids[update_id]
    def start(self,update_id):
        self.active_id=update_id
        self.progress=Progress(header=self.headers.pop(update_id,None));self.shown=None;self.edited=0.0
        return self.progress
    def refresh(self,update_id):
        id=self.ids.get(update_id)
        if id is None or not self.progress:return
        now=time.monotonic()
        if now-self.edited<self.INTERVAL:return
        text=self.progress.text()
        if text!=self.shown:
            if update_id in self.summary_jobs:
                self.bot.edit(id,text,keyboard={'inline_keyboard':[[
                    {'text':'Отменить сводку','callback_data':f'cancel_summary:{update_id}'}]]})
            else:self.bot.edit(id,text)
            self.shown=text;self.edited=now
    def finish(self,update_id,ok):
        self.summary_jobs.discard(update_id)
        id=self.ids.pop(update_id,None)
        if self.active_id==update_id:
            if id is not None and self.progress:self.bot.edit(id,self.progress.final(ok))
            self.progress=None;self.active_id=None


def button(bot,store,status,update_id,query,owner,running=False):
    """Handles a tap on a button under an answer; only the owner's taps count."""
    message=query.get('message') or {}
    if query.get('from',{}).get('id')!=owner or message.get('chat',{}).get('id')!=owner:
        bot.toast(query['id']);return
    kind,_,rest=str(query.get('data','')).partition(':')
    if kind=='cancel_summary':
        if not approval_required() or message.get('chat',{}).get('type')!='private' or not rest.isdigit():
            bot.toast(query['id']);return
        job_id=int(rest)
        linked=store.db.execute('SELECT 1 FROM dialog_messages WHERE message_id=? AND update_id=?',
                               (message.get('message_id'),job_id)).fetchone()
        from .approval import cancel_direct_job
        if linked and cancel_direct_job(store,job_id,owner,bot.config['bot_id']):
            status.finish(job_id,False)
            bot.edit(message['message_id'],'Сводка отменена. Оставшиеся запросы отправляться не будут.')
            bot.toast(query['id'],'Сводка отменена.')
        else:bot.toast(query['id'],'Сводка уже завершена или недоступна.')
        return
    if kind in ('approve','cancel'):
        if not approval_required() or message.get('chat',{}).get('type')!='private':
            bot.toast(query['id']);return
        from .approval import get_packet,reject_packet
        packet_id,_,token=rest.partition(':')
        if not packet_id.isdigit():bot.toast(query['id']);return
        packet=get_packet(store,int(packet_id))
        if not packet or packet['token']!=token or packet['owner_id']!=owner:
            bot.toast(query['id'],'Этот пакет недоступен.');return
        if kind=='cancel':
            if reject_packet(store,int(packet_id),token,owner):
                store.db.execute("UPDATE jobs SET status='done',answer=NULL WHERE update_id=? AND status IN ('awaiting_approval','running')",(packet['update_id'],));store.db.commit()
                bot.toast(query['id'],'Отправка отменена.')
            else:bot.toast(query['id'],'Пакет уже закрыт.')
            return
        row=store.db.execute('SELECT status FROM jobs WHERE update_id=?',(packet['update_id'],)).fetchone()
        if not row or row['status']!='awaiting_approval':
            bot.toast(query['id'],'Пакет уже закрыт или ещё не показан полностью.');return
        if running:bot.toast(query['id'],'Сейчас выполняется другой запрос. Попробуй позже.');return
        bot.toast(query['id'],'Проверяю пакет и отправляю после подтверждения.')
        return int(packet_id),token,packet['update_id']
    if kind=='remind':
        parent,_,hours=rest.partition(':')
        if parent.isdigit() and not retention.job_live(store,int(parent)):
            bot.toast(query['id'],'Срок хранения этого ответа истёк.');return
        if parent.isdigit() and hours=='custom':
            ask_delay(bot,store,int(parent),message['message_id']);bot.toast(query['id']);return
        if not parent.isdigit() or not hours.isdigit() or int(hours) not in REMIND_HOURS:bot.toast(query['id']);return
        at=schedule(store,int(parent),message['message_id'],int(hours))
        bot.toast(query['id'],f'Напомню в {at} (через {hours} ч)');return
    if kind=='more' and approval_required():
        bot.toast(query['id'],'Напиши уточнение полностью: я подготовлю новый пакет для подтверждения.');return
    if kind=='more' and rest.isdigit():
        parent=int(rest)
        source=store.db.execute('SELECT question,answer FROM jobs WHERE update_id=?',(parent,)).fetchone()
        if not source or not source['question'] or not source['answer']:bot.toast(query['id'],'Ответ не найден.');return
        if not store.job_access_matches(parent):
            bot.toast(query['id'],'Доступ к чатам изменился или ответ создан до настройки доступа. Задай вопрос заново.');return
        busy=store.db.execute('''SELECT 1 FROM jobs j JOIN dialogs d ON d.update_id=j.update_id WHERE d.parent_id=?
          AND j.question=? AND j.status IN ('queued','running')''',(parent,MORE)).fetchone()
        if busy:bot.toast(query['id'],'Уже готовлю подробный ответ.');return
        pending=store.db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running','preparing','awaiting_approval')").fetchone()[0]
        if pending>=3:bot.toast(query['id'],'Очередь занята. Попробуй позже.');return
        store.db.execute('INSERT INTO jobs(update_id,question,status,created) VALUES(?,?,?,?)',(update_id,MORE,'queued',time.time()))
        store.follow_up(update_id,parent);store.db.commit()
        bot.toast(query['id'],'Готовлю подробный ответ.')
        store.link_message(status.queued(update_id,pending,True),update_id);store.db.commit();return
    bot.toast(query['id'])


def resolve_voice(bot,store,status,bot_chat):
    """Turns voice messages into questions once the collector has their transcript."""
    for row in store.db.execute('''SELECT j.update_id,v.date,v.created FROM jobs j JOIN voice_jobs v ON v.update_id=j.update_id
      WHERE j.status='voice' ORDER BY j.update_id''').fetchall():
        id=row['update_id'];problem=None
        if not cloud_transcription_enabled():
            store.db.execute("UPDATE jobs SET status='ready',answer=? WHERE update_id=?",(LOCAL_VOICE,id));store.db.commit()
            if id in status.ids:bot.edit(status.ids.pop(id),'Голосовые отключены в локальном режиме.')
            continue
        found=store.spoken_command(bot_chat,row['date'])
        if found and found['status']=='done' and (found['text'] or '').strip():
            question=found['text'].strip()[:6000]
            pending=store.db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running','preparing','awaiting_approval')").fetchone()[0]
            if pending>=3:problem='Очередь занята. Попробуй позже.'
            else:
                continued=bool(store.db.execute('SELECT 1 FROM dialogs WHERE update_id=?',(id,)).fetchone())
                store.db.execute("UPDATE jobs SET question=?,status='queued' WHERE update_id=?",(question,id));store.db.commit()
                status.recognized(id,question,pending,continued);continue
        elif found and found['status']=='failed':problem='Telegram не смог расшифровать это голосовое. Повтори или напиши текстом.'
        elif store.meta('telegram_premium')=='0':problem='Голосовые команды работают через Telegram Premium аккаунта, а он сейчас не обнаружен. Напиши текстом.'
        elif time.time()-row['created']>VOICE_WAIT:problem='Не дождался расшифровки голосового. Повтори или напиши текстом.'
        if problem:
            store.db.execute("UPDATE jobs SET status='ready',answer=? WHERE update_id=?",(problem,id));store.db.commit()
            if id in status.ids:bot.edit(status.ids.pop(id),'🎤 Голосовое не распознано.')


def deliver(bot,store):
    """Sends ready answers part by part; a restart resumes from the next part."""
    for row in store.db.execute("SELECT * FROM jobs WHERE status='ready' ORDER BY update_id").fetchall():
        if not retention.job_live(store,row['update_id']):continue
        parts=formatted_parts(row['answer'])
        # Buttons go under the last part of a finished answer to a question.
        buttons=answer_keyboard(row['update_id']) if row['question'] and not row['error'] else None
        for i in range(row['delivery_part'],len(parts)):
            current=store.db.execute('SELECT status,answer FROM jobs WHERE update_id=?',(row['update_id'],)).fetchone()
            if not retention.job_live(store,row['update_id']) or not current or current['status']!='ready' or current['answer']!=row['answer']:
                break
            sent=bot.send(parts[i],formatted=True,keyboard=buttons if i==len(parts)-1 else None)
            if not retention.job_live(store,row['update_id']):break
            store.link_message(sent['message_id'],row['update_id'])
            store.db.execute("UPDATE jobs SET delivery_part=? WHERE update_id=? AND status='ready'",(i+1,row['update_id']));store.db.commit()
        else:
            store.db.execute("UPDATE jobs SET status='done' WHERE update_id=? AND status='ready'",(row['update_id'],));store.db.commit()


def send_reminders(bot,store):
    for row in store.due_reminders(time.time()):
        if not retention.job_live(store,row['update_id']):continue
        topic=' о вопросе «'+' '.join((row['question'] or '').split())[:80]+'»' if row['question'] else ''
        sent=bot.send('⏰ Напоминание'+topic+'.',reply_to=row['message_id'])
        store.link_message(sent['message_id'],row['update_id'])
        store.db.execute('UPDATE reminders SET sent=1 WHERE id=?',(row['id'],));store.db.commit()


def status_text(store):
    s=store.status(scoped=True) if approval_required() else store.status()
    return (f"Диалогов в базе: {s['chats']}. История загружена: {s['backfilled']}/{s['chats']}.\n"
      f"Сообщений: {s['messages']:,}. Ошибок чатов: {s['errors']}.\n"
      f"Сборщик: {'работает' if s['heartbeat'] and time.time()-float(s['heartbeat'])<120 else 'нет свежего сигнала'}.\n"
      f"Часовой пояс: {get_timezone().key}.\n"
      f"Хранение сообщений: последние {retention.hours(store) or 72} часа. Сводка по теме по умолчанию — за 24 часа.\n"+
      ('Аналитика: GLM-5.3 Flash через Z.ai. /summary по теме — сразу без предпросмотра; обычные вопросы — с подтверждением; вечерние сводки — по разрешению /digests.\n' if approval_required() else 'Аналитика: локальная модель на Mac; ответы — в Telegram.\n' if local_only() else 'Аналитика: Amp / OpenRouter.\n')+voice_text(store))


def voice_text(store):
    if not cloud_transcription_enabled():return LOCAL_VOICE
    v=store.voice_status();premium=store.meta('telegram_premium')
    state={'1':'','0':' Расшифровка ждёт Telegram Premium на аккаунте.'}.get(premium,' Telegram Premium проверяется.')
    known='' if store.meta('media_kinds') else ' Архив ещё размечается.'
    return (f"Голосовые и видеосообщения: расшифровано {v['done']} из {v['total']}"
      +(f", не удалось {v['failed']}" if v['failed'] else '')+'.'+state+known)


def recover_approval_jobs(store):
    from .approval import recover_packets
    recover_packets(store)
    store.db.execute("UPDATE jobs SET status='ready',answer=?,error='Interrupted' WHERE question IS NOT NULL AND status IN ('queued','preparing','running') AND update_id IN (SELECT update_id FROM analysis_job_topics WHERE dispatch_mode='direct')",
      ('Сводка прервана перезапуском. Запроси её заново через /summary. Автоматического повтора нет.',))
    store.db.execute("UPDATE jobs SET status='ready',answer=?,error='Interrupted' WHERE question IS NOT NULL AND status IN ('queued','preparing','awaiting_approval','running')",
      ('Пакет закрыт после перезапуска. Задай вопрос заново, чтобы проверить новые фрагменты.',))
    store.db.commit()


def prepare_preview(bot,store,row,config):
    """Only a fully delivered plain-text packet receives an approval button."""
    from .approval import create_packet,mark_preview_delivered,TTL
    update_id=row['update_id']
    store.db.execute("UPDATE jobs SET status='preparing' WHERE update_id=?",(update_id,));store.db.commit()
    packet=None
    try:
        from .approval import ensure_schema
        ensure_schema(store)
        topic_job=store.db.execute('SELECT topic_id,topic_revision,since,until FROM analysis_job_topics WHERE update_id=?',
                                   (update_id,)).fetchone()
        extra=({'topic_id':topic_job['topic_id'],'expected_topic_revision':topic_job['topic_revision'],
                'since':topic_job['since'],'until':topic_job['until']}
               if topic_job else {})
        packet=create_packet(store,update_id,row['question'],config['bot_id'],config['owner_id'],**extra)
        count=len(packet['preview_parts']);minutes=TTL//60
        bot.send(f"Предпросмотр №{packet['id']}. Частей: {count}. Ничего не отправлено в Z.ai. Подтверждение действует {minutes} мин.")
        for index,part in enumerate(packet['preview_parts'],1):
            if not retention.job_live(store,update_id):
                from .approval import ApprovalError
                raise ApprovalError('Срок хранения исходных сообщений истёк. Запроси новую сводку.')
            bot.send(f"Предпросмотр №{packet['id']}, часть {index}/{count}\n\n"+part,formatted=False)
        mark_preview_delivered(store,packet['id'])
        bot.send(f"Пакет №{packet['id']} · {packet['hash'][:12]} — всё, что получит Z.ai / GLM-5.3 Flash. Проверь все {count} частей. Подтверждение действует {minutes} мин с создания пакета.",
          keyboard={'inline_keyboard':[[{'text':'Отправить в GLM','callback_data':f"approve:{packet['id']}:{packet['token']}"},
            {'text':'Отменить','callback_data':f"cancel:{packet['id']}:{packet['token']}"}]]})
        store.db.execute("UPDATE jobs SET status='awaiting_approval' WHERE update_id=?",(update_id,));store.db.commit()
        return packet
    except Exception as error:
        from .approval import ApprovalError
        problem=str(error) if isinstance(error,(ScopeError,ApprovalError,chat_settings.SettingsError)) else 'Предпросмотр не удалось показать полностью. Отправка в GLM отменена; задай вопрос заново.'
        if packet:
            from .approval import reject_packet
            reject_packet(store,packet['id'],packet['token'],config['owner_id'])
        store.db.execute("UPDATE jobs SET status='ready',answer=?,error='PreviewFailed' WHERE update_id=?",
          (problem,update_id));store.db.commit()
        return None


def queue_topic_summary(bot,store,status,update_id,topic_id,period_text=''):
    """Keep topic identity/version separate from question parsing and model text."""
    if not approval_required():
        bot.send('Сводки по темам доступны в режиме GLM. Настройки темы сохранены.')
        return
    from .approval import ensure_schema
    ensure_schema(store)
    try:
        now=time.time()
        since,until=summary_window(period_text,now)
        question=SUMMARY_QUESTION if not period_text else ('Сделай короткую выжимку за указанный период: '+period_text+'. '+
          'Следуй критериям темы, выдели полезные находки и мысли участников с источниками. Не заполняй ответ шумом.')
        with store.db:
            store.db.execute('BEGIN IMMEDIATE')
            if store.db.execute('SELECT 1 FROM jobs WHERE update_id=?',(update_id,)).fetchone():
                return
            topic=chat_settings.topic_snapshot(store,topic_id)
            if not topic or not topic['chat_ids']:
                raise chat_settings.SettingsError('В теме пока нет разрешённых чатов. Выберите их через /topics.')
            pending=store.db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running','preparing','awaiting_approval')").fetchone()[0]
            if pending>=3:
                raise chat_settings.SettingsError('Очередь занята. Попробуйте запросить сводку позже.')
            store.db.execute('INSERT INTO jobs(update_id,question,status,created) VALUES(?,?,?,?)',
                             (update_id,question,'queued',now))
            store.db.execute('INSERT INTO analysis_job_topics(update_id,topic_id,topic_revision,since,until,dispatch_mode,owner_id,bot_id) VALUES(?,?,?,?,?,?,?,?)',
                             (update_id,topic_id,str(topic['revision']),since,until,'direct',bot.config['owner_id'],bot.config['bot_id']))
        store.link_message(status.summary_queued(update_id,topic['name'],pending,period_text),update_id);store.db.commit()
    except (chat_settings.SettingsError,ValueError) as error:
        bot.send(str(error))


def find_topic(store,name):
    """Names are exact (case/е/ё insensitive); a stable numeric ID also works."""
    def normalized_name(value):
        return unicodedata.normalize('NFKC',value.strip()).casefold().replace('ё','е')
    normalized=normalized_name(name)
    topics=chat_settings.list_topics(store)
    named=[topic for topic in topics if normalized_name(topic['name'])==normalized]
    if named:return named[0]
    if normalized.isdecimal() and len(normalized)<=10:
        return next((topic for topic in topics if topic['id']==int(normalized)),None)
    return None


def summary_target(store,text):
    """Exact full topic name wins; otherwise split at the longest name/ID."""
    topic=find_topic(store,text)
    if topic:return topic,''
    words=text.split()
    for end in range(len(words)-1,0,-1):
        topic=find_topic(store,' '.join(words[:end]))
        if topic:return topic,' '.join(words[end:])
    return None,''


def apply_picker_action(action,bot,store,status,update_id):
    if action and 'topic_id' in action:
        queue_topic_summary(bot,store,status,update_id,action['topic_id'])



def request_error(error):
    from .approval import ApprovalError
    from .glm_api import GLMError
    if isinstance(error,(ScopeError,ApprovalError,GLMError)):return str(error)
    if approval_required():
        return 'Не удалось получить ответ GLM. Автоматического повтора нет: задай вопрос заново для нового подтверждения.'
    return 'Не удалось завершить обработку. Это техническая ошибка; ограничений на число чтений нет. Запрос сохранён.'


def main():
    os.umask(0o077)
    get_timezone()  # Validate configuration before contacting external services.
    data=data_dir()
    data.mkdir(parents=True,exist_ok=True)
    lock=(data/'bot.lock').open('w');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    from . import credentials
    config=credentials.bot_config()
    key=credentials.key('zai') if approval_required() else None if local_only() else credentials.key('openrouter')
    bot=Bot(config);store=Store(data/'messages.sqlite3')
    if approval_required():store.require_selected_storage(config['bot_id'])
    retention.ensure_policy(store,hours=72)
    me=bot.call('getMe');assert me['id']==config['bot_id']
    assert not bot.call('getWebhookInfo').get('url'),'Unexpected webhook; refusing to change it'
    try:
        configure_menu(bot)
        store.set_meta('bot_menu_updated',time.time())
    except RuntimeError:log.warning('Command menu update failed; typed commands remain available')
    if approval_required():recover_approval_jobs(store)
    digests.recover(store)
    # An interrupted request is never automatically re-billed.
    store.db.execute("UPDATE jobs SET status='ready',answer=? WHERE status='running'",
      ('Запрос прерван перезапуском. Отправь его ещё раз, если ответ всё ещё нужен.',))
    store.db.commit()
    pool=ThreadPoolExecutor(max_workers=1);running=None;status=StatusMessages(bot)
    digest_future=None;digest_slot=None
    while True:
        try:
            retention.prune(store)
            if digest_future and digest_future.done():
                try: digest_future.result()
                except Exception as error:
                    log.warning('digest failed type=%s',type(error).__name__)
                    digests.fail_run(store,digest_slot)
                digest_future=None
            if running and running[1].done():
                id,future=running
                try:
                    answer,usage=future.result();error=None
                    with (data/'usage.jsonl').open('a') as usage_log:
                        usage_log.write(json.dumps({'update_id':id,'time':time.time(),'usage':usage})+'\n')
                except Exception as e:
                    # No exception repr containing URLs, tokens or conversation data in logs.
                    error=type(e).__name__;answer=request_error(e)
                    from .approval import ApprovalError
                    if not isinstance(e,(ApprovalError,ScopeError,chat_settings.SettingsError)):
                        log.warning('request failed update=%s type=%s',id,error)
                live=retention.job_live(store,id)
                status.finish(id,error is None and live)
                if live:
                    store.db.execute("UPDATE jobs SET status='ready',answer=?,error=? WHERE update_id=? AND status='running'",(answer,error,id));store.db.commit()
                running=None
            deliver(bot,store)
            if approval_required():
                digests.deliver(bot,store)
            if not running and not digest_future:
                row=store.db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY update_id LIMIT 1").fetchone()
                if row and approval_required():
                    direct=store.db.execute("SELECT 1 FROM analysis_job_topics WHERE update_id=? AND dispatch_mode='direct'",(row['update_id'],)).fetchone()
                    if direct:
                        from .approval import execute_direct_topic
                        progress=status.start(row['update_id'])
                        running=(row['update_id'],pool.submit(execute_direct_topic,data/'messages.sqlite3',key,row['update_id'],config['owner_id'],config['bot_id'],progress))
                    else:
                        prepare_preview(bot,store,row,config)
                elif row:
                    store.record_job_access(row['update_id'])
                    store.db.execute("UPDATE jobs SET status='running' WHERE update_id=?",(row['update_id'],));store.db.commit()
                    progress=status.start(row['update_id'])
                    running=(row['update_id'],pool.submit(ask,data/'messages.sqlite3',key,row['question'],config['bot_id'],progress,store.dialog(row['update_id'],required_revision=store.access_revision())))
                elif approval_required():
                    digest_slot=digests.due_run(store)
                    if digest_slot is not None:
                        digest_future=pool.submit(digests.execute,data/'messages.sqlite3',key,digest_slot)
            if running:status.refresh(running[0])
            send_reminders(bot,store)
            resolve_voice(bot,store,status,config['bot_id'])
            listening=store.db.execute("SELECT 1 FROM jobs WHERE status='voice'").fetchone()
            answer_ready=store.db.execute("SELECT 1 FROM jobs WHERE status='ready' LIMIT 1").fetchone()
            digest_delivering=store.db.execute("SELECT 1 FROM digest_runs WHERE state='ready' LIMIT 1").fetchone()
            updates=bot.call('getUpdates',offset=int(store.meta('bot_offset','0')),timeout=1 if running or digest_future or digest_delivering or listening or answer_ready else 20,allowed_updates=['message','callback_query'])
            store.set_meta('bot_heartbeat',time.time())
            for update in updates:
                id=update['update_id'];message=update.get('message',{})
                if update.get('callback_query'):
                    if not store.db.execute('SELECT 1 FROM jobs WHERE update_id=?',(id,)).fetchone():
                        if digest_ui.handle_callback(bot,store,update['callback_query'],config['owner_id'],approval_required()):
                            store.set_meta('bot_offset',id+1);continue
                        action=chat_picker.handle_callback(bot,store,update['callback_query'],config['owner_id'],config['bot_id'])
                        if action is not None:
                            apply_picker_action(action,bot,store,status,id)
                            store.set_meta('bot_offset',id+1);continue
                        approved=button(bot,store,status,id,update['callback_query'],config['owner_id'],bool(running or digest_future))
                        if approved:
                            packet_id,token,job_id=approved
                            from .approval import execute_approved
                            claimed=store.db.execute("UPDATE jobs SET status='running' WHERE update_id=? AND status='awaiting_approval'",(job_id,)).rowcount;store.db.commit()
                            if claimed and retention.job_live(store,job_id):
                                status.start(job_id)
                                running=(job_id,pool.submit(execute_approved,data/'messages.sqlite3',key,packet_id,token,config['owner_id'],config['bot_id']))
                elif authorized(message,config['owner_id']):
                    text=message.get('text','').strip()
                    existing=store.db.execute('SELECT 1 FROM jobs WHERE update_id=?',(id,)).fetchone()
                    if not existing:
                        if digest_ui.handle_message(bot,store,message,config['owner_id'],approval_required()):
                            store.set_meta('bot_offset',id+1);continue
                        action=chat_picker.handle_message(bot,store,message,config['owner_id'],config['bot_id'])
                        if action is not None:
                            apply_picker_action(action,bot,store,status,id)
                            store.set_meta('bot_offset',id+1);continue
                        if text and text.split()[0].split('@')[0]=='/summary' and len(text.split(maxsplit=1))==2:
                            topic,period_text=summary_target(store,text.split(maxsplit=1)[1])
                            if topic:queue_topic_summary(bot,store,status,id,topic['id'],period_text)
                            else:bot.send('Тема не найдена. Откройте /topics или укажите точное название после /summary.')
                            store.set_meta('bot_offset',id+1);continue
                    if not existing and text and custom_reminder(bot,store,message,text):
                        store.set_meta('bot_offset',id+1);continue
                    if not existing:
                        cmd=text.split()[0].split('@')[0] if text else ''
                        answer=None;question=None
                        if cmd in ('/start','/help'):answer=help_text()
                        elif cmd=='/status':answer=status_text(store)
                        elif cmd in ('/chats','/findchat','/allowed','/allow','/deny'):answer=access_command(store,text,config['bot_id'])
                        elif cmd=='/summary':answer='Выбери тему через /topics или напиши /summary название темы.'
                        elif cmd=='/ask':question=text.partition(' ')[2].strip() or None;answer=None if question else 'После /ask напиши вопрос.'
                        elif text.startswith('/'):answer='Неизвестная команда. /help — помощь.'
                        elif text:question=text
                        elif not cloud_transcription_enabled() and (message.get('voice') or message.get('video_note')):answer=LOCAL_VOICE
                        elif message.get('voice') or message.get('video_note'):
                            # The collector transcribes it through the owner's Telegram Premium.
                            store.db.execute("INSERT INTO jobs(update_id,status,created) VALUES(?,'voice',?)",(id,time.time()))
                            store.db.execute('INSERT INTO voice_jobs VALUES(?,?,?)',(id,message['date'],time.time()))
                            store.link_message(message['message_id'],id);store.continue_dialog(id,message.get('reply_to_message'))
                            store.link_message(status.listening(id),id);store.db.commit()
                            store.set_meta('bot_offset',id+1);continue
                        else:answer='Отправь вопрос текстом.'
                        pending=store.db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running','preparing','awaiting_approval')").fetchone()[0]
                        if question and (pending>=3 or len(question)>6000):
                            question=None;answer='Очередь занята или запрос длиннее 6000 символов. Попробуй позже или сократи вопрос.'
                        store.db.execute('INSERT INTO jobs(update_id,question,status,answer,created) VALUES(?,?,?,?,?)',
                          (id,question,'queued' if question else 'ready',answer,time.time()))
                        # A reply to any message of an earlier question continues that dialog.
                        store.link_message(message['message_id'],id)
                        continued=bool(question) and not approval_required() and store.continue_dialog(id,message.get('reply_to_message'))
                        store.db.commit()
                        if question:store.link_message(status.queued(id,pending,continued),id);store.db.commit()
                store.set_meta('bot_offset',id+1)
        except Exception as e:
            log.warning('bot iteration failed type=%s',type(e).__name__);time.sleep(5)

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    main()
