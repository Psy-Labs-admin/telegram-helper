"""Exercise chat policy at the real Amp prompt and local HTTP tool boundary."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tg_assistant import amp_model, credentials
from tg_assistant.scope import ScopeError
from tg_assistant.store import Store


class AccessIntegrationTests(unittest.TestCase):
    def setUp(self):
        platform=patch.object(credentials.sys, 'platform', 'linux')
        platform.start();self.addCleanup(platform.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = self.base / 'db.sqlite'
        self.prompt = self.base / 'prompt.txt'
        self.outputs = self.base / 'tools.json'
        self.key = self.base / 'key'
        self.key.write_text('fake-key')
        self.store = Store(self.db)
        self.store.chat(123, 'APPROVED_TITLE', 'group', None, False)
        self.store.chat(456, 'FORBIDDEN_TITLE', 'group', None, False)
        for chat_id, label in ((123, 'APPROVED'), (456, 'FORBIDDEN')):
            for message_id in (1, 2):
                self.store.save(dict(chat_id=chat_id, id=message_id, date=time.time(),
                    edit_date=None, sender_id=7, text=f'needle {label}_TEXT' if message_id == 1 else '',
                    reply_to=None, media='voice' if message_id == 2 else None, outgoing=0))
            self.store.transcript(chat_id, 2, f'needle {label}_TRANSCRIPT', 'done')
        self.store.db.execute('UPDATE chats SET complete=1 WHERE id=123')
        self.store.db.execute("UPDATE chats SET error='FORBIDDEN_ERROR' WHERE id=456")
        self.store.db.commit()
        self.binary = self.base / 'fake_amp'
        calls = [
            ('list', 'list_chats', {}),
            ('list_denied', 'list_chats', {'query': 'FORBIDDEN'}),
            ('search', 'search_messages', {'query': 'needle'}),
            ('search_denied', 'search_messages', {'query': 'needle', 'chat_id': 456}),
            ('transcript_denied', 'search_messages', {'query': 'FORBIDDEN TRANSCRIPT'}),
            ('read', 'read_messages', {'chat_id': 123}),
            ('read_denied', 'read_messages', {'chat_id': 456}),
            ('status', 'collection_status', {}),
        ]
        self.binary.write_text(f'''#!{sys.executable}
import json, os, sys, urllib.request
with open({str(self.prompt)!r}, 'w') as output:
    output.write(sys.stdin.read())
print(json.dumps({{'type':'system','subtype':'init','tools':['list_chats','search_messages','read_messages','collection_status'],'session_id':'T-policy'}}), flush=True)
results = {{}}
for label, name, arguments in {calls!r}:
    request = urllib.request.Request(os.environ['TG_TOOL_URL'],
        data=json.dumps({{'name':name, 'arguments':arguments}}).encode(),
        headers={{'Authorization':'Bearer '+os.environ['TG_TOOL_TOKEN']}})
    with urllib.request.urlopen(request, timeout=5) as response:
        results[label] = json.load(response)
with open({str(self.outputs)!r}, 'w') as output:
    json.dump(results, output)
print(json.dumps({{'type':'result','result':'policy checked'}}), flush=True)
''')
        self.binary.chmod(0o700)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def ask(self, question, timezone=None):
        events = []
        response = SimpleNamespace(status_code=200, json=lambda: {'data': {
            'status': 'active', 'slug': 'tg-assistant',
            'designated_version': {'system_prompt': 'fake approved preset'}}})
        routing = json.dumps([{'active': True, 'config': {'modelMapping': amp_model.MAPPING}}])
        environment = dict(os.environ)
        environment.pop('TG_TIMEZONE', None)
        environment['AMP_KEY_FILE'] = str(self.key)
        if timezone is not None:
            environment['TG_TIMEZONE'] = timezone
        with patch.dict(os.environ, environment, clear=True), \
                patch.dict(amp_model._routing, {'at': 0.0, 'prompt': ''}), \
                patch.object(amp_model, 'BINARY', str(self.binary)), \
                patch.object(amp_model, 'private_run', return_value=routing), \
                patch.object(amp_model.requests, 'get', return_value=response):
            answer, _ = amp_model.ask(self.db, 'fake', question, 999, events.append)
        self.assertEqual(answer, 'policy checked')
        return self.prompt.read_text(), json.loads(self.outputs.read_text()), events

    def test_three_prompt_modes_and_all_http_tools_enforce_allowlist(self):
        self.store.set_chat_allowed(123, True)
        modes = [
            ('Что произошло сегодня?', 'today'),
            ('Найди сообщения «needle» за последние 3 дня.', 'search'),
            ('Что требует моего внимания?', 'activity'),
        ]
        for question, expected_scope in modes:
            with self.subTest(scope=expected_scope):
                prompt, outputs, events = self.ask(question)
                combined = prompt + json.dumps(outputs, ensure_ascii=False)
                for sentinel in ('FORBIDDEN_TITLE', 'FORBIDDEN_TEXT',
                                 'FORBIDDEN_TRANSCRIPT', 'FORBIDDEN_ERROR'):
                    self.assertNotIn(sentinel, combined)
                self.assertIn('APPROVED_TITLE', prompt)
                self.assertIn('Часовой пояс владельца: Europe/Moscow.', prompt)
                if expected_scope != 'activity':
                    self.assertIn('APPROVED_TEXT', prompt)
                    self.assertIn('APPROVED_TRANSCRIPT', prompt)
                self.assertEqual(events[0]['scope'], expected_scope)
                self.assertEqual(outputs['list']['total_chats'], 1)
                self.assertEqual([chat['id'] for chat in outputs['list']['chats']], [123])
                self.assertEqual(outputs['list_denied']['chats'], [])
                for label in ('search_denied', 'transcript_denied', 'read_denied'):
                    self.assertEqual(outputs[label]['messages'], [])
                    self.assertEqual(outputs[label]['total_matches'], 0)
                for label in ('search', 'read'):
                    self.assertEqual(outputs[label]['total_matches'], 2)
                    self.assertEqual({message['chat_id'] for message in outputs[label]['messages']}, {123})
                    self.assertIn('APPROVED_TRANSCRIPT', json.dumps(outputs[label]))
                self.assertEqual({key: outputs['status'][key] for key in
                                  ('chats', 'messages', 'backfilled', 'errors')},
                                 {'chats': 1, 'messages': 2, 'backfilled': 1, 'errors': 0})
                denied_events = [event for event in events
                                 if event['stage'] == 'tool' and event['chat_id'] == 456]
                self.assertEqual(len(denied_events), 2)
                self.assertTrue(all(event['title'] is None for event in denied_events))
                self.assertNotIn('FORBIDDEN_TITLE', json.dumps(events))
                self.assertEqual(events[-1], {'stage': 'answer'})

    def test_configured_timezone_reaches_prompt_and_period_bundle(self):
        self.store.set_chat_allowed(123, True)
        prompt, _, events = self.ask('Что произошло сегодня?', timezone='UTC')
        self.assertIn('Часовой пояс владельца: UTC.', prompt)
        self.assertIn('"timezone":"UTC"', prompt)
        self.assertIn('+00:00', prompt)
        self.assertEqual(events[0]['scope'], 'today')

    def test_fresh_empty_allowlist_stops_before_key_provider_and_subprocess(self):
        self.assertEqual(self.store.allowed_chats(), ())
        with patch.dict(os.environ, {'AMP_KEY_FILE': str(self.base / 'missing-key')}), \
                patch.object(amp_model, 'verified_prompt') as preset, \
                patch.object(amp_model, 'private_run') as control, \
                patch.object(amp_model.requests, 'get') as provider, \
                patch.object(amp_model.subprocess, 'Popen') as spawn, \
                patch.object(amp_model.subprocess, 'run') as run:
            with self.assertRaisesRegex(ScopeError, 'Нет разрешённых чатов'):
                amp_model.ask(self.db, 'fake', 'Что произошло сегодня?', 999)
        for call in (preset, control, provider, spawn, run):
            call.assert_not_called()
        self.assertFalse((self.base / 'amp').exists())


if __name__ == '__main__':
    unittest.main()
