"""Snapshots use only synthetic temporary SQLite data and mocked sends."""
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_assistant import approval, chat_settings, digest_content, digests, report_coverage, report_results, topic_summary
from tg_assistant.store import Store


class ReportResultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.now = time.time()
        self.store.chat(10, 'Synthetic selected', 'supergroup', 'synthetic_channel', True)
        self.store.set_chat_allowed(10, True)
        self.topic_id = chat_settings.create_topic(self.store, 'Synthetic topic', 'SECRET OWNER PROMPT')
        chat_settings.set_topic_chats(self.store, self.topic_id, [10])
        self.store.save(dict(chat_id=10, id=1, date=self.now-60, edit_date=None, sender_id=3,
                            sender_name='Synthetic author', sender_username='synthetic_author', forwarded=0,
                            forward_chat_id=None, text='SECRET RAW TEXT: Company position offer', reply_to=None, media=None, outgoing=0))
        self.store.db.commit()
        self.topic = chat_settings.topic_snapshot(self.store, self.topic_id)
        self.sources = [report_results._source(self.store, 10, 1)]
        self.item = dict(category='project', title='Synthetic project', detail='Validated result', source_ids=['10:1'])

    def save(self, **kwargs):
        params = dict(report_id='manual:100', origin='manual', topic=self.topic, since=self.now-3600, until=self.now,
            items=[self.item], sources=self.sources,
            coverage=report_coverage.normalize({'total': 1, 'analyzed': 1}), state='ready',
            lineage=report_results.request_lineage(topic_summary.plan(self.sources, self.topic, 'Synthetic question')),
            packet_id=100, now=self.now)
        params.update(kwargs)
        report_results.save_report(self.store, **params)
        self.store.db.commit()
        return params['report_id']

    def test_snapshot_contains_no_raw_source_or_prompt_and_read_does_not_write(self):
        ident = self.save()
        payload = self.store.db.execute('SELECT payload FROM report_results').fetchone()[0]
        self.assertNotIn('SECRET RAW TEXT', payload)
        self.assertNotIn('SECRET OWNER PROMPT', payload)
        before = self.store.db.total_changes
        report = report_results.get_report(self.store, ident, self.now)
        self.assertEqual(report['rows'][0]['title'], 'Synthetic project')
        self.assertEqual(report['counts'], {'project': 1, 'vacancy': 0})
        self.assertEqual(report['coverage']['analyzed'], 1)
        self.assertEqual(report['delivery'], 'unknown')
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(report_results.get_report(self.store, ident, self.now)['rows'][0]['row_id'], report['rows'][0]['row_id'])

    def test_content_edit_author_forward_forum_and_access_changes_hide_content(self):
        for column, value in (('text', 'Changed'), ('sender_name', 'Changed'), ('forwarded', 1), ('forum_topic_id', 9)):
            with self.subTest(column=column):
                ident = self.save()
                original = self.store.db.execute(f'SELECT {column} FROM messages WHERE id=1').fetchone()[0]
                self.store.db.execute(f'UPDATE messages SET {column}=? WHERE id=1', (value,))
                self.assertIsNone(report_results.get_report(self.store, ident, self.now))
                self.store.db.execute(f'UPDATE messages SET {column}=? WHERE id=1', (original,))
        self.store.db.commit()
        ident = self.save()
        chat_settings.update_topic(self.store, self.topic_id, prompt='Changed prompt')
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))
        self.assertEqual(report_results.prune(self.store, self.now), 1)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM report_results').fetchone()[0], 0)

    def test_expiry_uses_oldest_source_and_prunes_physical_content(self):
        ident = self.save()
        report = report_results.get_report(self.store, ident, self.now)
        self.assertEqual(report['expires_at'], self.sources[0]['date'] + 72*3600)
        self.assertIsNone(report_results.get_report(self.store, ident, report['expires_at']))
        self.assertEqual(report_results.prune(self.store, report['expires_at']), 1)

    def test_save_checks_validated_source_version(self):
        self.store.db.execute("UPDATE messages SET text='Changed after validation' WHERE id=1")
        ident = self.save()
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))

    def test_default_save_rejects_timestamp_refresh(self):
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now,))
        self.save()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM report_results').fetchone()[0], 0)

    def test_direct_policy_ignores_only_edit_stamp_at_save_and_read(self):
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now,))
        ident = self.save(source_policy=report_results.DIRECT_SOURCE_POLICY)
        report = report_results.get_report(self.store, ident, self.now)
        self.assertEqual(report['source_policy'], report_results.DIRECT_SOURCE_POLICY)
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now+1,))
        self.assertEqual(report_results.get_report(self.store, ident, self.now), report)
        self.store.db.execute("UPDATE messages SET text='Changed contact @other' WHERE id=1")
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))
        self.store.db.execute('DELETE FROM report_results')
        self.save(source_policy=report_results.DIRECT_SOURCE_POLICY)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM report_results').fetchone()[0], 0)

    def test_direct_policy_rejects_each_other_source_change(self):
        ident = self.save(source_policy=report_results.DIRECT_SOURCE_POLICY)
        mutations = [('messages', 'text', 'Changed @other'), ('messages', 'sender_id', 4),
            ('messages', 'sender_name', 'Changed'), ('messages', 'sender_username', 'changed'),
            ('messages', 'forwarded', 1), ('messages', 'forward_chat_id', 20),
            ('messages', 'media', 'photo'), ('messages', 'date', self.now-61),
            ('messages', 'forum_topic_id', 9), ('messages', 'reply_to', 2),
            ('messages', 'deleted', 1), ('chats', 'title', 'Changed'),
            ('chats', 'username', 'changed'), ('chats', 'kind', 'channel'),
            ('chats', 'is_channel', 0)]
        for table, column, value in mutations:
            with self.subTest(table=table, column=column):
                row_id = 1 if table == 'messages' else 10
                original = self.store.db.execute(f'SELECT {column} FROM {table} WHERE id=?', (row_id,)).fetchone()[0]
                self.store.db.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (value, row_id))
                self.assertIsNone(report_results.get_report(self.store, ident, self.now))
                self.store.db.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (original, row_id))

    def test_legacy_policy_and_source_hash_remain_strict_without_rewriting(self):
        source = self.sources[0]
        fields = ('chat_id', 'id', 'text', 'date', 'edit_date', 'deleted', 'sender_id', 'sender_name',
                  'sender_username', 'forwarded', 'forward_chat_id', 'forum_topic_id', 'reply_to',
                  'media', 'title', 'username', 'kind', 'is_channel')
        legacy_hash = hashlib.sha256(json.dumps({k: source.get(k) for k in fields}, ensure_ascii=False,
            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.assertEqual(report_results.source_version(source), legacy_hash)
        ident = self.save()
        payload = json.loads(self.store.db.execute('SELECT payload FROM report_results').fetchone()[0])
        self.assertEqual(payload.pop('source_policy'), report_results.STRICT_SOURCE_POLICY)
        self.store.db.execute('UPDATE report_results SET payload=?,integrity=?',
                             (report_results._json(payload), report_results._hash(payload)))
        before = self.store.db.total_changes
        self.assertEqual(report_results.get_validated(self.store, ident, self.now)[0]['source_policy'],
                         report_results.STRICT_SOURCE_POLICY)
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(self.store.db.execute('SELECT payload FROM report_results').fetchone()[0], report_results._json(payload))
        self.store.db.execute('UPDATE messages SET edit_date=? WHERE id=1', (self.now,))
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))

    def test_unknown_source_policy_fails_closed_and_policy_is_integrity_covered(self):
        with self.assertRaises(ValueError):
            report_results.source_version(self.sources[0], 'unknown')
        with self.assertRaises(ValueError):
            self.save(source_policy='unknown')
        ident = self.save()
        payload = json.loads(self.store.db.execute('SELECT payload FROM report_results').fetchone()[0])
        payload['source_policy'] = report_results.DIRECT_SOURCE_POLICY
        self.store.db.execute('UPDATE report_results SET payload=?', (report_results._json(payload),))
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))
        payload['source_policy'] = 'unknown'
        self.store.db.execute('UPDATE report_results SET payload=?,integrity=?',
                             (report_results._json(payload), report_results._hash(payload)))
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))

    def test_fragment_lineage_rejects_whole_source_widening(self):
        request = json.loads(topic_summary.plan(self.sources, self.topic, 'Synthetic')[0])
        content = json.loads(request['messages'][1]['content'])
        content['fragments'][0]['text'] = 'SECRET'
        request['messages'][1]['content'] = json.dumps(content)
        evidence = dict(source_id='10:1', company='Company', position='', offer='', stages='', application='', agency='')
        item = dict(self.item, opportunity=dict(decision='clarify', reason='Synthetic', evidence=evidence))
        ident = self.save(items=[item], lineage=report_results.request_lineage([json.dumps(request)]))
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))

    def test_manual_finalization_persists_all_categories_and_delivery_independent(self):
        packet = approval.create_packet(self.store, 55, 'Synthetic summary', 99, 7,
                                       topic_id=self.topic_id, since=self.now-3600, until=self.now)
        approval.mark_preview_delivered(self.store, packet['id'])
        def answer(body, key):
            return json.dumps({'items': [self.item, dict(self.item, category='useful', title='General finding')]}), {}
        with patch.object(approval.glm_api, 'send', side_effect=answer):
            approval.execute_approved(self.path, 'synthetic-key', packet['id'], packet['token'], 7, 99)
        report = report_results.get_report(self.store, f"manual:{packet['id']}")
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['source_policy'], report_results.STRICT_SOURCE_POLICY)
        self.assertEqual(len(report['findings']), 1)
        self.assertEqual(report['delivery'], 'unknown')

    def test_snapshot_preserves_displayed_offer_multiplicity_without_second_prepare(self):
        self.store.save(dict(self.sources[0], id=2))
        self.store.db.commit()
        def offer(ref, title):
            evidence = dict(source_id=ref, company='Company', position='position', offer='offer',
                            stages='', application='', agency='')
            return dict(self.item, source_ids=[ref], title=title,
                        opportunity=dict(decision='clarify', reason='Synthetic check', evidence=evidence))
        first = offer('10:1', 'First')
        packet = approval.create_packet(self.store, 56, 'Synthetic summary', 99, 7,
                                       topic_id=self.topic_id, since=self.now-3600, until=self.now)
        approval.mark_preview_delivered(self.store, packet['id'])
        with patch.object(approval.glm_api, 'send', return_value=(json.dumps({'items': [first, first, offer('10:2', 'Second')]}), {})):
            answer, _ = approval.execute_approved(self.path, 'synthetic-key', packet['id'], packet['token'], 7, 99)
        report = report_results.get_report(self.store, f"manual:{packet['id']}")
        self.assertEqual(report['counts']['project'], 2)
        self.assertIn('Заказы: 2', answer)
        self.assertEqual(len(report['rows']), 2)

    def test_scheduled_snapshot_survives_delivery_cleanup_and_disable(self):
        from tests import test_digests
        fixture = test_digests.DigestTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.message()
        fixture.activate()
        fixture.execute()
        ident = f"scheduled:{fixture.slot}:{fixture.topic}"
        report = report_results.get_report(fixture.store, ident)
        self.assertIsNotNone(report)
        self.assertEqual(report['source_policy'], report_results.STRICT_SOURCE_POLICY)
        self.assertEqual(len(report['rows']), 1)
        self.assertEqual(report['delivery'], 'pending')
        digests.deliver(test_digests.FakeBot(), fixture.store)
        self.assertEqual(fixture.store.db.execute('SELECT count(*) FROM digest_batches').fetchone()[0], 0)
        report = report_results.get_report(fixture.store, ident)
        self.assertEqual(report['delivery'], 'sent')
        self.assertEqual(len(report['rows']), 1)
        digests.disable(fixture.store)
        self.assertEqual(len(report_results.get_report(fixture.store, ident)['rows']), 1)

    def test_scheduled_snapshot_contains_only_fresh_displayed_findings(self):
        from tests import test_digests
        fixture = test_digests.DigestTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.message()
        fixture.activate()
        fixture.execute()
        ident = f"scheduled:{fixture.slot}:{fixture.topic}"
        _, items, sources = report_results.get_validated(fixture.store, ident)
        for item in items:
            for fingerprint in digest_content.item_fingerprints(item, sources):
                fixture.store.db.execute('INSERT OR REPLACE INTO digest_seen VALUES(?,?,?)', (fixture.topic, fingerprint, fixture.slot))
        fixture.store.db.commit()
        digests.finalize(fixture.store, fixture.slot)
        report = report_results.get_report(fixture.store, ident)
        self.assertEqual(report['rows'], [])
        self.assertEqual(report['coverage']['repeated'], 1)
        self.assertEqual(report['coverage']['analyzed'], 1)

    def test_failure_notice_delivery_does_not_mean_successful_analysis(self):
        from tests import test_digests
        fixture = test_digests.DigestTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.message()
        fixture.activate()
        slot = digests.due_run(fixture.store, fixture.slot + 10)
        digests.fail_run(fixture.store, slot)
        digests.deliver(test_digests.FakeBot(), fixture.store)
        report = report_results.get_report(fixture.store, f"scheduled:{slot}:{fixture.topic}")
        self.assertEqual(report['state'], 'failed')
        self.assertEqual(report['coverage']['processing'], 'failed')
        self.assertEqual(report['delivery'], 'sent')
        self.assertEqual(report['rows'], [])

    def test_legacy_run_is_metadata_only_and_not_empty_success(self):
        from tests import test_digests
        fixture = test_digests.DigestTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.activate()
        slot = digests.due_run(fixture.store, fixture.slot + 10)
        fixture.store.db.execute("UPDATE digest_runs SET state='delivered'")
        fixture.store.db.commit()
        report = report_results.get_report(fixture.store, f"scheduled:{slot}:{fixture.topic}")
        self.assertEqual(report['state'], 'stale')
        self.assertTrue(report['metadata_only'])
        self.assertEqual(report['delivery'], 'sent')
        self.assertEqual(report['rows'], [])
        self.assertIn('недоступны', report['message'])

    def test_schema_ensure_preserves_caller_transaction(self):
        self.store.db.execute("INSERT INTO meta VALUES('synthetic_rollback','1')")
        report_results.ensure_schema(self.store)
        self.store.db.rollback()
        self.assertIsNone(self.store.meta('synthetic_rollback'))

    def test_invalid_snapshot_and_schema_reads_are_fail_closed(self):
        ident = self.save()
        self.store.db.execute("UPDATE report_results SET payload='{}'")
        self.assertIsNone(report_results.get_report(self.store, ident, self.now))
        self.store.db.execute('DROP TABLE report_results')
        before = self.store.db.total_changes
        self.assertEqual(report_results.list_reports(self.store, self.topic_id, self.now), [])
        self.assertFalse(report_results._exists(self.store, 'report_results'))
        self.assertEqual(before, self.store.db.total_changes)
