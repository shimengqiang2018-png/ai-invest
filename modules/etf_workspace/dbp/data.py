"""Market price snapshots and interface to live signal data (fail-closed)."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from decimal import Decimal as D
from pathlib import Path

from .store import now_iso
from .strategy.reference import reference_prices

CONFIG = Path(__file__).resolve().parent / "config"


def reference_prices_for(day: str):
    snap = reference_prices()
    if snap["date"] == day:
        return dict(snap["prices"]), snap["date"]
    return None, None


def fetch_tencent_quotes(symbols):
    """Fetch current/last quotes from Tencent public endpoint (used only for live snapshots)."""
    codes = []
    for s in symbols:
        codes.append(("sh" if s.startswith(("5", "6")) else "sz") + s)
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    text = urllib.request.urlopen(req, timeout=8).read().decode("gbk", "replace")
    out = {}
    for line in text.split(";"):
        if "=" not in line or '"' not in line:
            continue
        key = line.split("=")[0].split("_")[-1][2:]
        vals = line.split('"')[1].split("~")
        if len(vals) > 4 and vals[3]:
            out[key] = float(vals[3])
    return out


def prices_for(day: str, store=None):
    """Return (prices, asof_iso) for a plan date; reference snapshot or fail-closed live fetch."""
    prices, date = reference_prices_for(day)
    if prices:
        return prices, day + "T15:00:00+08:00"
    if store is not None:
        snap = store.snapshot_get(f"prices:{day}")
        if snap:
            payload = json.loads(snap["payload_json"])
            return payload["prices"], snap["fetched_at"]
    if store is not None:
        from .strategy import live
        prices, asof = live.market_prices(day, store.runtime)
        store.snapshot_put(f"prices:{day}", {"prices": prices}, source="live_daily", fetched_at=asof)
        return prices, asof
    raise RuntimeError(f"no verified price snapshot for {day}; refusal to generate orders")
