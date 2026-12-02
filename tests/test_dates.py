import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tg_assistant.dates import get_timezone, period, summary_window


class DateTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop('TG_TIMEZONE', None)
        self.addCleanup(self.env.stop)
        self.now = datetime(2026, 10, 9, 15, 30, tzinfo=ZoneInfo('Europe/Moscow'))

    def test_default_timezone(self):
        self.assertEqual(get_timezone().key, 'Europe/Moscow')

    def test_timezone_setting_is_read_at_runtime(self):
        os.environ['TG_TIMEZONE'] = 'Asia/Tokyo'
        self.assertEqual(get_timezone().key, 'Asia/Tokyo')
        os.environ['TG_TIMEZONE'] = 'Europe/London'
        self.assertEqual(get_timezone().key, 'Europe/London')

    def test_invalid_timezone_does_not_fall_back(self):
        for name in ('Mars/Olympus', '', '/Europe/Moscow', '../Europe/Moscow'):
            with self.subTest(name=name), patch.dict(os.environ, {'TG_TIMEZONE': name}):
                with self.assertRaisesRegex(ValueError, 'Invalid TG_TIMEZONE.*IANA'):
                    get_timezone()
                with self.assertRaisesRegex(ValueError, 'Invalid TG_TIMEZONE'):
                    period('сегодня', self.now)

    def test_moscow_today_crosses_utc_midnight(self):
        now = datetime(2026, 10, 8, 21, 30, tzinfo=timezone.utc)
        label, start, end = period('сегодня', now)
        self.assertEqual(label, 'today')
        self.assertEqual(start, datetime(2026, 10, 9, tzinfo=get_timezone()))
        self.assertEqual(end.hour, 0)
        self.assertEqual(end.minute, 30)
        self.assertEqual(start.timestamp(), datetime(2026, 10, 8, 21, tzinfo=timezone.utc).timestamp())

    def test_tokyo_input_uses_moscow_calendar_day(self):
        now = datetime(2026, 10, 9, 2, tzinfo=ZoneInfo('Asia/Tokyo'))
        _, start, end = period('сегодня', now)
        self.assertEqual(start.day, 8)
        self.assertEqual(end.hour, 20)
        self.assertEqual(end.tzinfo.key, 'Europe/Moscow')

    def test_configured_timezone_controls_day_boundary(self):
        with patch.dict(os.environ, {'TG_TIMEZONE': 'Asia/Tokyo'}):
            _, start, end = period('сегодня', datetime(2026, 10, 8, 16, tzinfo=timezone.utc))
        self.assertEqual(start.day, 9)
        self.assertEqual(end.hour, 1)
        self.assertEqual(start.tzinfo.key, 'Asia/Tokyo')

    def test_naive_now_is_configured_local_time(self):
        _, start, end = period('сегодня', datetime(2026, 10, 9, 1, 30))
        self.assertEqual(start.day, 9)
        self.assertEqual(end.hour, 1)
        self.assertEqual(end.tzinfo.key, 'Europe/Moscow')

    def test_named_and_existing_numeric_periods(self):
        cases = (
            ('что было сегодня', 'today', 15.5),
            ('что было вчера', 'yesterday', 24),
            ('вчера и сегодня', 'yesterday-today', 39.5),
            ('Сделай выжимку за последние сутки', '24h', 24),
            ('за 24 часа', '24h', 24),
            ('что писали за последние 6 часов', '6h', 6),
            ('итоги за 3 дня', '3d', 72),
            ('что важного за неделю', '7d', 168),
            ('за 2 недели', '14d', 336),
        )
        for question, label, hours in cases:
            with self.subTest(question=question):
                result, start, end = period(question, self.now)
                self.assertEqual(result, label)
                self.assertEqual((end - start).total_seconds() / 3600, hours)

    def test_long_periods_are_not_clamped(self):
        cases = (
            ('за 30 дней', '30d', 30 * 24),
            ('за последние 90 дней', '90d', 90 * 24),
            ('последние 365 дней', '365d', 365 * 24),
            ('за 3 недели', '21d', 21 * 24),
            ('за 12 недель', '84d', 84 * 24),
            ('за 100 недель', '700d', 700 * 24),
            ('за 120 часов', '120h', 120),
        )
        for question, label, hours in cases:
            with self.subTest(question=question):
                result, start, end = period(question, self.now)
                self.assertEqual(result, label)
                self.assertEqual(end - start, timedelta(hours=hours))

    def test_zero_and_negative_lengths_are_rejected(self):
        for question in ('за 0 часов', 'за 0 дней', 'за 0 недель', 'за -2 недели'):
            with self.subTest(question=question):
                with self.assertRaisesRegex(ValueError, 'positive integer'):
                    period(question, self.now)

    def test_overflow_has_helpful_error(self):
        for unit in ('часов', 'дней', 'недель'):
            with self.subTest(unit=unit):
                with self.assertRaisesRegex(ValueError, 'supported date range'):
                    period(f'за 999999999999999999999 {unit}', self.now)

    def test_date_underflow_has_helpful_error(self):
        with self.assertRaisesRegex(ValueError, 'supported date range'):
            period('за 365 дней', datetime(1, 10, 9))

    def test_hours_are_elapsed_across_dst(self):
        with patch.dict(os.environ, {'TG_TIMEZONE': 'America/New_York'}):
            now = datetime(2026, 3, 8, 12, tzinfo=get_timezone())
            for question in ('за 24 часа', 'за сутки'):
                with self.subTest(question=question):
                    _, start, end = period(question, now)
                    self.assertEqual(end.timestamp() - start.timestamp(), 24 * 3600)
                    self.assertEqual(start.hour, 11)

    def test_days_and_weeks_preserve_local_clock_across_dst(self):
        with patch.dict(os.environ, {'TG_TIMEZONE': 'America/New_York'}):
            now = datetime(2026, 3, 8, 12, tzinfo=get_timezone())
            for question, days in (('за 1 день', 1), ('за неделю', 7), ('за 2 недели', 14)):
                with self.subTest(question=question):
                    _, start, end = period(question, now)
                    self.assertEqual(start.hour, 12)
                    self.assertEqual(end.timestamp() - start.timestamp(), (days * 24 - 1) * 3600)

    def test_unrelated_questions_have_no_period(self):
        self.assertIsNone(period('кто отвечает за сеттлмент', self.now))
        self.assertIsNone(period('в какой день был созвон', self.now))

    def test_summary_window_freezes_default_and_explicit_hours(self):
        for text, hours in [('',24),('за 48 часов',48),('последние 72 часа',72),('за 3 дня',72)]:
            start,end=summary_window(text,self.now.timestamp())
            self.assertEqual(end,self.now.timestamp())
            self.assertEqual(end-start,hours*3600)

    def test_summary_calendar_range_includes_last_day_and_clips_future(self):
        start,end=summary_window('с 2026-10-08 по 2026-10-09',self.now.timestamp())
        self.assertEqual(start,datetime(2026,10,8,tzinfo=get_timezone()).timestamp())
        self.assertEqual(end,self.now.timestamp())
        start,end=summary_window('вчера',self.now.timestamp())
        self.assertEqual(end,datetime(2026,10,9,tzinfo=get_timezone()).timestamp())
        self.assertEqual(end-start,86400)

    def test_summary_period_does_not_silently_accept_unknown_tail(self):
        for text in ('за 48 часов и потом за неделю','за 0 часов','завтра','с 2026-10-10 по 2026-10-11',
                     'с 2026-10-09 по 2026-10-08','с 2026-02-30 по 2026-03-01'):
            with self.subTest(text=text),self.assertRaises(ValueError):
                summary_window(text,self.now.timestamp())


if __name__ == '__main__':
    unittest.main()
