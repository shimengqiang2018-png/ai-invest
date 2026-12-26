#!/usr/bin/env python3
"""Private strategy workspace: login, strategy overview and stock browser.

The ETF trading desk and its intraday dashboard have been retired. DBP has its
own service at ``/dbp/``; this host only keeps the shared sign-in, the strategy
overview and the read-only stock data browser. The module keeps its original
file name because installed units point at it.
"""
from __future__ import annotations

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]


import argparse
import base64
from collections import defaultdict, deque
from datetime import datetime
import hashlib
import hmac
from http.cookies import SimpleCookie
from http.cookies import CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit, parse_qs
from zoneinfo import ZoneInfo

from modules.overnight import stock_browser
from tools import service_logging

STATIC = Path(__file__).resolve().parent / "static"
OVERNIGHT_STATIC = Path(__file__).resolve().parents[1] / "overnight/static"
CN = ZoneInfo("Asia/Shanghai")


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return f"pbkdf2_sha256$200000${salt}${digest}"


def verify_password(password, encoded):
    try:
        algorithm, count, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256" or int(count) != 200_000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(count)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def make_session(secret, now=None, username="admin", auth_version=None):
    payload = {"exp": int((now or time.time()) + 12*3600), "csrf": secrets.token_hex(24),
               "username": username, "auth_version": auth_version}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + signature, payload


def read_session(token, secret, now=None):
    try:
        if not isinstance(token, str) or len(token) > 2048:
            return None
        body, signature = token.split(".")
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload["exp"] <= (now or time.time()) or not isinstance(payload["csrf"], str):
            return None
        return payload
    except (ValueError, KeyError, TypeError):
        return None


def read_document(path, default=None):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return default


def write_document(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))
    os.replace(temporary, path)


class Workspace:
    """Shared sign-in authority plus the read-only portfolio workspace pages."""

    def __init__(self, runtime, secret, encoded_password, secure_cookie=True, username="admin"):
        if len(secret) < 32 or not encoded_password.startswith("pbkdf2_sha256$200000$"):
            raise ValueError("需要独立的会话密钥和PBKDF2登录密码哈希")
        if not isinstance(username, str) or not 1 <= len(username) <= 64:
            raise ValueError("登录用户名无效")
        self.runtime = Path(runtime)
        self.secret = secret
        self.encoded_password = encoded_password
        self.auth_version = hashlib.sha256(encoded_password.encode()).hexdigest()
        self.username = username
        self.secure_cookie = secure_cookie
        self.allowed_hosts = (
            set(os.environ.get("INTRADAY_WEB_ALLOWED_HOSTS",
                               "8.133.225.219,127.0.0.1,localhost").split(","))
            if secure_cookie else None
        )
        self.lock = threading.Lock()
        self.login_attempts = defaultdict(deque)
        self.revoked = {}

    def revocation_path(self, csrf):
        return self.runtime / "auth/revoked" / (hashlib.sha256(csrf.encode()).hexdigest() + ".json")

    def session_allowed(self, session):
        if session.get("auth_version") != self.auth_version:
            return False
        with self.lock:
            if session["csrf"] in self.revoked:
                return False
        return not read_document(self.revocation_path(session["csrf"]))

    def revoke_session(self, session):
        write_document(self.revocation_path(session["csrf"]), {
            "exp": session["exp"], "revoked_at": datetime.now(CN).isoformat(),
        })
        with self.lock:
            self.revoked[session["csrf"]] = session["exp"]
            self.revoked = {k: v for k, v in self.revoked.items() if v > time.time()}


