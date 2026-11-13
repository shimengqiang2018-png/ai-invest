#!/usr/bin/env python3
"""固定池滚动参数优化（walk-forward）—— best4 等固定 ETF 池。

需求背景：未来是不确定的。不在一段固定的历史上一次选最优参数，而是把历史
切成不重叠 train/test 折：每折在 train 段从参数网格里选最优（只优化动量周期 /
频率 / 换仓迟滞，池子固定），test 段用选中参数跑样本外（模拟实盘），step 滚动
重复，体现"前段优化 → 后段实盘 → 再优化"的滚动过程。

输出：
  1. 每折选中参数与 train 评分 → 参数漂移序列；
  2. 每个参数组合的样本外绩效与选中次数；
  3. 跟随策略（每折 train 选优 → test 实盘拼接）的样本外绩效。

与 tools/walk_forward.py 的区别：候选不是"全区间枚举 top-K 组合"，而是
固定池 × 参数网格（momentum/freq/switch_buffer），搜索空间小、过拟合面小。
"""

from __future__ import annotations

import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from tools.momentum_etf_backtest import ETF_POOL, fetch_kline, run_backtest
    from tools.walk_forward import concat_fold_returns, generate_folds
    from tools.multiple_testing import (
        deflated_sharpe_ratio,
        return_stats,
        significance_label,
    )
except ModuleNotFoundError as exc:  # 直接运行 / 其它环境导入时的兜底
    if exc.name not in {
        "tools",
        "tools.momentum_etf_backtest",
        "tools.walk_forward",
        "tools.multiple_testing",
    }:
        raise
    from momentum_etf_backtest import ETF_POOL, fetch_kline, run_backtest
    from walk_forward import concat_fold_returns, generate_folds
    from multiple_testing import (
        deflated_sharpe_ratio,
        return_stats,
        significance_label,
    )

__all__ = ["build_parameter_grid", "run_fixed_pool_walkforward"]


def build_parameter_grid(
    codes: list[str],
    momentum_grid,
    freq_grid,
    switch_grid,
) -> list[dict]:
    """生成固定池 × 参数网格的候选集（每个候选带独立 freq/switch_buffer）。"""
    candidates = []
    for momentum in momentum_grid:
        for freq in freq_grid:
            for switch_buffer in switch_grid:
                candidates.append(
                    {
                        "codes": list(codes),
                        "momentum": int(momentum),
                        "freq": freq,
                        "switch_buffer": float(switch_buffer),
                        "label": f"m{int(momentum)}|{freq}|sb{switch_buffer}",
                    }
                )
    return candidates


def _geom_annual(total_pct: float, total_days: float) -> float:
    """几何总收益 + 自然日数 → 年化百分比。"""
    total = 1 + total_pct / 100
    if total <= 0 or total_days <= 0:
        return float("nan")
    return (total ** (365.25 / total_days) - 1) * 100


