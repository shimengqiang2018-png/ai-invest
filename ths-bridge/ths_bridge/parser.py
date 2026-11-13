"""持仓 / 资金原始数据解析。

同花顺 Mac 客户端的持仓表格列顺序可能随版本和用户表头设置变化，
因此优先按表头名称映射字段，表头缺失时退化为常见列顺序。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

# 每个字段按优先级排列的同义表头（长的在前，避免 startswith 误匹配）
POSITION_HEADER_SYNONYMS: dict[str, list[str]] = {
    "code": ["证券代码", "股票代码", "代码"],
    "name": ["证券名称", "股票名称", "名称"],
    "quantity": ["股票余额", "证券余额", "股份余额", "持仓数量", "持股数量", "当前持仓", "持仓"],
    "available": ["可用余额", "可用数量", "可用股数", "可卖余额", "可卖数量"],
    "frozen": ["冻结数量", "冻结股数", "冻结余额"],
    "cost_price": ["参考成本价", "摊薄成本价", "持仓成本", "成本价"],
    "current_price": ["最新价格", "最新价", "当前价", "现价"],
    "market_value": ["参考市值", "最新市值", "证券市值", "市值"],
    "float_pnl": ["浮动盈亏", "参考盈亏", "持仓盈亏"],
    "pnl_ratio": ["盈亏比例", "盈亏率", "收益率"],
    "buy_today": ["当日买入", "今日买入", "今买"],
    "sell_today": ["当日卖出", "今日卖出", "今卖"],
    "account": ["股东帐户", "股东账号", "资金帐号", "资金账号"],
}

ASSET_LABELS: dict[str, list[str]] = {
    "total_assets": ["总资产", "资产总值"],
    "available_cash": ["可用资金", "可用金额"],
    "market_value": ["参考市值", "证券市值", "股票市值", "持仓市值"],
    "frozen_cash": ["冻结资金", "冻结金额"],
    "float_pnl": ["持仓盈亏", "浮动盈亏"],
    "today_pnl": ["当日参考盈亏", "当日盈亏", "今日盈亏"],
    "cash_balance": ["资金余额", "现金余额"],
    "withdrawable": ["可取资金", "可提资金"],
}


def _strip_header(text: str) -> str:
    t = text or ""
    for ch in (" ", "\u3000", "▼", "▲", "↓", "↑", "\t"):
        t = t.replace(ch, "")
    return t


def _to_float(value: str) -> float | None:
    if value is None:
        return None
    t = str(value).strip()
    if not t or t in ("--", "-", "—", "nan"):
        return None
    t = t.replace(",", "").replace("，", "").replace("%", "").replace("元", "").replace(" ", "")
    t = t.replace("−", "-")
    try:
        return float(t)
    except ValueError:
        return None


def _build_mapping(headers: list[str]) -> dict[str, int]:
    normalized = [_strip_header(h) for h in headers]
    mapping: dict[str, int] = {}
    used_cols: set[int] = set()
    for key, synonyms in POSITION_HEADER_SYNONYMS.items():
        for idx, header in enumerate(normalized):
            if idx in used_cols:
                continue
            if any(header.startswith(syn) for syn in synonyms):
                mapping[key] = idx
                used_cols.add(idx)
                break
    return mapping


# 表头缺失时的常见列顺序：代码、名称、持仓、可用、冻结、成本、现价、市值、盈亏、盈亏比例
_DEFAULT_COLUMN_ORDER = [
    "code",
    "name",
    "quantity",
    "available",
    "frozen",
    "cost_price",
    "current_price",
    "market_value",
    "float_pnl",
    "pnl_ratio",
]


def _parse_row(row: list[str], mapping: dict[str, int]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, idx in mapping.items():
        result[key] = row[idx] if idx < len(row) else ""
    # 数值字段转为 float（无法解析则为 None）
    numeric_keys = [
        "quantity",
        "available",
        "frozen",
        "cost_price",
        "current_price",
        "market_value",
        "float_pnl",
        "pnl_ratio",
        "buy_today",
        "sell_today",
    ]
    result["_parsed"] = {k: _to_float(result.get(k)) for k in numeric_keys}
    return result


def parse_positions(payload: dict[str, Any]) -> dict[str, Any]:
    """把 read_positions_raw() 的输出解析为结构化持仓列表。"""
    headers = payload.get("headers") or []
    rows = payload.get("rows") or []
    mapping = _build_mapping(headers)
    positions: list[dict[str, Any]] = []
    warnings: list[str] = []

    if not mapping and headers:
        warnings.append("表头无法匹配已知字段，使用默认列顺序")

    effective_mapping = mapping or {
        key: idx for idx, key in enumerate(_DEFAULT_COLUMN_ORDER)
    }

    for row in rows:
        if not row:
            continue
        pos = _parse_row(row, effective_mapping)
        code = str(pos.get("code") or "").strip()
        name = str(pos.get("name") or "").strip()
        if code or name:
            positions.append(pos)

    return {
        "ok": bool(payload.get("ok")),
        "stage": payload.get("stage", ""),
        "logged_in": bool(payload.get("logged_in")),
        "scroll_area": payload.get("scroll_area", 0),
        "position_count": len(positions),
        "positions": positions,
        "warnings": warnings,
        "raw": {"headers": headers, "rows": rows},
        "snapshot_time": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def _asset_value_pattern(label: str) -> re.Pattern[str]:
    return re.compile(
        re.escape(label) + r"\s*[:：]?\s*([-−]?[\d,，.]+(?:\.\d+)?)\s*(元)?"
    )


def parse_assets(payload: dict[str, Any]) -> dict[str, Any]:
    """从资金摘要文本中提取资产字段。"""
    texts = payload.get("texts") or []
    assets: dict[str, Any] = {}
    matched: list[str] = []

    # 1) “标签: 数值” 或 “标签 数值” 在同一文本中
    for key, labels in ASSET_LABELS.items():
        if key in assets:
            continue
        for label in labels:
            pat = _asset_value_pattern(label)
            for text in texts:
                m = pat.search(str(text))
                if m:
                    assets[key] = _to_float(m.group(1))
                    matched.append(label)
                    break
            if key in assets:
                break

    # 2) 标签与数值分属相邻单元格：查找精确标签并向后看至多 2 个文本
    for key, labels in ASSET_LABELS.items():
        if key in assets:
            continue
        for idx, text in enumerate(texts):
            t = str(text).strip()
            if t not in labels:
                continue
            for offset in (1, 2):
                if idx + offset >= len(texts):
                    break
                val = _to_float(texts[idx + offset])
                if val is not None:
                    assets[key] = val
                    matched.append(t)
                    break
            if key in assets:
                break

    # 3) 表格兜底（历史版本资金摘要为 scroll area 1 的表格）
    table = payload.get("table") or {}
    if not assets and table.get("rows"):
        for row in table["rows"]:
            cells = [str(c).strip() for c in (row or [])]
            for i in range(len(cells) - 1):
                for key, labels in ASSET_LABELS.items():
                    if key in assets or cells[i] not in labels:
                        continue
                    val = _to_float(cells[i + 1])
                    if val is not None:
                        assets[key] = val
                        matched.append(cells[i])

    return {
        "ok": bool(payload.get("ok")),
        "stage": payload.get("stage", ""),
        "logged_in": bool(payload.get("logged_in")),
        "assets": assets,
        "matched_labels": matched,
        "snapshot_time": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
