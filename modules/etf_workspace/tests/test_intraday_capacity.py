from copy import deepcopy
from datetime import datetime
import unittest
from unittest.mock import patch

from modules.etf_workspace.tests import test_intraday_t_observer as observer_fixture
from modules.etf_workspace.tests.test_intraday_t_paper import row
from modules.etf_workspace.tests import test_portfolio_integration as integration_fixture
from modules.etf_workspace import intraday_t_observer as observer
from modules.etf_workspace import intraday_t_paper as paper
from modules.etf_workspace import intraday_observer_coordinator as coordinator
from modules.etf_workspace import daily_plan_generator as generator


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.fixture=observer_fixture.ObserverTests()
        self.fixture.setUp()

    def test_new_profile_and_legacy_frozen_limit(self):
        fixture=self.fixture
        feed,now=fixture.feed()
        self.assertEqual(fixture.plan['maximum_quantity'],1500)
        new=observer.assess(fixture.plan,feed,now,fixture.account)
        self.assertEqual(new['candidates'][0]['quantity'],1000)
        old={**fixture.plan,'maximum_quantity':500}
        self.assertEqual(observer.assess(old,feed,now,fixture.account)['candidates'][0]['quantity'],500)

    def test_unselected_symbols_reject_even_legacy_enabled_metadata(self):
        fixture=self.fixture
        feed,now=fixture.feed()
        for symbol in ('sz159941','sh513290','sh512880'):
            plan={**fixture.plan,'symbol':symbol,'enabled':True}
            result=observer.assess(plan,feed,now,fixture.account)
            self.assertEqual(result['status'],'disabled')
            self.assertFalse(result['candidates'])

    def test_invalid_or_excessive_plan_limits_are_blocked(self):
        fixture=self.fixture
        feed,now=fixture.feed()
        for value in (0,1501,True,1500.0,'1500'):
            result=observer.assess({**fixture.plan,'maximum_quantity':value},feed,now,fixture.account)
            self.assertIn('invalid_observer_quantity_limit',result['rejections'])

    def test_paper_supports_1500_with_cash_and_risk_checks(self):
        signal=row('10:05',price=1,candidate=True)
        signal['report']['intraday_observer']['candidates'][0].update(quantity=1500,stop=.98,target=1.10)
        result=paper.review([signal,row('10:06',price=1)])
        self.assertEqual(result['position']['quantity'],1500)
        self.assertLessEqual(float(result['position']['risk']),95)
        self.assertGreaterEqual(float(result['state']['cash_balance']),0)
        tighter=row('10:06',price=1)
        tighter['report']['intraday_observer']['joint_budget']['risk_limit_yuan']='10'
        reduced=paper.review([signal,tighter])
        self.assertLess(reduced['position']['quantity'],1500)


class FocusedBudgetTests(integration_fixture.PortfolioIntegrationTests):
    def metadata(self,symbol):
        return {'version':observer.VERSION,'mode':observer.MODE,'enabled':True,
                'symbol':symbol,'plan_date':'2026-11-16','rejections':[],
                'cash_limit_yuan':'3750','risk_limit_yuan':'95'}

    def attach(self,plan,price=3.7):
        now=datetime.fromisoformat('2026-11-16T10:07:00+08:00')
        plan['config']['intraday_observer']=self.metadata(plan['config']['symbol'])
        registry=self.store._read()
        for item in registry['plans']:
            item['config']['intraday_observer']=self.metadata(item['config']['symbol'])
        report={'portfolio_risk':{'status':'ready','nav':'76000','floor':'60800','remaining_loss_budget':'15200'}}
        feed=generator.monitor.Feed([],price,now,bid=price,ask=price)
        coordinator.attach(self.store,registry,plan,report,feed,now)
        return report['intraday_observer']

    def test_only_selected_symbol_receives_shared_budget(self):
        plan=next(p for p in self.plans if p['config']['symbol']=='sh513310')
        result={'version':observer.VERSION,'mode':observer.MODE,'status':'observing','candidates':[],'rejections':[]}
        with patch.object(observer,'assess',return_value=result):
            report=self.attach(plan)
        self.assertEqual(report['joint_budget']['participants'],1)
        self.assertEqual(float(report['joint_budget']['available_cash_ceiling']),3750)
        self.assertEqual(float(report['joint_budget']['risk_limit_yuan']),95)

    def save_legacy_paper(self,plan,entered):
        symbol=plan['config']['symbol']
        first=row('10:05',candidate=True);second=row('10:06')
        for record in (first,second):
            record['symbol']=symbol
            for candidate in record['report']['intraday_observer']['candidates']:
                candidate['symbol']=symbol
        result=paper.review([first,second] if entered else [first])
        path=self.store.runtime/'research-forward/t-paper'/observer.VERSION/symbol/'state.json'
        self.store.db.write_document(path,{'symbol':symbol,'version':observer.VERSION,'state':result['state']})

    def test_disabled_symbol_existing_position_can_exit(self):
        plan=self.plans[0]
        self.save_legacy_paper(plan,entered=True)
        report=self.attach(plan,price=3.81)
        self.assertEqual(report['status'],'disabled')
        self.assertFalse(report['candidates'])
        self.assertEqual(report['paper']['completed_rounds'],1)
        self.assertIsNone(report['paper']['position'])
        self.assertEqual(float(report['joint_budget']['available_cash_ceiling']),0)

    def test_disabled_symbol_pending_candidate_is_cancelled(self):
        plan=self.plans[0]
        self.save_legacy_paper(plan,entered=False)
        report=self.attach(plan)
        self.assertIsNone(report['paper']['position'])
        self.assertEqual(report['paper']['completed_rounds'],0)
        self.assertIn('instrument_not_selected_for_T',report['joint_budget']['guards'])

    def test_selected_entries_wait_for_other_legacy_paper_positions(self):
        self.save_legacy_paper(self.plans[0],entered=True)
        plan=next(p for p in self.plans if p['config']['symbol']=='sh513310')
        result={'version':observer.VERSION,'mode':observer.MODE,'status':'observing','candidates':[],'rejections':[]}
        with patch.object(observer,'assess',return_value=result):
            report=self.attach(plan)
        self.assertIn('other_paper_position_winding_down',report['joint_budget']['guards'])
