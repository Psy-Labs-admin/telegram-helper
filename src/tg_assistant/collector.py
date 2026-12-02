import asyncio
import fcntl
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError, RPCError
from tg_assistant.config import load_settings
from telethon.tl.functions.messages import GetForumTopicsByIDRequest
from telethon.tl.types import PeerChannel, User, UpdateTranscribedAudio, ForumTopic, MessageActionTopicCreate
from .store import Store
from . import retention, forum
from .runtime import data_dir
from .backend import approval_required, cloud_transcription_enabled
from .credentials import collector_bot_id
from .folders import sync_folders
from .voice import SPOKEN,media_kind,on_transcribed,transcriber,transcribe_live

log=logging.getLogger('collector')


def chat_title(entity, *, private=False, fallback=''):
    """Build owner-facing metadata without reading message content."""
    if private:
        name = ' '.join(str(getattr(entity, field, '') or '').strip()
                        for field in ('first_name', 'last_name')).strip()
        if name:
            return name
        username = getattr(entity, 'username', None)
        if username:
            return '@' + username
        if getattr(entity, 'deleted', False):
            return 'Удалённый аккаунт'
    return getattr(entity, 'title', None) or fallback or ''


def forum_topic_id(message):
    """Extract a local forum root only from Telegram's explicit topic markers."""
    reply = getattr(message, 'reply_to', None)
    foreign_peer = getattr(reply, 'reply_to_peer_id', None)
    if foreign_peer is not None:
        try:
            if utils.get_peer_id(foreign_peer) != message.chat_id:
                return None
        except (TypeError, ValueError, AttributeError):
            return None
    if isinstance(getattr(message, 'action', None), MessageActionTopicCreate):
        topic_id = getattr(message, 'id', None)
        return topic_id if type(topic_id) is int and topic_id > 1 else None
    if getattr(reply, 'forum_topic', None) is not True:
        return None
    top_id = getattr(reply, 'reply_to_top_id', None)
    if top_id is not None and (type(top_id) is not int or top_id <= 0):
        return None
    topic_id = top_id if top_id is not None else getattr(reply, 'reply_to_msg_id', None)
    return topic_id if type(topic_id) is int and topic_id > 1 else None


def collection_scope(store, chat_id):
    """An immutable snapshot, including pending restrictions before activation."""
    restriction = forum.source(store, chat_id)
    if restriction is None:
        return None
    return tuple(restriction.get(key) for key in ('topic_id', 'title', 'verified_title', 'state'))


def scope_allowed(store, chat_id, scope):
    return (store.collection_allowed(chat_id)
            and collection_scope(store, chat_id) == scope
            and (scope is None or (scope[3] == 'verified'
                 and forum.message_allowed(store, chat_id, scope[0]))))


def event_allowed(store, event):
    return (store.collection_allowed(event.chat_id)
            and forum.message_allowed(store, event.chat_id, forum_topic_id(event.message)))


async def save_event(client, store, event):
    """Gate live content before entity lookup, persistence, or transcription."""
    scope = collection_scope(store, event.chat_id)
    if not scope_allowed(store, event.chat_id, scope) or not event_allowed(store, event):
        return
    if not store.db.execute('SELECT 1 FROM chats WHERE id=?', (event.chat_id,)).fetchone():
        chat = await event.get_chat()
        if not scope_allowed(store, event.chat_id, scope) or not event_allowed(store, event):
            return
        store.chat(event.chat_id, chat_title(chat, private=event.is_private),
                   'private' if event.is_private else 'group' if event.is_group else 'channel',
                   getattr(chat, 'username', None), event.is_channel)
    if not scope_allowed(store, event.chat_id, scope) or not event_allowed(store, event):
        return
    saved = store.save(record(event.message))
    store.db.commit()
    if (saved and scope_allowed(store, event.chat_id, scope) and event_allowed(store, event)
            and cloud_transcription_enabled() and isinstance(event, events.NewMessage.Event)
            and media_kind(event.message) in SPOKEN):
        asyncio.create_task(transcribe_live(client, store, event))


