#!/usr/bin/env python3
"""A-share raw history downloader backed by BaoStock.

Scope
-----
* Universe: Shanghai/Shenzhen main board stocks (``sh.60[0135]xxx`` and
  ``sz.00[0123]xxx``), type ``1`` in ``query_stock_basic``.  The current
  default download pool is the latest active, non-ST stock list. Older
  bars are fetched only for those current stocks. ``--universe-mode historical``
  retains the legacy collection of inactive/delisted securities.
* Raw, unadjusted bars only: ``adjustflag=3``.  Adjusted and unadjusted
  prices are never mixed.
* Frequencies: daily, weekly, monthly, 15-minute, 5-minute.  BaoStock does
  not support 1-minute bars (``error_code=10004012``); no 1-minute data is
  fabricated, split from 5-minute bars, or implied anywhere.
* Daily bars are downloaded first and carry ``isST``/``tradestatus`` for each
  historical day.  Those daily fields are the only source of truth for ST
  filtering of minute/weekly/monthly research reads -- the current security
  name is never used.

Storage
-------
``<root>/<frequency>/<code>/<year>.csv.gz`` holds the raw partition.  A
SQLite database at ``<root>/manifest.sqlite`` keeps securities, the trading
calendar, partition status/checkpoints, run history, and non-sensitive
events.  Writes are atomic (temp file + fsync + ``os.replace``) and the
manifest records a partition ``complete`` only when a non-empty response was
received and coverage was verified.

The module imports ``baostock`` lazily, so the core logic and the tests run
without network access.  Real use must install the bounded transport from
``tools.baostock_transport`` before login (``BaoStockAPI.login`` does this).

CLI
---
::

    python -m tools.ashare_history plan     --root data/market-history
    python -m tools.ashare_history backfill --frequencies d,w,m,15,5
    python -m tools.ashare_history update   --codes sh.600000
    python -m tools.ashare_history status   --json

Run real downloads through the transport wrapper so every socket read has a
hard deadline::

    python -u -m tools.baostock_transport backfill --root data/market-history

Only one downloader may run per root. BaoStock prohibits concurrent
connections, so legacy ``--workers`` values are clamped to one. The transport
wrapper holds a collector lease across discovery, login and collection, and
persists a daily budget counting every wire send, including pagination and
retries. Failures use bounded retries and hard socket deadlines.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import gzip
import io
import json
import logging
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

try:
    from .stock_universe import is_current_mainboard
except ImportError:  # standalone script
    from stock_universe import is_current_mainboard

try:
    from . import service_logging
except ImportError:  # standalone script
    import service_logging  # type: ignore[no-redef]

SCHEMA_VERSION = "1"
DEFAULT_ROOT = "data/market-history"
DEFAULT_START = "2020-01-01"
FREQ_ORDER = ("d", "w", "m", "15", "5")
FREQUENCY_DIRS = {"d": "d", "w": "w", "m": "m", "15": "15", "5": "5"}
UNSUPPORTED_FREQUENCIES = {
    "1": (
        "BaoStock does not support 1-minute bars: query_history_k_data_plus "
        "returns error_code=10004012. No 1m data is downloaded or synthesized."
    )
}

DAILY_FIELDS = [
    "date", "code", "open", "high", "low", "close", "preclose", "volume",
    "amount", "adjustflag", "turn", "tradestatus", "pctChg", "peTTM",
    "pbMRQ", "psTTM", "pcfNcfTTM", "isST",
]
# Fields usable for weekly/monthly.  BaoStock rejects daily-only fields
# (preclose/tradestatus/isST/... ) for w/m with error 10004012.
WEEKLY_MONTHLY_FIELDS = [
    "date", "code", "open", "high", "low", "close", "volume", "amount",
    "adjustflag", "turn", "pctChg",
]
MINUTE_FIELDS = [
    "date", "time", "code", "open", "high", "low", "close", "volume",
    "amount", "adjustflag",
]

FREQ_SPEC = {
    "d": {"fields": DAILY_FIELDS, "key": ("date",), "chunk": "year"},
    "w": {"fields": WEEKLY_MONTHLY_FIELDS, "key": ("date",), "chunk": "year"},
    "m": {"fields": WEEKLY_MONTHLY_FIELDS, "key": ("date",), "chunk": "year"},
    # Minute partitions fit comfortably in one yearly response (5m ≈ 11.7k
    # rows) and BaoStock returns them in a single request.  Monthly chunking
    # multiplied both request latency and the per-call throttle by 12.
    "15": {"fields": MINUTE_FIELDS, "key": ("date", "time"), "chunk": "year"},
    "5": {"fields": MINUTE_FIELDS, "key": ("date", "time"), "chunk": "year"},
}

MAIN_BOARD_RE = re.compile(r"^(?:sh\.60[0135]\d{3}|sz\.00[0123]\d{3})$")
BJ_TZ = timezone(timedelta(hours=8))
ADJUSTFLAG_RAW = "3"
SOURCE = "baostock"

STATUS_COMPLETE = "complete"
STATUS_GAP = "coverage_gap"
STATUS_EXPECTED_EMPTY = "expected_empty"
STATUS_FAILED = "failed"
STATUS_IN_PROGRESS = "in_progress"

FATAL_BAOSTOCK_CODES = {"10004012", "10001011"}


# --------------------------------------------------------------------------
# errors / small helpers
# --------------------------------------------------------------------------

class AShareHistoryError(RuntimeError):
    pass


class UnsupportedFrequency(AShareHistoryError):
    pass


class LockBusy(AShareHistoryError):
    pass


class GuardExceeded(AShareHistoryError):
    pass


class BaoStockError(AShareHistoryError):
    pass


class BaoStockFatal(BaoStockError):
    pass


class BaoStockQueryError(BaoStockError):
    pass


class DataIntegrityError(AShareHistoryError):
    pass


def log_stdio(message: str) -> None:
    """Print progress for the console and mirror it to the daily service log."""
    clean = service_logging.redact(message, limit=0)
    print(clean, flush=True)
    logging.getLogger("ai_invest.market-history").info("%s", clean)


def _now_bj() -> datetime:
    return datetime.now(BJ_TZ)


def _iso_now() -> str:
    return _now_bj().isoformat(timespec="seconds")


def parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return date(int(value[:4]), int(value[4:6]), int(value[6:]))
    return date.fromisoformat(value[:10])


def _fmt(d: Optional[date]) -> Optional[str]:
    return d.isoformat() if d else None


def _truncate(text, limit: int = 500) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _fmt_decimal(value, places: int = 4) -> str:
    """Format a derived numeric value without scientific notation."""
    quantum = Decimal(1).scaleb(-places)
    return format(Decimal(value).quantize(quantum, rounding=ROUND_HALF_UP), "f")


def _num(value):
    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return None
    try:
        return float(text)
    except ValueError:
        return text


def _int_or_none(value):
    number = _num(value)
    if number is None or isinstance(number, str):
        return number
    return int(number)


def month_chunks(start: date, end: date) -> Iterator[Tuple[date, date]]:
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        if cursor.month == 12:
            next_month = date(cursor.year + 1, 1, 1)
        else:
            next_month = date(cursor.year, cursor.month + 1, 1)
        yield max(start, cursor), min(end, next_month - timedelta(days=1))
        cursor = next_month


def parse_frequencies(raw: str) -> List[str]:
    values = [v.strip() for v in str(raw).split(",") if v.strip()]
    if not values:
        raise UnsupportedFrequency("no frequencies requested")
    for value in values:
        if value in UNSUPPORTED_FREQUENCIES:
            raise UnsupportedFrequency(UNSUPPORTED_FREQUENCIES[value])
        if value not in FREQ_SPEC:
            raise UnsupportedFrequency(
                "unsupported frequency %r; supported: %s" % (value, ",".join(FREQ_ORDER))
            )
    return sorted(set(values), key=FREQ_ORDER.index)


def parse_codes(raw: Optional[str]) -> Optional[List[str]]:
    if not raw:
        return None
    values = [v.strip() for v in re.split(r"[,\s]+", raw) if v.strip()]
    return values or None


# --------------------------------------------------------------------------
# manifest
# --------------------------------------------------------------------------

class Manifest:
    """SQLite state store.  One connection, used serially."""

    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "manifest.sqlite"
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        # Workers write short transactions; the busytimeout absorbs the rare
        # collision instead of failing a partition.  The journal mode stays
        # DELETE so backups/retention still see a single manifest file.
        self.conn.execute("PRAGMA busy_timeout=60000")
        self.conn.execute("PRAGMA journal_mode=DELETE")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    def _init_schema(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS securities (
                code TEXT PRIMARY KEY,
                name TEXT,
                ipo_date TEXT,
                out_date TEXT,
                type TEXT,
                status TEXT,
                board TEXT,
                first_seen TEXT,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS calendar (
                date TEXT PRIMARY KEY,
                is_trading_day INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS partitions (
                frequency TEXT NOT NULL,
                code TEXT NOT NULL,
                year INTEGER NOT NULL,
                status TEXT NOT NULL,
                rows INTEGER NOT NULL DEFAULT 0,
                min_key TEXT,
                max_key TEXT,
                expected_days INTEGER,
                observed_days INTEGER,
                gap_days INTEGER NOT NULL DEFAULT 0,
                expected_empty_reason TEXT,
                note TEXT,
                adjustflag TEXT NOT NULL DEFAULT '3',
                source TEXT NOT NULL DEFAULT 'baostock',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                started_at TEXT,
                updated_at TEXT,
                PRIMARY KEY (frequency, code, year)
            );
            CREATE INDEX IF NOT EXISTS idx_partitions_status
                ON partitions (status, frequency);
            CREATE TABLE IF NOT EXISTS source_attempts (
                frequency TEXT, code TEXT, year INTEGER, policy TEXT,
                PRIMARY KEY(frequency,code,year)
            );
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                command TEXT,
                args TEXT,
                pid INTEGER,
                started_at TEXT,
                finished_at TEXT,
                status TEXT,
                note TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                level TEXT,
                frequency TEXT,
                code TEXT,
                year INTEGER,
                kind TEXT,
                message TEXT
            );
            """
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        self.conn.commit()

    # -- meta ------------------------------------------------------------
    def get_meta(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value):
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, "" if value is None else str(value)),
        )
        self.conn.commit()

    # -- securities ------------------------------------------------------
    def upsert_security(self, item: Dict[str, str], snapshot_at=None) -> None:
        now = snapshot_at or _iso_now()
        self.conn.execute(
            """
            INSERT INTO securities(code, name, ipo_date, out_date, type, status,
                                   board, first_seen, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name=excluded.name,
                ipo_date=excluded.ipo_date,
                out_date=excluded.out_date,
                type=excluded.type,
                status=excluded.status,
                board=excluded.board,
                updated_at=excluded.updated_at
            """,
            (
                item["code"], item.get("name", ""), item.get("ipo_date", ""),
                item.get("out_date", ""), item.get("type", "1"),
                item.get("status", ""), item.get("board", ""), now, now,
            ),
        )

    def upsert_securities(self, items: Iterable[Dict[str, str]], source="baostock") -> int:
        count = 0
        snapshot_at = _iso_now()
        with self.conn:
            for item in items:
                self.upsert_security(item, snapshot_at=snapshot_at)
                count += 1
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('stock_snapshot_at',?)", (snapshot_at,))
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('stock_snapshot_source',?)", (source,))
        return count

    def load_securities(self) -> List[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM securities ORDER BY code")
        )

    def security(self, code: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM securities WHERE code=?", (code,)
        ).fetchone()

    # -- calendar --------------------------------------------------------
    def replace_calendar(self, rows: Iterable[Tuple[str, int]]) -> int:
        rows = list(rows)
        with self.conn:
            self.conn.executemany(
                "INSERT INTO calendar(date, is_trading_day) VALUES (?, ?) "
                "ON CONFLICT(date) DO UPDATE SET is_trading_day=excluded.is_trading_day",
                rows,
            )
        return len(rows)

    def calendar_range(self) -> Tuple[Optional[str], Optional[str]]:
        row = self.conn.execute(
            "SELECT MIN(date) AS lo, MAX(date) AS hi FROM calendar"
        ).fetchone()
        return (row["lo"], row["hi"]) if row else (None, None)

    def trading_days(self, start: date, end: date) -> List[str]:
        rows = self.conn.execute(
            "SELECT date FROM calendar WHERE is_trading_day=1 "
            "AND date BETWEEN ? AND ? ORDER BY date",
            (start.isoformat(), end.isoformat()),
        )
        return [r["date"] for r in rows]

    def is_trading_day(self, day: date) -> Optional[bool]:
        row = self.conn.execute(
            "SELECT is_trading_day FROM calendar WHERE date=?", (day.isoformat(),)
        ).fetchone()
        return None if row is None else bool(row["is_trading_day"])

    # -- partitions ------------------------------------------------------
    def get_partition(self, frequency: str, code: str, year: int):
        return self.conn.execute(
            "SELECT * FROM partitions WHERE frequency=? AND code=? AND year=?",
            (frequency, code, year),
        ).fetchone()

    def partition_map(self) -> Dict[Tuple[str, str, int], str]:
        return {
            (r["frequency"], r["code"], int(r["year"])): r["status"]
            for r in self.conn.execute("SELECT frequency, code, year, status FROM partitions")
        }

    def record_partition(
        self,
        *,
        frequency: str,
        code: str,
        year: int,
        status: str,
        rows: int = 0,
        min_key: Optional[str] = None,
        max_key: Optional[str] = None,
        expected_days: Optional[int] = None,
        observed_days: Optional[int] = None,
        gap_days: int = 0,
        expected_empty_reason: Optional[str] = None,
        note: Optional[str] = None,
        attempts: int = 0,
        last_error: Optional[str] = None,
        adjustflag: str = ADJUSTFLAG_RAW,
        source: str = SOURCE,
    ) -> None:
        """写入/更新一个年分区的覆盖元数据。

        attempts 采用累加而不是覆盖，便于发现「反复失败但目录看起来存在」的分区；
        其余字段以本次采集结果为准。
        """
        now = _iso_now()
        self.conn.execute(
            """
            INSERT INTO partitions(
                frequency, code, year, status, rows, min_key, max_key,
                expected_days, observed_days, gap_days, expected_empty_reason,
                note, adjustflag, source, attempts, last_error, started_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(frequency, code, year) DO UPDATE SET
                status=excluded.status,
                rows=excluded.rows,
                min_key=excluded.min_key,
                max_key=excluded.max_key,
                expected_days=excluded.expected_days,
                observed_days=excluded.observed_days,
                gap_days=excluded.gap_days,
                expected_empty_reason=excluded.expected_empty_reason,
                note=excluded.note,
                adjustflag=excluded.adjustflag,
                source=excluded.source,
                attempts=partitions.attempts + excluded.attempts,
                last_error=excluded.last_error,
                updated_at=excluded.updated_at
            """,
            (
                frequency, code, int(year), status, int(rows), min_key, max_key,
                expected_days, observed_days, int(gap_days), expected_empty_reason,
                note, adjustflag, source, int(attempts), last_error, now, now,
            ),
        )
        self.conn.commit()

    def mark_in_progress(self, frequency: str, code: str, year: int) -> None:
        """采集开始前先标记 in_progress，进程被中断时 next run 能识别脏分区。"""
        now = _iso_now()
        self.conn.execute(
            """
            INSERT INTO partitions(frequency, code, year, status, started_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(frequency, code, year) DO UPDATE SET
                status=excluded.status, started_at=excluded.started_at,
                updated_at=excluded.updated_at
            """,
            (frequency, code, int(year), STATUS_IN_PROGRESS, now, now),
        )
        self.conn.commit()

    def add_event(self, level: str, kind: str, message: str,
                  frequency: Optional[str] = None, code: Optional[str] = None,
                  year: Optional[int] = None) -> None:
        """追加一条审计事件；message 会截断，避免异常栈把 manifest 撑大。"""
        self.conn.execute(
            "INSERT INTO events(ts, level, frequency, code, year, kind, message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_iso_now(), level, frequency, code, year, kind, _truncate(message)),
        )
        self.conn.commit()

    # -- runs ------------------------------------------------------------
    def start_run(self, command: str, args: Dict) -> int:
        """记录一次采集运行，返回 run_id 供 finish_run 收尾。"""
        cur = self.conn.execute(
            "INSERT INTO runs(command, args, pid, started_at, status) VALUES (?, ?, ?, ?, ?)",
            (command, json.dumps(args, ensure_ascii=False, sort_keys=True),
             os.getpid(), _iso_now(), "running"),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, note: str = "") -> None:
        """更新运行结束状态与备注。"""
        self.conn.execute(
            "UPDATE runs SET finished_at=?, status=?, note=? WHERE id=?",
            (_iso_now(), status, _truncate(note), run_id),
        )
        self.conn.commit()

    # -- reporting -------------------------------------------------------
    def frequency_summary(self) -> Dict[str, Dict[str, Dict]]:
        """按频率/状态聚合分区数量、行数、日期范围与缺口天数。"""
        summary: Dict[str, Dict[str, Dict]] = {}
        for row in self.conn.execute(
            """
            SELECT frequency, status, COUNT(*) AS n, COALESCE(SUM(rows), 0) AS rows,
                   MIN(min_key) AS mn, MAX(max_key) AS mx,
                   COALESCE(SUM(gap_days), 0) AS gaps
            FROM partitions GROUP BY frequency, status
            """
        ):
            freq = row["frequency"]
            summary.setdefault(freq, {})[row["status"]] = {
                "partitions": int(row["n"]),
                "rows": int(row["rows"]),
                "min_key": row["mn"],
                "max_key": row["mx"],
                "gap_days": int(row["gaps"]),
            }
        return summary

    def recent_failures(self, limit: int = 10) -> List[Dict]:
        """最近失败/有缺口的分区，用于 CLI status 和运维排查。"""
        rows = self.conn.execute(
            """
            SELECT frequency, code, year, status, gap_days, last_error, updated_at
            FROM partitions
            WHERE status IN ('failed', 'coverage_gap')
            ORDER BY updated_at DESC LIMIT ?
            """,
            (int(limit),),
        )
        return [dict(r) for r in rows]

    def missing_complete_files(self, root: Path) -> List[Dict]:
        """找出 manifest 标记 complete、但磁盘文件已丢失的分区。"""
        missing = []
        for row in self.conn.execute(
            "SELECT frequency, code, year FROM partitions "
            "WHERE status=? ORDER BY frequency, code, year",
            (STATUS_COMPLETE,),
        ):
            path = partition_path(root, row["frequency"], row["code"], int(row["year"]))
            if not path.exists():
                missing.append(dict(row))
        return missing


