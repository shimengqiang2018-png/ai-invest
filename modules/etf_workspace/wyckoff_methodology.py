"""Shared book-backed evidence contract for pre-open research and live monitoring.

The book supplies an analysis order, not calibrated ETF thresholds. All numeric
classification rules here are trial engineering rules, shared across timeframes.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

import math
from statistics import median
from datetime import date,timedelta

METHOD = {
    'version':'new-wyckoff-method-v2-weekly',
    'source':{'title':'新威科夫操盘法：揭秘对冲基金不愿公开的交易策略',
              'author':'孟洪涛（Edward Meng）',
              'sha256':'a4cc67a1bec2b961a03ca2c8bf40cbe9d83eba4ebace30469f58283ea839fb07',
              'edition_note':'用户提供的290页PDF；未独立确认版权页印次',
              'anchors':{'background':'正文99—101、153—163页','price_volume':'正文36—44页',
                         'test_follow':'正文214—218页','holding_invalidation':'正文169—181、223—226页'}},
    'order':['weekly_direction','background','price_volume','key_levels','test','follow_through','invalidation'],
    'timeframes':{'weekly':'用户要求周线看方向；已完成周主导，本周未完成单列',
                  'daily':'前一交易日背景与关键区域','intraday_5m':'实际测试、跟随及失效'},
    'principles':['同一量价现象依背景与关键位解释','停止行为是预警，不等于反转',
                  '买入依据与卖出依据分别接受后续测试','持仓管理与反向开仓分开',
                  '所有关键位保存当时可知时刻','真实成交、模拟和影子候选分别复盘'],
    'validation':'trial_not_established',
    'scope':'书中方法的可计算化研究；不是作者给定阈值或盈利保证'}


def context(rows, tick=.001):
    """A timeframe-neutral OHLCV kernel. Caller guarantees cutoff/continuity."""
    if len(rows)<4:return {'status':'insufficient_bars','background':'unknown','features':{}}
    b=rows[-8:]
    for r in b:
        if (any(type(r.get(k)) not in (int,float) or not math.isfinite(r[k]) or r[k]<=0 for k in ('high','low','close','volume'))
                or not r['low']<=r['close']<=r['high']):
            return {'status':'invalid_ohlcv','background':'unknown','features':{}}
    last=b[-1];previous=b[-2];base=b[:-1]
    typical=max(median(r['high']-r['low'] for r in base),tick)
    moves=[(y['close']-x['close'],y['volume']) for x,y in zip(b,b[1:])]
    up=sum(v for d,v in moves if d>0);down=sum(v for d,v in moves if d<0)
    progress=last['close']-b[0]['close']
    background='demand' if progress>typical and up>down else 'supply' if progress<-typical and down>up else 'range'
    spread=last['high']-last['low']
    return {'status':'ready','background':background,'features':{
        'typical_range':typical,'relative_volume':last['volume']/median(r['volume'] for r in base),
        'close_location':(last['close']-last['low'])/spread if spread else .5,'spread':spread,
        'price_progress':progress,'up_move_volume':up,'down_move_volume':down,
        'three_high':all(last[k]>previous[k] for k in ('high','low','close')),
        'three_low':all(last[k]<previous[k] for k in ('high','low','close')),
        'context_bars':len(b)}}


def preopen_evidence(daily, cutoff, symbol):
    """Previous-session evidence; never label a pre-open scenario as confirmed."""
    rows=[r for r in daily['bars'] if r['date']<=cutoff]
    if not rows or rows[-1]['date']!=cutoff:
        raise ValueError('威科夫盘前证据缺少截止交易日，不能用陈旧或未来日线代替')
    if any(a['date']>=b['date'] for a,b in zip(rows,rows[1:])):
        raise ValueError('威科夫盘前日线必须按交易日递增且不重复')
    primary=context(rows)
    second_rows=[r for r in daily.get('verification_bars',[]) if r['date']<=cutoff]
    secondary=context(second_rows) if second_rows and second_rows[-1]['date']==cutoff else None
    verified=bool(secondary and primary['status']=='ready' and secondary['status']=='ready'
                  and primary['background']==secondary['background'])
    # Missing secondary data is explicit. Existing daily price validation remains
    # independent; a source disagreement cannot be silently resolved by the model.
    quality=('missing_secondary' if secondary is None else 'invalid_secondary' if secondary['status']!='ready' else
             'disagreement' if primary['background']!=secondary['background'] else primary['status'])
    source_prefix='WY:'+symbol+':'+cutoff+':'
    evidence=[{'id':source_prefix+'background','step':'background','value':primary['background']},
              {'id':source_prefix+'price_volume','step':'price_volume','value':primary['features']}]
    levels=[]
    if len(rows)>=5:
        levels=[{'id':source_prefix+'support','kind':'support','price':min(r['low'] for r in rows[-5:-1]),'known_at':rows[-2]['date']},
                {'id':source_prefix+'resistance','kind':'resistance','price':max(r['high'] for r in rows[-5:-1]),'known_at':rows[-2]['date']}]
    evidence.extend({'id':r['id'],'step':'key_levels','value':r} for r in levels)
    scenarios=[{'id':'LONG_RETEST','side':'long','status':'await_live_confirmation',
                'test':'已有向上力量后，关键区回测下行压力减弱',
                'follow_through':'用当日闭合量价确认重新推进',
                'invalidation':'关键区放量破坏或跟随转弱；仍需价格硬止损'},
               {'id':'SHORT_REBOUND','side':'short','status':'await_live_confirmation',
                'test':'已有向下破坏后，反弹无法恢复结构且需求偏弱',
                'follow_through':'用当日闭合量价确认再次转弱',
                'invalidation':'关键区被强势收复；仍需反T硬性回补保护'},
               {'id':'OBSERVE','side':'observe','status':'observe','test':'证据不足或分歧时等待',
                'follow_through':'无当日确认不声称成立','invalidation':'新证据出现后重新评价'}]
    return {'methodology_version':METHOD['version'],'timeframe':'daily_previous_session',
            'cutoff':cutoff,'quality':quality,'background':primary['background'],
            'features':primary['features'],'levels':levels,'evidence':evidence,'scenarios':scenarios,
            'cross_source':{'verified':verified,'secondary_status':secondary['status'] if secondary else 'missing',
                            'secondary_background':secondary['background'] if secondary else None},
            'intraday_status':'not_started','warnings':['盘前场景尚未由当日5分钟量价确认','背景为试行代理，不证明机构身份或真实净资金流']}


def weekly_bars(rows, cutoff, trading_day):
    """Aggregate real sessions; neither a partial first week nor a missing week is complete."""
    cutoff_day=date.fromisoformat(cutoff);groups={}
    for r in rows:
        day=date.fromisoformat(r['date'])
        if day>cutoff_day:continue
        if (any(type(r.get(k)) not in (int,float) or not math.isfinite(r[k]) for k in ('open','high','low','close','volume'))
                or not 0<r['low']<=min(r['open'],r['close'])<=max(r['open'],r['close'])<=r['high'] or r['volume']<0):
            raise ValueError('周线来源包含无效日线OHLCV')
        monday=day-timedelta(days=day.weekday())
        groups.setdefault(monday,[]).append(r)
    completed=[];incomplete=[];current=None
    current_start=cutoff_day-timedelta(days=cutoff_day.weekday())
    for monday,values in sorted(groups.items()):
        values=sorted(values,key=lambda r:r['date'])
        expected=[monday+timedelta(days=i) for i in range(5) if trading_day(monday+timedelta(days=i))]
        actual=[date.fromisoformat(r['date']) for r in values]
        complete=bool(expected and expected[-1]<=cutoff_day and actual==expected)
        item={'date':values[-1]['date'],'week_start':monday.isoformat(),'open':values[0]['open'],
              'high':max(r['high'] for r in values),'low':min(r['low'] for r in values),
              'close':values[-1]['close'],'volume':sum(r['volume'] for r in values),
              'sessions':len(values),'complete':complete}
        item['volume_per_session']=item['volume']/len(values)
        spread=item['high']-item['low']
        item['candle']={'body':abs(item['close']-item['open']),
                        'upper_shadow':item['high']-max(item['open'],item['close']),
                        'lower_shadow':min(item['open'],item['close'])-item['low'],
                        'body_fraction':abs(item['close']-item['open'])/spread if spread else 0,
                        'direction':'up' if item['close']>item['open'] else 'down' if item['close']<item['open'] else 'flat'}
        if complete:completed.append(item)
        else:
            incomplete.append({'week_start':monday.isoformat(),'observed_sessions':len(values),
                               'expected_sessions':len(expected),'reason':'week_not_finished' if expected and expected[-1]>cutoff_day else 'missing_sessions'})
            if monday==current_start:current=item
    # A missing completed week breaks background continuity; a fully closed
    # holiday week does not invent a zero-volume candle.
    contiguous=[]
    for item in completed:
        if contiguous:
            start=date.fromisoformat(contiguous[-1]['week_start'])+timedelta(days=7)
            end=date.fromisoformat(item['week_start'])
            while start<end:
                if any(trading_day(start+timedelta(days=i)) for i in range(5)):
                    contiguous=[];break
                start+=timedelta(days=7)
        contiguous.append(item)
    return {'completed':contiguous,'current_week':current,'incomplete_weeks':incomplete}


def weekly_evidence(daily, cutoff, symbol, trading_day):
    a=weekly_bars(daily['bars'],cutoff,trading_day)
    b=weekly_bars(daily.get('verification_bars',[]),cutoff,trading_day)
    first=context(a['completed']);second=context(b['completed'])
    primary=a['completed'][-1] if a['completed'] else None
    secondary=b['completed'][-1] if b['completed'] else None
    price_agrees=bool(primary and secondary and primary['date']==secondary['date'] and
                      all(abs(primary[k]-secondary[k])/primary[k]<=.002 for k in ('open','high','low','close')))
    verified=first['status']=='ready' and second['status']=='ready' and first['background']==second['background'] and price_agrees
    background=first['background'] if verified else 'unknown'
    sides={'demand':['long'],'supply':['short'],'range':['long','short'],'unknown':[]}[background]
    features=dict(first['features'])
    if len(a['completed'])>=4:
        prior=a['completed'][-8:-1]
        typical_daily=median(r['volume_per_session'] for r in prior)
        features['relative_volume_per_session']=primary['volume_per_session']/typical_daily if typical_daily>0 else None
        features['volume_comparison_note']='总周量与每交易日均量并列，短交易周不因总量偏小就推断需求不足'
    candle_analysis={}
    if primary and len(a['completed'])>=2:
        prev=a['completed'][-2]
        candle_analysis={'inside_week':primary['high']<=prev['high'] and primary['low']>=prev['low'],
                         'outside_week':primary['high']>prev['high'] and primary['low']<prev['low'],
                         'three_high':all(primary[k]>prev[k] for k in ('high','low','close')),
                         'three_low':all(primary[k]<prev[k] for k in ('high','low','close')),
                         'note':'形态仅为量价证据，不单独决定趋势反转'}
    return {'id':f'WY:{symbol}:{cutoff}:weekly','timeframe':'weekly_completed',
            'source_cutoff':cutoff,'as_of':primary['date'] if primary else None,
            'background':background,'primary_background':first['background'],'secondary_background':second['background'],
            'quality':'ready' if verified else 'insufficient_or_disagree','allowed_entry_sides':sides,
            'features':features,'candle_analysis':candle_analysis,'completed_bars':a['completed'][-8:],
            'current_week':a['current_week'],'incomplete_weeks':a['incomplete_weeks'],
            'cross_source_verified':verified,
            'role':'周线决定盘前允许方向；区间无单边方向，保留双向条件；未知时观望。保护退出不受方向限制。',
            'current_week_note':'本周未完成数据单列观察，成交量不能直接与完整周比较，不据此替换已完成周方向'}
