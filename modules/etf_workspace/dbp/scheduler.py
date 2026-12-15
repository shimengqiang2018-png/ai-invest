"""Scheduled DBP jobs: preopen plan, open orders, 10:33 followup, close settlement."""
from __future__ import annotations

import argparse
import json
from decimal import Decimal as D

from . import account, data, notify, risk
from .store import Store, now_iso
from .strategy import orders as order_mod
from .strategy import reference


def _save_plan(store, day, weights, bond_pick, diagnostics, status="published", asof=None):
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO daily_plans(plan_date, strategy_version, status, weights_json, bond_pick, diagnostics_json, data_asof, created_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(plan_date) DO UPDATE SET strategy_version=excluded.strategy_version, status=excluded.status, "
            "weights_json=excluded.weights_json, bond_pick=excluded.bond_pick, diagnostics_json=excluded.diagnostics_json, data_asof=excluded.data_asof, created_at=excluded.created_at",
            (day, "dbp-dynamic-bond-v1", status, json.dumps(weights, ensure_ascii=False), bond_pick,
             json.dumps(diagnostics, ensure_ascii=False), asof, now_iso()))


def _save_orders(store, day, orders):
    saved = []
    with store.tx() as conn:
        for o in orders:
            cur = conn.execute(
                "INSERT OR IGNORE INTO orders(plan_date, window, symbol, side, shares, limit_price, reason, status, created_at) "
                "VALUES(?,?,?,?,?,?,?, 'suggested', ?)",
                (day, o["window"], o["symbol"], o["side"], int(o["shares"]), str(o["limit_price"]), o.get("reason"), now_iso()))
            if cur.rowcount:
                saved.append(dict(o, id=cur.lastrowid))
    return saved


def _load_plan(store, day):
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM daily_plans WHERE plan_date=?", (day,)).fetchone()
    if not row:
        raise RuntimeError("no daily plan for " + day)
    out = dict(row)
    out["weights"] = json.loads(out["weights_json"])
    return out


def _manual_state(store, prices):
    p = account.portfolio(store, "manual", prices)
    return D(p["nav"]), D(p["cash"]), p["positions"], p


def preopen(store, day, do_notify=True):
    store.initialize()
    try:
        live_diag = None
        try:
            ref_day, weights = reference.target_for(day)
        except ValueError as ref_err:
            from .strategy import live
            weights, bond_live, live_diag = live.live_plan(day, store.runtime)
            ref_day = live_diag.get("reference_day", "")
            if "live_signal_error" in live_diag:
                raise ref_err
        prices, asof = data.prices_for(day, store)
    except Exception as exc:
        store.event("preopen_fail_closed", {"day": day, "error": str(exc)}, day)
        if do_notify:
            notify.send(f"[DBP] {day} 盘前未生成计划：{exc}（fail-closed，不下单）")
        return {"status": "fail_closed", "error": str(exc)}
    nav, cash, holdings, pf = _manual_state(store, prices)
    ok, reasons = risk.check_plan(weights, store.get_risk(), True, float(pf["drawdown"]))
    if not ok:
        store.event("preopen_blocked", {"day": day, "reasons": reasons}, day)
        if do_notify:
            notify.send(f"[DBP] {day} 风控阻止：{', '.join(reasons)}")
        return {"status": "blocked", "reasons": reasons}
    bond = next((s for s in sorted(weights, key=lambda k: -weights[k]) if s in order_mod.BONDS), None)
    diagnostics = {"reference_day": ref_day, "prices_date": asof, "nav": str(nav)}
    if live_diag:
        diagnostics.update(live_diag)
    _save_plan(store, day, weights, bond, diagnostics)
    auction = order_mod.plan_orders(weights, nav, prices, holdings, window="auction", cash=cash)
    saved = _save_orders(store, day, auction)
    store.event("preopen_done", {"day": day, "orders": len(saved), "reference_day": ref_day}, day)
    if do_notify:
        lines = [f"[DBP] {day} 盘前计划（参考 {ref_day}）", "目标权重: " +
                 ", ".join(f"{s} {w:.2%}" for s, w in sorted(weights.items(), key=lambda kv: -kv[1]))]
        if saved:
            lines.append("09:19 竞价委托建议:")
            lines += [f"  {o['side']} {o['symbol']} {o['shares']}股 限价 {o['limit_price']}" for o in saved]
        else:
            lines.append("无竞价委托，09:33 等连续竞价窗口")
        notify.send("\n".join(lines))
    return {"status": "ok", "plan": weights, "reference_day": ref_day, "orders": saved}