# --------------------------------------------------------------------------
# paths / raw partition IO
# --------------------------------------------------------------------------

def partition_path(root: Path, frequency: str, code: str, year: int) -> Path:
    """<root>/<frequency>/<code>/<year>.csv.gz 的唯一路径约定。"""
    return Path(root) / FREQUENCY_DIRS[frequency] / code / ("%d.csv.gz" % int(year))


def csv_columns(frequency: str) -> List[str]:
    return list(FREQ_SPEC[frequency]["fields"]) + ["source", "quality"]


def write_partition_atomic(path: Path, frequency: str, rows_by_key: Dict[Tuple, Dict]) -> None:
    """Write a deterministic gzip CSV partition atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = csv_columns(frequency)
    tmp = path.with_name("%s.tmp.%d" % (path.name, os.getpid()))
    try:
        with open(tmp, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                with io.TextIOWrapper(gz, encoding="utf-8", newline="") as text:
                    writer = csv.DictWriter(text, fieldnames=columns, extrasaction="ignore")
                    writer.writeheader()
                    for key in sorted(rows_by_key):
                        writer.writerow(rows_by_key[key])
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def read_partition_rows(path: Path) -> List[Dict[str, str]]:
    """读取一个 gzip CSV 分区；不存在时返回空列表，交给调用方判断是否算缺口。"""
    if not path.exists():
        return []
    with gzip.open(str(path), "rt", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def partition_key(frequency: str, row: Dict[str, str]) -> Tuple:
    """分区的业务主键：日/周/月按日期，分钟线按 (日期, 时间标签)。"""
    return tuple(str(row[k]) for k in FREQ_SPEC[frequency]["key"])


def verify_raw_adjustflag(rows: Iterable[Dict[str, str]], where: str) -> None:
    """拒绝任何非原始价（adjustflag!=3）的行，防止复权口径混入历史库。"""
    for row in rows:
        flag = str(row.get("adjustflag", "")).strip()
        if flag != ADJUSTFLAG_RAW:
            raise DataIntegrityError(
                "%s contains adjustflag=%r; only raw (adjustflag=3) data may be mixed"
                % (where, flag)
            )


# --------------------------------------------------------------------------
# lock
# --------------------------------------------------------------------------

@contextmanager
def file_lock(root: Path):
    """非阻塞文件锁；拿不到时抛 LockBusy 并带上持锁 pid，绝不排队等待。"""
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".lock"
    handle = open(lock_path, "a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            holder = handle.read().strip() or "unknown"
            raise LockBusy(
                "another downloader holds %s (pid %s)" % (lock_path, holder)
            )
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        os.fsync(handle.fileno())
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        handle.close()


# --------------------------------------------------------------------------
# BaoStock session
# --------------------------------------------------------------------------

class BaoStockAPI:
    """Serial, retry-bounded BaoStock session.

    Every call is retried at most ``retries`` times.  A re-login happens
    between attempts.  Consecutive failures abort the run instead of looping
    forever on a dead socket.  ``tools.baostock_transport.install`` is applied
    before login so an EOF before the response terminator raises instead of
    spinning.
    """

    def __init__(self, transport_seconds: float = 20, throttle: float = 0.25,
                 retries: int = 3, max_consecutive_failures: int = 6,
                 log=log_stdio):
        self.transport_seconds = float(transport_seconds)
        self.throttle = max(0.0, float(throttle))
        self.retries = max(1, int(retries))
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.log = log
        self._bs = None
        self._logged_in = False
        self.call_count = 0
        self._consecutive_failures = 0
        self._transport_installed = False

    # -- lifecycle -------------------------------------------------------
    def _load(self):
        if self._bs is None:
            import baostock as bs  # lazy: tests never need it
            self._bs = bs

    def _install_transport(self):
        if self._transport_installed:
            return
        try:
            from tools.baostock_transport import install
        except Exception:
            repo_root = Path(__file__).resolve().parents[1]
            if str(repo_root) not in sys.path:
                sys.path.insert(0, str(repo_root))
            from tools.baostock_transport import install
        install(seconds=self.transport_seconds)
        self._transport_installed = True
        self.log("[transport] bounded socket deadline=%.1fs" % self.transport_seconds)

    def login(self) -> None:
        self._load()
        self._install_transport()
        result = self._bs.login()
        if getattr(result, "error_code", "1") != "0":
            raise BaoStockError(
                "login failed: %s %s"
                % (getattr(result, "error_code", "?"), getattr(result, "error_msg", "?"))
            )
        self._logged_in = True
        self.log("[login] ok")

    def logout(self) -> None:
        if self._bs is None:
            return
        try:
            if self._logged_in:
                self._bs.logout()
        except Exception as exc:  # logout must never mask a real result
            self.log("[logout] ignored error: %s" % _truncate(exc))
        finally:
            self._logged_in = False

    def relogin(self) -> None:
        self.log("[login] reconnecting")
        try:
            if self._logged_in and self._bs is not None:
                self._bs.logout()
        except Exception:
            pass
        self._logged_in = False
        time.sleep(min(2.0, 0.25 * (self._consecutive_failures + 1)))
        result = self._bs.login()
        if getattr(result, "error_code", "1") != "0":
            raise BaoStockError("re-login failed: %s" % getattr(result, "error_msg", "?"))
        self._logged_in = True

    # -- retry wrapper ---------------------------------------------------
    def _call(self, label: str, fn):
        last_error = None
        for attempt in range(1, self.retries + 1):
            if self.throttle:
                time.sleep(self.throttle)
            self.call_count += 1
            try:
                value = fn()
                self._consecutive_failures = 0
                return value
            except BaoStockFatal:
                raise
            except Exception as exc:
                last_error = exc
                self._consecutive_failures += 1
                self.log("[retry] %s attempt %d/%d failed: %s"
                         % (label, attempt, self.retries, _truncate(exc)))
                if self._consecutive_failures >= self.max_consecutive_failures:
                    raise BaoStockFatal(
                        "aborting after %d consecutive failures; last: %s"
                        % (self._consecutive_failures, _truncate(last_error))
                    )
                if attempt < self.retries:
                    try:
                        self.relogin()
                    except Exception as login_exc:
                        last_error = login_exc
                    time.sleep(min(8.0, 2 ** (attempt - 1)))
        raise BaoStockQueryError("%s failed after %d attempts: %s"
                                 % (label, self.retries, _truncate(last_error)))

    @staticmethod
    def _check_result(rs, label: str) -> None:
        code = str(getattr(rs, "error_code", "?"))
        if code == "0":
            return
        message = "%s: error_code=%s error_msg=%s" % (
            label, code, getattr(rs, "error_msg", ""))
        if code in FATAL_BAOSTOCK_CODES or not str(getattr(rs, "fields", "")):
            # 10004012 is a request-shape error (bad field/frequency): never retry.
            if code in FATAL_BAOSTOCK_CODES:
                raise BaoStockFatal(message)
        raise BaoStockQueryError(message)

    @staticmethod
    def _drain(rs) -> Tuple[List[str], List[List[str]]]:
        fields = list(rs.fields or [])
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        BaoStockAPI._check_result(rs, "paginated response")
        return fields, rows

    # -- endpoints -------------------------------------------------------
    def query_stock_basic(self, code: str = "") -> Tuple[List[str], List[List[str]]]:
        def once():
            self._load()
            rs = self._bs.query_stock_basic(code=code) if code else self._bs.query_stock_basic()
            self._check_result(rs, "query_stock_basic")
            return self._drain(rs)

        return self._call("query_stock_basic", once)

    def query_trade_dates(self, start: date, end: date) -> List[Tuple[str, int]]:
        def once():
            self._load()
            rs = self._bs.query_trade_dates(
                start_date=start.isoformat(), end_date=end.isoformat())
            self._check_result(rs, "query_trade_dates")
            fields, rows = self._drain(rs)
            result = []
            for row in rows:
                if len(row) < 2:
                    raise BaoStockQueryError("query_trade_dates returned short row %r" % (row,))
                result.append((str(row[0])[:10], 1 if str(row[1]).strip() == "1" else 0))
            return result

        return self._call("query_trade_dates[%s..%s]" % (start, end), once)

    def query_history_k_data_plus(self, code: str, fields: Sequence[str],
                                  start: date, end: date, frequency: str,
                                  adjustflag: str = ADJUSTFLAG_RAW
                                  ) -> Tuple[List[str], List[List[str]]]:
        field_text = ",".join(fields)

        def once():
            self._load()
            rs = self._bs.query_history_k_data_plus(
                code, field_text, start_date=start.isoformat(),
                end_date=end.isoformat(), frequency=frequency,
                adjustflag=adjustflag)
            self._check_result(
                rs, "query_history_k_data_plus(%s,%s,%s..%s)"
                % (code, frequency, start, end))
            return self._drain(rs)

        return self._call(
            "kline(%s,%s,%s..%s)" % (code, frequency, start, end), once)


# --------------------------------------------------------------------------
# calendar / latest closed trading day
# --------------------------------------------------------------------------

def ensure_calendar(manifest: Manifest, api, start: date, end: date,
                    log=log_stdio) -> None:
    lo, hi = manifest.calendar_range()
    if lo and hi and lo <= start.isoformat() and hi >= end.isoformat():
        return
    log("[calendar] fetching %s..%s" % (start, end))
    rows = api.query_trade_dates(start, end)
    if not rows:
        raise BaoStockError("trading calendar returned no rows for %s..%s" % (start, end))
    count = manifest.replace_calendar(rows)
    manifest.add_event("info", "calendar", "stored %d calendar days" % count)
    log("[calendar] stored %d days" % count)


def latest_closed_trading_day(manifest: Manifest, api=None, now: Optional[datetime] = None,
                              log=log_stdio) -> str:
    """Return the latest Beijing-time trading day whose session has closed."""
    now = now or _now_bj()
    today = now.date()
    lookback = today - timedelta(days=45)
    lo, hi = manifest.calendar_range()
    if not (lo and hi and lo <= lookback.isoformat() and hi >= today.isoformat()):
        if api is None:
            raise BaoStockError("calendar does not cover %s..%s and no API is available"
                                % (lookback, today))
        ensure_calendar(manifest, api, lookback, today, log=log)
    days = manifest.trading_days(lookback, today)
    if today.isoformat() in days and now.time() >= dtime(15, 0):
        return today.isoformat()
    previous = [d for d in days if d < today.isoformat()]
    if not previous:
        raise BaoStockError("no closed trading day found in the last 45 days")
    return previous[-1]


# --------------------------------------------------------------------------
# downloader
# --------------------------------------------------------------------------

class Downloader:
    def __init__(
        self,
        root=DEFAULT_ROOT,
        *,
        api=None,
        start: str = DEFAULT_START,
        end: Optional[str] = None,
        frequencies: Optional[Sequence[str]] = None,
        codes: Optional[Sequence[str]] = None,
        years: Optional[Sequence[int]] = None,
        force: bool = False,
        retry_gaps: bool = False,
        recent_only: bool = False,
        universe_mode: str = "latest",
        limit_codes: int = 0,
        max_runtime: float = 0.0,
        max_disk_gb: float = 0.0,
        use_lock: bool = True,
        shard: Optional[Tuple[int, int]] = None,
        record_run: bool = True,
        skip_discover: bool = False,
        derive_periods: bool = True,
        batch_daily: bool = True,
        log=log_stdio,
        now: Optional[datetime] = None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.api = api
        self.start = parse_date(start) or parse_date(DEFAULT_START)
        self.end = parse_date(end) if end else None
        self.frequencies = parse_frequencies(",".join(frequencies)) if frequencies else list(FREQ_ORDER)
        self.codes = list(codes) if codes else None
        self.years = [int(y) for y in years] if years else None
        self.force = bool(force)
        self.retry_gaps = bool(retry_gaps)
        self.recent_only = bool(recent_only)
        if universe_mode not in {"latest", "historical"}:
            raise ValueError("universe_mode must be latest or historical")
        self.universe_mode = universe_mode
        self.limit_codes = int(limit_codes or 0)
        self.max_runtime = float(max_runtime or 0)
        self.max_disk_gb = float(max_disk_gb or 0)
        self.use_lock = bool(use_lock)
        # ``shard`` is (index, count). Workers take whole stocks
        # (``securities[index::count]``) so daily partitions are present
        # before the weekly/monthly/minute coverage checks for the same stock.
        self.shard = ((int(shard[0]), int(shard[1])) if shard else None)
        self.record_run = bool(record_run)
        self.skip_discover = bool(skip_discover)
        self.derive_periods = bool(derive_periods)
        self.batch_daily = bool(batch_daily)
        self.log = log
        self.now = now
        self.manifest = Manifest(self.root)
        self._started_at = None
        self._disk_checked_at = 0.0
        # Backfill and optimized recent updates share local derivation;
        # cross-year daily batching remains a backfill-only optimization.
        self._derive_active = False
        self._bulk_daily = False
        # The batch cache holds one security's daily range at a time.  Keeping
        # all processed securities here would grow for the whole multi-day
        # backfill, so ``_select_daily_cache`` evicts it when the code changes.
        self._daily_cache_code: Optional[str] = None
        self._daily_range_cache: Dict[str, Dict[int, Dict[Tuple, Dict]]] = {}
        self._daily_range_failed = set()
        self._history_queries = defaultdict(int)
        self._derived_partitions = defaultdict(int)

    # -- setup -----------------------------------------------------------
    def close(self):
        self.manifest.close()

    def _guard(self):
        reserve = float(os.getenv('AI_INVEST_HISTORY_MIN_FREE_GB', '5')) * 1024**3
        if shutil.disk_usage(self.root).free < reserve:
            raise GuardExceeded('free disk space below configured history reserve')
        if self._started_at is None:
            self._started_at = time.monotonic()
        if self.max_runtime and time.monotonic() - self._started_at > self.max_runtime:
            raise GuardExceeded(
                "max runtime %.0fs exceeded; stopping before the next API call"
                % self.max_runtime)
        if self.max_disk_gb:
            now = time.monotonic()
            if now - self._disk_checked_at >= 60:
                self._disk_checked_at = now
                used = data_size_bytes(self.root)
                limit = self.max_disk_gb * (1024 ** 3)
                if used > limit:
                    raise GuardExceeded(
                        "data directory uses %.2f GiB, above --max-disk-gb %.2f"
                        % (used / (1024 ** 3), self.max_disk_gb))

    def _resolve_end(self) -> date:
        if self.end:
            return self.end
        if self.api is None:
            raise BaoStockError("an end date is required when no API is supplied")
        value = latest_closed_trading_day(self.manifest, self.api, now=self.now, log=self.log)
        return parse_date(value)

    def _setup(self) -> date:
        self._guard()
        end = self._resolve_end()
        if end < self.start:
            raise AShareHistoryError("end %s is before start %s" % (end, self.start))
        ensure_calendar(self.manifest, self.api, self.start, end, log=self.log)
        self.end = end
        self.manifest.set_meta("latest_end", end.isoformat())
        self.manifest.set_meta("default_start", self.start.isoformat())
        return end

    def discover(self) -> int:
        if self.api is None:
            raise BaoStockError("discovery requires an API session")
        fields, rows = self.api.query_stock_basic()
        if getattr(self.api, 'metadata_origin', None) == 'cache':
            self.log('[discover] retained cached stock metadata and its original timestamps')
            return len(self.manifest.load_securities())
        index = {name: i for i, name in enumerate(fields)}
        required = ("code", "code_name", "ipoDate", "outDate", "type", "status")

        def value(row, name, default=""):
            pos = index.get(name)
            if pos is None or pos >= len(row):
                return default
            return row[pos]

        items = []
        skipped = 0
        for row in rows:
            code = str(value(row, "code")).strip()
            if not code or str(value(row, "type")).strip() != "1":
                skipped += 1
                continue
            if not MAIN_BOARD_RE.match(code):
                skipped += 1
                continue
            items.append({
                "code": code,
                "name": str(value(row, "code_name")).strip(),
                "ipo_date": str(value(row, "ipoDate")).strip(),
                "out_date": str(value(row, "outDate")).strip(),
                "type": "1",
                "status": str(value(row, "status")).strip(),
                "board": "sh-main" if code.startswith("sh.") else "sz-main",
            })
        inserted = self.manifest.upsert_securities(items, source=getattr(self.api,'metadata_origin',None) or 'baostock')
        self.manifest.add_event(
            "info", "discovery",
            "stock_basic rows=%d kept=%d skipped=%d" % (len(rows), inserted, skipped))
        self.log("[discover] stock_basic=%d main-board=%d skipped=%d"
                 % (len(rows), inserted, skipped))
        return inserted

    def _selected_securities(self) -> List[sqlite3.Row]:
        securities = self.manifest.load_securities()
        if self.universe_mode == "latest":
            asof = (self.now or _now_bj()).date().isoformat()
            snapshot_at = self.manifest.get_meta('stock_snapshot_at')
            latest = max((str(s['updated_at'] or '')[:10] for s in securities), default='')
            securities = [s for s in securities if (s['updated_at']==snapshot_at if snapshot_at else str(s['updated_at'] or '')[:10]==latest)
                and is_current_mainboard(s['code'], s['name'], s['type'], s['status'],
                                         s['ipo_date'], s['out_date'], asof)]
        self.manifest.set_meta("download_universe_mode", self.universe_mode)
        if self.codes:
            wanted = list(dict.fromkeys(self.codes))
            by_code = {s["code"]: s for s in securities}
            missing = [c for c in wanted if c not in by_code]
            if missing:
                raise AShareHistoryError(
                    "codes not found in the selected universe: %s" % ", ".join(missing))
            securities = [by_code[c] for c in wanted]
        if self.limit_codes:
            securities = securities[: self.limit_codes]
        if self.shard:
            index, count = self.shard
            if count > 0:
                securities = securities[index::count]
        return securities

    def _valid_range(self, security, year: int) -> Tuple[Optional[date], Optional[date], Optional[str]]:
        year_start = date(year, 1, 1)
        year_end = date(year, 12, 31)
        eff_start = max(self.start, year_start)
        eff_end = min(self.end or year_end, year_end)
        ipo = parse_date(security["ipo_date"]) if security["ipo_date"] else None
        out = parse_date(security["out_date"]) if security["out_date"] else None
        if ipo and ipo > eff_start:
            eff_start = ipo
        if out and out < eff_end:
            eff_end = out
        if eff_end < eff_start:
            if ipo and ipo > eff_end:
                return None, None, "not_yet_listed"
            if out and out < eff_start:
                return None, None, "delisted"
            return None, None, "outside_range"
        if not self.manifest.trading_days(eff_start, eff_end):
            return None, None, "no_trading_days"
        return eff_start, eff_end, None

    def _years(self) -> List[int]:
        if self.years:
            return sorted(set(int(y) for y in self.years))
        end_year = (self.end or _now_bj().date()).year
        return list(range(self.start.year, end_year + 1))

    def _task_frequencies(self) -> List[str]:
        """Order source partitions before the partitions derived from them."""
        if not self._derive_active:
            return list(self.frequencies)
        order = []
        for frequency in ("d", "5", "15", "w", "m"):
            if frequency in self.frequencies:
                order.append(frequency)
        return order

    def _tasks(self, securities) -> Iterator[Dict]:
        for security in securities:
            for frequency in self._task_frequencies():
                for year in self._years():
                    eff_start, eff_end, reason = self._valid_range(security, year)
                    yield {
                        "security": security,
                        "code": security["code"],
                        "frequency": frequency,
                        "year": year,
                        "effective_start": eff_start,
                        "effective_end": eff_end,
                        "expected_empty_reason": reason,
                    }

    # -- naming ----------------------------------------------------------
    @staticmethod
    def _expected_empty_status(reason: str) -> str:
        return STATUS_EXPECTED_EMPTY

    # -- coverage reference helpers -------------------------------------
    def _daily_rows(self, code: str, year: int) -> List[Dict[str, str]]:
        rows = read_partition_rows(partition_path(self.root, "d", code, year))
        return rows

    def _daily_date_index(self, code: str, start: date, end: date
                          ) -> Dict[str, Dict[str, str]]:
        index: Dict[str, Dict[str, str]] = {}
        for year in range(start.year, end.year + 1):
            for row in self._daily_rows(code, year):
                day = str(row.get("date", ""))[:10]
                if start.isoformat() <= day <= end.isoformat():
                    index[day] = row
        return index

    def _daily_reference_complete(self, code: str, year: int) -> bool:
        rec = self.manifest.get_partition("d", code, year)
        return bool(rec and rec["status"] == STATUS_COMPLETE)

    def _daily_reference_ok(self, code: str, start: date, end: date) -> bool:
        for year in range(start.year, end.year + 1):
            if not self._daily_reference_complete(code, year):
                return False
        return True

    def _partition_bounds(self, task) -> Tuple[Optional[date], Optional[date]]:
        """Full requested bounds for the partition (not the update tail)."""
        year = int(task["year"])
        security = task["security"]
        full_start = max(self.start, date(year, 1, 1))
        full_end = min(self.end or date(year, 12, 31), date(year, 12, 31))
        ipo = parse_date(security["ipo_date"]) if security["ipo_date"] else None
        out = parse_date(security["out_date"]) if security["out_date"] else None
        if ipo and ipo > full_start:
            full_start = ipo
        if out and out < full_end:
            full_end = out
        if full_end < full_start:
            return None, None
        return full_start, full_end

    def _expected_daily_days(self, task) -> int:
        start, end = self._partition_bounds(task)
        if start is None:
            return 0
        return len(self.manifest.trading_days(start, end))

    def _expected_weekly_dates(self, task) -> Optional[List[str]]:
        if not self._daily_reference_complete(task["code"], task["year"]):
            return None
        start, end = self._partition_bounds(task)
        if start is None or not self._daily_reference_ok(task["code"], start, end):
            return None
        ref = self._daily_date_index(task["code"], start, end)
        if not ref:
            return None
        groups: Dict[Tuple[int, int], str] = {}
        # A week ending in January belongs to the January partition even if
        # its first trading days were in December. Include calendar context,
        # bounded by this run's real cutoff, rather than splitting at Dec 31.
        through = min(end + timedelta(days=6), self.end or end)
        ref.update(self._daily_date_index(task['code'], start - timedelta(days=6), through))
        if any(row.get('tradestatus') not in {'0', '1'} for row in ref.values()):
            return None
        for day in self.manifest.trading_days(start - timedelta(days=6), through):
            iso = date.fromisoformat(day).isocalendar()
            groups[(iso[0], iso[1])] = day
        ref_weeks = {date.fromisoformat(day).isocalendar()[:2]
                     for day, row in ref.items() if row.get('tradestatus') == '1'}
        return sorted(day for week, day in groups.items() if week in ref_weeks
                      and start.isoformat() <= day <= end.isoformat())

    def _expected_monthly_dates(self, task) -> Optional[List[str]]:
        if not self._daily_reference_complete(task["code"], task["year"]):
            return None
        start, end = self._partition_bounds(task)
        if start is None or not self._daily_reference_ok(task["code"], start, end):
            return None
        ref = self._daily_date_index(task["code"], start, end)
        if not ref:
            return None
        if any(row.get('tradestatus') not in {'0', '1'} for row in ref.values()):
            return None
        groups: Dict[Tuple[int, int], str] = {}
        for day in sorted(ref):
            dt = date.fromisoformat(day)
            groups.setdefault((dt.year, dt.month), []).append(day)
        return sorted(days[-1] for days in groups.values()
                      if any(ref[day].get('tradestatus') == '1' for day in days))

    def _expected_minute_days(self, task) -> Optional[List[str]]:
        if not self._daily_reference_complete(task["code"], task["year"]):
            return None
        start, end = self._partition_bounds(task)
        if start is None or not self._daily_reference_ok(task["code"], start, end):
            return None
        ref = self._daily_date_index(task["code"], start, end)
        if not ref:
            return None
        if any(row.get('tradestatus') not in {'0', '1'} for row in ref.values()):
            return None
        return sorted(day for day, row in ref.items()
                      if str(row.get("tradestatus", "1")).strip() == "1")

    def _coverage(self, task, rows_by_key: Dict[Tuple, Dict]) -> Tuple[Optional[int], int, int, Optional[str]]:
        frequency = task["frequency"]
        # Raw no-trade placeholders remain in the archive, but do not count
        # as extra traded periods. Require complete daily evidence and zero
        # turnover; conflicting trades on a suspended day remain a gap.
        rows_by_key = self._coverage_rows(task, rows_by_key)
        observed_keys = sorted(rows_by_key)
        observed_days = len({key[0] for key in observed_keys})
        note = None
        if frequency == "d":
            expected = self._expected_daily_days(task)
            observed_dates = {key[0] for key in observed_keys}
            start, end = self._partition_bounds(task)
            expected_dates = (self.manifest.trading_days(start, end)
                              if start is not None else [])
            missing = [day for day in expected_dates if day not in observed_dates]
            return expected, observed_days, len(missing), note
        if frequency in ("w", "m"):
            expected_dates = (self._expected_weekly_dates(task) if frequency == "w"
                              else self._expected_monthly_dates(task))
            if expected_dates is None:
                note = "daily_reference_missing"
                return None, observed_days, 0, note
            observed_dates = {key[0] for key in observed_keys}
            missing = sorted(set(expected_dates) - observed_dates)
            extra = sorted(observed_dates - set(expected_dates))
            return len(expected_dates), observed_days, len(missing) + len(extra), note
        expected_days = self._expected_minute_days(task)
        if expected_days is None:
            note = "daily_reference_missing"
            return None, observed_days, 0, note
        observed_dates = {key[0] for key in observed_keys}
        step = int(frequency)
        expected_marks = {f"{minute // 60:02d}{minute % 60:02d}"
                          for base in (570, 780)
                          for minute in range(base + step, base + 121, step)}
        bad_days = set(expected_days) ^ observed_dates
        # Group end labels once instead of rescanning every row for each day
        # (a full 5m year is ~11.7k rows × ~242 days).
        marks_by_day: Dict[str, set] = {}
        for row in rows_by_key.values():
            marks_by_day.setdefault(str(row.get("date", "")), set()).add(
                str(row.get("time", ""))[8:12])
        for day in expected_days:
            if marks_by_day.get(day, set()) != expected_marks:
                bad_days.add(day)
        if bad_days:
            note = "missing trading days or incomplete intraday end-label coverage"
        return len(expected_days), observed_days, len(bad_days), note

    def _coverage_rows(self, task, rows):
        frequency = task['frequency']
        if frequency == 'd' or not self._daily_reference_complete(task['code'], task['year']):
            return rows
        start, end = self._partition_bounds(task)
        if start is None:
            return rows
        ref = self._daily_date_index(task['code'], start, end)
        active_periods = set()
        known_periods = set()
        def period(day):
            at = date.fromisoformat(day)
            if frequency == 'w':return at.isocalendar()[:2]
            if frequency == 'm':return (at.year, at.month)
            return day
        if frequency == 'w':
            ref.update(self._daily_date_index(task['code'], start - timedelta(days=6),
                                            min(end + timedelta(days=6), self.end or end)))
        if any(row.get('tradestatus') not in {'0', '1'} for row in ref.values()):
            return rows
        for day, row in ref.items():
            known_periods.add(period(day))
            if row.get('tradestatus') == '1':active_periods.add(period(day))
        output = {}
        for key, row in rows.items():
            p = period(row['date'])
            zero = all(row.get(k) not in ('', None) and Decimal(row[k]) == 0
                       for k in ('volume', 'amount'))
            if p in known_periods and p not in active_periods and zero:
                continue
            output[key] = row
        return output

    # -- fetching --------------------------------------------------------
    def _query_chunks(self, task):
        frequency = task["frequency"]
        start, end = task["effective_start"], task["effective_end"]
        if FREQ_SPEC[frequency]["chunk"] == "month":
            return list(month_chunks(start, end))
        return [(start, end)]

    def _fetch_rows(self, task) -> Dict[Tuple, Dict]:
        """Return raw rows for one partition.

        Request-saving paths (daily batching is backfill-only):

        * daily bars are fetched once for the whole requested range and split
          into yearly partitions locally;
        * weekly/monthly bars are aggregated from daily bars, and 15-minute
          bars from 5-minute bars, instead of asking BaoStock for the same
          information a second time.

        Every derived path falls back to the original per-year native request
        when its reference partition is missing or incomplete.
        """
        frequency = task["frequency"]
        if frequency == "d" and self._bulk_daily:
            return self._fetch_daily_batch(task)
        if frequency in ("w", "m") and self._derive_active:
            try:
                derived = self._derive_daily_period(task)
            except GuardExceeded:
                raise
            except Exception as exc:
                self.log("[derive] %s %s %s fallback: %s"
                         % (frequency, task["code"], task["year"], _truncate(exc)))
                derived = None
            if derived is not None:
                self._derived_partitions[frequency] += 1
                return derived
        if frequency == "15" and self._derive_active:
            try:
                derived = self._derive_15m(task)
            except GuardExceeded:
                raise
            except Exception as exc:
                self.log("[derive] 15 %s %s fallback: %s"
                         % (task["code"], task["year"], _truncate(exc)))
                derived = None
            if derived is not None:
                self._derived_partitions[frequency] += 1
                return derived
        return self._fetch_rows_chunked(task)

    def _fetch_rows_chunked(self, task) -> Dict[Tuple, Dict]:
        frequency = task["frequency"]
        fields = FREQ_SPEC[frequency]["fields"]
        rows_by_key: Dict[Tuple, Dict] = {}
        for chunk_start, chunk_end in self._query_chunks(task):
            self._guard()
            self._history_queries[frequency] += 1
            api_fields, raw_rows = self.api.query_history_k_data_plus(
                task["code"], fields, chunk_start, chunk_end, frequency,
                adjustflag=ADJUSTFLAG_RAW)
            rows_by_key.update(self._normalize_rows(
                task, api_fields, raw_rows, chunk_start, chunk_end))
        return rows_by_key

    def _normalize_rows(self, task, api_fields: Sequence[str], raw_rows: Iterable[Sequence],
                        chunk_start: date, chunk_end: date) -> Dict[Tuple, Dict]:
        """Validate and type-normalize one provider response."""
        frequency = task["frequency"]
        fields = FREQ_SPEC[frequency]["fields"]
        mapping = {name: i for i, name in enumerate(api_fields)}
        missing_fields = [f for f in fields if f not in mapping]
        if missing_fields:
            raise BaoStockQueryError(
                "%s %s missing fields %s (returned %s)"
                % (task["code"], frequency, missing_fields, api_fields))
        rows_by_key: Dict[Tuple, Dict] = {}
        for raw in raw_rows:
            row = {name: str(raw[mapping[name]]) for name in fields}
            row["source"] = str(raw[mapping['source']]) if 'source' in mapping else SOURCE
            row["quality"] = str(raw[mapping['quality']]) if 'quality' in mapping else ''
            backup = row['source'].split('_daily_aggregate')[0] in {'sina','eastmoney','tencent'}
            if row.get("adjustflag") != ADJUSTFLAG_RAW:
                raise DataIntegrityError(
                    "%s %s returned adjustflag=%r; refusing adjusted data"
                    % (task["code"], frequency, row.get("adjustflag")))
            if row["code"] != task["code"]:
                raise DataIntegrityError("provider response contains the wrong security")
            day = date.fromisoformat(row["date"])
            if not chunk_start <= day <= chunk_end:
                raise DataIntegrityError("provider response date is outside the requested interval")
            # BaoStock represents a suspended day with repeated raw prices but
            # blank volume/amount/turn/pctChg.  No trade means zero turnover;
            # fill only these activity fields, never infer prices.
            if frequency == "d" and row.get("tradestatus") == "0":
                for field in ("volume", "amount", "turn", "pctChg"):
                    if row.get(field, "") == "":
                        row[field] = "0"
            # A fully suspended week/month has the same O/H/L/C and blank
            # activity fields.  Require all four prices to be present and
            # identical before treating the missing turnover as zero.
            if frequency in ("w", "m") and row.get("volume", "") == "":
                prices = [row.get(field, "") for field in
                          ("open", "high", "low", "close")]
                if all(prices) and len(set(prices)) == 1:
                    for field in ("volume", "amount", "turn"):
                        if row.get(field, "") == "":
                            row[field] = "0"
            numbers = {key: float(row[key]) for key in
                       ("open", "high", "low", "close", "volume")}
            if row['amount'] != '' or not backup:
                numbers['amount'] = float(row['amount'])
            if any(not math.isfinite(value) or value < 0 for value in numbers.values()):
                raise DataIntegrityError("provider response contains invalid numeric values")
            inactive = (numbers["volume"] == 0
                        and all(numbers[key] == 0 for key in ("open", "high", "low")))
            if not inactive and not (0 < numbers["low"] <= min(numbers["open"], numbers["close"])
                    <= max(numbers["open"], numbers["close"]) <= numbers["high"]):
                raise DataIntegrityError("provider OHLC envelope is inconsistent")
            if frequency == "d" and (row["isST"] not in ({"0", "1", ""} if backup else {"0", "1"})
                    or row["tradestatus"] not in ({"0", "1", ""} if backup else {"0", "1"})):
                raise DataIntegrityError("provider daily trading/ST status is unknown")
            if frequency == "d" and row["tradestatus"] == "1" and inactive:
                raise DataIntegrityError("active trading day has no valid prices")
            if frequency in {"5", "15"}:
                stamp = row["time"]
                if not (len(stamp) == 17 and stamp.isdigit()
                        and stamp[:8] == day.strftime("%Y%m%d") and stamp[12:] == "00000"):
                    raise DataIntegrityError("provider minute timestamp is invalid")
                minute = int(stamp[8:10]) * 60 + int(stamp[10:12])
                step = int(frequency)
                if not any(base < minute <= base + 120 and (minute - base) % step == 0
                           for base in (570, 780)):
                    raise DataIntegrityError("provider minute timestamp is not a regular end label")
            key = partition_key(frequency, row)
            if key in rows_by_key:
                raise DataIntegrityError("provider response contains duplicate bar keys")
            rows_by_key[key] = row
        return rows_by_key

    def _fetch_daily_batch(self, task) -> Dict[Tuple, Dict]:
        """Fetch a security's daily range once, then serve each year from cache."""
        code = task["code"]
        self._select_daily_cache(code)
        if code in self._daily_range_failed:
            return self._fetch_rows_chunked(task)
        cached = self._daily_range_cache.get(code)
        if cached is None:
            years = self._years()
            if not years:
                return self._fetch_rows_chunked(task)
            # Include a short warm-up window before the first year.  The first
            # weekly return needs the prior year's last close, and the return
            # also distinguishes an ex-dividend gap from an ordinary move.
            range_start = max(self.start, date(min(years), 1, 1)) - timedelta(days=10)
            range_end = min(self.end or date(max(years), 12, 31),
                            date(max(years), 12, 31))
            if range_end < range_start:
                return self._fetch_rows_chunked(task)
            try:
                self._guard()
                api_fields, raw_rows = self.api.query_history_k_data_plus(
                    code, DAILY_FIELDS, range_start, range_end, "d",
                    adjustflag=ADJUSTFLAG_RAW)
                normalized = self._normalize_rows(
                    task, api_fields, raw_rows, range_start, range_end)
            except Exception as exc:
                self._daily_range_failed.add(code)
                self.log("[daily batch] fallback %s: %s" % (code, _truncate(exc)))
                return self._fetch_rows_chunked(task)
            by_year: Dict[int, Dict[Tuple, Dict]] = defaultdict(dict)
            for key, row in normalized.items():
                by_year[int(row["date"][:4])][key] = row
            cached = dict(by_year)
            self._daily_range_cache[code] = cached
            self.log("[daily batch] %s range=%s..%s rows=%d"
                     % (code, range_start, range_end, len(normalized)))
        rows = cached.get(int(task["year"]), {})
        lo, hi = task["effective_start"], task["effective_end"]
        if lo is None or hi is None:
            return {}
        return {key: row for key, row in rows.items()
                if lo <= date.fromisoformat(row["date"]) <= hi}

    def _select_daily_cache(self, code: str) -> None:
        """Keep only the current security's daily rows in memory."""
        if self._daily_cache_code == code:
            return
        self._daily_cache_code = code
        self._daily_range_cache.clear()
        self._daily_range_failed.clear()

    def _daily_source_rows(self, code: str, year: int) -> List[Dict]:
        """Return daily rows for a derivation without issuing extra requests.

        Rows inside the selected backfill range come from the in-memory batch.
        A previous year may be read from disk only to obtain the closing price
        needed by the first weekly/monthly period.
        """
        self._select_daily_cache(code)
        cached = self._daily_range_cache.get(code)
        if cached is not None:
            if year in cached:
                return sorted(cached[year].values(), key=lambda row: row["date"])
            if year in set(self._years()):
                return []
        path = partition_path(self.root, "d", code, year)
        if not path.exists():
            return []
        rows = read_partition_rows(path)
        verify_raw_adjustflag(rows, str(path))
        return sorted(rows, key=lambda row: row["date"])

    def _derive_daily_period(self, task) -> Optional[Dict[Tuple, Dict]]:
        """Aggregate weekly/monthly bars from the completed daily partition."""
        frequency = task["frequency"]
        code = task["code"]
        year = int(task["year"])
        if not self._daily_reference_complete(code, year):
            return None
        rows = self._daily_source_rows(code, year)
        lo, hi = task["effective_start"], task["effective_end"]
        if lo is None or hi is None:
            return {}
        required = self.manifest.trading_days(lo, hi)
        if required and (not rows or rows[-1]['date'] < required[-1]):
            return None
        if frequency == "w":
            context_lo = lo - timedelta(days=6)
            context_hi = min(hi + timedelta(days=6), self.end or hi)
            rows = [*self._daily_source_rows(code, year - 1), *rows,
                    *self._daily_source_rows(code, year + 1)]
            rows = [row for row in rows
                    if context_lo <= date.fromisoformat(row['date']) <= context_hi]
            calendar_lo, _ = self.manifest.calendar_range()
            first_monday = lo - timedelta(days=lo.weekday())
            if calendar_lo and first_monday < date.fromisoformat(calendar_lo):
                # The first retained year may lack the prior week's calendar;
                # native weekly bars can provide the complete boundary period.
                return None
            expected = defaultdict(set)
            observed = defaultdict(set)
            for day in self.manifest.trading_days(context_lo, context_hi):
                expected[date.fromisoformat(day).isocalendar()[:2]].add(day)
            for row in rows:
                observed[date.fromisoformat(row['date']).isocalendar()[:2]].add(row['date'])
            ipo = task['security']['ipo_date'] or '0001-01-01'
            for week, days in expected.items():
                if lo.isoformat() <= max(days) <= hi.isoformat():
                    required = {day for day in days if day >= ipo}
                    if not required.issubset(observed[week]):
                        return None
        else:
            rows = [row for row in rows
                    if lo <= date.fromisoformat(row["date"]) <= hi]
        if not rows:
            return {}

        groups: Dict[Tuple, List[Dict]] = defaultdict(list)
        for row in rows:
            day = date.fromisoformat(row["date"])
            key = day.isocalendar()[:2] if frequency == "w" else (day.year, day.month)
            groups[key].append(row)

        previous_year_rows = self._daily_source_rows(code, year - 1)
        prev_close: Optional[Decimal] = None
        for row in reversed(previous_year_rows):
            try:
                close = Decimal(str(row.get("close", "")))
            except Exception:
                continue
            if row.get("tradestatus", "1") == "1" and close > 0:
                prev_close = close
                break

        output: Dict[Tuple, Dict] = {}
        for key in sorted(groups):
            part = sorted(groups[key], key=lambda row: row["date"])
            valid = [row for row in part
                     if row.get("tradestatus", "1") == "1"
                     and Decimal(str(row.get("close", "0"))) > 0]
            if not valid:
                continue
            last_day = part[-1]["date"]
            if not lo.isoformat() <= last_day <= hi.isoformat():
                continue
            pct_chg = self._period_pct_chg(part, prev_close)
            if pct_chg is None:
                return None
            amounts = [row.get("amount", "") for row in part]
            turns = [row.get("turn", "") for row in part]
            sources = {row.get("source") or SOURCE for row in part}
            output[(last_day,)] = {
                "date": last_day,
                "code": code,
                "open": _fmt_decimal(valid[0]["open"]),
                "high": _fmt_decimal(max(Decimal(str(row["high"])) for row in valid)),
                "low": _fmt_decimal(min(Decimal(str(row["low"])) for row in valid)),
                "close": _fmt_decimal(valid[-1]["close"]),
                "volume": str(int(sum(Decimal(str(row["volume"])) for row in part))),
                "amount": ("" if any(value in ("", None) for value in amounts)
                           else _fmt_decimal(sum(Decimal(str(value)) for value in amounts))),
                "adjustflag": ADJUSTFLAG_RAW,
                "turn": ("" if any(value in ("", None) for value in turns)
                         else _fmt_decimal(sum(Decimal(str(value)) for value in turns))),
                "pctChg": _fmt_decimal(pct_chg),
                "source": ("baostock_daily_aggregate"
                           if sources == {"baostock"} else "daily_aggregate"),
                "quality": ("derived_from_daily_weekly_v2" if frequency == "w"
                            else "derived_from_daily"),
            }
            prev_close = Decimal(str(valid[-1]["close"]))
        return output

    @staticmethod
    def _period_pct_chg(part: List[Dict], prev_close: Optional[Decimal]) -> Optional[Decimal]:
        """Compute the period return, including ex-dividend reference closes."""
        def number(row: Dict, field: str) -> Optional[Decimal]:
            value = str(row.get(field, "") or "").strip()
            if not value:
                return None
            try:
                return Decimal(value)
            except Exception:
                return None

        last_close = None
        for row in reversed(part):
            close = number(row, "close")
            if close is not None and close > 0:
                last_close = close
                break
        if last_close is None:
            return None

        corporate_action = False
        previous_close = None
        first_preclose = None
        for row in part:
            close = number(row, "close")
            preclose = number(row, "preclose")
            if first_preclose is None and preclose is not None and preclose > 0:
                first_preclose = preclose
            if (previous_close is not None and preclose is not None
                    and abs(preclose - previous_close) > Decimal("0.00005")):
                corporate_action = True
            if close is not None and close > 0:
                previous_close = close
        if (prev_close is not None and prev_close > 0
                and first_preclose is not None
                and abs(first_preclose - prev_close) > Decimal("0.00005")):
            # The first bar of a new year can already be ex-dividend relative
            # to the previous year's final close.
            corporate_action = True
        if prev_close is not None and prev_close > 0 and not corporate_action:
            return (last_close / prev_close - Decimal(1)) * Decimal(100)

        compounded = Decimal(1)
        used = False
        for row in part:
            close = number(row, "close")
            preclose = number(row, "preclose")
            pct_chg = number(row, "pctChg")
            if close is None or close <= 0:
                continue
            if preclose is not None and preclose > 0:
                compounded *= close / preclose
                used = True
            elif pct_chg is not None:
                compounded *= Decimal(1) + pct_chg / Decimal(100)
                used = True
        if not used:
            return None
        return (compounded - Decimal(1)) * Decimal(100)

    def _derive_15m(self, task) -> Optional[Dict[Tuple, Dict]]:
        """Aggregate 15-minute bars from a complete 5-minute partition."""
        code = task["code"]
        year = int(task["year"])
        record = self.manifest.get_partition("5", code, year)
        if not record or record["status"] != STATUS_COMPLETE:
            return None
        path = partition_path(self.root, "5", code, year)
        if not path.exists():
            return None
        rows = read_partition_rows(path)
        if not rows:
            return None
        verify_raw_adjustflag(rows, str(path))
        lo, hi = task["effective_start"], task["effective_end"]
        if lo is None or hi is None:
            return {}
        rows = [row for row in rows
                if lo <= date.fromisoformat(row["date"]) <= hi]
        required_days = self._expected_minute_days(task)
        if required_days is None:
            return None
        required_days = {d for d in required_days if lo.isoformat() <= d <= hi.isoformat()}
        if not rows:
            return None if required_days else {}
        if not required_days.issubset({row['date'] for row in rows}):
            return None

        groups: Dict[Tuple[str, str], List[Dict]] = defaultdict(list)
        for row in rows:
            stamp = str(row["time"])
            if len(stamp) != 17 or not stamp.isdigit():
                return None
            minute = int(stamp[8:10]) * 60 + int(stamp[10:12])
            bucket = ((minute - 1) // 15 + 1) * 15
            if bucket > 900:
                return None
            derived_stamp = stamp[:8] + f"{bucket // 60:02d}{bucket % 60:02d}" + "00000"
            groups[(row["date"], derived_stamp)].append(row)
        if not groups:
            return None

        output: Dict[Tuple, Dict] = {}
        for (day, stamp), part in groups.items():
            if len(part) != 3:
                return None
            part.sort(key=lambda row: row["time"])
            bucket = int(stamp[8:10]) * 60 + int(stamp[10:12])
            expected = {bucket - 10, bucket - 5, bucket}
            observed = {int(row["time"][8:10]) * 60 + int(row["time"][10:12])
                        for row in part}
            if observed != expected:
                return None
            amounts = [row.get("amount", "") for row in part]
            sources = {row.get("source") or SOURCE for row in part}
            output[(day, stamp)] = {
                "date": day,
                "time": stamp,
                "code": code,
                "open": _fmt_decimal(part[0]["open"]),
                "high": _fmt_decimal(max(Decimal(str(row["high"])) for row in part)),
                "low": _fmt_decimal(min(Decimal(str(row["low"])) for row in part)),
                "close": _fmt_decimal(part[-1]["close"]),
                "volume": str(int(sum(Decimal(str(row["volume"])) for row in part))),
                "amount": ("" if any(value in ("", None) for value in amounts)
                           else _fmt_decimal(sum(Decimal(str(value)) for value in amounts))),
                "adjustflag": ADJUSTFLAG_RAW,
                "source": ("baostock_5m_aggregate"
                           if sources == {"baostock"} else "5m_aggregate"),
                "quality": "derived_from_5m",
            }
        return output


    def _load_existing(self, task) -> Dict[Tuple, Dict]:
        path = partition_path(self.root, task["frequency"], task["code"], task["year"])
        rows = read_partition_rows(path)
        verify_raw_adjustflag(rows, str(path))
        return {partition_key(task["frequency"], row): row for row in rows}

    def _store(self, task, rows_by_key: Dict[Tuple, Dict], *,
               attempts: int = 0, merged: bool = False) -> str:
        frequency, code, year = task["frequency"], task["code"], task["year"]
        effective_start = task["effective_start"]
        effective_end = task["effective_end"]
        expected, observed, gap_days, note = self._coverage(task, rows_by_key)
        if not rows_by_key:
            if task["expected_empty_reason"]:
                status = STATUS_EXPECTED_EMPTY
                reason = task["expected_empty_reason"]
                note = note or reason
            else:
                status = STATUS_GAP
                reason = None
                note = note or "empty response but trading days are expected"
            self.manifest.record_partition(
                frequency=frequency, code=code, year=year, status=status,
                rows=0, expected_days=expected, observed_days=0,
                gap_days=(expected or 0) if status == STATUS_GAP else 0,
                expected_empty_reason=reason, note=note, attempts=attempts,
                source='none' if getattr(self.api,'policy_version',None) else SOURCE)
            level = "warn" if status == STATUS_GAP else "info"
            self.manifest.add_event(
                level, status,
                "frequency=%s code=%s year=%s expected_days=%s note=%s"
                % (frequency, code, year, expected, note),
                frequency=frequency, code=code, year=year)
            self.log("[%s] %s %s %s rows=0 expected=%s note=%s"
                     % (status, frequency, code, year, expected, note))
            return status

        path = partition_path(self.root, frequency, code, year)
        write_partition_atomic(path, frequency, rows_by_key)
        keys = sorted(rows_by_key)
        status = STATUS_COMPLETE if expected is not None and gap_days == 0 else STATUS_GAP
        if any(row.get('amount') in ('', None) for row in rows_by_key.values()):
            status, note = STATUS_GAP, 'amount_missing'
        if self.universe_mode == 'historical' and frequency == 'd' and any(row.get('isST') not in ('0','1') for row in rows_by_key.values()):
            status, note = STATUS_GAP, 'historical_st_unknown'
        if status == STATUS_GAP:
            note = note or "missing/extra periods or days detected"
        self.manifest.record_partition(
            frequency=frequency, code=code, year=year, status=status,
            rows=len(rows_by_key), min_key=str(keys[0][0]),
            max_key=str(keys[-1][0]),
            expected_days=expected, observed_days=observed, gap_days=gap_days,
            note=note, attempts=attempts,
            source='+'.join(sorted({row.get('source', SOURCE) for row in rows_by_key.values()})))
        self.log("[%s] %s %s %s rows=%d expected=%s observed=%s gap=%d%s"
                 % (status, frequency, code, year, len(rows_by_key),
                    expected, observed, gap_days, (" note=" + note) if note else ""))
        if status == STATUS_GAP:
            self.manifest.add_event(
                "warn", "coverage_gap",
                "frequency=%s code=%s year=%s gap_days=%d expected=%s observed=%s"
                % (frequency, code, year, gap_days, expected, observed),
                frequency=frequency, code=code, year=year)
        return status

    def _source_policy_seen(self, task):
        policy = getattr(self.api, 'policy_version', None)
        if not isinstance(policy,str) or not policy:
            return True
        row = self.manifest.conn.execute('SELECT policy FROM source_attempts WHERE frequency=? AND code=? AND year=?',
                                        (task['frequency'],task['code'],task['year'])).fetchone()
        return bool(row and row[0] == policy)

    def _truncated_minute_tail(self, task, record):
        """Resume a missing tail (often an SDK page truncation), not internal holes."""
        if (task['frequency'] not in {'5', '15'} or not record
                or record['status'] != STATUS_GAP or record['rows'] <= 0
                or not record['max_key']):
            return None
        expected = self._expected_minute_days(task)
        if expected and record['max_key'] < expected[-1]:
            # Include the last cached day: the page may end mid-session.
            return dict(task, effective_start=max(task['effective_start'],
                                                 parse_date(record['max_key'])))
        return None

    def _fetch_partition(self, task, merge: bool = False) -> str:
        self._guard()
        frequency, code, year = task["frequency"], task["code"], task["year"]
        if frequency != 'd' and not task['expected_empty_reason']:
            expected = (self._expected_weekly_dates(task) if frequency == 'w' else
                        self._expected_monthly_dates(task) if frequency == 'm' else
                        self._expected_minute_days(task))
            if expected == []:
                task = dict(task, expected_empty_reason='fully_suspended')
                return self._store(task, self._load_existing(task))
        if task["expected_empty_reason"] and not merge:
            self.manifest.record_partition(
                frequency=frequency, code=code, year=year,
                status=STATUS_EXPECTED_EMPTY,
                expected_empty_reason=task["expected_empty_reason"],
                note=task["expected_empty_reason"])
            return STATUS_EXPECTED_EMPTY
        self.manifest.mark_in_progress(frequency, code, year)
        try:
            rows = self._fetch_rows(task)
            # Minute history from the HTTP fallbacks only covers recent weeks.
            # If the primary is down, an empty historical minute partition is
            # a provider outage, not a real gap: record it as failed so the
            # next run retries it instead of freezing a bogus coverage_gap.
            if (not rows and frequency in ("5", "15")
                    and not task["expected_empty_reason"]):
                origin = getattr(self.api, "last_history_source", None)
                if origin and origin != "baostock":
                    raise BaoStockQueryError(
                        "primary unavailable; %s has no historical %s coverage"
                        % (origin, frequency))
            if merge or partition_path(self.root, frequency, code, year).is_file():
                existing = self._load_existing(task)
                if (frequency == 'w' and rows
                        and all(row.get('quality') == 'derived_from_daily_weekly_v2'
                                for row in rows.values())):
                    expected, _, gaps, _ = self._coverage(task, rows)
                    if expected is not None and gaps == 0:
                        # A verified complete rebuild must remove obsolete
                        # Dec-31 fragments, not merge them back into the fix.
                        existing = {}
                try:
                    from .market_history_sources import merge_rows
                except ImportError:
                    from market_history_sources import merge_rows
                # 月线增量合并会折叠同一月份的多个累计快照；只有真的丢弃
                # 旧快照或被新快照取代时才记一行，正常增量不刷屏。
                merge_stats = {} if frequency == 'm' else None
                rows = merge_rows(existing, rows, frequency, stats=merge_stats)
                if merge_stats and (merge_stats.get('duplicate_rows')
                                    or merge_stats.get('superseded_existing')):
                    self.log(
                        "[merge] m %s %s rows=%d->%d duplicates=%d superseded=%d"
                        % (code, year, merge_stats['input_rows'], merge_stats['output_rows'],
                           merge_stats['duplicate_rows'],
                           merge_stats['superseded_existing']))
            policy = getattr(self.api, 'policy_version', None)
            if isinstance(policy,str) and policy:
                self.manifest.conn.execute('INSERT OR REPLACE INTO source_attempts VALUES (?,?,?,?)',
                                           (frequency,code,year,policy))
            return self._store(task, rows, attempts=1)
        except GuardExceeded:
            self.manifest.record_partition(
                frequency=frequency, code=code, year=year,
                status=STATUS_FAILED, attempts=1, last_error="guard: max runtime/disk exceeded")
            raise
        except BaoStockFatal as exc:
            self.manifest.record_partition(
                frequency=frequency, code=code, year=year,
                status=STATUS_FAILED, attempts=1, last_error=_truncate(exc))
            raise
        except Exception as exc:
            self.manifest.record_partition(
                frequency=frequency, code=code, year=year,
                status=STATUS_FAILED, attempts=1, last_error=_truncate(exc),
                expected_empty_reason=task["expected_empty_reason"])
            self.manifest.add_event(
                "error", "partition_failed",
                "frequency=%s code=%s year=%s error=%s"
                % (frequency, code, year, _truncate(exc)),
                frequency=frequency, code=code, year=year)
            self.log("[failed] %s %s %s: %s" % (frequency, code, year, _truncate(exc)))
            return STATUS_FAILED

    # -- commands --------------------------------------------------------
    def plan(self) -> Dict:
        with self._maybe_lock():
            end = self._setup()
            self.discover()
            securities = self._selected_securities()
            existing = self.manifest.partition_map()
            counts: Dict[str, Dict[str, int]] = {
                freq: {STATUS_COMPLETE: 0, STATUS_GAP: 0, STATUS_EXPECTED_EMPTY: 0,
                       STATUS_FAILED: 0, "pending": 0}
                for freq in self.frequencies
            }
            for task in self._tasks(securities):
                key = (task["frequency"], task["code"], task["year"])
                status = existing.get(key)
                bucket = status if status in counts[task["frequency"]] else "pending"
                counts[task["frequency"]][bucket] += 1
            result = {
                "root": str(self.root),
                "start": self.start.isoformat(),
                "end": end.isoformat(),
                "securities": len(securities),
                "years": self._years(),
                "frequencies": self.frequencies,
                "partitions": counts,
                "unsupported": dict(UNSUPPORTED_FREQUENCIES),
            }
            self.log(json.dumps(result, ensure_ascii=False, indent=2))
            return result

    def backfill(self) -> Dict:
        run_id = (self.manifest.start_run("backfill", self._run_args())
                  if self.record_run else None)
        status = "completed"
        self._derive_active = self.derive_periods
        self._bulk_daily = self.batch_daily
        self._daily_cache_code = None
        self._daily_range_cache.clear()
        self._daily_range_failed.clear()
        try:
            with self._maybe_lock():
                end = self._setup()
                if not self.skip_discover:
                    self.discover()
                securities = self._selected_securities()
                done = 0
                failed = 0
                gap = 0
                for task in self._tasks(securities):
                    freq, code, year = task["frequency"], task["code"], task["year"]
                    record = self.manifest.get_partition(freq, code, year)
                    path = partition_path(self.root, freq, code, year)
                    old_week = (freq == 'w' and record and path.exists()
                                and 'daily_aggregate' in (record['source'] or '')
                                and any(row.get('quality') != 'derived_from_daily_weekly_v2'
                                        for row in read_partition_rows(path)))
                    tail = None if self.force else self._truncated_minute_tail(task, record)
                    if (not self.force and not self.retry_gaps and record
                            and record["status"] == STATUS_GAP and record["attempts"] > 0
                            and year < end.year and record["note"] != "daily_reference_missing"
                            and self._source_policy_seen(task) and not old_week and tail is None):
                        # Confirmed old source gaps remain visible; repeatedly
                        # re-querying them can starve new partitions after restarts.
                        gap += 1
                        continue
                    if (not self.force and record and record["status"] == STATUS_COMPLETE
                            and path.exists()):
                        # Older derived weeks were split at calendar years.
                        # Rebuild those from cached daily bars, keeping native
                        # weeks and all unrelated complete partitions intact.
                        if not old_week:
                            continue
                    if task["expected_empty_reason"]:
                        if record and record["status"] == STATUS_EXPECTED_EMPTY:
                            continue
                        self._fetch_partition(task)
                        done += 1
                        continue
                    result = self._fetch_partition(tail or task, merge=False)
                    done += 1
                    failed += int(result == STATUS_FAILED)
                    gap += int(result == STATUS_GAP)
                result = {
                    "command": "backfill", "root": str(self.root),
                    "start": self.start.isoformat(), "end": end.isoformat(),
                    "securities": len(securities), "processed": done,
                    "failed": failed, "coverage_gap": gap,
                }
                status = "partial_failed" if failed else "completed_with_gaps" if gap else "completed"
                self.log(json.dumps(result, ensure_ascii=False))
                return result
        except GuardExceeded as exc:
            status = "guarded"
            self.manifest.add_event("warn", "guard", str(exc))
            self.log("[guard] %s" % exc)
            return {"command": "backfill", "stopped": "guard", "reason": str(exc)}
        except Exception as exc:
            status = "failed"
            raise
        except BaseException:
            status = "interrupted"
            raise
        finally:
            if run_id is not None:
                self.manifest.finish_run(run_id, status)

    def update(self) -> Dict:
        run_id = self.manifest.start_run("update", self._run_args())
        status = "completed"
        # Daily/5m must be refreshed before their derived periods. Native-only
        # and non-recent maintenance modes retain their existing semantics.
        self._derive_active = self.recent_only and self.derive_periods
        self._bulk_daily = False
        self._history_queries.clear()
        self._derived_partitions.clear()
        self._daily_cache_code = None
        self._daily_range_cache.clear()
        self._daily_range_failed.clear()
        try:
            with self._maybe_lock():
                end = self._setup()
                self.discover()
                securities = self._selected_securities()
                touched = 0
                failed = 0
                gap = 0
                for security in securities:
                    for frequency in self._task_frequencies():
                        result = self._update_one(security, frequency)
                        touched += result["touched"]
                        failed += result["failed"]
                        gap += result["gap"]
                summary = {
                    "command": "update", "root": str(self.root),
                    "start": self.start.isoformat(), "end": end.isoformat(),
                    "securities": len(securities), "partitions_touched": touched,
                    "failed": failed, "coverage_gap": gap,
                    "history_queries_by_frequency": dict(self._history_queries),
                    "derived_partitions_by_frequency": dict(self._derived_partitions),
                }
                status = "partial_failed" if failed else "completed_with_gaps" if gap else "completed"
                self.log(json.dumps(summary, ensure_ascii=False))
                return summary
        except GuardExceeded as exc:
            status = "guarded"
            self.manifest.add_event("warn", "guard", str(exc))
            self.log("[guard] %s" % exc)
            return {"command": "update", "stopped": "guard", "reason": str(exc)}
        except Exception:
            status = "failed"
            raise
        except BaseException:
            status = "interrupted"
            raise
        finally:
            self.manifest.finish_run(run_id, status)

    def _update_recent_optimized(self, security, frequency):
        end = self.end or _now_bj().date()
        lookback = 7 if frequency in {'5', '15'} else 45
        start = max(self.start, end - timedelta(days=lookback))
        if frequency in {'d', 'w', 'm'}:
            start = max(self.start, start.replace(day=1))
        touched = failed = gap = 0
        for year in range(start.year, end.year + 1):
            # Full-year daily references make complete months/weeks. Their
            # computation is local; never aggregate only the recent slice.
            task = self._task_for(security, frequency, year,
                                  tail_start=None if frequency in {'w', 'm'} else start)
            if task is None or task['expected_empty_reason']:
                continue
            record = self.manifest.get_partition(frequency, security['code'], year)
            path = partition_path(self.root, frequency, security['code'], year)
            if not self.force and record and path.exists():
                if record['status'] == STATUS_COMPLETE:
                    if frequency == 'w' and year < end.year:
                        # A December provisional week may move into January.
                        expected, _, gaps, _ = self._coverage(task, self._load_existing(task))
                        if expected is not None and gaps == 0:
                            continue
                    elif record['max_key'] and parse_date(record['max_key']) >= task['effective_end']:
                        continue
                    if frequency in {'5', '15'}:
                        daily = self.manifest.get_partition('d', security['code'], year)
                        expected = self._expected_minute_days(task)
                        if (daily and daily['status'] == STATUS_COMPLETE and daily['max_key']
                                and parse_date(daily['max_key']) >= task['effective_end']
                                and expected is not None
                                and (not expected or (record['max_key'] or '') >= expected[-1])):
                            continue
                    if frequency in {'w', 'm'}:
                        expected = (self._expected_weekly_dates(task) if frequency == 'w'
                                    else self._expected_monthly_dates(task))
                        daily = self.manifest.get_partition('d', security['code'], year)
                        daily_end = self.manifest.trading_days(
                            max(self.start, date(year, 1, 1)), task['effective_end'])
                        fresh_daily = (daily and daily['status'] == STATUS_COMPLETE
                                       and (not daily_end or (daily['max_key'] or '') >= daily_end[-1]))
                        if (fresh_daily and expected is not None
                                and self._coverage(task, self._load_existing(task))[2] == 0):
                            continue
                elif record['status'] == STATUS_EXPECTED_EMPTY:
                    # Recheck after daily refresh: suspended stocks can resume.
                    expected = (self._expected_weekly_dates(task) if frequency == 'w' else
                                self._expected_monthly_dates(task) if frequency == 'm' else
                                self._expected_minute_days(task) if frequency in {'5', '15'} else None)
                    if expected == []:
                        continue
            if (not self.force and frequency in {'d', '5', '15'} and record
                    and record['status'] == STATUS_COMPLETE and record['max_key']
                    and path.exists()):
                full = self._task_for(security, frequency, year)
                task = dict(task, effective_start=max(full['effective_start'],
                            parse_date(record['max_key']) + timedelta(days=1)))
                if task['effective_start'] > task['effective_end']:
                    continue
            result = self._fetch_partition(task, merge=True)
            touched += 1
            failed += result == STATUS_FAILED
            gap += result == STATUS_GAP
        return {'touched': touched, 'failed': failed, 'gap': gap}

    def _update_one(self, security, frequency: str) -> Dict:
        if self.recent_only and self._derive_active:
            return self._update_recent_optimized(security, frequency)
        if self.recent_only:
            # Keep the full retained coverage bounds while querying only the
            # recent window. Merge every write so historical rows survive.
            end = self.end or _now_bj().date()
            lookback = 7 if frequency in {"5", "15"} else 45
            start = end - timedelta(days=lookback)
            if frequency in {"d", "w", "m"}:
                start = start.replace(day=1)
            start = max(self.start, start)
            touched = failed = gap = 0
            for year in range(start.year, end.year + 1):
                task = self._task_for(security, frequency, year, tail_start=start)
                if task is None or task["expected_empty_reason"]:
                    continue
                record = self.manifest.get_partition(frequency, security["code"], year)
                if (frequency in {"d", "5", "15"} and record
                        and record["status"] == STATUS_COMPLETE
                        and record["max_key"] and parse_date(record["max_key"]) >= end):
                    continue
                result = self._fetch_partition(task, merge=True)
                touched += 1
                failed += result == STATUS_FAILED
                gap += result == STATUS_GAP
            return {"touched": touched, "failed": failed, "gap": gap}
        code = security["code"]
        years = self._years()
        records: Dict[int, sqlite3.Row] = {}
        for year in years:
            rec = self.manifest.get_partition(frequency, code, year)
            if rec:
                records[year] = rec
        touched = failed = gap = 0

        # 1) holes (new listings or never-downloaded years): full fetch.
        for year in years:
            task = self._task_for(security, frequency, year)
            if task is None:
                continue
            if year not in records:
                if task["expected_empty_reason"] and not task["effective_start"]:
                    self._fetch_partition(task)
                    touched += 1
                    continue
                result = self._fetch_partition(task, merge=False)
                touched += 1
                failed += int(result == STATUS_FAILED)
                gap += int(result == STATUS_GAP)
        # 2) failed partitions: full retry.
        for year, rec in sorted(records.items()):
            if rec["status"] != STATUS_FAILED:
                continue
            task = self._task_for(security, frequency, year)
            if task is None:
                continue
            result = self._fetch_partition(task, merge=False)
            touched += 1
            failed += int(result == STATUS_FAILED)
        # 3) recent coverage gaps; older source gaps are permanent and not retried daily.
        for year, rec in sorted(records.items()):
            if rec["status"] != STATUS_GAP:
                continue
            recent = year >= (self.end or _now_bj().date()).year - 1
            if not (self.retry_gaps or recent):
                continue
            task = self._task_for(security, frequency, year)
            if task is None:
                continue
            result = self._fetch_partition(task, merge=False)
            touched += 1
            failed += int(result == STATUS_FAILED)
            gap += int(result == STATUS_GAP)

        # 4) tail: only the recent segment / unfinished periods.
        records = {y: self.manifest.get_partition(frequency, code, y)
                   for y in years}
        last_key = None
        for year in years:
            rec = records.get(year)
            if rec and rec["max_key"]:
                if last_key is None or rec["max_key"] > last_key:
                    last_key = rec["max_key"]
        if not last_key:
            return {"touched": touched, "failed": failed, "gap": gap}
        last_date = parse_date(last_key)
        if frequency in ("w", "m"):
            tail_start = last_date - timedelta(days=45)
        else:
            tail_start = last_date + timedelta(days=1)
        if tail_start < self.start:
            tail_start = self.start
        for year in range(tail_start.year, (self.end or _now_bj().date()).year + 1):
            task = self._task_for(security, frequency, year, tail_start=tail_start)
            if task is None:
                continue
            rec = self.manifest.get_partition(frequency, code, year)
            if (rec and rec["status"] == STATUS_COMPLETE and frequency in ("d", "15", "5")
                    and rec["max_key"] and parse_date(rec["max_key"]) >= (self.end or _now_bj().date())):
                continue
            result = self._fetch_partition(task, merge=True)
            touched += 1
            failed += int(result == STATUS_FAILED)
            gap += int(result == STATUS_GAP)
        return {"touched": touched, "failed": failed, "gap": gap}

    def _task_for(self, security, frequency: str, year: int,
                  tail_start: Optional[date] = None) -> Optional[Dict]:
        eff_start, eff_end, reason = self._valid_range(security, year)
        if reason and not eff_start:
            return {
                "security": security, "code": security["code"],
                "frequency": frequency, "year": year,
                "effective_start": None, "effective_end": None,
                "expected_empty_reason": reason,
            }
        if tail_start and tail_start > eff_start:
            eff_start = tail_start
        if eff_end < eff_start:
            return None
        return {
            "security": security, "code": security["code"],
            "frequency": frequency, "year": year,
            "effective_start": eff_start, "effective_end": eff_end,
            "expected_empty_reason": reason,
        }

    # -- helpers ---------------------------------------------------------
    def _run_args(self) -> Dict:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat() if self.end else None,
            "frequencies": self.frequencies,
            "codes": self.codes,
            "years": self.years,
            "force": self.force,
            "retry_gaps": self.retry_gaps,
            "recent_only": self.recent_only,
            "universe_mode": self.universe_mode,
            "limit_codes": self.limit_codes,
            "max_runtime": self.max_runtime,
            "max_disk_gb": self.max_disk_gb,
            "derive_periods": self.derive_periods,
            "batch_daily": self.batch_daily,
        }

    @contextmanager
    def _maybe_lock(self):
        if self.use_lock:
            with file_lock(self.root):
                yield
        else:
            yield


