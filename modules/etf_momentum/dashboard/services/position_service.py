#!/usr/bin/env python3
"""持仓服务层：当前持仓快照读取 + 策略归属分类标注。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_PROJECT_DIR = Path(__file__).resolve().parents[4]  # 仓库根
if str(_PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(_PROJECT_DIR))

from modules.etf_momentum.dashboard import db  # noqa: E402


ROOT = Path(__file__).resolve().parent.parent  # dashboard 目录（本地配置文件所在）


def load_holdings_strategy() -> dict:
    """读取持仓策略归属配置（网格/动量双策略标的口径）。"""
    path = ROOT / "holdings_strategy.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def latest_positions():
    """返回最新持仓快照（权威来源：数据库 holdings_current，不再从文件兜底）。"""
    try:
        snap = db.load_holdings_current()
        if snap:
            return snap
    except Exception:
        pass
    return {
        "date": None,
        "source": "db",
        "holdings": [],
        "account_summary": {},
        "notes": ["数据库 holdings_current 为空，请先通过持仓解析导入"],
    }


def enrich_holdings_classification(holdings: list) -> list:
    """给持仓补充 网格/动量/共用/底仓/现金 分类与底仓股数（数据库权威字段）。"""
    try:
        from modules.etf_momentum.dashboard.positions_parser import _classify_holding
    except Exception:
        return holdings
    enriched = []
    for holding in holdings:
        code = str(holding.get("code") or "").strip()
        strategy, bucket, base_shares = _classify_holding(
            code, int(holding.get("shares") or 0)
        )
        enriched.append({
            **holding,
            "strategy": strategy,
            "bucket": bucket,
            "base_shares": base_shares,
        })
    return enriched


def ths_sync() -> dict:
    """同花顺直连自动直写：管线 → 持仓/账户/快照 → 委托/成交流水。

    语义：
      - 数据自检失败（run_pipeline 抛 ThsError）→ 向上抛，不写库，旧快照保留。
      - update_positions 写库失败 → 抛 RuntimeError，旧快照保留。
      - 委托/成交写 ths_trades 失败 → 记日志降级，不阻塞持仓写库（次要数据）。
    """
    import logging
    log = logging.getLogger("momentum-dashboard")

    from modules.etf_momentum.dashboard.ths_fetch import ThsError, run_pipeline
    from modules.etf_momentum.dashboard.positions_parser import update_positions

    verified = run_pipeline()
    snapshot = update_positions(verified, "同花顺直连")

    trades_written = 0
    trades_error = None
    try:
        from modules.etf_momentum.dashboard.db import save_ths_trades
        trades_written = save_ths_trades(
            verified.get("orders") or [], verified.get("trades") or []
        )
    except Exception as exc:  # noqa: BLE001
        trades_error = str(exc)
        log.warning("THS 委托/成交写库失败（不阻塞持仓）: %s", exc)

    return {
        "ok": True,
        "verified": verified,
        "snapshot": snapshot,
        "trades_written": trades_written,
        "trades_error": trades_error,
    }
