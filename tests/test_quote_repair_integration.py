"""Grounded quote formatting survives execution, diagnostics and report reads."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_assistant import approval, chat_settings, report_results
from tg_assistant.store import Store


class QuoteRepairIntegrationTests(unittest.TestCase):
    def test_whitespace_repair_is_grounded_persisted_and_counted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'synthetic.sqlite3'
            store = Store(path)
            self.addCleanup(store.db.close)
            now = time.time()
            store.chat(10, 'Synthetic', 'group', None, False)
            store.set_chat_allowed(10, True)
            topic = chat_settings.create_topic(store, 'Synthetic', 'Find development roles.')
            chat_settings.set_topic_chats(store, topic, [10])
            store.save(dict(chat_id=10, id=1, date=now-30, edit_date=None, sender_id=1,
                            text='Acme Backend Python\nremote Apply\n@recruiter', reply_to=None,
                            media=None, outgoing=0, forwarded=0))
            store.db.commit()
            approval.ensure_schema(store)
            revision = str(chat_settings.topic_snapshot(store, topic)['revision'])
            store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(1,'Summary','queued',?)", (now,))
            store.db.execute("""INSERT INTO analysis_job_topics
                (update_id,topic_id,topic_revision,since,until,dispatch_mode,owner_id,bot_id)
                VALUES(1,?,?,?,?,'direct',7,99)""", (topic, revision, now-86400, now))
            store.db.commit()
            item = dict(category='vacancy', title='Backend', detail='Python development',
                        source_ids=['10:1'], role='backend', contacts=['@recruiter'],
                        opportunity=dict(decision='clarify', reason='Уточнить условия.', evidence=dict(
                            source_id='10:1', company='Acme', position='Backend', offer='Python remote',
                            stages='', application='Apply @recruiter', agency='')))
            with patch.object(approval.glm_api, 'send', return_value=(json.dumps({'items': [item]}), {})) as send:
                answer, _ = approval.execute_direct_topic(path, 'synthetic', 1, 7, 99)
            send.assert_called_once()
            self.assertIn('1 из 1', answer)
            self.assertIn('@recruiter', answer)
            self.assertNotIn('Apply\n@recruiter', answer)
            attempt = store.db.execute('SELECT state,whitespace_quotes_restored FROM approval_batch_attempts').fetchone()
            self.assertEqual(tuple(attempt), ('sent', 2))
            loaded = report_results.get_validated(store, 'manual:1')
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded[0]['rows'][0]['offer'], 'Python\nremote')
            self.assertEqual(loaded[0]['rows'][0]['application'], 'Apply\n@recruiter')
            self.assertEqual(loaded[0]['coverage']['processing'], 'complete')
