"""Paper settlement obligations, independent of trading permissions and sample credit."""

from __future__ import annotations

import json
from collections import Counter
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


def receipt_key(fill):
    return (fill["trade_time"], fill["symbol"], fill["side"], fill["shares"],
            Decimal(fill["price"]), Decimal(fill["fee"]))


def _verified_fills(conn, day):
    """Compare receipts as a multiset, including identical partial fills."""
    fills = account._rows(conn, "paper_fills")
    actual = Counter((f["trade_date"], receipt_key(f)) for f in fills if f["trade_date"] <= day)
    expected = Counter(
        (stamp, receipt_key(json.loads(raw)))
        for stamp, raw in conn.execute(
            """SELECT w.day,f.value FROM paper_windows w, json_each(w.payload,'$.fills') f
               WHERE w.day<=?""", (day,)
        )
    )
    if actual != expected:
        mismatch = min(stamp for stamp, _ in (actual - expected) + (expected - actual))
        raise ValueError("窗口与成交账本不一致，需核验 " + mismatch)
    return fills


def _verify_close(close, state, cash, holdings, nav):
    positions = {s: n for s, n in state["positions"].items() if n}
    if (not close or positions != holdings or positions != close["positions"]
            or state["cash"] != Decimal(cash) or state["cash"] != Decimal(close["cash"])
            or state["receivable"] != Decimal(close.get("receivable", "0"))):
        raise ValueError("收盘余额与已确认成交或应收不符")
    value = state["cash"] + state["receivable"] + sum(
        qty * Decimal(str(close["prices"][s])) for s, qty in positions.items()
    )
    if value != Decimal(nav) or value != Decimal(close["nav"]):
        raise ValueError("收盘净值与账本不符")


def opening_balance(conn, day, *, fills=None):
    """Reconstruct settled cash, positions and due before today's first receipt."""
    if fills is None:
        fills = _verified_fills(conn, day)
    prior = conn.execute(
        """SELECT snapshot_date,cash,holdings_json,nav FROM account_snapshots
           WHERE account_kind='paper' AND snapshot_date<? ORDER BY snapshot_date DESC LIMIT 1""",
        (day,),
    ).fetchone()
    if prior:
        stamp, cash, holdings, nav = prior
        closed = account._replay(fills, account._load_actions(conn, "paper", as_of=stamp),
                                 as_of=stamp, strict=True)
        _verify_close(window(conn, stamp, "close"), closed, cash, json.loads(holdings), nav)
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


def verify_window(conn, day, phase):
    """Run inside the write transaction, including the just-inserted receipts."""
    fills = _verified_fills(conn, day)
    balance = opening_balance(conn, day, fills=fills)
    start = window(conn, day, "preopen")
    actions = account._load_actions(conn, "paper", as_of=day)
    if start:
        plan = start["plan"]
        saved = conn.execute("SELECT diagnostics_json FROM daily_plans WHERE plan_date=?", (day,)).fetchone()
        if not saved or json.loads(saved[0]) != plan:
            raise ValueError("盘前窗口与计划不一致")
        if "actions" in plan and plan["actions"] != actions:
            raise ValueError("盘前后公司行动变更，需复核")
        if plan["opening"] != balance["opening"] or any(
            Decimal(plan[k]) != Decimal(balance[k]) for k in ("opening_cash", "receivable")
        ):
            raise ValueError("盘前余额与账本回放不一致")
    if phase == "close":
        state = account._replay(fills, actions, as_of=day, strict=True)
        cash, holdings, nav = conn.execute(
            "SELECT cash,holdings_json,nav FROM account_snapshots WHERE account_kind='paper' AND snapshot_date=?",
            (day,),
        ).fetchone()
        _verify_close(window(conn, day, "close"), state, cash, json.loads(holdings), nav)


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
        """INSERT INTO paper_obligations(day,reason,phase,created_at)
           VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET reason=excluded.reason,
           phase=excluded.phase,created_at=excluded.created_at,resolved_at=NULL,resolution=NULL
           WHERE resolved_at IS NOT NULL""",
        [(day, reason, phase, now) for day, reason in items.items()],
    )
    _sync(conn, now)


def retry_succeeded(conn, day, phase, now):
    if conn.execute(
        """UPDATE paper_obligations SET resolved_at=?,resolution='retry'
           WHERE day=? AND phase=? AND resolved_at IS NULL""", (now, day, phase)
    ).rowcount:
        _sync(conn, now)


def finish(conn, day, now, *, revised=False, incomplete_path=False, resolution="settled"):
    """An observation conflict survives a successful accounting close."""
    if revised or incomplete_path:
        conn.execute(
            """INSERT INTO paper_obligations(day,reason,phase,created_at)
               VALUES(?,?,'review',?) ON CONFLICT(day) DO UPDATE SET
               reason=excluded.reason,phase='review',resolved_at=NULL,resolution=NULL""",
            (day, REVISION if revised else "缺少分钟路径，仅核算已知回撤，需复核", now),
        )
    else:
        conn.execute(
            """UPDATE paper_obligations SET resolved_at=?,resolution=?
               WHERE day=? AND resolved_at IS NULL""",
            (now, resolution, day),
        )
    _sync(conn, now)


def parent_digest(conn, day, phase):
    """Fingerprint the inputs read outside BEGIN IMMEDIATE, excluding the mergeable auction itself."""
    from .diagnostics import digest
    import hashlib

    prior = day if phase != "preopen" else None
    row = conn.execute(
        """SELECT plan_date,status,diagnostics_json,document FROM daily_plans
           LEFT JOIN signal_checkpoints ON day=plan_date WHERE plan_date<=?
           ORDER BY plan_date DESC LIMIT 1""", (day,)
    ).fetchone()
    parent = None
    if row:
        parent = [*row[:3], hashlib.sha256(row[3] or b"").hexdigest()]
    windows = [list(r) for r in conn.execute(
        """SELECT phase,payload FROM paper_windows WHERE day=? AND phase<>? ORDER BY phase""",
        (prior or (row[0] if row else None), phase if prior else ""),
    )]
    risk = list(conn.execute("SELECT * FROM risk_state WHERE id=1").fetchone())
    return digest([parent, windows, risk, account._load_actions(conn, "paper", as_of=day)])


def evidence_conflict(conn, day):
    return bool(conn.execute(
        "SELECT 1 FROM events WHERE plan_date=? AND event_type='execution_conflict' LIMIT 1", (day,)
    ).fetchone())
