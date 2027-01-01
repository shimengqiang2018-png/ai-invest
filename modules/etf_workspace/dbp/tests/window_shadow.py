"""Read-only frozen-window execution check. Conditional on the saved decision, never a signal oracle."""
import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3

from .. import backup, data, diagnostics, minute_review, paper, scheduler, settlement
from ..store import CN
from ..strategy import execution, feeds, halts


def ticket(o):
    return (o.get("priced_at", "auction"), o["symbol"], o["side"], o["shares"], D(o["limit_price"]))


def differences(expected, actual, key):
    a, b = Counter(map(key, expected)), Counter(map(key, actual))
    return dict(missing=list((a-b).elements()), extra=list((b-a).elements()))


def compare(day, windows):
    start = windows.get("preopen")
    if not start:
        return dict(unknown="no_plan")
    plan = start["plan"]
    if not plan.get("execution_audit"):
        return dict(unknown="legacy_or_missing_audit")
    for s, proof in plan.get("halts", {}).items():
        halts.verify(proof, s, day)
        if proof["previous_close"] != plan["prices"][s]:
            return dict(unknown="invalid_anchor", symbol=s)
    auction = windows.get("auction", {})
    submitted = execution.auction(plan)
    orders = [o for o in submitted if o["symbol"] not in plan.get("halts", {})]
    report = dict(preopen=dict(orders=differences(orders, start["orders"], ticket),
                               halt_suppressed=[o for o in submitted if o not in orders]))
    pos, cash, fills, prior = plan["opening"].copy(), D(plan["opening_cash"]), [], {}
    for phase, cutoff in (("open", "0932"), ("followup", "1032"), ("close", "1500")):
        window = windows.get(phase)
        if not window:
            report[phase] = dict(unknown="missing_or_not_yet_visible")
            break
        if (window.get("valuation_only") or window.get("revised") or window.get("blocked")
                or window.get("excluded") or window.get("unverified")):
            report[phase] = dict(unknown="blocked_or_incomplete", blocked=window.get("blocked", []))
            break
        tapes = {}
        for symbol, record in window["evidence"].items():
            bars = record["bars"]
            if (record.get("source") not in feeds.VALID_SOURCES or minute_review.digest(record) != record["sha256"]
                    or set(bars) != {m for m in feeds.SESSION_MINUTES if m <= cutoff}):
                raise ValueError(f"{phase} {symbol} 来源、摘要或覆盖不符")
            raw = dict(bars)
            if record.get("auction"):
                raw["0930"] = record["auction"]
            feeds.require_minutes(raw, cutoff, halt=plan.get("halts", {}).get(symbol))
            tapes[symbol] = feeds.MinuteTape(bars, source=record["source"], auction=record.get("auction"))
        if data.tracked(plan) - tapes.keys():
            report[phase] = dict(unknown="missing_tapes")
            break
        revised = scheduler.minute_revisions(prior, tapes, day=day, auction=auction,
                                             halts_by_symbol=plan.get("halts"))
        if revised:
            report[phase] = dict(unknown="revision", changes=revised)
            break
        if phase == "open":
            observed = auction.get("prints", {})
            required = data.auction_symbols(start, required_only=True)
            if not required <= observed.keys() or any(
                    not day.replace("-", "") + "092500" <= auction.get("timestamps", {}).get(s, "")
                    < day.replace("-", "") + "093000" for s in required):
                report[phase] = dict(unknown="auction_unverified")
                break
            sent = []
            new = [f for o in orders if (f := execution.cross(o, observed.get(o["symbol"])))]
        else:
            sent, new = execution.simulated_window(day, plan, tapes, pos, cash, fills, phase == "close")
        report[phase] = dict(orders=differences(sent, window["orders"], ticket),
                             fills=differences(new, window["fills"], settlement.receipt_key))
        if any(diff["missing"] or diff["extra"] for diff in report[phase].values()):
            break
        cash, _ = paper.apply(pos, cash, new)
        fills.extend(new)
        prior[phase] = window
        report[phase].update(cash=str(cash), positions=pos.copy())
        if phase == "close":
            nav = cash + D(plan["receivable"]) + sum(D(str(window["prices"][s])) * q for s, q in pos.items())
            if pos != window["positions"] or cash != D(window["cash"]) or nav != D(window["nav"]):
                raise ValueError("收盘资金或净值不符")
            report[phase]["nav"] = str(nav)
    return report


def inspect(path, as_of):
    if as_of.tzinfo is None:
        raise ValueError("需要含时区的截止时间")
    as_of = as_of.astimezone(CN)
    day = as_of.date().isoformat()
    windows = {}
    with backup.readonly(path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        for phase, payload, at in conn.execute(
                """SELECT phase,payload,created_at FROM paper_windows
                   WHERE day=? AND julianday(created_at)<=julianday(?)""", (day, as_of.isoformat())):
            if datetime.fromisoformat(at).astimezone(CN).date().isoformat() == day:
                windows[phase] = json.loads(payload)
        problems = [dict(at=at, kind=k, detail=json.loads(raw)) for at, k, raw in conn.execute(
            """SELECT created_at,event_type,detail_json FROM events WHERE plan_date=?
               AND julianday(created_at)<=julianday(?) AND event_type IN
               ('execution_conflict','paper_fail_closed','notice_recheck','prefetch_failure') ORDER BY id""",
            (day, as_of.isoformat()))]
    return dict(day=day, as_of=as_of.isoformat(), scope="conditional_on_frozen_plan",
                inputs=diagnostics.digest(windows), events=problems, comparison=compare(day, windows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--as-of", required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    print(json.dumps(inspect(args.db, args.as_of), ensure_ascii=False, default=str))