def data_size_bytes(root: Path) -> int:
    total = 0
    for frequency in FREQ_DIRS:
        base = Path(root) / frequency
        if not base.exists():
            continue
        for path in base.rglob("*.csv.gz"):
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


FREQ_DIRS = tuple(FREQUENCY_DIRS.values())


# --------------------------------------------------------------------------
# research read interface
# --------------------------------------------------------------------------

def _daily_state_for_window(manifest: Manifest, code: str, start: date, end: date,
                            daily_rows: Dict[str, Dict[str, str]],
                            daily_complete_years: Dict[int, bool]
                            ) -> Tuple[Optional[str], List[str]]:
    """Return (eligibility, missing_trading_days) for a period window."""
    expected = manifest.trading_days(start, end)
    if not expected:
        # No calendar coverage at all: cannot prove eligibility.
        if not any(start <= date.fromisoformat(d) <= end for d in daily_rows):
            return "unknown", []
    missing = []
    st = False
    gap = False
    for day in expected:
        row = daily_rows.get(day)
        year = date.fromisoformat(day).year
        if row is None:
            if not daily_complete_years.get(year, False):
                gap = True
            else:
                missing.append(day)
                gap = True
            continue
        if str(row.get("isST", "")).strip() not in {"0","1"}:
            gap = True
        if str(row.get("isST", "0")).strip() == "1":
            st = True
        if str(row.get("tradestatus", "1")).strip() != "1":
            gap = True
    if st:
        return "st", missing
    if gap:
        return "gap_unknown", missing
    return "eligible", missing


