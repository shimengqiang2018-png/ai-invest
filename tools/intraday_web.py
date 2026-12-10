#!/usr/bin/env python3
"""Private intraday dashboard. Standard library only; no broker order API."""
from __future__ import annotations

import argparse
import base64
from collections import defaultdict, deque
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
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

try:
    from tools.overnight import runtime as overnight_runtime, strategy as overnight_strategy, five_minute as overnight_five, monitor_five as overnight_monitor, collect_one as overnight_collect_one, live_quotes as overnight_live_quotes
except ModuleNotFoundError:
    from overnight import runtime as overnight_runtime, strategy as overnight_strategy, five_minute as overnight_five, monitor_five as overnight_monitor, collect_one as overnight_collect_one, live_quotes as overnight_live_quotes

try:
    from tools import intraday_t_monitor as monitor
except ModuleNotFoundError:
    import intraday_t_monitor as monitor
try:
    from tools import service_logging
except ModuleNotFoundError:
    import service_logging
try:
    from tools.trading_workspace import PlanStore, fetch_plan_markets
except ModuleNotFoundError:
    from trading_workspace import PlanStore, fetch_plan_markets

try:
    from tools import stock_browser
except ModuleNotFoundError:
    import stock_browser

STATIC = Path(__file__).resolve().parents[1] / "intraday-dashboard"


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
    payload = {"exp": int((now or time.time()) + 12*3600), "csrf": secrets.token_hex(24), "username": username, "auth_version":auth_version}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + signature, payload


def read_session(token, secret, now=None):
    try:
        if not isinstance(token,str) or len(token)>2048:return None
        body, signature = token.split(".")
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "="*(-len(body)%4)))
        if payload["exp"] <= (now or time.time()) or not isinstance(payload["csrf"], str):
            return None
        return payload
    except (ValueError, KeyError, TypeError):
        return None


def tail_json(path, limit=250_000):
    db = monitor.storage.database_for(path)
    if db:
        return db.journal(path, limit=250)
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size-limit))
            if size > limit:
                handle.readline()
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def serialize_feed(feed):
    return {"price": feed.price, "open": feed.open, "previous": feed.previous,
            "source": feed.source, "quote_at": feed.quote_at.isoformat(), "bid":feed.bid, "ask":feed.ask, "vwap":feed.vwap, "chart_points":feed.chart_points,"valuation":feed.valuation,
            "bars": [{"at": b.end.isoformat(), "open": b.open, "high": b.high,
                      "low": b.low, "close": b.close, "volume": b.volume} for b in feed.bars]}


try:
    from tools.trading_account import account_view, save_account
    from tools.daily_plan_generator import load_report
except ModuleNotFoundError:
    from trading_account import account_view, save_account
    from daily_plan_generator import load_report


