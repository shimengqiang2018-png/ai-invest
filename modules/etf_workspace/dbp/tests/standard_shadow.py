"""Offline only. Run as a module in the original research venv, without -O."""
from collections import Counter, defaultdict
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np

from .. import account, paper, replay, risk
from ..strategy import execution, feeds, live, macro

CLOCK = feeds.SESSION_MINUTES


def verify_files():
    for line in Path(__file__).with_name("standard.sha256").read_text().splitlines():
        digest, name = line.split()
        path = replay.ROOT.parent / name
        assert sha256(path.read_bytes()).hexdigest() == digest, name


def independent(folder, book, targets, leaders, nav):
    """Never call children.replay (it can return the saved ledger)."""
    sys.path.insert(0, str(replay.ROOT / "20261215-etf-tickets"))
    import children as c
    import portfolio
    import reconcile

    portfolio.home = c.work = reconcile.work = folder
    (folder / "runs").mkdir()
    (folder / "intraday").mkdir()
    plans = {}
    class ObservedLedger(c.Tickets):
        def rebalance(self, d, i, terminal):
            before = (dict(self.begin_pos), self.opening, sum(self.due.values()))
            value = super().rebalance(d, i, terminal)
            plans[d] = (*before, dict(self.wanted), self.active is not None and i-self.active < 2)
            return value

    ledger = ObservedLedger("DBP", "standard")
    ledger.repo.sweep = lambda *args: D(0)
    assert ledger.intended == targets and ledger.leaders == leaders
    result = ledger.run()
    result.update(name="DBP", requests=ledger.requests, budgets=ledger.budgets, holds=[],
                  reservations=ledger.extra_log, restricted=False, children=ledger.child)
    output = folder / "runs/standard--DBP.json.gz"
    c.save_json(output, result)
    actual = c.load(output)
    for key in ("decisions", "calls", "actions", "orders", "requests", "children",
                "budgets", "reservations", "repo", "marks"):
        assert actual[key] == book[key], key
    stats = reconcile.check(output)
    assert stats["minCash"] >= 0 and stats["interest"] == stats["sweeps"] == 0
    assert stats["instructions"] == 21425 and len(actual["calls"]) == 522
    np.testing.assert_allclose(np.load(folder / "intraday/standard-DBP-path.npz")["nav"],
                               nav, rtol=0, atol=1e-6)
    print("fresh Tickets + independent ledger", {k: stats[k] for k in
          ("instructions", "minCash", "interest", "sweeps", "peak", "trough", "minute")})


    return plans


def layer(fill):
    if fill["why"] == "terminal":
        return "terminal"
    return "auction" if fill.get("auction") else "second" if fill.get("second") else "first"


def expected(book):
    sent = defaultdict(Counter)
    for day, s, side, _, limit, qty, *_ in book["requests"]:
        if qty:
            sent[day]["auction", s, side, limit, qty] += 1
    for day, s, side, _, _, _, _, moves, _ in book["children"]:
        for i, _, limit, qty, *_ in moves:
            sent[day][CLOCK[i], s, side, limit, qty] += 1
    return sent


def no_buy(day, plan, tapes, count, balance):
    plan = dict(plan, buy_active=False)
    pos = plan["opening"].copy()
    assert not execution.auction(plan)
    sent, fills = execution.simulated_window(day, plan, tapes, pos, D(plan["opening_cash"]), [])
    cash, _ = paper.apply(pos, D(plan["opening_cash"]), fills)
    assert (len(sent), len(fills), cash) == (*count, D(balance))
    assert not any(execution.simulated_window(day, plan, tapes, pos, cash, fills, True))


