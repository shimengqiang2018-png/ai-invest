"""Commit a DBP engine decision with its paper plan. A gzip file is only a cache."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
import fcntl
import gzip
import hashlib
import json
from math import isclose
import os
from pathlib import Path

from tools.trading_calendar import previous_session, trading_day
from . import corporate_actions, engine
from .macro import Overseas

VERSION = "dbp-paper-v2"
STATE_FILE = "signal_state_v2.gz"


def validate(doc, origin):
    if doc.get("version") != 2 or not isinstance(doc.get("state"), dict) or not isinstance(doc.get("series"), dict):
        raise ValueError("DBP 历史状态版本不匹配 " + origin)
    if not doc["state"].get("day"):
        raise ValueError("DBP 历史状态日期缺失 " + origin)
    return doc


def load_file(runtime):
    path = Path(runtime) / STATE_FILE
    if not path.exists():
        return None
    try:
        return validate(json.loads(gzip.decompress(path.read_bytes())), "runtime")
    except (OSError, EOFError, ValueError, KeyError) as exc:
        raise ValueError(f"DBP 滚动状态损坏 {path}: {type(exc).__name__}") from exc


def freeze_legacy(doc, day, plan):
    """Reconstruct day T only from the saved T-1 state and *its* original inputs."""
    if not doc:
        raise ValueError(f"{day} 缺少旧版决策状态，禁止以新行情重算")
    frozen = deepcopy(validate(doc, "legacy"))
    post = deepcopy(frozen["state"])
    t = date.fromisoformat(day)
    if (not trading_day(t) or previous_session(t).isoformat() != post["day"]
            or post.get("reviewed") != post["day"]):
        raise ValueError(f"{day} 旧版决策与收盘锚点不一致")
    context = Overseas(frozen["series"]).before(post, day)
    diagnostics = {}
    signal = engine.step(post, day, context, diagnostics=diagnostics)
    # libm differs slightly between the Linux host and the macOS rehearsal.
    # Scores alone tolerate machine roundoff, never weights or decisions.
    saved_scores = plan.get("scores", {})
    if post["scores"].keys() != saved_scores.keys() or any(
        not isclose(v, saved_scores[k], rel_tol=1e-12, abs_tol=1e-14)
        for k, v in post["scores"].items()
    ):
        raise ValueError(f"{day} 原始决策动量分不一致")
    post["scores"] = deepcopy(saved_scores)
    expected = {
        "signal": signal, "target": post["last_target"], "analysis": diagnostics,
        "observed": context["sources"], "asof": post["day"], "index": post["index"],
        "leader": post["leader"], "bond": post["bond"], "reference_day": post["target_day"],
        "nas": post["nas"],
    }
    mismatches = [
        k for k, v in expected.items()
        if (k != "analysis" or "analysis" in plan) and (k not in plan or plan[k] != v)
    ]
    if mismatches:
        raise ValueError(f"{day} 原始决策复核不一致 {','.join(mismatches)}")
    if "decision_state" in frozen:
        prior = frozen["decision_state"]
        if (dict(prior, scores=saved_scores) != post or frozen.get("decision_day") != day
                or prior["scores"].keys() != saved_scores.keys()
                or any(not isclose(v, saved_scores[k], rel_tol=1e-12, abs_tol=1e-14)
                       for k, v in prior["scores"].items())):
            raise ValueError(f"{day} 旧版已冻结状态与账本冲突")
    frozen.update(decision_state=post, decision_view=deepcopy(plan), decision_day=day)
    return frozen


def input_digest(doc):
    view = doc["decision_view"]
    inputs = (doc["state"], doc["series"], view["actions"], view["daily_sources"], view["source"])
    raw = json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def audit_digest(doc, plan):
    from ..diagnostics import digest
    return digest([plan, doc.get("missed_steps", []), doc.get("parent_day"), doc.get("previous_fx")])


def _check(doc, day, plan):
    validate(doc, day)
    if "execution_audit" in plan or "audit_sha256" in doc:
        if (plan.get("execution_audit", {}).get("version") != 1
                or doc.get("audit_sha256") != audit_digest(doc, plan)):
            raise ValueError(f"{day} 执行证据摘要不匹配")
    state = doc["decision_state"]
    view = doc["decision_view"]
    if "checkpoint_version" in plan and (
        plan["checkpoint_version"] != 1 or plan.get("inputs_sha256") != input_digest(doc)
    ):
        raise ValueError(f"{day} 决策输入摘要不匹配")
    if (doc["decision_day"] != day or state["reviewed"] != day
            or doc["state"]["day"] != state["day"] or state["day"] != plan["asof"]
            or state["index"] != plan["index"] or state["leader"] != plan["leader"]
            or state["last_target"] != plan["target"]
            or any(k not in plan or plan[k] != v for k, v in view.items())):
        raise ValueError(f"{day} 已提交决策与账本冲突")
    return doc


def verify_execution(conn, day, plan, doc):
    """Rebuild the original share targets and exit memory before accepting a legacy plan."""
    from .. import paper, settlement

    start = settlement.window(conn, day, "preopen")
    if not start or start["plan"] != plan:
        raise ValueError(f"{day} 盘前记录与计划不一致")
    prior = conn.execute(
        """SELECT diagnostics_json,plan_date,status FROM daily_plans WHERE strategy_version=? AND plan_date<?
           AND status IN ('closed','cancelled') ORDER BY plan_date DESC LIMIT 1""",
        (VERSION, day),
    ).fetchone()
    previous = json.loads(prior[0]) if prior else {}
    balance = settlement.opening_balance(conn, day)
    if plan["opening"] != balance["opening"] or any(
        Decimal(plan[k]) != Decimal(balance[k]) for k in ("opening_cash", "receivable")
    ):
        raise ValueError(f"{day} 原始开盘余额不符")
    adjusted = {symbol: history[-1][0] for symbol, history in doc["state"]["hist"].items()}
    nav = Decimal(balance["opening_cash"]) + Decimal(balance["receivable"]) + sum(
        shares * Decimal(str(plan["prices"][symbol])) for symbol, shares in plan["opening"].items()
    )
    prices = {symbol: history[-1][4] for symbol, history in doc["state"]["hist"].items()}
    actions = corporate_actions.load_actions(conn=conn, as_of=day)
    for symbol in actions:
        ratio, cash = corporate_actions.event_on(actions, symbol, day)
        if symbol in prices:
            prices[symbol] = float((Decimal(str(prices[symbol])) - cash) / ratio)
    if prices != plan["prices"] or adjusted != plan["adjusted"] or nav != Decimal(plan["nav"]):
        raise ValueError(f"{day} 原始复权价或净值不符")
    portfolio = dict(positions=balance["opening"], cash=balance["opening_cash"],
                     nav=str(nav), receivable=balance["receivable"])
    prior_day = prior[1] if prior else None
    carry, _, _ = paper.carry_state(
        previous, prior_day, prior[2] if prior else None,
        settlement.window(conn, prior_day, "close"), previous_session(date.fromisoformat(day)).isoformat(),
        plan, portfolio["positions"],
    )
    rebuilt = paper.prepare(plan, carry, portfolio, scale_wanted=False)
    for key in ("weights", "wanted", "kind", "memory", "exiting", "banned", "buy_active"):
        if rebuilt[key] != plan[key]:
            raise ValueError(f"{day} 原始计划复核不一致 {key}")


def latest(conn, runtime, *, migrate=False):
    """An interrupted or cancelled plan still represents an engine decision."""
    row = conn.execute(
        """SELECT p.plan_date,p.diagnostics_json,s.document FROM daily_plans p
           LEFT JOIN signal_checkpoints s ON s.day=p.plan_date
           WHERE p.strategy_version=? AND p.status IN ('closed','paper','cancelled')
           ORDER BY p.plan_date DESC LIMIT 1""",
        (VERSION,),
    ).fetchone()
    if not row:
        return None
    day, raw, blob = row
    plan = json.loads(raw)
    if blob is not None:
        return _check(json.loads(gzip.decompress(blob)), day, plan)
    if "checkpoint_version" in plan:
        raise ValueError(f"{day} 已提交决策状态丢失")
    doc = freeze_legacy(load_file(runtime), day, plan)
    verify_execution(conn, day, plan, doc)
    if migrate:
        commit_checkpoint(conn, day, plan, doc)
    return doc


def migrate_checkpoint(conn, runtime):
    """Run after Store.initialize() inside an explicit Store.tx() transaction."""
    return latest(conn, runtime, migrate=True)


def compress(doc):
    payload = json.dumps(doc, separators=(",", ":"), allow_nan=False).encode()
    return gzip.compress(payload, compresslevel=3, mtime=0)


def commit_checkpoint(conn, day, plan, doc):
    if not doc and "checkpoint_version" not in plan:
        # Injected historical plans used for offline execution-only replays.
        return
    if not doc or not conn.in_transaction:
        raise ValueError("DBP 计划必须与对应决策状态在同一事务提交")
    _check(doc, day, plan)
    if "checkpoint_version" in plan:
        if plan["actions"] != corporate_actions.ledger_actions(conn, as_of=day):
            raise ValueError("公司行动在盘前计算期间发生变化")
        previous = conn.execute(
            """SELECT max(plan_date) FROM daily_plans WHERE strategy_version=?
               AND status IN ('closed','paper','cancelled') AND plan_date<>?""", (VERSION, day)
        ).fetchone()[0]
        if previous != doc["parent_day"]:
            raise ValueError("决策期间已提交计划发生变化")
    conn.execute("INSERT INTO signal_checkpoints(day,document) VALUES(?,?)", (day, compress(doc)))


def write_file(runtime, get_doc, *, replace=False):
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    path = runtime / STATE_FILE
    with open(runtime / "signal_state.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = get_doc()
        if not doc:
            return
        if not replace:
            existing = load_file(runtime)
            if existing and (("decision_state" in existing) == ("decision_state" in doc)):
                def clock(record):
                    state = record.get("decision_state") or record["state"]
                    return state.get("reviewed", ""), state["day"]

                if clock(existing) >= clock(doc):
                    return
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(compress(doc))
        os.replace(tmp, path)
