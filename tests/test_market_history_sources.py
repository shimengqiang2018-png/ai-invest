from datetime import date,datetime
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock,patch

from tools import ashare_history as h
from tools.market_history_sources import MultiSourceAPI,merge_rows


def bar(day='2018-01-02',source='sina',amount='1000',time=None):
    r=dict(date=day,code='sh.600000',open='10',high='10.1',low='9.9',close='10',volume='100',amount=amount,
           adjustflag='3',source=source,quality='historical_st_unknown',isST='',tradestatus='1',preclose='10')
    if time:r['time']=day.replace('-','')+time.replace(':','')+'00000'
    return r


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.primary=Mock()
        self.primary.login.side_effect=RuntimeError('10001011 黑名单用户')
        self.api=MultiSourceAPI(self.root,self.primary,log=lambda *a:None,clock=lambda:1000)

    def test_blacklist_is_persistent_and_does_not_relogin_per_bar(self):
        self.api.login();self.api._daily=Mock(return_value=[bar()])
        for _ in range(3):
            names,rows=self.api.query_history_k_data_plus('sh.600000',h.DAILY_FIELDS,date(2018,1,1),date(2018,1,3),'d')
            self.assertEqual(rows[0][names.index('source')],'sina')
        self.assertEqual(self.primary.login.call_count,1)
        fresh=MultiSourceAPI(self.root,self.primary,log=lambda *a:None,clock=lambda:1001)
        fresh.login();self.assertEqual(self.primary.login.call_count,1)
        self.assertEqual(fresh.health['baostock']['retry_after_epoch'],22600)

    def test_independent_fallback_and_unknown_amount_not_fabricated(self):
        self.api.login()
        def get(provider,*args):
            if provider!='tencent':raise OSError('provider unavailable')
            return [bar('2026-11-20','tencent','',time='14:50')]
        self.api._minute=get
        names,rows=self.api.query_history_k_data_plus('sh.600000',h.MINUTE_FIELDS,date(2026,11,20),date(2026,11,20),'5')
        self.assertEqual(rows[0][names.index('source')],'tencent')
        self.assertEqual(rows[0][names.index('amount')],'')

    def test_historical_minute_request_does_not_try_recent_only_backup(self):
        self.api.login();self.api._minute=Mock(return_value=[bar('2026-11-20',time='14:50')])
        with self.assertRaises(h.BaoStockQueryError):
            self.api.query_history_k_data_plus('sh.600000',h.MINUTE_FIELDS,date(2018,1,1),date(2018,12,31),'5')
        self.assertEqual(self.api._minute.call_count,0)

    def test_successful_empty_historical_response_is_not_primary_outage(self):
        self.primary.login.side_effect=None
        self.api.login()
        self.primary.query_history_k_data_plus.return_value=(list(h.MINUTE_FIELDS),[])
        self.api._minute=Mock(side_effect=AssertionError('recent fallback not applicable'))
        fields,rows=self.api.query_history_k_data_plus('sh.600000',h.MINUTE_FIELDS,
                         date(2021,1,1),date(2021,12,31),'5')
        self.assertEqual(rows,[])
        self.assertEqual(self.api.last_history_source,'baostock')
        self.assertEqual(self.api.health['baostock']['state'],'ok')
        self.api._minute.assert_not_called()

    def test_transient_transport_error_uses_short_cooldown(self):
        self.api._fail('baostock',TimeoutError('Connection timed out'))
        self.assertEqual(self.api.health['baostock']['retry_after_epoch'],1030)
        self.api._fail('baostock',h.BaoStockQueryError('error_code=10002007 网络接收错误'))
        self.assertEqual(self.api.health['baostock']['retry_after_epoch'],1030)

    def test_quota_blacklist_keeps_long_cooldown(self):
        self.api._fail('baostock',RuntimeError('error_code=10001011 黑名单用户'))
        self.assertEqual(self.api.health['baostock']['retry_after_epoch'],22600)

    def test_short_cooldown_is_waited_but_long_ban_is_not(self):
        self.api._fail('baostock',TimeoutError('Connection timed out'))
        self.assertEqual(self.api._primary_wait_seconds(),30)
        self.api._fail('baostock',RuntimeError('error_code=10001011 黑名单用户'))
        self.assertEqual(self.api._primary_wait_seconds(),0)

    def test_daily_merge_keeps_richer_existing_baostock_values(self):
        key=('2018-01-02',);old=bar(source='baostock');new=bar(source='sina');new['close']='999'
        self.assertEqual(merge_rows({key:old},{key:new},'d')[key]['close'],'10')

    def test_monthly_merge_replaces_partial_month_with_latest_whole_bar(self):
        october = bar('2026-10-30', source='baostock')
        old = bar('2026-11-20', source='baostock')
        earlier = bar('2026-11-23', source='baostock')
        latest = bar('2026-11-27', source='tencent', amount='')
        latest.update(volume='900', close='11', quality='amount_unknown')
        result = merge_rows({(r['date'],): r for r in [october, old, earlier]},
                            {(latest['date'],): latest}, 'm')
        self.assertEqual(set(result), {('2026-10-30',), ('2026-11-27',)})
        self.assertEqual(result[('2026-11-27',)], latest)
        self.assertEqual(old['volume'], '100')  # Inputs are not mutated.

    def test_monthly_older_response_cannot_replace_newer_snapshot(self):
        latest = bar('2026-11-27', source='tencent', amount='')
        stale = bar('2026-11-20', source='baostock')
        next_year = bar('2027-11-26', source='baostock')
        result = merge_rows({(latest['date'],): latest},
                            {(r['date'],): r for r in [stale, next_year]}, 'm')
        self.assertEqual(result, {(r['date'],): r for r in [latest, next_year]})

    def test_monthly_equal_date_keeps_quality_priority_and_accepts_correction(self):
        key = ('2026-11-27',)
        old = bar(key[0], source='baostock')
        lower = bar(key[0], source='sina')
        self.assertEqual(merge_rows({key: old}, {key: lower}, 'm')[key], old)
        corrected = dict(old, close='10.05')
        self.assertEqual(merge_rows({key: old}, {key: corrected}, 'm')[key], corrected)
        missing = dict(old, amount='')
        self.assertEqual(merge_rows({key: missing}, {key: lower}, 'm')[key], lower)

    def test_monthly_existing_duplicates_are_repaired_without_incoming_rows(self):
        rows = [bar('2026-11-27'), bar('2026-11-20'), bar('2026-10-30')]
        existing = {(r['date'],): r for r in rows}
        repaired = merge_rows(existing, {}, 'm')
        self.assertEqual(set(repaired), {('2026-11-27',), ('2026-10-30',)})
        self.assertEqual(merge_rows(repaired, {}, 'm'), repaired)
        self.assertEqual(len(merge_rows(existing, {}, 'd')), 3)

    def test_weekly_updates_keep_one_snapshot_per_iso_week(self):
        old=bar('2026-11-24');new=bar('2026-11-27');previous=bar('2026-11-20')
        result=merge_rows({(r['date'],):r for r in [old,previous]},
                          {(new['date'],):new},'w')
        self.assertEqual(set(result),{('2026-11-20',),('2026-11-27',)})
        self.assertEqual(merge_rows(result,{(old['date'],):old},'w'),result)

    def test_monthly_merge_reports_dropped_and_superseded_snapshots(self):
        october = bar('2026-10-30', source='baostock')
        old = bar('2026-11-20', source='baostock')
        latest = bar('2026-11-27', source='tencent', amount='')
        stats = {}
        result = merge_rows({(r['date'],): r for r in [october, old]},
                            {(latest['date'],): latest}, 'm', stats=stats)
        self.assertEqual(set(result), {('2026-10-30',), ('2026-11-27',)})
        self.assertEqual(stats, {'input_rows': 3, 'output_rows': 2,
                                 'duplicate_rows': 1, 'superseded_existing': 1})

    def test_monthly_merge_stats_count_existing_duplicates_only(self):
        rows = [bar('2026-11-27'), bar('2026-11-20'), bar('2026-10-30')]
        stats = {}
        merge_rows({(r['date'],): r for r in rows}, {}, 'm', stats=stats)
        self.assertEqual(stats['input_rows'], 3)
        self.assertEqual(stats['output_rows'], 2)
        self.assertEqual(stats['duplicate_rows'], 1)
        self.assertEqual(stats['superseded_existing'], 0)

    def test_minute_merge_uses_whole_day_never_cross_provider_splice(self):
        a=bar('2026-11-20','baostock',time='09:35');b=bar('2026-11-20','sina',time='09:35');c=bar('2026-11-20','sina',time='09:40')
        result=merge_rows({h.partition_key('5',a):a},{h.partition_key('5',b):b,h.partition_key('5',c):c},'5')
        self.assertEqual(len(result),2);self.assertEqual({r['source'] for r in result.values()},{'sina'})

    def test_backup_provenance_and_unknown_st_survive_storage(self):
        dl=h.Downloader(self.root,api=self.api,start='2018-01-01',end='2018-01-03',frequencies=['d'],log=lambda *a:None)
        self.addCleanup(dl.close);dl.manifest.replace_calendar([('2018-01-02',1)])
        self.api.login();self.api._daily=Mock(return_value=[bar()])
        task={'code':'sh.600000','frequency':'d','year':2018,'effective_start':date(2018,1,2),'effective_end':date(2018,1,2),'expected_empty_reason':None,'security':{'ipo_date':'1990-01-01','out_date':''}}
        self.assertEqual(dl._fetch_partition(task),'complete')
        path=h.partition_path(self.root,'d','sh.600000',2018);saved=h.read_partition_rows(path)[0]
        self.assertEqual(saved['source'],'sina');self.assertEqual(saved['isST'],'')
        self.assertEqual(dl.manifest.get_partition('d','sh.600000',2018)['source'],'sina')
        strict=h.read_bars(self.root,'d','sh.600000',start='2018-01-02',end='2018-01-02')
        self.assertEqual(strict,[])

    @patch('tools.market_history_sources.datetime')
    def test_aggregate_uses_real_bars_and_omits_open_month(self, clock):
        clock.now.return_value=datetime(2026,11,20,16,0)
        self.api._calendar={'2026-11-19','2026-11-20','2026-11-30'}
        rows=[bar('2026-11-19'),bar('2026-11-20')]
        week=self.api._aggregate(rows,'w')
        self.assertEqual(len(week),1);self.assertEqual(week[0]['volume'],'200')
        self.assertEqual(week[0]['amount'],'2000');self.assertEqual(week[0]['source'],'sina_daily_aggregate')
        self.assertEqual(self.api._aggregate(rows,'m'),[])
        self.api._calendar={'2026-11-19','2026-11-20'}
        self.assertEqual(self.api._aggregate(rows,'m'),[])

    def test_metadata_cache_preserves_original_discovery_timestamp(self):
        manifest=h.Manifest(self.root)
        manifest.upsert_securities([dict(code='sh.600000',name='浦发银行',type='1',status='1')]);manifest.close()
        api=Mock();api.metadata_origin='cache';api.query_stock_basic.return_value=([],[])
        dl=h.Downloader(self.root,api=api,log=lambda *a:None);self.addCleanup(dl.close)
        before=dl.manifest.load_securities()[0]['updated_at'];dl.discover()
        self.assertEqual(dl.manifest.load_securities()[0]['updated_at'],before)

    def test_sina_daily_sparse_reference_close_respects_explicit_ex_date_override(self):
        self.api._http=Mock(return_value='encoded')
        records=[dict(date='2018-01-02T00:00:00Z',open=10,high=10,low=10,close=10,volume=100,amount=1000,prevclose=9),
                 dict(date='2018-01-03T00:00:00Z',open=9,high=9,low=9,close=9,volume=100,amount=900,prevclose=8.9),
                 dict(date='2018-01-04T00:00:00Z',open=9,high=9,low=9,close=9,volume=100,amount=900)]
        self.api._decode=Mock(return_value=records)
        rows=self.api._daily('sina','sh.600000')
        self.assertEqual([r['preclose'] for r in rows],['9','8.9','9'])
        self.assertTrue(all(r['isST']=='' for r in rows))

    def test_source_minute_volume_units_are_converted_exactly(self):
        import json
        cases=[('sina','x=('+json.dumps([dict(day='2026-11-20 14:50:00',open='10',high='10',low='10',close='10',volume='150',amount='1500')])+');'),
               ('eastmoney',json.dumps({'data':{'code':'600000','klines':['2026-11-20 14:50,10,10,10,10,1.5,1500']}})),
               ('tencent',json.dumps({'data':{'sh600000':{'m5':[['202611201450','10','10','10','10','1.5',{},'99']]}}}))]
        for provider,payload in cases:
            with self.subTest(provider=provider):
                self.api._http=Mock(return_value=payload)
                row=self.api._minute(provider,'sh.600000','5')[0]
                self.assertEqual(Decimal(row['volume']),Decimal(150))
                self.assertEqual(row['amount'],'' if provider=='tencent' else '1500')

    def test_old_gaps_are_retried_once_per_provider_policy_and_after_primary_recovers(self):
        dl=h.Downloader(self.root,api=self.api,log=lambda *a:None);self.addCleanup(dl.close)
        task=dict(frequency='5',code='sh.600000',year=2018)
        self.assertFalse(dl._source_policy_seen(task))
        dl.manifest.conn.execute('INSERT INTO source_attempts VALUES (?,?,?,?)',('5','sh.600000',2018,self.api.policy_version))
        self.assertTrue(dl._source_policy_seen(task))
        self.api._primary_ready=True
        self.assertFalse(dl._source_policy_seen(task))

    def test_atomic_generation_excludes_removed_stock_from_same_day(self):
        m=h.Manifest(self.root);self.addCleanup(m.close)
        m.upsert_securities([dict(code='sh.600000',name='浦发银行',type='1',status='1'),dict(code='sh.600001',name='旧名单',type='1',status='1')])
        with patch.object(h,'_iso_now',return_value='2026-11-22T16:30:00+08:00'):
            m.upsert_securities([dict(code='sh.600000',name='浦发银行',type='1',status='1')])
        dl=h.Downloader(self.root,log=lambda *a:None);self.addCleanup(dl.close)
        self.assertEqual([r['code'] for r in dl._selected_securities()],['sh.600000'])


if __name__=='__main__':unittest.main()
