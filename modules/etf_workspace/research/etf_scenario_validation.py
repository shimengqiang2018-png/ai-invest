"""Reproducible OHLCV research simulation for independent ETF T scenarios."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
import hashlib
import json
from pathlib import Path

from modules.etf_workspace.research import etf_scenario_rules as rules

D = lambda value: Decimal(str(value))
HOLDINGS = {'sz159941': 6000, 'sh513290': 1900, 'sh512880': 8700, 'sh513310': 3900}
POLICY = {
    'maximum_quantity': 500,
    'risk_limit_yuan': '95',
    'cash_limit_yuan': '3750',
    'commission_rate': '0.00005',
    'minimum_commission_yuan': '0.2',
    'slippage_per_side': ['0.001', '0.002'],
    'maximum_rounds_per_day': 1,
    'scheduled_exit_bar_end': '14:45',
    'fill_assumption': 'next_bar_open_zero_boundary_latency_plus_adverse_slippage',
    'ambiguous_bar': 'stop_first',
    'vwap': 'observed_session_typical_price_volume_approximation',
    'capital_basis': 'standardized_T_incremental_not_whole_account_equity',
    'early_fraction': 0.7,
    'parameters_fitted': False,
}


class UnfinishedPosition(ValueError):
    """An entered trade still needs an actual executable exit observation."""

    def __init__(self, position):
        super().__init__('Accepted session did not reach scheduled exit')
        self.position = position


def settle_position(position, exit_price, exit_at, exit_reason):
    direction = 1 if position['side'] == 'long' else -1
    entry = D(position['entry'])
    quantity = position['quantity']
    gross = (exit_price - entry) * quantity * direction
    fees = fee(entry, quantity) + fee(exit_price, quantity)
    net = gross - fees
    return {**position, 'exit': str(exit_price), 'exit_at': exit_at,
            'exit_reason': exit_reason, 'fees': str(fees),
            'gross_after_slippage': str(gross), 'net': str(net),
            'return_on_entry': str(net / (entry * quantity))}


def fee(price, quantity):
    return max(D('0.2'), D(price) * quantity * D('0.00005'))


def slots(day, first='09:35'):
    result = []
    for start, end in (('09:35', '11:30'), ('13:05', '15:00')):
        current = datetime.fromisoformat(day + 'T' + start + ':00+08:00')
        last = datetime.fromisoformat(day + 'T' + end + ':00+08:00')
        while current <= last:
            if current.strftime('%H:%M') >= first:
                result.append(current.isoformat())
            current += timedelta(minutes=5)
    return result


def eligible_days(document):
    grouped = defaultdict(list)
    for bar in document['bars']:
        grouped[bar['at'][:10]].append(bar)
    accepted = {}
    rejected = {}
    late_dates = set(document.get('verified_late_start_dates', []))
    for day, bars in sorted(grouped.items()):
        actual = [bar['at'] for bar in bars]
        first = '10:35' if day in late_dates else '09:35'
        if actual != slots(day, first):
            rejected[day] = 'missing_or_duplicate_or_unscheduled_bars'
            continue
        valid = all(
            D(bar['volume']).is_finite() and D(bar['volume']) > 0 and
            all(D(bar[key]).is_finite() and D(bar[key]) > 0
                for key in ('open', 'high', 'low', 'close')) and
            bar['low'] <= min(bar['open'], bar['close']) <= max(bar['open'], bar['close']) <= bar['high']
            for bar in bars
        )
        if not valid:
            rejected[day] = 'invalid_or_zero_volume_ohlcv'
            continue
        accepted[day] = bars
    return accepted, rejected


def size_trade(entry, stop, side, holding, slippage, policy=None):
    policy = POLICY if policy is None else policy
    risk_limit = D(policy['risk_limit_yuan'])
    cash = D(policy['cash_limit_yuan'])
    exit_stop = stop - slippage if side == 'long' else stop + slippage
    quantity = min(policy['maximum_quantity'], holding // 100 * 100)
    while quantity >= 100:
        entry_fee = fee(entry, quantity)
        risk = abs(entry - exit_stop) * quantity + entry_fee + fee(exit_stop, quantity)
        if side == 'long':
            cash_ok = entry * quantity + entry_fee <= cash
        else:
            cash_ok = exit_stop * quantity + fee(exit_stop, quantity) <= cash + entry * quantity - entry_fee
        if cash_ok and risk <= risk_limit:
            return quantity, risk
        quantity -= 100
    return 0, D(0)


def simulate_day(bars, candidates, symbol, slippage, entry_delay_bars=1, policy=None):
    policy = POLICY if policy is None else policy
    if type(entry_delay_bars) is not int or entry_delay_bars < 1:
        raise ValueError('entry_delay_bars must be a positive integer')
    rejected = Counter()
    for candidate in candidates:
        confirmation_index = candidate['index']
        index = confirmation_index + entry_delay_bars
        if index >= len(bars):
            rejected['no_next_bar'] += 1
            continue
        confirmation = datetime.fromisoformat(bars[confirmation_index]['at'])
        bar_end = datetime.fromisoformat(bars[index]['at'])
        times = [datetime.fromisoformat(bar['at']) for bar in bars[confirmation_index:index+1]]
        if any(right-left != timedelta(minutes=5) for left,right in zip(times,times[1:])):
            rejected['next_bar_gap_or_lunch'] += 1
            continue
        entry_at = bar_end - timedelta(minutes=5)
        if entry_at.strftime('%H:%M') >= '14:20':
            rejected['entry_window'] += 1
            continue
        side = candidate['side']
        direction = 1 if side == 'long' else -1
        entry = D(bars[index]['open']) + slippage * direction
        rounding = ROUND_FLOOR if side == 'long' else ROUND_CEILING
        stop = D(candidate['stop']).quantize(D('0.001'), rounding=rounding)
        target = D(candidate['target']).quantize(D('0.001'), rounding=rounding)
        correct_sides = stop < entry < target if side == 'long' else target < entry < stop
        waiting = bars[confirmation_index+1:index]
        invalidated = any(
            D(bar['low']) <= stop or D(bar['high']) >= target if side == 'long'
            else D(bar['high']) >= stop or D(bar['low']) <= target
            for bar in waiting
        )
        if invalidated:
            rejected['setup_invalidated_during_entry_delay'] += 1
            continue
        raw_open = D(bars[index]['open'])
        raw_correct = stop < raw_open < target if side == 'long' else target < raw_open < stop
        if not correct_sides or not raw_correct:
            rejected['open_crossed_stop_or_target'] += 1
            continue
        quantity, risk = size_trade(entry, stop, side, HOLDINGS[symbol], slippage, policy=policy)
        if not quantity:
            rejected['cash_or_risk_or_base_lot'] += 1
            continue
        target_fill = target - slippage * direction
        target_net = (target_fill - entry) * quantity * direction - fee(entry, quantity) - fee(target_fill, quantity)
        if target_net <= 0:
            rejected['nonpositive_net_target'] += 1
            continue
        exit_price = None
        exit_reason = None
        exit_at = None
        for offset in range(index, len(bars)):
            bar = bars[offset]
            opening = D(bar['open'])
            # Entry bar's open happened before entry, so only later opens test gaps.
            if offset > index:
                gap_stop = opening <= stop if side == 'long' else opening >= stop
                gap_target = opening >= target if side == 'long' else opening <= target
                if gap_stop or gap_target:
                    exit_price = (opening if gap_stop else target) - slippage * direction
                    exit_reason = 'gap_stop' if gap_stop else 'gap_target'
                    exit_at = (datetime.fromisoformat(bar['at']) - timedelta(minutes=5)).isoformat()
                    break
            stop_hit = D(bar['low']) <= stop if side == 'long' else D(bar['high']) >= stop
            target_hit = D(bar['high']) >= target if side == 'long' else D(bar['low']) <= target
            if stop_hit or target_hit:
                exit_price = (stop if stop_hit else target) - slippage * direction
                exit_reason = 'ambiguous_stop_first' if stop_hit and target_hit else 'stop' if stop_hit else 'target'
                exit_at = bar['at']
                break
            if bar['at'][11:16] >= policy['scheduled_exit_bar_end']:
                exit_price = D(bar['close']) - slippage * direction
                exit_reason = 'scheduled_close_assumption'
                exit_at = bar['at']
                break
        position = {
            'day': bars[0]['at'][:10], 'side': side,
            'confirmation_at': bars[confirmation_index]['at'], 'entry_at': entry_at.isoformat(),
            'entry_bar_end': bars[index]['at'],
            'entry': str(entry), 'quantity': quantity,
            'stop': str(stop), 'target': str(target), 'risk': str(risk),
            'entry_notional': str(entry * quantity), 'reason': candidate['reason'],
            'exit_time_basis': 'bar_end_marker_for_intrabar_hits_not_exact_tick_time',
        }
        if exit_price is None:
            raise UnfinishedPosition(position)
        return settle_position(position, exit_price, exit_at, exit_reason), dict(rejected)
    return None, dict(rejected)


def metrics(daily):
    trades = [row['trade'] for row in daily if row['trade']]
    nets = [D(trade['net']) for trade in trades]
    total = sum(nets, D(0))
    winners = [value for value in nets if value > 0]
    losers = [value for value in nets if value < 0]
    equity = peak = maximum_drawdown = D(0)
    for row in daily:
        equity += D(row['net'])
        peak = max(peak, equity)
        maximum_drawdown = max(maximum_drawdown, peak - equity)
    count = len(nets)
    interval = None
    if count:
        z = 1.959963984540054
        probability = len(winners) / count
        denominator = 1 + z*z/count
        center = (probability + z*z/(2*count))/denominator
        half = z * (probability*(1-probability)/count + z*z/(4*count*count))**0.5/denominator
        interval = [max(0, center-half), min(1, center+half)]
    return {
        'sessions': len(daily), 'trades': count, 'wins': len(winners),
        'win_rate': len(winners)/count if count else None, 'win_rate_wilson95': interval,
        'net': str(total), 'net_per_trade': str(total/count) if count else None,
        'average_win': str(sum(winners, D(0))/len(winners)) if winners else None,
        'average_loss': str(sum(losers, D(0))/len(losers)) if losers else None,
        'profit_factor': str(sum(winners, D(0))/-sum(losers, D(0))) if losers else None,
        'T_incremental_realized_max_drawdown_yuan': str(maximum_drawdown),
        'return_on_entry_notional': str(total/sum((D(t['entry_notional']) for t in trades), D(0))) if count else None,
    }


def evaluate(document, scenario, slippage):
    days, rejected = eligible_days(document)
    dates = sorted(days)
    split_index = max(1, int(len(dates)*POLICY['early_fraction'])) if dates else 0
    daily = []
    rejections = Counter()
    for day, bars in days.items():
        candidates = rules.signals(bars, scenario)
        trade, failures = simulate_day(bars, candidates, document['symbol'], slippage)
        rejections.update(failures)
        daily.append({'day': day, 'net': trade['net'] if trade else '0', 'trade': trade, 'candidates': len(candidates)})
    return {
        'symbol': document['symbol'], 'scenario': scenario, 'slippage': str(slippage),
        'source': document['source'], 'observed_dates': dates,
        'excluded_days': rejected, 'verified_late_start_dates': document.get('verified_late_start_dates', []),
        'metrics': metrics(daily), 'early': metrics(daily[:split_index]), 'later': metrics(daily[split_index:]),
        'chronological_split': {'early_dates': dates[:split_index], 'later_dates': dates[split_index:], 'parameters_tuned': False},
        'rejections': dict(rejections), 'daily': daily,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data/intraday-validation-20261113'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cells = []
    inputs = []
    for path in sorted(args.data_dir.glob('*.json')):
        document = json.loads(path.read_text())
        if not isinstance(document, dict) or document.get('symbol') not in HOLDINGS or 'bars' not in document:
            continue
        raw_source = document.get('source', '')
        if not raw_source.startswith(('sina-five-minute', 'tencent-five-minute')):
            continue
        document['source'] = 'sina' if raw_source.startswith('sina') else 'tencent'
        inputs.append({'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'source': document['source'], 'symbol': document['symbol']})
        for scenario in rules.SCENARIOS:
            for slip in POLICY['slippage_per_side']:
                cells.append(evaluate(document, scenario, D(slip)))
    by_source = {}
    for source in sorted({cell['source'] for cell in cells}):
        base = [cell for cell in cells if cell['source']==source and cell['slippage']=='0.001']
        date_sets = [set(cell['observed_dates']) for cell in base]
        intersection = sorted(set.intersection(*date_sets)) if date_sets else []
        by_source[source] = {'common_all_symbols_dates': intersection, 'cells': [
            {'symbol': cell['symbol'], 'scenario': cell['scenario'], 'metrics': metrics([r for r in cell['daily'] if r['day'] in intersection])}
            for cell in base]}
    source_sensitivity = []
    for symbol in HOLDINGS:
        for scenario in rules.SCENARIOS:
            matching = {cell['source']: cell for cell in cells
                        if cell['symbol'] == symbol and cell['scenario'] == scenario
                        and cell['slippage'] == '0.001'}
            if set(matching) != {'sina', 'tencent'}:
                continue
            common = sorted(set(matching['sina']['observed_dates']) &
                            set(matching['tencent']['observed_dates']))
            aligned_daily = {source: {row['day']: row for row in cell['daily']
                                      if row['day'] in common}
                             for source, cell in matching.items()}
            differences = []
            for day in common:
                left = aligned_daily['sina'][day]['trade']
                right = aligned_daily['tencent'][day]['trade']
                signature = lambda trade: (trade['confirmation_at'], trade['side']) if trade else None
                if signature(left) != signature(right):
                    differences.append(day)
            source_sensitivity.append({
                'symbol': symbol, 'scenario': scenario, 'common_dates': common,
                'signal_disagreement_dates': differences,
                'metrics': {source: metrics(list(rows.values()))
                            for source, rows in aligned_daily.items()},
            })
    result = {
        'version': rules.VERSION, 'generated_at': datetime.now().astimezone().isoformat(),
        'policy': POLICY, 'parameters': rules.PARAMETERS, 'inputs': inputs,
        'trial_count': len(cells), 'cells': cells, 'source_sensitivity': source_sensitivity, 'common_dates_comparison': by_source,
        'limitations': [
            'Fixed, unoptimized research hypotheses. No demonstrated live profitability.',
            'Daily observations and competing scenarios are dependent. Wilson intervals are descriptive.',
            'Next-bar open assumes zero boundary latency plus modeled adverse slippage.',
            'Intrabar ordering is unknown. Stop-first resolves double hits conservatively.',
            'Scheduled 14:45 close is a fill assumption, not an observed executable order.',
            'Cash and holdings are reset independent research budgets per daily single round.',
            'T incremental performance excludes underlying base-position profit or loss.',
            'Later chronological slice is not an independently collected forward trading sample.',
            'Historical OHLCV lacks actual bid/ask spreads and market depth.',
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps({'output': str(args.output), 'trial_count': len(cells), 'inputs': len(inputs)}))

if __name__ == '__main__':
    main()
