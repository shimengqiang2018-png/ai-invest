"""Render today's tail-session trading signals as a Feishu markdown message.

Pure formatting only: this module never reads credentials, performs I/O, or
sends anything. The caller is responsible for dispatching the returned string
via ``notification_dispatch.send_markdown``.
"""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import html

STATUS_LABELS = {
    'not_started': '等待首次尾盘扫描', 'preparing': '行情准备中',
    'ready': '数据就绪，等待规则时点', 'running': '尾盘信号计算中',
    'signals': '已生成当天尾盘信号', 'no_signal': '按规则无通过候选',
    'data_unavailable': '行情数据不可用', 'partial': '数据覆盖不完整',
    'expired': '信号已过期', 'market_closed': '当前休市',
    'failed': '尾盘信号生成失败',
}
DELIVERY_LABELS = {
    'pending': '等待飞书受理', 'sent': '飞书已受理（非成交确认）', 'failed': '发送失败',
    'unknown': '受理未确认，请查看工作台', 'disabled': '通知未启用',
}
PLAN_LABELS = {
    'pending': '待人工决策', 'ready': '待人工决策', 'reference': '仅供参考',
    'manual': '待人工决策', 'none': '无参考计划', 'skip': '不生成计划',
    'needs_account_inputs': '待输入账户资金测算仓位', 'sized': '已测算条件仓位',
    'no_trade': '不形成仓位',
}


def _clean(value, default='—'):
    if value is None:
        return default
    text = str(value).strip().replace('\r', ' ').replace('\n', ' ')
    return html.escape(text, quote=False) if text else default


def _num(value, digits=2):
    if value is None or value == '':
        return '—'
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            return '—'
        return format(number.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP), f'.{digits}f')
    except (InvalidOperation, TypeError, ValueError):
        return '—'


def _pct(value):
    number = _num(value)
    return number + '%' if number != '—' else number


def _time(value):
    if not value:
        return '—'
    return str(value).replace('T', ' ')[:19]


def _coverage_line(coverage):
    cov = coverage if isinstance(coverage, dict) else {}
    return ('覆盖：目标 {target} 只 · 有效报价 {quote} 只 · 需分钟线 {need} 只 · 完整 {done} 只'.format(
        target=_clean(cov.get('target_stocks')), quote=_clean(cov.get('quote_stocks')),
        need=_clean(cov.get('minute_required')), done=_clean(cov.get('minute_complete'))))


def _delivery_line(delivery):
    item = delivery if isinstance(delivery, dict) else {}
    status = _clean(item.get('status'), 'unknown')
    parts = ['通知受理回执请查看工作台，非成交确认'] if status == 'pending' else [f'通知：{DELIVERY_LABELS.get(status, status)}']
    if item.get('at'):
        parts.append(f'时间 {_time(item["at"])}')
    if item.get('reason'):
        parts.append(f'原因 {_clean(item["reason"])}')
    return ' · '.join(parts)


def _candidate_lines(candidates, cutoff):
    lines = []
    for index, row in enumerate(candidates, 1):
        if not isinstance(row, dict):
            continue
        code = _clean(row.get('code'))
        name = _clean(row.get('name'), '')
        industry = _clean(row.get('industry'), '')
        label = f'{code} {name}'.strip()
        if industry != '—':
            label += f'（{industry}）'
        lines.append(f'{index}. **{label}**')
        lines.append(f'   - 参考价 {_num(row.get("price"))} · 参考限价 {_num(row.get("limit_price"))} · 当日涨幅 {_pct(row.get("change_pct"))}')
        if row.get('current_price') is not None or row.get('quote_at'):
            lines.append(f'   - 最新报价 {_num(row.get("current_price"))} · 报价时点 {_time(row.get("quote_at"))}')
        lines.append(f'   - 量比 {_num(row.get("volume_ratio"))} · VWAP {_num(row.get("vwap"))}')
        structure = row.get('structure') if isinstance(row.get('structure'), dict) else {}
        support = _num(structure.get('support'))
        if structure:
            lines.append('   - 结构：{} 突破 → {} 回踩 → {} 确认；支撑 {}'.format(
                _clean(structure.get('breakout_time')),
                _clean(structure.get('retest_time')), cutoff, support))
        else:
            lines.append(f'   - 结构：明细数据不足；支撑 {support}')
        plan = row.get('trade_plan') if isinstance(row.get('trade_plan'), dict) else {}
        if plan:
            shares = plan.get('shares')
            share_text = f' · 参考 {_clean(shares)} 股' if shares not in (None, '') else ''
            plan_status = _clean(plan.get('status'), '待人工决策')
            lines.append(f'   - 参考计划：{PLAN_LABELS.get(plan_status, plan_status)}{share_text}（未成交，需人工决策）')
        lines.append('')
    return lines


