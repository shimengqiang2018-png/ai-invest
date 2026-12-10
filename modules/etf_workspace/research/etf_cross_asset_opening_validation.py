"""Fixed cross-asset replication of the verified-session opening candidate.

No parameter search or symbol selection occurs here. Unknown source sessions are
excluded from measured performance and retained in the coverage evidence. Each
symbol uses its own documented calendar and an independent research cash budget.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path

from modules.etf_workspace.research import etf_profit_research as research
from modules.etf_workspace.research import etf_scenario_validation as engine
from modules.etf_workspace.research import etf_session_opening_research as session


def summarize(cell):
    measured = [row for row in cell['daily']
                if row['source_status'] == 'verified_session' or row['trade']]
    periods = research.slices(measured)
    trades = [row['trade'] for row in measured if row['trade']]
    quantities = [trade['quantity'] for trade in trades]
    risks = [Decimal(trade['risk']) for trade in trades]
    notionals = [Decimal(trade['entry_notional']) for trade in trades]
    return {
        'periods': periods,
        'quantity_distribution': dict(sorted(Counter(quantities).items())),
        'mean_quantity': str(Decimal(sum(quantities))/len(quantities)) if quantities else None,
        'mean_estimated_risk_yuan': str(sum(risks)/len(risks)) if risks else None,
        'maximum_estimated_risk_yuan': str(max(risks)) if risks else None,
        'mean_entry_notional_yuan': str(sum(notionals)/len(notionals)) if notionals else None,
        'side_counts': dict(Counter(trade['side'] for trade in trades)),
        'cash_budget_utilization_mean': str(sum(notionals)/len(notionals)/Decimal('3750')) if notionals else None,
        'measured_session_dates': [row['day'] for row in measured],
    }


def audit_result(cells):
    checks = 0
    trade_instances = 0
    for cell in cells:
        total = Decimal(0)
        count = 0
        for row in cell['daily']:
            if row['source_status'] != 'verified_session' and not row['trade']:
                assert row['day'] in cell['source_exclusions'] or row.get('execution_status') == 'unresolved'
                checks += 1
                continue
            total += Decimal(row['net'])
            trade = row['trade']
            if not trade:
                continue
            count += 1
            trade_instances += 1
            quantity = trade['quantity']
            entry = Decimal(trade['entry'])
            exit_price = Decimal(trade['exit'])
            fees = max(Decimal('.2'), entry*quantity*Decimal('.00005'))
            fees += max(Decimal('.2'), exit_price*quantity*Decimal('.00005'))
            direction = 1 if trade['side'] == 'long' else -1
            assert (exit_price-entry)*quantity*direction-fees == Decimal(trade['net']) == Decimal(row['net'])
            assert fees == Decimal(trade['fees'])
            assert quantity % 100 == 0 and 0 < quantity <= 500
            assert Decimal(trade['risk']) <= Decimal(95)
            assert trade['confirmation_at'] <= trade['entry_at'] <= trade['exit_at']
            checks += 5
        assert total == Decimal(cell['metrics']['net'])
        assert count == cell['metrics']['trades']
        assert cell['periods']['full'] == cell['metrics']
        assert (Decimal(cell['periods']['new_earlier_history']['net']) +
                Decimal(cell['periods']['known_recent_development']['net']) == total)
        checks += 4
    return {'checks': checks, 'trade_instances': trade_instances,
            'scope': 'Same-agent exact arithmetic self-check; repeated trade instances are dependent.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data/etf-stability-20261113'))
    parser.add_argument('--daily-dir', type=Path, default=Path('data/intraday-profit-research-20261113'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    manifest = []
    cells = []
    coverage = []
    for symbol in engine.HOLDINGS:
        filename = f'{symbol}.verified-sessions.m5.tencent.json' if symbol == 'sh513310' else f'{symbol}.m5.tencent.json'
        intraday_path = args.data_dir/filename
        daily_path = args.daily_dir/f'{symbol}.daily.sina.json'
        document = json.loads(intraday_path.read_text())
        daily = json.loads(daily_path.read_text())
        if document['symbol'] != symbol or daily['symbol'] != symbol:
            raise ValueError('Per-symbol input identity mismatch')
        for path in (intraday_path, daily_path):
            manifest.append({'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        accepted, excluded = session.sessions(document)
        late = set(document.get('verified_late_start_dates', []))
        coverage.append({'symbol': symbol, 'observed_days': len({bar['at'][:10] for bar in document['bars']}),
                         'accepted_ordinary_days': len(set(accepted)-late),
                         'accepted_late_days': len(set(accepted)&late),
                         'source_exclusions': excluded,
                         'own_calendar_evidence_dates': sorted(document.get('halt_source_by_date', {})),
                         'exact_publication_availability_verified': False})
        for slip in ('0.001', '0.002'):
            for delay in (1, 2):
                cell = session.evaluate(document, daily, 'verified_session_opening', 500, Decimal(slip), delay)
                cell.update({'symbol': symbol, 'source': 'tencent', **summarize(cell)})
                cells.append(cell)
    result = {
        'version': 'cross-asset-opening-causal-v2',
        'generated_at': datetime.now().astimezone().isoformat(),
        'cutoff': '2026-11-13', 'split_day': research.SEEN_START,
        'split_interpretation': 'Chronological descriptive split after historical inspection; no forward OOS claim.',
        'policy': {'maximum_quantity': 500, 'risk_limit_yuan': '95', 'cash_limit_yuan': '3750',
                   'maximum_rounds_per_day': 1, 'sizing_parameters_fitted': False},
        'coverage': coverage, 'cells': cells, 'input_manifest': manifest,
        'arithmetic_audit': audit_result(cells),
        'code_manifest': [{'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                          for path in (Path(__file__), Path(session.__file__), Path(engine.__file__), Path(research.__file__))],
        'limitations': [
            'Four independent hypothetical T budgets are not a joint portfolio or actual account.',
            '500-share cap creates unequal capital and actual risk across ETF prices.',
            'Unknown days have no measured profit; coverage gaps may change opportunity and carry-exit estimates.',
            'Verified late-start metadata belongs to each instrument; no foreign calendar is copied.',
            'Historical calendar reconstruction does not establish announcement availability at decision time.',
            'One extended intraday provider; source high-low and fill assumptions require independent adjudication.',
            '512880 uses pre-existing available base for sales; one round per day avoids reuse of same-day purchased shares.',
            'Model cash flows omit base-position price PnL, distributions, and order book constraints.',
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)+'\n')
    for c in cells:
        print(c['symbol'], c['slippage'], c['entry_delay_bars'],
              c['metrics']['sessions'], c['metrics']['trades'], c['metrics']['net'],
              c['periods']['new_earlier_history']['net'], c['periods']['known_recent_development']['net'],
              'unknown', len(c['source_exclusions']))


if __name__ == '__main__':
    main()
