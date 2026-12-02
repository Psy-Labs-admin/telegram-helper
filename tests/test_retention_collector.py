import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tg_assistant import retention
from tg_assistant.collector import save_incremental
from tg_assistant.store import Store


class CollectorRetentionTests(unittest.TestCase):
    def test_downtime_expired_reverse_history_advances_without_content(self):
        now=2_000_000_000
        with tempfile.TemporaryDirectory() as tmp, patch('time.time',return_value=now):
            store=Store(Path(tmp)/'synthetic.sqlite')
            try:
                store.chat(1,'Synthetic','group',None,False)
                store.set_chat_allowed(1,True)
                store.require_selected_storage(999)
                retention.ensure_policy(store,now=now)
                message=SimpleNamespace(id=20,date=datetime.fromtimestamp(now-300000,timezone.utc))
                self.assertTrue(save_incremental(store,1,message))
                self.assertEqual(store.db.execute('SELECT cursor FROM chats').fetchone()[0],20)
                self.assertIsNone(store.db.execute('SELECT 1 FROM messages').fetchone())
                message.id=21;message.date=None
                self.assertTrue(save_incremental(store,1,message))
                self.assertEqual(store.db.execute('SELECT cursor FROM chats').fetchone()[0],21)
                store.db.commit()
                store.set_chat_allowed(1,False)
                self.assertFalse(save_incremental(store,1,message))
            finally:
                store.db.close()
