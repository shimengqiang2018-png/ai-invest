#!/usr/bin/env python3
"""用次方量化 /api/fund/hist_em 拉取 ETF 池 qfq 日线，落独立缓存。

与 ``etf_market_data.py`` 的契约层解耦：不写 ``etf_v2_*`` 命名、不改
``_VALID_SOURCES``，只产出独立文件 ``etf_cifangquant_{code}_qfq.json``，
结构对齐 v2（带精简 manifest），便于后续审计或接入契约层。

鉴权：x-api-key（--key 或环境变量 CIFANGQUANT_API_KEY），不落盘。

用法::

    python3 modules/etf_momentum/fetch_cifangquant_pool.py --key ak_xxx
    python3 modules/etf_momentum/fetch_cifangquant_pool.py --key ak_xxx --start 2013-01-01
    python3 modules/etf_momentum/fetch_cifangquant_pool.py --key ak_xxx --pool 518880,159915
"""

from __future__ import annotations

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]
from modules.etf_momentum import MODULE_CACHE_DIR


import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://www.cifangquant.com/api/fund/hist_em"
DEFAULT_POOL = [
    "518880", "162415", "501225", "159915", "159985", "161226",
    "159941", "513030", "563230", "161127", "159852", "512980",
    "162719", "513090", "159582", "162411", "159995", "160723",
    "159667", "512200",
]
CACHE_DIR = MODULE_CACHE_DIR


def fetch_hist_em(symbols: list[str], start: str, end: str, key: str) -> dict:
    """一次调用拉取多只标的 qfq 日线（逗号分隔，最多 50 只）。"""
    params = urllib.parse.urlencode({
        "symbol": ",".join(symbols),
        "start_date": start,
        "end_date": end,
        "adjust": "qfq",
    })
    req = urllib.request.Request(
        f"{API}?{params}",
        headers={"x-api-key": key, "User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 0:
        raise RuntimeError(f"API 返回错误: {payload.get('message')}")
    return payload.get("data") or {}


def to_bar(row: list) -> dict:
    """平台 7 元组 [日期,开,收,高,低,涨跌幅,量] → 本地 bar 结构。"""
    return {
        "date": row[0],
        "open": float(row[1]),
        "close": float(row[2]),
        "high": float(row[3]),
        "low": float(row[4]),
        "volume": float(row[6]),
    }


def write_cache(code: str, bars: list[dict], fetched_at: str) -> Path:
    path = CACHE_DIR / f"etf_cifangquant_{code}_qfq.json"
    payload = {
        "code": code,
        "source": "cifangquant",
        "adjustment": "qfq",
        "count": len(bars),
        "fetched_at": fetched_at,
        "manifest": {
            "source": "cifangquant",
            "adjustment": "qfq",
            "adjustment_verified": False,
            "bar_count": len(bars),
            "start_date": bars[0]["date"] if bars else None,
            "end_date": bars[-1]["date"] if bars else None,
            "fetched_at": fetched_at,
        },
        "data": bars,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="拉取次方量化 ETF 池 qfq 日线落缓存")
    parser.add_argument("--key", default="", help="x-api-key（或环境变量 CIFANGQUANT_API_KEY）")
    parser.add_argument("--pool", default=",".join(DEFAULT_POOL),
                        help="逗号分隔的基金代码，默认内置 20 只池")
    parser.add_argument("--start", default="2013-01-01", help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", default="", help="结束日期，默认今天（上海时区）")
    args = parser.parse_args(argv)

    key = args.key or os.environ.get("CIFANGQUANT_API_KEY", "")
    if not key:
        print("需要 --key 或环境变量 CIFANGQUANT_API_KEY", file=sys.stderr)
        return 2

    symbols = [c.strip() for c in args.pool.split(",") if c.strip()]
    if not symbols:
        print("池子为空", file=sys.stderr)
        return 2

    end = args.end or datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    fetched_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")

    print(f"拉取 {len(symbols)} 只标的：{args.start} ~ {end}（qfq）")
    data = fetch_hist_em(symbols, args.start, end, key)

    ok, missing, fail = 0, [], []
    for code in symbols:
        rows = data.get(code)
        if rows is None:
            missing.append(code)
            print(f"  {code}: 平台无数据（可能代码不存在或该区间无行情）")
            continue
        bars = [to_bar(r) for r in rows]
        if not bars:
            missing.append(code)
            print(f"  {code}: 空数据")
            continue
        path = write_cache(code, bars, fetched_at)
        ok += 1
        print(f"  {code}: {len(bars):>5} 条  {bars[0]['date']} ~ {bars[-1]['date']}  -> {path.name}")

    print(f"\n完成：成功 {ok}，无数据 {len(missing)}")
    if missing:
        print(f"  无数据标的：{','.join(missing)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
