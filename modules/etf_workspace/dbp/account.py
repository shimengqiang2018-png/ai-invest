"""Manual/paper account accounting for the DBP module (no broker connection)."""

from __future__ import annotations

from collections import defaultdict
from datetime import date as _date
from decimal import Decimal as D, InvalidOperation
import json
from pathlib import Path

from .store import now_iso
from .strategy.orders import commission

INITIAL = D("60000")
_LOT = 100


def _dec(value, name):
    try:
        d = D(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"invalid {name}")
    if not d.is_finite():
        raise ValueError(f"invalid {name}")
    return d


def _fmt_dec(d):
    s = format(d.normalize(), "f")
    return "0" if s in ("-0", "") else s


def _table(kind):
    if kind == "manual":
        return "fills"
    if kind == "paper":
        return "paper_fills"
    raise ValueError("invalid account kind")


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


def _has_corporate_actions(conn):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='corporate_actions'"
    ).fetchone()
    return row is not None


def _configured_actions():
    path = Path(__file__).resolve().parent / "config" / "corporate_actions_v1.json"
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError, KeyError):
        return []
    rows = []
    for item in raw.get("actions", []):
        if not item.get("verified"):
            continue
        rows.append(
            {
                "account_kind": "paper",
                "ex_date": str(item["ex_date"]),
                "symbol": str(item["symbol"]),
                "share_factor": str(item.get("share_factor", "1")),
                "cash_per_share": str(item.get("cash_per_share", "0")),
                "pay_date": str(item.get("pay_date") or item["ex_date"]),
            }
        )
    return rows


def _load_actions(conn, kind):
    rows = []
    if _has_corporate_actions(conn):
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM corporate_actions WHERE account_kind=? ORDER BY ex_date, symbol", (kind,)
            ).fetchall()
        ]
    if kind == "paper":
        known = {(row["ex_date"], row["symbol"]): row for row in rows}
        for row in _configured_actions():
            key = (row["ex_date"], row["symbol"])
            existing = known.get(key)
            if existing is not None:
                if (
                    existing.get("share_factor") != row["share_factor"]
                    or existing.get("cash_per_share") != row["cash_per_share"]
                    or (existing.get("pay_date") or existing["ex_date"]) != row["pay_date"]
                ):
                    raise ValueError(f"公司行动记录冲突 {row['ex_date']} {row['symbol']}")
                continue
            rows.append(row)
            known[key] = row
    rows.sort(key=lambda row: (row["ex_date"], row["symbol"]))
    return rows


def _cutoff(as_of):
    if not as_of:
        return None, None
    s = str(as_of).strip()
    if not s:
        return None, None
    if "T" in s:
        date_part, rest = s.split("T", 1)
        time_part = rest[:8]
    elif " " in s:
        date_part, rest = s.split(" ", 1)
        time_part = rest[:8]
    else:
        date_part, time_part = s[:10], None
    return date_part, time_part


def _fill_in_cutoff(f, cut_date, cut_time):
    if cut_date is None:
        return True
    td = str(f["trade_date"])
    if td < cut_date:
        return True
    if td > cut_date:
        return False
    if cut_time is None:
        return True
    return str(f.get("trade_time") or "") <= cut_time


