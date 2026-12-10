import copy
import contextlib
from datetime import date,datetime
import io
import tempfile
import unittest
from unittest.mock import patch
from modules.etf_workspace import portfolio_signal_policy as p
from modules.etf_workspace import daily_plan_generator as g
from modules.etf_workspace import intraday_plan_runner as runner
from modules.etf_workspace import intraday_web as web
from modules.etf_workspace import trading_account as account
from modules.etf_workspace import daily_trade_review as review
from modules.etf_workspace.activate_portfolio_strategy import activate


class PortfolioIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=g.PlanStore(self.temp.name,g.monitor.DEFAULT_CONFIG)
        a={'cash':'13600','other_assets':'0','initial_capital':'76000','max_loss_fraction':.2,
           'holdings':[{'symbol':s,'name':s,'quantity':3900,'available_quantity':3900,
                        'cost':'4','last_price':'4'} for s in p.SYMBOLS]}
        self.account=account.save_account(self.store,{'account':a})
        day='2026-11-13';bar={'date':day,'open':4,'high':4,'low':4,'close':4,'volume':1000}
        self.inputs={'cutoff':day,'daily':{s:{'bars':[bar],'verification_bars':[bar]} for s in p.SYMBOLS},
                     'news':{},'overnight':{},'errors':{}}
        self.records=p.build_records(self.account,self.inputs,g.monitor.load_config(g.monitor.DEFAULT_CONFIG),date(2026,11,16),'core-test')
        self.plans=g.publish_batch(self.store,self.records,g.fingerprint(self.account),'core-test',datetime.fromisoformat('2026-11-16T09:00:00+08:00'))
        g.atomic_json(self.store.runtime/'analysis/2026-11-16/report.json',{'status':'complete','analysis_id':'core-test','strategy_policy':p.VERSION,'plan_date':'2026-11-16'})

    def test_runner_archives_and_notifies_core(self):
        now=datetime.fromisoformat('2026-11-16T10:40:00+08:00')
        class Fixed(datetime):
            @classmethod
            def now(cls,tz=None):return now
        markets={plan['id']:({'etf':g.monitor.Feed([],4,now,bid=4,ask=4)}, {}) for plan in self.plans}
        with patch.object(runner,'datetime',Fixed),patch.object(runner,'fetch_plan_markets',return_value=markets),patch.object(g.monitor,'notify') as notify,contextlib.redirect_stdout(io.StringIO()):
            runner.run_once(self.store,'console',now)
        self.assertEqual(notify.call_count,4)
        self.assertEqual(account.account_view(self.store)['cash'],'13600')
        for plan in self.plans:
            snap=g.monitor.storage.read_document(self.store.context(plan)/'snapshot.json')
            self.assertEqual(snap['events'][0]['kind'],'PORTFOLIO_SELL')

    def test_core_fill_is_durable_idempotent_and_not_a_T_round(self):
        app=web.Dashboard(g.monitor.DEFAULT_CONFIG,self.temp.name,'s'*32,'pbkdf2_sha256$200000$dummy')
        plan=self.plans[0];payload={'plan_id':plan['id'],'action':'sell','quantity':100,'price':4,'request_id':'core-request-12345678','purpose':p.PURPOSE}
        result=app.apply_operation(payload)
        with g.monitor.locked(self.store.runtime):
            state=g.monitor.load_state(self.store.context(plan));state['web_requests']={};g.monitor.save_state(self.store.context(plan),state)
        self.assertEqual(app.apply_operation(payload),result)
        current=account.account_view(self.store)
        self.assertEqual(current['cash'],'13999.8')
        state=g.monitor.load_state(self.store.context(plan))
        self.assertIsNone(state['position']);self.assertNotIn('round_net',result)
        self.assertEqual(review.actual_trades(state['history'],date(2026,11,16)),[])

    def test_preview_uses_selected_strategy_without_model(self):
        activate(self.store,date(2026,11,16),datetime.fromisoformat('2026-11-13T22:00:00+08:00'))
        with patch.object(g,'collect_inputs',return_value=self.inputs),patch.object(g,'model_json',side_effect=AssertionError('model must not choose orders')):
            result=g.generate(self.store,date(2026,11,16),preview=True)
        self.assertEqual(result['status'],'preview',result)
        self.assertEqual(result['strategy_policy'],p.VERSION)


if __name__=='__main__':unittest.main()
