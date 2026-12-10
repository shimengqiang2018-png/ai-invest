"""Fixed causal candidates for an ETF intraday research comparison.

Inputs are verified, ordered five-minute OHLCV bars for one instrument/day.
The caller executes after the confirmation bar and validates execution risk.
Parameters are predeclared research assumptions, with no profitability claim.
VWAP uses typical-price times bar volume and approximates transaction VWAP.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

from datetime import datetime, timedelta
from statistics import median

VERSION = "etf-scenarios-research-v1"
SCENARIOS = ("trend_pullback", "failed_breakout", "vwap_reversion")
PARAMETERS = {
    "minimum_prior_bars": 6,
    "minimum_contiguous_bars": 7,
    "local_level_bars": 3,
    "range_background_bars": 6,
    "tick_size": 0.001,
    "trend_target_risk_multiple": 2.0,
    "pullback_tolerance_ticks": 1,
    "maximum_test_to_breakout_volume": 1.0,
    "vwap_flatness_lookback_bars": 3,
    "vwap_flatness_to_typical_bar_range": 0.25,
    "entry_start": "09:50",
    "entry_end_exclusive": "14:20",
    "vwap_basis": "cumulative_typical_price_times_volume_approximation",
    "calibration": "fixed_research_assumptions_not_optimized",
}


def _consecutive(bars):
    times = [datetime.fromisoformat(bar["at"]) for bar in bars]
    return all(right - left == timedelta(minutes=5)
               for left, right in zip(times, times[1:]))


def _vwap_series(bars):
    weighted_price = 0.0
    volume = 0.0
    values = []
    for bar in bars:
        typical = (bar["high"] + bar["low"] + bar["close"]) / 3
        weighted_price += typical * bar["volume"]
        volume += bar["volume"]
        if volume <= 0:
            raise ValueError("VWAP requires positive cumulative volume")
        values.append(weighted_price / volume)
    return values


def _candidate(index, side, price, stop, target, reason):
    valid = stop < price < target if side == "long" else target < price < stop
    if not valid:
        return None
    return {
        "index": index,
        "side": side,
        "stop": round(stop, 6),
        "target": round(target, 6),
        "reason": reason,
    }


def _trend_pullback(bars, index, vwaps):
    prior = bars[index - 5:index - 2]
    breakout, test, confirmation = bars[index - 2:index + 1]
    resistance = max(bar["high"] for bar in prior)
    support = min(bar["low"] for bar in prior)
    tick = PARAMETERS["tick_size"]
    tolerance = tick * PARAMETERS["pullback_tolerance_ticks"]
    volume_ok = test["volume"] <= (
        breakout["volume"] * PARAMETERS["maximum_test_to_breakout_volume"]
    )
    price = confirmation["close"]
    rising = vwaps[index] > vwaps[index - 3]
    falling = vwaps[index] < vwaps[index - 3]
    result = []
    if (breakout["close"] > resistance and
            test["low"] <= resistance + tolerance and
            test["close"] >= resistance - tolerance and
            price > test["high"] and price > vwaps[index] and rising and volume_ok):
        stop = min(test["low"], confirmation["low"]) - tick
        target = price + PARAMETERS["trend_target_risk_multiple"] * (price - stop)
        result.append(_candidate(index, "long", price, stop, target,
                                 "局部阻力突破后缩量回踩，闭合线重新突破测试高点，VWAP上行"))
    if (breakout["close"] < support and
            test["high"] >= support - tolerance and
            test["close"] <= support + tolerance and
            price < test["low"] and price < vwaps[index] and falling and volume_ok):
        stop = max(test["high"], confirmation["high"]) + tick
        target = price - PARAMETERS["trend_target_risk_multiple"] * (stop - price)
        result.append(_candidate(index, "short", price, stop, target,
                                 "局部支撑跌破后缩量反抽，闭合线再破测试低点，VWAP下行"))
    return result


def _failed_breakout(bars, index, vwaps):
    prior = bars[index - 4:index - 1]
    failed, confirmation = bars[index - 1:index + 1]
    resistance = max(bar["high"] for bar in prior)
    support = min(bar["low"] for bar in prior)
    price = confirmation["close"]
    tick = PARAMETERS["tick_size"]
    result = []
    if (failed["high"] > resistance and failed["close"] < resistance and
            price < failed["low"]):
        target = vwaps[index] if vwaps[index] < price else support
        result.append(_candidate(index, "short", price, failed["high"] + tick,
                                 target, "试探此前阻力后收回区间，随后闭合跌破失败K线低点"))
    if (failed["low"] < support and failed["close"] > support and
            price > failed["high"]):
        target = vwaps[index] if vwaps[index] > price else resistance
        result.append(_candidate(index, "long", price, failed["low"] - tick,
                                 target, "试探此前支撑后收回区间，随后闭合突破失败K线高点"))
    return result


def _vwap_reversion(bars, index, vwaps):
    # The range exists before the test candle, with six completed observations.
    if index < PARAMETERS["range_background_bars"] + 1:
        return []
    prior = bars[index - 7:index - 1]
    if not _consecutive(bars[index - 7:index + 1]):
        return []
    typical_range = median(bar["high"] - bar["low"] for bar in prior)
    lookback = PARAMETERS["vwap_flatness_lookback_bars"]
    vwap_change = abs(vwaps[index] - vwaps[index - lookback])
    flat_limit = max(typical_range, PARAMETERS["tick_size"]) * (
        PARAMETERS["vwap_flatness_to_typical_bar_range"]
    )
    if vwap_change > flat_limit:
        return []
    support = min(bar["low"] for bar in prior)
    resistance = max(bar["high"] for bar in prior)
    test, confirmation = bars[index - 1:index + 1]
    price = confirmation["close"]
    tick = PARAMETERS["tick_size"]
    result = []
    if (test["low"] < support and test["close"] > support and
            price > test["high"] and price < vwaps[index]):
        result.append(_candidate(index, "long", price, test["low"] - tick,
                                 vwaps[index], "平坦VWAP下方试探已知区间支撑后收回并跟随，目标当时VWAP"))
    if (test["high"] > resistance and test["close"] < resistance and
            price < test["low"] and price > vwaps[index]):
        result.append(_candidate(index, "short", price, test["high"] + tick,
                                 vwaps[index], "平坦VWAP上方试探已知区间阻力后收回并跟随，目标当时VWAP"))
    return result


_RULES = {
    "trend_pullback": _trend_pullback,
    "failed_breakout": _failed_breakout,
    "vwap_reversion": _vwap_reversion,
}


def signals(bars, scenario):
    """Return confirmation-index candidates using only that bar's known prefix.

    Short candidates represent selling available inventory for a later buyback.
    Stop/target are determined when the confirmation closes. A next-open gap may
    invalidate them, which the execution engine must check before any entry.
    """
    if scenario not in _RULES:
        raise ValueError("Unknown ETF scenario: " + str(scenario))
    if not bars:
        return []
    dates = {datetime.fromisoformat(bar["at"]).date() for bar in bars}
    if len(dates) != 1:
        raise ValueError("Signals require exactly one trading day")
    vwaps = _vwap_series(bars)
    result = []
    first = PARAMETERS["minimum_prior_bars"]
    for index in range(first, len(bars)):
        clock = datetime.fromisoformat(bars[index]["at"]).strftime("%H:%M")
        if not PARAMETERS["entry_start"] <= clock < PARAMETERS["entry_end_exclusive"]:
            continue
        recent = bars[index - PARAMETERS["minimum_contiguous_bars"] + 1:index + 1]
        if not _consecutive(recent):
            continue
        result.extend(item for item in _RULES[scenario](bars, index, vwaps) if item)
    return result
