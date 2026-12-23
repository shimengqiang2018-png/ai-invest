"""Structured DBP execution records. Daily logs are a short-lived copy of the SQLite evidence."""

import json
import logging
import socket
from time import monotonic

from tools import service_logging
from .store import now_iso
from .strategy.live import VERSION

logger = logging.getLogger("ai_invest.dbp")
HOST = socket.gethostname()


def setup(component):
    service_logging.setup("dbp")
    log("start", component=component)


def elapsed(start):
    return round(1000 * (monotonic() - start))


def _clean(value):
    """Redact secrets recursively so both file logs and SQLite stay safe."""
    if isinstance(value, str):
        return service_logging.redact(value, limit=0)
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_clean(item) for item in value]
    return value


def log(event, **fields):
    """Write one machine-readable JSON line. Logging failures never break trading."""
    try:
        obj = {"at": now_iso(), "version": VERSION, "mode": "paper", "event": event}
        obj.update(_clean(fields))
        obj.setdefault("host", HOST)
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
        logger.info(service_logging.redact(line, limit=0))
    except Exception:
        pass


def text(event, **fields):
    """Write one concise human-readable summary line alongside the JSON records."""
    try:
        parts = []
        for key, value in fields.items():
            if value is None or value == "":
                continue
            if isinstance(value, (dict, list, tuple)):
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
            parts.append("%s=%s" % (key, service_logging.redact(value, 300)))
        logger.info(service_logging.redact("%s %s" % (event, " ".join(parts)), limit=0))
    except Exception:
        pass


def store_event(store, day, event, **fields):
    """Persist a structured event without allowing an audit write to crash a job."""
    if store is None:
        return
    try:
        detail = {"version": VERSION}
        detail.update(_clean(fields))
        detail.setdefault("host", HOST)
        detail = json.loads(json.dumps(detail, ensure_ascii=False, default=str))
        store.event(event, detail, day)
    except Exception as exc:
        log(
            "audit_store_failure",
            day=day,
            failed_event=event,
            reason=service_logging.exception_text(exc),
        )


def record(store, day, event, **fields):
    """Write event to the daily log and SQLite events table (best effort)."""
    log(event, day=day, **fields)
    store_event(store, day, event, **fields)


def settlement(store, day, phase, result, started, run_id):
    plan = result.get("plan", {})
    details = dict(
        run_id=run_id,
        phase=phase,
        status="ok",
        elapsed_ms=elapsed(started),
        asof=result.get("asof"),
        orders=len(result["orders"]),
        fills=len(result["fills"]),
        blocked=result.get("blocked", []),
        marks=len(result["prices"]),
        signals=plan.get("kind"),
        plan_kind=plan.get("kind"),
        plan_targets=len(plan.get("wanted", {})),
    )
    if plan:
        details.update(
            sources=plan.get("source"),
            signal_source=plan.get("signal_source"),
            observed=plan.get("observed"),
            targets=plan.get("weights"),
        )
    if "nav" not in details or details["nav"] is None:
        try:
            details["nav"] = plan["nav"]
        except (KeyError, TypeError):
            pass
    for name in ("complete", "unverified", "worst", "drawdown", "nav", "cash", "paused"):
        if name in result:
            details[name] = result[name]
    if phase == "auction":
        details["prints"] = len(result["prints"])
    if result.get("evidence"):
        details["minute_sources"] = {s: r["source"] for s, r in result["evidence"].items()}
    for field in ("equivalent_auctions", "revision_details", "excluded", "minute_fallback", "valuation_only"):
        if result.get(field):
            details[field] = result[field]
    record(store, day, "paper_" + phase, **details)
    summary = dict(
        day=day,
        phase=phase,
        status="ok",
        elapsed_ms=details["elapsed_ms"],
        run_id=run_id,
        orders=details["orders"],
        fills=details["fills"],
        asof=details.get("asof"),
        signals=details.get("signals"),
        nav=details.get("nav"),
        drawdown=details.get("drawdown", details.get("worst")),
        paused=details.get("paused"),
    )
    if details.get("blocked"):
        summary["blocked"] = details["blocked"]
    text("phase_done", **summary)
    for category in ("orders", "fills"):
        for entry in result[category]:
            log("settled_" + category[:-1], day=day, phase=phase, run_id=run_id, **entry)


def deliveries(conn, day):
    """One row per logical alert, independent of the number of attempts."""
    rows = conn.execute(
        "SELECT state,attempts,updated_at FROM paper_alerts WHERE day=? ORDER BY updated_at", (day,)
    ).fetchall()
    checks = dict(conn.execute(
        "SELECT status,count(*) FROM alert_checks WHERE day=? GROUP BY status", (day,)
    ))
    checks["recovered"] = conn.execute(
        "SELECT count(*) FROM alert_checks WHERE day=? AND recovered_at IS NOT NULL", (day,)
    ).fetchone()[0]
    return dict(
        checks=checks,
        unknown=sum(state == "unknown" for state, _, _ in rows),
        accepted=sum(state == "accepted" for state, _, _ in rows),
        failed=sum(state == "failed" for state, _, _ in rows),
        sending=sum(state == "sending" for state, _, _ in rows),
        retries=sum(n - 1 for _, n, _ in rows),
        last=rows[-1][2] if rows else None,
    )


def summary(conn, day):
    from collections import Counter
    from decimal import Decimal
    from math import ceil

    events = Counter()
    latencies = []
    phases = []
    for kind, raw in conn.execute(
        "SELECT event_type,detail_json FROM events WHERE plan_date=? ORDER BY id", (day,)
    ):
        events[kind] += 1
        detail = json.loads(raw or "{}")
        if kind == "paper_delivery" and detail["state"] == "accepted":
            latencies.append(detail["latency_ms"])
        if "phase" in detail and kind not in ("phase_start", "duplicate"):
            phases.append(detail)
    counts = Counter()
    fees = Decimal(0)
    for side, shares, fee in conn.execute(
        "SELECT side,shares,fee FROM paper_fills WHERE trade_date=?", (day,)
    ):
        counts[side + "_shares"] += shares
        counts["fills"] += 1
        fees += Decimal(fee)
    return dict(
        day=day,
        events=events,
        phases=phases,
        delivery=deliveries(conn, day),
        accepted_p95_ms=sorted(latencies)[ceil(0.95 * len(latencies)) - 1] if latencies else None,
        settled=dict(**counts, fees=str(fees)),
    )


if __name__ == "__main__":
    import argparse
    import sqlite3
    from datetime import date
    from pathlib import Path
    from .store import default_runtime

    parser = argparse.ArgumentParser(description="Read-only DBP paper execution report")
    parser.add_argument("--day", type=date.fromisoformat, default=now_iso()[:10])
    parser.add_argument("--runtime", type=Path, default=default_runtime())
    args = parser.parse_args()
    uri = (args.runtime / "dbp.sqlite3").resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        print(json.dumps(summary(conn, args.day.isoformat()), ensure_ascii=False, indent=2))
