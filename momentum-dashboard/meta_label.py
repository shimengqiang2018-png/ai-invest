#!/usr/bin/env python3
"""元标签（Meta-Labeling）—— 给轮动主信号当"裁判"。

主模型（RSRS 轮动）照旧产生"换入标的 X"的信号；元模型只回答一个问题：
"这次信号值不值得执行"（P(持有 X 到下一次调仓为正收益)）。

数据管线：
  1. 历史重放：按月频检查日逐日评估动量信号（与回测引擎同口径），
     记录每次 buy/switch 信号的标的、特征与真实持有收益；
  2. 特征：RSRS 分/斜率/R²/领先幅度/波动率比/量比/RSI/均线距离/
     金叉/池内通过率/距月末天数；
  3. 标签：信号日收盘 → 下一次调仓日收盘的收益是否为正；
  4. 模型：逻辑回归（纯 numpy），Purged K-Fold + Embargo 交叉验证
     （避免相邻样本重叠泄漏），输出 AUC/准确率/阈值分析/特征权重。

输出可直接用于"信号强时全仓、弱信号半仓或放弃"的仓位决策。
"""

from __future__ import annotations

import calendar
import math
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from tools.momentum_core import (
        MomentumConfig,
        evaluate_momentum_signal,
        select_rotation_target,
    )
    from tools.momentum_etf_backtest import fetch_kline
except ModuleNotFoundError as exc:  # 直接运行时的兜底
    if exc.name not in {"tools", "tools.momentum_core", "tools.momentum_etf_backtest"}:
        raise
    from momentum_core import (
        MomentumConfig,
        evaluate_momentum_signal,
        select_rotation_target,
    )
    from momentum_etf_backtest import fetch_kline

try:
    import numpy as np
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("元标签需要 numpy（conda 环境已自带）") from exc

__all__ = ["run_meta_label"]

FEATURE_NAMES = [
    "rsrs",
    "slope",
    "r2",
    "lead",
    "vol_ratio",
    "volume_ratio",
    "rsi",
    "above_ma",
    "golden_cross",
    "breadth",
    "price_ma_dist",
    "days_to_month_end",
]


def _generate_check_dates(all_dates, actual_start, actual_end, freq="monthly"):
    """与回测引擎同口径的检查日生成。"""
    in_range = [d for d in all_dates if actual_start <= d <= actual_end]
    if freq == "weekly":
        week_last = {}
        for d in sorted(in_range):
            dt = datetime.strptime(d, "%Y-%m-%d")
            week_last[dt.isocalendar()[:2]] = d
        return sorted(week_last.values())
    if freq == "biweekly":
        weekly = _generate_check_dates(all_dates, actual_start, actual_end, "weekly")
        return [weekly[i] for i in range(0, len(weekly), 2)]
    if freq == "monthly":
        month_last = {}
        for d in sorted(in_range):
            month_last[d[:7]] = d
        return sorted(month_last.values())
    return sorted(in_range)


def _features(target, snaps, signal_date):
    """从目标信号快照 + 全池快照提取特征（与 FEATURE_NAMES 对齐）。"""
    m = target.metrics
    scores = sorted((s.raw_rsrs_score for s in snaps), reverse=True)
    lead = scores[0] - scores[1] if len(scores) > 1 else 0.0
    breadth = sum(1 for s in snaps if s.passed) / len(snaps) if snaps else 0.0
    close = m.get("close")
    ma = m.get("ma")
    price_ma_dist = (close - ma) / ma if close and ma else 0.0
    dt = datetime.strptime(signal_date, "%Y-%m-%d")
    last_day = calendar.monthrange(dt.year, dt.month)[1]
    return [
        float(target.raw_rsrs_score),
        float(target.slope_annual_pct or 0.0) / 100.0,
        float(target.r_squared or 0.0),
        float(lead),
        float(m.get("volatility_ratio") or 0.0),
        float(m.get("volume_ratio") or 0.0),
        float(m.get("rsi") or 0.0),
        1.0 if m.get("above_ma") else 0.0,
        1.0 if m.get("golden_cross") else 0.0,
        float(breadth),
        float(price_ma_dist),
        float(last_day - dt.day),
    ]


