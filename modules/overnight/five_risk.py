"""Conditional plans and conservative 5m exit estimates for manual research.

Pure functions: no account lookup, orders, notifications or market-data access.
A reference price never establishes an entry. Even after a caller supplies a
confirmed/modelled entry, OHLC exits are estimates, not guaranteed executions.
"""
from datetime import date
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
import re

D = Decimal
CENT = D('.01')
LOT = 100
NOTE = ('研究参数尚未验证收益；参考价不是成交价。跳空、涨跌停、流动性、滑点及费用'
        '可能使实际亏损超过计划预算；收盘后5分钟高低价不能保证盘中可成交。')
MARKS = tuple(f'{m//60:02d}:{m%60:02d}' for base in (570, 780)
              for m in range(base + 5, base + 121, 5))


def _number(value, *, positive=False):
    if isinstance(value, bool):
        raise ValueError('boolean is not a financial value')
    try:
        value = D(str(value))
    except Exception as exc:
        raise ValueError('invalid numeric value') from exc
    if not value.is_finite() or value < 0 or positive and value <= 0:
        raise ValueError('numeric value must be finite and nonnegative')
    return value


def _price(value):
    value = _number(value, positive=True)
    if value != value.quantize(CENT):
        raise ValueError('prices must use cent ticks')
    return value


def _fraction(value):
    value = _number(value)
    if value > 1:
        raise ValueError('fraction must lie in [0,1]')
    return value


