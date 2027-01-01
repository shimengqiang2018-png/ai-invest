"""Unadjusted execution data and as-of overseas series. No broker connections."""

import contextvars
import csv
import hashlib
import http.client
import importlib
import inspect
import io
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, date, timedelta, timezone, time as clock_time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from tools.service_logging import exception_text

from . import deadlines, quote_evidence
from .factors import POOL
from .macro import EUR_LAG_DAYS, MAX_STALE_DAYS

TIMEOUT = 8
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (0.3, 0.8)
try:
    MAX_WORKERS = max(1, min(16, int(os.environ.get("ETF_DBP_MAX_WORKERS", "8"))))
except ValueError:
    MAX_WORKERS = 8
TRANSIENT_ERRORS = (OSError, http.client.HTTPException)
_SINGLE_ATTEMPT = contextvars.ContextVar("dbp_feed_single_attempt", default=False)
_DEADLINE = contextvars.ContextVar("dbp_feed_deadline", default=None)

TENCENT_BASES = (
    "https://web.ifzq.gtimg.cn",
    "https://ifzq.gtimg.cn",
    "https://proxy.finance.qq.com/ifzqgtimg",
)
SOURCE_ORDER_ENV = "ETF_DBP_SOURCE_ORDER"
MINUTE_ORDER_ENV = "ETF_DBP_MINUTE_SOURCE_ORDER"
DEFAULT_SOURCE_ORDER = ("tencent", "sina", "tdx")
VALID_SOURCES = frozenset(DEFAULT_SOURCE_ORDER)


@contextmanager
def time_budget(seconds):
    """Nested provider and batch deadlines can only shorten the enclosing window."""
    deadline = time.monotonic() + seconds
    parent = _DEADLINE.get()
    token = _DEADLINE.set(deadline if parent is None else min(parent, deadline))
    try:
        remaining()
        yield
        remaining()
    finally:
        _DEADLINE.reset(token)


def remaining(limit=None):
    deadline = _DEADLINE.get()
    if deadline is None:
        return limit
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("行情获取超出窗口时限")
    return seconds if limit is None else min(limit, seconds)


def source_order():
    """Return the configured fallback order, defaulting to tencent -> sina -> tdx."""
    raw = os.environ.get(SOURCE_ORDER_ENV, "").strip()
    if not raw:
        return DEFAULT_SOURCE_ORDER
    order = []
    for item in raw.split(","):
        name = item.strip().lower()
        if name in VALID_SOURCES and name not in order:
            order.append(name)
    return tuple(order) or DEFAULT_SOURCE_ORDER


def _source_error(error, limit=300):
    text = str(error).strip()
    if len(text) > limit:
        text = text[:limit]
    return f"{type(error).__name__}" + (f": {text}" if text else "")


def _with_fallback(calls, label, validate, *, order=None):
    """A provider succeeds only if its data cover the requested window."""
    # audit imports live, which in turn imports this module.
    from .. import audit

    errors = []
    last = None
    providers = [name for name in (order or source_order()) if name in calls]
    for i, name in enumerate(providers):
        remaining()

        def attempt(provider=name, read=calls[name]):
            with quote_evidence.isolated():
                quote_evidence.station(provider, None)
                try:
                    rows = validate(provider.upper(), read())
                    remaining()
                except Exception as error:
                    quote_evidence.finish(error)
                    raise
                quote_evidence.finish()
                return rows
        try:
            if deadlines.active():
                # A stalled provider must leave time for a complete alternative tape.
                share = remaining(24) / (len(providers) - i)
                with time_budget(share):
                    future = deadlines.submit_reads({name: (attempt,)}, 1)[name]
                    rows = future.result(timeout=remaining())
            else:
                rows = attempt()
        except Exception as error:  # each source is an independent fallback leg
            last = error
            reason = exception_text(error)
            errors.append(f"{name}: {reason}")
            audit.log("market_source_rejected", request=label, source=name, reason=reason)
        else:
            if errors:
                audit.log("market_fallback", request=label, source=name, failures=errors)
            return rows
    if not errors:
        errors.append("未配置可用行情源")
    raise RuntimeError(f"行情缺失 {label} 全部来源失败 ({'; '.join(errors)})") from last


def _host(url):
    return urlsplit(url).netloc or url.split("/")[2]


def _describe(url, error):
    host = _host(url)
    if isinstance(error, HTTPError):
        return f"{host} {type(error).__name__} HTTP {error.code}"
    text = str(error).strip()
    if len(text) > 120:
        text = text[:120]
    return f"{host} {type(error).__name__}" + (f": {text}" if text else "")


def _delay(attempt):
    return remaining(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])


