from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import unittest
from modules.etf_workspace.research import etf_scenario_validation as engine


class ExecutionRegressionTests(unittest.TestCase):
    def bars(self):
        start = datetime.fromisoformat('2026-11-13T09:35:00+08:00')
        return [{'at': (start + timedelta(minutes=5*i)).isoformat(),
                 'open': 3.70, 'high': 3.71, 'low': 3.695, 'close': 3.705, 'volume': 1000}
                for i in range(8)]

    def candidate(self):
        return {'index': 5, 'side': 'long', 'stop': 3.69, 'target': 3.72, 'reason': 'test_only'}

    def test_double_hit_uses_stop_and_records_next_bar_open(self):
        bars = self.bars()
        bars[6].update(high=3.73, low=3.68)
        trade, _ = engine.simulate_day(bars, [self.candidate()], 'sh513310', Decimal('.001'))
        self.assertEqual(trade['exit_reason'], 'ambiguous_stop_first')
        self.assertEqual(trade['entry_bar_end'], bars[6]['at'])
        self.assertEqual(trade['entry_at'], bars[5]['at'])
        self.assertEqual(Decimal(trade['net']), Decimal('-6.400'))

    def test_raw_open_through_stop_rejected_even_if_slippage_moves_entry_inside(self):
        bars = self.bars()
        candidate = self.candidate()
        candidate['stop'] = 3.7005
        bars[6]['open'] = 3.700
        trade, failures = engine.simulate_day(bars, [candidate], 'sh513310', Decimal('.002'))
        self.assertIsNone(trade)
        self.assertEqual(failures['open_crossed_stop_or_target'], 1)

    def test_gap_stop_uses_worse_open_and_not_original_stop(self):
        bars = self.bars()
        bars[7].update(open=3.67, high=3.68, low=3.66, close=3.675)
        trade, _ = engine.simulate_day(bars, [self.candidate()], 'sh513310', Decimal('.001'))
        self.assertEqual(trade['exit_reason'], 'gap_stop')
        self.assertEqual(Decimal(trade['exit']), Decimal('3.669'))

    def test_lunch_cannot_be_next_open_entry(self):
        bars = self.bars()
        bars[5]['at'] = '2026-11-13T11:30:00+08:00'
        bars[6]['at'] = '2026-11-13T13:05:00+08:00'
        trade, failures = engine.simulate_day(bars, [self.candidate()], 'sh513310', Decimal('.001'))
        self.assertIsNone(trade)
        self.assertEqual(failures['next_bar_gap_or_lunch'], 1)

    def test_missing_session_bar_excludes_day(self):
        bars = [{'at': stamp, 'open': 1., 'high': 1.01, 'low': .99, 'close': 1., 'volume': 10}
                for stamp in engine.slots('2026-11-13')]
        document = {'bars': bars}
        accepted, _ = engine.eligible_days(document)
        self.assertEqual(len(accepted), 1)
        document['bars'] = bars[:20] + bars[21:]
        self.assertFalse(engine.eligible_days(document)[0])

    def test_delayed_fill_keeps_original_confirmation_and_waits_five_minutes(self):
        bars = self.bars()
        bars[7].update(high=3.73)
        trade, _ = engine.simulate_day(bars, [self.candidate()], 'sh513310', Decimal('.001'), entry_delay_bars=2)
        self.assertEqual(trade['confirmation_at'], bars[5]['at'])
        expected = datetime.fromisoformat(bars[5]['at']) + timedelta(minutes=5)
        self.assertEqual(trade['entry_at'], expected.isoformat())
        self.assertEqual(trade['exit_reason'], 'target')

    def test_delayed_fill_cancels_setup_broken_while_waiting(self):
        bars = self.bars()
        bars[6].update(low=3.68)
        trade, rejected = engine.simulate_day(bars, [self.candidate()], 'sh513310', Decimal('.001'), entry_delay_bars=2)
        self.assertIsNone(trade)
        self.assertEqual(rejected['setup_invalidated_during_entry_delay'], 1)

    def test_custom_sizing_policy_is_applied_without_changing_default(self):
        custom = {**engine.POLICY, 'maximum_quantity': 1000}
        enlarged, _ = engine.size_trade(Decimal('3.70'), Decimal('3.68'), 'long', 3900, Decimal('.001'), policy=custom)
        baseline, _ = engine.size_trade(Decimal('3.70'), Decimal('3.68'), 'long', 3900, Decimal('.001'))
        self.assertEqual(enlarged, 1000)
        self.assertEqual(baseline, 500)
        self.assertEqual(engine.POLICY['maximum_quantity'], 500)

    def test_larger_cash_and_quantity_cap_still_obey_risk_budget(self):
        custom = {**engine.POLICY, 'maximum_quantity': 2000, 'cash_limit_yuan': '7500'}
        quantity, risk = engine.size_trade(Decimal('3.70'), Decimal('3.65'), 'long', 3900, Decimal('.001'), policy=custom)
        self.assertEqual(quantity, 1800)
        self.assertLessEqual(risk, Decimal('95'))

    def test_size_respects_sellable_base_and_includes_fees_in_risk(self):
        quantity, risk = engine.size_trade(Decimal('3.70'), Decimal('3.68'), 'long', 100, Decimal('.001'))
        self.assertEqual(quantity, 100)
        self.assertEqual(risk, Decimal('2.500'))
        self.assertEqual(engine.size_trade(Decimal('3.70'), Decimal('3.68'), 'long', 0, Decimal('.001'))[0], 0)

if __name__ == '__main__':
    unittest.main()
