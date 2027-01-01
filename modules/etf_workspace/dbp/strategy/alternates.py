"""Restricted extensions of a verified overseas series. Never extrapolate a close."""
from datetime import date, datetime, timezone
import json
import math

from . import feeds


def sina_etf(symbol, expected, history):
    """Only extend a frozen ETF series inside one unchanged adjustment interval."""
    if symbol not in ("QQQ", "SPY") or not history or not expected:
        raise ValueError("新浪美股缺少历史锚点")
    anchor = max(history)
    if anchor > expected or feeds.us_session_available(expected) > datetime.now(timezone.utc):
        raise ValueError("美股未收盘或锚点越界")
    raw = feeds._fetch_single(
        f"https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20{symbol}=/US_MinKService.getDailyK?symbol={symbol}"
    )
    _, sep, body = raw.partition(f"var {symbol}=(")
    if not sep or not body.rstrip().endswith(");"):
        raise ValueError("新浪美股日线标识错误")
    rows = json.loads(body.rstrip()[:-2])
    if not isinstance(rows, list) or len(rows) < 21:
        raise ValueError("新浪美股日线不足")
    prices = {}
    for row in rows[-200:]:
        day = date.fromisoformat(row["d"]).isoformat()
        if day in prices or day > expected or not feeds.us_trading_day(day):
            raise ValueError("新浪美股日期重复、未来或非交易日")
        close = feeds.positive(row["c"])
        if not feeds.positive(row["l"]) <= close <= feeds.positive(row["h"]) or not feeds._minute_shares(row["v"]):
            raise ValueError("新浪美股收盘或成交量异常")
        prices[day] = close
    if max(prices) != expected or not feeds._us_continuous(prices):
        raise ValueError("新浪美股缺少收盘或断档")
    feeds.quote_evidence.finish(retain=True)

    raw = feeds._fetch_single(f"https://finance.sina.com.cn/us_stock/company/reinstatement/{symbol}_qfq.js")
    if not raw.startswith(f"var {symbol}_qfq="):
        raise ValueError("新浪美股复权标识错误")
    data, _ = json.JSONDecoder().raw_decode(raw.split("=", 1)[1].lstrip())
    factors = data["data"]
    dates = [date.fromisoformat(r["d"]).isoformat() for r in factors]
    if (len(dates) < 2 or data["total"] != len(dates) or dates != sorted(set(dates), reverse=True)
            or dates[0] not in prices or feeds.positive(factors[0]["f"]) != 1 or float(factors[0]["c"]) != 0):
        raise ValueError("新浪美股复权区间异常")
    # The vendor's historical cash adjustments differ from Tencent's ratio.
    # No pre-action observations may enter merge, even to fill old gaps.
    overlap = sorted(history)[-3:]
    if (len(overlap) != 3 or overlap[0] < dates[0] or not feeds._us_continuous(overlap)
            or (date.fromisoformat(expected) - date.fromisoformat(dates[0])).days > 90):
        raise ValueError("新浪美股跨除权或因子过期")
    scale = feeds.positive(history[anchor]) / prices[anchor]
    if not .97 <= scale <= 1.03 or any(
            not math.isclose(prices[d] * scale, feeds.positive(history[d]), rel_tol=0, abs_tol=1e-7)
            for d in overlap):
        raise ValueError("新浪美股与历史锚点不一致")
    return {d: v for d, v in prices.items() if d >= anchor}


TENORS = {"VIX9D": 9, "VIX": 30, "VIX3M": 93}
VIXTERM = "https://www.vixterm.com/"


def term_close(symbol, expected, previous, raw):
    """Verify the public spot panel, never its futures, history or stale snapshots."""
    marker = '<script type="application/json" id="initial">'
    if raw.count(marker) != 1 or symbol not in TENORS:
        raise ValueError("VIXTerm 快照或指数错误")
    snapshot = json.loads(raw.split(marker)[1].split("</script>", 1)[0])
    block = snapshot["indices"]
    if (snapshot["mode"] != "live" or block["ok"] is not True or block["stale"] is not False
            or block["source"] != "Yahoo Finance" or block["error"] is not None or block["fallbacks"] != []):
        raise ValueError("VIXTerm 指数来源或状态异常")
    quote, = [r for r in block["items"] if r["symbol"] == symbol]
    close = feeds._cboe_close(expected)
    stamp = datetime.fromisoformat(quote["as_of"])
    fetched = datetime.fromisoformat(block["fetched_at"])
    price = feeds.positive(quote["price"])
    if (quote["tenor_days"] != TENORS[symbol] or quote["stale"] is not False or quote["lagging"] is not False
            or stamp.tzinfo is None or fetched.tzinfo is None or not stamp <= fetched <= datetime.now(timezone.utc)
            or stamp.replace(second=0, microsecond=0) != close
            or feeds.positive(quote["prev_close"]) != feeds.positive(previous)
            or not math.isclose(price - previous, float(quote["change"]), rel_tol=0, abs_tol=.00001)):
        raise ValueError("VIXTerm 收盘时刻、前收或涨跌冲突")
    return price
