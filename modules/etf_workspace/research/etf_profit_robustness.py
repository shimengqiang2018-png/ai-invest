"""Validate already selected configurations on a third source and delayed fills."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from collections import Counter
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from modules.etf_workspace.research import etf_profit_research as research
from modules.etf_workspace.research import etf_scenario_validation as engine


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data/intraday-profit-research-20261113'))
    args = parser.parse_args()
    original_path = args.data_dir/'results.json'
    original_bytes = original_path.read_bytes()
    result = json.loads(original_bytes)
    manifest = []
    cells = []
    for selection in result['selected']:
        if selection['selection'] == 'cash_benchmark':
            continue
        symbol = selection['symbol']
        daily = research.read_document(args.data_dir/f'{symbol}.daily.sina.json', manifest)
        scenario = selection['scenario']
        module = research.old_rules if scenario in research.old_rules.SCENARIOS else research.new_rules
        for source in ('sina', 'eastmoney', 'tencent'):
            document = research.read_document(args.data_dir/f'{symbol}.m5.{source}.json', manifest)
            days, excluded = engine.eligible_days(document)
            candidates = {
                day: research.side_filter(module.signals(bars, scenario), selection['direction'],
                                          selection['filter'], research.daily_features(daily, day))
                for day, bars in days.items()
            }
            delays = (1, 2) if source == 'tencent' else (2,)
            for delay in delays:
                for slip in engine.POLICY['slippage_per_side']:
                    rows = []
                    failures = Counter()
                    for day, bars in days.items():
                        trade, rejected = engine.simulate_day(bars, candidates[day], symbol, Decimal(slip), entry_delay_bars=delay)
                        failures.update(rejected)
                        rows.append({'day': day, 'net': trade['net'] if trade else '0', 'trade': trade})
                    cells.append({'symbol': symbol, 'scenario': scenario, 'direction': selection['direction'],
                                  'filter': selection['filter'], 'source': source, 'slippage': slip,
                                  'entry_delay_bars': delay, 'periods': research.slices(rows),
                                  'excluded_days': excluded, 'rejections': dict(failures), 'daily': rows})
    output = {
        'selection_source_sha256': hashlib.sha256(original_bytes).hexdigest(),
        'selection_frozen': True, 'selection_reoptimized_on_third_source': False,
        'extra_validation_units': len(cells), 'input_manifest': manifest, 'cells': cells,
        'delay_policy': 'delay=2 opens five minutes after confirmation; cancel if intervening bar reaches stop or target',
        'third_source_role': 'expanded past-history sensitivity, not future forward performance',
    }
    destination = args.data_dir/'robustness.json'
    destination.write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'output':str(destination),'extra_validation_units':len(cells)},ensure_ascii=False))

if __name__=='__main__':
    main()
