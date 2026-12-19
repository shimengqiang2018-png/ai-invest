"""Paper settlement obligations, independent of trading permissions and sample credit."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

from tools.trading_calendar import previous_session, trading_day

from . import account

REVISION = "分钟证据冲突，需复核"
DAY = timedelta(days=1)


def window(conn, day, phase):
    row = conn.execute(
        "SELECT payload FROM paper_windows WHERE day=? AND phase=?", (day, phase)
    ).fetchone()
    return json.loads(row[0]) if row else None


def opening_balance(conn, day):
    """Reconstruct settled cash, positions and due before today's first receipt."""
    fills = account._rows(conn, "paper_fills")
    prior = conn.execute(
        """SELECT snapshot_date,cash,holdings_json FROM account_snapshots
           WHERE account_kind='paper' AND snapshot_date<? ORDER BY snapshot_date DESC LIMIT 1""",
        (day,),
    ).fetchone()
    if prior:
        stamp, cash, holdings = prior
        closed = account._replay(fills, account._load_actions(conn, "paper", as_of=stamp),
                                 as_of=stamp, strict=True)
        if Decimal(cash) != closed["cash"] or json.loads(holdings) != {
            s: n for s, n in closed["positions"].items() if n
        }:
            raise ValueError("上一收盘余额与已确认成交不符，禁止补账")
    state = account._replay(
        fills,
        account._load_actions(conn, "paper", as_of=day),
        as_of=day + "T00:00:00",
        strict=True,
    )
    positions = {}
    for symbol, quantity in state["positions"].items():
        if quantity != quantity.to_integral_value():
            raise ValueError(f"未核验的零碎份额 {symbol}")
        if quantity:
            positions[symbol] = int(quantity)
    return dict(opening=positions, opening_cash=str(state["cash"]), receivable=str(state["receivable"]))


def exposure_reason(conn, day):
    """Identify accounting work on an unclosed day, even after a full sale."""
    if conn.execute("SELECT 1 FROM paper_sessions WHERE day=?", (day,)).fetchone():
        return "收盘证据不完整"
    if conn.execute("SELECT 1 FROM paper_fills WHERE trade_date=? LIMIT 1", (day,)).fetchone():
        return "存在未结算成交"
    start = window(conn, day, "preopen") or {}
    plan = start.get("plan", {})
    if plan.get("opening") or Decimal(plan.get("receivable", "0")):
        return "存在未结算开盘持仓或应收"
    if start.get("orders") and window(conn, day, "auction") and not window(conn, day, "open"):
        return "竞价结果未核验"
    if conn.execute("SELECT 1 FROM risk_state WHERE breaker_day=?", (day,)).fetchone():
        return "当日触发熔断但未收盘"
    prior = conn.execute(
        """SELECT holdings_json FROM account_snapshots
           WHERE account_kind='paper' AND snapshot_date<? ORDER BY snapshot_date DESC LIMIT 1""",
        (day,),
    ).fetchone()
    if conn.execute("SELECT 1 FROM paper_fills WHERE trade_date<? LIMIT 1", (day,)).fetchone():
        balance = opening_balance(conn, day)
        if balance["opening"] or Decimal(balance["receivable"]):
            return "隔夜持仓或应收未结算"
        prior_close = window(conn, previous_session(date.fromisoformat(day)).isoformat(), "close")
        if prior_close and Decimal(prior_close.get("receivable", "0")):
            return "应收到账待核对"
    elif prior and json.loads(prior[0]):
        return "隔夜持仓缺少成交依据"
    return None


def unsettled(conn, day, *, include_today=False):
    """Read-only, chronological. Also find trading days when no job ran at all."""
    end = date.fromisoformat(day) - (timedelta(0) if include_today else DAY)
    until = end.isoformat()
    outstanding = dict(conn.execute(
        "SELECT day,reason FROM paper_obligations WHERE resolved_at IS NULL AND day<=?",
        (until,),
    ))
    # A saved cash-only snapshot may predate this execution ledger.
    first = conn.execute(
        """SELECT min(day) FROM (
               SELECT min(trade_date) AS day FROM paper_fills
               UNION ALL SELECT min(plan_date) FROM daily_plans
               UNION ALL SELECT min(day) FROM paper_windows
               UNION ALL SELECT min(snapshot_date) FROM account_snapshots WHERE account_kind='paper'
               UNION ALL SELECT breaker_day FROM risk_state
           )"""
    ).fetchone()[0]
    if first and first <= until:
        closed = {r[0] for r in conn.execute(
            """SELECT s.day FROM paper_sessions s
               JOIN account_snapshots a ON a.snapshot_date=s.day AND a.account_kind='paper'
               JOIN paper_windows w ON w.day=s.day AND w.phase='close'
               WHERE s.day<=?""", (until,)
        )}
        current = date.fromisoformat(first)
        while current <= end:
            stamp = current.isoformat()
            if stamp not in closed and stamp not in outstanding and trading_day(current):
                reason = exposure_reason(conn, stamp)
                if reason:
                    outstanding[stamp] = reason
            current += DAY
    return dict(sorted(outstanding.items()))


def _sync(conn, now):
    row = conn.execute(
        """SELECT day,reason,phase FROM paper_obligations
           WHERE resolved_at IS NULL ORDER BY day LIMIT 1"""
    ).fetchone()
    day, reason, phase = tuple(row) if row else (None, None, None)
    conn.execute(
        """UPDATE risk_state SET pending_reconcile=?,pending_reconcile_day=?,
           pending_reconcile_reason=?,pending_reconcile_window=?,updated_at=? WHERE id=1""",
        (int(bool(row)), day, reason, phase, now),
    )


def remember(conn, items, phase, now):
    if not items:
        return
    conn.executemany(
        """INSERT OR IGNORE INTO paper_obligations(day,reason,phase,created_at)
           VALUES(?,?,?,?)""",
        [(day, reason, phase, now) for day, reason in items.items()],
    )
    _sync(conn, now)


def finish(conn, day, now, *, revised=False, resolution="settled"):
    """An observation conflict survives a successful accounting close."""
    if revised:
        conn.execute(
            """INSERT INTO paper_obligations(day,reason,phase,created_at)
               VALUES(?,?,'review',?) ON CONFLICT(day) DO UPDATE SET
               reason=excluded.reason,phase='review' WHERE resolved_at IS NULL""",
            (day, REVISION, now),
        )
    else:
        conn.execute(
            """UPDATE paper_obligations SET resolved_at=?,resolution=?
               WHERE day=? AND resolved_at IS NULL""",
            (now, resolution, day),
        )
    _sync(conn, now)
