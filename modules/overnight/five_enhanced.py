"""Research-only 5m enhancement: market, industry, ordered breakout/retest.

Frozen hypotheses inspired by the supplied Douyin note, not proven improvements.
Uses no 1m data, no post-14:50 bars, no orders or notifications.
"""
from collections import Counter,defaultdict
from dataclasses import dataclass,asdict
from datetime import date,datetime
from decimal import Decimal as D
from pathlib import Path
from statistics import median
import csv,sqlite3
from . import five_minute as base,latest_universe

VERSION='five-minute-context-retest-v2-research'
RULES=base.RULES+['全池配对样本：覆盖≥95%、至少100只；上涨比例≥50%、较14:30恶化≤5个百分点、同时间市场成交额比≥0.9',
    '个股涨幅超过当前主板配对样本中位涨幅至少0.5个百分点（非官方指数）',
    '申万行业有效样本≥5只、覆盖≥90%、上涨比例≥60%、涨幅中位数超市场0.3个百分点、同时间成交额比≥1',
    '独立5分钟线依次确认：14:35/14:40收盘突破此前高点→其后14:45前缩量回踩→14:50确认',
    '仅形成条件交易计划；仓位需账户输入；未经实际成交确认不生成持仓退出结论']
LIMITATIONS=[base.LIMITATIONS[0],base.LIMITATIONS[2],'尚未使用流通市值、换手率及历史涨停过滤；成交量不能证明主力净流入。']+['研究参数未经收益调优或有效性确认；保留基线作对照。',
    '市场基准为当前主板配对样本中位数，不冒充上证或沪深300指数。',
    '行业按历史生效记录重建，仍非当时已发布快照；股票名单沿用当前池，存在幸存者偏差。']

@dataclass(frozen=True)
class Policy:
    market_coverage:D=D('.95')
    market_min_stocks:int=100
    market_breadth:D=D('.50')
    breadth_drop:D=D('.05')
    market_amount_ratio:D=D('.9')
    relative_strength:D=D('.005')
    sector_min_stocks:int=5
    sector_coverage:D=D('.9')
    sector_breadth:D=D('.60')
    sector_relative:D=D('.003')
    sector_amount_ratio:D=D('1')
    retest_band:D=D('.005')


def _plain(value):
    if isinstance(value,D):return str(value)
    if isinstance(value,dict):return {k:_plain(v) for k,v in value.items()}
    if isinstance(value,(tuple,list)):return [_plain(v) for v in value]
    return value


def feature(security,day,previous,daily,bars):
    """All-market inputs are independent of the MA/3%-5% candidate filter."""
    if day not in daily or daily[day].get('tradestatus')!='1':raise ValueError('daily eligibility unavailable')
    last=base._number(daily[day],'preclose',True)
    totals={};vwap={};days=[*previous[-5:],day]
    for d in days:
        if sorted(t for rd,t in bars if rd==d and t<=base.CUTOFF)!=base.MARKS:raise ValueError('incomplete same-time bars')
        cash=shares=D(0)
        for t in base.MARKS:
            row=bars[d,t]
            o,h,l,c=[base._number(row,k,True) for k in ('open','high','low','close')]
            if not l<=min(o,c)<=max(o,c)<=h:raise ValueError('inconsistent OHLC')
            volume=base._number(row,'volume');amount=base._number(row,'amount')
            if (volume>0 and amount<=0) or (volume==0 and amount!=0):raise ValueError('inconsistent turnover')
            cash+=amount;shares+=volume
            if d==day:vwap[t]=cash/shares if shares else None
        totals[d]=(shares,cash)
    typical=sum((totals[d][1] for d in previous[-5:]),D(0))/5
    if typical<=0:raise ValueError('empty prior cash baseline')
    return {'code':security[0],'change':base._number(bars[day,'14:50'],'close',True)/last-1,
            'change_1430':base._number(bars[day,'14:30'],'close',True)/last-1,
            'cash':totals[day][1],'typical_cash':typical,'vwap':vwap}


