from datetime import datetime,timedelta
import copy
import json
from pathlib import Path
import tempfile
import unittest
import time
from modules.overnight import live_quotes as q


def _hung_provider(source,codes,connection):
    time.sleep(20)


def _completed_provider(source,codes,connection):
    connection.send((True,('bounded-result',1)))
    connection.close()


class LiveQuoteTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,11,20,14,30,5,tzinfo=q.CN)
        self.code='sh.600036'
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)

    def cycle(self,codes,now,*args,**kwargs):
        return q.cycle(codes,now,*args,clock=lambda:now,**kwargs)

    def row(self,source='tencent',price=44,age=2):
        return q.quote(self.code,'招商银行',price,self.now-timedelta(seconds=age),self.now,source)

    def test_three_source_parsers_preserve_vendor_timestamps_and_price_units(self):
        fields=['']*31;fields[1]='招商银行';fields[2]='600036';fields[3]='44.00';fields[30]='20261120143003'
        rows=q.parse_tencent('v_sh600036="'+'~'.join(fields)+'";',[self.code],self.now)
        self.assertEqual(rows[0]['price'],44)
        self.assertEqual(rows[0]['quote_at'],'2026-11-20T14:30:03+08:00')
        fields=['']*32;fields[0]='招商银行';fields[3]='44';fields[30]='2026-11-20';fields[31]='14:30:03'
        sina=q.parse_sina('var hq_str_sh600036="'+','.join(fields)+'";',[self.code],self.now)
        east=q.parse_eastmoney({'rc':0,'data':{'diff':[{'f2':44,'f12':'600036','f13':1,
             'f14':'招商银行','f124':int((self.now-timedelta(seconds=2)).timestamp())}]}},[self.code],self.now)
        self.assertEqual(east[0]['price'],44)
        self.assertEqual({r['source'] for r in [rows[0],sina[0],east[0]]},set(q.SOURCES))

    def test_wrong_market_missing_symbols_and_future_quotes_are_rejected(self):
        bad={'rc':0,'data':{'diff':[{'f2':44,'f12':'600036','f13':0,'f14':'招商银行','f124':int(self.now.timestamp())}]}}
        with self.assertRaises(ValueError):q.parse_eastmoney(bad,[self.code],self.now)
        with self.assertRaises(ValueError):q.parse_tencent('',[self.code],self.now)
        with self.assertRaises(ValueError):self.row(age=-5)
        with self.assertRaises(ValueError):self.row(price=float('nan'))

    def test_two_independent_fresh_sources_open_only_observation_gate(self):
        result=q.consensus(self.code,[self.row(),self.row('eastmoney',44.01)],self.now)
        self.assertTrue(result['usable_for_features'])
        self.assertEqual(result['status'],'ready')
        self.assertEqual(len(result['source_quotes']),2)
        self.assertNotIn('prediction',result)
        self.assertNotIn('price',result)

    def test_stale_duplicate_and_single_source_cannot_open_gate(self):
        for rows in [[self.row()],[self.row(),self.row(price=44.01)],
                     [self.row(),self.row('eastmoney',age=11)]]:
            self.assertFalse(q.consensus(self.code,rows,self.now)['usable_for_features'])
        stale=self.row('eastmoney');stale['received_at']=(self.now+timedelta(seconds=1)).isoformat()
        self.assertFalse(q.consensus(self.code,[self.row(),stale],self.now)['usable_for_features'])

    def test_disagreement_clock_span_and_risk_stop_gate(self):
        self.assertEqual(q.consensus(self.code,[self.row(),self.row('eastmoney',45)],self.now)['status'],'price_conflict')
        self.assertEqual(q.consensus(self.code,[self.row(age=0),self.row('eastmoney',age=8)],self.now)['status'],'unsynchronized')
        row=self.row('eastmoney');row['name']='另一公司'
        self.assertEqual(q.consensus(self.code,[self.row(),row],self.now)['status'],'identity_conflict')
        row=self.row('eastmoney');row['risk_excluded']=True
        self.assertEqual(q.consensus(self.code,[self.row(),row],self.now)['status'],'excluded')

    def test_third_fresh_conflict_is_not_outvoted_or_hidden(self):
        result=q.consensus(self.code,[self.row(),self.row('eastmoney'),self.row('sina',46)],self.now)
        self.assertEqual(result['status'],'price_conflict')
        result=q.consensus(self.code,[self.row(),self.row('eastmoney'),self.row('sina',46,age=20)],self.now)
        self.assertTrue(result['usable_for_features'])

    def test_source_backoff_does_not_stop_other_independent_sources(self):
        calls=[]
        def fetch(source,codes):
            calls.append(source)
            if source=='sina':raise TimeoutError('source timeout')
            return [self.row(source)],1.0
        first=self.cycle([self.code],self.now,fetcher=fetch)
        self.assertEqual(first['providers']['sina']['status'],'cooldown')
        second=self.cycle([self.code],self.now+timedelta(seconds=5),first,fetcher=fetch)
        self.assertEqual(calls.count('sina'),1)
        self.assertEqual(calls.count('tencent'),2)
        self.assertEqual(second['usable_stocks'],1)

    def test_cache_expiry_recomputes_gate_and_never_relabels_history_as_current(self):
        state=self.cycle([self.code],self.now,fetcher=lambda s,c:([self.row(s)],1))
        q.monitor.write_json(self.root/'status.json',state)
        self.assertEqual(q.read_status(self.root,self.now)['usable_stocks'],1)
        stale=q.read_status(self.root,self.now+timedelta(seconds=11))
        self.assertEqual(stale['usable_stocks'],0)
        self.assertEqual(stale['rows'][0]['status'],'stale_cache')
        closed=q.read_status(self.root,self.now+timedelta(days=2))
        self.assertEqual(closed['status'],'market_closed')
        self.assertEqual(closed['usable_stocks'],0)

    def test_weekend_does_not_request_sources(self):
        result=self.cycle([self.code],self.now+timedelta(days=2),fetcher=lambda *a:self.fail('weekend request'))
        self.assertEqual(result['status'],'market_closed')
        self.assertFalse(result['providers'])

    def test_healthy_backup_is_polled_faster_when_primary_is_down(self):
        calls=[]
        def fetch(source,codes):
            calls.append(source)
            if source=='tencent':raise TimeoutError('primary down')
            return [self.row(source)],1
        first=self.cycle([self.code],self.now,fetcher=fetch)
        second=self.cycle([self.code],self.now+timedelta(seconds=5),first,fetcher=fetch)
        self.assertEqual(calls.count('sina'),2)
        self.assertEqual(calls.count('tencent'),1)
        self.assertEqual(second['usable_stocks'],1)

    def test_worker_error_cache_is_not_presented_as_running(self):
        q.monitor.write_json(self.root/'status.json',{'at':self.now.isoformat(),
            'status':'data_unavailable','codes':[],'providers':{},'rows':[],'usable_stocks':0})
        result=q.read_status(self.root,self.now)
        self.assertEqual(result['status'],'data_unavailable')
        self.assertEqual(result['usable_stocks'],0)

    def test_hung_network_request_is_terminated_with_a_total_deadline(self):
        started=time.monotonic()
        with self.assertRaises(TimeoutError):q.bounded_request(_hung_provider,'tencent',[self.code],timeout=.2)
        self.assertLess(time.monotonic()-started,3)
        self.assertEqual(q.bounded_request(_completed_provider,'tencent',[self.code],timeout=3),('bounded-result',1))

    def test_partial_batch_does_not_discard_other_valid_stocks(self):
        stamp=int((self.now-timedelta(seconds=2)).timestamp())
        payload={'rc':0,'data':{'diff':[
            {'f2':44,'f12':'600036','f13':1,'f14':'招商银行','f124':stamp},
            {'f2':'-','f12':'000001','f13':0,'f14':'平安银行','f124':stamp}]}}
        rows=q.parse_eastmoney(payload,[self.code,'sz.000001'],self.now)
        self.assertEqual([r['code'] for r in rows],[self.code])
        state=self.cycle([self.code,'sz.000001'],self.now,fetcher=lambda source,codes:([self.row(source)],1))
        self.assertEqual(state['providers']['eastmoney']['status'],'partial')
        self.assertEqual(state['status'],'degraded')
        self.assertEqual(state['usable_stocks'],1)

    def test_explicit_completion_clock_supports_wrapped_fetcher(self):
        done=self.now+timedelta(seconds=2)
        def wrapped(source,codes):return [q.quote(self.code,'招商银行',44,done,done,source)],1
        state=q.cycle([self.code],self.now,fetcher=wrapped,clock=lambda:done)
        self.assertEqual(state['usable_stocks'],1)
        rows=[self.row(),self.row('eastmoney')];rows[0]['name']='万科Ａ';rows[1]['name']='万科A'
        self.assertTrue(q.consensus(self.code,rows,self.now)['usable_for_features'])

    def test_snapshot_logging_deduplicates_public_observations(self):
        state=self.cycle([self.code],self.now,fetcher=lambda s,c:([self.row(s)],1));seen={}
        q.append_observations(self.root,state,seen);q.append_observations(self.root,state,seen)
        path=self.root/'snapshots/2026-11-20.ndjson'
        self.assertEqual(len(path.read_text().splitlines()),3)
        self.assertNotIn('volume',json.loads(path.read_text().splitlines()[0]))


if __name__=='__main__':unittest.main()
