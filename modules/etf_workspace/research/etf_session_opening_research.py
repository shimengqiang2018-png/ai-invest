"""Compare fixed and officially verified resumed opening ranges without tuning.

Research only. A halted entered position survives to the next observed tradable
open. That open is a fill assumption. Future halt information never cancels an
earlier entry. Results retain incomplete positions and historical calendar gaps.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path

from modules.etf_workspace.research import etf_profit_candidates as rules
from modules.etf_workspace.research import etf_profit_research as research
from modules.etf_workspace.research import etf_scenario_validation as engine
from modules.etf_workspace.research import etf_stability_validation as stability

D = Decimal


def valid_observation(bar):
    return (all(engine.D(bar[key]).is_finite() and engine.D(bar[key]) > 0
                for key in ('open', 'high', 'low', 'close', 'volume'))
            and bar['low'] <= min(bar['open'], bar['close'])
            <= max(bar['open'], bar['close']) <= bar['high'])


def session_prefixes(document):
    """Retain the causal prefix before the first unknown observation."""
    grouped = defaultdict(list)
    for bar in document['bars']:
        grouped[bar['at'][:10]].append(bar)
    late = set(document.get('verified_late_start_dates', []))
    halted = set(document.get('verified_halt_to_close_dates', []))
    prefixes = {}
    gaps = {}
    observations = {}
    for day, bars in sorted(grouped.items()):
        by_time = defaultdict(list)
        for bar in bars:
            by_time[bar['at']].append(bar)
        valid = {at: values[0] for at, values in by_time.items()
                 if len(values) == 1 and valid_observation(values[0])}
        observations[day] = valid
        prefix = []
        for at in engine.slots(day, '10:35' if day in late else '09:35'):
            if at not in valid:
                known_halt = day in halted and at[11:16] == '13:05'
                gaps[day] = {'at': at, 'kind': 'verified_halt' if known_halt else 'unknown_data_gap'}
                break
            prefix.append(valid[at])
        prefixes[day] = prefix
    return prefixes, gaps, observations


def opening_signals(bars, late_open=False):
    if not late_open:
        return rules.signals(bars, 'opening_range_breakout')
    expected = ['10:35', '10:40', '10:45', '10:50', '10:55', '11:00']
    opening = [bar for bar in bars if bar['at'][11:16] in expected]
    if [bar['at'][11:16] for bar in opening] != expected:
        return []
    boundaries = min(bar['low'] for bar in opening), max(bar['high'] for bar in opening)
    vwaps = rules._vwap_series(bars)
    seen = set()
    candidates = []
    for index, bar in enumerate(bars):
        if not '11:00' < bar['at'][11:16] < '14:20':
            continue
        candidate = rules._opening_breakout(bars, index, vwaps, boundaries, seen)
        if candidate:
            candidate['reason'] = '官方核实10:30复牌后首30分钟区间，' + candidate['reason']
            candidates.append(candidate)
    return candidates


def sessions(document):
    accepted, excluded = engine.eligible_days(document)
    grouped = defaultdict(list)
    for bar in document['bars']:
        grouped[bar['at'][:10]].append(bar)
    # Validate the traded morning independently of the afternoon placeholders.
    # The future halt label admits a source session, never vetoes its entries.
    for day in document.get('verified_halt_to_close_dates', []):
        positive = [bar for bar in grouped[day] if engine.D(bar['volume']) > 0]
        first = '10:35' if day in document.get('verified_late_start_dates', []) else '09:35'
        expected = [at for at in engine.slots(day, first) if at[11:16] <= '11:30']
        valid_values = all(
            all(engine.D(bar[key]).is_finite() and engine.D(bar[key]) > 0
                for key in ('open', 'high', 'low', 'close', 'volume'))
            and bar['low'] <= min(bar['open'], bar['close']) <= max(bar['open'], bar['close']) <= bar['high']
            for bar in positive)
        if [bar['at'] for bar in positive] == expected and valid_values:
            accepted[day] = positive
            excluded.pop(day, None)
    return dict(sorted(accepted.items())), excluded


def evaluate(document, daily_document, schedule, quantity, slippage, entry_delay_bars=1):
    prefixes, gaps, observations = session_prefixes(document)
    late_dates = set(document.get('verified_late_start_dates', []))
    observed = sorted({bar['at'][:10] for bar in document['bars']})
    if not observed:
        raise ValueError('Observed session history is required')
    calendar = sorted(set(observed) | {bar['date'] for bar in daily_document['bars']
                                      if observed[0] <= bar['date'] <= observed[-1]})
    excluded = {day: gap for day, gap in gaps.items() if gap['kind'] == 'unknown_data_gap'}
    for day in calendar:
        if day not in prefixes:
            excluded[day] = {'kind': 'unknown_data_gap', 'at': day, 'reason': 'no_observed_session'}
    closes = {bar['date']: engine.D(bar['close']) for bar in daily_document['bars']}
    policy = {**engine.POLICY, 'maximum_quantity': quantity}
    budget = engine.D(policy['cash_limit_yuan'])
    realized = engine.D(0)
    pending = None
    unresolved_execution = []
    rows = []
    peak = budget
    marked_dd = engine.D(0)
    for day in calendar:
        bars = prefixes.get(day, [])
        trade = None
        resumed = pending is not None
        if pending and not unresolved_execution:
            first_at = engine.slots(day, '10:35' if day in late_dates else '09:35')[0]
            opening = observations.get(day, {}).get(first_at)
            if opening is None:
                unresolved_execution.append({'day': day, 'reason': 'expected_resume_open_unverifiable', 'expected_at': first_at})
        if pending and not unresolved_execution:
            direction = 1 if pending['side'] == 'long' else -1
            exit_price = engine.D(opening['open']) - slippage * direction
            at = datetime.fromisoformat(opening['at']) - timedelta(minutes=5)
            trade = engine.settle_position(pending, exit_price, at.isoformat(), 'next_tradable_open_after_halt_assumption')
            pending = None
        candidates = []
        if not resumed and bars:
            candidates = opening_signals(bars, schedule == 'verified_session_opening' and day in late_dates)
            feature = research.daily_features(daily_document, day)
            candidates = research.side_filter(candidates, 'both', 'prior_close_vs_MA20', feature)
            # Preserve losses in the reusable cash budget instead of restoring it.
            current_policy = {**policy, 'cash_limit_yuan': str(max(engine.D(0), min(budget, budget + realized)))}
            try:
                trade, _ = engine.simulate_day(bars, candidates, document['symbol'], slippage,
                                               policy=current_policy, entry_delay_bars=entry_delay_bars)
            except engine.UnfinishedPosition as error:
                pending = error.position
                if gaps.get(day, {}).get('kind') != 'verified_halt':
                    unresolved_execution.append({'day': day, 'reason': 'open_position_encountered_unknown_gap',
                                                 'gap': gaps.get(day)})
        net = engine.D(trade['net']) if trade else engine.D(0)
        realized += net
        unrealized = engine.D(0)
        if pending:
            actual = observations.get(day, {})
            mark = engine.D(actual[max(actual)]['close']) if actual else closes.get(day)
            if mark is None:
                raise ValueError('No verifiable pending position mark on ' + day)
            direction = 1 if pending['side'] == 'long' else -1
            unrealized = (mark - engine.D(pending['entry'])) * pending['quantity'] * direction
            unrealized -= engine.fee(engine.D(pending['entry']), pending['quantity'])
            unrealized -= engine.fee(mark, pending['quantity'])
        equity = budget + realized + unrealized
        peak = max(peak, equity)
        marked_dd = max(marked_dd, peak-equity)
        gap = gaps.get(day)
        complete_path = bool(bars) and gap is None
        # A finished one-round day or all decisions through 14:45 survive a later data gap.
        if trade and (resumed or not gap or trade['exit_at'] < gap['at']):
            complete_path = True
        if bars and bars[-1]['at'][11:16] >= policy['scheduled_exit_bar_end'] and not pending:
            complete_path = True
        if gap and gap['kind'] == 'verified_halt':
            complete_path = True
        if schedule == 'fixed_0930' and day in late_dates and not resumed:
            complete_path = True
        if unresolved_execution:
            complete_path = False
        rows.append({'day': day, 'net': str(net), 'trade': trade, 'candidates': len(candidates),
                     'marked_incremental_equity': str(equity-budget),
                     'unrealized_after_estimated_exit_fee': str(unrealized),
                     'pending_position': dict(pending) if pending else None,
                     'source_status': 'verified_session' if complete_path else 'partial_or_unknown_session',
                     'execution_status': 'unresolved' if unresolved_execution else 'known',
                     'observed_prefix_bars': len(bars), 'gap': gap,
                     'closed_existing_position_day': resumed})
    # Completed observed trades remain in the ledger even if later coverage is incomplete.
    evaluated_rows = [row for row in rows if row['source_status'] == 'verified_session' or row['trade']]
    months = stability.monthly_metrics(evaluated_rows, calendar, excluded, calendar)
    return {'schedule': schedule, 'maximum_quantity': quantity, 'slippage': str(slippage),
            'entry_delay_bars': entry_delay_bars,
            'policy': policy, 'metrics': engine.metrics(evaluated_rows), 'monthly': months,
            'concentration': stability.concentration(evaluated_rows),
            'marked_day_end_incremental_max_drawdown_yuan': str(marked_dd),
            'unfinished_position': pending, 'unresolved_execution': unresolved_execution,
            'strategy_path_complete': all(row['source_status'] == 'verified_session' for row in rows),
            'metrics_scope': 'observed_completed_trades_with_explicit_unknown_path_coverage',
            'source_exclusions': excluded, 'daily': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--intraday', type=Path, required=True)
    parser.add_argument('--daily', type=Path, required=True)
    parser.add_argument('--verified-calendar', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    document = json.loads(args.intraday.read_text())
    if args.verified_calendar:
        calendar = json.loads(args.verified_calendar.read_text())
        if calendar['symbol'] != document['symbol']:
            parser.error('Calendar instrument differs from price instrument')
        for key in ('verified_late_start_dates', 'verified_no_opening_session_dates',
                    'halt_source_by_date', 'verified_halt_to_close_dates', 'halt_to_close_sources'):
            document[key] = calendar[key]
    daily = json.loads(args.daily.read_text())
    cells = [evaluate(document, daily, schedule, quantity, D(slip), delay)
             for schedule in ('fixed_0930', 'verified_session_opening')
             for quantity in (500, 1000) for slip in ('0.001', '0.002') for delay in (1, 2)]
    inputs = [args.intraday, args.daily, Path(__file__), Path(engine.__file__)]
    if args.verified_calendar:
        inputs.append(args.verified_calendar)
    result = {
        'version': 'verified-session-opening-research-v2-causal-prefix',
        'generated_at': datetime.now().astimezone().isoformat(), 'cells': cells,
        'input_manifest': [{'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                           for path in inputs],
        'limitations': [
            'Exploratory added hypothesis, all sixteen cost/delay/size cells retained without choosing a new winner.',
            'Historical official calendar reconstructed after the event; exact historical publication availability is unverified.',
            'Halt-to-close exact interruption time unavailable; traded morning OHLCV used with no preventive halt veto.',
            'Resume fill assumes first next verified session open plus adverse slippage and consumes that day round.',
            'Decisions use the valid prefix preceding an unknown gap; completed trades survive later missing bars.',
            'Expected resume open is checked independently of subsequent session completeness.',
            'A missing expected resume open or an unknown gap during an open trade leaves execution unresolved; no later assumed settlement.',
            'Source five-minute timestamps and fills lack historical tick or order book confirmation.',
            'T incremental equity excludes the bottom holding market return and intrabar marked drawdown.',
        ]}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)+'\n')
    for cell in cells:
        print(cell['schedule'], cell['maximum_quantity'], cell['slippage'], cell['entry_delay_bars'],
              cell['metrics']['trades'], cell['metrics']['net'],
              cell['marked_day_end_incremental_max_drawdown_yuan'],
              'unfinished', bool(cell['unfinished_position']), 'excluded', len(cell['source_exclusions']))


if __name__ == '__main__':
    main()
