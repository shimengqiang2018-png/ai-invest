#!/usr/bin/env python3
"""ETF DBP dashboard backend. Standard library only; no broker order API."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

if __package__ in (None, ""):
    sys.path[:0] = [
        str(Path(__file__).resolve().parents[3]),
        str(Path(__file__).resolve().parents[3] / "tools"),
    ]

from modules.etf_workspace.intraday_web import (
    expire_dbp_cookie, make_session, password_hash, read_session, shared_cookie, verify_password,
)
from modules.etf_workspace.dbp import account, audit, data  # noqa: E402
from modules.etf_workspace.dbp.store import Store, now_cn, now_iso
from modules.etf_workspace.dbp.readiness import readiness  # noqa: E402
from modules.etf_workspace.dbp.strategy import factors, reference  # noqa: E402
from tools.service_logging import exception_text  # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "dbp_session"
POOL_META = (
    ("510300", "沪深300ETF", "A股宽基"),
    ("510500", "中证500ETF", "A股宽基"),
    ("159915", "创业板ETF", "A股宽基"),
    ("510880", "上证红利ETF", "A股宽基"),
    ("513500", "标普500ETF", "海外"),
    ("513100", "纳指ETF", "海外"),
    ("159941", "纳指ETF(广发)", "海外"),
    ("513030", "德国ETF", "海外"),
    ("513520", "日经ETF", "海外"),
    ("159920", "恒生ETF", "海外"),
    ("518880", "黄金ETF", "商品"),
    ("159985", "豆粕ETF", "商品"),
    ("511010", "国债ETF", "债券"),
    ("511220", "城投债ETF", "债券"),
    ("511260", "十年国债ETF", "债券"),
)


def pool_info():
    return [dict(symbol=code, name=name, group=group) for code, name, group in POOL_META]


def session_hash(session):
    return hashlib.sha256(session["csrf"].encode()).hexdigest()


def csrf_matches(session, token):
    return bool(session and token and token.isascii() and hmac.compare_digest(token, session["csrf"]))


class Handler(BaseHTTPRequestHandler):
    server_version = "ETFDBP/1.0"

    def log_message(self, fmt, *args):
        # Never log cookies, query strings, headers or user-provided request bodies.
        if len(args) >= 2 and str(args[1]).isdigit() and int(args[1]) >= 400:
            path = urlsplit(getattr(self, "path", "") or "").path
            audit.log(
                "http_error",
                status=int(args[1]),
                method=getattr(self, "command", ""),
                path=path[:200],
            )

    # ---- helpers ----
    @property
    def store(self):
        return self.server.store

    def _cookies(self):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return {}
        return {name: item.value for name, item in jar.items()}

    def _workspace(self, action, token="", body=None):
        """Keep login limits, origin checks and durable revocation at the same authority."""
        headers = {"Host": self.headers.get("Host", "")}
        if token:
            headers["Cookie"] = "intraday_session=" + token
        if body is not None:
            for name in ("Content-Type", "X-CSRF-Token", "Origin", "Sec-Fetch-Site", "X-Real-IP"):
                if name in self.headers:
                    headers[name] = self.headers[name]
        try:
            # Fixed loopback target. Never follow redirects or use a proxy for credentials.
            with closing(http.client.HTTPConnection("127.0.0.1", self.server.workspace_port, timeout=3)) as conn:
                conn.request("GET" if body is None else "POST", "/api/" + action, body, headers)
                response = conn.getresponse()
                result = json.loads(response.read(8192))
                if isinstance(result, dict):
                    cookies = SimpleCookie()
                    if action == "login" and response.status == 200:
                        for value in response.headers.get_all("Set-Cookie", []):
                            cookies.load(value)
                        token = cookies["intraday_session"].value
                    return response.status, result, token
        except (OSError, ValueError, KeyError, CookieError, http.client.HTTPException):
            pass
        return 503, {"error": "工作台登录服务暂不可用，请重试"}, ""

    def shared_auth(self, action):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError()
        except ValueError:
            return self.send_json(400, {"error": "bad_json"})
        token = ""
        if action == "logout":
            token = self._cookies().get("intraday_session")
            session = read_session(token, self.server.secret)
            if not csrf_matches(session, self.headers.get("X-CSRF-Token", "")):
                return self.send_json(403, {"error": "csrf"})
        status, result, token = self._workspace(action, token, self.rfile.read(length))
        if status in (400, 401, 403, 429):
            return self.send_json(status, result)
        if action == "login":
            session = read_session(token, self.server.secret)
            if (status != 200 or not session or session.get("username") != self.server.username
                    or result.get("username") != self.server.username or result.get("csrf") != session["csrf"]):
                return self.send_json(503, {"error": "工作台登录服务暂不可用，请重试"})
        else:
            if status != 200 or result.get("ok") is not True:
                return self.send_json(503, {"error": "工作台退出失败，请重试"})
            token = ""
        secure = self.server.secure_cookie
        return self.send_json(200, {**result, "ok": True},
                              cookies=[shared_cookie(token, secure), expire_dbp_cookie(secure)])

    def _local_session(self, cookies):
        session = read_session(cookies.get(SESSION_COOKIE), self.server.local_secret)
        if not session or session.get("username") != self.server.username:
            return None
        with self.store.connect() as conn:
            revoked = conn.execute(
                "SELECT 1 FROM revoked_sessions WHERE csrf_hash=?", (session_hash(session),)
            ).fetchone()
            if revoked:
                return None
        return session

    def session(self):
        cookies = self._cookies()
        if not self.server.workspace_port:
            return self._local_session(cookies)
        # A legacy /dbp cookie must never revive a revoked or unavailable shared session.
        token = cookies.get("intraday_session")
        if read_session(token, self.server.secret):
            status, shared, _ = self._workspace("session", token)
            if status == 200 and shared.get("username") == self.server.username and shared.get("csrf"):
                return shared
        return None

    def local_logout(self):
        local = self._local_session(self._cookies())
        if not csrf_matches(local, self.headers.get("X-CSRF-Token", "")):
            return self.send_json(403, {"error": "csrf"})
        try:
            with self.store.tx() as conn:
                conn.execute("DELETE FROM revoked_sessions WHERE expires_at<=?", (int(time.time()),))
                conn.execute(
                    "INSERT OR IGNORE INTO revoked_sessions(csrf_hash,expires_at) VALUES(?,?)",
                    (session_hash(local), local["exp"]),
                )
        except sqlite3.Error:
            return self.send_json(503, {"error": "DBP 退出状态保存失败，请重试"})
        return self.send_json(200, {"ok": True}, cookies=[expire_dbp_cookie(self.server.secure_cookie)])

    def send_json(self, code, payload, cookies=()):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if not 0 <= length <= 1_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode() or "{}")

    def require_auth(self):
        s = self.session()
        if not s:
            self.send_json(401, {"error": "unauthorized"})
            return None
        return s

    def require_csrf(self):
        s = self.require_auth()
        if not s:
            return None
        token = self.headers.get("X-CSRF-Token", "")
        if not csrf_matches(s, token):
            self.send_json(403, {"error": "csrf"})
            return None
        return s

    def serve_static(self, name):
        safe = {
            "": "index.html",
            "index.html": "index.html",
            "app.js": "app.js",
            "styles.css": "styles.css",
            "theme.js": "theme.js",
            "favicon.svg": "favicon.svg",
        }.get(name)
        if not safe:
            return self.send_json(404, {"error": "not_found"})
        p = STATIC / safe
        if not p.exists():
            return self.send_json(404, {"error": "missing_static"})
        raw = p.read_bytes()
        ctype = {
            "index.html": "text/html; charset=utf-8",
            "app.js": "application/javascript; charset=utf-8",
            "styles.css": "text/css; charset=utf-8",
            "theme.js": "application/javascript; charset=utf-8",
            "favicon.svg": "image/svg+xml",
        }[safe]
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    # ---- HTTP ----
    def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith("/dbp"):
            path = path[4:] or "/"
        if path == "/healthz":
            return self.send_json(
                200,
                {
                    "ok": True,
                    "service": "etf-dbp",
                    "mode": "paper",
                    "version": reference.reference()["strategy_version"],
                    "time": now_iso(),
                },
            )
        if path in ("/", "") or path == "/index.html":
            return self.serve_static("index.html")
        if path in ("/app.js", "/styles.css", "/theme.js", "/favicon.svg"):
            return self.serve_static(path[1:])
        if path == "/api/dbp/session":
            s = self.session()
            return self.send_json(
                200,
                {
                    "authenticated": bool(s),
                    "csrf": s.get("csrf") if s else None,
                    "username": s.get("username") if s else None,
                },
            )
        if not path.startswith("/api/dbp/"):
            return self.send_json(404, {"error": "not_found"})
        if not self.require_auth():
            return
        q = parse_qs(urlsplit(self.path).query)
        day = (q.get("date") or [now_iso()[:10]])[0]
        try:
            if path == "/api/dbp/status":
                return self.send_json(200, self.status(day))
            if path == "/api/dbp/readiness":
                return self.send_json(200, self.readiness(day))
            if path == "/api/dbp/orders":
                return self.send_json(200, self.orders(day, q))
            if path == "/api/dbp/portfolio":
                try:
                    prices, asof = data.prices_for(day, self.store)
                except RuntimeError:
                    prices, asof = {}, None
                try:
                    pf = account.portfolio(self.store, "paper", prices, as_of=day)
                except ValueError:
                    pf = None
                return self.send_json(
                    200, dict(date=day, paper=pf, asof=asof, mode="paper", risk=self.store.get_risk())
                )
            if path == "/api/dbp/history":
                return self.send_json(200, self.history(q))
            if path == "/api/dbp/logs":
                return self.send_json(200, self.logs(day, q))
            if path == "/api/dbp/backtest":
                return self.send_json(200, self.backtest())
        except Exception as exc:
            audit.log(
                "http_exception",
                status=500,
                method="GET",
                path=path[:200],
                reason=exception_text(exc),
            )
            return self.send_json(500, {"error": type(exc).__name__, "message": str(exc)})
        return self.send_json(404, {"error": "not_found"})

    def do_POST(self):
        path = urlsplit(self.path).path
        if path.startswith("/dbp"):
            path = path[4:] or "/"
        if self.server.workspace_port and path in ("/api/dbp/login", "/api/dbp/logout"):
            return self.shared_auth(path.rsplit("/", 1)[1])
        try:
            body = self.read_json()
            if not isinstance(body, dict):
                raise ValueError("expected object")
        except Exception as exc:
            return self.send_json(400, {"error": "bad_json", "message": str(exc)})
        if path == "/api/dbp/login":
            user = body.get("username", "")
            pw = body.get("password", "")
            ok = user == self.server.username and isinstance(pw, str) and len(pw) <= 256 and (
                self.server.password_hash and verify_password(pw, self.server.password_hash)
            )
            if not ok:
                return self.send_json(401, {"error": "invalid_credentials"})
            token, payload = make_session(self.server.local_secret, username=user)
            cookie = f"{SESSION_COOKIE}={token}; Path=/dbp; HttpOnly; SameSite=Strict; Max-Age=43200" + (
                "; Secure" if self.server.secure_cookie else ""
            )
            return self.send_json(
                200, {"ok": True, "csrf": payload["csrf"], "username": user}, cookies=[cookie]
            )
        if path == "/api/dbp/logout":
            return self.local_logout()
        if not self.require_csrf():
            return
        try:
            if path == "/api/dbp/control":
                return self.control(body)
            if path == "/api/dbp/fills" or path.startswith("/api/dbp/orders/"):
                return self.send_json(403, {"error": "paper_only"})
            return self.send_json(404, {"error": "not_found"})
        except Exception as exc:
            audit.log(
                "http_exception",
                status=500,
                method="POST",
                path=path[:200],
                reason=exception_text(exc),
            )
            return self.send_json(500, {"error": type(exc).__name__})

    def status(self, day):
        with self.store.connect() as c:
            c.execute("BEGIN")
            progress = readiness(c, day, now_cn())
            plan = c.execute("SELECT * FROM daily_plans WHERE plan_date=?", (day,)).fetchone()
            worst = c.execute(
                "SELECT max(cast(worst_drawdown as real)) FROM paper_sessions WHERE day<=?", (day,),
            ).fetchone()[0]
            delivery = audit.deliveries(c, day)
            snapshot = c.execute(
                "SELECT holdings_json FROM account_snapshots WHERE account_kind='paper' AND snapshot_date=?",
                (day,),
            ).fetchone()
        out = None
        if plan:
            out = dict(plan)
            out["weights"] = json.loads(out.pop("weights_json"))
            out["diagnostics"] = json.loads(out.pop("diagnostics_json") or "{}")
        return dict(
            date=day, mode="paper", plan=out, phases=progress["phases"], delivery=delivery,
            risk=progress["risk"], sessions=progress["complete_sessions"], max_drawdown=worst,
            error=progress["error"], readiness=progress,
            closing_positions=json.loads(snapshot[0]) if snapshot else None,
            pool=pool_info(), reference=reference.parity_summary(),
        )

    def readiness(self, day):
        with self.store.connect() as conn:
            conn.execute("BEGIN")
            return readiness(conn, day, now_cn())

    def orders(self, day, q):
        with self.store.connect() as c:
            reviewed = c.execute(
                "SELECT resolved_at FROM paper_obligations WHERE day=? AND phase='review'", (day,)
            ).fetchone()
            rows = c.execute(
                "SELECT phase,payload FROM paper_windows WHERE day=? ORDER BY created_at", (day,)
            ).fetchall()
        stages = []
        for phase, payload in rows:
            z = json.loads(payload)
            stages.append(
                dict(
                    phase=phase,
                    at=z["asof"],
                    attempts=len(z["orders"]),
                    receipts=len(z["fills"]),
                    unverified=z.get("unverified", 0),
                    complete=z.get("complete"),
                    reviewed=bool(phase == "close" and (z.get("minute_review") or (reviewed and reviewed[0]))),
                    minute_review=z.get("minute_review"),
                    blocked=z.get("blocked", []),
                )
            )
        return dict(date=day, mode="paper", orders=[], stages=stages)

    def history(self, q):
        limit = min(500, int((q.get("limit") or ["100"])[0]))
        with self.store.connect() as conn:
            plans = [
                dict(r)
                for r in conn.execute(
                    "SELECT plan_date, strategy_version, status, bond_pick, created_at FROM daily_plans ORDER BY plan_date DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            fills = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM paper_fills ORDER BY trade_date DESC, id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            events = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
        return {"plans": plans, "fills": fills, "events": events}

    def logs(self, day, q):
        try:
            limit = max(1, min(500, int((q.get("limit") or ["100"])[0])))
        except ValueError:
            limit = 100
        with self.store.connect() as conn:
            rows = audit.executions(conn, day, limit)
        return dict(date=day, mode="paper", rows=rows)

    def backtest(self):
        ref = reference.reference()
        return {
            "strategy_version": ref["strategy_version"],
            "source": ref["source"],
            "last_reference_date": ref["last_reference_date"],
            "metrics": ref["metrics"],
            "marks": ref["reference_marks"],
            "note": "2015-01-05 至 2026-12-01，纯 ETF 历史模拟。滑点加倍、延后一分钟、成交容量减半时，分钟最大回撤分别为 9.45%、10.98%、8.72%，均超过 8%。",
        }

    def control(self, body):
        if not isinstance(body.get("paused"), bool):
            return self.send_json(400, {"error": "invalid_control"})
        paused = body["paused"]
        previous = int(self.store.get_risk().get("manual_paused") or 0)
        self.store.update_risk(paused=int(paused))
        day = now_iso()[:10]
        action = "pause" if paused else "resume"
        audit.record(
            self.store,
            day,
            "control",
            paused=paused,
            action=action,
            previous_paused=previous,
        )
        audit.text("control", day=day, action=action, paused=paused, previous_paused=previous)
        return self.send_json(200, {"ok": True, "paused": paused})


class AppServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, addr, store, secret, password_hash, username="admin", secure_cookie=False,
        workspace_port=None,
    ):
        super().__init__(addr, Handler)
        self.store = store
        self.secret = secret
        # Bind standalone sessions to this password and keep their signature scope
        # separate from the shared workspace cookie, even when secrets are shared.
        self.local_secret = hmac.new(
            secret.encode(), ("dbp:" + password_hash).encode(), hashlib.sha256
        ).hexdigest()
        self.workspace_port = workspace_port
        self.password_hash = password_hash
        self.username = username
        self.secure_cookie = secure_cookie


def make_server(
    host="127.0.0.1",
    port=8767,
    runtime=None,
    secret="",
    password_hash="",
    username=None,
    secure_cookie=False,
    workspace_port=None,
):
    store = Store(runtime)
    store.initialize()
    if not secret:
        secret = (
            os.getenv("INTRADAY_WEB_SESSION_SECRET")
            or os.getenv("ETF_DBP_SESSION_SECRET")
            or secrets.token_hex(32)
        )
    if not password_hash:
        password_hash = (
            os.getenv("INTRADAY_WEB_PASSWORD_HASH") or os.getenv("ETF_DBP_PASSWORD_HASH") or ""
        )
    username = username or os.getenv("INTRADAY_WEB_USERNAME", "admin")
    if workspace_port is None and os.getenv("INTRADAY_WEB_SESSION_SECRET"):
        workspace_port = 8766
    return AppServer((host, int(port)), store, secret, password_hash, username, secure_cookie, workspace_port)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8767)
    ap.add_argument("--runtime", default=None)
    ap.add_argument("--insecure-local", action="store_true")
    a = ap.parse_args(argv)
    if a.insecure_local:
        os.environ.setdefault("ETF_DBP_SESSION_SECRET", "local-dev-secret")
        os.environ.setdefault("ETF_DBP_PASSWORD_HASH", password_hash("local"))
    audit.setup("web")
    srv = make_server(a.host, a.port, a.runtime, secure_cookie=not a.insecure_local)
    audit.log("web_start", host=a.host, port=a.port)
    audit.text("web_start", host=a.host, port=a.port)
    print(f"ETF DBP dashboard listening on http://{a.host}:{a.port}", flush=True)
    try:
        srv.serve_forever()
    except BaseException as exc:
        reason = exception_text(exc, 300)
        audit.log("task_failure", component="web", reason=reason)
        audit.text("task_failure", component="web", reason=reason)
        raise
    finally:
        srv.server_close()
        audit.log("web_stop", host=a.host, port=a.port)


if __name__ == "__main__":
    main()
