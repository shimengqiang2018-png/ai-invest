"""Command-line entry point for mainboard market data."""

import argparse
from datetime import date, datetime
import json
import logging
from pathlib import Path
import sys
import time

from tools.trading_calendar import trading_day

from . import data, runtime

from tools import service_logging


def iso_date(value):
    """argparse 的日期类型：只接受 ISO 日期，不接受时间部分。"""
    return date.fromisoformat(value).isoformat()


def _result_summary(result):
    """One-line, log-safe summary of a command result."""
    if not isinstance(result, dict):
        return service_logging.redact(result, 160)
    parts = []
    for key in ("status", "day", "reason", "available", "stocks",
                "rows", "usable_stocks"):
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
    parser = argparse.ArgumentParser(description="沪深主板行情采集与归档")
    parser.add_argument("--db", default=runtime.db_path())
    commands = parser.add_subparsers(dest="command", required=True)
    monitor = commands.add_parser("monitor-five", help="独立5分钟盘中价格/量能观察，无通知")
    monitor.add_argument("--history-root", type=Path)
    monitor.add_argument("--state-root", type=Path)
    monitor.add_argument("--prepare-only", action="store_true")
    collect = commands.add_parser("collect-one", help="近期1分钟低频增量采集，无交易信号")
    collect.add_argument("--history-root", type=Path)
    collect.add_argument("--state-root", type=Path)
    collect.add_argument("--seed-recent", action="store_true", help="休市时初始化近期历史，不作为实时行情")
    collect.add_argument("--sync-strategy", action="store_true", help="将已验证观察记录导入行情库，不提升全池完整性标记")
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
    commands.add_parser("status", help="数据覆盖与采集状态")
    args = parser.parse_args()
    log = logging.getLogger("ai_invest.overnight")
    now = datetime.now(runtime.CN)
    today = now.date().isoformat()
    day = getattr(args, "day", None) or today
    command = args.command
    log.info("command=%s day=%s db=%s", command, day, args.db)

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
            result = runtime.dashboard_status(conn)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False, default=str))
    log.info("%s done %s", command, _result_summary(result))


if __name__ == "__main__":
    main()
