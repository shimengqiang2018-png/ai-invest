"""Command-line entry point for the overnight strategy."""

import argparse
from datetime import date, datetime
import json
import logging
from pathlib import Path
import sys
import time

from tools.trading_calendar import trading_day

from . import data, runtime, strategy, five_minute, latest_universe

from tools import service_logging


def iso_date(value):
    """argparse 的日期类型：只接受 ISO 日期，不接受时间部分。"""
    return date.fromisoformat(value).isoformat()


def _result_summary(result):
    """One-line, log-safe summary of a command result."""
    if not isinstance(result, dict):
        return service_logging.redact(result, 160)
    parts = []
    for key in ("status", "day", "reason", "available", "stocks", "candidates",
                "rows", "signals", "usable_stocks"):
        if key not in result:
            continue
        value = result[key]
        if isinstance(value, (list, tuple, dict)):
            value = len(value)
        parts.append("%s=%s" % (key, service_logging.redact(value, 120)))
    return " ".join(parts) or "ok"


def main():
    """Process entry point: install file logging, then run one command."""
    log = service_logging.setup("overnight")
    started = time.monotonic()
    log.info("start argv=%s", service_logging.redact(" ".join(sys.argv[1:]), 300))
    try:
        _run()
    except SystemExit as exc:
        log.info("exit code=%s elapsed=%.2fs", exc.code, time.monotonic() - started)
        raise
    except BaseException as exc:
        log.exception("failed error=%s elapsed=%.2fs",
                      service_logging.exception_text(exc), time.monotonic() - started)
        raise
    else:
        log.info("done elapsed=%.2fs", time.monotonic() - started)


