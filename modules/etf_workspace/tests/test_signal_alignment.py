import copy
import json
from datetime import datetime,timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.intraday_t_monitor as m
from modules.etf_workspace.signal_diagnostics import gate_summary


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.cfg={**m.load_config(m.DEFAULT_CONFIG),'signal_engine_policy':'common-closed-v1'}
        self.now=datetime(2026,11,12,10,0,20,tzinfo=m.CN)
        self.state={'position':None,'completed':{}}

    def feed(self,ends,prices=None,source='tencent'):
        prices=prices or list(range(100,100+len(ends)))
        return m.Feed([m.Bar(t,p+.1,p-.1,p,100) for t,p in zip(ends,prices)],prices[-1],self.now,3.69,3.69,source=source)

    def feeds(self):
        ends=[self.now.replace(second=0)-timedelta(minutes=5*i) for i in reversed(range(5))]
        feeds={k:self.feed(ends,source='naver' if k in ('hynix','samsung') else 'tencent') for k in ['etf',*self.cfg['weights']]}
        feeds['etf'].price=3.67
        return feeds

    def test_common_observed_window_handles_one_bucket_lag_without_mutation(self):
        feeds=self.feeds();feeds['hynix'].bars=feeds['hynix'].bars[:-1]
        original=copy.deepcopy(feeds)
        result,health,end=m.aligned_feeds(feeds,self.now,self.cfg)
        self.assertEqual(end,self.now.replace(minute=55,hour=9,second=0))
        self.assertTrue(all(x['code']=='ready' for x in health.values()))
        self.assertEqual({f.bars[-1].end for f in result.values()},{end})
        self.assertEqual(feeds,original)

    def test_stale_common_window_is_rejected(self):
        feeds=self.feeds();feeds['hynix'].bars=feeds['hynix'].bars[:-2]
        _,health,end=m.aligned_feeds(feeds,self.now,self.cfg)
        self.assertIsNone(end)
        self.assertEqual(health['hynix']['code'],'insufficient_bars')
        self.assertFalse(any(e['kind'] in ('BUY_T','SELL_T') for e in m.assess(feeds,self.state,self.cfg,self.now)['events']))

    def test_quote_staleness_never_fixed_by_alignment(self):
        feeds=self.feeds();feeds['hynix'].quote_at-=timedelta(seconds=121)
        report=m.assess(feeds,self.state,self.cfg,self.now)
        self.assertIsNone(report['score'])
        self.assertEqual(report['reference_health']['hynix']['code'],'quote_stale')
        self.assertIn('SK海力士',report['entry_rejection'])

    def test_future_unclosed_bar_is_never_used(self):
        feeds=self.feeds()
        for f in feeds.values():f.bars.append(m.Bar(self.now+timedelta(minutes=5),200,199,200,100))
        _,_,end=m.aligned_feeds(feeds,self.now,self.cfg)
        self.assertEqual(end,self.now.replace(second=0))

    def test_only_cn_reference_ma_bridges_lunch(self):
        self.now=self.now.replace(hour=13,minute=5)
        ends=[self.now.replace(hour=11,minute=n,second=0) for n in (20,25,30)]+[self.now.replace(second=0)]
        feed=self.feed(ends)
        self.assertEqual(m.direction(feed,self.now,self.cfg,lunch=True),1)
        self.assertIsNone(m.direction(feed,self.now,self.cfg))
        self.assertFalse(m.bottom_confirmed(feed.bars))
        feed.bars[1]=m.replace(feed.bars[1],end=ends[1]-timedelta(minutes=1))
        self.assertIsNone(m.direction(feed,self.now,self.cfg,lunch=True))

    def test_first_post_lunch_bar_wait_is_normal_not_fault(self):
        feeds=self.feeds();self.now=self.now.replace(hour=13,minute=2)
        for f in feeds.values():
            f.quote_at=self.now
            f.bars=[m.replace(b,end=b.end+timedelta(minutes=90)) for b in f.bars]
        report=m.assess(feeds,self.state,self.cfg,self.now)
        # Korean market is continuous, so stale Korean bars remain a real fault.
        self.assertEqual(report['reference_health']['chinext']['code'],'lunch_warmup')
        self.assertEqual(report['reference_health']['hynix']['code'],'bar_stale')
        for k in ('hynix','samsung'):
            feeds[k].bars=[m.replace(b,end=self.now.replace(second=0,minute=0)-timedelta(minutes=5*i)) for i,b in zip(reversed(range(5)),feeds[k].bars)]
        report=m.assess(feeds,self.state,self.cfg,self.now)
        self.assertEqual(report['status'],'reference_warmup')
        self.assertEqual(report['events'],[])

    def test_hard_stop_works_with_missing_reference(self):
        feeds=self.feeds();del feeds['hynix'];feeds['etf'].price=3.6
        report=m.assess(feeds,{'position':{'side':'long','quantity':500}},self.cfg,self.now)
        self.assertIn('LONG_STOP',[e['kind'] for e in report['events']])

    def test_sell_zone_range_crossing_and_direction_block_are_distinct(self):
        feeds=self.feeds()
        for k,f in feeds.items():
            f.bars=[m.replace(b,close=105-i,high=106-i,low=104-i) for i,b in enumerate(f.bars)]
            f.price=f.bars[-1].close
        etf=feeds['etf'];etf.price=3.71
        etf.bars=[m.replace(b,high=3.74,low=3.69,close=3.70) for b in etf.bars]
        cfg={**self.cfg,'allowed_entry_sides':['long']}
        with patch.object(m,'top_failed',return_value=True):
            r=m.assess(feeds,self.state,cfg,self.now)
            self.assertEqual(r['blocked_candidates'][0]['side'],'short')
            self.assertFalse(r['blocked_candidates'][0]['actionable'])
            self.assertNotIn('SELL_T',[e['kind'] for e in r['events']])
            r=m.assess(feeds,self.state,{**cfg,'allowed_entry_sides':['short']},self.now)
            self.assertIn('SELL_T',[e['kind'] for e in r['events']])

    def test_zero_open_during_halt_does_not_discard_quote(self):
        q=['0']*83;q[3]='1.657';q[4]='1.657';q[30]='20261112100000'
        with patch.object(m,'get_json',return_value={'data':{'sz159941':{'qt':{'sz159941':q},'m5':[]}}}):
            feed=m.fetch_tencent('sz159941',self.now)
        self.assertIsNone(feed.open)
        self.assertEqual(feed.price,1.657)
        self.assertEqual(feed.bars,[])

    def test_gate_summary_does_not_infer_joint_signal_or_win_rate(self):
        r={'config':{'allowed_entry_sides':['long']},'report':{'price':3.7,'checks':{'buy_price_zone':False,'m_top_failed':True}}}
        result=gate_summary([r])
        self.assertEqual(result['condition_pass_counts'],{'m_top_failed':1})
        self.assertEqual(result['observed_price_range'],[3.7,3.7])
        self.assertNotIn('win_rate',result)

    def test_real_1353_snapshot_old_touch_rule_and_direction_both_mattered(self):
        from modules.etf_workspace.daily_trade_review import restore_feeds
        row=json.loads((Path(__file__).parent/'fixtures/signal_20261112_135313.json').read_text())
        now=datetime.fromisoformat(row['at']);feeds=restore_feeds(row);cfg=row['config']
        old=m.assess(feeds,self.state,{**cfg,'allowed_entry_sides':['long','short']},now)
        self.assertFalse(any(e['kind']=='SELL_T' for e in old['events']))
        cfg={**cfg,'signal_engine_policy':'common-closed-v1'}
        new=m.assess(feeds,self.state,cfg,now)
        self.assertEqual(new['status'],'entry_direction_blocked')
        self.assertEqual(new['score'],-80)
        self.assertTrue(new['entry_checks']['short']['checks']['execution_quality'])
        self.assertEqual(new['blocked_candidates'][0]['quantity'],0)
        both=m.assess(feeds,self.state,{**cfg,'allowed_entry_sides':['long','short']},now)
        self.assertEqual([e['kind'] for e in both['events']],['SELL_T'])

    def test_missing_and_declared_delay_never_produce_entry(self):
        for mode in ('missing','delay'):
            feeds=self.feeds()
            if mode=='missing':del feeds['samsung']
            else:feeds['samsung'].delay_seconds=900
            r=m.assess(feeds,self.state,self.cfg,self.now)
            self.assertIsNone(r['score'])
            self.assertFalse(any(e['kind'] in ('BUY_T','SELL_T') for e in r['events']))

    def test_engine_migration_is_versioned_idempotent_and_preserves_prices_sides(self):
        from modules.etf_workspace.daily_plan_generator import upgrade_signal_engine
        from modules.etf_workspace.trading_workspace import PlanStore
        with tempfile.TemporaryDirectory() as tmp:
            store=PlanStore(tmp,m.DEFAULT_CONFIG);before=copy.deepcopy(store.all()[0])
            ids=upgrade_signal_engine(store,self.now)
            after=store.all()[0]
            self.assertEqual(ids,[before['id']])
            self.assertEqual(after['revision'],before['revision']+1)
            self.assertEqual(after['previous_versions'][-1]['config'],before['config'])
            for key in before['config']:self.assertEqual(after['config'][key],before['config'][key])
            self.assertEqual(after['config']['signal_engine_policy'],'common-closed-v1')
            self.assertEqual(upgrade_signal_engine(store,self.now),[])


if __name__=='__main__':unittest.main()
