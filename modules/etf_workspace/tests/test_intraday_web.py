"""Workspace host regression tests: shared login, overview and stock browser.

The ETF trading desk routes, APIs and assets must stay gone.
"""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import modules.etf_workspace.intraday_web as web


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "test-only-not-a-real-password"
        cls.encoded = web.password_hash(cls.password)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = web.Workspace(self.root / "state", "x" * 48, self.encoded, False)
        self.server = web.WorkspaceHTTPServer(("127.0.0.1", 0), web.handler_for(self.app))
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
        h = {"Cookie": self.cookie,
             "Origin": ("https" if self.app.secure_cookie else "http") + f"://127.0.0.1:{self.server.server_port}",
             **(headers or {})}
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
        for path in ("/workspace", "/stocks"):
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
        self.assertEqual(self.request("GET", "/api/session")[0], 401)
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/../.env")[0], 401)
        self.login()
        self.assertEqual(self.request("GET", "/../.env")[0], 404)
        status, _, raw = self.request("GET", "/api/session")
        self.assertEqual(status, 200)
        self.assertNotIn(self.encoded.encode(), raw)
        self.assertNotIn(b"SESSION_SECRET", raw)

    def test_removed_trading_desk_has_no_page_asset_or_endpoint(self):
        self.assertEqual(self.request("GET", "/etf")[0], 401)
        self.login()
        for path in ("/etf", "/app.js", "/etf-pool.js", "/etf-pool.css", "/api/state",
                     "/api/analysis", "/api/review", "/api/evaluations", "/api/account"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", "/api/fills", {}, {"X-CSRF-Token": self.csrf})[0], 404)
        self.assertEqual(self.request("POST", "/api/account", {}, {"X-CSRF-Token": self.csrf})[0], 404)
        self.assertEqual(self.request("POST", "/api/plans", {})[0], 404)
        page = self.request("GET", "/workspace")[2]
        self.assertNotIn(b"/etf", page)
        self.assertNotIn("ETF交易台".encode(), page)
        self.assertNotIn(b"src=\"/app.js\"", page)

    def test_strategy_home_keeps_only_dbp_and_stock_browser(self):
        self.login()
        code, _, home = self.request("GET", "/workspace")
        self.assertEqual(code, 200)
        self.assertIn("策略工作台".encode(), home)
        self.assertIn(b'href="/dbp/"', home)
        self.assertIn(b'href="/stocks"', home)
        self.assertNotIn(b'href="/etf"', home)
        self.assertNotIn(b"/overnight", home)
        self.assertIn(b'id="strategy-dbp-title"', home)
        self.assertNotIn(b'id="strategy-etf-title"', home)
        landing = self.request("GET", "/")[2]
        self.assertIn("DBP".encode(), landing)
        self.assertNotIn("ETF交易台".encode(), landing)

    def test_username_required_and_landing_keeps_login(self):
        self.assertEqual(self.request("POST", "/api/login", {"password": self.password})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", {"username": "other", "password": self.password})[0], 401)
        status, headers, _ = self.request("GET", "/workspace")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/")
        self.assertIn('用户名'.encode(), self.request("GET", "/")[2])
        self.login()
        self.assertEqual(self.request("GET", "/workspace")[0], 200)

    def test_logout_persists_across_restart_and_password_change_invalidates(self):
        self.login()
        self.assertEqual(self.request("POST", "/api/logout", {}, {"X-CSRF-Token": self.csrf})[0], 200)
        restarted = web.Workspace(self.root / "state", "x" * 48, self.encoded, False)
        self.server.RequestHandlerClass = web.handler_for(restarted)
        self.assertEqual(self.request("GET", "/api/session")[0], 401)
        self.login()
        changed = web.Workspace(self.root / "state", "x" * 48, web.password_hash("changed-password"), False)
        self.server.RequestHandlerClass = web.handler_for(changed)
        self.assertEqual(self.request("GET", "/api/session")[0], 401)

    def test_origin_and_host_restrictions(self):
        self.login()
        for headers in ({"Origin": ""}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.request("POST", "/api/logout", {}, {"X-CSRF-Token": self.csrf, **headers})[0], 403)
        self.app.allowed_hosts = {"127.0.0.1"}
        self.assertEqual(self.request("GET", "/api/session", headers={"Host": "attacker.example"})[0], 400)

    def test_csrf_and_cross_origin_block_writes(self):
        self.login()
        self.assertEqual(self.request("POST", "/api/logout", {})[0], 403)
        self.assertEqual(self.request("POST", "/api/logout", {}, {"X-CSRF-Token": self.csrf,
                                                                    "Origin": "https://attacker.example"})[0], 403)
        self.assertEqual(self.request("GET", "/api/session")[0], 200)

    def test_bad_password_rate_limit(self):
        for _ in range(5):
            self.assertEqual(self.request("POST", "/api/login", {"password": "wrong"})[0], 401)
        self.assertEqual(self.request("POST", "/api/login", {"username": "admin", "password": self.password})[0], 429)

    def test_disconnected_clients_do_not_trigger_second_error_response(self):
        for failing_stage in ("end_headers", "write"):
            handler = web.handler_for(self.app).__new__(web.handler_for(self.app))
            handler.send_response = Mock()
            handler.send_header = Mock()
            handler.end_headers = Mock()
            handler.wfile = Mock()
            target = handler.end_headers if failing_stage == "end_headers" else handler.wfile.write
            target.side_effect = BrokenPipeError("client disconnected")
            handler.send(200, {"ok": True})
            handler.send_response.assert_called_once_with(200)
            self.assertTrue(handler.close_connection)

    def test_session_tampering_expiry_and_secure_cookie(self):
        token, _ = web.make_session("k" * 32, now=100)
        self.assertIsNotNone(web.read_session(token, "k" * 32, now=101))
        self.assertIsNone(web.read_session(token + "x", "k" * 32, now=101))
        self.assertIsNone(web.read_session(token, "k" * 32, now=50000))
        self.app.secure_cookie = True
        _, headers, _ = self.request("POST", "/api/login", {"username": "admin", "password": self.password})
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])


if __name__ == "__main__":
    unittest.main()