def market_context(features,expected,policy=Policy()):
    values=list(features.values());n=len(values);coverage=D(n)/expected if expected else D(0)
    result={'status':'data_unavailable','benchmark':'当前主板配对样本中位数（非官方指数）',
            'expected_stocks':expected,'paired_stocks':n,'coverage':coverage}
    if n<policy.market_min_stocks or coverage<policy.market_coverage:
        return {**result,'reason':'市场配对样本覆盖不足，不能据此判断强弱'}
    breadth=D(sum(v['change']>0 for v in values))/n
    earlier=D(sum(v['change_1430']>0 for v in values))/n
    ratio=sum((v['cash'] for v in values),D(0))/sum((v['typical_cash'] for v in values),D(0))
    middle=median(v['change'] for v in values)
    passed=(breadth>=policy.market_breadth and breadth>=earlier-policy.breadth_drop
            and ratio>=policy.market_amount_ratio and middle>=0)
    return {**result,'status':'pass' if passed else 'blocked','breadth':breadth,'breadth_1430':earlier,
            'amount_ratio':ratio,'median_change':middle,'reason':'市场条件通过' if passed else '市场条件未通过，本版不形成候选'}


def sector_context(features,assignments,market,policy=Policy()):
    assignments={code:sector for code,sector in assignments.items() if sector}
    expected=Counter(assignments.values());by=defaultdict(list)
    for code,v in features.items():
        if code in assignments:by[assignments[code]].append(v)
    result={}
    for sector,count in expected.items():
        values=by[sector];n=len(values);coverage=D(n)/count
        row={'members':count,'paired_stocks':n,'coverage':coverage,'status':'data_unavailable'}
        if n>=policy.sector_min_stocks and coverage>=policy.sector_coverage:
            breadth=D(sum(v['change']>0 for v in values))/n
            relative=median(v['change'] for v in values)-market['median_change']
            ratio=sum((v['cash'] for v in values),D(0))/sum((v['typical_cash'] for v in values),D(0))
            row.update(breadth=breadth,relative_strength=relative,amount_ratio=ratio,
                       status='pass' if breadth>=policy.sector_breadth and relative>=policy.sector_relative
                       and ratio>=policy.sector_amount_ratio else 'blocked')
        result[sector]=row
    return result


def breakout_retest(day,bars,vwap,policy=Policy()):
    """OHLC cannot prove same-bar event order: breakout < retest < 14:50."""
    peak=D(0);prior_volumes=[];breakouts=[]
    for time in base.MARKS:
        row=bars[day,time];high=base._number(row,'high',True)
        close=base._number(row,'close',True);volume=base._number(row,'volume')
        if time in ('14:35','14:40') and close>peak and prior_volumes and volume>median(prior_volumes[-10:]):
            breakouts.append((time,peak,close,volume))
        peak=max(peak,high);prior_volumes.append(volume)
    final=bars[day,'14:50'];final_close=base._number(final,'close',True)
    for at,level,break_close,break_volume in reversed(breakouts):
        for rt in ('14:40','14:45'):
            if not at<rt<'14:50':continue
            row=bars[day,rt];low=base._number(row,'low',True);close=base._number(row,'close',True)
            quantity=base._number(row,'volume')
            if not (level*(1-policy.retest_band)<=low<=level*(1+policy.retest_band)
                    and low<break_close and close>=level and quantity<break_volume
                    and vwap[rt] is not None and close>=vwap[rt]):continue
            # Support must hold on every subsequent completed bar, not just close.
            later=[t for t in base.MARKS if rt<t<='14:50']
            if (all(base._number(bars[day,t],'low',True)>=low for t in later)
                    and final_close>=max(level,close) and vwap['14:50'] is not None
                    and final_close>vwap['14:50']):
                return {'breakout_time':at,'breakout_level':level,'retest_time':rt,'support':low,
                        'confirmation_time':'14:50','retest_volume_ratio':quantity/break_volume}
    return None