def _fetch_once(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    host = _host(url)
    source = "sina" if "sina.cn" in host else "tencent" if "gtimg" in host or "qq.com" in host else host
    quote_evidence.station(source, host)
    try:
        with urlopen(request, timeout=remaining(TIMEOUT)) as response:
            raw = response.read()
            quote_evidence.body(raw)
            return raw.decode("utf-8-sig")
    except HTTPError as error:
        quote_evidence.http_error(error)
        raise
    except Exception as error:
        quote_evidence.finish(error)
        raise


def _attempts():
    return 2 if deadlines.active() else MAX_ATTEMPTS


def _retry(error, attempt):
    if attempt + 1 >= _attempts():
        return False
    if not deadlines.active():
        time.sleep(_delay(attempt))
        return True
    delay = 0.3
    if isinstance(error, HTTPError):
        if error.code not in (408, 429) and not 500 <= error.code < 600:
            return False
        after = (error.headers or {}).get("Retry-After")
        if after:
            if not after.isdigit():
                return False
            delay = max(delay, float(after))
    if remaining() <= delay + .2:
        return False
    time.sleep(delay)
    return True


def read_transient(func, *args, **kwargs):
    """One retry for a single transport with no outer retry loop."""
    for attempt in range(_attempts()):
        remaining()
        try:
            return func(*args, **kwargs)
        except TRANSIENT_ERRORS as exc:
            if not deadlines.active() or not _retry(exc, attempt):
                raise


def fetch(url):
    if _SINGLE_ATTEMPT.get():
        return _fetch_once(url)
    errors = []
    for attempt in range(_attempts()):
        remaining()
        try:
            return _fetch_once(url)
        except TRANSIENT_ERRORS as error:
            errors.append(_describe(url, error))
            if not _retry(error, attempt):
                break
    raise RuntimeError(f"行情缺失 {_host(url)} ({'; '.join(errors)})")


def _fetch_single(url):
    token = _SINGLE_ATTEMPT.set(True)
    try:
        return fetch(url)
    finally:
        _SINGLE_ATTEMPT.reset(token)


def read_first(urls, parse):
    if not urls:
        raise RuntimeError("行情缺失 empty")
    errors = []
    for attempt in range(_attempts()):
        remaining()
        url = urls[attempt % len(urls)]
        try:
            value = parse(_fetch_single(url))
            if value:
                if errors:
                    from .. import audit
                    audit.log("market_host_fallback", source=_host(url), failures=errors)
                return value
            quote_evidence.finish(ValueError("empty"))
            errors.append(f"{_host(url)} empty")
        except TRANSIENT_ERRORS as error:
            quote_evidence.finish(error)
            errors.append(_describe(url, error))
            if isinstance(error, HTTPError) and error.code in (401, 403, 429):
                break
            if not _retry(error, attempt):
                break
        except (ValueError, KeyError, IndexError, TypeError, RuntimeError) as error:
            quote_evidence.finish(error)
            errors.append(_describe(url, error))
            if deadlines.active() and not isinstance(error, ShortPrefix):
                break
    hosts = " ".join(dict.fromkeys(_host(url) for url in urls))
    raise RuntimeError(f"行情缺失 {hosts} ({'; '.join(errors)})")


def positive(x):
    x = float(x)
    if not math.isfinite(x) or x <= 0:
        raise ValueError("价格或成交量无效")
    return x


def code(s):
    return ("sh" if s.startswith("5") else "sz") + s


def parallel(tasks, *, optional=()):
    """Queue required reads first. Reserve the last tenth of the batch for required data and validation."""
    if not tasks:
        return {}
    with time_budget(90):
        pool = None if deadlines.active() else ThreadPoolExecutor(max_workers=MAX_WORKERS)
        futures = {}
        try:
            cutoff = time.monotonic() + remaining() * 0.9 if optional else None
            ordered = {s: tasks[s] for s in sorted(tasks, key=lambda key: key in optional)}
            if pool:
                for s, (func, *args) in ordered.items():
                    futures[s] = pool.submit(contextvars.copy_context().run, func, *args)
            else:
                futures = deadlines.submit_reads(ordered, MAX_WORKERS)
            results = {}
            for s, future in futures.items():
                if s not in optional:
                    results[s] = future.result(timeout=remaining())
                    continue
                try:
                    results[s] = future.result(timeout=max(0, cutoff - time.monotonic()))
                except TimeoutError:
                    results[s] = TimeoutError(f"{s} 可选行情请求超时")
            return results
        finally:
            # A blocking socket (including DNS) must not hold up the caller past
            # the deadline. Running workers inherit it and cannot start retries.
            for future in futures.values():
                future.cancel()
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)


def _sina_factors(symbol):
    raw = fetch(f"https://finance.sina.com.cn/realstock/company/{code(symbol)}/qfq.js")
    brace = raw.find("{")
    if brace < 0:
        raise RuntimeError("新浪复权因子格式异常")
    data, _ = json.JSONDecoder().raw_decode(raw[brace:])
    rows = sorted(data.get("data") or [], key=lambda r: r.get("d", ""))
    if not rows:
        raise RuntimeError("新浪复权因子为空")
    factors = []
    for row in rows:
        day = date.fromisoformat(row["d"]).isoformat()
        if row.get("s") in (None, "") and row.get("u") in (None, ""):
            raise RuntimeError("新浪复权因子缺失")
        split = positive(row["s"]) if row.get("s") not in (None, "") else 1.0
        dividend = float(row.get("u") or 0)
        if not math.isfinite(dividend) or (factors and day <= factors[-1][0]):
            raise RuntimeError("新浪复权因子非法")
        factors.append((day, split, dividend))
    return factors


def _adjust_bar(day, close, high, factors):
    chosen = next((f for f in reversed(factors) if f[0] <= day), None)
    if chosen is None:
        raise RuntimeError(f"新浪缺少 {day} 的复权因子")
    _, split, dividend = chosen
    return (positive(round(close / split - dividend, 4)),
            positive(round(high / split - dividend, 4)))


_SINA_GATE = Lock()
_SINA_BATCH = contextvars.ContextVar("sina_daily_batch", default=None)


def sina_daily(s, adjusted=False):
    if s.startswith("us"):
        raise RuntimeError("新浪日线不支持该代码")
    url = (
        "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
        f"?symbol={code(s)}&scale=240&ma=no&datalen=200"
    )
    # One request per symbol for both views, never shared across batches.
    cache = _SINA_BATCH.get()
    if cache is None:
        cache = {}
    if not _SINA_GATE.acquire(timeout=remaining(TIMEOUT)):
        raise TimeoutError("新浪日线排队超时")
    try:
        remaining()
        if s not in cache:
            rows = json.loads(_fetch_single(url))
            if rows == []:
                _rejected(s, "sina", ValueError("新浪日线为空"))
                time.sleep(_delay(0))
                rows = json.loads(_fetch_single(url))
            if not isinstance(rows, list) or len(rows) < 21:
                raise RuntimeError("新浪日线数据不足")
            cache[s] = rows
        rows = cache[s]
    finally:
        _SINA_GATE.release()
    factors = _sina_factors(s) if adjusted else None
    out = {}
    for row in rows:
        day = row.get("day", "")[:10]
        if day in out:
            raise RuntimeError("新浪日线日期重复")
        close, high = positive(row["close"]), positive(row["high"])
        qty = positive(row["volume"])
        if factors is not None:
            close, high = _adjust_bar(day, close, high, factors)
        out[day] = (close, high, qty)
    return out


