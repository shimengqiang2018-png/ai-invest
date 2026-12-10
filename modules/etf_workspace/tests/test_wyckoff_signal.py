import copy
from datetime import datetime,timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.intraday_t_monitor as m
import modules.etf_workspace.wyckoff_signal as w


class WyckoffTests(unittest.TestCase):
    def setUp(self):
        self.start=datetime(2026,11,12,9,35,tzinfo=m.CN)
        self.now=self.start+timedelta(minutes=35,seconds=20)
        self.cfg={**m.load_config(m.DEFAULT_CONFIG),'wyckoff_policy':w.VERSION,
                  'wyckoff_new_structures':'shadow','signal_engine_policy':'common-closed-v1',
                  'execution_quality_gate':True,'take_profit':3.72}

    def bars(self,rows):
        return [m.Bar(self.start+timedelta(minutes=5*i),*r) for i,r in enumerate(rows)]

    def long_bars(self):
        return self.bars([(p+.003,p-.003,p,100) for p in [3.60,3.61,3.62,3.63]]+
                         [(3.664,3.629,3.660,300),(3.655,3.642,3.650,100),
                          (3.655,3.644,3.651,80),(3.672,3.651,3.670,180)])

    def short_bars(self):
        return self.bars([(p+.003,p-.003,p,100) for p in [3.80,3.79,3.78,3.77]]+
                         [(3.771,3.727,3.730,300),(3.750,3.737,3.745,100),
                          (3.748,3.735,3.740,80),(3.739,3.713,3.715,180)])

    def feeds(self,bars):
        ends=[b.end for b in bars]
        refs={k:m.Feed([m.Bar(t,101+i+.1,101+i-.1,101+i,100) for i,t in enumerate(ends)],108,self.now,source='tencent') for k in self.cfg['weights']}
        return {'etf':m.Feed(bars,3.67,self.now,3.69,3.69,bid=3.669,ask=3.670,source='tencent'),**refs}

    def test_joc_retest_has_prior_level_and_known_times(self):
        result=w.analyze(self.long_bars(),self.now)
        c=next(c for c in result['candidates'] if c['kind']=='JOC_RETEST')
        self.assertLess(c['level_known_at'],c['warning_at'])
        self.assertLess(c['warning_at'],c['test_at'])
        self.assertLess(c['test_at'],c['confirmed_at'])
        self.assertFalse(c['actionable']);self.assertFalse(c['scene_proposal']['changes_live_plan'])

    def test_sow_accepts_materially_lower_rebound_peak(self):
        bars=self.short_bars()
        self.assertFalse(m.top_failed(bars))
        self.assertIn('SOW_LPSY',[c['kind'] for c in w.analyze(bars,self.now)['candidates']])

    def test_multi_bar_supply_wave_does_not_require_one_large_candle(self):
        rows=[(p+.01,p-.01,p,100) for p in [3.80,3.795,3.790,3.785]]+[
            (3.790,3.772,3.775,150),(3.782,3.762,3.765,150),(3.772,3.752,3.755,150),
            (3.769,3.757,3.766,60),(3.768,3.758,3.765,50),(3.759,3.743,3.745,130)]
        now=self.now+timedelta(minutes=10)
        cs=w.analyze(self.bars(rows),now)['candidates']
        c=next(c for c in cs if c['kind']=='SOW_LPSY')
        self.assertGreater(c['impulse_wave']['duration_minutes'],5)
        self.assertIn(c['impulse_wave']['volume'],(300,450))

    def test_spring_requires_prior_support_and_quiet_test(self):
        bars=self.bars([(p+.003,p-.003,p,100) for p in [3.60,3.605,3.610,3.615]]+
                       [(3.610,3.595,3.602,300),(3.607,3.598,3.603,90),
                        (3.608,3.599,3.604,80),(3.622,3.605,3.620,150)])
        self.assertIn('SPRING_TEST',[c['kind'] for c in w.analyze(bars,self.now)['candidates']])
        bars[5]=m.replace(bars[5],volume=600)
        bars[6]=m.replace(bars[6],volume=600)
        self.assertNotIn('SPRING_TEST',[c['kind'] for c in w.analyze(bars,self.now)['candidates']])

    def test_future_unclosed_data_and_later_day_do_not_change_prefix(self):
        bars=self.long_bars();expected=w.analyze(bars,self.now)
        future=m.replace(bars[-1],end=self.now+timedelta(minutes=5),close=9,high=10)
        self.assertEqual(w.analyze(bars+[future],self.now),expected)
        self.assertFalse(w.analyze(bars[:-1],self.now-timedelta(minutes=5))['candidates'])

    def test_gap_zero_volume_bad_open_lunch_and_staleness(self):
        original=self.long_bars()
        for changed in [m.replace(original[4],end=original[4].end-timedelta(minutes=1)),
                        m.replace(original[4],volume=0),m.replace(original[4],open=9)]:
            bars=original[:];bars[4]=changed
            self.assertEqual(w.analyze(bars,self.now)['background'],'unknown')
        afternoon=[m.replace(b,end=b.end+timedelta(hours=3,minutes=30)) for b in original[-3:]]
        self.assertFalse(w.analyze(original+afternoon,self.now+timedelta(hours=3,minutes=30))['candidates'])
        self.assertEqual(w.analyze(original,self.now+timedelta(minutes=8))['status'],'stale_bars')

    def test_thin_breakout_rejected_but_moderate_low_volume_allowed(self):
        b=self.long_bars();b[-1]=m.replace(b[-1],volume=1)
        self.assertFalse(w.analyze(b,self.now)['entry_allowed']['long'])
        self.assertFalse(w.analyze(b,self.now)['candidates'])
        b[-1]=m.replace(b[-1],volume=80)
        self.assertTrue(w.analyze(b,self.now)['entry_allowed']['long'])

    def test_prior_background_distinguishes_same_w(self):
        tail=[(3.665,3.660,3.661,100),(3.672,3.662,3.670,100),
              (3.670,3.663,3.666,50),(3.675,3.665,3.674,100)]
        for prefix,expected in [([3.60,3.62,3.64,3.65],True),([3.82,3.79,3.76,3.72],False)]:
            b=self.bars([(p+.003,p-.003,p,300) for p in prefix]+tail)
            self.assertTrue(m.bottom_confirmed(b))
            self.assertEqual(w.analyze(b,self.now)['entry_allowed']['long'],expected)

    def test_shadow_does_not_emit_new_structure_or_change_plan(self):
        feeds=self.feeds(self.long_bars());cfg=copy.deepcopy(self.cfg)
        self.assertFalse(m.bottom_confirmed(feeds['etf'].bars))
        result=m.assess(feeds,{'position':None},cfg,self.now)
        self.assertTrue(result['wyckoff']['candidates'])
        self.assertFalse(any(e['kind']=='BUY_T' for e in result['events']))
        self.assertEqual(cfg,self.cfg)
        self.assertIn('rollout_active',result['wyckoff']['candidates'][0]['blocked_by'])

    def test_active_structure_still_requires_price_permissions_cost_and_reference(self):
        feeds=self.feeds(self.long_bars());cfg={**self.cfg,'wyckoff_new_structures':'active'}
        result=m.assess(feeds,{'position':None},cfg,self.now)
        self.assertTrue(any(e['kind']=='BUY_T' for e in result['events']))
        for key,value in [('allowed_entry_sides',['short']),('entry_enabled',False),('buy_zone',[3.60,3.61]),('take_profit',3.671)]:
            result=m.assess(feeds,{'position':None},{**cfg,key:value},self.now)
            self.assertFalse(any(e['kind']=='BUY_T' for e in result['events']))
        feeds['chinext'].quote_at-=timedelta(minutes=10)
        self.assertFalse(any(e['kind']=='BUY_T' for e in m.assess(feeds,{'position':None},cfg,self.now)['events']))

    def test_structural_exit_independent_of_missing_references_after_entry(self):
        bars=self.long_bars();bars[-1]=m.replace(bars[-1],high=3.65,low=3.62,close=3.622,volume=1000)
        feeds=self.feeds(bars);feeds['etf'].price=3.63
        pos={'side':'long','quantity':500,'anchor_low':3.64,'entry_at':(self.now-timedelta(minutes=15)).isoformat()}
        cfg={**self.cfg,'stop_loss':3.60}
        report=m.assess({'etf':feeds['etf']},{'position':pos},cfg,self.now)
        self.assertIn('LONG_EARLY_EXIT',[e['kind'] for e in report['events']])
        self.assertEqual(report['position_evidence']['state'],'invalidated')
        # No retrospective structural exit on bars known before the real entry.
        pos['entry_at']=self.now.isoformat()
        self.assertNotIn('LONG_EARLY_EXIT',[e['kind'] for e in m.assess(feeds,{'position':pos},cfg,self.now)['events']])

    def test_small_quote_dip_or_low_volume_is_not_structural_exit(self):
        bars=self.long_bars();analysis=w.analyze(bars,self.now)
        p={'side':'long','anchor_low':3.675,'entry_at':(self.now-timedelta(minutes=15)).isoformat()}
        self.assertFalse(w.position_evidence(analysis,bars,p,self.now)['exit_confirmed'])

    def test_live_recovery_cancels_structural_exit_but_hard_stop_remains(self):
        bars=self.long_bars();bars[-1]=m.replace(bars[-1],high=3.65,low=3.62,close=3.622,volume=1000)
        feeds=self.feeds(bars);feeds['etf'].price=3.65
        pos={'side':'long','quantity':500,'anchor_low':3.64,'entry_at':(self.now-timedelta(minutes=15)).isoformat()}
        cfg={**self.cfg,'stop_loss':3.60}
        report=m.assess(feeds,{'position':pos},cfg,self.now)
        self.assertEqual(report['position_evidence']['state'],'recovery_observe')
        self.assertNotIn('LONG_EARLY_EXIT',[e['kind'] for e in report['events']])
        feeds['etf'].price=3.59
        self.assertIn('LONG_STOP',[e['kind'] for e in m.assess({'etf':feeds['etf']},{'position':pos},cfg,self.now)['events']])

    def test_maintenance_does_not_rewrite_closed_day_or_open_position(self):
        from modules.etf_workspace.trading_workspace import PlanStore
        from modules.etf_workspace.daily_plan_generator import upgrade_signal_engine
        with tempfile.TemporaryDirectory() as tmp:
            store=PlanStore(tmp,m.DEFAULT_CONFIG);before=store.all()
            self.assertEqual(upgrade_signal_engine(store,self.now.replace(hour=16)),[])
            self.assertEqual(store.all(),before)
            m.save_state(store.context(before[0]),{'position':{'side':'long','quantity':100,'entry':3.67,'entry_fee':'0.2','day':'2026-11-12'},'history':[],'notified':{},'completed':{}})
            self.assertEqual(upgrade_signal_engine(store,self.now),[])
            self.assertEqual(store.all(),before)

    def test_offline_replay_preserves_original_rows(self):
        from modules.etf_workspace.wyckoff_replay import replay_rows
        feeds=self.feeds(self.long_bars())
        row={'at':self.now.isoformat(),'config':self.cfg,'report':{'status':'watching','events':[]},'feeds':{
            k:{'price':f.price,'quote_at':f.quote_at.isoformat(),'open':f.open,'previous':f.previous,'source':f.source,
               'bid':f.bid,'ask':f.ask,'bars':[{'at':b.end.isoformat(),'high':b.high,'low':b.low,'close':b.close,'volume':b.volume} for b in f.bars]} for k,f in feeds.items()}}
        original=copy.deepcopy(row);result=replay_rows([row])
        self.assertEqual(row,original);self.assertEqual(result['replayed'],1)
        self.assertEqual(result['shadow']['unique_candidates'],1)

    def test_replay_keeps_recorded_portfolio_veto(self):
        from modules.etf_workspace.wyckoff_replay import replay_rows
        bars=self.bars([(p+.003,p-.003,p,100) for p in [3.60,3.62,3.64,3.65]]+[
            (3.665,3.660,3.661,100),(3.672,3.662,3.670,100),
            (3.670,3.663,3.666,50),(3.675,3.665,3.674,100)])
        feeds=self.feeds(bars);feeds['etf'].price=3.674;feeds['etf'].bid=3.673;feeds['etf'].ask=3.674
        row={'at':self.now.isoformat(),'config':self.cfg,'report':{'status':'watching','events':[]},'feeds':{
            k:{'price':f.price,'quote_at':f.quote_at.isoformat(),'open':f.open,'previous':f.previous,'source':f.source,
               'bid':f.bid,'ask':f.ask,'bars':[{'at':b.end.isoformat(),'high':b.high,'low':b.low,'close':b.close,'volume':b.volume} for b in f.bars]} for k,f in feeds.items()}}
        self.assertEqual(replay_rows([row])['v6_event_poll_counts'],{'BUY_T':1})
        row['report']['portfolio_risk']={'allowed':False,'allowed_sides':[],'reason':'组合预算不可用'}
        self.assertEqual(replay_rows([row])['v6_event_poll_counts'],{})

    def test_summary_deduplicates_candidates_without_claiming_wins(self):
        evidence=w.analyze(self.long_bars(),self.now)
        row={'at':self.now.isoformat(),'report':{'wyckoff':evidence}}
        r=w.shadow_summary([row,row]);self.assertEqual(r['unique_candidates'],1)
        self.assertIsNone(r['win_rate']);json.dumps(r,allow_nan=False)

    def test_database_facade_retains_full_wyckoff_evidence(self):
        from modules.etf_workspace.trading_workspace import PlanStore
        from modules.etf_workspace.trading_audit import archive_evaluation
        with tempfile.TemporaryDirectory() as tmp:
            store=PlanStore(Path(tmp),m.DEFAULT_CONFIG);plan=store.all()[0]
            feeds=self.feeds(self.long_bars());report=m.assess(feeds,{},self.cfg,self.now)
            archive_evaluation(store.context(plan),self.cfg,report,feeds,{},self.now)
            rows=m.storage.read_journal(store.context(plan)/'evaluations'/f'{self.now.date()}.jsonl')
            self.assertEqual(rows[-1]['report']['wyckoff'],report['wyckoff'])
            self.assertIn('own_long_context',rows[-1]['report']['checks'])
            before=store.db.status()['counts']['signals']
            self.assertGreaterEqual(before,len(report['wyckoff']['candidates']))
            archive_evaluation(store.context(plan),self.cfg,report,feeds,{},self.now)
            self.assertEqual(store.db.status()['counts']['signals'],before)


if __name__=='__main__':unittest.main()