async def verify_pending_sources(client, store):
    """Fetch only requested topic metadata on the collector's existing session."""
    for request in forum.pending_sources(store)[:5]:
        chat_id, topic_id = request['chat_id'], request['topic_id']
        try:
            peer = await client.get_input_entity(chat_id)
            result = await client(GetForumTopicsByIDRequest(peer=peer, topics=[topic_id]))
            # Telegram includes incidental message payloads in this metadata RPC.
            result.messages = []
            topic = next((item for item in result.topics
                          if isinstance(item, ForumTopic) and item.id == topic_id), None)
            if (topic is None or getattr(topic, 'title_missing', False)
                    or not isinstance(topic.title, str) or not topic.title.strip()
                    or utils.get_peer_id(topic.peer) != chat_id):
                forum.fail_source(store, chat_id, 'TopicMetadataUnavailable')
                continue
            forum.verify_source(store, chat_id, topic_id, topic.title)
        except FloodWaitError as error:
            await asyncio.sleep(error.seconds + 2)
            return
        except (RPCError, ValueError, TypeError, AttributeError, OSError, ConnectionError) as error:
            forum.fail_source(store, chat_id, type(error).__name__)


def record(message):
    publisher = {}
    # The cached sender property is local. Never call get_sender or look up a
    # participant to enrich contacts. Channel identities are not user contacts.
    sender = getattr(message, 'sender', None)
    if isinstance(sender, User) and sender.id == message.sender_id:
        username = sender.username
        publisher['sender_username'] = username if isinstance(username, str) and re.fullmatch(r'[A-Za-z0-9_]{1,32}', username) else None
        publisher['sender_name'] = ' '.join(value.strip() for value in
            (sender.first_name, sender.last_name) if isinstance(value, str) and value.strip())[:200] or None
    forward = getattr(message, 'fwd_from', None)
    forward_chat_id = None
    # PeerUser identifies an author, not necessarily the originating dialog:
    # a user's group message must not inherit their personal-chat permission.
    # A channel may also be a send_as author in some other group. Require the
    # original channel-post ID, not merely a channel-shaped sender identity.
    channel_post = getattr(forward, 'channel_post', None)
    if (forward and isinstance(getattr(forward, 'from_id', None), PeerChannel)
            and type(channel_post) is int and channel_post > 0):
        try:
            forward_chat_id = utils.get_peer_id(forward.from_id)
        except (TypeError, ValueError):
            pass
    return {'chat_id':message.chat_id,'id':message.id,'date':message.date.timestamp(),
      'edit_date':message.edit_date.timestamp() if message.edit_date else None,
      'sender_id':message.sender_id,'text':message.raw_text or '',
      'reply_to':message.reply_to_msg_id,'forum_topic_id':forum_topic_id(message),'media':media_kind(message),
      'outgoing':int(message.out), 'forwarded':int(forward is not None),
      'forward_chat_id':forward_chat_id, **publisher}


async def selected_messages(client, store, chat_id, entity, **kwargs):
    """Do not request another page after revocation; drop an in-flight reply."""
    scope = collection_scope(store, chat_id)
    if not scope_allowed(store, chat_id, scope):
        return
    if scope is not None:
        kwargs['reply_to'] = scope[0]
    iterator = client.iter_messages(entity, **kwargs).__aiter__()
    while scope_allowed(store, chat_id, scope):
        try:
            message = await iterator.__anext__()
        except StopAsyncIteration:
            return
        if not scope_allowed(store, chat_id, scope):
            return
        if scope is not None and not forum.message_allowed(store, chat_id, forum_topic_id(message)):
            continue
        yield message


