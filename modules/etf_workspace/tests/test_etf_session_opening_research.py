from datetime import date, timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch

from modules.etf_workspace.research import etf_session_opening_research as study


def bars(day, morning=False):
    stamps = study.engine.slots(day, '10:35')
    if morning:
        stamps = stamps[:12]
    result = [{'at': at, 'open': 3.70, 'high': 3.71, 'low': 3.69,
               'close': 3.70, 'volume': 1000} for at in stamps]
    for row in result[6:]:
        row.update(open=3.72, high=3.73, low=3.715, close=3.725)
    return result


class SessionOpeningTests(unittest.TestCase):
    def test_late_range_needs_six_completed_bars(self):
        observed = bars('2026-11-12')
        self.assertFalse(study.opening_signals(observed, late_open=False))
        self.assertFalse(study.opening_signals(observed[:6], late_open=True))
        self.assertEqual(study.opening_signals(observed[:7], late_open=True)[0]['index'], 6)

    def test_future_bars_cannot_change_prior_signals(self):
        observed = bars('2026-11-12')
        for length in range(7, len(observed)+1):
            expected = [c for c in study.opening_signals(observed, True) if c['index'] < length]
            self.assertEqual(study.opening_signals(observed[:length], True), expected)

    def test_morning_halt_requires_official_evidence(self):
        observed = bars('2026-11-12', morning=True)
        doc = {'bars': observed, 'verified_late_start_dates': ['2026-11-12']}
        self.assertFalse(study.sessions(doc)[0])
        doc['verified_halt_to_close_dates'] = ['2026-11-12']
        self.assertIn('2026-11-12', study.sessions(doc)[0])

    def test_incomplete_position_exposes_original_entry(self):
        observed = bars('2026-11-12', morning=True)
        candidate = {'index': 6, 'side': 'long', 'stop': 3.60, 'target': 4.00, 'reason': 'test'}
        with self.assertRaises(study.engine.UnfinishedPosition) as caught:
            study.engine.simulate_day(observed, [candidate], 'sh513310', Decimal('.001'))
        position = caught.exception.position
        self.assertEqual(position['entry'], '3.721')
        self.assertNotIn('net', position)
        closed = study.engine.settle_position(position, Decimal('3.00'), 'next_day', 'resume')
        self.assertLess(Decimal(closed['net']), -Decimal(position['risk']))

    def test_pending_uses_next_actual_open_and_blocks_new_round(self):
        first, second = '2026-11-12', '2026-11-13'
        observed = bars(first, morning=True)+bars(second)
        doc = {'symbol': 'sh513310', 'bars': observed,
               'verified_late_start_dates': [first, second], 'verified_halt_to_close_dates': [first]}
        daily = {'bars': [{'date': str(date(2026, 10, 1)+timedelta(days=i)), 'close': 3.0+i*.01}
                          for i in range(44)]}
        candidate = {'index': 6, 'side': 'long', 'stop': 3.60, 'target': 4.00, 'reason': 'test'}
        with patch.object(study, 'opening_signals', return_value=[candidate]) as signal:
            result = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
        self.assertEqual(signal.call_count, 1)
        self.assertIsNotNone(result['daily'][0]['pending_position'])
        self.assertEqual(result['daily'][0]['net'], '0')
        trade = result['daily'][1]['trade']
        self.assertEqual(trade['day'], first)
        self.assertEqual(trade['exit_at'], second+'T10:30:00+08:00')
        self.assertEqual(trade['exit'], '3.699')
        self.assertIsNone(result['unfinished_position'])

    def test_terminal_open_position_is_retained(self):
        first = '2026-11-12'
        doc = {'symbol': 'sh513310', 'bars': bars(first, morning=True),
               'verified_late_start_dates': [first], 'verified_halt_to_close_dates': [first]}
        daily = {'bars': [{'date': str(date(2026, 10, 1)+timedelta(days=i)), 'close': 3.0+i*.01}
                          for i in range(43)]}
        candidate = {'index': 6, 'side': 'long', 'stop': 3.60, 'target': 4.00, 'reason': 'test'}
        with patch.object(study, 'opening_signals', return_value=[candidate]):
            result = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
        self.assertIsNotNone(result['unfinished_position'])
        self.assertEqual(result['metrics']['trades'], 0)
        self.assertNotEqual(result['daily'][0]['unrealized_after_estimated_exit_fee'], '0')

    def test_later_missing_bar_cannot_delay_resume_exit(self):
        first, second = '2026-11-12', '2026-11-13'
        doc = {'symbol': 'sh513310', 'bars': bars(first, morning=True)+bars(second),
               'verified_late_start_dates': [first, second], 'verified_halt_to_close_dates': [first]}
        daily = {'bars': [{'date': str(date(2026, 10, 1)+timedelta(days=i)), 'close': 3.0+i*.01}
                          for i in range(44)]}
        candidate = {'index': 6, 'side': 'long', 'stop': 3.60, 'target': 4.00, 'reason': 'test'}
        with patch.object(study, 'opening_signals', return_value=[candidate]):
            original = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
            doc['bars'] = [bar for bar in doc['bars'] if bar['at'] != second+'T11:30:00+08:00']
            changed = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
        self.assertEqual(original['daily'][1]['trade'], changed['daily'][1]['trade'])
        self.assertEqual(changed['daily'][1]['trade']['exit_at'], second+'T10:30:00+08:00')

    def test_finished_trade_survives_later_missing_bar(self):
        day = '2026-11-12'
        doc = {'symbol': 'sh513310', 'bars': bars(day), 'verified_late_start_dates': [day]}
        daily = {'bars': [{'date': str(date(2026, 10, 1)+timedelta(days=i)), 'close': 3.0+i*.01}
                          for i in range(44)]}
        candidate = {'index': 6, 'side': 'long', 'stop': 3.60, 'target': 4.00, 'reason': 'test'}
        with patch.object(study, 'opening_signals', return_value=[candidate]):
            original = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
            doc['bars'] = [bar for bar in doc['bars'] if bar['at'] != day+'T14:55:00+08:00']
            changed = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
        self.assertEqual(original['daily'][0]['trade'], changed['daily'][0]['trade'])
        self.assertEqual(original['metrics'], changed['metrics'])

    def test_missing_resume_open_keeps_execution_unresolved(self):
        first, second = '2026-11-12', '2026-11-13'
        doc = {'symbol': 'sh513310', 'bars': bars(first, morning=True)+bars(second)[1:],
               'verified_late_start_dates': [first, second], 'verified_halt_to_close_dates': [first]}
        daily = {'bars': [{'date': str(date(2026, 10, 1)+timedelta(days=i)), 'close': 3.0+i*.01}
                          for i in range(44)]}
        candidate = {'index': 6, 'side': 'long', 'stop': 3.60, 'target': 4.00, 'reason': 'test'}
        with patch.object(study, 'opening_signals', return_value=[candidate]):
            result = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
        self.assertTrue(result['unresolved_execution'])
        self.assertEqual(result['daily'][-1]['execution_status'], 'unresolved')
        self.assertFalse(result['strategy_path_complete'])
        self.assertIsNotNone(result['unfinished_position'])
        self.assertEqual(result['metrics']['trades'], 0)

    def test_gap_during_open_trade_does_not_create_overnight_fill(self):
        day = '2026-11-12'
        doc = {'symbol': 'sh513310', 'bars': bars(day), 'verified_late_start_dates': [day]}
        doc['bars'] = [bar for bar in doc['bars'] if bar['at'] != day+'T13:15:00+08:00']
        daily = {'bars': [{'date': str(date(2026, 10, 1)+timedelta(days=i)), 'close': 3.0+i*.01}
                          for i in range(44)]}
        candidate = {'index': 6, 'side': 'long', 'stop': 3.60, 'target': 4.00, 'reason': 'test'}
        with patch.object(study, 'opening_signals', return_value=[candidate]):
            result = study.evaluate(doc, daily, 'verified_session_opening', 500, Decimal('.001'))
        self.assertEqual(result['unresolved_execution'][0]['reason'], 'open_position_encountered_unknown_gap')
        self.assertIsNotNone(result['unfinished_position'])
        self.assertEqual(result['metrics']['trades'], 0)


if __name__ == '__main__':
    unittest.main()