def _replay(fills, actions, as_of=None, strict=False):
    """Replay fills + corporate actions chronologically.

    Returns available cash (settled only), dividend receivable, positions and
    flat-to-flat holding-cycle win/loss statistics.  Missing prices are handled
    by the caller; this function only deals with cash/positions/cycles.
    """
    cut_date, cut_time = _cutoff(as_of)

    used_fills = [f for f in fills if _fill_in_cutoff(f, cut_date, cut_time)]
    used_fills.sort(
        key=lambda f: (str(f["trade_date"]), str(f.get("trade_time") or ""), int(f.get("id") or 0))
    )

    norm_actions = []
    for a in actions:
        ex = str(a["ex_date"])
        if cut_date is not None and ex > cut_date:
            continue
        raw_sf = a.get("share_factor")
        raw_cps = a.get("cash_per_share")
        sf = _dec(raw_sf if raw_sf not in (None, "") else "1", "share_factor")
        cps = _dec(raw_cps if raw_cps not in (None, "") else "0", "cash_per_share")
        if sf <= 0 or cps < 0:
            raise ValueError("invalid corporate action")
        raw_pay = a.get("pay_date")
        pay = str(raw_pay) if raw_pay not in (None, "") else ex
        # Defensive: a payment cannot precede its ex-date.
        if pay < ex:
            pay = ex
        norm_actions.append(
            {
                "ex_date": ex,
                "symbol": str(a["symbol"]),
                "share_factor": sf,
                "cash_per_share": cps,
                "pay_date": pay,
            }
        )

    fills_by_date = defaultdict(list)
    for f in used_fills:
        fills_by_date[str(f["trade_date"])].append(f)
    actions_by_date = defaultdict(list)
    for a in norm_actions:
        actions_by_date[a["ex_date"]].append(a)

    dates = set(fills_by_date) | set(actions_by_date)
    for a in norm_actions:
        if cut_date is None or a["pay_date"] <= cut_date:
            dates.add(a["pay_date"])

    cash = INITIAL
    receivable = D(0)
    pos = defaultdict(lambda: D(0))
    cycle_pnl = defaultdict(lambda: D(0))
    pending = []
    wins = closed = 0

    for day in sorted(dates):
        # Corporate actions apply at the start of the ex-date, using the
        # holdings from the previous trading day (i.e. before today's fills).
        for a in sorted(actions_by_date.get(day, []), key=lambda x: x["symbol"]):
            sym = a["symbol"]
            pre_qty = pos.get(sym, D(0))
            if pre_qty <= 0:
                continue
            if a["cash_per_share"] > 0:
                amount = pre_qty * a["cash_per_share"]
                receivable += amount
                cycle_pnl[sym] += amount
                pending.append(
                    {"pay_date": a["pay_date"], "symbol": sym, "amount": amount, "paid": False}
                )
            if a["share_factor"] != D(1):
                pos[sym] = pre_qty * a["share_factor"]

        # Cash dividends only become available cash on their pay date.
        for p in pending:
            if not p["paid"] and p["pay_date"] <= day:
                cash += p["amount"]
                receivable -= p["amount"]
                p["paid"] = True

        for f in fills_by_date.get(day, []):
            sym = str(f["symbol"])
            side = f["side"]
            n = D(int(f["shares"]))
            px = _dec(f["price"], "price")
            fee = _dec(f["fee"], "fee")
            if side == "buy":
                cost = px * n + fee
                if strict and cash < cost:
                    raise ValueError("insufficient_cash")
                cash -= cost
                if pos.get(sym, D(0)) == 0:
                    cycle_pnl[sym] = D(0)
                cycle_pnl[sym] -= cost
                pos[sym] = pos.get(sym, D(0)) + n
            elif side == "sell":
                if n > pos.get(sym, D(0)):
                    raise ValueError("sell_exceeds_position")
                proceeds = px * n - fee
                cash += proceeds
                cycle_pnl[sym] += proceeds
                pos[sym] = pos.get(sym, D(0)) - n
                if pos[sym] == 0:
                    closed += 1
                    if cycle_pnl[sym] > 0:
                        wins += 1
                    cycle_pnl[sym] = D(0)
            else:
                raise ValueError("invalid side")

    return {
        "cash": cash,
        "receivable": receivable,
        "positions": pos,
        "wins": wins,
        "closed": closed,
        "fills": len(used_fills),
    }


def _qty_out(q):
    if q == q.to_integral_value():
        return int(q)
    return float(q)


def _q2(value):
    return str(value.quantize(D("0.01")))


