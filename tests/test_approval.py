import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from tg_assistant import approval
from tg_assistant.store import Store


class ApprovalTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.store.db.execute("INSERT INTO chats(id,title) VALUES(1,'Selected'),(2,'Private')")
        for chat in (1, 2):
            self.store.db.execute('INSERT INTO messages(chat_id,id,date,text) VALUES(?,?,?,?)', (chat, 1, time.time() - 100, 'approved-text' if chat == 1 else 'NEVER-EXPORT'))
        self.store.db.commit(); self.store.set_chat_allowed(1, True)

    def packet(self, question='Сводка за 90 дней'):
        packet = approval.create_packet(self.store, 1, question, 99, 77)
        approval.mark_preview_delivered(self.store, packet['id'])
        return packet

    def execute(self, packet):
        return approval.execute_approved(self.path, 'synthetic-key', packet['id'], packet['token'], 77, 99)

    def test_exact_preview_only_selected_and_long_period(self):
        p = self.packet(); content = {'coverage': json.loads(p['coverage']), 'fragments': []}
        self.assertNotIn('NEVER-EXPORT', p['body'])
        self.assertIn('approved-text', p['body'])
        self.assertEqual(content['coverage']['period'], '90d')
        preview = ''.join(p['preview_parts'])
        for message in json.loads(p['body'])['messages']:
            self.assertIn(message['content'], preview)
        self.assertIn(approval.glm_api.MODEL, preview)
        with patch.object(approval.glm_api, 'send', return_value=('answer', {})) as send:
            self.assertTrue(self.execute(p)[0].startswith('answer\n\nОграничения анализа:'))
            self.assertEqual(send.call_args.args[0], p['body'].encode())
            with self.assertRaises(approval.ApprovalError): self.execute(p)
            self.assertEqual(send.call_count, 1)

    def test_incomplete_preview_wrong_owner_nonce_expiry(self):
        p = approval.create_packet(self.store, 2, 'Сводка', 99, 77)
        for owner, token in ((77, p['token']), (88, p['token']), (77, 'wrong')):
            with self.assertRaises(approval.ApprovalError): approval.approve_packet(self.store, p['id'], token, owner, 99)
        approval.mark_preview_delivered(self.store, p['id'])
        with patch.object(approval.time, 'time', return_value=p['created'] + approval.TTL + 1):
            with self.assertRaises(approval.ApprovalError): self.execute(p)

    def test_edit_delete_title_deny_body_changes_prevent_send(self):
        mutations = ["UPDATE messages SET text='changed' WHERE chat_id=1",
                     "UPDATE messages SET deleted=1 WHERE chat_id=1",
                     "UPDATE chats SET title='changed' WHERE id=1",
                     'DELETE FROM allowed_chats WHERE chat_id=1',
                     "UPDATE approval_packets SET body='tampered'",
                     "UPDATE approval_packets SET sources='[]'"]
        for sql in mutations:
            with self.subTest(sql=sql):
                p = self.packet()
                self.store.db.execute(sql)
                # Validate mutations without exporting any packet.
                with self.assertRaises(approval.ApprovalError):
                    approval._validate(self.store, approval.get_packet(self.store, p['id']), p['token'], 77, 99)
                # Restore synthetic fixtures explicitly.
                self.store.db.execute("UPDATE messages SET text='approved-text',deleted=0 WHERE chat_id=1")
                self.store.db.execute("UPDATE chats SET title='Selected' WHERE id=1")
                self.store.db.execute('INSERT OR IGNORE INTO allowed_chats VALUES(1)'); self.store.db.commit()

    def test_concurrent_approval_only_one_network_request(self):
        p = self.packet()
        def run():
            try: return self.execute(p)
            except approval.ApprovalError: return None
        with patch.object(approval.glm_api, 'send', return_value=('answer', {})) as send:
            with ThreadPoolExecutor(2) as pool: results = list(pool.map(lambda _: run(), range(2)))
            self.assertEqual(send.call_count, 1)
            self.assertEqual(sum(result is not None for result in results), 1)

    def test_ambiguous_failure_no_retry_and_restart_invalidates(self):
        p = self.packet()
        with patch.object(approval.glm_api, 'send', side_effect=RuntimeError('synthetic-timeout')) as send:
            with self.assertRaises(RuntimeError): self.execute(p)
            with self.assertRaises(approval.ApprovalError): self.execute(p)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(approval.get_packet(self.store, p['id'])['state'], 'unknown')
        pending = self.packet(); approval.recover_packets(self.store)
        with self.assertRaises(approval.ApprovalError): self.execute(pending)

    def test_calendar_period_and_caps(self):
        p = self.packet('Сводка с 2026-01-01 по 2026-10-12')
        content = {'coverage': json.loads(p['coverage']), 'fragments': []}
        self.assertEqual(content['coverage']['period'], 'calendar')
        for n in range(2, 17):
            self.store.db.execute('INSERT INTO messages(chat_id,id,date,text) VALUES(1,?,?,?)', (n, time.time()-100+n, 'x' * 4000))
        self.store.db.commit()
        p = self.packet(); content = {'coverage': json.loads(p['coverage']), 'fragments': []}
        self.assertLessEqual(json.loads(p['body'])['messages'][1]['content'].count('x'), approval.MAX_TEXT)
        self.assertFalse(content['coverage']['sample_complete'])
        self.assertEqual(content['coverage']['saved_messages_in_period'], 16)

    def test_cancel_and_permissions_revision_reject_export(self):
        p = self.packet()
        self.assertFalse(approval.reject_packet(self.store, p['id'], p['token'], 88))
        self.assertTrue(approval.reject_packet(self.store, p['id'], p['token'], 77))
        with self.assertRaises(approval.ApprovalError): self.execute(p)
        p = self.packet(); self.store.set_chat_allowed(2, True)
        with self.assertRaises(approval.ApprovalError): self.execute(p)

    def test_quoted_search_keeps_period_and_utf16_preview_is_complete(self):
        p = self.packet('Найди «approved» за 90 дней')
        content = {'coverage': json.loads(p['coverage']), 'fragments': []}
        self.assertEqual(content['coverage']['retrieval_query'], 'approved')
        self.assertEqual(content['coverage']['period'], '90d')
        text = '😀' * 6000
        parts = approval._preview_parts(text)
        self.assertEqual(''.join(parts), text)
        self.assertTrue(all(len(v.encode('utf-16-le')) // 2 <= 3000 for v in parts))

    def test_no_selection_or_invalid_calendar_never_creates_packet(self):
        self.store.db.execute('DELETE FROM allowed_chats'); self.store.db.commit()
        with self.assertRaises(approval.ApprovalError): self.packet()
        with self.assertRaises(approval.ApprovalError): self.packet('за 2026-01-01')
        with self.assertRaises(approval.ApprovalError): self.packet('с 2026-01-01 по 9999-12-31')
