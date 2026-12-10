from copy import deepcopy
from datetime import date, timedelta
import unittest
from modules.etf_workspace.research import etf_profit_research as research


class SelectionRegressionTests(unittest.TestCase):
    def history(self):
        start = date(2026, 9, 1)
        return {'bars': [{'date': str(start+timedelta(days=i)), 'close': 100+i} for i in range(30)]}

    def cell(self, scenario, development_net, earlier_net):
        return {'symbol': 'sh513310', 'source': 'sina', 'slippage': '0.001',
                'scenario': scenario, 'direction': 'both', 'filter': 'none',
                'periods': {'known_recent_development': {'net': str(development_net)},
                            'new_earlier_history': {'net': str(earlier_net)}}, 'daily': []}

    def test_future_daily_cannot_change_prior_feature(self):
        history = self.history()
        before = research.daily_features(history, '2026-09-25')
        history['bars'].append({'date': '2026-09-25', 'close': 100000})
        history['bars'].append({'date': '2026-10-01', 'close': .01})
        self.assertEqual(before, research.daily_features(history, '2026-09-25'))
        self.assertLess(before['cutoff'], '2026-09-25')

    def test_selection_cannot_use_earlier_history_net(self):
        candidates = [self.cell('a', 10, -1000), self.cell('b', 9, 1000)]
        chosen = next(row for row in research.select_configs(candidates) if row['symbol']=='sh513310')
        self.assertEqual(chosen['scenario'], 'a')

    def test_nonpositive_development_uses_cash_benchmark(self):
        candidates = [self.cell('a', -1, 1000), self.cell('b', 0, 1000)]
        chosen = next(row for row in research.select_configs(candidates) if row['symbol']=='sh513310')
        self.assertEqual(chosen['selection'], 'cash_benchmark')

    def test_tie_break_is_deterministic(self):
        candidates = [self.cell('b', 10, 1000), self.cell('a', 10, -1000)]
        chosen = next(row for row in research.select_configs(candidates) if row['symbol']=='sh513310')
        self.assertEqual(chosen['scenario'], 'a')

    def test_direction_and_trend_intersection_preserves_inputs(self):
        candidates = [{'side':'long'}, {'side':'short'}]
        original = deepcopy(candidates)
        actual = research.side_filter(candidates, 'both', 'prior_close_vs_MA20', {'allowed_sides':['short']})
        self.assertEqual(actual, [{'side':'short'}])
        self.assertEqual(candidates, original)

    def test_missing_daily_history_has_no_trend_permission(self):
        feature = research.daily_features({'bars':[]}, '2026-11-13')
        self.assertEqual(research.side_filter([{'side':'long'}], 'both', 'prior_close_vs_MA20', feature), [])

if __name__ == '__main__':
    unittest.main()
