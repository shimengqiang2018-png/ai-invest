from datetime import date, timedelta
from decimal import Decimal
import unittest
from modules.etf_workspace.research import etf_daily_capital_comparison as study


def daily():
    return {'symbol': 'sh512880', 'bars': [
        {'date': str(date(2026, 1, 1)+timedelta(days=i)),
         'open': 1+i*.01, 'high': 1.02+i*.01, 'low': .98+i*.01, 'close': 1+i*.01}
        for i in range(25)]}


class CapitalComparisonTests(unittest.TestCase):
    def test_prior_feature_and_one_round_with_terminal_sale(self):
        result = study.simulate(daily(), '2026-01-21', '2026-01-25', 'prior_MA20')
        self.assertEqual(result['trade_count'], 2)
        self.assertEqual(result['trades'][0]['date'], '2026-01-21')
        self.assertEqual(result['trades'][1]['date'], '2026-01-25')
        self.assertEqual(result['daily'][-1]['quantity'], 0)
        self.assertTrue(all(row['feature_cutoff'] < row['day'] for row in result['daily']))
        self.assertTrue(all(Decimal(row['cash']) >= 0 for row in result['daily']))

    def test_no_final_day_buy_avoids_same_day_T_plus_one_sale(self):
        result = study.simulate(daily(), '2026-01-25', '2026-01-25', 'prior_MA20')
        self.assertEqual(result['trade_count'], 0)

    def test_future_price_does_not_change_prior_decisions(self):
        doc = daily()
        first = study.simulate(doc, '2026-01-21', '2026-01-25', 'prior_MA20')
        doc['bars'][-1]['close'] = 4
        doc['bars'][-1]['high'] = 4
        second = study.simulate(doc, '2026-01-21', '2026-01-25', 'prior_MA20')
        self.assertEqual(first['daily'][:-1], second['daily'][:-1])
        self.assertEqual(first['trades'][:-1], second['trades'][:-1])


if __name__ == '__main__':
    unittest.main()
