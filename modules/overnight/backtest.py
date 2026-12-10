"""Chronological A/B/C replay for the 14:50 overnight selection strategy.

This module is a *simulation* engine.  It never produces or claims actual
trades.  All orders are model fills derived from the SQLite contract in
``modules/overnight/data.py`` and read with plain :mod:`sqlite3`.

Contract (read-only, adapter may add extra columns -- every SELECT below names
its columns explicitly):

* ``daily(day, code, close, volume[shares], amount[yuan])``
* ``universe(day, code, name, industry, eligible, prev_close, upper_limit,
  lower_limit, float_shares)``
* ``minute(day, code, time 'HH:MM' end label, open, high, low, close,
  volume[shares], amount[yuan])``
* ``sessions(day, daily_complete, minute_complete, universe_complete)``

Point-in-time rule: a candidate for day ``D`` may only be validated against
``universe(day=D, ...)`` and minute bars of ``D``.  Rows from any other day are
never used as a fallback for eligibility, float shares, industry or limits.
Missing PIT data is recorded as an explicit coverage gap and the candidate is
skipped.

Exact public API::

    backtest(conn, start, end, split, capital=100000, variant='C')
    report(conn, start, end, split, capital=100000)

``split`` is the first out-of-sample day: train = ``[start, split)``,
OOS = ``[split, end]``.  The configuration is frozen (identical constants for
both windows and all three variants); ``split`` only partitions the reported
metrics, it never changes order timing.  The equity curve is continuous across
the split so a position opened in train and closed in OOS stays chronological.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]


import hashlib
import json
from decimal import Decimal as D, ROUND_FLOOR, ROUND_HALF_UP

# Frozen configuration.  Train, OOS and variants A/B/C all use these values.
CAPITAL = D("100000")
CENT = D("0.01")
LOT = 100
VARIANTS = ("A", "B", "C")

SIGNAL_TIME = "14:50"
BUY_WINDOW = ("14:51", "14:52", "14:53", "14:54", "14:55")
EXIT_TIME = "09:35"                    # first exit *confirmation* bar (completed)
EXIT_CONFIRM_END = "14:56"             # last confirmation bar; fill is its next trading minute

SINGLE_ALLOCATION = D("0.05")
TOTAL_ALLOCATION = D("0.10")
COMMISSION_RATE = D("0.00025")
MIN_COMMISSION = D("5.00")
TRANSFER_RATE = D("0.00001")          # both sides, on turnover
STAMP_OLD_RATE = D("0.001")           # sell side, before 2023-08-28
STAMP_NEW_RATE = D("0.0005")          # sell side, from 2023-08-28 (inclusive)
STAMP_CHANGE_DAY = "2023-08-28"
SLIPPAGE = D("0.001")                 # adverse on entry and exit
EXIT_PARTICIPATION = D("0.10")        # max share of the completed confirmation bar volume sold

API = {
    "backtest": "backtest(conn, start, end, split, capital=100000, variant='C')",
    "report": "report(conn, start, end, split, capital=100000)",
}
DISCLAIMER = (
    "Historical replay / simulation only. Not actual fills, not investment "
    "advice. Signals use only data available at 14:50 of the signal day; "
    "no lookahead is applied."
)

CONFIG = {
    "signal_time": SIGNAL_TIME,
    "buy_window": list(BUY_WINDOW),
    "exit_time": EXIT_TIME,
    "lot": LOT,
    "single_allocation": str(SINGLE_ALLOCATION),
    "total_allocation": str(TOTAL_ALLOCATION),
    "commission_rate": str(COMMISSION_RATE),
    "min_commission": str(MIN_COMMISSION),
    "transfer_rate": str(TRANSFER_RATE),
    "stamp_change_day": STAMP_CHANGE_DAY,
    "stamp_rate_before": str(STAMP_OLD_RATE),
    "stamp_rate_on_or_after": str(STAMP_NEW_RATE),
    "slippage": str(SLIPPAGE),
    "exit_participation": str(EXIT_PARTICIPATION),
}


def config_fingerprint():
    """Stable hash of the frozen configuration, shared by train/OOS/variants."""
    payload = json.dumps(CONFIG, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _dec(value):
    if isinstance(value, D):
        return value
    if value is None:
        raise ValueError("missing numeric value")
    return D(str(value))


def _money(value):
    return _dec(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _f(value, places=2):
    """JSON friendly money/ratio output; keeps the engine Decimal internally."""
    if value is None:
        return None
    quantum = D(1).scaleb(-places)
    return float(_dec(value).quantize(quantum, rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# Strategy adapter (Codex implements modules/overnight/strategy.py).
# Tests can patch this module-level name with a stub scanner.
# ---------------------------------------------------------------------------
def _default_scanner(conn, day, variant):
    from modules.overnight import strategy
    return strategy.scan(conn, day, variant)


_scanner = _default_scanner


def _entry_check(conn, day, code, limit, asof, variant):
    from modules.overnight.strategy import buy_trigger

    return buy_trigger(conn, day, code, float(limit), asof, variant) is not None


# ---------------------------------------------------------------------------
# Read-only SQLite access.  Cursor-level row_factory leaves the caller's
# connection untouched; explicit SELECT lists tolerate adapter-added columns.
# ---------------------------------------------------------------------------
def _rows(conn, sql, args=()):
    cur = conn.cursor()
    try:
        cur.row_factory = None
        return cur.execute(sql, args).fetchall()
    finally:
        cur.close()


def _one(conn, sql, args=()):
    rows = _rows(conn, sql, args)
    return rows[0] if rows else None


def _sessions(conn, start, end):
    rows = _rows(
        conn,
        "SELECT day, daily_complete, minute_complete, universe_complete "
        "FROM sessions WHERE day >= ? AND day <= ? ORDER BY day ASC",
        (start, end),
    )
    return [
        {
            "day": row[0],
            "daily_complete": int(row[1] or 0),
            "minute_complete": int(row[2] or 0),
            "universe_complete": int(row[3] or 0),
        }
        for row in rows
    ]


def _universe(conn, day, code):
    row = _one(
        conn,
        "SELECT name, industry, eligible, prev_close, upper_limit, lower_limit, "
        "float_shares FROM universe WHERE day = ? AND code = ?",
        (day, code),
    )
    if row is None:
        return None
    return {
        "name": row[0],
        "industry": row[1],
        "eligible": int(row[2] or 0),
        "prev_close": row[3],
        "upper_limit": row[4],
        "lower_limit": row[5],
        "float_shares": row[6],
    }


def _minute(conn, day, code, times):
    marks = ",".join("?" for _ in times)
    rows = _rows(
        conn,
        "SELECT time, open, high, low, close, volume, amount FROM minute "
        "WHERE day = ? AND code = ? AND time IN (" + marks + ")",
        (day, code, *times),
    )
    return {
        row[0]: {
            "time": row[0],
            "open": row[1],
            "high": row[2],
            "low": row[3],
            "close": row[4],
            "volume": row[5],
            "amount": row[6],
        }
        for row in rows
    }


def _daily_close(conn, day, code):
    row = _one(
        conn,
        "SELECT close FROM daily WHERE day = ? AND code = ?",
        (day, code),
    )
    return None if row is None else row[0]


# ---------------------------------------------------------------------------
# Fees.  Commission/transfer on both sides, stamp on sells only (rate changes
# on STAMP_CHANGE_DAY).  All amounts are rounded to cents per charge.
# ---------------------------------------------------------------------------
def commission(amount):
    return _money(max(MIN_COMMISSION, _dec(amount) * COMMISSION_RATE))


def transfer_fee(amount):
    return _money(_dec(amount) * TRANSFER_RATE)


def stamp_fee(amount, day):
    rate = STAMP_OLD_RATE if day < STAMP_CHANGE_DAY else STAMP_NEW_RATE
    return _money(_dec(amount) * rate)


def buy_fees(amount):
    return commission(amount) + transfer_fee(amount)


def sell_fees(amount, day):
    return commission(amount) + transfer_fee(amount) + stamp_fee(amount, day)


# ---------------------------------------------------------------------------
# Validation and per-window metric helpers.
# ---------------------------------------------------------------------------
def _check_dates(start, end, split):
    from datetime import date

    values = {}
    for name, value in (("start", start), ("end", end), ("split", split)):
        try:
            values[name] = date.fromisoformat(value).isoformat()
        except (TypeError, ValueError):
            raise ValueError("%s must be an ISO YYYY-MM-DD day, got %r" % (name, value))
    if not (values["start"] <= values["split"] <= values["end"]):
        raise ValueError("expected start <= split <= end")
    return values["start"], values["end"], values["split"]


def _range(start, end, split):
    return {
        "start": start,
        "end": end,
        "split": split,
        "train": {"start": start, "end": _prev_day(split)},
        "oos": {"start": split, "end": end},
        "note": "train=[start,split), oos=[split,end]; split is the first OOS day",
    }


def _prev_day(day):
    from datetime import date, timedelta
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def _minute_of_day(label):
    hours, minutes = label.split(":")
    return int(hours) * 60 + int(minutes)


def _label_of_minute(value):
    hours, minutes = divmod(value, 60)
    return "%02d:%02d" % (hours, minutes)


def _build_trading_minutes():
    """Beijing continuous-auction minutes using the feed's end-label convention.

    Morning 09:31-11:30 and afternoon 13:01-15:00.  An end-labeled bar ``T`` is
    complete at wall-clock ``T``, so the next bar opens at ``T`` as well.  The
    lunch break means the successor of 11:30 is 13:01, not an 11:31 bar.
    """
    minutes = []
    for first, last in (("09:31", "11:30"), ("13:01", "15:00")):
        minutes.extend(
            _label_of_minute(value)
            for value in range(_minute_of_day(first), _minute_of_day(last) + 1)
        )
    return tuple(minutes)


TRADING_MINUTES = _build_trading_minutes()


def _next_trading_minute(label):
    """The strictly following trading minute, or None at the close."""
    value = _minute_of_day(label)
    for minute in TRADING_MINUTES:
        if _minute_of_day(minute) > value:
            return minute
    return None


def _build_exit_slots():
    """(confirmation bar, fill bar) pairs, both inside Beijing trading hours."""
    slots = []
    for confirm in TRADING_MINUTES:
        if EXIT_TIME <= confirm <= EXIT_CONFIRM_END:
            fill = _next_trading_minute(confirm)
            if fill is not None:
                slots.append((confirm, fill))
    return tuple(slots)


EXIT_SLOTS = _build_exit_slots()


def _window_filter(window, start, split, end):
    if window == "all":
        return lambda day: start <= day <= end
    if window == "train":
        return lambda day: start <= day < split
    if window == "oos":
        return lambda day: split <= day <= end
    raise ValueError("unknown window %r" % window)


def _metrics(equity, trades, delayed_events, capital, window, start, split, end):
    match = _window_filter(window, start, split, end)
    curve = [point for point in equity if match(point["day"])]
    picked = [trade for trade in trades if match(trade["signal_day"])]
    delays = [event for event in delayed_events if match(event["day"])]
    base = D(str(capital))
    if curve:
        first_index = equity.index(curve[0])
        if first_index > 0:
            base = _dec(equity[first_index - 1]["equity"])
    final = _dec(curve[-1]["equity"]) if curve else base
    net = final - base
    peak = base
    drawdown = drawdown_pct = D(0)
    for point in curve:
        value = _dec(point["equity"])
        peak = max(peak, value)
        drawdown = max(drawdown, peak - value)
        if peak > 0:
            drawdown_pct = max(drawdown_pct, (peak - value) / peak)
    wins = sum(1 for trade in picked if _dec(trade["net"]) > 0)
    return {
        "start": curve[0]["day"] if curve else None,
        "end": curve[-1]["day"] if curve else None,
        "days": len(curve),
        "base_equity": _f(base),
        "final_equity": _f(final),
        "net_profit": _f(net),
        "net_return": _f(net / base, 6) if base else None,
        "trades": len(picked),
        "wins": wins,
        "win_rate": _f(D(wins) / D(len(picked)), 6) if picked else None,
        "max_drawdown": _f(drawdown),
        "max_drawdown_pct": _f(drawdown_pct, 6),
        "average_trade_net": _f(sum(_dec(trade["net"]) for trade in picked) / len(picked))
        if picked else None,
        "delayed_exit_events": len(delays),
        "delayed_exit_days": len({event["day"] for event in delays}),
    }


# ---------------------------------------------------------------------------
# Order model.
# ---------------------------------------------------------------------------
def _budget_quantity(fill_price, budget, cash):
    """Largest 100-share lot whose turnover + fees fits budget and cash."""
    unit = fill_price * LOT
    upper = int((budget / unit).to_integral_value(rounding=ROUND_FLOOR))
    upper = min(upper, int((cash / unit).to_integral_value(rounding=ROUND_FLOOR)))
    qty = max(0, upper) * LOT
    while qty >= LOT:
        turnover = fill_price * qty
        if turnover + buy_fees(turnover) <= budget and turnover + buy_fees(turnover) <= cash:
            return qty
        qty -= LOT
    return 0


def _try_buy(conn, day, code, candidate, cash, single_cap, total_room, coverage):
    """Conservative next-bar limit buy; returns (position, cash_spent, reason)."""
    universe = _universe(conn, day, code)
    if universe is None:
        coverage["rejections"]["missing_pit_universe"] += 1
        coverage["missing_pit_universe"].append([day, code])
        return None, D(0), "missing_pit_universe"
    if not universe["eligible"]:
        coverage["rejections"]["not_eligible"] += 1
        coverage["not_eligible"].append([day, code])
        return None, D(0), "not_eligible"
    if universe["industry"] != candidate.get("industry"):
        coverage["pit_industry_mismatch"].append(
            [day, code, candidate.get("industry"), universe["industry"]]
        )
    coverage["complete_candidates"] += 1

    try:
        limit = _dec(candidate.get("limit_price"))
    except (ValueError, TypeError):
        coverage["rejections"]["invalid_limit_price"] += 1
        return None, D(0), "invalid_limit_price"
    if limit <= 0:
        coverage["rejections"]["invalid_limit_price"] += 1
        return None, D(0), "invalid_limit_price"

    bars = _minute(conn, day, code, BUY_WINDOW)
    if any(time not in bars for time in BUY_WINDOW):
        coverage["rejections"]["missing_buy_window_bar"] += 1
        coverage["missing_buy_window_bar"].append([day, code])
        return None, D(0), "missing_buy_window_bar"

    touched = None
    for previous, time in zip((SIGNAL_TIME, *BUY_WINDOW), BUY_WINDOW):
        bar = bars[time]
        # The order is submitted after `previous` (a completed bar) closes and
        # rests during `time`.  It fills when `time`'s low touches the limit.
        # We must NOT let `time`'s close decide this: a minute that dipped to
        # the limit and closed back above it still legitimately fills.
        if _dec(bar["volume"] if bar["volume"] is not None else 0) <= 0:
            continue
        low = bar["low"]
        if low is None or _dec(low) > limit:
            continue  # the limit was never touched during this minute
        upper = universe["upper_limit"]
        if upper is not None and _dec(low) >= _dec(upper) and _dec(bar["high"]) <= _dec(upper):
            continue  # locked limit-up: no sell liquidity to buy from
        if not _entry_check(conn, day, code, limit, previous, candidate["variant"]):
            continue
        touched = time
        break
    if touched is None:
        coverage["rejections"]["limit_not_touched"] += 1
        return None, D(0), "limit_not_touched"

    # Fill at the opening price plus adverse slippage, capped by the order
    # limit; the fill bar's close is never consulted for the open fill.
    fill_price = min(limit, _dec(bars[touched]["open"]) * (D(1) + SLIPPAGE))
    if universe["upper_limit"] is not None and _dec(universe["upper_limit"]) > 0:
        fill_price = min(fill_price, _dec(universe["upper_limit"]))
    fill_price = _money(fill_price)
    qty = _budget_quantity(fill_price, min(single_cap, total_room), cash)
    if qty < LOT:
        coverage["rejections"]["below_one_lot"] += 1
        return None, D(0), "below_one_lot"

    turnover = fill_price * qty
    fee = buy_fees(turnover)
    position = {
        "code": code,
        "name": universe["name"],
        "industry": universe["industry"],        # PIT value is authoritative
        "candidate_industry": candidate.get("industry"),
        "pit_industry_mismatch": universe["industry"] != candidate.get("industry"),
        "float_shares": universe["float_shares"],
        "variant": candidate.get("variant"),
        "signal_day": day,
        "signal_time": SIGNAL_TIME,
        "entry_day": day,
        "fill_bar": touched,
        "limit_price": limit,
        "quantity": qty,
        "entry_price": fill_price,
        "entry_fee": fee,
        "notional": turnover,
        "delayed_days": 0,
        "last_mark": fill_price,
    }
    coverage["rejections"]["filled"] += 1
    return position, turnover + fee, None


def _record_exit_gap(coverage, day, code, why):
    """Record one explicit exit-data gap (deduplicated) for the coverage report."""
    entry = [day, code, why]
    if entry not in coverage["missing_exit_bar"]:
        coverage["missing_exit_bar"].append(entry)


def _try_exit(conn, day, position, coverage):
    """Attempt an exit across every valid (confirmation, fill) minute slot.

    A fill requires the *completed* confirmation bar to trade strictly above
    the PIT lower limit on positive volume, and the *next trading minute* to
    open above that limit.  The fill price uses only that opening price minus
    slippage: the fill bar's low/volume/close are never consulted to decide
    the open fill, and an open at/below the lower limit is delayed.  Each
    partial fill is returned separately so the caller charges its own fee and
    records its own ``exit_time``.

    This is per-symbol: only this symbol's minutes and its same-day PIT row are
    consulted; no whole-market ``minute_complete`` flag is required.  Missing
    bars are reported through ``coverage`` and never turned into a fill.

    Returns ``(fills, remaining, reason)`` where each fill is
    ``{"qty", "price", "fee", "exit_time"}`` and ``reason`` explains why the
    exit could not fully complete (only used for the delayed event).
    """
    code = position["code"]
    fills = []
    remaining = position["quantity"]
    universe = _universe(conn, day, code)
    if universe is None:
        _record_exit_gap(coverage, day, code, "missing_pit_universe")
        coverage["rejections"]["delayed_missing_pit_universe"] += 1
        return fills, remaining, "missing_pit_universe"
    lower = universe["lower_limit"]
    if lower is None or _dec(lower) <= 0:
        coverage["rejections"]["delayed_missing_lower_limit"] += 1
        return fills, remaining, "missing_lower_limit"

    floor = _dec(lower)
    reason = None                       # first blocking condition wins
    gap_recorded = False
    for confirm, fill_time in EXIT_SLOTS:
        bars = _minute(conn, day, code, (confirm, fill_time))
        confirm_bar = bars.get(confirm)
        fill_bar = bars.get(fill_time)
        if (confirm_bar is None or fill_bar is None
                or confirm_bar["low"] is None or confirm_bar["volume"] is None
                or fill_bar["open"] is None):
            if not gap_recorded:
                _record_exit_gap(coverage, day, code, "missing_bar")
                coverage["rejections"]["delayed_missing_bar"] += 1
                gap_recorded = True
            if reason is None:
                reason = "missing_bar"
            continue
        # Confirmation uses only the completed bar's low and volume.
        if _dec(confirm_bar["low"]) <= floor or _dec(confirm_bar["volume"]) <= 0:
            coverage["rejections"]["delayed_limit_down"] += 1
            if reason is None:
                reason = "limit_down"
            continue
        # The fill decision uses only the fill bar's opening price.  An open
        # at/below the PIT lower limit is a limit-down open: delay, never fill.
        if _dec(fill_bar["open"]) <= floor:
            coverage["rejections"]["delayed_limit_down"] += 1
            if reason is None:
                reason = "limit_down"
            continue
        price = _money(_dec(fill_bar["open"]) * (D(1) - SLIPPAGE))
        price = max(price, _money(floor))       # cannot sell below the PIT limit
        sellable = int(
            (_dec(confirm_bar["volume"]) * EXIT_PARTICIPATION / LOT)
            .to_integral_value(rounding=ROUND_FLOOR)
        ) * LOT
        qty = min(remaining, max(0, sellable))
        if qty < LOT:
            coverage["rejections"]["delayed_no_liquidity"] += 1
            if reason is None:
                reason = "no_liquidity"
            continue
        fee = sell_fees(price * qty, day)
        fills.append({"qty": qty, "price": price, "fee": fee, "exit_time": fill_time})
        remaining -= qty
        if remaining <= 0:
            break
        coverage["rejections"]["delayed_partial_liquidity"] += 1
        if reason is None:
            reason = "partial_liquidity"
    if reason is None:
        reason = "scheduled"
    return fills, remaining, reason


# ---------------------------------------------------------------------------
# Public engine.
# ---------------------------------------------------------------------------
def backtest(conn, start, end, split, capital=CAPITAL, variant="C"):
    """Replay one variant chronologically and return a metrics/coverage dict.

    ``scan(conn, day, variant)`` is called exactly once per trading day with
    that day only.  Signals at 14:50 fill at a conservative limit during
    14:51-14:55 of the same day.  Exits confirm on a completed minute from
    09:35 to 14:56 and fill at the next trading minute's open, retrying within
    the day.  A position still open at the close blocks new positions for the
    rest of that session.
    """
    start, end, split = _check_dates(start, end, split)
    if variant not in VARIANTS:
        raise ValueError("variant must be one of %s" % (VARIANTS,))
    capital = _dec(capital)
    if capital <= 0:
        raise ValueError("capital must be positive")

    days = _sessions(conn, start, end)
    cash = capital
    invested = D(0)                    # entry notional + buy fees still open (B11)
    positions = []
    equity = []
    trades = []
    delayed_events = []
    scan_calls = []
    single_cap = capital * SINGLE_ALLOCATION
    total_cap = capital * TOTAL_ALLOCATION

    coverage = {
        "sessions_total": len(days),
        "sessions_complete": 0,
        "exit_attempts": 0,
        "exit_fills": 0,
        "sessions_incomplete": [],
        "incomplete_universe_days": [],
        "incomplete_minute_days": [],
        "incomplete_daily_days": [],
        "scan_unavailable": {},
        "candidates_total": 0,
        "complete_candidates": 0,
        "rejections": {
            "filled": 0,
            "missing_signal_bar": 0,
            "missing_pit_universe": 0,
            "not_eligible": 0,
            "invalid_limit_price": 0,
            "missing_buy_window_bar": 0,
            "limit_not_touched": 0,
            "below_one_lot": 0,
            "invalid_code": 0,
            "total_cap_reached": 0,
            "blocked_by_delayed_exit": 0,
            "delayed_missing_bar": 0,
            "delayed_missing_pit_universe": 0,
            "delayed_limit_down": 0,
            "delayed_missing_lower_limit": 0,
            "delayed_no_liquidity": 0,
            "delayed_partial_liquidity": 0,
        },
        "missing_signal_bar": [],
        "missing_pit_universe": [],
        "not_eligible": [],
        "missing_buy_window_bar": [],
        "missing_exit_bar": [],
        "missing_daily_close": [],
        "pit_industry_mismatch": [],
    }
    for day_row in days:
        if all(day_row[key] for key in ("daily_complete", "minute_complete", "universe_complete")):
            coverage["sessions_complete"] += 1
        else:
            coverage["sessions_incomplete"].append(day_row["day"])

    for session in days:
        day = session["day"]

        # 1) Exit attempts across the day's trading minutes, with same-day
        # retries.  Per-symbol minutes + same-day PIT are sufficient here; no
        # whole-market minute_complete gate is imposed on exits.
        blocked = False
        for position in list(positions):
            fills, remaining, reason = _try_exit(conn, day, position, coverage)
            coverage["exit_attempts"] += 1
            if not fills:
                blocked = True
                position["delayed_days"] += 1
                delayed_events.append({
                    "day": day, "code": position["code"], "reason": reason,
                    "quantity": position["quantity"], "variant": variant,
                })
                continue

            original_qty = position["quantity"]
            original_notional = _dec(position["notional"])
            original_entry_fee = _dec(position["entry_fee"])
            left = original_qty
            sold_entry_fee = D(0)
            sold_notional = D(0)
            for fill in fills:
                sold = fill["qty"]
                left -= sold
                price, fee = fill["price"], fill["fee"]
                cash += price * sold - fee
                coverage["exit_fills"] += 1
                portion = D(sold) / D(original_qty)
                entry_fee = _money(original_entry_fee * portion)
                sold_cost = original_notional * portion
                sold_entry_fee += entry_fee
                sold_notional += sold_cost
                invested -= sold_cost + entry_fee
                net = (price - position["entry_price"]) * sold - entry_fee - fee
                trade_reason = (
                    "partial_liquidity" if left > 0
                    else "after_delay" if position["delayed_days"] else "scheduled"
                )
                trades.append({
                    "code": position["code"],
                    "industry": position["industry"],
                    "variant": variant,
                    "signal_day": position["signal_day"],
                    "entry_day": position["entry_day"],
                    "exit_day": day,
                    "exit_time": fill["exit_time"],
                    "quantity": sold,
                    "entry_price": _f(position["entry_price"], 4),
                    "exit_price": _f(price, 4),
                    "entry_fee": _f(entry_fee),
                    "exit_fee": _f(fee),
                    "net": _f(net),
                    "exit_reason": trade_reason,
                    "delayed_days": position["delayed_days"],
                })

            if left > 0:
                blocked = True
                position["delayed_days"] += 1
                delayed_events.append({
                    "day": day, "code": position["code"], "reason": reason,
                    "quantity": left, "variant": variant,
                })
                position["quantity"] = left
                position["entry_fee"] = original_entry_fee - sold_entry_fee
                position["notional"] = original_notional - sold_notional
            else:
                positions.remove(position)

        # 2) 14:50 scan -- never called on a day whose PIT universe is incomplete.
        candidates = []
        if session["universe_complete"] and not blocked:
            try:
                scan_result = _scanner(conn, day, variant)
            except ImportError as exc:
                raise RuntimeError(
                    "modules.overnight.strategy.scan is required to run the backtest"
                ) from exc
            scan_calls.append(day)
            if scan_result is None:
                scan_result = {}
            if not isinstance(scan_result, dict) or "candidates" not in scan_result:
                raise ValueError("strategy.scan must return a dict with a 'candidates' list")
            raw_candidates = scan_result["candidates"] or []
            if scan_result.get("status") == "data_unavailable":
                coverage["scan_unavailable"][day] = scan_result.get("reason")
            if not isinstance(raw_candidates, list):
                raise ValueError("strategy.scan 'candidates' must be a list")
            for candidate in raw_candidates:
                if not isinstance(candidate, dict):
                    raise ValueError("each candidate must be a dict")
                item = dict(candidate)
                item.setdefault("variant", variant)
                candidates.append(item)
        elif blocked:
            coverage["rejections"]["blocked_by_delayed_exit"] += 1
        else:
            coverage["incomplete_universe_days"].append(day)

        # 3) 14:51-14:55 conservative limit fills.  A missing 14:50 signal bar
        # invalidates the candidate: the strategy is defined to check 14:50 only.
        if not blocked and session["minute_complete"]:
            for candidate in candidates:
                code = candidate.get("code")
                coverage["candidates_total"] += 1
                if not isinstance(code, str) or len(code) != 6 or not code.isdigit():
                    coverage["rejections"]["invalid_code"] = coverage["rejections"].get(
                        "invalid_code", 0
                    ) + 1
                    continue
                signal_bar = _minute(conn, day, code, (SIGNAL_TIME,))
                if SIGNAL_TIME not in signal_bar:
                    coverage["rejections"]["missing_signal_bar"] += 1
                    coverage["missing_signal_bar"].append([day, code])
                    continue
                total_room = total_cap - invested
                if total_room <= 0:
                    coverage["rejections"]["total_cap_reached"] = coverage["rejections"].get(
                        "total_cap_reached", 0
                    ) + 1
                    continue
                position, spent, reason = _try_buy(
                    conn, day, code, candidate, cash, single_cap, total_room, coverage
                )
                if position is None:
                    continue
                positions.append(position)
                cash -= spent
                # The total-cap room must reserve fees too (B11), matching the
                # cash debit which already includes the buy fee.
                invested += _dec(position["notional"]) + _dec(position["entry_fee"])
        elif blocked:
            pass  # already counted; no new risk after a delayed exit
        else:
            coverage["incomplete_minute_days"].append(day)
            coverage["candidates_total"] += len(candidates)

        # 4) End-of-day mark to market (used only for the equity curve).
        positions_value = D(0)
        for position in positions:
            close = _daily_close(conn, day, position["code"])
            if close is None or not session["daily_complete"]:
                if session["daily_complete"]:
                    coverage["missing_daily_close"].append([day, position["code"]])
                mark = _dec(position["last_mark"])
            else:
                mark = _dec(close)
                position["last_mark"] = mark
            positions_value += D(position["quantity"]) * mark - sell_fees(
                D(position["quantity"]) * mark, day
            )
        if not session["daily_complete"]:
            coverage["incomplete_daily_days"].append(day)
        equity.append({
            "day": day,
            "cash": _f(cash),
            "positions_value": _f(positions_value),
            "equity": _f(cash + positions_value),
            "open_positions": len(positions),
        })

    coverage["scan_calls"] = len(scan_calls)
    coverage["scan_days"] = scan_calls
    coverage["coverage_pct"] = _f(
        D(coverage["complete_candidates"]) / D(coverage["candidates_total"]) * 100, 2
    ) if coverage["candidates_total"] else None
    coverage["candidate_fill_rate"] = _f(
        D(coverage["rejections"]["filled"]) / D(coverage["candidates_total"]) * 100, 2
    ) if coverage["candidates_total"] else None

    terminal = []
    for position in positions:
        mark = _dec(position["last_mark"])
        marked = D(position["quantity"]) * mark - sell_fees(
            D(position["quantity"]) * mark, end
        )
        terminal.append({
            "code": position["code"],
            "industry": position["industry"],
            "signal_day": position["signal_day"],
            "entry_day": position["entry_day"],
            "quantity": position["quantity"],
            "entry_price": _f(position["entry_price"], 4),
            "last_mark": _f(mark, 4),
            "marked_value_net_of_sell_fees": _f(marked),
            "delayed_days": position["delayed_days"],
            "status": "unliquidated_at_end",
        })

    metrics = {
        window: _metrics(equity, trades, delayed_events, capital, window, start, split, end)
        for window in ("all", "train", "oos")
    }
    usable = [row["day"] for row in days if row["day"] not in coverage["scan_unavailable"]
              and all(row[key] for key in ("daily_complete", "minute_complete", "universe_complete"))]
    money_metrics = (
        "base_equity", "final_equity", "net_profit", "net_return",
        "max_drawdown", "max_drawdown_pct", "average_trade_net", "win_rate",
    )
    for window, metric in metrics.items():
        matches = _window_filter(window, start, split, end)
        metric["usable_days"] = sum(matches(day) for day in usable)
        if not metric["usable_days"]:
            # No usable day means no basis for any money/return figure: keep
            # every such field uniformly None instead of a misleading 0.
            for key in money_metrics:
                metric[key] = None
    return {
        "api": API,
        "is_simulation": True,
        "disclaimer": DISCLAIMER,
        "variant": variant,
        "range": _range(start, end, split),
        "capital": _f(capital),
        "config": CONFIG,
        "config_fingerprint": config_fingerprint(),
        "scan_calls": scan_calls,
        "equity": equity,
        "trades": trades,
        "delayed_exit_events": delayed_events,
        "terminal_unliquidated_positions": terminal,
        "coverage": coverage,
        "metrics": metrics,
        "final_equity": metrics["all"]["final_equity"],
        "net_return": metrics["all"]["net_return"],
    }


def report(conn, start, end, split, capital=CAPITAL):
    """Chronological A/B/C comparative replay with frozen train/OOS config."""
    start, end, split = _check_dates(start, end, split)
    results = {variant: backtest(conn, start, end, split, capital, variant) for variant in VARIANTS}
    comparison = {
        variant: {
            window: results[variant]["metrics"][window]
            for window in ("train", "oos", "all")
        }
        for variant in VARIANTS
    }
    return {
        "api": API,
        "is_simulation": True,
        "disclaimer": DISCLAIMER,
        "range": _range(start, end, split),
        "capital": _f(_dec(capital)),
        "config": CONFIG,
        "config_fingerprint": config_fingerprint(),
        "chronology": (
            "Each variant is replayed independently in ascending day order; "
            "split partitions metrics only and never reorders fills."
        ),
        "variants": results,
        "comparison": comparison,
    }
