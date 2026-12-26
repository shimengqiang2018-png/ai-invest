"""Both login entry points use the workspace session and revocation authority."""

import http.client
import json
import os
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from modules.etf_workspace import intraday_web as workspace
from modules.etf_workspace.dbp import server


class SessionTests(unittest.TestCase):
    secret = "test-session-" * 4
    user = "operator"
    credentials = {"username": user, "password": "dbp-test-only"}

    @classmethod
    def setUpClass(cls):
        cls.encoded = workspace.password_hash(cls.credentials["password"])
        cls.replacement = workspace.password_hash("new-test-password")

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, INTRADAY_WEB_USERNAME=self.user,
                                     INTRADAY_WEB_ALLOWED_HOSTS="127.0.0.1"))
        self.main = self.start(workspace.WorkspaceHTTPServer(
            ("127.0.0.1", 0), workspace.handler_for(self.dashboard(self.encoded))
        ))
        self.dbp = self.dbp_server(self.encoded)

    def start(self, httpd):
        thread = threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd

    def dashboard(self, password):
        return workspace.Workspace(
            self.root / "main", self.secret, password,
            secure_cookie=True, username=self.user,
        )

    def dbp_server(self, password):
        return self.start(server.make_server(
            port=0, runtime=self.root / "dbp", secret=self.secret, password_hash=password,
            workspace_port=self.main.server_port, secure_cookie=True,
        ))

    def request(self, httpd, action, cookie="", csrf="", **headers):
        path = ("/api/" if httpd is self.main else "/dbp/api/dbp/") + action
        method = "POST" if action in ("login", "logout", "fills", "orders/1") else "GET"
        if method == "POST":
            headers.setdefault("Origin", f"https://127.0.0.1:{httpd.server_port}")
            headers["Content-Type"] = "application/json"
        body = json.dumps(self.credentials if action == "login" else {}) if method == "POST" else None
        with closing(http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)) as conn:
            conn.request(method, path, body, {"Cookie": cookie, "X-CSRF-Token": csrf, **headers})
            response = conn.getresponse()
            return response.status, json.load(response), response.headers.get_all("Set-Cookie", [])

    def login(self, httpd):
        code, payload, cookies = self.request(httpd, "login")
        self.assertEqual(code, 200)
        return cookies[0].split(";")[0], payload["csrf"]

    def test_shared_logout_checks_origin_and_revokes_both_cookies_across_restarts(self):
        dbp = "dbp_session=" + server.make_session(self.dbp.local_secret, username=self.user)[0]
        shared, csrf = self.login(self.main)
        both = shared + "; " + dbp
        self.assertEqual(self.request(self.dbp, "session", both)[1]["csrf"], csrf)
        self.assertEqual(self.request(self.dbp, "logout", both, "wrong")[0], 403)
        self.assertEqual(self.request(self.dbp, "logout", both, csrf, Origin="null")[0], 403)
        self.assertEqual(self.request(self.main, "session", shared)[0], 200)

        status, _, expired = self.request(self.dbp, "logout", both, csrf)
        self.assertEqual(status, 200)
        self.assertEqual(len(expired), 2)
        self.assertTrue(all("Max-Age=0" in header for header in expired))
        self.main.RequestHandlerClass = workspace.handler_for(self.dashboard(self.encoded))
        self.assertEqual(self.request(self.main, "session", shared)[0], 401)
        restarted = self.dbp_server(self.encoded)
        self.assertEqual(self.request(restarted, "status", both)[0], 401)

    def test_dbp_login_opens_overview_and_workspace_logout_cannot_fall_back(self):
        code, data, cookies = self.request(self.dbp, "login")
        self.assertEqual(code, 200)
        for flag in ("intraday_session=", "Path=/;", "Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(flag, cookies[0])
        self.assertIn("dbp_session=; Path=/dbp;", cookies[1])
        self.assertIn("Max-Age=0", cookies[1])
        shared = cookies[0].split(";")[0]
        legacy = "dbp_session=" + server.make_session(self.dbp.local_secret, username=self.user)[0]
        both = shared + "; " + legacy
        with closing(http.client.HTTPConnection("127.0.0.1", self.main.server_port)) as conn:
            conn.request("GET", "/workspace", headers={"Cookie": shared})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b'id="strategy-dbp-title"', response.read())
        self.assertEqual(self.request(self.dbp, "session", both)[1]["csrf"], data["csrf"])
        self.assertEqual(self.request(self.main, "logout", shared, data["csrf"])[0], 200)
        for cookie in (shared, both, legacy):
            self.assertEqual(self.request(self.dbp, "status", cookie)[0], 401)

    def test_shared_login_enforces_origin_host_and_one_attempt_budget(self):
        for headers, code in [({"Origin": "null"}, 403), ({"Host": "external.invalid"}, 400),
                              ({"Sec-Fetch-Site": "cross-site"}, 403)]:
            self.assertEqual(self.request(self.dbp, "login", **headers)[0], code)
        with patch.object(self, "credentials", {"username": self.user, "password": "wrong"}):
            for _ in range(5):
                self.assertEqual(self.request(self.dbp, "login", **{"X-Real-IP": "192.0.2.1"})[0], 401)
        self.assertEqual(self.request(self.main, "login", **{"X-Real-IP": "192.0.2.1"})[0], 429)
        self.assertEqual(self.request(self.dbp, "login", **{"X-Real-IP": "192.0.2.2"})[0], 200)

    def test_password_rotation_and_unavailable_authority_fail_closed(self):
        shared, _ = self.login(self.dbp)
        self.main.RequestHandlerClass = workspace.handler_for(self.dashboard(self.replacement))
        self.assertEqual(self.request(self.dbp, "status", shared)[0], 401)
        self.assertEqual(self.request(self.dbp, "login")[0], 401)
        with patch.object(server.Handler, "_workspace", return_value=(503, {}, "")):
            self.assertEqual(self.request(self.dbp, "login")[::2], (503, []))
            self.assertEqual(self.request(self.dbp, "status", shared)[0], 401)

    def test_shared_credentials_do_not_allow_manual_fills_or_order_changes(self):
        token, csrf = self.login(self.dbp)
        for action in ("fills", "orders/1"):
            status, body, _ = self.request(self.dbp, action, token, csrf)
            self.assertEqual((status, body), (403, {"error": "paper_only"}))

    def test_standalone_mode_keeps_revocation_and_password_binding(self):
        def standalone(encoded):
            return self.start(server.make_server(
                port=0, runtime=self.root / "standalone", secret=self.secret,
                password_hash=encoded, workspace_port=0,
            ))
        local = standalone(self.encoded)
        cookie, csrf = self.login(local)
        self.assertTrue(cookie.startswith("dbp_session="))
        self.assertEqual(self.request(local, "status", cookie)[0], 200)
        self.assertEqual(self.request(standalone(self.replacement), "status", cookie)[0], 401)
        self.assertEqual(self.request(local, "logout", cookie, csrf)[0], 200)
        self.assertEqual(self.request(standalone(self.encoded), "status", cookie)[0], 401)

    def test_failed_shared_logout_is_not_reported_as_success(self):
        shared, csrf = self.login(self.main)
        with patch.object(workspace.Workspace, "revoke_session", side_effect=OSError("unavailable")):
            status, _, cookies = self.request(self.dbp, "logout", shared, csrf)
        self.assertEqual(status, 503)
        self.assertEqual(cookies, [])
        self.assertEqual(self.request(self.dbp, "status", shared)[0], 200)
