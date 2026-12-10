#!/usr/bin/env python3
"""Monitor all published daily plans; reload registry every polling cycle."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import argparse
from contextlib import nullcontext
from datetime import datetime
import fcntl
import json
import sys
import time
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import entry_risk_policy
from modules.etf_workspace import intraday_reversal_observer
from tools import service_logging
from modules.etf_workspace.trading_workspace import PlanStore, fetch_plan_markets
from modules.etf_workspace.trading_audit import live_guard, archive_evaluation
from modules.etf_workspace.trading_account import account_view, sellable_quantities
from modules.etf_workspace.etf_session_notices import verified_opening_resume


def run_once(store, channel, now=None):
    now = now or datetime.now(monitor.CN)
    plans = []
    for plan in store.all():
        context = store.context(plan)
        with monitor.locked(context):
            position = monitor.load_state(context).get("position")
        if position or (plan["status"] == "published" and plan["config"]["plan_date"] >= now.date().isoformat()):
            plan["has_position"] = bool(position)
            plans.append(plan)
    active = [p for p in plans if p.get("has_position") or p["config"]["plan_date"] == now.date().isoformat()]
    markets = fetch_plan_markets(active, now) if active and monitor.market_open(now) else {}
    now = datetime.now(monitor.CN) if markets else now
    for plan in plans:
        cfg, runtime = plan["config"], store.context(plan)
        feeds, errors = markets.get(plan["id"], ({}, {}))
        # 与计划编辑共享根锁，避免抓行情期间配置更新后仍按旧价格发信号。
        with monitor.locked(store.runtime), (monitor.locked(runtime) if runtime != store.runtime else nullcontext()):
            # Earlier notifications and lock contention consume real time.
            # Recheck freshness after acquiring the lock for every instrument.
            if markets:now=datetime.now(monitor.CN)
            latest = next((p for p in store._read()["plans"] if p["id"] == plan["id"]), None)
            if not latest or latest["revision"] != plan["revision"] or latest["status"] != plan["status"]:
                continue
            state = monitor.load_state(runtime)
            core=bool(cfg.get('portfolio_policy') and not state.get('position'))
            if core and plan in active:
                try:
                    from modules.etf_workspace import portfolio_signal_policy as portfolio
                    from modules.etf_workspace.daily_plan_generator import load_report
                except ModuleNotFoundError:
                    import modules.etf_workspace.portfolio_signal_policy as portfolio
                    from modules.etf_workspace.daily_plan_generator import load_report
                registry=store._read()
                quotes={p['config']['symbol']:markets.get(p['id'],({},{}))[0].get('etf') for p in active}
                opening_halts={}
                if now.strftime('%H:%M')<'10:30':
                    for item in active:
                        proof=verified_opening_resume(item['config'],now.date(),now)
                        if proof:
                            opening_halts[item['config']['symbol']]=proof
                generated=load_report(store.runtime,now.date())
                ready=generated.get('status')=='complete' and generated.get('analysis_id')==cfg.get('analysis_id')
                open_t=any(monitor.load_state(store.context(p)).get('position') for p in registry['plans'])
                report=portfolio.assess(cfg,state,account_view(store,registry),quotes,now,analysis_ready=ready,
                                        open_t=open_t,sellable=sellable_quantities(store,registry,now),
                                        opening_halts=opening_halts)
            else:
                report = (monitor.assess(feeds, state, cfg, now) if plan in active else {"status": "plan_not_active", "events": []})
            if not state.get("position") and any(other.get("has_position") and other["id"] != plan["id"] and other["config"]["symbol"] == cfg["symbol"] for other in plans):
                report.update(status='older_position_open',events=[e for e in report.get('events',[]) if e['kind']=='PORTFOLIO_RISK_REVIEW'])
            guard=None
            if not core and not state.get("position") and plan in active and monitor.market_open(now):
                try:
                    guard = live_guard(store, store._read(), cfg, markets, now)
                except (ValueError, OSError, KeyError):
                    guard = {"allowed":False,"reason":"账户或盘前分析记录异常，禁止新增入场"}
                if guard is not None:
                    report["portfolio_risk"] = guard
                    if not guard["allowed"]:
                        report['underlying_status']=report['status']
                        report['blocked_candidates']=report.get('blocked_candidates',[])+[{'side':'long' if e['kind']=='BUY_T' else 'short','quantity':0,'actionable':False,'reason':guard['reason']} for e in report['events'] if e['kind'] in ('BUY_T','SELL_T')]
                        report.update(status="analysis_observe" if guard.get('category')=='analysis_observe' else "portfolio_blocked", events=[])
                    else:
                        report["events"] = [e for e in report["events"] if e["kind"] not in ("BUY_T", "SELL_T") or ("long" if e["kind"]=="BUY_T" else "short") in guard["allowed_sides"]]
            entry_risk_policy.confirm_portfolio(report,guard)
            if report.get('gap_check'):
                latest_replan=monitor.storage.read_document(store.runtime/'analysis'/cfg['plan_date']/'intraday'/cfg['symbol']/'latest.json',{})
                report['intraday_replan_status']={k:latest_replan.get(k) for k in ('status','message','started_at','finished_at','attempts','revision')}
            report.update(plan_id=plan["id"], plan_revision=plan["revision"], fetch_errors=errors,
                          notification_channel=channel)
            for candidate in report.get('wyckoff',{}).get('candidates',[]):
                guard=report.get('portfolio_risk')
                candidate['gates']['portfolio_checked']=bool(guard and guard.get('allowed') and candidate['side'] in guard.get('allowed_sides',[]))
                candidate['blocked_by']=[key for key,value in candidate['gates'].items() if not value]
                candidate['actionable']=not candidate['blocked_by']
            if state.get("position") and now.strftime("%H:%M") >= "15:00":
                report["events"].append(monitor.event("UNRESOLVED_POSITION", "已闭市但仍有登记T仓，请人工核对", state["position"]["quantity"]))
            if monitor.market_open(now) and plan in active:
                observer_documents={}
                if core:
                    try:
                        from modules.etf_workspace.intraday_observer_coordinator import attach
                    except ModuleNotFoundError:
                        from modules.etf_workspace.intraday_observer_coordinator import attach
                    try:observer_documents=attach(store,store._read(),latest,report,feeds.get('etf'),now)
                    except (ValueError,KeyError,TypeError,OSError) as exc:
                        report['intraday_observer']={'status':'failed','mode':'research_observation','candidates':[],
                                                     'rejections':['observer_failed:'+type(exc).__name__]}
                try:
                    observer_documents.update(intraday_reversal_observer.attach(runtime, cfg, report, feeds, now))
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    report['intraday_reversal'] = {'version': intraday_reversal_observer.VERSION,
                                                  'status': 'failed', 'actionable': False,
                                                  'error': type(exc).__name__}
                archive_evaluation(runtime, cfg, report, feeds, state, now,documents=observer_documents)
            monitor.process_report(report, state, cfg, runtime, now, channel, False)
            monitor.save_state(runtime, state)
            monitor.storage.write_document(runtime / "snapshot.json", {"at":now.isoformat(), **report})
    summary = {"at": now.isoformat(), "published_plans": len(plans), "market_open": monitor.market_open(now)}
    print(json.dumps(summary), flush=True)
    return summary


def main():
    log = service_logging.setup("intraday")
    log.info("start argv=%s", service_logging.redact(" ".join(sys.argv[1:]), 300))
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=str(monitor.DEFAULT_CONFIG))
    p.add_argument("--runtime", default=str(monitor.DEFAULT_RUNTIME))
    p.add_argument("--notify", choices=["console", "desktop", "wecom", "feishu", "all"],
                   default=monitor.default_notification_channel("console"))
    p.add_argument("--once", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--plan")
    p.add_argument("--fill", choices=["buy", "sell"])
    p.add_argument("--quantity", type=int)
    p.add_argument("--price", type=float)
    p.add_argument("--keep-reduction", action="store_true")
    p.add_argument("--request-id", help="幂等操作编号（16—80字符）。重试同一成交时必须复用，相同编号不同参数会被拒绝")
    args = p.parse_args()
    store = PlanStore(args.runtime, args.config)
    if args.status:
        rows = []
        for plan in store.all():
            with monitor.locked(store.context(plan)):
                position = monitor.load_state(store.context(plan)).get("position")
            rows.append({"id": plan["id"], "status": plan["status"], "name": plan["config"].get("name"), "position": position})
        print(json.dumps({"plans": rows}, ensure_ascii=False, indent=2))
        return
    if args.fill or args.keep_reduction:
        if not args.plan:
            raise ValueError("多标的登记必须使用--plan指定日期与标的，或使用网页登记")
        plan = store.get(args.plan)
        if not args.keep_reduction and (args.quantity is None or args.price is None):
            raise ValueError("需提供实际成交价格和份额")
        payload = {"plan_id": plan["id"], "action": "keep_reduction" if args.keep_reduction else args.fill,
                   "_source": "cli"}
        if not args.keep_reduction:
            payload.update(quantity=args.quantity, price=args.price)
        if args.request_id is not None:
            payload["request_id"] = args.request_id
        try:
            from modules.etf_workspace import trading_fills
        except ModuleNotFoundError:
            import modules.etf_workspace.trading_fills as trading_fills
        # Same locked operation as the web dashboard: fact, idempotency record and
        # position are committed together; a failed audit copy never fakes failure.
        record = trading_fills.apply_fill(store, payload)
        print(json.dumps(record, ensure_ascii=False))
        return
    lock = (store.runtime / "runner.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        log.warning("runner lock busy runtime=%s", store.runtime)
        raise RuntimeError("此runtime目录已有计划监控进程，请勿重复启动") from exc
    log.info("monitor start notify=%s runtime=%s", args.notify, store.runtime)
    print("AI Invest 多标的计划监控已启动", flush=True)
    last_heartbeat = 0.0
    while True:
        try:
            summary = run_once(store, args.notify)
        except BaseException as exc:
            log.exception("cycle failed error=%s", service_logging.exception_text(exc))
            raise
        if args.once:
            log.info("once done %s", summary)
            return
        if time.monotonic() - last_heartbeat >= 600:
            log.info("heartbeat plans=%s market_open=%s", summary["published_plans"], summary["market_open"])
            last_heartbeat = time.monotonic()
        time.sleep(30)


if __name__ == "__main__":
    log = service_logging.setup("intraday")
    try:
        main()
    except KeyboardInterrupt:
        log.info("stopped by keyboard interrupt")
    except BaseException as exc:
        log.exception("runner failed error=%s", service_logging.exception_text(exc))
        raise
