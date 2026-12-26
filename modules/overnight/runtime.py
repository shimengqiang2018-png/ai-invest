"""Mainboard data storage, collection status and worker locks."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]


from contextlib import contextmanager
from datetime import datetime
import fcntl
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from . import data, latest_universe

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


def dashboard_status(conn, now=None, *, history_root=None):
    now = now or datetime.now(CN)
    coverage = dict(zip(("sessions", "daily", "minute", "universe"), conn.execute("""
        SELECT COUNT(*),COALESCE(SUM(daily_complete),0),COALESCE(SUM(minute_complete),0),
               COALESCE(SUM(universe_complete),0) FROM sessions
    """).fetchone()))
    status = {kind: {"at": at, "detail": detail} for kind, at, detail in conn.execute(
        "SELECT kind,updated_at,detail FROM overnight_status")}
    pool, _ = latest_universe.load(history_root, now=now)
    try:
        suggested = selection_day(now)
        calendar_error = None
    except ValueError as exc:
        suggested, calendar_error = None, str(exc)
    from .minute_bridge import coverage as minute_coverage
    return {
        "minute_ingestion": minute_coverage(conn, suggested or now.date().isoformat()),
        "today": now.date().isoformat(), "suggested_day": suggested,
        "coverage": coverage, "status": status, "calendar_error": calendar_error,
        "universe": pool,
    }