def handler_for(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "AI-Invest"
        sys_version = ""

        def log_message(self, fmt, *args):
            # 请求日志只保留方法、路径和状态码；查询参数可能带令牌，不写日志。
            logging.getLogger("ai_invest.web").info(
                "web %s %s %s", self.command, urlsplit(self.path).path,
                args[1] if len(args) > 1 else "")

        def send(self, status, data, content_type="application/json; charset=utf-8", extra=None):
            raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode() if isinstance(data, dict) else data
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True
                return

        def session(self):
            try:
                cookies = SimpleCookie(self.headers.get("Cookie", ""))
                session = read_session(cookies["intraday_session"].value, app.secret)
                if session and session.get("username") != app.username:
                    return None
                if session and not app.session_allowed(session):
                    return None
                return session
            except (KeyError, ValueError, CookieError, OSError):
                return None

        def valid_host(self):
            try:
                host = urlsplit("//" + self.headers.get("Host", "")).hostname
                return bool(host) and (app.allowed_hosts is None or host in app.allowed_hosts)
            except ValueError:
                return False

        def same_origin(self):
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return False
            origin = self.headers.get("Origin")
            if not origin or origin == "null":
                return False
            try:
                value = urlsplit(origin)
            except ValueError:
                return False
            return value.scheme == ("https" if app.secure_cookie else "http") and value.netloc == self.headers.get("Host", "")

        def do_GET(self):
            if not self.valid_host():
                return self.send(400, {"error": "请求Host无效"})
            path = urlsplit(self.path).path
            if path == "/healthz":
                return self.send(200, {"ok": True})
            if path in {"/workspace", "/stocks"} and not self.session():
                return self.send(302, b"", "text/plain", {"Location": "/"})
            if path in {"/stocks", "/stocks.js", "/stocks.css"}:
                name = "stocks.html" if path == "/stocks" else path[1:]
                mime = "text/html" if path == "/stocks" else "text/css" if path.endswith(".css") else "text/javascript"
                return self.send(200, (OVERNIGHT_STATIC / name).read_bytes(), mime + "; charset=utf-8")
            if path in {"/", "/workspace", "/landing.js", "/theme.js", "/styles.css", "/ui-shell.js", "/ui-v2.css", "/favicon.svg"}:
                name = "landing.html" if path == "/" else "strategies.html" if path == "/workspace" else path[1:]
                types = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8",
                         "css": "text/css; charset=utf-8", "svg": "image/svg+xml"}
                return self.send(200, (STATIC / name).read_bytes(), types[name.rsplit(".", 1)[1]])
            session = self.session()
            if not session:
                return self.send(401, {"error": "请先登录"})
            if path == "/api/session":
                return self.send(200, {"csrf": session["csrf"], "username": app.username})
            if path in {"/api/stocks", "/api/stocks/detail", "/api/stocks/bars"}:
                try:
                    params = {key: values[-1] for key, values in parse_qs(urlsplit(self.path).query).items()}
                    method = {"/api/stocks": stock_browser.list_stocks,
                              "/api/stocks/detail": stock_browser.stock_detail,
                              "/api/stocks/bars": stock_browser.stock_bars}[path]
                    return self.send(200, method(params))
                except ValueError as exc:
                    return self.send(400, {"error": str(exc)})
                except (OSError, sqlite3.Error):
                    return self.send(503, {"error": "股票数据暂不可读，请稍后重试"})
            return self.send(404, {"error": "页面不存在"})

        def do_POST(self):
            if not self.valid_host():
                return self.send(400, {"error": "请求Host无效"})
            if urlsplit(self.path).path not in {"/api/login", "/api/logout"}:
                return self.send(404, {"error": "接口不存在"})
            if not self.same_origin():
                return self.send(403, {"error": "请求来源不匹配"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192 or self.headers.get_content_type() != "application/json":
                    return self.send(400, {"error": "需要有效JSON请求"})
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError()
            except (ValueError, TypeError):
                return self.send(400, {"error": "请求格式错误"})
            path = urlsplit(self.path).path
            if path == "/api/login":
                ip = self.headers.get("X-Real-IP", self.client_address[0])
                with app.lock:
                    attempts = app.login_attempts[ip]
                    while attempts and attempts[0] < time.time() - 300:
                        attempts.popleft()
                    if len(attempts) >= 5:
                        return self.send(429, {"error": "尝试次数过多，请5分钟后再试"})
                    attempts.append(time.time())
                    if len(app.login_attempts) > 2048:
                        for key in list(app.login_attempts):
                            if key != ip and (not app.login_attempts[key] or app.login_attempts[key][-1] < time.time() - 300):
                                del app.login_attempts[key]
                password = payload.get("password", "")
                username = payload.get("username", "")
                password_ok = isinstance(password, str) and len(password) <= 256 and verify_password(password, app.encoded_password)
                if not password_ok or not isinstance(username, str) or not hmac.compare_digest(username.encode(), app.username.encode()):
                    return self.send(401, {"error": "用户名或密码不正确"})
                token, session = make_session(app.secret, username=app.username, auth_version=app.auth_version)
                cookie = f"intraday_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200"
                if app.secure_cookie:
                    cookie += "; Secure"
                return self.send(200, {"csrf": session["csrf"], "username": app.username}, extra={"Set-Cookie": cookie})
            session = self.session()
            if not session or not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), session["csrf"]):
                return self.send(403, {"error": "登录已失效，请重新登录"})
            if path == "/api/logout":
                try:
                    app.revoke_session(session)
                except OSError:
                    return self.send(503, {"error": "退出状态暂不可保存，请重试"})
                return self.send(200, {"ok": True}, extra={"Set-Cookie": "intraday_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/"})
            return self.send(404, {"error": "接口不存在"})
    return Handler


class WorkspaceHTTPServer(ThreadingHTTPServer):
    """Bound handler threads and stalled sockets behind the reverse proxy."""
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(10)
        return request, address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    log = service_logging.setup("web")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=Path(__file__).resolve().parent / "data/runtime")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--insecure-local", action="store_true", help="仅本地HTTP测试时关闭Secure Cookie")
    args = parser.parse_args()
    log.info("start port=%s runtime=%s", args.port, args.runtime)
    app = Workspace(args.runtime, os.environ.get("INTRADAY_WEB_SESSION_SECRET", ""),
                    os.environ.get("INTRADAY_WEB_PASSWORD_HASH", ""), not args.insecure_local,
                    username=os.environ.get("INTRADAY_WEB_USERNAME", "admin"))
    server = WorkspaceHTTPServer(("127.0.0.1", args.port), handler_for(app))
    log.info("workspace listening 127.0.0.1:%s; authentication required", args.port)
    try:
        server.serve_forever()
    except BaseException as exc:
        log.exception("web server failed error=%s", service_logging.exception_text(exc))
        raise
    finally:
        server.server_close()
        log.info("stopped")


if __name__ == "__main__":
    main()