def _period_bounds(frequency: str, bar_date: date) -> Tuple[date, date]:
    if frequency == "w":
        start = bar_date - timedelta(days=bar_date.weekday())
        return start, start + timedelta(days=6)
    start = bar_date.replace(day=1)
    if start.month == 12:
        next_month = date(start.year + 1, 1, 1)
    else:
        next_month = date(start.year, start.month + 1, 1)
    return start, next_month - timedelta(days=1)


def read_bars(
    root=DEFAULT_ROOT,
    frequency: str = "d",
    code: str = "",
    start: Optional[str] = None,
    end: Optional[str] = None,
    *,
    non_st: bool = True,
    include_unknown: bool = False,
    complete_periods_only: bool = True,
    as_pandas: bool = False,
):
    """Read research-ready bars for one security.

    * Raw files keep every row (including historical ST and suspension rows).
    * ``non_st=True`` (default) drops rows that are ST on that historical day,
      rows with unknown historical state, and (by default) suspended rows.
    * Weekly/monthly bars are dropped when any underlying daily bar is ST, has
      a missing day, or the daily reference is incomplete for that window.
    * Weekly/monthly bars whose period is still in progress are dropped when
      ``complete_periods_only=True`` and always carry ``period_complete``.
    """
    if frequency in UNSUPPORTED_FREQUENCIES:
        raise UnsupportedFrequency(UNSUPPORTED_FREQUENCIES[frequency])
    if frequency not in FREQ_SPEC:
        raise UnsupportedFrequency("unsupported frequency %r" % frequency)
    if not code:
        raise ValueError("code is required")
    root = Path(root).expanduser().resolve()
    manifest = Manifest(root)
    try:
        return _read_bars_impl(
            manifest, root, frequency, code, start, end,
            non_st=non_st, include_unknown=include_unknown,
            complete_periods_only=complete_periods_only, as_pandas=as_pandas)
    finally:
        manifest.close()


