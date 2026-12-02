"""Pure normalized coverage tests; no provider or account access."""
import unittest
from tg_assistant import report_coverage


class ReportCoverageTests(unittest.TestCase):
    def test_excluded_messages_do_not_make_processing_partial(self):
        value = report_coverage.normalize({'total': 10, 'excluded': 3, 'analyzed': 7, 'collection_complete': False})
        self.assertEqual((value['eligible'], value['remaining'], value['processing']), (7, 0, 'complete'))
        self.assertEqual(value['collection'], 'unconfirmed')
        self.assertIn('Сохранено: 10', value['summary'])
        self.assertIn('Исключено: 3', value['summary'])

    def test_manual_partial_and_safe_stop_reason(self):
        value = report_coverage.normalize({'saved_messages_in_period': 9, 'excluded_reasons': {'blank': 2}},
            eligible=7, analyzed=3, failed=True,
            execution={'failed_batches': 1, 'unattempted_batches': 2, 'stop_reason': 'budget',
                       'failure_codes': ['SECRET PROVIDER ERROR']})
        self.assertEqual(value['remaining'], 4)
        self.assertEqual(value['processing'], 'partial')
        self.assertIn('Достигнут лимит', value['summary'])
        self.assertNotIn('SECRET', str(value))

    def test_failed_analysis_distinct_from_successful_empty(self):
        self.assertEqual(report_coverage.normalize({'total': 0})['processing'], 'complete')
        failed = report_coverage.normalize({'total': 0}, failed=True)
        self.assertEqual(failed['processing'], 'failed')
        self.assertIn('не завершена', failed['summary'])

    def test_collection_sync_is_separate_and_not_archive_guarantee(self):
        value = report_coverage.normalize({'total': 3, 'analyzed': 1, 'collection_complete': True})
        self.assertEqual(value['processing'], 'partial')
        self.assertEqual(value['collection'], 'synced')
        self.assertIn('синхронизированы к концу периода', value['summary'])
