"""Owner-bound direct topic execution; no real Telegram or cloud calls."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from tg_assistant import approval, chat_settings, opportunity_view, report_results, retention
from tg_assistant.store import Store


class DirectTopicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.store.chat(10, 'Selected', 'group', None, False)
        self.store.set_chat_allowed(10, True)
        self.topic = chat_settings.create_topic(self.store, 'Synthetic direct', 'Useful facts and authors.')
        chat_settings.set_topic_chats(self.store, self.topic, [10])
        self.now = time.time()
        self.store.save(dict(chat_id=10, id=1, date=self.now-60, edit_date=None, sender_id=1,
                             text='synthetic evidence', reply_to=None, media=None, outgoing=0, forwarded=0,
                             sender_name='Synthetic author'))
        self.store.db.commit(); approval.ensure_schema(self.store)

    def queue(self, ident=1, mode='direct', owner=7, bot=99, **changes):
        topic = chat_settings.topic_snapshot(self.store, self.topic)
        values = dict(update_id=ident, topic_id=self.topic, topic_revision=str(topic['revision']),
                      since=self.now-86400, until=self.now, dispatch_mode=mode, owner_id=owner, bot_id=bot)
        values.update(changes)
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(?,'Сводка','queued',?)", (ident, self.now))
        self.store.db.execute('INSERT INTO analysis_job_topics(' + ','.join(values) + ') VALUES(' + ','.join('?' for _ in values) + ')', tuple(values.values()))
        self.store.db.commit()

    def execute(self, ident=1, owner=7, bot=99):
        return approval.execute_direct_topic(self.path, 'synthetic', ident, owner, bot)

    def packet(self):
        row = self.store.db.execute('SELECT id FROM approval_packets ORDER BY id DESC LIMIT 1').fetchone()
        return approval.get_packet(self.store, row[0])

    def test_direct_executes_without_preview_and_replay_refused(self):
        self.queue()
        with patch.object(approval.glm_api, 'send', return_value=('{"items":[]}', {})) as send:
            self.assertIn('проанализировано 1 из 1', self.execute()[0]); send.assert_called_once()
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_called_once()
        packet = self.packet()
        self.assertEqual(packet['authorization_mode'], 'direct'); self.assertEqual(packet['preview_delivered'], 0)
        self.assertEqual(packet['state'], 'sent')
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs WHERE update_id=1').fetchone()[0], 'running')

    def test_wrong_identities_or_legacy_or_generic_never_create_packet_or_send(self):
        self.queue(); self.queue(2, mode='preview'); self.queue(3, mode='direct', owner=None)
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(4,'generic','queued',?)", (self.now,)); self.store.db.commit()
        with patch.object(approval.glm_api, 'send') as send:
            for args in ((1,8,99),(1,7,98),(2,7,99),(3,7,99),(4,7,99)):
                with self.assertRaises(approval.ApprovalError): self.execute(*args)
            send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_manual_topic_packet_still_requires_actual_delivered_preview(self):
        packet = approval.create_packet(self.store, 1, 'Сводка', 99, 7, topic_id=self.topic)
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_approved(self.path, 'synthetic', packet['id'], packet['token'], 7, 99)
            send.assert_not_called()
        self.assertEqual(packet['authorization_mode'], 'preview')

    def test_direct_packet_cannot_use_manual_approval_api(self):
        self.queue()
        with patch.object(approval.glm_api, 'send', return_value=('{"items":[]}', {})):
            self.execute()
        packet = self.packet()
        self.store.db.execute("UPDATE approval_packets SET state='pending',preview_delivered=1 WHERE id=?", (packet['id'],)); self.store.db.commit()
        with self.assertRaises(approval.ApprovalError): approval.approve_packet(self.store, packet['id'], packet['token'], 7, 99)

    def test_concurrent_execute_claims_once(self):
        self.queue()
        def execute_once():
            try: return self.execute()
            except approval.ApprovalError: return None
        with patch.object(approval.glm_api, 'send', return_value=('{"items":[]}', {})) as send:
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: execute_once(), range(2)))
            self.assertEqual(sum(result is not None for result in results), 1); send.assert_called_once()

    def test_cancel_queued_before_packet_and_wrong_owner_refused(self):
        self.queue()
        self.assertFalse(approval.cancel_direct_job(self.store, 1, 8, 99))
        self.assertTrue(approval.cancel_direct_job(self.store, 1, 7, 99))
        self.assertFalse(approval.cancel_direct_job(self.store, 1, 7, 99))
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_cancel_after_claim_before_preparation_prevents_packet(self):
        self.queue(); original = approval._create_packet
        def cancel(store, *args, **kwargs):
            self.assertTrue(approval.cancel_direct_job(self.store, 1, 7, 99))
            return original(store, *args, **kwargs)
        with patch.object(approval, '_create_packet', side_effect=cancel), patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_cancel_first_batch_discards_result_and_stops_following_send(self):
        self.store.db.execute("UPDATE messages SET text=? WHERE id=1", ('x'*22000,)); self.store.db.commit(); self.queue()
        def cancel(body, key):
            self.assertTrue(approval.cancel_direct_job(self.store, 1, 7, 99))
            return '{"items":[]}', {}
        with patch.object(approval.glm_api, 'send', side_effect=cancel) as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_called_once()
        self.assertEqual(self.packet()['state'], 'cancelled')
        self.assertEqual(self.store.db.execute('SELECT status,answer FROM jobs WHERE update_id=1').fetchone()[0], 'done')

    def test_frozen_job_change_after_response_is_rejected(self):
        self.queue()
        def mutate(body, key):
            self.store.db.execute('UPDATE analysis_job_topics SET until=until+1 WHERE update_id=1'); self.store.db.commit()
            return '{"items":[]}', {}
        with patch.object(approval.glm_api, 'send', side_effect=mutate):
            with self.assertRaises(approval.ApprovalError): self.execute()
        self.assertNotEqual(self.packet()['state'], 'sent')

    def test_topic_revision_change_consumes_job_without_packet(self):
        self.queue(); chat_settings.update_topic(self.store, self.topic, prompt='Changed')
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError) as error: self.execute()
            self.assertNotIn('предпросмотр', str(error.exception)); send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs WHERE update_id=1').fetchone()[0], 'running')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_source_edit_after_response_rejected(self):
        self.queue()
        def mutate(body, key):
            self.store.db.execute("UPDATE messages SET sender_name='changed' WHERE id=1"); self.store.db.commit()
            return '{"items":[]}', {}
        with patch.object(approval.glm_api, 'send', side_effect=mutate):
            with self.assertRaises(approval.ApprovalError) as error: self.execute()
            self.assertNotIn('предпросмотр', str(error.exception))
        self.assertNotEqual(self.packet()['state'], 'sent')

    def test_timestamp_refresh_during_response_persists_report_and_local_view(self):
        self.store.set_meta('collector_bot_id', '99')
        self.queue()
        def refresh(body, key):
            self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now,))
            self.store.db.commit()
            return json.dumps({'items': [dict(category='useful', title='Finding',
                detail='Validated synthetic finding', source_ids=['10:1'])]}), {}
        with patch.object(approval.glm_api, 'send', side_effect=refresh) as send:
            self.assertIn('проанализировано 1 из 1', self.execute()[0])
            send.assert_called_once()
        packet = self.packet()
        self.assertEqual(packet['state'], 'sent')
        ident = f"manual:{packet['id']}"
        report = report_results.get_report(self.store, ident)
        self.assertEqual(report['source_policy'], report_results.DIRECT_SOURCE_POLICY)
        self.assertEqual(report['findings'][0]['title'], 'Finding')
        self.store.db.execute("UPDATE jobs SET status='done' WHERE update_id=1")
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now + 1,))
        self.store.db.commit()
        self.assertEqual(report_results.get_report(self.store, ident)['findings'], report['findings'])
        self.assertEqual(opportunity_view.latest(self.store, self.topic)['state'], 'ready')

    def test_direct_still_rejects_each_changed_evidence_field_after_response(self):
        mutations = [('messages', 'text', 'changed contact @other'),
            ('messages', 'sender_id', 2), ('messages', 'sender_name', 'Changed'),
            ('messages', 'sender_username', 'changed'), ('messages', 'forwarded', 1),
            ('messages', 'forward_chat_id', 20), ('messages', 'media', 'photo'),
            ('messages', 'date', self.now-61), ('messages', 'forum_topic_id', 9),
            ('messages', 'reply_to', 2), ('messages', 'deleted', 1),
            ('chats', 'title', 'Changed'),
            ('chats', 'username', 'changed'), ('chats', 'kind', 'channel'),
            ('chats', 'is_channel', 1)]
        for ident, (table, column, value) in enumerate(mutations, 1):
            with self.subTest(table=table, column=column):
                row_id = 1 if table == 'messages' else 10
                original = self.store.db.execute(f'SELECT {column} FROM {table} WHERE id=?', (row_id,)).fetchone()[0]
                self.queue(ident)
                def mutate(body, key):
                    self.store.db.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (value, row_id))
                    self.store.db.commit()
                    return '{"items":[]}', {}
                with patch.object(approval.glm_api, 'send', side_effect=mutate):
                    with self.assertRaises(approval.ApprovalError):
                        self.execute(ident)
                self.assertNotEqual(self.packet()['state'], 'sent')
                self.store.db.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (original, row_id))
                self.store.db.commit()

    def test_preview_timestamp_refresh_after_response_still_rejected(self):
        packet = approval.create_packet(self.store, 1, 'Сводка', 99, 7, topic_id=self.topic)
        approval.mark_preview_delivered(self.store, packet['id'])
        def refresh(body, key):
            self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now,))
            self.store.db.commit()
            return '{"items":[]}', {}
        with patch.object(approval.glm_api, 'send', side_effect=refresh):
            with self.assertRaises(approval.ApprovalError):
                approval.execute_approved(self.path, 'synthetic', packet['id'], packet['token'], 7, 99)
        self.assertNotEqual(self.packet()['state'], 'sent')

    def test_source_retention_expiry_after_response_rejected(self):
        retention.ensure_policy(self.store, 72); self.queue()
        def expire(body, key):
            self.store.set_meta('retention_watermark', self.now)
            return '{"items":[]}', {}
        with patch.object(approval.glm_api, 'send', side_effect=expire):
            with self.assertRaises(approval.ApprovalError): self.execute()
        self.assertNotEqual(self.packet()['state'], 'sent')

    def test_invalid_frozen_bounds_consume_once_without_cloud(self):
        self.queue(until=None)
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError): self.execute()
            with self.assertRaises(approval.ApprovalError): self.execute()
            send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs WHERE update_id=1').fetchone()[0], 'running')

    def test_cancel_refuses_legacy_and_completed_jobs(self):
        self.queue(mode='preview'); self.queue(2)
        self.store.db.execute("UPDATE jobs SET status='ready' WHERE update_id=2"); self.store.db.commit()
        self.assertFalse(approval.cancel_direct_job(self.store, 1, 7, 99))
        self.assertFalse(approval.cancel_direct_job(self.store, 2, 7, 99))

    def test_topic_removed_before_execution_consumes_job_and_has_direct_error(self):
        self.queue()
        self.store.db.execute('DELETE FROM chat_topics WHERE id=?', (self.topic,)); self.store.db.commit()
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError) as error: self.execute()
            self.assertIn('Тема удалена', str(error.exception)); send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs WHERE update_id=1').fetchone()[0], 'running')

    def test_access_revocation_after_response_discards_result(self):
        self.queue()
        def revoke(body, key):
            self.store.db.execute('DELETE FROM allowed_chats WHERE chat_id=10'); self.store.db.commit()
            return '{"items":[]}', {}
        with patch.object(approval.glm_api, 'send', side_effect=revoke):
            with self.assertRaises(approval.ApprovalError): self.execute()
        self.assertNotEqual(self.packet()['state'], 'sent')

    def test_preview_packet_integrity_preserves_legacy_hash_formula(self):
        packet = approval.create_packet(self.store, 1, 'Сводка', 99, 7, topic_id=self.topic)
        original_fields = ('update_id','owner_id','bot_id','token','hash','body','revision','sources',
                           'created','question','coverage','topic')
        legacy = approval._hash(approval._json({key:packet[key] for key in original_fields}))
        self.assertEqual(packet['integrity'], legacy)
        self.store.db.execute("UPDATE approval_packets SET authorization_mode='direct' WHERE id=?", (packet['id'],)); self.store.db.commit()
        with patch.object(approval.glm_api, 'send') as send:
            with self.assertRaises(approval.ApprovalError): approval.execute_approved(self.path, 'synthetic', packet['id'], packet['token'], 7, 99)
            send.assert_not_called()
