"""End-to-end presentation checks over synthetic archives and fake transports."""
import json
import unittest
from unittest.mock import patch

from tg_assistant import approval, chat_settings, digest_content, digests, report_results
from tg_assistant.formatting import formatted_parts
from tests import test_direct_topic_summary as direct_fixture, test_digests as scheduled_fixture


def source_text(number):
    return f'Company{number} Backend Service{number} Two interviews @hiring_{number} prepayment'


def extraction(body, key):
    fragments = json.loads(json.loads(body)['messages'][1]['content'])['fragments']
    items = []
    for fragment in fragments:
        number = int(fragment['source_id'].split(':')[1])
        items.append(dict(category='project' if number == 1 else 'vacancy',
            title=f'Offer {number}', detail='DETAILED_' + str(number) + ' ' + 'Long conditions. ' * 60,
            source_ids=[fragment['source_id']], role='backend', priority=2,
            contacts=[f'@hiring_{number}'], risk_signals=['prepayment'] if number == 10 else [],
            opportunity=dict(decision='reserve' if number == 11 else 'clarify',
                reason='Clarify agency collaboration.', evidence=dict(source_id=fragment['source_id'],
                    company=f'Company{number}', position='Backend', offer=f'Service{number}',
                    stages='Two interviews', application=f'@hiring_{number}', agency=''))))
    return json.dumps({'items': items}), {}


class CompactDeliveryTests(unittest.TestCase):
    def fixture(self, cls):
        fixture = cls('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_manual_analyzes_every_source_keeps_all_rows_and_sends_one_brief(self):
        f = self.fixture(direct_fixture.DirectTopicTests)
        f.store.chat(10, 'Synthetic', 'supergroup', 'synthetic_channel', True)
        for number in range(1, 12):
            f.store.save(dict(chat_id=10, id=number, date=f.now-60, edit_date=None,
                sender_id=1, text=source_text(number), reply_to=None, media=None,
                outgoing=0, forwarded=0))
        f.store.db.commit()
        f.queue()
        with patch.object(approval.glm_api, 'send', side_effect=extraction) as send:
            answer, _ = f.execute()
        sent_ids = {fragment['source_id'] for call in send.call_args_list
                    for fragment in json.loads(json.loads(call.args[0])['messages'][1]['content'])['fragments']}
        self.assertEqual(sent_ids, {f'10:{number}' for number in range(1, 12)})
        report = report_results.get_report(f.store, f"manual:{f.packet()['id']}")
        self.assertEqual(report['coverage']['analyzed'], 11)
        self.assertEqual(report['coverage']['remaining'], 0)
        self.assertEqual(len(report['rows']), 11)
        self.assertTrue(all('DETAILED_' in row['detail'] for row in report['rows']))
        self.assertEqual(len(formatted_parts(answer)), 1)
        self.assertNotIn('DETAILED_', answer)
        self.assertEqual(answer.count('https://t.me/synthetic_channel/'), 5)
        self.assertEqual(answer.count('@hiring_'), 5)
        self.assertNotIn('@hiring_10', answer)
        self.assertNotIn('@hiring_11', answer)

    def test_scheduled_table_has_all_rows_but_only_displayed_fingerprints_are_receipted(self):
        f = self.fixture(scheduled_fixture.DigestTests)
        for number in range(1, 12):
            f.message(id=number, text=source_text(number))
        f.activate()
        send = f.execute(extraction)
        sent_ids = {fragment['source_id'] for call in send.call_args_list
                    for fragment in json.loads(json.loads(call.args[0])['messages'][1]['content'])['fragments']}
        self.assertEqual(len(sent_ids), 11)
        ident = f'scheduled:{f.slot}:{f.topic}'
        public, items, sources = report_results.get_validated(f.store, ident)
        self.assertEqual(public['coverage']['analyzed'], 11)
        self.assertEqual(len(public['rows']), 11)
        before = f.store.db.execute('SELECT payload FROM report_results WHERE report_id=?', (ident,)).fetchone()[0]
        pending = {row[0] for row in f.store.db.execute('SELECT fingerprint FROM digest_pending_seen')}
        self.assertEqual(len(pending), 5)
        excluded = {fp for item in items if item.get('risk_signals') or
                    item['opportunity']['decision'] == 'reserve'
                    for fp in digest_content.item_fingerprints(item, sources)}
        self.assertFalse(pending & excluded)
        bot = scheduled_fixture.FakeBot()
        digests.deliver(bot, f.store)
        self.assertEqual(len(bot.sent), 1)
        self.assertNotIn('DETAILED_', bot.sent[0]['text'])
        self.assertEqual(len(bot.sent[0]['text'].encode('utf-16-le')) // 2 <= 2800, True)
        seen = {row[0] for row in f.store.db.execute('SELECT fingerprint FROM digest_seen')}
        self.assertEqual(seen, pending)
        self.assertEqual(report_results.get_report(f.store, ident)['delivery'], 'sent')
        self.assertEqual(f.store.db.execute('SELECT payload FROM report_results WHERE report_id=?', (ident,)).fetchone()[0], before)


if __name__ == '__main__':
    unittest.main()