def sina_minutes(symbol, day):
    url = (
        "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
        f"?symbol={code(symbol)}&scale=1&ma=no&datalen=500"
    )
    rows = json.loads(fetch(url))
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("新浪分时行情为空")
    bars = {}
    for row in rows:
        stamp = row.get("day", "")
        if not stamp.startswith(day + " "):
            continue
        hm = stamp[11:16].replace(":", "")
        if hm in bars:
            raise RuntimeError("新浪分时重复分钟")
        bars[hm] = (positive(row["close"]), _minute_shares(row["volume"]))
    if not bars:
        raise RuntimeError("新浪分时缺少当日数据")
    # An absent bar is not evidence of zero trading volume.
    return bars


def _tdx_module():
    """Import the optional TDX adapter lazily so a missing vendor never breaks import."""
    try:
        return importlib.import_module(".tdx", __package__)
    except Exception as error:
        raise RuntimeError(f"TDX不可用 {type(error).__name__}: {error}") from error


def _valid_daily(source, data, required_days):
    if not isinstance(data, dict) or len(data) < 21:
        raise RuntimeError(f"{source} 日线数据不足")
    out = {}
    for raw_day, row in data.items():
        day = date.fromisoformat(str(raw_day)[:10]).isoformat()
        close, high, qty = row
        close, high = positive(close), positive(high)
        qty = float(qty)
        if day in out or high < close or not math.isfinite(qty) or qty < 0:
            raise RuntimeError(f"{source} {day} 日线数据异常")
        out[day] = (close, high, qty)
    for day in required_days:
        if day not in out or not out[day][2]:
            raise RuntimeError(f"{source} 缺少 {day} 的完整日线")
    return MarketRows(out, source=getattr(data, "source", None) or source.lower())


def accepts_keyword(function, name):
    target = getattr(function, "side_effect", None) or function
    try:
        parameters = inspect.signature(target).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or (
            p.name == name and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        )
        for p in parameters
    )


def _tdx_daily(s, adj, required_days=()):
    if s.startswith("us"):
        raise RuntimeError("TDX 不支持美股代码")
    module = _tdx_module()
    if required_days and accepts_keyword(module.daily, "required_days"):
        return module.daily(s, adjusted=adj == "qfq", required_days=required_days)
    return module.daily(s, adjusted=adj == "qfq")


def _sina_daily_source(s, adj):
    try:
        return sina_daily(s, adjusted=adj == "qfq")
    except Exception as error:
        raise RuntimeError(f"新浪失败 {_describe('https://quotes.sina.cn', error)}") from error


def _tencent_daily(s, adj):
    us = s.startswith("us")
    name = s if us else code(s)
    method = "usfqkline" if us else "fqkline"
    urls = [
        f"{base}/appstock/app/{method}/get?param={name},day,,,200,{adj}"
        for base in TENCENT_BASES
    ]

    def parse(raw):
        node = json.loads(raw)["data"][name]
        rows = node.get(adj + "day")
        factors = None
        if not rows and not us and adj == "qfq" and node.get("day"):
            # A missing adjusted field alone never proves a lack of distributions.
            try:
                factors = _sina_factors(s)
            except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
                raise ValueError(f"腾讯缺少 qfqday，独立复权核验失败 {exc}") from exc
            rows = node["day"]
        if not rows:
            raise ValueError(f"腾讯缺少 {adj}day 行情")
        if len(rows) < 21:
            return None
        bars = {}
        for r in rows:
            if r[0] in bars:
                raise ValueError("腾讯日线日期重复")
            if r[2] and float(r[2]) > 0:
                close, high = positive(r[2]), positive(r[3])
                if factors is not None:
                    close, high = _adjust_bar(r[0], close, high, factors)
                bars[r[0]] = (close, high, float(r[5]) * 100)
        return bars if factors is None else MarketRows(bars, source="tencent+sina_qfq")

    with time_budget(TIMEOUT):
        return read_first(urls, parse)


def tencent(s, adj="qfq", required_days=()):
    """Daily source entry point using the configured fallback/load-balancing chain."""
    with quote_evidence.request(s, None, None, "daily-" + (adj or "raw")):
        return _with_fallback(
            {
                "tencent": lambda: _tencent_daily(s, adj),
                "sina": lambda: _sina_daily_source(s, adj),
                "tdx": lambda: _tdx_daily(s, adj, required_days),
            },
            f"{s} {adj or 'raw'}",
            lambda source, rows: _valid_daily(source, rows, required_days),
        )


def yahoo(s):
    urls = [
        f"https://{h}.finance.yahoo.com/v8/finance/chart/{quote(s, safe='')}?range=6mo&interval=1d"
        for h in ("query1", "query2")
    ]

    def parse(raw):
        block = json.loads(raw)["chart"]["result"][0]
        zone = ZoneInfo(block["meta"]["exchangeTimezoneName"])
        field = "adjclose" if s in ("QQQ", "SPY") else "close"
        values = block["indicators"]["adjclose" if field == "adjclose" else "quote"][0][field]
        return {
            datetime.fromtimestamp(t, zone).date().isoformat(): positive(v)
            for t, v in zip(block["timestamp"], values)
            if v is not None
        }

    return read_first(urls, parse)


def _us_sessions(values):
    return {d: v for d, v in values.items() if us_trading_day(d)}


def _us_continuous(values):
    if not values:
        return False
    keys = sorted(values)
    try:
        start = date.fromisoformat(keys[0])
        end = date.fromisoformat(keys[-1])
    except ValueError:
        return False
    cursor = start
    while cursor <= end:
        if us_trading_day(cursor) and cursor.isoformat() not in values:
            return False
        cursor += timedelta(days=1)
    return True


def _rejected(symbol, source, error):
    from .. import audit
    quote_evidence.finish(error)
    reason = _source_error(error, 140)
    audit.log("market_source_rejected", request=symbol, source=source, reason=reason)
    return f"{source}: {reason}"


def _accepted(symbol, source, errors):
    from .. import audit
    if errors:
        quote_evidence.finish(retain=True)
        audit.log("market_fallback", request=symbol, source=source, failures=errors)


_FEED_ERRORS = (*TRANSIENT_ERRORS, RuntimeError, ValueError, KeyError, TypeError, IndexError,
                AttributeError, OverflowError, ArithmeticError, csv.Error)


