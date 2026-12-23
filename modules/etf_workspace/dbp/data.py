"""Store prices by session and phase, never use an old mark as a new quote."""

import json
import struct
from datetime import datetime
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


def _minutes(symbol, day, stamp, preferred):
    options = {}
    if feeds.accepts_keyword(feeds.minutes, "cutoff"):
        options["cutoff"] = stamp
    if preferred and feeds.accepts_keyword(feeds.minutes, "preferred"):
        options["preferred"] = preferred
    return feeds.minutes(symbol, day, **options)


def minute_tapes(day, symbols, stamp, *, prior=None):
    if not symbols:
        return {}
    sources = {}
    for phase in ("open", "followup"):
        window = (prior or {}).get(phase) or {}
        for symbol, original in window.get("evidence", {}).items():
            sources.setdefault(symbol, original.get("source"))
    with feeds.time_budget(45):
        tapes = feeds.parallel({s: (_minutes, s, day, stamp, sources.get(s)) for s in sorted(symbols)})
    required = {k for k in feeds.SESSION_MINUTES if k <= stamp}
    for s, tape in tapes.items():
        try:
            feeds.require_minutes(tape, stamp)
        except ValueError as error:
            raise ValueError(f"{s} {error}") from error
        # Keep the Tencent auction as evidence, never as a second NAV mark.
        source = getattr(tape, "source", None)
        tapes[s] = feeds.MinuteTape(
            {k: v for k, v in tape.items() if k in required}, source=source,
            auction=tape.get("0930") if source == "tencent" else None,
        )
    return tapes


def auction_equivalent(day, symbol, auction, original, tape):
    """Check a sole 09:31 difference in the TDX wire format, without editing either tape."""
    previous = original.get("source")
    if {previous, getattr(tape, "source", None)} != {"tdx", "tencent"} or "0931" not in tape:
        return False
    observed = auction.get("prints", {}).get(symbol)
    stamp = auction.get("timestamps", {}).get(symbol)
    if not observed or not stamp or auction.get("source") != "tencent":
        return False
    try:
        at = datetime.strptime(stamp, "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return False
    if len(stamp) != 14 or at.date().isoformat() != day or at.hour != 9 or not 25 <= at.minute < 30:
        return False
    if previous == "tdx":
        tdx, qq = original["bars"]["0931"], tape["0931"]
        anchor = getattr(tape, "auction", None)
    else:
        tdx, qq = tape["0931"], original["bars"]["0931"]
        anchor = original.get("auction")
    if not anchor or tuple(anchor) != tuple(observed) or observed[1] <= 0 or tdx[0] != qq[0]:
        return False
    # Timestamped TDX K-lines include the auction and encode shares as float32.
    # Convert in that direction only. No tolerance applies to any later minute.
    combined = qq[1] + observed[1]
    return tdx[1] == struct.unpack("<f", struct.pack("<f", combined))[0]


def closing(day):
    series = feeds.parallel({s: (feeds.tencent, s, "", (day,)) for s in POOL})
    if any(day not in v or v[day][2] <= 0 for v in series.values()):
        raise ValueError("缺少当日收盘行情")
    return feeds.MarketRows(
        {s: v[day][0] for s, v in series.items()},
        source={s: getattr(v, "source", None) for s, v in series.items()},
    )


class AuctionPrints(dict):
    def __init__(self):
        super().__init__()
        self.timestamps = {}


def opening_prints(day, symbols):
    """Only use a time-stamped positive auction print recorded before continuous trading."""
    if not symbols:
        return {}
    import urllib.request

    url = "https://qt.gtimg.cn/q=" + ",".join(feeds.code(s) for s in symbols)
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=feeds.remaining(6)
    ) as response:
        payload = response.read().decode("gbk", "replace")
    result = AuctionPrints()
    for line in payload.split(";"):
        if '"' not in line:
            continue
        fields = line.split('"')[1].split("~")
        if len(fields) < 31 or fields[2] not in symbols:
            continue
        at = fields[30]
        if len(at) != 14 or not at.isascii() or not at.isdigit():
            continue
        try:
            stamp = datetime.strptime(at, "%Y%m%d%H%M%S")
            price = feeds.positive(fields[3])
            volume = int(fields[6])
            opening = feeds.positive(fields[5])
        except ValueError:
            continue
        if stamp.date().isoformat() != day or not "0925" <= at[8:12] < "0930":
            continue
        if price == opening and volume > 0:
            result[fields[2]] = (price, volume * 100)
            result.timestamps[fields[2]] = at
    return result
