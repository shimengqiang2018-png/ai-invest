"""Causal touch -> closed pattern -> live execution range, without mutable fills."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

from datetime import timedelta,datetime
import hashlib
import json
VERSION='touch-confirm-v1'
EXIT_VERSION='net-edge-buyback-v1'
RULE_VERSION='wm-v10-staged-risk-exit'

def w_structure(bars):
    if len(bars)<4:return None
    a,b,c,d=bars[-4:]
    if any(right.end-left.end!=timedelta(minutes=5) for left,right in zip(bars[-4:],bars[-3:])):return None
    if not (b.close>a.close and c.low>a.low and c.close<=b.high and c.volume<=b.volume and d.close>b.high and d.low>=a.low):return None
    return {'kind':'W','setup_at':a.end.isoformat(),'test_at':c.end.isoformat(),'confirmed_at':d.end.isoformat(),
            'trigger':b.high,'anchor':min(x.low for x in bars[-4:]),'confirm_low':d.low,'confirm_high':d.high,'touch_bars':[a,c]}

def m_structure(bars):
    if len(bars)<8:return None
    b=[bars[-1]]
    for previous in reversed(bars[:-1]):
        if b[0].end-previous.end!=timedelta(minutes=5):break
        b.insert(0,previous)
        if len(b)==18:break
    if len(b)<8:return None
    peaks=[i for i in range(1,len(b)-2) if b[i].high>b[i-1].high and b[i].high>=b[i+1].high]
    for right in reversed(peaks):
        for left in reversed([i for i in peaks if 3<=i<right-1]):
            if b[right].high<b[left].high*.999:continue
            if sum(x.volume for x in b[right-2:right+1])>=sum(x.volume for x in b[left-2:left+1]):continue
            trigger=min(x.low for x in b[left+1:right])
            if b[-1].close<trigger:
                return {'kind':'M','setup_at':b[left].end.isoformat(),'test_at':b[right].end.isoformat(),'confirmed_at':b[-1].end.isoformat(),
                        'trigger':trigger,'anchor':max(b[left].high,b[right].high),'confirm_low':b[-1].low,'confirm_high':b[-1].high,'touch_bars':[b[left],b[right]]}
    return None

def evaluate(bars,cfg,price,side):
    zone=cfg['buy_zone'] if side=='long' else cfg['sell_zone']
    structure=w_structure(bars) if side=='long' else m_structure(bars)
    touches=lambda b:b.low<=zone[1] and b.high>=zone[0]
    if not structure:
        touched=any(touches(b) for b in bars[-18:])
        return {'version':VERSION,'side':side,'stage':'waiting_pattern' if touched else 'waiting_touch','zone_touched':touched,
                'pattern_confirmed':False,'price_accepted':False,'reason':'等待闭合形态；触及观察区本身不触发入场'}
    touched=[b.end.isoformat() for b in structure.pop('touch_bars') if touches(b)]
    activation=[datetime.fromisoformat(cfg[k]) for k in ('trade_logic_effective_at','policy_effective_at') if cfg.get(k)]
    if cfg.get('intraday_replan'):activation.append(datetime.fromisoformat(cfg['intraday_replan']['published_at']))
    new_confirmation=not activation or datetime.fromisoformat(structure['confirmed_at'])>max(activation)
    trigger_ok=price>=structure['trigger'] if side=='long' else price<=structure['trigger']
    # The closed confirmation candle, not an arbitrarily widened support box,
    # defines the execution range. Real orderbook costs are checked separately.
    lower,upper=(structure['trigger'],structure['confirm_high']) if side=='long' else (structure['confirm_low'],structure['trigger'])
    crossed=side=='long' or bars[-2].close>=structure['trigger']
    accepted=bool(touched and new_confirmation and crossed and trigger_ok and lower<=price<=upper)
    stage='confirmed' if accepted else 'waiting_touch' if not touched else 'waiting_new_bar' if not new_confirmation else 'waiting_new_break' if not crossed else 'trigger_lost' if not trigger_ok else 'outside_confirmation_range'
    result={'version':VERSION,'side':side,**structure,'id':hashlib.sha256(json.dumps([cfg['symbol'],cfg['plan_date'],side,structure['setup_at'],structure['confirmed_at']]).encode()).hexdigest()[:24],
            'stage':stage,'zone_touched':bool(touched),'touch_at':touched,'pattern_confirmed':crossed,'new_confirmation':new_confirmation,
            'price_band':[lower,upper],'entry_limit':upper if side=='long' else lower,'price_accepted':accepted,
            'reason':{'confirmed':'触区、闭合形态和实时确认价通过，继续核验量价、联动、成本及组合预算','waiting_touch':'形态内未触及计划观察区',
                      'waiting_new_bar':'等待策略生效后的闭合确认','waiting_new_break':'此前已跌破颈线，等待新的闭合跌破，不复用历史破位','trigger_lost':'实时价格已回到颈线反面，当前突破／跌破失效','outside_confirmation_range':'价格已离开确认K线范围，不追价'}[stage]}
    return result
