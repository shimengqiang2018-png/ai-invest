"""DBP three-window order planning (suggestions only; no broker order API)."""

from __future__ import annotations

from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from typing import Mapping

from .factors import BONDS, NASDAQ
from .execution import MIN_FEE as MIN_COMMISSION, RATE as COMMISSION_RATE

TICK = D("0.001")
LOT = 100

# At most one member of a family may be held at a time.  Bonds are one family
# (dynamic bond sleeve switches bonds across days); the two Nasdaq trackers are
# another.  Keeping this here avoids importing a research package at runtime.
_FAMILIES = (frozenset(BONDS), frozenset(NASDAQ))


def tick_up(price: D) -> D:
    return price.quantize(TICK, rounding=ROUND_CEILING)


def tick_down(price: D) -> D:
    return price.quantize(TICK, rounding=ROUND_FLOOR)


def commission(
    price: D, shares: int, *, fee_min: D = MIN_COMMISSION, fee_rate: D = COMMISSION_RATE
) -> D:
    """Fee of a hypothetical fill.  The two-argument call keeps the original API."""
    return max(fee_min, price * shares * fee_rate).quantize(D("0.01"), rounding=ROUND_CEILING)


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


def _conflict(a: str, b: str) -> bool:
    """True when two symbols belong to the same mutually exclusive family."""
    return a == b or any(a in family and b in family for family in _FAMILIES)


def _affordable_lots(price: D, available: D, max_lots: int, fee_min: D, fee_rate: D) -> int:
    """Largest whole-lot quantity whose gross cost plus fee fits in available cash."""
    if price <= 0 or available <= 0 or max_lots <= 0:
        return 0
    lo, hi = 0, max_lots
    while lo < hi:
        mid = (lo + hi + 1) // 2
        qty = mid * LOT
        cost = price * qty + commission(price, qty, fee_min=fee_min, fee_rate=fee_rate)
        if cost <= available:
            lo = mid
        else:
            hi = mid - 1
    return lo


