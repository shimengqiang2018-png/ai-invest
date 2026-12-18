"""Single corporate-action parser shared by signal and paper accounting."""

from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path

CONFIG_ACTIONS = Path(__file__).resolve().parents[1] / "config" / "corporate_actions_v1.json"
ACTION_TOLERANCE = D("0.00051")


def _normalize(rows, account_kind="paper"):
    out = {}
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError("公司行动记录格式异常")
        if raw.get("verified") is False:
            continue
        symbol = str(raw["symbol"])
        ex_date = str(raw["ex_date"])
        share_factor = D(str(raw.get("share_factor", "1")))
        cash_per_share = D(str(raw.get("cash_per_share", "0")))
        pay_date = str(raw.get("pay_date") or ex_date)
        if share_factor <= 0 or cash_per_share < 0 or pay_date < ex_date:
            raise ValueError(f"公司行动参数非法 {ex_date} {symbol}")
        record_date = raw.get("record_date")
        if record_date is not None and str(record_date) >= ex_date:
            raise ValueError(f"公司行动登记日非法 {ex_date} {symbol}")
        event = {
            "account_kind": account_kind,
            "symbol": symbol,
            "ex_date": ex_date,
            "share_factor": share_factor,
            "cash_per_share": cash_per_share,
            "pay_date": pay_date,
            "source": raw.get("source"),
            "version": raw.get("version", 1),
        }
        key = (symbol, ex_date)
        existing = out.get(key)
        if existing is not None:
            if (
                existing["share_factor"] != event["share_factor"]
                or existing["cash_per_share"] != event["cash_per_share"]
                or existing["pay_date"] != event["pay_date"]
            ):
                raise ValueError(f"公司行动重复且冲突 {ex_date} {symbol}")
            continue
        out[key] = event
    return [out[key] for key in sorted(out)]


def configured_actions(account_kind="paper"):
    try:
        raw = json.loads(CONFIG_ACTIONS.read_text())
    except (OSError, ValueError, KeyError):
        return []
    return _normalize(raw.get("actions", []), account_kind=account_kind)


def merge_actions(db_rows, account_kind="paper"):
    return _normalize([*db_rows, *configured_actions(account_kind)], account_kind=account_kind)


def actions_map(rows):
    out = {}
    for event in rows:
        out.setdefault(event["symbol"], []).append(event)
    return out


def load_actions(account_kind="paper"):
    return actions_map(merge_actions([], account_kind=account_kind))


def event_on(actions, symbol, day):
    ratio, cash = D(1), D(0)
    matched = []
    for event in actions.get(symbol, ()):
        if event["ex_date"] == day:
            matched.append(event)
    if len(matched) > 1:
        values = {(e["share_factor"], e["cash_per_share"]) for e in matched}
        if len(values) > 1:
            raise ValueError(f"公司行动重复且冲突 {day} {symbol}")
    for event in matched[:1]:
        ratio *= event["share_factor"]
        cash += event["cash_per_share"]
    return ratio, cash


def adjustment_explained(actions, symbol, day, raw_close, adjusted_close):
    raw = D(str(raw_close))
    adjusted = D(str(adjusted_close))
    diff = raw - adjusted  # positive when qfq is lower than raw
    if abs(diff) <= ACTION_TOLERANCE:
        return True
    if diff < 0:
        return False  # forward-adjusted price cannot exceed unadjusted close
    future = [event for event in actions.get(symbol, ()) if event["ex_date"] > day]
    if any(event["share_factor"] != 1 for event in future):
        return False
    expected = sum((event["cash_per_share"] for event in future), D(0))
    return expected > 0 and abs(diff - expected) <= ACTION_TOLERANCE


def format_rows(rows):
    """Return JSON-serializable rows for account._replay."""
    return [
        {
            "account_kind": row.get("account_kind", "paper"),
            "ex_date": row["ex_date"],
            "symbol": row["symbol"],
            "share_factor": str(row["share_factor"]),
            "cash_per_share": str(row["cash_per_share"]),
            "pay_date": row["pay_date"],
        }
        for row in rows
    ]
