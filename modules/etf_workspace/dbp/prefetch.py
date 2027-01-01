"""Collect separate preopen evidence. A preflight never replaces the live checks."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from datetime import date
import hashlib
import json
from time import monotonic
from uuid import uuid4

from tools.service_logging import exception_text
from tools.trading_calendar import trading_day
from . import audit, diagnostics, settlement
from .strategy import deadlines, feeds, halts, live, quote_evidence
from .store import Store, now_cn


def fetch(store, day):
    doc = live.seed(store.runtime, ledger_only=True)
    values, sources = feeds.overseas(day, anchors=live._anchors(doc), history=doc["series"])
    fx = feeds.fx_provenance(day, values, sources)
    coverage = {
        name: {"latest": max(rows), "count": len(rows), "source": sources[name]}
        for name, rows in values.items()
    }
    for name, proof in fx.items():
        coverage[name] = {k: v for k, v in proof.items() if k != "rows"}
    path = feeds._overseas_cache_path(day)
    if path is None:
        raise ValueError("缺少预取缓存目录")
    raw = path.read_bytes()
    cache = json.loads(raw)
    if cache.get("day") != day or cache.get("values") != values or cache.get("sources") != sources:
        raise ValueError("预取缓存与校验数据不一致")
    return dict(sources=sources, latest=coverage, fetched_at=cache.get("fetched_at"),
                cache_sha256=hashlib.sha256(raw).hexdigest())


def domestic_check(store, day):
    doc = live.seed(store.runtime, ledger_only=True)
    anchor = doc["state"]["day"]
    required = (anchor, *live.sessions(anchor, day))[:-1]
    with store.connect() as conn:
        actions = live._verified_actions(day, conn)
    rows = feeds.domestic(required_days=required)
    coverage = {}
    for symbol in live.POOL:
        raw, adjusted = rows[symbol, ""], rows[symbol, "qfq"]
        if abs(raw[anchor][0] - doc["state"]["hist"][symbol][-1][4]) > .00051:
            raise ValueError(symbol + " 历史价格不连续")
        for d in required:
            if not live._adjustment_explained(actions, symbol, d, raw[d][0], adjusted[d][0]):
                raise ValueError(symbol + " 复权待核验")
        coverage[symbol] = [getattr(series, "source", None) for series in (raw, adjusted)]
    return dict(status="verified", coverage=coverage, anchor=anchor, cutoff=required[-1],
                actions=diagnostics.digest(actions),
                sha256=diagnostics.digest({f"{s}:{k}": {d: v[d] for d in required}
                                           for (s, k), v in rows.items()}))


def collect(store, day, details):
    failures = {}
    try:
        with store.connect() as conn:
            held = settlement.opening_balance(conn, day)["opening"]
    except ValueError as exc:
        details["priority_error"] = exception_text(exc, 120)
        held = {}
    notices = halts.prefetch(day, store.runtime, failures=failures, priority=held)
    details.update(opening_notices=notices, notice_failures=failures,
                   notice_status={s: "verified" if s in notices else
                                  "unverified" if s in failures else "no_candidate"
                                  for s in halts.SUPPORTED})
    preflight = diagnostics.enabled("DOMESTIC_PREFLIGHT")
    error = None
    try:
        with feeds.time_budget(40 if preflight else 75) if deadlines.active() else nullcontext():
            details.update(fetch(store, day), overseas_status="verified")
    except Exception as exc:
        details["overseas_status"] = "failed"
        error = exc
    if preflight:
        try:
            with feeds.time_budget(35):
                details["domestic"] = domestic_check(store, day)
        except Exception as exc:
            details["domestic"] = dict(status="failed", reason=exception_text(exc, 160))
    if error:
        raise error


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prefetch DBP overseas market inputs")
    parser.add_argument("--date", type=date.fromisoformat)
    args = parser.parse_args(argv)
    now = now_cn()
    target = args.date or now.date()
    day = target.isoformat()
    audit.setup("prefetch")
    started = monotonic()
    run_id = uuid4().hex[:12]
    store = None
    details = {}
    try:
        if not trading_day(target):
            try:
                store = Store()
                store.initialize()
            except Exception:
                store = None
            audit.task_end(store, day, "prefetch", "holiday", started, run_id=run_id)
            print(json.dumps({"status": "holiday", "day": day}))
            return 0
        if args.date is None and not "0815" <= now.strftime("%H%M") < "0845":
            audit.log("prefetch_skipped", day=day, reason="outside_window")
            try:
                store = Store()
                store.initialize()
            except Exception:
                store = None
            audit.task_end(
                store, day, "prefetch", "skipped", started, run_id=run_id, reason="outside_window"
            )
            print(json.dumps({"status": "skipped", "day": day}))
            return 0
        store = Store()
        store.initialize()
        budget = (deadlines.window("prefetch", now, started, "0844" if args.date is None else None)
                  if diagnostics.enabled("WINDOW_BUDGET") else nullcontext(nullcontext()))
        capture = (quote_evidence.capture(store.runtime, day, "prefetch", run_id)
                   if diagnostics.enabled("EXECUTION_AUDIT") else nullcontext())
        with budget as network, network, capture as samples:
            try:
                collect(store, day, details)
            finally:
                if samples is not None:
                    details["sources_health"] = quote_evidence.statistics(samples)
                    details["remaining"] = deadlines.left(100) if deadlines.active() else None
    except Exception as exc:
        reason = exception_text(exc, 240)
        audit.record(
            store, day, "prefetch_failure", run_id=run_id, reason=reason, **details,
            elapsed_ms=audit.elapsed(started),
        )
        audit.task_end(store, day, "prefetch", "failed", started, run_id=run_id, reason=reason)
        print(json.dumps({"status": "failed", "day": day, "error": reason}, ensure_ascii=False))
        return 1
    audit.record(store, day, "prefetch_ok", run_id=run_id, **details, elapsed_ms=audit.elapsed(started))
    audit.task_end(
        store, day, "prefetch", "ok", started, run_id=run_id, fetched_at=details.get("fetched_at")
    )
    print(json.dumps({"status": "ok", "day": day, **details}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