def portfolio(store, kind="manual", prices=None, as_of=None):
    table = _table(kind)
    prices = prices or {}
    with store.connect() as conn:
        fills = _rows(conn, table)
        actions = _load_actions(conn, kind)
        cut_date, _ = _cutoff(as_of)
        sql = "SELECT * FROM account_snapshots WHERE account_kind=?"
        args = [kind]
        if cut_date is not None:
            sql += " AND snapshot_date<=?"
            args.append(cut_date)
        sql += " ORDER BY snapshot_date"
        snapshots = [dict(r) for r in conn.execute(sql, args).fetchall()]

    state = _replay(fills, actions, as_of=as_of)
    cash = state["cash"]
    receivable = state["receivable"]
    pos = state["positions"]

    value = D(0)
    for s, q in sorted(pos.items()):
        if q == 0:
            continue
        if q < 0:
            raise ValueError(f"negative position for {s}")
        if s not in prices or prices[s] is None or prices[s] == "":
            raise ValueError(f"missing price for {s}")
        px = _dec(prices[s], "price")
        if px <= 0:
            raise ValueError(f"missing price for {s}")
        value += px * q

    # Unpaid dividends are receivables (part of NAV) but never available cash.
    nav = cash + receivable + value
    navs = [D(str(x["nav"])) for x in snapshots] + [nav]
    peak = max([INITIAL] + navs)
    dd = (peak - nav) / peak if peak > 0 else D(0)
    return {
        "account": kind,
        "initial": str(INITIAL),
        "exact_cash": str(cash),
        "exact_nav": str(nav),
        "exact_due": str(receivable),
        "cash": _q2(cash),
        "receivable": _q2(receivable),
        "positions": {s: _qty_out(q) for s, q in sorted(pos.items()) if q != 0},
        "market_value": _q2(value),
        "nav": _q2(nav),
        "drawdown": str(dd.quantize(D("0.000001"))),
        "wins": state["wins"],
        "closed": state["closed"],
        "win_rate": state["wins"] / state["closed"] if state["closed"] else 0.0,
        "fills": state["fills"],
    }


def _find_duplicate(conn, kind, key):
    if not key:
        return None
    if kind == "manual":
        row = conn.execute("SELECT id FROM fills WHERE idempotency_key=?", (key,)).fetchone()
        return int(row["id"]) if row else None
    # paper_fills has no idempotency_key column in schema.sql; the event log is
    # the durable dedup index, isolated by account kind.
    rows = conn.execute(
        "SELECT detail_json FROM events WHERE event_type='fill_registered' ORDER BY id DESC"
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except Exception:
            continue
        if (
            detail.get("account") == "paper"
            and detail.get("idempotency_key") == key
            and detail.get("id") is not None
        ):
            return int(detail["id"])
    return None


def _validate_candidate(fills, actions, candidate):
    c = dict(candidate)
    c["id"] = max([int(f.get("id") or 0) for f in fills] + [0]) + 1
    _replay(list(fills) + [c], actions, strict=True)


def register_fill(
    store,
    kind,
    *,
    trade_date,
    trade_time,
    symbol,
    side,
    shares,
    price,
    fee=None,
    order_id=None,
    note="",
    idempotency_key=None,
):
    table = _table(kind)
    if side not in ("buy", "sell"):
        raise ValueError("invalid side")
    if not trade_date or not str(trade_date).strip():
        raise ValueError("trade_date required")
    if symbol is None or not str(symbol).strip():
        raise ValueError("symbol required")
    symbol = str(symbol).strip()
    trade_date = str(trade_date).strip()
    trade_time = str(trade_time).strip() if trade_time is not None else "00:00:00"

    if isinstance(shares, bool):
        raise ValueError("invalid shares")
    try:
        if isinstance(shares, float) and not shares.is_integer():
            raise ValueError("invalid shares")
        if isinstance(shares, D) and shares != shares.to_integral_value():
            raise ValueError("invalid shares")
        shares = int(shares)
    except (TypeError, ValueError, InvalidOperation):
        raise ValueError("invalid shares")
    if shares <= 0:
        raise ValueError("shares must be positive")
    if shares % _LOT != 0:
        raise ValueError(
            "buy_must_be_100_share_lots" if side == "buy" else "sell_must_be_100_share_lots"
        )

    px = _dec(price, "price")
    if px <= 0:
        raise ValueError("price must be positive")
    if fee is None:
        fee = commission(px, shares)
    else:
        fee = _dec(fee, "fee")
    if fee < 0:
        raise ValueError("fee must be non-negative")

    with store.tx() as conn:
        existing_id = _find_duplicate(conn, kind, idempotency_key)
        if existing_id is not None:
            return {"duplicate": True, "id": existing_id}

        fills = _rows(conn, table)
        actions = _load_actions(conn, kind)
        candidate = {
            "trade_date": trade_date,
            "trade_time": trade_time,
            "symbol": symbol,
            "side": side,
            "shares": shares,
            "price": px,
            "fee": fee,
        }
        # Validates lot/fee/position and sufficient cash INCLUDING fee at the
        # candidate's chronological position in the ledger.
        _validate_candidate(fills, actions, candidate)

        if kind == "manual":
            cur = conn.execute(
                "INSERT INTO fills(idempotency_key, trade_date, trade_time, symbol, side, shares, price, fee, order_id, note, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    idempotency_key,
                    trade_date,
                    trade_time,
                    symbol,
                    side,
                    shares,
                    str(px),
                    str(fee),
                    order_id,
                    note,
                    now_iso(),
                ),
            )
        else:
            cur = conn.execute(
                "INSERT INTO paper_fills(trade_date, trade_time, symbol, side, shares, price, fee, note, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (trade_date, trade_time, symbol, side, shares, str(px), str(fee), note, now_iso()),
            )
        fill_id = cur.lastrowid
        detail = {
            "account": kind,
            "id": fill_id,
            "symbol": symbol,
            "side": side,
            "shares": shares,
            "price": str(px),
            "fee": str(fee),
        }
        if idempotency_key:
            detail["idempotency_key"] = idempotency_key
        conn.execute(
            "INSERT INTO events(created_at, event_type, plan_date, detail_json) VALUES(?,?,?,?)",
            (now_iso(), "fill_registered", trade_date, json.dumps(detail, ensure_ascii=False)),
        )

    return {"duplicate": False, "id": fill_id}


