import tempfile
import unittest
from pathlib import Path

from tg_assistant.access import access_command
from tg_assistant.store import Store


class AccessCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'db'
        self.store = Store(self.path)
        self.store.chat(1, 'Личный', 'private', None, False)
        self.store.chat(-100123, 'Работа', 'group', None, True)
        self.store.chat(777000, 'Telegram', 'private', None, False)
        self.store.chat(999, 'Бот', 'private', None, False)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def command(self, text):
        return access_command(self.store, text, 999)

    def test_allow_and_deny_persist_with_revision_changes(self):
        initial = self.store.access_revision()
        self.assertIn('разрешён', self.command('/allow -100123'))
        allowed_revision = self.store.access_revision()
        self.assertNotEqual(initial, allowed_revision)
        reopened = Store(self.path)
        try:
            self.assertEqual(reopened.allowed_chats(), (-100123,))
            self.assertIn('запрещён', access_command(reopened, '/deny -100123', 999))
            self.assertNotEqual(reopened.access_revision(), allowed_revision)
        finally:
            reopened.db.close()
        self.assertEqual(self.store.allowed_chats(), ())

    def test_noop_preserves_revision(self):
        for command in ('/deny 1', '/allow 1', '/allow 1', '/deny 1', '/deny 1'):
            before = self.store.access_revision()
            was_allowed = 1 in self.store.allowed_chats()
            self.command(command)
            if was_allowed == (command == '/allow 1'):
                self.assertEqual(before, self.store.access_revision())
            else:
                self.assertNotEqual(before, self.store.access_revision())

    def test_empty_allowlist_and_unrecognized_command(self):
        answer = self.command('/allowed')
        self.assertIn('пока нет', answer)
        self.assertIn('/chats', answer)
        self.assertIn('/allow ID', answer)
        self.assertIsNone(self.command('/help'))
        self.assertIsNone(self.command('обычный вопрос'))

    def test_malformed_unknown_and_blocked_ids(self):
        revision = self.store.access_revision()
        for command in ('/allow', '/deny', '/allow x', '/allow 1 extra',
                        '/allow --1', '/allow 0', '/allow 9223372036854775808',
                        '/deny -9223372036854775809', '/allow ' + '1' * 5000,
                        '/allow 777000', '/allow 999', '/deny 777000', '/deny 999',
                        '/allow 123456', '/deny 123456', '/allow@ 1'):
            with self.subTest(command=command[:100]):
                self.assertIsNotNone(self.command(command))
                self.assertEqual(self.store.allowed_chats(), ())
                self.assertEqual(revision, self.store.access_revision())
        self.assertIn('Неизвестный', self.command('/allow 123456'))

    def test_command_bot_suffix(self):
        self.assertIn('разрешён', self.command('/allow@reader_bot -100123'))
        self.assertIn('-100123', self.command('/allowed@reader_bot'))

    def test_findchat_cyrillic_partial_case_and_yo_without_changing_access(self):
        self.store.chat(42, 'Рабочий ЧАТ — Платёжный проект', 'group', None, False)
        self.command('/allow 42')
        revision = self.store.access_revision()
        before = self.store.allowed_chats()
        answer = self.command('/findchat@reader_bot пЛаТеЖнЫй проект')
        self.assertIn('42 · Рабочий ЧАТ — Платёжный проект · разрешён', answer)
        self.assertIn('всего 1', answer)
        self.assertEqual(self.store.allowed_chats(), before)
        self.assertEqual(self.store.access_revision(), revision)

    def test_findchat_duplicate_names_pagination_and_exclusions(self):
        for chat_id in range(100, 121):
            self.store.chat(chat_id, 'Проект Север', 'group', None, False)
        self.store.chat(777000, 'Проект Север', 'private', None, False)
        self.store.chat(999, 'Проект Север', 'private', None, False)
        first = self.command('/findchat Проект Север')
        second = self.command('/findchat Проект Север --page 2')
        self.assertIn('страница 1/2, всего 21', first)
        self.assertIn('/findchat Проект Север --page 2', first)
        self.assertEqual(len([line for line in first.splitlines() if ' · ' in line]), 20)
        self.assertEqual(len([line for line in second.splitlines() if ' · ' in line]), 1)
        self.assertNotIn('777000', first + second)
        self.assertNotIn('999 ·', first + second)
        self.assertIn('Страницы 3 нет', self.command('/findchat Проект Север --page 3'))

    def test_findchat_literal_sql_characters_and_numeric_name(self):
        self.store.chat(42, 'План 100%_2026', 'group', None, False)
        self.store.chat(43, "x' OR 1=1 --", 'group', None, False)
        self.assertIn('42 ·', self.command('/findchat 100%_'))
        self.assertNotIn('Работа', self.command('/findchat %'))
        self.assertIn('42 ·', self.command('/findchat 2026'))
        self.assertIn('всего 1', self.command("/findchat x' OR 1=1 --"))

    def test_findchat_empty_invalid_page_and_no_matches(self):
        for text in ('/findchat', '/findchat --page 2', '/findchat Работа --page 0',
                     '/findchat Работа --page -1', '/findchat Работа --page x',
                     '/findchat Работа --page 1 --page 2'):
            self.assertIn('Укажите название', self.command(text))
        self.assertIn('до 120 символов', self.command('/findchat ' + 'a' * 121))
        self.assertIn('не найдены', self.command('/findchat Несуществующий чат'))

    def test_findchat_reads_only_metadata_even_for_unselected_chat(self):
        import sqlite3
        seen = set()
        def authorize(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ:
                seen.add(table)
                if table in ('messages', 'transcripts', 'approval_packets', 'jobs'):
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.store.db.set_authorizer(authorize)
        try:
            self.assertIn('-100123 · Работа · запрещён', self.command('/findchat РАБ'))
            self.assertEqual(seen, {'chats', 'allowed_chats', 'forum_sources'})
        finally:
            self.store.db.set_authorizer(None)

    def test_findchat_username_id_and_typo_suggestions(self):
        self.store.chat(42, 'Разработка сайтов', 'group', 'dev_team', False)
        self.assertIn('42 · Разработка сайтов', self.command('/findchat @dev_te'))
        self.assertIn('42 · Разработка сайтов', self.command('/findchat 42'))
        answer = self.command('/findchat разрабтка')
        self.assertIn('Похожие названия', answer)
        self.assertIn('42 · Разработка сайтов', answer)
        self.assertEqual(self.store.allowed_chats(), ())

    def test_pagination_status_and_bounded_titles(self):
        for chat_id in range(100, 125):
            self.store.chat(chat_id, 'Длинное\nназвание ' * 100, 'group', None, False)
        self.command('/allow -100123')
        first = self.command('/chats')
        second = self.command('/chats 2')
        self.assertIn('страница 1/2, всего 27', first)
        self.assertIn('-100123 · Работа · разрешён', first)
        self.assertIn('1 · Личный · запрещён', first)
        self.assertEqual(len([line for line in first.splitlines() if ' · ' in line]), 20)
        self.assertEqual(len([line for line in second.splitlines() if ' · ' in line]), 7)
        self.assertIn('/chats 2', first)
        self.assertNotIn('777000', first + second)
        self.assertNotIn('999 ·', first + second)
        self.assertLess(len(first), 3000)
        for command in ('/chats 0', '/chats -1', '/chats nope', '/chats 1 extra',
                        '/allowed 0', '/allowed 1 extra', '/chats ' + '9' * 5000):
            self.assertIn('положительный', self.command(command))
        self.assertIn('Страницы 3 нет', self.command('/chats 3'))

    def test_allowed_includes_inactive_and_missing_persisted_chats(self):
        self.command('/allow -100123')
        self.command('/allow 1')
        self.store.db.execute('UPDATE chats SET active=0 WHERE id=-100123')
        self.store.db.execute('DELETE FROM chats WHERE id=1')
        self.store.db.commit()
        answer = self.command('/allowed')
        self.assertIn('-100123 · Работа · разрешён · неактивен', answer)
        self.assertIn('1 · Без названия · разрешён · неактивен', answer)
        self.assertIn('запрещён', self.command('/deny 1'))
        self.assertEqual(self.store.allowed_chats(), (-100123,))

    def test_allowed_pagination(self):
        for chat_id in range(100, 121):
            self.store.chat(chat_id, 'Чат', 'group', None, False)
            self.command(f'/allow {chat_id}')
        first = self.command('/allowed 1')
        second = self.command('/allowed 2')
        self.assertIn('страница 1/2, всего 21', first)
        self.assertEqual(len([line for line in first.splitlines() if ' · ' in line]), 20)
        self.assertEqual(len([line for line in second.splitlines() if ' · ' in line]), 1)

    def test_running_and_ready_jobs_block_changes(self):
        for status in ('running', 'ready'):
            with self.subTest(status=status):
                self.store.db.execute('DELETE FROM jobs')
                self.store.db.execute('INSERT INTO jobs(update_id,question,status) VALUES(1,?,?)',
                                      ('Вопрос', status))
                self.store.db.commit()
                revision = self.store.access_revision()
                self.assertIn('Дождитесь доставки', self.command('/allow 1'))
                self.assertEqual(self.store.allowed_chats(), ())
                self.assertEqual(self.store.access_revision(), revision)
        self.store.db.execute('DELETE FROM jobs')
        self.store.db.commit()
        self.command('/allow 1')
        self.store.db.execute("INSERT INTO jobs(update_id,question,status) VALUES(1,'Вопрос','ready')")
        self.store.db.commit()
        self.assertIn('Дождитесь доставки', self.command('/deny 1'))
        self.assertEqual(self.store.allowed_chats(), (1,))

    def test_queued_and_nonquestion_jobs_do_not_block(self):
        self.store.db.executemany('INSERT INTO jobs(update_id,question,status) VALUES(?,?,?)',
                                 [(1, 'Вопрос', 'queued'), (2, None, 'running'), (3, None, 'ready')])
        self.store.db.commit()
        self.assertIn('разрешён', self.command('/allow 1'))
        self.assertEqual(self.store.allowed_chats(), (1,))
        self.assertIn('запрещён', self.command('/deny 1'))


if __name__ == '__main__':
    unittest.main()
