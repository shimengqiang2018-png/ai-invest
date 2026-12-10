"""Fixed daily MA20 cash allocation versus buy-and-hold on equal cash budgets.

All decisions use information through the preceding session. This exploratory
price-only comparison omits distributions and interest. It does not reconstruct
the user's account. Daily OHLC fills require actual execution verification.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
import hashlib
import json
from pathlib import Path

from modules.etf_workspace.research import etf_scenario_validation as engine

D = lambda value: Decimal(str(value))
WINDOWS = (('year', '2025-11-13', '2026-11-13'), ('half_year', '2026-05-13', '2026-11-13'))


def simulate(document, first, last, model, initial='10000', slip='0.001'):
    history = sorted(document['bars'], key=lambda row: row['date'])
    if len({row['date'] for row in history}) != len(history):
        raise ValueError('Duplicate daily date')
    indices = [index for index, row in enumerate(history) if first <= row['date'] <= last]
    if not indices or indices[0] < 20:
        raise ValueError('Window or strictly prior MA20 history is unavailable')
    cash = D(initial)
    quantity = 0
    peak = cash
    maximum_dd = D(0)
    minimum_low_nav = cash
    rows = []
    trades = []
    for index in indices:
        bar = history[index]
        if not all(D(bar[key]).is_finite() and D(bar[key]) > 0 for key in ('open', 'high', 'low', 'close')):
            raise ValueError('Invalid daily prices on ' + bar['date'])
        previous = history[index-20:index]
        average = sum((D(row['close']) for row in previous), D(0))/20
        previous_close = D(previous[-1]['close'])
        final_day = index == indices[-1]
        buy = model == 'buy_hold' and index == indices[0]
        sell = False
        if model == 'prior_MA20':
            buy = previous_close > average
            sell = previous_close < average
        if quantity and sell:
            price = D(bar['open']) - D(slip)
            commission = engine.fee(price, quantity)
            cash += price*quantity - commission
            trades.append({'date': bar['date'], 'side': 'sell', 'quantity': quantity,
                           'price': str(price), 'fee': str(commission), 'basis': 'next_observed_daily_open_assumption'})
            quantity = 0
        if not quantity and buy and not final_day:
            price = D(bar['open']) + D(slip)
            lots = int((cash/(price*100)).to_integral_value(rounding=ROUND_FLOOR))
            while lots > 0 and lots*100*price + engine.fee(price, lots*100) > cash:
                lots -= 1
            quantity = lots*100
            if quantity:
                commission = engine.fee(price, quantity)
                cash -= price*quantity + commission
                trades.append({'date': bar['date'], 'side': 'buy', 'quantity': quantity,
                               'price': str(price), 'fee': str(commission), 'basis': 'next_observed_daily_open_assumption'})
        low_nav = cash + quantity*D(bar['low'])
        minimum_low_nav = min(minimum_low_nav, low_nav)
        if final_day and quantity:
            price = D(bar['close']) - D(slip)
            commission = engine.fee(price, quantity)
            cash += price*quantity - commission
            trades.append({'date': bar['date'], 'side': 'sell', 'quantity': quantity,
                           'price': str(price), 'fee': str(commission), 'basis': 'predeclared_terminal_close_assumption'})
            quantity = 0
        nav = cash + quantity*D(bar['close'])
        peak = max(peak, nav)
        maximum_dd = max(maximum_dd, (peak-nav)/peak)
        rows.append({'day': bar['date'], 'cash': str(cash), 'quantity': quantity, 'nav': str(nav),
                     'low_mark_nav': str(low_nav), 'prior_close': str(previous_close),
                     'prior_MA20': str(average), 'feature_cutoff': previous[-1]['date']})
    terminal = D(rows[-1]['nav'])
    minimum_nav = min(minimum_low_nav, min(D(row['nav']) for row in rows))
    return {'symbol': document['symbol'], 'model': model, 'first': rows[0]['day'], 'last': rows[-1]['day'],
            'initial_cash': initial, 'net': str(terminal-D(initial)), 'return': str(terminal/D(initial)-1),
            'day_end_max_drawdown_fraction': str(maximum_dd), 'minimum_daily_low_nav': str(minimum_low_nav),
            'minimum_observed_nav': str(minimum_nav), 'below_initial_80pct_floor': minimum_nav < D(initial)*D('0.8'),
            'trade_count': len(trades), 'trades': trades, 'daily': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cells = []
    manifest = []
    for symbol in engine.HOLDINGS:
        for source in ('sina', 'tencent'):
            path = args.data_dir/f'{symbol}.daily.{source}.json'
            raw = path.read_bytes()
            document = json.loads(raw)
            if document.get('price_adjustment') not in ('unadjusted', 'unadjusted_observed'):
                raise ValueError('Expected explicitly unadjusted input')
            manifest.append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
            for window, first, last in WINDOWS:
                for model in ('prior_MA20', 'buy_hold'):
                    cell = simulate(document, first, last, model)
                    cells.append({**cell, 'source': source, 'window': window})
    result = {'version': 'daily-capital-comparison-v1', 'generated_at': datetime.now().astimezone().isoformat(),
              'cells': cells, 'input_manifest': manifest,
              'code_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'assumptions': [
                  'Each instrument starts with independent hypothetical 10000 yuan cash, not actual user allocations.',
                  'All 32 cells retained; one fixed MA20 model and one buy-hold benchmark, no parameter optimization.',
                  'Long-only 100-share lots, no leverage, commission 0.00005 minimum 0.2, adverse slippage 0.001 per side.',
                  'Prior close and previous 20 closes only; next daily observed open is a modeled fill.',
                  'No new purchase on final session; existing overnight inventory liquidated at final close with costs.',
                  'Raw unadjusted prices omit distributions, fund splits and cash interest; price-only, not total-return evidence.',
                  'Daily lows diagnose initial-capital floor exposure; no intraday drawdown path or protective stop execution.',
                  'Daily source coagreement cannot establish independent upstream data or fill availability.',
              ]}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    for c in cells:
        if c['source'] == 'sina':
            print(c['symbol'], c['window'], c['model'], c['net'], c['day_end_max_drawdown_fraction'], c['below_initial_80pct_floor'])


if __name__ == '__main__':
    main()
