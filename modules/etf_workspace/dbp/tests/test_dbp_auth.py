"""DBP and the workspace use distinct cookie scopes and the same revocation authority."""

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
        self.main = self.start(workspace.DashboardHTTPServer(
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
        return workspace.Dashboard(
            workspace.monitor.DEFAULT_CONFIG, self.root / "main", self.secret,
            password, secure_cookie=True, username=self.user,
        )

    def dbp_server(self, password):
        return self.start(server.make_server(
            port=0, runtime=self.root / "dbp", secret=self.secret, password_hash=password,
            workspace_port=self.main.server_port, secure_cookie=True,
        ))

    def request(self, httpd, action, cookie="", csrf="", **headers):
        path = ("/api/" if httpd is self.main else "/dbp/api/dbp/") + action
        method = "POST" if action in ("login", "logout") else "GET"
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
        dbp, _ = self.login(self.dbp)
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

    def test_workspace_revocation_and_password_change_invalidate_shared_session(self):
        shared, csrf = self.login(self.main)
        self.assertEqual(self.request(self.main, "logout", shared, csrf)[0], 200)
        self.assertEqual(self.request(self.dbp, "status", shared)[0], 401)
        local, local_csrf = self.login(self.dbp)
        both = shared + "; " + local
        self.assertEqual(self.request(self.dbp, "session", both)[1]["csrf"], local_csrf)
        self.assertEqual(self.request(self.dbp, "logout", both, local_csrf)[0], 200)
        self.assertEqual(self.request(self.dbp, "status", local)[0], 401)

        shared, _ = self.login(self.main)
        local, _ = self.login(self.dbp)
        self.main.RequestHandlerClass = workspace.handler_for(self.dashboard(self.replacement))
        self.assertEqual(self.request(self.dbp, "status", shared)[0], 401)
        self.assertEqual(self.request(self.dbp_server(self.replacement), "status", local)[0], 401)

    def test_failed_shared_logout_is_not_reported_as_success(self):
        shared, csrf = self.login(self.main)
        with patch.object(workspace.Dashboard, "revoke_session", side_effect=OSError("unavailable")):
            status, _, cookies = self.request(self.dbp, "logout", shared, csrf)
        self.assertEqual(status, 503)
        self.assertEqual(cookies, [])
        self.assertEqual(self.request(self.dbp, "status", shared)[0], 200)
