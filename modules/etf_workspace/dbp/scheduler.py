"""DBP paper runner. One atomic settlement per window. Never sends actionable orders."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import hashlib
import os
import sqlite3
from time import monotonic
from uuid import uuid4
from tools.service_logging import exception_text
import json
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from tools.trading_calendar import previous_session, trading_day
from math import isfinite
from . import account, audit, data, diagnostics, minute_review, paper, risk, settlement
from .settlement import window as _record
from .store import Store, now_cn, now_iso
from tools import feishu_notify
from .strategy import deadlines, feeds, live, execution, halts, quote_evidence
from .strategy.factors import POOL

PHASES = ("preopen", "open", "followup", "close")
SLOTS = ("auction", "continuous", "followup")
TIMES = {
    "auction": ("0925", "0929"),
    "preopen": ("0830", "0918"),
    "open": ("0933", "0934"),
    "followup": ("1033", "1034"),
    "close": ("1510", "1540"),
}
FINAL_CLOSE = "1525"


class MissingPreopen(ValueError):
    """A downstream window has no plan. Keep its failure and any settlement obligation."""


def _guard(day, phase):
    now = now_cn()
    if day != now.date().isoformat() or not trading_day(now.date()):
        raise ValueError("仅允许当前沪深交易日")
    low, high = TIMES[phase]
    if not low <= now.strftime("%H%M") <= high:
        raise ValueError("不在纸面观察窗口")
    return now


def _idle_halt_gap(conn, day):
    """Only a wholly idle book may attempt a full-path valuation on the first close."""
    start = _record(conn, day, "preopen")
    auction = _record(conn, day, "auction")
    if not start or not auction or _record(conn, day, "open") or _record(conn, day, "followup"):
        return set()
    plan = start["plan"]
    if (plan.get("kind") != "hold" or plan["opening"] != plan["wanted"] or plan.get("buy_active")
            or any(w.get("orders") or w.get("fills") for w in (start, auction))
            or conn.execute("SELECT 1 FROM paper_fills WHERE trade_date=?", (day,)).fetchone()):
        return set()
    missing = data.auction_symbols(start) - auction["prints"].keys()
    return missing if missing <= halts.SUPPORTED else set()


def _available(conn, day, phase, *, reconcile=False):
    """Return True only for a close restricted to valuation of confirmed fills."""
    state = conn.execute("SELECT * FROM risk_state WHERE id=1").fetchone()
    if phase == "preopen":
        if state["paused"]:
            raise ValueError("已暂停")
        if state["breaker_active"]:
            raise ValueError("回撤熔断未解除，禁止新增计划")
    historical = settlement.unsettled(conn, day)
    if historical:
        first = next(iter(historical))
        raise ValueError(f"存在未结算交易日 {first} ({historical[first]})，需补账")
    if phase == "preopen":
        if state["pending_reconcile"]:
            raise ValueError("存在未结算交易日，需补账")
        return False
    row = conn.execute(
        "SELECT status,strategy_version FROM daily_plans WHERE plan_date=?", (day,)
    ).fetchone()
    if reconcile:
        if phase != "close" or day not in settlement.unsettled(conn, day, include_today=True):
            raise ValueError("无待补账的交易日")
        if conn.execute("SELECT 1 FROM paper_sessions WHERE day>=?", (day,)).fetchone():
            raise ValueError("已有当日或后续结算，禁止倒序补账")
        return True
    if phase == "close" and not row:
        # A failed preopen must not disable end-of-day risk checks for overnight
        # holdings. Partial or orphaned execution evidence needs explicit review.
        if conn.execute(
            """SELECT 1 FROM paper_windows WHERE day>=?
               UNION ALL SELECT 1 FROM paper_sessions WHERE day>=?
               UNION ALL SELECT 1 FROM paper_fills WHERE trade_date>=?
               UNION ALL SELECT 1 FROM account_snapshots WHERE account_kind='paper' AND snapshot_date>=?
               LIMIT 1""", (day,) * 4
        ).fetchone():
            raise ValueError("无计划但存在执行或结算记录，需复核")
        balance = settlement.opening_balance(conn, day)
        if balance["opening"] or D(balance["receivable"]):
            return True
    if not row and phase in ("auction", "open", "followup") and not _record(conn, day, "preopen"):
        raise MissingPreopen("盘前计划缺失，禁止执行")
    if not row or row["strategy_version"] != live.VERSION:
        raise ValueError("当日纸面计划无效")
    if phase == "close" and row["status"] == "cancelled":
        return True
    if row["status"] != "paper":
        raise ValueError("当日纸面计划无效")
    if state["manual_paused"] or (state["paused"] and not state["breaker_active"]):
        raise ValueError("已暂停")
    if phase == "auction" and state["breaker_active"]:
        raise ValueError("回撤熔断未解除")
    prior = "preopen" if phase == "auction" else PHASES[PHASES.index(phase) - 1]
    if not _record(conn, day, prior):
        if (phase == "close" and _record(conn, day, "preopen")
                and (now_cn().strftime("%H%M") >= FINAL_CLOSE or _idle_halt_gap(conn, day))):
            # No look-back orders. Replay verified receipts and the full risk path.
            return True
        raise ValueError("上一窗口未正常完成")
    return False


def _auction_complete(conn, day):
    start = _record(conn, day, "preopen")
    existing = _record(conn, day, "auction")
    if not start or not existing:
        return False
    return data.auction_symbols(start) <= set(existing.get("prints", {}))


def _lock_error(exc):
    return isinstance(exc, sqlite3.Error) and any(
        marker in str(exc).lower() for marker in ("locked", "busy")
    )


FAILURE_ALERT_SWITCH = "ETF_DBP_FAILURE_ALERTS"


def _failure_alert(store, day, phase, message, run_id, started, notify=True, *, missing_preopen=False):
    """Send one redacted Feishu failure alert per phase per trading day; never break the job."""
    if not notify or os.getenv(FAILURE_ALERT_SWITCH, "0") != "1":
        return
    if "不在纸面观察窗口" in message or "仅允许当前沪深交易日" in message:
        return
    slot = f"failure:{phase}"
    try:
        now = now_iso()
        with store.tx() as conn:
            if missing_preopen and conn.execute(
                "SELECT 1 FROM paper_alerts WHERE day=? AND slot='failure:preopen' AND state='accepted'",
                (day,),
            ).fetchone():
                return
            row = conn.execute(
                "SELECT state,attempts FROM paper_alerts WHERE day=? AND slot=?", (day, slot)
            ).fetchone()
            if row and (row["state"] != "failed" or row["attempts"] >= 3):
                return
            attempt = int(row["attempts"]) + 1 if row else 1
            payload = json.dumps({"reason": message, "run_id": run_id, "phase": phase}, ensure_ascii=False)
            claimed = conn.execute(
                """INSERT INTO paper_alerts(day,slot,state,attempts,updated_at,payload) VALUES(?,?,'sending',?,?,?)
                   ON CONFLICT(day,slot) DO UPDATE SET state='sending', attempts=excluded.attempts,
                     updated_at=excluded.updated_at, payload=excluded.payload
                   WHERE paper_alerts.state='failed' AND paper_alerts.attempts=excluded.attempts-1""",
                (day, slot, attempt, now, payload),
            ).rowcount
            if not claimed:
                return
        text = (
            f"[DBP] 纸面任务失败\n日期: {day}\n阶段: {phase}\n原因: {message}\n"
            f"run_id: {run_id}\n处理: 查看 /data/log/ai-invest/dbp-{day}.log 与 journalctl -u ai-invest-dbp-plan -n 50"
        )
        state, error = "accepted", None
        try:
            feishu_notify.send_text(text)
        except (feishu_notify.DeliveryUnknown, OSError) as exc:
            state, error = "unknown", exception_text(exc)
        except Exception as exc:
            state, error = "failed", exception_text(exc)
        with store.tx() as conn:
            conn.execute(
                "UPDATE paper_alerts SET state=?,updated_at=? WHERE day=? AND slot=?",
                (state, now_iso(), day, slot),
            )
        audit.record(
            store, day, "paper_failure_alert", phase=phase, slot=slot, attempt=attempt,
            state=state, error=error, run_id=run_id, elapsed_ms=audit.elapsed(started),
        )
    except Exception as exc:
        try:
            audit.log("failure_alert_error", day=day, phase=phase, run_id=run_id, reason=exception_text(exc))
        except Exception:
            pass


def _start(store, day, context=None):
    with store.connect() as conn:
        conn.execute("BEGIN")
        parent = settlement.parent_digest(conn, day, "preopen")
    checkpoint = {}
    with feeds.time_budget(75) if deadlines.active() else nullcontext():
        view = live.market(day, runtime=store.runtime, staged=checkpoint)
    if context is not None:
        context.update(
            fetch_source=view.get("source"),
            fetch_asof=view.get("asof"),
            signal_source=view.get("signal_source"),
            observed=view.get("observed"),
        )
    expected = previous_session(date.fromisoformat(day)).isoformat()
    missing = sorted(set(POOL) - set(view.get("prices", {})))
    try:
        invalid = sorted(
            s for s, value in view.get("prices", {}).items()
            if not isfinite(value) or value <= 0
        )
    except (TypeError, ValueError):
        invalid = ["non_numeric"]
    if (
        view["asof"] != expected
        or set(view["prices"]) != set(POOL)
        or view["signal_source"] != live.SOURCE
        or any(not isfinite(v) or v <= 0 for v in view["prices"].values())
    ):
        raise ValueError(
            "信号不完整: asof=%s expected=%s source=%s missing=%s invalid=%s"
            % (view.get("asof"), expected, view.get("signal_source"), missing, invalid)
        )
    pf = account.portfolio(store, "paper", view["prices"], as_of=day)
    with store.connect() as conn:
        row = conn.execute(
            """SELECT diagnostics_json,plan_date,status FROM daily_plans
               WHERE plan_date<? AND status IN ('closed','cancelled') AND strategy_version=?
               ORDER BY plan_date DESC LIMIT 1""", (day, live.VERSION),
        ).fetchone()
        prior_close = _record(conn, row["plan_date"], "close") if row else None
    previous = json.loads(row["diagnostics_json"]) if row else {}
    if pf["positions"]:
        if not row or not prior_close:
            raise ValueError("纸面持仓缺少已核验的决策与结算")
        sessions = list(live.sessions(row["plan_date"], day))
        if previous.get("index") != view["index"] - len(sessions):
            raise ValueError("持仓决策序号不连续，需核验")
    prior_day = row["plan_date"] if row else None
    carry, scaled, carry_reasons = paper.carry_state(
        previous, prior_day, row["status"] if row else None, prior_close, expected, view, pf["positions"]
    )
    plan = paper.prepare(view, carry, pf, scale_wanted=False)
    risk_state = store.get_risk()
    peak = max(D(60000), D(str(risk_state.get("peak_nav") or 60000)))
    drawdown = max(D(pf["exact_drawdown"]), risk.drawdown(peak, D(str(pf["exact_nav"]))))
    ok, reasons = risk.check_plan(plan["weights"], risk_state, True, drawdown)
    if not ok:
        raise ValueError(",".join(reasons))
    # Do not freeze a plan on an unavailable notice. The scheduled retry will
    # revalidate inputs and commit one plan/checkpoint only after success.
    plan["halts"] = halts.opening_halts(day, data.tracked(plan), plan["prices"],
                                       runtime=store.runtime, strict=True)
    if diagnostics.enabled("NOTICE_RECHECK"):
        plan["notice_recheck"] = True
    if diagnostics.enabled("EXECUTION_AUDIT"):
        with store.connect() as conn:
            plan["execution_audit"] = diagnostics.plan_evidence(
                conn, day, plan, previous, prior_day, scaled, carry_reasons, checkpoint)
        plan["execution_audit"].update(parent=parent, risk="passed", peak=str(peak), drawdown=str(drawdown))
        if checkpoint:
            checkpoint["audit_sha256"] = live.checkpoint.audit_digest(checkpoint, plan)
    orders = [o for o in execution.auction(plan) if o["symbol"] not in plan["halts"]]
    return dict(
        plan=plan, orders=orders, prices=view["prices"], asof=view["asof"] + "T15:00:00+08:00",
        fills=[], day_start_peak=str(peak), _checkpoint=checkpoint, _parent=parent,
    )


def _plan_meta(plan):
    return {
        "kind": plan.get("kind"),
        "signal_source": plan.get("signal_source"),
        "source": plan.get("source"),
        "observed": plan.get("observed"),
        "asof": plan.get("asof"),
        "nav": plan.get("nav"),
        "weights": plan.get("weights"),
        "wanted": plan.get("wanted"),
    }


def minute_revisions(prior, tapes, *, day=None, auction=None, equivalent=None, halts_by_symbol=None,
                     unchanged_holdings=False):
    """Each window retains its own complete tape. Never compare only the portfolio NAV."""
    changes = []
    for phase, record in prior.items():
        if not record:
            continue
        if record.get("path") and "evidence" not in record:
            changes.append(dict(phase=phase, reason="missing_legacy_evidence"))
        for symbol, original in record.get("evidence", {}).items():
            bars = tapes.get(symbol, {})
            source = getattr(bars, "source", None)
            comparison = data.compare_prefix(original, bars)
            changed = comparison["minutes"].copy()
            if "sha256" in original and minute_review.digest(original) != original["sha256"]:
                changes.append(dict(phase=phase, symbol=symbol, minutes=changed,
                                    old_source=original.get("source"), source=source, reason="digest_mismatch"))
                continue
            if "0931" in changed and data.auction_equivalent(day, symbol, auction or {}, original, bars):
                if equivalent is not None:
                    equivalent.append(dict(phase=phase, symbol=symbol, old_source=original["source"],
                                           source=source, auction_shares=auction["prints"][symbol][1]))
                changed.remove("0931")
                if not changed:
                    continue
            if (symbol in (halts_by_symbol or {})
                    and {source, original.get("source")} == {"tdx", "tencent"}):
                halts.verify(halts_by_symbol[symbol], symbol, day)
                # Volume can change fills. Only accept a one-lot boundary difference
                # for a verified, entirely idle book with no possible follow-up.
                idle_boundary = (
                    unchanged_holdings and phase == "followup" and sorted(changed) == ["1031", "1032"]
                    and data.reopening_equivalent(original, bars)
                )
                if not changed or idle_boundary:
                    if equivalent is not None:
                        reason = "reopening_lot_boundary" if idle_boundary else "verified_halt_identical_bars"
                        equivalent.append(dict(phase=phase, symbol=symbol, old_source=original["source"],
                                               source=source, reason=reason))
                    continue
            if changed or source != original.get("source"):
                changes.append(dict(comparison, phase=phase, symbol=symbol, minutes=changed))
    return changes


def _closing(day, exposure):
    with feeds.time_budget(60) if deadlines.active() else nullcontext():
        return data.closing(day, exposure)


def _recheck(store, day, phase, start, prints, context):
    if not start or not start["plan"].get("notice_recheck") or not halts.SUPPORTED.intersection(data.tracked(start["plan"])):
        return {}
    with store.connect() as conn:
        known = {}
        for (raw,) in conn.execute(
            "SELECT detail_json FROM events WHERE plan_date=? AND event_type='notice_recheck' ORDER BY id", (day,)
        ):
            known.update(json.loads(raw).get("shadow", {}))
    check = halts.resolve_for_window(day, start, phase, store.runtime, prints, known=known)
    if context is not None:
        check["run_id"] = context.get("run_id")
    with store.tx() as conn:
        conn.execute("INSERT INTO events(created_at,event_type,plan_date,detail_json) VALUES(?,?,?,?)",
                     (now_iso(), "notice_recheck", day, json.dumps(check)))
        if check["conflicts"] and not _record(conn, day, "open"):
            conn.execute("INSERT INTO events(created_at,event_type,plan_date,detail_json) VALUES(?,?,?,?)",
                         (now_iso(), "execution_conflict", day,
                          json.dumps(dict(phase=phase, symbols=check["conflicts"]))))
    if check["pending"] and phase == "open":
        raise ValueError("停复牌公告复核未完成 " + ",".join(check["pending"]))
    if check["conflicts"]:
        raise ValueError("停复牌公告复核冲突 " + ",".join(check["conflicts"]))
    return check


def _advance(store, day, phase, now, context=None, *, valuation_only=False):
    with store.connect() as conn:
        conn.execute("BEGIN")
        parent = settlement.parent_digest(conn, day, phase)
        if phase in ("open", "followup") and settlement.evidence_conflict(conn, day):
            raise ValueError("存在执行证据冲突，禁止撮合")
        preopen_record = _record(conn, day, "preopen") or {}
        plan = preopen_record.get("plan")
        opening = _record(conn, day, "auction") or {}
        prior = {
            name: _record(conn, day, name) for name in ("open", "followup")
            if phase != "auction" and PHASES.index(name) < PHASES.index(phase)
        }
        previous = next((v for v in reversed(prior.values()) if v), preopen_record)
        old = account._rows(conn, "paper_fills", day)
        idle_gap = _idle_halt_gap(conn, day) if valuation_only else set()
        if valuation_only:
            balance = settlement.opening_balance(conn, day)
            if plan:
                if (plan["opening"] != balance["opening"]
                        or any(D(plan[k]) != D(balance[k]) for k in ("opening_cash", "receivable"))):
                    raise ValueError("盘前余额与账本回放不一致，禁止补账")
            else:
                # A cash/position statement is not a fabricated decision.
                prev_day = previous_session(date.fromisoformat(day)).isoformat()
                prior_close = _record(conn, prev_day, "close") or {}
                plan = dict(**balance, prices=prior_close.get("prices", {}), wanted={},
                            signal_source=live.SOURCE, kind="valuation")
        state = dict(conn.execute("SELECT * FROM risk_state WHERE id=1").fetchone())
        day_start_peak = preopen_record.get("day_start_peak")
        if day_start_peak is None:
            prior_session = conn.execute(
                "SELECT peak FROM paper_sessions WHERE day<? ORDER BY day DESC LIMIT 1", (day,)
            ).fetchone()
            day_start_peak = prior_session[0] if prior_session else account.INITIAL
        high = max(account.INITIAL, D(day_start_peak))
    if context is not None:
        context.update(
            fetch_source=plan.get("source"),
            fetch_asof=plan.get("asof"),
            signal_source=plan.get("signal_source"),
            observed=plan.get("observed"),
            window_time=now.isoformat(),
        )
    if plan["signal_source"] != live.SOURCE:
        raise ValueError("禁止使用冻结计划")
    late_halts = {}
    first_valuation = bool(idle_gap and now.date().isoformat() == day and now.strftime("%H%M") < FINAL_CLOSE)
    if idle_gap:
        # Never mutate the original decision or authorize retrospective matching.
        late_halts = halts.opening_halts(day, idle_gap, plan["prices"], runtime=store.runtime)
        if first_valuation and late_halts.keys() != idle_gap:
            raise ValueError("持仓竞价缺口缺少完整停牌证据")
        plan = dict(plan, halts={**plan.get("halts", {}), **late_halts})
    elif valuation_only and not preopen_record:
        plan["halts"] = halts.opening_halts(day, data.tracked(plan), plan["prices"], runtime=store.runtime)
    meta = _plan_meta(plan)
    if phase == "auction":
        symbols = sorted(data.auction_symbols(previous))
        prior_prints = opening.get("prints", {})
        missing = [s for s in symbols if s not in prior_prints]
        prints = dict(prior_prints)
        timestamps = dict(opening.get("timestamps", {}))
        if missing:
            with feeds.time_budget(8) if deadlines.active() else nullcontext():
                observed = data.opening_prints(day, missing)
            if any(t > now_cn().strftime("%Y%m%d%H%M%S") for t in getattr(observed, "timestamps", {}).values()):
                raise ValueError("竞价凭证来自未来")
            prints.update(observed)
            timestamps.update(getattr(observed, "timestamps", {}))
        _recheck(store, day, phase, preopen_record, prints, context)
        return dict(
            _parent=parent, _base=diagnostics.digest(opening), timestamps=timestamps,
            prints=prints, source="tencent", orders=[], fills=[], asof=now.isoformat(), prices={}, plan=meta,
            attempts=int(opening.get("attempts", 0)) + 1,
        )
    recheck = (_recheck(store, day, phase, preopen_record, opening.get("prints", {}), context)
               if phase == "open" else {})
    exposure = set(plan["opening"]) | {f["symbol"] for f in old}
    symbols = exposure.copy()
    excluded = dict(previous.get("excluded", {}))
    if valuation_only:
        # A cancelled, never-held target cannot make a valuation depend on its quotes.
        symbols.update(s for w in prior.values() if w for s in w.get("evidence", {}))
    else:
        symbols.update(data.tracked(plan) - excluded.keys())
    cutoff = {"open": "0932", "followup": "1032", "close": "1500"}[phase]
    minute_fallback = None
    closing_prices = None
    try:
        # A never-held target without an auction order may be skipped at open.
        # Never drop a prior observation, held asset or possible auction receipt.
        optional = (symbols - exposure - {o["symbol"] for o in previous["orders"]}
                    if phase == "open" else set())
        tapes = data.minute_tapes(day, symbols, cutoff, prior=prior, halts=plan.get("halts"),
                                  optional=optional, excluded=excluded)
        for symbol, proof in recheck.get("shadow", {}).items():
            if symbol in tapes:
                raw = dict(tapes[symbol])
                if anchor := getattr(tapes[symbol], "auction", None):
                    raw["0930"] = anchor
                feeds.require_minutes(raw, cutoff, halt=proof)
        for symbol, proof in late_halts.items():
            if not any(volume for stamp, (_, volume) in tapes[symbol].items() if stamp > proof["resume"]):
                raise ValueError(f"{symbol} 缺少公告复牌后的成交证据")
    except (RuntimeError, ValueError, OSError) as exc:
        if first_valuation:
            raise
        if not valuation_only and (phase != "close" or now.strftime("%H%M") < FINAL_CLOSE):
            raise
        valuation_only = True
        # Daily marks are evidence at the close only. Never backfill a trade
        # timestamp with a later price or drop a confirmed intraday peak.
        minute_fallback = exception_text(exc, 180)
        closing_prices = _closing(day, exposure)
        tapes = {}
    evidence = {
        s: dict(source=getattr(rows, "source", None), bars=dict(rows)) for s, rows in tapes.items()
    }
    for symbol, record in evidence.items():
        anchor = getattr(tapes[symbol], "auction", None)
        if anchor is not None:
            record["auction"] = anchor
        record.update(sha256=minute_review.digest(record), fetched_at=now_iso())
    equivalent = []
    unchanged_holdings = (
        phase == "close" and not valuation_only and not old and plan["opening"] == plan.get("wanted")
        and all(w and w.get("orders") == [] and w.get("fills") == []
                for w in (preopen_record, *prior.values()))
    )
    revisions = [] if minute_fallback else minute_revisions(
        prior, tapes, day=day, auction=opening, equivalent=equivalent, halts_by_symbol=plan.get("halts"),
        unchanged_holdings=unchanged_holdings,
    )
    for name, record in prior.items():
        if record and (record.get("revised") or "minute_revision" in (record.get("blocked") or [])):
            revisions.append({"phase": name, "reason": "prior_revision"})
    positions = plan["opening"].copy()
    cash, _ = paper.apply(positions, D(plan["opening_cash"]), old)
    result = dict(
        orders=[],
        asof=day + "T" + cutoff[:2] + ":" + cutoff[2:] + ":00+08:00",
        _parent=parent, plan=meta, valuation_only=valuation_only, evidence=evidence,
        revised=bool(revisions), revision_details=revisions, equivalent_auctions=equivalent,
    )
    if minute_fallback:
        result["minute_fallback"] = minute_fallback
    if excluded:
        result["excluded"] = excluded
    if plan.get("halts"):
        result["halts"] = plan["halts"]
    if late_halts:
        result["valuation_halts"] = sorted(late_halts)
    if idle_gap - late_halts.keys():
        result["review_required"] = True
    blocked = list(previous.get("blocked") or [])
    if state["breaker_active"] and risk.BREAKER not in blocked:
        blocked.append(risk.BREAKER)
    if revisions and "minute_revision" not in blocked:
        blocked.append("minute_revision")
    if valuation_only:
        blocked.append("valuation_only")
    if blocked:
        result["blocked"] = blocked
        receipts = []
    elif phase == "open":
        prints = opening.get("prints", {})
        receipts = [f for o in previous["orders"] if (f := execution.cross(o, prints.get(o["symbol"])))]
        result["unverified"] = len(data.auction_symbols(previous, required_only=True) - prints.keys())
    else:
        attempts, receipts = execution.simulated_window(
            day, plan, tapes, positions, cash, old, second=phase == "close", excluded=excluded
        )
        result["orders"] = attempts
    cash, _ = paper.apply(positions, cash, receipts)
    prices = {s: rows[cutoff][0] for s, rows in tapes.items()}
    result.update(fills=receipts, prices=prices)
    for symbol, observation in opening.get("prints", {}).items():
        if symbol in tapes:
            tapes[symbol]["0925"] = observation
    if minute_fallback:
        prefix = next((r for r in reversed(prior.values()) if r and r.get("path")), None)
        if prefix:
            path, peak, dd = list(prefix["path"]), D(prefix["peak"]), D(prefix["worst"])
        else:
            path, peak, dd = [], high, D(0)
            prints = opening.get("prints", {})
            if plan["opening"] and set(plan["opening"]) <= prints.keys():
                path, peak, dd = paper.trace(
                    plan, {s: {"0925": prints[s]} for s in plan["opening"]}, [], high
                )
    else:
        path, peak, dd = paper.trace(plan, tapes, old + receipts, high)
    result["version_worst"] = str(dd)
    # Preserve each confirmed breach, never combine a peak with a different version's low.
    for record in prior.values():
        if record and record.get("worst") is not None:
            dd = max(dd, D(record["worst"]))
    if phase != "close":
        value = cash + D(plan["receivable"]) + sum(n * D(str(prices[s])) for s, n in positions.items())
        current_dd = max(dd, risk.drawdown(peak, value))
        ok, reasons = risk.check_plan(plan["weights"], store.get_risk(), True, current_dd)
        result.update(path=path, peak=str(peak), worst=str(dd), nav=str(value), drawdown=str(current_dd))
        if not ok:
            result["blocked"] = list(dict.fromkeys([*blocked, *reasons]))
        return result
    exposure.update(f["symbol"] for f in receipts)
    prices = closing_prices if closing_prices is not None else _closing(day, exposure)
    result["closing_sources"] = getattr(prices, "source", {})
    if not minute_fallback and any(abs(prices[s] - tapes[s]["1500"][0]) > 0.00101 for s in exposure):
        raise ValueError("收盘和分钟价格不一致")
    nav = cash + D(plan["receivable"]) + sum(n * D(str(prices[s])) for s, n in positions.items())
    if minute_fallback:
        path.append(("1500", float(nav)))
        result["review_required"] = bool(positions or old or plan["opening"])
    peak = max(high, peak, nav)
    dd = max(dd, risk.drawdown(peak, nav))
    final_dd = risk.drawdown(peak, nav)
    result["version_worst"] = str(max(D(result["version_worst"]), final_dd))
    if dd >= risk.DRAWDOWN_LIMIT:
        result["blocked"] = list(dict.fromkeys([*(result.get("blocked") or []), risk.BREAKER]))
    # Matching stays blocked on any actual revision. Only a proven no-op may
    # settle without a manual obligation. Never alter earlier windows or credit.
    if (revisions and result.get("blocked") == ["minute_revision"] and not valuation_only
            and not excluded and not state["paused"] and not state["breaker_active"]
            and (not state["pending_reconcile"] or (
                state["pending_reconcile_day"] == day and state["pending_reconcile_window"] == "close"
            ))):
        review = minute_review.review_close(day, preopen_record, opening, prior, tapes, revisions)
        if review:
            result["minute_review"] = review
            result["blocked"] = []
    result.update(
        prices=prices,
        nav=str(nav),
        cash=str(cash),
        positions=positions,
        peak=str(peak),
        worst=str(dd),
        path=path,
        drawdown=str(final_dd),
        paused=int(dd >= risk.DRAWDOWN_LIMIT),
        receivable=plan["receivable"],
    )
    return result


def _commit(store, day, phase, result, reconcile=False):
    with store.tx() as conn:
        if not reconcile:
            try:
                _guard(day, phase)
            except ValueError as exc:
                raise RuntimeError("纸面窗口已超时，未提交结算") from exc
        existing = _record(conn, day, phase)
        duplicate = {"status": "duplicate", "orders": []}
        if existing and phase != "auction":
            return duplicate
        if phase == "auction":
            if any(_record(conn, day, p) for p in ("open", "followup", "close")):
                return duplicate
            concurrent = result.pop("_base") != diagnostics.digest(existing or {})
            if existing:
                added = result["prints"].keys() - existing["prints"].keys()
                conflict = data.merge_prints(day, existing, result, concurrent=concurrent)
                if conflict:
                    conn.execute("INSERT INTO events(created_at,event_type,plan_date,detail_json) VALUES(?,?,?,?)",
                                 (now_iso(), "execution_conflict", day, json.dumps(dict(phase=phase, symbols=conflict))))
                    return dict(status="fail_closed", orders=[], error="竞价凭证冲突 " + ",".join(conflict))
                if not added and (concurrent or _auction_complete(conn, day)):
                    return duplicate
        valuation = _available(conn, day, phase, reconcile=reconcile)
        if (phase == "close" and result.get("minute_fallback") and result.get("valuation_only")
                and now_cn().strftime("%H%M") >= FINAL_CLOSE):
            valuation = True
        if not valuation and result.get("valuation_only"):
            raise ValueError("估值期间计划状态变化，禁止提交")
        if valuation and (not result.get("valuation_only") or result["orders"] or result["fills"]):
            raise ValueError("结算期间交易资格已变化，只允许重新估值")
        if (result["orders"] or result["fills"]) and conn.execute(
            "SELECT 1 FROM risk_state WHERE id=1 AND (paused OR breaker_active)"
        ).fetchone():
            raise ValueError("结算期间已暂停或熔断")
        if result.pop("_parent") != settlement.parent_digest(conn, day, phase):
            raise ValueError("计算期间上游窗口、风控或公司行动已变化")
        if not valuation and phase != "preopen" and settlement.evidence_conflict(conn, day):
            raise ValueError("存在执行证据冲突，禁止撮合")
        if phase == "preopen":
            plan = result["plan"]
            conn.execute(
                "INSERT INTO daily_plans(plan_date,strategy_version,status,weights_json,bond_pick,diagnostics_json,data_asof,created_at) VALUES(?,?,'paper',?,?,?,?,?)",
                (
                    day,
                    live.VERSION,
                    json.dumps(plan["weights"]),
                    plan["bond"],
                    json.dumps(plan),
                    result["asof"],
                    now_iso(),
                ),
            )
            live.commit_checkpoint(conn, day, plan, result.pop("_checkpoint", None))
        elif phase != "auction":
            prior = SLOTS[PHASES.index(phase) - 1]
            for fill in result["fills"]:
                conn.execute(
                    "INSERT INTO paper_fills(trade_date,trade_time,symbol,side,shares,price,fee,note,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        day,
                        fill["trade_time"],
                        fill["symbol"],
                        fill["side"],
                        fill["shares"],
                        fill["price"],
                        fill["fee"],
                        "paper:" + prior,
                        now_iso(),
                    ),
                )
        if phase == "close":
            opening = _record(conn, day, "open")
            complete = bool(
                not valuation and opening and not opening.get("unverified") and not result.get("revised")
                and not result.get("excluded")
            )
            result["cancelled"] = bool(conn.execute(
                "SELECT 1 FROM daily_plans WHERE plan_date=? AND status='cancelled'", (day,)
            ).fetchone())
            result["reconciled"] = reconcile
            result["complete"] = complete
            conn.execute(
                "INSERT INTO paper_sessions VALUES(?,?,?,?,?,?)",
                (
                    day,
                    result["peak"],
                    str(result["worst"]),
                    json.dumps(result.pop("path")),
                    int(complete),
                    now_iso(),
                ),
            )
            conn.execute(
                "INSERT INTO account_snapshots(account_kind,snapshot_date,cash,holdings_json,nav,drawdown,created_at) VALUES('paper',?,?,?,?,?,?)",
                (
                    day,
                    result["cash"],
                    json.dumps(result["positions"]),
                    result["nav"],
                    str(result["drawdown"]),
                    now_iso(),
                ),
            )
            conn.execute(
                "UPDATE daily_plans SET status='closed' WHERE plan_date=? AND status='paper'", (day,)
            )
            # Manual pause is owned by the operator. Settlement has no authority to clear it.
            conn.execute(
                """UPDATE risk_state SET peak_nav=?,last_drawdown=?,
                   paused=max(paused,?),updated_at=? WHERE id=1""",
                (result["peak"], result["drawdown"], result["paused"], now_iso()),
            )
            result["paused"] = conn.execute("SELECT paused FROM risk_state WHERE id=1").fetchone()[0]
            settlement.finish(
                conn, day, now_iso(), revised=result["revised"] and not result.get("minute_review"),
                incomplete_path=result.get("review_required", False),
                resolution="valuation" if valuation else "settled",
            )
        elif result.get("revised"):
            settlement.remember(conn, {day: settlement.REVISION}, "review", now_iso())
        elif phase in ("auction", "open", "followup") and not result.get("blocked"):
            settlement.retry_succeeded(conn, day, phase, now_iso())
        if D(str(result.get("worst", "0"))) >= risk.DRAWDOWN_LIMIT:
            conn.execute(
                """UPDATE risk_state SET breaker_active=1,breaker_day=?,breaker_phase=?,
                   breaker_reason=?,breaker_peak=?,breaker_nav=?,breaker_worst=?,updated_at=?
                   WHERE id=1 AND breaker_active=0""",
                (day, phase, risk.BREAKER, result["peak"], result["nav"], result["worst"], now_iso()),
            )
        conn.execute(
            "INSERT OR REPLACE INTO data_snapshots(snapshot_key,fetched_at,source,payload_json) VALUES(?,?,?,?)",
            (
                f"paper:{day}:{phase}",
                result["asof"],
                live.SOURCE,
                json.dumps({"prices": result["prices"]}),
            ),
        )
        if phase == "auction" and existing:
            conn.execute(
                "UPDATE paper_windows SET payload=?, created_at=? WHERE day=? AND phase=?",
                (json.dumps(result, allow_nan=False), now_iso(), day, phase),
            )
        else:
            conn.execute(
                "INSERT INTO paper_windows VALUES(?,?,?,?)",
                (day, phase, json.dumps(result, allow_nan=False), now_iso()),
            )
        settlement.verify_window(conn, day, phase)
        deadlines.check()
        if not reconcile:
            _guard(day, phase)
    return dict(
        status="ok",
        mode="paper",
        phase=phase,
        orders=result["orders"],
        fills=len(result["fills"]),
        blocked=result.get("blocked", []),
    )


def _run(store, day, phase, do_notify=True, reconcile=False):
    started = monotonic()
    run_id = uuid4().hex[:12]
    audit_fields = {"reconcile": True} if reconcile else {}
    context = {"run_id": run_id}
    samples = None
    guard_checked = False
    audit.log("phase_start", day=day, phase=phase, run_id=run_id, status="start", **audit_fields)
    audit.text("phase_start", day=day, phase=phase, run_id=run_id, status="start")
    try:
        store.initialize()
        now = now_cn() if reconcile else _guard(day, phase)
        guard_checked = True
        audit.store_event(
            store, day, "phase_start", phase=phase, run_id=run_id, status="start", **audit_fields
        )
        budget = (deadlines.window(phase, now, started, None if reconcile else TIMES[phase][1])
                  if diagnostics.enabled("WINDOW_BUDGET") else nullcontext(nullcontext()))
        capture = (quote_evidence.capture(store.runtime, day, phase, run_id)
                   if diagnostics.enabled("EXECUTION_AUDIT") else nullcontext())
        with budget as network, capture as samples:
            with network:
                with store.connect() as conn:
                    existing = _record(conn, day, phase)
                    duplicate = bool(existing and (phase != "auction" or _auction_complete(conn, day)))
                    if duplicate:
                        start = _record(conn, day, "preopen")
                    else:
                        valuation = _available(conn, day, phase, reconcile=reconcile)
                if duplicate:
                    if phase in ("preopen", "auction"):
                        _recheck(store, day, phase, start, existing.get("prints", {}), context)
                    details = dict(phase=phase, run_id=run_id, status="duplicate",
                                   elapsed_ms=audit.elapsed(started), **audit_fields)
                    audit.record(store, day, "duplicate", **details)
                    audit.text("phase_duplicate", day=day, **details)
                    return dict(status="duplicate", orders=[], phase=phase, run_id=run_id)
                result = (
                    _start(store, day, context)
                    if phase == "preopen"
                    else _advance(store, day, phase, now, context, valuation_only=valuation)
                )
                if diagnostics.enabled("EXECUTION_AUDIT"):
                    result["attempt"] = dict(run_id=run_id, phase=phase, at=now.isoformat(),
                                             parent=result["_parent"], remaining=feeds.remaining(),
                                             sources=quote_evidence.statistics(samples or []))
            out = _commit(store, day, phase, result, reconcile=reconcile)
            if out["status"] == "fail_closed":
                raise ValueError(out["error"])
    except Exception as exc:
        message = exception_text(exc, 240)
        if not guard_checked and (
            "不在纸面观察窗口" in message or "仅允许当前沪深交易日" in message
        ):
            audit.log("phase_skipped", day=day, phase=phase, run_id=run_id, reason=message)
            audit.text("phase_skipped", day=day, phase=phase, run_id=run_id, reason=message)
            return {"status": "fail_closed", "phase": phase, "run_id": run_id, "error": message, "orders": [], "skipped": True}
        details = dict(
            phase=phase,
            status="fail_closed",
            reason=message,
            error_type=type(exc).__name__,
            locked=_lock_error(exc),
            run_id=run_id,
            elapsed_ms=audit.elapsed(started),
            **audit_fields,
        )
        if samples:
            details["sources_health"] = quote_evidence.statistics(samples)
        for key, value in context.items():
            if value is not None:
                details[key] = value
        audit.record(store, day, "paper_fail_closed", **details)
        if guard_checked:
            try:
                with store.tx() as conn:
                    missing = settlement.unsettled(conn, day, include_today=phase != "preopen")
                    settlement.remember(conn, missing, phase, now_iso())
            except Exception as failure:
                audit.log("reconcile_check_failed", day=day, phase=phase, reason=exception_text(failure))
        audit.text(
            "phase_failed",
            day=day,
            phase=phase,
            status="fail_closed",
            run_id=run_id,
            elapsed_ms=details["elapsed_ms"],
            reason=message,
        )
        _failure_alert(store, day, phase, message, run_id, started, notify=do_notify,
                       missing_preopen=isinstance(exc, MissingPreopen))
        return {"status": "fail_closed", "phase": phase, "run_id": run_id, "error": message, "orders": []}
    if out["status"] == "ok":
        if phase == "preopen" and result["plan"].get("checkpoint_version"):
            try:
                live.refresh_cache(store.runtime)
            except Exception as exc:
                audit.log("signal_cache_refresh_failed", day=day, run_id=run_id, reason=exception_text(exc))
        try:
            audit.settlement(store, day, phase, result, started, run_id, reconcile=reconcile)
        except Exception as exc:
            audit.log(
                "audit_failure",
                day=day,
                phase=phase,
                run_id=run_id,
                reason=exception_text(exc, 240),
            )
    elif out["status"] == "duplicate":
        details = dict(
            phase=phase,
            run_id=run_id,
            status="duplicate",
            elapsed_ms=audit.elapsed(started),
            **audit_fields,
        )
        audit.record(store, day, "duplicate", **details)
        audit.text("phase_duplicate", day=day, **details)
    return dict(out, phase=phase, run_id=run_id)


def preopen(store, day, do_notify=True):
    return _run(store, day, "preopen", do_notify=do_notify)


def open_orders(store, day, do_notify=True):
    return _run(store, day, "open", do_notify=do_notify)


def followup(store, day, do_notify=True):
    return _run(store, day, "followup", do_notify=do_notify)


def close(store, day, do_notify=True):
    return _run(store, day, "close", do_notify=do_notify)


def reconcile(day, runtime=None, do_notify=True):
    """Post-close valuation only. Invalid requests must not write even a failure obligation."""
    now = now_cn()
    try:
        target = date.fromisoformat(day)
        valid = target.isoformat() == day and trading_day(target) and (
            target < now.date() or (target == now.date() and now.strftime("%H%M") >= TIMES["close"][0])
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        return {"status": "fail_closed", "orders": [], "error": "补账日期无效或尚未收盘"}
    return _run(Store(runtime), day, "close", do_notify=do_notify, reconcile=True)


def acknowledge_revision(store, day, evidence):
    """Accept a specifically reviewed close without changing sample credit or the risk lock."""
    required = ("reviewer", "reason", "close_sha256")
    if evidence.get("day") != day or not all(
        isinstance(evidence.get(k), str) and evidence[k].strip() for k in required
    ):
        raise ValueError("缺少复核日期、复核人、依据或收盘证据摘要")
    with store.tx() as conn:
        row = conn.execute(
            """SELECT payload,resolved_at FROM paper_obligations JOIN paper_windows USING(day)
               WHERE day=? AND paper_windows.phase='close' AND paper_obligations.phase='review'""",
            (day,),
        ).fetchone()
        if not row or hashlib.sha256(row["payload"].encode()).hexdigest() != evidence["close_sha256"]:
            raise ValueError("无待复核收盘记录或证据摘要不符")
        if row["resolved_at"]:
            return {"status": "duplicate"}
        resolution = json.dumps({key: evidence[key] for key in required}, ensure_ascii=False)
        settlement.finish(conn, day, now_iso(), resolution=resolution)
    return {"status": "ok"}


JOBS = {"preopen": preopen, "open": open_orders, "followup": followup, "close": close}


def run(job, day=None, runtime=None, do_notify=True):
    now = now_cn()
    if day is None and not trading_day(now.date()):
        today = now.date().isoformat()
        try:
            store = Store(runtime)
            store.initialize()
            audit.record(store, today, "holiday", job=job, status="holiday")
        except Exception as exc:
            audit.log(
                "holiday",
                day=today,
                job=job,
                status="holiday",
                reason=exception_text(exc),
            )
        audit.text("holiday", day=today, job=job, status="holiday")
        return {"status": "holiday"}
    day = day or now.date().isoformat()
    if job == "preopen" and "0925" <= now.strftime("%H%M") < "0930":
        return _run(Store(runtime), day, "auction", do_notify=do_notify)
    return JOBS[job](Store(runtime), day, do_notify)


def _task_summary(result):
    fields = {}
    if result.get("skipped"):
        fields["skipped"] = True
    if result.get("error"):
        fields["reason"] = result["error"]
    if isinstance(result.get("orders"), list):
        fields["orders"] = len(result["orders"])
    if "fills" in result:
        fields["fills"] = result["fills"]
    if result.get("blocked"):
        fields["blocked"] = result["blocked"]
    return fields


def main(argv=None):
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--job", choices=PHASES)
    action.add_argument("--ack-revision", action="store_true", help="确认已复核的分钟修订")
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--date")
    parser.add_argument("--runtime")
    parser.add_argument("--no-notify", action="store_true")
    action.add_argument("--reconcile", action="store_true", help="仅按已确认成交补做收盘估值")
    args = parser.parse_args(argv)
    if (args.reconcile or args.ack_revision) and not args.date:
        parser.error("--date YYYY-MM-DD is required")
    if args.ack_revision and not args.evidence:
        parser.error("--ack-revision requires --evidence JSON")
    job = "reconcile" if args.reconcile else ("ack-revision" if args.ack_revision else args.job)
    audit.setup("scheduler")
    started = monotonic()
    day = args.date or now_cn().date().isoformat()
    audit.log("task_start", job=job, date=args.date)
    backup_run_id = None
    try:
        if args.ack_revision:
            result = acknowledge_revision(Store(args.runtime), args.date, json.loads(args.evidence.read_text()))
        elif args.reconcile:
            result = reconcile(args.date, args.runtime, do_notify=not args.no_notify)
        else:
            result = run(args.job, args.date, args.runtime, do_notify=not args.no_notify)
        try:
            task_job = (
                result.get("phase")
                if job != "reconcile" and result.get("phase") in PHASES + ("auction",)
                else job
            )
            audit.task_end(
                Store(args.runtime), day, task_job, result.get("status", "ok"), started,
                run_id=result.get("run_id"), **_task_summary(result),
            )
        except Exception:
            pass
        if (job in ("close", "reconcile") and result["status"] in ("ok", "duplicate")
                and os.getenv("ETF_DBP_DAILY_BACKUP") == "1"):
            from .backup import daily_backup

            job = "daily_backup"
            backup_started = monotonic()
            backup_run_id = uuid4().hex[:12]
            store = Store(args.runtime)
            day = args.date or now_cn().date().isoformat()
            try:
                daily_backup(store, day)
            except Exception as exc:
                audit.task_end(
                    store, day, job, "error", backup_started,
                    run_id=backup_run_id, reason=exception_text(exc, 300),
                )
                raise
            audit.store_event(store, day, "daily_backup_ok", job=job, run_id=backup_run_id)
            audit.task_end(store, day, job, "ok", backup_started, run_id=backup_run_id)
    except Exception as exc:
        reason = exception_text(exc, 300)
        audit.log("task_failure", job=job, date=args.date, reason=reason)
        audit.text("task_failure", job=job, date=args.date, reason=reason)
        day = args.date or now_cn().date().isoformat()
        failure_run_id = backup_run_id or uuid4().hex[:12]
        try:
            store = Store(args.runtime)
            store.initialize()
            audit.store_event(
                store,
                day,
                "task_failure",
                job=job,
                run_id=failure_run_id,
                reason=reason,
            )
            if not backup_run_id:
                audit.task_end(store, day, job, "error", started, run_id=failure_run_id, reason=reason)
            _failure_alert(
                store, day, job, reason, failure_run_id, monotonic(),
                notify=not args.no_notify,
            )
        except Exception:
            pass
        print(json.dumps({"status": "error", "error": reason}, ensure_ascii=False))
        raise SystemExit(1)
    print(json.dumps({k: v for k, v in result.items() if k != "orders"}, ensure_ascii=False))
    if result["status"] == "fail_closed" and not result.get("skipped"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
