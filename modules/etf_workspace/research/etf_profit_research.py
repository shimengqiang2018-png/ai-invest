"""Finite profit-focused search with frozen selection and full trial accounting."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from bisect import bisect_left
from collections import Counter
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path

from modules.etf_workspace.research import etf_scenario_rules as old_rules
from modules.etf_workspace.research import etf_profit_candidates as new_rules
from modules.etf_workspace.research import etf_scenario_validation as engine

SCENARIOS = tuple(old_rules.SCENARIOS) + tuple(new_rules.SCENARIOS)
DIRECTIONS = ('both', 'long_only', 'short_only')
FILTERS = ('none', 'prior_close_vs_MA20')
SEEN_START = '2026-10-15'


def read_document(path, manifest):
    raw = path.read_bytes()
    manifest.append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
    return json.loads(raw)


def daily_features(document, day):
    history = sorted((row for row in document['bars'] if row['date'] < day), key=lambda row: row['date'])
    if len(history) < 20:
        return {'status': 'insufficient_prior_daily_history', 'allowed_sides': []}
    prior = history[-20:]
    close = Decimal(str(prior[-1]['close']))
    average = sum((Decimal(str(row['close'])) for row in prior), Decimal(0)) / 20
    permitted = ['long'] if close > average else ['short'] if close < average else []
    return {'status': 'ready', 'cutoff': prior[-1]['date'], 'close': str(close),
            'MA20': str(average), 'allowed_sides': permitted}


def side_filter(candidates, direction, trend, feature):
    allowed = {'long', 'short'} if direction == 'both' else {'long'} if direction == 'long_only' else {'short'}
    if trend != 'none':
        allowed &= set(feature['allowed_sides'])
    return [candidate for candidate in candidates if candidate['side'] in allowed]


def slices(daily):
    recent = [row for row in daily if row['day'] >= SEEN_START]
    earlier = [row for row in daily if row['day'] < SEEN_START]
    return {'full': engine.metrics(daily), 'known_recent_development': engine.metrics(recent),
            'new_earlier_history': engine.metrics(earlier)}


def select_configs(cells):
    selected = []
    for symbol in engine.HOLDINGS:
        candidates = [cell for cell in cells if cell['symbol'] == symbol
                      and cell['source'] == 'sina' and cell['slippage'] == '0.001']
        candidates.sort(key=lambda cell: (
            -Decimal(cell['periods']['known_recent_development']['net']),
            cell['scenario'], cell['direction'], cell['filter']))
        if not candidates or Decimal(candidates[0]['periods']['known_recent_development']['net']) <= 0:
            selected.append({'symbol': symbol, 'selection': 'cash_benchmark', 'net': '0'})
            continue
        chosen = candidates[0]
        matching = [cell for cell in cells if cell['symbol'] == symbol
                    and cell['scenario'] == chosen['scenario']
                    and cell['direction'] == chosen['direction'] and cell['filter'] == chosen['filter']]
        source_pair = {cell['source']: cell for cell in matching if cell['slippage'] == '0.001'}
        common = sorted(set(row['day'] for row in source_pair['sina']['daily']) &
                        set(row['day'] for row in source_pair['eastmoney']['daily'])) if len(source_pair) == 2 else []
        comparisons = {source: engine.metrics([row for row in cell['daily'] if row['day'] in common])
                       for source, cell in source_pair.items()}
        selected.append({'symbol': symbol, 'selection': 'maximum_known_recent_development_net',
                         'scenario': chosen['scenario'], 'direction': chosen['direction'], 'filter': chosen['filter'],
                         'periods': chosen['periods'], 'daily': chosen['daily'],
                         'sensitivity': [{'source': cell['source'], 'slippage': cell['slippage'], 'periods': cell['periods']}
                                         for cell in matching],
                         'common_source_dates': common, 'common_source_metrics': comparisons})
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data/intraday-profit-research-20261113'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    manifest = []
    cells = []
    coverage = []
    for symbol in engine.HOLDINGS:
        daily = read_document(args.data_dir / f'{symbol}.daily.sina.json', manifest)
        for source in ('sina', 'eastmoney'):
            document = read_document(args.data_dir / f'{symbol}.m5.{source}.json', manifest)
            accepted, excluded = engine.eligible_days(document)
            coverage.append({'symbol': symbol, 'source': source, 'accepted_dates': sorted(accepted), 'excluded': excluded})
            features = {day: daily_features(daily, day) for day in accepted}
            for scenario in SCENARIOS:
                module = old_rules if scenario in old_rules.SCENARIOS else new_rules
                signals = {day: module.signals(bars, scenario) for day, bars in accepted.items()}
                for direction in DIRECTIONS:
                    for trend in FILTERS:
                        candidates = {day: side_filter(signals[day], direction, trend, features[day]) for day in accepted}
                        for slip in engine.POLICY['slippage_per_side']:
                            rows = []
                            rejections = Counter()
                            for day, bars in accepted.items():
                                trade, rejected = engine.simulate_day(bars, candidates[day], symbol, Decimal(slip))
                                rejections.update(rejected)
                                rows.append({'day': day, 'net': trade['net'] if trade else '0', 'trade': trade,
                                             'raw_candidates': len(signals[day]), 'allowed_candidates': len(candidates[day]),
                                             'daily_feature': features[day]})
                            cells.append({'symbol': symbol, 'source': source, 'scenario': scenario,
                                          'direction': direction, 'filter': trend, 'slippage': slip,
                                          'periods': slices(rows), 'rejections': dict(rejections), 'daily': rows})
    selected = select_configs(cells)
    result = {
        'generated_at': datetime.now().astimezone().isoformat(),
        'versions': {'original_rules': old_rules.VERSION, 'additional_rules': new_rules.VERSION},
        'parameters': {'original_rules': old_rules.PARAMETERS, 'additional_rules': new_rules.PARAMETERS},
        'execution_policy': engine.POLICY, 'input_manifest': manifest, 'coverage': coverage,
        'selection_policy': {'development_start_inclusive': SEEN_START, 'source': 'sina', 'slippage': '0.001',
                             'objective': 'maximum_net_after_costs', 'tie_break': ['scenario', 'direction', 'filter'],
                             'nonpositive_development_maximum': 'cash_benchmark',
                             'earlier_history_role': 'newly_obtained_earlier_history_not_forward_out_of_sample',
                             'forward_validation': 'not_yet_collected'},
        'configurations_per_symbol': len(SCENARIOS)*len(DIRECTIONS)*len(FILTERS),
        'total_configurations': 4*len(SCENARIOS)*len(DIRECTIONS)*len(FILTERS),
        'result_units': len(cells), 'cells': cells, 'selected': selected,
        'limitations': [
            'All tried configurations are retained. Selection uses a previously seen development period.',
            'Earlier-history checks run backward in calendar time. They are not future forward observations.',
            'OHLCV fill timing, missing spreads, scheduled close, and stop-first assumptions inherit execution_policy.',
            'Cash and base shares are independent standardized daily research budgets.',
            'Performance measures incremental T value, excluding base portfolio mark-to-market.',
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps({'output': str(args.output), 'configurations': result['total_configurations'],
                      'result_units': len(cells), 'selected': [{key: item.get(key) for key in
                          ('symbol', 'selection', 'scenario', 'direction', 'filter', 'periods')} for item in selected]}, ensure_ascii=False))

if __name__ == '__main__':
    main()
