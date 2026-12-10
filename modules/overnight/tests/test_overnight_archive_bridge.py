import csv,gzip,sqlite3,tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from modules.overnight import data
from modules.overnight.archive_bridge import sync_daily_history

class ArchiveBridgeTests(TestCase):
    def test_only_complete_days_are_copied_and_minute_flags_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);manifest=sqlite3.connect(root/'manifest.sqlite')
            manifest.execute('CREATE TABLE calendar(date TEXT,is_trading_day INT)')
            manifest.executemany('INSERT INTO calendar VALUES (?,1)',[('2026-11-30',),('2026-12-01',)])
            manifest.commit();manifest.close()
            stocks=[dict(code='sh.600000',ipo_date='2000-01-01'),dict(code='sz.000001',ipo_date='2000-01-01')]
            for stock in stocks:
                path=root/'d'/stock['code']/'2026.csv.gz';path.parent.mkdir(parents=True)
                rows=[dict(date='2026-11-30',code=stock['code'],close='10.1',volume='1001',amount='10110.1',adjustflag='3',tradestatus='1')]
                if stock['code']=='sh.600000':rows.append(dict(rows[0],date='2026-12-01'))
                with gzip.open(path,'wt') as out:
                    w=csv.DictWriter(out,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
            conn=sqlite3.connect(':memory:');self.addCleanup(conn.close);data.init_db(conn)
            conn.execute("INSERT INTO sessions VALUES ('2026-11-30',0,1,0)");conn.commit()
            with patch('modules.overnight.latest_universe.load',return_value=({'available':True},stocks)):
                result=sync_daily_history(conn,'2026-12-01',root)
                self.assertEqual(result['synced_days'],['2026-11-30'])
                self.assertEqual(result['incomplete_days'],['2026-12-01'])
                self.assertEqual(conn.execute('SELECT * FROM sessions').fetchall(),[('2026-11-30',1,1,0)])
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM daily').fetchone()[0],2)
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM minute').fetchone()[0],0)
                self.assertEqual(sync_daily_history(conn,'2026-12-01',root)['daily_rows'],0)