def _read_bars_impl(manifest, root, frequency, code, start, end, *,
                    non_st, include_unknown, complete_periods_only, as_pandas):
    latest_end = parse_date(manifest.get_meta("latest_end")) or _now_bj().date()
    start_date = parse_date(start) if start else (
        parse_date(manifest.get_meta("default_start")) or date(2000, 1, 1))
    end_date = parse_date(end) if end else latest_end

    # Collect raw rows from every partition that may overlap the request.
    years = list(range(start_date.year - 1, end_date.year + 2))
    raw: List[Dict[str, str]] = []
    for year in years:
        path = partition_path(root, frequency, code, year)
        if not path.exists():
            continue
        rows = read_partition_rows(path)
        verify_raw_adjustflag(rows, str(path))
        raw.extend(rows)
    raw.sort(key=lambda r: (r.get("date", ""), r.get("time", "")))

    if frequency == "d":
        output = []
        for row in raw:
            day = str(row.get("date", ""))
            if start_date and day < start_date.isoformat():
                continue
            if end_date and day > end_date.isoformat():
                continue
            trading = str(row.get("tradestatus", "1")).strip()
            st = str(row.get("isST", "")).strip()
            eligibility = ("st_unknown" if st not in {"0","1"} else "st" if st=="1"
                           else "suspended" if trading=="0" else "gap_unknown" if trading!="1" else "eligible")
            item = _typed_row(row)
            item["eligibility"] = eligibility
            output.append(item)
        return _apply_filters(output, non_st=non_st, include_unknown=include_unknown,
                              as_pandas=as_pandas)

    # Build daily reference for minute / weekly / monthly filtering.
    daily_years = set(range(start_date.year - 1, end_date.year + 2))
    daily_rows: Dict[str, Dict[str, str]] = {}
    daily_complete_years: Dict[int, bool] = {}
    for year in sorted(y for y in daily_years if y >= 1900):
        path = partition_path(root, "d", code, year)
        rows = read_partition_rows(path)
        verify_raw_adjustflag(rows, str(path))
        rec = manifest.get_partition("d", code, year)
        daily_complete_years[year] = bool(rec and rec["status"] == STATUS_COMPLETE)
        for row in rows:
            daily_rows[str(row.get("date", ""))] = row

    if frequency in ("15", "5"):
        output = []
        for row in raw:
            day = str(row.get("date", ""))
            if start_date and day < start_date.isoformat():
                continue
            if end_date and day > end_date.isoformat():
                continue
            state = daily_rows.get(day)
            if state is None:
                eligibility = "st_unknown"
            elif str(state.get("isST", "")).strip() not in {"0","1"}:
                eligibility = "st_unknown"
            elif str(state.get("isST", "0")).strip() == "1":
                eligibility = "st"
            elif str(state.get("tradestatus", "1")).strip() != "1":
                eligibility = "suspended"
            else:
                eligibility = "eligible"
            item = _typed_row(row)
            item["eligibility"] = eligibility
            output.append(item)
        return _apply_filters(output, non_st=non_st, include_unknown=include_unknown,
                              as_pandas=as_pandas)

    # weekly / monthly
    output = []
    previous_bar_date: Optional[date] = None
    for row in raw:
        day = date.fromisoformat(str(row["date"])[:10])
        period_start, period_end = _period_bounds(frequency, day)
        # A year-boundary week can be returned twice (a partial bar in the old
        # year and a full bar in the new year).  Only advance the window when
        # the previous bar belongs to an earlier period.
        previous_period_start = (
            _period_bounds(frequency, previous_bar_date)[0]
            if previous_bar_date else None)
        if previous_bar_date and previous_period_start >= period_start:
            window_start = period_start
        else:
            window_start = max(period_start, previous_bar_date + timedelta(days=1)
                               if previous_bar_date else period_start)
        eligibility, _missing = _daily_state_for_window(
            manifest, code, window_start, day, daily_rows, daily_complete_years)
        # A weekly/monthly bar is usable only after its period has ended.  Any
        # trading day later in the same period makes it an in-progress bar.
        # When the cached calendar stops before the period end, conservatively
        # treat remaining weekdays as trading days.
        complete_days = manifest.trading_days(day + timedelta(days=1), period_end)
        if complete_days:
            period_complete = False
        else:
            _, calendar_max = manifest.calendar_range()
            if calendar_max and calendar_max >= period_end.isoformat():
                period_complete = True
            else:
                remaining_weekdays = []
                cursor = day + timedelta(days=1)
                while cursor <= period_end:
                    if cursor.weekday() < 5:
                        remaining_weekdays.append(cursor)
                    cursor += timedelta(days=1)
                period_complete = not remaining_weekdays
        item = _typed_row(row)
        item["eligibility"] = eligibility
        item["period_complete"] = period_complete
        output.append(item)
        previous_bar_date = day

    filtered = []
    for item in output:
        if start_date and item["date"] < start_date.isoformat():
            continue
        if end_date and item["date"] > end_date.isoformat():
            continue
        if complete_periods_only and not item["period_complete"]:
            continue
        filtered.append(item)
    return _apply_filters(filtered, non_st=non_st, include_unknown=include_unknown,
                          as_pandas=as_pandas)


