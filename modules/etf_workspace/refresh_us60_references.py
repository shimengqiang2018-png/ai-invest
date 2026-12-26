"""Maintain fixed-60 close histories as a verified pair on a data host."""

import argparse
from datetime import date, datetime
from http.client import HTTPException
from decimal import Decimal
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
import gzip
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import us_reference_fixed60 as policy
from .dbp.strategy.feeds import prior_us_session, us_session_available, us_session_close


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


def _sina_close(symbol, cutoff):
    name = 'gb_' + symbol.lower()
    url = 'https://hq.sinajs.cn/list=' + name
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn/'})
    with urlopen(request, timeout=8) as response:
        text = response.read(8192).decode('gb18030').strip()
    prefix = f'var hq_str_{name}="'
    if not text.startswith(prefix) or not text.endswith('";'):
        raise ValueError('新浪美股标的不符 '+symbol)
    fields = text[len(prefix):-2].split(',')
    close = datetime.combine(date.fromisoformat(cutoff), us_session_close(cutoff),
                             ZoneInfo('America/New_York'))
    if fields[25] != close.strftime('%b %d %I:%M%p %Z') or fields[29] != str(close.year):
        raise ValueError('新浪美股非目标常规收盘 '+symbol)
    price, previous, change = map(Decimal, (fields[1], fields[26], fields[4]))
    if (not all(x.is_finite() for x in (price, previous, change)) or min(price, previous) <= 0
            or abs(price-previous-change) > Decimal('0.0001')):
        raise ValueError('新浪美股收盘变动不符 '+symbol)
    return {'close': str(price), 'previous': str(previous), 'date': cutoff,
            'source': url, 'timestamp': fields[25]}


def _sina_daily_close(symbol, cutoff):
    """Independent end-of-day proof when the live quote endpoint is unavailable."""
    previous = prior_us_session(cutoff)
    rows, url = policy.sina_us_daily(symbol)
    pair = [r for r in rows if r['d'] in (previous, cutoff)]
    if [r['d'] for r in pair] != [previous, cutoff]:
        raise ValueError('新浪日线缺少相邻交易日或日期重复 '+symbol)
    prices = []
    for row in pair:
        low, price, high, volume = (Decimal(str(row[k])) for k in ('l', 'c', 'h', 'v'))
        if (not all(x.is_finite() for x in (low, price, high, volume))
                or not 0 < low <= price <= high or volume <= 0):
            raise ValueError('新浪日线价格或成交量异常 '+symbol)
        prices.append(price)
    factors, factor_url = policy.sina_us_factors(symbol)
    if len({r['d'] for r in factors}) != len(factors):
        raise ValueError('新浪复权因子日期重复 '+symbol)
    def factor(day):
        row = next((r for r in reversed(factors) if r['d'] <= day), None)
        if not row:
            raise ValueError('新浪复权因子缺失 '+symbol)
        scale, cash = Decimal(str(row['f'])), Decimal(str(row['c']))
        if not scale.is_finite() or scale <= 0 or not cash.is_finite():
            raise ValueError('新浪复权因子无效 '+symbol)
        return scale, cash
    f0, c0 = factor(previous)
    f1, c1 = factor(cutoff)
    dividend = c1 - c0
    if f0 != 1 or f1 != 1 or not 0 <= dividend < prices[0]:
        raise ValueError('新浪日线存在未核实的拆股或分红 '+symbol)
    return {'date': cutoff, 'close': str(prices[1]), 'previous': str(prices[0]-dividend),
            'source': url, 'factor_source': factor_url, 'dividend': str(dividend),
            'raw_previous': str(prices[0]), 'via': 'daily'}


def _domestic_update(symbol, prior, cutoff, now):
    """Maintenance only. Rebase prior levels uniformly for a confirmed cash event."""
    anchor = prior['bars'][-1]
    close = us_session_available(cutoff)
    if now <= close or anchor['date'] >= cutoff:
        raise ValueError('国内更新要求已收盘且晚于当前快照')
    if anchor['date'] != prior_us_session(cutoff):
        # Fill only action-free days before the session under review.
        previous_bars = policy.foreign_from_seed(
            symbol, datetime.fromisoformat(cutoff).date(), now, archive=prior
        )['bars']
        anchor = previous_bars[-1]
        if anchor['date'] != prior_us_session(cutoff):
            raise ValueError('国内更新缺少前一交易日')
        prior = {**prior, 'bars': previous_bars}
    tencent = policy.tencent_session(symbol, cutoff)
    try:
        sina = _sina_close(symbol, cutoff)
    except (OSError, HTTPException):
        # Never bypass an inconsistent quote, only a transport failure.
        sina = _sina_daily_close(symbol, cutoff)
    previous = Decimal(str(anchor['raw_close'])).quantize(Decimal('0.01'))
    cash = Decimal(tencent['dividend'])
    ex_price = Decimal(sina['previous'])
    if (not 0 <= cash < previous or Decimal(tencent['close']) != Decimal(sina['close'])
            or ('dividend' in sina and abs(Decimal(sina['dividend']) - cash) > Decimal('0.0005'))
            or abs(ex_price - Decimal(tencent['previous'])) > Decimal('0.005')
            or abs(previous - cash - ex_price) > Decimal('0.0005')):
        raise ValueError('腾讯与新浪的收盘、除息前收或现金分红不符 '+symbol)
    scale = float((previous - cash) / previous)
    bars = [dict(row, close=row['close'] * scale) for row in prior['bars']]
    price = float(tencent['close'])
    bars.append({'date': cutoff, 'close': price, 'raw_close': price})
    updates = [*prior.get('domestic_updates', []),
               {'tencent': tencent, 'sina': sina, 'retrieved_at': now.isoformat()}]
    return {**prior, 'bars': bars, 'domestic_updates': updates}


def refresh(target, now, path, *, domestic=False):
    if target != now.date():
        raise ValueError('仅允许刷新当前日期可用的最新历史')
    cutoff = prior_us_session(target.isoformat())
    with gzip.open(path, 'rt') as src:
        previous = json.load(src)
    updated = {}
    for symbol in ('QQQ', 'SPY'):
        candidate = (_domestic_update(symbol, previous[symbol], cutoff, now) if domestic
                     else policy.yahoo_history(symbol, target, now))
        _verify_history(symbol, previous[symbol], candidate, cutoff)
        policy._check_known_actions(previous[symbol], candidate, cutoff)
        # Enforce the same Sina overlap and factor checks as production, before
        # replacing either symbol. Domestic updates carry both original sources.
        checked = policy.foreign_from_seed(symbol, target, now, archive=candidate)
        if checked['bars'][-1]['date'] != cutoff:
            raise ValueError('海外快照未核验至目标交易日 '+symbol)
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
    parser.add_argument('--domestic', action='store_true', help='核验腾讯和新浪的上一交易日收盘并续接一日')
    args = parser.parse_args()
    now = datetime.now(policy.monitor.CN)
    print(json.dumps(refresh(now.date(), now, args.archive, domestic=args.domestic)))
