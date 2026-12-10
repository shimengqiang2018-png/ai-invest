import copy
from datetime import datetime,timedelta
from decimal import Decimal
from pathlib import Path
import sys,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.intraday_t_monitor as m
from modules.etf_workspace.signal_research import performance, forward_signal_scores, rolling_performance
import modules.etf_workspace.tests.test_intraday_t_monitor as fixtures

class QualityTests(unittest.TestCase):
    def setUp(self):
        base=fixtures.MonitorTests();base.setUp();self.base=base;self.cfg={**base.cfg,'execution_quality_gate':True,'rule_version':'wm-v2-cost-quote','take_profit':3.72};self.now=base.now
    def test_optional_quote_fields_do_not_break_index_feeds(self):
        q=['']*60;q[3]='3.69';q[6]='100';q[9]='0';q[19]='0'
        result=m.tencent_quote_metadata(q);self.assertIsNone(result['vwap']);self.assertIsNone(result['bid'])
        q[57]='3.69';q[33]='3.70';q[34]='3.68';q[9]='3.689';q[19]='3.69'
        result=m.tencent_quote_metadata(q);self.assertAlmostEqual(result['vwap'],3.69);self.assertEqual(result['ask'],3.69)

    def test_live_bid_ask_cost_gate_accepts_only_affordable_edge(self):
        f=self.base.snapshot();f['etf'].bid=3.673;f['etf'].ask=3.674
        r=m.assess(f,self.base.state,self.cfg,self.now);self.assertTrue(any(e['kind']=='BUY_T' for e in r['events']));self.assertTrue(r['execution_quality']['passed'])
        cfg={**self.cfg,'take_profit':3.68};r=m.assess(f,self.base.state,cfg,self.now)
        self.assertFalse(any(e['kind']=='BUY_T' for e in r['events']));self.assertEqual(r['status'],'entry_quality_rejected')
    def test_spread_and_missing_orderbook_rejected_not_invented(self):
        f=self.base.snapshot();r=m.assess(f,self.base.state,self.cfg,self.now);self.assertFalse(r['events']);self.assertIn('买一卖一',r['execution_quality']['reason'])
        f['etf'].bid=3.671;f['etf'].ask=3.675;r=m.assess(f,self.base.state,self.cfg,self.now);self.assertFalse(r['events'])
    def test_live_reference_breakdown_vetoes_stale_positive_bar_score(self):
        f=self.base.snapshot();f['etf'].bid=3.673;f['etf'].ask=3.674;f['chinext'].price=90
        r=m.assess(f,self.base.state,self.cfg,self.now);self.assertEqual(r['score'],100);self.assertTrue(r['live_primary_veto']['long']);self.assertFalse(r['events'])
    def test_short_risk_line_works_when_all_references_missing(self):
        state={'position':{'side':'short','quantity':500,'entry':3.705}}
        f={'etf':m.Feed([],3.74,self.now)};r=m.assess(f,state,self.cfg,self.now)
        self.assertIn('SHORT_FAILURE',[e['kind'] for e in r['events']])
    def test_asset_specific_primary_and_inverse_contributions(self):
        cfg=copy.deepcopy(self.base.cfg)
        cfg.update(primary_reference='securities',reference_ids={'securities':'securities_index','banks':'banking','technology':'kc50'},
                   weights={'securities':60,'banks':20,'technology':20},reference_signs={'banks':-1,'technology':-1})
        m.validate_config(cfg)
        feeds=self.base.snapshot()
        other={'etf':feeds['etf'],'securities':self.base.reference(1),'banks':self.base.reference(-1),'technology':self.base.reference(-1)}
        result=m.assess(other,self.base.state,cfg,self.now)
        self.assertEqual(result['score'],100)
        self.assertEqual(result['directions']['banks'],-1);self.assertEqual(result['reference_contributions']['banks'],20)
        self.assertTrue(any(e['kind']=='BUY_T' for e in result['events']))
        other['banks']=self.base.reference(1);other['technology']=self.base.reference(1)
        result=m.assess(other,self.base.state,cfg,self.now)
        self.assertEqual(result['score'],20);self.assertEqual(result['reference_contributions']['banks'],-20)
        self.assertFalse(any(e['kind']=='BUY_T' for e in result['events']))
        cfg['reference_signs']['securities']=-1
        with self.assertRaises(ValueError):m.validate_config(cfg)

    def test_two_references_work_without_korean_role_names(self):
        cfg={**copy.deepcopy(self.base.cfg),'primary_reference':'nasdaq','reference_ids':{'nasdaq':'nasdaq_futures','growth':'chinext'},
             'weights':{'nasdaq':80,'growth':20},'reference_signs':{}}
        m.validate_config(cfg)
        result=m.assess({'etf':self.base.snapshot()['etf'],'nasdaq':self.base.reference(),'growth':self.base.reference()},self.base.state,cfg,self.now)
        self.assertEqual(result['score'],100)
        self.assertTrue(any(e['kind']=='BUY_T' for e in result['events']))

    def test_unresolved_trades_visible_and_wilson_not_100_percent_certainty(self):
        trades=[{'net':'10','entry_notional':'1000'},{'net':None,'entry_notional':'1000'}]
        s=performance(trades);self.assertEqual(s['win_rate'],1);self.assertEqual(s['unresolved_rounds'],1);self.assertEqual(s['completion_rate'],.5);self.assertLess(s['win_rate_wilson95'][0],.5);self.assertEqual(s['conservative_hit_fraction'],.5)
        self.assertIsNone(performance([])['win_rate_wilson95'])
    def test_net_expectancy_and_drawdown_respect_losses(self):
        s=performance([{'net':x,'entry_notional':'1000'} for x in ('10','-15','-5','20')])
        self.assertEqual(s['net'],'10');self.assertEqual(s['max_realized_drawdown'],'20');self.assertEqual(s['profit_factor'],'1.5');self.assertEqual(s['win_rate'],.5)
    def rows(self):
        rows=[]
        for i in range(4):
            at=self.now+timedelta(minutes=i*5);price=3.67+i*.01
            rows.append({'at':at.isoformat(),'config':self.cfg,'report':{'events':[{'kind':'BUY_T','quantity':500}] if i<2 else [],'bar_ends':{'etf':'2026-11-12T10:00:00+08:00'}},
                         'feeds':{'etf':{'price':price,'quote_at':at.isoformat()}}})
        return rows
    def test_forward_metrics_deduplicate_and_never_fill_missing_future(self):
        r=forward_signal_scores(self.rows(),m.commission);self.assertEqual(r['unique_entry_signals'],1);self.assertEqual(r['horizons_minutes']['15']['evaluated'],1);self.assertEqual(r['horizons_minutes']['30']['missing'],1)
        first=forward_signal_scores(self.rows()[:1],m.commission);self.assertEqual(first['horizons_minutes']['15']['evaluated'],0)
    def test_open_real_trade_and_reduction_count_as_entries_not_wins(self):
        from modules.etf_workspace.daily_trade_review import actual_trades
        from datetime import date
        entry={'id':'entry','opened':True,'action':'sell','price':3.7,'quantity':500,'fee':'0.2','at':'2026-11-11T10:00:00+08:00'}
        future_close={'action':'buy','price':3.6,'quantity':500,'fee':'0.2','round_net':'49.6','at':'2026-11-12T10:00:00+08:00'}
        at_open=actual_trades([entry,future_close],date(2026,11,11));self.assertEqual(performance(at_open)['unresolved_rounds'],1);self.assertIsNone(performance(at_open)['win_rate'])
        reduced=actual_trades([entry,{'kept_reduction':500,'at':'2026-11-11T14:50:00+08:00'}],date(2026,11,11))
        self.assertEqual(performance(reduced)['converted_reductions'],1);self.assertEqual(performance(reduced)['completed_rounds'],0)
    def test_rolling_real_entry_deduplicates_later_close(self):
        from modules.etf_workspace.daily_trade_review import actual_trades
        from datetime import date
        history=[{'id':'entry','opened':True,'action':'buy','price':3.6,'quantity':500,'fee':'0.2','at':'2026-11-11T10:00:00+08:00'},
                 {'action':'sell','price':3.7,'quantity':500,'fee':'0.2','round_net':'49.6','at':'2026-11-12T10:00:00+08:00'}]
        def r(day):return {'date':day,'assets':[{'symbol':'sh513310','rule_version':'v2','actual':{'trades':actual_trades(history,date.fromisoformat(day))},'simulated':{'trades':[]}}]}
        result=rolling_performance([r('2026-11-11')],r('2026-11-12'))['groups'][0]['actual']
        self.assertEqual(result['total_entries'],1);self.assertEqual(result['completed_rounds'],1);self.assertEqual(result['unresolved_rounds'],0)

    def test_rolling_uses_entry_rule_version_after_intraday_upgrade(self):
        report={'date':'2026-11-12','assets':[{'symbol':'sh513310','rule_version':'v4','actual':{'trades':[]},
          'simulated':{'trades':[{'rule_version':'v3','entry_at':'2026-11-12T10:00:00+08:00','side':'long','quantity':100,'entry_price':1,'entry_notional':'100','net':'1'}]}}]}
        groups=rolling_performance([],report)['groups']
        self.assertEqual(groups[0]['rule_version'],'v3');self.assertEqual(groups[0]['simulated']['completed_rounds'],1)

    def test_rolling_stats_separate_symbols_and_rule_versions(self):
        def report(day,version):return {'date':day,'assets':[{'symbol':'sh513310','rule_version':version,'actual':{'trades':[{'net':'1','entry_notional':'100'}]},'simulated':{'trades':[]}}]}
        r=rolling_performance([report('2026-11-10','legacy-v1')],report('2026-11-11','wm-v2-cost-quote'));self.assertEqual(len(r['groups']),2)

if __name__=='__main__':unittest.main()
