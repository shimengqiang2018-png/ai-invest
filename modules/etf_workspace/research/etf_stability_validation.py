"""Time stability and execution stress for one frozen ETF research candidate.

The tool preserves source exclusions and does not optimize a candidate. Monetary
metrics describe incremental T cash flows, excluding base-position market P&L.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import sys

from modules.etf_workspace.research import etf_profit_candidates as candidate_rules
from modules.etf_workspace.research import etf_profit_research as research
from modules.etf_workspace.research import etf_scenario_validation as engine

VERSION = 'frozen-etf-stability-v1'
FROZEN = {'symbol': 'sh513310', 'scenario': 'opening_range_breakout',
          'direction': 'both', 'filter': 'prior_close_vs_MA20'}
PROFILES = {
    'cap500_risk95_cash3750': {'maximum_quantity': 500, 'risk_limit_yuan': '95', 'cash_limit_yuan': '3750'},
    'cap1000_risk95_cash3750': {'maximum_quantity': 1000, 'risk_limit_yuan': '95', 'cash_limit_yuan': '3750'},
    'cap2000_risk95_cash7500': {'maximum_quantity': 2000, 'risk_limit_yuan': '95', 'cash_limit_yuan': '7500'},
}
SLIPPAGE = ('0.001', '0.002', '0.003')
DELAYS = (1, 2)


def read_document(path):
    raw = Path(path).read_bytes()
    return json.loads(raw), {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}


def calendar_months(first, last):
    current = date.fromisoformat(first[:7] + '-01')
    final = date.fromisoformat(last[:7] + '-01')
    while current <= final:
        yield current.strftime('%Y-%m')
        year = current.year + (current.month == 12)
        month = 1 if current.month == 12 else current.month + 1
        current = date(year, month, 1)


def monthly_metrics(daily, observed_dates, excluded_dates, calendar_dates=None):
    calendar_dates = observed_dates if calendar_dates is None else calendar_dates
    if not calendar_dates:
        return []
    grouped = defaultdict(list)
    for row in daily:
        grouped[row['day'][:7]].append(row)
    months = []
    for month in calendar_months(min(calendar_dates), max(calendar_dates)):
        rows = grouped[month]
        source_dates = [day for day in observed_dates if day.startswith(month)]
        excluded = [day for day in excluded_dates if day.startswith(month)]
        months.append({
            'month': month,
            'status': 'observed_eligible_sessions' if rows else 'no_eligible_sessions',
            'observed_source_sessions': len(source_dates),
            'daily_calendar_sessions': sum(day.startswith(month) for day in calendar_dates),
            'eligible_sessions': len(rows), 'excluded_source_sessions': len(excluded),
            'boundary_month': month in (min(calendar_dates)[:7], max(calendar_dates)[:7]),
            'metrics': engine.metrics(rows) if rows else None,
        })
    return months


def rolling_metrics(daily, excluded_dates, window=20):
    if window < 1:
        raise ValueError('Rolling window must be positive')
    output = []
    for stop in range(window, len(daily) + 1):
        rows = daily[stop-window:stop]
        first, last = rows[0]['day'], rows[-1]['day']
        output.append({
            'first_day': first, 'last_day': last,
            'calendar_span_days': (date.fromisoformat(last)-date.fromisoformat(first)).days + 1,
            'excluded_source_dates_inside': [day for day in excluded_dates if first <= day <= last],
            'metrics': engine.metrics(rows),
        })
    return output


def concentration(daily):
    positive = sorted((Decimal(row['net']) for row in daily if Decimal(row['net']) > 0), reverse=True)
    total = sum((Decimal(row['net']) for row in daily), Decimal(0))
    gross_positive = sum(positive, Decimal(0))
    best = positive[0] if positive else Decimal(0)
    best_three = sum(positive[:3], Decimal(0))
    monthly = defaultdict(Decimal)
    for row in daily:
        monthly[row['day'][:7]] += Decimal(row['net'])
    largest_month = max(monthly.values()) if monthly else Decimal(0)
    return {
        'positive_days': len(positive), 'gross_positive_net_days': str(gross_positive),
        'largest_positive_day': str(best), 'top_three_positive_days_total': str(best_three),
        'largest_day_fraction_of_positive_days_profit': str(best/gross_positive) if gross_positive else None,
        'top_three_fraction_of_positive_days_profit': str(best_three/gross_positive) if gross_positive else None,
        'net_without_largest_positive_day': str(total-best),
        'net_without_top_three_positive_days': str(total-best_three),
        'net_without_best_calendar_month': str(total-largest_month),
    }


def gap_metrics(daily):
    trades = [row['trade'] for row in daily if row['trade']]
    groups = defaultdict(list)
    for trade in trades:
        groups[trade['exit_reason']].append(trade)
    return {
        reason: {'trades': len(rows),
                 'net': str(sum((Decimal(row['net']) for row in rows), Decimal(0))),
                 'worst_trade_net': str(min(Decimal(row['net']) for row in rows))}
        for reason, rows in sorted(groups.items())
    }


def statistical_diagnostics(daily, cash, skill_dir, trial_counts):
    if len(daily) < 4:
        return {'status': 'fewer_than_four_eligible_sessions', 'n': len(daily)}
    try:
        import numpy as np
    except ModuleNotFoundError:
        return {'status': 'unavailable_dependency', 'dependency': 'numpy/scipy'}
    scripts = skill_dir / 'scripts'
    source_files = [scripts/'deflated_sharpe.py', scripts/'haircut.py']
    if not all(path.is_file() for path in source_files):
        return {'status': 'skill_source_missing', 'skill_dir': str(skill_dir)}
    sys.path.insert(0, str(scripts))
    try:
        from deflated_sharpe import deflated_sharpe_ratio, minimum_track_record_length, sharpe_ratio
        from haircut import haircut_sharpe
    except ModuleNotFoundError:
        return {'status': 'unavailable_dependency', 'dependency': 'numpy/scipy'}
    values = np.array([float(Decimal(row['net'])/Decimal(cash)) for row in daily])
    observed = sharpe_ratio(values)
    if not math.isfinite(observed):
        return {'status': 'zero_or_invalid_return_variance', 'n': len(daily)}
    estimates = []
    for count in trial_counts:
        dsr = deflated_sharpe_ratio(values, n_trials=count)
        minimum = minimum_track_record_length(dsr.observed_sharpe, 0, dsr.skew, dsr.kurtosis)
        holm = haircut_sharpe(observed, n_obs=len(daily), n_tests=count, method='holm')
        estimates.append({
            'assumed_trial_count': count, 'DSR_original': asdict(dsr), 'Holm_original': asdict(holm),
            'minimum_track_record_length': minimum if math.isfinite(minimum) else None,
        })
    return {
        'status': 'exploratory_single_estimate_variance_fallback',
        'normalization': 'daily_T_incremental_net_divided_by_constant_cash_limit',
        'n': len(daily), 'active_days': sum(row['trade'] is not None for row in daily),
        'estimates': estimates,
        'skill_sources': [{'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                          for path in source_files],
        'limitations': [
            'All prior tried configurations are unavailable on this expanded common calendar.',
            'Original DSR script uses single-estimate variance fallback; it may be lenient.',
            'Holm uses the original script rank-one approximation, without a full ordered family.',
            'A passed formula does not establish live profitability or resolve source exclusions.',
        ],
        'PBO': None,
        'PBO_reason': 'A frozen-candidate stress matrix cannot replace the full tried-configuration matrix.',
    }


def session_calendar(intraday, daily_document, intraday_accepted, source_excluded):
    observed = sorted({bar['at'][:10] for bar in intraday['bars']})
    if not observed:
        return {'observed_dates': [], 'daily_calendar_dates': [], 'evaluated_dates': [],
                'verified_no_trade_dates': {}, 'unknown_dates': dict(source_excluded)}
    first, last = observed[0], observed[-1]
    calendar = sorted({row['date'] for row in daily_document['bars'] if first <= row['date'] <= last} | set(observed))
    # A verified late opening prevents this frozen 09:30 opening-range rule
    # from trading, even if the source later has an unrelated afternoon gap.
    verified = set(intraday.get('verified_late_start_dates', []))
    verified.update(intraday.get('verified_no_opening_session_dates', []))
    proof_by_date = intraday.get('halt_source_by_date', {})
    no_trade = {
        day: {'reason': 'verified_no_complete_0930_opening_range',
              'evidence': proof_by_date.get(day), 'source_completeness_issue': source_excluded.get(day)}
        for day in calendar if day in verified
    }
    evaluated = sorted((set(intraday_accepted) | set(no_trade)) & set(calendar))
    unknown = {day: reason for day, reason in source_excluded.items() if day not in no_trade}
    for day in calendar:
        if day not in evaluated:
            unknown.setdefault(day, 'daily_calendar_session_without_valid_intraday_or_verified_no_trade_evidence')
    return {'observed_dates': observed, 'daily_calendar_dates': calendar,
            'evaluated_dates': evaluated, 'verified_no_trade_dates': no_trade, 'unknown_dates': unknown}


def validate(intraday, daily_document, skill_dir=None, trial_counts=(42, 168, 183), skip_statistics=False):
    if intraday.get('symbol') != FROZEN['symbol']:
        raise ValueError('This validator freezes sh513310')
    if intraday.get('interval_minutes') not in (None, 5):
        raise ValueError('Five-minute OHLCV is required')
    accepted, excluded = engine.eligible_days(intraday)
    calendar = session_calendar(intraday, daily_document, accepted, excluded)
    source_dates = calendar['observed_dates']
    unknown = calendar['unknown_dates']
    cached = {}
    features = {}
    for day in calendar['evaluated_dates']:
        bars = accepted.get(day, [])
        feature = research.daily_features(daily_document, day)
        features[day] = feature
        if feature.get('cutoff') and feature['cutoff'] >= day:
            raise ValueError('Daily feature cutoff must precede the signal day')
        candidates = [] if day in calendar['verified_no_trade_dates'] else candidate_rules.signals(bars, FROZEN['scenario'])
        cached[day] = research.side_filter(candidates, FROZEN['direction'], FROZEN['filter'], feature)
    cells = []
    for name, sizing in PROFILES.items():
        policy = {**engine.POLICY, **sizing}
        for slip in SLIPPAGE:
            for delay in DELAYS:
                rows = []
                rejected = Counter()
                for day in calendar['evaluated_dates']:
                    bars = accepted.get(day, [])
                    trade, failures = engine.simulate_day(bars, cached[day], FROZEN['symbol'], Decimal(slip),
                                                         entry_delay_bars=delay, policy=policy)
                    rejected.update(failures)
                    rows.append({'day': day, 'net': trade['net'] if trade else '0',
                                 'trade': trade, 'daily_feature': features[day], 'candidates': len(cached[day]),
                                 'session_kind': 'verified_no_trade' if day in calendar['verified_no_trade_dates'] else 'valid_intraday'})
                rolling = rolling_metrics(rows, unknown)
                rolling_positive = sum(Decimal(row['metrics']['net']) > 0 for row in rolling)
                statistics = {'status': 'explicitly_skipped'} if skip_statistics else statistical_diagnostics(
                    rows, sizing['cash_limit_yuan'], skill_dir, trial_counts)
                cells.append({
                    'profile': name, 'policy': policy, 'slippage': slip, 'entry_delay_bars': delay,
                    'full': engine.metrics(rows), 'monthly': monthly_metrics(rows, source_dates, unknown, calendar['daily_calendar_dates']),
                    'rolling_20': rolling,
                    'rolling_20_summary': {'windows': len(rolling), 'positive_windows': rolling_positive,
                                          'positive_fraction': rolling_positive/len(rolling) if rolling else None,
                                          'overlapping_windows': True},
                    'concentration': concentration(rows), 'exit_groups': gap_metrics(rows),
                    'daily': rows, 'rejections': dict(rejected), 'statistics': statistics,
                })
    return {
        'version': VERSION, 'frozen_candidate': FROZEN,
        'status': 'evaluated_frozen_candidate' if calendar['evaluated_dates'] else 'no_eligible_sessions',
        'observed_source_dates': source_dates, 'accepted_dates': calendar['evaluated_dates'],
        'intraday_eligible_dates': sorted(accepted), 'source_completeness_exclusions': excluded,
        'daily_calendar_dates': calendar['daily_calendar_dates'],
        'verified_no_trade_dates': calendar['verified_no_trade_dates'], 'excluded_dates': unknown,
        'daily_feature_status_counts': dict(Counter(feature['status'] for feature in features.values())),
        'cells': cells, 'stress_units': len(cells),
        'trial_count_sensitivity': list(trial_counts),
        'interpretation': [
            'Calendar months retain data coverage; months without eligible data have null performance.',
            'Rolling windows use 20 evaluated sessions including verified no-trade sessions; unknown gaps are excluded and disclosed.',
            'The strategy is frozen; stress profiles are compared without picking a new winner.',
            'History already inspected and earlier historical extensions do not create future OOS data.',
            'Returns and drawdowns describe T incremental realized cash flows, excluding base market P&L.',
            'Source timestamps, OHLCV execution and size-dependent impact remain modeling limitations.',
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--intraday', type=Path, required=True)
    parser.add_argument('--daily', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--skill-dir', type=Path, default=Path.home()/'.codex/skills/skill-backtest-overfit')
    parser.add_argument('--n-trials', type=int, nargs='+', default=[42, 168, 183])
    parser.add_argument('--skip-statistics', action='store_true')
    args = parser.parse_args()
    if any(count < 1 for count in args.n_trials):
        parser.error('Trial counts must be positive')
    intraday, intraday_input = read_document(args.intraday)
    daily, daily_input = read_document(args.daily)
    result = validate(intraday, daily, args.skill_dir, tuple(args.n_trials), args.skip_statistics)
    result['generated_at'] = datetime.now().astimezone().isoformat()
    result['input_manifest'] = [intraday_input, daily_input]
    result['code_manifest'] = [
        {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        for path in (Path(__file__), Path(engine.__file__), Path(candidate_rules.__file__), Path(research.__file__))
    ]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)+'\n')
    print(json.dumps({'output': str(args.output), 'status': result['status'], 'accepted_sessions': len(result['accepted_dates']),
                      'excluded_source_sessions': len(result['excluded_dates']), 'stress_units': result['stress_units']}))

if __name__ == '__main__':
    main()