def etf(s, expected=None, history=None):
    from . import alternates
    ticker = {"QQQ": "usQQQ.OQ", "SPY": "usSPY.AM"}[s]
    providers = [("Tencent", lambda: {d: r[0] for d, r in _tencent_daily(ticker, "qfq").items()})]
    if history:
        providers.append(("Sina post-action", lambda: alternates.sina_etf(s, expected, history)))
    providers.append(("Yahoo", lambda: yahoo(s)))
    errors = []
    for name, load in providers:
        try:
            with time_budget(TIMEOUT):
                values = {d: positive(v) for d, v in _us_sessions(load()).items()
                          if not expected or d <= expected}
                if expected and expected not in values:
                    raise ValueError(f"缺少 {expected}")
                if history and max(history) not in values:
                    raise ValueError("缺少美股历史锚点")
                # Sina validated the full window before excluding pre-action rows.
                if (name != "Sina post-action" and len(values) < 21) or not _us_continuous(values):
                    raise ValueError("美股交易日序列不足或断档")
            _accepted(s, name, errors)
            return values, name
        except _FEED_ERRORS as exc:
            errors.append(_rejected(s, name, exc))
    raise RuntimeError(f"行情缺失 {s} ({'; '.join(errors)})")


def ecb(s):
    url = f"https://data-api.ecb.europa.eu/service/data/EXR/D.{s}.EUR.SP00.A?format=csvdata&lastNObservations=180"
    return {
        r["TIME_PERIOD"]: positive(r["OBS_VALUE"])
        for r in csv.DictReader(io.StringIO(_fetch_single(url)))
        if r["OBS_VALUE"]
    }


def _ecb_reference_rates(name):
    """The ECB's separate publication host carries both legs in one daily fixing."""
    raw = _fetch_single("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml")
    root = ElementTree.fromstring(raw)
    values = {}
    for row in root.findall(".//{*}Cube[@time]"):
        stamp = date.fromisoformat(row.attrib["time"]).isoformat()
        rates = {}
        for item in row.findall("{*}Cube"):
            code = item.attrib["currency"]
            if code in ("USD", "CNY"):
                if code in rates:
                    raise ValueError(f"ECB 汇率重复 {stamp} {code}")
                rates[code] = positive(item.attrib["rate"])
        if stamp in values:
            raise ValueError(f"ECB 日期重复 {stamp}")
        values[stamp] = rates["USD"] if name == "DEXUSEU" else rates["CNY"] / rates["USD"]
    return values


def _ecb_cross():
    usd, cny = ecb("USD"), ecb("CNY")
    return {d: cny[d] / usd[d] for d in cny.keys() & usd.keys()}


def _fred_eur():
    raw = _fetch_single("https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXUSEU")
    return {
        r["observation_date"]: positive(r["DEXUSEU"])
        for r in csv.DictReader(io.StringIO(raw))
        if r["DEXUSEU"] not in ("", ".")
    }


FX_LAGS = {"DEXUSEU": EUR_LAG_DAYS, "CNY=X": 1}


def _fx_window(day, name, series):
    cutoff = date.fromisoformat(day) - timedelta(days=FX_LAGS[name])
    dates = sorted(d for d in series if d <= cutoff.isoformat())[-21:]
    if len(dates) != 21:
        raise ValueError(f"{name} 截至 {cutoff} 同源汇率历史长度不足 21")
    if (cutoff - date.fromisoformat(dates[-1])).days > MAX_STALE_DAYS:
        raise ValueError(f"{name} 过期 {dates[-1]}")
    rows = [[date.fromisoformat(d).isoformat(), positive(series[d])] for d in dates]
    for left, right in zip(dates, dates[1:]):
        if (date.fromisoformat(right) - date.fromisoformat(left)).days > 7:
            raise ValueError(f"{name} 汇率序列断档 {left} 至 {right}")
    return cutoff.isoformat(), rows


def fx_provenance(day, values, sources):
    """Record the exact 21 observations used by macro.before, including the lag."""
    result = {}
    for name in FX_LAGS:
        source = sources.get(name)
        if not isinstance(source, str) or not source.strip():
            raise ValueError(f"{name} 汇率来源缺失")
        cutoff, rows = _fx_window(day, name, values[name])
        payload = json.dumps([name, source, rows], separators=(",", ":"), allow_nan=False)
        result[name] = {
            "source": source, "fetched_at": getattr(sources, "fetched_at", None),
            "cutoff": cutoff, "start": rows[0][0], "latest": rows[-1][0],
            "count": len(rows), "coherent": True, "rows": rows,
            "sha256": hashlib.sha256(payload.encode()).hexdigest(),
        }
    return result


def _sina_fx(name, day):
    symbol = {"DEXUSEU": "fx_seurusd", "CNY=X": "fx_susdcny"}[name]
    text = _fetch_single("https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/"
                         f"var%20_data=/NewForexService.getDayKLine?symbol={symbol}")
    body, _ = json.JSONDecoder().raw_decode(text.split("=(", 1)[1])
    if not isinstance(body, str):
        raise ValueError("新浪汇率格式异常")
    rows = {}
    # Sina sends the entire history and sometimes today's unfinished candle.
    for line in body.rstrip("|").split("|")[-SERIES_KEEP:]:
        stamp, opening, low, high, close, *_ = line.split(",")
        d = date.fromisoformat(stamp)
        if stamp != d.isoformat():
            raise ValueError("新浪汇率日期格式异常")
        if (day and stamp >= day) or d.weekday() >= 5:
            continue
        o, lo, hi, c = map(positive, (opening, low, high, close))
        if stamp in rows or not lo <= min(o, c) <= max(o, c) <= hi:
            raise ValueError(f"新浪汇率日线异常 {stamp}")
        rows[stamp] = c
    return rows


