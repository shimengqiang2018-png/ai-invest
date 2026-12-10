"""Reconstruct complete five-minute bars from archived one-minute observations.

This compares vendor aggregation consistency. One-minute endpoints share possible
upstream dependencies and are not tick-level adjudication of true extrema.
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
import statistics


def normalize(document, source):
    if source == 'sina':
        return [{**{key: float(row[key]) for key in ('open', 'high', 'low', 'close', 'volume')},
                 'at': row['day'].replace(' ', 'T')+'+08:00'} for row in document]
    if source == 'tencent':
        values = document['data']['sh513310']['m1']
        return [{'at': datetime.strptime(str(row[0]), '%Y%m%d%H%M').isoformat()+'+08:00',
                 'open': float(row[1]), 'close': float(row[2]), 'high': float(row[3]),
                 'low': float(row[4]), 'volume': float(row[5])*100} for row in values]
    values = [row.split(',') for row in document['data']['klines']]
    return [{'at': row[0].replace(' ', 'T')+':00+08:00',
             'open': float(row[1]), 'close': float(row[2]), 'high': float(row[3]),
             'low': float(row[4]), 'volume': float(row[5])*100} for row in values]


def aggregate(bars):
    grouped = defaultdict(list)
    rejected = []
    for bar in bars:
        at = datetime.fromisoformat(bar['at'])
        clock = at.strftime('%H:%M')
        if not ('09:31' <= clock <= '11:30' or '13:01' <= clock <= '15:00'):
            rejected.append({'at': bar['at'], 'reason': 'outside_continuous_one_minute_slots'})
            continue
        minutes_to_end = (5-at.minute % 5) % 5
        end = at+timedelta(minutes=minutes_to_end)
        grouped[end.isoformat()].append(bar)
    result = []
    for end, values in sorted(grouped.items()):
        values.sort(key=lambda row: row['at'])
        final = datetime.fromisoformat(end)
        expected = [(final-timedelta(minutes=i)).isoformat() for i in range(4, -1, -1)]
        valid = all(all(Decimal(str(row[key])).is_finite() for key in ('open', 'high', 'low', 'close', 'volume'))
                    and 0 < row['low'] <= min(row['open'], row['close'])
                    <= max(row['open'], row['close']) <= row['high'] and row['volume'] >= 0
                    for row in values)
        if [row['at'] for row in values] != expected or not valid:
            rejected.append({'at': end, 'reason': 'incomplete_duplicate_or_invalid_one_minute_group'})
            continue
        result.append({'at': end, 'open': values[0]['open'], 'close': values[-1]['close'],
                       'high': max(row['high'] for row in values), 'low': min(row['low'] for row in values),
                       'volume': sum(row['volume'] for row in values)})
    return result, rejected


def compare(left, right):
    pairs = sorted(set(left)&set(right))
    fields = {}
    for key in ('open', 'high', 'low', 'close', 'volume'):
        differences = [abs(Decimal(str(left[at][key]))-Decimal(str(right[at][key]))) for at in pairs]
        fields[key] = {'pairs': len(pairs), 'equal': sum(value == 0 for value in differences),
                       'median_absolute_difference': str(statistics.median(differences)) if differences else None,
                       'maximum_absolute_difference': str(max(differences)) if differences else None}
    return {'first': pairs[0] if pairs else None, 'last': pairs[-1] if pairs else None, 'fields': fields}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw-dir', type=Path, required=True)
    parser.add_argument('--m5-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    inputs = []
    minutes = {}
    aggregated = {}
    coverage = {}
    for source in ('sina', 'eastmoney', 'tencent'):
        path = args.raw_dir/f'{source}_m1.raw.json'
        raw = path.read_bytes()
        bars = normalize(json.loads(raw), source)
        inputs.append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
        values, rejected = aggregate(bars)
        minutes[source] = {bar['at']: bar for bar in bars}
        aggregated[source] = {bar['at']: bar for bar in values}
        coverage[source] = {'one_minute_rows': len(bars), 'complete_5m_rows': len(values), 'rejected': rejected}
    comparisons = []
    for source in ('sina', 'eastmoney', 'tencent'):
        path = args.m5_dir/f'sh513310.m5.{source}.json'
        raw = path.read_bytes()
        inputs.append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
        document = json.loads(raw)
        volume_factor = 100 if document['volume_unit'] == 'lots_as_reported' else 1
        direct = {bar['at']: {**bar, 'volume': bar['volume']*volume_factor} for bar in document['bars']}
        for minute_source in aggregated:
            comparisons.append({'direct_m5_source': source, 'aggregated_m1_source': minute_source,
                                **compare(direct, aggregated[minute_source])})
    day = '2026-11-11'
    opening_ranges = []
    for source, bars in aggregated.items():
        opening = [bar for at, bar in bars.items() if at[:10] == day and '09:35' <= at[11:16] <= '10:00']
        if len(opening) == 6:
            opening_ranges.append({'source': source, 'day': day, 'low': min(bar['low'] for bar in opening),
                                   'high': max(bar['high'] for bar in opening)})
    output = {'version': 'minute-aggregation-audit-v1', 'coverage': coverage, 'comparisons': comparisons,
              'november_11_reconstructed_opening_range': opening_ranges,
              'input_manifest': inputs, 'code_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'limitations': ['Recent one-minute window only, not a validation of six-month extrema.',
                              'Potential common upstream data, not independent exchange tick confirmation.',
                              'Time labeling inferred from session slots and complete groups, not vendor contractual specification.',
                              'Volume normalization assumptions retained; no future whole-bar volume used for live sizing.']}
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps({'coverage': {key: {k:v for k,v in val.items() if k != 'rejected'} for key, val in coverage.items()},
                      'comparisons': comparisons, 'range': opening_ranges}, ensure_ascii=False))


if __name__ == '__main__':
    main()
