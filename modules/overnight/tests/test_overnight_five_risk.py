from decimal import Decimal
import unittest

from modules.overnight import five_risk as risk


class FiveMinuteRiskTests(unittest.TestCase):
    day = '2026-12-09'
    next_day = '2026-12-10'

    def plan(self, **options):
        values = dict(equity='100000', cash='100000', support_time='14:40')
        values.update(options)
        return risk.build_plan('10.00', '9.50', **values)

    def bar(self, time='09:35', open='10', high='10.2', low='9.9', close='10.1', volume='10000'):
        return dict(date=self.next_day, time=time, open=open, high=high,
                    low=low, close=close, volume=volume)

    def evaluate(self, bars, plan=None, **options):
        values = dict(entry_day=self.day, next_day=self.next_day,
                      confirmed_entry_price='10', filled_shares=100,
                      tradable=True, lower_limit='9', upper_limit='11')
        values.update(options)
        return risk.evaluate_exit(plan or self.plan(), bars, **values)

    def test_missing_account_inputs_never_create_assumed_account_or_position(self):
        result = self.plan(equity=None, cash=None)
        self.assertEqual(result['status'], 'needs_account_inputs')
        self.assertIsNone(result['shares'])
        self.assertIsNone(result['risk_budget'])
        self.assertEqual(result['risk_per_share'], '0.50')
        self.assertFalse(result['risk_is_guaranteed'])

    def test_sizing_uses_cash_cap_lots_and_both_sides_estimated_fees(self):
        result = risk.build_plan('10', '9', equity='100000', cash='10000',
                                 support_time='14:40', minimum_fee='5')
        self.assertEqual(result['shares'], 900)
        self.assertEqual(result['planned_loss_at_stop'], '910.00')
        self.assertLessEqual(Decimal(result['notional']) + Decimal(result['entry_fee_estimate']), Decimal('10000'))
        capped = risk.build_plan('10', '9.90', equity='100000', cash='100000', support_time='14:40')
        self.assertEqual(capped['shares'], 2000)
        self.assertEqual(capped['notional'], '20000.00')

    def test_zero_budget_or_cash_below_one_lot_produces_zero_shares(self):
        for options in ({'cash':'999'}, {'risk_fraction':'0'}, {'max_position_fraction':'0'}):
            with self.subTest(options=options):
                result = self.plan(**options)
                self.assertEqual(result['shares'], 0)
                self.assertEqual(result['status'], 'no_position')

    def test_future_support_invalid_prices_and_invalid_fraction_are_rejected(self):
        for options in ({'support_time':'14:55'}, {'support_time':None}, {'risk_fraction':'NaN'},
                        {'max_position_fraction':'1.01'}, {'equity':True}):
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    self.plan(**options)
        with self.assertRaises(ValueError):
            risk.build_plan('10', '10', equity='100000', cash='10000', support_time='14:40')

    def test_reference_limit_is_not_entry_confirmation(self):
        result = risk.evaluate_exit(self.plan(), [], entry_day=self.day, next_day=self.next_day)
        self.assertEqual(result['status'], 'awaiting_entry_confirmation')
        self.assertFalse(result['assumed_fill'])
        result = risk.evaluate_exit(self.plan(), [], entry_day=self.day, next_day=self.next_day,
                                    confirmed_entry_price='10')
        self.assertEqual(result['status'], 'awaiting_entry_confirmation')

    def test_gap_stop_uses_worse_open_and_can_exceed_planned_price_risk(self):
        bar = self.bar(open='9.2', high='9.3', low='9.1', close='9.25')
        result = self.evaluate([bar])
        self.assertEqual(result['status'], 'exit_estimate')
        self.assertEqual(result['reason'], 'gap_stop')
        self.assertEqual(result['exit_price'], '9.20')
        self.assertEqual(result['gross_pnl_estimate'], '-80.00')
        self.assertFalse(result['is_actual_trade'])

    def test_intrabar_stop_and_target_conflict_is_stop_first(self):
        plan = self.plan(take_profit_price='10.50')
        result = self.evaluate([self.bar(high='10.8', low='9.4')], plan)
        self.assertEqual(result['reason'], 'stop_first_same_bar')
        self.assertEqual(result['exit_price'], '9.50')

    def test_suspended_unknown_status_and_locked_down_limit_do_not_create_fills(self):
        bar = self.bar(open='9', high='9', low='9', close='9', volume='200000')
        self.assertEqual(self.evaluate([bar], tradable=None)['status'], 'data_unavailable')
        self.assertEqual(self.evaluate([], tradable=False)['status'], 'blocked')
        result = self.evaluate([bar])
        self.assertEqual(result['status'], 'unfilled')
        self.assertIsNone(result['exit_price'])
        self.assertTrue(result['stop_pending'])
        self.assertEqual(result['blocked_events'][0]['reason'], 'locked_or_unverified_price_limit')

    def test_locked_stop_waits_for_later_executable_bar(self):
        locked = self.bar(open='9', high='9', low='9', close='9', volume='200000')
        unlocked = self.bar('09:40', open='9.15', high='9.3', low='9.1', close='9.2')
        result = self.evaluate([locked, unlocked])
        self.assertEqual(result['reason'], 'delayed_stop')
        self.assertEqual(result['exit_price'], '9.15')
        self.assertEqual(result['bar_end'], '09:40')
        self.assertEqual(len(result['blocked_events']), 1)

    def test_locked_upper_limit_does_not_assume_takeprofit_fill(self):
        plan = self.plan(take_profit_price='10.50')
        bar = self.bar(open='11', high='11', low='11', close='11', volume='200000')
        result = self.evaluate([bar], plan)
        self.assertEqual(result['status'], 'unfilled')
        self.assertIsNone(result['exit_price'])
        self.assertFalse(result['stop_pending'])

    def test_zero_volume_reference_price_does_not_trigger_or_fill_a_stop(self):
        flat = self.bar(open='9.4', high='9.4', low='9.4', close='9.4', volume='0')
        recovered = self.bar('09:40', open='10', high='10.2', low='9.9', close='10.1')
        result = self.evaluate([flat, recovered])
        self.assertEqual(result['status'], 'hold')
        self.assertFalse(result['stop_pending'])

    def test_low_participation_does_not_claim_whole_position_was_sold(self):
        thin = self.bar(open='9.4', high='9.45', low='9.3', close='9.4', volume='500')
        result = self.evaluate([thin])
        self.assertEqual(result['status'], 'unfilled')
        self.assertEqual(result['blocked_events'][0]['reason'], 'participation_limit')

    def test_scheduled_exit_uses_following_bar_open_not_confirmation_close(self):
        bars = [self.bar(close='9.95'), self.bar('09:40', open='10.1', high='10.2', low='10', close='10.15')]
        result = self.evaluate(bars, scheduled_exit_time='09:35')
        self.assertEqual(result['exit_price'], '10.10')
        self.assertEqual(result['bar_end'], '09:40')
        self.assertEqual(result['reason'], 'scheduled_exit')

    def test_missing_intervals_wrong_day_and_duplicate_bars_are_not_skipped(self):
        result = self.evaluate([self.bar(), self.bar('09:45')])
        self.assertEqual(result['status'], 'data_unavailable')
        self.assertEqual(result['missing'], ['09:40'])
        self.assertEqual(self.evaluate([self.bar('09:40')])['status'], 'data_unavailable')
        with self.assertRaises(ValueError):
            self.evaluate([self.bar(), self.bar()])
        with self.assertRaises(ValueError):
            self.evaluate([dict(self.bar(), date='2026-12-11')])
        with self.assertRaises(ValueError):
            self.evaluate([self.bar()], next_day=self.day)

    def test_symbol_mismatch_and_inconsistent_limits_are_rejected(self):
        plan = self.plan(symbol='sh.600000')
        with self.assertRaises(ValueError):
            self.evaluate([dict(self.bar(), code='sz.000001')], plan)
        result = self.evaluate([self.bar(open='9.4', high='9.6', low='8.9', close='9.3')])
        self.assertEqual(result['status'], 'data_unavailable')


if __name__ == '__main__':
    unittest.main()
