#!/usr/bin/env python3
"""CifangQuant (次方量化) momentum calculation logic — exact parity reproduction.

Extracted and verified against the platform's momentum tool (``/tool/momentum``)
frontend source and the published ``brief-description-of-the-calculation-methods``
documentation. The goal is bit-for-bit parity of the momentum *value* (same
formulas, same weighting conventions, same truncation) so local signals can be
checked against the platform's strategy backtests.

Supported momentum types (platform enum values):

=====================  =====================================================
type                    formula
=====================  =====================================================
simple / simple_close  (P_t - P_{t-N}) / P_{t-N}, truncated to 4 dp
slope / slope_close    equal-weight OLS on ln(P); momentum = annualized * R^2
weighted_slope[_close] OLS weighted by linspace(1, 2); R^2 uses weight w
                       (V1 "legacy" convention, unclamped)
weighted_slope_v2      same regression, but R^2 uses weight w^2 and is
                       clamped to [0, 1] (V2 convention)
rsrs                   slope of High~Low regression * R^2, Z-score
                       standardized over a rolling history
=====================  =====================================================

Important platform conventions reproduced here:

* Every final momentum value is *truncated* to 4 decimal places
  (``Math.trunc(x * 1e4) / 1e4``), not rounded.
* Weighted OLS uses ``w^2`` in its sums (weights are linspace(1, 2), then
  squared), which differs from the textbook weighted least squares formula.
* V1 ("legacy") R^2 is weighted by ``w`` and is NOT clamped (can go negative —
  this is the documented bug that V2 fixes); V2 is weighted by ``w^2`` and
  clamped to [0, 1].
* ``_close`` variants only differ in the price series (daily close vs intraday
  price at 14:30/14:50), so the math is identical — the CLI accepts either.
* The platform's 分时版 uses the day's 14:30/14:50 price for history and a
  real-time price for the last day (等比后复权). Public daily bars cannot
  reproduce the intraday series; when only daily data is available the CLI
  approximates with closes and says so.
* With ``--source cifang`` and a token, the CLI uses the platform's own
  endpoints: ``fund_tick/list`` for 分时价 and ``fund_etf_hist_em`` +
  ``fund-split-event`` for 等比后复权 daily bars (so RSRS and 日线版 also
  match the platform's adjustment conventions).

Verified example (518880 黄金ETF, 25 days, ``slope``): slope=0.005219,
intercept=2.1137, annualized=268.70%, R^2=0.8357, momentum=2.2454.

Zero external dependencies (stdlib only), Python >= 3.9.

Usage::

    python3 modules/etf_momentum/momentum_calcs.py example
    python3 modules/etf_momentum/momentum_calcs.py calc --code 518880 --period 25 --type slope
    python3 modules/etf_momentum/momentum_calcs.py calc --csv prices.csv --period 25 --type weighted_slope_v2
"""

from __future__ import annotations

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]


import argparse
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from typing import Optional

# ---------------------------------------------------------------------------
# Platform rounding convention
# ---------------------------------------------------------------------------


def trunc4(value: float) -> float:
    """Truncate to 4 decimal places (platform: ``Math.trunc(x * 1e4) / 1e4``)."""
    return math.trunc(value * 1e4) / 1e4


# ---------------------------------------------------------------------------
# Regression helpers (mirroring the platform frontend)
# ---------------------------------------------------------------------------


