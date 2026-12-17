"""Pre-fetch overseas inputs (QQQ/SPY, VIX/VXN, FX) before the 08:45 preopen."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path[:0] = [str(Path(__file__).resolve().parents[3])]

from . import audit  # noqa: E402
from .strategy import feeds, live  # noqa: E402
from .store import Store, now_cn, now_iso  # noqa: E402
from tools.trading_calendar import trading_day  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prefetch DBP overseas market inputs")
    parser.add_argument("--date", default=None)
    args = parser.parse_args(argv)
    day = args.date or now_cn().date().isoformat()
    audit.setup("prefetch")
    if not trading_day(now_cn().date()) and args.date is None:
        print(json.dumps({"status": "holiday", "day": day}))
        return 0
    try:
        runtime = os.environ.get("ETF_DBP_RUNTIME") or None
        doc = live.seed(runtime)
        values, sources = feeds.overseas(day, anchors=live._anchors(doc))
    except Exception as exc:
        reason = str(exc)[:240]
        audit.log("prefetch_failure", day=day, reason=reason)
        try:
            store = Store(os.environ.get("ETF_DBP_RUNTIME") or None)
            store.initialize()
            audit.record(store, day, "prefetch_failure", reason=reason)
        except Exception:
            pass
        print(json.dumps({"status": "failed", "day": day, "error": reason}, ensure_ascii=False))
        return 1
    details = {k: (max(v) if v else None, sources.get(k)) for k, v in sorted(values.items())}
    audit.log("prefetch_ok", day=day, sources=sources, latest=details)
    print(json.dumps({"status": "ok", "day": day, "sources": sources, "latest": details}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
