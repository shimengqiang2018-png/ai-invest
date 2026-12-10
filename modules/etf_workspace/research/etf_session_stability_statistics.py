"""Time-split uncertainty for every frozen ETF opening-session research cell.

Circular daily block resampling preserves observed zeros and local dependence.
It does not correct strategy selection or create unobserved forward sessions.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[3]), str(_Path(__file__).resolve().parents[3] / "tools")]

import argparse
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import sys

import numpy as np

VERSION = 'session-opening-independent-time-statistics-v1'
SPLIT = '2026-09-01'
SEED = 20261113
TRIAL_COUNTS = (42, 168, 185)
BLOCK_LENGTHS = (5, 20)


def exact_summary(rows):
    net = sum((Decimal(row['net']) for row in rows), Decimal(0))
    trades = [row['trade'] for row in rows if row['trade']]
    return {
        'first': rows[0]['day'] if rows else None,
        'last': rows[-1]['day'] if rows else None,
        'sessions': len(rows), 'completed_rounds': len(trades),
        'zero_realized_net_sessions': sum(Decimal(row['net']) == 0 for row in rows),
        'pending_position_sessions': sum(bool(row.get('pending_position')) for row in rows),
        'net': str(net),
        'net_per_session': str(net/len(rows)) if rows else None,
        'net_per_completed_round': str(net/len(trades)) if trades else None,
        'wins': sum(Decimal(trade['net']) > 0 for trade in trades),
    }


def seed_for(identity):
    digest = hashlib.sha256(identity.encode()).digest()
    return np.random.default_rng(np.random.SeedSequence([SEED, int.from_bytes(digest[:4], 'little')]))


def block_bootstrap(values, block_length, replicates, identity):
    values = np.asarray(values, dtype=float)
    n = len(values)
    if not n or block_length < 1 or replicates < 1:
        raise ValueError('Nonempty daily series, positive block and replicates are required')
    rng = seed_for(identity)
    count = math.ceil(n/block_length)
    starts = rng.integers(0, n, size=(replicates, count))
    indices = (starts[:, :, None] + np.arange(block_length)) % n
    samples = values[indices.reshape(replicates, -1)[:, :n]].mean(axis=1)
    quantiles = np.quantile(samples, [.025, .975])
    return {
        'method': 'circular_moving_daily_blocks_percentile',
        'block_sessions': block_length, 'replicates': replicates,
        'observed_daily_mean_yuan': float(values.mean()),
        'bootstrap_daily_mean_95_interval_yuan': quantiles.tolist(),
        'resample_mean_nonpositive_fraction': float(np.mean(samples <= 0)),
        'resample_mean': float(samples.mean()),
        'zero_daily_inputs_retained': int(np.sum(values == 0)),
        'full_block_count': count, 'final_block_trimmed': count*block_length-n,
        'random_seed_base': SEED,
        'seed_identity': identity,
        'interpretation': 'Conditional resampling uncertainty, unadjusted for selection and market regime change.',
    }, samples


def dependence(values):
    values = np.asarray(values, dtype=float)
    n = len(values)
    centered = values-values.mean()
    gamma0 = float(centered @ centered/n)
    autocorrelation = {}
    for lag in (1, 2, 5, 10, 20):
        autocorrelation[str(lag)] = float(centered[lag:] @ centered[:-lag]/n/gamma0) if n > lag and gamma0 > 0 else None
    hac = []
    for bandwidth in BLOCK_LENGTHS:
        lags = min(bandwidth, n-1)
        long_run_variance = gamma0
        for lag in range(1, lags+1):
            gamma = float(centered[lag:] @ centered[:-lag]/n)
            long_run_variance += 2*(1-lag/(lags+1))*gamma
        se = math.sqrt(max(0, long_run_variance)/n)
        hac.append({
            'bartlett_bandwidth': lags,
            'mean_standard_error_yuan': se,
            'normal_mean_95_interval_yuan': [float(values.mean())-1.959963984540054*se,
                                            float(values.mean())+1.959963984540054*se],
            'effective_n_moment_heuristic': n*gamma0/long_run_variance if long_run_variance > 0 else None,
        })
    return {'autocorrelation_global_mean_biased_acov': autocorrelation, 'HAC': hac,
            'effective_n_interpretation': 'Moment diagnostic under local stationarity, not independent trade count.'}


def original_skill_statistics(values, skill_dir):
    sys.path.insert(0, str(skill_dir/'scripts'))
    from deflated_sharpe import deflated_sharpe_ratio, minimum_track_record_length
    from haircut import haircut_sharpe
    values = np.asarray(values, dtype=float)
    if len(values) < 4 or np.var(values) == 0:
        return {'status': 'insufficient_or_zero_variance'}
    cells = []
    for count in TRIAL_COUNTS:
        dsr = deflated_sharpe_ratio(values/3750, n_trials=count)
        haircut = haircut_sharpe(dsr.observed_sharpe, n_obs=len(values), n_tests=count, method='holm')
        minimum = minimum_track_record_length(dsr.observed_sharpe, 0, dsr.skew, dsr.kurtosis)
        cells.append({'assumed_trial_count': count, 'DSR': asdict(dsr), 'Holm': asdict(haircut),
                      'minimum_track_record_length_against_zero_sr': minimum if math.isfinite(minimum) else None})
    return {'status': 'original_skill_single_estimate_variance_fallback', 'cells': cells,
            'PBO': None, 'PBO_status': 'full_historical_tried_configuration_matrix_unavailable'}


def analyze(document, skill_dir, replicates):
    output = []
    for cell in document['cells']:
        identity = '|'.join(str(cell[key]) for key in ('schedule', 'maximum_quantity', 'slippage', 'entry_delay_bars'))
        rows = cell['daily']
        if cell['source_exclusions']:
            raise ValueError('This full-calendar study requires separately resolved source exclusions')
        if rows != sorted(rows, key=lambda row: row['day']):
            raise ValueError('Daily observations must be chronological')
        if len({row['day'] for row in rows}) != len(rows):
            raise ValueError('Daily observations must be unique')
        if sum((Decimal(row['net']) for row in rows), Decimal(0)) != Decimal(cell['metrics']['net']):
            raise ValueError('Input cash-flow total differs from summary')
        periods = {'full': rows, 'May_through_August': [r for r in rows if r['day'] < SPLIT],
                   'September_through_November': [r for r in rows if r['day'] >= SPLIT]}
        analyses = {}
        replicates_by_period = {}
        for period, selected in periods.items():
            values = np.array([float(row['net']) for row in selected])
            bootstraps = []
            replicates_by_period[period] = {}
            for block in BLOCK_LENGTHS:
                bootstrap, samples = block_bootstrap(values, block, replicates, identity+'|'+period+'|'+str(block))
                bootstraps.append(bootstrap)
                replicates_by_period[period][block] = samples
            analyses[period] = {'summary': exact_summary(selected), 'bootstrap': bootstraps,
                                'dependence': dependence(values),
                                'original_skill': original_skill_statistics(values, skill_dir)}
        decay = []
        early_mean = float(analyses['May_through_August']['summary']['net_per_session'])
        late_mean = float(analyses['September_through_November']['summary']['net_per_session'])
        for block in BLOCK_LENGTHS:
            difference = replicates_by_period['September_through_November'][block]-replicates_by_period['May_through_August'][block]
            decay.append({'block_sessions': block, 'late_minus_early_daily_mean_yuan': late_mean-early_mean,
                          'independently_resampled_period_difference_95_interval_yuan': np.quantile(difference, [.025, .975]).tolist(),
                          'late_mean_lower_resample_fraction': float(np.mean(difference < 0)),
                          'interpretation': 'Prespecified descriptive September split, no formal change-point or selection-adjusted test.'})
        # Pending positions shift cash realization. Preserve a marked daily
        # equity-increment sensitivity instead of treating them as flat days.
        marked = [Decimal(row['marked_incremental_equity']) for row in rows]
        marked_changes = [float(value-(marked[i-1] if i else Decimal(0))) for i, value in enumerate(marked)]
        marked_sensitivity = []
        for block in BLOCK_LENGTHS:
            summary, _ = block_bootstrap(marked_changes, block, replicates, identity+'|marked|'+str(block))
            marked_sensitivity.append(summary)
        output.append({'identity': identity, 'schedule': cell['schedule'],
                       'maximum_quantity': cell['maximum_quantity'], 'slippage': cell['slippage'],
                       'entry_delay_bars': cell['entry_delay_bars'], 'periods': analyses,
                       'descriptive_time_decay': decay, 'marked_equity_increment_full_sensitivity': marked_sensitivity})
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=Path('data/etf-stability-20261113/session-opening-results.json'))
    parser.add_argument('--output', type=Path, default=Path('data/etf-stability-20261113/independent-time-statistics.json'))
    parser.add_argument('--skill-dir', type=Path, default=Path.home()/'.codex/skills/skill-backtest-overfit')
    parser.add_argument('--replicates', type=int, default=20000)
    args = parser.parse_args()
    raw = args.input.read_bytes()
    document = json.loads(raw)
    result = {
        'version': VERSION, 'created_at': datetime.now().astimezone().isoformat(),
        'data_cutoff': '2026-11-13', 'prespecified_descriptive_split': SPLIT,
        'source': {'path': str(args.input), 'sha256': hashlib.sha256(raw).hexdigest()},
        'code_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'skill_hashes': {name: hashlib.sha256((args.skill_dir/'scripts'/name).read_bytes()).hexdigest()
                         for name in ('deflated_sharpe.py', 'haircut.py')},
        'cells': analyze(document, args.skill_dir, args.replicates),
        'limitations': [
            'No rule optimization. Every input cost/delay/sizing cell is retained, including fixed-opening controls.',
            'Calendar split was fixed for this audit after historical results had already been inspected. It is descriptive, not true forward OOS.',
            'Daily realized zeros are retained, including pending-position days. Marked equity sensitivity is reported separately.',
            'Circular blocks can join the last and first observation. Both block lengths assume approximate within-period stationarity.',
            'Percentile intervals and resample fractions condition on the observed data; they do not represent future profit probability.',
            'Regime change, delayed fills, source error and unknown historical strategy trials are not fixed by bootstrap.',
            'DSR uses the original single-estimate variance fallback, potentially lenient. Trial counts are sensitivities, not a complete trial census.',
            'Original Holm helper applies a rank-one approximation. Full ordered family p-values are unavailable.',
            'PBO requires the full tried strategy matrix; the 16 stress cells share rules and cannot substitute for that matrix.',
            'All metrics concern incremental T cash flows, omitting bottom holdings and total account risk.',
        ]}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)+'\n')
    print(json.dumps({'output': str(args.output), 'cells': len(result['cells']), 'replicates_per_block': args.replicates}))


if __name__ == '__main__':
    main()