def ols_plain(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """Equal-weight OLS. Returns (slope, intercept)."""
    n = len(xs)
    sx = sum(xs)
    sy = sum(ys)
    sxy = sum(x * y for x, y in zip(xs, ys))
    sxx = sum(x * x for x in xs)
    denom = n * sxx - sx * sx
    if abs(denom) < 1e-15:
        return 0.0, 0.0
    slope = (n * sxy - sx * sy) / denom
    intercept = (sy - slope * sx) / n
    return slope, intercept


def ols_weighted(xs: list[float], ys: list[float], weights: list[float]) -> tuple[float, float]:
    """Weighted OLS using the platform's convention (weights are SQUARED).

    Mirrors the frontend ``ye()``: sums are taken over ``w^2`` terms.
    """
    sw2 = sum(w * w for w in weights)
    sw2x = sum(w * w * x for w, x in zip(weights, xs))
    sw2y = sum(w * w * y for w, y in zip(weights, ys))
    sw2x2 = sum(w * w * x * x for w, x in zip(weights, xs))
    sw2xy = sum(w * w * x * y for w, x, y in zip(weights, xs, ys))
    denom = sw2 * sw2x2 - sw2x * sw2x
    if abs(denom) < 1e-15:
        return 0.0, 0.0
    slope = (sw2 * sw2xy - sw2x * sw2y) / denom
    intercept = (sw2x2 * sw2y - sw2x * sw2xy) / denom
    return slope, intercept


def r2_plain(y: list[float], y_pred: list[float]) -> tuple[float, float, float]:
    """Unweighted R^2. Returns (r_squared, ss_residual, ss_total)."""
    n = len(y)
    mean = sum(y) / n
    ss_res = sum((a - b) ** 2 for a, b in zip(y, y_pred))
    ss_tot = sum((a - mean) ** 2 for a in y)
    r2 = 0.0 if ss_tot == 0 else 1.0 - ss_res / ss_tot
    return r2, ss_res, ss_tot


def r2_legacy(y: list[float], y_pred: list[float], weights: list[float]) -> tuple[float, float, float]:
    """V1 (legacy) weighted R^2: weight ``w``, unclamped (can be negative)."""
    n = len(y)
    mean = sum(y) / n
    ss_res = sum(w * (a - b) ** 2 for w, a, b in zip(weights, y, y_pred))
    ss_tot = sum(w * (a - mean) ** 2 for w, a in zip(weights, y))
    r2 = 0.0 if ss_tot == 0 else 1.0 - ss_res / ss_tot
    return r2, ss_res, ss_tot


def r2_v2(y: list[float], y_pred: list[float], weights: list[float]) -> tuple[float, float, float]:
    """V2 weighted R^2: weight ``w^2``, clamped to [0, 1]."""
    sw2 = sum(w * w for w in weights)
    if sw2 <= 0:
        return 0.0, 0.0, 0.0
    weighted_mean = sum(w * w * a for w, a in zip(weights, y)) / sw2
    ss_res = sum(w * w * (a - b) ** 2 for w, a, b in zip(weights, y, y_pred))
    ss_tot = sum(w * w * (a - weighted_mean) ** 2 for w, a in zip(weights, y))
    r2 = 0.0 if ss_tot == 0 else 1.0 - ss_res / ss_tot
    return max(0.0, min(1.0, r2)), ss_res, ss_tot


def linspace_1_2(n: int) -> list[float]:
    """weights = [1, ..., 2] linear (mirrors frontend ``be()``)."""
    if n <= 1:
        return [1.0]
    return [1.0 + i / (n - 1) for i in range(n)]


# ---------------------------------------------------------------------------
# Momentum calculators
# ---------------------------------------------------------------------------


def simple_momentum(
    prices: list[float],
    period: int,
    current_price: Optional[float] = None,
    past_price: Optional[float] = None,
) -> Optional[dict]:
    """区间涨幅 momentum: (P_current - P_N天前) / P_N天前, truncated to 4 dp.

    Mirrors the platform frontend ``Ke()``: the current day is the last element,
    so the past price is ``prices[len(prices) - period]``.
    """
    if not prices:
        return None
    current = current_price if current_price not in (None, 0) else prices[-1]
    past = past_price if past_price not in (None, 0) else prices[max(0, len(prices) - period)]
    if not past:
        return None
    raw = (current - past) / past
    final = trunc4(raw)
    return {
        "type": "simple",
        "period": period,
        "current_price": current,
        "past_price": past,
        "diff": current - past,
        "raw_momentum": raw,
        "final_momentum": final,
        "is_positive": final >= 0,
    }


def slope_momentum(prices: list[float], period: int) -> Optional[dict]:
    """斜率动量: equal-weight OLS on ln(P); momentum = annualized * R^2."""
    if len(prices) < period:
        return None
    window = prices[-period:]
    if any(p <= 0 for p in window):
        return None
    y = [math.log(p) for p in window]
    x = list(range(len(y)))
    slope, intercept = ols_plain(x, y)
    annualized = math.exp(slope * 250) - 1.0
    y_pred = [slope * xi + intercept for xi in x]
    r2, ss_res, ss_tot = r2_plain(y, y_pred)
    final = trunc4(annualized * r2)
    return {
        "type": "slope",
        "period": period,
        "log_prices": y,
        "time_axis": x,
        "slope": slope,
        "intercept": intercept,
        "annualized_return": annualized,
        "r_squared": r2,
        "ss_residual": ss_res,
        "ss_total": ss_tot,
        "final_momentum": final,
        "is_positive": final >= 0,
    }


def weighted_slope_momentum(
    prices: list[float],
    period: int,
    variant: str = "legacy",
) -> Optional[dict]:
    """加权斜率动量 (V1 legacy / V2). Regression identical, R^2 differs."""
    if variant not in ("legacy", "v2"):
        raise ValueError(f"unknown weighted_slope variant: {variant!r}")
    if len(prices) < period:
        return None
    window = prices[-period:]
    if any(p <= 0 for p in window):
        return None
    y = [math.log(p) for p in window]
    x = list(range(len(y)))
    weights = linspace_1_2(len(y))
    slope, intercept = ols_weighted(x, y, weights)
    annualized = math.exp(slope * 250) - 1.0
    y_pred = [slope * xi + intercept for xi in x]
    if variant == "v2":
        r2, ss_res, ss_tot = r2_v2(y, y_pred, weights)
    else:
        r2, ss_res, ss_tot = r2_legacy(y, y_pred, weights)
    final = trunc4(annualized * r2)
    return {
        "type": "weighted_slope",
        "variant": variant,
        "period": period,
        "log_prices": y,
        "time_axis": x,
        "weights": weights,
        "slope": slope,
        "intercept": intercept,
        "annualized_return": annualized,
        "r_squared": r2,
        "ss_residual": ss_res,
        "ss_total": ss_tot,
        "final_momentum": final,
        "is_positive": final > 0,
    }


def _rsrs_window(highs: list[float], lows: list[float]) -> tuple[float, float, Optional[float]]:
    """Single-window RSRS: slope of High~Low regression, R^2, and filtered value.

    Mirrors frontend ``re()``: rsrs = slope * R^2 only when slope in [-3, 3]
    and R^2 >= 0.5.
    """
    n = len(highs)
    if n == 0:
        return 0.0, 0.0, None
    mean_low = sum(lows) / n
    mean_high = sum(highs) / n
    cov = sum((low - mean_low) * (high - mean_high) for low, high in zip(lows, highs))
    var_low = sum((low - mean_low) ** 2 for low in lows)
    slope = 0.0 if var_low == 0 else cov / var_low
    ss_tot = sum((high - mean_high) ** 2 for high in highs)
    ss_res = sum(
        (high - (mean_high + slope * (low - mean_low))) ** 2
        for low, high in zip(lows, highs)
    )
    r2 = 0.0 if ss_tot == 0 else 1.0 - ss_res / ss_tot
    rsrs = slope * r2 if -3.0 <= slope <= 3.0 and r2 >= 0.5 else None
    return slope, r2, rsrs


def rsrs_momentum(
    highs: list[float],
    lows: list[float],
    period: int,
) -> Optional[dict]:
    """RSRS momentum with historical Z-score standardization (mirrors ``Ze()``).

    Requires period * 3 price points. The current RSRS value is standardized
    against the rolling RSRS history (period * 2 - 1 windows) using population
    standard deviation, then truncated to 4 dp.
    """
    if period <= 0 or len(highs) != len(lows) or len(highs) < period * 3:
        return None
    std_period = period * 2
    required = period * 3
    hist_highs = highs[-required:]
    hist_lows = lows[-required:]
    size = len(hist_highs)
    history: list[Optional[float]] = []
    # rolling historical windows (end points before the current window)
    for offset in range(std_period - 1, 0, -1):
        start = size - period - offset
        end = size - offset
        _, _, rsrs = _rsrs_window(hist_highs[start:end], hist_lows[start:end])
        history.append(rsrs)
    _, _, current = _rsrs_window(hist_highs[size - period:], hist_lows[size - period:])
    history.append(current)
    last = history[-1]
    valid = [v for v in history[:-1] if v is not None]
    count = len(valid)
    mean = 0.0
    std = 0.0
    if count > 0:
        total = sum(valid)
        mean = total / count
        variance = (sum(v * v for v in valid) - total * mean) / count
        std = math.sqrt(variance) if variance > 0 else 0.0
    z_score = 0.0
    if last is not None and std != 0:
        z_score = (last - mean) / std
    final = trunc4(z_score)
    return {
        "type": "rsrs",
        "period": period,
        "standardization_period": std_period,
        "required_length": required,
        "current_rsrs": last,
        "mean": mean,
        "std": std,
        "valid_count": count,
        "final_momentum": final,
        "is_positive": final > 0,
    }


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


MOMENTUM_TYPES = (
    "simple",
    "simple_close",
    "slope",
    "slope_close",
    "weighted_slope",
    "weighted_slope_close",
    "weighted_slope_v2",
    "weighted_slope_close_v2",
    "rsrs",
)


def compute_momentum(
    momentum_type: str,
    closes: list[float],
    period: int,
    *,
    highs: Optional[list[float]] = None,
    lows: Optional[list[float]] = None,
    current_price: Optional[float] = None,
    past_price: Optional[float] = None,
) -> Optional[dict]:
    """Dispatch to the correct calculator for a platform momentum type."""
    name = momentum_type
    if name == "rsrs":
        if highs is None or lows is None:
            raise ValueError("rsrs requires high/low price series")
        return rsrs_momentum(highs, lows, period)
    variant = "v2" if name.endswith("_v2") else "legacy"
    base = name.replace("_close", "").replace("_v2", "")
    if base == "simple":
        return simple_momentum(closes, period, current_price, past_price)
    if base == "slope":
        return slope_momentum(closes, period)
    if base == "weighted_slope":
        return weighted_slope_momentum(closes, period, variant)
    raise ValueError(f"unsupported momentum type: {momentum_type!r}")


# ---------------------------------------------------------------------------
# Output formatting (step-by-step, like the platform tool)
# ---------------------------------------------------------------------------


def format_steps(result: Optional[dict], price_label: str = "价格") -> str:
    """Render a calculation result as step-by-step text (platform-tool style)."""
    if result is None:
        return "数据不足，无法计算"
    lines = []
    rtype = result["type"]
    if rtype == "simple":
        lines.append("区间涨幅动量 — 计算步骤")
        lines.append(f"当前价格 P_当前 = {result['current_price']:.4f}")
        lines.append(f"{result['period']}天前价格 P_N天前 = {result['past_price']:.4f}")
        lines.append(f"差值 = {result['diff']:.4f}")
        lines.append(f"原始动量 = 差值 / P_N天前 = {result['raw_momentum']:.4f}")
        lines.append(f"截断至4位小数 → 最终动量 = {result['final_momentum']:.4f}")
    elif rtype == "slope":
        lines.append(f"斜率动量 — 计算步骤（{price_label}）")
        lines.append(f"周期 = {result['period']}，数据点 = {len(result['log_prices'])}")
        lines.append(f"对数价格区间 = [{min(result['log_prices']):.4f}, {max(result['log_prices']):.4f}]")
        lines.append(f"OLS 等权回归：slope = {result['slope']:.6f}，intercept = {result['intercept']:.4f}")
        lines.append(f"年化收益率 = exp(slope × 250) − 1 = {result['annualized_return'] * 100:.2f}%")
        lines.append(f"SS_残差 = {result['ss_residual']:.6f}，SS_总方差 = {result['ss_total']:.6f}")
        lines.append(f"R² = {result['r_squared']:.4f}")
        lines.append(f"最终动量 = 年化 × R²（截断4位）= {result['final_momentum']:.4f}")
    elif rtype == "weighted_slope":
        variant = "V2" if result["variant"] == "v2" else "V1"
        lines.append(f"加权斜率动量({variant}) — 计算步骤（{price_label}）")
        lines.append(f"周期 = {result['period']}，权重 = linspace(1, 2)")
        lines.append(f"加权回归（权重平方）：slope = {result['slope']:.6f}，intercept = {result['intercept']:.4f}")
        lines.append(f"年化收益率 = exp(slope × 250) − 1 = {result['annualized_return'] * 100:.2f}%")
        lines.append(f"R²({variant}) = {result['r_squared']:.4f}")
        lines.append(f"最终动量 = 年化 × R²（截断4位）= {result['final_momentum']:.4f}")
    elif rtype == "rsrs":
        lines.append("RSRS 动量 — 计算步骤")
        lines.append(f"rsrs_period = {result['period']}，standardization_period = {result['standardization_period']}")
        lines.append(f"当前 RSRS = {result['current_rsrs'] if result['current_rsrs'] is not None else '无（未通过质量过滤）'}")
        lines.append(f"历史均值 = {result['mean']:.6f}，历史标准差 = {result['std']:.6f}（有效样本 {result['valid_count']}）")
        lines.append(f"Z-Score = {result['final_momentum']:.4f}")
        lines.append(f"最终动量（截断4位）= {result['final_momentum']:.4f}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Data access
# ---------------------------------------------------------------------------


def fetch_eastmoney_daily(
    code: str,
    start: str = "2017-10-01",
    end: str = "2026-08-25",
    retries: int = 8,
) -> list[dict]:
    """Fetch daily OHLC bars from Eastmoney (public, no key needed).

    Prices are raw (不复权). For momentum parity with the platform's 日线版,
    adjusted prices would be needed; raw closes are the closest public proxy.
    """
    market = 1 if code.startswith(("5", "6")) else 0
    params = {
        "secid": f"{market}.{code}",
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101",
        "fqt": "0",
        "beg": start.replace("-", ""),
        "end": end.replace("-", ""),
    }
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get?" + urllib.parse.urlencode(params)
    last_error: Optional[Exception] = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if (payload.get("data") or {}).get("klines") is None:
                raise RuntimeError("unexpected response shape")
            klines = (payload.get("data") or {}).get("klines") or []
            bars = []
            for line in klines:
                parts = line.split(",")
                pct = float(parts[8]) if parts[8] not in ("", "-") else 0.0
                bars.append(
                    {
                        "date": parts[0],
                        "open": float(parts[1]),
                        "close": float(parts[2]),
                        "high": float(parts[3]),
                        "low": float(parts[4]),
                        "pct": pct,
                    }
                )
            return bars
        except Exception as exc:  # noqa: BLE001 - retry transient network errors
            last_error = exc
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"fetch failed for {code}: {last_error}")


def load_bars_from_file(path: str) -> list[dict]:
    """Load bars from a JSON array of dicts or a CSV (date,close[,high,low])."""
    text = open(path, encoding="utf-8").read().strip()
    if path.endswith(".json") or text.startswith("["):
        data = json.loads(text)
        if not isinstance(data, list):
            raise ValueError("JSON input must be an array of bar objects")
        return data
    # CSV: header row with date,close[,high,low]
    import csv
    from io import StringIO

    rows = list(csv.DictReader(StringIO(text)))
    bars = []
    for row in rows:
        bar = {
            "date": row.get("date", ""),
            "close": float(row["close"]),
            "high": float(row["high"]) if row.get("high") else float(row["close"]),
            "low": float(row["low"]) if row.get("low") else float(row["close"]),
        }
        bars.append(bar)
    return bars


def fetch_cifang_intraday(
    code: str,
    start: str,
    end: str,
    trade_time: str = "14:30:00",
    token: Optional[str] = None,
) -> list[dict]:
    """Fetch 分时价 (等比后复权) from the platform's own momentum-tool endpoint.

    ``GET /api/data/fund_tick/list`` is what the platform's ``/tool/momentum``
    uses for 分时版 (14:30/14:50) price series. Requires a logged-in token.
    ``adjusted_price3`` is the 等比后复权 price scaled by 1000.
    """
    if not token:
        raise ValueError("cifang 数据源需要 --token（或环境变量 CIFANG_TOKEN）")
    params = urllib.parse.urlencode(
        {"codes": code, "start_date": start, "end_date": end, "trade_time": trade_time}
    )
    url = "https://www.cifangquant.com/api/data/fund_tick/list?" + params
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Cookie": f"token={token}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    rows = (payload.get("data") or {}).get(code) or []
    bars = []
    for row in rows:
        price = float(row.get("adjusted_price3") or row.get("price3") or 0) / 1000.0
        if price <= 0:
            continue
        bars.append(
            {
                "date": row.get("trade_date", ""),
                "close": price,
                "intraday_price": price,
                "high": price,
                "low": price,
            }
        )
    bars.sort(key=lambda b: b["date"])
    return bars


def fetch_cifang_daily(
    code: str,
    start: str,
    end: str,
    token: Optional[str] = None,
) -> list[dict]:
    """Fetch daily OHLC bars from the platform (``/api/data/fund_etf_hist_em``).

    Prices are raw (不复权) — parity for RSRS / 日线版 needs the platform's
    等比复权 adjustment (split/dividend events), which is not applied here.
    """
    if not token:
        raise ValueError("cifang 数据源需要 --token（或环境变量 CIFANG_TOKEN）")
    params = urllib.parse.urlencode({"start_date": start, "end_date": end})
    url = f"https://www.cifangquant.com/api/data/fund_etf_hist_em/{code}?{params}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Cookie": f"token={token}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    rows = ((payload.get("data") or {}).get("history_data")) or []
    bars = []
    for row in rows:
        close = float(row.get("close_price") or 0)
        if close <= 0:
            continue
        bars.append(
            {
                "date": row.get("trade_date", ""),
                "open": float(row.get("open_price") or close),
                "close": close,
                "high": float(row.get("high_price") or close),
                "low": float(row.get("low_price") or close),
            }
        )
    bars.sort(key=lambda b: b["date"])
    return bars


def fetch_cifang_split_events(
    codes: str,
    token: Optional[str] = None,
) -> dict:
    """Fetch 分红/份额折算 events from the platform.

    ``GET /api/data/fund-split-event`` returns, per code, a list of events:

    * ``type == 0`` — 份额折算/拆分 (share conversion). ``ratio4 = 新份额/旧份额 × 1e4``
      (e.g. 1拆4 -> 40000; 1份折0.3581份 -> 3581). 等比后复权 multiplies prices
      strictly after the event date by ``ratio4 / 1e4``.
    * ``type == 1`` — 现金分红 (cash dividend). ``ratio4 = 每股分红 × 1e4``.
      等比后复权 multiplies prices on/after the event date by
      ``last_close / (last_close - dividend)``.
    """
    if not token:
        raise ValueError("cifang 数据源需要 --token（或环境变量 CIFANG_TOKEN）")
    url = "https://www.cifangquant.com/api/data/fund-split-event?" + urllib.parse.urlencode(
        {"codes": codes}
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Cookie": f"token={token}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return (payload.get("data") or {}).get(codes) or {}


def apply_hfq_adjustment(bars: list[dict], events: list[dict]) -> list[dict]:
    """Apply the platform's 等比后复权 (hfq) adjustment to daily OHLC bars.

    Mirrors the momentum tool frontend: type 0 (份额折算/拆分) multiplies prices
    strictly after the event by the ratio; type 1 (现金分红) multiplies prices
    on/after the event by ``last_close / (last_close - dividend)``. Events
    before the first bar are skipped (they only affect earlier history).
    """
    if not bars:
        return []
    first_date = bars[0]["date"]
    adjusted = [dict(bar, hfq_factor=1.0) for bar in bars]
    for event in events:
        event_date = event.get("date", "")
        if not event_date or event_date < first_date:
            continue
        ratio = (event.get("ratio4") or 0) / 1e4
        if ratio <= 0:
            continue
        if event.get("type") == 1:
            # 现金分红: factor = last_close / (last_close - dividend)
            last_close = next(
                (bar["close"] for bar in reversed(adjusted) if bar["date"] < event_date),
                None,
            )
            if last_close is not None and last_close > ratio:
                factor = last_close / (last_close - ratio)
                for bar in adjusted:
                    if bar["date"] >= event_date:
                        bar["hfq_factor"] *= factor
        elif event.get("type") == 0:
            # 份额折算/拆分: multiply prices strictly after the event
            for bar in adjusted:
                if bar["date"] > event_date:
                    bar["hfq_factor"] *= ratio
    return [
        {
            "date": bar["date"],
            "open": bar["open"] * bar["hfq_factor"],
            "close": bar["close"] * bar["hfq_factor"],
            "high": bar["high"] * bar["hfq_factor"],
            "low": bar["low"] * bar["hfq_factor"],
        }
        for bar in adjusted
    ]


def fetch_cifang_daily_hfq(
    code: str,
    start: str,
    end: str,
    token: Optional[str] = None,
) -> list[dict]:
    """Fetch 等比后复权 daily OHLC bars from the platform (日线版/RSRS parity)."""
    bars = fetch_cifang_daily(code, start, end, token)
    events = fetch_cifang_split_events(code, token)
    if isinstance(events, dict):
        events = events.get(code) or []
    return apply_hfq_adjustment(bars, events)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


GOLD_EXAMPLE = [
    8.5660, 8.5620, 8.3830, 8.5010, 8.3960, 8.3910, 8.3610, 8.4430, 8.4250, 8.4100,
    8.6250, 8.8050, 8.8650, 8.9820, 9.0100, 9.0670, 9.0310, 8.9320, 9.0610, 9.0800,
    8.9620, 9.2370, 9.3640, 9.5510, 9.5300,
]


def run_example() -> int:
    print("平台示例验证：518880 黄金ETF，25个交易日，斜率动量（14:30 分时价，后复权）")
    result = slope_momentum(GOLD_EXAMPLE, 25)
    print(format_steps(result, "14:30:00 分时价"))
    print()
    print(f"平台参考值: slope=0.005219 intercept=2.1137 annual=268.70% R²=0.8357 momentum=2.2454")
    ok = (
        abs(result["slope"] - 0.005219) < 5e-7
        and abs(result["r_squared"] - 0.8357) < 5e-5
        and abs(result["final_momentum"] - 2.2454) < 1e-4
    )
    print(f"校验结果: {'一致 ✔' if ok else '不一致 ✘'}")
    return 0 if ok else 1


def run_calc(args: argparse.Namespace) -> int:
    if args.type not in MOMENTUM_TYPES:
        print(f"不支持的动量类型: {args.type}", file=sys.stderr)
        print("可选: " + ", ".join(MOMENTUM_TYPES), file=sys.stderr)
        return 2
    token = args.token or os.environ.get("CIFANG_TOKEN", "")
    source = args.source
    if source == "auto":
        source = "cifang" if (token and args.mode == "intraday") else "eastmoney"
    if args.csv:
        bars = load_bars_from_file(args.csv)
    elif source == "cifang":
        if args.type == "rsrs" or args.mode == "close":
            bars = fetch_cifang_daily_hfq(args.code, args.start, args.end, token)
        else:
            bars = fetch_cifang_intraday(
                args.code, args.start, args.end, args.time, token
            )
    elif args.code:
        bars = fetch_eastmoney_daily(args.code, args.start, args.end)
    else:
        print("必须提供 --code 或 --csv", file=sys.stderr)
        return 2
    closes = [float(b["close"]) for b in bars]
    highs = [float(b.get("high") or b["close"]) for b in bars]
    lows = [float(b.get("low") or b["close"]) for b in bars]
    price_label = "收盘价"
    if args.mode == "intraday":
        # intraday 14:30/14:50 series are required for exact 分时版 parity;
        # approximate with closes unless the input file provides intraday_price
        intraday = [b.get("intraday_price") for b in bars]
        if all(v is not None for v in intraday):
            closes = [float(v) for v in intraday]
            highs = list(closes)
            lows = list(closes)
            price_label = f"{args.time} 分时价"
        else:
            print("提示: 分时版需要 14:30/14:50 分钟价，当前用收盘价近似（可提供带 intraday_price 列的 CSV/JSON）",
                  file=sys.stderr)
            price_label = "收盘价(近似分时)"
    if args.current_price:
        # 平台分时版：历史分时价 + 最后一天实时价，然后取最近 period 个点
        closes.append(args.current_price)
        highs.append(args.current_price)
        lows.append(args.current_price)
    if args.type != "rsrs":
        closes = closes[-args.period:]
        highs = highs[-args.period:]
        lows = lows[-args.period:]
    kwargs = {}
    if args.type == "rsrs":
        kwargs["highs"] = highs
        kwargs["lows"] = lows
    result = compute_momentum(args.type, closes, args.period, **kwargs)
    print(format_steps(result, price_label))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="momentum_calcs",
        description="次方量化动量计算逻辑的本地复现（与平台 /tool/momentum 逐位对齐）",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("example", help="验证黄金ETF 25日斜率动量示例")

    calc = sub.add_parser("calc", help="计算指定ETF或本地数据的动量")
    calc.add_argument("--code", help="ETF代码，如 518880")
    calc.add_argument("--csv", help="本地价格文件（CSV/JSON，含 date,close[,high,low]）")
    calc.add_argument("--period", type=int, default=25, help="动量周期（默认25）")
    calc.add_argument("--type", default="slope", choices=MOMENTUM_TYPES, help="动量类型")
    calc.add_argument("--mode", choices=["close", "intraday"], default="close", help="价格口径")
    calc.add_argument("--time", default="14:30:00", help="分时版时间点（默认14:30:00）")
    calc.add_argument("--start", default="2017-10-01", help="取数开始日期")
    calc.add_argument("--end", default="2026-08-25", help="取数结束日期")
    calc.add_argument(
        "--source",
        choices=["auto", "cifang", "eastmoney"],
        default="auto",
        help="数据源：cifang 用平台自身接口（分时版精确复权），eastmoney 用东财日线",
    )
    calc.add_argument(
        "--token",
        default="",
        help="次方量化登录 token（也可用环境变量 CIFANG_TOKEN）",
    )
    calc.add_argument(
        "--current-price",
        type=float,
        default=None,
        help="最后一天实时价（平台分时版最后一天用实时价，接口当天数据可能缺失）",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "example":
        return run_example()
    return run_calc(args)


if __name__ == "__main__":
    sys.exit(main())
