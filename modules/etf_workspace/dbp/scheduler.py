"""DBP paper runner. One atomic settlement per window. Never sends actionable orders."""

from __future__ import annotations

import argparse
import os
import sqlite3
from time import monotonic
from uuid import uuid4
from tools.service_logging import exception_text
import json
from datetime import date
from decimal import Decimal as D

from tools.trading_calendar import previous_session, trading_day
from math import isfinite
from . import account, audit, data, paper, risk
from .store import Store, now_cn, now_iso
from tools import feishu_notify
from .strategy import live, execution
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


def _guard(day, phase):
    now = now_cn()
    if day != now.date().isoformat() or not trading_day(now.date()):
        raise ValueError("仅允许当前沪深交易日")
    low, high = TIMES[phase]
    if not low <= now.strftime("%H%M") <= high:
        raise ValueError("不在纸面观察窗口")
    return now


def _record(conn, day, phase):
    row = conn.execute(
        "SELECT payload FROM paper_windows WHERE day=? AND phase=?", (day, phase)
    ).fetchone()
    return json.loads(row[0]) if row else None


def _exposure_reason(conn, day):
    """Return a reconciliation reason only when a day carries real exposure."""
    if conn.execute("SELECT 1 FROM paper_sessions WHERE day=?", (day,)).fetchone():
        return None
    if conn.execute(
        "SELECT 1 FROM paper_fills WHERE trade_date=? LIMIT 1", (day,)
    ).fetchone():
        return "存在未结算成交"
    preopen = conn.execute(
        "SELECT payload FROM paper_windows WHERE day=? AND phase='preopen'", (day,)
    ).fetchone()
    if preopen:
        try:
            opening = json.loads(preopen[0]).get("plan", {}).get("opening", {})
        except (ValueError, TypeError):
            opening = {}
        if opening:
            return "存在未结算开盘持仓"
    risk = conn.execute("SELECT * FROM risk_state WHERE id=1").fetchone()
    if risk and risk["breaker_day"] == day:
        return "当日触发熔断但未收盘"
    snapshot = conn.execute(
        """SELECT holdings_json FROM account_snapshots
           WHERE account_kind='paper' AND snapshot_date<? ORDER BY snapshot_date DESC LIMIT 1""",
        (day,),
    ).fetchone()
    if snapshot:
        try:
            holdings = json.loads(snapshot[0])
        except (ValueError, TypeError):
            holdings = {}
        if holdings:
            return "账户仍有持仓且当日未结算"
    return None


def _available(conn, day, phase):
    risk = conn.execute("SELECT * FROM risk_state WHERE id=1").fetchone()
    paused = int(risk["paused"] or 0) if risk else 0
    breaker = int(risk["breaker_active"] or 0) if risk else 0
    pending = int(risk["pending_reconcile"] or 0) if risk else 0
    if phase == "preopen":
        if paused:
            raise ValueError("已暂停")
        if breaker:
            raise ValueError("回撤熔断未解除，禁止新增计划")
        if pending:
            pending_day = risk["pending_reconcile_day"] if risk else None
            reason = risk["pending_reconcile_reason"] if risk else None
            suffix = f" {pending_day}" if pending_day else ""
            if reason:
                suffix += f" ({reason})"
            raise ValueError(f"存在未结算交易日{suffix}，需补账")
        unclosed = conn.execute(
            """SELECT plan_date FROM daily_plans
               WHERE plan_date<? AND status IN ('paper','cancelled')
               ORDER BY plan_date DESC""",
            (day,),
        ).fetchall()
        for row in unclosed:
            reason = _exposure_reason(conn, row["plan_date"])
            if reason:
                raise ValueError(f"存在未结算交易日 {row['plan_date']}：{reason}，需补账")
    elif phase == "close":
        row = conn.execute(
            "SELECT status,strategy_version FROM daily_plans WHERE plan_date=?", (day,)
        ).fetchone()
        if not row or row["strategy_version"] != live.VERSION or row["status"] not in ("paper", "cancelled"):
            raise ValueError("当日纸面计划无效")
        if not _record(conn, day, "followup"):
            raise ValueError("上一窗口未正常完成")
    else:
        if paused and not breaker:
            raise ValueError("已暂停")
        row = conn.execute(
            "SELECT status,strategy_version FROM daily_plans WHERE plan_date=?", (day,)
        ).fetchone()
        if not row or tuple(row) != ("paper", live.VERSION):
            raise ValueError("当日纸面计划无效")
        if not _record(conn, day, "preopen" if phase == "auction" else PHASES[PHASES.index(phase) - 1]):
            raise ValueError("上一窗口未正常完成")


