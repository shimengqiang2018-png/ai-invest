import copy,json,sqlite3,tempfile
from pathlib import Path
from datetime import datetime
from unittest import TestCase
from unittest.mock import patch
from modules.overnight import data,minute_bridge as bridge,collect_one

class MinuteBridgeTests(TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.recent=self.root/'recent';self.day='2026-12-02'
        self.now=datetime(2026,12,2,20,0,tzinfo=bridge.CN)
        with sqlite3.connect(self.root/'manifest.sqlite') as m:
            m.execute('CREATE TABLE calendar(date TEXT,is_trading_day INT)');m.execute('INSERT INTO calendar VALUES (?,1)',(self.day,))
        self.conn=sqlite3.connect(':memory:');self.addCleanup(self.conn.close);data.init_db(self.conn)
        self.conn.execute('INSERT INTO sessions VALUES (?,1,0,0)',(self.day,));self.conn.commit()
        self.patch=patch.object(bridge.latest_universe,'load',return_value=({'available':True},[{'code':'sh.600000','ipo_date':'2000-01-01'}]));self.patch.start();self.addCleanup(self.patch.stop)
    def write(self,source='tencent',marks=None):
        marks=marks or ['09:30','09:31']
        bars=[dict(day=self.day,time=t,kind='opening_auction' if t=='09:30' else 'continuous',open=10,high=10,low=10,close=10,volume=100,amount=None if source=='tencent' else 1000) for t in marks]
        doc=dict(day=self.day,code='sh.600000',period=1,source=source,adjustment='raw',volume_unit='share',amount_unit='CNY',eligibility_verified=True,bars=bars)
        base=self.recent if source=='tencent' else self.recent/'providers'/source
        path=base/'bars'/self.day/'sh.600000.json';path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(doc));return path,doc
    def sync(self):return bridge.sync_recent(self.conn,self.recent,self.root,self.now)
    def test_partial_real_records_import_without_synthetic_amounts_or_flags(self):
        self.write();self.assertEqual(self.sync()['imported_rows'],2)
        self.assertEqual(self.conn.execute('SELECT amount FROM minute').fetchall(),[(None,),(None,)])
        self.assertEqual(self.conn.execute('SELECT * FROM sessions').fetchall(),[(self.day,1,0,0)])
        self.assertEqual(self.sync()['imported_rows'],0)
        self.assertEqual(bridge.coverage(self.conn,self.day)['rows'],2)
    def test_complete_amount_source_replaces_whole_day_and_does_not_promote_market(self):
        path,_=self.write();self.sync();self.write('eastmoney',collect_one.marks());self.sync()
        self.assertTrue(path.exists());self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM minute').fetchone()[0],240)
        self.assertEqual(self.conn.execute('SELECT source FROM minute_source').fetchone()[0],'eastmoney')
        self.assertEqual(bridge.coverage(self.conn,self.day)['amount_rows'],240)
        self.assertEqual(self.conn.execute('SELECT minute_complete FROM sessions').fetchone()[0],0)
        self.assertEqual(self.sync()['imported_rows'],0)
    def test_invalid_identity_or_missing_minute_is_not_fabricated(self):
        path,doc=self.write();doc['code']='sh.600001';path.write_text(json.dumps(doc))
        self.assertEqual(self.sync()['rejected_files'],1);self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM minute').fetchone()[0],0)
        self.write('eastmoney',['09:31','09:33']);self.sync()
        self.assertEqual(bridge.coverage(self.conn,self.day)['cutoff_complete_stock_days'],0)
    def test_authoritative_untracked_rows_are_never_overwritten(self):
        self.conn.execute('INSERT INTO minute VALUES (?,?,?,?,?,?,?,?,?)',(self.day,'600000','09:31',11,11,11,11,100,1100));self.conn.commit()
        self.write();self.assertEqual(self.sync()['skipped_unverified'],1)
        self.assertEqual(self.conn.execute('SELECT close FROM minute').fetchone()[0],11)
    def test_legacy_primary_archive_requires_current_membership_and_known_format(self):
        path,doc=self.write();doc.pop('eligibility_verified')
        doc.update(historical_tradability_verified=False,complete_for_original_strategy=False,
                   quote_at='2026-12-02T15:00:00+08:00',fetched_at='2026-12-02T15:10:00+08:00')
        path.write_text(json.dumps(doc));self.assertEqual(self.sync()['imported_rows'],2)
        with self.assertRaises(ValueError):bridge._assess(doc,'tencent','sh.600000',self.day)
        doc['eligibility_verified']=False
        with self.assertRaises(ValueError):bridge._assess(doc,'tencent','sh.600000',self.day,current_member=True)
    def test_inconsistent_zero_amount_is_rejected(self):
        path,doc=self.write('eastmoney');doc['bars'][0]['amount']=0;path.write_text(json.dumps(doc))
        self.assertEqual(self.sync()['rejected_files'],1)
    def test_provider_preference_fetches_real_amount_before_price_only_source(self):
        _,doc=self.write('eastmoney');calls=[]
        feed=dict(code='sh.600000',period=1,adjustment='raw',source='eastmoney',bars=doc['bars'],eligibility_verified=True,risk_excluded=False)
        def fetch(source,code):calls.append(source);return feed
        result=collect_one.fetch_with_fallback(self.recent,'sh.600000',self.now,{},fetch,prefer_amount=True)
        self.assertEqual(result['source'],'eastmoney');self.assertEqual(calls,['eastmoney'])

    def test_amount_preference_keeps_price_fallback_if_identity_cannot_be_verified(self):
        _,doc=self.write('eastmoney');calls=[]
        def fetch(source,code):
            calls.append(source)
            if source=='eastmoney':raise TimeoutError('offline')
            verified=source=='tencent'
            bars=copy.deepcopy(doc['bars'])
            if verified:
                for bar in bars:bar['amount']=None
            return dict(code=code,period=1,adjustment='raw',source=source,bars=bars,
                        eligibility_verified=verified,risk_excluded=False if verified else None)
        result=collect_one.fetch_with_fallback(self.recent,'sh.600000',self.now,{},fetch,prefer_amount=True)
        self.assertEqual(result['source'],'tencent');self.assertEqual(calls,['eastmoney','sina','tencent'])