def _run():
    """命令行总入口。

    命令分三类：
    * 观察类（quotes-live / collect-one / monitor-five / scan-five）：只读公开行情，
      不发通知、不下单；
    * 生产类（live-tail / update / import-session）：使用各自的 worker lock 与时点校验；
    * 研究类（scan / status / backtest）：只读数据库，不做任何网络请求。
    """
    parser = argparse.ArgumentParser(description="沪深主板尾盘隔夜策略")
    parser.add_argument("--db", default=runtime.db_path())
    commands = parser.add_subparsers(dest="command", required=True)
    manual = commands.add_parser("scan", help="手动选股")
    manual.add_argument("--day", type=iso_date)
    manual.add_argument("--universe-mode", choices=("latest", "pit"), default="latest")
    manual.add_argument("--variant", choices=("A", "B", "C"), default="C")
    five = commands.add_parser("scan-five", help="独立5分钟观察版，仅手动扫描")
    five.add_argument("--day", type=iso_date, required=True)
    five.add_argument("--history-root", type=Path)
    five.add_argument("--profile", choices=("baseline", "enhanced"), default="baseline")
    live = commands.add_parser("live-tail", help="当天尾盘5分钟增强信号，非自动下单")
    live.add_argument("--phase", choices=("prepare", "capture", "signal"), default="signal")
    live.add_argument("--history-root", type=Path)
    live.add_argument("--state-root", type=Path)
    live.add_argument("--no-notify", action="store_true", help="只验证/落库，不发送通知")
    monitor = commands.add_parser("monitor-five", help="独立5分钟盘中价格/量能观察，无通知")
    monitor.add_argument("--history-root", type=Path)
    monitor.add_argument("--state-root", type=Path)
    monitor.add_argument("--prepare-only", action="store_true")
    collect = commands.add_parser("collect-one", help="近期1分钟低频增量采集，无交易信号")
    collect.add_argument("--history-root", type=Path)
    collect.add_argument("--state-root", type=Path)
    collect.add_argument("--seed-recent", action="store_true", help="休市时初始化近期历史，不作为实时行情")
    collect.add_argument("--sync-strategy", action="store_true", help="将已验证观察记录导入策略库，不提升全池完整性标记")
    collect.add_argument("--prefer-amount", action="store_true", help="优先采集提供真实成交额的来源")
    quotes = commands.add_parser("quotes-live", help="多源实时快照，目标5秒轮询，无交易或预测输出")
    quotes.add_argument("--history-root", type=Path)
    quotes.add_argument("--state-root", type=Path)
    quotes.add_argument("--once", action="store_true")
    refresh = commands.add_parser("update", help="盘后更新")
    refresh.add_argument("--day", type=iso_date)
    daily_source = refresh.add_mutually_exclusive_group()
    daily_source.add_argument("--archive", type=Path, help="从已有通达信官方 ZIP 更新")
    daily_source.add_argument("--baostock-csv", type=Path, help="从 BaoStock 全市场日线 CSV 更新")
    ingest = commands.add_parser("import-session", help="导入带时点股票池的分钟数据")
    ingest.add_argument("file", type=Path)
    commands.add_parser("status", help="数据覆盖和信号历史")
    replay = commands.add_parser("backtest", help="历史回放和样本外验证")
    replay.add_argument("--start", type=iso_date, required=True)
    replay.add_argument("--end", type=iso_date, required=True)
    replay.add_argument("--split", type=iso_date, required=True)
    replay.add_argument("--universe-mode", choices=("latest", "pit"), default="latest")
    replay.add_argument("--capital", type=float, default=100000)
    replay.add_argument("--variant", choices=("A", "B", "C", "all"), default="all")
    args = parser.parse_args()
    log = logging.getLogger("ai_invest.overnight")
    now = datetime.now(runtime.CN)
    today = now.date().isoformat()
    day = getattr(args, "day", None) or today
    command = args.command
    log.info("command=%s day=%s variant=%s universe=%s db=%s", command, day,
             getattr(args, "variant", "-"), getattr(args, "universe_mode", "-"), args.db)

    if command == "quotes-live":
        import threading
        from . import live_quotes
        stop = threading.Event()
        live_quotes.install_signals(stop)
        log.info("quotes-live start once=%s", args.once)
        result = live_quotes.run(args.history_root, args.state_root, args.once, stop)
        log.info("quotes-live stop %s", _result_summary(result))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return

    if command == "collect-one":
        from . import collect_one
        log.info("collect-one start seed_recent=%s", args.seed_recent)
        options = {'prefer_amount':True} if args.prefer_amount else {}
        result = collect_one.tick(args.history_root, args.state_root, now, args.seed_recent, **options)
        if args.sync_strategy:
            from .minute_bridge import sync_recent
            with runtime.worker_lock(args.db) as acquired:
                if acquired:
                    with runtime.database(args.db) as conn:
                        result['strategy_import'] = sync_recent(conn, args.state_root, args.history_root, now)
                else:
                    result['strategy_import'] = {'status':'worker_busy'}
        log.info("collect-one done %s", _result_summary(result))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return

    if command == "monitor-five":
        from . import monitor_five
        log.info("monitor-five start prepare_only=%s", args.prepare_only)
        result = (monitor_five.prepare(args.history_root, now) if args.prepare_only else
                  monitor_five.tick(args.history_root, args.state_root, now))
        log.info("monitor-five done %s", _result_summary(result))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return

    if command == "live-tail":
        from . import live_tail
        if args.phase == 'prepare':
            result=live_tail.prepare(args.history_root,args.state_root)
        elif args.phase == 'capture':
            result=live_tail.capture(args.history_root,args.state_root)
        else:
            from tools.notification_dispatch import send_markdown
            sender=None if args.no_notify else send_markdown
            result=live_tail.tick(args.history_root,args.state_root,notify=sender)
        log.info("live-tail phase=%s done %s",args.phase,_result_summary(result))
        print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
        return

    if command == "scan-five":
        from . import five_enhanced
        scanner = five_enhanced.scan if args.profile == "enhanced" else five_minute.scan
        result = scanner(day, args.history_root)
        log.info("scan-five done %s", _result_summary(result))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if command in {"update", "import-session"}:
        # 生产写入路径：先判交易日，再抢占 worker lock，最后统一记录成功/失败状态。
        if (command == "update" and day >= today
                and not trading_day(date.fromisoformat(day))):
            result = {"status": "market_closed", "day": day}
        else:
            with runtime.worker_lock(args.db) as acquired:
                if not acquired:
                    result = {"status": "worker_busy"}
                else:
                    with runtime.database(args.db) as conn:
                        try:
                            if command == "import-session":
                                result = data.import_session(
                                    conn, json.loads(args.file.read_text(encoding="utf-8")))
                            elif day > today or (day == today and now.strftime("%H:%M") < "15:30"):
                                # 收盘后数据在 15:30 之后才稳定，避免把盘中快照当成日线。
                                parser.error("当日盘后数据从北京时间15:30起更新")
                            else:
                                feed = data.import_feed(conn, day)
                                # Only the first scheduled attempt has a later retry.
                                early = not args.day and now.strftime("%H:%M") < "18:05"
                                result = data.update_daily(conn, day, args.archive, args.baostock_csv,
                                                           awaiting_publication=early)
                                if result["status"] != "pending_publication":
                                    from .archive_bridge import sync_daily_history
                                    result["history_sync"] = sync_daily_history(conn, day)
                                if feed is not None:
                                    result["feed"] = feed
                                runtime.save_status(conn, "update", now,
                                                    json.dumps(result, ensure_ascii=False, default=str))
                        except Exception as exc:
                            runtime.save_status(conn, command, now, f"{type(exc).__name__}: {exc}")
                            raise
    else:
        with runtime.database(args.db) as conn:
            if command == "scan":
                # latest 模式用最新股票名单做研究视图；pit 模式沿用数据库内时点股票池。
                conn.execute("BEGIN")
                result = (runtime.original_scan(conn, day, variant=args.variant) if args.universe_mode == "latest"
                          else strategy.scan(conn, day, args.variant))
            elif command == "status":
                result = runtime.dashboard_status(conn)
            else:
                from .backtest import backtest

                conn.execute("BEGIN")
                versions = "ABC" if args.variant == "all" else args.variant
                if args.universe_mode == "latest":
                    pool, stocks = latest_universe.load(now=now)
                    if not pool['available']:
                        raise ValueError(pool['reason'])
                    # 只把已有 session 的日期交给研究视图，避免凭空生成历史交易日。
                    days = [r[0] for r in conn.execute('SELECT day FROM main.sessions WHERE day<=?', (args.end,))]
                    with latest_universe.research_view(conn, stocks, days):
                        result = {variant: backtest(conn, args.start, args.end, args.split,
                                  capital=args.capital, variant=variant) for variant in versions}
                    for report in result.values():
                        report['universe'] = pool
                else:
                    result = {variant: backtest(conn, args.start, args.end, args.split,
                              capital=args.capital, variant=variant) for variant in versions}
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False, default=str))
    log.info("%s done %s", command, _result_summary(result))


if __name__ == "__main__":
    main()