class Dashboard:
    def __init__(self, config, runtime, secret, encoded_password, secure_cookie=True, username="admin"):
        if len(secret) < 32 or not encoded_password.startswith("pbkdf2_sha256$200000$"):
            raise ValueError("需要独立的会话密钥和PBKDF2登录密码哈希")
        self.config_path = Path(config)
        self.cfg = monitor.load_config(config)
        self.runtime = Path(runtime)
        self.store = PlanStore(self.runtime, config)
        self.username = username
        if not isinstance(username, str) or not 1 <= len(username) <= 64:
            raise ValueError("登录用户名无效")
        self.secret = secret
        self.encoded_password = encoded_password
        self.auth_version = hashlib.sha256(encoded_password.encode()).hexdigest()
        self.allowed_hosts = set(os.environ.get("INTRADAY_WEB_ALLOWED_HOSTS", "8.133.225.219,127.0.0.1,localhost").split(",")) if secure_cookie else None
        self.secure_cookie = secure_cookie
        self.lock = threading.Lock()
        self.market = {"at": None, "feeds": {}, "errors": {}, "loading": True}
        self.markets = {}
        self.refresh_market = threading.Event()
        self.stop = threading.Event()
        self.login_attempts = defaultdict(deque)
        self.revoked = {}
        try:
            from tools.overnight.scan_jobs import ScanJobs
        except ModuleNotFoundError:
            from overnight.scan_jobs import ScanJobs
        self.overnight_scans = ScanJobs()

    def revocation_path(self,csrf):
        return self.runtime / "auth/revoked" / (hashlib.sha256(csrf.encode()).hexdigest()+".json")

    def session_allowed(self,session):
        if session.get("auth_version") != self.auth_version:return False
        with self.lock:
            if session["csrf"] in self.revoked:return False
        return not monitor.storage.read_document(self.revocation_path(session["csrf"]))

    def revoke_session(self,session):
        monitor.storage.write_document(self.revocation_path(session["csrf"]),{"exp":session["exp"],"revoked_at":datetime.now(monitor.CN).isoformat()})
        with self.lock:
            self.revoked[session["csrf"]]=session["exp"]
            self.revoked={k:v for k,v in self.revoked.items() if v>time.time()}

    def sample_market(self):
        while not self.stop.is_set():
            now = datetime.now(monitor.CN)
            try:
                today = now.date().isoformat()
                plans = [p for p in self.store.all() if p["status"] != "archived" and p["config"]["plan_date"] >= today]
                results = fetch_plan_markets(plans, now)
                values = {plan_id: {"at": datetime.now(monitor.CN).isoformat(),
                         "feeds": {name: serialize_feed(feed) for name, feed in feeds.items()},
                         "errors": errors, "loading": False} for plan_id, (feeds, errors) in results.items()}
                for plan in plans:
                    if plan["config"]["plan_date"] == today:
                        context = self.store.context(plan)
                        with monitor.locked(context):
                            monitor.storage.write_document(context / "market.json", values[plan["id"]])
                with self.lock:
                    self.markets = values
            except Exception as exc:
                with self.lock:
                    self.market = {**self.market, "errors": {"sampler": type(exc).__name__}, "loading": False}
            self.refresh_market.wait(30 if monitor.market_open(now) else 300)
            self.refresh_market.clear()

    def snapshot(self, plan_id=None):
        now = datetime.now(monitor.CN)
        selected = self.store.get(plan_id)
        cfg = selected["config"]
        runtime = self.store.context(selected)
        with monitor.locked(self.runtime), (monitor.locked(runtime) if runtime != self.runtime else nullcontext()):
            latest = next(p for p in self.store._read()["plans"] if p["id"] == selected["id"])
            selected = latest
            cfg = latest["config"]
            state = monitor.load_state(runtime)
            report = monitor.storage.read_document(runtime / "snapshot.json", {"status":"waiting_for_monitor","events":[]})
            signal_rows = tail_json(runtime / "signals.jsonl")
            rows = [] if signal_rows else tail_json(runtime / "events.jsonl")
        signals, seen = [], set()
        for row in reversed(rows):
            if row.get("dry_run"):
                continue
            r = row.get("report", {})
            for item in r.get("events", []):
                key = (item["kind"], json.dumps(r.get("bar_ends", {}), sort_keys=True))
                if key in seen:
                    continue
                seen.add(key)
                signals.append({**item, "at": row["at"], "price": r.get("price"), "score": r.get("score")})
        if signal_rows:
            signals = list(reversed(signal_rows))
        history = state.get("history", [])
        net = sum((Decimal(str(x["round_net"])) for x in history if "round_net" in x), Decimal(0))
        with self.lock:
            market = self.markets.get(selected["id"], self.market)
        if cfg["plan_date"] < now.date().isoformat() or selected["status"] == "archived":
            market = monitor.storage.read_document(runtime / "market.json", {"at":None,"feeds":{},"errors":{},"loading":False,"historical":True})
        model_policy = monitor.storage.read_document(self.runtime / "model-policy.json")
        return {"now": now.isoformat(), "market_open": monitor.market_open(now),
                "plan_active": selected["status"] == "published" and now.date().isoformat() == cfg["plan_date"],
                "plan": cfg, "plan_id": selected["id"], "plan_status": selected["status"],
                "plan_revision": selected["revision"], "plans": self.store.all(),
                "plan_references": monitor.reference_specs(cfg), "reference_catalog": monitor.REFERENCE_CATALOG,
                "username": self.username, "report": report, "market": market,
                "model_policy": model_policy, "account": account_view(self.store), "selected_analysis": selected.get("analysis"),
                "strategy_policy":monitor.storage.read_document(self.runtime/'strategy'/'active.json',{}),
                "generation": {k:v for k,v in load_report(self.runtime, cfg["plan_date"]).items() if k in ("status","started_at","finished_at","message","summary","data_cutoff","model","analysis_id")},
                "state": {"position": state.get("position"), "completed": state.get("completed", {}),
                          "base_reduction": state.get("base_reduction", 0)},
                "history": list(reversed(history)), "signals": signals[:60],
                "net": str(net), "read_only_broker": True}

    def apply_operation(self, payload):
        # Web and CLI share one locked, idempotent implementation; this wrapper
        # adds the web-only source marker and keeps the original web contract:
        # every browser request must carry a valid request id, even though the
        # shared CLI path still supports legacy calls without one.
        try:
            from tools import trading_fills
        except ModuleNotFoundError:
            import trading_fills
        if trading_fills.request_id_of(payload) is None:
            raise ValueError('缺少有效操作编号（需16—80字符）')
        return trading_fills.apply_fill(self.store, {**payload, '_source': 'web'})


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
                if session and not app.session_allowed(session):return None
                return session
            except (KeyError, ValueError, CookieError, OSError):
                return None

        def valid_host(self):
            try:
                host=urlsplit("//"+self.headers.get("Host","")).hostname
                return bool(host) and (app.allowed_hosts is None or host in app.allowed_hosts)
            except ValueError:return False

        def same_origin(self):
            if self.headers.get("Sec-Fetch-Site") == "cross-site":return False
            origin = self.headers.get("Origin")
            if not origin or origin=="null":return False
            try:value = urlsplit(origin)
            except ValueError:return False
            return value.scheme == ("https" if app.secure_cookie else "http") and value.netloc == self.headers.get("Host", "")

        def do_GET(self):
            if not self.valid_host():return self.send(400,{"error":"请求Host无效"})
            path = urlsplit(self.path).path
            if path == "/healthz":
                return self.send(200, {"ok": True})
            if path in {"/workspace", "/etf", "/overnight", "/stocks"} and not self.session():
                return self.send(302, b"", "text/plain", {"Location": "/"})
            if path in {"/stocks", "/stocks.js", "/stocks.css"}:
                name = "stocks.html" if path == "/stocks" else path[1:]
                mime = "text/html" if path == "/stocks" else "text/css" if path.endswith(".css") else "text/javascript"
                return self.send(200, (STATIC / name).read_bytes(), mime + "; charset=utf-8")
            if path in {"/overnight", "/overnight.js"}:
                name = "overnight.html" if path == "/overnight" else "overnight.js"
                content_type = "text/html; charset=utf-8" if path == "/overnight" else "text/javascript; charset=utf-8"
                return self.send(200, (STATIC / name).read_bytes(), content_type)
            if path in {"/", "/workspace", "/etf", "/app.js", "/landing.js", "/theme.js", "/styles.css", "/ui-shell.js", "/ui-v2.css", "/favicon.svg"}:
                name = "landing.html" if path == "/" else "strategies.html" if path == "/workspace" else "index.html" if path == "/etf" else path[1:]
                types = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8", "svg": "image/svg+xml"}
                return self.send(200, (STATIC/name).read_bytes(), types[name.rsplit(".", 1)[1]])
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
            if path in {"/api/overnight/status", "/api/overnight/scan"}:
                try:
                    db = overnight_runtime.db_path(app.runtime)
                    if path.endswith("/status"):
                        with overnight_runtime.database(db) as conn:
                            value = overnight_runtime.dashboard_status(conn)
                        value['five_minute'] = overnight_five.status()
                        value['five_monitor'] = overnight_monitor.read_status(app.runtime / 'overnight-monitor')
                        value['recent_one'] = overnight_collect_one.read_status(app.runtime / 'recent-one')
                        value['live_quotes'] = overnight_live_quotes.read_status(app.runtime / 'live-quotes')
                        import importlib
                        live_tail = importlib.import_module(overnight_five.__package__ + '.live_tail')
                        value['live_tail'] = live_tail.read_status(app.runtime / 'live-tail')
                        return self.send(200, value)
                    query = parse_qs(urlsplit(self.path).query)
                    mode = query.get('mode', ['1m'])[0]
                    if mode not in {'1m', '5m'}:
                        raise ValueError('策略版本无效')
                    day = query.get("date", [overnight_runtime.selection_day()])[0]
                    day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
                    if mode == '5m':
                        status, value = app.overnight_scans.request(day, query.get("job", [None])[0], profile=query.get("profile", ["baseline"])[0])
                        return self.send(status, value)
                    with overnight_runtime.database(db) as conn:
                        conn.execute("BEGIN")
                        return self.send(200, overnight_runtime.original_scan(conn, day))
                except ValueError:
                    return self.send(400, {"error": "日期无效"})
                except (OSError, sqlite3.Error):
                    return self.send(503, {"error": "隔夜策略数据暂不可读"})
            if path == "/api/state":
                try:
                    return self.send(200, app.snapshot(parse_qs(urlsplit(self.path).query).get("plan_id", [None])[0]))
                except (ValueError, OSError):
                    return self.send(503, {"error": "监控状态暂不可读，请稍后重试"})
            if path in {"/api/analysis", "/api/review", "/api/evaluations"}:
                try:
                    params = parse_qs(urlsplit(self.path).query)
                    day = params.get("date", [datetime.now(monitor.CN).date().isoformat()])[0]
                    datetime.strptime(day, "%Y-%m-%d")
                    if path == "/api/analysis":
                        value = load_report(app.runtime, day)
                    elif path == "/api/review":
                        file = app.runtime / "reviews" / f"{day}.json"
                        value = monitor.storage.read_document(file, {"status":"not_ready","date":day})
                    else:
                        plan = app.store.get(params.get("plan_id", [None])[0])
                        rows=monitor.storage.read_journal(app.store.context(plan)/"evaluations"/f"{day}.jsonl",limit=100)
                        fields={"status","price","score","portfolio_risk","events","reasons","entry_rejection","source_health","checks","directions","adjusted_directions","reference_contributions","premium_context","reference_health","entry_checks","blocked_candidates","aligned_bar_at","underlying_status","wyckoff","position_evidence","risk_confirmation","gap_check","intraday_replan_status","entry_setup","buyback_evidence","reference_availability"}
                        value={"items":[{"at":r["at"],"symbol":r["symbol"],"report":{k:v for k,v in r["report"].items() if k in fields}} for r in reversed(rows)],"format":"summary","full_evidence":"database"}
                    return self.send(200, value)
                except (ValueError, TypeError, KeyError):
                    return self.send(400, {"error":"日期或计划参数无效"})
                except OSError:
                    return self.send(503, {"error":"分析记录暂不可读"})
            if path == "/api/account":
                try:return self.send(200, {"account":account_view(app.store)})
                except (ValueError, OSError):return self.send(503, {"error":"账户投影异常，请核对账本"})
            return self.send(404, {"error": "页面不存在"})

        def do_POST(self):
            if not self.valid_host():return self.send(400,{"error":"请求Host无效"})
            if urlsplit(self.path).path not in {"/api/login","/api/logout","/api/fills","/api/account"}:return self.send(404,{"error":"接口不存在"})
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
                    while attempts and attempts[0] < time.time()-300:
                        attempts.popleft()
                    if len(attempts) >= 5:
                        return self.send(429, {"error": "尝试次数过多，请5分钟后再试"})
                    attempts.append(time.time())
                    if len(app.login_attempts) > 2048:
                        for key in list(app.login_attempts):
                            if key != ip and (not app.login_attempts[key] or app.login_attempts[key][-1] < time.time()-300):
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
                try:app.revoke_session(session)
                except OSError:return self.send(503,{"error":"退出状态暂不可保存，请重试"})
                return self.send(200, {"ok": True}, extra={"Set-Cookie": "intraday_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/"})
            if path == "/api/fills":
                try:
                    result = app.apply_operation(payload)
                    return self.send(200, {"ok": True, "record": result})
                except (ValueError, TypeError, KeyError) as exc:
                    return self.send(400, {"error": str(exc)})
                except OSError:
                    return self.send(503, {"error": "成交登记暂不可用，请稍后重试"})
            if path == "/api/account":
                try:
                    account = save_account(app.store, payload)
                    return self.send(200, {"ok":True,"account":account})
                except (ValueError, TypeError, KeyError) as exc:
                    return self.send(400, {"error":str(exc)})
                except OSError:
                    return self.send(503, {"error":"账户保存暂不可用"})
            return self.send(404, {"error": "接口不存在"})
    return Handler


