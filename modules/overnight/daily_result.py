"""Independent, non-actionable daily receipt for every tail-selection outcome.

This job never invokes the scanner or modifies its signal/delivery ledgers.
It can report a crashed scanner, missing database or incomplete run. Retries
apply only to this historical summary, never to an unconfirmed buy message.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import html
import json
import logging
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from tools import service_logging
from tools.trading_calendar import trading_day

CN = ZoneInfo('Asia/Shanghai')
LOG = logging.getLogger('ai_invest.tail-daily-result')
START = '14:57:00'
LABELS = {'signals': '选股成功', 'no_signal': '无符合规则的股票',
          'partial': '数据不完整', 'data_unavailable': '数据异常，选股失败',
          'failed': '选股失败', 'expired': '未能在有效窗口完成选股',
          'market_closed': '休市'}


def _read(path):
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError('Expected a JSON object')
    return value


def build_report(directory, now=None):
    now = now or datetime.now(CN)
    directory = Path(directory)
    day = now.date().isoformat()
    report = {'day': day, 'at': now.isoformat(), 'status': 'failed',
              'reason': '今天未产生尾盘选股结果，任务可能未启动、被中断或未完成',
              'candidates': [], 'signal_receipts': {}, 'scan_at': None}
    try:
        if not trading_day(now.date()):
            return {**report, 'status': 'market_closed', 'reason': '交易所日历确认今天休市'}
    except ValueError:
        return {**report, 'reason': '交易日历未覆盖今天，不能确认选股任务是否应运行'}
    try:
        # mode=ro must not create a missing scanner database.
        with closing(sqlite3.connect((directory / 'signals.sqlite').resolve().as_uri() + '?mode=ro',
                                     uri=True, timeout=5)) as conn:
            # The 14:56 expiry check must not hide an earlier data failure.
            row = conn.execute("SELECT at,status,payload FROM runs WHERE day=? AND status!='expired' ORDER BY id DESC LIMIT 1",
                               (day,)).fetchone()
            if row is None:
                row = conn.execute('SELECT at,status,payload FROM runs WHERE day=? ORDER BY id DESC LIMIT 1', (day,)).fetchone()
            if row:
                result = json.loads(row[2])
                if not isinstance(result, dict) or result.get('day') != day:
                    raise ValueError('Invalid dated scanner result')
                status = row[1] if row[1] in LABELS else 'failed'
                report.update(status=status, scan_at=row[0],
                              reason=str(result.get('reason') or LABELS[status]))
                for code, payload in conn.execute('SELECT code,payload FROM signals WHERE day=? ORDER BY code', (day,)):
                    signal = json.loads(payload)
                    report['candidates'].append({'code': code, 'name': str(signal.get('name') or '')})
                report['signal_receipts'] = dict(conn.execute(
                    'SELECT code,status FROM signal_deliveries WHERE day=?', (day,)).fetchall())
                return report
    except (OSError, ValueError, sqlite3.Error, TypeError, AttributeError) as exc:
        report['reason'] = '选股记录无法核验：' + type(exc).__name__
    try:
        status = _read(directory / 'status.json')
        if status.get('day') == day and status.get('status') in ('failed', 'data_unavailable', 'partial'):
            report['reason'] += '；任务状态：' + str(status.get('reason') or status['status'])[:300]
    except (OSError, ValueError):
        pass
    return report


def render(report):
    clean = lambda value: html.escape(str(value), quote=False)
    lines = ['## 隔夜策略 · 每日尾盘选股结果', '',
             '日期：' + clean(report['day']),
             '结论：' + LABELS.get(report['status'], '选股失败'),
             '说明：' + clean(report['reason']),
             '最后扫描：' + clean(report.get('scan_at') or '没有当天扫描记录'),
             '汇总时间：' + clean(report['at'])]
    receipts = report.get('signal_receipts', {})
    candidates = report.get('candidates', [])
    if candidates:
        lines += ['', '当天曾产生的候选（历史汇总）：']
        for row in candidates:
            receipt = '飞书已受理' if receipts.get(row['code']) == 'sent' else '买入提示受理未确认'
            lines.append('- ' + clean(row['code']) + ' ' + clean(row['name']) + '；' + receipt)
    lines += ['', '**本消息仅汇总当天结果，已过买入有效期，不是新的买入提示。**',
              '详情：https://8.133.225.219/overnight']
    return '\n'.join(lines)


def _save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    os.replace(temporary, path)


@contextmanager
def _lock(path):
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            try:
                yield True
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _deliver(report, notify, previous, path):
    attempts = previous.get('attempts', 0)
    if not isinstance(attempts, int) or attempts < 0:
        attempts = 0
    record = {'day': report['day'], 'at': report['at'], 'report': report,
              'attempts': attempts + 1, 'status': 'sending'}

    def save():
        if path is not None:
            try:
                _save(path, record)
            except OSError as exc:
                LOG.error('daily receipt persistence unavailable type=%s', type(exc).__name__)

    save()
    try:
        reply = notify(render(report))
        if not isinstance(reply, dict) or reply.get('errcode') != 0 or 'feishu' not in reply.get('accepted_channels', []):
            raise RuntimeError('No Feishu acceptance receipt')
        record['status'] = 'sent'
        record['reason'] = '飞书已受理每日结果汇总'
    except (Exception, SystemExit) as exc:
        # A summary is non-actionable: safe to retry even after an ambiguous POST.
        record['status'] = 'retry_pending'
        record['reason'] = '汇总通知未确认，将重试：' + type(exc).__name__
        LOG.warning('daily receipt not accepted type=%s', type(exc).__name__)
    save()
    return record


def run(directory, notify, now=None):
    now = now or datetime.now(CN)
    if now.strftime('%H:%M:%S') < START:
        return {'status': 'waiting', 'reason': '等待14:57每日最终结果汇总'}
    directory = Path(directory)
    report = build_report(directory, now)
    outbox = directory / 'daily-results'
    try:
        outbox.mkdir(parents=True, exist_ok=True)
        lock = _lock(outbox / 'worker.lock')
        # Enter separately so a notification exception cannot trigger a second send.
        acquired = lock.__enter__()
    except OSError as exc:
        LOG.error('daily outbox unavailable type=%s', type(exc).__name__)
        return _deliver(report, notify, {}, None)
    try:
        if not acquired:
            return {'status': 'running'}
        path = outbox / (report['day'] + '.json')
        try:
            previous = _read(path)
        except (OSError, ValueError):
            previous = {}
        if previous.get('day') == report['day'] and previous.get('status') == 'sent':
            return {**previous, 'deduplicated': True}
        return _deliver(report, notify, previous, path)
    finally:
        lock.__exit__(None, None, None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-root', type=Path,
                        default=Path(os.environ.get('AI_INVEST_LIVE_TAIL_ROOT', '/var/lib/ai-invest-intraday/live-tail')))
    parser.add_argument('--dry-run', action='store_true', help='只预览，不落库、不发送')
    args = parser.parse_args()
    service_logging.setup('tail-daily-result')
    if args.dry_run:
        result = build_report(args.state_root)
    else:
        from tools.notification_dispatch import send_markdown
        result = run(args.state_root, send_markdown)
    print(json.dumps(result, ensure_ascii=False))
    if result.get('status') == 'retry_pending':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