def self_year_floor(root, frequency, code):
    directory = Path(root) / FREQUENCY_DIRS[frequency] / code
    years = []
    if directory.exists():
        for path in directory.glob("*.csv.gz"):
            try:
                years.append(int(path.name.split(".")[0]))
            except ValueError:
                pass
    return min(years) if years else 1900


def _typed_row(row: Dict[str, str]) -> Dict:
    item = dict(row)
    for key in ("open", "high", "low", "close", "preclose", "turn", "pctChg",
                "peTTM", "pbMRQ", "psTTM", "pcfNcfTTM", "amount"):
        if key in item:
            item[key] = _num(item[key])
    for key in ("volume",):
        if key in item:
            item[key] = _int_or_none(item[key])
    return item


def _apply_filters(rows: List[Dict], *, non_st: bool, include_unknown: bool, as_pandas: bool):
    if non_st:
        allowed = {"eligible"}
        if include_unknown:
            allowed.update({"st_unknown", "gap_unknown"})
        rows = [r for r in rows if r["eligibility"] in allowed]
    if as_pandas:
        try:
            import pandas as pd
        except Exception as exc:
            raise AShareHistoryError("pandas is not available: %s" % exc)
        return pd.DataFrame(rows)
    return rows


# --------------------------------------------------------------------------
# status report
# --------------------------------------------------------------------------

