"""Frozen-candidate volume and sizing comparisons with explicit capital limits."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from collections import Counter
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from modules.etf_workspace.research import etf_profit_research as research
from modules.etf_workspace.research import etf_scenario_validation as engine
from modules.etf_workspace.research import etf_volume_features as volume

PROFILES = {
    'cap500_risk95_cash3750': (500, '95', '3750'),
    'cap1000_risk95_cash3750': (1000, '95', '3750'),
    'cap2000_risk95_cash7500': (2000, '95', '7500'),
    'cap2000_risk190_cash7500': (2000, '190', '7500'),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data/intraday-profit-research-20261113'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    original = args.data_dir/'results.json'
    raw = original.read_bytes()
    result = json.loads(raw)
    chosen = next(c for c in result['selected'] if c['symbol']=='sh513310')
    manifests = []
    daily = research.read_document(args.data_dir/'sh513310.daily.sina.json', manifests)
    cells = []
    coverage = []
    for source in ('sina', 'eastmoney', 'tencent'):
        document = research.read_document(args.data_dir/f'sh513310.m5.{source}.json', manifests)
        days, excluded = engine.eligible_days(document)
        candidates = {}
        counts = Counter()
        for day, bars in days.items():
            original_signals = research.new_rules.signals(bars, chosen['scenario'])
            directional = research.side_filter(original_signals, chosen['direction'], chosen['filter'], research.daily_features(daily, day))
            candidates[day] = volume.features_for_candidates(document['bars'], bars, directional)
            counts['raw_candidates'] += len(directional)
            counts['ready_candidates'] += sum(c['volume_evidence']['features_ready'] for c in candidates[day])
        coverage.append({'source': source, 'accepted_dates': sorted(days), 'excluded_days': excluded, 'candidate_counts': dict(counts)})
        for variant in ('unfiltered_full', *volume.VARIANTS):
            filtered = {day: rows if variant == 'unfiltered_full' else volume.filter_candidates(rows, variant)
                        for day, rows in candidates.items()}
            for profile, (maximum, risk, cash) in PROFILES.items():
                policy = {**engine.POLICY, 'maximum_quantity': maximum, 'risk_limit_yuan': risk, 'cash_limit_yuan': cash}
                for slip in ('0.001', '0.002'):
                    rows = []
                    rejections = Counter()
                    for day, bars in days.items():
                        trade, failed = engine.simulate_day(bars, filtered[day], 'sh513310', Decimal(slip), policy=policy)
                        rejections.update(failed)
                        if trade:
                            matching = next(c for c in filtered[day] if bars[c['index']]['at']==trade['confirmation_at'] and c['side']==trade['side'])
                            trade['volume_evidence'] = matching['volume_evidence']
                        rows.append({'day': day, 'net': trade['net'] if trade else '0', 'trade': trade})
                    trades = [r['trade'] for r in rows if r['trade']]
                    quantities = [t['quantity'] for t in trades]
                    cells.append({'source': source, 'variant': variant, 'profile': profile, 'policy': policy,
                                  'slippage': slip, 'periods': research.slices(rows), 'daily': rows,
                                  'quantity_min': min(quantities) if quantities else None,
                                  'quantity_max': max(quantities) if quantities else None,
                                  'quantity_mean': sum(quantities)/len(quantities) if quantities else None,
                                  'rejections': dict(rejections)})
    comparison = []
    common = sorted(set.intersection(*(set(c['accepted_dates']) for c in coverage)))
    for cell in cells:
        comparison.append({key: cell[key] for key in ('source', 'variant', 'profile', 'slippage')})
        comparison[-1]['metrics'] = engine.metrics([r for r in cell['daily'] if r['day'] in common])
    output = {
        'selection_sha256': hashlib.sha256(raw).hexdigest(), 'selection': {key:chosen[key] for key in ('symbol','scenario','direction','filter')},
        'feature_parameters': volume.PARAMETERS, 'sizing_profiles': PROFILES,
        'result_units': len(cells), 'input_manifest': manifests, 'coverage': coverage, 'cells': cells,
        'common_source_dates': common, 'common_source_comparison': comparison,
        'limitations': [
            'Sizing cases are research assumptions. Larger limits change risk or capital needs.',
            'baseline_ready, relative_volume and volume_price share causal readiness; unfiltered_full preserves the original full baseline.',
            'Relative volume is within-source and same clock, with strictly prior dates only.',
            'No live bid/ask depth, queue priority, or size-dependent market-impact data is available.',
            'Scalable profitability is not established by fixed-slippage historical results.',
            'The prior strategy and time periods have already been inspected.',
        ],
    }
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'output':str(args.output),'result_units':len(cells),'common_days':len(common)}))

if __name__=='__main__':
    main()
