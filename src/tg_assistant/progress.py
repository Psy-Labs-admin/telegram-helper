import threading
import time

SCOPES={'today':'за сегодня','yesterday':'за вчера','yesterday-today':'за вчера и сегодня','24h':'за сутки'}


def period_label(scope):
    if scope in SCOPES:return SCOPES[scope]
    if scope and scope[:-1].isdigit():return f'за {scope[:-1]} '+('ч' if scope.endswith('h') else 'дн.')
    return ''


def duration(seconds):
    seconds=int(seconds)
    return f'{seconds//60} мин {seconds%60} с' if seconds>=60 else f'{seconds} с'


def quoted(value,size=40):
    value=' '.join(str(value or '').split())
    return '«'+(value if len(value)<=size else value[:size-1]+'…')+'»'


class Progress:
    """Live state of one running request, filled from the worker thread and
    rendered by the bot into a single status message it keeps editing."""
    def __init__(self,clock=time.monotonic,header=None):
        self.clock=clock;self.started=clock();self.lock=threading.Lock();self.version=0;self.header=header
        self.now='Сейчас: собираю сообщения';self.chats=set();self.searches=0;self.messages=0
        self.summary=None

    def __call__(self,event):
        with self.lock:
            stage=event.get('stage')
            if stage=='prepared':
                if event.get('scope')=='activity':self.now=f"Последний шаг: собрана активность {event.get('chats',0)} чатов"
                else:
                    self.messages+=event.get('messages',0);count=event.get('messages',0)
                    self.now=(f'Последний шаг: найдено {count} сообщений' if event.get('scope')=='search'
                      else f"Последний шаг: собрано {count} сообщений {period_label(event.get('scope'))}".strip())
            elif stage=='tool':
                name=event.get('name')
                if name=='search_messages':self.searches+=1;self.now='Последний шаг: поиск '+quoted(event.get('query'))
                elif name=='read_messages':
                    if event.get('chat_id') is not None:self.chats.add(event['chat_id'])
                    self.now='Последний шаг: прочитан '+quoted(event.get('title') or 'чат')
                elif name=='list_chats':self.now='Последний шаг: '+('поиск чата '+quoted(event['query']) if event.get('query') else 'список чатов')
                else:self.now='Последний шаг: проверка состояния загрузки'
                self.messages+=event.get('messages',0)
            elif stage=='summary_plan':
                self.summary={'messages':event['messages'],'total':event['batches'],'completed':0,'retries':0}
                self.now='Сейчас: анализирую сообщения через GLM'
            elif stage=='summary_batch' and self.summary is not None:
                self.summary.update(completed=event['completed'],total=event['total'],retries=event['retries'])
                self.now=('Сейчас: повторяю части с временными ошибками' if event['retries']
                          else 'Сейчас: анализирую сообщения через GLM')
            elif stage=='answer':self.now='Сейчас: оформляю ответ'
            self.version+=1

    def seen(self):
        parts=[]
        if self.chats:parts.append(f'чатов: {len(self.chats)}')
        if self.messages:parts.append(f'сообщений: {self.messages}')
        if self.searches:parts.append(f'поисков: {self.searches}')
        return ', '.join(parts)

    def text(self):
        with self.lock:
            lines=[f'⏳ Готовлю ответ · {duration(self.clock()-self.started)}',self.now]
            if self.summary is not None:
                info=self.summary
                lines.append(f"В плане: {info['messages']} сообщений · {info['total']} частей")
                lines.append(f"Успешно обработано частей: {info['completed']} из {info['total']}")
                if info['retries']:lines.append(f"Повторных попыток: {info['retries']}")
            if seen:=self.seen():lines.append('Просмотрено — '+seen)
            return '\n'.join(([self.header] if self.header else [])+lines)

    def final(self,ok):
        with self.lock:
            spent=duration(self.clock()-self.started);seen=self.seen()
            line=f'⚠️ Не удалось подготовить ответ ({spent}).' if not ok else f'✅ Ответ готов за {spent}'+(f' · {seen}' if seen else '')
            if ok and self.summary is not None:
                info=self.summary
                label='✅ Сводка готова' if info['completed']==info['total'] else '⚠️ Сводка готова частично'
                line=f"{label} за {spent} · частей: {info['completed']} из {info['total']}"
            return self.header+'\n'+line if self.header else line
