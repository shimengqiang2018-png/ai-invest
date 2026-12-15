"""Live market data and DBP target refresh.

Current live mode refreshes daily ETF prices and the dynamic bond sleeve from
real market data. The frozen DBP core risk weights are carried forward until
the full factor engine port is enabled; this is recorded in diagnostics and
must not be presented as a full live factor signal.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from . import reference

RISK = reference.reference()["pool"]
BONDS = reference.reference()["bonds"]
ALL = RISK + BONDS


def _fetch_tencent_daily(symbol, count=200):
    import urllib.request
    code = ("sh" if symbol.startswith(("5", "6")) else "sz") + symbol
    errors = []
    for host in ("https://web.ifzq.gtimg.cn", "https://proxy.finance.qq.com/ifzqgtimg", "https://ifzq.gtimg.cn"):
        url = f"{host}/appstock/app/fqkline/get?param={code},day,,,{count},qfq"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                       "Referer": "https://gu.qq.com/"})
            raw = urllib.request.urlopen(req, timeout=6).read().decode("utf-8", "replace")
            payload = json.loads(raw)
            node = (payload.get("data") or {}).get(code) or {}
            arr = node.get("qfqday") or node.get("day") or []
            bars = []
            for row in arr:
                if len(row) >= 6:
                    bars.append({"date": row[0], "open": float(row[1]), "close": float(row[2]),
                                 "high": float(row[3]), "low": float(row[4]), "volume": float(row[5])})
            if bars:
                return bars
        except Exception as exc:
            errors.append(f"{host}:{type(exc).__name__}")
    raise RuntimeError(f"tencent kline failed for {symbol}: " + "; ".join(errors))


def _load_series(symbols, runtime, count=200):
    if os.getenv("ETF_DBP_LIVE_DISABLED") == "1":
        raise RuntimeError("live data disabled by ETF_DBP_LIVE_DISABLED")
    cache_dir = Path(runtime) / "market-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    out = {}
    for s in symbols:
        path = cache_dir / f"{s}.json"
        bars = None
        if path.exists():
            try:
                cached = json.loads(path.read_text())
                if cached.get("fetched_date") == today and cached.get("bars"):
                    bars = cached["bars"]
            except Exception:
                bars = None
        if bars is None:
            bars = _fetch_tencent_daily(s, count)
            path.write_text(json.dumps({"fetched_date": today, "bars": bars}, ensure_ascii=False))
        out[s] = bars
    return out

def _closes_before(bars, day, n=121):
    vals = [(b["date"], float(b["close"])) for b in bars if b["date"] < day and float(b["close"]) > 0]
    vals = vals[-n:]
    return vals


def _bond_pick(histories, day):
    best = None
    for b in BONDS:
        vals = _closes_before(histories.get(b, []), day)
        if len(vals) < 121:
            continue
        px = [v for _, v in vals]
        r120 = px[-1] / px[-121] - 1
        peak = px[0]
        mdd = 0.0
        for v in px:
            peak = max(peak, v)
            mdd = max(mdd, 1 - v / peak)
        score = r120 - mdd
        if best is None or score > best[0] or (score == best[0] and b < best[1]):
            best = (score, b, vals[-1][0])
    return best


def live_plan(day, runtime):
    """Build a live plan for day > reference end using live daily data.

    Returns (weights, bond_pick, diagnostics). Raises RuntimeError when live
    daily data is missing/stale so the scheduler fails closed.
    """
    histories = _load_series(ALL, runtime)
    missing = [s for s in BONDS if len(_closes_before(histories.get(s, []), day)) < 121]
    if missing:
        raise RuntimeError("live bond history unavailable: " + ",".join(missing))
    best = _bond_pick(histories, day)
    if not best:
        raise RuntimeError("live dynamic bond selection failed")
    _, bond, latest_bond_date = best
    # freshness: latest bond bar must be recent relative to plan day
    try:
        lag = (date.fromisoformat(day) - date.fromisoformat(latest_bond_date)).days
    except ValueError:
        lag = 999
    if lag < 1 or lag > 10:
        raise RuntimeError(f"live bond data stale: latest {latest_bond_date} for plan {day}")
    ref_day, ref_weights = reference.latest_decision_on_or_before(reference.reference()["last_reference_date"])
    risk = {s: float(w) for s, w in ref_weights.items() if s not in BONDS and float(w) > 0}
    risk_sum = sum(risk.values())
    bond_target = round(min(0.35, max(0.0, 0.90 - risk_sum)), 10)
    weights = dict(risk)
    if bond_target > 0:
        weights[bond] = bond_target
    if sum(weights.values()) > 0.95:
        scale = 0.95 / sum(weights.values())
        weights = {s: v * scale for s, v in weights.items()}
    diag = {"signal_source": "frozen_core_live_bond",
            "warning": "核心风险权重沿用冻结 DBP 决策，仅动态债券按实时数据刷新",
            "reference_day": ref_day, "bond_latest_date": latest_bond_date, "bond_pick": bond}
    return weights, bond, diag


def market_prices(day, runtime):
    """Latest prior-close prices for the pool, using live daily data."""
    histories = _load_series(ALL, runtime)
    prices = {}
    dates = []
    for s in ALL:
        vals = _closes_before(histories.get(s, []), day, n=1)
        if vals:
            prices[s] = vals[-1][1]
            dates.append(vals[-1][0])
    missing = [s for s in RISK if s not in prices]
    if missing:
        raise RuntimeError("live prices unavailable: " + ",".join(missing))
    latest = max(dates) if dates else None
    if not latest:
        raise RuntimeError("no live prices")
    lag = (date.fromisoformat(day) - date.fromisoformat(latest)).days
    if lag < 1 or lag > 10:
        raise RuntimeError(f"live prices stale: {latest} for {day}")
    return prices, latest + "T15:00:00+08:00"
