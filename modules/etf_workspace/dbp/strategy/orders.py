"""DBP three-window order planning (suggestions only; no broker order API)."""
from __future__ import annotations

from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from typing import Mapping

TICK = D("0.001")
BONDS = ("511010", "511220", "511260")
COMMISSION_RATE = D("0.00005")
MIN_COMMISSION = D("0.2")
LOT = 100


def tick_up(price: D) -> D:
    return price.quantize(TICK, rounding=ROUND_CEILING)


def tick_down(price: D) -> D:
    return price.quantize(TICK, rounding=ROUND_FLOOR)


def commission(price: D, shares: int) -> D:
    return max(MIN_COMMISSION, price * shares * COMMISSION_RATE).quantize(D("0.01"), rounding=ROUND_CEILING)


def target_shares(weight: float, nav: D, price: D, held: int = 0) -> int:
    if weight <= 0 or price <= 0:
        return 0
    budget = nav * D(str(weight))
    return int(budget / price / LOT) * LOT


def _sanitize_targets(weights: Mapping[str, float]) -> dict[str, float]:
    out = {}
    for s, w in weights.items():
        w = float(w)
        if w > 0:
            out[s] = min(w, 0.65)
    total = sum(out.values())
    if total > 0.95:
        out = {s: w * 0.95 / total for s, w in out.items()}
    if "513100" in out and "159941" in out:
        drop = "513100" if out.get("159941", 0) >= out["513100"] else "159941"
        out.pop(drop)
    return out


def plan_orders(weights: Mapping[str, float], nav: D, prices: Mapping[str, float],
                holdings: Mapping[str, int], *, window: str, confirmed_proceeds: D = D(0),
                latest_prices: Mapping[str, float] | None = None, cash: D | None = None) -> list[dict]:
    """Return suggested orders for one window.

    auction: risk buys from opening cash, limit = prior close * 1.01.
    continuous: sells then remaining buys, limit = prior close * 1.005 up / * 0.995 down.
    followup: buys only for deficits not covered by earlier buys, limited by confirmed proceeds.
    """
    if window not in ("auction", "continuous", "followup"):
        raise ValueError("invalid window")
    target_w = _sanitize_targets(weights)
    mapped = {s: float(prices[s]) for s in target_w if s in prices}
    target_qty = {s: target_shares(w, nav, D(str(mapped[s])), holdings.get(s, 0))
                  for s, w in target_w.items() if s in mapped}
    orders = []
    if window == "auction":
        available = D(str(cash)) if cash is not None else nav * D("0.95")
        for s in sorted(target_qty):
            if s in BONDS:
                continue
            gap = target_qty[s] - holdings.get(s, 0)
            if gap <= 0:
                continue
            px = tick_up(D(str(prices[s])) * D("1.01"))
            max_lots = int(available / (px * D("1.02")) / LOT) * LOT
            qty = min(gap, max_lots)
            if qty < LOT:
                continue
            fee = commission(px, qty)
            cost = px * qty + fee
            if cost > available:
                qty = int((available / (px * D("1.02"))) / LOT) * LOT
                if qty < LOT:
                    continue
                fee = commission(px, qty)
                cost = px * qty + fee
            available -= cost
            orders.append({"window": "auction", "symbol": s, "side": "buy", "shares": qty,
                           "limit_price": str(px), "reason": "rebalance_auction_preorder"})
        return orders
    if window == "continuous":
        for s in sorted(set(target_qty) | set(holdings)):
            gap = target_qty.get(s, 0) - holdings.get(s, 0)
            if gap < 0:
                qty = min(-gap, holdings.get(s, 0))
                if qty > 0:
                    ref = prices.get(s)
                    if ref is None:
                        continue
                    px = tick_down(D(str(ref)) * D("0.995"))
                    orders.append({"window": "continuous", "symbol": s, "side": "sell", "shares": qty,
                                   "limit_price": str(px), "reason": "rebalance_continuous_sell"})
        available = D(str(cash)) if cash is not None else nav * D("0.95")
        for s in sorted(target_qty):
            if s in BONDS:
                continue
            gap = target_qty[s] - holdings.get(s, 0)
            if gap <= 0:
                continue
            px = tick_up(D(str(prices[s])) * D("1.005"))
            qty = min(gap, int(available / (px * D("1.02")) / LOT) * LOT)
            if qty < LOT:
                continue
            cost = px * qty + commission(px, qty)
            available -= max(D(0), min(available, cost))
            orders.append({"window": "continuous", "symbol": s, "side": "buy", "shares": qty,
                           "limit_price": str(px), "reason": "rebalance_continuous_buy"})
        return orders
    # followup: requires confirmed proceeds; never spend unconfirmed cash
    if confirmed_proceeds <= 0:
        return []
    lp = latest_prices or prices
    available = D(str(confirmed_proceeds))
    for s in sorted(target_qty):
        if s in BONDS:
            continue
        gap = target_qty[s] - holdings.get(s, 0)
        if gap <= 0 or s not in lp:
            continue
        px = tick_up(D(str(lp[s])) * D("1.005"))
        qty = min(gap, int(available / (px * D("1.02")) / LOT) * LOT)
        if qty < LOT:
            continue
        available -= px * qty + commission(px, qty)
        orders.append({"window": "followup", "symbol": s, "side": "buy", "shares": qty,
                       "limit_price": str(px), "reason": "confirmed_proceeds_followup"})
    return orders