def _clock(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{2}:\d{2}', value):
        raise ValueError('time must be HH:MM')
    hour, minute = map(int, value.split(':'))
    if hour > 23 or minute > 59:
        raise ValueError('invalid clock time')
    return hour * 60 + minute


def _money(value):
    return format(value.quantize(CENT, rounding=ROUND_HALF_UP), 'f')


def _fee(notional, rate, minimum):
    return D(_money(max(notional * rate, minimum))) if notional else D(0)


def build_plan(entry_price, support_price, *, equity=None, cash=None,
               risk_fraction='0.01', max_position_fraction='0.20',
               support_time=None, signal_time='14:50', take_profit_price=None,
               entry_fee_rate='0', exit_fee_rate='0', minimum_fee='0', symbol=None):
    """Size a conditional order from support observed by signal_time.

    ``support_time`` must be explicitly supplied; the caller must derive the
    support from bars available at that time, not from a later daily low.
    Account inputs are deliberately optional: absent inputs produce no size.
    Rates/minimum fee are caller research assumptions, not statutory fee quotes.
    No fixed take-profit is imposed; pass a predeclared level if studying one.
    """
    entry, support = _price(entry_price), _price(support_price)
    if support_time is None or _clock(support_time) > _clock(signal_time):
        raise ValueError('support must have been observed by signal time')
    if support >= entry:
        raise ValueError('support must be below the reference entry')
    risk, cap = _fraction(risk_fraction), _fraction(max_position_fraction)
    buy_rate, sell_rate = _fraction(entry_fee_rate), _fraction(exit_fee_rate)
    minimum = _number(minimum_fee)
    target = None if take_profit_price is None else _price(take_profit_price)
    if target is not None and target <= entry:
        raise ValueError('take-profit must exceed reference entry')
    equity = None if equity is None else _number(equity)
    cash = None if cash is None else _number(cash)
    distance = entry - support
    plan = {'status': 'needs_account_inputs', 'manual_only': True,
            'execution_status': 'unconfirmed', 'symbol': symbol,
            'entry_reference_price': _money(entry), 'stop_price': _money(support),
            'support_observed_at': support_time, 'signal_time': signal_time,
            'take_profit_price': None if target is None else _money(target),
            'risk_per_share': _money(distance), 'risk_fraction': str(risk),
            'max_position_fraction': str(cap), 'shares': None, 'notional': None,
            'risk_budget': None, 'planned_loss_at_stop': None,
            'entry_fee_estimate': None, 'exit_fee_estimate_at_stop': None,
            'entry_fee_rate': str(buy_rate), 'exit_fee_rate': str(sell_rate),
            'minimum_fee': str(minimum), 'risk_is_guaranteed': False,
            'parameter_status': 'research_unvalidated', 'note': NOTE}
    if equity is None or cash is None:
        plan['reason'] = '请提供尾盘股票策略自身的净值和可用现金后再计算数量'
        return plan
    budget, capital_cap = equity * risk, min(cash, equity * cap)
    upper = min(int(capital_cap / entry / LOT), int(budget / distance / LOT))

    def affordable(lots):
        shares = lots * LOT
        notional = entry * shares
        buy = _fee(notional, buy_rate, minimum)
        sell = _fee(support * shares, sell_rate, minimum)
        return notional + buy <= capital_cap and distance * shares + buy + sell <= budget

    low, high = 0, upper
    while low < high:
        middle = (low + high + 1) // 2
        if affordable(middle):
            low = middle
        else:
            high = middle - 1
    shares = low * LOT
    notional = entry * shares
    buy = _fee(notional, buy_rate, minimum)
    sell = _fee(support * shares, sell_rate, minimum)
    plan.update(status='ready' if shares else 'no_position', shares=shares,
                notional=_money(notional), risk_budget=_money(budget),
                planned_loss_at_stop=_money(distance * shares + buy + sell),
                entry_fee_estimate=_money(buy), exit_fee_estimate_at_stop=_money(sell),
                reason='条件计划，等待确认实际成交' if shares else '现金、仓位上限或风险预算不足一手')
    return plan


def _bars(rows, next_day, symbol):
    output = []
    for row in rows:
        label = row.get('time', '')
        day = row.get('date', row.get('day'))
        if isinstance(label, str) and len(label) == 17 and label.isdigit():
            if label[12:] != '00000' or label[:8] != next_day.replace('-', ''):
                raise ValueError('wrong bar timestamp')
            label = label[8:10] + ':' + label[10:12]
        if day != next_day or label not in MARKS:
            raise ValueError('wrong next-session date or interval')
        if symbol is not None and row.get('code') != symbol:
            raise ValueError('wrong exit symbol')
        values = {k: _number(row[k]) for k in ('open', 'high', 'low', 'close', 'volume')}
        zero = values['volume'] == 0 and all(values[k] == 0 for k in ('open', 'high', 'low', 'close'))
        if not zero and not (0 < values['low'] <= min(values['open'], values['close'])
                            <= max(values['open'], values['close']) <= values['high']):
            raise ValueError('invalid exit OHLC')
        output.append({'time': label, **values})
    labels = [r['time'] for r in output]
    if labels != sorted(set(labels)):
        raise ValueError('duplicate or unsorted exit bars')
    return output


def evaluate_exit(plan, bars, *, entry_day, next_day, confirmed_entry_price=None,
                  filled_shares=None, tradable=None, lower_limit=None, upper_limit=None,
                  scheduled_exit_time=None, slippage_rate='0', max_participation='0.10'):
    """Estimate a next-session sell using only explicit confirmed/modelled entry.

    ``next_day`` must come from the caller's verified exchange calendar. Both
    actual/modelled entry price and actual/modelled filled quantity are required.
    Stop wins when a bar touches both thresholds. A gap below stop uses the
    worse open, not the stop. Zero-volume/locked-limit/capacity-constrained bars
    do not establish a fill; a triggered stop remains pending for a later bar.

    A scheduled time exit uses the first bar *opening* at/after that clock time,
    not a retrospectively observed same-bar close. Returned fills remain OHLC
    research estimates, never confirmed exchange executions.
    """
    entry_day, next_day = date.fromisoformat(entry_day), date.fromisoformat(next_day)
    if next_day <= entry_day:
        raise ValueError('A-share next-session exits cannot occur on entry day')
    base = {'status': 'awaiting_entry_confirmation', 'manual_only': True,
            'is_actual_trade': False, 'assumed_fill': False, 'exit_price': None,
            'reason': '参考限价不能证明已买入', 'note': NOTE, 'blocked_events': []}
    if confirmed_entry_price is None or filled_shares is None:
        return base
    entry = _price(confirmed_entry_price)
    shares = _number(filled_shares, positive=True)
    if shares != shares.to_integral_value():
        raise ValueError('filled shares must be integer')
    stop = _price(plan['stop_price'])
    target = None if plan.get('take_profit_price') is None else _price(plan['take_profit_price'])
    slip, participation = _fraction(slippage_rate), _fraction(max_participation)
    if participation <= 0 or slip >= 1:
        raise ValueError('participation must be positive and slippage below one')
    lower = None if lower_limit is None else _price(lower_limit)
    upper = None if upper_limit is None else _price(upper_limit)
    if lower is not None and upper is not None and lower >= upper:
        raise ValueError('invalid price limits')
    deadline = None if scheduled_exit_time is None else _clock(scheduled_exit_time)
    base.update(filled_shares=int(shares), confirmed_entry_price=_money(entry))
    if tradable is None:
        return {**base, 'status': 'data_unavailable', 'reason': '缺少次日可交易状态'}
    if tradable is not True:
        return {**base, 'status': 'blocked', 'reason': '次日停牌或不可交易，持仓不能按参考价卖出'}
    values = _bars(bars, next_day.isoformat(), plan.get('symbol'))
    if not values or values[0]['time'] != MARKS[0]:
        return {**base, 'status': 'data_unavailable', 'reason': '缺少次日首根5分钟行情'}
    if any(bar['volume'] > 0 and (
            lower is not None and bar['low'] < lower or
            upper is not None and bar['high'] > upper) for bar in values):
        return {**base, 'status': 'data_unavailable', 'reason': '分钟价格与当日涨跌停价格矛盾'}
    labels = [r['time'] for r in values]
    missing = sorted(set(MARKS[:MARKS.index(labels[-1]) + 1]) - set(labels))
    if missing:
        return {**base, 'status': 'data_unavailable', 'reason': '次日5分钟行情不连续', 'missing': missing}
    pending_stop = False
    for bar in values:
        # The end label 09:35 represents an opening at 09:30, not at 09:35.
        at_open = _clock(bar['time']) - 5
        stop_hit = bar['volume'] > 0 and bar['low'] > 0 and bar['low'] <= stop
        target_hit = bar['volume'] > 0 and target is not None and bar['high'] >= target
        scheduled = deadline is not None and at_open >= deadline
        if not (pending_stop or stop_hit or target_hit or scheduled):
            continue
        is_stop = pending_stop or stop_hit
        reason = ('delayed_stop' if pending_stop else 'gap_stop' if bar['open'] <= stop
                  else 'stop_first_same_bar' if target_hit else 'stop') if is_stop else (
                      'take_profit' if target_hit else 'scheduled_exit')
        blocked = None
        if not bar['volume']:
            blocked = 'no_traded_volume'
        elif bar['volume'] * participation < shares:
            blocked = 'participation_limit'
        elif bar['low'] == bar['high'] and (
                lower is None or upper is None or bar['low'] in (lower, upper)):
            blocked = 'locked_or_unverified_price_limit'
        if blocked:
            base['blocked_events'].append({'time': bar['time'], 'reason': blocked, 'trigger': reason})
            pending_stop |= is_stop
            continue
        if is_stop:
            reference = bar['open'] if pending_stop or bar['open'] <= stop else stop
        elif target_hit:
            reference = max(target, bar['open'])
        else:
            reference = bar['open']
        estimated = (reference * (1 - slip)).quantize(CENT, rounding=ROUND_FLOOR)
        estimated = max(estimated, bar['low'], lower or D(0))
        if not is_stop and target_hit:
            # A take-profit limit is not allowed to fill below its own limit.
            estimated = max(estimated, target)
        estimated = min(estimated, bar['high'])
        gross = (estimated - entry) * shares
        rate = _fraction(plan.get('exit_fee_rate', '0'))
        minimum = _number(plan.get('minimum_fee', '0'))
        return {**base, 'status': 'exit_estimate', 'reason': reason, 'assumed_fill': True,
                'exit_price': _money(estimated), 'bar_end': bar['time'],
                'gross_pnl_estimate': _money(gross),
                'sell_fee_estimate': _money(_fee(estimated * shares, rate, minimum)),
                'entry_outside_reference_plan': entry <= stop or target is not None and entry >= target}
    return {**base, 'status': 'unfilled' if base['blocked_events'] else 'hold',
            'reason': '触发后暂无可建模成交的5分钟线' if base['blocked_events'] else '观察窗口内尚未触发退出',
            'stop_pending': pending_stop, 'last_observed': values[-1]['time']}
