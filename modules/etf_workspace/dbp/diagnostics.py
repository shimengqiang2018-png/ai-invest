"""Read-only execution comparisons. None of these outputs authorize a trade or sample credit."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import os

from . import settlement
from .strategy import engine, execution


def enabled(feature):
    return os.getenv("ETF_DBP_" + feature) == "1"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def exit_history(previous, steps):
    """Keep counterfactual memory separate, including after a rebound or a partial sale."""
    prior = previous.get("execution_audit", {}).get("exit_shadow", {})
    memory = deepcopy(prior.get("memory", previous.get("memory", {})))
    pending = set(prior.get("pending", previous.get("exiting", [])))
    unknown = prior.get("unknown_since")
    rows = []
    held = {}
    index = previous.get("index")
    for step in steps:
        held = step["opening"]
        if (index is None or step["index"] != index + 1 or not step["point_in_time"]
                or set(held) - step["adjusted"].keys()):
            unknown = unknown or step["day"]
        index = step["index"]
        before = digest(memory)
        banned, fired = engine.exits(memory, index, held, step["adjusted"], step["leader"])
        if step["signal"] is not None:
            pending.clear()
        else:
            pending = (pending | fired) & set(held)
        rows.append(dict(day=step["day"], index=index, inputs=digest(step), before=before,
                         after=digest(memory), fired=sorted(fired), banned=sorted(banned),
                         new_decision=step["signal"] is not None))
    return dict(memory=memory, pending={s: held[s] for s in sorted(pending) if held[s]},
                unknown_since=unknown, steps=rows)


def plan_evidence(conn, day, plan, previous, prior_day, scaled, reasons, checkpoint):
    prior = previous.get("execution_audit", {})
    new = plan["signal"] is not None
    if new:
        origin, index, original = day, plan["index"], plan["wanted"]
    elif previous.get("kind") == "rebalance":
        origin, index, original = prior_day, previous.get("index"), previous.get("wanted")
    else:
        origin, index, original = (prior.get(k) for k in ("origin", "index", "original"))
    expires = index + 1 if index is not None else None
    targets = plan["wanted"] if new else scaled
    if not new and prior.get("remaining_target") is not None and previous.get("kind") != "rebalance":
        from .paper import scale_targets
        targets = scale_targets(prior["remaining_target"].copy(), plan, previous)
    # Never resurrect a cancelled or expired intent. Only measure differences.
    gaps = {}
    for s in sorted(plan["opening"].keys() | (targets or {}).keys() | plan["wanted"].keys()):
        held = plan["opening"].get(s, 0)
        intent = (targets or {}).get(s, 0)
        gap = intent - held
        blockers = [] if new else list(reasons)
        if gap > 0:
            if expires is None:
                blockers.append("unknown_origin")
            elif plan["index"] > expires:
                blockers.append("expired")
            if s in plan["banned"]:
                blockers.append("banned")
            if not plan["buy_active"]:
                blockers.append("inactive")
        if s in plan["exiting"]:
            blockers.append("exit")
        gaps[s] = dict(target=intent, opening=held, gap=gap, wanted=plan["wanted"].get(s, 0),
                       suppressed=max(0, gap) if blockers else 0, reasons=blockers)
    steps = []
    if prior_day and (checkpoint.get("missed_steps") or prior.get("exit_shadow", {}).get("unknown_since")):
        for row in checkpoint.get("missed_steps", ()):
            if prior_day < row["day"] < day:
                balance = settlement.opening_balance(conn, row["day"])
                steps.append(dict(row, opening=balance["opening"], point_in_time=False))
        steps.append(dict(day=day, opening=plan["opening"], point_in_time=True,
                          **{k: plan[k] for k in ("index", "adjusted", "leader", "signal")}))
        shadow = exit_history(previous, steps)
    else:
        shadow = dict(memory=plan["memory"], pending={s: plan["opening"][s] for s in plan["exiting"]},
                      unknown_since=day if "missing_session" in reasons and plan["opening"] else None, steps=[])
    requests = execution.requests(plan, plan["opening"], Decimal(plan["opening_cash"]))
    return dict(version=1, origin=origin, index=index, expires=expires, original=original,
                remaining_target=targets, gaps=gaps, blocked_previous=reasons if not new else [],
                budget={s: str(v[2]) for s, v in requests.items() if v[2] is not None},
                actions=digest(plan.get("actions", [])), exit_shadow=shadow)


def summary(conn, day):
    windows = {p: json.loads(raw) for p, raw in conn.execute(
        "SELECT phase,payload FROM paper_windows WHERE day=?", (day,))}
    plan = windows.get("preopen", {}).get("plan")
    close = windows.get("close", {})
    info = (plan or {}).get("execution_audit", {})
    shadow = info.get("exit_shadow", {})
    fills = [f for w in windows.values() for f in w.get("fills", ())]
    orders = [o for w in windows.values() for o in w.get("orders", ())]
    gaps = deepcopy(info.get("gaps", {}))
    for s, row in gaps.items():
        row["submitted"] = sum(o["symbol"] == s for o in orders)
        row["filled"] = sum(f["shares"] * (1 if f["side"] == "buy" else -1)
                            for f in fills if f["symbol"] == s)
        row["remaining"] = row["gap"] - row["filled"]
        row["execution_gap"] = row["wanted"] - row["opening"] - row["filled"]
        row["reasons"].extend(close.get("blocked", []))
        if s in close.get("excluded", {}):
            row["reasons"].append("excluded")
        if s in plan.get("halts", {}):
            row["auction"] = "verified_halt"
        if row["remaining"] == 0:
            row["status"] = "satisfied" if row["filled"] else "no_demand"
        elif row["suppressed"]:
            row["status"] = "suppressed"
        elif row["reasons"] or not close:
            row["status"] = "unknown"
        elif row["filled"]:
            row["status"] = "partial"
        else:
            row["status"] = "unfilled" if row["submitted"] else "not_submitted"
    checks = {}
    for (raw,) in conn.execute(
        "SELECT detail_json FROM events WHERE plan_date=? AND event_type='notice_recheck' ORDER BY id", (day,)
    ):
        check = json.loads(raw)
        checks[check["phase"]] = check["statuses"]
    attempts = {p: w["attempt"] for p, w in windows.items() if w.get("attempt")}
    return dict(conflict=settlement.evidence_conflict(conn, day), notices=checks, attempts=attempts,
                planned=bool(plan), settled=bool(close), valuation_only=bool(close.get("valuation_only")),
                revised=bool(close.get("revised")), excluded=sorted(close.get("excluded", {})),
                orders=len(orders), fills=len(fills), origin=info.get("origin"), expires=info.get("expires"),
                gaps=gaps if info else None, unknown_exit=shadow.get("unknown_since"),
                pending_exit=shadow.get("pending"), blocked_previous=info.get("blocked_previous"),
                comparison="independent_replay_required" if info else "missing_evidence")
