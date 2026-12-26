"""DBP exposes its own login and session; no workspace SSO host is required."""

import http.client
import json
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from modules.etf_workspace.dbp import server


class SessionTests(unittest.TestCase):
    secret = "test-session-" * 4
    user = "operator"
    password = "dbp-test-only"
    credentials = {"username": user, "password": password}

    @classmethod
    def setUpClass(cls):
        cls.encoded = server.password_hash(cls.password)
        cls.replacement = server.password_hash("new-test-password")

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.dbp = self.dbp_server(self.encoded)

    def start(self, httpd):
        thread = threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd

    def dbp_server(self, password):
        return self.start(server.make_server(
            port=0, runtime=self.root / "dbp", secret=self.secret, password_hash=password,
            username=self.user, secure_cookie=True,
        ))

    def request(self, httpd, action, cookie="", csrf="", payload=None, **headers):
        path = "/dbp/api/dbp/" + action
        method = "POST" if action in ("login", "logout") else "GET"
        if method == "POST":
            headers.setdefault("Content-Type", "application/json")
        data = payload if payload is not None else (self.credentials if action == "login" else {})
        body = json.dumps(data) if method == "POST" else None
        with closing(http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)) as conn:
            conn.request(method, path, body, {"Cookie": cookie, "X-CSRF-Token": csrf, **headers})
            response = conn.getresponse()
            return response.status, json.load(response), response.headers.get_all("Set-Cookie", [])

    def login(self, httpd):
        code, payload, cookies = self.request(httpd, "login")
        self.assertEqual(code, 200)
        return cookies[0].split(";")[0], payload["csrf"]

    def authenticated(self, httpd, cookie):
        return self.request(httpd, "session", cookie)[1]["authenticated"]

    def test_login_session_logout_and_revocation_survive_restart(self):
        cookie, csrf = self.login(self.dbp)
        status, payload, _ = self.request(self.dbp, "session", cookie)
        self.assertEqual(status, 200)
        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["csrf"], csrf)

        self.assertEqual(self.request(self.dbp, "logout", cookie, "wrong")[0], 403)
        self.assertTrue(self.authenticated(self.dbp, cookie))
        status, _, expired = self.request(self.dbp, "logout", cookie, csrf)
        self.assertEqual(status, 200)
        self.assertEqual(len(expired), 1)
        self.assertIn("Max-Age=0", expired[0])
        self.assertFalse(self.authenticated(self.dbp, cookie))
        restarted = self.dbp_server(self.encoded)
        self.assertFalse(self.authenticated(restarted, cookie))

    def test_password_change_invalidates_session(self):
        cookie, _ = self.login(self.dbp)
        self.assertTrue(self.authenticated(self.dbp, cookie))
        restarted = self.dbp_server(self.replacement)
        self.assertFalse(self.authenticated(restarted, cookie))

    def test_wrong_password_and_unknown_user_are_rejected(self):
        for payload in (
            {"username": self.user, "password": "wrong"},
            {"username": "another", "password": self.password},
            {"username": self.user},
        ):
            with self.subTest(payload=payload):
                status, body, cookies = self.request(self.dbp, "login", payload=payload)
                self.assertEqual(status, 401)
                self.assertEqual(body["error"], "invalid_credentials")
                self.assertEqual(cookies, [])

    def test_login_cookie_flags(self):
        _, _, cookies = self.request(self.dbp, "login")
        cookie = cookies[0]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Path=/dbp", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("Max-Age=43200", cookie)

    def test_tampered_cookie_is_not_authenticated(self):
        cookie, _ = self.login(self.dbp)
        self.assertFalse(self.authenticated(self.dbp, cookie + "x"))


if __name__ == "__main__":
    unittest.main()