def _norm_action_date(value, name):
    s = str(value).strip()
    try:
        parsed = _date.fromisoformat(s)
    except ValueError:
        raise ValueError(f"invalid {name}")
    return parsed.isoformat()


def register_corporate_action(
    store, kind, ex_date=None, symbol=None, share_factor=None, cash_per_share=None, pay_date=None
):
    _table(kind)
    if ex_date is None or str(ex_date).strip() == "":
        raise ValueError("ex_date required")
    ex_date = _norm_action_date(ex_date, "ex_date")
    if symbol is None or str(symbol).strip() == "":
        raise ValueError("symbol required")
    symbol = str(symbol).strip()

    raw_sf = share_factor
    sf = _dec(raw_sf if raw_sf not in (None, "") else "1", "share_factor")
    if sf <= 0:
        raise ValueError("share_factor must be positive")
    raw_cps = cash_per_share
    cps = _dec(raw_cps if raw_cps not in (None, "") else "0", "cash_per_share")
    if cps < 0:
        raise ValueError("cash_per_share must be non-negative")
    pay = (
        None
        if pay_date is None or str(pay_date).strip() == ""
        else _norm_action_date(pay_date, "pay_date")
    )
    if pay is not None and pay < ex_date:
        raise ValueError("pay_date before ex_date")
    if cps > 0 and pay is None:
        pay = ex_date

    sf_s, cps_s = _fmt_dec(sf), _fmt_dec(cps)
    # pay_date is NOT NULL in schema.sql; "" means "same as ex_date" for splits.
    db_pay = pay if pay is not None else ""
    with store.tx() as conn:
        if not _has_corporate_actions(conn):
            raise RuntimeError("corporate_actions table missing; apply schema.sql first")
        dup = (
            conn.execute(
                "SELECT 1 FROM corporate_actions WHERE account_kind=? AND ex_date=? AND symbol=?",
                (kind, ex_date, symbol),
            ).fetchone()
            is not None
        )
        conn.execute(
            "INSERT INTO corporate_actions(account_kind, ex_date, symbol, share_factor, cash_per_share, pay_date) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(account_kind,ex_date,symbol) DO UPDATE SET "
            "share_factor=excluded.share_factor, cash_per_share=excluded.cash_per_share, pay_date=excluded.pay_date",
            (kind, ex_date, symbol, sf_s, cps_s, db_pay),
        )
        conn.execute(
            "INSERT INTO events(created_at, event_type, plan_date, detail_json) VALUES(?,?,?,?)",
            (
                now_iso(),
                "corporate_action_registered",
                ex_date,
                json.dumps(
                    {
                        "account": kind,
                        "ex_date": ex_date,
                        "symbol": symbol,
                        "share_factor": sf_s,
                        "cash_per_share": cps_s,
                        "pay_date": db_pay,
                        "duplicate": dup,
                    },
                    ensure_ascii=False,
                ),
            ),
        )
    return {
        "duplicate": dup,
        "account": kind,
        "ex_date": ex_date,
        "symbol": symbol,
        "share_factor": sf_s,
        "cash_per_share": cps_s,
        "pay_date": db_pay,
    }


# Convenience aliases.
register_action = register_corporate_action
add_corporate_action = register_corporate_action
record_corporate_action = register_corporate_action
