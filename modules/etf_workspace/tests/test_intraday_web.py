import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import ThreadingHTTPServer
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]/"tools"))
import modules.etf_workspace.intraday_web as web
import modules.etf_workspace.intraday_t_monitor as monitor


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "test-only-not-a-real-password"
        cls.encoded = web.password_hash(cls.password)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = monitor.load_config(monitor.DEFAULT_CONFIG)
        self.cfg["plan_date"] = datetime.now(monitor.CN).date().isoformat()
        config = self.root/"plan.json"
        config.write_text(json.dumps(self.cfg))
        self.app = web.Dashboard(config, self.root/"state", "x"*48, self.encoded, False)
        self.server = web.DashboardHTTPServer(("127.0.0.1", 0), web.handler_for(self.app))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.cookie = ""
        self.csrf = ""

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, method, path, data=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        h = {"Cookie": self.cookie, "Origin": ("https" if self.app.secure_cookie else "http")+f"://127.0.0.1:{self.server.server_port}", **(headers or {})}
        if data is not None:
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=json.dumps(data) if data is not None else None, headers=h)
        response = conn.getresponse()
        raw = response.read()
        result = (response.status, dict(response.getheaders()), raw)
        conn.close()
        return result

    def login(self):
        status, headers, raw = self.request("POST", "/api/login", {"username": "admin", "password": self.password})
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        self.csrf = json.loads(raw)["csrf"]

    def post_fill(self, payload):
        return self.request("POST", "/api/fills", payload, {"X-CSRF-Token": self.csrf})

    def test_theme_script_is_public_and_pages_keep_theme_control(self):
        status, headers, body = self.request("GET", "/theme.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])
        self.assertIn(b"ai-invest-theme", body)
        for asset, mime in (("/ui-shell.js", "javascript"), ("/ui-v2.css", "text/css")):
            status, headers, data = self.request("GET", asset)
            self.assertEqual(status, 200)
            self.assertIn(mime, headers["Content-Type"])
            self.assertTrue(data)

        self.assertIn(b"data-theme-select", self.request("GET", "/")[2])
        self.login()
        for path in ("/workspace", "/etf", "/overnight"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertIn(b'data-theme-select', body)
                self.assertIn(b'src="/theme.js"', body)
                self.assertIn(b'src="/ui-shell.js"', body)
                self.assertIn(b'href="/ui-v2.css"', body)
                self.assertIn(b'href="/stocks"', body)

    def test_stock_browser_requires_auth_and_validates_queries(self):
        for path in ("/api/stocks", "/api/stocks/detail?code=sh.600000", "/api/stocks/bars?code=sh.600000"):
            self.assertEqual(self.request("GET", path)[0], 401)
        self.assertEqual(self.request("GET", "/stocks")[0], 302)
        self.login()
        with patch.object(web.stock_browser, "list_stocks", return_value={"items": [], "total": 0}) as call:
            code, _, raw = self.request("GET", "/api/stocks?q=600000&board=sh")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)["total"], 0)
            call.assert_called_once_with({"q": "600000", "board": "sh"})
        with patch.object(web.stock_browser, "stock_bars", side_effect=ValueError("invalid frequency")):
            self.assertEqual(self.request("GET", "/api/stocks/bars?frequency=bad")[0], 400)
        code, _, raw = self.request("GET", "/stocks")
        self.assertEqual(code, 200)
        self.assertIn(b"theme.js", raw)

    def test_private_api_requires_auth_and_static_does_not_expose_config(self):
        self.assertEqual(self.request("GET", "/api/state")[0], 401)
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/../.env")[0], 401)
        self.login()
        self.assertEqual(self.request("GET", "/../.env")[0], 404)
        status, _, raw = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertNotIn(self.encoded.encode(), raw)
        self.assertNotIn(b"SESSION_SECRET", raw)

    def test_overnight_versions_are_authenticated_and_independent(self):
        for suffix in ('status', 'scan?date=2026-11-20&mode=5m'):
            self.assertEqual(self.request('GET','/api/overnight/'+suffix)[0],401)
        self.login()
        with patch.object(web.overnight_five,'scan',return_value={'status':'partial','candidates':[],
                'mode':'5m','manual_only':True}) as five:
            code,_,body=self.request('GET','/api/overnight/scan?date=2026-11-20&mode=5m')
            self.assertEqual(code,202)
            for _ in range(100):
                code,_,body=self.request('GET','/api/overnight/scan?date=2026-11-20&mode=5m')
                if code==200:break
                time.sleep(.01)
            self.assertEqual(code,200)
            self.assertTrue(json.loads(body)['manual_only'])
            five.assert_called_once()
            self.assertEqual(five.call_args.args[0],'2026-11-20')
        with patch.object(web.overnight_runtime,'original_scan',return_value={
                'status':'data_unavailable','candidates':[],'requirements':[]}) as original:
            self.assertEqual(self.request('GET','/api/overnight/scan?date=2026-11-20&mode=1m')[0],200)
            original.assert_called_once()
        self.assertEqual(self.request('GET','/api/overnight/scan?date=2026-11-20&mode=bogus')[0],400)

    def test_five_monitor_status_is_cached_and_not_a_market_fetch(self):
        self.login()
        cached={'status':'market_closed','period':5,'rows':[]}
        recent={'status':'market_closed','period':1,'archive':{'rows':320,'stocks':1}}
        quotes={'status':'market_closed','rows':[],'providers':{},'usable_stocks':0}
        with patch.object(web.overnight_monitor,'read_status',return_value=cached) as read, \
                patch.object(web.overnight_collect_one,'read_status',return_value=recent) as one, \
                patch.object(web.overnight_live_quotes,'read_status',return_value=quotes) as realtime:
            code,_,body=self.request('GET','/api/overnight/status')
            self.assertEqual(code,200)
            self.assertEqual(json.loads(body)['five_monitor'],cached)
            self.assertEqual(json.loads(body)['recent_one'],recent)
            self.assertEqual(json.loads(body)['live_quotes'],quotes)
            realtime.assert_called_once_with(self.app.runtime / 'live-quotes')
            one.assert_called_once_with(self.app.runtime / 'recent-one')
            read.assert_called_once_with(self.app.runtime / 'overnight-monitor')
        code,_,page=self.request('GET','/overnight')
        self.assertEqual(code,200)
        self.assertIn(b'id="monitor-status"',page)
        self.assertIn(b'id="recent-one-status"',page)
        self.assertIn(b'id="realtime-status"',page)

    def test_strategy_home_and_peer_pages_keep_authentication(self):
        self.assertEqual(self.request('GET','/etf')[0],302)
        self.login()
        code,_,home=self.request('GET','/workspace')
        self.assertEqual(code,200)
        self.assertIn('策略工作台'.encode(),home)
        self.assertIn(b'href="/etf"',home)
        self.assertIn(b'href="/overnight"',home)
        self.assertNotIn(b'src="/app.js"',home)
        etf=self.request('GET','/etf')
        self.assertEqual(etf[0],200)
        self.assertIn(b'id="filter-plan"',etf[2])
        self.assertIn(b'aria-current="page">ETF',etf[2])

    def test_username_required_and_workspace_has_separate_landing(self):
        self.assertEqual(self.request("POST", "/api/login", {"password": self.password})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", {"username": "other", "password": self.password})[0], 401)
        status, headers, _ = self.request("GET", "/workspace")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/")
        self.assertIn('用户名'.encode(), self.request("GET", "/")[2])
        self.login()
        self.assertEqual(self.request("GET", "/workspace")[0], 200)

    def test_manual_plan_api_and_ui_removed(self):
        self.login()
        for suffix in ("", "?x=1"):
            self.assertEqual(self.request("POST", "/api/plans"+suffix, {"config":self.cfg}, {"X-CSRF-Token":self.csrf})[0],404)
        html=self.request("GET","/workspace")[2]
        for marker in (b'plan-dialog',b'new-plan',b'edit-plan',b'copy-plan'):
            self.assertNotIn(marker,html)
        self.assertEqual(len(self.app.store.all()),1)

    def test_logout_persists_across_restart_and_password_change_invalidates(self):
        self.login()
        self.assertEqual(self.request("POST","/api/logout",{}, {"X-CSRF-Token":self.csrf})[0],200)
        restarted=web.Dashboard(self.app.store.seed_config,self.root/"state","x"*48,self.encoded,False)
        self.server.RequestHandlerClass=web.handler_for(restarted)
        self.assertEqual(self.request("GET","/api/state")[0],401)
        self.login()
        changed=web.Dashboard(self.app.store.seed_config,self.root/"state","x"*48,web.password_hash("changed-password"),False)
        self.server.RequestHandlerClass=web.handler_for(changed)
        self.assertEqual(self.request("GET","/api/state")[0],401)

    def test_origin_and_host_restrictions(self):
        self.login()
        for headers in ({"Origin":""},{"Origin":"null"},{"Sec-Fetch-Site":"cross-site"}):
            self.assertEqual(self.request("POST","/api/logout",{}, {"X-CSRF-Token":self.csrf,**headers})[0],403)
        self.app.allowed_hosts={"127.0.0.1"}
        self.assertEqual(self.request("GET","/api/state",headers={"Host":"attacker.example"})[0],400)

    def test_research_account_and_audit_endpoints_private_and_csrf(self):
        for path in ("/api/account", "/api/analysis", "/api/review", "/api/evaluations"):
            self.assertEqual(self.request("GET", path)[0], 401)
        self.login()
        a={"cash":"30000","other_assets":"0","initial_capital":"76000","max_loss_fraction":.2,
           "holdings":[{"symbol":"sh513310","name":"中韩半导体","quantity":3900,"cost":"4.988","last_price":"3.69"}]}
        self.assertEqual(self.request("POST", "/api/account", {"account":a})[0],403)
        response=self.request("POST", "/api/account", {"account":a}, {"X-CSRF-Token":self.csrf})
        self.assertEqual(response[0],200)
        self.assertEqual(json.loads(self.request("GET", "/api/account")[2])["account"]["cash"],"30000")
        self.assertEqual(json.loads(self.request("GET", "/api/analysis?date=2026-11-12")[2])["status"],"not_generated")
        self.assertEqual(self.request("GET", "/api/review?date=../../etc/passwd")[0],400)
        self.assertEqual(json.loads(self.request("GET", "/api/evaluations?date=2026-11-12")[2])["items"],[])

    def test_bad_password_rate_limit(self):
        for _ in range(5):
            self.assertEqual(self.request("POST", "/api/login", {"password": "wrong"})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", {"username": "admin", "password": self.password})[0], 429)

    def test_csrf_and_cross_origin_block_writes(self):
        self.login()
        payload = {"action": "buy", "price": 3.67, "quantity": 500, "request_id": "a"*32}
        self.assertEqual(self.request("POST", "/api/fills", payload)[0], 403)
        self.assertEqual(self.request("POST", "/api/fills", payload, {"X-CSRF-Token": self.csrf, "Origin": "https://attacker.example"})[0], 403)
        self.assertIsNone(monitor.load_state(self.root/"state")["position"])

    def test_concurrent_retry_is_idempotent_and_persisted_with_history(self):
        self.login()
        payload = {"action": "buy", "price": 3.67, "quantity": 500, "request_id": "a"*32}
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda _: self.post_fill(payload), range(2)))
        self.assertEqual([r[0] for r in result], [200, 200])
        self.assertEqual(json.loads(result[0][2])["record"]["id"], json.loads(result[1][2])["record"]["id"])
        state = monitor.load_state(self.root/"state")
        self.assertEqual(len(state["history"]), 1)
        self.assertEqual(state["position"]["quantity"], 500)
        changed = {**payload, "price": 3.68}
        self.assertEqual(self.post_fill(changed)[0], 400)
        sell = {"action": "sell", "price": 3.705, "quantity": 500, "request_id": "b"*32}
        self.assertEqual(self.post_fill(sell)[0], 200)
        final = json.loads(self.request("GET", "/api/state")[2])
        self.assertIsNone(final["state"]["position"])
        self.assertEqual(final["net"], "17.100")
        self.assertEqual(len(final["history"]), 2)

    def test_logout_invalidates_old_cookie(self):
        self.login()
        self.assertEqual(self.request("POST", "/api/logout", {}, {"X-CSRF-Token": self.csrf})[0], 200)
        self.assertEqual(self.request("GET", "/api/state")[0], 401)

    def test_invalid_fill_and_reduction_without_short_are_rejected(self):
        self.login()
        base = {"action": "buy", "price": 3.67, "quantity": 500, "request_id": "a"*32}
        for change in [{"quantity": 1500}, {"quantity": 500.5}, {"price": float("nan")}, {"request_id": "short"}]:
            self.assertEqual(self.post_fill({**base, **change})[0], 400)
        self.assertEqual(self.post_fill({"action": "keep_reduction", "request_id": "b"*32})[0], 400)

    def test_web_contract_requires_request_id_even_though_shared_cli_allows_legacy(self):
        # The shared CLI keeps the legacy no-id path, but the browser entry must not.
        direct = web.Dashboard.__new__(web.Dashboard)
        direct.store = self.app.store
        base = {"action": "buy", "price": 3.67, "quantity": 500}
        for payload in (base, {**base, "request_id": None}, {**base, "request_id": ""}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                direct.apply_operation(payload)
        self.login()
        for payload in (base, {**base, "request_id": None}, {**base, "request_id": ""}):
            self.assertEqual(self.post_fill(payload)[0], 400)
        state = monitor.load_state(self.root/"state")
        self.assertIsNone(state["position"])
        self.assertFalse(state.get("history"))
        # A valid id still works through the same endpoint after the rejected calls.
        self.assertEqual(self.post_fill({**base, "request_id": "a"*32})[0], 200)
        self.assertEqual(len(monitor.load_state(self.root/"state")["history"]), 1)

    def test_fill_cannot_commit_negative_account_projection(self):
        self.login()
        account={"cash":"30000","other_assets":"0","initial_capital":"76000","max_loss_fraction":.2,
                 "holdings":[{"symbol":"sh513310","name":"ETF","quantity":100,"cost":"4.988","last_price":"3.69"}]}
        self.assertEqual(self.request('POST','/api/account',{'account':account},{'X-CSRF-Token':self.csrf})[0],200)
        for action,price in (('buy',1000),('sell',3.7)):
            self.assertEqual(self.post_fill({'action':action,'quantity':500,'price':price,'request_id':'invalid-financial-fill-123'})[0],400)
            self.assertIsNone(monitor.load_state(self.root/'state')['position'])
            self.assertFalse(monitor.load_state(self.root/'state').get('history'))
            self.assertEqual(self.request('GET','/api/state')[0],200)
        self.assertEqual(self.app.store.db.status()['counts']['trade_fills'],0)
        self.assertEqual(self.request('POST','/api/account',{'account':account,'revision':1},{'X-CSRF-Token':self.csrf})[0],200)
        # Reusing an ID from a rejected request is safe; no phantom idempotency record.
        self.assertEqual(self.post_fill({'action':'buy','quantity':100,'price':3.67,'request_id':'invalid-financial-fill-123'})[0],200)

    def test_disconnected_clients_do_not_trigger_second_error_response(self):
        from unittest.mock import Mock
        for failing_stage in ('end_headers','write'):
            handler=web.handler_for(self.app).__new__(web.handler_for(self.app))
            handler.send_response=Mock();handler.send_header=Mock();handler.end_headers=Mock()
            handler.wfile=Mock()
            target=handler.end_headers if failing_stage=='end_headers' else handler.wfile.write
            target.side_effect=BrokenPipeError('client disconnected')
            handler.send(200,{'ok':True})
            handler.send_response.assert_called_once_with(200)
            self.assertTrue(handler.close_connection)

    def test_evaluation_summary_is_bounded_but_original_evidence_is_preserved(self):
        self.login()
        at=datetime.now(monitor.CN).replace(hour=10,minute=0,second=0,microsecond=0).isoformat()
        evidence={'at':at,'symbol':self.cfg['symbol'],'config':self.cfg,
                  'report':{'status':'watching','price':3.69,'score':60,'events':[],'reasons':[], 'research_policy':{'large':'x'*100000}},
                  'feeds':{'etf':{'price':3.69,'quote_at':at,'source':'test','bars':[],'raw':'x'*100000}}}
        self.app.store.db.append_evaluation(self.root/'state',evidence)
        status,_,raw=self.request('GET','/api/evaluations?date='+self.cfg['plan_date'])
        self.assertEqual(status,200);self.assertLess(len(raw),5000)
        item=json.loads(raw)['items'][0]
        self.assertNotIn('feeds',item);self.assertNotIn('research_policy',item['report'])
        original=self.app.store.db.journal(self.root/'state'/'evaluations'/(self.cfg['plan_date']+'.jsonl'))[0]
        self.assertEqual(len(original['feeds']['etf']['raw']),100000)

    def test_session_tampering_expiry_and_secure_cookie(self):
        token, _ = web.make_session("k"*32, now=100)
        self.assertIsNotNone(web.read_session(token, "k"*32, now=101))
        self.assertIsNone(web.read_session(token+"x", "k"*32, now=101))
        self.assertIsNone(web.read_session(token, "k"*32, now=50000))
        self.app.secure_cookie = True
        _, headers, _ = self.request("POST", "/api/login", {"username": "admin", "password": self.password})
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_live_tail_is_private_and_independent_of_history_scan(self):
        self.assertEqual(self.request('GET','/api/overnight/status')[0],401)
        self.login()
        directory=self.app.runtime/'live-tail'
        directory.mkdir(parents=True)
        directory.joinpath('status.json').write_text(json.dumps({
            'day':datetime.now(monitor.CN).date().isoformat(), 'status':'data_unavailable',
            'at':datetime.now(monitor.CN).isoformat(),'candidates':[],
            'reason':'当日分钟源不足','delivery':{'status':'unknown'}}))
        with patch.object(web.overnight_runtime,'dashboard_status',return_value={'status':{}}), \
             patch.object(web.overnight_five,'status',return_value={}):
            code,_,raw=self.request('GET','/api/overnight/status')
        self.assertEqual(code,200)
        result=json.loads(raw)['live_tail']
        self.assertEqual(result['status'],'data_unavailable')
        self.assertEqual(result['reason'],'当日分钟源不足')
        self.assertEqual(result['delivery']['status'],'unknown')


if __name__ == "__main__":
    unittest.main()
