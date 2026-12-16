"""Offline execution sensitivity. Use the alternative fixed-window model and archived bars."""

import sys
from bisect import bisect_left
from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from statistics import median
from . import paper, replay, risk
from .strategy import orders
from .strategy.live import SOURCE


def simulate(targets, leaders, minimum, allow_auction=True):
    sys.path.insert(0, str(replay.ROOT / "20261215-etf-two-stage"))
    from combine import (
        dates,
        primary,
        indices,
        raw,
        signals,
        pricing,
        converted_shares,
        bars,
        pay,
        cross,
    )

    max_day = max(leaders)
    price = pricing(primary)
    cash = nav = D(60000)
    due = defaultdict(D)
    pnl = defaultdict(D)
    peak = cash
    worst = D(0)
    previous = {}
    pos = {}
    wins = closed = sent = executed = unseen = 0
    breach = None
    stamps = [f"{m // 60:02d}{m % 60:02d}" for m in (*range(571, 691), *range(781, 901))]
    for day, leader in leaders.items():
        i = indices[day]
        prior = dates[i - 1]
        for s, n in pos.items():
            ratio, div, _ = price[day, s]
            if ratio != 1:
                pos[s] = converted_shares(s, day, n, ratio)
            if div:
                due[bisect_left(dates, pay[s][day])] += n * div
                pnl[s] += div * n
        cash += due.pop(i, D(0))
        symbols = set(pos) | set(targets.get(day, {})) | set(previous.get("weights", {}))
        prices = {s: float(price[day, s][2]) for s in symbols}
        adjusted = {
            s: float(signals[primary][s][prior]["close"])
            for s in pos
            if signals[primary][s][prior]["tradable"]
        }
        caps = {
            s: int(median(float(raw[primary][s][d]["volume"]) * 100 for d in dates[i - 20 : i]) / 10000)
            // 100
            * 100
            for s in symbols
            if price[day, s][:2] == (1, 0)
        }
        view = dict(
            signal_source=SOURCE,
            leader=leader,
            index=i,
            adjusted=adjusted,
            signal=targets.get(day),
            prices=prices,
            auction=caps,
        )
        pf = dict(positions=pos, cash=str(cash), nav=str(nav), receivable=str(sum(due.values())))
        plan = paper.prepare(view, previous, pf)
        previous = plan
        tapes = {}
        for s in set(pos) | set(plan["weights"]):
            if not raw[primary][s][day]["tradable"]:
                tapes[s] = {stamp: (prices[s], 0) for stamp in stamps}
                continue
            tape = {stamp: (int(px) / 1000, int(vol)) for stamp, (px, vol) in zip(stamps, bars(day, s))}
            status, px, lots = cross(day, s)
            if status == "seen" and allow_auction:
                tape["0930"] = (px / 1000, lots * 100)
            tapes[s] = tape
        receipts = []
        sales = D(0)
        for slot, stamp in [("auction", None), ("continuous", "0932"), ("followup", "1032")]:
            requests = paper.window(plan, slot, pos, cash, tapes, sales, stamp, fee_min=minimum)
            sent += len(requests)
            if slot == "auction":
                unseen += sum("0930" not in tapes[o["symbol"]] for o in requests)
            fills = [v for o in requests if (v := paper.match(o, tapes[o["symbol"]], fee_min=minimum))]
            executed += len(fills)
            receipts += fills
            for f in fills:
                s = f["symbol"]
                pnl[s] += (1 if f["side"] == "sell" else -1) * D(f["price"]) * f["shares"] - D(f["fee"])
                if f["side"] == "sell" and f["shares"] == pos[s]:
                    closed += 1
                    wins += int(pnl.pop(s) > 0)
            cash, new = paper.apply(pos, cash, fills)
            sales += new
        _, peak, dd = paper.trace(plan, tapes, receipts, peak)
        nav = (
            cash + sum(due.values()) + sum(D(raw[primary][s][day]["close"]) * n for s, n in pos.items())
        )
        if day == max_day:
            for s, n in pos.items():
                px = D(raw[primary][s][day]["close"])
                fill = orders.tick_down(px * D(".9995"))
                nav -= (px - fill) * n + orders.commission(fill, n, fee_min=minimum)
        peak = max(peak, nav)
        worst = max(worst, dd, risk.drawdown(peak, nav))
        if worst >= risk.DRAWDOWN_LIMIT and breach is None:
            breach = day
    days = (date.fromisoformat(max_day) - date.fromisoformat(min(leaders))).days + 1
    annual = (float(nav) / 60000) ** (365.25 / days) - 1
    return dict(
        minimum=str(minimum),
        auction=allow_auction,
        annual=annual,
        minute=float(worst),
        ratio=annual / float(worst),
        win_rate=wins / closed,
        wins=wins,
        closed=closed,
        terminal=str(nav),
        instructions=sent,
        receipts=executed,
        unverified_open=unseen,
        first_breach=breach,
    )


if __name__ == "__main__":
    import json
    from pathlib import Path

    _, _, targets, leaders, _ = replay.run()
    sys.path.insert(0, str(replay.ROOT / "20261215-etf-two-stage"))
    import combine
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmp, combine.OnDemand(Path(tmp) / "bars-audit.log"):
        for fee, auction in [(".2", True), ("5", True), (".2", False)]:
            print(json.dumps(simulate(targets, leaders, D(fee), auction)), flush=True)
