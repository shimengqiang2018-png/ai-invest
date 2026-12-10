"""Incremental recent 1m archive for a bounded observation pool, never trade signals.

用途：为「近期 1 分钟」页面持续积累最多 8 只观察池股票的真实分钟线。

重要边界：
* 只归档已完成且带 20 秒宽限的分钟 bar；缺分钟不补造、不插值；
* 腾讯 m1 没有成交额，amount 保持 None；备用源有成交额才写入；
* 不同来源分目录归档（providers/<source>），绝不把两个源拼进同一天；
* 归档只用于历史观察，不作为原尾盘策略的完整分钟数据或交易信号。
"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import time
import urllib.request

from . import monitor_five as monitor
from .runtime import worker_lock, trading_day

CN = monitor.CN
NOTE = ('近期1分钟采集只覆盖最多8只观察池股票；不覆盖2018至今全市场。'
        '按独立来源分别归档；腾讯无分钟成交额，备用源只保留真实成交额。'
        '09:30为集合竞价记录，缺分钟不补造；不作为原策略完整分钟数据。')


def state_dir(runtime=None):
    """采集状态/归档根目录；生产默认 /var/lib，测试可注入临时目录。"""
    return Path(runtime or os.getenv('AI_INVEST_COLLECT_ONE_ROOT',
                '/var/lib/ai-invest-intraday/recent-one'))


def marks():
    """连续竞价应有的 1 分钟结束标签：09:31..11:30 + 13:01..15:00。"""
    return [f'{m//60:02d}:{m%60:02d}' for base in (570,780) for m in range(base+1,base+121)]


def validate_bar(row,source="tencent"):
    """校验单根分钟 bar 的时间标签、kind、OHLC 与成交量单位。

    腾讯源不允许出现 amount（该接口不提供）；其他源若给了 amount 必须是非负数。
    """
    label=row['time']
    if label!='09:30' and label not in marks():raise ValueError('非法1分钟结束标签')
    kind='opening_auction' if label=='09:30' else 'continuous'
    if row.get('kind')!=kind:raise ValueError('分钟类型不匹配')
    opening,close,high,low=(monitor._number(row[k],True) for k in ('open','close','high','low'))
    monitor._number(row['volume'])
    if row.get('amount') is not None:
        if source=='tencent':raise ValueError('腾讯分钟成交额必须为空')
        monitor._number(row['amount'])
    if not low<=min(opening,close)<=max(opening,close)<=high:raise ValueError('非法OHLC')
    return row


def parse_feed(payload,code,now):
    """腾讯 m1 响应 -> feed；只保留已完成 bar，并按时间严格递增校验。"""
    if not monitor.history.SCOPE.fullmatch(code):raise ValueError('仅支持沪深主板')
    symbol=code.replace('.','');node=payload['data'][symbol];q=node['qt'][symbol]
    name=str(q[1]).strip()
    if q[2]!=code[3:] or name in {'','-','未知'}:raise ValueError('报价标的不匹配')
    quoted=datetime.strptime(q[30],'%Y%m%d%H%M%S').replace(tzinfo=CN)
    if quoted>now+timedelta(seconds=5):raise ValueError('未来报价')
    bars=[];previous=None
    for raw in node['m1']:
        at=datetime.strptime(raw[0],'%Y%m%d%H%M').replace(tzinfo=CN)
        if previous is not None and at<=previous:raise ValueError('重复或乱序分钟线')
        previous=at
        row={'day':at.date().isoformat(),'time':at.strftime('%H:%M'),
             **{k:monitor._number(raw[i],True) for k,i in [('open',1),('close',2),('high',3),('low',4)]},
             'volume':monitor._number(raw[5])*100,'amount':None,
             'kind':'opening_auction' if at.strftime('%H:%M')=='09:30' else 'continuous'}
        validate_bar(row)
        # 20 秒发布宽限：最后一根可能仍在更新，不进入归档。
        if at<=now-timedelta(seconds=20):bars.append(row)
    if not bars:raise ValueError('无已完成的近期1分钟线')
    return {'code':code,'name':name,'quote_at':quoted.isoformat(),'source':'tencent',
            'fetched_at':now.isoformat(),'period':1,'adjustment':'raw',
            'risk_excluded':'ST' in name.upper() or '退' in name,'bars':bars}


def fetch(code,now):
    """腾讯单只股票的一次请求；超时 6 秒、上限 1MB、不重试。"""
    if not monitor.history.SCOPE.fullmatch(code):raise ValueError('仅支持沪深主板')
    url='https://ifzq.gtimg.cn/appstock/app/kline/mkline?param='+code.replace('.','')+',m1,,320'
    req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://gu.qq.com/'})
    with urllib.request.urlopen(req,timeout=6) as response:raw=response.read(1000001)
    if len(raw)>1000000:raise ValueError('response too large')
    return parse_feed(json.loads(raw),code,datetime.now(CN))


def load_json(path,default):
    """读取 JSON；文件不存在返回默认值，内容损坏则抛 ValueError 由上层 fail closed。"""
    try:return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:return default


def archive_index(directory):
    """读取 index.json；索引损坏时从 bars/*/*.json 重建。

    索引只是派生元数据，可以重建；但归档 bar 本身仍逐根严格校验，
    遇到错日、重复、乱序、非法来源等情况直接失败，绝不「修正」数据。
    """
    path=Path(directory)/'index.json'
    try:
        index=load_json(path,None)
        if not isinstance(index,dict) or not isinstance(index.get('partitions'),dict):
            raise ValueError('bad archive index')
        for key,value in index['partitions'].items():
            if (not isinstance(value,dict) or key!=value['day']+'/'+value['code']
                    or not isinstance(value['rows'],int) or value['rows']<1):
                raise ValueError('bad partition index')
        return index
    except (ValueError,TypeError,KeyError):
        # Only derived metadata is rebuilt. Invalid bar files still fail closed.
        partitions={}
        for part in sorted((Path(directory)/'bars').glob('*/*.json')):
            value=load_json(part,None)
            day=part.parent.name;code=part.stem
            if (value['day']!=day or value['code']!=code or value['period']!=1
                    or value['source'] not in {'tencent','eastmoney','sina'} or not monitor.history.SCOPE.fullmatch(code)):
                raise ValueError('无法从无效归档重建索引')
            datetime.strptime(day,'%Y-%m-%d')
            values=value['bars'];seen=[]
            for row in values:
                validate_bar(row,value['source'])
                if row['day']!=day:raise ValueError('索引重建遇到错日数据')
                seen.append(row['time'])
            if not seen or seen!=sorted(set(seen)):raise ValueError('归档为空或重复乱序')
            expected=[t for t in marks() if t<=seen[-1]]
            partitions[day+'/'+code]={'day':day,'code':code,'rows':len(values),
                'first':seen[0],'last':seen[-1],'missing':len(set(expected)-set(seen))}
        if path.exists():path.with_name('index.invalid-'+str(time.time_ns())+'.json').write_bytes(path.read_bytes())
        return {'partitions':partitions}