def open_orders(store, day, do_notify=True):
    store.initialize()
    try:
        plan = _load_plan(store, day)
        prices, asof = data.prices_for(day, store)
    except Exception as exc:
        store.event("open_fail_closed", {"day": day, "error": str(exc)}, day)
        if do_notify:
            notify.send(f"[DBP] {day} 09:33 未生成委托：{exc}")
        return {"status": "fail_closed", "error": str(exc)}
    nav, cash, holdings, pf = _manual_state(store, prices)
    orders = order_mod.plan_orders(plan["weights"], nav, prices, holdings, window="continuous", cash=cash)
    saved = _save_orders(store, day, orders)
    store.event("open_done", {"day": day, "orders": len(saved)}, day)
    if do_notify and saved:
        notify.send(f"[DBP] {day} 09:33 连续竞价委托建议:\n" + "\n".join(
            f"  {o['side']} {o['symbol']} {o['shares']}股 限价 {o['limit_price']}" for o in saved))
    return {"status": "ok", "orders": saved}


def followup(store, day, do_notify=True):
    store.initialize()
    try:
        plan = _load_plan(store, day)
        prices, asof = data.prices_for(day, store)
    except Exception as exc:
        store.event("followup_fail_closed", {"day": day, "error": str(exc)}, day)
        return {"status": "fail_closed", "error": str(exc)}
    with store.connect() as conn:
        fills = [dict(r) for r in conn.execute("SELECT * FROM fills WHERE trade_date=?", (day,)).fetchall()]
    sold = sum((D(f["price"]) * int(f["shares"]) - D(f["fee"])) for f in fills if f["side"] == "sell")
    bought = sum((D(f["price"]) * int(f["shares"]) + D(f["fee"])) for f in fills if f["side"] == "buy")
    # only after at least one registered sell fill; confirmed net proceeds from today's filled sells
    confirmed = max(D(0), sold - bought)
    if sold <= 0 or confirmed <= 0:
        store.event("followup_skipped_no_confirmed_proceeds", {"day": day, "sold": str(sold)}, day)
        return {"status": "skipped", "reason": "no_confirmed_sell_proceeds", "orders": []}
    nav, cash, holdings, pf = _manual_state(store, prices)
    orders = order_mod.plan_orders(plan["weights"], nav, prices, holdings, window="followup",
                                   confirmed_proceeds=confirmed, latest_prices=prices)
    saved = _save_orders(store, day, orders)
    store.event("followup_done", {"day": day, "confirmed_proceeds": str(confirmed), "orders": len(saved)}, day)
    if do_notify and saved:
        notify.send(f"[DBP] {day} 10:33 已确认卖款补单建议（可用 {confirmed}）:\n" + "\n".join(
            f"  {o['side']} {o['symbol']} {o['shares']}股 限价 {o['limit_price']}" for o in saved))
    return {"status": "ok", "orders": saved, "confirmed_proceeds": str(confirmed)}


def close(store, day, do_notify=True):
    store.initialize()
    try:
        prices, asof = data.prices_for(day, store)
    except Exception as exc:
        store.event("close_fail_closed", {"day": day, "error": str(exc)}, day)
        return {"status": "fail_closed", "error": str(exc)}
    out = {}
    for kind in ("manual", "paper"):
        pf = account.portfolio(store, kind, prices)
        out[kind] = pf
        with store.tx() as conn:
            conn.execute(
                "INSERT INTO account_snapshots(account_kind, snapshot_date, cash, holdings_json, nav, drawdown, created_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(account_kind, snapshot_date) DO UPDATE SET cash=excluded.cash, holdings_json=excluded.holdings_json, "
                "nav=excluded.nav, drawdown=excluded.drawdown",
                (kind, day, pf["cash"], json.dumps(pf["positions"]), pf["nav"], pf["drawdown"], now_iso()))
    pf = out["manual"]
    st = store.get_risk()
    peak = max(D(st["peak_nav"]), D(pf["nav"]))
    dd = (peak - D(pf["nav"])) / peak if peak else D(0)
    store.update_risk(peak_nav=str(peak.quantize(D("0.01"))), last_drawdown=str(dd.quantize(D("0.000001"))))
    store.event("close_done", {"day": day, "nav": pf["nav"], "drawdown": pf["drawdown"]}, day)
    if do_notify:
        notify.send(f"[DBP] {day} 收盘: 净值 {pf['nav']} 回撤 {pf['drawdown']}")
    return {"status": "ok", "manual": pf, "paper": out["paper"]}


JOBS = {"preopen": preopen, "open": open_orders, "followup": followup, "close": close}


def run(job, day=None, runtime=None, do_notify=True):
    from .store import now_cn
    day = day or now_cn().date().isoformat()
    if job not in JOBS:
        raise ValueError("unknown job: " + job)
    store = Store(runtime)
    return JOBS[job](store, day, do_notify=do_notify)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True, choices=sorted(JOBS))
    ap.add_argument("--date", default=None)
    ap.add_argument("--runtime", default=None)
    ap.add_argument("--no-notify", action="store_true")
    a = ap.parse_args(argv)
    result = run(a.job, a.date, a.runtime, do_notify=not a.no_notify)
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
