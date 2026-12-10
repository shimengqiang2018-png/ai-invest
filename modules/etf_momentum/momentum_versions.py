#!/usr/bin/env python3
"""Multi-version momentum engine for the dashboard's scanner and backtest.

The legacy scanner/backtest rank candidates by the project's own
``momentum_core`` RSRS score (annualized slope x R^2). This module lets the
same pipeline rank by any of the cifangquant (次方量化) momentum versions:

    legacy            项目原有 RSRS（年化斜率 × R²）—— 保持默认行为
    simple            区间涨幅 (P_t − P_{t−N}) / P_{t−N}
    slope             斜率（等权 OLS on ln(P)，momentum = annualized × R²）
    weighted_slope    加权斜率 V1（权重 linspace(1,2)，R² 用 w，不夹紧）
    weighted_slope_v2 加权斜率 V2（R² 用 w²，夹紧到 [0,1]）
    rsrs              RSRS Z-Score（High~Low 回归，历史标准化）
    *_close / 分时版   计算数学完全相同，只差价格序列（日线 vs 14:30/14:50）
                      —— 本引擎统一用日线，分时版待接入分钟数据后可用

Integration: build the legacy ``SignalSnapshot`` as usual, then call
``apply_version_to_snapshot()`` to swap the ranking score and re-derive the
pass/strength fields. Downstream ranking, hysteresis rotation, position sizing
and reporting stay untouched.

Zero external dependencies (stdlib only).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

# Allow `python modules/etf_momentum/momentum_versions.py` (repo root on path).
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path

    _REPO_ROOT = _Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in _sys.path:
        _sys.path.insert(0, str(_REPO_ROOT))

from modules.etf_momentum.momentum_calcs import compute_momentum  # noqa: E402
from modules.etf_momentum.momentum_core import (  # noqa: E402
    MomentumConfig,
    SignalSnapshot,
)


# 平台动量类型（momentum_calcs 枚举）→ 中文名
PLATFORM_TYPES = {
    "simple": "区间涨幅",
    "slope": "斜率",
    "weighted_slope": "加权斜率",
    "weighted_slope_v2": "加权斜率-V2",
    "rsrs": "RSRS",
}

# 全部可选版本（含日线/分时版别名与旧版）
VERSION_TYPES = {
    "legacy": "原版 RSRS（年化斜率×R²）",
    "simple": "区间涨幅",
    "rsrs": "RSRS",
    "slope": "斜率",
    "weighted_slope": "加权斜率",
    "weighted_slope_v2": "加权斜率-V2",
    "simple_close": "区间涨幅(日线)",
    "slope_close": "斜率(日线)",
    "weighted_slope_close": "加权斜率(日线)",
    "weighted_slope_close_v2": "加权斜率-V2(日线)",
}

# 别名：平台 UI 用的分时版名（数学同 _close，日线数据下等价）
_ALIASES = {
    "区间涨幅": "simple",
    "区间涨幅(分时版)": "simple",
    "RSRS动量": "rsrs",
    "RSRS": "rsrs",
    "斜率": "slope",
    "斜率(分时版)": "slope",
    "加权斜率": "weighted_slope",
    "加权斜率(分时版)": "weighted_slope",
    "加权斜率-V2": "weighted_slope_v2",
    "加权斜率(分时版)-V2": "weighted_slope_v2",
    "legacy": "legacy",
    "原版": "legacy",
    "原版RSRS": "legacy",
}


def parse_momentum_type(raw: Optional[str]) -> str:
    """Normalize a user-supplied momentum type to a canonical key."""
    if not raw:
        return "legacy"
    key = str(raw).strip()
    if key in VERSION_TYPES:
        return key
    if key in _ALIASES:
        return _ALIASES[key]
    # 平台枚举的 _close 变体已包含在 VERSION_TYPES；分时版裸名直接映射
    if key in PLATFORM_TYPES:
        return key
    raise ValueError(
        f"未知动量版本: {raw!r}（可选: {', '.join(VERSION_TYPES)}）"
    )


def version_label(momentum_type: str) -> str:
    return VERSION_TYPES.get(momentum_type, momentum_type)


def _compute_version_result(
    bars,
    index: int,
    momentum_type: str,
    period: int,
    price_series: Optional[dict] = None,
) -> Optional[dict]:
    """Causal momentum result dict at ``index`` (uses bars[:index+1] only).

    ``price_series`` 为 {date: price} 时，用该价格替换对应日期的收盘价
    （分时版：历史用 14:30/14:50 存档价，最后一天用实时价）。
    """
    available = bars[: index + 1]
    if not available:
        return None
    if price_series:
        closes = [
            float(price_series.get(bar["date"], bar["close"])) for bar in available
        ]
    else:
        closes = [float(bar["close"]) for bar in available]
    highs = [float(bar.get("high") or bar["close"]) for bar in available]
    lows = [float(bar.get("low") or bar["close"]) for bar in available]
    kwargs = {}
    if momentum_type == "rsrs":
        kwargs["highs"] = highs
        kwargs["lows"] = lows
    return compute_momentum(momentum_type, closes, period, **kwargs)


def version_momentum_score(
    bars,
    index: int,
    momentum_type: str,
    period: int,
    price_series: Optional[dict] = None,
) -> Optional[float]:
    """Causal momentum score at ``index`` (uses bars[:index+1] only)."""
    result = _compute_version_result(bars, index, momentum_type, period, price_series)
    if result is None:
        return None
    return float(result["final_momentum"])


def apply_version_to_snapshot(
    snapshot: SignalSnapshot,
    bars,
    momentum_type: str,
    period: int,
    *,
    threshold: float = 0.0,
    config: MomentumConfig = MomentumConfig(),
    price_series: Optional[dict] = None,
) -> SignalSnapshot:
    """Swap a snapshot's ranking score to the requested momentum version.

    Keeps the legacy five-condition framework (MA20 / volatility / volume /
    RSI / formal history), but replaces condition one (momentum sign) with
    ``version score > threshold`` and re-derives strength.
    """
    canonical = parse_momentum_type(momentum_type)
    if canonical == "legacy":
        return snapshot
    result = _compute_version_result(
        bars, len(bars) - 1, canonical, period, price_series=price_series
    )
    score = float(result["final_momentum"]) if result else 0.0
    # 斜率/R² 同步替换为当前动量版本的值（slope/weighted_slope 类才含这两个字段）
    slope_annual_pct = snapshot.slope_annual_pct
    r_squared = snapshot.r_squared
    if result is not None and "annualized_return" in result and "r_squared" in result:
        slope_annual_pct = float(result["annualized_return"]) * 100
        r_squared = float(result["r_squared"])
    metrics = dict(snapshot.metrics)
    formal = bool(metrics.get("formal", True))
    momentum_ok = score > threshold
    passed = (
        formal
        and momentum_ok
        and bool(metrics.get("above_ma", False))
        and bool(metrics.get("volatility_ok", False))
        and bool(metrics.get("volume_ok", False))
        and bool(metrics.get("rsi_ok", False))
    )
    golden_cross = bool(
        passed
        and metrics.get("ma60") is not None
        and metrics.get("close") is not None
        and metrics["close"] > metrics["ma"] > metrics["ma60"]
    )
    strength = (
        "strong"
        if golden_cross and score >= config.strong_score_min
        else "medium"
        if passed
        else "none"
    )
    if metrics.get("above_ma") and score >= config.strong_score_min:
        trend_strength = "强势"
    elif not metrics.get("above_ma") or score < 0:
        trend_strength = "弱势"
    else:
        trend_strength = "中性"
    metrics.update(
        {
            "momentum_type": canonical,
            "display_rsrs_score": score,
            "rsrs_ok": momentum_ok,
        }
    )
    return replace(
        snapshot,
        raw_rsrs_score=score,
        slope_annual_pct=slope_annual_pct,
        r_squared=r_squared,
        signal_strength=strength,
        passed=passed,
        trend_strength=trend_strength,
        metrics=metrics,
    )


def version_scores_for_bars(bars, momentum_type: str, period: int) -> list[Optional[float]]:
    """Compute the version momentum series aligned to each bar index (causal)."""
    canonical = parse_momentum_type(momentum_type)
    if canonical == "legacy":
        return []
    return [
        version_momentum_score(bars, i, canonical, period)
        for i in range(len(bars))
    ]