def _run_fixed_pool(
    candidates: list[dict],
    train_months: int,
    test_months: int,
    step_months: int,
    select_metric: str,
    switch_threshold: float = 0.0,
    progress=None,
) -> dict:
    all_codes = sorted({c for cand in candidates for c in cand["codes"]})
    if progress:
        progress(f"拉取 {len(all_codes)} 只标的 K 线…")
    market_data = {code: fetch_kline(code, count=2000) for code in all_codes}

    common_start = max(k[0]["date"] for k in market_data.values())
    common_end = min(k[-1]["date"] for k in market_data.values())
    folds = generate_folds(
        common_start, common_end, train_months, test_months, step_months
    )
    if len(folds) < 2:
        return {"folds": [], "error": "数据不足以生成至少 2 个 walk-forward 折"}

    def _run(cand, start, end, include_bench=False):
        pool = {c: ETF_POOL.get(c, c) for c in cand["codes"]}
        return run_backtest(
            pool=pool,
            start_date=start,
            end_date=end,
            freq=cand["freq"],
            momentum_period=cand["momentum"],
            switch_buffer=cand["switch_buffer"],
            include_bench=include_bench,
            quiet=True,
            market_data=market_data,
        )

    oos: dict[str, dict] = {
        cand["label"]: {
            "cand": cand,
            "fold_returns_pct": [],
            "fold_daily_navs": [],
            "fold_days": 0,
            "selected_count": 0,
        }
        for cand in candidates
    }
    follow_returns_pct: list[float] = []
    follow_bench_pct: list[float] = []
    follow_daily_navs: list[list] = []
    follow_days = 0
    follow_th_returns_pct: list[float] = []
    follow_th_bench_pct: list[float] = []
    follow_th_daily_navs: list[list] = []
    follow_th_days = 0
    current_label = None
    switches = 0
    thresholded_sequence: list[str] = []
    fold_records: list[dict] = []

    for i, (train_start, train_end, test_end) in enumerate(folds):
        # ── train 段：全部候选跑一遍，选 select_metric 最优 ──
        if progress:
            progress(
                f"折 {i + 1}/{len(folds)}：train {train_start[:7]}~{train_end[:7]} "
                f"跑 {len(candidates)} 组参数选优…"
            )
        scores: dict[str, float] = {}
        best_label, best_score = None, -math.inf
        for cand in candidates:
            r = _run(cand, train_start, train_end)
            perf = (r or {}).get("performance") or {}
            score = perf.get(select_metric, -math.inf)
            scores[cand["label"]] = score
            if score is not None and score > best_score:
                best_score, best_label = score, cand["label"]
        # 切换门槛：只有新最优比当前参数显著更优才切换，否则保持当前参数
        if current_label is None:
            chosen_label = best_label
        else:
            cur_score = scores.get(current_label, -math.inf)
            if cur_score is None:
                cur_score = -math.inf
            chosen_label = (
                best_label
                if best_score - cur_score >= switch_threshold
                else current_label
            )
        if chosen_label != current_label:
            switches += 1
        current_label = chosen_label
        thresholded_sequence.append(current_label)
        best_cand = next((c for c in candidates if c["label"] == best_label), None)
        if progress:
            progress(
                f"折 {i + 1}/{len(folds)}：train 最优 {best_label} "
                f"（{select_metric}={best_score:.3f}），执行 {current_label}，测试段样本外…"
            )

        # ── test 段：每个候选都验证一次；naive 跟随用 best，带门槛跟随用 current ──
        follow_r = None
        follow_th_r = None
        for cand in candidates:
            r = _run(cand, train_end, test_end, include_bench=True)
            if not r or "performance" not in r:
                continue
            perf = r["performance"]
            rec = oos[cand["label"]]
            rec["fold_returns_pct"].append(perf.get("total_return_pct", 0.0))
            nav = r.get("daily_nav") or []
            rec["fold_daily_navs"].append(nav)
            if nav:
                rec["fold_days"] += len(nav) - 1
            if cand["label"] == best_label:
                rec["selected_count"] += 1
                follow_r = r
            if cand["label"] == current_label:
                follow_th_r = r

        if follow_r is not None:
            p = follow_r["performance"]
            follow_returns_pct.append(p.get("total_return_pct", 0.0))
            follow_bench_pct.append(p.get("benchmark_equal_weight_pct", 0.0))
            nav = follow_r.get("daily_nav") or []
            follow_daily_navs.append(nav)
            if nav:
                follow_days += len(nav) - 1
        if follow_th_r is not None:
            p = follow_th_r["performance"]
            follow_th_returns_pct.append(p.get("total_return_pct", 0.0))
            follow_th_bench_pct.append(p.get("benchmark_equal_weight_pct", 0.0))
            nav = follow_th_r.get("daily_nav") or []
            follow_th_daily_navs.append(nav)
            if nav:
                follow_th_days += len(nav) - 1

        fold_records.append(
            {
                "train": f"{train_start}~{train_end}",
                "test": f"{train_end}~{test_end}",
                "selected": best_label,
                "executed": current_label,
                "selected_momentum": best_cand["momentum"] if best_cand else None,
                "selected_freq": best_cand["freq"] if best_cand else None,
                "selected_switch_buffer": (
                    best_cand["switch_buffer"] if best_cand else None
                ),
                "selected_score": round(best_score, 3),
            }
        )

    # ── 汇总每个候选的样本外绩效 ──
    for label, rec in oos.items():
        fr = rec["fold_returns_pct"]
        n = len(fr)
        total_pct = 0.0
        if n:
            prod = 1.0
            for r in fr:
                prod *= 1 + r / 100
            total_pct = (prod - 1) * 100
        rec["oos_total_pct"] = total_pct
        rec["oos_annual_pct"] = _geom_annual(total_pct, rec["fold_days"])
        rets = concat_fold_returns(rec["fold_daily_navs"])
        stats = return_stats(rets)
        rec["oos_sharpe"] = (
            (stats["sr"] * math.sqrt(252)) if stats["sr"] is not None else None
        )
        rec["n_folds"] = n
        rec["n_obs"] = stats["n"]

    ranked = sorted(oos.items(), key=lambda kv: kv[1]["oos_total_pct"], reverse=True)
    for rank, (label, rec) in enumerate(ranked, 1):
        rec["oos_rank"] = rank

    # ── PBO（回测过拟合概率，López de Prado Ch14 CSCV）──
    # 把折切成 train/test 两个互补子集，看"train 最优参数"在 test 里是否排名垫底。
    pbo = None
    n_folds_p = len(folds)
    if n_folds_p >= 4:
        import itertools
        import random

        matrix = []
        valid_labels = []
        for cand in candidates:
            fr = oos[cand["label"]]["fold_returns_pct"]
            if len(fr) == n_folds_p:
                matrix.append(fr)
                valid_labels.append(cand["label"])
        if len(valid_labels) >= 2:
            n_strategies = len(valid_labels)
            half = n_folds_p // 2
            partitions = list(itertools.combinations(range(n_folds_p), half))
            if len(partitions) > 400:
                partitions = random.Random(42).sample(partitions, 400)
            overfit_cases = 0
            oos_ranks = []
            for s_tuple in partitions:
                s_set = set(s_tuple)
                test_idx = [i for i in range(n_folds_p) if i not in s_set]
                train_mean = [
                    sum(matrix[j][i] for i in s_set) / len(s_set)
                    for j in range(n_strategies)
                ]
                best_j = max(range(n_strategies), key=lambda j: train_mean[j])
                test_mean = [
                    sum(matrix[j][i] for i in test_idx) / len(test_idx)
                    for j in range(n_strategies)
                ]
                rank = 1 + sum(1 for v in test_mean if v > test_mean[best_j])
                oos_ranks.append(rank)
                if rank > n_strategies / 2:
                    overfit_cases += 1
            pbo = {
                "pbo_probability": round(overfit_cases / len(partitions), 3),
                "overfit_cases": overfit_cases,
                "n_partitions": len(partitions),
                "n_folds": n_folds_p,
                "n_strategies": n_strategies,
                "median_oos_rank": (
                    round(sorted(oos_ranks)[len(oos_ranks) // 2], 2)
                    if oos_ranks
                    else None
                ),
            }

    # ── 跟随策略样本外绩效 ──
    follow_total = follow_bench_total = 0.0
    if follow_returns_pct:
        prod = prod_b = 1.0
        for r, b in zip(follow_returns_pct, follow_bench_pct):
            prod *= 1 + r / 100
            prod_b *= 1 + b / 100
        follow_total = (prod - 1) * 100
        follow_bench_total = (prod_b - 1) * 100
    follow_rets = concat_fold_returns(follow_daily_navs)
    follow_stats = return_stats(follow_rets)

    # ── 参数漂移摘要 ──
    selected_params = [
        (f["selected_momentum"], f["selected_freq"], f["selected_switch_buffer"])
        for f in fold_records
    ]
    drift = {
        "sequence": [f["selected"] for f in fold_records],
        "sequence_thresholded": thresholded_sequence,
        "distinct": len({p for p in selected_params if p[0] is not None}),
        "first": list(selected_params[0]) if selected_params else None,
        "last": list(selected_params[-1]) if selected_params else None,
    }

    # 跟随策略 DSR：样本外收益序列按双周降采样，多重比较校正 N=候选数
    follow_dsr = None
    if follow_stats.get("n", 0) >= 4 and follow_stats.get("sr") is not None:
        try:
            _dsr = deflated_sharpe_ratio(
                follow_stats["sr"],
                len(candidates),
                follow_stats.get("skew", 0.0),
                follow_stats.get("kurt", 3.0),
                follow_stats["n"],
            )
            follow_dsr = {
                "dsr_prob": round(_dsr["prob"], 3),
                "significance_label": significance_label(_dsr["prob"]),
                "sr_period": round(follow_stats["sr"], 4),
                "skew": round(follow_stats.get("skew", 0.0), 3),
                "kurt": round(follow_stats.get("kurt", 3.0), 3),
                "n_obs": follow_stats["n"],
                "trials": len(candidates),
            }
        except Exception:  # noqa: BLE001 - DSR 是提示性指标
            follow_dsr = None

    # ── 带门槛跟随策略：只有新最优显著更优才切换 ──
    follow_th_total = follow_th_bench_total = 0.0
    if follow_th_returns_pct:
        prod = prod_b = 1.0
        for r, b in zip(follow_th_returns_pct, follow_th_bench_pct):
            prod *= 1 + r / 100
            prod_b *= 1 + b / 100
        follow_th_total = (prod - 1) * 100
        follow_th_bench_total = (prod_b - 1) * 100
    follow_th_rets = concat_fold_returns(follow_th_daily_navs)
    follow_th_stats = return_stats(follow_th_rets)
    follow_th_dsr = None
    if follow_th_stats.get("n", 0) >= 4 and follow_th_stats.get("sr") is not None:
        try:
            _dsr = deflated_sharpe_ratio(
                follow_th_stats["sr"],
                len(candidates),
                follow_th_stats.get("skew", 0.0),
                follow_th_stats.get("kurt", 3.0),
                follow_th_stats["n"],
            )
            follow_th_dsr = {
                "dsr_prob": round(_dsr["prob"], 3),
                "significance_label": significance_label(_dsr["prob"]),
                "sr_period": round(follow_th_stats["sr"], 4),
                "skew": round(follow_th_stats.get("skew", 0.0), 3),
                "kurt": round(follow_th_stats.get("kurt", 3.0), 3),
                "n_obs": follow_th_stats["n"],
                "trials": len(candidates),
            }
        except Exception:  # noqa: BLE001 - DSR 是提示性指标
            follow_th_dsr = None

    return {
        "folds": fold_records,
        "n_folds": len(folds),
        "param_drift": drift,
        "follow_days": follow_days,
        "switch_threshold": switch_threshold,
        "pbo": pbo,
        "candidates": [
            {
                "label": label,
                "momentum": rec["cand"]["momentum"],
                "freq": rec["cand"]["freq"],
                "switch_buffer": rec["cand"]["switch_buffer"],
                "oos_total_pct": round(rec["oos_total_pct"], 2),
                "oos_annual_pct": (
                    round(rec["oos_annual_pct"], 2)
                    if not math.isnan(rec["oos_annual_pct"])
                    else None
                ),
                "oos_sharpe": (
                    round(rec["oos_sharpe"], 2)
                    if rec["oos_sharpe"] is not None
                    else None
                ),
                "oos_rank": rec["oos_rank"],
                "n_folds": rec["n_folds"],
                "n_obs": rec["n_obs"],
                "selected_count": rec["selected_count"],
            }
            for label, rec in sorted(oos.items(), key=lambda kv: kv[1]["oos_rank"])
        ],
        "follow_strategy": {
            "oos_total_pct": round(follow_total, 2),
            "benchmark_total_pct": round(follow_bench_total, 2),
            "excess_pct": round(follow_total - follow_bench_total, 2),
            "oos_sharpe": (
                round(follow_stats["sr"] * math.sqrt(252), 2)
                if follow_stats["sr"] is not None
                else None
            ),
            "n_obs": follow_stats.get("n", 0),
            "dsr": follow_dsr,
        },
        "follow_strategy_thresholded": {
            "oos_total_pct": round(follow_th_total, 2),
            "benchmark_total_pct": round(follow_th_bench_total, 2),
            "excess_pct": round(follow_th_total - follow_th_bench_total, 2),
            "oos_sharpe": (
                round(follow_th_stats["sr"] * math.sqrt(252), 2)
                if follow_th_stats["sr"] is not None
                else None
            ),
            "n_obs": follow_th_stats.get("n", 0),
            "switches": switches,
            "dsr": follow_th_dsr,
        },
    }


def run_fixed_pool_walkforward(
    codes: list[str],
    momentum_grid=(25, 40, 60),
    freq_grid=("weekly", "biweekly", "monthly"),
    switch_grid=(1.0, 1.5),
    train_months: int = 24,
    test_months: int = 12,
    step_months: int = 12,
    select_metric: str = "sharpe",
    switch_threshold: float = 0.0,
    progress=None,
) -> dict:
    """固定池滚动参数优化（含自动缩窗兜底，与 /api/walk-forward 一致）。"""
    candidates = build_parameter_grid(codes, momentum_grid, freq_grid, switch_grid)
    out = _run_fixed_pool(
        candidates,
        train_months,
        test_months,
        step_months,
        select_metric,
        switch_threshold,
        progress,
    )
    if "数据不足以生成至少 2 个 walk-forward 折" in (out.get("error") or ""):
        for tr, te, st in ((18, 9, 9), (12, 6, 6), (9, 6, 6), (6, 6, 6), (6, 3, 3)):
            if tr > train_months:
                continue
            alt = _run_fixed_pool(
                candidates, tr, te, st, select_metric, switch_threshold, progress
            )
            if not alt.get("error"):
                alt["auto_shrunk_windows"] = {
                    "train_months": tr,
                    "test_months": te,
                    "step_months": st,
                }
                return alt
    return out