def _auction_complete(conn, day):
    start = _record(conn, day, "preopen")
    existing = _record(conn, day, "auction")
    if not start or not existing:
        return False
    symbols = set(start["plan"]["opening"]) | {o["symbol"] for o in start.get("orders", [])}
    return symbols <= set(existing.get("prints", {}))


def _lock_error(exc):
    return isinstance(exc, sqlite3.Error) and any(
        marker in str(exc).lower() for marker in ("locked", "busy")
    )




FAILURE_ALERT_SWITCH = "ETF_DBP_FAILURE_ALERTS"


def _failure_alert(store, day, phase, message, run_id, started, notify=True):
    """Send one redacted Feishu failure alert per trading day; never break the job."""
    if not notify or os.getenv(FAILURE_ALERT_SWITCH, "0") != "1":
        return
    if "不在纸面观察窗口" in message or "仅允许当前沪深交易日" in message:
        return
    slot = "failure"
    try:
        now = now_iso()
        with store.tx() as conn:
            row = conn.execute(
                "SELECT state,attempts FROM paper_alerts WHERE day=? AND slot=?", (day, slot)
            ).fetchone()
            if row and (row["state"] == "accepted" or row["attempts"] >= 3):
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
    view = live.market(day, runtime=store.runtime)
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
            "SELECT diagnostics_json FROM daily_plans WHERE plan_date<? AND status='closed' AND strategy_version=? ORDER BY plan_date DESC LIMIT 1",
            (day, live.VERSION),
        ).fetchone()
    previous = json.loads(row[0]) if row else {}
    if pf["positions"] and previous.get("index") != view["index"] - 1:
        raise ValueError("纸面持仓存在未核验的交易日，需补账")
    plan = paper.prepare(view, previous, pf)
    risk_state = store.get_risk()
    peak = max(D(60000), D(str(risk_state.get("peak_nav") or 60000)))
    drawdown = max(D(str(pf["drawdown"])), risk.drawdown(peak, D(str(pf["exact_nav"]))))
    ok, reasons = risk.check_plan(plan["weights"], risk_state, True, drawdown)
    if not ok:
        raise ValueError(",".join(reasons))
    orders = execution.auction(plan)
    return dict(
        plan=plan, orders=orders, prices=view["prices"], asof=view["asof"] + "T15:00:00+08:00",
        fills=[], day_start_peak=str(peak),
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


def _advance(store, day, phase, now, context=None):
    with store.connect() as conn:
        preopen_record = _record(conn, day, "preopen")
        plan = preopen_record["plan"]
        opening = _record(conn, day, "auction") or {}
        previous = _record(
            conn, day, "preopen" if phase == "auction" else PHASES[PHASES.index(phase) - 1]
        )
        existing_auction = _record(conn, day, "auction") or {}
        old = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM paper_fills WHERE trade_date=? ORDER BY trade_time,id", (day,)
            )
        ]
        prior_paths = []
        if phase in PHASES:
            for earlier in PHASES[: PHASES.index(phase)]:
                record = _record(conn, day, earlier)
                if record and record.get("path"):
                    prior_paths.append({stamp: nav for stamp, nav in record["path"]})
        risk_row = store.get_risk()
        day_start_peak = preopen_record.get("day_start_peak") or risk_row.get("peak_nav") or 60000
        high = max(D(60000), D(str(day_start_peak)))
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
    meta = _plan_meta(plan)
    if phase == "auction":
        symbols = sorted(set(plan["opening"]) | {o["symbol"] for o in previous["orders"]})
        prior_prints = existing_auction.get("prints", {})
        missing = [s for s in symbols if s not in prior_prints]
        prints = dict(prior_prints)
        if missing:
            prints.update(data.opening_prints(day, missing))
        return dict(
            prints=prints, orders=[], fills=[], asof=now.isoformat(), prices={}, plan=meta,
            attempts=int(existing_auction.get("attempts", 0)) + 1,
        )
    symbols = set(plan["opening"]) | set(plan["wanted"])
    cutoff = {"open": "0932", "followup": "1032", "close": "1500"}[phase]
    tapes = data.minute_tapes(day, symbols, cutoff)
    positions = plan["opening"].copy()
    cash, _ = paper.apply(positions, D(plan["opening_cash"]), old)
    result = dict(
        orders=[],
        asof=day + "T" + cutoff[:2] + ":" + cutoff[2:] + ":00+08:00",
        plan=meta,
    )
    if phase == "open":
        prints = opening.get("prints", {})
        receipts = [f for o in previous["orders"] if (f := execution.cross(o, prints.get(o["symbol"])))]
        result["unverified"] = len(
            (set(plan["opening"]) | {o["symbol"] for o in previous["orders"]}) - prints.keys()
        )
    elif previous.get("blocked"):
        receipts = []
        result["blocked"] = previous["blocked"]
    else:
        attempts, receipts = execution.simulated_window(
            day, plan, tapes, positions, cash, old, second=phase == "close"
        )
        result["orders"] = attempts
    cash, _ = paper.apply(positions, cash, receipts)
    prices = {s: rows[cutoff][0] for s, rows in tapes.items()}
    result.update(fills=receipts, prices=prices)
    for symbol, observation in opening.get("prints", {}).items():
        tapes[symbol]["0925"] = observation
    trace_previous = previous if phase != "open" else None
    path, peak, dd = paper.trace(plan, tapes, old + receipts, high, previous=trace_previous)
    if phase != "close":
        value = cash + D(plan["receivable"]) + sum(n * D(str(prices[s])) for s, n in positions.items())
        current_dd = max(dd, risk.drawdown(peak, value))
        ok, reasons = risk.check_plan(plan["weights"], store.get_risk(), True, current_dd)
        result.update(path=path, peak=str(peak), worst=str(dd), nav=str(value), drawdown=str(current_dd))
        if not ok:
            result["blocked"] = reasons
        return result
    prices = data.closing(day)
    if any(abs(prices[s] - rows["1500"][0]) > 0.00101 for s, rows in tapes.items()):
        raise ValueError("收盘和分钟价格不一致")
    nav = cash + D(plan["receivable"]) + sum(n * D(str(prices[s])) for s, n in positions.items())
    peak = max(high, peak, nav)
    dd = max(dd, risk.drawdown(peak, nav))
    final_dd = risk.drawdown(peak, nav)
    revised = False
    current_path = {stamp: value for stamp, value in path}
    for old_path in prior_paths:
        if any(
            stamp in old_path and abs(value - old_path[stamp]) > 0.01
            for stamp, value in current_path.items()
        ):
            revised = True
            break
    if dd >= risk.DRAWDOWN_LIMIT:
        result["blocked"] = list(dict.fromkeys([*(result.get("blocked") or []), risk.BREAKER]))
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
        revised=revised,
    )
    return result


