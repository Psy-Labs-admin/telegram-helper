import asyncio
import tempfile
import unittest
from pathlib import Path

from tg_assistant.collector import selected_messages
from tg_assistant.store import Store, SelectedStorageMigrationNeeded


def message(chat=1, id=1, text='synthetic selected text'):
    return dict(chat_id=chat,id=id,date=100,edit_date=None,sender_id=2,
                text=text,reply_to=None,media=None,outgoing=0)


class SelectedStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'test.sqlite3'
        self.store=Store(self.path)
        self.store.chat(1,'Selected','group',None,False)
        self.store.chat(2,'Unselected','group',None,False)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def activate(self):
        self.store.set_chat_allowed(1,True)
        self.store.require_selected_storage(999)

    def test_empty_database_gate_and_cross_connection_guards(self):
        self.activate()
        other=Store(self.path)
        try:
            for chat in (2,777000,999):
                other.save(message(chat))
                other.transcript(chat,1,'private transcript','done')
                other.delete(chat,[1])
            other.db.execute("INSERT INTO transcripts(chat_id,id,text,status) VALUES(2,99,'blocked direct text','done')")
            other.db.execute('INSERT INTO deletions VALUES(2,99)')
            other.db.execute("INSERT INTO messages(chat_id,id,text) VALUES(999,99,'blocked direct text')")
            other.db.commit()
            for table in ('messages','transcripts','deletions'):
                self.assertEqual(other.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],0)
            self.assertTrue(other.save(message()))
            other.db.commit()
            self.store.set_chat_allowed(1,False)
            self.assertFalse(other.save(message(id=2)))
            # Bypassing Python save still cannot persist an in-flight message.
            other.db.execute('INSERT INTO messages(chat_id,id,text) VALUES(1,3,?)',('late payload',))
            other.db.commit()
            self.assertEqual(other.db.execute('SELECT count(*) FROM messages').fetchone()[0],0)
        finally:
            other.db.close()

    def test_migration_is_explicit_and_clears_old_derived_content(self):
        self.store.set_chat_allowed(1,True)
        self.store.save(message())
        self.store.save(message(2,text='legacy excluded text'))
        self.store.transcript(2,1,'legacy voice','done')
        self.store.db.execute("INSERT INTO jobs(update_id,question,status,answer) VALUES(1,'legacy','sent','old context')")
        self.store.db.execute('CREATE TABLE approval_packets(packet TEXT)')
        self.store.db.execute("INSERT INTO approval_packets VALUES('legacy evidence')")
        self.store.db.commit()
        self.assertTrue(self.store.selected_migration_needed(999))
        with self.assertRaises(SelectedStorageMigrationNeeded):
            self.store.require_selected_storage(999)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM messages').fetchone()[0],2)
        self.store.migrate_selected_storage(999)
        self.assertFalse(self.store.selected_migration_needed(999))
        self.assertEqual([r[0] for r in self.store.db.execute('SELECT chat_id FROM messages')],[1])
        for table in ('transcripts','jobs','approval_packets'):
            self.assertEqual(self.store.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM message_search WHERE message_search MATCH 'excluded'").fetchone()[0],0)

    def test_legacy_derived_content_alone_requires_migration(self):
        self.store.db.execute("INSERT INTO dialogs VALUES(1,NULL,'old quotation')")
        self.store.db.commit()
        with self.assertRaises(SelectedStorageMigrationNeeded):self.store.require_selected_storage(999)

    def test_reallow_resets_backfill_and_deny_removes_fts_and_packets(self):
        self.activate()
        self.store.save(message())
        self.store.db.execute('UPDATE chats SET complete=1,cursor=100,initial_high=100,backfill_offset=12 WHERE id=1')
        self.store.db.execute('CREATE TABLE approval_packets(packet TEXT)')
        self.store.db.execute("INSERT INTO approval_packets VALUES('selected evidence')")
        self.store.db.commit()
        self.store.set_chat_allowed(1,False)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM approval_packets').fetchone()[0],0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM message_search WHERE message_search MATCH 'synthetic'").fetchone()[0],0)
        self.store.set_chat_allowed(1,True)
        row=self.store.db.execute('SELECT complete,cursor,initial_high,backfill_offset FROM chats WHERE id=1').fetchone()
        self.assertEqual(tuple(row),(0,0,0,0))
        self.assertFalse(self.store.set_chat_allowed(999,True))

    def test_selected_iterator_never_requests_unselected_and_drops_inflight_reply(self):
        self.activate()
        store=self.store
        class Client:
            requested=0
            def iter_messages(self,entity,**kwargs):
                async def records():
                    self.requested+=1
                    store.set_chat_allowed(1,False)
                    yield message()
                    self.requested+=1
                    yield message(id=2)
                return records()
        client=Client()
        async def collect(chat):
            return [m async for m in selected_messages(client,store,chat,None,limit=None)]
        self.assertEqual(asyncio.run(collect(2)),[])
        self.assertEqual(client.requested,0)
        self.assertEqual(asyncio.run(collect(1)),[])
        self.assertEqual(client.requested,1)

    def test_selected_iterator_stops_before_fetching_next_page(self):
        self.activate()
        store=self.store
        class Client:
            requested=0
            def iter_messages(self,entity,**kwargs):
                async def records():
                    for id in (1,2):
                        self.requested+=1
                        yield message(id=id)
                return records()
        client=Client()
        async def consume():
            async for m in selected_messages(client,store,1,None):
                store.save(m);store.db.commit()
                store.set_chat_allowed(1,False)
        asyncio.run(consume())
        self.assertEqual(client.requested,1)
        self.assertEqual(store.db.execute('SELECT count(*) FROM messages').fetchone()[0],0)


if __name__=='__main__':unittest.main()
