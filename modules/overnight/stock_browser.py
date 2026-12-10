#!/usr/bin/env python3
"""Read-only backend for the current stock-pool browser.

The host (``modules/etf_workspace/intraday_web.py``) exposes three authenticated GET endpoints
and passes *flat string* query parameters to:

* :func:`list_stocks`   -> ``GET /api/stocks``
* :func:`stock_detail`  -> ``GET /api/stocks/detail``
* :func:`stock_bars`    -> ``GET /api/stocks/bars``

Design constraints (see ``research/20261122-stock-browser/api-contract.md``):

* The pool is the latest eligible Shanghai/Shenzhen main-board, non-ST list
  from :func:`modules.overnight.latest_universe.load`.  It is not a historical
  point-in-time universe.
* The market-history root is read-only.  This module never creates, migrates
  or writes anything below it (no ``Manifest`` usage, which would ``mkdir``).
* Listing is metadata/partition based: one grouped query against
  ``manifest.sqlite`` plus the recent-one ``index.json``.  It never opens the
  thousands of per-stock gzip partitions.
* Bars are the exact raw source rows (``adjustflag=3`` / ``adjustment=raw``).
  Missing dates and missing amounts stay missing; nothing is synthesised,
  split, back-filled from a current quote, or fetched from the network.
* d/w/m/15/5 come from ``<root>/<frequency>/<code>/<year>.csv.gz``.
  1m comes from the recent-one JSON archive (``index.json`` + ``bars/``),
  which only covers a small recent observation pool.
* Invalid parameters raise :class:`StockBrowserError`, a ``ValueError``
  subclass, so the host maps them to HTTP 400.
"""

from __future__ import annotations

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]


import csv
import json
import math
import os
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from tools import ashare_history as history
from modules.overnight import latest_universe

CN = ZoneInfo("Asia/Shanghai")

# The contract's supported frequency set, in display order.
SUPPORTED_FREQUENCIES: Tuple[str, ...] = ("d", "w", "m", "15", "5", "1")
DOWNLOADED_FREQUENCIES: Tuple[str, ...] = ("d", "w", "m", "15", "5")