def _replay(
    pool_codes,
    freq="monthly",
    switch_buffer=1.5,
    momentum=25,
    start="2013-01-01",
    warmup=260,
    progress=None,
):
    """历史重放：记录每次 buy/switch 信号的特征与持有收益。"""
    if progress:
        progress(f"拉取 {len(pool_codes)} 只标的 K 线…")
    klines = {code: fetch_kline(code, count=2000) for code in pool_codes}
    idx_map = {
        code: {k["date"]: i for i, k in enumerate(klines[code])}
        for code in pool_codes
    }
    ref_dates = sorted(k["date"] for k in klines[pool_codes[0]])
    check_dates = _generate_check_dates(
        ref_dates, start, ref_dates[-1], freq
    )
    config = MomentumConfig(rsrs_period=momentum, ma_period=MomentumConfig().ma_period)
    samples = []
    holding = None

    for j, d in enumerate(check_dates):
        if any(idx_map[c].get(d) is None or idx_map[c][d] < warmup for c in pool_codes):
            continue
        snaps = []
        for code in pool_codes:
            try:
                snaps.append(
                    evaluate_momentum_signal(
                        code, tuple(klines[code]), idx_map[code][d], config
                    )
                )
            except Exception:
                continue
        if len(snaps) < 2:
            continue
        rotation = select_rotation_target(holding, snaps, switch_buffer)
        if rotation["action"] in ("buy", "switch") and rotation["target"]:
            t = rotation["target"]
            next_d = check_dates[j + 1] if j + 1 < len(check_dates) else None
            close_now = t.metrics.get("close")
            close_next = None
            if next_d:
                idx_next = idx_map[t.code].get(next_d)
                if idx_next is not None:
                    close_next = klines[t.code][idx_next]["close"]
                else:
                    # 下一检查日该标的缺价：取此前最近的收盘价
                    for k in range(idx_map[t.code].get(d, 0) + 1, len(klines[t.code])):
                        if klines[t.code][k]["date"] <= next_d:
                            close_next = klines[t.code][k]["close"]
                        else:
                            break
            if close_now and close_next:
                ret = (close_next / close_now - 1) * 100
                samples.append(
                    {
                        "date": d,
                        "code": t.code,
                        "features": _features(t, snaps, d),
                        "label": 1 if ret > 0 else 0,
                        "forward_return_pct": round(ret, 3),
                    }
                )
            holding = t.code
        elif rotation["action"] == "liquidate":
            holding = None
        if progress and j % 40 == 0:
            progress(f"重放中 {j + 1}/{len(check_dates)} 个检查日，已收集 {len(samples)} 个信号样本")
    return samples


def _logistic_fit(X, y, l2=0.1, iters=3000, lr=0.08):
    """L2 正则逻辑回归（梯度下降）。"""
    n, d = X.shape
    w = np.zeros(d)
    b = 0.0
    for _ in range(iters):
        z = np.clip(X @ w + b, -30, 30)
        p = 1.0 / (1.0 + np.exp(-z))
        grad_w = X.T @ (p - y) / n + l2 * w
        grad_b = float(np.mean(p - y))
        w -= lr * grad_w
        b -= lr * grad_b
    return w, b


def _predict_proba(X, w, b):
    z = np.clip(X @ w + b, -30, 30)
    return 1.0 / (1.0 + np.exp(-z))


def _auc(y, p):
    order = np.argsort(p)
    ranks = np.empty(len(y))
    ranks[order] = np.arange(1, len(y) + 1)
    pos = y == 1
    n_pos = int(pos.sum())
    n_neg = int((~pos).sum())
    if n_pos == 0 or n_neg == 0:
        return None
    return float((ranks[pos].sum() - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg))


def _purged_folds(dates, k=5, embargo_days=15):
    """按时序切 K 折，返回 (train_idx, test_idx)；训练集剔除测试折前后 embargo 窗。"""
    n = len(dates)
    bounds = [int(round(n * i / k)) for i in range(k + 1)]
    folds = []
    for f in range(k):
        test_idx = list(range(bounds[f], bounds[f + 1]))
        test_start = datetime.strptime(dates[test_idx[0]], "%Y-%m-%d")
        test_end = datetime.strptime(dates[test_idx[-1]], "%Y-%m-%d")
        lo = (test_start - timedelta(days=embargo_days)).strftime("%Y-%m-%d")
        hi = (test_end + timedelta(days=embargo_days)).strftime("%Y-%m-%d")
        train_idx = [
            i
            for i in range(n)
            if i not in set(test_idx) and not (lo <= dates[i] <= hi)
        ]
        folds.append((train_idx, test_idx))
    return folds


