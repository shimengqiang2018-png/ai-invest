"""Advance a verified state up to a trading day, without consulting its close."""

import gzip
import json
import os
from datetime import date, timedelta
from pathlib import Path
from statistics import median

from tools.trading_calendar import previous_session, trading_day
from . import engine, feeds
from .factors import POOL
from .macro import Overseas

CONFIG = Path(__file__).resolve().parents[1] / "config"
VERSION = "dbp-paper-v2"
SOURCE = "dbp-live-v1"


def seed():
    with gzip.open(CONFIG / "signal_history_v1.gz", "rt") as fp:
        doc = json.load(fp)
    if doc.get("version") != 2 or doc["state"]["day"] != "2026-12-01":
        raise ValueError("DBP 历史状态版本不匹配")
    return doc


def sessions(anchor, day):
    end = date.fromisoformat(day)
    if not trading_day(end):
        raise ValueError("非交易日")
    d = date.fromisoformat(anchor) + timedelta(days=1)
    while d <= end:
        if trading_day(d):
            yield d.isoformat()
        d += timedelta(days=1)


def merge(base, updates):
    for s, values in updates.items():
        existing = base[s]
        last = max(existing)
        if last not in values:
            raise ValueError("海外历史无法衔接 " + s)
        scale = existing[last] / values[last] if s in ("QQQ", "SPY") else 1.0
        if not 0.97 <= scale <= 1.03:
            raise ValueError("海外复权基准异常 " + s)
        existing.update((d, v * scale) for d, v in values.items() if d > last)
    base["VIX_OPTIONS"].update({d: v for d, v in updates["VIX"].items() if d > max(base["VIX_OPTIONS"])})


def extend(doc, day, domestic, updates, source):
    state = doc["state"]
    start = state["day"]
    expected = feeds.prior_weekday(day)
    if set(updates) != set(doc["series"]) - {"VIX_OPTIONS"}:
        raise ValueError("海外因子输入不完整")
    for name, values in updates.items():
        if not values or max(values) >= day or (name != "DEXUSEU" and max(values) != expected):
            raise ValueError("海外行情日期不符 " + name)
        for price in values.values():
            feeds.positive(price)
    merge(doc["series"], updates)
    macro = Overseas(doc["series"])
    previous = start
    for d in sessions(start, day):
        if previous != start:
            bars = {}
            for s in POOL:
                raw, adjusted = domestic[s, ""], domestic[s, "qfq"]
                prior = state["hist"][s][-1]
                if state["day"] not in raw or previous not in raw or previous not in adjusted:
                    raise ValueError(f"{s} 缺少 {previous} 的完整日线")
                a = state["day"]
                if a not in adjusted or abs(raw[a][0] - prior[4]) > 0.00051:
                    raise ValueError(f"{s} 历史价格不连续")
                if (
                    abs(raw[a][0] - adjusted[a][0]) > 0.00051
                    or abs(raw[previous][0] - adjusted[previous][0]) > 0.00051
                ):
                    raise ValueError(f"{s} 发现分红或拆分，须复核账户与行情再续算")
                close, high, qty = raw[previous]
                if high < close or qty <= 0:
                    raise ValueError(f"{s} 日线缺量或价格错误")
                scale = prior[0] / adjusted[a][0]
                bars[s] = [
                    adjusted[previous][0] * scale,
                    adjusted[previous][1] * scale,
                    close * qty,
                    qty,
                    close,
                ]
            engine.append(state, previous, bars)
        context = macro.before(state, d, strict=d == day)
        plan = engine.step(state, d, context)
        previous = d
    if (
        state["day"] != previous_session(date.fromisoformat(day)).isoformat()
        or state.get("reviewed") != day
    ):
        raise ValueError("缺少上一个交易日行情")
    prices = {s: h[-1][4] for s, h in state["hist"].items()}
    auction = {
        s: int(median(row[3] for row in h[-20:]) / 10000) // 100 * 100 for s, h in state["hist"].items()
    }
    return dict(
        prices=prices,
        auction=auction,
        signal=plan,
        adjusted={s: h[-1][0] for s, h in state["hist"].items()},
        target=state["last_target"],
        leader=state["leader"],
        bond=state["bond"],
        index=state["index"],
        scores=state["scores"],
        nas=state["nas"],
        signal_source=SOURCE,
        source=source,
        observed=context["sources"],
        reference_day=state["target_day"],
        asof=state["day"],
    )


def market(day):
    if os.getenv("ETF_DBP_LIVE_DISABLED") == "1":
        raise RuntimeError("DBP 行情已禁用")
    doc = seed()
    if day <= doc["state"]["day"]:
        raise ValueError("历史冻结样本禁止生成纸面交易")
    domestic = feeds.domestic()
    updates, source = feeds.overseas(day)
    return extend(doc, day, domestic, updates, source)


def live_plan(day, runtime=None):
    view = market(day)
    return view["signal"], view["bond"], view
