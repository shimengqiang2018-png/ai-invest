import copy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch
import modules.etf_workspace.tests.test_entry_risk_policy as fixture
import modules.etf_workspace.tests.test_daily_trading as daily
from modules.etf_workspace import entry_setup as setup
from modules.etf_workspace import trading_risk_budget as risk
m=fixture.m

class TradeLogicFixTests(unittest.TestCase):
    def setUp(self):
        self.helper=fixture.RiskPolicyTests();self.helper.setUp()
        self.base,self.feeds,self.cfg=self.helper.market_case()
        self.cfg.update(entry_setup_policy=setup.VERSION,exit_policy=setup.EXIT_VERSION,rule_version=setup.RULE_VERSION)
    def tearDown(self):self.helper.tearDown()
    def report(self):return m.assess(self.feeds,self.base.state,self.cfg,self.base.now)
    def test_narrow_touch_box_can_confirm_above_box(self):
        self.cfg['buy_zone']=[3.660,3.667]
        r=self.report();s=r['entry_setup']['long']
        self.assertTrue(s['zone_touched']);self.assertEqual(s['stage'],'confirmed')
        self.assertTrue(any(e['kind']=='BUY_T' for e in r['events']))
        self.assertGreater(self.feeds['etf'].price,self.cfg['buy_zone'][1])
    def test_live_retrace_below_neckline_and_chasing_rejected(self):
        for price,stage in ((3.668,'trigger_lost'),(3.680,'outside_confirmation_range')):
            self.feeds['etf'].price=price;self.feeds['etf'].bid=price-.001;self.feeds['etf'].ask=price
            r=self.report();self.assertEqual(r['entry_setup']['long']['stage'],stage)
            self.assertFalse(any(e['kind']=='BUY_T' for e in r['events']))
    def test_pattern_without_zone_touch_rejected(self):
        self.cfg['buy_zone']=[3.620,3.625]
        self.assertEqual(self.report()['entry_setup']['long']['stage'],'waiting_touch')
    def test_policy_requires_new_closed_confirmation(self):
        self.cfg['trade_logic_effective_at']=self.base.now.isoformat()
        self.assertEqual(self.report()['entry_setup']['long']['stage'],'waiting_new_bar')
    def test_existing_data_weekly_volume_fee_gates_are_preserved(self):
        for label in ('stale','missing','weekly','fee','own'):
            f,feeds,cfg=self.helper.market_case();cfg.update(entry_setup_policy=setup.VERSION,exit_policy=setup.EXIT_VERSION)
            if label=='stale':feeds['etf'].quote_at-=timedelta(minutes=5)
            if label=='missing':del feeds['hynix']
            if label=='weekly':cfg['weekly_direction']['allowed_entry_sides']=[]
            if label=='fee':cfg['minimum_commission']=100
            if label=='own':feeds['etf'].bars=[replace(b,volume=0) for b in feeds['etf'].bars]
            r=m.assess(feeds,f.state,cfg,f.now)
            self.assertFalse(any(e['kind']=='BUY_T' for e in r['events']),label)
    def test_short_structure_touch_confirm_and_neckline_retest(self):
        highs=[3.695,3.700,3.706,3.710,3.705,3.700,3.704,3.715,3.710,3.706,3.700,3.699]
        rows=[(v+.025,v+.021,v+.023,100 if i<5 else 40) for i,v in enumerate(highs)];rows[-1]=(3.724,3.714,3.715,50)
        bars=self.base.bars(rows);cfg=copy.deepcopy(self.cfg);cfg['sell_zone']=[3.733,3.745]
        good=setup.evaluate(bars,cfg,3.715,'short')
        self.assertTrue(good['zone_touched']);self.assertEqual(good['stage'],'confirmed')
        bad=setup.evaluate(bars,cfg,3.730,'short');self.assertEqual(bad['stage'],'trigger_lost')
        bars.append(replace(bars[-1],end=bars[-1].end+timedelta(minutes=5)))
        self.assertEqual(setup.evaluate(bars,cfg,3.715,'short')['stage'],'waiting_new_break')
    def test_upgrade_preserves_prices_gap_basis_and_fills_and_is_idempotent(self):
        from modules.etf_workspace.upgrade_trade_logic import upgrade
        f=self.helper.f;f.init();registry=f.store._read();plan=registry['plans'][0]
        plan['config'].update(signal_engine_policy='common-closed-v1',execution_quality_gate=True,wyckoff_new_structures='shadow')
        old=copy.deepcopy(plan['config']);plan['config']['policy_effective_at']=(self.base.now-timedelta(minutes=30)).isoformat()
        old_policy=plan['config']['policy_effective_at'];f.store._save(registry)
        before=m.load_state(f.store.context(plan))
        result=upgrade(f.store,self.base.now);new=f.store._read()['plans'][0]['config']
        self.assertEqual(len(result['changes']),1);self.assertEqual(new['buy_zone'],old['buy_zone'])
        self.assertEqual(new['policy_effective_at'],old_policy);self.assertEqual(new['trade_logic_effective_at'],self.base.now.isoformat())
        self.assertEqual(m.load_state(f.store.context(plan)),before);self.assertFalse(upgrade(f.store,self.base.now)['changes'])
    def short_state(self):
        self.base.state['position']={'side':'short','quantity':500,'entry':3.710,'entry_fee':'.2','entry_at':(self.base.now-timedelta(minutes=30)).isoformat(),'anchor_high':3.80}
        for role in self.cfg['weights']:self.feeds[role]=self.base.reference(-1)
        self.feeds['etf'].price=3.670;self.feeds['etf'].bid=3.669;self.feeds['etf'].ask=3.670
    def test_short_net_buyback_does_not_wait_for_positive_references(self):
        self.short_state();r=self.report()
        self.assertEqual(r['score'],-100)
        self.assertTrue(any(e['kind']=='SHORT_BUYBACK' for e in r['events']))
        self.assertGreater(Decimal(r['buyback_evidence']['estimated_net']),0)
    def test_buyback_accepts_price_below_original_box(self):
        self.short_state();f=self.feeds['etf'];f.price=3.65;f.bid=3.649;f.ask=3.65
        self.assertTrue(any(e['kind']=='SHORT_BUYBACK' for e in self.report()['events']))
    def test_buyback_requires_book_and_positive_net(self):
        self.short_state()
        for label in ('fees','book'):
            state=copy.deepcopy(self.base.state);feed=copy.deepcopy(self.feeds['etf'])
            if label=='fees':state['position']['entry_fee']='100'
            else:feed.ask=None
            self.assertFalse(m.short_net_buyback(feed,state['position'],self.cfg)['passed'])
    def test_short_hard_stop_has_priority(self):
        self.short_state();self.feeds['etf'].price=self.cfg['reverse_stop']+.001
        self.assertEqual(self.report()['events'][0]['kind'],'SHORT_FAILURE')
    def test_long_stop_not_blocked_by_new_entry_policy(self):
        self.base.state['position']={'side':'long','quantity':500,'entry':3.67,'entry_fee':'.2'}
        self.feeds['etf'].price=self.cfg['stop_loss']-.001
        self.assertEqual(self.report()['events'][0]['kind'],'LONG_STOP')
    def account_case(self,near_floor=False):
        f=self.helper.f
        if near_floor:
            f.a['other_assets']='6473.4';f.a['holdings'].append({'symbol':'sh513290','name':'第二标的','quantity':10000,'cost':'1.08','last_price':'1'})
        account=f.init();registry=f.store._read();target=registry['plans'][0]
        self.cfg['analysis_id']='audit-test';target['config']=copy.deepcopy(self.cfg)
        markets={target['id']:({'etf':self.feeds['etf']},{})}
        if near_floor:
            other=copy.deepcopy(target);other['id']='other';other['legacy_runtime']=False;other['config']['symbol']='sh513290';registry['plans'].append(other)
            markets['other']=({'etf':m.Feed([],1.,self.base.now)}, {})
        generated={'status':'complete','analysis_id':'audit-test','account':{'revision':account['revision']}}
        return f,account,registry,markets,generated
    def test_nav_only_two_yuan_above_floor_cannot_authorize_fifteen_yuan_stress(self):
        f,a,r,markets,g=self.account_case(True)
        with patch.object(daily.audit,'load_report',return_value=g):guard=daily.audit.live_guard(f.store,r,self.cfg,markets,self.base.now)
        self.assertEqual(Decimal(guard['budgets']['remaining_loss_budget']),2)
        self.assertFalse(guard['allowed']);self.assertFalse(guard['risk_budget']['sides']['long']['checks']['nav_floor'])
    def test_well_funded_candidate_passes_and_actual_book_required(self):
        f,a,r,markets,g=self.account_case()
        with patch.object(daily.audit,'load_report',return_value=g):
            self.assertTrue(daily.audit.live_guard(f.store,r,self.cfg,markets,self.base.now)['allowed'])
            self.feeds['etf'].ask=None
            self.assertFalse(daily.audit.live_guard(f.store,r,self.cfg,markets,self.base.now)['allowed'])
    def test_realized_losses_not_offset_by_wins_or_counted_twice(self):
        f,a,r,markets,g=self.account_case();context=f.store.context(r['plans'][0])
        state=m.load_state(context);state['history']=[{'id':'loss','at':self.base.now.isoformat(),'round_net':'-500','action':'sell','quantity':100,'price':3.67,'fee':'.2'}, {'id':'win','at':self.base.now.isoformat(),'round_net':'600','action':'buy','quantity':100,'price':3.67,'fee':'.2'}];m.save_state(context,state)
        alias=copy.deepcopy(r['plans'][0]);alias['id']='alias';r['plans'].append(alias)
        with patch.object(daily.audit,'load_report',return_value=g):guard=daily.audit.live_guard(f.store,r,self.cfg,markets,self.base.now)
        self.assertFalse(guard['allowed']);self.assertEqual(guard['risk_budget']['realized_losses_today'],'500')
    def test_open_short_reserves_cash_and_pending_stop_blocks_entries(self):
        f,a,r,markets,g=self.account_case();context=f.store.context(r['plans'][0]);state=m.load_state(context)
        state['position']={'side':'short','quantity':500,'entry':3.71,'entry_fee':'.2','day':self.cfg['plan_date']};m.save_state(context,state)
        # Evaluate pure budget reservations; account projection contains no fabricated fills.
        budgets=daily.audit.nav_and_budget(a,{self.cfg['symbol']:self.feeds['etf'].price})
        guard=risk.evaluate(f.store,r,self.cfg,markets,self.base.now,a,budgets)
        self.assertGreater(Decimal(guard['risk_budget']['short_cash_reserved']),0)
        self.feeds['etf'].price=self.cfg['reverse_stop']+.001
        guard=risk.evaluate(f.store,r,self.cfg,markets,self.base.now,a,budgets)
        self.assertFalse(guard['allowed']);self.assertTrue(guard['risk_budget']['issues'])
    def test_missing_open_position_quote_blocks_new_entries(self):
        f,a,r,markets,g=self.account_case();context=f.store.context(r['plans'][0]);state=m.load_state(context)
        state['position']={'side':'long','quantity':500,'entry':3.67,'entry_fee':'.2','day':self.cfg['plan_date']};m.save_state(context,state)
        budgets=daily.audit.nav_and_budget(a,{self.cfg['symbol']:3.674})
        guard=risk.evaluate(f.store,r,self.cfg,{},self.base.now,a,budgets)
        self.assertFalse(guard['allowed'])

if __name__=='__main__':unittest.main()
