"""Bounded 5m price/volume observation; never generates orders or trade alerts.

流程：上一交易日日线预筛出最多 8 只主板股票 -> 盘中轮询腾讯 5 分钟线 ->
逐只校验「报价时间 + 已完成 bar + 无缺口」-> 输出纯观察状态。

设计约束：
* 只把已经结束（留 20 秒发布宽限）的 5 分钟 bar 纳入判断，避免用半根 bar 做结论；
* 报价时间、bar 标签、OHLC 与成交量单位任一不合法，就把该股票标记为 stale/source_error；
* 不重试、不轮换域名；单个源异常即整体冷却，防止放大供应商压力；
* 不产生买卖指令，也不发送任何通知。
"""
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
import csv
import json
import sqlite3
import math
import os
from pathlib import Path
import statistics
import time
import urllib.request

from . import latest_universe
from .archive_bridge import daily_window
from .runtime import trading_day, previous_session, worker_lock

CN = latest_universe.CN
# 观察池上限：腾讯批量/逐只请求在 55 秒预算内能覆盖的数量。
LIMIT = 8
NOTE = ('仅监测历史日线预筛后的最多8只沪深主板股票，非全市场扫描。'
        '只观察价格与量能；不发送交易通知。'
        '当前风险状态以供应商当日报价名称核验，非官方历史时点资格库。')


def state_dir(runtime=None):
    """运行状态目录；生产默认挂在 /var/lib，测试可显式传入临时目录。"""
    return Path(runtime or os.getenv('AI_INVEST_MONITOR_FIVE_ROOT',
                '/var/lib/ai-invest-intraday/overnight-monitor'))