def merge_feed(directory,feed):
    """把一次 feed 合并进当天归档，保留滚动窗口之外的历史行。

    调用方必须持有 worker lock。合并规则：
    * 已有归档的身份（code/day/source/period/adjustment）必须完全一致；
    * 同一分钟以本次 feed 为准，并记录 revised_rows 供审计；
    * missing 只统计到本次最后观察到的分钟，不把「尚未发生」的分钟算成缺失。
    """
    code=feed['code']
    if (not monitor.history.SCOPE.fullmatch(code) or feed['period']!=1
            or feed.get('source') not in {'tencent','eastmoney','sina'} or feed.get('adjustment')!='raw'):
        raise ValueError('非法归档标的/周期/来源/复权口径')
    directory=Path(directory)
    source=feed['source']
    if source!='tencent':directory=directory/'providers'/source
    index=archive_index(directory)
    partitions=index['partitions']
    grouped={}
    for row in feed['bars']:
        datetime.strptime(row['day'],'%Y-%m-%d')
        grouped.setdefault(row['day'],[]).append(validate_bar(row,source))
    revised=0
    for day,incoming in sorted(grouped.items()):
        path=directory/'bars'/day/(code+'.json')
        old=load_json(path,None)
        if old and (old['code']!=code or old['day']!=day or old['period']!=1 or old['source']!=source):
            raise ValueError('已有归档身份不匹配')
        by_time={}
        for row in (old or {}).get('bars',[]):
            if row['day']!=day or row['time'] in by_time:raise ValueError('已有归档含错日或重复分钟')
            by_time[row['time']]=validate_bar(row,source)
        changed=0
        for row in incoming:
            if row['day']!=day:raise ValueError('错日分钟')
            if row['time'] in by_time and row!=by_time[row['time']]:changed+=1
            by_time[row['time']]=row
        values=[by_time[t] for t in sorted(by_time)]
        present={r['time'] for r in values if r['kind']=='continuous'}
        # Count only up to the last observed minute; a partial window remains explicit.
        expected=[t for t in marks() if t<=values[-1]['time']]
        missing=[t for t in expected if t not in present]
        value={'code':code,'day':day,'period':1,'source':source,'adjustment':'raw',
               'volume_unit':'share','amount_unit':'CNY','amount_available':any(r['amount'] is not None for r in values),
               'quote_at':feed['quote_at'],'fetched_at':feed['fetched_at'],
               'historical_tradability_verified':False,'complete_for_original_strategy':False,
               'eligibility_verified':feed.get('eligibility_verified',True),
               'eligibility_source':feed.get('eligibility_source','provider_name'),'quote_time_kind':feed.get('quote_time_kind','provider_quote'),
               'revised_rows':(old or {}).get('revised_rows',0)+changed,
               'bars':values,'missing_continuous_until_last':missing}
        monitor.write_json(path,value)
        partitions[day+'/'+code]={'day':day,'code':code,'rows':len(values),
              'first':values[0]['time'],'last':values[-1]['time'],'missing':len(missing)}
        revised+=changed
    monitor.write_json(directory/'index.json',index)
    dates=[p['day'] for p in partitions.values()]
    return {'first_day':min(dates) if dates else None,'latest_day':max(dates) if dates else None,
            'stocks':len({p['code'] for p in partitions.values()}),
            'partitions':len(partitions),'rows':sum(p['rows'] for p in partitions.values()),
            'revised_this_feed':revised}


