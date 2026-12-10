#!/usr/bin/env python3
"""本地批量计算 ETF 池动量值（与次方量化平台 /tool/momentum 逐位对齐）。

复用 ``tools/momentum_calcs.py`` 的核心公式，从本地日线缓存取价，对一整个
池子批量算动量并按值降序排名（动量轮动选第一名直接看第一行）。

数据源优先级：
  1. ``data/cache/etf_cifangquant_{code}_qfq.json``（次方量化 qfq，最新）
  2. ``data/cache/etf_v2_*_{code}_qfq_*.json``（本地契约缓存）
  3. 无缓存则跳过并提示（联网拉取见 ``tools/fetch_cifangquant_pool.py``）

用法::

    python3 modules/etf_momentum/momentum_pool.py                          # 默认 20 只池
    python3 modules/etf_momentum/momentum_pool.py --pool 518880,159915    # 指定池子
    python3 modules/etf_momentum/momentum_pool.py --period 25 --type weighted_slope_v2
    python3 modules/etf_momentum/momentum_pool.py --json                  # JSON 输出（供下游）

动量类型（``--type``，与平台 enum 对齐）：simple / slope /
weighted_slope / weighted_slope_v2 / rsrs（含 *_close 日线版）。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path

# Allow `python modules/etf_momentum/momentum_pool.py` (repo root on path).
if __package__ in (None, ""):
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

from modules.etf_momentum import (  # noqa: E402
    MODULE_CACHE_DIR,
    REPO_ROOT,
    glob_cache,
    resolve_cache_path,
)
from modules.etf_momentum.momentum_calcs import (  # noqa: E402
    compute_momentum,
    MOMENTUM_TYPES,
)

# 模块自有缓存；旧 data/cache 仅作兼容读取（见 glob_cache / resolve_cache_path）。
CACHE_DIR = MODULE_CACHE_DIR

# 默认池：与次方量化策略 23084 一致的 20 只（名称见 data/etf_meta.json 兜底）
DEFAULT_POOL = [
    "518880", "162415", "501225", "159915", "159985", "161226",
    "159941", "513030", "563230", "161127", "159852", "512980",
    "162719", "513090", "159582", "162411", "159995", "160723",
    "159667", "512200",
]

_NAME_MAP: dict[str, str] = {}


def _load_name_map() -> dict[str, str]:
    """从 data/etf_meta.json 读全市场名称（缺失时回退到裸代码）。"""
    if _NAME_MAP:
        return _NAME_MAP
    meta_file = Path(__file__).resolve().parent / "data" / "etf_meta.json"
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        for etf in data.get("etfs", []):
            code = str(etf.get("code") or "")
            name = str(etf.get("name") or "")
            if code and name:
                _NAME_MAP[code] = name
    except Exception:  # noqa: BLE001 - 元信息缺失不影响主流程
        pass
    return _NAME_MAP


def load_closes(code: str) -> list[float] | None:
    """从本地缓存读取某标的的收盘价序列（优先 cifangquant，其次 etf_v2）。"""
    # 1) cifangquant 缓存（模块缓存优先，旧 data/cache 兼容读取）
    cf = resolve_cache_path(f"etf_cifangquant_{code}_qfq.json")
    if cf.exists():
        try:
            data = json.loads(cf.read_text(encoding="utf-8"))
            bars = data.get("data") or []
            if bars:
                return [float(b["close"]) for b in bars]
        except Exception:  # noqa: BLE001 - 损坏缓存降级到 v2
            pass

    # 2) etf_v2 契约缓存（取最新 end_date 的一份）
    v2_files = sorted(
        glob_cache(f"etf_v2_*_{code}_qfq_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for path in v2_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            bars = data.get("bars") or []
            if bars:
                return [float(b["close"]) for b in bars]
        except Exception:  # noqa: BLE001 - 跳过损坏缓存
            continue
    return None


def compute_pool(
    codes: list[str],
    period: int = 25,
    momentum_type: str = "weighted_slope_v2",
) -> list[dict]:
    """批量算动量，返回按 final_momentum 降序的结果列表。"""
    results = []
    for code in codes:
        closes = load_closes(code)
        if not closes:
            results.append({"code": code, "error": "无本地缓存"})
            continue
        r = compute_momentum(momentum_type, closes, period)
        if r is None:
            results.append({"code": code, "error": "数据不足"})
            continue
        results.append({
            "code": code,
            "momentum": r["final_momentum"],
            "platform_value": int(round(r["final_momentum"] * 10000)),
            "slope": r.get("slope"),
            "r_squared": r.get("r_squared"),
            "type": r.get("type"),
            "period": period,
        })
    results.sort(key=lambda x: x.get("momentum", -1e18), reverse=True)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地批量计算 ETF 池动量值")
    parser.add_argument("--pool", default=",".join(DEFAULT_POOL),
                        help="逗号分隔的基金代码，默认内置 20 只池")
    parser.add_argument("--period", type=int, default=25, help="动量周期（默认 25）")
    parser.add_argument("--type", default="weighted_slope_v2",
                        choices=MOMENTUM_TYPES, help="动量类型")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    args = parser.parse_args(argv)

    codes = [c.strip() for c in args.pool.split(",") if c.strip()]
    if not codes:
        print("池子为空", file=sys.stderr)
        return 2

    results = compute_pool(codes, args.period, args.type)

    if args.json:
        print(json.dumps({"momentum_type": args.type, "period": args.period,
                          "results": results}, ensure_ascii=False, indent=2))
        return 0

    names = _load_name_map()
    print(f"\n{'='*72}")
    print(f"  本地动量池计算  |  {args.type}  {args.period}日  |  共 {len(codes)} 只")
    print(f"{'='*72}")
    print(f"{'排名':<4} {'代码':<8} {'名称':<16} {'动量值':>9} {'平台值×10000':>12}")
    print("-" * 72)
    rank = 0
    for r in results:
        code = r["code"]
        if "error" in r:
            print(f"{'—':<4} {code:<8} {'—':<16} {'—':>9} {'—':>12}  ({r['error']})")
            continue
        rank += 1
        name = names.get(code, code)
        print(f"{rank:<4} {code:<8} {name:<16} {r['momentum']:>+9.4f} {r['platform_value']:>12}")
    print("-" * 72)
    print("  动量值 = 年化收益率 × R²（截断 4 位）；平台值 = 动量值 × 10000")
    print("  正值越多越强，轮动策略选动量值最大的那一只。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