def status_report(root=DEFAULT_ROOT) -> Dict:
    root = Path(root).expanduser().resolve()
    manifest = Manifest(root)
    try:
        summary = manifest.frequency_summary()
        report: Dict[str, Dict] = {}
        for frequency in FREQ_ORDER:
            by_status = summary.get(frequency, {})
            complete = by_status.get(STATUS_COMPLETE, {})
            report[frequency] = {
                "complete_partitions": complete.get("partitions", 0),
                "complete_rows": complete.get("rows", 0),
                "min_key": complete.get("min_key"),
                "max_key": complete.get("max_key"),
                "coverage_gap_partitions": by_status.get(STATUS_GAP, {}).get("partitions", 0),
                "coverage_gap_days": by_status.get(STATUS_GAP, {}).get("gap_days", 0),
                "expected_empty_partitions": by_status.get(
                    STATUS_EXPECTED_EMPTY, {}).get("partitions", 0),
                "failed_partitions": by_status.get(STATUS_FAILED, {}).get("partitions", 0),
                "in_progress_partitions": by_status.get(
                    STATUS_IN_PROGRESS, {}).get("partitions", 0),
                "total_rows": sum(v.get("rows", 0) for v in by_status.values()),
            }
        securities = manifest.conn.execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN status='0' THEN 1 ELSE 0 END) AS delisted "
            "FROM securities").fetchone()
        meta = {row["key"]: row["value"] for row in manifest.conn.execute("SELECT key, value FROM meta")}
        return {
            "root": str(root),
            "schema_version": meta.get("schema_version"),
            "latest_end": meta.get("latest_end"),
            "default_start": meta.get("default_start"),
            "securities": int(securities["n"] or 0),
            "delisted_securities": int(securities["delisted"] or 0),
            "frequencies": report,
            "unsupported": dict(UNSUPPORTED_FREQUENCIES),
            "recent_failures": manifest.recent_failures(10),
            "missing_complete_files": manifest.missing_complete_files(root)[:20],
        }
    finally:
        manifest.close()