def scan(day,root=None,now=None,*,progress=None,policy=Policy(),industry_path=None):
    day=date.fromisoformat(day).isoformat();now=now or datetime.now(base.CN)
    root=Path(root) if root is not None else base.history_root()
    result={'day':day,'mode':'5m','profile':'enhanced','version':VERSION,'manual_only':True,
            'status':'data_unavailable','candidates':[],'rules':RULES,'limitations':LIMITATIONS,
            'parameters':_plain(asdict(policy)),'research_only':True}
    if day>now.date().isoformat() or (day==now.date().isoformat() and now.strftime('%H:%M')<base.CUTOFF):
        return {**result,'reason':'所选日期尚无已完成的14:50历史截面'}
    from . import industry_history
    try:
        industry=industry_history.load(industry_path or root/'industry-history.json')
    except (OSError,ValueError,KeyError):
        return {**result,'reason':'缺少有效历史行业分类；增强版停止，仍可使用基线版',
                'industry':{'status':'data_unavailable'}}
    try:
        with base._connection(root) as conn:
            trading=conn.execute('SELECT is_trading_day FROM calendar WHERE date=?',(day,)).fetchone()
            previous=[r[0] for r in conn.execute('SELECT date FROM calendar WHERE date<? AND is_trading_day=1 ORDER BY date DESC LIMIT 20',(day,))][::-1]
        if not trading or not trading[0] or len(previous)!=20:return {**result,'reason':'所选交易日或前20日历未完整覆盖'}
        pool_info,stocks=latest_universe.load(root,now);result['universe']=pool_info
        if not pool_info['available']:return {**result,'reason':pool_info['reason']}
        pool=[(s['code'],s['name']) for s in stocks if not s['ipo_date'] or s['ipo_date']<=day]
        features={};base_candidates=[];structures={};assignments={};reasons=Counter();expected=0
        for i,security in enumerate(pool):
            if progress and i%25==0:progress(i,len(pool))
            code=security[0]
            expected+=1
            try:
                assigned=industry.as_of(code,day)
                if assigned:assignments[code]=assigned['l1_code']
                daily=base._window(root,'d',code,{day,*previous})
                if day in daily and daily[day].get('tradestatus')=='0':
                    expected-=1;assignments.pop(code,None);reasons['not_trading']+=1;continue
                bars=base._window(root,'5',code,{day,*previous[-5:]})
                f=feature(security,day,previous,daily,bars);features[code]=f
                candidate,reason=base._candidate(root,security,day,previous,daily=daily,bars=bars)
                reasons[reason]+=1
                if candidate:
                    base_candidates.append(candidate)
                    structure=breakout_retest(day,bars,f['vwap'],policy)
                    if structure:structures[code]=structure
            except (OSError,ValueError,KeyError,ArithmeticError,csv.Error,StopIteration):reasons['invalid_or_missing_data']+=1
        if progress:progress(len(pool),len(pool))
        market=market_context(features,expected,policy);result['market']=_plain(market)
        result['coverage']={'target_stocks':len(pool),'expected_trading_stocks':expected,
                            'paired_stocks':len(features),'base_candidates':len(base_candidates),'ordered_structures':len(structures),'reasons':dict(reasons)}
        if market['status']!='pass':return {**result,'status':'blocked' if market['status']=='blocked' else 'data_unavailable','reason':market['reason']}
        sectors=sector_context(features,assignments,market,policy);result['sectors']=_plain(sectors)
        result['industry']={'status':'available','assigned_stocks':len(assignments),'expected_stocks':expected,
                            'note':'历史生效记录重建，非当时发布快照；未分类证券不得进入候选'}
        candidates=[]
        from .five_risk import build_plan
        for row in base_candidates:
            code=row['symbol'];sector=assignments.get(code);f=features[code]
            if sector is None or sectors.get(sector,{}).get('status')!='pass':continue
            relative=f['change']-market['median_change']
            if relative<policy.relative_strength or code not in structures:continue
            structure=structures[code]
            plan=build_plan(str(row['limit_price']),str(structure['support']),equity=None,cash=None,
                            support_time=structure['retest_time'])
            candidates.append({**row,'industry':'申万 '+sector,'relative_strength_pct':float(relative*100),
                               'structure':_plain(structure),'trade_plan':plan})
        candidates.sort(key=lambda r:(-r['relative_strength_pct'],r['pullback_pct'],-r['volume_ratio'],r['code']))
        # Avoid holding two names in the same industry by default.
        selected=[];used=set()
        for row in candidates:
            if row['industry'] in used:continue
            selected.append(row);used.add(row['industry'])
            if len(selected)==2:break
        partial=len(features)<expected or len(assignments)<expected
        result.update(status='partial' if partial else 'ok',candidates=selected,
                      reason=f'增强研究版：配对样本 {len(features)}/{expected}，基线条件入选 {len(base_candidates)} 只，增强后 {len(selected)} 只；未验证收益提升')
    except (OSError,sqlite3.Error):result['reason']='历史归档或分类数据暂不可读'
    return result
