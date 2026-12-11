from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from modules.overnight import daily_result as daily
from modules.overnight import live_tail

NOW = datetime(2026, 12, 11, 14, 57, tzinfo=daily.CN)
ACK = {'errcode': 0, 'accepted_channels': ['feishu']}


class DailyResultTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def result(self, status, at=None, day=None):
        at = at or NOW - timedelta(minutes=6)
        day = day or NOW.date().isoformat()
        with live_tail._db(self.root) as conn:
            conn.execute('INSERT INTO runs(day,at,status,payload) VALUES(?,?,?,?)',
                         (day, at.isoformat(), status, json.dumps({'day': day, 'status': status, 'reason': 'fixture reason'})))

    def test_all_scanner_outcomes_are_notified(self):
        for status in ('signals', 'no_signal', 'data_unavailable', 'partial', 'failed', 'expired'):
            with self.subTest(status=status):
                root = self.root / status
                root.mkdir()
                with live_tail._db(root) as conn:
                    conn.execute('INSERT INTO runs(day,at,status,payload) VALUES(?,?,?,?)',
                                 (NOW.date().isoformat(), NOW.isoformat(), status,
                                  json.dumps({'day': NOW.date().isoformat(), 'reason': status})))
                sender = Mock(return_value=ACK)
                result = daily.run(root, sender, NOW)
                self.assertEqual(result['status'], 'sent')
                self.assertEqual(result['report']['status'], status)
                sender.assert_called_once()

    def test_missing_scanner_or_startup_failure_still_notifies(self):
        sender = Mock(return_value=ACK)
        result = daily.run(self.root, sender, NOW)
        self.assertEqual(result['report']['status'], 'failed')
        self.assertFalse((self.root / 'signals.sqlite').exists())
        sender.assert_called_once()

    def test_corrupt_database_is_reported(self):
        (self.root / 'signals.sqlite').write_text('broken')
        result = daily.run(self.root, Mock(return_value=ACK), NOW)
        self.assertEqual(result['report']['status'], 'failed')
        self.assertIn('无法核验', result['report']['reason'])

    def test_old_day_cannot_be_mistaken_for_todays_result(self):
        self.result('signals', day='2026-12-10')
        result = daily.run(self.root, Mock(return_value=ACK), NOW)
        self.assertEqual(result['report']['status'], 'failed')
        self.assertEqual(result['report']['candidates'], [])

    def test_expiry_check_does_not_hide_real_failure(self):
        self.result('data_unavailable')
        self.result('expired', NOW - timedelta(minutes=1))
        self.assertEqual(daily.build_report(self.root, NOW)['status'], 'data_unavailable')

    def test_buy_receipt_uncertainty_is_only_historically_reported(self):
        self.result('signals')
        with live_tail._db(self.root) as conn:
            conn.execute('INSERT INTO signals VALUES(?,?,?,?,?)',
                         (NOW.date().isoformat(), 'sh.600000', 'buy',
                          json.dumps({'name': '测试股票', 'limit_price': 123.45}), NOW.isoformat()))
            conn.execute('INSERT INTO signal_deliveries VALUES(?,?,?,?)',
                         (NOW.date().isoformat(), 'sh.600000', 'unknown', NOW.isoformat()))
        sender = Mock(return_value=ACK)
        daily.run(self.root, sender, NOW)
        message = sender.call_args.args[0]
        self.assertIn('受理未确认', message)
        self.assertIn('不是新的买入提示', message)
        self.assertNotIn('123.45', message)
        with sqlite3.connect(self.root / 'signals.sqlite') as conn:
            self.assertEqual(conn.execute('SELECT status FROM signal_deliveries').fetchone()[0], 'unknown')

    def test_success_is_not_repeated_by_retry_timer(self):
        self.result('no_signal')
        sender = Mock(return_value=ACK)
        daily.run(self.root, sender, NOW)
        again = daily.run(self.root, sender, NOW + timedelta(minutes=3))
        self.assertTrue(again['deduplicated'])
        sender.assert_called_once()

    def test_unconfirmed_summary_is_retried_and_recorded(self):
        self.result('no_signal')
        sender = Mock(side_effect=[TimeoutError(), ACK])
        self.assertEqual(daily.run(self.root, sender, NOW)['status'], 'retry_pending')
        retry = daily.run(self.root, sender, NOW + timedelta(minutes=3))
        self.assertEqual(retry['status'], 'sent')
        self.assertEqual(retry['attempts'], 2)

    def test_other_channel_receipt_is_not_treated_as_feishu_success(self):
        sender = Mock(return_value={'errcode': 0, 'accepted_channels': ['wecom']})
        self.assertEqual(daily.run(self.root, sender, NOW)['status'], 'retry_pending')

    def test_outbox_failure_does_not_silence_result(self):
        sender = Mock(return_value=ACK)
        with patch.object(Path, 'mkdir', side_effect=OSError('disk full')):
            self.assertEqual(daily.run(self.root, sender, NOW)['status'], 'sent')
        sender.assert_called_once()

    def test_interrupted_previous_send_is_retried_as_summary_only(self):
        self.result('no_signal')
        directory = self.root / 'daily-results'
        directory.mkdir()
        (directory / '2026-12-11.json').write_text(json.dumps({'day': '2026-12-11', 'status': 'sending', 'attempts': 1}))
        result = daily.run(self.root, Mock(return_value=ACK), NOW)
        self.assertEqual(result['status'], 'sent')
        self.assertEqual(result['attempts'], 2)

    def test_no_premature_message_during_selection_window(self):
        sender = Mock(return_value=ACK)
        self.assertEqual(daily.run(self.root, sender, NOW.replace(hour=14, minute=51))['status'], 'waiting')
        sender.assert_not_called()

    def test_confirmed_holiday_has_explicit_result(self):
        holiday = NOW.replace(month=10, day=1)
        self.assertEqual(daily.run(self.root, Mock(return_value=ACK), holiday)['report']['status'], 'market_closed')

    def test_preparation_failure_reason_survives_missing_database(self):
        (self.root / 'status.json').write_text(json.dumps({'day': '2026-12-11', 'status': 'data_unavailable', 'reason': '历史数据缺失'}))
        result = daily.run(self.root, Mock(return_value=ACK), NOW)
        self.assertIn('历史数据缺失', result['report']['reason'])

    def test_concurrent_report_does_not_send_twice(self):
        directory = self.root / 'daily-results'
        directory.mkdir()
        sender = Mock(return_value=ACK)
        with daily._lock(directory / 'worker.lock') as acquired:
            self.assertTrue(acquired)
            self.assertEqual(daily.run(self.root, sender, NOW)['status'], 'running')
        sender.assert_not_called()

    def test_outbox_write_error_does_not_prevent_notification(self):
        sender = Mock(return_value=ACK)
        with patch.object(daily, '_save', side_effect=OSError('disk full')):
            self.assertEqual(daily.run(self.root, sender, NOW)['status'], 'sent')
        sender.assert_called_once()
