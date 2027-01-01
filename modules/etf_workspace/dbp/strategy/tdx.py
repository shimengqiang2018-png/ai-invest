"""Multi-station Tongdaxin (TDX) market-data adapter for DBP.

The adapter talks to the TDX TCP quote protocol through a vendored, pure
Python subset of ``opentdx`` (no third-party dependencies).  It provides the
two data contracts consumed by :mod:`feeds`:

* :func:`daily` - ``{YYYY-MM-DD: (close, high, shares)}``.  Unadjusted data
  comes from the TDX daily K-line.  ``adjusted=True`` computes forward
  adjusted (qfq) prices from TDX XDXR corporate actions and falls back to
  the Sina qfq factor endpoint when XDXR is unavailable or contains an
  unsupported event.  Unadjusted prices are never silently returned as qfq.
* :func:`minutes` - ``{HHMM: (price, shares)}`` for the 240 session minutes
  (09:31..11:30, 13:01..15:00).  Time-bounded requests require timestamped
  minute K-lines. Only unbounded queries may use the older tick chart when
  K-lines are unavailable. A known gap is never filled by positional data.

Stations are selected round-robin across the TDX main hosts, with bounded
socket timeouts, per-host cooldowns after connection/protocol
failure, failover to the next healthy station, and a final fail-closed
``RuntimeError`` containing every attempted host error.  A single persistent
client connection is kept per host and guarded by a per-host lock, so calls
from ``ThreadPoolExecutor`` workers never share a TCP client concurrently.

Optional environment overrides:

* ``ETF_DBP_TDX_HOSTS`` - comma separated ``host`` or ``host:port`` entries
  (defaults to ``opentdx.const.main_hosts``, 38 servers).
* ``ETF_DBP_TDX_TIMEOUT`` - socket connect/request timeout in seconds (4.0).
* ``ETF_DBP_TDX_COOLDOWN`` - per-host failure cooldown in seconds (30.0).
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from datetime import date, datetime
from urllib.request import Request, urlopen

from . import feeds, quote_evidence
from .vendor.opentdx import QuotationClient
from .vendor.opentdx.const import ADJUST, MARKET, PERIOD, main_hosts
from .vendor.opentdx.parser import quotation

HOSTS_ENV = "ETF_DBP_TDX_HOSTS"
TIMEOUT_ENV = "ETF_DBP_TDX_TIMEOUT"
COOLDOWN_ENV = "ETF_DBP_TDX_COOLDOWN"

DEFAULT_PORT = 7709
# Interleave regional station groups. A cluster outage must not consume
# the entire request budget before trying the first station elsewhere.
DEFAULT_HOSTS = tuple(
    (ip, port) for _, ip, port in sorted(main_hosts, key=lambda h: int(re.search(r"\d*$", h[0])[0] or 0))
)
TIMEOUT = 4.0
CONNECT_TIMEOUT = 1.5
STATION_BUDGET = 12.0
HOST_COOLDOWN = 30.0
DAILY_COUNT = 200
MIN_DAILY_ROWS = 21
TICK_CHART_COUNT = 0xBA00
SINA_TIMEOUT = 6.0

SESSION_STAMPS = feeds.SESSION_MINUTES

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_POOL = None
_POOL_ENV = None
_POOL_LOCK = threading.Lock()


class _UnsupportedCorporateAction(Exception):
    """Raised to trigger the Sina qfq-factor fallback."""


class _InvalidSeries(ValueError):
    """A completed response failed the per-symbol data contract."""


def _short_error(error, limit=180):
    text = str(error).strip().replace("\n", " ")
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _env_float(name, default, allow_zero=False):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as error:
        raise RuntimeError(f"TDX 配置无效 {name}={raw!r}") from error
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        raise RuntimeError(f"TDX 配置无效 {name}={raw!r}")
    return value


def _timeout():
    return _env_float(TIMEOUT_ENV, TIMEOUT)


def _cooldown_seconds():
    return _env_float(COOLDOWN_ENV, HOST_COOLDOWN, allow_zero=True)


def _parse_hosts(raw):
    if not raw:
        return list(DEFAULT_HOSTS)
    hosts = []
    seen = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            host, _, port_text = item.rpartition(":")
            try:
                port = int(port_text)
            except ValueError as error:
                raise RuntimeError(f"TDX 站点配置无效: {item!r}") from error
        else:
            host, port = item, DEFAULT_PORT
        host = host.strip()
        if not host or not 0 < port < 65536:
            raise RuntimeError(f"TDX 站点配置无效: {item!r}")
        if (host, port) in seen:
            continue
        seen.add((host, port))
        hosts.append((host, port))
    if not hosts:
        raise RuntimeError("TDX 站点配置为空")
    return hosts


def _observe_quotes(parser, response):
    if isinstance(parser, quotation.K_Line) and parser.period in (PERIOD.MIN_1, PERIOD.DAILY):
        quote_evidence.body(response)


def _make_client():
    client = QuotationClient(
        multithread=True,
        heartbeat=False,
        auto_retry=False,
        raise_exception=True,
        nonblocking=False,
    )
    client.response_observer = _observe_quotes
    return client


def _close_client(client):
    if client is None:
        return
    try:
        client.disconnect()
    except Exception:
        pass


class _Host:
    __slots__ = (
        "ip",
        "port",
        "lock",
        "client",
        "cooldown_until",
        "failures",
        "last_error",
        "last_latency",
    )

    def __init__(self, ip, port):
        self.ip = ip
        self.port = port
        self.lock = threading.Lock()
        self.client = None
        self.cooldown_until = 0.0
        self.failures = 0
        self.last_error = ""
        self.last_latency = 0.0

    @property
    def label(self):
        return f"{self.ip}:{self.port}"

    def in_cooldown(self, now):
        return now < self.cooldown_until

    def run(self, operation, timeout, cooldown):
        # Include queuing for a shared connection in the request deadline.
        if not self.lock.acquire(timeout=feeds.remaining()):
            raise TimeoutError("TDX 等待站点超时")
        try:
            started = time.monotonic()
            if self.in_cooldown(started):
                raise RuntimeError("冷却中 " + self.last_error)
            try:
                result = self._request(operation, timeout)
            except _InvalidSeries:
                # An illiquid or suspended symbol says nothing about the
                # availability of the station for other concurrent requests.
                raise
            except Exception as error:
                self.failures += 1
                self.last_error = _short_error(error)
                self.cooldown_until = time.monotonic() + cooldown
                _close_client(self.client)
                self.client = None
                raise
            self.failures = 0
            self.last_error = ""
            self.cooldown_until = 0.0
            self.last_latency = time.monotonic() - started
            return result
        finally:
            self.lock.release()

    def _request(self, operation, timeout):
        if self.client is None or not self.client.connected:
            _close_client(self.client)
            self.client = _make_client()
            self.client._port = self.port
            connect_timeout = timeout if os.getenv(TIMEOUT_ENV) or os.getenv(HOSTS_ENV) else CONNECT_TIMEOUT
            if not self.client.connect(ip=self.ip, time_out=feeds.remaining(connect_timeout)) or not self.client.connected:
                raise RuntimeError("连接失败")
            if not self.client.login():
                raise RuntimeError("登录失败")
        # Persistent sockets otherwise retain the timeout of the first call.
        socket = getattr(getattr(self.client, "_t", None), "client", None)
        if socket is not None:
            socket.settimeout(feeds.remaining(timeout))
        return operation(self.client)


class _Pool:
    def __init__(self, hosts):
        self.hosts = [_Host(ip, port) for ip, port in hosts]
        self._lock = threading.Lock()
        self._cursor = 0

    def candidates(self):
        now = time.monotonic()
        with self._lock:
            n = len(self.hosts)
            start = self._cursor % n
            self._cursor = (start + 1) % n
            ordered = [self.hosts[(start + i) % n] for i in range(n)]
        healthy = [host for host in ordered if not host.in_cooldown(now)]
        cooled = [host for host in ordered if host.in_cooldown(now)]
        return healthy, cooled

    def close(self):
        for host in self.hosts:
            with host.lock:
                _close_client(host.client)
                host.client = None


def _get_pool():
    global _POOL, _POOL_ENV
    raw = os.environ.get(HOSTS_ENV, "").strip()
    with _POOL_LOCK:
        if _POOL is None or _POOL_ENV != raw:
            _POOL = _Pool(_parse_hosts(raw))
            _POOL_ENV = raw
        return _POOL


def reset():
    """Drop all pooled connections and host health state (useful in tests)."""
    global _POOL, _POOL_ENV
    with _POOL_LOCK:
        pool = _POOL
        _POOL = None
        _POOL_ENV = None
    if pool is not None:
        pool.close()


def _execute(label, operation, validate=None):
    pool = _get_pool()
    healthy, cooled = pool.candidates()
    if not healthy:
        details = []
        for host in cooled:
            detail = f"{host.label} 冷却中"
            if host.last_error:
                detail += f" ({host.last_error})"
            details.append(detail)
        if not details:
            details.append("无可用站点")
        raise RuntimeError(f"行情缺失 {label} TDX 无可用站点 ({'; '.join(details)})")

    timeout = _timeout()
    cooldown = _cooldown_seconds()
    errors = []
    def checked(client):
        try:
            result = operation(client)
            return validate(result) if validate else result
        except ValueError as exc:
            raise _InvalidSeries(str(exc)) from exc

    try:
        with feeds.time_budget(STATION_BUDGET):
            while healthy:
                if feeds.deadlines.active() and len(errors) >= 2:
                    break
                feeds.remaining()
                # Another worker may have established a usable connection while
                # this one was connecting. Keep explicit station rotation intact.
                host = healthy[0]
                if not os.getenv(HOSTS_ENV):
                    host = next((h for h in healthy if h.client is not None and not h.lock.locked()), host)
                healthy.remove(host)
                quote_evidence.station("tdx", host.label)
                try:
                    return host.run(checked, timeout, cooldown)
                except Exception as error:
                    quote_evidence.finish(error)
                    errors.append(f"{host.label} {type(error).__name__}: {_short_error(error)}")
    except TimeoutError as error:
        raise RuntimeError(f"行情缺失 {label} TDX 超时 ({'; '.join(errors)})") from error

    raise RuntimeError(
        f"行情缺失 {label} TDX 全部站点失败 ({'; '.join(errors)})"
    )


def _symbol_info(symbol):
    if not isinstance(symbol, str):
        raise ValueError("TDX 代码无效")
    raw = symbol.strip().lower()
    prefix = None
    if raw.startswith(("sh", "sz", "bj")):
        prefix, raw = raw[:2], raw[2:]
    if len(raw) != 6 or not raw.isdigit():
        raise ValueError(f"TDX 代码无效: {symbol!r}")
    if prefix == "sh":
        market = MARKET.SH
    elif prefix == "sz":
        market = MARKET.SZ
    elif prefix == "bj":
        market = MARKET.BJ
    elif raw.startswith(("5", "6", "9")):
        market = MARKET.SH
    elif raw.startswith(("0", "1", "2", "3")):
        market = MARKET.SZ
    elif raw.startswith(("4", "8")):
        market = MARKET.BJ
    else:
        raise ValueError(f"TDX 代码无效: {symbol!r}")
    return raw, market


def _tick_decimals(symbol, market):
    """Tick-chart raw prices honour the security's decimal places.

    TDX daily K-line raw prices are always fixed point with 3 decimals, but
    minute tick-chart raw prices use 2 decimals for stocks and 3 for funds.
    """
    if market is MARKET.SH and symbol.startswith("5"):
        return 3
    if market is MARKET.SZ and symbol.startswith(("15", "16", "18")):
        return 3
    return 2


def _configure_decimal(client, market, symbol, decimals):
    """Tell the vendored StandardClient the price divisor without fetching lists."""
    try:
        mapping = getattr(client, "_decimal_map", None)
        if not isinstance(mapping, dict):
            mapping = {}
            setattr(client, "_decimal_map", mapping)
        bucket = mapping.get(market.value)
        if not isinstance(bucket, dict):
            bucket = {}
            mapping[market.value] = bucket
        bucket[symbol] = decimals
    except Exception:
        pass


def _parse_day(day):
    if not isinstance(day, str):
        raise ValueError(f"日期格式异常: {day!r}")
    text = day.strip()
    if not _DATE_RE.match(text):
        raise ValueError(f"日期格式异常: {day!r}")
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"日期格式异常: {day!r}") from error


def _bar_day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return _parse_day(value[:10])
    raise ValueError("TDX 行情日期无效")


def _parse_daily_bars(bars):
    if not isinstance(bars, (list, tuple)) or len(bars) < MIN_DAILY_ROWS:
        raise ValueError("TDX 日线数据不足")
    today = date.today()
    rows = []
    previous = None
    for bar in bars:
        if not isinstance(bar, dict):
            raise ValueError("TDX 日线格式异常")
        day = _bar_day(bar.get("datetime"))
        if day > today:
            raise ValueError("TDX 日线日期晚于今日")
        if previous is not None and day <= previous:
            raise ValueError("TDX 日线日期乱序或重复")
        previous = day
        try:
            close = float(bar["close"])
            high = float(bar["high"])
            volume = float(bar["vol"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("TDX 日线字段缺失或类型异常") from error
        if not math.isfinite(close) or close <= 0:
            raise ValueError("TDX 日线收盘价无效")
        if not math.isfinite(high) or high <= 0 or high + 1e-9 < close:
            raise ValueError("TDX 日线最高价无效")
        if not math.isfinite(volume) or volume < 0:
            raise ValueError("TDX 日线成交量无效")
        rows.append((day.isoformat(), round(close, 4), round(high, 4), volume))
    return rows


def _optional_float(value):
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("TDX 除权除息字段无效")
    return number


def _parse_xdxr_events(actions):
    events = []
    today = date.today()
    for item in actions:
        if not isinstance(item, dict):
            raise ValueError("TDX 除权除息格式异常")
        raw_day = item.get("date")
        if raw_day is None:
            raise ValueError("TDX 除权除息日期缺失")
        day = _bar_day(raw_day)
        if day > today:
            # TDX may announce a future ex-date; it must not adjust prices
            # until the ex-date has actually occurred.
            continue
        suogu = _optional_float(item.get("suogu"))
        xingquanjia = _optional_float(item.get("xingquanjia"))
        fenshu = _optional_float(item.get("fenshu"))
        if suogu is not None or xingquanjia is not None or fenshu is not None:
            events.append((day, "unsupported", None))
            continue
        fenhong = _optional_float(item.get("fenhong"))
        peigujia = _optional_float(item.get("peigujia"))
        songzhuangu = _optional_float(item.get("songzhuangu"))
        peigu = _optional_float(item.get("peigu"))
        if fenhong is None and songzhuangu is None and peigu is None:
            continue  # share-count-only event, no price adjustment
        fenhong = fenhong or 0.0
        peigujia = peigujia or 0.0
        songzhuangu = songzhuangu or 0.0
        peigu = peigu or 0.0
        if min(fenhong, peigujia, songzhuangu, peigu) < 0:
            raise ValueError("TDX 除权除息数值非法")
        if fenhong == 0 and songzhuangu == 0 and peigu == 0:
            continue
        if peigu > 0 and peigujia <= 0:
            raise ValueError("TDX 配股价非法")
        events.append((day, "cash", (fenhong, peigujia, songzhuangu, peigu)))
    events.sort(key=lambda event: event[0])
    return events


def _apply_tdx_qfq(rows, actions):
    events = _parse_xdxr_events(actions)
    out = []
    changed = False
    applicable = False
    for day_text, close, high, volume in rows:
        day = date.fromisoformat(day_text)
        close_adj, high_adj = close, high
        for event_day, kind, params in events:
            if event_day <= day:
                continue
            if kind == "unsupported":
                raise _UnsupportedCorporateAction()
            applicable = True
            # TDX XDXR category 1 values are per 10 shares.
            fenhong, peigujia, songzhuangu, peigu = params
            dividend = fenhong / 10.0
            bonus = songzhuangu / 10.0
            rights_ratio = peigu / 10.0
            denominator = 1.0 + bonus + rights_ratio
            close_adj = (close_adj - dividend + rights_ratio * peigujia) / denominator
            high_adj = (high_adj - dividend + rights_ratio * peigujia) / denominator
        close_adj = round(close_adj, 4)
        high_adj = round(high_adj, 4)
        if close_adj <= 0 or high_adj <= 0 or high_adj + 1e-9 < close_adj:
            raise ValueError("TDX 前复权价格非法")
        if close_adj != close or high_adj != high:
            changed = True
        out.append((day_text, close_adj, high_adj, volume))
    if applicable and not changed:
        raise ValueError("TDX 前复权未生效")
    return out


def _sina_code(symbol, market):
    if market is MARKET.SH:
        return "sh" + symbol
    if market is MARKET.SZ:
        return "sz" + symbol
    return "bj" + symbol


def _sina_qfq_factors(symbol, market):
    url = (
        "https://finance.sina.com.cn/realstock/company/"
        f"{_sina_code(symbol, market)}/qfq.js"
    )
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=feeds.remaining(SINA_TIMEOUT)) as response:
        raw = response.read().decode("utf-8-sig")
    brace = raw.find("{")
    if brace < 0:
        raise RuntimeError("新浪复权因子格式异常")
    try:
        data, _ = json.JSONDecoder().raw_decode(raw[brace:])
    except ValueError as error:
        raise RuntimeError("新浪复权因子格式异常") from error
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("新浪复权因子为空")
    factors = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("新浪复权因子格式异常")
        day = _parse_day(str(row.get("d", ""))).isoformat()
        if day in seen:
            raise RuntimeError("新浪复权因子日期重复")
        seen.add(day)
        if row.get("s") in (None, "") or row.get("u") in (None, ""):
            raise RuntimeError("新浪复权因子缺失")
        try:
            split = float(row["s"])
            dividend = float(row["u"])
        except (TypeError, ValueError) as error:
            raise RuntimeError("新浪复权因子非法") from error
        if not math.isfinite(split) or split <= 0 or not math.isfinite(dividend):
            raise RuntimeError("新浪复权因子非法")
        factors.append((day, split, dividend))
    factors.sort(key=lambda item: item[0])
    return factors


def _apply_sina_qfq(rows, factors):
    if not factors:
        raise RuntimeError("新浪复权因子为空")
    out = []
    applicable = False
    changed = False
    for day, close, high, volume in rows:
        chosen = None
        for item in factors:
            if item[0] <= day:
                chosen = item
            else:
                break
        if chosen is None:
            raise ValueError(f"新浪缺少 {day} 的复权因子")
        _, split, dividend = chosen
        if split <= 0:
            raise RuntimeError("新浪复权因子非法")
        if split != 1.0 or dividend != 0.0:
            applicable = True
        close_adj = round(close / split - dividend, 4)
        high_adj = round(high / split - dividend, 4)
        if close_adj <= 0 or high_adj <= 0 or high_adj + 1e-9 < close_adj:
            raise ValueError("前复权价格非法")
        if close_adj != close or high_adj != high:
            changed = True
        out.append((day, close_adj, high_adj, volume))
    if applicable and not changed:
        raise ValueError("前复权未生效")
    return out


def _daily_from_client(client, symbol, market, adjusted):
    decimals = 3  # TDX K-line prices are always 0.001 yuan fixed point
    _configure_decimal(client, market, symbol, decimals)
    bars = client.get_kline(
        market, symbol, PERIOD.DAILY, 0, DAILY_COUNT, 1, ADJUST.NONE
    )
    rows = _parse_daily_bars(bars)
    if adjusted:
        xdxr_failed = False
        actions = None
        try:
            actions = client.call(quotation.XDXR(market, symbol))
        except Exception:
            xdxr_failed = True
        if not xdxr_failed and isinstance(actions, list) and actions:
            try:
                rows = _apply_tdx_qfq(rows, actions)
            except _UnsupportedCorporateAction:
                rows = _apply_sina_qfq(rows, _sina_qfq_factors(symbol, market))
        else:
            # XDXR failed or came back empty: confirm/cross-check against Sina
            # factors rather than silently returning unadjusted prices as qfq.
            rows = _apply_sina_qfq(rows, _sina_qfq_factors(symbol, market))
    return {
        day: (close, high, volume)
        for day, close, high, volume in rows
    }


def _validated_daily_rows(result, required_days):
    if not isinstance(result, dict) or len(result) < 21:
        raise ValueError("TDX 日线数据不足")
    for day, row in result.items():
        try:
            close, high, volume = row
        except (TypeError, ValueError) as error:
            raise ValueError(f"TDX {day} 日线格式异常") from error
        close, high, volume = float(close), float(high), float(volume)
        if (
            not math.isfinite(close) or not math.isfinite(high) or not math.isfinite(volume)
            or close <= 0 or high < close or volume < 0
        ):
            raise ValueError(f"TDX {day} 日线数据异常")
    for day in required_days:
        if day not in result or float(result[day][2]) <= 0:
            raise ValueError(f"TDX 缺少 {day} 的完整日线")
    return result


def daily(
    symbol: str, adjusted: bool = False, required_days: tuple[str, ...] = ()
) -> dict[str, tuple[float, float, float]]:
    """Return validated TDX daily bars as ``date -> (close, high, shares)``.

    ``adjusted=True`` returns forward-adjusted (qfq) prices computed from TDX
    XDXR corporate actions, or from Sina qfq factors when XDXR is unavailable
    or has unsupported events.  Raises ``RuntimeError`` when no station yields
    a complete, valid window.
    """
    normalized, market = _symbol_info(symbol)
    label = f"{normalized} {'qfq' if adjusted else 'raw'} 日线"
    required = tuple(str(day) for day in required_days)
    return _execute(
        label,
        lambda client: _daily_from_client(
            client, normalized, market, bool(adjusted)
        ),
        validate=lambda result: _validated_daily_rows(result, required),
    )


def _parse_tick_bars(bars, day):
    if not isinstance(bars, (list, tuple)) or not bars:
        raise ValueError("TDX 分时行情为空")
    count = len(bars)
    if count > len(SESSION_STAMPS):
        raise ValueError("TDX 分时条数异常")
    today = date.today()
    if day > today:
        raise ValueError("TDX 分时日期晚于今日")
    if day < today and count != len(SESSION_STAMPS):
        raise ValueError(f"TDX 分时条数不完整 ({count}/240)")
    out = {}
    for stamp, item in zip(SESSION_STAMPS, bars):
        if not isinstance(item, dict):
            raise ValueError("TDX 分时格式异常")
        try:
            price = float(item["price"])
            volume = float(item["vol"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("TDX 分时字段缺失或类型异常") from error
        if not math.isfinite(price) or price <= 0:
            raise ValueError("TDX 分时价格无效")
        if not math.isfinite(volume) or volume < 0:
            raise ValueError("TDX 分时成交量无效")
        if abs(volume - round(volume)) > 1e-6:
            raise ValueError("TDX 分时成交量无效")
        # TDX minute chart volume is in lots; feeds contract uses shares.
        shares = int(round(volume)) * 100
        out[stamp] = (round(price, 4), shares)
    return out


def _parse_minute_kline(bars, day, cutoff=None, *, halt=None):
    if not isinstance(bars, (list, tuple)) or not bars:
        raise ValueError("TDX 1分钟K线为空")
    day_stamp = day.isoformat()
    out = {}
    last = None
    for bar in bars:
        if not isinstance(bar, dict):
            raise ValueError("TDX 1分钟K线格式异常")
        stamp = bar.get("datetime")
        if not isinstance(stamp, (datetime, date)):
            raise ValueError("TDX 1分钟K线缺少时间戳")
        if isinstance(stamp, date) and not isinstance(stamp, datetime):
            continue
        if stamp.date().isoformat() != day_stamp:
            continue
        hm = stamp.strftime("%H%M")
        # Lunch markers cannot supply a missing 11:30. For a full tape allow
        # only one redundant marker after an independently timestamped 11:30.
        if hm == "1300" and cutoff and cutoff <= "1130":
            continue
        lunch = hm == "1300" and last == "1130"
        if hm == "1300" and not lunch:
            # Some stations publish a provisional noon label instead of 11:30.
            # Never move a later print into the morning matching window.
            raise ValueError(
                f"TDX 1分钟K线时间异常 1300 前序={last} 1130已见={'1130' in out} "
                f"价格={bar.get('close')} 成交量={bar.get('vol')}"
            )
        if hm not in SESSION_STAMPS and not lunch:
            raise ValueError(f"TDX 1分钟K线时间异常 {hm}")
        if last is not None and hm <= last:
            raise ValueError("TDX 1分钟K线乱序或重复")
        last = hm
        try:
            close = float(bar["close"])
            volume = float(bar["vol"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("TDX 1分钟K线字段缺失或类型异常") from error
        if not math.isfinite(close) or close <= 0:
            raise ValueError("TDX 1分钟K线价格无效")
        if not math.isfinite(volume) or volume < 0:
            raise ValueError("TDX 1分钟K线成交量无效")
        row = (round(close, 4), feeds._minute_shares(volume))
        if lunch:
            price, shares = out["1130"]
            if row[0] != price or row[1] not in (0, shares):
                raise ValueError("TDX 13:00 午间标记与11:30行情冲突")
            continue
        out[hm] = row
    if not out:
        raise ValueError(f"TDX 1分钟K线缺少 {day_stamp}")
    limit = cutoff or ("1500" if day < date.today() else last)
    feeds.require_minutes(out, limit, halt=halt)
    return {hm: bar for hm, bar in out.items() if hm <= limit}


def _tick_minutes_from_client(client, symbol, market, decimals, day):
    _configure_decimal(client, market, symbol, decimals)
    bars = client.get_tick_chart(market, symbol, day, 0, TICK_CHART_COUNT)
    if not bars and day == date.today():
        # Some servers only expose the live day through the current-day parser.
        bars = client.get_tick_chart(market, symbol, None, 0, TICK_CHART_COUNT)
    return _parse_tick_bars(bars, day)


def _minutes_from_client(client, symbol, market, decimals, day, cutoff=None, *, halt=None):
    _configure_decimal(client, market, symbol, decimals)
    try:
        bars = client.get_kline(
            market, symbol, PERIOD.MIN_1, start=0, count=800, times=1, adjust=ADJUST.NONE
        )
    except Exception:
        if cutoff:
            raise
        bars = None
    if bars or cutoff:
        # Missing timestamps, missing minutes and bad prices reject this host.
        # Positional chart data could otherwise shift later prices backwards.
        quote_evidence.timestamps(bars, day, cutoff, SESSION_STAMPS)
        return _parse_minute_kline(bars, day, cutoff, halt=halt)
    result = _tick_minutes_from_client(client, symbol, market, decimals, day)
    feeds.require_minutes(result, max(result))
    return result


def minutes(
    symbol: str, day: str, cutoff: str | None = None, *, halt=None
) -> dict[str, tuple[float, int]]:
    """Return validated TDX minute bars for ``day`` as ``HHMM -> (price, shares)``.

    Without a cutoff, past days require all 240 session minutes. With one,
    each station must supply timestamped bars from 09:31 through the cutoff.
    Raises ``RuntimeError`` when no station yields valid data.
    """
    normalized, market = _symbol_info(symbol)
    if halt:
        from .halts import verify
        verify(halt, normalized, day)
    decimals = _tick_decimals(normalized, market)
    target = _parse_day(day)
    label = f"{normalized} {target.isoformat()} 分时"
    return _execute(
        label,
        lambda client: _minutes_from_client(
            client, normalized, market, decimals, target, cutoff, halt=halt
        ),
    )
