import copy
from datetime import date,datetime,timedelta
import unittest
from unittest.mock import patch
import modules.etf_workspace.tests.test_daily_trading as daily
import modules.etf_workspace.tests.test_intraday_t_monitor as market

g= daily.gen
m=daily.m
p=g.entry_risk_policy

class RiskPolicyTests(unittest.TestCase):
    def setUp(self):
        self.f=daily.DailyTests();self.f.setUp()
    def tearDown(self):self.f.tearDown()
    def test_low_model_confidence_preserves_valid_direction_quantity_and_all_risk_notes(self):
        r=self.f.research();d=self.f.decisions(r);d['assets'][0].update(confidence='low',risks=['日线与周线分歧','溢价不确定'])
        plan=g.validate_decisions(d,r,date(2026,11,12),self.f.cfg,'id')[0]
        self.assertTrue(plan['config']['entry_enabled']);self.assertEqual(plan['config']['trade_quantity'],d['assets'][0]['quantity'])
        self.assertEqual(plan['config']['entry_risk_policy']['model_risk_notes'],d['assets'][0]['risks'])
        self.assertEqual(plan['analysis']['confidence'],'low');self.assertNotIn('模型置信度低',plan['analysis']['disabled_reasons'])
    def test_hard_blocks_remain_for_missing_news_weekly_data_profile_budget_and_observe(self):
        original=self.f.research();answer=self.f.decisions(original)
        for label in ('news','weekly','daily','profile','budget','observe','evidence'):
            r=copy.deepcopy(original);d=copy.deepcopy(answer);d['assets'][0]['confidence']='low'
            if label=='news':r['assets'][0]['news_complete']=False
            if label=='weekly':r['assets'][0]['wyckoff_evidence']['weekly'].update(background='unknown',allowed_entry_sides=[],quality='insufficient',cross_source_verified=False)
            if label=='daily':r['assets'][0]['wyckoff_evidence']['quality']='insufficient'
            if label=='profile':r['assets'][0]['profile']=None
            if label=='budget':r['budgets']['remaining_loss_budget']='0'
            if label=='observe':d['assets'][0].update(mode='observe',quantity=0);d['assets'][0]['wyckoff_analysis']['conditional_scenario_ids']=['OBSERVE']
            if label=='evidence':d['assets'][0]['evidence_ids']=[]
            with self.subTest(label=label):self.assertFalse(g.validate_decisions(d,r,date(2026,11,12),self.f.cfg,'id')[0]['config']['entry_enabled'])
    def market_case(self):
        fixture=market.MonitorTests();fixture.setUp();feeds=fixture.snapshot();cfg=copy.deepcopy(fixture.cfg)
        cfg.update(entry_enabled=True,allowed_entry_sides=['long'],signal_engine_policy='common-closed-v1',execution_quality_gate=True,
                   wyckoff_policy=m.wyckoff.VERSION,wyckoff_new_structures='shadow',take_profit=3.72,
                   weekly_direction={'background':'demand','allowed_entry_sides':['long'],'quality':'ready','as_of':'2026-11-06','source_cutoff':'2026-11-11','cross_source_verified':True})
        cfg['entry_risk_policy']=p.plan_policy({'wyckoff_evidence':{'background':'range','weekly':{'background':'demand'}},'valuation_snapshot':{'source':'single'}},{'confidence':'low','risks':['风险未消除']})
        b=feeds['etf'].bars;first=b[0].end
        prefix=[m.Bar(first-timedelta(minutes=5*(4-i)),value+.003,value-.003,value,300) for i,value in enumerate([3.60,3.62,3.64,3.65])]
        feeds['etf'].bars=prefix+b;feeds['etf'].bid=3.673;feeds['etf'].ask=3.674
        m.validate_config(cfg)
        return fixture,feeds,cfg
    def test_low_confidence_live_conditions_can_pass_only_after_portfolio_confirmation(self):
        f,feeds,cfg=self.market_case();r=m.assess(feeds,f.state,cfg,f.now)
        self.assertTrue(r['risk_confirmation']['sides']['long']['technical_ready'])
        self.assertFalse(r['risk_confirmation']['sides']['long']['entry_ready'])
        self.assertTrue(any(e['kind']=='BUY_T' for e in r['events']))
        p.confirm_portfolio(r,{'allowed':True,'allowed_sides':['long']})
        self.assertTrue(r['risk_confirmation']['sides']['long']['entry_ready'])
        self.assertTrue(next(e for e in r['events'] if e['kind']=='BUY_T')['risk_confirmation']['checks']['portfolio'])
        p.enforce_delivery(r,cfg);self.assertTrue(any(e['kind']=='BUY_T' for e in r['events']))
        tags=r['risk_confirmation']['sides']['long']['risk_tags']
        self.assertEqual(next(t for t in tags if t['code']=='premium_uncertainty')['state'],'observation_unresolved')
    def test_low_confidence_short_entry_requires_same_real_time_gates(self):
        f,feeds,cfg=self.market_case()
        highs=[3.695,3.700,3.706,3.710,3.705,3.700,3.704,3.715,3.710,3.706,3.700,3.699]
        rows=[(v+.025,v+.021,v+.023,100 if i<5 else 40) for i,v in enumerate(highs)]
        rows[-1]=(3.724,3.714,3.715,50)
        bars=f.bars(rows);first=bars[0].end
        prefix=[m.Bar(first-timedelta(minutes=5*(4-i)),v+.003,v-.003,v,300) for i,v in enumerate([3.82,3.80,3.78,3.76])]
        feeds['etf'].bars=prefix+bars;feeds['etf'].price=3.715;feeds['etf'].bid=3.715;feeds['etf'].ask=3.716
        for role in cfg['weights']:feeds[role]=f.reference(-1)
        cfg['allowed_entry_sides']=['short'];cfg['weekly_direction'].update(background='supply',allowed_entry_sides=['short'])
        cfg['sell_floor']=3.68
        r=m.assess(feeds,f.state,cfg,f.now);p.confirm_portfolio(r,{'allowed':True,'allowed_sides':['short']})
        self.assertTrue(r['risk_confirmation']['sides']['short']['entry_ready'])
        self.assertTrue(any(e['kind']=='SELL_T' for e in r['events']))
    def test_notification_boundary_rejects_pending_confirmation(self):
        f,feeds,cfg=self.market_case();r=m.assess(feeds,f.state,cfg,f.now)
        with patch.object(m,'notify') as notify,patch.object(m,'log_record'),patch('builtins.print'):
            m.process_report(r,f.state,cfg,self.f.root,f.now,'console',False)
        notify.assert_not_called()
    def test_pending_or_failed_portfolio_check_cannot_reach_notifications(self):
        f,feeds,cfg=self.market_case()
        for guard in (None,{'allowed':False,'allowed_sides':[]},{'allowed':True,'allowed_sides':['short']}):
            r=m.assess(feeds,f.state,cfg,f.now);p.confirm_portfolio(r,guard);p.enforce_delivery(r,cfg)
            self.assertFalse(any(e['kind']=='BUY_T' for e in r['events']))
        r=m.assess(feeds,f.state,cfg,f.now);p.enforce_delivery(r,cfg)
        self.assertFalse(any(e['kind']=='BUY_T' for e in r['events']))
    def test_each_live_gate_still_prevents_entry_with_low_confidence(self):
        for key in ('stale','missing','pattern','fee','own','weekly','effective','disabled'):
            f,feeds,cfg=self.market_case()
            if key=='stale':feeds['etf'].quote_at-=timedelta(minutes=5)
            if key=='missing':feeds.pop('chinext')
            if key=='pattern':feeds['etf'].bars[-2]=m.replace(feeds['etf'].bars[-2],low=3.64)
            if key=='fee':cfg['take_profit']=3.675
            if key=='own':feeds['etf'].bars[:4]=[m.replace(b,high=3.82-i*.02,low=3.81-i*.02,close=3.815-i*.02) for i,b in enumerate(feeds['etf'].bars[:4])]
            if key=='weekly':cfg['weekly_direction'].update(background='supply',allowed_entry_sides=['short'])
            if key=='effective':cfg['policy_effective_at']=(f.now+timedelta(seconds=30)).isoformat()
            if key=='disabled':cfg['entry_enabled']=False
            r=m.assess(feeds,f.state,cfg,f.now);p.confirm_portfolio(r,{'allowed':True,'allowed_sides':['long']})
            with self.subTest(key=key):self.assertFalse(any(e['kind']=='BUY_T' for e in r['events']))
    def test_exits_survive_missing_references_and_pending_entry_risk(self):
        f,feeds,cfg=self.market_case();feeds['etf'].price=3.63
        state={**f.state,'position':{'side':'long','quantity':500,'entry':3.67}}
        r=m.assess({'etf':feeds['etf']},state,cfg,f.now);p.confirm_portfolio(r,None);p.enforce_delivery(r,cfg)
        self.assertTrue(any(e['kind']=='LONG_STOP' for e in r['events']))
    def seed_upgrade(self):
        r=self.f.research();d=self.f.decisions(r);d['assets'][0]['confidence']='low'
        for n in r['news'].values():
            for item in n['items']:item.update(url='https://example.com/'+item['id'],at='2026-11-11T16:00:00+08:00')
        cfg=g.validate_decisions(d,r,date(2026,11,12),self.f.cfg,'frozen')[0]['config']
        cfg.pop('entry_risk_policy');cfg.update(entry_enabled=False,planned_quantity=0,trade_quantity=100,max_trade_quantity=100,allowed_entry_sides=[],rule_version='wm-v6-price-volume')
        record={'config':cfg,'analysis':{'chosen_candidate':r['assets'][0]['candidates'][0],'confidence':'low','mode':'both','disabled_reasons':['模型置信度低']}}
        plans=g.publish_batch(self.f.store,[record],g.fingerprint(r['account']),'frozen',datetime(2026,11,12,8,56,tzinfo=m.CN))
        report={'status':'complete','analysis_id':'frozen','plan_date':'2026-11-12','account':r['account'],'plans':plans,'model':{}}
        folder=self.f.store.runtime/'analysis/2026-11-12'
        for path,value in ((folder/'report.json',report),(folder/'runs/frozen-research.json',r),(folder/'runs/frozen-model.json',{'decision':d})):g.atomic_json(path,value)
        return r,plans
    def test_forward_upgrade_is_versioned_uses_frozen_inputs_and_preserves_prices_and_original_confidence(self):
        r,old=self.seed_upgrade();now=datetime(2026,11,12,10,tzinfo=m.CN);before=copy.deepcopy(self.f.store._read())
        preview=g.upgrade_confidence_policy(self.f.store,now.date(),now,dry_run=True)
        self.assertEqual(preview['status'],'preview');self.assertEqual(before,self.f.store._read())
        result=g.upgrade_confidence_policy(self.f.store,now.date(),now);new=next(p for p in self.f.store.all() if p['analysis_id']=='frozen')
        self.assertEqual(result['status'],'upgraded');self.assertTrue(new['config']['entry_enabled'])
        self.assertEqual(new['revision'],old[0]['revision']+1);self.assertEqual(new['analysis']['confidence'],'low')
        self.assertEqual(new['config']['buy_zone'],old[0]['config']['buy_zone']);self.assertEqual(new['config']['policy_effective_at'],now.isoformat())
        self.assertEqual(new['previous_versions'][-1]['config'],old[0]['config'])
        self.assertEqual(g.upgrade_confidence_policy(self.f.store,now.date(),now)['status'],'unchanged')
    def test_upgrade_rejects_changed_account_and_open_positions(self):
        _,old=self.seed_upgrade();now=datetime(2026,11,12,10,tzinfo=m.CN);before=copy.deepcopy(self.f.store._read())
        with patch.object(g,'account_view',return_value={'revision':999}):
            with self.assertRaises(ValueError):g.upgrade_confidence_policy(self.f.store,now.date(),now)
        with patch.object(g.monitor,'load_state',return_value={'position':{'side':'long'}}):
            with self.assertRaises(ValueError):g.upgrade_confidence_policy(self.f.store,now.date(),now)
        self.assertEqual(before,self.f.store._read())
    def test_review_keeps_risk_checks_separate_from_win_rate(self):
        f,feeds,cfg=self.market_case();r=m.assess(feeds,f.state,cfg,f.now);p.confirm_portfolio(r,{'allowed':True,'allowed_sides':['long']})
        summary=p.review_summary([{'report':r}]);self.assertEqual(summary['ready_samples'].get('long'),1);self.assertNotIn('win_rate',summary)

if __name__=='__main__':unittest.main()
