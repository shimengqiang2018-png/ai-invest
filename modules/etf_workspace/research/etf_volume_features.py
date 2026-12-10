"""Causal, same-source time-of-day volume features for ETF research.

Each call handles one source and one instrument. Relative volume compares the
confirmation bar with the median volume at the same clock time on up to twenty
previous observed trading dates. Missing clock-time bars are left missing.
Volume units are inherited from the source and are not interpreted as shares.
The fixed filter thresholds are unoptimized research assumptions.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from math import isclose, isfinite
from statistics import median

VERSION = "etf-causal-volume-features-v1"
PARAMETERS = {
    "lookback_days": 20,
    "min_samples": 5,
    "rvol_threshold": 1.2,
    "strong_close_threshold": 0.7,
    "reference_day_basis": "previous_observed_dates_with_positive_source_volume",
    "volume_units": "same_source_ratio_only",
    "calibration": "fixed_research_assumptions_not_optimized",
}
VARIANTS = ("baseline_ready", "relative_volume", "volume_price")


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def _history_index(all_bars):
    volumes = defaultdict(lambda: defaultdict(set))
    for bar in all_bars:
        volume = _number(bar.get("volume"))
        if volume is None or volume <= 0:
            continue
        at = datetime.fromisoformat(bar["at"])
        volumes[at.date().isoformat()][at.strftime("%H:%M")].add(volume)
    return volumes


def _price_features(bar):
    prices = {key: _number(bar.get(key))
              for key in ("open", "high", "low", "close")}
    if any(value is None or value <= 0 for value in prices.values()):
        return None, None, False
    opening, high, low, close = (prices[key] for key in ("open", "high", "low", "close"))
    if not low <= min(opening, close) <= max(opening, close) <= high:
        return None, None, False
    spread = high - low
    if spread == 0:
        return 0.5, 0.0, True
    return (close - low) / spread, abs(close - opening) / spread, True


def features_for_candidates(all_bars, day_bars, candidates):
    """Enrich candidates using their confirmation bars and strictly older dates.

    Candidate ``index`` addresses ``day_bars``. The supplied OHLCV observations
    represent closed five-minute bars. Mixed dates in ``day_bars`` are supported
    causally, although callers normally provide one trading day.
    """
    history = _history_index(all_bars)
    available_dates = sorted(history)
    enriched = []
    for candidate in candidates:
        bar = day_bars[candidate["index"]]
        at = datetime.fromisoformat(bar["at"])
        day = at.date().isoformat()
        clock = at.strftime("%H:%M")
        lookback_dates = [date for date in available_dates if date < day][-PARAMETERS["lookback_days"]:]
        reference_dates = []
        reference_volumes = []
        ambiguous_dates = []
        for date in lookback_dates:
            observations = history[date].get(clock, set())
            if len(observations) > 1:
                ambiguous_dates.append(date)
            elif observations:
                reference_dates.append(date)
                reference_volumes.append(next(iter(observations)))
        reference_median = median(reference_volumes) if reference_volumes else None
        current_volume = _number(bar.get("volume"))
        volume_valid = current_volume is not None and current_volume > 0
        relative_volume = current_volume / reference_median if volume_valid and reference_median else None
        if relative_volume is not None and not isfinite(relative_volume):
            relative_volume = None
        close_location, body_fraction, price_valid = _price_features(bar)
        samples_ready = len(reference_volumes) >= PARAMETERS["min_samples"]
        ready = samples_ready and relative_volume is not None and price_valid
        failures = []
        if not samples_ready:
            failures.append("insufficient_same_clock_history")
        if not volume_valid or relative_volume is None:
            failures.append("invalid_current_or_reference_volume")
        if not price_valid:
            failures.append("invalid_confirmation_ohlc")
        evidence = {
            "version": VERSION,
            "at": bar["at"],
            "clock": clock,
            "relative_volume": relative_volume,
            "reference_median_volume": reference_median,
            "reference_samples": len(reference_volumes),
            "reference_dates": reference_dates,
            "lookback_dates": lookback_dates,
            "ambiguous_reference_dates": ambiguous_dates,
            "current_volume": current_volume,
            "close_location": close_location,
            "body_fraction": body_fraction,
            "features_ready": ready,
            "reason": "ready" if ready else ",".join(failures),
            "volume_units": PARAMETERS["volume_units"],
        }
        item = deepcopy(candidate)
        item["volume_evidence"] = evidence
        enriched.append(item)
    return enriched


def filter_candidates(enriched, variant):
    """Apply a fixed filter with the same feature warmup across all variants."""
    if variant not in VARIANTS:
        raise ValueError("Unknown volume feature variant")
    accepted = []
    for candidate in enriched:
        evidence = candidate["volume_evidence"]
        if not evidence["features_ready"]:
            continue
        if variant != "baseline_ready":
            relative = evidence["relative_volume"]
            minimum = PARAMETERS["rvol_threshold"]
            if relative < minimum and not isclose(relative, minimum, rel_tol=0, abs_tol=1e-12):
                continue
        if variant == "volume_price":
            location = evidence["close_location"]
            threshold = PARAMETERS["strong_close_threshold"]
            directional_location = location if candidate["side"] == "long" else 1 - location
            strong_close = (directional_location >= threshold or
                            isclose(directional_location, threshold, rel_tol=0, abs_tol=1e-12))
            if not strong_close:
                continue
        accepted.append(deepcopy(candidate))
    return accepted
