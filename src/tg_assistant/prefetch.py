import re
from .scope import resolve_scope, ScopeError
from .dates import period


SEARCH_INTENT=r'найди|найти|покажи|сообщени|упоминан'


def searching(question):
    return bool(re.search(SEARCH_INTENT,question.casefold()))


def prefetch(store,question,bot_id,scope=None,now=None):
    """Prefetch only explicitly quoted searches or an explicit mention search.
    The agent still chooses whether these sources answer the question.
    """
    lower=question.casefold()
    if not searching(question):return None
    quoted=re.search(r'[«"]([^»"]{3,80})[»"]',question)
    if quoted:query=quoted.group(1)
    else:
        mentioned=re.search(r'упоминани(?:ем|ями|я)?\s+(.+?)(?=\s+за\s+|[.?!]|$)',lower)
        if not mentioned:return None
        words=re.findall(r'[^\W_]+',mentioned.group(1))[:5]
        if not words:return None
        query=' '.join(w[:-1] if len(w)>5 and w[-1] in 'аяуы' else w for w in words)
    scope=scope if scope is not None else resolve_scope(store,question,bot_id)
    try:bounds=period(question,now)
    except ValueError as error:raise ScopeError(str(error)) from error
    args={'query':query}
    if bounds:
        _,start,end=bounds
        args.update(since=start.timestamp(),until=end.timestamp(),days=(end.timestamp()-start.timestamp())/86400)
    count=re.search(r'(?:последни[ех]|найди|покажи)\s+(\d{1,2})\s+сообщен',lower)
    limit=max(1,min(int(count.group(1)),6)) if count else 6
    args['limit']=limit
    result=store.tools('search_messages',args,excluded=scope['excluded'],allowed=scope['allowed'])
    result['retrieval_query']=query
    result['prefetched']=True
    return result
