"""Additional fixed causal ETF candidates for registered research comparisons.

Bars represent one verified trading day of five-minute OHLCV observations.
VWAP is cumulative typical-price times volume over the observed session.
Late-opening instruments can use that observed-session approximation. Opening
range breakout explicitly requires the complete 09:35 through 10:00 interval.
The execution engine handles next-bar entry, actual inventory and trade costs.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

from datetime import datetime, timedelta

VERSION = "etf-profit-candidates-research-v1"
SCENARIOS = (
    "opening_range_breakout",
    "vwap_reclaim",
    "momentum_15m",
    "range_fade",
)
PARAMETERS = {
    "tick_size": 0.001,
    "entry_start": "09:50",
    "entry_end_exclusive": "14:20",
    "opening_range_start": "09:35",
    "opening_range_end": "10:00",
    "opening_range_bars": 6,
    "opening_breakout_requires_vwap_side": True,
    "opening_stop": "opposite_opening_range_boundary_plus_one_tick",
    "reclaim_previous_bars": 2,
    "reclaim_vwap_slope_bars": 3,
    "momentum_returns": 3,
    "local_stop_bars": 3,
    "range_background_bars": 6,
    "target_risk_multiple": 2.0,
    "range_target": "previous_six_bar_range_midpoint",
    "vwap_basis": "observed_session_cumulative_typical_price_times_volume",
    "calibration": "predeclared_research_assumptions_not_optimized",
}


def _consecutive(bars):
    times = [datetime.fromisoformat(bar["at"]) for bar in bars]
    return all(right - left == timedelta(minutes=5)
               for left, right in zip(times, times[1:]))


def _vwap_series(bars):
    numerator = 0.0
    denominator = 0.0
    values = []
    for bar in bars:
        typical = (bar["high"] + bar["low"] + bar["close"]) / 3
        numerator += typical * bar["volume"]
        denominator += bar["volume"]
        if denominator <= 0:
            raise ValueError("Positive cumulative volume is required")
        values.append(numerator / denominator)
    return values


def _candidate(index, side, price, stop, target, reason):
    correct = stop < price < target if side == "long" else target < price < stop
    if not correct:
        return None
    return {
        "index": index,
        "side": side,
        "stop": round(stop, 6),
        "target": round(target, 6),
        "reason": reason,
    }


def _two_r(index, side, price, stop, reason):
    direction = 1 if side == "long" else -1
    target = price + direction * PARAMETERS["target_risk_multiple"] * abs(price - stop)
    return _candidate(index, side, price, stop, target, reason)


def _local_stop(bars, index, side):
    recent = bars[index - PARAMETERS["local_stop_bars"] + 1:index + 1]
    tick = PARAMETERS["tick_size"]
    if side == "long":
        return min(bar["low"] for bar in recent) - tick
    return max(bar["high"] for bar in recent) + tick


def _opening_range(bars):
    opening = [bar for bar in bars if
               PARAMETERS["opening_range_start"] <= bar["at"][11:16] <=
               PARAMETERS["opening_range_end"]]
    expected = ["09:35", "09:40", "09:45", "09:50", "09:55", "10:00"]
    if [bar["at"][11:16] for bar in opening] != expected:
        return None
    return min(bar["low"] for bar in opening), max(bar["high"] for bar in opening)


def _opening_breakout(bars, index, vwaps, opening, seen):
    if opening is None or bars[index]["at"][11:16] <= PARAMETERS["opening_range_end"]:
        return None
    if index < 1 or not _consecutive(bars[index - 1:index + 1]):
        return None
    support, resistance = opening
    previous = bars[index - 1]["close"]
    price = bars[index]["close"]
    tick = PARAMETERS["tick_size"]
    side = None
    if previous <= resistance < price:
        side = "long"
    elif price < support <= previous:
        side = "short"
    if side is None or side in seen:
        return None
    # First breakout per direction is fixed before evaluating its VWAP filter.
    seen.add(side)
    if side == "long" and price > vwaps[index]:
        return _two_r(index, side, price, support - tick,
                      "首30分钟区间形成后首次闭合向上突破，价格高于当时VWAP")
    if side == "short" and price < vwaps[index]:
        return _two_r(index, side, price, resistance + tick,
                      "首30分钟区间形成后首次闭合向下突破，价格低于当时VWAP")
    return None


def _vwap_reclaim(bars, index, vwaps):
    if index < 3 or not _consecutive(bars[index - 3:index + 1]):
        return None
    previous = range(index - PARAMETERS["reclaim_previous_bars"], index)
    price = bars[index]["close"]
    slope = vwaps[index] - vwaps[index - PARAMETERS["reclaim_vwap_slope_bars"]]
    if all(bars[i]["close"] < vwaps[i] for i in previous) and price > vwaps[index] and slope > 0:
        return _two_r(index, "long", price, _local_stop(bars, index, "long"),
                      "前两根闭合低于各自当时VWAP，本根收复且累计VWAP斜率向上")
    if all(bars[i]["close"] > vwaps[i] for i in previous) and price < vwaps[index] and slope < 0:
        return _two_r(index, "short", price, _local_stop(bars, index, "short"),
                      "前两根闭合高于各自当时VWAP，本根跌破且累计VWAP斜率向下")
    return None


def _momentum_side(bars):
    if len(bars) != 4 or not _consecutive(bars):
        return None
    changes = [right["close"] - left["close"] for left, right in zip(bars, bars[1:])]
    if all(change > 0 for change in changes):
        return "long"
    if all(change < 0 for change in changes):
        return "short"
    return None


def _momentum(bars, index, vwaps):
    if index < 3:
        return None
    side = _momentum_side(bars[index - 3:index + 1])
    if side is None:
        return None
    if index >= 4 and _momentum_side(bars[index - 4:index]) == side:
        return None
    price = bars[index]["close"]
    same_side = price > vwaps[index] if side == "long" else price < vwaps[index]
    if not same_side:
        return None
    return _two_r(index, side, price, _local_stop(bars, index, side),
                  "首次形成连续三段同向5分钟收盘收益，价格处于当时VWAP同向一侧")


def _range_fade(bars, index):
    if index < PARAMETERS["range_background_bars"] + 1:
        return None
    local = bars[index - 7:index + 1]
    if not _consecutive(local):
        return None
    prior = local[:6]
    test, confirmation = local[-2:]
    support = min(bar["low"] for bar in prior)
    resistance = max(bar["high"] for bar in prior)
    target = (support + resistance) / 2
    price = confirmation["close"]
    tick = PARAMETERS["tick_size"]
    if test["low"] < support < test["close"] and price > test["high"]:
        return _candidate(index, "long", price, test["low"] - tick, target,
                          "六根既有区间下沿假突破后收回并闭合跟随，目标既有区间中点")
    if test["high"] > resistance > test["close"] and price < test["low"]:
        return _candidate(index, "short", price, test["high"] + tick, target,
                          "六根既有区间上沿假突破后收回并闭合跟随，目标既有区间中点")
    return None


def signals(bars, scenario):
    """Return fixed confirmation candidates without inspecting future bars.

    A short signal means selling available base inventory for later buyback.
    Returned stop/target are known at confirmation and require execution checks
    when the caller observes the next bar's opening price.
    """
    if scenario not in SCENARIOS:
        raise ValueError("Unknown ETF profit candidate: " + str(scenario))
    if not bars:
        return []
    dates = {datetime.fromisoformat(bar["at"]).date() for bar in bars}
    if len(dates) != 1:
        raise ValueError("Exactly one trading day is required")
    vwaps = _vwap_series(bars)
    opening = _opening_range(bars) if scenario == "opening_range_breakout" else None
    opening_seen = set()
    result = []
    for index, bar in enumerate(bars):
        clock = bar["at"][11:16]
        if not PARAMETERS["entry_start"] <= clock < PARAMETERS["entry_end_exclusive"]:
            continue
        if scenario == "opening_range_breakout":
            candidate = _opening_breakout(bars, index, vwaps, opening, opening_seen)
        elif scenario == "vwap_reclaim":
            candidate = _vwap_reclaim(bars, index, vwaps)
        elif scenario == "momentum_15m":
            candidate = _momentum(bars, index, vwaps)
        else:
            candidate = _range_fade(bars, index)
        if candidate:
            result.append(candidate)
    return result
