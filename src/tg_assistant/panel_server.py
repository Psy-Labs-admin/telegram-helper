"""Loopback-only, authenticated settings and completed-summary local views."""
import json
import re
import secrets
import sqlite3
import socketserver
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from zoneinfo import ZoneInfo

from . import chat_settings, digests, forum
from .store import Store

MAX_BODY = 128 * 1024
REVIEW_TTL = 900
MAX_REVIEWS = 100
CATALOG_FIELDS = 'id,title,kind,username,active'
ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/panel.css': ('panel.css', 'text/css; charset=utf-8'),
          '/panel.js': ('panel.js', 'application/javascript; charset=utf-8')}
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"


class PanelError(ValueError):
    def __init__(self, text, status=400):
        super().__init__(text); self.status = status


def _initialized(path):
    path = Path(path)
    if not path.is_file():
        raise PanelError('Сначала завершите локальную настройку архива.')
    try:
        db = sqlite3.connect('file:' + quote(str(path.resolve()), safe='/') + '?mode=ro', uri=True)
        try:
            rows = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('selected_storage','collector_bot_id')"))
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if (rows.get('selected_storage') != '1' or not rows.get('collector_bot_id') or
                    int(rows['collector_bot_id']) == 0 or not {'chats','messages','allowed_chats','chat_topics','topic_chats','auto_chat_preferences'} <= tables):
                raise PanelError('Сначала завершите локальную настройку архива.')
        finally:
            db.close()
    except (sqlite3.Error, TypeError, ValueError):
        raise PanelError('Сначала завершите локальную настройку архива.') from None
    return path.resolve()


def _normalize(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().replace('ё', 'е').split())


def _query(text):
    text = text.strip()
    if len(text) > 120:
        raise PanelError('Поисковый запрос должен быть не длиннее 120 символов.')
    if re.match(r'(?i)^(?:https?://)?(?:t\.me|telegram\.me)/', text):
        url = urlsplit(text if '://' in text else 'https://' + text)
        handle = url.path.strip('/')
        if url.query or url.fragment or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', handle):
            return None
        return '@' + handle
    if '://' in text or text.startswith(('tg:', '+')):
        return None
    return text


def _ids(value):
    if not isinstance(value, list) or len(value) > 10000 or any(type(id) is not int for id in value):
        raise PanelError('Некорректный список чатов.')
    return sorted(set(value))


def _catalog(store):
    bot_id = int(store.meta('collector_bot_id'))
    allowed = set(store.allowed_chats()); auto = set(chat_settings.auto_chat_ids(store)); memberships = {}
    for row in store.db.execute('SELECT topic_id,chat_id FROM topic_chats ORDER BY topic_id'):
        memberships.setdefault(row['chat_id'], []).append(row['topic_id'])
    chats = [dict(row, active=bool(row['active']), allowed=row['id'] in allowed,
                 auto=row['id'] in auto, topic_ids=memberships.get(row['id'], []))
            for row in store.db.execute('SELECT ' + CATALOG_FIELDS + ' FROM chats WHERE id NOT IN (777000,?) ORDER BY id', (bot_id,))]
    for chat in chats:
        restricted = forum.source(store, chat['id'])
        if restricted:
            chat['forum_topic'] = {'id': restricted['topic_id'],
                                   'title': restricted['verified_title'] or restricted['title'],
                                   'state': restricted['state']}
    return chats


def _schedule(store, topics, timezone):
    exists = store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='digest_config'").fetchone()
    config = store.db.execute('SELECT enabled,grant_json FROM digest_config WHERE id=1').fetchone() if exists else None
    state = 'off'
    if config and config['enabled']:
        work = sorted(chat_settings.auto_chat_ids(store))
        grant_topics = [dict(chat_settings.get_topic(store, t['id']), chat_ids=sorted(set(t['chat_ids']) & set(work))) for t in topics if set(t['chat_ids']) & set(work)]
        expected = dict(topics=grant_topics, work_chats=work, access_revision=store.access_revision(),
                        settings_revision=chat_settings.revision(store), timezone=timezone, hour=21,
                        endpoint=chat_settings.ENDPOINT, model=chat_settings.MODEL, max_calls=digests.MAX_CALLS,
                        max_input_chars=digests.MAX_INPUT_CHARS, max_output_tokens=digests.MAX_OUTPUT_TOKENS,
                        period='previous_24_hours', first_period='previous_24_hours', schema=1)
        try:
            active = json.loads(config['grant_json']) == expected
        except (ValueError, TypeError):
            active = False
        state = 'active' if active else 'needs_confirmation'
    return {'state': state, 'hour': 21, 'timezone': timezone}


