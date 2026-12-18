#!/usr/bin/env python3
"""ETF DBP dashboard backend. Standard library only; no broker order API."""

from __future__ import annotations

import argparse
import base64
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

from modules.etf_workspace.dbp import account, audit, data  # noqa: E402
from modules.etf_workspace.dbp.store import Store, now_iso  # noqa: E402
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


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200000).hex()
    return f"pbkdf2_sha256$200000${salt}${digest}"


def verify_password(password, encoded):
    if not isinstance(password, str) or len(password) > 256:
        return False
    try:
        alg, count, salt, expected = encoded.split("$")
        if alg != "pbkdf2_sha256" or int(count) != 200000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(count)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def make_session(secret, now=None, username="admin"):
    payload = {
        "exp": int((now or time.time()) + 12 * 3600),
        "csrf": secrets.token_hex(24),
        "username": username,
    }
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig, payload


def read_session(token, secret, now=None):
    if not isinstance(token, str) or len(token) > 2048:
        return None
    try:
        body, sig = token.split(".")
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload["exp"] <= (now or time.time()) or not isinstance(payload["csrf"], str):
            return None
        return payload
    except (ValueError, KeyError, TypeError):
        return None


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

    def _workspace(self, token, *, logout=False):
        """Only the workspace service owns the shared revocation store."""
        headers = {"Host": self.headers.get("Host", ""), "Cookie": "intraday_session=" + token}
        if logout:
            headers["Content-Type"] = "application/json"
            for name in ("X-CSRF-Token", "Origin", "Sec-Fetch-Site"):
                if name in self.headers:
                    headers[name] = self.headers[name]
        try:
            # Fixed loopback target. Never follow redirects or use a proxy for credentials.
            target = http.client.HTTPConnection("127.0.0.1", self.server.workspace_port, timeout=3)
            with closing(target) as conn:
                if logout:
                    conn.request("POST", "/api/logout", body=b"{}", headers=headers)
                else:
                    conn.request("GET", "/api/session", headers=headers)
                response = conn.getresponse()
                if response.status != 200:
                    return response.status, {}
                result = json.loads(response.read(8192))
                if isinstance(result, dict):
                    return response.status, result
        except (OSError, ValueError, http.client.HTTPException):
            pass
        return 503, {}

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
        token = cookies.get("intraday_session")
        if self.server.workspace_port and read_session(token, self.server.secret):
            status, shared = self._workspace(token)
            if status == 200 and shared.get("username") == self.server.username and shared.get("csrf"):
                return shared
        return self._local_session(cookies)

    def logout(self):
        cookies = self._cookies()
        csrf = self.headers.get("X-CSRF-Token", "")
        token = cookies.get("intraday_session")
        shared = self.server.workspace_port and read_session(token, self.server.secret)
        local = self._local_session(cookies)
        expired = [f"{SESSION_COOKIE}=; Path=/dbp; HttpOnly; SameSite=Strict; Max-Age=0"]
        if csrf_matches(shared, csrf) and shared.get("username") == self.server.username:
            status, result = self._workspace(token, logout=True)
            if status == 403:
                return self.send_json(403, {"error": "csrf"})
            if status != 200 or result.get("ok") is not True:
                return self.send_json(503, {"error": "工作台退出失败，请重试"})
            expired.append("intraday_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
        elif not csrf_matches(local, csrf):
            return self.send_json(403, {"error": "csrf"})
        elif shared:
            # A different tab may have logged into the workspace since this DBP
            # page loaded. A local CSRF token cannot log out a live SSO session.
            status, _ = self._workspace(token)
            if status != 401:
                return self.send_json(409 if status == 200 else 503, {"error": "请刷新登录状态后重试"})
        if local:
            try:
                with self.store.tx() as conn:
                    conn.execute("DELETE FROM revoked_sessions WHERE expires_at<=?", (int(time.time()),))
                    conn.execute(
                        "INSERT OR IGNORE INTO revoked_sessions(csrf_hash,expires_at) VALUES(?,?)",
                        (session_hash(local), local["exp"]),
                    )
            except sqlite3.Error:
                return self.send_json(503, {"error": "DBP 退出状态保存失败，请重试"})
        return self.send_json(200, {"ok": True}, cookies=expired)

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
        if length > 1_000_000:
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
        if path in ("/app.js", "/styles.css", "/theme.js"):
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
                if not self.require_auth():
                    return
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
        try:
            body = self.read_json()
        except Exception as exc:
            return self.send_json(400, {"error": "bad_json", "message": str(exc)})
        if path == "/api/dbp/login":
            user = body.get("username", "")
            pw = body.get("password", "")
            ok = user == self.server.username and (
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
            return self.logout()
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
            plan = c.execute(
                "SELECT * FROM daily_plans WHERE plan_date=? AND strategy_version=?",
                (day, reference.reference()["strategy_version"]),
            ).fetchone()
            total = c.execute(
                "SELECT coalesce(sum(complete),0),max(cast(worst_drawdown as real)) FROM paper_sessions WHERE day<=?",
                (day,),
            ).fetchone()
            phases = [
                r[0]
                for r in c.execute(
                    "SELECT phase FROM paper_windows WHERE day=? ORDER BY created_at", (day,)
                )
            ]
            errors = c.execute(
                "SELECT detail_json, created_at FROM events WHERE plan_date=? AND event_type='paper_fail_closed' ORDER BY id ASC",
                (day,),
            ).fetchall()
            delivery = audit.deliveries(c, day)
            last = None
            for row in errors:
                detail = json.loads(row[0])
                if detail.get("phase") not in phases:
                    detail["at"] = row[1]
                    last = detail
                    break
            if last is None:
                row = c.execute(
                    """SELECT detail_json, created_at FROM events
                       WHERE plan_date=? AND event_type IN ('prefetch_failure','task_failure')
                       ORDER BY id DESC LIMIT 1""",
                    (day,),
                ).fetchone()
                if row:
                    detail = json.loads(row[0])
                    detail["at"] = row[1]
                    last = detail
        out = None
        if plan:
            out = dict(plan)
            out["weights"] = json.loads(out.pop("weights_json"))
            out["diagnostics"] = json.loads(out.pop("diagnostics_json"))
        return dict(
            date=day,
            mode="paper",
            plan=out,
            phases=phases,
            delivery=delivery,
            risk=self.store.get_risk(),
            sessions=total[0],
            max_drawdown=total[1],
            error=last,
            pool=pool_info(),
            reference=reference.parity_summary(),
        )

    def readiness(self, day):
        """Read-only business readiness summary for operations acceptance."""
        from . import scheduler

        with self.store.connect() as conn:
            latest = conn.execute(
                "SELECT day,phase,created_at FROM paper_windows ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            current_plan = conn.execute(
                "SELECT status FROM daily_plans WHERE plan_date=? ORDER BY created_at DESC LIMIT 1",
                (day,),
            ).fetchone()
            previous_plans = conn.execute(
                """SELECT plan_date FROM daily_plans
                   WHERE plan_date<? AND status IN ('paper','cancelled')
                   ORDER BY plan_date""",
                (day,),
            ).fetchall()
            historical_unsettled = [
                row[0] for row in previous_plans if scheduler._exposure_reason(conn, row[0])
            ]
            counts = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(complete),0) FROM paper_sessions"
            ).fetchone()
            coverage = conn.execute(
                "SELECT snapshot_key,fetched_at FROM data_snapshots ORDER BY fetched_at DESC LIMIT 1"
            ).fetchone()
            risk = self.store.get_risk()
        paused = bool(int(risk.get("paused") or 0))
        breaker = bool(int(risk.get("breaker_active") or 0))
        pending = bool(int(risk.get("pending_reconcile") or 0))
        reasons = []
        if paused:
            reasons.append("manual_paused")
        if breaker:
            reasons.append("drawdown_breaker_active")
        if pending:
            reasons.append("pending_reconcile")
        if historical_unsettled:
            reasons.append("historical_unsettled")
        if not coverage:
            reasons.append("no_data_coverage")
        business_ready = not reasons
        return {
            "day": day,
            "service_alive": True,
            "business_ready": business_ready,
            "ready": business_ready,
            "reasons": reasons,
            "current_plan_status": current_plan[0] if current_plan else None,
            "latest_window": dict(latest) if latest else None,
            "unclosed_plans": historical_unsettled,
            "historical_unsettled": historical_unsettled,
            "manual_paused": paused,
            "breaker_active": breaker,
            "pending_reconcile": pending,
            "complete_sessions": int(counts[1]),
            "total_sessions": int(counts[0]),
            "data_coverage": dict(coverage) if coverage else None,
            "risk": risk,
        }

    def orders(self, day, q):
        with self.store.connect() as c:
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
        previous = int(self.store.get_risk().get("paused") or 0)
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
