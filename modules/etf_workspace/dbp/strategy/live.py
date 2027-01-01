"""Advance a verified state up to a trading day, without consulting its close."""

import gzip
import json
import os
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from statistics import median

from tools.trading_calendar import previous_session, trading_day
from ..store import Store
from . import checkpoint, corporate_actions, engine, feeds
from .checkpoint import (
    STATE_FILE as STATE_FILE,
    VERSION as VERSION,
    commit_checkpoint as commit_checkpoint,
    freeze_legacy as freeze_legacy,
    load_file as _load_runtime,
    migrate_checkpoint as migrate_checkpoint,
)
from .factors import POOL
from .macro import EUR_LAG_DAYS, Overseas

CONFIG = Path(__file__).resolve().parents[1] / "config"
SOURCE = "dbp-live-v1"


BASE_ANCHOR = "2026-12-01"
ACTIONS_FILE = CONFIG / "corporate_actions_v1.json"
ACTION_TOLERANCE = float(corporate_actions.ACTION_TOLERANCE)
_accepts_keyword = feeds.accepts_keyword


def _verified_actions(day=None, conn=None):
    return corporate_actions.load_actions("paper", conn=conn, as_of=day)


def _event_on(actions, symbol, day):
    return corporate_actions.event_on(actions, symbol, day)


def _adjustment_explained(actions, symbol, day, raw_close, adjusted_close):
    return corporate_actions.adjustment_explained(
        actions, symbol, day, raw_close, adjusted_close
    )


def _committed(runtime):
    if runtime and (Path(runtime) / "dbp.sqlite3").is_file():
        with Store(runtime).connect() as conn:
            return checkpoint.latest(conn, runtime)
    return None


def seed(runtime=None, *, ledger_only=False):
    doc = _committed(runtime)
    if doc is None and runtime and not ledger_only:
        doc = _load_runtime(runtime)
    if doc is not None:
        if doc["state"]["day"] < BASE_ANCHOR:
            raise ValueError("DBP 滚动状态早于历史锚点")
        return doc
    with gzip.open(CONFIG / "signal_history_v1.gz", "rt") as fp:
        base = json.load(fp)
    if base.get("version") != 2 or base["state"].get("day") != BASE_ANCHOR:
        raise ValueError("DBP 历史状态版本不匹配")
    return base


def refresh_cache(runtime):
    # Acquire the file lock before looking up the latest committed row. An
    # older writer finishing late must never replace a more recent decision.
    checkpoint.write_file(runtime, lambda: _committed(runtime), replace=True)


def _prune_series(series, keep=400):
    for name, values in list(series.items()):
        if isinstance(values, dict) and len(values) > keep:
            keys = sorted(values)[-keep:]
            series[name] = {k: values[k] for k in keys}


def _save_state(doc, runtime):
    """Standalone replay only. The scheduler stages a decision until SQLite commit."""
    if runtime:
        _prune_series(doc["series"])
        checkpoint.write_file(runtime, lambda: doc)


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
        oldest = min(existing)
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
        for d in sorted(values)[-feeds.SERIES_KEEP:]:
            v = values[d]
            if unconsumed_after is not None and d >= unconsumed_after:
                existing[d] = v
            elif d > last or (d not in existing and d >= oldest):
                existing[d] = v * scale
    if "VIX_OPTIONS" in base and "VIX" in updates:
        cut = max(base["VIX_OPTIONS"]) if base["VIX_OPTIONS"] else ""
        recent = sorted(updates["VIX"])[-feeds.SERIES_KEEP:]
        base["VIX_OPTIONS"].update({d: updates["VIX"][d] for d in recent if d > cut})


def _anchors(doc):
    return {s: max(doc["series"][s]) for s in feeds.OVERSEAS_KEYS}


def extend(doc, day, domestic, updates, source, freeze=False, *, actions=None):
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
    if actions is None:
        actions = _verified_actions(day)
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
    if set(updates) != set(doc["series"]) - {"VIX_OPTIONS"}:
        raise ValueError("海外因子输入不完整")
    feeds.validate_overseas(day, updates, _anchors(doc))
    if source:
        provenance = feeds.fx_provenance(day, updates, source)
        # Replace the whole series on every labelled provider, including a
        # switch back to the original research provider. Never carry old rows.
        for name in feeds.FX_LAGS:
            doc["series"][name] = dict(updates[name])
        merge(doc["series"], {k: v for k, v in updates.items() if k not in feeds.FX_LAGS}, day)
    else:
        # Offline research fixtures stream deltas from the original seed.
        provenance = {}
        merge(doc["series"], updates, day)
    doc["provenance"] = provenance
    macro = Overseas(doc["series"])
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
        if d != day and freeze and os.getenv("ETF_DBP_EXECUTION_AUDIT") == "1":
            doc.setdefault("missed_steps", []).append(dict(
                day=d, index=state["index"], leader=state["leader"], signal=deepcopy(plan),
                adjusted={s: h[-1][0] for s, h in state["hist"].items()}, observed=context["sources"],
            ))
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
        actions=[event for rows in actions.values() for event in rows],
    )
    if freeze:
        doc["decision_state"] = state
        doc["decision_day"] = day
        doc["decision_view"] = view
    return view


def market(day, runtime=None, *, staged=None):
    if os.getenv("ETF_DBP_LIVE_DISABLED") == "1":
        raise RuntimeError("DBP 行情已禁用")
    doc = seed(runtime, ledger_only=staged is not None)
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
        updates, source = feeds.overseas(day, anchors=_anchors(doc), history=doc["series"])
    else:
        updates, source = feeds.overseas(day)
    work = {
        "version": 2,
        "state": deepcopy(state),
        "series": doc["series"],
        "provenance": doc.get("provenance", {}),
    }
    if staged is not None and os.getenv("ETF_DBP_EXECUTION_AUDIT") == "1":
        work["previous_fx"] = deepcopy(doc.get("provenance", {}))
    actions = None
    if runtime and (Path(runtime) / "dbp.sqlite3").is_file():
        with Store(runtime).connect() as conn:
            actions = _verified_actions(day, conn)
    view = extend(work, day, domestic, updates, source, freeze=True, actions=actions)
    if staged is not None:
        if not view["provenance"]:
            raise ValueError("盘前汇率来源缺失")
        view["checkpoint_version"] = 1
        view["daily_sources"] = {f"{s}:{kind}": getattr(rows, "source", None)
                                 for (s, kind), rows in domestic.items()}
        work["parent_day"] = doc.get("decision_day")
        _prune_series(work["series"])
        view["inputs_sha256"] = checkpoint.input_digest(work)
        staged.update(work)
    elif not _committed(runtime):
        _save_state(work, runtime)
    return view


def live_plan(day, runtime=None):
    view = market(day, runtime=runtime)
    return view["signal"], view["bond"], view
