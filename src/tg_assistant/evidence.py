import copy


def deduplicate(result,seen):
    result=copy.deepcopy(result)
    for message in result.get('messages',[]):
        key=(message['chat_id'],message['id'],message.get('source_version'))
        start=message.get('text_offset',0);text=message.get('text','');end=start+len(text)
        for previous_start,previous_text in seen.get(key,[]):
            if previous_start<=start and previous_start+len(previous_text)>=end and previous_text[start-previous_start:end-previous_start]==text:
                message['text']='';message['already_provided']=True
                break
    return result


def remember(result,seen):
    for message in result.get('messages',[]):
        if message.get('already_provided') or not message.get('text'):continue
        key=(message['chat_id'],message['id'],message.get('source_version'))
        seen.setdefault(key,[]).append((message.get('text_offset',0),message['text']))
