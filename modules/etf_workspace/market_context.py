"""Observable ETF premium/context factors; never infer fills or predictive advantage."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

from datetime import datetime,timedelta
import math


def tencent_valuation(q):
    try:
        if 'ETF' not in q[61] or q[82]!='CNY':return None
        price,reference,reported=map(float,(q[3],q[78],q[77]))
        if not all(math.isfinite(v) for v in (price,reference,reported)) or min(price,reference)<=0:return None
        premium=price/reference-1
        if abs(premium*100-reported)>.05:return None
        at=datetime.strptime(q[30],'%Y%m%d%H%M%S').isoformat()+'+08:00'
        return {'price':price,'reference_value':reference,'premium_fraction':premium,'reported_premium_pct':reported,
                'quote_at':at,'reference_at':None,'currency':'CNY','source':'tencent_quote','basis':'provider_reference_value',
                'quality':'single_source_no_independent_reference_timestamp','usable_for_entry':False,
                'note':'腾讯参考估值与公布溢价自洽；无估值独立更新时间或双源验证，不当作已核实的实时IOPV，更不能用昨日NAV替代'}
    except (ValueError,TypeError,IndexError):return None


def premium_observation(current,rows,now,max_age=120):
    if not current:return {'status':'unavailable','note':'缺少有效参考估值，不能判断拉溢价或杀溢价','usable_for_entry':False}
    age=(now-datetime.fromisoformat(current['quote_at'])).total_seconds()
    fresh=-30<=age<=max_age
    result={'status':'reference_only' if fresh else 'stale','snapshot':current,'usable_for_entry':False,'relative_position':'insufficient_samples',
            'note':'低溢价未必扩张，高溢价未必收缩；仅记录同口径观察，不直接生成入场信号'}
    if not fresh:return result
    samples={}
    for row in rows:
        v=row.get('report',{}).get('premium_context',{}).get('snapshot')
        if not v or v.get('basis')!=current['basis'] or v.get('source')!=current['source']:continue
        at=datetime.fromisoformat(v['quote_at']);elapsed=(now-at).total_seconds()
        if at.date()==now.date() and 0<elapsed<=3600 and v.get('reference_value',0)>0:samples[v['quote_at']]=v
    samples[current['quote_at']]=current
    values=sorted(samples.values(),key=lambda v:v['quote_at']);result['sample_count']=len(values)
    span=(datetime.fromisoformat(values[-1]['quote_at'])-datetime.fromisoformat(values[0]['quote_at'])).total_seconds()
    if len(values)>=30 and span>=900:
        p=current['premium_fraction'];percentile=sum(v['premium_fraction']<p for v in values)/len(values)+sum(v['premium_fraction']==p for v in values)/len(values)/2
        result.update(percentile=percentile,relative_position='low' if percentile<=.2 else 'high' if percentile>=.8 else 'middle')
    anchors=[v for v in values if abs((now-datetime.fromisoformat(v['quote_at'])).total_seconds()-900)<=90]
    if anchors:
        old=min(anchors,key=lambda v:abs((now-datetime.fromisoformat(v['quote_at'])).total_seconds()-900))
        delta=(current['premium_fraction']-old['premium_fraction'])*100
        result['change_15m']={'from_at':old['quote_at'],'premium_delta_pp':delta,'price_return':current['price']/old['price']-1,
                              'reference_return':current['reference_value']/old['reference_value']-1,
                              'premium_effect':(1+current['premium_fraction'])/(1+old['premium_fraction'])-1,
                              'state':'expanding' if delta>=.1 else 'contracting' if delta<=-.1 else 'flat',
                              'note':'价格因子=参考估值因子×溢价因子；收益不能直接相加。0.1百分点仅为观察标签，不是预测阈值'}
    return result


def premium_review(rows):
    observations=[r['report']['premium_context'] for r in rows if r.get('report',{}).get('premium_context',{}).get('snapshot')]
    values=[r['snapshot']['premium_fraction'] for r in observations]
    return {'samples':len(values),'minimum':min(values) if values else None,'maximum':max(values) if values else None,
            'expanding_samples':sum(r.get('change_15m',{}).get('state')=='expanding' for r in observations),
            'contracting_samples':sum(r.get('change_15m',{}).get('state')=='contracting' for r in observations),
            'note':'单源参考估值口径的描述统计；样本不是独立交易，不计入胜率，不证明低溢价必涨或高溢价必跌'}
