"""Refresh both fixed-60 Yahoo histories together on a host with data access."""

import argparse
from datetime import datetime
import gzip
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import us_reference_fixed60 as policy
from .dbp.strategy.feeds import prior_us_session


def _verify_history(symbol, prior, candidate, cutoff):
    bars = candidate['bars']
    old = prior['bars']
    if bars[-1]['date'] != cutoff or cutoff < old[-1]['date']:
        raise ValueError(f'{symbol} 截止日缺失或快照倒退')
    # New dividends rescale the prior adjusted history uniformly. Never
    # reinterpret a raw-price revision or a changed historical return as such.
    scale = bars[0]['close'] / old[0]['close']
    for before, after in zip(old, bars, strict=False):
        if (before['date'] != after['date']
                or not math.isclose(before['raw_close'], after['raw_close'], rel_tol=1e-6)
                or not math.isclose(before['close'] * scale, after['close'], rel_tol=1e-5)):
            raise ValueError(f'{symbol} 历史日期、原始价或复权收益被修订 {before["date"]}')
    if len(bars) < len(old):
        raise ValueError(f'{symbol} 历史被截断')
    for prev, row in zip(bars[len(old)-1:], bars[len(old):]):
        if prev['date'] != prior_us_session(row['date']):
            raise ValueError(f'{symbol} 增量日线缺失 {row["date"]}')
    if not math.isclose(bars[-1]['close'], bars[-1]['raw_close'], rel_tol=1e-5):
        raise ValueError(f'{symbol} 复权基准日不一致')


def refresh(target, now, path):
    if target != now.date():
        raise ValueError('仅允许刷新当前日期可用的最新历史')
    cutoff = prior_us_session(target.isoformat())
    with gzip.open(path, 'rt') as src:
        previous = json.load(src)
    updated = {}
    for symbol in ('QQQ', 'SPY'):
        candidate = policy.yahoo_history(symbol, target, now)
        _verify_history(symbol, previous[symbol], candidate, cutoff)
        # Enforce the same Sina overlap and factor checks as production, before
        # replacing either symbol. The archive itself only contains Yahoo data.
        policy.foreign_from_seed(symbol, target, now, archive=candidate)
        updated[symbol] = candidate
    if [r['date'] for r in updated['QQQ']['bars']] != [r['date'] for r in updated['SPY']['bars']]:
        raise ValueError('两份海外参考交易日不一致')
    payload = json.dumps(updated, separators=(',', ':'), allow_nan=False).encode()
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(gzip.compress(payload, mtime=0))
            out.flush()
            tmp.chmod(path.stat().st_mode & 0o777)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return {s: {'cutoff': cutoff, 'rows': len(v['bars'])} for s, v in updated.items()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=policy.REFERENCE_SEED)
    args = parser.parse_args()
    now = datetime.now(policy.monitor.CN)
    print(json.dumps(refresh(now.date(), now, args.archive)))
