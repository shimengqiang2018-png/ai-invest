"""Store prices by session and phase, never use an old mark as a new quote."""

import json
import inspect
from .strategy import feeds
from .strategy.factors import POOL
from .strategy.reference import reference_prices


def prices_for(day, store=None):
    if store:
        for phase in ("close", "followup", "open", "preopen"):
            row = store.snapshot_get(f"paper:{day}:{phase}")
            if row:
                return json.loads(row["payload_json"])["prices"], row["fetched_at"]
    ref = reference_prices()
    if ref["date"] == day:
        return dict(ref["prices"]), day + "T15:00:00+08:00"
    raise RuntimeError("该日暂无已核验的纸面价格")


def _accepts_cutoff(function):
    target = getattr(function, "side_effect", None) or function
    try:
        parameters = inspect.signature(target).parameters.values()
    except (TypeError, ValueError):
        return True
    return "cutoff" in {p.name for p in parameters} or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters
    )


def _minutes(symbol, day, stamp):
    if _accepts_cutoff(feeds.minutes):
        return feeds.minutes(symbol, day, stamp)
    return feeds.minutes(symbol, day)


def minute_tapes(day, symbols, stamp):
    tapes = feeds.parallel({s: (_minutes, s, day, stamp) for s in symbols})
    required = {k for k in feeds.SESSION_MINUTES if k <= stamp}
    for s, tape in tapes.items():
        if stamp not in tape or required - set(tape):
            raise ValueError(f"{s} 缺少 {stamp} 分时行情")
        tapes[s] = {k: v for k, v in tape.items() if k in required}
    return tapes


def closing(day):
    series = feeds.parallel({s: (feeds.tencent, s, "", (day,)) for s in POOL})
    if any(day not in v or v[day][2] <= 0 for v in series.values()):
        raise ValueError("缺少当日收盘行情")
    return {s: v[day][0] for s, v in series.items()}


def opening_prints(day, symbols):
    """Only use a time-stamped positive auction print recorded before continuous trading."""
    if not symbols:
        return {}
    import urllib.request

    url = "https://qt.gtimg.cn/q=" + ",".join(feeds.code(s) for s in symbols)
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=6
    ) as response:
        payload = response.read().decode("gbk", "replace")
    result = {}
    for line in payload.split(";"):
        if '"' not in line:
            continue
        fields = line.split('"')[1].split("~")
        if len(fields) < 31 or fields[2] not in symbols:
            continue
        at = fields[30]
        if len(at) != 14 or at[:8] != day.replace("-", "") or not "0925" <= at[8:12] < "0930":
            continue
        price = float(fields[3] or 0)
        if price > 0 and price == float(fields[5] or 0) and int(fields[6] or 0) > 0:
            result[fields[2]] = (price, int(fields[6]) * 100)
    return result
