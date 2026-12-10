import copy
from datetime import datetime,timedelta,date
from decimal import Decimal
from unittest.mock import patch
import unittest
import modules.etf_workspace.tests.test_daily_trading as fixtures
import modules.etf_workspace.intraday_replan as r

g=r.g;m=r.m

class ReplanTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.DailyTests();self.f.setUp();self.now=datetime(2026,11,12,10,11,tzinfo=m.CN)
    def tearDown(self):self.f.tearDown()
    def bars(self):
        end=self.now.replace(minute=10,second=0)
        return [m.Bar(end-timedelta(minutes=5*(7-i)),3.75-i*.005,3.68-i*.001,3.72-i*.002,100+i*10,3.721-i*.002) for i in range(8)]
    def basis(self):
        return {'version':r.VERSION,'id':'job','basis_kind':'verified_closed_bar_close','basis_price':'3.710',
                'cutoff':self.now.replace(minute=10).isoformat(),'published_at':self.now.isoformat(),'sources_verified':True,'evidence_sha256':'a'*64}
    def seed(self):
        research=self.f.research()
        for group in research['news'].values():
            for item in group['items']:item.update(url='https://example.com/'+item['id'],at='2026-11-11T16:00:00+08:00')
        old=g.validate_decisions(self.f.decisions(research),research,self.now.date(),self.f.cfg,'morning')[0]
        plans=g.publish_batch(self.f.store,[old],g.fingerprint(research['account']),'morning',self.now.replace(hour=8,minute=55))
        report={'analysis_id':'morning','plan_date':str(self.now.date()),'status':'complete','account':research['account'],'plans':plans,'model':{'model':'original'}}
        g.atomic_json(self.f.store.runtime/'analysis'/str(self.now.date())/'report.json',report)
        g.atomic_json(self.f.store.runtime/'analysis'/str(self.now.date())/'runs/morning-research.json',research)
        return research,plans[0]
    def item(self,research,old):
        b=self.bars();choices=r.level_candidates(b);self.assertTrue(choices)
        choice=choices[0];cap,risk=g.cap_quantity(research['account'],research['assets'][0]['holding'],choice,15000,380,old['config'])
        choice.update(cap=min(cap,500),risk=risk)
        proposed=copy.deepcopy(research);proposed['assets'][0]['candidates']=[choice]
        evidence={'cutoff':b[-1].end.isoformat(),'bars':[{'at':v.end.isoformat(),'open':v.open,'high':v.high,'low':v.low,'close':v.close,'volume':v.volume} for v in b]}
        proposed['intraday_replan']={'as_of':self.now.isoformat(),'required_evidence_id':proposed['assets'][0]['wyckoff_evidence']['evidence'][0]['id'],
                                    'original_gap':{'opening_gap_fraction':'.026'},'allowed_sides':old['config']['allowed_entry_sides'],'maximum_quantity':old['config']['trade_quantity'],'evidence':evidence}
        decision=self.f.decisions(proposed);decision['assets'][0]['quantity']=choice['cap']
        return r.proposal(decision,proposed,old,'job'),proposed,evidence
    def markets(self,old):
        return {old['id']:({'etf':m.Feed(self.bars(),3.71,self.now,3.781,3.685)}, {})}
    def test_original_open_gap_remains_invalid_after_price_returns(self):
        cfg={**self.f.cfg};feed=m.Feed([],3.713,self.now,3.781,3.685)
        result=r.gap.evaluate(feed,cfg,self.now)
        self.assertFalse(result['passed']);self.assertIn('2.61%',result['reason']);self.assertEqual(result['basis'],'opening')
    def test_new_basis_needs_publication_follow_through_and_retains_one_percent_limit(self):
        cfg={**self.f.cfg,'intraday_replan':self.basis(),'policy_effective_at':self.now.isoformat(),'signal_engine_policy':'common-closed-v1'}
        r.gap.validate(cfg);feed=m.Feed([],3.710,self.now,3.781,3.685)
        out=r.gap.evaluate(feed,cfg,self.now+timedelta(minutes=1),self.now-timedelta(minutes=1))
        self.assertEqual(out['status'],'replan_waiting_confirmation')
        out=r.gap.evaluate(feed,cfg,self.now+timedelta(minutes=5),self.now+timedelta(minutes=4));self.assertTrue(out['passed'])
        feed.price=3.76;out=r.gap.evaluate(feed,cfg,self.now+timedelta(minutes=5),self.now+timedelta(minutes=4));self.assertFalse(out['passed'])
        self.assertEqual(out['limit'],'0.01')
    def test_invalid_replan_source_and_stale_basis_rejected(self):
        for change in ({'sources_verified':False},{'cutoff':(self.now-timedelta(minutes=8)).isoformat()},{'published_at':self.now.replace(tzinfo=None).isoformat()}):
            cfg={**self.f.cfg,'intraday_replan':{**self.basis(),**change},'policy_effective_at':self.now.isoformat(),'signal_engine_policy':'common-closed-v1'}
            with self.subTest(change=change),self.assertRaises(ValueError):r.gap.validate(cfg)
    def test_dual_source_window_excludes_future_and_allows_volume_unit_difference(self):
        first=self.bars();second=[m.replace(b,volume=b.volume*100) for b in first]
        future=m.replace(first[-1],end=self.now+timedelta(minutes=5),high=9,close=8)
        bars,evidence=r.verified_window(first+[future],second+[future],self.now)
        self.assertEqual(bars[-1].end,first[-1].end);self.assertEqual(len(bars),8);self.assertTrue(evidence['sources_verified'])
    def test_missing_gapped_or_disagreeing_closed_bars_rejected(self):
        bars=self.bars()
        for secondary in (bars[:-1],bars[:3]+bars[4:],[*bars[:-1],m.replace(bars[-1],close=3.74)]):
            with self.assertRaises(ValueError):r.verified_window(bars,secondary,self.now)
    def test_no_future_support_resistance_or_manufactured_target(self):
        bars=self.bars();choice=r.level_candidates(bars)[0]
        self.assertEqual(choice['level_basis']['support'],min(b.low for b in bars[:-1]))
        self.assertEqual(choice['level_basis']['resistance'],max(b.high for b in bars[:-1]))
        self.assertLessEqual(choice['take_profit'],choice['level_basis']['resistance'])
        self.assertLess(choice['level_basis']['known_at'],bars[-1].end.isoformat())
    def test_narrow_observed_range_cannot_force_profitable_candidate(self):
        bars=[m.Bar(b.end,3.711,3.710,3.7105,100,3.7105) for b in self.bars()]
        self.assertEqual(r.level_candidates(bars),[])
    def test_model_cannot_expand_original_sides(self):
        research,old=self.seed();item,proposed,evidence=self.item(research,old)
        proposed['intraday_replan']['allowed_sides']=['short']
        with self.assertRaises(ValueError):r.proposal(self.f.decisions(proposed),proposed,old,'job')
    def test_forward_publication_versions_and_audits_without_replacing_morning_model(self):
        research,old=self.seed();item,proposed,evidence=self.item(research,old);account=research['account'];before=copy.deepcopy(self.f.store._read())
        budget=r.nav_and_budget(account,{'sh513310':3.71});markets=self.markets(old)
        with patch.object(r,'portfolio_inputs',return_value=(account,markets,budget,self.now)),patch.object(m,'aligned_feeds',return_value=({}, {'etf':{'code':'ready'}},self.bars()[-1].end)):
            new=r.publish(self.f.store,old,item,proposed,evidence,g.fingerprint(account),{'model':'reviewer'},'job',self.now)
            with self.assertRaises(ValueError):r.publish(self.f.store,old,item,proposed,evidence,g.fingerprint(account),{},'again',self.now)
        self.assertEqual(new['revision'],old['revision']+1);self.assertEqual(new['previous_versions'][-1]['config'],old['config'])
        self.assertEqual(new['config']['gap_limit'],old['config']['gap_limit']);self.assertIn('intraday_replan',new['config'])
        self.assertEqual(self.f.store._read()['account'],before['account'])
        self.assertEqual(g.load_report(self.f.store.runtime,self.now.date())['model'],{'model':'original'})
        report_plan=next(p for p in g.load_report(self.f.store.runtime,self.now.date())['plans'] if p['id']==new['id'])
        self.assertEqual(report_plan['revision'],new['revision']);self.assertEqual(report_plan['config'],new['config'])
        self.assertEqual(m.load_state(self.f.store.context(new)).get('history',[]),[])
    def test_publication_blocks_account_change_stale_sources_price_drift_and_fills(self):
        research,old=self.seed();item,proposed,evidence=self.item(research,old);account=research['account'];markets=self.markets(old)
        budget=r.nav_and_budget(account,{'sh513310':3.71});before=self.f.store._read()
        for case in ('account','source','drift','fills'):
            a=copy.deepcopy(account);mk=copy.deepcopy(markets);health={'etf':{'code':'ready'}};end=self.bars()[-1].end
            if case=='account':a['cash']='1'
            if case=='source':health={'etf':{'code':'quote_stale'}};end=None
            if case=='drift':mk[old['id']][0]['etf'].price=3.80
            state={'history':[{'at':self.now.isoformat()}]} if case=='fills' else {}
            with self.subTest(case=case),patch.object(r,'portfolio_inputs',return_value=(a,mk,budget,self.now)),patch.object(m,'aligned_feeds',return_value=({},health,end)),patch.object(m,'load_state',return_value=state):
                with self.assertRaises(ValueError):r.publish(self.f.store,old,copy.deepcopy(item),proposed,evidence,g.fingerprint(account),{},'job',self.now)
        self.assertEqual(self.f.store._read(),before)
    def test_lunch_and_late_session_never_start_model_or_publish(self):
        for hour,minute in ((9,50),(11,30),(12,0),(14,5),(15,0)):
            now=self.now.replace(hour=hour,minute=minute)
            with patch.object(g,'model_json') as model:self.assertEqual(r.run(self.f.store,now=now)['status'],'outside_replan_window');model.assert_not_called()
    def test_new_plan_never_triggers_another_replan_same_day(self):
        research,old=self.seed();registry=self.f.store._read();registry['plans'][0]['config']['intraday_replan']=self.basis();self.f.store._save(registry)
        with patch.object(r,'prepare') as prepare:self.assertEqual(r.run(self.f.store,now=self.now)['status'],'no_eligible_gap_plan');prepare.assert_not_called()

    def prepared(self,research,old):
        account=research['account'];markets=self.markets(old);budget=r.nav_and_budget(account,{'sh513310':3.71})
        feed=markets[old['id']][0]['etf']
        with patch.object(r,'portfolio_inputs',return_value=(account,markets,budget,self.now)),patch.object(m,'aligned_feeds',return_value=({'etf':feed},{'etf':{'code':'ready'}},self.bars()[-1].end)),patch.object(r,'secondary_bars',return_value=self.bars()),patch.object(r.data,'news_search',return_value={'items':[{'title':'真实接口结构测试','url':'https://example.com/new','at':self.now.isoformat()}]}):
            return r.prepare(self.f.store,old,[old],self.now)
    def test_prepare_uses_live_budget_verified_new_levels_current_news_and_never_increases_size(self):
        research,old=self.seed();prepared,evidence,account_hash=self.prepared(research,old)
        self.assertEqual(prepared['analysis_phase'],'intraday_replan');self.assertEqual(len(prepared['assets']),1)
        self.assertTrue(evidence['sources_verified']);self.assertEqual(account_hash,g.fingerprint(research['account']))
        self.assertTrue(all(c['cap']<=old['config']['trade_quantity'] for c in prepared['assets'][0]['candidates']))
        self.assertIn('intraday_reference_evidence',prepared['assets'][0]);self.assertIn('fund',prepared['news'])
    def test_preview_runs_model_and_persists_audit_without_publishing(self):
        research,old=self.seed();prepared,evidence,account_hash=self.prepared(research,old)
        g.atomic_json(self.f.store.context(old)/'snapshot.json',{'gap_check':{'basis':'opening','passed':False}})
        before=copy.deepcopy(self.f.store._read())
        decision=self.f.decisions(prepared);decision['assets'][0]['evidence_ids']=[next(iter(prepared['news'].values()))['items'][0]['id']]
        with patch.object(r,'prepare',return_value=(prepared,evidence,account_hash)),patch.object(g,'model_json',return_value=(decision,{'model':'test'})),patch.object(r,'publish') as publish:
            out=r.run(self.f.store,preview=True,now=self.now)
        self.assertEqual(out['status'],'preview');publish.assert_not_called();self.assertEqual(before,self.f.store._read())
    def test_explicit_model_observe_is_recorded_and_never_published(self):
        research,old=self.seed();prepared,evidence,account_hash=self.prepared(research,old)
        g.atomic_json(self.f.store.context(old)/'snapshot.json',{'gap_check':{'basis':'opening','passed':False}})
        decision=self.f.decisions(prepared);decision['assets'][0]['evidence_ids']=[next(iter(prepared['news'].values()))['items'][0]['id']];decision['assets'][0].update(mode='observe',quantity=0);decision['assets'][0]['wyckoff_analysis']['conditional_scenario_ids']=['OBSERVE']
        with patch.object(r,'prepare',return_value=(prepared,evidence,account_hash)),patch.object(g,'model_json',return_value=(decision,{'model':'test'})),patch.object(r,'publish') as publish:
            out=r.run(self.f.store,now=self.now)
        self.assertEqual(out['status'],'model_observe');publish.assert_not_called()
        self.assertEqual(m.storage.read_document(r.status_path(self.f.store,old))['model']['model'],'test')
    def test_retry_backoff_and_daily_model_limit(self):
        research,old=self.seed();g.atomic_json(self.f.store.context(old)/'snapshot.json',{'gap_check':{'basis':'opening','passed':False}})
        for latest in ({'attempts':3},{'attempts':1,'last_attempt_at':self.now.isoformat()}):
            g.atomic_json(r.status_path(self.f.store,old),latest)
            with patch.object(r,'prepare') as prepare:self.assertEqual(r.run(self.f.store,now=self.now)['status'],'no_eligible_gap_plan');prepare.assert_not_called()
    def test_actual_engine_waits_for_post_publication_bar_then_all_original_gates(self):
        import modules.etf_workspace.tests.test_entry_risk_policy as fixture
        f=fixture.RiskPolicyTests();f.setUp()
        try:
            base,feeds,cfg=f.market_case();feeds['etf'].open=3.781;feeds['etf'].previous=3.685
            cutoff=feeds['etf'].bars[-2].end
            pub=base.now-timedelta(minutes=1)
            cfg['intraday_replan']={**self.basis(),'cutoff':cutoff.isoformat(),'published_at':pub.isoformat(),'basis_price':str(feeds['etf'].bars[-2].close)}
            cfg['policy_effective_at']=pub.isoformat();m.validate_config(cfg)
            # Each fixture uses the same monitor implementation and real W/volume checks.
            out=m.assess(feeds,base.state,cfg,base.now)
            self.assertTrue(out['gap_check']['passed']);self.assertTrue(any(e['kind']=='BUY_T' for e in out['events']))
            import modules.etf_workspace.signal_chart_review as chart
            row={'at':base.now.isoformat(),'config':cfg,'report':out,'feeds':{k:{'price':v.price,'quote_at':v.quote_at.isoformat(),'open':v.open,'previous':v.previous,'source':v.source,'bid':v.bid,'ask':v.ask,'bars':[{'at':b.end.isoformat(),'high':b.high,'low':b.low,'close':b.close,'volume':b.volume,'open':b.open} for b in v.bars]} for k,v in feeds.items()}}
            self.assertNotIn('opening_gap',[b['code'] for b in chart.sample_blockers(row,'buy',out)])
            cfg['intraday_replan']['published_at']=base.now.isoformat();cfg['policy_effective_at']=base.now.isoformat()
            out=m.assess(feeds,base.state,cfg,base.now)
            self.assertEqual(out['status'],'replan_waiting_confirmation');self.assertFalse(any(e['kind']=='BUY_T' for e in out['events']))
        finally:f.tearDown()

    def test_model_payload_isolates_target_but_preserves_full_account_for_program(self):
        research,old=self.seed();prepared,evidence,fp=self.prepared(research,old)
        prepared['account']['holdings'].append({'symbol':'sh512880','quantity':8700})
        payload=r.model_payload(prepared)
        self.assertEqual([h['symbol'] for h in payload['account']['holdings']],['sh513310'])
        self.assertEqual(len(prepared['account']['holdings']),2);self.assertEqual(payload['budgets'],prepared['budgets'])
        self.assertEqual(payload['portfolio_scope']['holding_count'],2)

if __name__=='__main__':unittest.main()
