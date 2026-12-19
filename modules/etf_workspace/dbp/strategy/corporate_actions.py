"""Single corporate-action parser shared by signal and paper accounting."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal as D
from pathlib import Path

CONFIG_ACTIONS = Path(__file__).resolve().parents[1] / "config" / "corporate_actions_v1.json"
ACTION_TOLERANCE = D("0.00051")


def _normalize(rows, account_kind="paper", *, as_of=None):
    out = {}
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError("公司行动记录格式异常")
        symbol = str(raw["symbol"]).strip()
        ex_date = date.fromisoformat(raw["ex_date"]).isoformat()
        if as_of and ex_date > as_of:
            continue
        announced = raw.get("announced_at") or raw.get("announcement_date")
        if announced and datetime.fromisoformat(announced).date().isoformat() > ex_date:
            raise ValueError(f"公司行动在除权日后披露 {ex_date} {symbol}")
        share_factor = D(str(raw.get("share_factor", "1")))
        cash_per_share = D(str(raw.get("cash_per_share", "0")))
        pay_date = date.fromisoformat(raw.get("pay_date") or ex_date).isoformat()
        if (not symbol or not share_factor.is_finite() or not cash_per_share.is_finite()
                or share_factor <= 0 or cash_per_share < 0 or pay_date < ex_date):
            raise ValueError(f"公司行动参数非法 {ex_date} {symbol}")
        record_date = raw.get("record_date")
        if record_date is not None and date.fromisoformat(record_date).isoformat() >= ex_date:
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


def configured_actions(account_kind="paper", *, as_of=None):
    raw = json.loads(CONFIG_ACTIONS.read_text())
    if not isinstance(raw, dict) or not isinstance(raw.get("actions"), list):
        raise ValueError("公司行动配置损坏")
    # Config is external evidence. Only explicitly verified entries may affect money.
    rows = (row for row in raw["actions"] if row.get("verified") is True)
    return _normalize(rows, account_kind, as_of=as_of)


def merge_actions(db_rows, account_kind="paper", *, as_of=None):
    configured = configured_actions(account_kind, as_of=as_of)
    return _normalize([*db_rows, *configured], account_kind, as_of=as_of)


def ledger_actions(conn, account_kind="paper", *, as_of=None):
    rows = []
    if conn is not None:
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM corporate_actions WHERE account_kind=? ORDER BY ex_date,symbol",
            (account_kind,),
        )]
    if account_kind == "paper":
        if rows:
            # register_corporate_action writes the receipt in the same transaction.
            receipts = {}
            for (raw,) in conn.execute(
                "SELECT detail_json FROM events WHERE event_type='corporate_action_registered' ORDER BY id"
            ):
                event = json.loads(raw)
                if event.get("account") == account_kind:
                    receipts[event["symbol"], event["ex_date"]] = event
            for row in rows:
                if as_of and row["ex_date"] > as_of:
                    continue
                proof = receipts.get((row["symbol"], row["ex_date"]))
                if not proof or any(proof.get(k) != row[k] for k in ("share_factor", "cash_per_share", "pay_date")):
                    raise ValueError("公司行动缺少匹配的核验记录 " + row["symbol"])
        return format_rows(merge_actions(rows, account_kind, as_of=as_of))
    return rows


def actions_map(rows):
    out = {}
    for event in rows:
        out.setdefault(event["symbol"], []).append(event)
    return out


def load_actions(account_kind="paper", *, conn=None, as_of=None):
    return actions_map(ledger_actions(conn, account_kind, as_of=as_of))


def event_on(actions, symbol, day):
    ratio, cash = D(1), D(0)
    for event in actions.get(symbol, ()):
        if event["ex_date"] == day:
            return D(event["share_factor"]), D(event["cash_per_share"])
    return ratio, cash


def adjustment_explained(actions, symbol, day, raw_close, adjusted_close):
    raw = D(str(raw_close))
    adjusted = D(str(adjusted_close))
    diff = raw - adjusted  # positive when qfq is lower than raw
    if abs(diff) <= ACTION_TOLERANCE:
        return True
    if diff < 0:
        return False  # forward-adjusted price cannot exceed unadjusted close
    future = sorted(
        (event for event in actions.get(symbol, ()) if event["ex_date"] > day),
        key=lambda event: event["ex_date"],
    )
    if not future:
        return False
    expected = raw
    for event in future:
        factor = D(str(event["share_factor"]))
        cash = D(str(event["cash_per_share"]))
        if factor <= 0 or cash < 0:
            return False
        expected = (expected - cash) / factor
    return abs(expected - adjusted) <= ACTION_TOLERANCE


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
