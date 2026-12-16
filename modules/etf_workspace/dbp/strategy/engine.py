"""Streaming DBP signal engine. All market observations precede the decision date."""

from collections import Counter
from datetime import date
from math import tanh

from .factors import (
    BONDS,
    CORE,
    NASDAQ,
    POOL,
    bond_pick,
    dip_pick,
    falling,
    momentum,
    nasdaq,
    parity,
    update_trend,
    weak,
)

US = {"159941": "QQQ", "513100": "QQQ", "513500": "SPY"}


def observe(series, value):
    prices, trend = series
    prices.append(value)
    trend.append(update_trend(prices, trend))
    del prices[:-26]
    del trend[:-21]


def initial():
    return dict(
        day=None,
        hist={s: [] for s in POOL},
        series={s: [[], []] for s in (*CORE, "QQQ", "SPY")},
        leader="start",
        core={},
        peak=0,
        cool={},
        index=0,
        prev={},
        bond=None,
        bond_month="",
        sleeve_month="",
        sleeve={},
        pick=None,
    )


def append(state, day, bars):
    if state["day"] and state["day"] >= day:
        raise ValueError("out of order market data")
    for s in POOL:
        row = bars[s]
        history = state["hist"][s]
        history.append(row)
        del history[:-121]
        if row and s in CORE:
            observe(state["series"][s], row[0])
    state["day"] = day


def select(state, macro):
    hist = state["hist"]
    rep = nasdaq(hist)
    i = state["index"]
    current = state["leader"]
    if current in CORE and hist[current][-1]:
        close, high = hist[current][-1][:2]
        state["peak"] = max(state["peak"], high)
        if close <= 0.95 * state["peak"]:
            state["cool"][current] = i + 5
    scores = {}
    for s in CORE:
        prices, trend = state["series"][s]
        if not hist[s][-1] or len(prices) < 26 or weak(prices, trend):
            continue
        if s not in ("518880", "159985") and not macro["term"]:
            continue
        if s in NASDAQ and s != rep:
            continue
        if s in US:
            source, flt = state["series"][US[s]]
            score = 0 if weak(source, flt) else momentum(source) * macro["fx"]
        else:
            score = momentum(prices)
        if 0 < score < 5 and i >= state["cool"].get(s, 0):
            scores[s] = score
    best = max(scores, key=lambda s: (scores[s], s), default=None)
    if current in scores and scores[best] <= 1.25 * scores[current]:
        best = current
    return best, rep, scores


def combine(core, sleeve):
    weights = Counter()
    for book, scale in ((core, 0.8), (sleeve, 0.2)):
        for s, w in book.items():
            weights[s] += scale * w
    w = dict(weights.most_common(4))
    if all(s in w for s in NASDAQ):
        keep, drop = NASDAQ if NASDAQ[0] in core else NASDAQ[::-1]
        w[keep] += w.pop(drop)
    w = {s: min(0.65, v) for s, v in w.items() if v > 0}
    scale = min(1, 0.95 / max(0.001, sum(w.values())))
    return {s: round(v * scale, 5) for s, v in w.items()}


def step(state, day, macro):
    """None means no rebalance. An empty mapping explicitly targets cash."""
    if day <= state["day"] or state.get("reviewed", "") >= day:
        raise ValueError("invalid decision clock")
    for s in ("QQQ", "SPY"):
        for value in macro[s]:
            observe(state["series"][s], value)
    state["reviewed"] = day
    state["index"] += 1
    leader, rep, scores = select(state, macro)
    state["scores"] = scores
    changed = leader != state["leader"]
    if changed:
        state["leader"] = leader
        state["peak"] = 0
        weight = round(0.5 + 0.12 * tanh(macro["eur"] / 0.02), 4)
        state["core"] = {leader: weight} if leader else {}
    hist = state["hist"]
    weekly = (
        date.fromisoformat(day).isocalendar()[:2] != date.fromisoformat(state["day"]).isocalendar()[:2]
    )
    if weekly:
        if state["sleeve_month"] != day[:7]:
            state["sleeve"] = parity(hist, rep)
            state["sleeve_month"] = day[:7]
        state["pick"] = dip_pick(hist)
        state["nas"] = macro["nas"]
    if not changed and not weekly:
        return None
    w = combine(state["core"], state["sleeve"])
    q = state["nas"]
    for s in NASDAQ:
        if s in w:
            w[s] = round(min(0.65, w[s] * (0.8 if q >= 0.9 else 1.2 if q <= 0.10000000001 else 1)), 10)
    pick = state["pick"]
    if pick:
        w[pick] = round(min(0.65, w.get(pick, 0) + min(0.95 - sum(w.values()), 0.1)), 8)
    middle = w.copy()
    for s in w:
        if s != "511010" and falling(hist[s]):
            w[s] = round(w[s] - 0.5 * max(0, w[s] - state["prev"].get(s, 0)), 10)
    state["prev"] = middle
    if state["bond_month"] != day[:7]:
        state["bond"] = bond_pick(hist)
        state["bond_month"] = day[:7]
    w.pop("511010", None)
    w = {s: v for s, v in w.items() if v > 0}
    budget = round(min(0.35, 0.90 - sum(w.values())), 10)
    if state["bond"] and budget > 0:
        w[state["bond"]] = budget
    state["last_target"] = w
    state["target_day"] = day
    return w


def exits(memory, index, held, closes, leader):
    """Settled satellite positions share a cooldown across Nasdaq substitutes."""
    peak = memory.setdefault("peak", {})
    cooldown = memory.setdefault("cool", {})
    peak = {
        s: max(peak.get(s, 0), closes[s]) if s in closes else peak.get(s, 0)
        for s in held
        if s not in BONDS
    }
    memory["peak"] = peak
    fired = set()
    for s, high in peak.items():
        if s == leader or cooldown.get(s, 0) > index or s not in closes:
            continue
        if closes[s] <= 0.95 * high:
            for code in NASDAQ if s in NASDAQ else (s,):
                cooldown[code] = index + 5
                if code != leader:
                    fired.add(code)
    return {s for s, end in cooldown.items() if end > index and s != leader}, fired
