import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_assistant.store import Store
from tg_assistant import retention


class RetentionTests(unittest.TestCase):
    NOW = 2_000_000_000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'synthetic.sqlite')
        self.store.chat(1, 'Synthetic', 'group', None, False)
        self.store.set_chat_allowed(1, True)
        self.clock = patch('time.time', return_value=self.NOW)
        self.clock.start()

    def tearDown(self):
        self.clock.stop()
        self.store.db.close()
        self.tmp.cleanup()

    def save(self, id, date):
        return self.store.save(dict(chat_id=1, id=id, date=date, edit_date=None,
                                   sender_id=1, text='synthetic secret', reply_to=None,
                                   media=None, outgoing=0))

    def enable(self):
        retention.ensure_policy(self.store, now=self.NOW)

    def test_schema_reentry_with_active_clock_statement_preserves_trigger(self):
        self.enable()
        cursor = self.store.db.execute('SELECT retention_now() UNION ALL SELECT retention_now()')
        self.assertEqual(cursor.fetchone()[0], self.NOW)
        try:
            retention.ensure_schema(self.store)
            # The clock remains dynamic after schema checks and when time advances.
            with patch('time.time', return_value=self.NOW + 10):
                self.assertEqual(self.store.db.execute('SELECT retention_now()').fetchone()[0], self.NOW + 10)
                self.assertFalse(self.save(9, self.NOW - 72 * 3600))
                self.assertTrue(self.save(10, self.NOW + 10))
        finally:
            cursor.close()

    def test_reopened_connection_registers_dynamic_retention_clock(self):
        self.enable()
        other = Store(Path(self.tmp.name) / 'synthetic.sqlite')
        try:
            self.assertEqual(other.db.execute('SELECT retention_now()').fetchone()[0], self.NOW)
            other.db.execute('INSERT INTO messages(chat_id,id,date,text) VALUES(1,20,?,?)',
                             (self.NOW - 72 * 3600 - 1, 'expired'))
            self.assertIsNone(other.db.execute('SELECT id FROM messages WHERE id=20').fetchone())
        finally:
            other.db.close()

    def test_policy_opt_in_and_boundary(self):
        self.assertIsNone(retention.hours(self.store))
        self.assertTrue(self.save(1, 1))
        self.save(2, self.NOW - 72*3600)
        self.save(3, self.NOW - 72*3600 - 1)
        self.store.db.commit()
        self.enable()
        self.assertEqual([r[0] for r in self.store.db.execute('SELECT id FROM messages')], [2])
        self.assertTrue(self.store.db.execute('SELECT 1 FROM deletions WHERE id=1').fetchone())
        self.assertFalse(self.save(1, self.NOW))
        retention.ensure_policy(self.store, hours=48, now=self.NOW)
        self.assertEqual(retention.hours(self.store), 72)

    def test_old_direct_sql_and_late_transcript_blocked(self):
        self.enable()
        self.assertFalse(self.save(1, self.NOW - 72*3600 - 1))
        self.store.db.execute('INSERT INTO messages(chat_id,id,date,text) VALUES(1,2,?,?)', (self.NOW-300000, 'secret'))
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM messages WHERE id=2').fetchone())
        self.store.transcript(1, 2, 'late secret', 'done')
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM transcripts').fetchone())
        self.save(3, self.NOW - 72*3600)
        self.store.transcript(1, 3, 'spoken', 'done')
        self.store.db.commit()
        with patch('time.time', return_value=self.NOW+1):
            self.store.transcript(1, 3, 'late secret', 'done')
        self.assertEqual(self.store.db.execute('SELECT text FROM transcripts').fetchone()[0], 'spoken')

    def test_watermark_and_shorter_then_longer_policy(self):
        self.enable()
        self.save(1, self.NOW-50*3600)
        self.store.db.commit()
        retention.set_hours(self.store, 48, now=self.NOW)
        retention.set_hours(self.store, 72, now=self.NOW-3600)
        self.assertEqual(retention.cutoff(self.store, self.NOW-3600), self.NOW-48*3600)
        self.assertFalse(self.save(1, self.NOW))

    def test_derived_scrub_preserves_operational_state(self):
        from tg_assistant.approval import ensure_schema
        from tg_assistant.digests import ensure_schema as digest_schema
        ensure_schema(self.store)
        digest_schema(self.store)
        self.save(1, self.NOW-72*3600)
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(5,'question','ready','answer',?)", (self.NOW,))
        sources = json.dumps([dict(chat_id=1,id=1,date=self.NOW-72*3600,text='snapshot')])
        self.store.db.execute("INSERT INTO approval_packets(update_id,owner_id,bot_id,token,hash,body,revision,sources,created,state,question,coverage,topic) VALUES(5,1,2,'token','hash','body','0',?,?,'ready','question','coverage','topic')", (sources,self.NOW))
        self.store.db.execute("CREATE TABLE IF NOT EXISTS approval_batches(packet_id INTEGER,seq INTEGER,state TEXT,items TEXT)")
        self.store.db.execute("INSERT INTO approval_batches(packet_id,seq,state,items) VALUES(1,0,'done','secret')")
        self.store.db.execute("INSERT INTO dialogs VALUES(5,NULL,'quoted')")
        self.store.db.execute('INSERT INTO reminders(update_id,message_id,due) VALUES(5,1,?)', (self.NOW+500,))
        self.store.db.execute("INSERT INTO digest_runs VALUES(10,0,'snapshot','ready',?,0)", (self.NOW,))
        self.store.db.execute("INSERT INTO digest_batches(slot,seq,topic_id,body,sources,state,items) VALUES(10,0,1,'body',?,'done','items')", (sources,))
        self.store.db.execute("INSERT INTO digest_parts VALUES(10,0,'part','ready')")
        self.store.db.execute("INSERT INTO digest_budget VALUES('day',7,100)")
        self.store.db.execute("INSERT INTO digest_seen VALUES(1,'fingerprint',10)")
        self.store.db.execute('UPDATE chats SET cursor=99,backfill_offset=98 WHERE id=1')
        self.store.db.commit()
        self.enable()
        self.assertTrue(retention.job_live(self.store,5,self.NOW))
        retention.prune(self.store,now=self.NOW+1,force=True)
        job=self.store.db.execute('SELECT * FROM jobs WHERE update_id=5').fetchone()
        self.assertEqual(job['status'],'expired'); self.assertIsNone(job['answer'])
        self.assertFalse(retention.job_live(self.store,5,self.NOW+1))
        packet=self.store.db.execute('SELECT * FROM approval_packets').fetchone()
        self.assertEqual((packet['body'],packet['sources'],packet['topic']), ('','[]','{}'))
        self.assertEqual(self.store.db.execute('SELECT items FROM approval_batches').fetchone()[0], '[]')
        self.assertEqual(self.store.db.execute('SELECT text FROM digest_parts').fetchone()[0], '')
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'cancelled')
        self.assertEqual(self.store.db.execute('SELECT calls FROM digest_budget').fetchone()[0],7)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM digest_seen').fetchone()[0],1)
        self.assertEqual(self.store.db.execute('SELECT cursor FROM chats').fetchone()[0],99)
        self.assertEqual(self.store.allowed_chats(), (1,))
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM reminders').fetchone())
        self.assertIsNone(self.store.db.execute('SELECT quoted FROM dialogs').fetchone()[0])
        self.store.db.execute("UPDATE jobs SET status='ready',answer='resurrected' WHERE update_id=5")
        self.assertEqual(self.store.db.execute('SELECT status FROM jobs').fetchone()[0],'expired')

    def test_unknown_dates_fail_closed_and_unknown_deletions_survive(self):
        self.store.db.execute("INSERT INTO messages(chat_id,id,date,text) VALUES(1,1,NULL,'secret')")
        self.store.db.execute('INSERT INTO deletions VALUES(1,999)')
        self.store.db.commit();self.enable()
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM messages').fetchone())
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM deletions').fetchone()[0],2)

    def test_telegram_deletion_removes_searchable_payload_with_policy(self):
        self.enable();self.save(1,self.NOW);self.store.db.commit()
        self.store.delete(1,[1])
        row=self.store.db.execute('SELECT text,deleted FROM messages').fetchone()
        self.assertEqual(tuple(row),('',1))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM message_search WHERE message_search MATCH 'secret'").fetchone()[0],0)

    def test_invalid_infinite_date_also_scrubs_transcript(self):
        self.store.db.execute("INSERT INTO messages(chat_id,id,date,text) VALUES(1,1,?,'secret')", (float('inf'),))
        self.store.transcript(1,1,'spoken','done');self.store.db.commit();self.enable()
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM transcripts').fetchone())

    def test_cleanup_failure_marks_pending_after_logical_purge(self):
        self.save(1,self.NOW-300000);self.store.db.commit()
        with patch.object(self.store,'_compact_selected_storage',side_effect=OSError('synthetic failure')):
            self.enable()
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM messages').fetchone())
        self.assertEqual(self.store.meta('cleanup_pending'),'1')

    def test_original_source_deadline_blocks_late_generation_without_sweep(self):
        self.enable();self.save(1,self.NOW-72*3600)
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(1,'question','running',?)", (self.NOW,))
        self.assertTrue(retention.register_sources(self.store,1,[{'chat_id':1,'id':1}],now=self.NOW))
        self.store.db.commit()
        with patch('time.time',return_value=self.NOW+1):
            self.assertFalse(retention.job_live(self.store,1))
            self.store.db.execute("UPDATE jobs SET answer='late answer',status='ready' WHERE update_id=1")
        self.assertIsNone(self.store.db.execute('SELECT answer FROM jobs').fetchone()[0])

    def test_dialog_and_reminders_cannot_reuse_expired_source_between_sweeps(self):
        self.enable();self.save(1,self.NOW-72*3600)
        for update in (1,2,3,4):
            self.store.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(?,'question','done','answer',?)", (update,self.NOW))
        retention.register_sources(self.store,1,[{'chat_id':1,'id':1}],now=self.NOW)
        self.store.link_message(101,1)
        self.assertTrue(self.store.continue_dialog(2,{'message_id':101}))
        self.assertTrue(self.store.follow_up(3,2))
        self.assertEqual(self.store.db.execute('SELECT expires FROM retention_jobs WHERE update_id=3').fetchone()[0],self.NOW-72*3600)
        self.assertTrue(self.store.dialog(2))
        self.store.remind(1,101,self.NOW)
        self.store.request_reminder(501,1,101)
        self.store.db.commit()
        with patch('time.time',return_value=self.NOW+1):
            self.assertIsNone(self.store.dialog(2))
            self.assertFalse(self.store.continue_dialog(4,{'message_id':101}))
            self.assertFalse(self.store.follow_up(4,1))
            self.assertFalse(self.store.remind(1,101,self.NOW+1))
            self.assertFalse(self.store.request_reminder(502,1,101))
            self.assertIsNone(self.store.reminder_request(501,self.NOW-10))
            self.assertEqual(self.store.due_reminders(self.NOW+1),[])
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM dialogs WHERE update_id=4').fetchone())

    def test_unknown_quoted_input_requires_live_current_job(self):
        self.enable()
        self.assertFalse(self.store.continue_dialog(999,{'message_id':100,'text':'unbounded quote'}))
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(1,'question','queued',?)", (self.NOW,))
        self.assertTrue(self.store.continue_dialog(1,{'message_id':100,'text':'explicit quote'}))
        self.assertEqual(self.store.dialog(1),[{'quoted_message':'explicit quote'}])
        with patch('time.time',return_value=self.NOW+72*3600+1):
            self.assertIsNone(self.store.dialog(1))

    def test_guard_interval_and_legacy_answer(self):
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,answer,created) VALUES(1,'old','done','historical',?)", (self.NOW-10,))
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,created) VALUES(2,'command','pending',?)", (self.NOW,))
        self.store.db.commit();self.enable()
        self.assertFalse(retention.job_live(self.store,1,self.NOW))
        self.assertTrue(retention.job_live(self.store,2,self.NOW))
        with patch.object(self.store,'_compact_selected_storage') as compact:
            retention.prune(self.store,now=self.NOW+30)
            retention.prune(self.store,now=self.NOW+61)
            compact.assert_not_called()

if __name__ == '__main__':
    unittest.main()