def render_status(report: Dict) -> str:
    lines = [
        "root: %s" % report["root"],
        "latest_end: %s   start: %s" % (report.get("latest_end"), report.get("default_start")),
        "securities: %d (delisted included: %d)"
        % (report["securities"], report["delisted_securities"]),
        "",
        "%-4s %10s %12s %12s %12s %8s %8s" % (
            "freq", "complete", "rows", "gap_parts", "expected_0", "failed", "gap_days"),
    ]
    for frequency in FREQ_ORDER:
        item = report["frequencies"][frequency]
        lines.append("%-4s %10d %12d %12d %12d %8d %8d" % (
            frequency, item["complete_partitions"], item["complete_rows"],
            item["coverage_gap_partitions"], item["expected_empty_partitions"],
            item["failed_partitions"], item["coverage_gap_days"]))
        lines.append("     first=%s last=%s" % (item["min_key"], item["max_key"]))
    lines.append("")
    lines.append("1-minute: NOT SUPPORTED by BaoStock (error_code=10004012). "
                 "No 1m partitions exist; this is a source gap, not a failed download.")
    if report["recent_failures"]:
        lines.append("")
        lines.append("recent failures / gaps (latest 10):")
        for item in report["recent_failures"]:
            lines.append("  %-3s %-10s %s %-14s gap=%s %s" % (
                item["frequency"], item["code"], item["year"], item["status"],
                item["gap_days"], item.get("last_error") or ""))
    if report["missing_complete_files"]:
        lines.append("")
        lines.append("complete partitions whose file is missing (repair needed):")
        for item in report["missing_complete_files"]:
            lines.append("  %s %s %s" % (item["frequency"], item["code"], item["year"]))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ashare_history",
        description="BaoStock raw A-share history downloader (main board, 2020+)")
    parser.add_argument("command", choices=["plan", "backfill", "update", "status"])
    parser.add_argument("--providers", choices=("auto", "baostock"), default="auto",
                        help="independent-source automatic failover (default) or BaoStock only")
    parser.add_argument("--root", default=DEFAULT_ROOT,
                        help="data root (default: %(default)s)")
    parser.add_argument("--start", default=DEFAULT_START,
                        help="inclusive start date (default: %(default)s)")
    parser.add_argument("--end", default="",
                        help="inclusive end date; default: latest closed Beijing trading day")
    parser.add_argument("--frequencies", default="d,w,m,15,5",
                        help="comma list from d,w,m,15,5 (1m is unsupported)")
    parser.add_argument("--codes", default="",
                        help="comma list of codes for a smoke test, e.g. sh.600000")
    parser.add_argument("--years", default="",
                        help="comma list of partition years (smoke tests only)")
    parser.add_argument("--force", action="store_true",
                        help="re-download complete partitions")
    parser.add_argument("--retry-gaps", action="store_true",
                        help="also retry old coverage gaps during update")
    parser.add_argument("--recent-only", action="store_true",
                        help="update recent bars by merging, leaving old holes to backfill")
    parser.add_argument("--universe-mode", choices=("latest", "historical"), default="latest",
                        help="download current active non-ST stocks (default), or the legacy historical universe")
    parser.add_argument("--limit-codes", type=int, default=0)
    parser.add_argument("--throttle", type=float, default=0.25,
                        help="seconds between serial BaoStock calls (default 0.25)")
    parser.add_argument("--retries", type=int, default=3,
                        help="bounded attempts per API call (default 3)")
    parser.add_argument("--transport-seconds", type=float, default=20.0,
                        help="per-request socket deadline installed before login")
    parser.add_argument("--max-runtime", type=float, default=0.0,
                        help="stop gracefully after this many seconds (0 = unlimited)")
    parser.add_argument("--max-disk-gb", type=float, default=0.0,
                        help="stop gracefully when raw data exceeds this size (0 = unlimited)")
    parser.add_argument("--workers", type=int,
                        default=int(os.getenv("AI_INVEST_HISTORY_WORKERS", "1")),
                        help="legacy option; constrained to one connection by official access rules")
    parser.add_argument("--native-periods", action="store_true",
                        help="disable weekly/monthly/15m derivation during backfill")
    parser.add_argument("--native-daily", action="store_true",
                        help="request daily partitions year by year instead of one range")
    parser.add_argument("--shard", default="",
                        help=argparse.SUPPRESS)
    parser.add_argument("--no-lock", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--skip-discover", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="machine-readable status output")
    return parser


def _parse_cli(args) -> None:
    parse_frequencies(args.frequencies)
    if args.years:
        for value in args.years.split(","):
            int(value)
    parse_shard(args.shard)


def parse_shard(raw: str) -> Optional[Tuple[int, int]]:
    """Parse ``INDEX/COUNT`` (internal worker flag) into a deterministic shard."""
    if not raw:
        return None
    try:
        left, right = str(raw).split("/", 1)
        index, count = int(left), int(right)
    except (TypeError, ValueError):
        raise AShareHistoryError("--shard must look like INDEX/COUNT, e.g. 0/4")
    if count < 1 or not 0 <= index < count:
        raise AShareHistoryError("--shard index must be within 0..COUNT-1")
    return index, count


def _build_api(args, root: Path, log):
    """Create the guarded BaoStock API (optionally wrapped by source failover)."""
    api = BaoStockAPI(
        transport_seconds=args.transport_seconds,
        throttle=args.throttle,
        retries=args.retries,
        log=log_stdio,
    )
    if args.providers == "auto":
        try:
            from .market_history_sources import MultiSourceAPI
        except ImportError:
            from market_history_sources import MultiSourceAPI
        # A transient socket/page error should get one clean re-login before
        # the facade puts BaoStock into cooldown.  Keep this bounded so a real
        # blacklist does not stall the run for minutes.
        api.retries = max(2, min(3, int(getattr(args, "retries", 3))))
        # Keep a polite gap between BaoStock calls, but 1s per call was
        # mostly wasted time now that minute partitions need one request
        # per year instead of twelve per month.
        api.throttle = max(0.5, api.throttle)
        api = MultiSourceAPI(root, primary=api, timeout=args.transport_seconds,
                             throttle=max(1.1, args.throttle))
    return api


def _build_downloader(args, root: Path, log, *, use_lock=True, shard=None,
                      record_run=True, skip_discover=False):
    api = _build_api(args, root, log)
    downloader = Downloader(
        root=root,
        api=api,
        start=args.start,
        end=args.end or None,
        frequencies=parse_frequencies(args.frequencies),
        codes=parse_codes(args.codes),
        years=[int(y) for y in args.years.split(",")] if args.years else None,
        force=args.force,
        retry_gaps=args.retry_gaps,
        recent_only=args.recent_only,
        universe_mode=args.universe_mode,
        limit_codes=args.limit_codes,
        max_runtime=args.max_runtime,
        max_disk_gb=args.max_disk_gb,
        use_lock=use_lock,
        shard=shard,
        record_run=record_run,
        skip_discover=skip_discover,
        derive_periods=not args.native_periods,
        batch_daily=not args.native_daily,
        log=log_stdio,
    )
    return api, downloader


def _worker_command(args, root: Path, index: int, count: int) -> List[str]:
    """Rebuild the CLI for one shard; the parent already did setup/discovery."""
    cmd = [
        sys.executable, "-m", "tools.baostock_transport",
        "--root", str(root),
        "--providers", args.providers,
        "backfill",
        "--start", args.start,
        "--transport-seconds", str(args.transport_seconds),
        "--throttle", str(args.throttle),
        "--retries", str(args.retries),
        "--workers", "1",
        "--no-lock",
        "--skip-discover",
        "--shard", "%d/%d" % (index, count),
    ]
    for flag, value in (("--end", args.end),
                        ("--frequencies", args.frequencies),
                        ("--codes", args.codes),
                        ("--years", args.years)):
        if value:
            cmd.extend([flag, str(value)])
    if args.universe_mode != "latest":
        cmd.extend(["--universe-mode", args.universe_mode])
    if args.limit_codes:
        cmd.extend(["--limit-codes", str(args.limit_codes)])
    for flag, enabled in (("--force", args.force),
                          ("--retry-gaps", args.retry_gaps),
                          ("--recent-only", args.recent_only),
                          ("--native-periods", args.native_periods),
                          ("--native-daily", args.native_daily)):
        if enabled:
            cmd.append(flag)
    if args.max_runtime:
        cmd.extend(["--max-runtime", str(args.max_runtime)])
    if args.max_disk_gb:
        cmd.extend(["--max-disk-gb", str(args.max_disk_gb)])
    return cmd


def run_parallel_backfill(args, root: Path, log, started: float) -> int:
    """Run one backfill as N shard workers, each with its own BaoStock login.

    The parent keeps the root lock, performs setup/discovery once, then waits
    for the workers. Work is split by stock so each worker sees daily
    partitions before the minute/weekly coverage checks that depend on them.
    """
    workers = max(2, min(int(args.workers), 8))
    api, parent = _build_downloader(args, root, log, use_lock=True,
                                    record_run=False)
    children: List[subprocess.Popen] = []
    run_id = None
    status = "failed"
    try:
        api.login()
        with parent._maybe_lock():
            parent._setup()
            parent.discover()
            securities = parent._selected_securities()
            api.logout()
            run_id = parent.manifest.start_run(
                "backfill", dict(parent._run_args(), workers=workers))

            def stop(signum, frame):
                for child in children:
                    if child.poll() is None:
                        child.terminate()
                raise SystemExit(128 + signum)

            previous = {sig: signal.signal(sig, stop)
                        for sig in (signal.SIGTERM, signal.SIGINT)}
            try:
                for index in range(workers):
                    cmd = _worker_command(args, root, index, workers)
                    log.info("worker=%d/%d starting", index + 1, workers)
                    children.append(subprocess.Popen(cmd))
                    # Avoid four large yearly 5m responses hitting BaoStock in
                    # the same instant; a small stagger lowers socket resets.
                    if index + 1 < workers:
                        time.sleep(1.5)
                codes = [child.wait() for child in children]
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)

            failed_workers = sum(1 for code in codes if code != 0)
            status = "completed" if failed_workers == 0 else "partial_failed"
            summary = {
                "command": "backfill", "root": str(root),
                "workers": workers, "securities": len(securities),
                "failed_workers": failed_workers,
            }
            parent.manifest.finish_run(run_id, status)
            run_id = None
            log.info(json.dumps(summary, ensure_ascii=False))
            print(json.dumps(summary, ensure_ascii=False), flush=True)
            return 1 if failed_workers else 0
    finally:
        if run_id is not None:
            parent.manifest.finish_run(run_id, status)
        try:
            api.logout()
        finally:
            parent.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    log = service_logging.setup("market-history", console=False)
    parser = build_parser()
    args = parser.parse_args(argv)
    # Official access rules prohibit concurrent connections. Keep the flag
    # compatible with older units while preventing another multi-login run.
    if args.workers > 1:
        log.warning('BaoStock disallows concurrent connections; workers=%s -> 1', args.workers)
        args.workers = 1
    root = Path(args.root).expanduser().resolve()
    started = time.monotonic()
    log.info("start command=%s root=%s providers=%s", args.command, root, args.providers)
    try:
        if args.command == "status":
            report = status_report(root)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(render_status(report))
            log.info("done command=status elapsed=%.2fs", time.monotonic() - started)
            return 0
        _parse_cli(args)
        shard = parse_shard(args.shard)
        if args.command == "backfill" and args.workers > 1 and shard is None:
            return run_parallel_backfill(args, root, log, started)
        api, downloader = _build_downloader(
            args, root, log,
            use_lock=not args.no_lock,
            shard=shard,
            skip_discover=args.skip_discover,
        )
        try:
            api.login()
            if args.command == "plan":
                result = downloader.plan()
            elif args.command == "backfill":
                result = downloader.backfill()
            elif args.command == "update":
                result = downloader.update()
        finally:
            try:
                api.logout()
            finally:
                downloader.close()
        if isinstance(result, dict) and result.get("stopped") == "guard":
            log.info("done command=%s stopped=guard elapsed=%.2fs",
                     args.command, time.monotonic() - started)
            return 4
        failed = isinstance(result, dict) and bool(result.get("failed"))
        log.info("done command=%s failed=%s elapsed=%.2fs",
                 args.command, failed, time.monotonic() - started)
        return 1 if failed else 0
    except LockBusy as exc:
        print("[locked] %s" % exc, file=sys.stderr, flush=True)
        log.warning("locked error=%s", service_logging.exception_text(exc))
        return 3
    except UnsupportedFrequency as exc:
        print("[unsupported] %s" % exc, file=sys.stderr, flush=True)
        log.error("unsupported error=%s", service_logging.exception_text(exc))
        return 2
    except GuardExceeded as exc:
        print("[guard] %s" % exc, file=sys.stderr, flush=True)
        log.warning("guard error=%s", service_logging.exception_text(exc))
        return 4
    except Exception as exc:
        print("[error] %s: %s" % (type(exc).__name__, _truncate(exc)), file=sys.stderr, flush=True)
        log.exception("failed error=%s elapsed=%.2fs",
                      service_logging.exception_text(exc), time.monotonic() - started)
        return 1


if __name__ == "__main__":
    # Keep the adapter and collector on the same exception-class identities.
    import importlib
    package_name = "tools.ashare_history" if __package__ else "ashare_history"
    sys.exit(importlib.import_module(package_name).main())
