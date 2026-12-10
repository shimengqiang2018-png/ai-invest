"""Shared research database, locks and read-only diagnostics.

Historical signal rows remain readable for compatibility. Live trading signals
are owned exclusively by live_tail; this module never sends notifications."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]


from contextlib import contextmanager
from datetime import date, datetime
import fcntl
import math
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from . import data, strategy, latest_universe

from tools.trading_calendar import trading_day, previous_session

CN = ZoneInfo("Asia/Shanghai")
_LEGACY_DB = Path(__file__).resolve().parents[2] / "data/overnight.sqlite3"
DEFAULT_DB = _LEGACY_DB if _LEGACY_DB.exists() else Path(__file__).resolve().parent / "data/overnight.sqlite3"


def db_path(runtime=None):
    return Path(os.environ.get("AI_INVEST_OVERNIGHT_DB",
                              str(Path(runtime) / "overnight.sqlite3" if runtime else DEFAULT_DB)))


@contextmanager
def database(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        data.init_db(conn)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS overnight_signal (
                day TEXT NOT NULL, code TEXT NOT NULL, side TEXT NOT NULL,
                time TEXT NOT NULL, price REAL NOT NULL, limit_price REAL,
                origin_day TEXT NOT NULL, delivery TEXT NOT NULL DEFAULT 'pending',
                PRIMARY KEY(origin_day,code,side)
            );
            CREATE TABLE IF NOT EXISTS overnight_status (
                kind TEXT PRIMARY KEY, updated_at TEXT NOT NULL, detail TEXT NOT NULL
            );
        """)
        yield conn
    finally:
        conn.close()


@contextmanager
def worker_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def save_status(conn, kind, now, detail):
    with conn:
        conn.execute("INSERT OR REPLACE INTO overnight_status VALUES (?,?,?)",
                     (kind, now.isoformat(), detail))


def selection_day(now=None):
    now = now or datetime.now(CN)
    return (now.date() if trading_day(now.date()) else previous_session(now.date())).isoformat()


def original_diagnostics(conn, day, pool=None, *, history_root=None, stocks=None):
    pool = pool if pool is not None else latest_universe.load()[0]
    past = list(conn.execute("""SELECT daily_complete,minute_complete,universe_complete
        FROM sessions WHERE day<? ORDER BY day DESC LIMIT 20""", (day,)))
    daily_count = sum(bool(r[0]) for r in past)
    minute_count = sum(bool(r[1]) for r in past)
    if daily_count < 20 and pool['available']:
        from .archive_bridge import daily_coverage
        if stocks is None:
            stocks = latest_universe.load(history_root)[1]
        archived = daily_coverage(day, history_root, stocks)
        if archived:
            daily_count = archived['covered']
            minute_flags = dict(conn.execute('SELECT day,minute_complete FROM sessions'))
            minute_count = sum(bool(minute_flags.get(d)) for d in archived['days'])
    members = {s['code'][3:] for s in (stocks or []) if not s['ipo_date'] or s['ipo_date']<=day}
    facts = sum(1 for code, industry, *numbers in conn.execute(
        'SELECT code,industry,prev_close,upper_limit,lower_limit,float_shares FROM main.universe WHERE day=?',(day,))
        if code in members and industry not in (None, '', '-') and all(
            isinstance(v,(int,float)) and math.isfinite(v) and v>0 for v in numbers))
    return [
        {"label": "最新主板非ST股票池", "covered": int(pool["available"]), "required": 1},
        {"label": "前20个交易日日线", "covered": daily_count, "required": 20},
        {"label": "前20个交易日完整1分钟行情（全股票池、含成交额）", "covered": minute_count, "required": 20},
        {"label": "所选日价格、行业及流通股本", "covered": facts, "required": len(members)},
    ]


def original_scan(conn, day, now=None, *, history_root=None, variant="C"):
    parsed = date.fromisoformat(day)
    now = now or datetime.now(CN)
    if parsed > now.date():
        return {"day": day, "status": "data_unavailable", "reason": "不能选择未来交易日", "candidates": []}
    if not trading_day(parsed):
        return {"day": day, "status": "market_closed", "reason": "所选日期不是交易日，请选择最近交易日",
                "suggested_day": selection_day(now), "candidates": []}
    pool, stocks = latest_universe.load(history_root, now)
    if not pool['available']:
        result = {"day": day, "status": "data_unavailable", "reason": pool['reason'], "candidates": []}
    else:
        past = [r[0] for r in conn.execute('SELECT day FROM main.sessions WHERE day<? ORDER BY day DESC LIMIT 20', (day,))]
        with latest_universe.research_view(conn, stocks, [*past, day]):
            result = strategy.scan(conn, day, variant)
        if result.get('reason') == '缺少前20个交易日的完整日线或时点股票池':
            result['reason'] = '缺少前20个交易日的完整日线'
    if result.get("reason") == "缺少同时间量比或成交额所需历史分钟数据":
        result["reason"] = "前20个交易日日线已齐；仍缺少原策略所需的完整历史分钟数据（1分钟，含成交额）"
    result["requirements"] = original_diagnostics(conn, day, pool, history_root=history_root, stocks=stocks)
    if (result.get('reason') == '缺少前20个交易日的完整日线'
            and result['requirements'][1]['covered'] == 20):
        result['reason'] = ('日线归档已覆盖前20个交易日；仍缺少原策略完整历史分钟数据（1分钟，含成交额）'
                            if result['requirements'][2]['covered'] < (5 if variant == 'A' else 20)
                            else '日线归档已覆盖，但原策略研究库尚未同步所选历史日期的日线')
    from .minute_bridge import coverage as minute_coverage
    result["minute_ingestion"] = minute_coverage(conn, day)
    result["universe"] = pool
    result["manual_only"] = True
    return result


def dashboard_status(conn, now=None, *, history_root=None):
    now = now or datetime.now(CN)
    fields = ("day", "code", "side", "time", "price", "limit_price", "origin_day", "delivery")
    signals = [dict(zip(fields, row)) for row in conn.execute("""
        SELECT day,code,side,time,price,limit_price,origin_day,delivery
        FROM overnight_signal ORDER BY day DESC,time DESC,code LIMIT 50
    """)]
    coverage = dict(zip(("sessions", "daily", "minute", "universe"), conn.execute("""
        SELECT COUNT(*),COALESCE(SUM(daily_complete),0),COALESCE(SUM(minute_complete),0),
               COALESCE(SUM(universe_complete),0) FROM sessions
    """).fetchone()))
    status = {kind: {"at": at, "detail": detail} for kind, at, detail in conn.execute(
        "SELECT kind,updated_at,detail FROM overnight_status")}
    pool, stocks = latest_universe.load(history_root, now=now)
    try:
        suggested = selection_day(now)
        calendar_error = None
    except ValueError as exc:
        suggested, calendar_error = None, str(exc)
    from .minute_bridge import coverage as minute_coverage
    return {"minute_ingestion": minute_coverage(conn, suggested or now.date().isoformat()), "today": now.date().isoformat(), "suggested_day": suggested, "coverage": coverage,
            "signals": signals, "status": status, "calendar_error": calendar_error,
            "universe": pool,
            "original_requirements": original_diagnostics(conn, suggested, pool, history_root=history_root, stocks=stocks) if suggested else [],
            "original_data_note": "手动筛选使用最新主板非ST股票信息，不再要求历史时点股票池；仍需完整1分钟行情及所选日期的价格等数据。"}
