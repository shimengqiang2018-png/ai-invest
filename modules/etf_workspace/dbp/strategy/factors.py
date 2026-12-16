"""Daily indicators. Lists are chronological and end at the last known close."""

from math import expm1, log, sqrt
from statistics import mean, median, stdev

NASDAQ = ("159941", "513100")
BONDS = ("511010", "511220", "511260")
CORE = ("159915", "159941", "513030", "513520", "159985", "518880", "513100", "513500")
DIP = ("510300", "510500", "159915", "518880")
GROUPS = (
    ("510300", "159915", "510880"),
    ("513500", "513100", "159941", "159920", "513030", "513520"),
    ("518880", "159985"),
    ("511010",),
)
POOL = tuple(dict.fromkeys(s for group in (*GROUPS, DIP, BONDS) for s in group))


def update_trend(prices, trend):
    """Append one LLT(80) observation, preserving its two recursive states."""
    a = 2 / 81
    if len(prices) < 3:
        return prices[-1]
    return (
        (a - a * a / 4) * prices[-1]
        + a * a / 2 * prices[-2]
        - (a - 3 * a * a / 4) * prices[-3]
        + 2 * (1 - a) * trend[-1]
        - (1 - a) ** 2 * trend[-2]
    )


def weak(x, trend):
    return len(trend) > 20 and x[-1] < trend[-1] and trend[-1] / trend[-21] < 0.97


def momentum(prices):
    """26 log closes. polyfit weights square in the fit, not in the residual score."""
    if len(prices) < 26:
        return 0.0
    y = list(map(log, prices[-26:]))
    weights = [1 + i / 25 for i in range(26)]
    sw = sum(w * w for w in weights)
    centre = sum(i * w * w for i, w in enumerate(weights)) / sw
    avg = sum(w * w * v for w, v in zip(weights, y)) / sw
    slope = sum(w * w * (i - centre) * (y[i] - avg) for i, w in enumerate(weights)) / sum(
        w * w * (i - centre) ** 2 for i, w in enumerate(weights)
    )
    base = sum(y) / 26
    total = sum(w * (v - base) ** 2 for w, v in zip(weights, y))
    if not total:
        return 0.0
    resid = sum(w * (y[i] - avg - slope * (i - centre)) ** 2 for i, w in enumerate(weights))
    score = expm1(250 * slope) * (1 - resid / total)
    return score if 0 < score < 100 else 0.0


def nasdaq(hist):
    eligible = {}
    for s in NASDAQ:
        rows = hist[s][-21:]
        if len(rows) == 21 and all(rows):
            eligible[s] = sum(row[2] for row in rows)
    return max(eligible, key=lambda s: (eligible[s], s), default=None)


def bond_pick(hist):
    ranked = []
    for s in BONDS:
        rows = hist[s][-121:]
        if len(rows) < 121 or not all(rows):
            continue
        volumes = [r[2] for r in rows[-20:]]
        if volumes[-1] <= 0 or sum(v > 0 for v in volumes) < 15 or median(volumes) < 1e6:
            continue
        peak = loss = 0.0
        for row in rows:
            peak = max(peak, row[0])
            loss = max(loss, 1 - row[0] / peak)
        score = rows[-1][0] / rows[0][0] - 1 - loss
        if score > 0:
            ranked.append((-score, s))
    return min(ranked)[1] if ranked else None


def dip_pick(hist):
    ranked = []
    for s in DIP:
        rows = hist[s][-121:]
        if len(rows) < 121 or not all(rows) or median(r[2] for r in rows[-20:]) < 1e7:
            continue
        change = rows[-1][0] / rows[-6][0] - 1
        if change <= -0.02 and rows[-1][0] > rows[0][0]:
            ranked.append((change, s))
    return min(ranked, key=lambda x: x[0])[1] if ranked else None


def falling(rows):
    x = rows[-21:]
    if len(x) < 21 or not all(x) or x[-1][0] >= x[0][0]:
        return False
    ret = [b[0] / a[0] - 1 for a, b in zip(x, x[1:])]
    return sum(v * v for v in ret if v < 0) >= 0.67 * sum(v * v for v in ret)


def parity(hist, representative):
    """Weekly C-rp input, incorporated into the mixer at its first weekly review each month."""
    vols, deviations, names = {}, {}, []
    for group in GROUPS:
        available = []
        for s in group:
            if s in NASDAQ and s != representative:
                continue
            rows = hist[s][-121:]
            if len(rows) < 121 or not all(rows):
                continue
            returns = [b[0] / a[0] - 1 for a, b in zip(rows[-61:], rows[-60:])]
            vol = stdev(returns) * sqrt(252)
            if vol < 0.001:
                continue
            vols[s] = max(0.01, vol)
            avg = mean(returns)
            deviations[s] = [(v - avg) * sqrt(252 / 59) / vol for v in returns]
            available.append(s)
        if available:
            names.append(min(available, key=vols.get))
    if not names:
        return {}

    def covariance(s, t):
        if s == t:
            return vols[s] ** 2 + 1e-9
        return sum(a * b for a, b in zip(deviations[s], deviations[t])) * vols[s] * vols[t]

    cov = [[covariance(s, t) for t in names] for s in names]
    w = [1 / vols[s] for s in names]
    for _ in range(100):
        delta = 0.0
        for i, row in enumerate(cov):
            cross = sum(c * w[j] for j, c in enumerate(row) if i != j)
            value = 2 / (sqrt(cross**2 + 4 * row[i]) + cross)
            delta = max(delta, abs(value / w[i] - 1))
            w[i] = value
        if delta < 1e-8:
            break
    if delta >= 1e-5:
        raise ValueError("risk parity did not converge")
    w = [v / sum(w) for v in w]
    vol = sqrt(max(0, sum(w[i] * c * w[j] for i, row in enumerate(cov) for j, c in enumerate(row))))
    budget = 0.95 * min(1, 0.1 / vol) if vol else 0.95
    out = dict(sorted(zip(names, w), key=lambda pair: -pair[1]))
    for _ in range(30):
        capped = [s for s, v in out.items() if v > 0.6 + 1e-12]
        if not capped:
            break
        for s in capped:
            out[s] = 0.6
        rest = sum(v for s, v in out.items() if s not in capped)
        room = budget - 0.6 * len(capped)
        if not rest or room <= 0:
            break
        for s in out:
            if s not in capped:
                out[s] *= room / rest
    scale = min(1, budget / sum(out.values()))
    return {s: round(min(0.6, v * scale), 5) for s, v in out.items() if v * scale > 1e-4}