def run_meta_label(
    pool_codes=("518880", "513100", "159915", "510300"),
    freq="monthly",
    switch_buffer=1.5,
    momentum=25,
    k_folds=5,
    embargo_days=15,
    progress=None,
) -> dict:
    """跑一遍元标签：重放 → 特征 → Purged CV 逻辑回归 → 阈值分析。"""
    samples = _replay(
        list(pool_codes),
        freq=freq,
        switch_buffer=switch_buffer,
        momentum=momentum,
        progress=progress,
    )
    if len(samples) < 30:
        return {
            "error": f"有效信号样本仅 {len(samples)} 个（需 ≥30），可换更高频或放宽预热",
            "n_samples": len(samples),
        }
    dates = [s["date"] for s in samples]
    X_raw = np.array([s["features"] for s in samples], dtype=float)
    y = np.array([s["label"] for s in samples], dtype=float)
    rets = np.array([s["forward_return_pct"] for s in samples], dtype=float)
    mu = X_raw.mean(axis=0)
    sd = X_raw.std(axis=0) + 1e-9
    X = (X_raw - mu) / sd

    # ── Purged K-Fold + Embargo 交叉验证 ──
    preds = np.zeros(len(samples))
    for train_idx, test_idx in _purged_folds(dates, k_folds, embargo_days):
        if len(train_idx) < 10 or len(set(y[train_idx])) < 2:
            continue
        w, b = _logistic_fit(X[train_idx], y[train_idx])
        preds[test_idx] = _predict_proba(X[test_idx], w, b)
    valid = (preds > 0) | (y == 1)
    pv = preds[valid]
    yv = y[valid]
    auc = _auc(yv, pv)
    pred_bin = (pv >= 0.5).astype(int)
    tp = int(((pred_bin == 1) & (yv == 1)).sum())
    fp = int(((pred_bin == 1) & (yv == 0)).sum())
    tn = int(((pred_bin == 0) & (yv == 0)).sum())
    fn = int(((pred_bin == 0) & (yv == 1)).sum())
    acc = (tp + tn) / max(1, len(pv))
    prec = tp / max(1, tp + fp)
    rec = tp / max(1, tp + fn)

    # ── 全量拟合权重（标准化系数，可解释性）──
    w_all, b_all = _logistic_fit(X, y)
    weights = {
        name: round(float(w_all[i]), 3) for i, name in enumerate(FEATURE_NAMES)
    }

    # ── 阈值分析：P≥t 才执行时的样本量 / 胜率 / 平均收益 ──
    threshold_rows = []
    base_win = float(y.mean())
    base_avg = float(rets.mean())
    for t in (0.5, 0.55, 0.6, 0.65, 0.7, 0.75):
        keep = pv >= t
        n_keep = int(keep.sum())
        if n_keep >= 5:
            threshold_rows.append(
                {
                    "threshold": t,
                    "trades": n_keep,
                    "share": round(n_keep / max(1, len(pv)), 3),
                    "win_rate": round(float(yv[keep].mean()), 3),
                    "avg_return_pct": round(float(rets[valid][keep].mean()), 2),
                }
            )

    # ── 可读结论 ──
    interpretation = "元标签区分度不足（AUC 偏低），不建议据此调整仓位"
    best_row = max(threshold_rows, key=lambda r: r["win_rate"]) if threshold_rows else None
    if auc is not None and auc >= 0.58 and best_row and best_row["win_rate"] > base_win + 0.05:
        interpretation = (
            f"有区分度：取 P≥{best_row['threshold']} 时胜率 "
            f"{best_row['win_rate']:.0%}（全量 {base_win:.0%}），"
            f"样本 {best_row['trades']} 笔、平均收益 {best_row['avg_return_pct']}%"
        )

    return {
        "pool": list(pool_codes),
        "freq": freq,
        "switch_buffer": switch_buffer,
        "momentum": momentum,
        "k_folds": k_folds,
        "embargo_days": embargo_days,
        "n_samples": len(samples),
        "date_range": [dates[0], dates[-1]],
        "base_win_rate": round(base_win, 3),
        "base_avg_return_pct": round(base_avg, 2),
        "features": FEATURE_NAMES,
        "weights": weights,
        "cv": {
            "auc": round(auc, 3) if auc is not None else None,
            "accuracy": round(acc, 3),
            "precision": round(prec, 3),
            "recall": round(rec, 3),
            "tp": tp,
            "fp": fp,
            "tn": tn,
            "fn": fn,
            "n_folds": k_folds,
            "embargo_days": embargo_days,
        },
        "threshold_analysis": threshold_rows,
        "interpretation": interpretation,
    }
