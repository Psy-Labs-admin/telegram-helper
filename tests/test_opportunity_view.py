"""Synthetic completed-summary projection: no real archives or network AI."""
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_assistant import approval, chat_settings, opportunity_view, panel_server, retention
from tg_assistant.store import Store


class OpportunityViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.store.require_selected_storage(999)
        self.store.chat(-10010, 'Synthetic jobs', 'channel', 'synthetic_jobs', True)
        self.store.set_chat_allowed(-10010, True)
        self.topic = chat_settings.create_topic(self.store, 'Synthetic agency', 'Backend offers')
        chat_settings.set_topic_chats(self.store, self.topic, [-10010])
        retention.ensure_policy(self.store, 72)
        self.now = time.time()
        self.store.save(dict(chat_id=-10010, id=1, date=self.now-60, edit_date=None,
                             sender_id=7, text='Acme Backend Go 2 interviews @synthetic_hr PRIVATE_RAW_TAIL',
                             reply_to=None, media=None, outgoing=0, forwarded=0))
        self.store.db.commit(); approval.ensure_schema(self.store)

    def complete(self, items=None):
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(1,'Сводка','queued',?)", (self.now,))
        topic = chat_settings.get_topic(self.store, self.topic)
        self.store.db.execute('''INSERT INTO analysis_job_topics
          (update_id,topic_id,topic_revision,since,until,dispatch_mode,owner_id,bot_id)
          VALUES(1,?,?,?,?, 'direct',7,999)''', (self.topic, str(topic['revision']), self.now-86400, self.now))
        self.store.db.commit()
        item = dict(category='vacancy', title='Backend в Acme', detail='Go, два интервью',
                    source_ids=['-10010:1'], role='backend', priority=2, contacts=['@synthetic_hr'], risk_signals=[])
        with patch.object(approval.glm_api, 'send', return_value=(json.dumps({'items': items or [item]}), {})) as send:
            self.answer, _ = approval.execute_direct_topic(self.path, 'synthetic-key', 1, 7, 999)
            send.assert_called_once()
        self.store.db.execute("UPDATE jobs SET status='done' WHERE update_id=1")
        self.store.db.commit()

    def view(self):
        with patch.object(approval.glm_api, 'send', side_effect=AssertionError('View must not call AI')):
            with self.store.db:
                self.store.db.execute('BEGIN')
                return opportunity_view.latest(self.store, self.topic)

    def test_no_result_is_empty_without_creating_history(self):
        self.assertEqual(self.view()['state'], 'empty')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0], 0)

    def test_completed_direct_packet_projects_only_validated_fields_and_canonical_links(self):
        self.complete()
        result = self.view()
        self.assertEqual(result['state'], 'ready')
        self.assertEqual(result['counts'], {'project': 0, 'vacancy': 1})
        row = result['rows'][0]
        self.assertEqual(row['decision'], 'unknown')
        self.assertEqual(row['source_links'][0]['url'], 'https://t.me/synthetic_jobs/1')
        payload = json.dumps(result)
        for hidden in ('PRIVATE_RAW_TAIL', 'synthetic-key', 'authorization_context', 'fingerprint', 'requests', 'token'):
            self.assertNotIn(hidden, payload)

    def test_changed_topic_prompt_hides_result(self):
        self.complete(); chat_settings.update_topic(self.store, self.topic, prompt='New criteria')
        self.assertEqual(self.view()['state'], 'stale')

    def test_table_and_telegram_prepare_duplicates_once_with_identical_counts(self):
        source = dict(self.store.db.execute('SELECT * FROM messages WHERE id=1').fetchone())
        source['id'] = 2; self.store.save(source); self.store.db.commit()
        def offer(ref, title, detail):
            return dict(category='vacancy',title=title,detail=detail,source_ids=[ref],role='backend',
                        contacts=['@synthetic_hr'],risk_signals=[],opportunity=dict(
                            decision='clarify',reason='Уточнить оплату.',evidence=dict(source_id=ref,
                            company='Acme',position='Backend',offer='Go',stages='2 interviews',
                            application='@synthetic_hr',agency='')))
        first=offer('-10010:1','Backend','Разработка на Go')
        self.complete([first,first,offer('-10010:2','Другой заголовок','Иная формулировка модели')])
        result=self.view()
        self.assertEqual(result['counts']['vacancy'],2)
        self.assertIn('Вакансии: 2',self.answer)
        self.assertIn('Показано 2 из 2',self.answer)

    def test_removed_membership_and_revoked_access_hide_result(self):
        self.complete()
        self.store.db.execute('DELETE FROM topic_chats WHERE topic_id=?', (self.topic,)); self.store.db.commit()
        self.assertEqual(self.view()['rows'], [])
        self.store.db.execute('INSERT INTO topic_chats VALUES(?,?)', (self.topic, -10010))
        self.store.db.execute('DELETE FROM allowed_chats WHERE chat_id=-10010'); self.store.db.commit()
        self.assertEqual(self.view()['state'], 'stale')

    def test_edited_deleted_and_expired_sources_hide_result(self):
        self.complete()
        original = self.store.db.execute('SELECT text FROM messages WHERE id=1').fetchone()[0]
        for mutation in ("UPDATE messages SET text='Changed source' WHERE id=1",
                         "UPDATE messages SET deleted=1 WHERE id=1"):
            self.store.db.execute(mutation); self.store.db.commit()
            self.assertEqual(self.view()['rows'], [])
            self.store.db.execute('UPDATE messages SET text=?,deleted=0 WHERE id=1', (original,)); self.store.db.commit()
        self.store.set_meta('retention_watermark', self.now)
        self.assertEqual(self.view()['state'], 'stale')

    def test_timestamp_only_refresh_preserves_completed_direct_view(self):
        self.complete()
        before = self.view()
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now,)); self.store.db.commit()
        self.assertEqual(self.view(), before)

    def test_incomplete_batch_cannot_look_like_a_complete_result(self):
        self.complete()
        self.store.db.execute("UPDATE approval_batches SET state='failed'"); self.store.db.commit()
        self.assertEqual(self.view()['state'], 'stale')

    def test_changed_items_are_revalidated_against_visible_sources(self):
        self.complete()
        invented = {'category': 'vacancy', 'title': 'Offer', 'detail': 'Detail',
                    'source_ids': ['-10010:1'], 'contacts': ['@invented_contact']}
        self.store.db.execute('UPDATE approval_batches SET items=?', (json.dumps([invented]),)); self.store.db.commit()
        self.assertEqual(self.view()['state'], 'stale')

    def test_running_or_cancelled_job_has_no_rows(self):
        self.complete()
        self.store.db.execute("UPDATE jobs SET status='running' WHERE update_id=1"); self.store.db.commit()
        self.assertEqual(self.view()['state'], 'empty')
        self.store.db.execute("UPDATE jobs SET status='done' WHERE update_id=1")
        self.store.db.execute("UPDATE approval_packets SET state='cancelled'"); self.store.db.commit()
        self.assertEqual(self.view()['rows'], [])

    def test_changed_direct_origin_and_packet_integrity_are_rejected(self):
        self.complete()
        self.store.db.execute('UPDATE analysis_job_topics SET owner_id=8 WHERE update_id=1'); self.store.db.commit()
        self.assertEqual(self.view()['state'], 'stale')
        self.store.db.execute('UPDATE analysis_job_topics SET owner_id=7 WHERE update_id=1')
        self.store.db.execute("UPDATE approval_packets SET integrity='changed'"); self.store.db.commit()
        self.assertEqual(self.view()['state'], 'stale')

    def test_endpoint_requires_auth_and_rejects_ambiguous_topic_params(self):
        self.complete()
        token = 'a' * 64
        server = panel_server.make_server(self.path, token)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            def get(path, authenticated=True):
                connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=3)
                try:
                    connection.request('GET', path, headers={'Authorization': 'Bearer ' + token} if authenticated else {})
                    response = connection.getresponse()
                    return response.status, json.loads(response.read()), dict(response.getheaders())
                finally:
                    connection.close()
            path = '/api/opportunities?topic_id=' + str(self.topic)
            self.assertEqual(get(path, False)[0], 401)
            status, payload, headers = get(path)
            self.assertEqual(status, 200); self.assertEqual(payload['state'], 'ready')
            self.assertEqual(headers['Cache-Control'], 'no-store')
            for suffix in ('', '?topic_id=true', '?topic_id=1&topic_id=2', '?topic_id=1&extra=1'):
                self.assertEqual(get('/api/opportunities' + suffix)[0], 400)
        finally:
            server.shutdown(); thread.join(timeout=3); server.server_close()


if __name__ == '__main__':
    unittest.main()
