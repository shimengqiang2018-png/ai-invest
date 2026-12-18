"""Advance a verified state up to a trading day, without consulting its close."""

import fcntl
import gzip
import json
import os
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from statistics import median

from tools.trading_calendar import previous_session, trading_day
from . import engine, feeds
from . import corporate_actions
from .factors import POOL
from .macro import EUR_LAG_DAYS, Overseas

CONFIG = Path(__file__).resolve().parents[1] / "config"
VERSION = "dbp-paper-v2"
SOURCE = "dbp-live-v1"


STATE_FILE = "signal_state_v2.gz"
BASE_ANCHOR = "2026-12-01"
ACTIONS_FILE = CONFIG / "corporate_actions_v1.json"
ACTION_TOLERANCE = float(corporate_actions.ACTION_TOLERANCE)
_accepts_keyword = feeds.accepts_keyword


def _verified_actions():
    return corporate_actions.load_actions("paper")


def _event_on(actions, symbol, day):
    return corporate_actions.event_on(actions, symbol, day)


def _adjustment_explained(actions, symbol, day, raw_close, adjusted_close):
    return corporate_actions.adjustment_explained(
        actions, symbol, day, raw_close, adjusted_close
    )


def _validate(doc, origin):
    if doc.get("version") != 2 or not isinstance(doc.get("state"), dict) or not isinstance(doc.get("series"), dict):
        raise ValueError("DBP 历史状态版本不匹配 " + origin)
    day = doc["state"].get("day")
    if not isinstance(day, str) or not day:
        raise ValueError("DBP 历史状态日期缺失 " + origin)
    return doc


def _load_runtime(runtime):
    path = Path(runtime) / STATE_FILE
    if not path.exists():
        return None
    try:
        with gzip.open(path, "rt") as fp:
            doc = json.load(fp)
    except (OSError, EOFError, ValueError, KeyError) as exc:
        raise ValueError(f"DBP 滚动状态损坏 {path}: {type(exc).__name__}") from exc
    return _validate(doc, "runtime")


def seed(runtime=None):
    with gzip.open(CONFIG / "signal_history_v1.gz", "rt") as fp:
        base = json.load(fp)
    if base.get("version") != 2 or base["state"].get("day") != BASE_ANCHOR:
        raise ValueError("DBP 历史状态版本不匹配")
    if runtime:
        doc = _load_runtime(runtime)
        if doc is not None:
            if doc["state"]["day"] < base["state"]["day"]:
                raise ValueError("DBP 滚动状态早于历史锚点")
            return doc
    return base


def _prune_series(series, keep=400):
    for name, values in list(series.items()):
        if isinstance(values, dict) and len(values) > keep:
            keys = sorted(values)[-keep:]
            series[name] = {k: values[k] for k in keys}


def _save_state(doc, runtime):
    if not runtime:
        return
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    path = runtime / STATE_FILE
    lock_path = runtime / "signal_state.lock"
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = _load_runtime(runtime)
        if existing and (("decision_state" in existing) == ("decision_state" in doc)):
            old = existing.get("decision_state") or existing["state"]
            new = doc.get("decision_state") or doc["state"]
            old_day = old.get("reviewed") or old.get("day", "")
            new_day = new.get("reviewed") or new.get("day", "")
            if old_day > new_day or (
                old_day == new_day and old.get("day", "") >= new.get("day", "")
            ):
                return
        _prune_series(doc["series"])
        payload = json.dumps(doc, separators=(",", ":"), allow_nan=False).encode()
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(gzip.compress(payload, mtime=0))
        os.replace(tmp, path)

def sessions(anchor, day):
    end = date.fromisoformat(day)
    if not trading_day(end):
        raise ValueError("非交易日")
    d = date.fromisoformat(anchor) + timedelta(days=1)
    while d <= end:
        if trading_day(d):
            yield d.isoformat()
        d += timedelta(days=1)


def merge(base, updates, day=None):
    for s, values in updates.items():
        existing = base[s]
        last = max(existing)
        if last not in values:
            raise ValueError("海外历史无法衔接 " + s)
        scale = existing[last] / values[last] if s in ("QQQ", "SPY") else 1.0
        if not 0.97 <= scale <= 1.03:
            raise ValueError("海外复权基准异常 " + s)
        unconsumed_after = None
        if day and s == "DEXUSEU":
            unconsumed_after = (
                date.fromisoformat(day) - timedelta(days=EUR_LAG_DAYS)
            ).isoformat()
        for d, v in values.items():
            if d > last or d not in existing:
                existing[d] = v * scale
            elif unconsumed_after is not None and d >= unconsumed_after:
                existing[d] = v
    base["VIX_OPTIONS"].update({d: v for d, v in updates["VIX"].items() if d > max(base["VIX_OPTIONS"])})


def _anchors(doc):
    return {s: max(doc["series"][s]) for s in feeds.OVERSEAS_KEYS}