MAIN_BOARD_RE = re.compile(r"^(?:sh\.60[0135]\d{3}|sz\.00[0123]\d{3})$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MINUTE_LABEL_RE = re.compile(r"^\d{2}:\d{2}$")

BOARD_VALUES: Tuple[str, ...] = ("all", "sh", "sz")
COVERAGE_VALUES: Tuple[str, ...] = ("all", "available", "missing", "partial")
LIST_FREQUENCY_VALUES: Tuple[str, ...] = ("all",) + SUPPORTED_FREQUENCIES

DEFAULT_PAGE_SIZE = 30
MAX_PAGE_SIZE = 500
DEFAULT_BAR_LIMIT = 500
MAX_BAR_LIMIT = 2000

# 列表行情指标的筛选口径。价格单位为元，流通市值单位为亿元，成交量单位为
# 万股（后端行情原始 volume 是股），换手率单位为百分比，量比为倍数。
METRIC_RANGES: Tuple[Tuple[str, str, str, float, float], ...] = (
    ("price", "price_from", "price_to", 0.0, 100000.0),
    ("market_cap", "market_cap_from", "market_cap_to", 0.0, 100000.0),
    ("volume", "volume_from", "volume_to", 0.0, 100000000.0),
    ("volume_ratio", "volume_ratio_from", "volume_ratio_to", 0.0, 100000.0),
    ("turnover", "turnover_from", "turnover_to", 0.0, 10000.0),
)
VOLUME_SHARES_PER_WAN = 10000.0
METRICS_CACHE_TTL_SECONDS = 300.0

# 进程内缓存：(--> 只缓存最新日线指标，不写行情目录)。键包含 manifest 的
# mtime/size，数据刷新后自动失效；TTL 兜住 mtime 不变但文件被替换的情况。
_METRICS_CACHE: Dict[Any, Tuple[float, Dict[str, Optional[Dict[str, Any]]]]] = {}

# Partition statuses that mean "rows exist but coverage is imperfect".
_PARTIAL_PARTITION_STATUSES = ("coverage_gap", "failed", "in_progress")


class StockBrowserError(ValueError):
    """A client-visible parameter or archive-integrity problem (HTTP 400)."""


# ---------------------------------------------------------------------------
# small validation helpers
# ---------------------------------------------------------------------------

def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _params_dict(params: Any) -> Dict[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise StockBrowserError("params 必须是扁平的键值字符串字典")
    return params


def _choice(params: Dict[str, Any], key: str, allowed: Sequence[str],
            default: str) -> str:
    value = _as_text(params.get(key)).strip().lower()
    if not value:
        return default
    if value not in allowed:
        raise StockBrowserError(
            "%s 取值无效：%s（可选：%s）" % (key, value, "|".join(allowed)))
    return value


def _int_param(params: Dict[str, Any], key: str, default: int,
               minimum: int, maximum: int) -> int:
    raw = params.get(key)
    text = _as_text(raw).strip()
    if not text:
        return default
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise StockBrowserError("%s 必须是整数" % key)
    if value < minimum or value > maximum:
        raise StockBrowserError(
            "%s 必须在 %d..%d 之间" % (key, minimum, maximum))
    return value


def _parse_iso_date(value: Any, name: str) -> date:
    text = _as_text(value).strip()
    if not ISO_DATE_RE.fullmatch(text):
        raise StockBrowserError("%s 必须是 YYYY-MM-DD 格式的日期" % name)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise StockBrowserError("%s 不是有效日期：%s" % (name, text))


def _optional_iso_date(params: Dict[str, Any], key: str) -> Optional[date]:
    if not _as_text(params.get(key)).strip():
        return None
    return _parse_iso_date(params.get(key), key)


def _optional_number(params: Dict[str, Any], key: str,
                     minimum: float, maximum: float) -> Optional[float]:
    """Parse an optional finite decimal parameter inside a closed range."""
    text = _as_text(params.get(key)).strip()
    if not text:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise StockBrowserError("%s 必须是数字" % key)
    if not math.isfinite(value):
        raise StockBrowserError("%s 必须是有限数字" % key)
    if value < minimum or value > maximum:
        raise StockBrowserError(
            "%s 必须在 %s..%s 之间" % (key, minimum, maximum))
    return value


def _range_param(params: Dict[str, Any], from_key: str, to_key: str,
                 minimum: float, maximum: float
                 ) -> Tuple[Optional[float], Optional[float]]:
    """Parse a ``from``/``to`` pair and reject inverted ranges."""
    lower = _optional_number(params, from_key, minimum, maximum)
    upper = _optional_number(params, to_key, minimum, maximum)
    if lower is not None and upper is not None and lower > upper:
        raise StockBrowserError("%s 不能大于 %s" % (from_key, to_key))
    return lower, upper


def _flag_param(params: Dict[str, Any], key: str) -> bool:
    """Accept the usual 1/0/true/false spellings for an optional boolean."""
    text = _as_text(params.get(key)).strip().lower()
    if text in ("", "0", "false", "no", "off"):
        return False
    if text in ("1", "true", "yes", "on"):
        return True
    raise StockBrowserError("%s 必须是 0/1 或 true/false" % key)


def normalize_code(value: Any) -> str:
    """Validate and canonicalise a main-board security code."""
    text = _as_text(value).strip().lower()
    if not text:
        raise StockBrowserError("code 参数必填")
    if not MAIN_BOARD_RE.fullmatch(text):
        raise StockBrowserError(
            "股票代码格式无效或不属于沪深主板：%s" % text)
    return text


def _clean_date_key(value: Any) -> Optional[str]:
    text = _as_text(value).strip()[:10]
    if not ISO_DATE_RE.fullmatch(text):
        return None
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text


def _date_or_none(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _finite_number(value: Any, name: str, *, allow_missing: bool = False,
                   whole: bool = False) -> Optional[Any]:
    """Return a finite JSON-safe number, or None for an explicitly missing one.

    ``nan``/``inf`` are rejected rather than converted: the browser must never
    emit non-finite JSON.  ``whole=True`` keeps share counts as integers when
    the source value is integral.
    """
    text = "" if value is None else str(value).strip()
    if text == "":
        if allow_missing:
            return None
        raise StockBrowserError("K线缺少必填数值：%s" % name)
    try:
        number = float(text)
    except (TypeError, ValueError):
        raise StockBrowserError("K线数值非法：%s=%r" % (name, text))
    if number < 0:
        raise StockBrowserError("K线数值不能为负：%s" % name)
    if not math.isfinite(number):
        raise StockBrowserError("K线数值非有限值：%s=%r" % (name, text))
    if whole and number.is_integer():
        return int(number)
    return number


# ---------------------------------------------------------------------------
# roots / read-only sqlite access
# ---------------------------------------------------------------------------

def _market_root(root: Optional[Any]) -> Path:
    """Resolve the market-history root exactly like the overnight modules."""
    return Path(latest_universe.root_path(root)).expanduser().resolve()


def _collect_one_root(runtime: Optional[Any] = None) -> Path:
    """Recent 1m archive root (matches ``overnight.collect_one.state_dir``)."""
    return Path(runtime or os.getenv(
        "AI_INVEST_COLLECT_ONE_ROOT",
        "/var/lib/ai-invest-intraday/recent-one",
    )).expanduser().resolve()


def _connect_manifest(root: Path) -> Optional[sqlite3.Connection]:
    path = root / "manifest.sqlite"
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _load_security_metadata(root: Path) -> Dict[str, Dict[str, Any]]:
    """One metadata query; used to avoid inventing missing fields."""
    conn = _connect_manifest(root)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT code, name, ipo_date, out_date, type, status, board, "
            "updated_at FROM securities").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {str(row["code"]): dict(row) for row in rows}


def _partition_coverage(root: Path,
                        codes: Optional[Iterable[str]] = None
                        ) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Aggregate coverage from the manifest only (never reads gzip files)."""
    conn = _connect_manifest(root)
    if conn is None:
        return {}
    sql = (
        "SELECT frequency, code, COALESCE(SUM(rows), 0) AS rows_total, "
        "MIN(CASE WHEN rows > 0 THEN min_key END) AS first_key, "
        "MAX(CASE WHEN rows > 0 THEN max_key END) AS last_key, "
        "SUM(CASE WHEN status IN (%s) THEN 1 ELSE 0 END) AS bad_n "
        "FROM partitions" % ",".join("?" for _ in _PARTIAL_PARTITION_STATUSES)
    )
    params: List[Any] = list(_PARTIAL_PARTITION_STATUSES)
    if codes is not None:
        wanted = list(dict.fromkeys(codes))
        if not wanted:
            conn.close()
            return {}
        sql += " WHERE code IN (%s)" % ",".join("?" for _ in wanted)
        params.extend(wanted)
    sql += " GROUP BY frequency, code"
    try:
        rows = conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()

    result: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        frequency = str(row["frequency"])
        code = str(row["code"])
        rows_total = int(row["rows_total"] or 0)
        bad_n = int(row["bad_n"] or 0)
        if rows_total <= 0:
            status = "missing"
        elif bad_n > 0:
            status = "partial"
        else:
            status = "available"
        result[(frequency, code)] = {
            "rows": rows_total,
            "from": _clean_date_key(row["first_key"]),
            "to": _clean_date_key(row["last_key"]),
            "status": status,
        }
    return result


def _partition_year_rows(root: Path, frequency: str, code: str) -> Dict[int, int]:
    conn = _connect_manifest(root)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT year, rows FROM partitions WHERE frequency=? AND code=?",
            (frequency, code)).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {int(row["year"]): int(row["rows"] or 0) for row in rows}


# ---------------------------------------------------------------------------
# latest daily metrics (optional, cached, read-only)
# ---------------------------------------------------------------------------

def clear_metrics_cache() -> None:
    """Drop cached latest-daily metrics (used by tests and explicit refresh)."""
    _METRICS_CACHE.clear()


def _metrics_cache_key(root: Path) -> Tuple[str, int, int]:
    """Invalidate on manifest replacement, not on every request."""
    try:
        stat = (root / "manifest.sqlite").stat()
        return (str(root), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(root), 0, 0)


def _daily_years_by_code(root: Path,
                         codes: Iterable[str]) -> Dict[str, List[int]]:
    """One bulk manifest query returning years that actually have daily rows."""
    wanted = set(codes)
    if not wanted:
        return {}
    conn = _connect_manifest(root)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT code, year FROM partitions "
            "WHERE frequency='d' AND rows > 0 ORDER BY code, year").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    years: Dict[str, List[int]] = {}
    for row in rows:
        code = str(row["code"])
        if code in wanted:
            years.setdefault(code, []).append(int(row["year"]))
    return years


def _daily_tail_rows(root: Path, code: str,
                     years: Sequence[int]) -> List[Dict[str, Any]]:
    """Read at most the newest six raw daily rows for one code.

    Only the latest one or two yearly partitions are opened: six rows are
    enough for the latest close/volume/turnover plus a five-day volume
    baseline.  Earlier years are skipped once six distinct dates are found.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    # 最新一年通常就够；年初或新股再补上一年即可。更早的年度不参与，
    # 避免最新分区缺失时用多年前的价格冒充“最新”。
    for year in sorted(years, reverse=True)[:2]:
        path = _safe_partition_path(root, "d", code, int(year))
        if not path.is_file():
            continue
        try:
            rows = history.read_partition_rows(path)
        except (OSError, ValueError, csv.Error):
            # A corrupt/partial partition leaves this stock's metrics missing;
            # it must not break the whole list or invent a replacement value.
            continue
        for row in rows:
            day = _clean_date_key(row.get("date"))
            if not day or day in merged:
                continue
            if _as_text(row.get("adjustflag")).strip() != history.ADJUSTFLAG_RAW:
                continue
            row_code = _as_text(row.get("code")).strip()
            if row_code and row_code != code:
                continue
            merged[day] = row
        if len(merged) >= 6:
            break
    return [merged[day] for day in sorted(merged)][-6:]


def _metric_number(value: Any, *, positive: bool = False) -> Optional[float]:
    """Tolerant numeric parse for list metrics; bad values become missing."""
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    if positive and number <= 0:
        return None
    return number


def _metrics_from_daily_rows(rows: Sequence[Dict[str, Any]]
                             ) -> Optional[Dict[str, Any]]:
    """Derive the list metrics, keeping every unavailable field as ``None``.

    * price: latest raw close (元)
    * volume: latest volume (股, original unit)
    * turnover: latest ``turn`` (%)
    * market_cap: estimated free-float cap in 亿元 from
      ``close * volume / (turn / 100)``; turnover must be positive
    * volume_ratio: latest volume divided by the mean of the previous five
      raw volumes; requires six consecutive usable rows
    """
    if not rows:
        return None
    latest = rows[-1]
    trade_date = _clean_date_key(latest.get("date"))
    price = _metric_number(latest.get("close"), positive=True)
    volume = _metric_number(latest.get("volume"))
    turnover = _metric_number(latest.get("turn"))

    market_cap = None
    if (price is not None and volume is not None
            and turnover is not None and turnover > 0):
        free_float_shares = volume / (turnover / 100.0)
        market_cap = round(price * free_float_shares / 1e8, 6)

    volume_ratio = None
    if len(rows) >= 6 and volume is not None and volume > 0:
        previous = [_metric_number(row.get("volume"))
                    for row in rows[-6:-1]]
        if all(value is not None and value > 0 for value in previous):
            average = sum(value for value in previous if value is not None) / 5.0
            if average > 0:
                volume_ratio = round(volume / average, 4)

    return {
        "trade_date": trade_date,
        "price": price,
        "volume": volume,
        "turnover": turnover,
        "market_cap": market_cap,
        "market_cap_basis": "free_float_estimated",
        "volume_ratio": volume_ratio,
        "volume_ratio_basis": "daily_5d_approximation",
    }


def _daily_metrics(root: Path, codes: Iterable[str]
                   ) -> Dict[str, Optional[Dict[str, Any]]]:
    """Return latest daily metrics for the requested codes, cached in-process."""
    wanted = list(dict.fromkeys(_as_text(code) for code in codes))
    if not wanted:
        return {}
    key = _metrics_cache_key(root)
    now = time.monotonic()
    cached = _METRICS_CACHE.get(key)
    if cached and cached[0] > now:
        values = cached[1]
    else:
        values = {}

    missing = [code for code in wanted if code not in values]
    if missing:
        years_by_code = _daily_years_by_code(root, missing)
        for code in missing:
            values[code] = _metrics_from_daily_rows(
                _daily_tail_rows(root, code, years_by_code.get(code, [])))

    _METRICS_CACHE[key] = (now + METRICS_CACHE_TTL_SECONDS, values)
    # A long-lived service can cross a few manifest versions; keep it bounded.
    if len(_METRICS_CACHE) > 8:
        for stale_key in list(_METRICS_CACHE):
            if stale_key != key:
                _METRICS_CACHE.pop(stale_key, None)
    return {code: values.get(code) for code in wanted}


def _metric_ranges(params: Dict[str, Any]
                   ) -> Dict[str, Tuple[Optional[float], Optional[float]]]:
    result: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
    for name, from_key, to_key, minimum, maximum in METRIC_RANGES:
        result[name] = _range_param(
            params, from_key, to_key, minimum, maximum)
    return result


def _metric_filters_active(
        ranges: Dict[str, Tuple[Optional[float], Optional[float]]]) -> bool:
    return any(lower is not None or upper is not None
               for lower, upper in ranges.values())


def _metric_in_range(value: Optional[float], lower: Optional[float],
                     upper: Optional[float]) -> bool:
    if lower is None and upper is None:
        return True
    if value is None:
        return False
    return ((lower is None or value >= lower)
            and (upper is None or value <= upper))


def _metric_values(metrics: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Expose filter-facing units; volume is converted from shares to 万股."""
    if metrics is None:
        return {}
    volume = metrics.get("volume")
    volume_wan = (volume / VOLUME_SHARES_PER_WAN
                  if isinstance(volume, (int, float)) else None)
    return {
        "price": metrics.get("price"),
        "market_cap": metrics.get("market_cap"),
        "volume": volume_wan,
        "volume_ratio": metrics.get("volume_ratio"),
        "turnover": metrics.get("turnover"),
    }


def _metrics_missing_for_active_ranges(
        metrics: Optional[Dict[str, Any]],
        ranges: Dict[str, Tuple[Optional[float], Optional[float]]]) -> bool:
    """True when an active range needs a metric this stock does not have."""
    values = _metric_values(metrics)
    return any(
        (lower is not None or upper is not None) and values.get(name) is None
        for name, (lower, upper) in ranges.items()
    )


def _metrics_match(
        metrics: Optional[Dict[str, Any]],
        ranges: Dict[str, Tuple[Optional[float], Optional[float]]]) -> bool:
    """Apply active ranges; a missing metric never matches an active range."""
    if metrics is None:
        return not _metric_filters_active(ranges)
    values = _metric_values(metrics)
    return all(_metric_in_range(values.get(name), lower, upper)
               for name, (lower, upper) in ranges.items())


# ---------------------------------------------------------------------------
# recent-one (1m) archive metadata
# ---------------------------------------------------------------------------

def _read_recent_index(root: Path) -> Dict[str, Dict[str, Any]]:
    """Read and lightly validate ``index.json``; malformed content means empty.

    This is deliberately tolerant: a missing/derived-only index is a coverage
    gap, not a reason to fail the whole listing.  Bar *files* are validated
    strictly when they are actually read.
    """
    path = root / "index.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(value, dict):
        return {}
    partitions = value.get("partitions")
    if not isinstance(partitions, dict):
        return {}
    clean: Dict[str, Dict[str, Any]] = {}
    for key, item in partitions.items():
        if not isinstance(key, str) or not isinstance(item, dict):
            continue
        day = item.get("day")
        code = item.get("code")
        rows = item.get("rows")
        missing = item.get("missing", 0)
        if (not isinstance(day, str) or not ISO_DATE_RE.fullmatch(day)
                or not isinstance(code, str)
                or not MAIN_BOARD_RE.fullmatch(code)):
            continue
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        if key != day + "/" + code:
            continue
        if not isinstance(rows, int) or rows < 1:
            continue
        if not isinstance(missing, int) or missing < 0:
            missing = 0
        clean[key] = {"day": day, "code": code,
                      "rows": rows, "missing": missing}
    return clean


def _recent_one_coverage(root: Path,
                         codes: Optional[Iterable[str]] = None
                         ) -> Dict[str, Dict[str, Any]]:
    index = _read_recent_index(root)
    if not index:
        return {}
    wanted = None if codes is None else set(codes)
    aggregate: Dict[str, Dict[str, Any]] = {}
    for part in index.values():
        code = part["code"]
        if wanted is not None and code not in wanted:
            continue
        item = aggregate.setdefault(code, {
            "rows": 0, "from": part["day"], "to": part["day"],
            "missing": 0,
        })
        item["rows"] += part["rows"]
        item["missing"] += part["missing"]
        item["from"] = min(item["from"], part["day"])
        item["to"] = max(item["to"], part["day"])
    result: Dict[str, Dict[str, Any]] = {}
    for code, item in aggregate.items():
        if item["rows"] <= 0:
            status = "missing"
        elif item["missing"] > 0:
            status = "partial"
        else:
            status = "available"
        result[code] = {
            "rows": item["rows"],
            "from": item["from"],
            "to": item["to"],
            "status": status,
        }
    return result


def _missing_coverage() -> Dict[str, Any]:
    return {"rows": 0, "from": None, "to": None, "status": "missing"}


def _coverage_for(
    code: str,
    partition_cov: Dict[Tuple[str, str], Dict[str, Any]],
    recent_cov: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    coverage: Dict[str, Dict[str, Any]] = {}
    for frequency in DOWNLOADED_FREQUENCIES:
        value = partition_cov.get((frequency, code))
        coverage[frequency] = dict(value) if value else _missing_coverage()
    value = recent_cov.get(code)
    coverage["1"] = dict(value) if value else _missing_coverage()
    return coverage


def _coverage_matches(mode: str, frequency: str,
                      coverage: Dict[str, Dict[str, Any]]) -> bool:
    if mode == "all":
        return True
    frequencies = (SUPPORTED_FREQUENCIES if frequency == "all"
                   else (frequency,))
    statuses = [coverage[f]["status"] for f in frequencies]
    if mode == "available":
        return any(status == "available" for status in statuses)
    if mode == "partial":
        return any(status == "partial" for status in statuses)
    # mode == "missing"
    return all(status == "missing" for status in statuses)


# ---------------------------------------------------------------------------
# shared security helpers
# ---------------------------------------------------------------------------

def _board_of(code: str, manifest_board: Any = None) -> str:
    value = _as_text(manifest_board).strip()
    if value in {"sh-main", "sz-main"} and value.startswith(code[:2]):
        return value
    return "sh-main" if code.startswith("sh.") else "sz-main"


def _find_stock(stocks: Sequence[Dict[str, Any]],
                code: str) -> Optional[Dict[str, Any]]:
    for stock in stocks:
        if stock.get("code") == code:
            return stock
    return None


def _security_block(code: str, stock: Dict[str, Any],
                    metadata: Dict[str, Any],
                    universe: Dict[str, Any]) -> Dict[str, Any]:
    name = _as_text(metadata.get("name") or stock.get("name")).strip()
    ipo_date = _as_text(metadata.get("ipo_date")
                        or stock.get("ipo_date")).strip()
    updated_at = _as_text(metadata.get("updated_at")
                          or universe.get("updated_at")).strip()
    return {
        "code": code,
        "name": name,
        "board": _board_of(code, metadata.get("board")),
        "ipo_date": ipo_date or None,
        "updated_at": updated_at or None,
    }


def _require_pool_member(root: Path, code: str
                         ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    universe, stocks = latest_universe.load(root)
    stock = _find_stock(stocks, code)
    if stock is None:
        raise StockBrowserError("股票不在当前最新股票池中：%s" % code)
    metadata = _load_security_metadata(root).get(code, {})
    return universe, stock, metadata


def _matches_query(query: str, code: str, name: str) -> bool:
    needle = query.strip().casefold()
    if not needle:
        return True
    if needle in name.casefold():
        return True
    compact_needle = re.sub(r"[\s.]", "", needle)
    compact_code = re.sub(r"[\s.]", "", code.casefold())
    return bool(compact_needle) and compact_needle in compact_code


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

def list_stocks(params: Dict[str, Any], root: Optional[Any] = None) -> Dict[str, Any]:
    """Return the filtered, paginated current pool.

    Metadata/coverage listing stays gzip-free by default.  ``include_metrics``
    adds latest-daily metrics for the current page only; active metric range
    filters require a full candidate scan, which is cached in-process.
    """
    params = _params_dict(params)
    query = _as_text(params.get("q")).strip()
    board = _choice(params, "board", BOARD_VALUES, "all")
    frequency = _choice(params, "frequency", LIST_FREQUENCY_VALUES, "all")
    coverage_mode = _choice(params, "coverage", COVERAGE_VALUES, "all")
    ipo_from = _optional_iso_date(params, "ipo_from")
    ipo_to = _optional_iso_date(params, "ipo_to")
    if ipo_from and ipo_to and ipo_from > ipo_to:
        raise StockBrowserError("ipo_from 不能晚于 ipo_to")
    metric_ranges = _metric_ranges(params)
    metric_filter_active = _metric_filters_active(metric_ranges)
    include_metrics = (_flag_param(params, "include_metrics")
                       or metric_filter_active)
    page = _int_param(params, "page", 1, 1, 1_000_000)
    page_size = _int_param(params, "page_size", DEFAULT_PAGE_SIZE,
                           1, MAX_PAGE_SIZE)

    market_root = _market_root(root)
    universe, stocks = latest_universe.load(market_root)
    metadata = _load_security_metadata(market_root)
    partition_cov = _partition_coverage(market_root)
    recent_cov = _recent_one_coverage(_collect_one_root())

    ipo_from_text = ipo_from.isoformat() if ipo_from else None
    ipo_to_text = ipo_to.isoformat() if ipo_to else None

    candidates: List[Dict[str, Any]] = []
    for stock in stocks:
        code = _as_text(stock.get("code"))
        meta = metadata.get(code, {})
        name = _as_text(meta.get("name") or stock.get("name")).strip()
        ipo_date = _as_text(meta.get("ipo_date")
                            or stock.get("ipo_date")).strip()
        if not _matches_query(query, code, name):
            continue
        if board == "sh" and not code.startswith("sh."):
            continue
        if board == "sz" and not code.startswith("sz."):
            continue
        if ipo_from_text and (not ipo_date or ipo_date < ipo_from_text):
            continue
        if ipo_to_text and (not ipo_date or ipo_date > ipo_to_text):
            continue
        coverage = None
        if coverage_mode != "all":
            coverage = _coverage_for(code, partition_cov, recent_cov)
            if not _coverage_matches(coverage_mode, frequency, coverage):
                continue
        candidates.append({
            "code": code,
            "name": name,
            "ipo_date": ipo_date or None,
            "updated_at": (_as_text(meta.get("updated_at")
                                    or universe.get("updated_at")).strip()
                           or None),
            "board": _board_of(code, meta.get("board")),
            "coverage": coverage,
        })

    metrics_by_code: Dict[str, Optional[Dict[str, Any]]] = {}
    metrics_missing = 0
    if metric_filter_active:
        # Range filters need every metadata-eligible candidate before paging.
        # One bulk implementation is cached so subsequent filters stay fast.
        metrics_by_code = _daily_metrics(
            market_root, [row["code"] for row in candidates])
        candidates = [
            row for row in candidates
            if _metrics_match(metrics_by_code.get(row["code"]), metric_ranges)
        ]
        metrics_missing = sum(
            1 for row in metrics_by_code.values()
            if _metrics_missing_for_active_ranges(row, metric_ranges))

    total = len(candidates)
    start = (page - 1) * page_size
    page_rows = candidates[start:start + page_size]

    page_metrics = metrics_by_code
    if include_metrics and not metric_filter_active:
        # No metric filter: only the visible page needs daily partitions.
        page_metrics = _daily_metrics(
            market_root, [row["code"] for row in page_rows])

    items = []
    for row in page_rows:
        coverage = row["coverage"]
        if coverage is None:
            coverage = _coverage_for(row["code"], partition_cov, recent_cov)
        items.append({
            "code": row["code"],
            "name": row["name"],
            "board": row["board"],
            "ipo_date": row["ipo_date"],
            "updated_at": row["updated_at"],
            "coverage": coverage,
            "metrics": (page_metrics.get(row["code"])
                        if include_metrics else None),
        })
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "metrics_missing": metrics_missing,
        "metrics_note": {
            "price": "最新收盘价，单位元",
            "market_cap": "流通市值估算，单位亿元；收盘价×成交量÷换手率",
            "volume": "最新成交量，单位股；页面按万股展示",
            "volume_ratio": "最新成交量÷前5个交易日均量，日线近似口径",
            "turnover": "换手率，单位%",
        },
        "universe": universe,
    }


# ---------------------------------------------------------------------------
# detail
# ---------------------------------------------------------------------------

def stock_detail(params: Dict[str, Any], root: Optional[Any] = None) -> Dict[str, Any]:
    """Return security metadata plus the full per-frequency coverage map."""
    params = _params_dict(params)
    code = normalize_code(params.get("code"))
    market_root = _market_root(root)
    universe, stock, metadata = _require_pool_member(market_root, code)
    partition_cov = _partition_coverage(market_root, codes={code})
    recent_cov = _recent_one_coverage(_collect_one_root(), codes={code})
    return {
        "security": _security_block(code, stock, metadata, universe),
        "coverage": _coverage_for(code, partition_cov, recent_cov),
        "universe": universe,
    }


# ---------------------------------------------------------------------------
# bars
# ---------------------------------------------------------------------------

def _minute_end_label(stamp: str, day: str, frequency: str) -> str:
    """Convert Baostock's 17-digit end label to ``YYYY-MM-DD HH:MM``.

    Baostock format: ``YYYYMMDDHHMMSSsss`` with a zero second/millisecond
    suffix, e.g. ``20261118094500000`` for the 09:45 bar on 2026-11-18.
    Only regular 5/15-minute session end labels are accepted.
    """
    if not isinstance(stamp, str) or len(stamp) != 17 or not stamp.isdigit():
        raise StockBrowserError("分钟K线时间戳格式非法：%r" % (stamp,))
    compact_day = day.replace("-", "")
    if stamp[:8] != compact_day or stamp[12:] != "00000":
        raise StockBrowserError("分钟K线时间戳与日期不匹配：%r" % (stamp,))
    hour = int(stamp[8:10])
    minute = int(stamp[10:12])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise StockBrowserError("分钟K线时间戳越界：%r" % (stamp,))
    total = hour * 60 + minute
    step = int(frequency)
    if not any(base < total <= base + 120 and (total - base) % step == 0
               for base in (570, 780)):
        raise StockBrowserError("分钟K线不是规则的交易时段结束标签：%r" % (stamp,))
    return "%s %02d:%02d" % (day, hour, minute)


def _recent_minute_label(label: Any) -> str:
    text = _as_text(label).strip()
    if not MINUTE_LABEL_RE.fullmatch(text):
        raise StockBrowserError("近期1分钟归档分钟标签非法：%r" % (label,))
    hour = int(text[:2])
    minute = int(text[3:])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise StockBrowserError("近期1分钟归档分钟标签越界：%r" % (label,))
    total = hour * 60 + minute
    # 09:30 auction plus 09:31..11:30 and 13:01..15:00 continuous bars.
    if not (570 <= total <= 690 or 781 <= total <= 900):
        raise StockBrowserError("近期1分钟归档分钟标签不在交易时段：%r" % (label,))
    return text


def _bar_from_gzip(row: Dict[str, Any], frequency: str, code: str) -> Dict[str, Any]:
    day = _as_text(row.get("date")).strip()[:10]
    if not ISO_DATE_RE.fullmatch(day):
        raise StockBrowserError("K线日期不是 ISO 格式：%r" % (row.get("date"),))
    try:
        date.fromisoformat(day)
    except ValueError:
        raise StockBrowserError("K线日期无效：%s" % day)
    if _as_text(row.get("code")) != code:
        raise StockBrowserError("K线代码与请求不一致：%r" % (row.get("code"),))
    if _as_text(row.get("adjustflag")).strip() != history.ADJUSTFLAG_RAW:
        raise StockBrowserError(
            "K线不是原始复权数据（adjustflag 必须为 3）：%r"
            % (row.get("adjustflag"),))

    if frequency in ("15", "5"):
        time_text = _minute_end_label(
            _as_text(row.get("time")), day, frequency)
    else:
        time_text = day

    return {
        "time": time_text,
        "source": _as_text(row.get("source")) or "baostock",
        "quality": _as_text(row.get("quality")),
        "open": _finite_number(row.get("open"), "open"),
        "high": _finite_number(row.get("high"), "high"),
        "low": _finite_number(row.get("low"), "low"),
        "close": _finite_number(row.get("close"), "close"),
        "volume": _finite_number(row.get("volume"), "volume",
                                 allow_missing=True, whole=True),
        "amount": _finite_number(row.get("amount"), "amount",
                                 allow_missing=True),
    }


def _safe_partition_path(root: Path, frequency: str, code: str,
                         year: int) -> Path:
    path = history.partition_path(root, frequency, code, year)
    resolved = path.resolve()
    root_resolved = root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise StockBrowserError("非法归档路径")
    return path


def _read_gzip_bars(root: Path, code: str, frequency: str,
                    start_date: date, end_date: date, limit: int
                    ) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Read newest ``limit`` exact raw bars from the year partitions.

    Newest partitions are read first so memory stays bounded by ``limit``
    plus one yearly file.  Output is oldest-to-latest.
    """
    warnings: List[str] = []
    manifest_years = _partition_year_rows(root, frequency, code)
    start_year = start_date.year
    end_year = end_date.year

    collected: List[Dict[str, Any]] = []
    seen: set = set()
    for year in range(end_year, start_year - 1, -1):
        path = _safe_partition_path(root, frequency, code, year)
        if not path.is_file():
            if manifest_years.get(year, 0) > 0:
                warnings.append(
                    "缺少分区文件：%s/%s/%d.csv.gz" % (frequency, code, year))
            continue
        rows = history.read_partition_rows(path)
        rows.sort(key=lambda r: (_as_text(r.get("date")),
                                 _as_text(r.get("time"))))
        for row in reversed(rows):
            row_day = _as_text(row.get("date")).strip()[:10]
            if not ISO_DATE_RE.fullmatch(row_day):
                raise StockBrowserError("K线日期不是 ISO 格式：%r" % (row_day,))
            try:
                day_value = date.fromisoformat(row_day)
            except ValueError:
                raise StockBrowserError("K线日期无效：%s" % row_day)
            if day_value < start_date or day_value > end_date:
                continue
            item = _bar_from_gzip(row, frequency, code)
            key = item["time"] if frequency in ("15", "5") else row_day
            if key in seen:
                # A year-boundary weekly/monthly bar may exist in two
                # partitions.  Newest year wins; never duplicate it.
                continue
            seen.add(key)
            collected.append(item)
            if len(collected) >= limit:
                break
        if len(collected) >= limit:
            break

    collected.sort(key=lambda bar: bar["time"])
    return collected, warnings


def _safe_recent_path(root: Path, day: str, code: str) -> Path:
    path = root / "bars" / day / (code + ".json")
    resolved = path.resolve()
    root_resolved = root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise StockBrowserError("非法近期归档路径")
    return path


def _read_recent_bar_file(path: Path, code: str, day: str
                          ) -> List[Dict[str, Any]]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise StockBrowserError("近期1分钟归档文件格式非法")
    if value.get("code") != code or value.get("day") != day:
        raise StockBrowserError("近期1分钟归档标的或日期不匹配")
    if value.get("period") != 1:
        raise StockBrowserError("近期1分钟归档周期不是1分钟")
    if value.get("adjustment") != "raw":
        raise StockBrowserError("近期1分钟归档不是原始复权数据")
    source = value.get("source")
    if source is not None and source not in {"tencent", "eastmoney", "sina"}:
        raise StockBrowserError("近期1分钟归档来源未知：%r" % (source,))
    if ("volume_unit" in value
            and value.get("volume_unit") != "share"):
        raise StockBrowserError("近期1分钟归档成交量单位不是股")
    if ("amount_unit" in value and value.get("amount_unit") != "CNY"):
        raise StockBrowserError("近期1分钟归档成交额单位不是人民币元")
    bars = value.get("bars")
    if not isinstance(bars, list):
        raise StockBrowserError("近期1分钟归档缺少 bars 数组")

    output: List[Dict[str, Any]] = []
    for row in bars:
        if not isinstance(row, dict):
            raise StockBrowserError("近期1分钟归档K线格式非法")
        if row.get("day") != day:
            raise StockBrowserError("近期1分钟归档K线日期不匹配")
        label = _recent_minute_label(row.get("time"))
        output.append({
            "time": "%s %s" % (day, label),
            "source": _as_text(value.get("source")) or "tencent",
            "open": _finite_number(row.get("open"), "open"),
            "high": _finite_number(row.get("high"), "high"),
            "low": _finite_number(row.get("low"), "low"),
            "close": _finite_number(row.get("close"), "close"),
            "volume": _finite_number(row.get("volume"), "volume",
                                     allow_missing=True, whole=True),
            "amount": _finite_number(row.get("amount"), "amount",
                                     allow_missing=True),
        })
    output.sort(key=lambda bar: bar["time"])
    times = [bar["time"] for bar in output]
    if len(times) != len(set(times)):
        raise StockBrowserError("近期1分钟归档存在重复分钟")
    return output


def _read_recent_bars(root: Path, code: str, start_date: date,
                      end_date: date, limit: int
                      ) -> Tuple[List[Dict[str, Any]], List[str]]:
    index = _read_recent_index(root)
    if not index:
        return [], ["近期1分钟归档索引不可用"]
    partitions = [
        part for part in index.values()
        if part["code"] == code
        and start_date <= date.fromisoformat(part["day"]) <= end_date
    ]
    partitions.sort(key=lambda part: part["day"], reverse=True)

    collected: List[Dict[str, Any]] = []
    warnings: List[str] = []
    seen: set = set()
    for part in partitions:
        path = _safe_recent_path(root, part["day"], code)
        if not path.is_file():
            warnings.append(
                "缺少近期1分钟归档文件：bars/%s/%s.json"
                % (part["day"], code))
            continue
        bars = _read_recent_bar_file(path, code, part["day"])
        for bar in reversed(bars):
            if bar["time"] in seen:
                continue
            seen.add(bar["time"])
            collected.append(bar)
            if len(collected) >= limit:
                break
        if len(collected) >= limit:
            break

    collected.reverse()
    return collected, warnings


def stock_bars(params: Dict[str, Any], root: Optional[Any] = None) -> Dict[str, Any]:
    """Return exact raw bars without any synthesis or network access.

    ``frequency=d|w|m|15|5`` reads the gzip partitions.  ``frequency=1``
    reads the recent-one JSON archive.  A frequency with no coverage returns
    empty bars plus an explicit warning.
    """
    params = _params_dict(params)
    code = normalize_code(params.get("code"))
    frequency = _choice(params, "frequency", SUPPORTED_FREQUENCIES, "")
    if not frequency:
        raise StockBrowserError("frequency 参数必填")
    limit = _int_param(params, "limit", DEFAULT_BAR_LIMIT, 1, MAX_BAR_LIMIT)

    start_override = _optional_iso_date(params, "start")
    end_override = _optional_iso_date(params, "end")
    if (start_override and end_override
            and start_override > end_override):
        raise StockBrowserError("start 不能晚于 end")

    market_root = _market_root(root)
    universe, stock, metadata = _require_pool_member(market_root, code)
    security = _security_block(code, stock, metadata, universe)

    partition_cov = _partition_coverage(market_root, codes={code})
    recent_cov = _recent_one_coverage(_collect_one_root(), codes={code})
    coverage = _coverage_for(code, partition_cov, recent_cov)
    cov = coverage[frequency]

    warnings: List[str] = []
    retention_start = date(2020, 1, 1)
    if start_override is not None and start_override < retention_start:
        start_override = retention_start
        warnings.append("行情库仅保留2020-01-01起的数据，起始日期已按保留范围调整。")
    if int(cov.get("rows") or 0) <= 0 or cov.get("status") == "missing":
        warnings.append(
            "该周期在归档中无覆盖数据：%s" % frequency)
        return {
            "code": code,
            "name": security["name"],
            "frequency": frequency,
            "adjustment": "raw",
            "bars": [],
            "coverage": coverage,
            "warnings": warnings,
            "source": "recent-one" if frequency == "1" else history.SOURCE,
        }

    cov_from = _date_or_none(cov.get("from"))
    cov_to = _date_or_none(cov.get("to"))
    start_date = max(start_override if start_override is not None else cov_from or retention_start, retention_start)
    end_date = end_override if end_override is not None else cov_to
    if start_date is None and end_date is not None:
        start_date = date(1970, 1, 1)
    if end_date is None and start_date is not None:
        end_date = datetime.now(CN).date()

    if start_date is None or end_date is None:
        warnings.append("无法确定日期区间，未读取K线")
        bars: List[Dict[str, Any]] = []
    elif start_date > end_date:
        # This can happen only when a user-supplied bound falls outside the
        # archive coverage; the interval itself is valid but empty.
        warnings.append("所选日期区间无数据：%s ~ %s"
                        % (start_date.isoformat(), end_date.isoformat()))
        bars = []
    elif frequency == "1":
        bars, read_warnings = _read_recent_bars(
            _collect_one_root(), code, start_date, end_date, limit)
        warnings.extend(read_warnings)
    else:
        bars, read_warnings = _read_gzip_bars(
            market_root, code, frequency, start_date, end_date, limit)
        warnings.extend(read_warnings)

    if not bars and not warnings:
        warnings.append("所选日期区间无数据：%s ~ %s"
                        % (start_date.isoformat(), end_date.isoformat()))

    sources = sorted({bar.get("source", "baostock") for bar in bars})
    if any(bar.get("amount") is None for bar in bars):
        warnings.append("部分成交额缺失，保持为空；不能据此计算完整VWAP。")
    if frequency in {"5", "15", "1"} and any(source != "baostock" for source in sources):
        warnings.append("分钟线采用供应商原始分桶口径；不同来源的分钟边界可能不同。")
    return {
        "code": code,
        "name": security["name"],
        "frequency": frequency,
        "adjustment": "raw",
        "bars": bars,
        "coverage": coverage,
        "warnings": warnings,
        "source": "+".join(sources) if sources else "archive",
    }