def fetch_with_fallback(directory,code,now,health,source_fetcher=None, *, prefer_amount=False):
    """默认按 tencent -> eastmoney -> sina，prefer_amount 时优先有成交额的源。

    每个源失败后写入 30 分钟冷却并立即切下一个源；全部失败才抛 OSError。
    备用源若无法自证名称/ST 状态，会尝试读取 live-quotes 的双源快照补核验。
    """
    from . import minute_sources,live_quotes
    source_fetcher=source_fetcher or minute_sources.fetch_source
    order = ('eastmoney', 'sina', 'tencent') if prefer_amount else minute_sources.available_sources()
    for source in order:
        info=health.get(source,{})
        if info.get('retry_after') and datetime.fromisoformat(info['retry_after'])>now:continue
        try:
            feed=source_fetcher(source,code)
            if (feed.get('source')!=source or feed.get('code')!=code
                    or feed.get('period')!=1 or feed.get('adjustment')!='raw'):
                raise ValueError('分钟源返回身份不匹配')
            if prefer_amount and source!='tencent' and any(b.get('amount') is None for b in feed['bars']):
                raise ValueError('分钟源缺少成交额')
        except Exception as exc:
            health[source]={'status':'cooldown','last_error':type(exc).__name__,
                            'retry_after':(now+timedelta(minutes=30)).isoformat()}
            monitor.write_json(Path(directory)/'sources.json',health)
            continue
        health[source]={'status':'ok','last_success_at':now.isoformat()}
        monitor.write_json(Path(directory)/'sources.json',health)
        if not feed.get('eligibility_verified'):
            checked=datetime.now(CN) if source_fetcher is minute_sources.fetch_source else now
            live=live_quotes.read_status(Path(os.getenv('AI_INVEST_LIVE_QUOTES_ROOT',
                str(Path(directory).parent/'live-quotes'))),checked)
            row=next((r for r in live.get('rows',[]) if r['code']==code and r['usable_for_features']),None)
            if row:
                feed={**feed,'name':row['name'],'eligibility_verified':True,'risk_excluded':False,
                      'eligibility_source':'dual_live_snapshot'}
        if prefer_amount and not feed.get('eligibility_verified'):
            health[source]={'status':'identity_unverified','retry_after':(now+timedelta(minutes=30)).isoformat()}
            monitor.write_json(Path(directory)/'sources.json',health)
            continue
        return feed
    raise OSError('全部独立分钟源暂不可用或冷却中')


def in_window(now):
    """采集窗口比连续竞价略宽，覆盖 09:31 开盘与 15:00 收盘后的最后一根 bar。"""
    return trading_day(now.date()) and ('09:31'<=now.strftime('%H:%M')<='11:35'
                                       or '13:01'<=now.strftime('%H:%M')<='15:10')