def currency(s, day=None):
    if s == "DEXUSEU":
        providers = (("Sina EURUSD", lambda: _sina_fx(s, day)),
                     ("ECB", lambda: ecb("USD")), ("ECB XML", lambda: _ecb_reference_rates(s)),
                     ("FRED", _fred_eur))
    elif s == "CNY=X":
        providers = (("Sina USDCNY", lambda: _sina_fx(s, day)),
                     ("ECB cross", _ecb_cross), ("ECB XML cross", lambda: _ecb_reference_rates(s)),
                     ("Yahoo", lambda: yahoo(s)))
    else:
        raise ValueError(f"不支持的汇率 {s}")
    errors = []
    for source, load in providers:
        remaining()
        try:
            # Bound each provider separately, including Yahoo's internal retries.
            with time_budget(TIMEOUT):
                rows = load()
                if day is not None:
                    _fx_window(day, s, rows)
                elif len(rows) < 21:
                    raise ValueError("汇率历史长度不足 21")
            _accepted(s, source, errors)
            return rows, source
        except (*TRANSIENT_ERRORS, RuntimeError, ValueError, KeyError, TypeError, IndexError,
                ElementTree.ParseError, csv.Error) as exc:
            errors.append(_rejected(s, source, exc))
    raise RuntimeError(f"行情缺失 {s} ({'; '.join(errors)})")


def _cboe_close(day):
    """Cboe US index close timestamp, using the same cash close + 15 minutes."""
    session = _us_date(day)
    if not us_trading_day(session):
        raise ValueError("美股休市日无指数收盘")
    return us_session_available(session)


def vix_close(rows, expected, *, read=None, symbol="VIX"):
    """Bridge only one missing Cboe close, with a timestamp and a verified prior close."""
    if symbol not in ("VIX", "VIX3M", "VIX9D", "VXN") or not us_trading_day(expected):
        raise ValueError("无效指数或休市日")
    if not rows or max(rows) != prior_us_session(expected):
        raise ValueError("VIX 缺少可校验的前收")
    html = (read or fetch)(f"https://www.cnbc.com/quotes/.{symbol}")
    _, sep, data = html.partition('"quote":{"data":[')
    if not sep:
        raise ValueError("缺少 VIX 收盘记录")
    q, _ = json.JSONDecoder().raw_decode(data)
    stamp = datetime.fromisoformat(q["last_time"])
    if stamp.tzinfo is None:
        raise ValueError("缺少 VIX 时区")
    at = stamp.astimezone(ZoneInfo("America/New_York"))
    if (
        q["symbol"] != "." + symbol
        or q["type"] != "INDEX"
        or q["code"] != 0
        or at.date().isoformat() != expected
        or at.replace(second=0, microsecond=0) != _cboe_close(expected)
        or abs(positive(q["previous_day_closing"]) - rows[max(rows)]) > 0.00001
        or not math.isclose(positive(q["last"]) - rows[max(rows)], float(q["change"]),
                            rel_tol=0, abs_tol=0.00001)
    ):
        raise ValueError("VIX 收盘日期或价格核验失败")
    return positive(q["last"])


CBOE_HOSTS = ("cdn.cboe.com", "cdn-api.cboe.com")


def official_index(s, expected, host, read):
    if host not in CBOE_HOSTS or s not in ("VIX", "VIX3M", "VIX9D", "VXN"):
        raise ValueError("未知指数或来源")
    raw = read(f"https://{host}/api/global/us_indices/daily_prices/{s}_History.csv")
    rows = {}
    for r in csv.DictReader(io.StringIO(raw)):
        if not r["CLOSE"]:
            continue
        stamp = datetime.strptime(r["DATE"], "%m/%d/%Y").date()
        if stamp.isoformat() <= expected and us_trading_day(stamp):
            if stamp.isoformat() in rows:
                raise ValueError(f"{s} 日期重复")
            rows[stamp.isoformat()] = positive(r["CLOSE"])
    return rows


class _OfficialConflict(ValueError):
    pass


class _MissingClose(ValueError):
    def __init__(self, errors, prior):
        super().__init__("; ".join(errors))
        self.prior = prior


def cboe_history(s, expected, *, read=None, anchor=None):
    """Two publication hosts, one official provider. Compare overlapping partial files."""
    errors, prior = [], {}
    for host in CBOE_HOSTS:
        try:
            with time_budget(TIMEOUT):
                rows = official_index(s, expected, host, read or _fetch_single)
                if anchor:
                    required = {d: v for d, v in rows.items() if d >= anchor}
                    if anchor not in required or not _us_continuous(required):
                        raise ValueError(f"{s} 官方历史断档")
        except _FEED_ERRORS as exc:
            errors.append(_rejected(s, host, exc))
            continue
        if any(rows[d] != prior[d] for d in prior.keys() & rows.keys()):
            raise _OfficialConflict(f"{s} 官方历史冲突")
        if expected in rows:
            _accepted(s, host, errors)
            return rows, "CBOE"
        if rows and max(rows) == prior_us_session(expected):
            prior = rows
        errors.append(_rejected(s, host, ValueError(f"缺少 {expected}")))
    raise _MissingClose(errors, prior)


def _bridge(s, expected, rows, origin, errors):
    from . import alternates
    providers = []
    if s in alternates.TENORS:
        providers.append(("VIXTerm (Yahoo)", lambda: alternates.term_close(
            s, expected, rows[max(rows)], _fetch_single(alternates.VIXTERM))))
    providers.append(("CNBC", lambda: vix_close(rows, expected, read=_fetch_single, symbol=s)))
    for source, get in providers:
        try:
            with time_budget(TIMEOUT):
                close = get()
        except _FEED_ERRORS as exc:
            errors.append(_rejected(s, source, exc))
            continue
        label = f"{origin} + {source}"
        _accepted(s, label, errors)
        return {**rows, expected: close}, label
    return None


def cboe(s, expected, anchor=None):
    errors, rows, origin = [], {}, "CBOE"
    try:
        return cboe_history(s, expected, anchor=anchor)
    except _OfficialConflict as exc:
        _rejected(s, "CBOE", exc)
        raise
    except _FEED_ERRORS as primary:
        errors.append(_rejected(s, "CBOE", primary))
        if isinstance(primary, _MissingClose):
            rows = primary.prior
    # Never roll a bridge forward. Only the immediately preceding official close is eligible.
    if not rows:
        cached = _read_overseas_cache(expected)
        if cached and cached[1].get(s) == "CBOE":
            rows, origin = cached[0][s], "CBOE cache"
    if rows and max(rows) == prior_us_session(expected) and (
            not anchor or anchor in rows and _us_continuous({d for d in rows if d >= anchor})):
        result = _bridge(s, expected, rows, origin, errors)
        if result:
            return result
    try:
        with time_budget(TIMEOUT):
            rows = {d: v for d, v in _us_sessions(yahoo("^" + s)).items() if d <= expected}
            if expected not in rows or (anchor and anchor not in rows) or not _us_continuous(rows):
                raise ValueError(f"缺少 {expected} 或断档")
        _accepted(s, "Yahoo", errors)
        return rows, "Yahoo"
    except _FEED_ERRORS as exc:
        errors.append(_rejected(s, "Yahoo", exc))
        raise RuntimeError(f"{s} 收盘缺失 {' / '.join(errors)}") from exc


