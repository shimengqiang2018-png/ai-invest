from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tools import ashare_history as history
from modules.overnight import latest_universe as latest, data, runtime


class LatestUniverseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manifest = history.Manifest(self.root); self.addCleanup(self.manifest.close)
        self.now = datetime(2026, 11, 22, 10, tzinfo=latest.CN)
        self.add('sh.600000', '浦发银行')

    def add(self, code, name, status='1', ipo='1990-01-01', out=''):
        self.manifest.upsert_security(dict(code=code, name=name, status=status,
                                          type='1', ipo_date=ipo, out_date=out))
        self.manifest.conn.execute("UPDATE securities SET updated_at='2026-11-22T09:00:00+08:00' WHERE code=?", (code,))
        self.manifest.conn.commit()

    def test_latest_pool_excludes_current_risk_and_inactive_and_other_boards(self):
        for code, name, state in [('sh.600001','*ST风险','1'),('sz.000001','退市股','0'),
                                  ('sz.300001','创业板','1'),('sh.688001','科创板','1'),
                                  ('bj.920001','北交所','1')]:
            self.add(code,name,state)
        info, stocks = latest.load(self.root,self.now)
        self.assertEqual([s['code'] for s in stocks],['sh.600000'])
        self.assertEqual(info['stocks'],1)
        self.assertEqual(info['mode'],'latest')

    def test_bulk_snapshot_spanning_seconds_keeps_all_current_rows(self):
        self.add('sz.000002','万科A')
        self.manifest.conn.execute("UPDATE securities SET updated_at='2026-11-22T09:00:01+08:00' WHERE code='sz.000002'")
        self.manifest.conn.commit()
        self.assertEqual(latest.load(self.root,self.now)[0]['stocks'],2)

    def test_download_defaults_to_same_current_pool_with_legacy_opt_in(self):
        self.add('sz.000002','*ST风险'); self.add('sh.600001','已退市','0',out='2020-01-01')
        for mode, expected in [('latest',['sh.600000']),('historical',['sh.600000','sh.600001','sz.000002'])]:
            with self.subTest(mode=mode):
                dl=history.Downloader(self.root,universe_mode=mode,now=self.now,log=lambda *a:None)
                try:self.assertEqual([s['code'] for s in dl._selected_securities()],expected)
                finally:dl.close()
        self.assertEqual(history.build_parser().parse_args(['backfill']).universe_mode,'latest')

    def test_missing_metadata_does_not_open_or_create_an_empty_manifest(self):
        root=self.root/'missing'
        info, stocks=latest.load(root,self.now)
        self.assertFalse(info['available']); self.assertEqual(stocks,[])
        self.assertFalse(root.exists())

    def test_original_scan_uses_latest_pool_without_forging_main_flags_or_prices(self):
        with runtime.database(self.root/'original.sqlite') as conn:
            day='2026-11-20'
            dates=[(datetime.fromisoformat(day)-timedelta(days=i)).date().isoformat() for i in range(20,-1,-1)]
            conn.executemany('INSERT INTO sessions VALUES (?,1,0,0)',[(d,) for d in dates])
            conn.execute('INSERT INTO universe VALUES (?,?,?,?,?,?,?,?,?)',
                         (day,'600000','旧名称','银行',0,10,11,9,600000000))
            conn.commit()
            before=list(conn.execute('SELECT * FROM main.sessions'))
            result=runtime.original_scan(conn,day,now=self.now,history_root=self.root)
            self.assertEqual(result['universe']['mode'],'latest')
            self.assertNotIn('时点股票池',result['reason'])
            self.assertIn('历史分钟数据',result['reason'])
            self.assertEqual(before,list(conn.execute('SELECT * FROM sessions')))
            self.assertEqual(conn.execute('SELECT name,eligible FROM universe').fetchone(),('旧名称',0))
            stocks=latest.load(self.root,self.now)[1]
            with self.assertRaisesRegex(RuntimeError,'test cleanup'):
                with latest.research_view(conn,stocks,[day,'2026-11-19']):
                    self.assertEqual(conn.execute('SELECT name,eligible,prev_close FROM universe WHERE day=?',(day,)).fetchone(),('浦发银行',1,10))
                    self.assertIsNone(conn.execute("SELECT prev_close FROM universe WHERE day='2026-11-19'").fetchone()[0])
                    raise RuntimeError('test cleanup')
            self.assertFalse(conn.execute('SELECT name FROM sqlite_temp_master WHERE type="table"').fetchall())


if __name__=='__main__':unittest.main()