def tick(root=None,runtime=None,now=None,seed_recent=False,fetcher=fetch,pause=time.sleep, *, prefer_amount=False):
    """一次增量采集：预筛 -> 逐只取数（带降级）-> 合并归档 -> 写状态。

    `seed_recent=True` 允许休市时初始化近期历史，但状态里仍标记为历史快照而非实时行情。
    """
    now=now or datetime.now(CN);directory=state_dir(runtime);directory.mkdir(parents=True,exist_ok=True)
    with worker_lock(directory/'worker') as locked:
        if not locked:return {'status':'worker_busy'}
        try:
            old=load_json(directory/'status.json',{})
            if not isinstance(old,dict):old={}
        except (OSError,ValueError,TypeError):
            old={}
        state={'at':now.isoformat(),'period':1,'status':'market_closed','rows':[],
               'note':NOTE,'archive':old.get('archive',{}),'backup_archives':old.get('backup_archives',{}),
               'minute_sources':old.get('minute_sources',{}),'automatic_notifications':False}
        try:
            active=in_window(now)
            if not active and not seed_recent:
                if old.get('retry_after'):state['retry_after']=old['retry_after']
                monitor.write_json(directory/'status.json',state);return state
            if old.get('retry_after') and datetime.fromisoformat(old['retry_after'])>now:
                return {**old,'status':'cooldown','rows':[]}
            health=load_json(directory/'sources.json',{})
            # A Tencent outage no longer blocks independent Eastmoney/Sina K-line sources.
            peer_retry=monitor.peer_retry_after(directory,'overnight-monitor',now)
            if peer_retry:
                health['tencent']={'status':'cooldown','retry_after':peer_retry}
            state['minute_sources']=health
            pool=monitor.prepare(root,now);state['pool']=pool
            state['status']='ok' if pool['stocks'] else 'data_unavailable'
            started=time.monotonic()
            for stock in pool['stocks']:
                if time.monotonic()-started>55:
                    state.update(status='partial',reason='本轮请求预算已用完');break
                try:
                    feed=(fetch_with_fallback(directory,stock['code'],now,health,prefer_amount=prefer_amount)
                          if fetcher is fetch else fetcher(stock['code'],now))
                except (OSError,ValueError,KeyError,IndexError,TypeError) as exc:
                    state.update(status='source_error',reason=type(exc).__name__,
                                 retry_after=(now+timedelta(minutes=30)).isoformat());break
                except Exception as exc:
                    state.update(status='internal_error',reason=type(exc).__name__);break
                # 名称无法核验（None）或确认 ST/退市（True）都不进入归档。
                if feed['risk_excluded'] is not False:
                    state['rows'].append({'code':stock['code'],'status':'excluded'});continue
                # Recent archive may lag; store it as history, never a live signal.
                archive=merge_feed(directory,feed)
                if feed['source']=='tencent':state['archive']=archive
                else:state['backup_archives'][feed['source']]=archive
                days=sorted({b['day'] for b in feed['bars']})
                state['rows'].append({'code':feed['code'],'name':feed['name'],'source':feed['source'],'status':'archived',
                    'received_rows':len(feed['bars']),'first_day':days[0],'latest_day':days[-1],
                    'latest_bar':feed['bars'][-1]['time'],'quote_at':feed['quote_at']})
                pause(1)
            state['seed_recent']=seed_recent
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
            state.update(status='data_unavailable',reason=str(exc))
        monitor.write_json(directory/'status.json',state)
        return state


def read_status(runtime=None,now=None):
    """读取展示状态：休市 -> market_closed；冷却中 -> cooldown；超过 45 分钟 -> stale。"""
    now=now or datetime.now(CN)
    try:
        result=load_json(state_dir(runtime)/'status.json',{})
        if not isinstance(result,dict):raise ValueError('bad status')
        if not result:return {'status':'not_started','period':1,'archive':{},'note':NOTE}
        at=datetime.fromisoformat(result['at'])
        if at.tzinfo is None or at>now+timedelta(seconds=5):raise ValueError('bad timestamp')
        if not in_window(now):return {**result,'status':'market_closed','market_note':'休市；显示近期归档覆盖'}
        retry=datetime.fromisoformat(result['retry_after']) if result.get('retry_after') else None
        if retry and retry>now:return {**result,'status':'cooldown','rows':[]}
        if now-at>timedelta(minutes=45):return {**result,'status':'stale','rows':[]}
        return result
    except (OSError,ValueError,TypeError,KeyError):
        return {'status':'data_unavailable','period':1,'archive':{},'note':NOTE}
