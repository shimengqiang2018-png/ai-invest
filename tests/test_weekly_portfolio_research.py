from datetime import date, timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch

from modules.etf_workspace.research import etf_weekly_portfolio_research as engine


class WeeklyResearchExecutionTests(unittest.TestCase):
    def setUp(self):
        day = date(2026, 1, 1)
        self.days = []
        while len(self.days) < 32:
            if day.weekday() < 5:
                self.days.append(day.isoformat())
            day += timedelta(days=1)
        self.prices = {symbol: {d: dict(open=4, high=4.1, low=3.9, close=4, volume=10000)
                               for d in self.days} for symbol in engine.SYMBOLS}
        self.rebalances = {self.days[23]: ['unused']}

    def run_case(self, **kwargs):
        weights = {symbol: Decimal('.2') for symbol in engine.SYMBOLS}
        with patch.object(engine, 'target_weights', return_value=(weights, {})):
            return engine.simulate(self.prices, self.days, self.days[23], self.rebalances,
                                   'A', Decimal('.001'), **kwargs)

    def test_identity_adjustment_preserves_default_ledger(self):
        baseline = self.run_case()
        adjusted = self.run_case(weight_adjustment=lambda nav, weights: weights)
        self.assertEqual(baseline['orders'], adjusted['orders'])
        self.assertEqual(baseline['daily'], adjusted['daily'])

    def test_buy_delay_uses_later_session_without_reusing_sale_proceeds(self):
        run = self.run_case(buy_delay_sessions=2)
        buys = [row for row in run['orders'] if row['side'] == 'buy']
        self.assertTrue(buys)
        self.assertEqual({row['day'] for row in buys}, {self.days[25]})
        self.assertTrue(all(Decimal(row['cash_after']) >= 0 for row in run['orders']))
        for delay in (0, -1, True):
            with self.assertRaises(ValueError):
                self.run_case(buy_delay_sessions=delay)

    def test_invalid_adjusted_weights_fail_before_orders(self):
        for value in ('NaN', '-.1', '.3'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.run_case(weight_adjustment=lambda nav, weights: {s: Decimal(value) for s in weights})

    def test_delayed_buy_beyond_end_is_cancelled_without_index_error(self):
        run = self.run_case(buy_delay_sessions=100)
        self.assertFalse(any(row['side'] == 'buy' for row in run['orders']))
        self.assertTrue(run['cancellations'])


if __name__ == '__main__':
    unittest.main()
