"""Causal overseas-reference momentum adapter for confirmed manual ETF execution.

The risk target is 60%; eligible government bonds use the remainder up to 95%.
This module never places orders and never treats an alert as a confirmed fill.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from http.client import HTTPException
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
import gzip
import json
import math
import re
import statistics
from urllib.parse import quote, urlencode

from modules.etf_workspace import daily_plan_data as data
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace.dbp.strategy.feeds import (cached_cboe_term, cboe_history,
                                                      prior_us_session, us_session_available,
                                                      us_session_close)

from modules.etf_workspace.strategy_presentation import FIXED60 as VERSION, FIXED60_NAME as NAME

CODES = ('159915', '159941', '513030', '513520', '159985', '518880', '513100', '513500')
SYMBOLS = tuple(('sz' if a.startswith('1') else 'sh') + a for a in (*CODES, '511010'))
NAMES = dict(zip(SYMBOLS, ('创业板ETF', '纳指ETF', '德国ETF', '日经ETF', '豆粕ETF', '黄金ETF', '纳指ETF', '标普500ETF', '国债ETF')))
REFERENCES = {'sz159941': 'QQQ', 'sh513100': 'QQQ', 'sh513500': 'SPY'}
SEED = Path(__file__).resolve().parent / 'config/us60-history-seed.json.gz'
REFERENCE_SEED = SEED.with_name('us60-reference-seed.json.gz')


def llt(values):
    a = 2 / 81
    result = list(values)
    for i in range(2, len(values)):
        result[i] = ((a-a*a/4)*values[i] + a*a/2*values[i-1]
                     - (a-3*a*a/4)*values[i-2] + 2*(1-a)*result[i-1]
                     - (1-a)**2*result[i-2])
    return result


def score(values):
    if len(values) < 26 or any(not math.isfinite(v) or v <= 0 for v in values):
        raise ValueError('动量历史不足或价格无效')
    y = [math.log(v) for v in values[-26:]]
    w = [1+i/25 for i in range(26)]
    # numpy.polyfit(w=...) minimizes squared weighted residuals.
    total = sum(v*v for v in w)
    mx = sum(i*w[i]**2 for i in range(26))/total
    my = sum(y[i]*w[i]**2 for i in range(26))/total
    slope = sum(w[i]**2*(i-mx)*(y[i]-my) for i in range(26))/sum(w[i]**2*(i-mx)**2 for i in range(26))
    intercept = my-slope*mx
    mean = statistics.mean(y)
    denom = sum(w[i]*(y[i]-mean)**2 for i in range(26))
    r2 = 1-sum(w[i]*(y[i]-slope*i-intercept)**2 for i in range(26))/denom if denom else 0
    return math.expm1(slope*250)*r2


def weak(values):
    trend = llt(values)
    return len(values) >= 22 and values[-1] < trend[-1] and trend[-1]/trend[-21]-1 < -.03


def factor_table(symbol):
    url = f'https://finance.sina.com.cn/realstock/company/{symbol}/hfq.js'
    body = data.read_url(url)
    parsed, _ = json.JSONDecoder().raw_decode(body[body.index('{'):])
    rows = sorted(parsed['data'], key=lambda r: r['d'])
    if not rows or any(float(r['s']) <= 0 or float(r['u']) < 0 for r in rows):
        raise ValueError('基金分红/折算因子无效 '+symbol)
    return rows, url


def domestic(symbol, cutoff, seed):
    latest = data.daily_verified(symbol, cutoff)
    if symbol not in SYMBOLS:
        return latest
    history = deepcopy(seed['symbols'][symbol[2:]])
    raw, signals = history['raw'], history['signals']
    for row in raw.values():row['volume'] = float(row.get('volume',0))*100  # research raw lots -> shares
    factors, url = factor_table(symbol)
    def event(day):
        eligible = [r for r in factors if r['d'] <= day]
        if not eligible:
            raise ValueError('缺少历史折算因子 '+symbol)
        r = eligible[-1]
        return float(r['s']), float(r['s'])*float(r['u'])
    anchor = seed['cutoff']
    old = history['event']
    split, cash = event(anchor)
    if abs(split/float(old['split'])-1) > 1e-7 or abs(cash-float(old['cash_per_original_share'])) > 1e-7:
        raise ValueError('历史分红/折算被修订，需复核历史种子 '+symbol)
    previous = anchor
    changed = []
    for row in latest['bars']:
        day = row['date']
        if day <= anchor:
            if day in raw and abs(row['close']/float(raw[day]['close'])-1) > .002:
                raise ValueError('历史原始价格被修订 '+symbol)
            continue
        if row['volume'] <= 0:
            raise ValueError('增量日线无成交，暂停自动选取 '+symbol)
        if data.previous_session(date.fromisoformat(day)).isoformat() != previous:
            raise ValueError('增量日线不连续 '+symbol)
        s, c = event(day)
        ratio, dividend = s/split, (c-cash)/split
        if dividend < -1e-8:
            raise ValueError('累计分红倒退 '+symbol)
        if abs(ratio-1) > 1e-8 or dividend > 1e-8:
            changed.append(day)
        scale = float(signals[previous]['close'])/float(raw[previous]['close'])
        signals[day] = {**row, **{k: scale*(row[k]*ratio+dividend) for k in ('open','high','low','close')}}
        raw[day] = row
        previous, split, cash = day, s, c
    if previous != cutoff:
        raise ValueError('历史更新未到截止日 '+symbol)
    latest.update(signal_bars=[{'date':d, **r} for d,r in sorted(signals.items()) if d <= cutoff],
                  raw_history=raw, corporate_action_dates=changed, factor_source=url)
    return latest


class ReferenceConflict(ValueError):
    """Do not bypass a known price or corporate-action conflict by switching feeds."""


def tencent_session(symbol, expected):
    """Read a completed US cash session, never the separate after-hours field."""
    ticker = {'QQQ': 'usQQQ.OQ', 'SPY': 'usSPY.AM'}[symbol]
    url = f'https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={ticker},day,,,200,qfq'
    node = data.read_json(url)['data'][ticker]
    quote_row = node['qt'][ticker]
    bar = node['qfqday'][-1]
    close = us_session_close(expected).strftime('%H:%M')
    if (bar[0] != expected or quote_row[2] != ticker[2:] or quote_row[35] != 'USD'
            or not re.fullmatch(re.escape(expected) + ' ' + re.escape(close) + r':[0-5]\d',
                                quote_row[30])):
        raise ValueError('腾讯美股收盘标的或日期不符 '+symbol)
    price, previous = Decimal(quote_row[3]), Decimal(quote_row[4])
    if (not price.is_finite() or not previous.is_finite() or min(price, previous) <= 0
            or price != Decimal(bar[2]) or not Decimal(bar[4]) <= price <= Decimal(bar[3])
            or Decimal(bar[5]) <= 0):
        raise ReferenceConflict('腾讯美股收盘价格异常 '+symbol)
    cash = Decimal(0)
    if len(bar) > 6:
        event = bar[6]
        if len(bar) != 7 or not isinstance(event, dict) or event.get('cqr') != expected or event.get('hgcgContent'):
            raise ReferenceConflict('腾讯公司行动未核实 '+symbol)
        match = re.fullmatch(r'每股分配(\d+(?:\.\d+)?)美元', str(event.get('FHcontent')))
        if not match or Decimal(match[1]) <= 0:
            raise ReferenceConflict('不支持的美股公司行动 '+symbol)
        cash = Decimal(match[1])
    return {'date': expected, 'close': str(price), 'previous': str(previous),
            'dividend': str(cash), 'source': url, 'timestamp': quote_row[30]}


def sina_us_daily(symbol):
    url = f'https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20_data=/US_MinKService.getDailyK?symbol={symbol}'
    body = data.read_url(url)
    rows, _ = json.JSONDecoder().raw_decode(body[body.index('([')+1:])
    return rows, url


def sina_us_factors(symbol):
    url = f'https://finance.sina.com.cn/us_stock/company/reinstatement/{symbol}_qfq.js'
    text = data.read_url(url)
    factors, _ = json.JSONDecoder().raw_decode(text[text.index('{'):])
    return sorted(factors['data'], key=lambda r: r['d']), url


def foreign_from_seed(symbol, target, now, *, archive=None):
    """Use raw closes only across action-free days after a verified snapshot."""
    if archive is None:
        with gzip.open(REFERENCE_SEED, 'rt') as f:
            archive = json.load(f)[symbol]
    opening = min(now,datetime.combine(target,time(9),monitor.CN))
    def usable(day):
        d = date.fromisoformat(day)
        return d < target and us_session_available(d) < opening
    rows = [r for r in archive['bars'] if usable(r['date'])]
    if len(rows) < 500:
        raise ValueError('海外参考历史种子不足')
    anchor = rows[-1]['date']
    daily_rows, url = sina_us_daily(symbol)
    raw = {}
    for row in daily_rows:
        day = row['d']
        if usable(day):
            if day in raw:
                raise ValueError('海外原始价日期重复 '+symbol)
            raw[day] = float(row['c'])
    expected = prior_us_session(str(target))
    updates = [u for u in archive.get('domestic_updates', []) if u['tencent']['date'] <= anchor]
    if any(datetime.fromisoformat(u['retrieved_at']) > opening for u in updates):
        raise ReferenceConflict('国内快照采集晚于盘前截止时间 '+symbol)
    session = None
    # The daily file can lag the quote by one session. For a maintained
    # update the second closing quote is already stored in the snapshot.
    last = max(raw, default=None)
    lagging = last == prior_us_session(expected)
    maintained = bool(updates and updates[-1]['tencent']['date'] == expected)
    extend = anchor < expected and (lagging or last == expected)
    if expected == prior_us_session(str(now.date())) and usable(expected) and ((lagging and maintained) or extend):
        session = tencent_session(symbol, expected)
        if anchor == expected:
            proof = updates[-1]
            if (any(Decimal(proof['tencent'][k]) != Decimal(session[k])
                    for k in ('close', 'previous', 'dividend')) or proof['sina']['date'] != expected
                    or Decimal(proof['sina']['close']) != Decimal(session['close'])
                    or float(session['close']) != rows[-1]['raw_close']):
                raise ReferenceConflict('国内收盘快照复核失败 '+symbol)
        elif (Decimal(session['dividend']) or prior_us_session(expected) not in raw or
              abs(float(session['previous']) - raw[prior_us_session(expected)]) > .0051):
            raise ReferenceConflict('海外分红或拆股已发生，须更新复权快照 '+symbol)
        if expected in raw and abs(raw[expected] - float(session['close'])) > .0051:
            raise ReferenceConflict('新浪与腾讯美股收盘不一致 '+symbol)
        raw[expected] = float(session['close'])
    if anchor not in raw or (target-date.fromisoformat(max(raw))).days > 7:
        raise ValueError('海外续接日线缺失或过期 '+symbol)
    overlap = rows[-21:]
    if any(r['date'] not in raw for r in overlap):
        raise ValueError('海外历史核对区间缺失 '+symbol)
    if any(not math.isfinite(raw[r['date']]) or abs(raw[r['date']]/r['raw_close']-1) > .002
           for r in overlap):
        raise ReferenceConflict('海外原始价与归档历史不一致 '+symbol)
    factors, factor_url = sina_us_factors(symbol)
    def event(day):
        eligible = [r for r in factors if r['d'] <= day]
        if not eligible:raise ValueError('海外公司行动因子缺失')
        r = eligible[-1]
        f,c = float(r['f']),float(r['c'])
        if not math.isfinite(f) or f <= 0 or not math.isfinite(c):raise ValueError('海外公司行动因子无效')
        return f,c
    # A refresh must actually incorporate a dividend, not just append its raw bar.
    # Only compare event dates, never substitute Sina's additive adjustment.
    actions = {u['tencent']['date']: float(u['tencent']['dividend']) for u in updates}
    for left, right in zip(overlap, overlap[1:]):
        f0, c0 = event(left['date'])
        f1, c1 = event(right['date'])
        if f0 == f1 and c0 != c1 and math.isclose(
            left['close']/left['raw_close'], right['close']/right['raw_close'], rel_tol=1e-6
        ):
            raise ReferenceConflict('复权历史未反映分红 '+symbol+' '+right['date'])
        if right['date'] in actions and (f0, c0) != (f1, c1):
            if f0 != f1 or abs(c1-c0-actions[right['date']]) > .00051:
                raise ReferenceConflict('新浪公司行动与国内收盘快照不符 '+symbol)
    _check_known_actions(archive, archive, anchor)
    original = event(anchor)
    scale = rows[-1]['close']/raw[anchor]
    for day,value in sorted(raw.items()):
        if day <= anchor:continue
        if event(day) != original:
            raise ReferenceConflict('海外分红或拆股已发生，须更新复权快照 '+symbol)
        if not math.isfinite(value) or value <= 0:raise ValueError('海外原始价无效')
        rows.append({'date':day,'close':value*scale,'raw_close':value})
    return {'bars': rows, 'source': url, 'archive_source': archive['source'],
            'factor_source': factor_url, 'provider': 'domestic_verified' if updates else 'yahoo_archive_sina_action_free_continuation',
            'live_provider': 'sina+tencent' if session else 'sina', 'archive_cutoff': anchor,
            'domestic_updates': updates, 'tencent_session': session, 'cross_check_overlap': len(overlap),
            'independent_price_check': 'last_21_archive_raw_closes_only'}


def yahoo_history(symbol, target, now):
    """Fetch matching raw and adjusted closes for live use and archive refresh."""
    opening = min(now, datetime.combine(target, time(9), monitor.CN))
    ny = ZoneInfo('America/New_York')
    errors = []
    for host in ('query1', 'query2'):
        url = f'https://{host}.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe="")}?'+urlencode({
            'period1': int(datetime(2012, 1, 1, tzinfo=timezone.utc).timestamp()),
            'period2': int(now.timestamp()), 'interval': '1d', 'events': 'div,splits'})
        try:
            chart = data.read_json(url)['chart']['result'][0]
            if chart['meta']['exchangeTimezoneName'] != ny.key or chart['meta']['symbol'] != symbol:
                raise ValueError('海外市场或标的不符')
            adjusted = chart['indicators']['adjclose'][0]['adjclose']
            raw = chart['indicators']['quote'][0]['close']
            rows = []
            for stamp, price, close in zip(chart['timestamp'], raw, adjusted, strict=True):
                day = datetime.fromtimestamp(stamp, ny).date()
                if day >= target or us_session_available(day) >= opening:
                    continue
                if rows and str(day) <= rows[-1]['date']:
                    raise ValueError('海外日线日期重复或倒序')
                if not all(math.isfinite(v) and v > 0 for v in (price, close)):
                    raise ValueError('海外原始价或复权价无效')
                rows.append({'date': str(day), 'close': float(close), 'raw_close': float(price)})
            if len(rows) < 500 or (target-date.fromisoformat(rows[-1]['date'])).days > 7:
                raise ValueError('海外参考历史不足或过期')
            return {'bars': rows, 'source': url, 'retrieved_at': now.isoformat()}
        except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, HTTPException) as exc:
            errors.append(f'{host} {type(exc).__name__}')
    raise ValueError(f'Yahoo {symbol} 数据不可用 ({", ".join(errors)})')


def foreign(symbol, target, now):
    expected = prior_us_session(str(target))

    def checked(result):
        bars = result['bars']
        if bars[-1]['date'] != expected:
            raise ValueError('缺少最近美股收盘 '+expected)
        anchor = result.get('archive_cutoff') or bars[-26]['date']
        cursor = expected
        for row in reversed(bars):
            if row['date'] != cursor:
                raise ValueError('海外参考日线断档 '+cursor)
            if cursor == anchor:
                break
            cursor = prior_us_session(cursor)
        return result

    try:
        return checked(foreign_from_seed(symbol, target, now))
    except ReferenceConflict:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, HTTPException) as primary:
        try:
            result = checked(yahoo_history(symbol, target, now))
            # A live provider may still be serving yesterday's adjustment
            # coefficients even though its raw close is already current.
            with gzip.open(REFERENCE_SEED, 'rt') as fp:
                archive = json.load(fp)[symbol]
            _check_known_actions(archive, result, expected)
            return {**result, 'provider': 'yahoo', 'fallback_from': 'sina',
                    'independent_price_check': False}
        except ValueError as exc:
            raise ValueError(f'海外参考数据不可用 {symbol} 新浪 {str(primary)[:120]} ({exc})') from None


def _check_known_actions(archive, candidate, expected):
    dividends = [u['tencent'] for u in archive.get('domestic_updates', [])
                 if u['tencent']['date'] <= expected and Decimal(u['tencent']['dividend'])]
    if not dividends:
        return
    bars = {r['date']: r for r in candidate['bars']}
    for action in dividends:
        day = action['date']
        left, right = bars.get(prior_us_session(day)), bars.get(day)
        if not left or not right:
            raise ReferenceConflict('备用历史缺少已核实的除息日 '+day)
        implied = left['raw_close'] - left['close'] * right['raw_close'] / right['close']
        if abs(implied - float(action['dividend'])) > .00051:
            raise ReferenceConflict('备用复权价未反映已核实的分红 '+day)


def macro(target, now):
    expected = prior_us_session(str(target))
    available = us_session_available(expected)
    if available >= now:
        raise ValueError('VIX尚未收盘')
    cached = cached_cboe_term(str(target), now)
    if cached is not None:
        values, source = cached
    else:
        try:
            long, _ = cboe_history('VIX3M', expected, read=data.read_url)
            short, source = cboe_history('VIX', expected, read=data.read_url)
        except (OSError, ValueError, KeyError, TypeError, HTTPException) as exc:
            raise ValueError('VIX期限结构缺失或过期') from exc
        values = {'VIX': short[expected], 'VIX3M': long[expected]}
    return {'date': expected, **values, 'term': values['VIX'] <= values['VIX3M'],
            'source': source, 'via': 'dbp_prefetch' if cached else 'direct'}


def collect(account, target, now):
    cutoff = str(data.previous_session(target))
    with gzip.open(SEED,'rt') as f:
        seed = json.load(f)
    if cutoff < seed['cutoff']:
        raise ValueError('正式策略不接受历史日期回填')
    symbols = set(SYMBOLS) | {r['symbol'] for r in account['holdings'] if r['quantity']}
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {s:pool.submit(domestic,s,cutoff,seed) for s in symbols}
        refs = {s:pool.submit(foreign,s,target,now) for s in ('QQQ','SPY')}
        gate = pool.submit(macro,target,now)
        return {'cutoff':cutoff,'retrieved_at':now.isoformat(),
                'daily':{s:f.result() for s,f in jobs.items()},
                'references':{s:f.result() for s,f in refs.items()},'macro':gate.result(),
                'errors':{},'news':{},'overnight':{}}


def decision(inputs, account, target, state=None):
    state = deepcopy(state or {})
    cutoff = inputs['cutoff']
    if cutoff != str(data.previous_session(target)):
        raise ValueError('策略数据未截止到上一交易日')
    for s in SYMBOLS:
        rows = inputs['daily'][s]['signal_bars']
        days = [r['date'] for r in rows]
        if not days or days != sorted(set(days)) or days[-1] != cutoff:
            raise ValueError('策略日线重复、过期或包含未来数据 '+s)
    if inputs['macro'].get('date','') >= str(target):
        raise ValueError('VIX数据晚于可用截止日期')
    for ref in ('QQQ','SPY'):
        if inputs['references'][ref]['bars'][-1]['date'] >= str(target):
            raise ValueError('海外参考包含当日尚未收盘数据')
    if state.get('cutoff','') > cutoff:
        raise ValueError('追踪止损状态晚于输入日期')
    held = {r['symbol'] for r in account['holdings'] if r['quantity']}
    peak = {s:v for s,v in state.get('peak',{}).items() if s in held}
    cooldown = state.get('cooldown',{})
    stopped = []
    for s in held & set(SYMBOLS[:-1]):
        rows = inputs['daily'][s]['signal_bars']
        high = max(float(r['high']) for r in rows if r['date'] >= state.get('cutoff',cutoff))
        peak[s] = max(peak.get(s,high),high)
        if float(rows[-1]['close']) <= peak[s]*.95:
            end = target
            for _ in range(5):
                end += timedelta(days=1)
                while not data.trading_day(end):end += timedelta(days=1)
            cooldown[s] = str(end)
            stopped.append(s)
    liquidity = {}
    for s in ('sz159941','sh513100'):
        rows = sorted(inputs['daily'][s]['raw_history'].items())[-21:]
        if len(rows) != 21:
            raise ValueError('同类产品流动性历史不足')
        liquidity[s] = statistics.mean(float(r['close'])*float(r['volume']) for _,r in rows)
    representative = max(liquidity,key=lambda s:(liquidity[s],s))
    scores = {}
    for s in SYMBOLS[:-1]:
        values = [float(r['close']) for r in inputs['daily'][s]['signal_bars']]
        if len(values) < 26 or s in stopped or str(target) < cooldown.get(s,'') or weak(values):
            continue
        if s in ('sz159941','sh513100') and s != representative:
            continue
        if s not in ('sz159985','sh518880') and not inputs['macro']['term']:
            continue
        if s in REFERENCES:
            values = [r['close'] for r in inputs['references'][REFERENCES[s]]['bars']]
            if weak(values):continue
        value = score(values)
        if 0 < value < 5:scores[s] = value
    selected = max(scores,key=lambda s:(scores[s],s[2:])) if scores else None
    bond = [float(r['close']) for r in inputs['daily']['sh511010']['signal_bars']]
    returns = [b/a-1 for a,b in zip(bond[-21:],bond[-20:])]
    eligible = len(bond) >= 61 and bond[-1]/bond[-61]-1 > 0 and statistics.stdev(returns)*math.sqrt(252) <= .03
    weights = {s:'0' for s in SYMBOLS}
    if selected:weights[selected] = '.60'
    if eligible:weights['sh511010'] = '.35' if selected else '.95'
    return {'weights':weights,'selected':selected,'scores':scores,'bond_eligible':eligible,
            'representative':representative,'liquidity_proxy':liquidity,'stopped':stopped,
            'state':{'cutoff':cutoff,'peak':peak,'cooldown':cooldown},
            'previous_state':state,
            'changed':weights != state.get('weights') or bool(stopped),
            'macro':inputs['macro']}


def validate_config(cfg):
    try:
        from modules.etf_workspace import portfolio_signal_policy as core
    except ModuleNotFoundError:
        import modules.etf_workspace.portfolio_signal_policy as core
    if cfg.get('portfolio_policy') != VERSION or cfg.get('rule_version') != VERSION:
        raise ValueError('海外参考动量策略版本无效')
    a = cfg['allocation']
    weight = core.number(a['target_weight'])
    if weight not in (Decimal(0),Decimal('.60'),Decimal('.35'),Decimal('.95')):
        raise ValueError('海外参考动量权重无效')
    if weight > 0 and cfg['symbol'] not in SYMBOLS:
        raise ValueError('新买入标的不在研究池')
    if cfg['symbol'] == 'sh511010' and weight not in (Decimal(0),Decimal('.35'),Decimal('.95')):
        raise ValueError('国债目标无效')
    if cfg['symbol'] != 'sh511010' and weight not in (Decimal(0),Decimal('.60')):
        raise ValueError('风险仓目标无效')
    # Reuse the common ledger/budget invariants without the legacy universe/weight constraints.
    legacy = deepcopy(cfg)
    legacy.update(portfolio_policy=core.VERSION,rule_version=core.VERSION,symbol=core.SYMBOLS[0])
    legacy['allocation']['target_weight'] = '.2'
    core.validate_config(legacy)
    if cfg.get('strategy_name') != NAME:
        raise ValueError('正式策略名称不一致')
    return cfg


def build_records(account, inputs, template, target, analysis_id, selected, buy_floor=None):
    try:
        from modules.etf_workspace import portfolio_signal_policy as core
    except ModuleNotFoundError:
        import modules.etf_workspace.portfolio_signal_policy as core
    holdings = core.holdings_of(account)
    symbols = set(selected['weights']) | {s for s,r in holdings.items() if r['quantity']}
    prices = {s:core.number(inputs['daily'][s]['bars'][-1]['close'],positive=True) for s in symbols}
    risk = core.nav_and_floor(account,prices)
    nav, cash = core.number(risk['nav']), core.number(account['cash'])
    floor = max(core.number(risk['floor']),core.number(buy_floor or 0))
    targets = {s:core.floor_lot(nav*core.number(selected['weights'].get(s,0))/prices[s]) for s in symbols}
    prior = selected.get('previous_state',{})
    pending = not selected['changed'] and prior.get('rebalance_pending')
    if pending:
        targets = {s:prior.get('target_quantities',{}).get(s,0) for s in symbols}
    elif not selected['changed']:
        targets = {s:holdings.get(s,{}).get('quantity',0) if core.number(selected['weights'].get(s,0)) else 0 for s in symbols}
    required_sales = {s:q for s,q in targets.items() if holdings.get(s,{}).get('quantity',0) > q}
    selected['state'].update(weights=selected['weights'],target_quantities=targets,
                             rebalance_pending=any(holdings.get(s,{}).get('quantity',0) != q for s,q in targets.items()))
    # Freeze independent budgets from confirmed cash only; never credit an unconfirmed sale.
    deficits = {s:max(Decimal(0),prices[s]*(targets[s]-holdings.get(s,{}).get('quantity',0))) for s in symbols}
    total = sum(deficits.values(),Decimal(0))
    scale = min(Decimal(1),cash/total) if total else Decimal(0)
    records = []
    for s in sorted(symbols):
        quantity = holdings.get(s,{}).get('quantity',0)
        target_q = targets[s]
        budget = (deficits[s]*scale).quantize(Decimal('.01'),rounding='ROUND_FLOOR') if target_q > quantity else Decimal(0)
        planned = quantity-target_q if quantity > target_q else core.floor_lot(budget/prices[s])
        action = 'sell' if quantity > target_q else 'buy' if planned else 'hold'
        if action == 'hold':budget = Decimal(0)
        reasons = []
        if action == 'buy' and nav <= floor:
            reasons.append('账户权益达到已设置的买入底线')
        a = dict(phase=action,action=action,planned_quantity=planned,target_quantity=target_q,
                 cash_budget=str(budget),reference_close=str(prices[s]),price_cutoff=inputs['cutoff'],
                 account_revision=account['revision'],target_weight=selected['weights'].get(s,'0'),
                 target_notional=str(nav*core.number(selected['weights'].get(s,0))),baseline_quantity=quantity,
                 baseline_notional=str(prices[s]*quantity),blocked_reasons=reasons,portfolio_risk=risk,
                 buy_floor=str(floor),sell_session=str(target),requires_sell_first=True,
                 required_sales=required_sales)
        # Start with the already scrubbed core template, rather than inheriting T entry rules.
        cfg = {k:deepcopy(template[k]) for k in ('quote_max_age_seconds','poll_seconds','notification_cooldown_seconds') if k in template}
        cfg.update(portfolio_policy=VERSION,rule_version=VERSION,strategy_name=NAME,
                   plan_date=str(target),symbol=s,name=holdings.get(s,{}).get('name',NAMES.get(s,s)),
                   base_quantity=quantity,planned_quantity=planned,trade_quantity=planned,max_trade_quantity=planned,
                   weights={},reference_ids={},primary_reference='',entry_enabled=False,allocation=a,
                   auto_generated=True,analysis_id=analysis_id,commission_rate=.00005,minimum_commission=.2,
                   rebalance_reminder_once=True)
        for k,v in (('quote_max_age_seconds',120),('poll_seconds',30),('notification_cooldown_seconds',900)):cfg.setdefault(k,v)
        validate_config(cfg)
        rationale = f'{NAME}；目标{core.number(a["target_weight"]):.0%}；先卖后买，买入仅使用已确认现金；真实成交需逐笔登记'
        records.append({'config':cfg,'analysis':{'strategy_policy':VERSION,'rationale':rationale,
            'technical':rationale,'fundamental':NAME,'news':'确定性量价规则，消息不修改权重',
            'enabled':action != 'hold' and not reasons,'disabled_reasons':reasons,'allocation':deepcopy(a),
            'daily_summary':{'cutoff':inputs['cutoff']},'risks':['海外参考价格仅一个独立来源；收益回撤比未达到2'],
            'source_errors':{},'decision':selected}})
    return records
