"""Pure ETF paper matcher. Decision at minute t, execution against minute t+1."""

from decimal import Decimal as D, ROUND_FLOOR
from .factors import BONDS, NASDAQ

RATE = D(".00005")
MIN_FEE = D(".2")


def fee(px, qty, minimum=MIN_FEE):
    return max(minimum, px * qty * RATE)


def _budgets(needs, cash):
    total = sum(needs.values(), D(0))
    scale = min(D(1), cash / total) if total else D(0)
    return {s: (v * scale).quantize(D(".01"), rounding=ROUND_FLOOR) for s, v in needs.items()}


def _conflict(s, held):
    return any(s in group and any(t != s and held.get(t) for t in group) for group in (BONDS, NASDAQ))


def requests(plan, positions, cash, second=False, minimum=MIN_FEE):
    """Allocate simultaneous limits without spending sale proceeds in the first pass."""
    gaps = {
        s: plan["wanted"].get(s, 0) - positions.get(s, 0) for s in set(positions) | set(plan["wanted"])
    }
    prices = {s: D(str(plan["prices"][s])) for s in gaps}
    needs = {s: prices[s] * n * D("1.02") + minimum for s, n in gaps.items() if n > 0}

    def allowed(s):
        return not (_conflict(s, plan["opening"]) or _conflict(s, positions) or s in plan["banned"])

    if second:
        needs = {s: v for s, v in needs.items() if allowed(s) and gaps[s] >= 100}
    limits = _budgets(needs, cash)
    out = {}
    for s in sorted(gaps):
        if gaps[s] < 0 and not second:
            out[s] = ("sell", -gaps[s], None)
        elif gaps[s] > 0 and allowed(s) and plan["buy_active"] and s in limits:
            n = min(gaps[s] // 100, int(limits[s] / prices[s] / 100)) * 100
            if n:
                out[s] = ("buy", n, limits[s])
    return out


def _send(slot, s, side, n, limit):
    return dict(
        window=slot, symbol=s, side=side, shares=n, limit_price=str(D(limit) / 1000), reason="paper"
    )


def auction(plan, minimum=MIN_FEE):
    orders = []
    for s, (side, n, cash) in requests(
        plan, plan["opening"], D(plan["opening_cash"]), minimum=minimum
    ).items():
        if side != "buy" or s in BONDS or not plan["auction"].get(s):
            continue
        limit = int(D(str(plan["prices"][s])) * 1000) * 101 // 100
        budget = int(cash * 1000)
        cap = min(budget - int(minimum * 1000), 20000 * budget // 20001)
        qty = min(n, plan["auction"][s], cap // limit) // 100 * 100
        if qty > 0:
            orders.append(_send("auction", s, side, qty, limit))
    return orders


def receipt(order, time, quantity, px, minimum):
    price = D(px) / 1000
    return dict(
        symbol=order["symbol"],
        side=order["side"],
        shares=quantity,
        price=str(price),
        fee=str(fee(price, quantity, minimum)),
        trade_time=time[:2] + ":" + time[2:] + ":00",
    )


def cross(order, observation, minimum=MIN_FEE):
    if not observation:
        return None
    price, shares = observation
    slipped = (round(price * 1000) * 10005 + 9999) // 10000
    quantity = min(order["shares"], shares // 2000 * 100)
    if quantity and slipped < D(order["limit_price"]) * 1000:
        return receipt(order, "0925", quantity, slipped, minimum)
    return None


def _affordable(limit, qty, cash, minimum):
    gross = D(limit) / 1000
    return (
        min(qty // 100, int((cash - minimum) / gross / 100), int(cash / (gross * (1 + RATE)) / 100))
        * 100
    )


def simulated_window(
    day,
    plan,
    tapes,
    positions,
    cash,
    first_fills,
    second=False,
    minimum=MIN_FEE,
    *,
    include_pending=False,
    excluded=(),
):
    """Each ticket expires after one minute. No broker orders are submitted."""
    fills = []
    submitted = []
    slot = "followup" if second else "continuous"
    if second and not any(f["side"] == "sell" for f in first_fills):
        return submitted, fills
    start, end = ("1033", "1130") if second else ("0933", "1032")
    book = requests(
        plan,
        positions if second else plan["opening"],
        cash if second else D(plan["opening_cash"]),
        second,
        minimum,
    )
    for s, (side, n, budget) in book.items():
        if s in excluded:
            continue
        buy = side == "buy"
        if not second and buy:
            for fill in first_fills:
                if fill["symbol"] == s and fill["side"] == "buy":
                    n -= fill["shares"]
                    budget -= D(fill["price"]) * fill["shares"] + D(fill["fee"])
        if n <= 0:
            continue
        prior = D(str(plan["prices"][s]))
        cap = 195 if s == "159915" and day >= "2020-08-24" else 95
        cumulative = done = 0
        clock = sorted(t for t in tapes[s] if start <= t <= end)
        # A live observation can price the current minute but cannot fill it yet.
        for i, t in enumerate(clock):
            pending = i + 1 == len(clock)
            if pending and (not include_pending or t == end):
                break
            price, volume = tapes[s][t]
            cumulative += volume
            room = min(n - done, cumulative // 10000 * 100 - done)
            if room <= 0 or price <= 0 or volume <= 0:
                continue
            mark = round(price * 1000)
            limit = mark * 1005 // 1000 if buy else (mark * 995 + 999) // 1000
            sent = _affordable(limit, room, budget, minimum) if buy else room
            if sent <= 0:
                continue
            order = _send(slot, s, side, sent, limit)
            order["priced_at"] = t
            submitted.append(order)
            if pending:
                break
            next_t = clock[i + 1]
            px, vol = tapes[s][next_t]
            current = round(px * 1000)
            if (
                not prior * 500 < current < prior * 1500
                or (current - prior * 1000) * (1 if buy else -1) >= prior * cap
            ):
                continue
            slipped = (current * 10005 + 9999) // 10000 if buy else current * 9995 // 10000
            if (buy and slipped > limit) or (not buy and slipped < limit):
                continue
            qty = min(sent, vol // 2000 * 100)
            if qty <= 0:
                continue
            fill = receipt(order, next_t, qty, slipped, minimum)
            fills.append(fill)
            if buy:
                budget -= D(fill["price"]) * qty + D(fill["fee"])
                if budget < 0:
                    raise ValueError("纸面成交超出分配预算")
            done += qty
            if done == n:
                break
    return submitted, fills
