"""Preregistered weekly ETF cash portfolios with full holdings and order ledgers.

Research price-only daily OHLC execution assumptions. No tuning or live orders.
All financial accounting uses Decimal and all eight inputs share one calendar.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_FLOOR
import hashlib
import json
from pathlib import Path

D = lambda value: Decimal(str(value))
SYMBOLS = ('sz159941', 'sh513290', 'sh512880', 'sh513310')
SOURCES = ('sina', 'tencent')
INITIAL = D(76000)
FLOOR = D(60800)
MODELS = ('A', 'B', 'C')
SLIPPAGES = ('0.001', '0.002')


def commission(price, quantity):
    return max(D('.2'), price*quantity*D('.00005'))


def week_key(day):
    iso = date.fromisoformat(day).isocalendar()
    return iso.year, iso.week


def load_inputs(directory, preregister):
    prices = {}
    manifest = []
    date_sets = []
    for source in SOURCES:
        prices[source] = {}
        for symbol in SYMBOLS:
            path = directory/f'{symbol}.daily.{source}.json'
            raw = path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            registered = next(item for item in preregister['input_manifests'] if item['path'] == str(path))
            if sha != registered['sha256']:
                raise ValueError('Input differs from preregistration ' + str(path))
            document = json.loads(raw)
            if document.get('price_adjustment') != 'unadjusted_observed':
                raise ValueError('Raw observed price metadata required')
            rows = document['bars']
            by_date = {row['date']: row for row in rows}
            if len(by_date) != len(rows):
                raise ValueError('Duplicate daily date ' + str(path))
            for row in rows:
                values = [D(row[key]) for key in ('open', 'high', 'low', 'close')]
                if not all(value.is_finite() and value > 0 for value in values):
                    raise ValueError('Invalid daily price ' + str(path))
                opening, high, low, close = values
                if not low <= min(opening, close) <= max(opening, close) <= high:
                    raise ValueError('Invalid OHLC order ' + str(path))
            prices[source][symbol] = by_date
            date_sets.append(set(by_date))
            manifest.append({'path': str(path), 'sha256': sha, 'rows': len(rows)})
    common = sorted(set.intersection(*date_sets))
    if len(common) < 100:
        raise ValueError('Insufficient strict common calendar')
    union_within = set.union(*date_sets) & {day for dates in date_sets for day in dates
                                         if common[0] <= day <= common[-1]}
    missing = {}
    for source in SOURCES:
        for symbol in SYMBOLS:
            missing[source+'|'+symbol] = sorted(union_within-set(prices[source][symbol]))
    return prices, common, manifest, missing


def weekly_structure(common):
    grouped = defaultdict(list)
    for day in common:
        grouped[week_key(day)].append(day)
    weeks = list(grouped)
    # The first input week begins midweek at ETF inception and is excluded.
    complete_previous = []
    rebalances = {}
    for index, key in enumerate(weeks):
        first = grouped[key][0]
        if index > 1:
            complete_previous.append(grouped[weeks[index-1]][-1])
        if len(complete_previous) >= 13:
            rebalances[first] = list(complete_previous[-13:])
    eligible = [day for day in rebalances if day >= '2023-01-01' and common.index(day) >= 21]
    if not eligible:
        raise ValueError('Weekly and daily warmups unavailable')
    first = eligible[0]
    return first, {day: endpoints for day, endpoints in rebalances.items() if day >= first}


def target_weights(model, source_prices, common, index, endpoints):
    if not endpoints[-1] < common[index] or len(endpoints) != 13:
        raise ValueError('Completed weekly endpoint violation')
    momentum = {symbol: D(source_prices[symbol][endpoints[-1]]['close'])/
                D(source_prices[symbol][endpoints[0]]['close'])-1 for symbol in SYMBOLS}
    selected = sorted((symbol for symbol in SYMBOLS if momentum[symbol] > 0),
                      key=lambda symbol: (-momentum[symbol], symbol))[:2]
    weights = {symbol: D(0) for symbol in SYMBOLS}
    volatility = None
    if model == 'A':
        weights = {symbol: D('.2') for symbol in SYMBOLS}
    elif model == 'B':
        for symbol in selected:
            weights[symbol] = D('.4')
    elif selected:
        closes = common[index-21:index]
        if len(closes) != 21 or not closes[-1] < common[index]:
            raise ValueError('Strictly prior 20 daily return warmup unavailable')
        equal_returns = []
        for left, right in zip(closes, closes[1:]):
            equal_returns.append(sum((D(source_prices[s][right]['close'])/
                                     D(source_prices[s][left]['close'])-1 for s in selected), D(0))/len(selected))
        mean = sum(equal_returns, D(0))/20
        variance = sum(((value-mean)**2 for value in equal_returns), D(0))/19
        volatility = (variance*252).sqrt()
        exposure = min(D('.8'), D('.10')/volatility) if volatility > 0 else D('.8')
        for symbol in selected:
            weights[symbol] = exposure/len(selected)
    return weights, {'momentum_first_endpoint': endpoints[0], 'momentum_last_endpoint': endpoints[-1],
                     'weekly_endpoint_count': len(endpoints), 'momentum': {s: str(v) for s,v in momentum.items()},
                     'selected_positive_momentum': selected, 'annual_volatility_forecast': str(volatility) if volatility is not None else None,
                     'daily_covariance_last_input': common[index-1],
                     'weights': {s: str(v) for s,v in weights.items()}}


def period_metrics(rows, initial_nav):
    if not rows:
        return None
    peak = initial_nav
    maximum_dd = D(0)
    for row in rows:
        nav = D(row['nav'])
        peak = max(peak, nav)
        maximum_dd = max(maximum_dd, (peak-nav)/peak)
    return {'first': rows[0]['day'], 'last': rows[-1]['day'], 'sessions': len(rows),
            'start_nav': str(initial_nav), 'end_nav': rows[-1]['nav'],
            'net': str(D(rows[-1]['nav'])-initial_nav),
            'return': str(D(rows[-1]['nav'])/initial_nav-1),
            'daily_close_max_drawdown_fraction': str(maximum_dd),
            'minimum_close_nav': str(min(D(row['nav']) for row in rows)),
            'initial_60800_floor_breach_days': [row['day'] for row in rows if D(row['nav']) < FLOOR]}


def time_diagnostics(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['day'][:7]].append(row)
    monthly = []
    previous = INITIAL
    for month, selected in grouped.items():
        metrics = period_metrics(selected, previous)
        monthly.append({'month': month, 'boundary_month': month in (rows[0]['day'][:7], rows[-1]['day'][:7]),
                        **metrics})
        previous = D(selected[-1]['nav'])
    rolling = []
    for end in range(251, len(rows)):
        start = end-251
        before = D(rows[start-1]['nav']) if start else INITIAL
        rolling.append({'first': rows[start]['day'], 'last': rows[end]['day'],
                        'return': str(D(rows[end]['nav'])/before-1)})
    ordered = sorted((D(row['return']) for row in rolling))
    rolling_summary = {'windows': 0, 'status': 'fewer_than_252_sessions'}
    if ordered:
        middle = len(ordered)//2
        median = (ordered[middle-1]+ordered[middle])/2 if len(ordered) % 2 == 0 else ordered[middle]
        rolling_summary = {
            'windows': len(rolling), 'worst_return': str(ordered[0]), 'median_return': str(median),
            'best_return': str(ordered[-1]), 'overlapping_windows': True,
            'positive_fraction': sum(value > 0 for value in ordered)/len(ordered)}
    return {'monthly': monthly, 'monthly_positive_fraction': sum(D(m['return']) > 0 for m in monthly)/len(monthly),
            'monthly_count': len(monthly), 'worst_month': min(monthly, key=lambda item: D(item['return'])),
            'rolling_252': rolling, 'rolling_252_summary': rolling_summary}


def simulate(source_prices, common, first, rebalances, model, slip, weight_adjustment=None,
             buy_delay_sessions=1):
    if type(buy_delay_sessions) is not int or buy_delay_sessions < 1:
        raise ValueError('Buy delay must be a positive number of common sessions')
    cash = INITIAL
    holdings = {symbol: 0 for symbol in SYMBOLS}
    orders = []
    rows = []
    decision_rows = []
    cancellations = []
    costs = D(0)
    pending = None
    first_index = common.index(first)
    for index in range(first_index, len(common)):
        day = common[index]
        old_holdings = dict(holdings)
        day_orders = []
        terminal = index == len(common)-1
        prior_day = common[index-1]
        prior_prices = {s: D(source_prices[s][prior_day]['close']) for s in SYMBOLS}
        prior_nav = cash+sum((holdings[s]*prior_prices[s] for s in SYMBOLS), D(0))
        budgets = None
        phase = 'hold'
        if terminal:
            if pending:
                cancellations.append({'day': day, 'signal_day': pending['signal_day'], 'reason': 'terminal_no_purchase'})
            pending = None
            quantities = dict(holdings)
            phase = 'terminal_sell'
        elif day in rebalances:
            if pending:
                cancellations.append({'day': day, 'signal_day': pending['signal_day'], 'reason': 'new_week_sell_preempts_old_buy'})
            weights, diagnostics = target_weights(model, source_prices, common, index, rebalances[day])
            if weight_adjustment is not None:
                weights = weight_adjustment(prior_nav, dict(weights))
                if (set(weights) != set(SYMBOLS) or any(not v.is_finite() or v < 0 for v in weights.values())
                        or sum(weights.values(), D(0)) > D('.8')):
                    raise ValueError('Adjusted weights must be finite, nonnegative and at most 80% in total')
                diagnostics = {**diagnostics, 'weights': {s: str(v) for s, v in weights.items()}}
            targets = {s: int((prior_nav*weights[s]/prior_prices[s]/100).to_integral_value(rounding=ROUND_FLOOR))*100
                       for s in SYMBOLS}
            quantities = {s: max(0, holdings[s]-targets[s]) for s in SYMBOLS}
            buy_index = index+buy_delay_sessions
            buy_day = common[buy_index] if buy_index < len(common) else None
            pending = {'signal_day': day, 'buy_day': buy_day, 'weights': weights}
            phase = 'weekly_sell'
            decision_rows.append({'day': day, 'kind': phase, 'model': model,
                                  'NAV_known_at_prior_close': str(prior_nav), 'price_cutoff': prior_day,
                                  'frozen_target_quantities': targets, 'scheduled_buy_day': pending['buy_day'],
                                  **diagnostics})
        elif pending and day == pending['buy_day']:
            weights = pending['weights']
            deficits = {s: max(D(0), prior_nav*weights[s]-holdings[s]*prior_prices[s]) for s in SYMBOLS}
            total = sum(deficits.values(), D(0))
            scale = min(D(1), cash/total) if total > 0 else D(0)
            budgets = {s: deficits[s]*scale for s in SYMBOLS}
            if sum(budgets.values(), D(0)) > cash:
                raise ValueError('Frozen asset budgets exceed known available cash')
            phase = 'weekly_buy'
            quantities = {}
            for symbol in SYMBOLS:
                opening = D(source_prices[symbol][day]['open'])
                quantities[symbol] = int((budgets[symbol]/opening/100).to_integral_value(rounding=ROUND_FLOOR))*100
            decision_rows.append({'day': day, 'kind': phase, 'signal_day': pending['signal_day'],
                                  'price_and_cash_cutoff': prior_day, 'NAV_known_at_prior_close': str(prior_nav),
                                  'known_cash_before_any_open': str(cash),
                                  'frozen_weights': {s: str(w) for s,w in weights.items()},
                                  'frozen_cash_budgets': {s: str(v) for s,v in budgets.items()},
                                  'unallocated_cash': str(cash-sum(budgets.values(), D(0)))})
            pending = None
        else:
            quantities = {}
        side = 'buy' if phase == 'weekly_buy' else 'sell'
        for symbol in SYMBOLS:
            requested = quantities.get(symbol, 0)
            if not requested:
                continue
            raw_price = D(source_prices[symbol][day]['close']) if terminal else D(source_prices[symbol][day]['open'])
            direction = 1 if side == 'buy' else -1
            price = raw_price+slip*direction
            quantity = requested
            own_budget = budgets[symbol] if budgets is not None else None
            if side == 'buy':
                while quantity > 0 and price*quantity+commission(price, quantity) > own_budget:
                    quantity -= 100
            if side == 'sell' and quantity > old_holdings[symbol]:
                raise ValueError('Same-day acquired share would be sold')
            fee = commission(price, quantity) if quantity else D(0)
            before_cash = cash
            if side == 'buy':
                holdings[symbol] += quantity
                cash -= price*quantity+fee
            else:
                holdings[symbol] -= quantity
                cash += price*quantity-fee
            costs += fee+slip*quantity
            if cash < 0 or holdings[symbol] < 0:
                raise ValueError('Cash or share ledger went negative')
            order = {'id': str(len(orders)+1), 'day': day, 'symbol': symbol, 'side': side,
                     'requested_quantity': requested, 'filled_quantity': quantity,
                     'status': 'filled' if quantity == requested else 'partial_frozen_budget' if quantity else 'unfilled_frozen_budget',
                     'raw_price': str(raw_price), 'model_fill_price': str(price), 'fee': str(fee),
                     'slippage_cost': str(slip*quantity), 'basis': phase,
                     'frozen_individual_cash_budget': str(own_budget) if own_budget is not None else None,
                     'cash_before': str(before_cash), 'cash_after': str(cash),
                     'overnight_available_before_orders': old_holdings[symbol]}
            orders.append(order)
            day_orders.append(order['id'])
        nav = cash+sum((holdings[s]*D(source_prices[s][day]['close']) for s in SYMBOLS), D(0))
        rows.append({'day': day, 'cash': str(cash), 'holdings': dict(holdings), 'nav': str(nav),
                     'phase': phase, 'order_ids': day_orders,
                     'pending_buy_day': pending['buy_day'] if pending else None,
                     'cumulative_commission_and_slippage': str(costs)})
    yearly = []
    for year in ('2023', '2024', '2025', '2026'):
        selected = [row for row in rows if row['day'].startswith(year)]
        if not selected:
            yearly.append({'year': year, 'status': 'unavailable'})
            continue
        prior = next(i for i,row in enumerate(rows) if row['day'] == selected[0]['day'])-1
        initial = D(rows[prior]['nav']) if prior >= 0 else INITIAL
        yearly.append({'year': year, 'boundary_year': year in (rows[0]['day'][:4], rows[-1]['day'][:4]),
                       **period_metrics(selected, initial)})
    before = [row for row in rows if row['day'] < '2026-10-15']
    recent = [row for row in rows if row['day'] >= '2026-10-15']
    split = {'before_2026_10_15': period_metrics(before, INITIAL),
             'since_2026_10_15': period_metrics(recent, D(before[-1]['nav']) if before else INITIAL)}
    return {'model': model, 'slippage_each_side': str(slip), 'metrics': period_metrics(rows, INITIAL),
            'calendar_years': yearly, 'development_cutoff_splits': split,
            'time_diagnostics': time_diagnostics(rows),
            'order_attempt_count': len(orders), 'commission_and_slippage_cost': str(costs),
            'weekly_decisions': decision_rows, 'cancellations': cancellations, 'orders': orders, 'daily': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data/intraday-profit-research-20261113'))
    parser.add_argument('--preregister', type=Path, default=Path('data/etf-stability-20261113/weekly-portfolio-preregister.json'))
    parser.add_argument('--execution-amendment', type=Path, default=Path('data/etf-stability-20261113/weekly-portfolio-execution-amendment.json'))
    parser.add_argument('--collision-amendment', type=Path, default=Path('data/etf-stability-20261113/weekly-portfolio-calendar-collision-amendment.json'))
    parser.add_argument('--output', type=Path, default=Path('data/etf-stability-20261113/weekly-portfolio-results.json'))
    args = parser.parse_args()
    preregister_raw = args.preregister.read_bytes()
    preregister = json.loads(preregister_raw)
    execution_raw = args.execution_amendment.read_bytes()
    collision_raw = args.collision_amendment.read_bytes()
    collision = json.loads(collision_raw)
    if collision['execution_amendment_sha256'] != hashlib.sha256(execution_raw).hexdigest():
        raise ValueError('Execution amendment differs from collision registration')
    prices, common, manifest, missing = load_inputs(args.data_dir, preregister)
    first, rebalances = weekly_structure(common)
    result = {'version': 'weekly-portfolio-two-session-price-research-v2', 'created_at': datetime.now().astimezone().isoformat(),
              'input_manifest': manifest, 'preregister_sha256': hashlib.sha256(preregister_raw).hexdigest(),
              'code_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'execution_amendment_sha256': hashlib.sha256(execution_raw).hexdigest(),
              'collision_amendment_sha256': hashlib.sha256(collision_raw).hexdigest(),
              'execution': 'first_common_week_day_sell_only_then_next_common_day_buy_with_prior_close_frozen_asset_budgets',
              'common_calendar': common, 'common_calendar_first': common[0], 'common_calendar_last': common[-1],
              'warmup_eligible_first': first, 'source_missing_dates_within_common_range': missing,
              'momentum_week_basis': '13 completed observed trading-week endpoints; full holiday weeks without observations are absent',
              'limitations': preregister['limitations'],
              'cells': []}
    for source in SOURCES:
        for model in MODELS:
            for slippage in SLIPPAGES:
                cell = simulate(prices[source], common, first, rebalances, model, D(slippage))
                result['cells'].append({'source': source, **cell})
                print(source, model, slippage, cell['metrics']['return'],
                      cell['metrics']['daily_close_max_drawdown_fraction'],
                      len(cell['metrics']['initial_60800_floor_breach_days']))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)+'\n')


if __name__ == '__main__':
    main()