def render(result, today=None):
    """Return a Chinese Feishu markdown summary of a ``live_tail`` status payload.

    ``today`` is optional and purely comparative: when supplied and the signal
    day differs, the message is flagged as a non-current historical result.
    No clock is read here, so the function stays deterministic.
    """
    data = result if isinstance(result, dict) else {}
    status = _clean(data.get('status'), 'unknown')
    day = _clean(data.get('day'))
    at = _time(data.get('at'))
    cutoff = _clean(data.get('cutoff'), '14:50')
    deadline = _clean(data.get('deadline'), '14:55')
    profile = _clean(data.get('profile'), 'enhanced')
    reason = data.get('reason')
    stale = status == 'expired' or data.get('current_day') is False or bool(today and day not in ('—', '') and day != str(today))

    suffix = '（已过期）' if stale else ''
    lines = [f'## 当天尾盘交易信号{suffix}', '']
    lines.append(f'信号日 {day} · 生成时点 {at} · 规则 {profile}')
    lines.append(f'规则时点 {cutoff} 确认 · 决策截止 {deadline} · 买入有效至当日 {deadline}（北京时间，过时作废）')
    lines.append('')
    if stale:
        lines.append(f'<font color="warning">⚠ 过期或非当天历史结果（信号日 {day}）：不可作为当前交易信号，仅供复盘参考。</font>')
        lines.append('')

    if status == 'data_unavailable':
        lines.append('<font color="warning">⚠ 行情数据不可用，已停止判断，本次不生成信号。</font>')
        lines.append(f'原因：{_clean(reason, "未提供")}')
    elif status == 'no_signal':
        lines.append(f'按规则无通过候选：本次 {cutoff} 截面未筛选出满足条件的标的，不生成买入指令。')
        if reason:
            lines.append(f'说明：{_clean(reason)}')
    elif status == 'failed':
        lines.append(f'<font color="warning">⚠ 尾盘信号生成失败：{_clean(reason, "原因未提供")}</font>')
    elif status == 'partial':
        lines.append('<font color="warning">⚠ 数据覆盖不完整：结果仅供参考，不可作为当天完整信号。</font>')
        if reason:
            lines.append(f'说明：{_clean(reason)}')
    elif status == 'market_closed':
        lines.append('当前休市，无当天实时尾盘信号。')
        if reason:
            lines.append(f'说明：{_clean(reason)}')
    elif status in ('not_started', 'preparing', 'ready', 'running'):
        lines.append(STATUS_LABELS.get(status, status) + (f'：{_clean(reason)}' if reason else '。'))
    elif status == 'signals':
        lines.append(STATUS_LABELS[status] + '。')
    else:
        lines.append(f'状态：{STATUS_LABELS.get(status, status)}')
        if reason:
            lines.append(f'说明：{_clean(reason)}')
    lines.append('')

    candidates = data.get('candidates')
    candidates = candidates if isinstance(candidates, list) else []
    if candidates:
        lines.append(f'{"历史候选" if stale else "入选"} {len(candidates)} 只（{"已失效，不可执行" if stale else "参考，非成交"}）：')
        lines.append('')
        lines.extend(_candidate_lines(candidates, cutoff))
    elif status == 'signals':
        lines.append('本次无候选明细（请核对数据）。')
        lines.append('')

    if data.get('context_note'):
        lines.append(_clean(data['context_note']))
    if isinstance(data.get('industry'), dict) and data['industry'].get('status') == 'cached':
        lines.append('行业分类：沿用' + _clean(data['industry'].get('age_days')) + '日前已校验快照；官方当日刷新未确认')
    lines.append(_coverage_line(data.get('coverage')))
    lines.append(_delivery_line(data.get('delivery')))
    lines.append('')
    lines.append('> 以上为规则筛选信号，非实际成交，未自动下单；需人工核验盘口与资金后决策。不承诺收益；未提供账户资金时不生成参考股数。')
    return '\n'.join(lines).strip()
