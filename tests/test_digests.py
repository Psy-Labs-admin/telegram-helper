"""Scheduled analysis tests use only synthetic SQLite fixtures and fake HTTP."""
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tg_assistant import chat_settings, digests, digest_ui
from tg_assistant.store import Store


class FakeBot:
    def __init__(self, fail=False):
        self.sent = []; self.fail = fail; self.toasts = []

    def send(self, text, **kwargs):
        if self.fail:
            raise RuntimeError('synthetic ambiguous transport')
        self.sent.append(dict(text=text, **kwargs))
        return {'message_id': len(self.sent)}

    def toast(self, id, text=''):
        self.toasts.append(text)


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'synthetic.sqlite3'
        self.store = Store(self.path); self.addCleanup(self.store.db.close)
        self.zone = patch.dict(os.environ, {'TG_TIMEZONE': 'Europe/Moscow'}); self.zone.start(); self.addCleanup(self.zone.stop)
        self.slot = datetime(2026, 10, 13, 21, tzinfo=ZoneInfo('Europe/Moscow')).timestamp()
        self.clock = patch.object(digests.time, 'time', side_effect=lambda: self.slot + 10)
        self.clock.start(); self.addCleanup(self.clock.stop)
        self.ids = [-1001111, -1002222, -1003333]
        for id in self.ids:
            self.store.chat(id, f'Synthetic {id}', 'group', None, True)
        self.store.set_allowed_chats(self.ids)
        self.store.require_selected_storage(999)
        self.topic = chat_settings.list_topics(self.store)[0]['id']
        chat_settings.set_topic_chats(self.store, self.topic, self.ids[:2])
        chat_settings.set_auto_chats(self.store, self.ids[:2])
        self.store.db.execute('UPDATE chats SET complete=1,last_sync=?', (self.slot + 5,)); self.store.db.commit()
        digests.recover(self.store)

    def message(self, chat=None, id=1, text='Нужен сайт за 100 тысяч', date=None, forwarded=0, forward_chat_id=None):
        self.store.save(dict(chat_id=chat or self.ids[0], id=id, date=date or self.slot - 60,
                             edit_date=None, sender_id=7, text=text, reply_to=None, media=None,
                             outgoing=0, forwarded=forwarded, forward_chat_id=forward_chat_id))
        self.store.db.commit()

    def activate(self, now=None):
        now = now if now is not None else self.slot - 3600
        token, grant = digests.create_review(self.store, 7, now)
        self.store.db.execute('UPDATE digest_reviews SET message_id=10 WHERE token=?', (token,)); self.store.db.commit()
        digests.activate(self.store, token, 7, 10, now)
        return token, grant

    def assessment(self, ref):
        return dict(decision='clarify', reason='Synthetic assessment', evidence=dict(
            source_id=ref, company='', position='', offer='', stages='', application='', agency=''))

    def response(self, body, key):
        payload = json.loads(body)
        fragments = json.loads(payload['messages'][1]['content'])['fragments']
        items = [dict(category='project', title='Заказ сайта', detail='Разработка сайта, бюджет 100 тысяч.',
                      source_ids=[fragment['source_id']], opportunity=self.assessment(fragment['source_id'])) for fragment in fragments]
        return json.dumps({'items': items}), {}

    def execute(self, response=None):
        self.assertEqual(digests.due_run(self.store, self.slot + 10), self.slot)
        with patch.object(digests.glm_api, 'send', side_effect=response or self.response) as send:
            digests.execute(self.path, 'synthetic-key', self.slot)
        return send

    def test_inactive_migration_and_private_stale_review(self):
        self.assertIsNone(digests.due_run(self.store, self.slot))
        token, _ = digests.create_review(self.store, 7, self.slot - 100)
        self.store.db.execute('UPDATE digest_reviews SET message_id=10'); self.store.db.commit()
        for owner, message_id, now in ((8, 10, self.slot), (7, 11, self.slot), (7, 10, self.slot + 1000)):
            with self.assertRaises(ValueError): digests.activate(self.store, token, owner, message_id, now)
        chat_settings.update_topic(self.store, self.topic, prompt='Новая инструкция')
        with self.assertRaises(ValueError): digests.activate(self.store, token, 7, 10, self.slot)

    def test_exact_21_window_and_all_messages_scope(self):
        for id in range(1, 41): self.message(id=id, text=f'Уникальный проект {id}')
        self.message(id=50, text='BEFORE', date=self.slot - 86400 - 1)
        self.message(id=51, text='AFTER', date=self.slot)
        self.message(chat=self.ids[2], text='NOT_WORK')
        self.message(chat=self.ids[1], text='UNKNOWN', forwarded=None)
        self.message(chat=self.ids[1], id=2, text='OTHER_SOURCE', forwarded=1, forward_chat_id=self.ids[2])
        self.message(chat=self.ids[1], id=3, text='ALLOWED_FORWARD', forwarded=1, forward_chat_id=self.ids[0])
        self.activate()
        self.assertIsNone(digests.due_run(self.store, self.slot - 1))
        send = self.execute()
        bodies = '\n'.join(call.args[0].decode() for call in send.call_args_list)
        self.assertIn('Уникальный проект 40', bodies)
        self.assertIn('Уникальный проект 1', bodies)
        self.assertIn('ALLOWED_FORWARD', bodies)
        for forbidden in ('BEFORE', 'AFTER', 'NOT_WORK', 'UNKNOWN', 'OTHER_SOURCE'):
            self.assertNotIn(forbidden, bodies)
        fake = FakeBot(); digests.deliver(fake, self.store)
        report = '\n'.join(part['text'] for part in fake.sent)
        self.assertIn('Проанализировано 41/41', report)
        self.assertIn('обработка завершена', report)
        self.assertIn('https://t.me/c/1111/', report)
        self.assertIsNone(digests.due_run(self.store, self.slot + 100))

    def test_disable_during_network_blocks_remaining_requests_and_delivery(self):
        for id in range(4): self.message(id=id + 1, text=str(id) + 'x' * 11000)
        self.activate()
        def revoked(body, key):
            digests.disable(self.store)
            return self.response(body, key)
        send = self.execute(revoked)
        self.assertEqual(send.call_count, 1)
        fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertFalse(fake.sent)
        self.assertIsNone(digests.active_grant(self.store))

    def test_edit_before_dispatch_and_settings_change_stop_export(self):
        self.message(); self.activate()
        digests.due_run(self.store, self.slot + 10)
        run = digests._valid_run(self.store, self.slot); digests._prepare(self.store, run)
        self.message(text='EDITED')
        with patch.object(digests.glm_api, 'send') as send:
            digests.execute(self.path, 'synthetic', self.slot)
            send.assert_not_called()
        chat_settings.update_topic(self.store, self.topic, prompt='Изменённый промпт')
        fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertFalse(fake.sent)
        self.assertIsNone(digests.due_run(self.store, self.slot + 20))

    def test_timestamp_only_change_still_blocks_scheduled_dispatch(self):
        self.message(); self.activate()
        digests.due_run(self.store, self.slot + 10)
        digests._prepare(self.store, digests._valid_run(self.store, self.slot))
        self.store.db.execute('UPDATE messages SET edit_date=date+1'); self.store.db.commit()
        with patch.object(digests.glm_api, 'send') as send:
            digests.execute(self.path, 'synthetic', self.slot)
        send.assert_not_called()

    def test_budget_is_global_and_limits_are_reported(self):
        self.message(); self.activate()
        with patch.object(digests.time, 'time', return_value=self.slot + 10):
            self.store.db.execute('INSERT INTO digest_budget VALUES(?,?,?)', ('2026-10-13', digests.MAX_CALLS, 0)); self.store.db.commit()
            send = self.execute()
        send.assert_not_called()
        fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertIn('частичная', '\n'.join(x['text'] for x in fake.sent))

    def test_unknown_send_or_malformed_json_is_never_retried(self):
        self.message(); self.activate()
        for response in ('{"items": [', '{"items":[{"category":"project","title":"X","detail":"Y","source_ids":["999:999"]}]}'):
            with self.subTest(response=response):
                self.store.db.execute('DELETE FROM digest_runs'); self.store.db.execute('DELETE FROM digest_batches'); self.store.db.execute('DELETE FROM digest_parts'); self.store.db.commit()
                send = self.execute(lambda *args: (response, {}))
                self.assertEqual(send.call_count, 1)
                digests.recover(self.store)
                with patch.object(digests.glm_api, 'send') as retry:
                    digests.execute(self.path, 'synthetic', self.slot)
                    retry.assert_not_called()

    def test_restart_after_dispatch_committed_does_not_rebill(self):
        self.message(); self.activate()
        digests.due_run(self.store, self.slot + 10)
        digests._prepare(self.store, digests._valid_run(self.store, self.slot))
        accepted = digests._reserve(self.store, self.slot, 0, self.slot + 10)
        self.assertIsNotNone(accepted)
        digests.recover(self.store)
        with patch.object(digests.glm_api, 'send') as send:
            digests.execute(self.path, 'synthetic', self.slot)
        send.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT calls FROM digest_budget').fetchone()[0], 1)

    def test_delivery_unknown_is_not_repeated_after_restart(self):
        self.message(); self.activate(); self.execute()
        fake = FakeBot(fail=True); digests.deliver(fake, self.store)
        digests.recover(self.store)
        healthy = FakeBot(); digests.deliver(healthy, self.store)
        self.assertEqual(healthy.sent, [])
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'delivery_unknown')

    def test_previous_delivered_content_is_suppressed_next_day(self):
        self.message(); self.activate(); self.execute()
        first = FakeBot(); digests.deliver(first, self.store)
        self.assertIn('Заказ сайта', ''.join(part['text'] for part in first.sent))
        self.slot += 86400
        self.message(id=2)
        self.store.db.execute('UPDATE chats SET last_sync=?', (self.slot + 5,)); self.store.db.commit()
        self.execute(); second = FakeBot(); digests.deliver(second, self.store)
        report = ''.join(part['text'] for part in second.sent)
        self.assertNotIn('Разработка сайта, бюджет 100 тысяч.', report)
        self.assertIn('Показано 0 из 0', report)
        from tg_assistant import report_results
        saved = report_results.get_report(self.store, f'scheduled:{self.slot}:{self.topic}')
        self.assertEqual(saved['coverage']['repeated'], 1)

    def test_sleep_only_latest_slot_and_sync_grace(self):
        self.activate()
        self.store.db.execute('UPDATE chats SET last_sync=?', (self.slot - 60,)); self.store.db.commit()
        self.assertIsNone(digests.due_run(self.store, self.slot + 60))
        latest = self.slot + 3 * 86400
        self.assertEqual(digests.due_run(self.store, latest + 3600), latest)
        run = self.store.db.execute('SELECT * FROM digest_runs').fetchone()
        self.assertEqual(run['start'], latest - 86400)
        self.assertEqual(run['skipped'], 3)

    def test_deny_purges_derived_bodies_but_keeps_budget_and_slot_tombstone(self):
        self.message(); self.activate(); self.execute()
        self.store.set_chat_allowed(self.ids[0], False)
        self.assertIsNone(digests.active_grant(self.store))
        for table in ('digest_batches', 'digest_parts', 'digest_pending_seen', 'digest_seen'):
            self.assertEqual(self.store.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM digest_runs').fetchone()[0], 1)
        self.assertGreater(self.store.db.execute('SELECT sum(calls) FROM digest_budget').fetchone()[0], 0)

    def test_review_in_bot_binds_final_message_and_owner(self):
        fake = FakeBot()
        message = {'text': '/digests on', 'from': {'id': 7}, 'chat': {'id': 7, 'type': 'private'}}
        self.assertTrue(digest_ui.handle_message(fake, self.store, message, 7))
        data = fake.sent[-1]['keyboard']['inline_keyboard'][0][0]['callback_data']
        query = {'id': 'q', 'from': {'id': 8}, 'data': data, 'message': {'message_id': len(fake.sent), 'chat': message['chat']}}
        digest_ui.handle_callback(fake, self.store, query, 7)
        self.assertIsNone(digests.active_grant(self.store))
        query['from']['id'] = 7
        digest_ui.handle_callback(fake, self.store, query, 7)
        self.assertIsNotNone(digests.active_grant(self.store))
        self.assertIn('предыдущие 24 часа', '\n'.join(x['text'] for x in fake.sent))

    def test_old_ready_and_running_slots_cannot_export_after_sleep(self):
        self.message(); self.activate(); self.execute()
        old = self.slot
        self.slot += 86400
        fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertFalse(fake.sent)
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'skipped')
        with patch.object(digests.glm_api, 'send') as send:
            digests.execute(self.path, 'synthetic', old)
        send.assert_not_called()
        self.assertEqual(digests.due_run(self.store, self.slot + 3600), self.slot)

    def test_crash_during_delivery_does_not_send_remaining_parts(self):
        self.message(); self.activate(); self.execute()
        self.store.db.execute("UPDATE digest_parts SET state='sending' WHERE seq=0")
        self.store.db.execute("INSERT INTO digest_parts VALUES(?,99,'LATER_PART','pending')", (self.slot,)); self.store.db.commit()
        digests.recover(self.store)
        fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertFalse(fake.sent)
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'delivery_unknown')

    def test_claim_loses_no_sources_when_long_message_only_partly_analyzed(self):
        self.message(id=1, text='Короткий источник')
        self.message(id=2, text='Длинный ' + 'x' * 25000)
        with patch.object(digests, 'MAX_CALLS', 1):
            self.activate()
            def mixed(body, key):
                return json.dumps({'items': [dict(category='project', title='INVALID_MIXED_CLAIM',
                    detail='Вывод из двух источников', source_ids=[f'{self.ids[0]}:1', f'{self.ids[0]}:2'])]}), {}
            self.execute(mixed)
            fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertNotIn('INVALID_MIXED_CLAIM', ''.join(part['text'] for part in fake.sent))

    def test_seen_source_does_not_hide_new_combined_evidence(self):
        self.message(text='OLD_SOURCE'); self.activate()
        def combined(body, key):
            fragments = json.loads(json.loads(body)['messages'][1]['content'])['fragments']
            return json.dumps({'items': [dict(category='project', title='SAME_FACT', detail='Факты из источников',
                source_ids=[f['source_id'] for f in fragments], opportunity=self.assessment(fragments[0]['source_id']))]}), {}
        self.execute(combined); digests.deliver(FakeBot(), self.store)
        self.slot += 86400
        self.message(id=2, text='OLD_SOURCE'); self.message(id=3, text='NEW_SOURCE')
        self.store.db.execute('UPDATE chats SET last_sync=?', (self.slot + 5,)); self.store.db.commit()
        self.execute(combined); fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertIn('SAME_FACT', ''.join(part['text'] for part in fake.sent))

    def test_delivery_yields_between_parts_and_records_confirmed_facts(self):
        for id in range(1, 4): self.message(id=id, text='Источник ' + str(id))
        second_topic = chat_settings.create_topic(self.store, 'Second compact topic', 'Synthetic criteria')
        chat_settings.set_topic_chats(self.store, second_topic, self.ids[:2])
        self.activate()
        def long_report(body, key):
            return json.dumps({'items': [dict(category='project', title=f'Факт {id}',
                detail='Подробность ' * (20 if id == 1 else 400), source_ids=[f'{self.ids[0]}:{id}'],
                opportunity=self.assessment(f'{self.ids[0]}:{id}'))
                for id in range(1, 4)]}), {}
        self.execute(long_report)
        self.assertGreater(self.store.db.execute('SELECT count(*) FROM digest_parts').fetchone()[0], 1)
        fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'ready')
        seen = self.store.db.execute('SELECT count(*) FROM digest_seen').fetchone()[0]
        self.assertGreater(seen, 0)
        fake.fail = True; digests.deliver(fake, self.store)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM digest_seen').fetchone()[0], seen)

    def test_message_edit_after_analysis_cancels_publication(self):
        self.message(); self.activate(); self.execute()
        self.message(text='Исправленное сообщение')
        fake = FakeBot(); digests.deliver(fake, self.store)
        self.assertFalse(fake.sent)
        self.assertEqual(self.store.db.execute('SELECT state FROM digest_runs').fetchone()[0], 'cancelled')

    def test_custom_times_need_new_confirmation_and_survive_reopen(self):
        token, original = self.activate()
        self.assertEqual(original['schema'], 1)
        digests.set_schedule(self.store, '21:00 09:00')
        self.assertIsNone(digests.active_grant(self.store))
        with self.assertRaises(ValueError):
            digests.activate(self.store, token, 7, 10, self.slot)
        reopened = Store(self.path)
        try:
            digests.ensure_schema(reopened)
            self.assertEqual(digests.schedule_times(reopened), ['09:00', '21:00'])
        finally:
            reopened.db.close()
        _, grant = self.activate()
        self.assertEqual(grant['period'], 'between_scheduled_boundaries')
        self.assertIn('09:00', digest_ui._review_text(self.store, grant))
        run_slot = digests.due_run(self.store, self.slot + 10)
        run = self.store.db.execute('SELECT * FROM digest_runs WHERE slot=?', (run_slot,)).fetchone()
        self.assertEqual(run['start'], self.slot - 12 * 3600)
        self.assertEqual(digests.window_start(self.slot + 12 * 3600, grant['times']), self.slot)

    def test_time_command_only_enables_after_its_new_callback(self):
        self.activate()
        fake = FakeBot()
        message = dict(text='/digests time 09:00 21:00',
                       **{'from': {'id': 7}, 'chat': {'id': 7, 'type': 'private'}})
        self.assertTrue(digest_ui.handle_message(fake, self.store, message, 7))
        self.assertIsNone(digests.active_grant(self.store))
        self.assertIn('09:00, 21:00', '\n'.join(m['text'] for m in fake.sent))
        callback = fake.sent[-1]['keyboard']['inline_keyboard'][0][0]['callback_data']
        digest_ui.handle_callback(fake, self.store, dict(id='query', data=callback,
            **{'from': {'id': 7}, 'message': {'message_id': len(fake.sent),
                                           'chat': {'id': 7, 'type': 'private'}}}), 7)
        self.assertEqual(digests.active_grant(self.store)['times'], ['09:00', '21:00'])

    def test_invalid_times_preserve_active_permission(self):
        self.activate()
        for value in ('', '25:00', '9:00', '09:00 09:00', '01:00 02:00 03:00 04:00 05:00'):
            with self.assertRaises(ValueError):
                digests.set_schedule(self.store, value)
            self.assertIsNotNone(digests.active_grant(self.store))

    def test_custom_sleep_skips_slots_and_expires_old_results(self):
        digests.set_schedule(self.store, '09:00 21:00')
        self.activate()
        digests.due_run(self.store, self.slot + 10)
        future = self.slot + 36 * 3600
        self.store.db.execute('UPDATE chats SET last_sync=?', (future + 1,))
        self.store.db.commit()
        self.assertEqual(digests.due_run(self.store, future + 10), future)
        run = self.store.db.execute('SELECT * FROM digest_runs WHERE slot=?', (future,)).fetchone()
        self.assertEqual(run['start'], future - 12 * 3600)
        self.assertEqual(run['skipped'], 2)
        with patch.object(digests.time, 'time', return_value=future + 10):
            self.assertIsNone(digests._valid_run(self.store, self.slot))

    def test_day_budget_is_shared_between_custom_slots(self):
        digests.set_schedule(self.store, '09:00 21:00')
        self.activate(now=self.slot - 13 * 3600)
        morning = self.slot - 12 * 3600
        self.message(date=morning - 60)
        with patch.object(digests.time, 'time', return_value=morning + 10):
            digests.due_run(self.store, morning + 10)
            digests._prepare(self.store, digests._valid_run(self.store, morning))
            self.assertIsNotNone(digests._reserve(self.store, morning, 0, morning + 10))
        self.message(id=2)
        digests.due_run(self.store, self.slot + 10)
        digests._prepare(self.store, digests._valid_run(self.store, self.slot))
        with patch.object(digests, 'MAX_CALLS', 1):
            # Budget checks are independent of grant construction limits.
            with patch.object(digests, 'active_grant', return_value=json.loads(self.store.db.execute(
                    'SELECT snapshot FROM digest_runs WHERE slot=?', (self.slot,)).fetchone()[0])):
                self.assertIsNone(digests._reserve(self.store, self.slot, 0, self.slot + 10))
        self.assertEqual(self.store.db.execute('SELECT sum(calls) FROM digest_budget').fetchone()[0], 1)

    def test_dst_missing_and_repeated_slots_are_once_and_adjacent(self):
        with patch.dict(os.environ, {'TG_TIMEZONE': 'Europe/Berlin'}):
            spring = datetime(2026, 3, 29, 5, tzinfo=ZoneInfo('Europe/Berlin')).timestamp()
            slot = digests.scheduled_slot(spring, ['02:30', '21:00'])
            self.assertEqual(datetime.fromtimestamp(slot, ZoneInfo('Europe/Berlin')).strftime('%H:%M'), '03:00')
            self.assertEqual(digests.window_start(digests.next_slot(slot, ['02:30', '21:00']), ['02:30', '21:00']), slot)
            fall = datetime(2026, 10, 25, 2, 45, tzinfo=ZoneInfo('Europe/Berlin'), fold=1).timestamp()
            slot = digests.scheduled_slot(fall, ['02:30', '21:00'])
            self.assertEqual(datetime.fromtimestamp(slot, ZoneInfo('Europe/Berlin')).fold, 0)
            self.assertGreater(digests.next_slot(slot, ['02:30', '21:00']), fall)


if __name__ == '__main__':
    unittest.main()