def prior_weekday(day):
    d = date.fromisoformat(day) - timedelta(days=1)
    while d.weekday() > 4:
        d -= timedelta(days=1)
    return d.isoformat()


def _easter_sunday(year):
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year, month, weekday, n):
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(days=7 * (n - 1))


def _last_weekday(year, month, weekday):
    if month == 12:
        d = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        d = date(year, month + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d):
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


# Full-day NYSE closures outside the recurring holiday rules.
US_UNSCHEDULED_CLOSURES = frozenset({
    date(2001, 9, 11), date(2001, 9, 12), date(2001, 9, 13), date(2001, 9, 14),
    date(2004, 6, 11),  # Reagan day of mourning
    date(2007, 1, 2),  # Ford day of mourning
    date(2012, 10, 29), date(2012, 10, 30),  # Hurricane Sandy
    date(2018, 12, 5),  # George H.W. Bush day of mourning
    date(2025, 1, 9),  # Jimmy Carter day of mourning
})


def _us_date(day):
    if isinstance(day, date):
        return date(day.year, day.month, day.day)
    return date.fromisoformat(day)


@lru_cache(maxsize=32)
def us_holidays(year):
    """NYSE full-day holidays. New Year's Day on Saturday is not observed on Friday."""
    holidays = set()
    new_year = date(year, 1, 1)
    if new_year.weekday() == 6:
        holidays.add(date(year, 1, 2))
    elif new_year.weekday() != 5:
        holidays.add(new_year)
    holidays.add(_nth_weekday(year, 1, 0, 3))  # Martin Luther King Jr. Day
    holidays.add(_nth_weekday(year, 2, 0, 3))  # Washington's Birthday
    holidays.add(_easter_sunday(year) - timedelta(days=2))  # Good Friday
    holidays.add(_last_weekday(year, 5, 0))  # Memorial Day
    if year >= 2022:  # Juneteenth was first observed by NYSE in 2022
        holidays.add(_observed(date(year, 6, 19)))
    holidays.add(_observed(date(year, 7, 4)))
    holidays.add(_nth_weekday(year, 9, 0, 1))  # Labor Day
    holidays.add(_nth_weekday(year, 11, 3, 4))  # Thanksgiving
    holidays.add(_observed(date(year, 12, 25)))
    holidays.update(d for d in US_UNSCHEDULED_CLOSURES if d.year == year)
    return frozenset(holidays)


def us_trading_day(day):
    d = _us_date(day)
    return d.weekday() < 5 and d not in us_holidays(d.year)


def prior_us_session(day):
    d = _us_date(day) - timedelta(days=1)
    while not us_trading_day(d):
        d -= timedelta(days=1)
    return d.isoformat()


EARLY_SESSION_CLOSE = clock_time(13, 0)
REGULAR_SESSION_CLOSE = clock_time(16, 0)
US_SESSION_DATA_DELAY = timedelta(minutes=15)


@lru_cache(maxsize=32)
def us_early_closes(year):
    """NYSE 13:00 ET early closes on trading days: Jul 3, Dec 24, day after Thanksgiving."""
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    candidates = {
        date(year, 7, 3),
        date(year, 12, 24),
        thanksgiving + timedelta(days=1),
    }
    return frozenset(d for d in candidates if us_trading_day(d))


def us_session_close(day):
    """Official NYSE regular-session close time for a trading day."""
    d = _us_date(day)
    if not us_trading_day(d):
        raise ValueError('非美股交易日 '+str(d))
    return EARLY_SESSION_CLOSE if d in us_early_closes(d.year) else REGULAR_SESSION_CLOSE


def us_session_available(day):
    """Uniform CBOE/cash data availability time: NYSE close + 15 minutes.

    Historical bars may carry non-session dates; those fall back to the regular
    close + 15 bound instead of raising so archived rows remain comparable.
    """
    d = _us_date(day)
    close = us_session_close(d) if us_trading_day(d) else REGULAR_SESSION_CLOSE
    return datetime.combine(d, close, ZoneInfo("America/New_York")) + US_SESSION_DATA_DELAY


OVERSEAS_EQUITY_VOL = ("QQQ", "SPY", "VIX", "VIX3M", "VIX9D", "VXN")
OVERSEAS_KEYS = frozenset((*OVERSEAS_EQUITY_VOL, "CNY=X", "DEXUSEU"))


def validate_overseas(day, values, anchors=None):
    """Require the latest NYSE session for overseas assets; FX may skip closed days."""
    if set(values) != OVERSEAS_KEYS:
        raise ValueError("海外因子数据不完整")
    expected = prior_us_session(day)
    for name in OVERSEAS_EQUITY_VOL:
        seq = values.get(name)
        if not isinstance(seq, dict) or not seq:
            raise ValueError(f"{name} 缺少收盘数据")
        if max(seq) != expected:
            raise ValueError(f"{name} 数据日期 {max(seq)} 与美股最近交易日 {expected} 不符")
    for name, lag in FX_LAGS.items():
        seq = values[name]
        if not isinstance(seq, dict) or not seq:
            raise ValueError(f"{name} 缺少收盘数据")
        if max(seq) >= day:
            raise ValueError(f"{name} 包含未来数据 {max(seq)}")
        stop = date.fromisoformat(day) - timedelta(days=lag)
        latest = max((d for d in seq if d <= stop.isoformat()), default=None)
        if not latest or (stop - date.fromisoformat(latest)).days > MAX_STALE_DAYS:
            raise ValueError(f"{name} 过期 {latest}")
    for name, seq in values.items():
        for price in seq.values():
            positive(price)
        # FX series are fully replaced, so a previous provider's last date
        # need not be a publishing day for this provider.
        if anchors is None or name in FX_LAGS:
            continue
        anchor = anchors[name]
        if anchor not in seq:
            raise ValueError(f"海外历史无法衔接 {name} {anchor}")
        if name in OVERSEAS_EQUITY_VOL:
            stamp = expected
            while stamp > anchor:
                if stamp not in seq:
                    raise ValueError(f"{name} 缺少美股交易日 {stamp}")
                stamp = prior_us_session(stamp)
    return expected


