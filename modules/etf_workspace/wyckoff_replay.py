"""Offline comparison using archived per-poll evidence, without changing plans/fills.

Missing snapshots are never reconstructed from the final daily chart. This is a
coverage/causality check, not an independent profitability validation.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import argparse
from collections import Counter
import copy
from datetime import datetime
import json
from pathlib import Path
from modules.etf_workspace import intraday_t_monitor as m
from modules.etf_workspace.signal_chart_review import restore


def replay_rows(rows):
    output=[];old=Counter();new=Counter();errors=Counter()
    for row in rows:
        cfg=copy.deepcopy(row['config'])
        cfg.update(wyckoff_policy=m.wyckoff.VERSION,wyckoff_new_structures='shadow',
                   rule_version='wm-v6-price-volume',execution_quality_gate=True)
        at=datetime.fromisoformat(row['at'])
        state={'position':row['report'].get('position'),'completed':{}}
        if row['report'].get('status')=='daily_round_complete':state['completed']={cfg['plan_date']:1}
        try:
            report=m.assess(restore(row),state,cfg,at)
        except (KeyError,ValueError,TypeError) as exc:
            errors[type(exc).__name__]+=1
            continue
        # Keep the contemporaneous portfolio veto; never invent an available
        # budget by replaying only the price/shape layer of a blocked poll.
        guard=row['report'].get('portfolio_risk')
        if guard is not None:
            report['portfolio_risk']=guard
            report['events']=[e for e in report.get('events',[]) if e['kind'] not in ('BUY_T','SELL_T') or
                              guard.get('allowed') and ('long' if e['kind']=='BUY_T' else 'short') in guard.get('allowed_sides',[])]
        for c in report.get('wyckoff',{}).get('candidates',[]):
            c['gates']['portfolio_checked']=bool(guard and guard.get('allowed') and c['side'] in guard.get('allowed_sides',[]))
            c['blocked_by']=[key for key,value in c['gates'].items() if not value]
        old.update(e['kind'] for e in row['report'].get('events',[]) if e['kind'] in ('BUY_T','SELL_T'))
        new.update(e['kind'] for e in report.get('events',[]) if e['kind'] in ('BUY_T','SELL_T'))
        output.append({'at':row['at'],'report':report})
    return {'rows':len(rows),'replayed':len(output),'errors':dict(errors),
            'old_event_poll_counts':dict(old),'v6_event_poll_counts':dict(new),
            'shadow':m.wyckoff.shadow_summary(output),
            'note':'按真实采样逐轮重放；事件轮询次数非独立交易数。未模拟额外成交、未重写历史记录，非收益回测。'}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--runtime',type=Path,required=True)
    p.add_argument('--day',required=True)
    p.add_argument('--output',type=Path)
    args=p.parse_args();datetime.strptime(args.day,'%Y-%m-%d')
    registry=m.storage.read_document(args.runtime/'plans.json')
    if not registry:raise ValueError('缺少已有计划索引，禁止初始化空数据')
    assets=[]
    for plan in registry['plans']:
        context=args.runtime if plan.get('legacy_runtime') else args.runtime/'plan-runs'/plan['id']
        rows=m.storage.read_journal(context/'evaluations'/f'{args.day}.jsonl')
        if rows:assets.append({'symbol':plan['config']['symbol'],'plan_id':plan['id'],**replay_rows(rows)})
    result={'date':args.day,'policy':m.wyckoff.POLICY,'assets':assets,'status':'complete' if assets else 'no_data'}
    if args.output:
        args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
    print(json.dumps({'date':args.day,'status':result['status'],'assets':[
        {k:v for k,v in a.items() if k!='shadow'}|{'shadow_candidates':a['shadow']['unique_candidates']} for a in assets]},ensure_ascii=False))


if __name__=='__main__':main()
