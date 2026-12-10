"""Causal price/volume evidence. Trial parameters, never an order or success probability.

Only closed contiguous session bars are used. New structures default to shadow;
the monitor owns permissions, cost, portfolio checks and all notifications.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from datetime import datetime,timedelta
from statistics import median
from types import SimpleNamespace
import hashlib
import json
import math

from modules.etf_workspace import wyckoff_methodology as methodology

VERSION = 'wyckoff-pv-v1'
POLICY = {'version': VERSION, 'minimum_bars': 8, 'minimum_background_bars':4, 'tick': .001,
          'minimum_trigger_relative_volume': .25, 'maximum_test_volume_ratio': .85,
          'maximum_test_range_ratio': 1.1, 'confirmation_close_location': .65,
          'validation': 'trial_not_established', 'new_structures_default': 'shadow'}


def segment(bars, now):
    """No lunch bridging, interpolation, future bars or invalid OHLCV acceptance."""
    closed = sorted({b.end: b for b in bars if b.end.date() == now.date()
                     and b.end <= now-timedelta(seconds=10)}.values(), key=lambda b: b.end)
    result = []
    for b in closed:
        minute = b.end.strftime('%H:%M')
        valid = (('09:35' <= minute <= '11:30' or '13:05' <= minute <= '15:00')
                 and all(math.isfinite(x) and x > 0 for x in (b.high,b.low,b.close,b.volume))
                 and b.low <= b.close <= b.high
                 and (b.open is None or math.isfinite(b.open) and b.low <= b.open <= b.high))
        if not valid:
            result = []
            continue
        if result and b.end-result[-1].end != timedelta(minutes=5):
            result = []
        result.append(b)
    return result


def location(b):
    return (b.close-b.low)/(b.high-b.low) if b.high>b.low else .5


def wave(bars):
    return {'start_at':bars[0].end.isoformat(), 'known_at':bars[-1].end.isoformat(),
            'volume':sum(b.volume for b in bars), 'duration_minutes':len(bars)*5,
            'volume_per_minute':sum(b.volume for b in bars)/(len(bars)*5),
            'price_progress':bars[-1].close-bars[0].close,
            'range':max(b.high for b in bars)-min(b.low for b in bars)}


def candidate(kind, side, source, level, bars, confirmed, stop):
    identity = [VERSION,kind,getattr(source,'start',source.end).isoformat(),source.end.isoformat(),confirmed.end.isoformat()]
    return {'id':hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24],
            'kind':kind,'side':side,'stage':'confirmed','actionable':False,
            'warning_at':source.end.isoformat(), 'test_at':bars[-1].end.isoformat(),
            'confirmed_at':confirmed.end.isoformat(),'known_at':confirmed.end.isoformat(),
            'timing_note':'warning_at/test_at为结构内K线时刻，并非已提前发送预警；first_observed_at记录实际识别时刻',
            'level':level, 'level_known_at':(getattr(source,'start',source.end)-timedelta(minutes=5)+timedelta(seconds=10)).isoformat(),
            'invalidation_price':round(stop,6),
            'evidence_codes':['prior_level','impulse_or_reclaim','reduced_test_pressure','closed_follow_through'],
            'source_at':source.end.isoformat(),'test_bars':len(bars),'rule_version':VERSION,
            'scene_proposal':{'status':'shadow_requires_new_plan_and_risk_validation',
                              'support':min(b.low for b in bars),'resistance':max(b.high for b in bars),
                              'invalidation_price':round(stop,6),'known_at':confirmed.end.isoformat(),
                              'changes_live_plan':False}}


def analyze(raw_bars, now, max_age=390):
    bars = segment(raw_bars, now)
    out = {'policy':POLICY,'methodology':methodology.METHOD,'background':'unknown','status':'insufficient_bars',
           'as_of':bars[-1].end.isoformat() if bars else None,
           'known_at':now.isoformat(),'candidates':[],'warnings':[],
           'entry_allowed':{'long':False,'short':False},'features':{}}
    if len(bars)<POLICY['minimum_background_bars']:
        return out
    if (now-bars[-1].end).total_seconds()>max_age:
        out['status']='stale_bars'
        return out
    b=bars[-8:];last=b[-1];base=b[:-1]
    shared=methodology.context([{'high':x.high,'low':x.low,'close':x.close,'volume':x.volume} for x in b],POLICY['tick'])
    background=shared['background'];features=shared['features']
    typical=features['typical_range'];relative=features['relative_volume']
    out.update(status=shared['status'],background=background,
               entry_allowed={'long':background=='demand','short':background=='supply'})
    out['features']={**features,'waves':[wave(b[:len(b)//2]),wave(b[len(b)//2:])],
                     'volume_basis':'same_source_recent_closed_bars_not_time_of_day_adjusted'}
    support=min(x.low for x in base);resistance=max(x.high for x in base)
    out['levels']={'support':support,'resistance':resistance,'known_at':base[-1].end.isoformat()}
    if relative>=1.5 and abs(last.close-b[-2].close)<typical*.5:
        out['warnings'].append({'kind':'EFFORT_WITHOUT_PROGRESS','at':last.end.isoformat(),
                                'stage':'warning','actionable':False})
    # A tiny-volume apparent breakout is not silently treated as confirmed demand.
    trigger_ok=relative>=POLICY['minimum_trigger_relative_volume']
    out['entry_allowed']={k:v and trigger_ok for k,v in out['entry_allowed'].items()}
    for i in range(max(4,len(bars)-8),len(bars)-2):
        for count in (1,2,3):
            group=bars[i:i+count];test=bars[i+count:-1];prior=bars[i-4:i]
            if len(group)!=count or not 1<=len(test)<=4:continue
            # Compare wave effort AND duration; average per-bar volume avoids
            # declaring every multi-bar impulse stronger merely because it is longer.
            impulse=SimpleNamespace(end=group[-1].end,high=max(x.high for x in group),
                                    low=min(x.low for x in group),close=group[-1].close,
                                    volume=sum(x.volume for x in group)/count,start=group[0].end)
            width=max(impulse.high-impulse.low,POLICY['tick'])
            typical_i=max(median(x.high-x.low for x in prior),POLICY['tick'])
            volume_i=median(x.volume for x in prior)
            pressure=sum(x.volume for x in test)/len(test)/impulse.volume
            quiet=(pressure<=POLICY['maximum_test_volume_ratio']
                   and max(x.high-x.low for x in test)<=width*POLICY['maximum_test_range_ratio'])
            floor=min(x.low for x in prior);ceiling=max(x.high for x in prior)
            delta=impulse.close-prior[-1].close
            strong=abs(delta)>=max(.002,typical_i*.8) and impulse.volume>=volume_i*.8
            bullish=(strong and delta>0 and location(impulse)>=.65)
            bearish=(strong and delta<0 and location(impulse)<=.35 and impulse.close<floor)
            long_test=(min(x.low for x in test)>=impulse.low
                       and min(x.close for x in test)<impulse.close)
            short_test=(max(x.high for x in test)<=impulse.high
                        and max(x.close for x in test)>impulse.close)
            up_follow=trigger_ok and last.close>max(x.high for x in test) and location(last)>=.65
            down_follow=trigger_ok and last.close<min(x.low for x in test) and location(last)<=.35
            if quiet and bullish and long_test and up_follow:
                kind='JOC_RETEST' if impulse.close>ceiling else 'SOS_LPS'
                c=candidate(kind,'long',impulse,ceiling,test,last,min(x.low for x in test)-.001)
                c.update(test_volume_ratio=pressure,impulse_wave=wave(group));out['candidates'].append(c)
            # Higher-volume springs always require a quieter subsequent test here.
            spring=(impulse.low<floor and impulse.close>=floor and floor-impulse.low<=typical_i*1.5)
            prior_demand=prior[-1].close>prior[0].close
            spring_test=min(x.low for x in test)>=impulse.low and min(x.low for x in test)<=impulse.close
            if quiet and spring and prior_demand and spring_test and up_follow:
                c=candidate('SPRING_TEST','long',impulse,floor,test,last,impulse.low-.001)
                c.update(test_volume_ratio=pressure,impulse_wave=wave(group));out['candidates'].append(c)
            if quiet and bearish and short_test and down_follow:
                c=candidate('SOW_LPSY','short',impulse,floor,test,last,max(x.high for x in test)+.001)
                c.update(test_volume_ratio=pressure,impulse_wave=wave(group));out['candidates'].append(c)
    out['candidates']=list({(c['kind'],c['side'],c['confirmed_at']):c for c in out['candidates']}.values())
    # Confirmed structural evidence may resolve a formerly ambiguous background.
    for c in out['candidates']:
        c['known_at']=now.isoformat()
        c['first_observed_at']=now.isoformat()
        out['entry_allowed'][c['side']]=True
    return out


def position_evidence(analysis, bars, position, now, max_age=390):
    b=segment(bars,now)
    result={'state':'unknown','exit_confirmed':False,'reason':'闭合量价证据不足'}
    if analysis['status']!='ready' or not b or (now-b[-1].end).total_seconds()>max_age:
        return result
    last=b[-1];features=analysis['features'];side=position['side']
    anchor=position.get('anchor_low') if side=='long' else position.get('anchor_high')
    try:
        entered=datetime.fromisoformat(position.get('entry_at',''))
        if entered.tzinfo is None:entered=None
    except (TypeError,ValueError):
        entered=None
    # Do not reuse bars which were already known when the position was entered.
    if not entered or last.end<=entered:
        return {**result,'reason':'缺少真实入场时刻或尚无入场后闭合K线'}
    broken=anchor is not None and (last.close<anchor if side=='long' else last.close>anchor)
    adverse=(features['three_low'] if side=='long' else features['three_high'])
    pressure=features['relative_volume']>=1.2
    close_bad=features['close_location']<.35 if side=='long' else features['close_location']>.65
    confirmed=bool(broken and adverse and pressure and close_bad)
    return {'state':'invalidated' if confirmed else 'pressure_warning' if broken else 'holding',
            'exit_confirmed':confirmed,'anchor':anchor,'bar_at':last.end.isoformat(),
            'reason':'入场后闭合线破坏结构且量增、反向推进，独立于参照' if confirmed else '结构未被闭合量价共同否定',
            'observed_at':now.isoformat()}


def shadow_summary(rows):
    """Count distinct causal candidates, preserving blocked and unexecuted status."""
    candidates={};backgrounds={};warnings=set()
    for row in rows:
        evidence=row['report'].get('wyckoff',{})
        for w in evidence.get('warnings',[]):warnings.add((w['kind'],w['at']))
        if evidence.get('as_of'):backgrounds[evidence['as_of']]=evidence.get('background','unknown')
        for c in evidence.get('candidates',[]):
            item=candidates.setdefault(c['id'],dict(c,first_observed_at=row['at'],observations=0))
            item['observations']+=1
    return {'version':VERSION,'unique_candidates':len(candidates),'candidates':list(candidates.values()),
            'warning_count':len(warnings),'background_counts':{k:list(backgrounds.values()).count(k) for k in set(backgrounds.values())},
            'win_rate':None,'note':'影子候选不视为通知、委托或成交；无样本外验证，不报告交易胜率'}
