#!/usr/bin/env python3
"""ETF DBP dashboard backend. Standard library only; no broker order API."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import CookieError
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

if __package__ in (None, ""):
    sys.path[:0] = [str(Path(__file__).resolve().parents[3]),
                    str(Path(__file__).resolve().parents[3] / "tools")]

from modules.etf_workspace.dbp import account, data, risk, scheduler  # noqa: E402
from modules.etf_workspace.dbp.store import Store, now_iso  # noqa: E402
from modules.etf_workspace.dbp.strategy import reference  # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "dbp_session"


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200000).hex()
    return f"pbkdf2_sha256$200000${salt}${digest}"


def verify_password(password, encoded):
    try:
        alg, count, salt, expected = encoded.split("$")
        if alg != "pbkdf2_sha256" or int(count) != 200000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(count)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def make_session(secret, now=None, username="admin"):
    payload = {"exp": int((now or time.time()) + 12 * 3600), "csrf": secrets.token_hex(24), "username": username}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig, payload


def read_session(token, secret, now=None):
    try:
        body, sig = token.split(".")
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload["exp"] <= (now or time.time()):
            return None
        return payload
    except (ValueError, KeyError, TypeError):
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "ETFDBP/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---- helpers ----
    @property
    def store(self):
        return self.server.store

    def session(self):
        raw = self.headers.get("Cookie", "")
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get("intraday_session") or jar.get(SESSION_COOKIE)
        return read_session(morsel.value, self.server.secret) if morsel else None

    def send_json(self, code, payload, cookie=None):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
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
        if not token or not hmac.compare_digest(token, s.get("csrf", "")):
            self.send_json(403, {"error": "csrf"})
            return None
        return s

    def prices(self, day):
        try:
            return data.prices_for(day, self.store)[0]
        except RuntimeError:
            return dict(reference.reference_prices()["prices"])

    # ---- static ----
    def serve_static(self, name):
        safe = {"": "index.html", "index.html": "index.html", "app.js": "app.js", "styles.css": "styles.css"}.get(name)
        if not safe:
            return self.send_json(404, {"error": "not_found"})
        p = STATIC / safe
        if not p.exists():
            return self.send_json(404, {"error": "missing_static"})
        raw = p.read_bytes()
        ctype = {"index.html": "text/html; charset=utf-8", "app.js": "application/javascript; charset=utf-8",
                 "styles.css": "text/css; charset=utf-8"}[safe]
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
            return self.send_json(200, {"ok": True, "service": "etf-dbp", "time": now_iso()})
        if path in ("/", "") or path == "/index.html":
            return self.serve_static("index.html")
        if path in ("/app.js", "/styles.css"):
            return self.serve_static(path[1:])
        if path == "/api/dbp/session":
            s = self.session()
            return self.send_json(200, {"authenticated": bool(s), "csrf": s.get("csrf") if s else None,
                                        "username": s.get("username") if s else None})
        if not path.startswith("/api/dbp/"):
            return self.send_json(404, {"error": "not_found"})
        if not self.require_auth():
            return
        q = parse_qs(urlsplit(self.path).query)
        day = (q.get("date") or [now_iso()[:10]])[0]
        try:
            if path == "/api/dbp/status":
                return self.send_json(200, self.status(day))
            if path == "/api/dbp/orders":
                return self.send_json(200, self.orders(day, q))
            if path == "/api/dbp/portfolio":
                prices = self.prices(day)
                return self.send_json(200, {"date": day, "manual": account.portfolio(self.store, "manual", prices),
                                            "paper": account.portfolio(self.store, "paper", prices),
                                            "risk": self.store.get_risk()})
            if path == "/api/dbp/history":
                return self.send_json(200, self.history(q))
            if path == "/api/dbp/backtest":
                return self.send_json(200, self.backtest())
        except Exception as exc:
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
            ok = (user == self.server.username
                  and (self.server.password_hash and verify_password(pw, self.server.password_hash)))
            if not ok:
                return self.send_json(401, {"error": "invalid_credentials"})
            token, payload = make_session(self.server.secret, username=user)
            cookie = f"{SESSION_COOKIE}={token}; Path=/dbp; HttpOnly; SameSite=Strict; Max-Age=43200" + ("; Secure" if self.server.secure_cookie else "")
            return self.send_json(200, {"ok": True, "csrf": payload["csrf"], "username": user}, cookie=cookie)
        if path == "/api/dbp/logout":
            cookie = f"{SESSION_COOKIE}=; Path=/dbp; HttpOnly; SameSite=Strict; Max-Age=0"
            return self.send_json(200, {"ok": True}, cookie=cookie)
        if not self.require_csrf():
            return
        if path == "/api/dbp/fills":
            return self.register_fill(body)
        if path == "/api/dbp/control":
            return self.control(body)
        if path.startswith("/api/dbp/orders/"):
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[4] == "status":
                return self.set_order_status(int(parts[3]), body)
        return self.send_json(404, {"error": "not_found"})

    # ---- handlers ----
    def status(self, day):
        with self.store.connect() as conn:
            plan = conn.execute("SELECT * FROM daily_plans WHERE plan_date=?", (day,)).fetchone()
            orders = conn.execute("SELECT COUNT(*) c, window FROM orders WHERE plan_date=? GROUP BY window", (day,)).fetchall()
            fills = conn.execute("SELECT COUNT(*) c FROM fills WHERE trade_date=?", (day,)).fetchone()
        plan_d = None
        if plan:
            plan_d = dict(plan)
            plan_d["weights"] = json.loads(plan_d.pop("weights_json"))
            plan_d["diagnostics"] = json.loads(plan_d.pop("diagnostics_json") or "{}")
        return {"date": day, "plan": plan_d, "order_counts": {r["window"]: r["c"] for r in orders},
                "fill_count": fills["c"] if fills else 0, "risk": self.store.get_risk(),
                "reference": reference.parity_summary()}

    def orders(self, day, q):
        with self.store.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM orders WHERE plan_date=? ORDER BY window, id", (day,)).fetchall()]
        w = (q.get("window") or [""])[0]
        if w:
            rows = [r for r in rows if r["window"] == w]
        return {"date": day, "orders": rows}

    def history(self, q):
        limit = min(500, int((q.get("limit") or ["100"])[0]))
        with self.store.connect() as conn:
            plans = [dict(r) for r in conn.execute(
                "SELECT plan_date, strategy_version, status, bond_pick, created_at FROM daily_plans ORDER BY plan_date DESC LIMIT ?", (limit,)).fetchall()]
            fills = [dict(r) for r in conn.execute(
                "SELECT * FROM fills ORDER BY trade_date DESC, id DESC LIMIT ?", (limit,)).fetchall()]
            events = [dict(r) for r in conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
        return {"plans": plans, "fills": fills, "events": events}

    def backtest(self):
        ref = reference.reference()
        return {"strategy_version": ref["strategy_version"], "source": ref["source"],
                "last_reference_date": ref["last_reference_date"], "metrics": ref["metrics"],
                "marks": ref["reference_marks"],
                "note": "冻结历史回测指标；非实盘业绩。压力测试: 10bp 滑点 12.20%/9.45%、延迟一分钟 12.82%/10.98%、容量减半 13.08%/8.72%。"}

    def register_fill(self, body):
        day = body.get("trade_date") or now_iso()[:10]
        kind = body.get("account", "manual")
        if kind not in ("manual", "paper"):
            return self.send_json(400, {"error": "invalid_account"})
        prices = self.prices(day)
        pf = account.portfolio(self.store, kind, prices)
        side = body.get("side")
        try:
            shares = int(body.get("shares", 0))
            price = str(body.get("price", ""))
            from decimal import Decimal as D
            px = D(price)
        except Exception:
            return self.send_json(400, {"error": "invalid_number"})
        ok, reasons = risk.validate_fill(side, shares, px, int(pf["positions"].get(body.get("symbol"), 0)), D(pf["cash"]))
        if not ok:
            return self.send_json(400, {"error": "fill_rejected", "reasons": reasons})
        res = account.register_fill(
            self.store, kind, trade_date=day, trade_time=body.get("trade_time") or now_iso()[11:19],
            symbol=body.get("symbol"), side=side, shares=shares, price=price, fee=body.get("fee"),
            note=body.get("note", ""), idempotency_key=body.get("idempotency_key"))
        return self.send_json(200, {"ok": True, "fill": res, "portfolio": account.portfolio(self.store, kind, prices)})

    def set_order_status(self, order_id, body):
        status = body.get("status")
        if status not in ("executed", "skipped", "expired", "suggested"):
            return self.send_json(400, {"error": "invalid_status"})
        with self.store.tx() as conn:
            cur = conn.execute("UPDATE orders SET status=? WHERE id=?", (status, order_id))
        if not cur.rowcount:
            return self.send_json(404, {"error": "order_not_found"})
        self.store.event("order_status_changed", {"order_id": order_id, "status": status})
        return self.send_json(200, {"ok": True})

    def control(self, body):
        paused = 1 if body.get("paused") else 0
        self.store.update_risk(paused=paused)
        self.store.event("control", {"paused": bool(paused), "reason": body.get("reason", "")})
        return self.send_json(200, {"ok": True, "paused": bool(paused)})


class AppServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, store, secret, password_hash, username="admin", secure_cookie=False):
        super().__init__(addr, Handler)
        self.store = store
        self.secret = secret
        self.password_hash = password_hash
        self.username = username
        self.secure_cookie = secure_cookie


def make_server(host="127.0.0.1", port=8767, runtime=None, secret="", password_hash="", username="admin",
                secure_cookie=False):
    store = Store(runtime)
    store.initialize()
    if not secret:
        secret = os.getenv("INTRADAY_WEB_SESSION_SECRET") or os.getenv("ETF_DBP_SESSION_SECRET") or secrets.token_hex(32)
    if not password_hash:
        password_hash = os.getenv("INTRADAY_WEB_PASSWORD_HASH") or os.getenv("ETF_DBP_PASSWORD_HASH") or ""
    username = username or os.getenv("INTRADAY_WEB_USERNAME", "admin")
    return AppServer((host, int(port)), store, secret, password_hash, username, secure_cookie)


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
    srv = make_server(a.host, a.port, a.runtime, secure_cookie=not a.insecure_local)
    print(f"ETF DBP dashboard listening on http://{a.host}:{a.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