def _state(store, timezone):
    topics = [dict(id=t['id'], name=t['name'], prompt=t['prompt'], chat_ids=list(chat_settings.topic_chat_ids(store,t['id']))) for t in chat_settings.list_topics(store)]
    return dict(revision=chat_settings.revision(store), access_revision=store.access_revision(), topics=topics,
                chats=_catalog(store), schedule=_schedule(store,topics,timezone), busy=store.settings_busy())


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        # This listener only accepts a numeric loopback address. HTTPServer's
        # reverse DNS lookup can block startup on hosts without local PTR DNS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                body = '{"error":"Панель занята. Повторите позже."}'.encode('utf-8')
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
            finally:
                self.close_request(request)
            return
        try:
            super().process_request(request,client_address)
        except Exception:
            self.slots.release(); raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request,client_address)
        finally:
            self.slots.release()

    def get_request(self):
        sock,address=super().get_request(); sock.settimeout(5); return sock,address

    def handle_error(self, request, client_address):
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version = 'LocalPanel'
    sys_version = ''

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._json({'error':'Некорректный запрос.'},code)

    def _send(self, body, content_type, status=200):
        self.send_response(status)
        for key,value in (('Content-Type',content_type),('Content-Length',str(len(body))),
                          ('Cache-Control','no-store'),('Referrer-Policy','no-referrer'),
                          ('Content-Security-Policy',CSP),('X-Content-Type-Options','nosniff'),
                          ('X-Frame-Options','DENY')):
            self.send_header(key,value)
        self.end_headers(); self.wfile.write(body)

    def _json(self, value, status=200):
        self._send(json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8'),'application/json; charset=utf-8',status)

    def _boundary(self, api=False, post=False):
        if self.headers.get_all('Host') != [self.server.host]:
            raise PanelError('Недопустимый адрес панели.',400)
        origins=self.headers.get_all('Origin')
        if origins is not None and origins != [self.server.origin] or post and origins != [self.server.origin]:
            raise PanelError('Запрос из другого окна или сайта запрещён.',400)
        if api:
            auth=self.headers.get_all('Authorization')
            if not auth or len(auth)!=1 or not secrets.compare_digest(auth[0],'Bearer '+self.server.token):
                raise PanelError('Нет доступа к локальной панели.',401)

    def _body(self):
        if self.headers.get_all('Content-Type') != ['application/json'] or self.headers.get('Transfer-Encoding'):
            raise PanelError('Нужен запрос в формате JSON.')
        lengths=self.headers.get_all('Content-Length')
        if not lengths or len(lengths)!=1 or not re.fullmatch(r'\d+',lengths[0]):
            raise PanelError('Некорректный размер запроса.')
        size=int(lengths[0])
        if size>MAX_BODY:
            raise PanelError('Запрос слишком большой.')
        try:
            body=json.loads(self.rfile.read(size).decode('utf-8'))
        except (ValueError,UnicodeError):
            raise PanelError('Некорректный JSON.') from None
        if not isinstance(body,dict):
            raise PanelError('Некорректные параметры запроса.')
        return body

    def _with_store(self, action):
        store=Store(self.server.db_path)
        try:
            return action(store)
        finally:
            store.db.close()

    def _read(self, store, action):
        with store.db:
            store.db.execute('BEGIN')
            return action()

    def do_GET(self):
        try:
            parsed=urlsplit(self.path); path=parsed.path
            self._boundary(api=path.startswith('/api/'))
            if path=='/api/health':
                self._json({'ok':True,'app':'telegram-reader-panel','version':1}); return
            if path in ASSETS:
                filename,content_type=ASSETS[path]; root=Path(__file__).with_name('panel_static')
                asset=root/filename
                if asset.is_symlink() or not asset.is_file():
                    raise PanelError('Файл панели недоступен.',404)
                self._send(asset.read_bytes(),content_type); return
            if path=='/api/state':
                result=self._with_store(lambda store:self._read(store,lambda:_state(store,self.server.timezone)))
            elif path=='/api/reports':
                params=parse_qs(parsed.query,keep_blank_values=True)
                if (set(params) != {'topic_id'} or len(params['topic_id']) != 1
                        or not re.fullmatch(r'[1-9][0-9]{0,12}',params['topic_id'][0])):
                    raise PanelError('Выберите тему для результатов.')
                from . import report_results
                topic_id=int(params['topic_id'][0])
                def reports(store):
                    if chat_settings.get_topic(store,topic_id) is None:
                        raise PanelError('Тема не найдена.',404)
                    return {'reports':report_results.list_reports(store,topic_id)}
                result=self._with_store(lambda store:self._read(store,lambda:reports(store)))
            elif path=='/api/report':
                params=parse_qs(parsed.query,keep_blank_values=True)
                if (set(params) != {'report_id'} or len(params['report_id']) != 1
                        or not re.fullmatch(r'[A-Za-z0-9:._-]{1,160}',params['report_id'][0])):
                    raise PanelError('Выберите сводку.')
                from . import report_results, opportunity_actions
                def report(store):
                    valid=report_results.get_validated(store,params['report_id'][0])
                    if valid is not None:
                        return opportunity_actions.annotate(store,valid)
                    result=report_results.get_report(store,params['report_id'][0])
                    if result is None:
                        raise PanelError('Сводка не найдена.',404)
                    return result
                result=self._with_store(lambda store:self._read(store,lambda:report(store)))
            elif path=='/api/opportunities':
                params=parse_qs(parsed.query,keep_blank_values=True)
                if (set(params) != {'topic_id'} or len(params['topic_id']) != 1
                        or not re.fullmatch(r'[1-9][0-9]{0,12}',params['topic_id'][0])):
                    raise PanelError('Выберите тему для таблицы.')
                from .opportunity_view import latest
                topic_id=int(params['topic_id'][0])
                def projection(store):
                    if chat_settings.get_topic(store,topic_id) is None:
                        raise PanelError('Тема не найдена.',404)
                    return latest(store,topic_id)
                result=self._with_store(lambda store:self._read(store,lambda:projection(store)))
            elif path=='/api/search':
                params=parse_qs(parsed.query,keep_blank_values=True)
                if set(params)-{'q'} or len(params.get('q',['']))!=1:
                    raise PanelError('Некорректный поисковый запрос.')
                query=_query(params.get('q',[''])[0])
                def search(store):
                    rows=[] if query is None else store.search_chat_metadata(query,excluded=(777000,int(store.meta('collector_bot_id'))))
                    return {'ids':[row['id'] for row in rows],'similar':bool(rows and rows[0].get('search_match')=='similar')}
                result=self._with_store(lambda store:self._read(store,lambda:search(store)))
            else:
                raise PanelError('Адрес не найден.',404)
            self._json(result)
        except PanelError as error:
            self._json({'error':str(error)},error.status)
        except Exception:
            self._json({'error':'Не удалось прочитать настройки панели.'},400)

    def do_POST(self):
        try:
            path=urlsplit(self.path).path
            self._boundary(api=True,post=True); body=self._body()
            if path=='/api/close':
                if body:
                    raise PanelError('Некорректные параметры запроса.')
                self._json({'ok':True})
                threading.Thread(target=self.server.shutdown,daemon=True).start(); return
            result=self._with_store(lambda store:self._post(store,path,body))
            self._json(result)
        except PanelError as error:
            self._json({'error':str(error)},error.status)
        except chat_settings.SettingsError as error:
            self._json({'error':str(error)},409)
        except Exception:
            self._json({'error':'Не удалось изменить настройки панели.'},400)

    def _post(self, store, path, body):
        if path=='/api/opportunity-action':
            from . import opportunity_actions
            try:
                return opportunity_actions.update(store,body)
            except opportunity_actions.ActionError as error:
                raise PanelError(str(error),error.status) from None
        if path=='/api/resolve':
            if set(body)!={'text'} or not isinstance(body['text'],str):
                raise PanelError('Введите список чатов.')
            lines=[line.strip() for line in body['text'].splitlines() if line.strip()]
            if len(lines)>100:
                raise PanelError('Можно вставить не более 100 строк.')
            def resolve():
                catalog=_catalog(store); lookup={c['id']:c for c in catalog}; results=[]
                for line in lines:
                    query=_query(line); rows=[] if query is None else store.search_chat_metadata(query,excluded=(777000,int(store.meta('collector_bot_id'))))
                    exact=[] if query is None else [c for c in catalog if query==str(c['id']) or _normalize(query)==_normalize(c['title'] or '') or query.startswith('@') and _normalize(query[1:])==_normalize(c['username'] or '')]
                    matches=exact if exact else rows
                    results.append({'query':line,'matches':[lookup[c['id']] for c in matches[:8]],'exact':len(exact)==1,'truncated':len(matches)>8})
                return {'results':results}
            return self._read(store,resolve)
        if path=='/api/review':
            required={'topic_id','chat_ids','auto_chat_ids','expected_revision','expected_access_revision'}
            if set(body)!=required or type(body['topic_id']) is not int or not isinstance(body['expected_revision'],str) or not isinstance(body['expected_access_revision'],str):
                raise PanelError('Некорректные параметры выбора темы.')
            draft=dict(body,chat_ids=_ids(body['chat_ids']),auto_chat_ids=_ids(body['auto_chat_ids']))
            def review():
                state=_state(store,self.server.timezone)
                if (state['revision']!=draft['expected_revision'] or state['access_revision']!=draft['expected_access_revision'] or state['busy']):
                    raise PanelError('Настройки изменились или анализ ещё выполняется. Обновите панель.',409)
                topic=next((t for t in state['topics'] if t['id']==draft['topic_id']),None)
                if topic is None:
                    raise PanelError('Тема больше не существует.',409)
                lookup={c['id']:c for c in state['chats']}; selected=set(draft['chat_ids']); auto=set(draft['auto_chat_ids'])
                current=set(topic['chat_ids']); allowed={c['id'] for c in state['chats'] if c['allowed']}; current_auto={c['id'] for c in state['chats'] if c['auto']}
                if not selected|auto <= set(lookup) or not auto <= allowed|selected:
                    raise PanelError('Выберите известные чаты. Автосводки доступны после разрешения хранения.')
                def metadata(ids): return [lookup[id] for id in sorted(ids)]
                changed=current^selected; auto_changed=current_auto^auto; new=selected-allowed
                response={'expires_in':REVIEW_TTL,'topic':{'id':topic['id'],'name':topic['name']},
                          'added':metadata(selected-current),'removed':metadata(current-selected),'new_storage':metadata(new),
                          'auto_added':metadata(auto-current_auto),'auto_removed':metadata(current_auto-auto),
                          'affected_topics':[{'id':t['id'],'name':t['name']} for t in state['topics'] if t['id']==topic['id'] and changed or set(t['chat_ids']) & auto_changed],
                          'schedule_will_pause':state['schedule']['state']=='active' and bool(changed or auto_changed or new)}
                draft['approved_new_chat_ids']=sorted(new)
                draft['expected_metadata']=chat_settings.panel_chat_metadata(store,current|selected|current_auto|auto)
                return response,draft
            response,draft=self._read(store,review)
            with self.server.review_lock:
                now=time.monotonic()
                self.server.reviews={token:entry for token,entry in self.server.reviews.items() if entry[0]>now}
                if len(self.server.reviews)>=MAX_REVIEWS:
                    raise PanelError('Слишком много открытых просмотров. Повторите позже.',409)
                token=secrets.token_urlsafe(24); self.server.reviews[token]=(now+REVIEW_TTL,json.dumps(draft,ensure_ascii=False,sort_keys=True))
            response['review_token']=token; return response
        if path=='/api/apply':
            if set(body)!={'review_token'} or not isinstance(body['review_token'],str):
                raise PanelError('Некорректный просмотр изменений.')
            with self.server.review_lock:
                review=self.server.reviews.pop(body['review_token'],None)
            if not review or review[0]<=time.monotonic():
                raise PanelError('Просмотр уже использован или устарел. Проверьте изменения заново.',409)
            draft=json.loads(review[1]); topic_id=draft.pop('topic_id')
            chat_settings.apply_panel_selection(store,topic_id,**draft)
            return self._read(store,lambda:_state(store,self.server.timezone))
        if path=='/api/topics' or re.fullmatch(r'/api/topics/\d+',path):
            if set(body)!={'name','prompt','expected_revision'} or not isinstance(body['expected_revision'],str):
                raise PanelError('Некорректные параметры темы.')
            try:
                chat_settings._name(body['name']); chat_settings._prompt(body['prompt'])
            except chat_settings.SettingsError as error:
                raise PanelError(str(error)) from None
            if path=='/api/topics':
                chat_settings.create_topic(store,body['name'],body['prompt'],expected_revision=body['expected_revision'])
            else:
                chat_settings.update_topic(store,int(path.rsplit('/',1)[1]),name=body['name'],prompt=body['prompt'],expected_revision=body['expected_revision'])
            return self._read(store,lambda:_state(store,self.server.timezone))
        raise PanelError('Адрес не найден.',404)


def make_server(db_path, token, *, port=0, timezone='Europe/Moscow'):
    if not isinstance(token,str) or len(token)<24 or not re.fullmatch(r'[A-Za-z0-9_-]+',token):
        raise PanelError('Недействительный ключ локальной панели.')
    if type(port) is not int or not 0<=port<=65535:
        raise PanelError('Некорректный порт панели.')
    try:
        ZoneInfo(timezone)
    except (ValueError,TypeError,KeyError):
        raise PanelError('Некорректный часовой пояс.') from None
    path=_initialized(db_path)
    server=_Server(('127.0.0.1',port),_Handler)
    server.db_path=path; server.token=token; server.timezone=timezone
    server.host=f'127.0.0.1:{server.server_address[1]}'; server.origin='http://'+server.host
    server.reviews={}; server.review_lock=threading.Lock(); server.slots=threading.BoundedSemaphore(8)
    return server