def fixtures(day, plan, sent, fills, tapes, cash, pos):
    if day == "2015-06-17":
        assert len(sent) == 7 and cash == D("20664.143565")
        assert [(f["trade_time"], f["shares"]) for f in sorted(fills, key=lambda f: f["trade_time"])] == [
            ("09:52:00", 13600), ("09:53:00", 6900), ("10:34:00", 2800)]
        assert not any(execution.simulated_window(day, plan, tapes, pos, cash, [], True))
        no_buy(day, plan, tapes, (6, 2), "30111.815925")
    if day == "2015-07-14":
        assert not execution.auction(dict(plan, buy_active=False))
        assert plan["wanted"]["159915"] - pos["159915"] == 100
        assert [(o["window"], o["shares"]) for o in sent if o["symbol"] == "159915"] == [
            ("auction", 200), ("continuous", 100)]
    if day == "2015-07-15":
        assert not plan["buy_active"] and all(o["side"] != "buy" for o in sent)
    if day == "2018-03-13":
        assert pos["513100"] == 11200
        assert [o["window"] for o in sent if o["symbol"] == "513100"] == ["auction"]
        assert not any(o["symbol"] == "513100" for o in execution.auction(dict(plan, opening=pos)))
    if day in ("2015-01-13", "2021-10-13"):
        symbol, quantities = ("510880", [100, 100]) if day.startswith("2015") else ("513500", [300, 700])
        _, sales = execution.simulated_window(day, dict(plan, buy_active=False), tapes,
                                               plan["opening"], D(plan["opening_cash"]), [])
        assert [f["shares"] for f in sales if f["symbol"] == symbol] == quantities


