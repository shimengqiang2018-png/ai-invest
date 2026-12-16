"""Unadjusted execution data and as-of overseas series. No broker connections."""

import contextvars
import csv
import http.client
import io
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .factors import POOL

TIMEOUT = 8
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (0.3, 0.8)
MAX_WORKERS = 4
TRANSIENT_ERRORS = (OSError, http.client.HTTPException)
_SINGLE_ATTEMPT = contextvars.ContextVar("dbp_feed_single_attempt", default=False)

TENCENT_BASES = (
    "https://web.ifzq.gtimg.cn",
    "https://ifzq.gtimg.cn",
    "https://proxy.finance.qq.com/ifzqgtimg",
)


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
    return BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]


def _fetch_once(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=TIMEOUT) as response:
        return response.read().decode("utf-8-sig")


def fetch(url):
    if _SINGLE_ATTEMPT.get():
        return _fetch_once(url)
    errors = []
    for attempt in range(MAX_ATTEMPTS):
        try:
            return _fetch_once(url)
        except TRANSIENT_ERRORS as error:
            errors.append(_describe(url, error))
            if attempt + 1 < MAX_ATTEMPTS:
                time.sleep(_delay(attempt))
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
    for attempt in range(MAX_ATTEMPTS):
        url = urls[attempt % len(urls)]
        try:
            value = parse(_fetch_single(url))
            if value:
                return value
            errors.append(f"{_host(url)} empty")
        except TRANSIENT_ERRORS as error:
            errors.append(_describe(url, error))
            if attempt + 1 < MAX_ATTEMPTS:
                time.sleep(_delay(attempt))
        except (ValueError, KeyError, IndexError, TypeError, RuntimeError) as error:
            errors.append(_describe(url, error))
    hosts = " ".join(dict.fromkeys(_host(url) for url in urls))
    raise RuntimeError(f"行情缺失 {hosts} ({'; '.join(errors)})")


def positive(x):
    x = float(x)
    if not math.isfinite(x) or x <= 0:
        raise ValueError("价格或成交量无效")
    return x


def code(s):
    return ("sh" if s.startswith("5") else "sz") + s


def parallel(tasks):
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {s: pool.submit(func, *args) for s, (func, *args) in tasks.items()}
        return {s: f.result() for s, f in futures.items()}


def tencent(s, adj="qfq"):
    us = s.startswith("us")
    name = s if us else code(s)
    method = "usfqkline" if us else "fqkline"
    urls = [
        f"{base}/appstock/app/{method}/get?param={name},day,,,200,{adj}"
        for base in TENCENT_BASES
    ]

    def parse(raw):
        node = json.loads(raw)["data"][name]
        rows = node.get(adj + "day") or node["day"]
        if len(rows) < 21:
            return None
        return {
            r[0]: (positive(r[2]), positive(r[3]), float(r[5]) * 100)
            for r in rows
            if r[2] and float(r[2]) > 0
        }

    return read_first(urls, parse)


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


def etf(s):
    try:
        return yahoo(s), "Yahoo"
    except RuntimeError:
        ticker = {"QQQ": "usQQQ.OQ", "SPY": "usSPY.AM"}[s]
        return {d: r[0] for d, r in tencent(ticker).items()}, "Tencent"


def ecb(s):
    url = f"https://data-api.ecb.europa.eu/service/data/EXR/D.{s}.EUR.SP00.A?format=csvdata&lastNObservations=180"
    return {
        r["TIME_PERIOD"]: positive(r["OBS_VALUE"])
        for r in csv.DictReader(io.StringIO(fetch(url)))
        if r["OBS_VALUE"]
    }


def currency(s):
    try:
        if s == "DEXUSEU":
            raw = fetch("https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXUSEU")
            seq = {
                r["observation_date"]: positive(r[s])
                for r in csv.DictReader(io.StringIO(raw))
                if r[s] not in ("", ".")
            }
            if len(seq) >= 21:
                return seq, "FRED"
        else:
            return yahoo(s), "Yahoo"
    except (RuntimeError, ValueError, OSError, KeyError):
        pass
    usd = ecb("USD")
    if s == "DEXUSEU":
        return usd, "ECB"
    cny = ecb("CNY")
    return {d: cny[d] / usd[d] for d in cny.keys() & usd.keys()}, "ECB cross"


def vix_close(rows, expected):
    """Bridge only one missing Cboe close, with a timestamp and a verified prior close."""
    if not rows or max(rows) != prior_weekday(expected):
        raise ValueError("VIX 缺少可校验的前收")
    html = fetch("https://www.cnbc.com/quotes/.VIX")
    _, sep, data = html.partition('"quote":{"data":[')
    if not sep:
        raise ValueError("缺少 VIX 收盘记录")
    q, _ = json.JSONDecoder().raw_decode(data)
    stamp = datetime.fromisoformat(q["last_time"])
    if stamp.tzinfo is None:
        raise ValueError("缺少 VIX 时区")
    at = stamp.astimezone(ZoneInfo("America/New_York"))
    if (
        q["symbol"] != ".VIX"
        or q["type"] != "INDEX"
        or q["code"] != 0
        or at.date().isoformat() != expected
        or at.strftime("%H%M") != "1615"
        or abs(positive(q["previous_day_closing"]) - rows[max(rows)]) > 0.00001
        or abs(positive(q["last"]) - rows[max(rows)] - float(q["change"])) > 0.00001
    ):
        raise ValueError("VIX 收盘日期或价格核验失败")
    return positive(q["last"])


def cboe(s, expected):
    url = f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{s}_History.csv"
    try:
        raw = fetch(url)
        rows = {
            datetime.strptime(r["DATE"], "%m/%d/%Y").date().isoformat(): positive(r["CLOSE"])
            for r in csv.DictReader(io.StringIO(raw))
            if r["CLOSE"]
        }
        if expected in rows:
            return rows, "CBOE"
        if s == "VIX":
            rows[expected] = vix_close(rows, expected)
            return rows, "CBOE + CNBC"
    except (ValueError, KeyError, OSError, TypeError, RuntimeError):
        pass
    return yahoo("^" + s), "Yahoo"


def prior_weekday(day):
    d = date.fromisoformat(day) - timedelta(days=1)
    while d.weekday() > 4:
        d -= timedelta(days=1)
    return d.isoformat()


def overseas(day):
    expected = prior_weekday(day)
    jobs = {s: (cboe, s, expected) for s in ("VIX", "VIX3M", "VIX9D", "VXN")}
    jobs.update({s: (etf, s) for s in ("QQQ", "SPY")})
    jobs.update({s: (currency, s) for s in ("CNY=X", "DEXUSEU")})
    results = parallel(jobs)
    for s, (values, source) in results.items():
        if s != "DEXUSEU" and expected not in values:
            raise ValueError(f"{s} 缺少 {expected} 收盘数据")
    return {s: {d: v for d, v in x.items() if d < day} for s, (x, _) in results.items()}, {
        s: y for s, (_, y) in results.items()
    }


def domestic():
    return parallel({(s, kind): (tencent, s, kind) for s in POOL for kind in ("", "qfq")})


def minutes(symbol, day):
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
        for line in x["data"]:
            stamp, px, total, *_ = line.split()
            if stamp > "1500":
                break
            shares = int(float(total) * 100)
            if shares < previous or stamp in bars:
                raise ValueError("分时成交量异常")
            bars[stamp] = (positive(px), shares - previous)
            previous = shares
        return bars

    return read_first(urls, parse)
