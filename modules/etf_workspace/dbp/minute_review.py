"""Replay a closing revision without mutating the ledger or authorizing new trades."""

import hashlib
import json
from decimal import Decimal as D

from . import data, paper, risk
from .strategy import execution, feeds

# Caps on evidence differences, never tolerances on a fill, balance or risk metric.
MAX_PRICE_CHANGE = D("0.0005")
MAX_NAV_CHANGE = D("0.0001")


def digest(record):
    payload = {k: record[k] for k in ("source", "bars", "auction") if k in record}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _boundary_moves(old, new, minutes):
    """Only adjacent, volume-conserving shifts with the same final price qualify."""
    minutes = sorted(minutes)
    if not minutes or len(minutes) % 2 or minutes[0] < "0933":
        return False
    for left, right in zip(minutes[::2], minutes[1::2]):
        if right > "1032" or feeds.SESSION_MINUTES.index(right) != feeds.SESSION_MINUTES.index(left) + 1:
            return False
        (p, a), (q, b) = old[left], old[right]
        (r, x), (s, y) = new[left], new[right]
        if (q != s or a == x or a + b != x + y or min(a, b, x, y) <= 0
                or abs(D(str(p)) - D(str(r))) > D(str(p)) * MAX_PRICE_CHANGE):
            return False
    return True


def _path(plan, tape, prints, fills, high):
    for symbol, bar in prints.items():
        if symbol in tape:
            tape[symbol]["0925"] = bar
    return paper.trace(plan, tape, fills, high)


def review_close(day, start, auction, prior, tapes, changes):
    """Prove the 10:32 decision state is unchanged; otherwise leave manual review in place.

    The rest of both paths uses the same suffix. Equal cash, holdings, peak, worst
    drawdown and last marks at 10:32 imply the same subsequent NAV and risk path.
    """
    opened, follow = prior.get("open"), prior.get("followup")
    if (not opened or not follow or opened.get("unverified") or not changes
            or start.get("day_start_peak") is None or not follow.get("path")):
        return None
    if any(w.get(k) for w in (opened, follow) for k in ("blocked", "revised", "excluded", "valuation_only")):
        return None
    plan = start["plan"]
    if set(tapes) != data.tracked(plan) or any(
        not set(feeds.SESSION_MINUTES).issubset(rows) for rows in tapes.values()
    ):
        return None
    for window, stamp in ((opened, "0932"), (follow, "1032")):
        evidence = window.get("evidence", {})
        if set(evidence) != set(tapes):
            return None
        expected = {t for t in feeds.SESSION_MINUTES if t <= stamp}
        if any(set(row["bars"]) != expected or digest(row) != row.get("sha256")
               for row in evidence.values()):
            return None

    original = {s: dict(row["bars"]) for s, row in follow["evidence"].items()}
    current = {s: {t: bars[t] for t in original[s]} for s, bars in tapes.items()}
    for change in changes:
        if (change["phase"] != "followup" or not change.get("symbol")
                or {change["source"], change["old_source"]} - {"tdx", "tencent"}):
            return None
        symbol = change["symbol"]
        if not _boundary_moves(original[symbol], current[symbol], change["minutes"]):
            return None

    prints = auction.get("prints", {})
    if not data.auction_symbols(start, required_only=True) <= prints.keys():
        return None
    orders = [o for o in execution.auction(plan) if o["symbol"] not in plan.get("halts", {})]
    receipts = [f for o in orders if (f := execution.cross(o, prints.get(o["symbol"])))]
    if orders != start["orders"] or receipts != opened["fills"]:
        return None
    positions = plan["opening"].copy()
    cash, _ = paper.apply(positions, D(plan["opening_cash"]), receipts)
    high = D(start["day_start_peak"])
    fills = receipts + follow["fills"]
    paths = []
    for tape in (original, current):
        replay = execution.simulated_window(day, plan, tape, positions, cash, receipts)
        if replay != (follow["orders"], follow["fills"]):
            return None
        path, peak, worst = _path(plan, tape, prints, fills, high)
        if (peak != D(follow["peak"]) or worst != D(follow["worst"])
                or worst >= risk.DRAWDOWN_LIMIT):
            return None
        paths.append(dict(path))
    original_path, current_path = paths
    if (original_path != dict(follow["path"]) or original_path.keys() != current_path.keys()
            or original_path["1032"] != current_path["1032"]):
        return None
    # Never waive a conflict that would suppress a second-window order.
    cash, _ = paper.apply(positions, cash, follow["fills"])
    if execution.simulated_window(day, plan, tapes, positions, cash, fills, second=True) != ([], []):
        return None
    delta = max(abs(D(str(v)) - D(str(current_path[t]))) for t, v in original_path.items())
    if delta > D(str(plan["nav"])) * MAX_NAV_CHANGE:
        return None
    return dict(method="boundary_replay_v1", max_nav_delta=str(delta), through="1032",
                peak=str(peak), worst=str(worst), orders=len(orders) + len(follow["orders"]), fills=len(fills))