def plan_orders(
    weights: Mapping[str, float],
    nav: D,
    prices: Mapping[str, float],
    holdings: Mapping[str, int],
    *,
    window: str,
    confirmed_proceeds: D = D(0),
    latest_prices: Mapping[str, float] | None = None,
    cash: D | None = None,
    caps: Mapping[str, int] | None = None,
    blocked: set[str] | None = None,
    sell_only: bool = False,
    fee_min: D = MIN_COMMISSION,
    fee_rate: D = COMMISSION_RATE,
    target_prices: Mapping[str, float] | None = None,
) -> list[dict]:
    """Return suggested orders for one window.  Never contacts a broker.

    All reference prices come from ``prices`` (the caller passes the prior
    close for auction and the last complete minute price for continuous and
    followup).  ``latest_prices`` remains accepted for API compatibility.

    auction     risk buys only; limit = prior close * 1.01 floored to 0.001;
                spending limited to opening cash.
    continuous  sells first using opening cash only (sale proceeds are not
                reused), then buys including bonds; limit = minute price
                * 1.005 floored to 0.001 for buys and * 0.995 ceiled to 0.001
                for sells.
    followup    buys only from confirmed proceeds, same 0.5% limits as
                continuous.

    ``caps`` is a per-window per-symbol whole-share reporting ceiling supplied
    by the caller (missing symbol means zero when caps is provided).  ``blocked``
    forbids new buys for the named symbols today.  ``sell_only`` suppresses all
    buys.  Fee overrides flow through to commission and affordability checks.
    """
    if window not in ("auction", "continuous", "followup"):
        raise ValueError("invalid window")

    target_w = _sanitize_targets(weights)
    anchor = target_prices or prices
    mapped = {s: float(anchor[s]) for s in target_w if s in anchor and float(anchor[s]) > 0}
    target_qty = {
        s: target_shares(w, nav, D(str(mapped[s])), holdings.get(s, 0))
        for s, w in target_w.items()
        if s in mapped
    }

    blocked_set = set(blocked or ())
    # Bonds / Nasdaq members still held were not cleared today: a different
    # member of the same family may not be bought.
    held = {s for s, q in holdings.items() if q and q > 0}

    def cap_lots(symbol: str) -> int | None:
        if caps is None:
            return None
        return max(0, int(caps.get(symbol, 0))) // LOT

    def can_buy(symbol: str, bought: set[str]) -> bool:
        if sell_only or symbol in blocked_set:
            return False
        if window == "auction" and symbol in BONDS:
            return False
        if any(k != symbol and _conflict(symbol, k) for k in held):
            return False
        return not any(k != symbol and _conflict(symbol, k) for k in bought)

    def buy_order(symbol: str, gap: int, ref: D, available: D, bought: set[str]):
        """Return (qty, limit) or (0, None) when the order is not allowed."""
        if gap < LOT or ref <= 0 or not can_buy(symbol, bought):
            return 0, None
        multiplier = D("1.01") if window == "auction" else D("1.005")
        limit = tick_down(ref * multiplier)  # buy limit rounds down to the millesimal
        if limit <= 0:
            return 0, None
        upper = gap // LOT
        ceiling = cap_lots(symbol)
        if ceiling is not None:
            upper = min(upper, ceiling)
        lots = _affordable_lots(limit, available, upper, fee_min, fee_rate)
        if lots <= 0:
            return 0, None
        return lots * LOT, limit

    orders: list[dict] = []

    if window == "auction":
        # Auction is risk buys only: bonds are never submitted here and there
        # are no sell orders, so sell_only produces nothing.
        available = D(str(cash)) if cash is not None else nav * D("0.95")
        bought: set[str] = set()
        for s in sorted(target_qty):
            gap = target_qty[s] - holdings.get(s, 0)
            qty, limit = buy_order(s, gap, D(str(prices[s])), available, bought)
            if not qty:
                continue
            available -= limit * qty + commission(limit, qty, fee_min=fee_min, fee_rate=fee_rate)
            bought.add(s)
            orders.append(
                {
                    "window": "auction",
                    "symbol": s,
                    "side": "buy",
                    "shares": qty,
                    "limit_price": str(limit),
                    "reason": "rebalance_auction_preorder",
                }
            )
        return orders

    if window == "continuous":
        # Sells come first.  Their proceeds are deliberately NOT added to the
        # buy budget: only opening cash may fund a continuous buy.
        for s in sorted(set(target_qty) | set(holdings)):
            if s in target_w and s not in target_qty:
                continue
            gap = target_qty.get(s, 0) - holdings.get(s, 0)
            if gap >= 0:
                continue
            qty = min(-gap, holdings.get(s, 0))
            ceiling = cap_lots(s)
            if ceiling is not None:
                qty = min(qty, ceiling * LOT)
            if qty <= 0:
                continue
            ref = prices.get(s)
            if ref is None or float(ref) <= 0:
                continue  # missing price must not create an erroneous sell
            limit = tick_up(D(str(ref)) * D("0.995"))  # sell limit rounds up
            if limit <= 0:
                continue
            orders.append(
                {
                    "window": "continuous",
                    "symbol": s,
                    "side": "sell",
                    "shares": qty,
                    "limit_price": str(limit),
                    "reason": "rebalance_continuous_sell",
                }
            )

        available = D(str(cash)) if cash is not None else nav * D("0.95")
        bought: set[str] = set()
        for s in sorted(target_qty):
            ref = prices.get(s)
            if ref is None or float(ref) <= 0:
                continue
            gap = target_qty[s] - holdings.get(s, 0)
            qty, limit = buy_order(s, gap, D(str(ref)), available, bought)
            if not qty:
                continue
            available -= limit * qty + commission(limit, qty, fee_min=fee_min, fee_rate=fee_rate)
            bought.add(s)
            orders.append(
                {
                    "window": "continuous",
                    "symbol": s,
                    "side": "buy",
                    "shares": qty,
                    "limit_price": str(limit),
                    "reason": "rebalance_continuous_buy",
                }
            )
        return orders

    # followup: spend only confirmed proceeds, never unconfirmed cash.
    if confirmed_proceeds <= 0 or sell_only:
        return orders
    available = D(str(confirmed_proceeds))
    ref_map = latest_prices or prices
    bought: set[str] = set()
    for s in sorted(target_qty):
        ref = ref_map.get(s)
        if ref is None or float(ref) <= 0:
            continue
        gap = target_qty[s] - holdings.get(s, 0)
        qty, limit = buy_order(s, gap, D(str(ref)), available, bought)
        if not qty:
            continue
        available -= limit * qty + commission(limit, qty, fee_min=fee_min, fee_rate=fee_rate)
        bought.add(s)
        orders.append(
            {
                "window": "followup",
                "symbol": s,
                "side": "buy",
                "shares": qty,
                "limit_price": str(limit),
                "reason": "confirmed_proceeds_followup",
            }
        )
    return orders