SERIES_KEEP = 400
CACHE_FILES = 14


def _trim_values(values, keep=SERIES_KEEP):
    trimmed = {}
    for name, seq in values.items():
        if isinstance(seq, dict) and len(seq) > keep:
            keys = sorted(seq)[-keep:]
            seq = {key: seq[key] for key in keys}
        trimmed[name] = seq
    return trimmed


def _overseas_cache_path(day):
    runtime = os.environ.get("ETF_DBP_RUNTIME", "").strip()
    if not runtime:
        return None
    return Path(runtime) / "cache" / f"overseas-{day}.json"


class OverseasSources(dict):
    """Keep the original acquisition time when reusing a verified prefetch."""

    def __init__(self, labels, fetched_at=None):
        super().__init__(labels)
        self.fetched_at = fetched_at or datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_overseas_cache(day, anchors=None, *, path=None):
    if path is None:
        path = _overseas_cache_path(day)
    if path is None or not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
        if payload.get("day") != day:
            return None
        values, sources = payload.get("values"), payload.get("sources")
        if not isinstance(values, dict) or not isinstance(sources, dict) or not values:
            return None
        validate_overseas(day, values, anchors)
        fx_provenance(day, values, sources)
        fetched = datetime.fromisoformat(payload["fetched_at"])
        if fetched.tzinfo is None or not us_session_available(prior_us_session(day)) < fetched <= datetime.now(timezone.utc):
            return None
        return values, OverseasSources(sources, payload["fetched_at"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None


def cached_cboe_term(day, now):
    """Reuse only official closes or DBP's verified single-session VIX bridge."""
    from ..store import default_runtime

    path = default_runtime() / "cache" / f"overseas-{day}.json"
    cached = _read_overseas_cache(day, path=path)
    if cached is None:
        return None
    values, sources = cached
    expected = prior_us_session(day)
    fetched = datetime.fromisoformat(sources.fetched_at)
    close = _cboe_close(expected)
    if not close < fetched <= now or fetched.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat() != day:
        return None
    codes = ("VIX", "VIX3M")
    if sources.get("VIX3M") != "CBOE" or sources.get("VIX") not in ("CBOE", "CBOE + CNBC"):
        return None
    if sources["VIX"] == "CBOE + CNBC" and prior_us_session(expected) not in values["VIX"]:
        return None
    return {s: positive(values[s][expected]) for s in codes}, sources["VIX"]


def _write_overseas_cache(day, values, sources):
    path = _overseas_cache_path(day)
    if path is None:
        return
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=path.parent, delete=False) as fp:
            tmp = Path(fp.name)
            json.dump({
                "day": day, "values": values, "sources": sources,
                "fetched_at": getattr(sources, "fetched_at", None) or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }, fp, ensure_ascii=False, allow_nan=False)
        os.replace(tmp, path)
    except OSError:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    try:
        for old in sorted(path.parent.glob("overseas-*.json"))[:-CACHE_FILES]:
            if old != path:
                old.unlink(missing_ok=True)
    except OSError:
        pass


def _overseas_read(day, symbol, read, *args):
    with time_budget(40), quote_evidence.request(symbol, day, prior_us_session(day), "overseas"):
        return read(*args)


def overseas(day, *, anchors=None, history=None):
    expected = prior_us_session(day)
    if datetime.now(timezone.utc) <= us_session_available(expected):
        raise ValueError("海外收盘尚不可用 " + expected)
    cached = _read_overseas_cache(day, anchors)
    if cached is not None:
        return cached
    jobs = {s: (cboe, s, expected, (anchors or {}).get(s)) for s in ("VIX", "VIX3M", "VIX9D", "VXN")}
    jobs.update({s: (etf, s, expected, (history or {}).get(s)) for s in ("QQQ", "SPY")})
    jobs.update({s: (currency, s, day) for s in FX_LAGS})
    results = parallel({s: (_overseas_read, day, s, *args) for s, args in jobs.items()})
    values = {s: {d: v for d, v in x.items() if d < day} for s, (x, _) in results.items()}
    sources = OverseasSources({s: y for s, (_, y) in results.items()})
    validate_overseas(day, values, anchors)
    fx_provenance(day, values, sources)
    values = _trim_values(values)
    _write_overseas_cache(day, values, sources)
    return values, sources


def domestic(required_days=()):
    required_days = tuple(required_days)
    token = _SINA_BATCH.set({})
    try:
        rows = parallel({(s, kind): (tencent, s, kind, required_days) for s in POOL for kind in ("", "qfq")})
    finally:
        _SINA_BATCH.reset(token)
    if required_days:
        day = max(required_days)
        # Tencent sometimes rounds only the latest qfq quote to two decimals.
        # Verify the exact anchor against independent corporate action factors.
        # live.extend still enforces the ledger's original adjustment tolerance.
        def verify_anchor(s):
            raw, adjusted = rows[s, ""], rows[s, "qfq"]
            close, high, qty = raw[day]
            reported = Decimal(str(adjusted[day][0]))
            exact = Decimal(str(close))
            if (getattr(adjusted, "source", None) != "tencent" or day != max(adjusted)
                    or day != max(raw) or reported == exact or reported != reported.quantize(Decimal(".01"))
                    or abs(reported - exact) > Decimal(".005")):
                return adjusted
            price, top = _adjust_bar(day, close, high, _sina_factors(s))
            if price != close:
                raise ValueError(f"{s} 最新复权锚点未通过独立因子核验")
            return MarketRows({**adjusted, day: (price, top, qty)}, source="tencent+sina_qfq")
        for s, adjusted in parallel({s: (verify_anchor, s) for s in POOL}).items():
            rows[s, "qfq"] = adjusted
    return rows


SESSION_MINUTES = tuple(
    f"{m // 60:02d}{m % 60:02d}" for m in (*range(571, 691), *range(781, 901))
)


def _minute_shares(volume, unit=1):
    shares = Decimal(str(volume)) * unit
    if not shares.is_finite() or shares < 0 or shares != shares.to_integral_value():
        raise ValueError("分时成交量无效")
    return int(shares)


class ShortPrefix(ValueError):
    """Only an unpublished tail may be retried as a short prefix."""


def require_minutes(data, stamp, *, halt=None):
    if stamp not in SESSION_MINUTES:
        raise ValueError(f"无效分时截止时间 {stamp}")
    auction, volume = data.get("0930", (None, 0))
    last = positive(auction) if _minute_shares(volume) else None
    if halt:
        from .halts import verify
        verify(halt, halt["symbol"], halt["day"])
        if last is not None:
            raise ValueError("停牌公告与竞价成交冲突")
        # No prices are synthesized. Only accept a complete prefix of observed
        # zero-volume marks at the exact previous close through the resumption.
        last = positive(halt["previous_close"])
        if auction is not None and positive(auction) != last:
            raise ValueError("停牌期间竞价价格与前收不符")
    for key in SESSION_MINUTES:
        if key not in data:
            missing = ShortPrefix if key == stamp and not any(k > stamp for k in data) else ValueError
            raise missing(f"缺少 {key} 分时行情，截止 {stamp}")
        price, volume = data[key]
        price = positive(price)
        shares = _minute_shares(volume)
        # K-lines use the minute END. The first 10:30–10:31 trades
        # belong to 10:31, just as 09:30–09:31 trades belong to 09:31.
        if halt and key <= halt["resume"] and shares:
            raise ValueError(f"{key} 停牌公告与分钟成交冲突")
        if not shares and price != last:
            raise ValueError(f"{key} 零量异价或无前序成交")
        last = price
        if key == stamp:
            break


class MarketRows(dict):
    """Provider reported by the winning adapter, independent of source order."""

    def __init__(self, rows, *, source):
        super().__init__(rows)
        self.source = source


class MinuteTape(MarketRows):
    """Keep the provider's auction separate from the continuous session."""

    def __init__(self, rows, *, source, auction=None):
        super().__init__(rows, source=source)
        self.auction = auction


def _valid_minutes(source, data, cutoff, *, halt=None):
    if not isinstance(data, dict) or not data:
        raise RuntimeError(f"{source} 分时行情为空")
    out = {}
    for raw_stamp, row in data.items():
        stamp = str(raw_stamp)
        if len(stamp) != 4 or not stamp.isdigit() or stamp in out:
            raise RuntimeError(f"{source} 分时时间格式异常")
        if cutoff and stamp > cutoff:
            continue
        price, volume = row
        out[stamp] = (positive(price), _minute_shares(volume))
    require_minutes(out, cutoff or max(out), halt=halt)
    return MinuteTape(out, source=source.lower())


def _tdx_minutes(symbol, day, cutoff=None, *, halt=None):
    if symbol.startswith("us"):
        raise RuntimeError("TDX 不支持美股代码")
    module = _tdx_module()
    if halt:
        return module.minutes(symbol, day, cutoff=cutoff, halt=halt)
    if cutoff and accepts_keyword(module.minutes, "cutoff"):
        return module.minutes(symbol, day, cutoff=cutoff)
    return module.minutes(symbol, day)


def _sina_minutes_source(symbol, day):
    try:
        return sina_minutes(symbol, day)
    except Exception as error:
        raise RuntimeError(f"新浪失败 {_describe('https://quotes.sina.cn', error)}") from error


def _tencent_minutes(symbol, day, cutoff=None, *, halt=None):
    name = code(symbol)
    urls = [
        f"{base}/appstock/app/minute/query?code={name}"
        for base in TENCENT_BASES
    ]

    def parse(raw):
        x = json.loads(raw)["data"][name]["data"]
        if x["date"] != day.replace("-", ""):
            raise ValueError("非当日分时行情")
        bars = {}
        previous = 0
        last_stamp = ""
        for line in x["data"]:
            stamp, px, total, *_ = line.split()
            if stamp > "1500":
                break
            shares = _minute_shares(total, unit=100)
            if shares < previous or stamp <= last_stamp:
                raise ValueError("分时成交量异常")
            bars[stamp] = (positive(px), shares - previous)
            previous, last_stamp = shares, stamp
        # One Tencent endpoint may lag the others at the minute boundary.
        # Try the next complete response before changing providers.
        if cutoff:
            require_minutes(bars, cutoff, halt=halt)
        return bars

    with time_budget(TIMEOUT):
        return read_first(urls, parse)


def minutes(symbol, day, cutoff=None, *, preferred=None, halt=None, only=None):
    """Intraday source entry point using the configured fallback/load-balancing chain."""
    if halt:
        from .halts import verify
        verify(halt, symbol, day)
    # Minute preference only reorders enabled providers. It cannot reactivate a
    # disabled provider or change the order for daily bars and adjustments.
    enabled = source_order()
    priority = [item.strip() for item in os.getenv(MINUTE_ORDER_ENV, "").lower().split(",")]
    order = list(dict.fromkeys(name for name in (*priority, *enabled) if name in enabled))
    # Sina can lack 14:58/14:59. For a TDX outage prefer a full-session
    # fallback before committing the first evidence for this symbol.
    if cutoff and order[0] == "tdx" and "sina" in order:
        order.remove("sina")
        order.append("sina")
    if preferred in order:
        order.remove(preferred)
        order.insert(0, preferred)
    if only:
        if only not in enabled:
            raise ValueError("未启用独立分钟源 " + only)
        order = [only]
    with quote_evidence.request(symbol, day, cutoff):
        return _with_fallback(
            {
                "tencent": lambda: _tencent_minutes(symbol, day, cutoff, halt=halt),
                "sina": lambda: _sina_minutes_source(symbol, day),
                "tdx": lambda: _tdx_minutes(symbol, day, cutoff, **({"halt": halt} if halt else {})),
            },
            f"{symbol} {day} 分时 {cutoff or 'latest'}",
            lambda source, rows: _valid_minutes(source, rows, cutoff, halt=halt),
            order=order,
        )
