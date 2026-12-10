"""Model confidence is advisory; current, reproducible gates authorize entries.

No rule infers that a warning has disappeared from price direction alone.
Observation-only risks remain unresolved and never claim causal verification.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

from collections import Counter
from datetime import datetime

VERSION='model-risk-confirmation-v1'
RULE_VERSION='wm-v7-risk-confirmation'
REQUIRED=('score','price_zone','closed_pattern','primary_veto_passed','own_price_volume','weekly_direction','direction_allowed','execution_quality')
LABELS={'score':'联动评分','price_zone':'观察价位','closed_pattern':'闭合量价形态','primary_veto_passed':'主参照反向突破否决',
        'own_price_volume':'标的自身量价','weekly_direction':'周线方向','direction_allowed':'计划方向','execution_quality':'实际费用与盘口收益风险比',
        'quote_fresh':'ETF报价时效','references_ready':'参照共同闭合窗口','effective':'策略生效时间','entry_time':'新入场时段',
        'plan_enabled':'计划许可','position_free':'无未完成T仓','daily_round':'当日轮次','portfolio':'实时持仓、资金及组合风险'}

def plan_policy(asset,answer):
    tags=[{'code':'model_uncertainty','label':'模型置信度提示','action':'advisory','basis':answer['confidence'],
           'note':'模型标签未经胜率校准，不单独否决全天入场；逐项实时门槛仍须通过。'}]
    book=asset['wyckoff_evidence'];weekly=book['weekly']
    if book['background']!=weekly['background']:
        tags.append({'code':'timeframe_divergence','label':'周线与日线背景分歧','action':'live_confirmation',
                     'basis':{'daily':book['background'],'weekly':weekly['background']},
                     'required_checks':['weekly_direction','own_price_volume','closed_pattern','primary_veto_passed']})
    tags.append({'code':'reference_linkage','label':'标的独立联动参照','action':'live_confirmation',
                 'required_checks':['references_ready','score','primary_veto_passed']})
    tags.append({'code':'execution_edge','label':'盘口与实际费用','action':'live_confirmation',
                 'required_checks':['quote_fresh','price_zone','execution_quality']})
    if asset.get('valuation_snapshot') is not None:
        tags.append({'code':'premium_uncertainty','label':'跨市场参考估值及溢价不确定性','action':'observation_only',
                     'note':'单源参考估值不等于独立IOPV；量价确认不证明溢价风险消失，不以缺失IOPV单独锁死全天。'})
    tags.append({'code':'sample_and_proxy_limits','label':'小样本与代理相关性局限','action':'observation_only',
                 'note':'盘中上涨或下跌不能验证长期相关性或预测胜率，保留提示，不推导额外仓位。'})
    return {'version':VERSION,'confidence_role':'advisory','model_confidence':answer['confidence'],
            'tags':tags,'model_risk_notes':list(answer['risks']),
            'required_checks':list(REQUIRED),'requires_portfolio_confirmation':True}

def annotate(report,state,cfg,now,quote_fresh):
    policy=cfg.get('entry_risk_policy')
    if not policy or policy.get('version')!=VERSION:return report
    effective=cfg.get('policy_effective_at')
    effective_ok=effective is None or now>=datetime.fromisoformat(effective)
    common=report.get('aligned_bar_at')
    health=report.get('reference_health',{})
    references=bool(common and health and all(v.get('code')=='ready' or (v.get('code')=='advisory_excluded' and v.get('required') is False) for v in health.values()))
    sides={}
    for side in ('long','short'):
        source=report.get('entry_checks',{}).get(side,{}).get('checks',{})
        checks={key:source.get(key) is True for key in REQUIRED}
        checks.update(quote_fresh=bool(quote_fresh),references_ready=references,effective=effective_ok,
                      entry_time='09:45'<=now.strftime('%H:%M')<'14:20' and now.date().isoformat()==cfg['plan_date'],
                      plan_enabled=cfg.get('entry_enabled') is True,position_free=not state.get('position'),
                      daily_round=state.get('completed',{}).get(cfg['plan_date'],0)<1)
        technical=all(checks.values())
        tags=[]
        for tag in policy['tags']:
            if tag['action']=='live_confirmation':
                failed=[k for k in tag['required_checks'] if not checks.get(k,False)]
                tags.append({'code':tag['code'],'label':tag['label'],'state':'conditions_met' if not failed else 'waiting','failed_checks':failed})
            else:tags.append({'code':tag['code'],'label':tag['label'],'state':'observation_unresolved'})
        sides[side]={'checks':checks,'technical_ready':technical,'portfolio_status':'pending','entry_ready':False,
                     'failed_checks':[k for k,v in checks.items() if not v],'risk_tags':tags}
    report['risk_confirmation']={'version':VERSION,'evaluated_at':now.isoformat(),'confidence_role':'advisory',
                                 'model_confidence':policy['model_confidence'],'sides':sides,
                                 'note':'实时检查通过仅表示当前条件满足，不表示模型担忧已消失或保证盈利；组合检查在通知前完成。'}
    # Existing exits/protective notices never depend on entry authorization.
    kept=[]
    for event in report['events']:
        if event['kind'] not in ('BUY_T','SELL_T'):
            kept.append(event);continue
        side='long' if event['kind']=='BUY_T' else 'short'
        if sides[side]['technical_ready']:
            event['risk_policy_version']=VERSION;kept.append(event)
        else:report['entry_rejection']='实时风险确认未通过：'+'、'.join(LABELS[k] for k in sides[side]['failed_checks'])
    report['events']=kept
    return report

def confirm_portfolio(report,guard):
    confirmation=report.get('risk_confirmation')
    if not confirmation:return
    for side,item in confirmation['sides'].items():
        passed=bool(guard and guard.get('allowed') and side in guard.get('allowed_sides',[]))
        item['checks']['portfolio']=passed
        item['portfolio_status']='passed' if passed else 'blocked'
        item['entry_ready']=item['technical_ready'] and passed
        item['failed_checks']=[k for k,v in item['checks'].items() if not v]
    report['events']=[e for e in report['events'] if e['kind'] not in ('BUY_T','SELL_T') or
                      confirmation['sides']['long' if e['kind']=='BUY_T' else 'short']['entry_ready']]
    for event in report['events']:
        if event['kind'] in ('BUY_T','SELL_T'):
            side='long' if event['kind']=='BUY_T' else 'short'
            event['risk_confirmation']={'version':VERSION,'evaluated_at':confirmation['evaluated_at'],'side':side,
                                       'checks':dict(confirmation['sides'][side]['checks'])}


def review_summary(rows):
    confirmations=[r.get('report',{}).get('risk_confirmation') for r in rows]
    confirmations=[c for c in confirmations if c]
    failures=Counter();ready=Counter()
    for c in confirmations:
        for side,item in c['sides'].items():
            if item.get('entry_ready'):ready[side]+=1
            failures.update(side+':'+k for k in item.get('failed_checks',[]))
    return {'version':VERSION,'evaluated_samples':len(confirmations),'ready_samples':dict(ready),
            'failed_check_counts':dict(failures),'note':'统计为轮询样本，不是独立交易次数或胜率；原始逐项风险判断随每轮评估留档。'}


def enforce_delivery(report,cfg):
    if cfg.get('entry_risk_policy',{}).get('version')!=VERSION:return
    confirmation=report.get('risk_confirmation',{})
    kept=[]
    for event in report['events']:
        if event['kind'] not in ('BUY_T','SELL_T'):
            kept.append(event);continue
        side='long' if event['kind']=='BUY_T' else 'short'
        if confirmation.get('version')==VERSION and confirmation.get('sides',{}).get(side,{}).get('entry_ready'):
            kept.append(event)
        else:report['entry_rejection']='新增通知缺少完整实时风险与组合确认，未发送'
    report['events']=kept
