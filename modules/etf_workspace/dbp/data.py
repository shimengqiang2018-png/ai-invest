"""Store prices by session and phase, never use an old mark as a new quote."""

import json
import struct
from datetime import datetime
from tools.service_logging import exception_text
from .strategy import feeds, quote_evidence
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


def tracked(plan):
    return set(plan["opening"]) | {s for s, qty in plan.get("wanted", {}).items() if qty}


def auction_symbols(start, *, required_only=False):
    plan = start["plan"]
    # Only holdings and submitted limits need a print for auction sample credit.
    # New continuous targets also need evidence to compare providers later.
    symbols = set(plan["opening"]) if required_only else tracked(plan)
    return (symbols | {o["symbol"] for o in start.get("orders", [])}) - set(plan.get("halts", {}))


def _minutes(symbol, day, stamp, preferred, halt):
    options = {}
    if feeds.accepts_keyword(feeds.minutes, "cutoff"):
        options["cutoff"] = stamp
    if preferred and feeds.accepts_keyword(feeds.minutes, "preferred"):
        options["preferred"] = preferred
    if halt:
        options["halt"] = halt
    return feeds.minutes(symbol, day, **options)


def minute_tapes(day, symbols, stamp, *, prior=None, halts=None, optional=(), excluded=None):
    if not symbols:
        return {}
    sources = {}
    for phase in ("open", "followup"):
        window = (prior or {}).get(phase) or {}
        for symbol, original in window.get("evidence", {}).items():
            # A fallback that only observed a verified suspension has not
            # priced a trade. Resume normal provider priority at reopening.
            halt = (halts or {}).get(symbol)
            bars = original.get("bars")
            if (halt and stamp > halt["resume"] and bars and max(bars) <= halt["resume"]
                    and all(volume == 0 for _, volume in bars.values())):
                continue
            # Once a fallback passes the longer window, keep it for the next
            # request. A rejected observation must never pin a new provider.
            if original.get("source") and not window.get("revised"):
                sources[symbol] = original["source"]
    required = {k for k in feeds.SESSION_MINUTES if k <= stamp}

    def fetch(s):
        halt = (halts or {}).get(s)
        try:
            tape = _minutes(s, day, stamp, sources.get(s), halt)
            feeds.require_minutes(tape, stamp, halt=halt)
        except (ValueError, RuntimeError, OSError) as error:
            if s in optional and excluded is not None:
                return error
            if isinstance(error, ValueError):
                raise ValueError(f"{s} {error}") from error
            raise
        # Keep the Tencent auction as evidence, never as a second NAV mark.
        source = getattr(tape, "source", None)
        return feeds.MinuteTape(
            {k: v for k, v in tape.items() if k in required}, source=source,
            auction=tape.get("0930") if source == "tencent" else None,
        )

    with feeds.time_budget(45):
        tapes = feeds.parallel({s: (fetch, s) for s in sorted(symbols)},
                               optional=optional if excluded is not None else ())
    for s, result in list(tapes.items()):
        if isinstance(result, Exception):
            excluded[s] = exception_text(result, 180)
            del tapes[s]
    return tapes


def auction_equivalent(day, symbol, auction, original, tape):
    """Check the 09:31 difference in the TDX wire format, without editing either tape."""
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


def reopening_equivalent(original, tape):
    """One lot assigned to opposite sides of the first post-halt minute boundary."""
    old = original["bars"]
    for stamp in ("1031", "1032"):
        if stamp not in tape or stamp not in old:
            return False
        price, qty = old[stamp]
        new_price, new_qty = tape[stamp]
        if price != new_price or min(qty, new_qty) <= 0 or qty % 100 or new_qty % 100:
            return False
    delta = old["1031"][1] - tape["1031"][1]
    return abs(delta) == 100 and tape["1032"][1] - old["1032"][1] == delta


def closing(day, symbols=None):
    required = POOL if symbols is None else sorted(symbols)
    series = feeds.parallel({s: (feeds.tencent, s, "", (day,)) for s in required})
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
    with quote_evidence.request(sorted(symbols), day, "0929", "auction"):
        quote_evidence.station("tencent", "qt.gtimg.cn")
        if feeds.deadlines.active():
            result = feeds.parallel({"prints": (feeds.read_transient, _opening_prints, day, symbols)})["prints"]
        else:
            result = _opening_prints(day, symbols)
        missing = set(symbols) - result.keys()
        if missing:
            quote_evidence.finish(ValueError("缺少竞价 " + ",".join(sorted(missing))))
        return result


def _opening_prints(day, symbols):
    import urllib.request

    url = "https://qt.gtimg.cn/q=" + ",".join(feeds.code(s) for s in symbols)
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=feeds.remaining(6)
    ) as response:
        raw = response.read()
        quote_evidence.body(raw)
        payload = raw.decode("gbk", "replace")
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
            if fields[2] in result and result[fields[2]] != (price, volume * 100):
                raise ValueError(f"{fields[2]} 同一响应内竞价成交冲突")
            result[fields[2]] = (price, volume * 100)
            result.timestamps[fields[2]] = at
    return result


def merge_prints(day, existing, result, *, concurrent):
    """Keep the first valid observation. Never combine a new price with an old timestamp."""
    old = existing["prints"]
    incoming = result["prints"]
    conflicts = [s for s in old.keys() & incoming.keys() if tuple(old[s]) != tuple(incoming[s])]
    if conflicts:
        return sorted(conflicts)
    missing = incoming.keys() - old.keys()
    if concurrent:
        for s in missing:
            stamp = result["timestamps"].get(s, "")
            at = datetime.strptime(stamp, "%Y%m%d%H%M%S")
            price, volume = incoming[s]
            if (len(stamp) != 14 or at.date().isoformat() != day or not "0925" <= stamp[8:12] < "0930"
                    or not feeds.positive(price) or type(volume) is not int or volume <= 0):
                raise ValueError("并发竞价凭证无效 " + s)
    result["prints"] = {**incoming, **old}
    result["timestamps"] = {**{s: t for s, t in result["timestamps"].items() if s in missing},
                            **existing.get("timestamps", {})}
    result["attempts"] = int(existing.get("attempts", 0)) + 1
    result["asof"] = max(existing["asof"], result["asof"])
    return []


def compare_prefix(original, tape):
    """Describe a change before any existing equivalence rules are applied."""
    from .minute_review import digest

    source = getattr(tape, "source", None)
    anchor = getattr(tape, "auction", None)
    changed = sorted(t for t, v in original["bars"].items() if t not in tape or tuple(tape[t]) != tuple(v))
    if (source == original.get("source") == "tencent" and original.get("auction")
            and tuple(original["auction"]) != tuple(anchor or ())):
        changed.insert(0, "0930")
    current = dict(source=source, bars={t: tape[t] for t in original["bars"] if t in tape})
    if anchor is not None:
        current["auction"] = anchor
    old_digest = digest(original)
    intact = original.get("sha256") == old_digest
    return dict(minutes=changed, first=changed[0] if changed else None, source=source,
                old_source=original.get("source"), old_sha256=old_digest, sha256=digest(current),
                same_values=bool(intact and source in feeds.VALID_SOURCES
                                 and original.get("source") in feeds.VALID_SOURCES
                                 and source != original["source"] and not changed
                                 and tuple(original.get("auction") or ()) == tuple(anchor or ())))
