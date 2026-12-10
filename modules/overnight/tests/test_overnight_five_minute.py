import csv
from datetime import date, datetime, timedelta
import gzip
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modules.overnight import five_minute as five, runtime, data


class FiveMinuteTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.day = '2026-11-20'
        cursor = date.fromisoformat(self.day)
        previous = []
        while len(previous) < 20:
            cursor -= timedelta(days=1)
            if cursor.weekday() < 5:
                previous.append(cursor.isoformat())
        self.previous = previous[::-1]
        self.code = 'sh.600000'
        self.now = datetime(2026, 11, 22, 10, tzinfo=five.CN)
        with sqlite3.connect(self.root / 'manifest.sqlite') as conn:
            conn.executescript('''CREATE TABLE calendar(date TEXT PRIMARY KEY,is_trading_day INT);
                CREATE TABLE securities(code TEXT PRIMARY KEY,name TEXT,type TEXT,ipo_date TEXT,out_date TEXT,status TEXT DEFAULT '1',updated_at TEXT DEFAULT '2026-11-22T09:00:00+08:00');
                CREATE TABLE partitions(frequency TEXT,code TEXT,year INT,rows INT,min_key TEXT,max_key TEXT);''')
            conn.executemany('INSERT INTO calendar VALUES (?,1)', [(d,) for d in self.previous + [self.day]])
            conn.execute('INSERT INTO securities(code,name,type,ipo_date,out_date) VALUES (?,?,?,?,?)', (self.code, '测试股', '1', '1990-01-01', ''))
            conn.execute('INSERT INTO partitions VALUES (?,?,?,?,?,?)', ('5', self.code, 2026, 276, self.previous[-5], self.day))
        self.daily = [dict(date=d,code=self.code,close=str(8+i*.1),preclose='10',isST='0',tradestatus='1',adjustflag='3')
                      for i,d in enumerate(self.previous)]
        self.daily.append(dict(date=self.day,code=self.code,close='999',preclose='10',isST='0',tradestatus='1',adjustflag='3'))
        self.minutes = []
        for d in self.previous[-5:] + [self.day]:
            for t in five.MARKS:
                price = '10.4' if d == self.day and t in five.TAIL else '10.2' if d == self.day else '10'
                volume = '200000' if d == self.day else '100000'
                self.minutes.append(dict(date=d,time=d.replace('-','')+t.replace(':','')+'00000',
                    code=self.code,open=price,high=price,low=price,close=price,
                    volume=volume,amount=str(float(price)*int(volume)),adjustflag='3'))
        self.save()

    def write(self, frequency, rows):
        p = self.root / frequency / self.code / '2026.csv.gz'
        p.parent.mkdir(parents=True,exist_ok=True)
        with gzip.open(p,'wt',newline='') as handle:
            writer=csv.DictWriter(handle,fieldnames=sorted({k for r in rows for k in r}))
            writer.writeheader();writer.writerows(rows)

    def save(self):
        self.write('d',self.daily);self.write('5',self.minutes)

    def scan(self, **kwargs):
        return five.scan(self.day,self.root,now=kwargs.get('now',self.now))

    def test_valid_candidate_and_independent_manual_contract(self):
        result=self.scan()
        self.assertEqual(result['status'],'ok')
        self.assertTrue(result['manual_only'])
        [candidate]=result['candidates']
        self.assertEqual(candidate['symbol'],self.code)
        self.assertEqual(candidate['above_vwap_minutes'],4)
        self.assertEqual(candidate['limit_price'],10.43)
        self.assertEqual(candidate['change_pct'],4)

    def test_unknown_market_coverage_stays_partial(self):
        with sqlite3.connect(self.root/'manifest.sqlite') as conn:
            conn.execute('INSERT INTO securities(code,name,type,ipo_date,out_date) VALUES (?,?,?,?,?)', ('sh.600001','未回填','1','',''))
        result=self.scan()
        self.assertEqual(result['status'],'partial')
        self.assertEqual(result['coverage']['missing_data_stocks'],1)
        self.assertEqual(len(result['candidates']),1)

    def test_current_daily_close_and_post_cutoff_minutes_are_not_used(self):
        baseline=self.scan()['candidates']
        self.daily[-1]['close']='0.01'
        future=dict(self.minutes[-1],time='20261120145500000',close='999',high='999',amount='999999999999')
        self.minutes.append(future);self.save()
        self.assertEqual(self.scan()['candidates'],baseline)

    def test_st_is_checked_from_latest_name_not_historical_daily_flag(self):
        self.daily[-1]['isST']='1';self.save()
        result=self.scan()
        self.assertEqual(len(result['candidates']),1)
        with sqlite3.connect(self.root/'manifest.sqlite') as conn:
            conn.execute("UPDATE securities SET name='*ST测试'")
        self.assertEqual(self.scan()['candidates'],[])

    def test_missing_bar_and_wrong_adjustment_are_not_valid_samples(self):
        self.minutes.pop();self.save()
        result=self.scan()
        self.assertEqual(result['status'],'data_unavailable')
        self.assertEqual(result['coverage']['reasons']['missing_minutes'],1)
        self.minutes[0]['adjustflag']='2';self.save()
        self.assertEqual(self.scan()['coverage']['reasons']['invalid_data'],1)

    def test_missing_historical_st_does_not_override_current_eligibility(self):
        self.daily[-1]['isST']='';self.save()
        result=self.scan()
        self.assertEqual(len(result['candidates']),1)

    def test_pre_signal_and_nontrading_dates_do_not_scan(self):
        result=self.scan(now=datetime(2026,11,20,14,49,tzinfo=five.CN))
        self.assertEqual(result['status'],'data_unavailable')
        self.assertIn('14:50',result['reason'])
        self.assertEqual(five.scan('2026-11-22',self.root,now=self.now)['candidates'],[])

    def test_weekend_defaults_to_friday_and_original_data_gaps_remain_visible(self):
        with runtime.database(self.root/'original.sqlite') as conn:
            result=runtime.dashboard_status(conn,now=self.now,history_root=self.root)
            self.assertEqual(result['suggested_day'],'2026-11-20')
            self.assertEqual(result['original_requirements'][0]['covered'],1)
            self.assertTrue(all(r['covered']==0 for r in result['original_requirements'][1:]))
            with patch.object(runtime.strategy,'scan') as original:
                result=runtime.original_scan(conn,'2026-11-22',now=self.now)
                self.assertEqual(result['status'],'market_closed')
                original.assert_not_called()


if __name__=='__main__':unittest.main()
