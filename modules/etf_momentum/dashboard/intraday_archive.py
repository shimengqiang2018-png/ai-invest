#!/usr/bin/env python3
"""分钟级价格存档 CLI — 把池子标的的分钟价写入 MySQL。

每天收盘后运行一次（调度器 15:05 自动触发），或者手动补历史：

    python3 modules/etf_momentum/dashboard/intraday_archive.py --codes 518880,513100,159915,510300
    python3 modules/etf_momentum/dashboard/intraday_archive.py --codes 518880 --backfill-days 20 --no-today

行为：
  --today        抓当日 1 分钟分时（东财 trends2，约 241 点）并入库
  --backfill-days N  用新浪 5/15 分钟 K 补最近 N 个交易日（默认 30）

数据写入 etf_intraday_prices 表（(code, trade_date, trade_time) 幂等）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECT_DIR = ROOT.parent.parent.parent  # 仓库根（modules/etf_momentum/dashboard/）
for _path in (ROOT, PROJECT_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from modules.etf_momentum import MODULE_CACHE_DIR
from modules.etf_momentum.dashboard.intraday_data import (  # noqa: E402
    fetch_backfill_minute,
    fetch_today_minute,
)
from modules.etf_momentum.dashboard import db  # noqa: E402


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
INTRADAY_PRICES_FILE = MODULE_CACHE_DIR / "intraday_prices.json"


def _valid_rows(rows: list[dict]) -> list[dict]:
    """过滤非法日期行（防止脏数据写入 DATE 列导致整批失败）。"""
    return [
        row for row in rows
        if isinstance(row.get("trade_date"), str) and _DATE_RE.match(row["trade_date"])
    ]


def refresh_intraday_prices_file(codes: list[str], days: int = 40) -> Path | None:
    """把 MySQL 中归档的 14:30 分时价导出为共享 JSON 文件。

    扫描/回测 CLI（momentum_signal / strategy_monitor）通过该文件读取
    同一份 14:30 价格序列，保证调度 / 总览 / 信号扫描口径一致。
    返回文件路径；无数据时返回 None。
    """
    today = date.today().isoformat()
    start = (date.today() - timedelta(days=days + 10)).isoformat()
    out: dict[str, dict] = {}
    realtime = {}
    try:
        from modules.etf_momentum.dashboard.market_tools import fetch_realtime_quotes

        realtime = fetch_realtime_quotes(codes) or {}
    except Exception:  # noqa: BLE001 - 实时价失败时最后一天回退日收盘
        pass
    for code in codes:
        try:
            price_map = db.get_intraday_price_map(code, start, today, "14:30:00")
        except Exception:  # noqa: BLE001 - 单标的数据缺失跳过
            continue
        if price_map:
            out[code] = {d: p for d, p in sorted(price_map.items())}
        # 当日实时价作为最后一个点（与平台实时动量口径一致）
        price = None
        try:
            price = float((realtime or {}).get(code, {}).get("price") or 0)
        except (TypeError, ValueError):
            price = None
        if price and price > 0:
            out.setdefault(code, {})[today] = price
    if not out:
        return None
    INTRADAY_PRICES_FILE.parent.mkdir(parents=True, exist_ok=True)
    INTRADAY_PRICES_FILE.write_text(
        json.dumps(out, ensure_ascii=False), encoding="utf-8"
    )
    return INTRADAY_PRICES_FILE


def archive_pool(
    codes: list[str],
    *,
    trade_time: str = "14:30:00",
    backfill_days: int = 30,
    archive_today: bool = True,
    pause_seconds: float = 1.2,
) -> dict:
    """归档一批标的的分钟价，返回每只标的写入行数。"""
    report: dict[str, dict] = {}
    for index, code in enumerate(codes):
        if index > 0 and pause_seconds > 0:
            time.sleep(pause_seconds)  # 限流防护：标的之间留间隔
        written = 0
        sources = []
        errors = []
        if archive_today:
            rows, source = fetch_today_minute(code)
            rows = _valid_rows(rows)
            if rows:
                written += db.upsert_intraday_prices(code, rows)
                sources.append(f"{source}(今日分时)")
            else:
                errors.append(f"今日分时: {source}")
        if backfill_days > 0:
            rows, source = fetch_backfill_minute(code, backfill_days)
            rows = _valid_rows(rows)
            if rows:
                written += db.upsert_intraday_prices(code, rows)
                sources.append(f"{source}(近{backfill_days}日)")
            else:
                errors.append(f"回填: {source}")
        report[code] = {
            "written": written,
            "sources": " + ".join(sources) or "无数据",
            "errors": "；".join(errors) or None,
        }
    refresh_intraday_prices_file(codes)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="分钟级价格存档（写入 MySQL etf_intraday_prices）")
    parser.add_argument("--codes", required=True, help="ETF代码，逗号分隔")
    parser.add_argument("--time", default="14:30:00", help="动量时间点（默认14:30:00）")
    parser.add_argument("--backfill-days", type=int, default=30,
                        help="用新浪5/15分钟K补最近N个交易日（默认30，覆盖25日动量窗口；0=不补）")
    parser.add_argument("--no-today", action="store_true", help="跳过当日1分钟分时抓取")
    parser.add_argument("--pause", type=float, default=1.2,
                        help="标的目标间隔秒数（限流防护，默认1.2）")
    args = parser.parse_args(argv)
    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    report = archive_pool(
        codes,
        trade_time=args.time,
        backfill_days=args.backfill_days,
        archive_today=not args.no_today,
        pause_seconds=args.pause,
    )
    for code, info in report.items():
        err = f" ⚠️ {info['errors']}" if info.get("errors") else ""
        print(f"{code}: 写入 {info['written']} 行（{info['sources']}）{err}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
