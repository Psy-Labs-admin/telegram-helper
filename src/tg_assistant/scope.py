import json,re,time
from datetime import datetime
from .dates import get_timezone, period

BUNDLE_CHARS=500000

class ScopeError(RuntimeError):pass

def resolve_scope(store,question,bot_id):
    snapshot=json.loads(store.meta('telegram_folders','{}'));folders=snapshot.get('folders',[])
    excluded={777000,bot_id};names=[]
    if re.search(r'папк',question,re.I) and re.search(r'исключ|кроме|не\s+чита|без',question,re.I):
        for f in folders:
            if re.search(r'(?<!\w)'+re.escape(f['title'])+r'(?!\w)',question,re.I):
                names.append(f['title']);excluded.update(f['chat_ids'])
        if not names:raise ScopeError('Не удалось определить исключаемую папку. Укажи её точное название; сообщения не читались.')
        if time.time()-snapshot.get('updated',0)>900:raise ScopeError('Состав папок устарел. Сборщик обновляет его; запрос безопасно остановлен до чтения сообщений.')
    allowed=tuple(chat for chat in store.allowed_chats() if chat not in excluded)
    return {'excluded':tuple(sorted(excluded)),'allowed':allowed,'access_revision':store.access_revision(),
      'excluded_folders':names,'folders_updated':snapshot.get('updated')}

def _link(chat,id,username,channel):
    if username and channel:return f'https://t.me/{username}/{id}'
    if channel and str(chat).startswith('-100'):return f'https://t.me/c/{str(chat)[4:]}/{id}'
    return None

def period_bundle(store,question,scope,now=None):
    """Messages of the period named in the question, up to BUNDLE_CHARS, in a compact
    form: chat titles live once in `chats`, which also shows per-chat coverage. A
    period too large to fit keeps its newest messages; older ones are left to read."""
    try:found=period(question,now)
    except ValueError as error:raise ScopeError(str(error)) from error
    if not found:return None
    label,start,end=found;start=start.timestamp();until=end.timestamp()
    tz=get_timezone()
    excluded=scope['excluded'];predicate,selected=store.chat_filter(excluded,scope.get('allowed'))
    where=' WHERE m.deleted=0 AND m.date>=? AND m.date<? AND '+predicate
    params=[start,until,*selected]
    # Count coverage without loading the whole archive into memory.
    counts=store.db.execute('''SELECT c.id chat_id,c.title,count(*) messages
      FROM messages m JOIN chats c ON c.id=m.chat_id'''+where+' GROUP BY c.id',params).fetchall()
    chats={r['chat_id']:{**dict(r),'returned':0} for r in counts}
    rows=store.db.execute('''SELECT m.chat_id,m.id,m.date,m.text,m.reply_to,m.outgoing,c.title,c.username,c.is_channel,
      t.text transcript FROM messages m JOIN chats c ON c.id=m.chat_id
      LEFT JOIN transcripts t ON t.chat_id=m.chat_id AND t.id=m.id AND t.status=?
      '''+where+' ORDER BY m.date DESC,m.chat_id DESC,m.id DESC',['done',*params])
    messages=[];chars=0
    for row in rows:
        chat=row['chat_id'];m={'chat_id':chat,'id':row['id'],'date':datetime.fromtimestamp(row['date'],tz).isoformat(timespec='minutes'),'text':row['text']}
        if link:=_link(chat,row['id'],row['username'],row['is_channel']):m['link']=link
        if row['reply_to'] is not None:m['reply_to']=row['reply_to']
        if row['outgoing']:m['out']=1
        if row['transcript']:m['transcript']=row['transcript']
        size=len(json.dumps(m,ensure_ascii=False))
        if chars+size>BUNDLE_CHARS:break
        chars+=size;messages.append(m);chats[chat]['returned']+=1
    messages.reverse()
    rows.close()
    total=sum(c['messages'] for c in chats.values());complete=len(messages)==total
    return {'scope':label,'timezone':tz.key,'since':start,'until':until,
      'excluded_folders':scope['excluded_folders'],'excluded_chats':len(excluded)-2,'total_messages':total,
      'collection':store.status(scoped=True,excluded=excluded,allowed=scope.get('allowed')),
      'returned':len(messages),'complete':complete,
      'chats':sorted(chats.values(),key=lambda c:(-c['messages'],c['chat_id'])),'messages':messages,
      'instruction':'Это первичные сообщения за указанный период, а не готовая выжимка. chats — название и активность каждого чата за период; '
        f'в messages чат указан через chat_id, date — местное время {tz.key} в ISO-формате, out=1 — сообщение отправил владелец, '
        'transcript — расшифровка голосового или видеосообщения. '
        'При complete=true переданы все сохранённые сообщения периода в разрешённых чатах, но это не гарантия полноты загрузки: учитывай collection.history_since и backfilled. '
        'При complete=false в пакете самые свежие сообщения; более ранние дочитай через read_messages в чатах, где returned меньше messages, передавая since и until этого пакета. '
        'Дополнительные инструменты нужны только для недостающего контекста. Отделяй отправленный офер от обсуждений и планов отправить.'}

def activity_map(store,scope,days=7):
    """Chats with recent messages, most active first: replaces paging through list_chats."""
    since=time.time()-days*86400;predicate,selected=store.chat_filter(scope['excluded'],scope.get('allowed'));tz=get_timezone()
    rows=store.db.execute('''SELECT c.id,c.title,c.kind,count(*) messages,max(m.date) last
      FROM messages m JOIN chats c ON c.id=m.chat_id WHERE c.active=1 AND m.deleted=0 AND m.date>=?
      AND '''+predicate+' GROUP BY c.id ORDER BY messages DESC,c.id',[since,*selected]).fetchall()
    total=store.db.execute('SELECT count(*) FROM chats c WHERE active=1 AND '+predicate,selected).fetchone()[0]
    return {'scope':'activity','days':days,'active_chats':len(rows),'total_chats':total,
      'chats':[{'id':r['id'],'title':r['title'],'kind':r['kind'],'messages':r['messages'],
        'last':datetime.fromtimestamp(r['last'],tz).isoformat(timespec='minutes')} for r in rows],
      'instruction':f'Карта активности чатов за последние {days} дней, уже собранная сервером: id, название, число сообщений и время последнего. '
        'Используй её вместо list_chats и читай нужные чаты через read_messages по id. '
        'list_chats нужен только для другого периода или поиска чата по названию.'}