def save_incremental(store, chat_id, message):
    """Consume old reverse-history entries without stalling the cursor."""
    scope = collection_scope(store, chat_id)
    if not scope_allowed(store, chat_id, scope):
        return False
    boundary = retention.cutoff(store)
    if message.date is not None and (boundary is None or message.date.timestamp() >= boundary):
        if forum.message_allowed(store, chat_id, forum_topic_id(message)):
            store.save(record(message))
    if not scope_allowed(store, chat_id, scope):
        return False
    store.db.execute('UPDATE chats SET cursor=MAX(cursor,?) WHERE id=?', (message.id, chat_id))
    return True


async def main():
    os.umask(0o077)
    data=data_dir()
    data.mkdir(parents=True,exist_ok=True)
    lock=(data/'collector.lock').open('w');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    store=Store(data/'messages.sqlite3')
    if approval_required():
        store.require_selected_storage(collector_bot_id())
    retention.ensure_policy(store, hours=72)
    store.set_meta('history_since', retention.cutoff(store))
    settings=load_settings(Path(os.environ.get('TG_CONFIG_FILE', '.env')))
    client=TelegramClient(StringSession(settings.session),settings.app_id,settings.api_hash,
      device_model='Telegram Helper',flood_sleep_threshold=60)

    async def handle_event(event):
        await save_event(client, store, event)

    client.add_event_handler(handle_event,events.NewMessage())
    client.add_event_handler(handle_event,events.MessageEdited())
    @client.on(events.MessageDeleted())
    async def deleted(event):store.delete(event.chat_id,event.deleted_ids)
    @client.on(events.Raw(UpdateTranscribedAudio))
    async def transcribed(update):
        if cloud_transcription_enabled():on_transcribed(store,update)
    swept=asyncio.Event()  # The first sweep fills the entity cache transcription needs.

    await client.connect()
    me=await client.get_me()
    if not me or me.phone!=settings.phone.lstrip('+'):raise RuntimeError('Account mismatch or session expired')
    store.set_meta('collector_forum_version', 1)
    store.set_meta('collector_forum_started', time.time())

    async def sync_dialog(d):
        scope = collection_scope(store, d.id)
        if not scope_allowed(store, d.id, scope):return
        store.chat(d.id,chat_title(d.entity, private=d.is_user, fallback=d.name),'private' if d.is_user else 'group' if d.is_group else 'channel',
          getattr(d.entity,'username',None),d.is_channel)
        row=store.db.execute('SELECT * FROM chats WHERE id=?',(d.id,)).fetchone()
        if scope is not None:
            high = 0
            async for latest in selected_messages(client, store, d.id, d.entity, limit=1):
                high = latest.id
            if not scope_allowed(store, d.id, scope):return
        else:
            high=d.message.id if d.message else 0
        count=0
        if not row['complete']:
            if not row['initial_high']:
                store.db.execute('UPDATE chats SET initial_high=? WHERE id=?',(high,d.id));store.db.commit()
            initial_high=row['initial_high'] or high
            async for m in selected_messages(client,store,d.id,d.entity,limit=None,offset_id=row['backfill_offset'],max_id=initial_high+1):
                if not scope_allowed(store, d.id, scope):
                    store.db.commit();return
                if m.date is None or m.date.timestamp()<retention.cutoff(store):break
                if not store.save(record(m)) and not scope_allowed(store, d.id, scope):
                    store.db.commit();return
                count+=1
                store.db.execute('UPDATE chats SET backfill_offset=? WHERE id=?',(m.id,d.id))
                if count%100==0:
                    store.db.commit();log.info('history chat=%s saved=%s',d.id,count)
                    await asyncio.sleep(0.5)
            if not scope_allowed(store, d.id, scope):
                store.db.commit();return
            store.db.execute('UPDATE chats SET complete=1,cursor=?,backfill_offset=0 WHERE id=?',(initial_high,d.id))
            store.db.commit()
            cursor=initial_high
        else:cursor=row['cursor']
        if high>cursor:
            if not scope_allowed(store, d.id, scope):return
            async for m in selected_messages(client,store,d.id,d.entity,min_id=cursor,max_id=high+1,reverse=True,limit=None):
                if not scope_allowed(store, d.id, scope):
                    store.db.commit();return
                if not save_incremental(store, d.id, m):
                    store.db.commit();return
                count+=1
                if count%100==0:store.db.commit();await asyncio.sleep(0.5)
            if not scope_allowed(store, d.id, scope):
                store.db.commit();return
            store.db.execute('UPDATE chats SET cursor=MAX(cursor,?) WHERE id=?',(high,d.id))
        # Refresh recent edited messages after downtime; events handle edits live.
        if row['complete']:
            if not scope_allowed(store, d.id, scope):return
            checked=0
            async for m in selected_messages(client,store,d.id,d.entity,limit=100):
                if not scope_allowed(store, d.id, scope):
                    store.db.commit();return
                if m.date is None or m.date.timestamp()<retention.cutoff(store):break
                store.save(record(m));checked+=1
        if not scope_allowed(store, d.id, scope):
            store.db.commit();return
        store.db.execute('UPDATE chats SET last_sync=?,error=NULL WHERE id=?',(time.time(),d.id))
        store.db.commit()
        log.info('synced chat=%s saved=%s',d.id,count)

    async def heartbeat():
        while True:
            store.set_meta('heartbeat',time.time());await asyncio.sleep(30)

    async def verify_forums():
        while True:
            await verify_pending_sources(client, store)
            await asyncio.sleep(5)

    async def sweeps():
        while True:
            try:
                retention.prune(store)
                store.set_meta('history_since', retention.cutoff(store))
                # Dialog metadata is used only for the owner chat picker. Discard
                # unselected latest-message payloads before retaining the list.
                dialogs=[]
                async for d in client.iter_dialogs():
                    if not store.collection_allowed(d.id) or forum.source(store, d.id) is not None:d.message=None
                    dialogs.append(d)
                await sync_folders(client,store,dialogs)
                excluded={777000, int(store.meta('collector_bot_id','0'))}
                ids={d.id for d in dialogs if d.id not in excluded}
                for d in dialogs:
                    if d.id not in excluded:
                        store.chat(d.id,chat_title(d.entity, private=d.is_user, fallback=d.name),'private' if d.is_user else 'group' if d.is_group else 'channel',
                          getattr(d.entity,'username',None),d.is_channel)
                if ids:
                    store.db.execute('UPDATE chats SET active=0')
                    store.db.executemany('UPDATE chats SET active=1 WHERE id=?',[(i,) for i in ids]);store.db.commit()
                for d in dialogs:
                    if not store.collection_allowed(d.id):continue
                    while True:
                        if not store.collection_allowed(d.id):break
                        try:
                            await sync_dialog(d);break
                        except FloodWaitError as e:
                            store.db.commit();log.warning('Telegram flood wait seconds=%s',e.seconds)
                            await asyncio.sleep(e.seconds+2)
                        except RPCError as e:
                            store.db.execute('UPDATE chats SET error=? WHERE id=?',(type(e).__name__,d.id));store.db.commit()
                            log.warning('chat=%s error=%s',d.id,type(e).__name__);break
                    await asyncio.sleep(0.2)
                store.set_meta('last_sweep',time.time());log.info('sweep %s',store.status());swept.set()
            except (OSError,ConnectionError) as e:
                log.warning('Connection retry error=%s',type(e).__name__)
            await asyncio.sleep(300)

    workers=[asyncio.create_task(sweeps()),asyncio.create_task(heartbeat()),asyncio.create_task(verify_forums()),asyncio.create_task(client.run_until_disconnected())]
    if cloud_transcription_enabled():workers.append(asyncio.create_task(transcriber(client,store,swept)))
    try:
        done,_=await asyncio.wait(workers,return_when=asyncio.FIRST_COMPLETED)
        for task in done:task.result()
    finally:
        for task in workers:task.cancel()
        await asyncio.gather(*workers,return_exceptions=True)
        store.db.commit();store.db.close();await client.disconnect()

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('telethon').setLevel(logging.WARNING)
    asyncio.run(main())
