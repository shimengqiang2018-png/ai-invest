"""Independent public snapshot sources with an explicit freshness/consensus gate.

三个独立源（腾讯 / 东财 / 新浪）并行拉取同一观察池，只有同时满足以下条件，
该股票才被标记为 usable_for_features=True：
* 至少 2 个源；
* 每源报价都在 10 秒内且为当天；
* 各源报价时间跨度 <= 5 秒；
* 各源价格分歧 <= 0.30%；
* 名称一致且不含 ST/退市标识。

五秒轮询是目标值，不是供应商延迟保证。本模块不生成模型、订单、合成分钟线
或交易提醒，只输出可审计的观察状态。
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta
import json
import os
import multiprocessing
import unicodedata
from pathlib import Path
import re
import signal
import threading
import time
import urllib.request
from urllib.parse import urlencode

from . import monitor_five as monitor
from .latest_universe import SCOPE
from .runtime import trading_day,worker_lock

CN=monitor.CN
# 三个源的失败是独立的：一个源超时不会阻断另外两个源。
SOURCES=('tencent','eastmoney','sina')
POLL_SECONDS={'tencent':5,'eastmoney':5,'sina':5}
MAX_AGE=10      # 报价相对当前时间的最大允许年龄（秒）
MAX_SPAN=5      # 多源报价时间戳之间的最大跨度（秒）
MAX_SPREAD=.003 # 多源价格最大相对分歧（0.30%）
NOTE=('目标5秒轮询实时快照，非秒级行情保证；只有至少2个独立源的当日报价均在10秒内、'
      '时点差不超过5秒且价格分歧不超过0.30%才开放特征输入。'
      '源时间戳不是交易所逐笔时间，盘中延迟尚未完成验收；此处不生成预测或交易通知。')


def state_dir(runtime=None):
    """状态目录；生产默认 /var/lib，测试可注入临时目录。"""
    return Path(runtime or os.getenv('AI_INVEST_LIVE_QUOTES_ROOT',
                '/var/lib/ai-invest-intraday/live-quotes'))


def market_active(now):
    """连续竞价（含收盘后 10 秒缓冲）；周末/节假日由 trading_day 判定。"""
    return trading_day(now.date()) and ('09:30:00'<=now.strftime('%H:%M:%S')<='11:30:10'
                                       or '13:00:00'<=now.strftime('%H:%M:%S')<='15:00:10')


def _codes(codes):
    """校验观察池：1..8 只、不重复、全部为主板代码；返回 symbol->code 映射。"""
    if not 1<=len(codes)<=8 or len(set(codes))!=len(codes):raise ValueError('实时观察池须为1至8只不同主板股票')
    if not all(SCOPE.fullmatch(c) for c in codes):raise ValueError('仅支持沪深主板')
    return {c.replace('.',''):c for c in codes}


def quote(code,name,price,at,received,source):
    """规范化单条快照，并拒绝缺名称、非正价格、无时区或来自未来的时间。"""
    name=str(name).strip()
    if name in {'','-','未知','None','null'}:raise ValueError('缺少可核验的证券名称')
    value=monitor._number(price,True)
    if at.tzinfo is None or received.tzinfo is None or at>received+timedelta(seconds=1):
        raise ValueError('报价时间无效或来自未来')
    return {'code':code,'name':name,'price':value,'quote_at':at.isoformat(),
            'received_at':received.isoformat(),'source':source,'timestamp_kind':'vendor_quote',
            'risk_excluded':'ST' in name.upper() or '退' in name}


def parse_tencent(text,codes,received):
    """解析腾讯 v_xxx="..." 批量报价；跳过字段不足的条目，但不允许池外/重复代码。"""
    wanted=_codes(codes);result={}
    for symbol,body in re.findall(r'v_((?:sh|sz)\d{6})="([^"]*)"',text):
        if symbol not in wanted:raise ValueError('腾讯返回池外标的')
        q=body.split('~');code=wanted[symbol]
        if symbol in result:raise ValueError('腾讯重复标的')
        if len(q)<31:continue
        if q[2]!=code[3:]:raise ValueError('腾讯代码不匹配')
        try:
            at=datetime.strptime(q[30],'%Y%m%d%H%M%S').replace(tzinfo=CN)
            result[symbol]=quote(code,q[1],q[3],at,received,'tencent')
        except (ValueError,TypeError):continue
    if not result:raise ValueError('腾讯批量报价无有效标的')
    return list(result.values())


def parse_sina(text,codes,received):
    """解析新浪 hq_str_xxx="..." 批量报价；字段位置与腾讯不同，不能复用同一套索引。"""
    wanted=_codes(codes);result={}
    for symbol,body in re.findall(r'hq_str_((?:sh|sz)\d{6})="([^"]*)"',text):
        if symbol not in wanted:raise ValueError('新浪返回池外标的')
        q=body.split(',')
        if symbol in result:raise ValueError('新浪重复标的')
        if len(q)<32:continue
        try:
            at=datetime.strptime(q[30]+' '+q[31],'%Y-%m-%d %H:%M:%S').replace(tzinfo=CN)
            result[symbol]=quote(wanted[symbol],q[0],q[3],at,received,'sina')
        except (ValueError,TypeError):continue
    if not result:raise ValueError('新浪批量报价无有效标的')
    return list(result.values())


def parse_eastmoney(payload,codes,received):
    """解析东财 ulist 批量报价；f124 是供应商时间戳，绝不拿收包时间代替。"""
    wanted=_codes(codes);result={}
    if payload.get('rc')!=0:raise ValueError('东财请求未成功')
    for row in payload['data']['diff']:
        if row['f13'] not in (0,1):raise ValueError('东财市场无效')
        symbol=('sh' if row['f13']==1 else 'sz')+row['f12']
        if symbol not in wanted or symbol in result:raise ValueError('东财代码不匹配或重复')
        # f124 is the vendor timestamp; never substitute request receipt time.
        try:
            epoch=monitor._number(row['f124'],True)
            if not epoch.is_integer():raise ValueError('东财时间戳无效')
            at=datetime.fromtimestamp(epoch,CN)
            result[symbol]=quote(wanted[symbol],row['f14'],row['f2'],at,received,'eastmoney')
        except (ValueError,TypeError,KeyError,OverflowError,OSError):continue
    if not result:raise ValueError('东财批量报价无有效标的')
    return list(result.values())


def _fetch_quotes_http(source,codes):
    """同步 HTTP 拉取 + 解码 + 解析；返回 (quotes, elapsed_ms)。"""
    wanted=_codes(codes);symbols=','.join(wanted)
    if source=='tencent':url='https://qt.gtimg.cn/q='+symbols
    elif source=='sina':url='https://hq.sinajs.cn/list='+symbols
    elif source=='eastmoney':
        secids=','.join(('1.' if c.startswith('sh.') else '0.')+c[3:] for c in codes)
        url='https://push2.eastmoney.com/api/qt/ulist.np/get?'+urlencode({
            'fltt':2,'secids':secids,'fields':'f2,f12,f13,f14,f124'})
    else:raise ValueError('未知快照源')
    started=time.monotonic()
    req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0',
        'Referer':'https://finance.sina.com.cn/' if source=='sina' else 'https://quote.eastmoney.com/'})
    with urllib.request.urlopen(req,timeout=2) as response:raw=response.read(1000001)
    if len(raw)>1000000:raise ValueError('response too large')
    received=datetime.now(CN)
    text=raw.decode('gb18030' if source in ('tencent','sina') else 'utf-8')
    rows=(parse_tencent(text,codes,received) if source=='tencent' else
          parse_sina(text,codes,received) if source=='sina' else
          parse_eastmoney(json.loads(text),codes,received))
    return rows,round((time.monotonic()-started)*1000,1)


def _quote_process(source,codes,connection):
    """子进程入口：把结果或异常类型名通过 Pipe 回传，父进程负责超时和清理。"""
    try:connection.send((True,_fetch_quotes_http(source,codes)))
    except Exception as exc:connection.send((False,type(exc).__name__))
    finally:connection.close()


def bounded_request(worker,source,codes,timeout=3):
    """Kill a stuck DNS/read in its own process; socket inactivity timeout is insufficient."""
    context=multiprocessing.get_context('spawn')
    reader,writer=context.Pipe(duplex=False)
    process=context.Process(target=worker,args=(source,codes,writer),daemon=True)
    try:
        process.start();writer.close();process.join(timeout)
        if process.is_alive():raise TimeoutError('报价请求超过总时限')
        if not reader.poll():raise OSError('报价请求子进程未返回')
        ok,value=reader.recv()
        if not ok:raise OSError('报价源失败: '+value)
        return value
    finally:
        if process.is_alive():
            process.terminate();process.join(.2)
            if process.is_alive():process.kill();process.join(.2)
        reader.close();writer.close()
        if process.pid is not None and not process.is_alive():process.close()


def fetch_quotes(source,codes):
    """带总时限的单源批量拉取；每次调用独立子进程，避免卡死的 socket 拖住轮询。"""
    _codes(codes)
    return bounded_request(_quote_process,source,codes)


def consensus(code,quotes,now,active=True):
    """对单只股票做多源共识判定。

    返回 status 只会是：market_closed / stale / single_source / excluded /
    identity_conflict / unsynchronized / price_conflict / ready。
    只有 ready 才允许下游把价格当特征输入；这里不合成「共识价」。
    """
    base={'code':code,'usable_for_features':False,'fresh_sources':[], 'status':'market_closed' if not active else 'stale'}
    if not active:return base
    fresh=[];seen=set()
    for row in quotes:
        try:
            if row['code']!=code or row['source'] not in SOURCES or row['source'] in seen:continue
            at=datetime.fromisoformat(row['quote_at']);received=datetime.fromisoformat(row['received_at'])
            if at.tzinfo is None or received.tzinfo is None:continue
            if not (-1<=(now-at).total_seconds()<=MAX_AGE and 0<=(now-received).total_seconds()<=MAX_AGE
                    and at.date()==now.date()):continue
            monitor._number(row['price'],True)
            seen.add(row['source']);fresh.append(row)
        except (ValueError,KeyError,TypeError):continue
    base['fresh_sources']=[r['source'] for r in fresh]
    if any(r['risk_excluded'] for r in fresh):return {**base,'status':'excluded'}
    if len(fresh)<2:return {**base,'status':'single_source' if fresh else 'stale'}
    if len({''.join(unicodedata.normalize('NFKC',r['name']).split()) for r in fresh})!=1:return {**base,'status':'identity_conflict'}
    stamps=[datetime.fromisoformat(r['quote_at']) for r in fresh]
    span=(max(stamps)-min(stamps)).total_seconds()
    prices=[r['price'] for r in fresh];spread=(max(prices)-min(prices))/min(prices)
    data={**base,'name':fresh[0]['name'],'source_span_seconds':span,'spread_pct':round(spread*100,4),
          'max_age_seconds':round(max((now-s).total_seconds() for s in stamps),2),
          'source_quotes':[{k:r[k] for k in ('source','price','quote_at','received_at')} for r in fresh]}
    if span>MAX_SPAN:return {**data,'status':'unsynchronized'}
    if spread>MAX_SPREAD:return {**data,'status':'price_conflict'}
    # Expose source prices as observations; do not manufacture a tradable consensus price.
    return {**data,'status':'ready','usable_for_features':True}


def cycle(codes,now,previous=None,fetcher=fetch_quotes,probe=False,clock=None):
    """一轮三源并发抓取 + 冷却调度 + 共识计算。

    `previous` 里的 providers 会跨轮保留：成功源记录 next_poll_at，
    失败源按 30s 起指数退避（上限 1800s），因此不同源可以各自恢复。
    """
    _codes(codes);previous=previous or {};health={};jobs={}
    active=market_active(now)
    state={'at':now.isoformat(),'codes':codes,'providers':health,'rows':[],
           'status':'running' if active else 'market_closed','poll_target_seconds':5,
           'latency_acceptance':'unverified_intraday','automatic_notifications':False,'note':NOTE}
    if not active and not probe:
        state['providers']=previous.get('providers',{});return state
    with ThreadPoolExecutor(max_workers=3) as pool:
        for source in SOURCES:
            prior=previous.get('providers',{}).get(source,{})
            health[source]=dict(prior)
            next_at=prior.get('next_poll_at')
            if next_at and datetime.fromisoformat(next_at)>now:continue
            jobs[source]=pool.submit(fetcher,source,codes)
        for source,future in jobs.items():
            prior=health[source]
            try:
                quotes,elapsed=future.result()
                if (not quotes or len({q['code'] for q in quotes})!=len(quotes)
                        or not {q['code'] for q in quotes}<=set(codes)
                        or any(q['source']!=source for q in quotes)):
                    raise ValueError('快照响应与观察池不一致')
                health[source]={'status':'ok' if len(quotes)==len(codes) else 'partial',
                    'missing_codes':sorted(set(codes)-{q['code'] for q in quotes}),
                    'failures':0,'quotes':quotes,'response_ms':elapsed,
                    'last_success_at':now.isoformat(),
                    'next_poll_at':(now+timedelta(seconds=POLL_SECONDS[source])).isoformat()}
            except Exception as exc:
                # 单源失败只冷却自己；prior 中的旧 quotes 保留，但会被 MAX_AGE 过滤掉。
                failures=prior.get('failures',0)+1
                delay=min(1800,30*2**min(failures-1,6))
                health[source]={**prior,'status':'cooldown','failures':failures,'last_error':type(exc).__name__,
                     'next_poll_at':(now+timedelta(seconds=delay)).isoformat(),'backoff_seconds':delay}
    # Production receipt times can be later than cycle start due to I/O.
    checked=clock() if clock is not None else datetime.now(CN)
    active=market_active(checked)
    state['at']=checked.isoformat()
    all_quotes=[q for h in health.values() for q in h.get('quotes',[])]
    state['rows']=[consensus(c,all_quotes,checked,active) for c in codes]
    state['usable_stocks']=sum(r['usable_for_features'] for r in state['rows'])
    state['status']=('market_closed' if not active else 'running' if state['usable_stocks']==len(codes)
                     else 'degraded' if state['usable_stocks'] else 'no_valid_quotes')
    return state


def read_status(runtime=None,now=None):
    """读取上次落盘状态，并按当前时间重新计算新鲜度与共识。

    缓存超过 10 秒时不再展示为可用行情；休市时保留最后一次快照但标记 market_closed。
    """
    now=now or datetime.now(CN)
    try:
        state=json.loads((state_dir(runtime)/'status.json').read_text(encoding='utf-8'))
        at=datetime.fromisoformat(state['at'])
        if at.tzinfo is None or at>now+timedelta(seconds=1):raise ValueError('缓存时间无效')
        active=market_active(now)
        if active and state.get('status') not in {'running','degraded','no_valid_quotes','market_closed'}:
            return {**state,'rows':[],'usable_stocks':0}
        quotes=[q for h in state['providers'].values() for q in h.get('quotes',[])]
        rows=[consensus(c,quotes,now,active) for c in state['codes']]
        if active and now-at>timedelta(seconds=10):
            rows=[{'code':c,'status':'stale_cache','usable_for_features':False,'fresh_sources':[]} for c in state['codes']]
        usable=sum(r['usable_for_features'] for r in rows)
        status=('market_closed' if not active else 'stale' if now-at>timedelta(seconds=10) else
                'running' if rows and usable==len(rows) else 'degraded' if usable else 'no_valid_quotes')
        return {**state,'rows':rows,'status':status,'usable_stocks':usable}
    except (OSError,ValueError,TypeError,KeyError):
        return {'status':'not_started','rows':[],'providers':{},'note':NOTE,'usable_stocks':0}


def append_observations(directory,state,last_seen):
    """按「源+代码+报价时间+价格」去重追加当日 NDJSON，单文件上限 100MB。"""
    if state['status']=='market_closed':return
    path=directory/'snapshots'/(state['at'][:10]+'.ndjson');path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists() and path.stat().st_size>=100*1024*1024:
        state['archive_note']='当日快照日志达到100MB，暂停追加，状态监测继续';return
    with path.open('a',encoding='utf-8') as handle:
        for health in state['providers'].values():
            for row in health.get('quotes',[]):
                key=(row['source'],row['code']);signature=(row['quote_at'],row['price'])
                if last_seen.get(key)==signature:continue
                handle.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n');last_seen[key]=signature


def run(root=None,runtime=None,once=False,stop=None):
    """常驻轮询循环：每轮目标 5 秒；once=True 时只跑一轮，供 systemd oneshot 使用。"""
    directory=state_dir(runtime);directory.mkdir(parents=True,exist_ok=True)
    stop=stop or threading.Event();pool=None;last_seen={}
    try:
        previous=json.loads((directory/'status.json').read_text(encoding='utf-8'))
        if not isinstance(previous,dict) or not isinstance(previous.get('providers'),dict):previous={}
    except (OSError,ValueError,TypeError):
        previous={}
    with worker_lock(directory/'worker') as acquired:
        if not acquired:return {'status':'worker_busy'}
        while not stop.is_set():
            started=time.monotonic();now=datetime.now(CN);active=False
            try:
                active=market_active(now)
                if not active:
                    state={'at':now.isoformat(),'codes':[],'providers':previous.get('providers',{}),
                           'rows':[],'status':'market_closed','usable_stocks':0,'note':NOTE,
                           'automatic_notifications':False,'latency_acceptance':'unverified_intraday','poll_target_seconds':5}
                else:
                    if not pool or pool['day']!=now.date().isoformat():pool=monitor.prepare(root,now)
                    if not pool['stocks']:raise ValueError('历史日线不足，无法生成实时观察池')
                    state=cycle([s['code'] for s in pool['stocks']],now,previous)
                    state['pool']=pool
                    previous=state  # retain provider backoff even if archive I/O fails
                    try:append_observations(directory,state,last_seen)
                    except (OSError,ValueError,TypeError):state['archive_note']='快照日志写入失败，行情状态仍继续校验'
                monitor.write_json(directory/'status.json',state);previous=state
            except Exception as exc:
                state={'at':now.isoformat(),'status':'data_unavailable','reason':type(exc).__name__,
                       'rows':[],'codes':[],'providers':{},'usable_stocks':0,'note':NOTE}
                monitor.write_json(directory/'status.json',state)
            if once:return state
            delay=max(.2,5-(time.monotonic()-started))
            stop.wait(delay)
    return {'status':'stopped'}


def install_signals(stop):
    """把 SIGTERM/SIGINT 转成 stop 事件，让循环在下一轮安全退出。"""
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,lambda *_:stop.set())
