"""Warm and verify the same overseas inputs used by the next paper plan."""

from __future__ import annotations

import argparse
from datetime import date
import hashlib
import json
from time import monotonic
from uuid import uuid4

from tools.service_logging import exception_text
from tools.trading_calendar import trading_day
from . import audit
from .strategy import feeds, halts, live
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
        failures = {}
        notices = halts.prefetch(day, store.runtime, failures=failures)
        details = dict(fetch(store, day), opening_notices=notices, notice_failures=failures)
    except Exception as exc:
        reason = exception_text(exc, 240)
        audit.record(
            store, day, "prefetch_failure", run_id=run_id, reason=reason,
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
