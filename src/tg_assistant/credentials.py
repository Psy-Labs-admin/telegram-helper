"""Process-local unlocked credentials. Secure mode never falls back to disk."""
import copy
import os
import sys
from contextlib import contextmanager
from pathlib import Path
import json

_payload = None


def required():
    return sys.platform == 'darwin' or os.environ.get('TG_VAULT_REQUIRED') == '1' or bool(os.environ.get('TG_MAC_HOME'))


def validate(payload, *, require_zai=False):
    if not isinstance(payload, dict) or not {'telegram', 'bot'} <= set(payload) or set(payload) - {'telegram', 'bot', 'zai'}:
        raise ValueError('Invalid credential bundle')
    telegram = payload['telegram']
    if not isinstance(telegram, dict) or set(telegram) != {'tg_phone_number','tg_app_id','tg_api_hash','tg_session'}:
        raise ValueError('Invalid Telegram credentials')
    if any(not isinstance(v,str) or not v.strip() or len(v)>100000 for v in telegram.values()):
        raise ValueError('Invalid Telegram credentials')
    if not telegram['tg_app_id'].isascii() or not telegram['tg_app_id'].isdigit() or int(telegram['tg_app_id']) <= 0:
        raise ValueError('Invalid Telegram application ID')
    bot = payload['bot']
    if not isinstance(bot, dict) or set(bot) != {'token','owner_id','bot_id'}:
        raise ValueError('Invalid bot credentials')
    if not isinstance(bot['token'],str) or not bot['token'].strip() or len(bot['token'])>10000:
        raise ValueError('Invalid bot credentials')
    if any(type(bot[k]) is not int or bot[k]<=0 for k in ('owner_id','bot_id')):
        raise ValueError('Invalid bot identifiers')
    if 'zai' in payload:
        _validate_zai(payload['zai'])
    elif require_zai:
        raise ValueError('Complete Z.ai key setup in the local wizard')


def _validate_zai(value):
    if not isinstance(value, dict) or set(value) != {'api_key'}:
        raise ValueError('Invalid Z.ai credentials')
    key = value['api_key']
    if not isinstance(key, str) or not key or len(key) > 10000 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError('Invalid Z.ai credentials')


def collector_bot_id():
    if _payload is not None and 'collector_bot_id' in _payload:
        return _payload['collector_bot_id']
    if _payload is not None and 'bot' in _payload:
        return _payload['bot']['bot_id']
    raise RuntimeError('Collector bot identity is required')


def install(payload):
    global _payload
    # Worker subsets are intentional: each worker gets only its own credentials.
    if not isinstance(payload,dict):
        raise ValueError('Invalid credential bundle')
    _payload = copy.deepcopy(payload)


def clear():
    global _payload
    if _payload is not None:
        _payload.clear()
    _payload = None


@contextmanager
def using(payload):
    global _payload
    previous = _payload
    install(payload)
    try:
        yield
    finally:
        clear()
        _payload = previous


def telegram_values():
    if _payload is not None and 'telegram' in _payload:
        return dict(_payload['telegram'])
    if required():
        raise RuntimeError('Unlock the credential vault before starting Telegram Reader')
    return None


def bot_config():
    if _payload is not None and 'bot' in _payload:
        return dict(_payload['bot'])
    if required():
        raise RuntimeError('Unlock the credential vault before starting Telegram Reader')
    return json.loads(Path(os.environ['TG_BOT_CONFIG']).read_text())


def key(name):
    if name == 'zai':
        # Deliberately no environment/file fallback, even on Linux.
        if _payload is None or 'zai' not in _payload:
            raise RuntimeError('Unlock the Z.ai key using the local wizard')
        _validate_zai(_payload['zai'])
        return _payload['zai']['api_key']
    if name not in ('amp','openrouter'):
        raise ValueError('Unknown provider')
    if required():
        raise RuntimeError('Cloud provider credentials are disabled on Mac')
    return Path(os.environ[name.upper()+'_KEY_FILE']).read_text().strip()


def validate_worker(payload, role):
    """Validate a role's minimal packet, including standalone worker entry."""
    expected={'telegram', 'collector_bot_id'} if role=='collector' else {'bot'} if role=='bot' else None
    optional = {'zai'} if role == 'bot' else set()
    if expected is None or not isinstance(payload,dict) or not expected <= set(payload) or set(payload) - expected - optional:
        raise ValueError('Invalid worker credential bundle')
    if role == 'collector' and (type(payload['collector_bot_id']) is not int or payload['collector_bot_id'] <= 0):
        raise ValueError('Invalid collector bot identity')
    complete={
        'telegram':{'tg_phone_number':'unused','tg_app_id':'1','tg_api_hash':'unused','tg_session':'unused'},
        'bot':{'token':'unused','owner_id':1,'bot_id':1}}
    complete.update({k:v for k,v in payload.items() if k != 'collector_bot_id'})
    validate(complete)