def _commit(store, day, phase, result, reconcile=False):
    with store.tx() as conn:
        if not reconcile:
            try:
                _guard(day, phase)
            except ValueError as exc:
                raise RuntimeError("纸面窗口已超时，未提交结算") from exc
        _available(conn, day, phase)
        existing = _record(conn, day, phase)
        if existing and (phase != "auction" or _auction_complete(conn, day)):
            return {"status": "duplicate", "orders": []}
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
            complete = not _record(conn, day, "open").get("unverified") and not result.get("revised")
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
            conn.execute("UPDATE daily_plans SET status='closed' WHERE plan_date=?", (day,))
            result["paused"] = int(D(str(result["worst"])) >= risk.DRAWDOWN_LIMIT)
            current = conn.execute(
                "SELECT peak_nav,breaker_active,breaker_day,breaker_phase,breaker_reason,breaker_peak,breaker_nav,breaker_worst FROM risk_state WHERE id=1"
            ).fetchone()
            peak_new = max(D(str(current["peak_nav"] or 60000)), D(str(result["peak"])))
            breaker = int(current["breaker_active"] or 0) or result["paused"]
            breaker_day = current["breaker_day"] or (day if result["paused"] else None)
            breaker_phase = current["breaker_phase"] or ("close" if result["paused"] else None)
            breaker_reason = current["breaker_reason"] or (risk.BREAKER if result["paused"] else None)
            breaker_peak = current["breaker_peak"] or (str(peak_new) if result["paused"] else None)
            breaker_nav = current["breaker_nav"] or (result["nav"] if result["paused"] else None)
            breaker_worst = current["breaker_worst"] or (str(result["worst"]) if result["paused"] else None)
            conn.execute(
                """UPDATE risk_state SET peak_nav=?,last_drawdown=?,paused=?,breaker_active=?,
                   pending_reconcile=0,pending_reconcile_day=NULL,pending_reconcile_reason=NULL,
                   pending_reconcile_window=NULL,breaker_day=?,breaker_phase=?,breaker_reason=?,
                   breaker_peak=?,breaker_nav=?,breaker_worst=?,updated_at=? WHERE id=1""",
                (
                    str(peak_new), str(result["drawdown"]), result["paused"], breaker,
                    breaker_day, breaker_phase, breaker_reason,
                    breaker_peak, breaker_nav, breaker_worst, now_iso(),
                ),
            )
        elif risk.BREAKER in (result.get("blocked") or []):
            current = conn.execute("SELECT peak_nav FROM risk_state WHERE id=1").fetchone()
            peak_new = max(D(str(current["peak_nav"] or 60000)), D(str(result.get("peak") or 0)))
            conn.execute(
                """UPDATE risk_state SET breaker_active=1,
                   breaker_day=COALESCE(breaker_day,?),breaker_phase=COALESCE(breaker_phase,?),
                   breaker_reason=COALESCE(breaker_reason,?),breaker_peak=COALESCE(breaker_peak,?),
                   breaker_nav=COALESCE(breaker_nav,?),breaker_worst=COALESCE(breaker_worst,?),
                   peak_nav=?,updated_at=? WHERE id=1""",
                (
                    day, phase, risk.BREAKER, str(peak_new), result.get("nav"),
                    str(result.get("worst") or "0"), str(peak_new), now_iso(),
                ),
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
    context = {}
    guard_checked = False
    audit.log("phase_start", day=day, phase=phase, run_id=run_id, status="start")
    audit.text("phase_start", day=day, phase=phase, run_id=run_id, status="start")
    try:
        store.initialize()
        if reconcile:
            today = now_cn().date().isoformat()
            if not trading_day(date.fromisoformat(day)) or day > today:
                raise ValueError("补账日期无效")
            now = now_cn()
            guard_checked = True
        else:
            now = _guard(day, phase)
            guard_checked = True
        audit.store_event(
            store, day, "phase_start", phase=phase, run_id=run_id, status="start"
        )
        with store.connect() as conn:
            existing = _record(conn, day, phase)
            if existing and (phase != "auction" or _auction_complete(conn, day)):
                details = dict(
                    phase=phase,
                    run_id=run_id,
                    status="duplicate",
                    elapsed_ms=audit.elapsed(started),
                )
                audit.record(store, day, "duplicate", **details)
                audit.text("phase_duplicate", day=day, **details)
                return {"status": "duplicate", "orders": []}
            _available(conn, day, phase)
        result = (
            _start(store, day, context)
            if phase == "preopen"
            else _advance(store, day, phase, now, context)
        )
        out = _commit(store, day, phase, result, reconcile=reconcile)
    except Exception as exc:
        message = exception_text(exc, 240)
        if not guard_checked and (
            "不在纸面观察窗口" in message or "仅允许当前沪深交易日" in message
        ):
            audit.log("phase_skipped", day=day, phase=phase, run_id=run_id, reason=message)
            audit.text("phase_skipped", day=day, phase=phase, run_id=run_id, reason=message)
            return {"status": "fail_closed", "error": message, "orders": [], "skipped": True}
        details = dict(
            phase=phase,
            status="fail_closed",
            reason=message,
            error_type=type(exc).__name__,
            locked=_lock_error(exc),
            run_id=run_id,
            elapsed_ms=audit.elapsed(started),
        )
        for key, value in context.items():
            if value is not None:
                details[key] = value
        audit.record(store, day, "paper_fail_closed", **details)
        if phase != "preopen":
            try:
                with store.tx() as conn:
                    reason = _exposure_reason(conn, day)
                    if reason:
                        conn.execute(
                            """UPDATE risk_state SET pending_reconcile=1,
                               pending_reconcile_day=?,pending_reconcile_reason=?,
                               pending_reconcile_window=?,updated_at=? WHERE id=1""",
                            (day, reason, phase, now_iso()),
                        )
            except Exception:
                pass
        audit.text(
            "phase_failed",
            day=day,
            phase=phase,
            status="fail_closed",
            run_id=run_id,
            elapsed_ms=details["elapsed_ms"],
            reason=message,
        )
        _failure_alert(store, day, phase, message, run_id, started, notify=do_notify)
        return {"status": "fail_closed", "error": message, "orders": []}
    if out["status"] == "ok":
        try:
            audit.settlement(store, day, phase, result, started, run_id)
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
        )
        audit.record(store, day, "duplicate", **details)
        audit.text("phase_duplicate", day=day, **details)
    return out


