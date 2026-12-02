import unittest,tempfile,time,json
from pathlib import Path
from types import SimpleNamespace
from tg_assistant.store import Store
from tg_assistant.scope import resolve_scope,period_bundle,period,activity_map,ScopeError
from tg_assistant.folders import member
from telethon.tl.types import InputPeerUser

class ScopeTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.store=Store(Path(self.temp.name)/'db')
  self.store.set_meta('telegram_folders',json.dumps({'updated':time.time(),'folders':[{'id':2,'title':'Example','chat_ids':[11]}]}))
  for peer in [11,22]:
   self.store.chat(peer,'chat'+str(peer),'private',None,False)
   self.store.set_chat_allowed(peer,True)
   self.store.save(dict(chat_id=peer,id=peer,date=time.time()-2,edit_date=None,sender_id=peer,text='SECRET' if peer==11 else 'allowed',reply_to=None,media=None,outgoing=1))
  self.store.db.commit()
 def tearDown(self):self.store.db.close();self.temp.cleanup()
 def test_folder_excluded_from_bundle_and_tools(self):
  scope=resolve_scope(self.store,'Сегодня исключи папку Example',99)
  bundle=period_bundle(self.store,'сегодня',scope)
  self.assertEqual([m['chat_id'] for m in bundle['messages']],[22])
  self.assertTrue(bundle['complete'])
  self.assertNotIn('SECRET',json.dumps(bundle))
  for name,args in [('search_messages',{'query':'SECRET'}),('read_messages',{'chat_id':11})]:
   self.assertEqual(self.store.tools(name,args,excluded=scope['excluded'])['messages'],[])
 def test_unknown_folder_fails_closed(self):
  with self.assertRaises(ScopeError):resolve_scope(self.store,'исключи папку unknown',99)
 def test_stale_folder_fails_closed(self):
  self.store.set_meta('telegram_folders',json.dumps({'updated':0,'folders':[{'title':'Example','chat_ids':[11]}]}))
  with self.assertRaises(ScopeError):resolve_scope(self.store,'исключи папку Example',99)
 def test_case_insensitive(self):
  self.assertIn(11,resolve_scope(self.store,'кроме папки example',99)['excluded'])
 def test_explicit_exclude_over_include(self):
  f=SimpleNamespace(exclude_peers=[InputPeerUser(11,0)],include_peers=[InputPeerUser(11,0)],pinned_peers=[])
  self.assertFalse(member(f,SimpleNamespace(id=11)))
 def test_explicit_include(self):
  f=SimpleNamespace(exclude_peers=[],include_peers=[InputPeerUser(11,0)],pinned_peers=[])
  self.assertTrue(member(f,SimpleNamespace(id=11)))

class PeriodTests(unittest.TestCase):
 def test_named_periods(self):
  from datetime import datetime
  from tg_assistant.dates import get_timezone
  now=datetime(2026,10,9,15,30,tzinfo=get_timezone())
  hours=lambda q:(lambda p:(p[0],(p[2]-p[1]).total_seconds()/3600))(period(q,now))
  self.assertEqual(hours('что было сегодня'),('today',15.5))
  self.assertEqual(hours('что было вчера'),('yesterday',24))
  self.assertEqual(hours('вчера и сегодня'),('yesterday-today',39.5))
  self.assertEqual(hours('Сделай выжимку за последние сутки'),('24h',24))
  self.assertEqual(hours('что писали за последние 6 часов'),('6h',6))
  self.assertEqual(hours('итоги за 3 дня'),('3d',72))
  self.assertEqual(hours('что важного за неделю'),('7d',168))
  self.assertEqual(hours('за 2 недели'),('14d',336))
  self.assertEqual(hours('за 90 дней'),('90d',2160))
  self.assertIsNone(period('кто отвечает за сеттлмент',now))
  self.assertIsNone(period('в какой день был созвон',now))

class BundleTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.store=Store(Path(self.temp.name)/'db')
  for chat,count in [(1,3),(2,1),(3,2)]:
   self.store.chat(chat,'chat'+str(chat),'group',None,False)
   self.store.set_chat_allowed(chat,True)
   for i in range(count):self.store.save(dict(chat_id=chat,id=i+1,date=time.time()-3600-i,edit_date=None,sender_id=chat,text='msg',reply_to=None,media=None,outgoing=0))
  self.store.save(dict(chat_id=2,id=99,date=time.time()-10*86400,edit_date=None,sender_id=2,text='old',reply_to=None,media=None,outgoing=0))
  self.store.db.commit();self.scope={'excluded':(777000,99,3),'excluded_folders':[]}
 def tearDown(self):self.store.db.close();self.temp.cleanup()
 def test_period_bundle_counts_chats_and_respects_exclusions(self):
  bundle=period_bundle(self.store,'выжимка за последние сутки',self.scope)
  self.assertEqual(bundle['scope'],'24h');self.assertTrue(bundle['complete'])
  self.assertEqual([(c['chat_id'],c['messages'],c['returned']) for c in bundle['chats']],[(1,3,3),(2,1,1)])
  self.assertNotIn(3,{m['chat_id'] for m in bundle['messages']})
 def test_partial_bundle_reports_what_is_left(self):
  import tg_assistant.scope as scope
  original=scope.BUNDLE_CHARS;scope.BUNDLE_CHARS=200
  try:bundle=period_bundle(self.store,'за сутки',self.scope)
  finally:scope.BUNDLE_CHARS=original
  self.assertFalse(bundle['complete'])
  self.assertLess(sum(c['returned'] for c in bundle['chats']),sum(c['messages'] for c in bundle['chats']))
  # The newest messages are kept: chat 2 (1 h ago) and chat 1's newest message.
  self.assertEqual([(m['chat_id'],m['id']) for m in bundle['messages']],[(1,1),(2,1)])
  self.assertNotIn('title',bundle['messages'][0])
 def test_activity_map_lists_recent_chats_most_active_first(self):
  result=activity_map(self.store,self.scope,days=7)
  self.assertEqual([(c['id'],c['messages']) for c in result['chats']],[(1,3),(2,1)])
  self.assertEqual(result['total_chats'],2)
  self.assertIn('list_chats',result['instruction'])
