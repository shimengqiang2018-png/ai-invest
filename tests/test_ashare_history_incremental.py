"""Incremental ordering, complete-period derivation and resumable checkpoints."""
import unittest
from collections import Counter
from datetime import date
from decimal import Decimal

from test_ashare_history import DownloaderTestBase, weekdays
from tools import ashare_history as h


class OptimizedIncrementalTests(DownloaderTestBase):
    code = 'sh.600000'

    def prepare(self, start=date(2018,1,1), end=date(2018,2,2), holidays={date(2018,1,1)}):
        self.api.add_security(self.code,ipo='1999-11-10')
        self.api.set_calendar(start,end,holidays=holidays)
        self.api.set_daily(self.code,weekdays(start,end,holidays=holidays))
        for f in ['5','15']:
            marks=[f'{m//60:02d}{m%60:02d}00000' for b in [570,780]
                   for m in range(b+int(f),b+121,int(f))]
            self.api.set_minutes(self.code,f,weekdays(start,end,holidays=holidays),times=marks)

    def runner(self, end, **kwargs):
        dl=h.Downloader(self.root,api=self.api,start=kwargs.pop('start','2018-01-01'),
                        end=end,frequencies=kwargs.pop('frequencies',list(h.FREQ_ORDER)),
                        recent_only=True,log=lambda *a:None,**kwargs)
        self.addCleanup(dl.close)
        return dl

    def seed(self, end='2018-01-30', **kwargs):
        self.runner(end,**kwargs).backfill()
        self.api.kline_calls.clear()

    def test_new_day_queries_only_daily_and_five_minutes_then_same_day_skips_everything(self):
        self.prepare();self.seed()
        result=self.runner('2018-01-31').update()
        self.assertEqual([x['frequency'] for x in self.api.kline_calls],['d','5'])
        self.assertTrue(all(x['start']=='2018-01-31' for x in self.api.kline_calls))
        self.assertEqual(result['history_queries_by_frequency'],{'d':1,'5':1})
        self.assertEqual(result['derived_partitions_by_frequency'],{'15':1,'w':1,'m':1})
        monthly=h.read_partition_rows(h.partition_path(self.root,'m',self.code,2018))
        january=weekdays(date(2018,1,2),date(2018,1,31))
        self.assertEqual(monthly[0]['date'],'2018-01-31')
        self.assertEqual(Decimal(monthly[0]['volume']),Decimal(100000)*len(january))
        fifteen=h.read_partition_rows(h.partition_path(self.root,'15',self.code,2018))
        self.assertEqual([r for r in fifteen if r['date']=='2018-01-31'][0]['volume'],'3000')
        before={f:h.partition_path(self.root,f,self.code,2018).read_bytes() for f in h.FREQ_ORDER}
        self.api.kline_calls.clear()
        second=self.runner('2018-01-31').update()
        self.assertEqual(second['partitions_touched'],0)
        self.assertEqual(self.api.kline_calls,[])
        self.assertEqual(before,{f:h.partition_path(self.root,f,self.code,2018).read_bytes() for f in h.FREQ_ORDER})

    def test_month_boundary_preserves_full_january_and_builds_current_february_week(self):
        self.prepare();self.seed(end='2018-01-31')
        self.runner('2018-02-01').update()
        rows=h.read_partition_rows(h.partition_path(self.root,'m',self.code,2018))
        self.assertEqual([r['date'] for r in rows],['2018-01-31','2018-02-01'])
        self.assertEqual(rows[-1]['volume'],'100000')
        week=h.read_partition_rows(h.partition_path(self.root,'w',self.code,2018))[-1]
        self.assertEqual(week['date'],'2018-02-01')
        self.assertEqual(week['volume'],'400000')
        self.assertEqual(Counter(x['frequency'] for x in self.api.kline_calls),{'d':1,'5':1})

    def test_cross_year_removes_provisional_december_week_and_includes_it_in_january(self):
        self.prepare(start=date(2018,12,24),end=date(2019,1,4),holidays={date(2019,1,1)})
        self.seed(end='2018-12-31',start='2018-12-24')
        self.runner('2019-01-04',start='2018-12-24').update()
        old=h.read_partition_rows(h.partition_path(self.root,'w',self.code,2018))
        new=h.read_partition_rows(h.partition_path(self.root,'w',self.code,2019))
        self.assertEqual([r['date'] for r in old],['2018-12-28'])
        self.assertEqual([r['date'] for r in new],['2019-01-04'])
        self.assertEqual(new[0]['volume'],'400000')
        self.assertEqual({x['frequency'] for x in self.api.kline_calls},{'d','5'})

    def test_incomplete_five_minute_bucket_falls_back_to_native_fifteen(self):
        self.prepare();self.seed()
        self.api.bars[(self.code,'5')]=[r for r in self.api.bars[(self.code,'5')]
                                      if r['time']!='20180131094000000']
        dl=self.runner('2018-01-31');dl.update()
        self.assertEqual(Counter(x['frequency'] for x in self.api.kline_calls),{'d':1,'5':1,'15':1})
        self.assertEqual(dl.manifest.get_partition('5',self.code,2018)['status'],h.STATUS_GAP)
        self.assertEqual(dl.manifest.get_partition('15',self.code,2018)['status'],h.STATUS_COMPLETE)

    def test_stale_daily_reference_falls_back_instead_of_deriving_partial_month(self):
        self.prepare();self.seed()
        self.api.set_bars(self.code,'w',['2018-01-31'])
        self.api.set_bars(self.code,'m',['2018-01-31'])
        self.runner('2018-01-31',frequencies=['w','m']).update()
        self.assertEqual({r['frequency'] for r in self.api.kline_calls},{'w','m'})

    def test_complete_checkpoint_resumes_beyond_fixed_lookback_without_losing_days(self):
        self.prepare(end=date(2018,6,1));self.seed()
        dl=self.runner('2018-06-01');dl.update()
        self.assertTrue(all(r['start']=='2018-01-31' for r in self.api.kline_calls))
        self.assertEqual(dl.manifest.get_partition('d',self.code,2018)['status'],h.STATUS_COMPLETE)
        self.assertEqual(dl.manifest.get_partition('5',self.code,2018)['status'],h.STATUS_COMPLETE)