def write_json(path, value):
    """同目录临时文件 + os.replace，保证读者永远看不到半截 JSON。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    temp.replace(path)


def peer_retry_after(directory, peer, now):
    """Share provider backoff without importing or recursively reading the peer module."""
    env_key = {'recent-one':'AI_INVEST_COLLECT_ONE_ROOT',
               'overnight-monitor':'AI_INVEST_MONITOR_FIVE_ROOT'}[peer]
    path = Path(os.getenv(env_key, str(Path(directory).parent / peer))) / 'status.json'
    try:
        value=json.loads(path.read_text(encoding='utf-8'))
        at=datetime.fromisoformat(value['retry_after'])
        return at.isoformat() if at.tzinfo is not None and at>now else None
    except (OSError,ValueError,TypeError,KeyError):
        return None


def expected_bar(now):
    """Latest fully ended bar, with 20s publication grace and lunch gap.

    例如 10:00:25 只认 10:00 及更早的 bar；13:03 仍停在上午最后一根 11:30，
    避免把午休时间误判成「缺数据」。
    """
    cutoff = now - timedelta(seconds=20)
    marks = [f'{m//60:02d}:{m%60:02d}' for base in (570,780)
             for m in range(base+5,base+121,5)]
    return max((m for m in marks if m <= cutoff.strftime('%H:%M')), default=None)


def in_session(now):
    """连续竞价窗口；上午留到 11:31、下午留到 15:01，只用于决定要不要发请求。"""
    return trading_day(now.date()) and ('09:35:20' <= now.strftime('%H:%M:%S') <= '11:31:00'
                                       or '13:05:20' <= now.strftime('%H:%M:%S') <= '15:01:00')


def _daily_number(row, key, positive=False):
    value = Decimal(row[key])
    if not value.is_finite() or value < 0 or positive and value <= 0:
        raise ValueError('invalid numeric value')
    return value


def prepare(root=None, now=None):
    """用上一交易日及之前 20 根日线预筛观察池。

    只做「可观察性」筛选：20 根日线齐全、上一交易日正常交易、MA5>MA10>MA20；
    再按上一交易日成交额降序取前 LIMIT 只。
    """
    now = now or datetime.now(CN)
    root = latest_universe.root_path(root)
    cutoff = previous_session(now.date()).isoformat()
    result = {'day': now.date().isoformat(), 'as_of': cutoff, 'stocks': [], 'limit': LIMIT,
              'target_stocks': 0, 'qualified_stocks': 0, 'missing_daily': 0, 'note': NOTE}
    with closing(sqlite3.connect((root / 'manifest.sqlite').resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=10)) as conn:
        # 日历必须先连续覆盖到上一交易日，否则今天生成的观察池没有可靠基准。
        days = [r[0] for r in conn.execute('SELECT date FROM calendar WHERE date<=? '
                'AND is_trading_day=1 ORDER BY date DESC LIMIT 20',(cutoff,))][::-1]
        if len(days) != 20 or days[-1] != cutoff:
            raise ValueError('缺少上一交易日及前20日完整日历，暂停生成监测池')
    pool_info, current = latest_universe.load(root, now)
    result['universe'] = pool_info
    if not pool_info['available']:
        raise ValueError(pool_info['reason'])
    pool = [(r['code'],r['name']) for r in current if not r['ipo_date'] or r['ipo_date']<=cutoff]
    qualified=[]
    result['target_stocks']=len(pool)
    for code,name in pool:
        try:
            rows=daily_window(root, code, set(days))
            if len(rows)!=20:raise ValueError('missing daily')
            last=rows[cutoff]
            # tradestatus 只有 1/0 是可信值；缺失时宁可算缺数据，也不当作可交易。
            if last.get('tradestatus') not in {'0','1'}:
                raise ValueError('unknown eligibility')
            if last['tradestatus']!='1':continue
            closes=[_daily_number(rows[d],'close',True) for d in days]
            averages=[sum(closes[-n:])/n for n in (5,10,20)]
            if not averages[0]>averages[1]>averages[2]:continue
            amount=_daily_number(last,'amount')
            qualified.append({'code':code,'name':name,'previous_amount':float(amount)})
        # 单只股票缺数据/坏数据只影响它自己，不能让整个观察池失败。
        except (OSError,ValueError,TypeError,KeyError,ArithmeticError,StopIteration,csv.Error):
            result['missing_daily']+=1
    qualified.sort(key=lambda r:(-r['previous_amount'],r['code']))
    result['qualified_stocks']=len(qualified)
    result['stocks']=qualified[:LIMIT]
    return result


def _number(value, positive=False):
    """严格数值解析：拒绝 bool/NaN/Inf/负数；positive=True 时还要求 >0。"""
    if isinstance(value,bool):raise ValueError('invalid number')
    number=float(value)
    if not math.isfinite(number) or number<0 or (positive and number<=0):
        raise ValueError('invalid number')
    return number


def parse_feed(payload,code,now):
    """腾讯 m5 响应 -> 规范化的 feed。

    关键校验：
    * 代码/名称必须与请求一致（防止供应商错配标的）；
    * 报价时间不能来自未来；
    * 5 分钟标签必须落在 09:35..11:30 / 13:05..15:00 且是 5 的整数倍；
    * 时间必须严格递增，OHLC 必须满足 low<=open/close<=high；
    * 只保留已经结束超过 20 秒的 bar（发布宽限）。
    """
    if not latest_universe.SCOPE.fullmatch(code):raise ValueError('仅支持沪深主板')
    symbol=code.replace('.','')
    node=payload['data'][symbol]
    quote=node['qt'][symbol]
    if quote[2]!=code[3:] or not str(quote[1]).strip():raise ValueError('报价标的或名称不匹配')
    name=str(quote[1])
    at=datetime.strptime(quote[30],'%Y%m%d%H%M%S').replace(tzinfo=CN)
    if at>now+timedelta(seconds=5):raise ValueError('未来报价')
    bars=[]; previous=None
    for raw in node['m5']:
        stamp=datetime.strptime(raw[0],'%Y%m%d%H%M').replace(tzinfo=CN)
        label=stamp.strftime('%H:%M')
        if stamp.minute%5 or not ('09:35'<=label<='11:30' or '13:05'<=label<='15:00'):
            raise ValueError('非法5分钟结束标签')
        if previous is not None and stamp<=previous:raise ValueError('重复或乱序分钟线')
        previous=stamp
        opening,close,high,low=(_number(raw[i],True) for i in (1,2,3,4))
        volume=_number(raw[5])*100  # 腾讯主板 m5 成交量单位是「手」，统一换成股
        if not low<=min(opening,close)<=max(opening,close)<=high:raise ValueError('非法OHLC')
        # 半根/刚结束的 bar 可能还在更新，直接丢弃；不补造缺失 bar。
        if stamp>now-timedelta(seconds=20):continue
        bars.append({'day':stamp.date().isoformat(),'time':label,'open':opening,'close':close,
                     'high':high,'low':low,'volume':volume,'amount':None})
    return {'code':code,'name':name,'quote_at':at.isoformat(),
            'risk_excluded':'ST' in name.upper() or '退' in name,
            'source':'tencent','period':5,'fetched_at':now.isoformat(),'bars':bars}


def fetch(code,now):
    """单只股票的一次 HTTP 拉取；超时 6 秒、读取上限 1MB，不做重试。"""
    if not latest_universe.SCOPE.fullmatch(code):raise ValueError('仅支持沪深主板')
    symbol=code.replace('.','')
    url='https://ifzq.gtimg.cn/appstock/app/kline/mkline?param='+symbol+',m5,,100'
    req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://gu.qq.com/'})
    with urllib.request.urlopen(req,timeout=6) as response:
        raw=response.read(1000001)
    if len(raw)>1000000:raise ValueError('response too large')
    # A serial job may span tens of seconds: validate against receipt time,
    # never classify a later stock's current quote as future using job start.
    return parse_feed(json.loads(raw),code,datetime.now(CN))


def observe(feed,now):
    """把 feed 转成一行观察结果，并给出 ok/stale/excluded 状态。

    只有「当日报价新鲜 + 当日所有应完成的 5 分钟 bar 都存在且顺序一致」才返回 ok；
    任何缺口都会使该股票停止判断，而不是用旧 bar 或插值补齐。
    """
    day=now.date().isoformat()
    base={k:feed[k] for k in ('code','name','source','quote_at')}
    if feed['risk_excluded']:return {**base,'status':'excluded','note':'当日报价名称含ST或退市标识'}
    bars=[b for b in feed['bars'] if b['day']==day]
    expected=expected_bar(now)
    at=datetime.fromisoformat(feed['quote_at'])
    if (not bars or bars[-1]['time']!=expected or at.date()!=now.date()
            or now-at>timedelta(seconds=180)):
        return {**base,'status':'stale','note':'当日完成的5分钟线或报价未及时更新，停止判断',
                'latest_bar':bars[-1]['time'] if bars else None}
    # 从 09:35 到当前应完成 bar 的全部标签；任何缺口都视为 stale。
    expected_marks = [f'{m//60:02d}:{m%60:02d}' for base in (570,780)
                      for m in range(base+5,base+121,5) if f'{m//60:02d}:{m%60:02d}'<=expected]
    if [b['time'] for b in bars] != expected_marks:
        return {**base,'status':'stale','latest_bar':bars[-1]['time'],
                'note':'当日已完成5分钟线存在缺口，停止判断'}
    last=bars[-1]
    result={**base,'status':'ok','latest_bar':last['time'],'price':last['close'],
            'bar_change_pct':round((last['close']/last['open']-1)*100,2),
            'volume':last['volume'],'note':'5分钟价格/量能观察，无买卖指令'}
    if len(bars)>=5:
        tail=bars[-5:]
        # Require adjacent bar labels within one session, never bridge lunch/missing bars.
        moments=[datetime.fromisoformat(day+'T'+b['time']) for b in tail]
        if all(b-a==timedelta(minutes=5) for a,b in zip(moments,moments[1:])):
            ma=sum(b['close'] for b in tail)/5
            typical=statistics.median(b['volume'] for b in tail[:-1])
            result.update(ma5=round(ma,3),above_ma5=last['close']>ma,
                          volume_ratio=round(last['volume']/typical,2) if typical else None)
    return result


def tick(root=None,runtime=None,now=None,fetcher=fetch,pause=time.sleep):
    """一次轮询：读缓存 -> 检查交易时段/冷却 -> 预筛 -> 逐只抓取 -> 落盘状态。

    `fetcher`/`pause` 仅用于测试注入；生产路径下 fetcher 必须是本模块的 fetch，
    因为下方用 `fetcher is fetch` 判断「时间为真实收包时间还是测试时间」。
    """
    now=now or datetime.now(CN); directory=state_dir(runtime)
    directory.mkdir(parents=True, exist_ok=True)
    state={'at':now.isoformat(),'day':now.date().isoformat(),'period':5,'status':'market_closed',
           'rows':[],'note':NOTE,'automatic_notifications':False}
    with worker_lock(directory/'worker') as locked:
        if not locked:return {'status':'worker_busy'}
        try:
            # 复用上一次的冷却时间；同源任务（recent-one）的冷却也会同步过来。
            old=read_status(directory,now)
            peer_retry=peer_retry_after(directory,'recent-one',now)
            if peer_retry and (not old.get('retry_after') or peer_retry>old['retry_after']):
                old={**old,'retry_after':peer_retry}
            if not in_session(now):
                if old.get('retry_after'):state['retry_after']=old['retry_after']
                write_json(directory/'status.json',state);return state
            if old.get('retry_after') and datetime.fromisoformat(old['retry_after'])>now:
                state.update(status='cooldown',retry_after=old['retry_after'],reason='同源采集任务冷却中')
                write_json(directory/'status.json',state);return state
            pool=prepare(root,now);state['pool']=pool
            state['status']='data_unavailable' if not pool['stocks'] else 'ok'
            # 整轮最多 55 秒，避免 systemd 定时器重叠；超预算标记 partial。
            started=time.monotonic()
            for stock in pool['stocks']:
                if time.monotonic()-started>55:
                    state.update(status='partial',reason='本轮请求预算已用完');break
                try:
                    feed=fetcher(stock['code'],now)
                    # 生产环境用真实收包时间判断新鲜度；测试注入时沿用固定 now。
                    checked_at=datetime.now(CN) if fetcher is fetch else now
                    row=observe(feed,checked_at);state['rows'].append(row)
                    today=[b for b in feed['bars'] if b['day']==state['day']]
                    if today:write_json(directory/'bars'/state['day']/(stock['code']+'.json'),
                                        {'source':feed['source'],'period':5,'quote_at':feed['quote_at'],
                                         'fetched_at':feed['fetched_at'],'observation_status':row['status'],'bars':today})
                    if row['status']!='ok':state['status']='partial'
                except Exception as exc:
                    # 单只异常 = 源整体异常：本轮立刻停止并冷却 30 分钟，绝不逐只重试。
                    state['rows'].append({'code':stock['code'],'name':stock['name'],
                        'status':'source_error','note':type(exc).__name__})
                    state.update(status='source_error',reason='行情源异常，整体冷却30分钟后再试',
                                 retry_after=(now+timedelta(minutes=30)).isoformat())
                    break  # no provider/domain rotation or burst retries
                pause(1)
            if not pool['stocks']:state['reason']='历史日线不足或没有满足预筛的股票'
        except (ValueError,OSError,KeyError,sqlite3.Error) as exc:
            state.update(status='data_unavailable',reason=str(exc))
        write_json(directory/'status.json',state)
    return state


def read_status(runtime=None,now=None):
    """读取展示用状态，并重新判断「休市 / 冷却 / 过期」。

    缓存只代表上一次轮询结果；超过 7 分钟、跨日或时间在未来的缓存都不能继续展示判断。
    """
    now=now or datetime.now(CN)
    try:
        result=json.loads((state_dir(runtime)/'status.json').read_text(encoding='utf-8'))
        if not isinstance(result,dict):raise ValueError('invalid cached status')
        stamp=datetime.fromisoformat(result['at'])
        if stamp.tzinfo is None:raise ValueError('missing cache timezone')
    except (OSError,ValueError,KeyError,TypeError):
        return {'status':'not_started','period':5,'rows':[],'note':NOTE}
    try:
        running=in_session(now)
    except ValueError:
        return {**result,'status':'calendar_unavailable','rows':[]}
    if not running:return {**result,'status':'market_closed','market_note':'当前休市；下列如有记录为历史快照'}
    retry=result.get('retry_after')
    if retry and stamp<=now+timedelta(seconds=5):
        try:
            retry_at=datetime.fromisoformat(retry)
            if retry_at.tzinfo is not None and retry_at>now:
                return {**result,'status':'cooldown','rows':[], 'reason':'行情源冷却中，暂停请求直至 '+retry_at.strftime('%H:%M:%S')}
        except (TypeError,ValueError):
            pass
    if stamp.date()!=now.date() or stamp>now+timedelta(seconds=5) or now-stamp>timedelta(minutes=7):
        return {**result,'status':'stale','rows':[], 'reason':'监测快照超过7分钟未更新，停止展示有效判断'}
    return result
