"""Paper-only execution. An order expires before the next window can use its funds."""

from decimal import Decimal as D
from . import risk
from .strategy import engine, orders
from .strategy.factors import BONDS, NASDAQ
from .strategy.live import SOURCE

SLOTS = {"auction": ("0930", "0930"), "continuous": ("0934", "1032"), "followup": ("1034", "1130")}


def prepare(view, previous, portfolio):
    if view["signal_source"] != SOURCE:
        raise ValueError("未通过实时信号校验")
    portfolio = portfolio.copy()
    for field, exact in [("cash", "exact_cash"), ("nav", "exact_nav"), ("receivable", "exact_due")]:
        if exact in portfolio:
            portfolio[field] = portfolio[exact]
    held = portfolio["positions"]
    memory = previous.get("memory", {})
    banned, fired = engine.exits(memory, view["index"], held, view["adjusted"], view["leader"])
    exiting = set(previous.get("exiting", [])) & set(held)
    if view["signal"] is not None:
        target = {s: w for s, w in view["signal"].items() if s not in banned}
        exiting = set()
        kind = "rebalance"
    else:
        exiting.update(fired & set(held))
        pending = previous.get("kind") == "rebalance" and previous.get("index") == view["index"] - 1
        if pending:
            target = {s: w for s, w in previous["weights"].items() if s not in banned}
            kind = "retry"
        else:
            target = {}
            kind = "stop" if exiting else "hold"
    opening = {s: int(n) for s, n in held.items() if n}
    if kind == "rebalance":
        wanted = {
            s: orders.target_shares(v, D(portfolio["nav"]), D(str(view["prices"][s])))
            for s, v in target.items()
        }
    else:
        wanted = previous.get("wanted", {}).copy()
        for s in exiting:
            wanted[s] = 0
    return {
        **view,
        "wanted": wanted,
        "buy_active": kind in ("rebalance", "retry"),
        "kind": kind,
        "memory": memory,
        "exiting": sorted(exiting),
        "banned": sorted(banned),
        "weights": target,
        "opening": opening,
        "opening_cash": portfolio["cash"],
        "nav": portfolio["nav"],
        "receivable": portfolio.get("receivable", "0"),
    }


def window(plan, slot, positions, cash, tapes=None, sales=D(0), minute=None, fee_min=D(".2")):
    if plan["kind"] == "hold" or (plan["kind"] == "stop" and slot != "continuous"):
        return []
    prices = plan["prices"].copy()
    caps = plan["auction"]
    if slot != "auction":
        caps = {}
        for s, rows in tapes.items():
            if minute not in rows:
                raise ValueError(f"{s} 缺少完整分钟 {minute}")
            px, qty = rows[minute]
            prices[s] = px
            if qty > 0:
                caps[s] = (
                    int(sum(v for m, (_, v) in rows.items() if "0930" <= m <= minute) * 0.01)
                    // 100
                    * 100
                )
    blocked = set(plan["banned"])
    for group in (BONDS, NASDAQ):
        if set(group) & plan["opening"].keys():
            blocked.update(set(group) - plan["opening"].keys())
    held = (
        positions
        if plan["kind"] != "stop"
        else {s: positions[s] for s in plan["exiting"] if s in positions}
    )
    # Keep the target in shares fixed against the same NAV and previous closing prices.
    return orders.plan_orders(
        plan["weights"],
        D(plan["nav"]),
        prices,
        held,
        window=slot,
        cash=max(D(0), cash - sales),
        confirmed_proceeds=min(cash, sales),
        caps=caps,
        blocked=blocked,
        sell_only=plan["kind"] == "stop",
        fee_min=fee_min,
        target_prices=plan["prices"],
    )


def match(order, tape, earliest=None, fee_min=D(".2")):
    """Conservative one-receipt simulation. No fill on a touch or a zero-volume bar."""
    start, end = SLOTS[order["window"]]
    start = max(start, earliest or start)
    limit = D(str(order["limit_price"]))
    buy = order["side"] == "buy"
    for minute, (price, volume) in sorted(tape.items()):
        if minute < start or minute > end or volume < 2000:
            continue
        mark = D(str(price))
        px = orders.tick_up(mark * D("1.0005")) if buy else orders.tick_down(mark * D(".9995"))
        if (buy and px >= limit) or (not buy and px <= limit):
            continue
        qty = min(order["shares"], int(volume) // 2000 * 100)
        if qty:
            return dict(
                symbol=order["symbol"],
                side=order["side"],
                shares=qty,
                price=str(px),
                fee=str(orders.commission(px, qty, fee_min=fee_min)),
                trade_time=minute[:2] + ":" + minute[2:] + ":00",
            )
    return None


def apply(positions, cash, fills):
    sales = D(0)
    for f in sorted(fills, key=lambda item: item["trade_time"]):
        s = f["symbol"]
        sign = 1 if f["side"] == "buy" else -1
        q = f["shares"]
        delta = -sign * q * D(f["price"]) - D(f["fee"])
        if sign < 0:
            sales += delta
        cash += delta
        positions[s] = positions.get(s, 0) + sign * q
        if positions[s] < 0 or cash < 0:
            raise ValueError("纸面账户超出资金或持仓")
        if not positions[s]:
            del positions[s]
    return cash, sales


def trace(plan, tapes, fills, high, *, previous=None):
    positions = plan["opening"].copy()
    cash = D(plan["opening_cash"]) + D(plan["receivable"])
    prices = {s: D(str(price)) for s, price in plan["prices"].items()}
    groups = {}
    for f in fills:
        groups.setdefault(f["trade_time"][:5].replace(":", ""), []).append(f)
    peak = D(str(high))
    worst = D(0)
    # An earlier confirmed peak only applies from that window's end onward.
    # Applying it to the start of the day would introduce a future high.
    boundary = (
        previous["path"][-1][0]
        if previous and previous.get("path") and previous.get("peak") is not None
        and previous.get("worst") is not None
        else None
    )
    values = []
    for stamp in sorted({m for tape in tapes.values() for m in tape} | set(groups)):
        cash, _ = apply(positions, cash, groups.get(stamp, []))
        for f in groups.get(stamp, []):
            if stamp == "0925":
                prices[f["symbol"]] = D(f["price"])
        for s in positions:
            if stamp in tapes[s] and tapes[s][stamp][1] > 0:
                prices[s] = D(str(tapes[s][stamp][0]))
        nav = cash + sum(prices[s] * n for s, n in positions.items())
        if stamp == boundary:
            peak = max(peak, D(previous["peak"]))
            worst = max(worst, D(previous["worst"]))
        peak = max(peak, nav)
        worst = max(worst, risk.drawdown(peak, nav))
        values.append((stamp, float(nav)))
    return values, peak, worst
