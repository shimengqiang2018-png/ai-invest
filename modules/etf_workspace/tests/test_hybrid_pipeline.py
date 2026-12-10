from copy import deepcopy
from datetime import datetime,date
from unittest.mock import patch
from modules.etf_workspace.tests.test_portfolio_integration import PortfolioIntegrationTests
from modules.etf_workspace import intraday_observer_coordinator as coordinator
from modules.etf_workspace import intraday_t_observer as observer
from modules.etf_workspace import trading_account
from modules.etf_workspace import daily_plan_generator as generator


class HybridPipelineTests(PortfolioIntegrationTests):
    def test_paper_document_and_evaluation_roll_back_together(self):
        plan=self.plans[0];context=self.store.context(plan)
        path=context/'intraday-observer/paper-state.json'
        record={'at':'2026-11-16T10:05:12+08:00','symbol':plan['config']['symbol'],
                'config':plan['config'],'report':{'status':'observing'},'feeds':{}}
        original=self.store.db._document
        def fail_document(connection,key,value):
            if key.endswith('paper-state.json'):raise ValueError('injected storage failure')
            return original(connection,key,value)
        with patch.object(self.store.db,'_document',side_effect=fail_document):
            with self.assertRaises(ValueError):self.store.db.append_evaluation(context,record,documents={path:{'state':'advanced'}})
        self.assertIsNone(generator.monitor.storage.read_document(path))
        self.assertEqual(generator.monitor.storage.read_journal(context/'evaluations/2026-11-16.jsonl'),[])

    def test_observer_ledger_paper_round_and_account_stay_consistent(self):
        plan=next(p for p in self.plans if p['config']['symbol']=='sh513310')
        plan['config']['intraday_observer']=observer.preopen(plan['config']['symbol'],self.inputs['daily'][plan['config']['symbol']],date(2026,11,16))
        registry=self.store._read()
        for item in registry['plans']:
            if item['id']==plan['id']:item['config']=plan['config']
        self.store._save(registry)
        candidate={'id':'fixed-test','symbol':plan['config']['symbol'],'side':'long','confirmed_at':'2026-11-16T10:05:00+08:00',
                   'stop':'3.9','target':'4.2','quantity':100,'available_cash_ceiling':'3400','available_base_quantity':3800,
                   'eligible_for_paper_observation':True,'rejections':[],'actionable':False}
        initial=trading_account.account_view(self.store)
        for index,(clock,price) in enumerate([('10:05:12',4),('10:05:42',4),('10:06:12',4.201)]):
            now=datetime.fromisoformat('2026-11-16T'+clock+'+08:00')
            report={'portfolio_risk':{'status':'ready','nav':'76000','floor':'60800','remaining_loss_budget':'15200'},'events':[]}
            result={'version':observer.VERSION,'mode':observer.MODE,'status':'candidate','candidates':[deepcopy(candidate)] if index==0 else [],'rejections':[]}
            feed=generator.monitor.Feed([],price,now,bid=price,ask=price)
            with patch.object(coordinator.observer,'assess',return_value=result):
                documents=coordinator.attach(self.store,self.store._read(),plan,report,feed,now)
                runner_record={'at':now.isoformat(),'symbol':plan['config']['symbol'],'config':plan['config'],
                               'report':{'status':'test_observation','intraday_observer':report['intraday_observer']},'feeds':{}}
                self.store.db.append_evaluation(self.store.context(plan),runner_record,documents=documents)
        self.assertEqual(report['intraday_observer']['paper']['completed_rounds'],1)
        self.assertEqual(trading_account.account_view(self.store),initial)
        ledger=generator.monitor.storage.read_document(self.store.context(plan)/'intraday-observer/2026-11-16.json')
        self.assertEqual(len(ledger['candidates']),1)
        state=generator.monitor.storage.read_document(self.store.runtime/'research-forward/t-paper'/observer.VERSION/plan['config']['symbol']/'state.json')
        self.assertGreater(float(state['state']['cash_balance']),3750)
        start=generator.monitor.storage.read_document(self.store.context(plan)/'intraday-observer/paper-start-state.json')
        self.assertIsNone(start['state'])

    def test_joint_budget_distinguishes_missing_and_zero_sellable(self):
        plan=self.plans[0]
        plan['config']['intraday_observer']={'version':observer.VERSION,'cash_limit_yuan':'3750','risk_limit_yuan':'95'}
        registry=self.store._read()
        for item in registry['plans']:
            if item['id']==plan['id']:item['config']=plan['config']
        now=datetime.fromisoformat('2026-11-16T10:05:12+08:00')
        symbol=plan['config']['symbol']

        def attach(available):
            report={'portfolio_risk':{'status':'ready','nav':'76000','floor':'60800','remaining_loss_budget':'15200'}}
            with patch.object(coordinator,'sellable_quantities',return_value=available), \
                 patch.object(coordinator.observer,'assess',
                              return_value={'status':'observing','candidates':[],'rejections':[]}):
                coordinator.attach(self.store,registry,plan,report,generator.monitor.Feed([],4,now,bid=4,ask=4),now)
            return report['intraday_observer']['joint_budget']

        missing=attach({symbol:None})
        self.assertEqual(missing['available_quantity_status'],'missing')
        self.assertIn('sellable_quantity_missing',missing['guards'])
        self.assertEqual(missing['available_base_quantity'],0)
        zero=attach({symbol:0})
        self.assertEqual(zero['available_quantity_status'],'zero')
        self.assertNotIn('sellable_quantity_missing',zero['guards'])

    def test_core_budget_is_reserved_before_observation(self):
        plan=next(p for p in self.plans if p['config']['symbol']=='sh513310')
        plan['config']['intraday_observer']={'version':observer.VERSION,'cash_limit_yuan':'3750','risk_limit_yuan':'95'}
        registry=self.store._read()
        for item in registry['plans']:
            if item['id']==plan['id']:item['config']=plan['config']
            if item['config'].get('portfolio_policy'):item['config']['allocation'].update(action='buy',cash_budget='3000')
        report={'portfolio_risk':{'status':'ready','nav':'76000','floor':'60800','remaining_loss_budget':'15200'}}
        now=datetime.fromisoformat('2026-11-16T10:05:12+08:00')
        with patch.object(coordinator.observer,'assess',return_value={'status':'observing','candidates':[],'rejections':[]}) as assess:
            coordinator.attach(self.store,registry,plan,report,generator.monitor.Feed([],4,now,bid=4,ask=4),now)
        self.assertEqual(assess.call_args.kwargs['reserved_cash'],12000)
        self.assertLessEqual(float(assess.call_args.args[0]['cash_limit_yuan']),1600)
