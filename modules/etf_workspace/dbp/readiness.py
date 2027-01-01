"""Read-only DBP progress from one consistent SQLite snapshot, in exchange time."""

import json
from datetime import date

from tools.trading_calendar import previous_session, trading_day
from . import data, diagnostics, settlement
from .scheduler import TIMES
from .strategy import live


# First scheduled attempts. Retries remain possible until the scheduler's own deadline.
START = {"preopen": "0845", "auction": "0926", "open": "0933", "followup": "1033", "close": "1510"}


def _events(conn, day, phases):
    prefetch = error = None
    backup_seen = False
    for kind, raw, created in conn.execute(
        """SELECT event_type,detail_json,created_at FROM events WHERE plan_date=? AND event_type IN
           ('prefetch_failure','prefetch_ok','task_failure','paper_fail_closed','daily_backup_ok')
           ORDER BY id DESC""",
        (day,),
    ):
        details = dict(json.loads(raw or "{}"), at=created)
        if kind == "daily_backup_ok" or details.get("job") == "daily_backup":
            if not backup_seen and kind == "task_failure":
                error = details
            backup_seen = True
            continue
        if kind.startswith("prefetch_"):
            if prefetch is not None:
                continue
            prefetch = dict(details, status=kind)
            if kind == "prefetch_ok" or "preopen" in phases:
                continue
        phase = details.get("phase", details.get("job"))
        if error is None and phase not in phases and "close" not in phases:
            error = details
    return prefetch, error


def readiness(conn, day, now):
    calendar_day = date.fromisoformat(day)
    today = now.date()
    clock = "2359" if calendar_day < today else now.strftime("%H%M") if calendar_day == today else "0000"
    risk = dict(conn.execute("SELECT * FROM risk_state WHERE id=1").fetchone())
    manual = bool(risk.get("manual_paused", risk["paused"]))
    breaker = bool(risk["breaker_active"])
    pending = bool(risk["pending_reconcile"])
    reasons = [key for key, active in (
        ("manual_paused", manual), ("drawdown_breaker_active", breaker), ("pending_reconcile", pending)
    ) if active]
    plan = conn.execute(
        "SELECT status,strategy_version FROM daily_plans WHERE plan_date=?", (day,)
    ).fetchone()
    status = plan["status"] if plan else None
    windows = {r["phase"]: dict(r) for r in conn.execute(
        "SELECT day,phase,created_at FROM paper_windows WHERE day=? ORDER BY created_at", (day,)
    )}
    prefetch, error = _events(conn, day, windows)
    total, complete = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(complete),0) FROM paper_sessions WHERE day<=?", (day,)
    ).fetchone()
    latest = next((windows[p] for p in reversed(START) if p in windows), None)
    coverage = None
    if latest:
        row = conn.execute(
            "SELECT snapshot_key,fetched_at FROM data_snapshots WHERE snapshot_key=?",
            (f"paper:{day}:{latest['phase']}",)
        ).fetchone()
        if row:
            coverage = dict(row)
    try:
        session = trading_day(calendar_day)
        historical = settlement.unsettled(conn, min(today, calendar_day).isoformat(),
                                          include_today=clock > TIMES["close"][1] and session)
    except ValueError as exc:
        session = None
        historical = {}
        reasons.append("verification_failed")
        error = {"reason": str(exc)}
    if historical:
        reasons.append("historical_unsettled")
    if error:
        reasons.append("unresolved_failure")

    review = None
    required = next((p for p in reversed(START) if START[p] <= clock), "prefetch") if session else None
    if not session:
        stage = "holiday" if session is False else "unverified"
    elif "close" in windows:
        stage = "settled"
        required = "close"
        session_row = conn.execute("SELECT complete FROM paper_sessions WHERE day=?", (day,)).fetchone()
        if not session_row or not session_row[0]:
            close = settlement.window(conn, day, "close")
            if (session_row and close.get("revised") and not close.get("valuation_only")
                    and not close.get("excluded") and not close.get("review_required")):
                if close.get("minute_review"):
                    review = "automatic"
                elif conn.execute(
                    "SELECT 1 FROM paper_obligations WHERE day=? AND phase='review' AND resolved_at IS NOT NULL",
                    (day,),
                ).fetchone():
                    review = "manual"
            if not review:
                reasons.append("incomplete_session")
    elif status == "cancelled":
        stage = "cancelled"
        reasons.append("plan_cancelled")
    elif not latest and clock < START["preopen"]:
        stage = "waiting"
        if clock >= "0815" and (not prefetch or prefetch["status"] != "prefetch_ok"):
            reasons.append("awaiting_prefetch")
    else:
        overdue = [p for p in START if clock > TIMES[p][1] and p not in windows]
        if overdue:
            stage = "overdue"
            reasons.extend(f"missing_{phase}" for phase in overdue)
        elif required not in windows:
            stage = "waiting"
            reasons.append("awaiting_" + required)
        else:
            stage = "running"
    if session and (latest or clock >= START["preopen"]):
        if not coverage:
            reasons.append("no_data_coverage")
        elif latest["phase"] == "preopen":
            if coverage["fetched_at"][:10] != previous_session(calendar_day).isoformat():
                reasons.append("stale_data")
        elif coverage["fetched_at"][:10] != day:
            reasons.append("stale_data")
        if stage != "settled" and not plan:
            reasons.append("no_plan")
        if status == "paper" and plan["strategy_version"] != live.VERSION:
            reasons.append("strategy_version_mismatch")
        if "auction" in windows and "open" not in windows and "preopen" in windows:
            start = settlement.window(conn, day, "preopen")
            wanted = data.auction_symbols(start, required_only=True)
            if not wanted <= settlement.window(conn, day, "auction").get("prints", {}).keys():
                reasons.append("incomplete_auction")
        if "open" in windows and settlement.window(conn, day, "open").get("unverified"):
            reasons.append("incomplete_auction")
    execution = diagnostics.summary(conn, day)
    if execution["conflict"]:
        reasons.append("execution_conflict")
    ready = not reasons and (stage in ("running", "settled") or bool(prefetch and session))
    return dict(
        day=day, service_alive=True, business_ready=ready, ready=ready, stage=stage,
        expected_window=required, reasons=reasons, current_plan_status=status, minute_review=review,
        latest_window=latest, phases=list(windows), prefetch=prefetch, error=error,
        unclosed_plans=list(historical), historical_unsettled=list(historical),
        unsettled_reasons=historical, manual_paused=manual, breaker_active=breaker,
        pending_reconcile=pending, complete_sessions=int(complete), total_sessions=int(total),
        data_coverage=coverage, risk=risk, execution=execution,
    )
