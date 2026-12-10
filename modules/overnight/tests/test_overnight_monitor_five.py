import copy
import csv
import gzip
import sqlite3
from datetime import datetime,timedelta
import json
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from modules.overnight import monitor_five as m


class MonitorFiveTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,11,20,10,0,25,tzinfo=m.CN)
        q=['']*60;q[1]='浦发银行';q[2]='600000';q[30]='20261120100024'
        bars=[]
        for minute in range(575,606,5):
            bars.append([f'20261120{minute//60:02d}{minute%60:02d}','10','10.1','10.2','9.9','100'])
        self.payload={'data':{'sh600000':{'qt':{'sh600000':q},'m5':bars}}}
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'new-state'
        self.pool={'stocks':[{'code':'sh.600000','name':'浦发银行'}], 'limit':8}

    def feed(self):return m.parse_feed(self.payload,'sh.600000',self.now)

    def test_only_closed_bars_and_real_volume_units(self):
        feed=self.feed()
        self.assertEqual(feed['bars'][-1]['time'],'10:00')
        self.assertEqual(feed['bars'][-1]['volume'],10000)
        self.assertIsNone(feed['bars'][-1]['amount'])
        row=m.observe(feed,self.now)
        self.assertEqual(row['status'],'ok')
        self.assertEqual(row['volume_ratio'],1)
        self.assertEqual(row['bar_change_pct'],1)

    def test_publication_grace_and_session_boundaries(self):
        self.assertEqual(m.expected_bar(self.now.replace(second=19)),'09:55')
        self.assertEqual(m.expected_bar(self.now.replace(hour=13,minute=3)),'11:30')
        for hour,minute in [(9,30),(12,0),(13,0),(15,5)]:
            self.assertFalse(m.in_session(self.now.replace(hour=hour,minute=minute)))

    def test_wrong_symbol_nan_bad_ohlc_and_duplicate_rejected(self):
        for kind in ('code','nan','ohlc','duplicate'):
            with self.subTest(kind=kind):
                p=copy.deepcopy(self.payload);n=p['data']['sh600000']
                if kind=='code':n['qt']['sh600000'][2]='600001'
                if kind=='nan':n['m5'][0][5]='nan'
                if kind=='ohlc':n['m5'][0][3]='9'
                if kind=='duplicate':n['m5'][1]=n['m5'][0]
                with self.assertRaises(ValueError):m.parse_feed(p,'sh.600000',self.now)

    def test_today_risk_status_and_stale_quotes_stop_observation(self):
        feed=self.feed();feed['risk_excluded']=True
        self.assertEqual(m.observe(feed,self.now)['status'],'excluded')
        feed=self.feed();feed['quote_at']=(self.now-timedelta(minutes=5)).isoformat()
        self.assertEqual(m.observe(feed,self.now)['status'],'stale')
        feed=self.feed();feed['bars']=[b for b in feed['bars'] if b['time']!='09:45']
        self.assertEqual(m.observe(feed,self.now)['status'],'stale')
        self.assertNotIn('price',m.observe(feed,self.now))

    def test_first_tick_creates_state_and_saves_only_five_minute_bars(self):
        with patch.object(m,'prepare',return_value=self.pool):
            state=m.tick(runtime=self.root,now=self.now,fetcher=lambda c,n:self.feed(),pause=lambda x:None)
        self.assertEqual(state['status'],'ok')
        saved=json.loads((self.root/'bars/2026-11-20/sh.600000.json').read_text())
        self.assertEqual(saved['period'],5)
        self.assertEqual(saved['bars'][-1]['time'],'10:00')

    def test_one_source_failure_cools_entire_job_without_retries(self):
        def fail(c,n):raise OSError('source unavailable')
        with patch.object(m,'prepare',return_value=self.pool),patch.object(m,'fetch',side_effect=fail):
            state=m.tick(runtime=self.root,now=self.now,fetcher=fail,pause=lambda x:None)
        self.assertEqual(state['status'],'source_error')
        with patch.object(m,'prepare',side_effect=AssertionError('must not fetch during cooldown')):
            again=m.tick(runtime=self.root,now=self.now+timedelta(minutes=5),fetcher=fail)
        self.assertEqual(again['retry_after'],state['retry_after'])

    def test_weekend_never_calls_source_and_old_cache_is_not_live(self):
        sunday=self.now+timedelta(days=2)
        result=m.tick(runtime=self.root,now=sunday,fetcher=lambda *a:self.fail('no weekend requests'))
        self.assertEqual(result['status'],'market_closed')
        m.write_json(self.root/'status.json',{'at':self.now.isoformat(),'status':'ok','rows':[{'price':1}]})
        self.assertEqual(m.read_status(self.root,sunday)['status'],'market_closed')
        stale=m.read_status(self.root,self.now+timedelta(minutes=10))
        self.assertEqual(stale['status'],'stale');self.assertEqual(stale['rows'],[])

    def test_watchlist_uses_previous_session_only_and_reports_missing_history(self):
        root=Path(self.temp.name)/'history';root.mkdir()
        monday=self.now.replace(day=23)
        days=[];cursor=self.now.date()
        while len(days)<20:
            if cursor.weekday()<5:days.append(cursor.isoformat())
            cursor-=timedelta(days=1)
        days.reverse()
        with sqlite3.connect(root/'manifest.sqlite') as conn:
            conn.executescript('CREATE TABLE calendar(date TEXT,is_trading_day INT);'
                "CREATE TABLE securities(code TEXT,name TEXT,type TEXT,ipo_date TEXT,out_date TEXT,status TEXT DEFAULT '1',updated_at TEXT DEFAULT '2026-11-22T09:00:00+08:00');")
            conn.executemany('INSERT INTO calendar VALUES (?,1)',[(d,) for d in days])
            conn.executemany('INSERT INTO securities(code,name,type,ipo_date,out_date) VALUES (?,?,?,?,?)',[
                ('sh.600000','测试','1','1990-01-01',''),('sz.000001','缺数据','1','','')])
        path=root/'d/sh.600000/2026.csv.gz';path.parent.mkdir(parents=True)
        with gzip.open(path,'wt',newline='') as handle:
            writer=csv.DictWriter(handle,fieldnames=['date','code','close','isST','tradestatus','adjustflag','amount'])
            writer.writeheader()
            for i,d in enumerate(days):writer.writerow(dict(date=d,code='sh.600000',close=10+i/10,
                isST='0',tradestatus='1',adjustflag='3',amount=100000000))
            writer.writerow(dict(date='2026-11-23',code='sh.600000',close='nan',isST='1',
                tradestatus='0',adjustflag='3',amount=0))
        pool=m.prepare(root,monday)
        self.assertEqual(pool['as_of'],'2026-11-20')
        self.assertEqual(pool['stocks'][0]['code'],'sh.600000')
        self.assertEqual(pool['missing_daily'],1)
        self.assertEqual(pool['target_stocks'],2)

    def test_missing_archive_records_diagnostic_and_bad_cache_is_ignored(self):
        result=m.tick(root=Path(self.temp.name)/'absent',runtime=self.root,now=self.now,
                      fetcher=lambda *a:self.fail('no requests without archive'))
        self.assertEqual(result['status'],'data_unavailable')
        (self.root/'status.json').write_text('[]')
        self.assertEqual(m.read_status(self.root,self.now)['status'],'not_started')
        m.write_json(self.root/'status.json',{'at':(self.now+timedelta(hours=1)).isoformat(),
                                            'status':'ok','rows':[{'price':1}]})
        self.assertEqual(m.read_status(self.root,self.now)['status'],'stale')

    def test_cooldown_survives_cache_ttl_and_off_session_tick(self):
        until=self.now+timedelta(minutes=30)
        m.write_json(self.root/'status.json',{'at':self.now.isoformat(),'retry_after':until.isoformat(),
                                            'status':'source_error','rows':[]})
        state=m.read_status(self.root,self.now+timedelta(minutes=15))
        self.assertEqual(state['status'],'cooldown')
        lunch=self.now.replace(hour=12)
        until=lunch+timedelta(minutes=20)
        m.write_json(self.root/'status.json',{'at':(lunch-timedelta(minutes=5)).isoformat(),
                       'retry_after':until.isoformat(),'status':'source_error','rows':[]})
        closed=m.tick(runtime=self.root,now=lunch,fetcher=lambda *a:self.fail('lunch requests'))
        self.assertEqual(closed['status'],'market_closed')
        self.assertEqual(closed['retry_after'],until.isoformat())

    def test_live_fetch_uses_receipt_clock_for_later_serial_stock(self):
        received=self.now+timedelta(seconds=30)
        self.payload['data']['sh600000']['qt']['sh600000'][30]=received.strftime('%Y%m%d%H%M%S')
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return received
        with patch.object(m,'datetime',Clock),patch.object(m.urllib.request,'urlopen',
                return_value=io.BytesIO(json.dumps(self.payload).encode())):
            feed=m.fetch('sh.600000',self.now)
        self.assertEqual(feed['fetched_at'],received.isoformat())
        self.assertEqual(m.observe(feed,received)['status'],'ok')

    def test_unknown_calendar_does_not_run_market_requests(self):
        result=m.tick(runtime=self.root,now=self.now.replace(year=2027),
                      fetcher=lambda *a:self.fail('unknown calendar requests'))
        self.assertEqual(result['status'],'data_unavailable')


if __name__=='__main__':unittest.main()
