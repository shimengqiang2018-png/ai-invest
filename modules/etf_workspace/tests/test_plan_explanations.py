import copy
from datetime import date,datetime
from decimal import Decimal
import unittest
from unittest.mock import patch
import modules.etf_workspace.plan_explanations as explanations
from modules.etf_workspace import strategy_presentation
import modules.etf_workspace.tests.test_daily_trading as fixtures

gen=fixtures.gen
m=fixtures.m

class ExplanationTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.DailyTests();self.f.setUp();self.cfg=self.f.cfg
        self.choice={'buy_zone':[.999,1.0],'stop_loss':.99,'take_profit':1.1,'reverse_stop':1.02,'sell_floor':1.0}
        self.holding={'quantity':3900}
    def tearDown(self):self.f.tearDown()
    def cap(self,cash=10000,risk=100,choice=None,holding=None):
        return gen.cap_quantity({},holding or self.holding,choice or self.choice,cash,risk,self.cfg)
    def test_approved_retains_existing_sizing_and_costs(self):
        qty,risk=self.cap()
        self.assertEqual(qty,900)
        self.assertEqual(risk['diagnostics']['status'],'approved')
        self.assertEqual(risk['diagnostics']['rejection_codes'],[])
        self.assertEqual(Decimal(risk['cash_reserved']),Decimal('900.2'))
    def test_reward_risk_rejection_is_not_reported_as_cash_or_risk_shortage(self):
        c={**self.choice,'take_profit':1.015}
        qty,risk=self.cap(choice=c)
        self.assertEqual(qty,0);d=risk['diagnostics'];last=d['evaluated_lots'][-1]
        self.assertEqual(last['quantity'],100)
        self.assertTrue(last['checks']['cash']);self.assertTrue(last['checks']['risk'])
        self.assertTrue(last['checks']['net_reward']);self.assertFalse(last['checks']['reward_risk'])
        self.assertEqual(d['rejection_codes'],['reward_risk'])
        self.assertEqual(Decimal(last['target_net']),Decimal('.9'))
    def test_cash_risk_net_reward_and_lot_failures_are_separate(self):
        for kwargs,code in (({'cash':0},'cash'),({'risk':0},'risk'),({'choice':{**self.choice,'take_profit':1.001}},'net_reward'),({'holding':{'quantity':399}},'base_lot')):
            with self.subTest(code=code):
                qty,risk=self.cap(**kwargs);self.assertEqual(qty,0);self.assertIn(code,risk['diagnostics']['rejection_codes'])
    def test_summary_uses_final_config_including_all_observe(self):
        p={'config':{'symbol':'sh513310','entry_enabled':False,'planned_quantity':0,'trade_quantity':100},'analysis':{'enabled':True,'disabled_reasons':['模型置信度低']}}
        text=gen.execution_summary([p]);self.assertIn('0个允许条件入场',text);self.assertIn('全部暂停新增T仓',text)
        p['config'].update(entry_enabled=True,planned_quantity=500,allowed_entry_sides=['short'])
        text=gen.execution_summary([p]);self.assertIn('允许反T',text);self.assertIn('500份',text)
    def test_generator_reexports_shared_explanation_layer(self):
        for name in ('EXPLANATION_VERSION','CONSTRAINT_LABELS','candidate_rejection_reasons','execution_summary','apply_execution_explanation'):
            with self.subTest(name=name):self.assertIs(getattr(gen,name),getattr(explanations,name))
    def plan(self,policy,symbol,action,quantity,strategy_name=None):
        cfg={'symbol':symbol,'portfolio_policy':policy,'allocation':{'action':action,'planned_quantity':quantity}}
        if strategy_name:cfg['strategy_name']=strategy_name
        return {'config':cfg}
    def test_portfolio_summary_names_each_policy_from_public_strategy_name(self):
        fixed=explanations.execution_summary([self.plan(strategy_presentation.FIXED60,'sz159941','buy',1200)])
        equal=explanations.execution_summary([self.plan(strategy_presentation.WEEKLY,'sh513310','hold',0)])
        self.assertEqual(fixed,'海外参考动量＋固定60%仓位。159941 买入，预计1200份。')
        self.assertNotIn('周再平衡',fixed)
        self.assertEqual(equal,'四ETF等权周再平衡。513310 持有，预计0份。')
    def test_portfolio_summary_prefers_config_strategy_name_override(self):
        text=explanations.execution_summary([self.plan(strategy_presentation.FIXED60,'sz159941','buy',1200,'自定义组合策略。')])
        self.assertEqual(text,'自定义组合策略。159941 买入，预计1200份。')
    def test_portfolio_execution_status_follows_allocation_without_touching_config(self):
        for action,enabled in (('buy',True),('hold',False)):
            with self.subTest(action=action):
                plan={'config':{'symbol':'sz159941','portfolio_policy':'portfolio-equal20-weekly-v1',
                                'allocation':{'action':action,'planned_quantity':0 if action=='hold' else 600,'blocked_reasons':['周内非调仓日']}},
                      'analysis':{'rationale':'模型原文','disabled_reasons':['旧原因']}}
                original=copy.deepcopy(plan)
                explanations.apply_execution_explanation(plan)
                self.assertEqual(plan['config'],original['config'])
                self.assertEqual({k:v for k,v in plan['analysis'].items() if k!='execution_status'},original['analysis'])
                self.assertEqual(plan['analysis']['execution_status'],
                                 {'version':'portfolio-equal20-weekly-v1','entry_enabled':enabled,
                                  'planned_quantity':0 if action=='hold' else 600,'action':action,
                                  'disabled_reasons':['周内非调仓日']})
    def test_model_rationale_audited_and_program_reason_used_for_rejected_candidate(self):
        _,risk=self.cap(choice={**self.choice,'take_profit':1.015})
        p={'config':{'entry_enabled':False,'trade_quantity':100},'analysis':{'mode':'observe','rationale':'资金不足不能交易','disabled_reasons':['无可用交易份额或模型建议观望'],'chosen_candidate':{'cap':0,'risk':risk}}}
        original_cfg=copy.deepcopy(p['config']);gen.apply_execution_explanation(p)
        a=p['analysis'];self.assertEqual(a['original_model_rationale'],'资金不足不能交易')
        self.assertEqual(a['rationale_source'],'computed_constraints')
        self.assertIn('净收益风险比未达到1.2',a['disabled_reasons'])
        self.assertNotIn('无可用交易份额或模型建议观望',a['disabled_reasons'])
        gen.apply_execution_explanation(p);self.assertEqual(a['original_model_rationale'],'资金不足不能交易');self.assertEqual(p['config'],original_cfg)
    def test_preview_summary_matches_configs_and_model_summary_is_separate(self):
        f=self.f;r=f.research()
        for group in r['news'].values():
            for item in group['items']:item.update(url='https://example.com/'+item['id'],at='2026-11-11T16:00:00+08:00')
        decision=f.decisions(r);decision.update(summary='允许全部交易');decision['assets'][0].update(mode='observe',quantity=0);decision['assets'][0]['wyckoff_analysis']['conditional_scenario_ids']=['OBSERVE']
        with patch.object(gen,'collect_inputs',return_value={'cutoff':'2026-11-11','errors':{},'news':{},'overnight':{}}),patch.object(gen,'build_research',return_value=r),patch.object(gen,'model_json',return_value=(decision,{'model':'test'})):
            out=gen.generate(f.store,date(2026,11,12),preview=True)
        self.assertEqual(out['status'],'preview');self.assertEqual(out['model_summary'],'允许全部交易')
        self.assertIn('0个允许条件入场',out['summary']);self.assertFalse(out['plans'][0]['analysis']['execution_status']['entry_enabled'])
    def seed_frozen_report(self):
        f=self.f;r=f.research();target=date(2026,11,12);decision=f.decisions(r);decision['assets'][0].update(mode='observe',quantity=0);decision['assets'][0]['wyckoff_analysis']['conditional_scenario_ids']=['OBSERVE']
        plans=gen.validate_decisions(decision,r,target,f.cfg,'frozen-id')
        plans=gen.publish_batch(f.store,plans,gen.fingerprint(r['account']),'frozen-id',datetime(2026,11,12,8,56,tzinfo=m.CN))
        for p in plans:p['analysis'].pop('execution_status',None)
        registry=f.store._read();registry['plans']=plans;f.store._save(registry)
        # The frozen evidence fixture has no news URLs; exclude that unrelated index.
        r['news']={}
        report={'status':'complete','analysis_id':'frozen-id','plan_date':str(target),'plans':plans,'summary':'仍可交易','model':{}}
        gen.atomic_json(f.store.runtime/f'analysis/{target}/report.json',report)
        gen.atomic_json(f.store.runtime/f'analysis/{target}/runs/frozen-id-research.json',r)
        return target,report
    def test_frozen_explanation_refresh_atomic_audited_idempotent_and_config_unchanged(self):
        target,report=self.seed_frozen_report();before=self.f.store._read()
        out=gen.refresh_execution_explanations(self.f.store,target);after=self.f.store._read()
        self.assertEqual(out['status'],'corrected');self.assertTrue(out['execution_configs_unchanged'])
        self.assertEqual([p['config'] for p in before['plans']],[p['config'] for p in after['plans']])
        self.assertEqual([p['revision'] for p in before['plans']],[p['revision'] for p in after['plans']])
        saved=gen.load_report(self.f.store.runtime,target);self.assertIn('0个允许条件入场',saved['summary'])
        self.assertEqual(saved['model_summary'],'仍可交易')
        audit=m.storage.read_document(self.f.store.runtime/f'research/explanation-corrections/{target}-{gen.EXPLANATION_VERSION}.json')
        self.assertEqual(audit['original_report'],report)
        self.assertEqual(gen.refresh_execution_explanations(self.f.store,target)['status'],'unchanged')
    def test_correction_refuses_changed_original_cap(self):
        target,_=self.seed_frozen_report();before=self.f.store._read()
        with patch.object(gen,'cap_quantity',return_value=(-1,{})):
            with self.assertRaises(ValueError):gen.refresh_execution_explanations(self.f.store,target)
        self.assertEqual(self.f.store._read(),before)
    def test_storage_batch_rolls_back_workspace_on_document_failure(self):
        self.f.init();before=self.f.store._read();changed=copy.deepcopy(before);changed['test_marker']='not_committed'
        with self.assertRaises(ValueError):self.f.store.db.save_workspace(changed,documents={self.f.store.runtime/'plans.json':{}})
        self.assertEqual(self.f.store._read(),before)

if __name__=='__main__':unittest.main()
