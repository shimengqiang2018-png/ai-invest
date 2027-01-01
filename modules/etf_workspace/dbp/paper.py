"""Paper-only execution. An order expires before the next window can use its funds."""

from copy import deepcopy
from decimal import Decimal as D
from datetime import date, timedelta
from tools.trading_calendar import trading_day
from . import risk
from .strategy import engine, orders
from .strategy.factors import BONDS, NASDAQ
from .strategy.live import SOURCE

SLOTS = {"auction": ("0930", "0930"), "continuous": ("0934", "1032"), "followup": ("1034", "1130")}


def _next_trading_day(day):
    current = date.fromisoformat(day) + timedelta(days=1)
    while not trading_day(current):
        current += timedelta(days=1)
    return current.isoformat()


def _scale_wanted(wanted, view, previous):
    """Carry share targets across splits that occurred after the previous plan."""
    actions = view.get("actions") or []
    previous_asof = previous.get("asof")
    if not actions or not previous_asof or not wanted:
        return wanted
    previous_plan_day = _next_trading_day(previous_asof)
    factors = {}
    for event in actions:
        symbol = event.get("symbol")
        if symbol in wanted and event.get("ex_date", "") > previous_plan_day:
            factor = D(str(event.get("share_factor", "1")))
            if factor <= 0:
                raise ValueError("公司行动拆股比例非法")
            factors[symbol] = factors.get(symbol, D(1)) * factor
    for symbol, factor in factors.items():
        if factor != 1:
            wanted[symbol] = int(D(str(wanted[symbol])) * factor) // 100 * 100
    return wanted


def scale_targets(wanted, view, previous):
    return _scale_wanted(wanted, view, previous)


def prepare(view, previous, portfolio, *, scale_wanted=True):
    if view["signal_source"] != SOURCE:
        raise ValueError("未通过实时信号校验")
    portfolio = portfolio.copy()
    for field, exact in [("cash", "exact_cash"), ("nav", "exact_nav"), ("receivable", "exact_due")]:
        if exact in portfolio:
            portfolio[field] = portfolio[exact]
    held = portfolio["positions"]
    memory = deepcopy(previous.get("memory", {}))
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
    opening = {}
    for s, n in held.items():
        if not n:
            continue
        quantity = D(str(n))
        if quantity != quantity.to_integral_value():
            raise ValueError(f"未核验的零碎份额 {s}")
        opening[s] = int(quantity)
    if kind == "rebalance":
        wanted = {
            s: orders.target_shares(v, D(portfolio["nav"]), D(str(view["prices"][s])))
            for s, v in target.items()
        }
    else:
        wanted = previous.get("wanted", {}).copy()
        if scale_wanted:
            wanted = _scale_wanted(wanted, view, previous)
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
    cash = D(plan["opening_cash"])
    receivable = D(plan["receivable"])
    prices = {s: D(str(price)) for s, price in plan["prices"].items()}
    groups = {}
    for f in fills:
        groups.setdefault(f["trade_time"][:5].replace(":", ""), []).append(f)
    peak = D(str(high))
    worst = D(0)
    # A full replay belongs to a single revision. A previously observed
    # drawdown remains auditable but its peak must never price this tape.
    values = []
    for stamp in sorted({m for tape in tapes.values() for m in tape} | set(groups)):
        cash, _ = apply(positions, cash, groups.get(stamp, []))
        for f in groups.get(stamp, []):
            if stamp == "0925":
                prices[f["symbol"]] = D(f["price"])
        for s in positions:
            if stamp in tapes[s]:
                prices[s] = D(str(tapes[s][stamp][0]))
        nav = cash + receivable + sum(prices[s] * n for s, n in positions.items())
        peak = max(peak, nav)
        worst = max(worst, risk.drawdown(peak, nav))
        values.append((stamp, float(nav)))
    if previous and previous.get("worst") is not None:
        worst = max(worst, D(str(previous["worst"])))
    return values, peak, worst


def carry_state(previous, prior_day, status, close, expected, view, positions):
    """Carry exactly the existing sell obligations. Return the original intent separately."""
    reasons = []
    if prior_day:
        if status == "cancelled":
            reasons.append("cancelled")
        if prior_day != expected:
            reasons.append("missing_session")
        if not close:
            reasons.append("missing_close")
        else:
            reasons.extend(k for k in ("valuation_only", "revised", "excluded") if close.get(k))
    scaled = previous.get("wanted")
    if scaled is not None and view["signal"] is None and status != "cancelled":
        scaled = scale_targets(scaled.copy(), view, previous)
    carry = previous.copy()
    if reasons:
        wanted = dict(positions)
        exiting = set()
        if status != "cancelled":
            exiting = set(previous.get("exiting", ())).intersection(s for s, n in positions.items() if n)
            if scaled is not None and view["signal"] is None:
                for s, held in positions.items():
                    target = scaled.get(s, 0)
                    if isinstance(target, (int, float)) and 0 <= target < held:
                        wanted[s] = int(target)
            wanted.update(dict.fromkeys(exiting, 0))
        carry.update(kind="stop" if exiting else "hold", wanted=wanted, weights={}, exiting=sorted(exiting))
    elif scaled is not None:
        carry["wanted"] = scaled
    return carry, scaled, reasons
