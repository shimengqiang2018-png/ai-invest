"""Decision evidence and real-time portfolio checks; no fills are inferred from signals."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from datetime import datetime
from decimal import Decimal
import json
from modules.etf_workspace.signal_research import POLICY,SOURCES
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace.trading_account import account_view, nav_and_budget
from modules.etf_workspace.daily_plan_generator import load_report


def live_guard(store, registry, cfg, markets, now):
    account=account_view(store,registry)
    if not account:return None # backwards-compatible standalone monitors
    generated=load_report(store.runtime,now.date())
    if generated.get('status')!='complete' or generated.get('analysis_id')!=cfg.get('analysis_id'):
        return {'allowed':False,'reason':'当日盘前自动分析尚未成功完成或计划不属于该次分析'}
    if account['revision']!=generated.get('account',{}).get('revision'):
        return {'allowed':False,'reason':'账户档案已校准，原盘前计划需重新分析'}
    quotes={}
    for p in registry['plans']:
        feeds,_=markets.get(p['id'],({},{}));feed=feeds.get('etf')
        if feed and monitor.fresh_quote(feed,now,cfg):quotes[p['config']['symbol']]=feed.price
    missing=[{'symbol':p['symbol'],'name':p.get('name',p['symbol'])} for p in account['holdings'] if p['quantity'] and p['symbol'] not in quotes]
    if missing:
        return {'allowed':False,'category':'portfolio_quotes_missing','missing_holdings':missing,
                'reason':'持仓报价缺失或过期：'+ '、'.join(p['name']+' '+p['symbol'] for p in missing)+'；无法实时核算组合净值，暂停新增入场'}
    budgets=nav_and_budget(account,quotes)
    available=Decimal(account['cash']);quantity=cfg['trade_quantity'];price=Decimal(str(quotes[cfg['symbol']]))
    holding=next((p for p in account['holdings'] if p['symbol']==cfg['symbol']),None)
    if cfg.get('entry_enabled') is False:
        return {'allowed':False,'category':'analysis_observe','reason':'盘前计划为观望，不新增T仓；这不是现金不足或净值越线',
                'allowed_sides':[],'cash':str(available),'budgets':budgets}
    try:
        from modules.etf_workspace.trading_risk_budget import evaluate
    except ModuleNotFoundError:
        from modules.etf_workspace.trading_risk_budget import evaluate
    result=evaluate(store,registry,cfg,markets,now,account,budgets)
    return {**result,'cash':str(available),'holding_quantity':holding['quantity'] if holding else 0,'budgets':budgets,
            'account_revision':account['revision'],'projected_fills':account['projected_fills']}



def explain(feeds,state,cfg,report,now):
    if cfg.get('portfolio_policy') and not state.get('position'):
        sources={k:{'price':f.price,'quote_at':f.quote_at.isoformat(),'source':f.source,
                    'declared_delay_seconds':f.delay_seconds} for k,f in feeds.items()}
        return {'checks':report.get('checks',{}),'reasons':report.get('reasons',[]),'source_health':sources,
                'position':None,'research_policy':{'rule_version':cfg['portfolio_policy'],'validation_status':'historical_candidate_forward_pending'},
                'decision_policy':cfg['allocation']}
    etf=feeds.get('etf');price=etf.price if etf else None;score=report.get('score');bars=etf.bars if etf else []
    if report.get('aligned_bar_at'):
        end=datetime.fromisoformat(report['aligned_bar_at']);bars=[b for b in bars if b.end<=end]
    checks={
      'etf_quote_fresh':bool(etf and monitor.fresh_quote(etf,now,cfg)),
      'buy_score':score is not None and score>=cfg['score_threshold'],
      'sell_score':score is not None and score<=-cfg['score_threshold'],
      'buy_price_zone':price is not None and cfg['buy_zone'][0]<=price<=cfg['buy_zone'][1],
      'sell_price_zone':price is not None and cfg['sell_floor']<=price<=cfg['sell_zone'][1],
      'w_bottom_confirmed':monitor.bottom_confirmed(bars),
      'm_top_failed':monitor.top_failed(bars),
      'opening_gap_valid':report['gap_check']['passed'] if report.get('gap_check') else bool(etf and etf.open and etf.previous and abs(etf.open/etf.previous-1)<=cfg['gap_limit']),
      'entry_window':'09:45'<=now.strftime('%H:%M')<'14:20',
      'plan_entry_enabled':cfg.get('entry_enabled',True),
      'execution_edge':report.get('execution_quality',{}).get('passed'),
      'allowed_sides':cfg.get('allowed_entry_sides',['long','short']),
      'references_ready':bool(report.get('score') is not None),
    }
    names={'execution_edge':'实时盘口与扣费盈亏校验','etf_quote_fresh':'ETF报价新鲜','buy_score':'正T联动评分达标','sell_score':'反T联动评分达标','buy_price_zone':'处于买入观察区','sell_price_zone':'处于反T价格区','w_bottom_confirmed':'闭合5分钟W底确认','m_top_failed':'闭合5分钟M顶失败','opening_gap_valid':'开盘跳空未超限','entry_window':'处于新入场时段','plan_entry_enabled':'盘前允许交易'}
    names['references_ready']='参照报价与共同闭合窗口有效'
    if cfg.get('entry_setup_policy')==monitor.setup_module().VERSION:
        for side,prefix in (('long','buy'),('short','sell')):
            setup=report.get('entry_setup',{}).get(side,{})
            checks[prefix+'_price_zone']=setup.get('zone_touched',False)
            checks[prefix+'_execution_band']=setup.get('price_accepted',False)
            names[prefix+'_price_zone']='形态内触及'+('买入' if side=='long' else '卖出')+'观察区'
            names[prefix+'_execution_band']='实时价格仍处于'+('突破' if side=='long' else '跌破')+'确认范围'

    if cfg.get('wyckoff_policy')==monitor.wyckoff.VERSION:
        pv=report.get('wyckoff',{})
        checks['own_long_context']=pv.get('entry_allowed',{}).get('long',False)
        checks['own_short_context']=pv.get('entry_allowed',{}).get('short',False)
        names.update(own_long_context='标的自身量价允许正T',own_short_context='标的自身量价允许反T')
    if cfg.get('weekly_direction') is not None:
        checks['weekly_long']='long' in cfg['weekly_direction']['allowed_entry_sides']
        checks['weekly_short']='short' in cfg['weekly_direction']['allowed_entry_sides']
        names.update(weekly_long='已完成周线允许正T方向',weekly_short='已完成周线允许反T方向')
    reasons=[{'condition':k,'label':names[k],'passed':v} for k,v in checks.items() if k in names]
    sources={k:{'price':f.price,'quote_at':f.quote_at.isoformat(),'source':f.source,'declared_delay_seconds':f.delay_seconds,
                'last_closed_bar':f.bars[-1].end.isoformat() if f.bars else None} for k,f in feeds.items()}
    return {'checks':checks,'reasons':reasons,'source_health':sources,'position':state.get('position'),'validation_status':'trial_not_established','research_policy':{**POLICY,'rule_version':cfg.get('rule_version',POLICY['rule_version'])},
            'reference_policy':{'primary':cfg.get('primary_reference','chinext'),'references':monitor.reference_specs(cfg),'weights':cfg['weights'],'signs':cfg.get('reference_signs',{}),'validation':cfg.get('reference_validation',{}),'status':'trial_not_established'},'research_source_ids':list(SOURCES),
            'research_features':{'vwap':etf.vwap if etf else None,'above_vwap':price>etf.vwap if etf and etf.vwap else None,
                                 'note':'VWAP作为观察特征留档，尚未验证，不作为新增买卖门槛'}}


def archive_evaluation(runtime,cfg,report,feeds,state,now,documents=None):
    evidence=explain(feeds,state,cfg,report,now);report.update(evidence)
    if cfg.get('premium_observation_enabled'):
        try:
            from modules.etf_workspace.market_context import premium_observation
        except ModuleNotFoundError:
            from modules.etf_workspace.market_context import premium_observation
        etf=feeds.get('etf')
        previous=monitor.storage.read_journal(runtime/'evaluations'/f'{now.date()}.jsonl',limit=120)
        report['premium_context']=premium_observation(etf.valuation if etf else None,previous,now,cfg['quote_max_age_seconds'])
    record={'at':now.isoformat(),'symbol':cfg['symbol'],'config':cfg,'report':report,
            'feeds':{k:{'price':f.price,'quote_at':f.quote_at.isoformat(),'source':f.source,'open':f.open,'previous':f.previous,'delay_seconds':f.delay_seconds,'bid':f.bid,'ask':f.ask,'vwap':f.vwap,'valuation':f.valuation,
                         'bars':[{'at':b.end.isoformat(),'open':b.open,'high':b.high,'low':b.low,'close':b.close,'volume':b.volume} for b in (f.bars if k=='etf' else f.bars[-18:])]} for k,f in feeds.items()}}
    monitor.storage.append_evaluation(runtime,record,documents=documents)