def extend(doc, day, domestic, updates, source, freeze=False):
    """Advance the checkpoint through the prior close, returning today's separate decision."""
    state = doc["state"]
    start = state["day"]
    reviewed = state.get("reviewed", start)
    if day <= start:
        raise ValueError("行情和决策锚点不一致")
    if not (reviewed == start or (
        reviewed and previous_session(date.fromisoformat(reviewed)).isoformat() == start
    )):
        raise ValueError("行情和决策锚点不一致")
    if day <= reviewed:
        raise ValueError("当日决策已冻结")
    if set(updates) != set(doc["series"]) - {"VIX_OPTIONS"}:
        raise ValueError("海外因子输入不完整")
    feeds.validate_overseas(day, updates, _anchors(doc))
    merge(doc["series"], updates, day)
    provenance = doc.setdefault("provenance", {})
    source_map = source if isinstance(source, dict) else {}
    for name in ("CNY=X", "DEXUSEU"):
        src = source_map.get(name)
        if src:
            # A fallback source must provide a coherent full window, never be
            # spliced into the historical research seed on a row-by-row basis.
            fallback = (name == "DEXUSEU" and src != "FRED") or (
                name == "CNY=X" and src != "Yahoo"
            )
            series = {d: v for d, v in updates[name].items() if d < day}
            if fallback and len(series) >= 21:
                doc["series"][name] = series
            provenance[name] = {
                "source": src,
                "latest": max(updates[name]) if updates[name] else None,
                "coherent": bool(fallback),
            }
        else:
            provenance.setdefault(name, {"source": "seed"})
    macro = Overseas(doc["series"])
    actions = _verified_actions()
    analysis = {}
    for s in POOL:
        raw, adjusted = domestic[s, ""], domestic[s, "qfq"]
        prior = state["hist"][s][-1]
        if start not in raw or start not in adjusted:
            raise ValueError(f"{s} 缺少 {start} 的完整日线")
        if abs(raw[start][0] - prior[4]) > 0.00051:
            raise ValueError(f"{s} 历史价格不连续")
        if not _adjustment_explained(actions, s, start, raw[start][0], adjusted[start][0]):
            raise ValueError(f"{s} 发现分红或拆分，须复核账户与行情再续算")
    previous = start
    plan = None
    context = None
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
                if not _adjustment_explained(actions, s, a, raw[a][0], adjusted[a][0]) or not _adjustment_explained(
                    actions, s, previous, raw[previous][0], adjusted[previous][0]
                ):
                    raise ValueError(f"{s} 发现分红或拆分，须复核账户与行情再续算")
                close, high, qty = raw[previous]
                if high < close or qty <= 0:
                    raise ValueError(f"{s} 日线缺量或价格错误")
                ratio, cash = _event_on(actions, s, previous)
                scale = D(str(prior[0])) / D(str(prior[4]))
                bars[s] = [
                    float(scale * (D(str(close)) * ratio + cash)),
                    float(scale * (D(str(high)) * ratio + cash)),
                    close * qty,
                    qty,
                    close,
                ]
            engine.append(state, previous, bars)
        if d <= reviewed:
            previous = d
            continue
        if d == day:
            # Both before() and step() consume observations. Keep the committed
            # close untouched so a retry never advances either cursor twice.
            state = deepcopy(state)
        context = macro.before(state, d, strict=d == day)
        plan = engine.step(state, d, context, diagnostics=analysis if d == day else None)
        previous = d
    if (
        state["day"] != previous_session(date.fromisoformat(day)).isoformat()
        or state.get("reviewed") != day
        or plan is None and (analysis.get("changed") is None and analysis.get("signal_none") is None)
    ):
        raise ValueError("缺少上一个交易日行情")
    prices = {s: h[-1][4] for s, h in state["hist"].items()}
    auction = {
        s: int(median(row[3] for row in h[-20:]) / 10000) // 100 * 100 for s, h in state["hist"].items()
    }
    for s in POOL:
        ratio, cash = _event_on(actions, s, day)
        if ratio != 1 or cash != 0:
            prices[s] = float((D(str(prices[s])) - cash) / ratio)
            auction[s] = 0
    view = dict(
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
        observed=(context or {"sources": {}})["sources"],
        reference_day=state["target_day"],
        asof=state["day"],
        analysis=analysis,
        provenance=provenance,
    )
    if freeze:
        doc["decision_state"] = state
        doc["decision_day"] = day
        doc["decision_view"] = view
    return view


def market(day, runtime=None):
    if os.getenv("ETF_DBP_LIVE_DISABLED") == "1":
        raise RuntimeError("DBP 行情已禁用")
    doc = seed(runtime)
    if doc.get("decision_day") == day and doc.get("decision_view"):
        return deepcopy(doc["decision_view"])
    state = doc.get("decision_state") or doc["state"]
    if day <= doc["state"]["day"]:
        raise ValueError("历史冻结样本禁止生成纸面交易")
    if "decision_state" not in doc and doc["state"].get("reviewed") != doc["state"]["day"]:
        # Legacy v2 stored T's mutated indicators next to the T-1 close.
        # Replay from the verified seed once. Never rewind just the date field.
        legacy = doc["state"]
        reviewed = date.fromisoformat(legacy["reviewed"])
        if (legacy["reviewed"] > day or not trading_day(reviewed)
                or previous_session(reviewed).isoformat() != legacy["day"]):
            raise ValueError("滚动状态决策日期不连续")
        doc = seed()
        state = doc["state"]
    anchor = state["day"]
    required = (anchor, *sessions(anchor, day))[:-1]
    if feeds.accepts_keyword(feeds.domestic, "required_days"):
        domestic = feeds.domestic(required_days=required)
    else:
        domestic = feeds.domestic()
    if feeds.accepts_keyword(feeds.overseas, "anchors"):
        updates, source = feeds.overseas(day, anchors=_anchors(doc))
    else:
        updates, source = feeds.overseas(day)
    work = {
        "version": 2,
        "state": deepcopy(state),
        "series": doc["series"],
        "provenance": doc.get("provenance", {}),
    }
    view = extend(work, day, domestic, updates, source, freeze=True)
    doc["series"] = work["series"]
    doc["state"] = work["state"]
    doc["decision_state"] = work["decision_state"]
    doc["decision_day"] = work["decision_day"]
    doc["decision_view"] = work["decision_view"]
    doc["provenance"] = work.get("provenance", doc.get("provenance", {}))
    _save_state(doc, runtime)
    return view


def live_plan(day, runtime=None):
    view = market(day, runtime=runtime)
    return view["signal"], view["bond"], view
