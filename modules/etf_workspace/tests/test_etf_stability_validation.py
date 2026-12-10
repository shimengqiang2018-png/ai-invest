from datetime import date, timedelta
import unittest
from modules.etf_workspace.research import etf_stability_validation as validation


def no_trade(day, net='0'):
    return {'day': day, 'net': net, 'trade': {'net': net, 'entry_notional': '100'} if net != '0' else None}


class StabilityRegressionTests(unittest.TestCase):
    def test_twenty_eligible_day_windows_preserve_order_and_span(self):
        start = date(2026, 9, 1)
        rows = [no_trade(str(start+timedelta(days=i)), str(i+1)) for i in range(21)]
        windows = validation.rolling_metrics(rows, [])
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0]['metrics']['net'], '210')
        self.assertEqual(windows[1]['metrics']['net'], '230')
        self.assertEqual(windows[0]['calendar_span_days'], 20)

    def test_missing_month_keeps_null_metrics(self):
        months = validation.monthly_metrics([no_trade('2026-01-10'), no_trade('2026-03-10')],
                                             ['2026-01-10', '2026-03-10'], [])
        self.assertEqual([row['month'] for row in months], ['2026-01', '2026-02', '2026-03'])
        self.assertIsNone(months[1]['metrics'])
        self.assertEqual(months[1]['status'], 'no_eligible_sessions')

    def test_concentration_is_based_on_net_positive_days(self):
        rows = [no_trade('2026-01-01','10'), no_trade('2026-01-02','5'), no_trade('2026-02-01','-4')]
        result = validation.concentration(rows)
        self.assertEqual(result['gross_positive_net_days'], '15')
        self.assertEqual(result['net_without_largest_positive_day'], '1')
        self.assertEqual(result['net_without_top_three_positive_days'], '-4')
        self.assertEqual(result['net_without_best_calendar_month'], '-4')

    def test_zero_profit_concentration_has_no_fraction(self):
        result = validation.concentration([no_trade('2026-01-01','-2')])
        self.assertIsNone(result['largest_day_fraction_of_positive_days_profit'])
        self.assertEqual(result['net_without_top_three_positive_days'], '-2')

    def test_future_daily_rows_cannot_change_frozen_feature(self):
        history = {'bars':[{'date': str(date(2026, 9, 1)+timedelta(days=i)), 'close':100+i} for i in range(24)]}
        original = validation.research.daily_features(history, '2026-09-22')
        history['bars'].append({'date':'2026-09-22','close':100000})
        history['bars'].append({'date':'2026-12-01','close':.01})
        self.assertEqual(original, validation.research.daily_features(history,'2026-09-22'))
        self.assertLess(original['cutoff'],'2026-09-22')

    def test_rolling_discloses_excluded_sessions_in_calendar_span(self):
        rows=[no_trade('2026-01-01'),no_trade('2026-01-10')]
        window=validation.rolling_metrics(rows,{'2026-01-05':'missing'},window=2)[0]
        self.assertEqual(window['calendar_span_days'],10)
        self.assertEqual(window['excluded_source_dates_inside'],['2026-01-05'])

    def test_verified_late_open_is_zero_session_even_with_afternoon_gap(self):
        bars = [{'at': stamp, 'open': 1., 'high':1.01,'low':.99,'close':1.,'volume':100}
                for stamp in validation.engine.slots('2026-11-13','10:35')][:12]
        document={'symbol':'sh513310','interval_minutes':5,'bars':bars,
                  'verified_late_start_dates':['2026-11-13'],
                  'halt_source_by_date':{'2026-11-13':'official-test-evidence'}}
        daily={'bars':[{'date':str(date(2026,10,1)+timedelta(days=i)),'close':1+i*.001} for i in range(44)]}
        result=validation.validate(document,daily,skip_statistics=True)
        self.assertEqual(result['accepted_dates'],['2026-11-13'])
        self.assertEqual(result['intraday_eligible_dates'],[])
        self.assertNotIn('2026-11-13',result['excluded_dates'])
        self.assertEqual(result['cells'][0]['full']['sessions'],1)
        self.assertEqual(result['cells'][0]['full']['net'],'0')
        self.assertEqual(result['cells'][0]['daily'][0]['session_kind'],'verified_no_trade')

    def test_unknown_intraday_gap_is_not_zero_session(self):
        document={'symbol':'sh513310','interval_minutes':5,
                  'bars':[{'at':'2026-11-13T10:35:00+08:00','open':1.,'high':1.01,'low':.99,'close':1.,'volume':100}]}
        result=validation.validate(document,{'bars':[]},skip_statistics=True)
        self.assertFalse(result['accepted_dates'])
        self.assertIn('2026-11-13',result['excluded_dates'])
        self.assertEqual(result['cells'][0]['full']['sessions'],0)

    def test_valid_intraday_day_does_not_need_current_daily_close(self):
        bars=[{'at':stamp,'open':1.,'high':1.01,'low':.99,'close':1.,'volume':100}
              for stamp in validation.engine.slots('2026-11-13')]
        result=validation.validate({'symbol':'sh513310','interval_minutes':5,'bars':bars},
                                   {'bars':[{'date':'2026-11-12','close':1.}]},skip_statistics=True)
        self.assertEqual(result['accepted_dates'],['2026-11-13'])
        self.assertEqual(result['daily_feature_status_counts'],{'insufficient_prior_daily_history':1})

    def test_empty_source_remains_unavailable(self):
        result=validation.validate({'symbol':'sh513310','interval_minutes':5,'bars':[]},{'bars':[]},skip_statistics=True)
        self.assertEqual(result['status'],'no_eligible_sessions')
        self.assertEqual(result['stress_units'],18)
        self.assertTrue(all(row['full']['sessions']==0 for row in result['cells']))

    def test_wrong_timeframe_or_instrument_rejected(self):
        with self.assertRaises(ValueError):
            validation.validate({'symbol':'sh513310','interval_minutes':15,'bars':[]},{'bars':[]},skip_statistics=True)
        with self.assertRaises(ValueError):
            validation.validate({'symbol':'sz159941','interval_minutes':5,'bars':[]},{'bars':[]},skip_statistics=True)

if __name__=='__main__':
    unittest.main()
