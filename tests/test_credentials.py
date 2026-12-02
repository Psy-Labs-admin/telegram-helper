import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from tg_assistant import credentials
from tg_assistant.config import load_settings


def bundle():
    return {'telegram':{'tg_phone_number':'+10000000000','tg_app_id':'123','tg_api_hash':'synthetic-api-hash','tg_session':'synthetic-session'},
            'bot':{'token':'synthetic-bot-token','owner_id':1,'bot_id':2}}


class CredentialTests(unittest.TestCase):
    def tearDown(self):credentials.clear()

    def test_validate_rejects_invalid_bundle(self):
        for value in (None,{},dict(bundle(),extra='x'),dict(bundle(),amp_key='old',openrouter_key='old')):
            with self.assertRaises(ValueError):credentials.validate(value)
        for field,value in (('tg_app_id','-1'),('tg_api_hash',''),('tg_session',None)):
            payload=bundle();payload['telegram'][field]=value
            with self.assertRaises(ValueError):credentials.validate(payload)
        payload=bundle();payload['bot']['owner_id']=True
        with self.assertRaises(ValueError):credentials.validate(payload)

    def test_memory_settings_ignore_disk_and_env(self):
        with credentials.using(bundle()),patch.dict(os.environ,{'tg_app_id':'999'}),patch('tg_assistant.config.read_env_file',side_effect=AssertionError('disk read')):
            settings=load_settings(Path('/no-real-user-config'))
            self.assertEqual(settings.app_id,123)
            with self.assertRaises(RuntimeError):credentials.key('amp')
            self.assertEqual(credentials.bot_config()['bot_id'],2)

    def test_secure_mode_fails_closed(self):
        for flag in ('TG_VAULT_REQUIRED','TG_MAC_HOME'):
            with patch.dict(os.environ,{flag:'1'},clear=True),patch('pathlib.Path.read_text',side_effect=AssertionError('disk read')):
                for operation in (load_settings,credentials.bot_config,lambda:credentials.key('amp')):
                    with self.assertRaises(RuntimeError):operation()

    def test_context_restores_previous_and_copies(self):
        payload=bundle();credentials.install(payload);payload['bot']['bot_id']=9
        second=bundle();second['bot']['bot_id']=3
        with credentials.using(second):
            self.assertEqual(credentials.bot_config()['bot_id'],3)
        self.assertEqual(credentials.bot_config()['bot_id'],2)

    def test_legacy_linux_key_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'test.key';path.write_text('synthetic-key\n')
            with patch.object(credentials.sys,'platform','linux'),patch.dict(os.environ,{'AMP_KEY_FILE':str(path)},clear=True):
                self.assertEqual(credentials.key('amp'),'synthetic-key')

    def test_worker_packets_are_minimal_and_strict(self):
        payload=bundle()
        credentials.validate_worker({'telegram':payload['telegram'], 'collector_bot_id':2},'collector')
        credentials.validate_worker({k:payload[k] for k in ('bot',)},'bot')
        for role,value in (('collector',payload),('bot',{}),('unknown',{}),('collector',{'telegram':{}})):
            with self.assertRaises(ValueError):credentials.validate_worker(value,role)

    def test_mac_without_markers_never_reads_or_writes_plaintext(self):
        from tg_assistant.config import write_env_value
        with patch.object(credentials.sys,'platform','darwin'),patch.dict(os.environ,{},clear=True),patch('pathlib.Path.read_text',side_effect=AssertionError('disk read')),patch('pathlib.Path.write_text',side_effect=AssertionError('disk write')):
            for operation in (load_settings,credentials.bot_config,lambda:credentials.key('amp'),lambda:write_env_value('tg_session','synthetic')):
                with self.assertRaises(RuntimeError):operation()
