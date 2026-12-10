"""Frozen research hypotheses, tested with cent-tick, complete 14:50 slices."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from modules import overnight
from modules.overnight import five_enhanced as enhanced
from modules.overnight import five_minute as base

DAY = '2026-12-09'
cursor = date.fromisoformat(DAY)
PREVIOUS = []
while len(PREVIOUS) < 20:
    cursor -= timedelta(days=1)
    if cursor.weekday() < 5:
        PREVIOUS.append(cursor.isoformat())
PREVIOUS.reverse()


def candle(day, time, opening, high, low, close, volume, code='sh.600000'):
    return dict(date=day, time=day.replace('-', '') + time.replace(':', '') + '00000',
                code=code, open=str(opening), high=str(high), low=str(low), close=str(close),
                volume=str(volume), amount=str(D(str(close)) * D(str(volume))), adjustflag='3')


def fixture(code='sh.600000', strong=True):
    daily = {d: dict(close=str(D('8.10') + D('.10') * i), preclose='10.00', tradestatus='1')
             for i, d in enumerate(PREVIOUS)}
    daily[DAY] = dict(close='999', preclose='10.00', tradestatus='1')
    bars = {}
    for d in [*PREVIOUS[-5:], DAY]:
        for t in base.MARKS:
            price = D('10.10') if d == DAY and strong else D('10.00') if d == DAY else D(daily[d]['close'])
            bars[d, t] = candle(d, t, price, price + D('.10'), price - D('.10'), price,
                                200000 if d == DAY else 100000, code)
    if strong:
        for t, values in {
            '14:35': ('10.20', '10.35', '10.19', '10.30', 400000),
            '14:40': ('10.30', '10.32', '10.20', '10.28', 100000),
            # This low is outside the 10.20 breakout's 0.5% retest band.
            '14:45': ('10.28', '10.34', '10.27', '10.32', 100000),
            '14:50': ('10.32', '10.40', '10.30', '10.40', 200000),
        }.items():
            bars[DAY, t] = candle(DAY, t, *values, code=code)
    return daily, bars


def sample(code, change='.02', earlier='.01', cash='120', typical='100'):
    return dict(code=code, change=D(change), change_1430=D(earlier), cash=D(cash), typical_cash=D(typical))


class EnhancedFeatureTests(unittest.TestCase):
    def setUp(self):
        self.daily, self.bars = fixture()

    def feature(self):
        return enhanced.feature(('sh.600000', '测试股'), DAY, PREVIOUS, self.daily, self.bars)

    def test_complete_real_tick_fixture_and_current_daily_close_not_used(self):
        self.assertEqual(len(base.MARKS), 46)
        self.assertEqual(len(self.bars), 6 * 46)
        result = self.feature()
        self.assertEqual(result['change'], D('.04'))
        self.assertEqual(result['change_1430'], D('.01'))
        self.daily[DAY]['close'] = '.01'
        self.assertEqual(self.feature(), result)
        self.assertEqual(result['typical_cash'], sum(
            (D(self.daily[d]['close']) * 100000 * 46 for d in PREVIOUS[-5:]), D(0)) / 5)

    def test_missing_same_time_bar_is_unavailable_instead_of_backfilled(self):
        del self.bars[PREVIOUS[-1], '14:50']
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            self.feature()

    def test_impossible_turnover_rejected(self):
        self.bars[DAY, '14:40']['amount'] = '0'
        with self.assertRaisesRegex(ValueError, 'turnover'):
            self.feature()

    def test_post_cutoff_data_does_not_change_feature(self):
        before = self.feature()
        self.bars[DAY, '14:55'] = candle(DAY, '14:55', '1', '999', '.01', '999', 900000000)
        self.assertEqual(self.feature(), before)


class ContextTests(unittest.TestCase):
    def test_insufficient_sample_is_not_a_weak_market(self):
        policy = replace(enhanced.Policy(), market_min_stocks=2)
        strong = {str(i): sample(str(i)) for i in range(2)}
        self.assertEqual(enhanced.market_context(strong, 100, policy)['status'], 'data_unavailable')
        weak = {str(i): sample(str(i), change='-.02', earlier='-.01') for i in range(2)}
        self.assertEqual(enhanced.market_context(weak, 2, policy)['status'], 'blocked')
        self.assertEqual(enhanced.market_context(strong, 2, policy)['status'], 'pass')

    def test_candidate_subset_cannot_replace_full_pool(self):
        candidates = {str(i): sample(str(i), change='.04') for i in range(100)}
        result = enhanced.market_context(candidates, 200)
        self.assertEqual(result['coverage'], D('.5'))
        self.assertEqual(result['status'], 'data_unavailable')

    def test_amount_ratio_uses_paired_cash_sums_not_average_ratios(self):
        values = {'a': sample('a', cash='200', typical='100'),
                  'b': sample('b', cash='100', typical='1000')}
        policy = replace(enhanced.Policy(), market_min_stocks=2)
        result = enhanced.market_context(values, 2, policy)
        self.assertEqual(result['amount_ratio'], D(300) / 1100)
        self.assertEqual(result['status'], 'blocked')

    def test_deteriorating_breadth_blocks_even_with_positive_median(self):
        values = {str(i): sample(str(i), change='.02' if i < 6 else '0') for i in range(10)}
        result = enhanced.market_context(values, 10, replace(enhanced.Policy(), market_min_stocks=10))
        self.assertEqual(result['breadth'], D('.6'))
        self.assertEqual(result['breadth_1430'], D(1))
        self.assertEqual(result['status'], 'blocked')

    def test_missing_or_blank_industry_cannot_pass(self):
        values = {str(i): sample(str(i)) for i in range(5)}
        market = {'median_change': D(0)}
        self.assertEqual(enhanced.sector_context(values, {}, market), {})
        for empty in (None, ''):
            with self.subTest(industry=empty):
                result = enhanced.sector_context(values, {k: empty for k in values}, market)
                self.assertFalse(any(r['status'] == 'pass' for r in result.values()))

    def test_sector_minimum_and_coverage_and_valid_sector(self):
        market = {'median_change': D(0)}
        values = {str(i): sample(str(i)) for i in range(5)}
        assignments = {k: 'A' for k in values}
        self.assertEqual(enhanced.sector_context(values, assignments, market)['A']['status'], 'pass')
        self.assertEqual(enhanced.sector_context(dict(list(values.items())[:4]), assignments, market)['A']['status'], 'data_unavailable')
        few = dict(list(values.items())[:4])
        self.assertEqual(enhanced.sector_context(few, {k: 'A' for k in few}, market)['A']['status'], 'data_unavailable')


class BreakoutRetestTests(unittest.TestCase):
    def setUp(self):
        self.daily, self.bars = fixture()
        self.vwap = enhanced.feature(('sh.600000', '测试股'), DAY, PREVIOUS, self.daily, self.bars)['vwap']

    def evaluate(self):
        return enhanced.breakout_retest(DAY, self.bars, self.vwap)

    def change(self, time, *values):
        self.bars[DAY, time] = candle(DAY, time, *values)

    def test_strictly_ordered_independent_retest_and_confirmation(self):
        result = self.evaluate()
        self.assertEqual(result['breakout_time'], '14:35')
        self.assertEqual(result['breakout_level'], D('10.20'))
        self.assertEqual(result['retest_time'], '14:40')
        self.assertEqual(result['support'], D('10.20'))
        self.assertEqual(result['confirmation_time'], '14:50')
        self.assertEqual(result['retest_volume_ratio'], D('.25'))

    def test_breakout_bar_touch_alone_is_not_retest(self):
        self.change('14:40', '10.30', '10.34', '10.28', '10.31', 100000)
        self.change('14:45', '10.31', '10.35', '10.30', '10.33', 100000)
        self.assertIsNone(self.evaluate())

    def test_1445_breakout_has_no_independent_retest_before_confirmation(self):
        for time in ('14:35', '14:40'):
            self.change(time, '10.10', '10.20', '10.00', '10.10', 200000)
        self.change('14:45', '10.20', '10.35', '10.19', '10.30', 400000)
        self.change('14:50', '10.30', '10.40', '10.20', '10.40', 100000)
        self.assertIsNone(self.evaluate())

    def test_failed_1435_high_still_constrains_1440_breakout(self):
        self.change('14:35', '10.20', '10.50', '10.18', '10.19', 400000)
        self.change('14:40', '10.20', '10.45', '10.19', '10.40', 400000)
        self.assertIsNone(self.evaluate())

    def test_retest_must_shrink_volume_strictly(self):
        self.change('14:40', '10.30', '10.32', '10.20', '10.28', 400000)
        self.assertIsNone(self.evaluate())

    def test_later_low_piercing_support_rejects_even_when_close_recovers(self):
        self.change('14:50', '10.32', '10.40', '10.19', '10.40', 200000)
        self.assertIsNone(self.evaluate())

    def test_post_cutoff_bar_cannot_invalidate_or_improve_structure(self):
        before = self.evaluate()
        self.change('14:55', '1.00', '999.00', '.01', '999.00', 900000000)
        self.assertEqual(self.evaluate(), before)


class EnhancedScanTests(unittest.TestCase):
    def run_scan(self, missing_code=None, unclassified=False, policy=None):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with sqlite3.connect(root / 'manifest.sqlite') as conn:
                conn.execute('CREATE TABLE calendar(date TEXT PRIMARY KEY,is_trading_day INT)')
                conn.executemany('INSERT INTO calendar VALUES (?,1)', [(d,) for d in [*PREVIOUS, DAY]])
            stocks = [dict(code=f'sh.{600000+i}', name=f'测试{i}', ipo_date='2000-01-01') for i in range(10)]
            datasets = {s['code']: fixture(s['code'], strong=i < 5) for i, s in enumerate(stocks)}
            def window(_root, frequency, code, wanted):
                if code == missing_code:
                    raise ValueError('unreadable partition')
                return datasets[code][0 if frequency == 'd' else 1]
            def as_of(code, day):
                return None if unclassified else {'l1_code': 'A' if int(code[-6:]) < 600005 else 'B'}
            fake = ModuleType('modules.overnight.industry_history')
            fake.load = lambda path: SimpleNamespace(as_of=as_of)
            with patch.dict(sys.modules, {'modules.overnight.industry_history': fake}), \
                    patch.object(overnight, 'industry_history', fake, create=True), \
                    patch.object(enhanced.latest_universe, 'load', return_value=({'available': True}, stocks)), \
                    patch.object(base, '_window', side_effect=window):
                return enhanced.scan(DAY, root, now=datetime(2026, 12, 10, tzinfo=base.CN),
                                     policy=policy or replace(enhanced.Policy(), market_min_stocks=10))

    def test_market_includes_stocks_rejected_by_candidate_filter(self):
        result = self.run_scan()
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['coverage']['paired_stocks'], 10)
        self.assertEqual(result['coverage']['base_candidates'], 5)
        self.assertEqual(D(result['market']['median_change']), D('.02'))
        self.assertEqual(len(result['candidates']), 1)  # One name per industry.
        plan = result['candidates'][0]['trade_plan']
        self.assertEqual(plan['status'], 'needs_account_inputs')
        self.assertIsNone(plan['shares'])
        self.assertTrue(result['research_only'])
        self.assertTrue(result['manual_only'])

    def test_unreadable_stock_remains_in_coverage_denominator(self):
        result = self.run_scan(missing_code='sh.600009')
        self.assertEqual(result['coverage']['expected_trading_stocks'], 10)
        self.assertEqual(result['coverage']['paired_stocks'], 9)
        self.assertEqual(result['status'], 'data_unavailable')
        self.assertEqual(result['candidates'], [])

    def test_daily_read_failure_preserves_industry_coverage_denominator(self):
        # Let the overall market pass at 9/10 so the independent sector gate is
        # actually exercised. These overrides are fixture scales, not tuning.
        policy = replace(enhanced.Policy(), market_min_stocks=9,
                         market_coverage=D('.9'), market_breadth=D('.4'),
                         sector_min_stocks=4)
        result = self.run_scan(missing_code='sh.600004', policy=policy)
        self.assertEqual(result['market']['status'], 'pass')
        self.assertEqual(result['coverage']['base_candidates'], 4)
        self.assertEqual(result['industry']['assigned_stocks'], 10)
        sector = result['sectors']['A']
        self.assertEqual(sector['members'], 5)
        self.assertEqual(sector['paired_stocks'], 4)
        self.assertEqual(D(sector['coverage']), D('.8'))
        self.assertEqual(sector['status'], 'data_unavailable')
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['candidates'], [])

    def test_unclassified_stocks_cannot_form_candidates(self):
        result = self.run_scan(unclassified=True)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['industry']['assigned_stocks'], 0)


if __name__ == '__main__':
    unittest.main()
