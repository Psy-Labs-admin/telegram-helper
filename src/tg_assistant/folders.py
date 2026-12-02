import time,json
from datetime import datetime,timezone
from telethon import functions,utils

def member(folder,dialog):
    did=dialog.id
    ids=lambda field:{utils.get_peer_id(p) for p in getattr(folder,field,[]) or []}
    if did in ids('exclude_peers'):return False
    if did in ids('include_peers')|ids('pinned_peers'):return True
    e=dialog.entity
    kind=('bots' if getattr(e,'bot',False) else 'contacts' if getattr(e,'contact',False) else 'non_contacts') if dialog.is_user else ('broadcasts' if dialog.is_channel and not dialog.is_group else 'groups')
    if not getattr(folder,kind,False):return False
    if getattr(folder,'exclude_archived',False) and dialog.archived:return False
    if getattr(folder,'exclude_read',False) and not (dialog.unread_count or getattr(dialog.dialog,'unread_mark',False)):return False
    mute=getattr(dialog.dialog.notify_settings,'mute_until',None)
    if getattr(folder,'exclude_muted',False) and mute and mute.timestamp()>time.time():return False
    return True

async def sync_folders(client,store,dialogs):
    response=await client(functions.messages.GetDialogFiltersRequest())
    filters=getattr(response,'filters',response)
    result=[]
    for folder in filters:
        if not hasattr(folder,'title'):continue
        title=getattr(folder.title,'text',folder.title)
        result.append({'id':folder.id,'title':title,'chat_ids':[d.id for d in dialogs if member(folder,d)]})
    store.set_meta('telegram_folders',json.dumps({'updated':time.time(),'folders':result},ensure_ascii=False))
    return result
