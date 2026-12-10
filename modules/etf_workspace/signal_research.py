"""Versioned evidence, transparent statistics and forward-only signal scoring."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

from bisect import bisect_left
from datetime import datetime,timedelta
from decimal import Decimal
import math

RULE_VERSION='wm-v2-cost-quote'
SOURCES={
 'technical_patterns':{'title':'Lo, Mamaysky & Wang (2000), Foundations of Technical Analysis','url':'https://www.nber.org/papers/w7613','scope':'形态可算法化并需统计检验；论文不证明本项目四根线W底/M顶或这些ETF可获利'},
 'intraday_momentum':{'title':'Gao et al. (2018), Market intraday momentum','url':'https://www.sciencedirect.com/science/article/pii/S0304405X18301351','scope':'美国市场首末半小时动量研究；不直接等同于本项目日内择时，暂不作为自动交易门槛'},
 'execution_spread':{'title':'Ni & Zhou (2007), Intraday pattern in bid-ask spreads for Chinese A-share stocks','url':'https://arxiv.org/abs/0710.2402','scope':'支持按真实盘口与时段核算成本；不是ETF特定价差阈值的盈利证明'},
 'etf_premium':{'title':'深交所，认识基金投资风险','url':'https://investor.szse.cn/warning/activities/fundIntroduction/t20210122_584364.html','scope':'IOPV、折溢价和流动性各有风险；不能把海外上涨视作ETF必涨'},
 'overfitting':{'title':'Bailey et al., The Probability of Backtest Overfitting','url':'https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf','scope':'同一历史反复调参会形成选择偏差；新过滤条件先观察，不用单日胜率自动优化'},
}
POLICY={'rule_version':RULE_VERSION,'status':'trial_not_established','source_ids':list(SOURCES),
        'original_plan':'用户2026-11-12条件计划：创业板60/海力士20/三星20，仅为试行参数',
        'cost_policy':'每边max(成交额×0.00005,0.20)，压力测试每边滑点0.001；盘口价差<=0.002且<=现价0.15%；条件净盈亏比>=1.2。阈值为预先约定的工程风险政策，未由论文或当前样本证明最优。',
        'hypotheses_only':['VWAP趋势过滤','开盘区间/时段动量过滤','调整参照权重'],
        'validation':'逐日向前记录，按规则版本分组；不使用未来数据选入场；实际成交、假设模拟和前向观察分别统计'}

def wilson(wins,n):
    if not n:return None
    z=1.959963984540054;p=wins/n;denom=1+z*z/n
    center=(p+z*z/(2*n))/denom;half=z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))/denom
    return [max(0,center-half),min(1,center+half)]

def performance(trades):
    closed=[t for t in trades if t.get('net') is not None];n=len(closed)
    nets=[Decimal(str(t['net'])) for t in closed];wins=sum(x>0 for x in nets);losses=sum(x<0 for x in nets)
    capital=sum((Decimal(str(t['entry_notional'])) for t in closed),Decimal(0));total=sum(nets,Decimal(0))
    gross_wins=sum((x for x in nets if x>0),Decimal(0));gross_losses=-sum((x for x in nets if x<0),Decimal(0))
    running=peak=dd=Decimal(0)
    for value in nets:running+=value;peak=max(peak,running);dd=max(dd,peak-running)
    return {'completed_rounds':n,'total_entries':len(trades),'unresolved_rounds':sum(t.get('net') is None and t.get('status')!='reduction_not_round' for t in trades),'converted_reductions':sum(t.get('status')=='reduction_not_round' for t in trades),'completion_rate':n/len(trades) if trades else None,
            'wins':wins,'losses':losses,'breakeven':n-wins-losses,'win_rate':wins/n if n else None,'win_rate_wilson95':wilson(wins,n),
            'net':str(total),'return_on_entry_notional':str(total/capital) if capital and all(Decimal(str(t['entry_notional']))>0 for t in closed) else None,'entry_notional':str(capital),
            'net_expectancy_per_round':str(total/n) if n else None,'profit_factor':str(gross_wins/gross_losses) if gross_losses else None,
            'max_realized_drawdown':str(dd),'conservative_hit_fraction':wins/len(trades) if trades else None,
            'uncertainty_note':'Wilson区间仅在独立同分布二项假设下作参考；跨标的/同日信号相关性未校正。已完成胜率不含未平仓，必须同时看完成率。',
            'sample_note':'少于30个完整样本，仅供观察，不估计未来胜率' if n<30 else '历史观察结果，仍需样本外与成本压力检验'}

def forward_signal_scores(rows,commission):
    """15/30/60 wall-clock minutes; no interpolating lunch gaps or unseen future quotes."""
    points=[]
    for row in rows:
        f=row.get('feeds',{}).get('etf');at=datetime.fromisoformat(row['at'])
        if not f:continue
        age=(at-datetime.fromisoformat(f['quote_at'])).total_seconds()
        if -30<=age<=row['config']['quote_max_age_seconds']:points.append((at,f))
    points.sort(key=lambda x:x[0]);times=[x[0] for x in points];seen=set();records=[]
    for row in rows:
        cfg=row['config'];at=datetime.fromisoformat(row['at']);f=row.get('feeds',{}).get('etf')
        if not f:continue
        for signal in row['report'].get('events',[]):
            if signal['kind'] not in ('BUY_T','SELL_T'):continue
            key=(signal['kind'],row['report'].get('bar_ends',{}).get('etf') or row['at'],cfg.get('rule_version','legacy-v1'))
            if key in seen:continue
            seen.add(key);side=1 if signal['kind']=='BUY_T' else -1;q=signal['quantity'];slip=Decimal('.001')
            entry=Decimal(str((f.get('ask') if side==1 else f.get('bid')) or f['price']))+slip*side
            observation={'at':row['at'],'kind':signal['kind'],'rule_version':key[2],'entry_price':str(entry),'horizons':{}}
            for minutes in (15,30,60):
                target=at+timedelta(minutes=minutes);index=bisect_left(times,target)
                if index>=len(points) or points[index][0]-target>timedelta(seconds=60):
                    observation['horizons'][str(minutes)]={'status':'unavailable','reason':'收盘/午休/采集中断或尚无该时点报价'};continue
                when,quote=points[index];exit_price=Decimal(str((quote.get('bid') if side==1 else quote.get('ask')) or quote['price']))-slip*side
                net=(exit_price-entry)*q*side-commission(entry,q,cfg)-commission(exit_price,q,cfg)
                observation['horizons'][str(minutes)]={'status':'evaluated','at':when.isoformat(),'net':str(net),'positive':net>0,'return':str(net/(entry*q))}
            records.append(observation)
    summary={}
    for minutes in ('15','30','60'):
        valid=[r['horizons'][minutes] for r in records if r['horizons'][minutes]['status']=='evaluated'];wins=sum(r['positive'] for r in valid)
        summary[minutes]={'evaluated':len(valid),'missing':len(records)-len(valid),'positive_rate':wins/len(valid) if valid else None,'wilson95':wilson(wins,len(valid))}
    return {'unique_entry_signals':len(records),'horizons_minutes':summary,'records':records,
            'note':'每标的同一规则同一闭合线同方向仅记一次；重叠信号不是独立交易，不计入策略T收益。仅用于观察信号后净价差方向。'}

def rolling_performance(reviews,current,limit=30):
    days=sorted({r['date']:r for r in [*reviews,current]}.values(),key=lambda r:r['date'])[-limit:]
    buckets={}
    for r in days:
        for asset in r.get('assets',[]):
            default_version=asset.get('rule_version','legacy-v1')
            def bucket(version):
                key=asset['symbol']+'|'+version
                group=buckets.setdefault(key,{'symbol':asset['symbol'],'rule_version':version,'days':set(),'actual':[],'simulated':[]})
                group['days'].add(r['date']);return group
            if not any(asset.get(kind,{}).get('trades') for kind in ('actual','simulated')):bucket(default_version)
            for kind in ('actual','simulated'):
                for trade in asset.get(kind,{}).get('trades',[]):bucket(trade.get('rule_version',default_version))[kind].append(trade)
    # An open trade on Monday and its closure on Tuesday is one rolling sample.
    for group in buckets.values():
        for kind in ('actual','simulated'):
            unique={}
            for i,t in enumerate(group[kind]):
                key=t.get('trade_id') or (t.get('entry_at'),t.get('side'),t.get('quantity'),t.get('entry_price'))
                if not t.get('entry_at'):key=('missing',i)
                old=unique.get(key)
                if old is None or old.get('net') is None:unique[key]=t
            group[kind]=list(unique.values())
    return {'observed_days':len(days),'window':'最近30个有复盘记录的交易日；不补造缺失日期',
            'groups':[{'symbol':b['symbol'],'rule_version':b['rule_version'],'observed_days':len(b['days']),
                       'actual':performance(b['actual']),'simulated':performance(b['simulated'])} for b in buckets.values()]}
