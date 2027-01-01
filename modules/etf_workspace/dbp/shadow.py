"""Daily read-only shadow comparison for the staged execution-stability rollout.

Reuses the frozen-window comparator in ``tests/window_shadow.py``. Writes only to
an independent archive: never touches the ledger, places orders or sends notices.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
from tempfile import NamedTemporaryFile

from tools.trading_calendar import trading_day

from . import backup, diagnostics
from .store import CN, default_runtime, now_cn
from .tests.window_shadow import inspect

ARCHIVE = Path("/var/lib/ai-invest-dbp-shadow")
CUTOFF = time(15, 45)
FAILURE_EVENTS = frozenset(("execution_conflict", "paper_fail_closed", "prefetch_failure"))


def unexplained(comparison):
    """Only order/fill differences count; every unknown already carries a reason."""
    found = []
    for phase, value in comparison.items():
        if not isinstance(value, dict):
            continue
        for field in ("orders", "fills"):
            diff = value.get(field)
            if isinstance(diff, dict) and (diff.get("missing") or diff.get("extra")):
                found.append(dict(phase=phase, field=field, **diff))
    return found


def failures(events):
    """Keep every recorded reason, so a report never reduces a gap to a bare count."""
    found = []
    for event in events:
        if event["kind"] not in FAILURE_EVENTS:
            continue
        detail = event["detail"] if isinstance(event["detail"], dict) else {}
        found.append(dict(at=event["at"], kind=event["kind"], phase=detail.get("phase"),
                          reason=detail.get("reason") or detail.get("status"), detail=detail))
    return found


def report(day, runtime, as_of, archive=ARCHIVE):
    folder = Path(archive) / day
    target = folder / "report.json"
    if target.exists():
        return dict(status="already_verified", path=str(target))
    ledger = Path(runtime) / "dbp.sqlite3"
    result = inspect(ledger, as_of)
    if result["day"] != day:
        raise ValueError(f"截止时间 {result['as_of']} 与目标日 {day} 不一致")
    with backup.readonly(ledger) as conn:
        conn.row_factory = sqlite3.Row
        result["execution"] = diagnostics.summary(conn, day)
    result["unexplained"] = unexplained(result["comparison"])
    result["failures"] = failures(result["events"])
    result["status"] = "differences" if result["unexplained"] else "ok"
    folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=folder, prefix=".report-",
                            suffix=".json", delete=False) as stream:
        json.dump(result, stream, ensure_ascii=False, default=str, sort_keys=True)
        stream.write("\n")
        temp = Path(stream.name)
    os.replace(temp, target)
    return dict(status=result["status"], path=str(target),
                unexplained=len(result["unexplained"]), failures=len(result["failures"]),
                events=len(result["events"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description="DBP read-only daily shadow comparison")
    parser.add_argument("--day", default=None)
    parser.add_argument("--runtime", default=str(default_runtime()))
    parser.add_argument("--output", default=str(ARCHIVE))
    parser.add_argument("--as-of", type=datetime.fromisoformat, default=None)
    args = parser.parse_args(argv)
    day = args.day or now_cn().date().isoformat()
    if not trading_day(date.fromisoformat(day)):
        print(json.dumps({"status": "holiday", "day": day}, ensure_ascii=False))
        return
    # A backfill must freeze evidence at the same cutoff as the daily timer.
    as_of = args.as_of or (datetime.combine(date.fromisoformat(day), CUTOFF, tzinfo=CN)
                           if args.day else now_cn())
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=CN)
    print(json.dumps(report(day, args.runtime, as_of, args.output), ensure_ascii=False))


if __name__ == "__main__":
    main()
