"""Offline parity audit against trusted research files. Production never unpickles data."""

import csv
import gzip
import json
import pickle
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from .strategy import engine
from .strategy.macro import Overseas

ROOT = Path(__file__).resolve().parents[3] / "research"
CONFIG = Path(__file__).resolve().parent / "config"
REFERENCE = ROOT / "20261215-etf-threshold"
CUT = "2026-12-01"


def load_series():
    src = json.loads((ROOT / "20261203-overnight-reference/references.json").read_text())["data"]
    series = {}
    for s in ("QQQ", "SPY", "CNY=X"):
        field = "close" if s == "CNY=X" else "adjusted_close"
        series[s] = {d: float(v[field]) for d, v in src[s]["rows"].items() if d < CUT}
    for s in ("VIX", "VIX3M", "VIX9D"):
        with (ROOT / f"20261203-volatility-state/data/{s}.csv").open() as f:
            series[s] = {
                datetime.strptime(r["DATE"], "%m/%d/%Y").date().isoformat(): float(r["CLOSE"])
                for r in csv.DictReader(f)
            }
    with (ROOT / "20261213-etf-external/data/DEXUSEU.csv").open() as f:
        series["DEXUSEU"] = {
            r["observation_date"]: float(r["DEXUSEU"]) for r in csv.DictReader(f) if r["DEXUSEU"]
        }
    with (ROOT / "20261214-etf-options/us.csv").open() as f:
        rows = list(csv.DictReader(f))
        for s in ("VXN", "VIX"):
            series[s if s == "VXN" else "VIX_OPTIONS"] = {r["DATE"]: float(r[s]) for r in rows if r[s]}
    return series


def run():
    with (ROOT / "20261214-etf-innovation/prices.bin").open("rb") as fp:
        days, raw, sig, *_ = pickle.load(fp)
    raw, sig = raw["Tencent_raw"], sig["Tencent_raw"]
    with gzip.open(REFERENCE / "runs/standard--DBP.json.gz") as fp:
        book = json.load(fp)
    assert not book["repo"]
    macro = Overseas(load_series())
    state = engine.initial()
    units = Counter()
    memory = {}
    orders = defaultdict(list)
    actions = defaultdict(list)
    for o in book["orders"]:
        orders[o["day"]].append(o)
    for a in book["actions"]:
        actions[a["day"]].append(a)
    decisions = {d: w for d, prev, w in book["decisions"]}
    expected_calls = {d: (b, f) for d, b, f, *rest in book["calls"]}
    intended, daily_leaders = {}, {}
    result = {}
    mismatches = []
    gates = []
    leaders = []
    with (ROOT / "20261215-etf-livepath/shadow/standard.bin").open("rb") as f:
        core, sleeve, eu, cal, _log = pickle.load(f)
    for i, day in enumerate(days):
        if day >= "2015-01-05":
            m = macro.before(state, day, strict=False)
            w = engine.step(state, day, m)
            daily_leaders[day] = state["leader"]
            if w is not None:
                intended[day] = w
            if i in core and state["core"] != core[i]:
                leaders.append((day, state["core"], core[i], state["scores"]))
            for a in actions[day]:
                units[a["symbol"]] = a["new_shares"]
            held = {s for s, q in units.items() if q}
            closes = {s: r[-1][0] for s, r in state["hist"].items() if r[-1]}
            ban, fire = engine.exits(memory, i, held, closes, state["leader"])
            if (sorted(ban), sorted(fire)) != expected_calls.get(day, ([], [])):
                gates.append((day, ban, fire, expected_calls.get(day)))
            if w is not None:
                result[day] = {s: v for s, v in w.items() if s not in ban}
            if result.get(day) != decisions.get(day):
                mismatches.append((day, result.get(day), decisions.get(day)))
            for o in orders[day]:
                units[o["symbol"]] += o["shares"] * (1 if o["side"] == "buy" else -1)
        bars = {}
        for s in engine.POOL:
            b = sig[s][day]
            a = raw[s][day]
            bars[s] = (
                [
                    float(b["close"]),
                    float(b["high"]),
                    float(a["close"]) * float(a["volume"]) * 100,
                    float(a["volume"]) * 100,
                    float(a["close"]),
                ]
                if b["tradable"]
                else None
            )
        engine.append(state, day, bars)
    print("decisions", len(result), "mismatches", len(mismatches), mismatches[:2])
    print("leaders", len(leaders), leaders[:2], "gates", len(gates), gates[:2])
    if mismatches or gates or leaders or len(result) != 899 or len(daily_leaders) != 2894:
        raise ValueError("signal parity failed")
    return state, book, intended, daily_leaders, macro.series


