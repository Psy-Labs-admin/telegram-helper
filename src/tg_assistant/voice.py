"""Voice and video message transcription through Telegram Premium.

Runs inside the collector: a second client on the same session could get the
session revoked. Transcripts live in their own table; a resync rewrites the
message text but never the transcript."""
import asyncio
import logging
import time
from telethon import utils
from .backend import cloud_transcription_enabled
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.functions.messages import TranscribeAudioRequest

log = logging.getLogger('voice')
SPOKEN = ('voice', 'video_note')


class PremiumRequired(RuntimeError):
    pass


def media_kind(message):
    if not message.media:
        return None
    if getattr(message, 'voice', None):
        return 'voice'
    if getattr(message, 'video_note', None):
        return 'video_note'
    return type(message.media).__name__


def on_transcribed(store, update):
    """Final text of a transcription that Telegram first reported as pending."""
    if not cloud_transcription_enabled() or update.pending:
        return
    store.transcript(utils.get_peer_id(update.peer), update.msg_id, update.text, 'done', update.transcription_id)
    store.db.commit()


async def classify_documents(client, store):
    """Older rows only know the generic document class; ask Telegram once which are voice."""
    rows = store.db.execute("""SELECT chat_id,id FROM messages WHERE deleted=0
      AND media='MessageMediaDocument' ORDER BY chat_id,id""").fetchall()
    chats = {}
    for row in rows:
        chats.setdefault(row['chat_id'], []).append(row['id'])
    for chat, ids in chats.items():
        for start in range(0, len(ids), 100):
            try:
                for message in await client.get_messages(chat, ids=ids[start:start + 100]):
                    if message:
                        store.set_media(chat, message.id, media_kind(message))
            except FloodWaitError:
                raise
            except (RPCError, ValueError) as e:
                log.warning('classify chat=%s error=%s', chat, type(e).__name__)
            store.db.commit()
            await asyncio.sleep(1)


async def transcribe(client, store, chat_id, message_id, peer=None):
    if not cloud_transcription_enabled():
        raise RuntimeError('Cloud transcription is disabled in this mode')
    try:
        peer = peer or await client.get_input_entity(chat_id)
        result = await client(TranscribeAudioRequest(peer=peer, msg_id=message_id))
    except FloodWaitError:
        raise
    except (RPCError, ValueError) as e:
        reason = getattr(e, 'message', '') or type(e).__name__
        if 'PREMIUM' in reason:
            raise PremiumRequired(reason) from None
        store.transcript(chat_id, message_id, None, 'failed')
        store.db.commit()
        log.warning('transcription failed chat=%s error=%s', chat_id, reason)
        return
    store.transcript(chat_id, message_id, None if result.pending else result.text,
      'pending' if result.pending else 'done', result.transcription_id)
    store.db.commit()


async def transcribe_live(client, store, event):
    """A new voice message, including one the owner sends to the bot as a command,
    is transcribed at once instead of waiting behind the archive."""
    if not cloud_transcription_enabled() or store.meta('telegram_premium') != '1':
        return
    if store.db.execute('SELECT 1 FROM transcripts WHERE chat_id=? AND id=?', (event.chat_id, event.message.id)).fetchone():
        return
    try:
        await transcribe(client, store, event.chat_id, event.message.id, peer=await event.get_input_chat())
    except PremiumRequired:
        store.set_meta('telegram_premium', 0)
    except (FloodWaitError, OSError, ConnectionError) as e:
        log.warning('live transcription deferred error=%s', type(e).__name__)


async def transcriber(client, store, ready, pause=3):
    """Transcribes new and archived voice messages while the account has Premium."""
    if not cloud_transcription_enabled():return
    await ready.wait()
    checked, premium = 0.0, False
    while True:
        try:
            if time.monotonic() - checked > 3600:
                me = await client.get_me()
                premium = bool(getattr(me, 'premium', False));checked = time.monotonic()
                store.set_meta('telegram_premium', int(premium))
            if not premium:
                await asyncio.sleep(3600)
                continue
            if not store.meta('media_kinds'):
                await classify_documents(client, store)
                store.set_meta('media_kinds', 1)
            batch = store.voice_queue()
            if not batch:
                await asyncio.sleep(60)
                continue
            for row in batch:
                await transcribe(client, store, row['chat_id'], row['id'])
                await asyncio.sleep(pause)
            log.info('voice %s', store.voice_status())
        except PremiumRequired:
            premium = False
            store.set_meta('telegram_premium', 0)
            log.warning('Telegram Premium is required for transcription')
            await asyncio.sleep(3600)
        except FloodWaitError as e:
            log.warning('transcription flood wait seconds=%s', e.seconds)
            await asyncio.sleep(e.seconds + 5)
        except (OSError, ConnectionError) as e:
            log.warning('transcription retry error=%s', type(e).__name__)
            await asyncio.sleep(60)