def compare(book, targets, leaders, reference, plans):
    from combine import primary, raw, bars, cross

    want = expected(book)
    budgets = defaultdict(dict)
    for (day, s, *_), budget in zip(book["requests"], book["budgets"], strict=True):
        budgets[day][s] = D(budget) / 1000
    receipts = defaultdict(list)
    for f in book["orders"]:
        receipts[f["day"]].append(f)
    rejected, raw_diff, retries, all_fills, path = [], [], Counter(), [], []
    days = [d for d, _ in book["marks"]]
    actions = [dict(ex_date=a["day"], symbol=a["symbol"], pay_date=a["pay_date"],
                    share_factor=a["split_ratio"], cash_per_share=a["dividend_per_prior_share"])
               for a in book["actions"]]
    assert len(actions) == 23 and sum(map(sum, (v.values() for v in want.values()))) == 21425
    retry_days = set()
    peak = D(60000)
    worst = D(0)
    cross_count = 0

    def observe(day, plan, attempts, fills, nav, cash, pos):
        nonlocal peak, worst, cross_count
        i = len(path)
        assert days[i] == day and D(book["marks"][i][1]) == nav
        opening, available, due, wanted, buy = plans[day]
        assert opening == plan["opening"] and available == D(plan["opening_cash"]), (day, opening, plan["opening"])
        assert due == D(plan["receivable"]), (day, due, plan["receivable"])
        if day != replay.CUT:
            assert Counter(wanted) == Counter(plan["wanted"]), (day, wanted, plan["wanted"])
            assert buy == plan["buy_active"], day
        requests = execution.requests(plan, opening, available)
        for symbol, amount in budgets[day].items():
            assert requests[symbol][2] == amount, (day, symbol, requests[symbol], amount)
        sent = Counter((o.get("priced_at", "auction"), o["symbol"], o["side"],
                        int(D(o["limit_price"]) * 1000), o["shares"]) for o in attempts)
        assert sent == want[day], (day, sent - want[day], want[day] - sent)
        # Research books by symbol. Check the saved per-receipt cash in that order
        # and independently apply the matched receipts in exchange time below.
        running = D(plan["opening_cash"])
        for f in receipts[day]:
            assert D(f["opening_cash"]) == D(plan["opening_cash"])
            running += (1 if f["side"] == "sell" else -1) * D(f["price"]) * f["shares"] - D(f["fee"])
            assert running == D(f["cash"]), (day, f)
            if day not in targets and f["side"] == "buy":
                assert i and days[i-1] in targets and plan["kind"] == "retry"
                retry_days.add(day)
                retries[layer(f)] += 1
        assert running == cash
        all_fills.extend(dict(f, trade_date=day) for f in fills)
        tapes, normalized, prints = {}, {}, {}
        for s in sorted(set(plan["opening"]) | {f["symbol"] for f in fills}):
            last = float(plan["prices"][s])
            if not raw[primary][s][day]["tradable"]:
                tapes[s] = normalized[s] = dict.fromkeys(CLOCK, (last, 0))
                continue
            tape, norm = {}, {}
            for m, (p, q) in zip(CLOCK, bars(day, s), strict=True):
                tape[m] = (int(p)/1000, int(q))
                if q and p > 0:
                    last = int(p)/1000
                norm[m] = (last, int(q))
            tapes[s], normalized[s] = tape, norm
            try:
                feeds.require_minutes(tape, "1500")
            except ValueError as e:
                rejected.append((day, s, str(e)))
            status, px, lots = cross(day, s)
            if status == "seen":
                prints[s] = {"0925": (px/1000, lots*100)}
        fixtures(day, plan, attempts, fills, tapes, cash, pos)
        if prints:
            for s, tick in prints.items():
                normalized[s].update(tick)
            cross_count += 1
        for frames in (tapes, normalized):
            rows, high, dd = paper.trace(plan, frames, fills, peak)
            points = {m: v for m, v in rows if m != "0925"}
            if not frames:
                points = dict.fromkeys(CLOCK, float(cash + D(plan["receivable"])))
            assert list(points) == list(CLOCK)
            values = np.array([*points.values(), float(nav)])
            if frames is tapes:
                errors = np.flatnonzero(abs(values - reference[i]) > 1e-6)
                if len(errors):
                    raw_diff.append((day, len(errors)))
            else:
                np.testing.assert_allclose(values, reference[i], atol=1e-6, rtol=0, err_msg=day)
                peak = max(high, nav)
                worst = max(worst, dd, risk.drawdown(peak, nav))
                path.append(values)

    replay.paper_parity(book, targets, leaders, observe=observe)
    assert len(path) == 2894 and len(retry_days) == 128
    assert retries == dict(auction=42, first=705, second=87)
    counts = Counter(map(layer, book["orders"]))
    assert counts == dict(auction=752, first=8739, second=1802, terminal=3)
    stops = [o for o in book["orders"] if o["why"] == "stop"]
    assert len(stops) == 129 and len({o["day"] for o in stops}) == 64
    natural = account._replay(all_fills[:-3], actions, strict=True)
    terminal = account._replay(all_fills, actions, strict=True)
    assert (natural["wins"], natural["closed"]) == (296, 556)
    assert not any(terminal["positions"].values()) and terminal["cash"] == D(book["marks"][-1][1])
    print("fills", counts, "retry", len(retry_days), retries,
          "cycles", natural["wins"], natural["closed"], "terminal cash", terminal["cash"])
    assert (len(raw_diff), sum(n for _, n in raw_diff)) == (330, 1063)
    assert (len({d for d, *_ in rejected}), len(rejected)) == (839, 955)
    print("raw minutes rejected", len(rejected), "days", 839, "bypass", len(raw_diff), 1063)
    arr = np.r_[60000, np.asarray(path).ravel()]
    dd = 1 - arr / np.maximum.accumulate(arr)
    assert worst < risk.DRAWDOWN_LIMIT and not np.any(dd >= float(risk.DRAWDOWN_LIMIT))
    assert abs(float(worst) - dd.max()) < 1e-12
    print("NAV", len(path), "x 241, additional auction points", cross_count, "worst", worst,
          "max error", np.abs(reference - path).max())


def main():
    if not __debug__:
        raise RuntimeError("Assertions required")
    verify_files()
    state, book, targets, leaders, series = replay.run()
    assert state == live.seed()["state"] and len(targets) == 899
    reference = np.load(replay.REFERENCE / "intraday/standard-DBP-path.npz")["nav"]
    with TemporaryDirectory() as folder:
        plans = independent(Path(folder), book, targets, leaders, reference)
    overseas = macro.Overseas(series)
    errors = Counter()
    for day in leaders:
        try:
            overseas.before({}, day, strict=True)
        except ValueError as e:
            errors[str(e).split(" 20")[0]] += 1
    print("raw overseas strict", errors)
    assert sorted(errors.values()) == [1, 4, 33]
    compare(book, targets, leaders, reference, plans)
    verify_files()


if __name__ == "__main__":
    main()