class DashboardHTTPServer(ThreadingHTTPServer):
    """Bound handler threads and stalled sockets behind the reverse proxy."""
    daemon_threads=True
    def __init__(self,*args,**kwargs):
        self.slots=threading.BoundedSemaphore(32)
        super().__init__(*args,**kwargs)
    def get_request(self):
        request,address=super().get_request();request.settimeout(10);return request,address
    def process_request(self,request,client_address):
        if not self.slots.acquire(blocking=False):
            try:request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            finally:self.shutdown_request(request)
            return
        try:super().process_request(request,client_address)
        except Exception:self.slots.release();raise
    def process_request_thread(self,request,client_address):
        try:super().process_request_thread(request,client_address)
        finally:self.slots.release()


def main():
    log = service_logging.setup("web")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=monitor.DEFAULT_CONFIG)
    parser.add_argument("--runtime", type=Path, default=monitor.DEFAULT_RUNTIME)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--insecure-local", action="store_true", help="仅本地HTTP测试时关闭Secure Cookie")
    args = parser.parse_args()
    log.info("start port=%s runtime=%s", args.port, args.runtime)
    app = Dashboard(args.config, args.runtime, os.environ.get("INTRADAY_WEB_SESSION_SECRET", ""),
                    os.environ.get("INTRADAY_WEB_PASSWORD_HASH", ""), not args.insecure_local,
                    username=os.environ.get("INTRADAY_WEB_USERNAME", "admin"))
    thread = threading.Thread(target=app.sample_market, daemon=True)
    thread.start()
    server = DashboardHTTPServer(("127.0.0.1", args.port), handler_for(app))
    log.info("dashboard listening 127.0.0.1:%s; authentication required", args.port)
    try:
        server.serve_forever()
    except BaseException as exc:
        log.exception("web server failed error=%s", service_logging.exception_text(exc))
        raise
    finally:
        app.stop.set()
        server.server_close()
        log.info("stopped")


if __name__ == "__main__":
    main()