def checkpoint(state, series):
    # Keep only the observations needed to bridge the first incremental session.
    baseline = {}
    for name, seq in series.items():
        days = sorted(d for d in seq if d < CUT)
        baseline[name] = {d: seq[d] for d in days[-280:]}
    payload = json.dumps(
        dict(version=2, state=state, series=baseline), separators=(",", ":"), allow_nan=False
    ).encode()
    (CONFIG / "signal_history_v1.gz").write_bytes(gzip.compress(payload, mtime=0))


def match(book, intended, leaders, *, with_repo=False):
    """Use the original tick matcher, replacing both its signal and its exit rule."""
    import sys, tempfile
    from unittest.mock import patch
    import numpy as np

    sys.path.insert(0, str(ROOT / "20261215-etf-tickets"))
    import children as tickets
    import reconcile
    import research

    class Gate:
        def __init__(self):
            self.memory = {}

        def step(self, i, held, closes, leader):
            return engine.exits(self.memory, i, held, closes, leader)

    with patch.object(research, "plans", return_value=(intended, {}, leaders)):
        account = tickets.Tickets("RBP", "standard")
    account.flag = "DBP"
    account.gate = Gate()
    benchmark = REFERENCE
    if with_repo:
        # Audit only. The handoff included idle-cash reverse repos, absent in paper mode.
        benchmark = ROOT / "20261215-etf-round2"
        with gzip.open(benchmark / "runs/standard--DBP.json.gz") as fp:
            old = json.load(fp)
        if book["decisions"] != old["decisions"] or not old["repo"]:
            raise ValueError("handoff target mismatch")
        book = old
    else:
        account.repo.sweep = lambda *args: tickets.D(0)
    result = account.run()
    result.update(
        name="DBP",
        requests=account.requests,
        budgets=account.budgets,
        holds=[],
        reservations=account.extra_log,
        restricted=False,
        children=account.child,
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        (path / "runs").mkdir()
        (path / "intraday").mkdir()
        f = path / "runs/standard--DBP.json.gz"
        tickets.save_json(f, result)
        actual = tickets.load(f)
        for key in ("decisions", "orders", "marks", "actions", "repo", "calls"):
            if actual[key] != book[key]:
                raise ValueError("ledger mismatch " + key)
        with patch.object(reconcile, "work", path):
            row = reconcile.check(f)
        nav = "intraday/standard-DBP-path.npz"
        np.testing.assert_allclose(
            np.load(path / nav)["nav"], np.load(benchmark / nav)["nav"], rtol=0, atol=1e-7
        )
        print(
            "matched",
            len(actual["marks"]),
            "sessions",
            len(actual["orders"]),
            "fills",
            {k: row[k] for k in ["full_cagr", "minute", "minuteRatio", "winRate", "sweeps"]},
        )
        return row


def paper_parity(book, intended, leaders, *, observe=None):
    """Independent replay of deployed matcher. Historical liquidations are evaluation-only."""
    import sys
    from decimal import Decimal as D
    from statistics import median
    from . import paper
    from .strategy import execution as ex
    from .strategy.live import SOURCE

    sys.path.insert(0, str(ROOT / "20261215-etf-two-stage"))
    from combine import (
        dates,
        primary,
        indices,
        raw,
        signals,
        pricing,
        bars,
        cross,
        converted_shares,
        pay,
    )
    from bisect import bisect_left

    prior = pricing(primary)
    tape_times = [f"{m // 60:02d}{m % 60:02d}" for m in (*range(571, 691), *range(781, 901))]
    cash = nav = D(60000)
    pos = {}
    previous = {}
    due = defaultdict(D)
    expected = defaultdict(list)
    for o in book["orders"]:
        expected[o["day"]].append(o)

    def key(o):
        return (o["symbol"], o["side"], o["shares"], D(o["price"]), D(o["fee"]))

    count = 0
    for day, v in book["marks"]:
        i = indices[day]
        for s, n in pos.items():
            ratio, div, _ = prior[day, s]
            if ratio != 1:
                pos[s] = converted_shares(s, day, n, ratio)
            if div:
                due[bisect_left(dates, pay[s][day])] += n * div
        cash += due.pop(i, D(0))
        symbols = set(pos) | set(intended.get(day, {})) | set(previous.get("wanted", {}))
        prices = {s: str(prior[day, s][2]) for s in symbols}
        adjusted = {
            s: float(signals[primary][s][dates[i - 1]]["close"])
            for s in pos
            if signals[primary][s][dates[i - 1]]["tradable"]
        }
        caps = {
            s: int(
                median(
                    float(raw[primary][s][d]["volume"]) * 100 if raw[primary][s][d]["tradable"] else 0
                    for d in dates[i - 20 : i]
                )
                / 10000
            )
            // 100
            * 100
            for s in symbols
            if prior[day, s][:2] == (1, 0)
        }
        view = dict(
            signal_source=SOURCE,
            leader=leaders[day],
            index=i,
            adjusted=adjusted,
            signal=intended.get(day),
            prices=prices,
            auction=caps,
        )
        pf = dict(positions=pos, cash=str(cash), nav=str(nav), receivable=str(sum(due.values())))
        plan = paper.prepare(view, previous, pf)
        previous = plan
        fills = []
        attempts = []
        if day != CUT:
            attempts = ex.auction(plan)
            for o in attempts:
                status, px, lots = cross(day, o["symbol"])
                f = ex.cross(o, (px / 1000, lots * 100)) if status == "seen" else None
                if f:
                    fills.append(f)
            cash, _ = paper.apply(pos, cash, fills)
            tapes = {}
            for s in symbols:
                if (
                    plan["wanted"].get(s, 0) == pos.get(s, 0)
                    or not raw[primary][s][day]["tradable"]
                    or (not plan["buy_active"] and plan["wanted"].get(s, 0) > pos.get(s, 0))
                ):
                    tapes[s] = {}
                    continue
                tapes[s] = {m: (int(p) / 1000, int(q)) for m, (p, q) in zip(tape_times, bars(day, s))}
            for second in [False, True]:
                sent, new = ex.simulated_window(day, plan, tapes, pos, cash, fills, second)
                attempts.extend(sent)
                cash, _ = paper.apply(pos, cash, new)
                fills += new
        else:
            for s, q in pos.items():
                px = (D(raw[primary][s][day]["close"]) * D(".9995")).quantize(
                    D(".001"), rounding="ROUND_FLOOR"
                )
                fills.append(
                    dict(
                        symbol=s,
                        side="sell",
                        shares=q,
                        price=str(px),
                        fee=str(ex.fee(px, q)),
                        trade_time="15:00:00",
                    )
                )
            cash, _ = paper.apply(pos, cash, fills)

        def mark(o):
            return (
                "15:00:00"
                if o["why"] == "terminal"
                else "09:25:00"
                if o.get("auction")
                else datetime.strptime(tape_times[o["trace"][0][0]], "%H%M").strftime("%H:%M:00")
            )

        found = Counter((f["trade_time"], *key(f)) for f in fills)
        aim = Counter((mark(o), *key(o)) for o in expected[day])
        if found != aim:
            raise ValueError(
                (day, "extra", list((found - aim).keys())[:2], "missing", list((aim - found).keys())[:2])
            )
        nav = (
            cash + sum(due.values()) + sum(D(raw[primary][s][day]["close"]) * n for s, n in pos.items())
        )
        if abs(nav - D(v)) > D(".000001"):
            raise ValueError((day, v, nav))
        if observe:
            observe(day, plan, attempts, fills, nav, cash, pos)
        count += len(fills)
    print("independent deployed paper matcher", count, "fills, all timestamps, fees and daily NAV match")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--match", action="store_true")
    parser.add_argument(
        "--handoff", action="store_true", help="audit the historical repo-inclusive ledger only"
    )
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--paper", action="store_true")
    args = parser.parse_args()
    state, book, targets, leaders, series = run()
    if args.paper or args.export:
        paper_parity(book, targets, leaders)
    if args.match or args.export:
        match(book, targets, leaders)
    if args.handoff:
        match(book, targets, leaders, with_repo=True)
    if args.export:
        checkpoint(state, series)
