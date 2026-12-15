"""Manual/paper account accounting for the DBP module (no broker connection)."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal as D
import json

from .store import now_iso
from .strategy.orders import commission

INITIAL = D("60000")


def _rows(conn, table, date=None):
    if table not in ("fills", "paper_fills"):
        raise ValueError(table)
    sql = f"SELECT * FROM {table}"
    args = []
    if date:
        sql += " WHERE trade_date=?"
        args.append(date)
    sql += " ORDER BY trade_date, trade_time, id"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def portfolio(store, kind="manual", prices=None, as_of=None):
    table = "fills" if kind == "manual" else "paper_fills"
    prices = prices or {}
    with store.connect() as conn:
        fills = _rows(conn, table)
    cash = INITIAL
    pos = defaultdict(int)
    cycles = []
    for f in fills:
        sym, side, qty = f["symbol"], f["side"], int(f["shares"])
        px, fee = D(f["price"]), D(f["fee"])
        if side == "buy":
            cash -= px * qty + fee
            pos[sym] += qty
        else:
            cash += px * qty - fee
            pos[sym] -= qty
    # cycle win rate per symbol: track cost/ proceeds FIFO-lite via average cost
    # recompute with per-symbol lots for closed cycles
    by_sym = defaultdict(list)
    for f in fills:
        by_sym[f["symbol"]].append(f)
    wins = closed = 0
    for sym, rows in by_sym.items():
        qty = 0
        cost = D(0)
        for f in rows:
            px, fee, n = D(f["price"]), D(f["fee"]), int(f["shares"])
            if f["side"] == "buy":
                qty += n
                cost += px * n + fee
            else:
                avg = cost / qty if qty else D(0)
                cost -= avg * n
                qty -= n
                if qty == 0:
                    proceeds = px * n - fee
                    closed += 1
                    if proceeds > avg * n:
                        wins += 1
    value = sum((D(str(prices.get(s, 0))) * q for s, q in pos.items() if q > 0), D(0))
    nav = cash + value
    snapshots = []
    with store.connect() as conn:
        snapshots = [dict(r) for r in conn.execute(
            "SELECT * FROM account_snapshots WHERE account_kind=? ORDER BY snapshot_date", (kind,)).fetchall()]
    navs = [D(x["nav"]) for x in snapshots] + [nav]
    peak = max([INITIAL] + navs)
    dd = (peak - nav) / peak if peak else D(0)
    return {"account": kind, "initial": str(INITIAL), "cash": str(cash.quantize(D("0.01"))),
            "positions": {s: q for s, q in sorted(pos.items()) if q},
            "market_value": str(value.quantize(D("0.01"))), "nav": str(nav.quantize(D("0.01"))),
            "drawdown": str(dd.quantize(D("0.000001"))), "wins": wins, "closed": closed,
            "win_rate": wins / closed if closed else 0.0, "fills": len(fills)}


def register_fill(store, kind, *, trade_date, trade_time, symbol, side, shares, price, fee=None,
                  order_id=None, note="", idempotency_key=None):
    table = "fills" if kind == "manual" else "paper_fills"
    shares = int(shares)
    px = D(str(price))
    if px <= 0 or shares <= 0:
        raise ValueError("price and shares must be positive")
    if fee is None:
        fee = commission(px, shares)
    else:
        fee = D(str(fee))
    if idempotency_key:
        with store.connect() as conn:
            existing = conn.execute(f"SELECT id FROM {table} WHERE idempotency_key=?", (idempotency_key,)).fetchone() if table == "fills" else None
            if existing:
                return {"duplicate": True, "id": existing["id"]}
    with store.tx() as conn:
        if table == "fills":
            cur = conn.execute(
                "INSERT INTO fills(idempotency_key, trade_date, trade_time, symbol, side, shares, price, fee, order_id, note, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (idempotency_key, trade_date, trade_time, symbol, side, shares, str(px), str(fee), order_id, note, now_iso()))
        else:
            cur = conn.execute(
                "INSERT INTO paper_fills(trade_date, trade_time, symbol, side, shares, price, fee, note, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (trade_date, trade_time, symbol, side, shares, str(px), str(fee), note, now_iso()))
        fill_id = cur.lastrowid
    store.event("fill_registered", {"account": kind, "id": fill_id, "symbol": symbol, "side": side,
                                    "shares": shares, "price": str(px), "fee": str(fee)}, trade_date)
    return {"duplicate": False, "id": fill_id}