def preopen(store, day, do_notify=True):
    return _run(store, day, "preopen", do_notify=do_notify)


def open_orders(store, day, do_notify=True):
    return _run(store, day, "open", do_notify=do_notify)


def followup(store, day, do_notify=True):
    return _run(store, day, "followup", do_notify=do_notify)


def close(store, day, do_notify=True):
    return _run(store, day, "close", do_notify=do_notify)


def reconcile(day, runtime=None, do_notify=True):
    """Idempotent post-close reconciliation using stored window evidence only."""
    return _run(Store(runtime), day, "close", do_notify=do_notify, reconcile=True)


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


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", choices=PHASES)
    parser.add_argument("--date")
    parser.add_argument("--runtime")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--reconcile", action="store_true", help="幂等补账并结算历史未完成交易日")
    args = parser.parse_args(argv)
    if args.reconcile:
        if not args.date:
            parser.error("--reconcile requires --date YYYY-MM-DD")
    elif not args.job:
        parser.error("--job or --reconcile is required")
    job = "reconcile" if args.reconcile else args.job
    audit.setup("scheduler")
    audit.log("task_start", job=job, date=args.date)
    try:
        if args.reconcile:
            result = reconcile(args.date, args.runtime, do_notify=not args.no_notify)
        else:
            result = run(args.job, args.date, args.runtime, do_notify=not args.no_notify)
    except Exception as exc:
        reason = exception_text(exc, 300)
        audit.log("task_failure", job=job, date=args.date, reason=reason)
        audit.text("task_failure", job=job, date=args.date, reason=reason)
        day = args.date or now_cn().date().isoformat()
        try:
            store = Store(args.runtime)
            store.initialize()
            audit.store_event(
                store,
                day,
                "task_failure",
                job=job,
                reason=reason,
            )
            _failure_alert(
                store, day, job, reason, uuid4().hex[:12], monotonic(),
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
