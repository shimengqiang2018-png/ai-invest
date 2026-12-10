"""Joint-budget observations stored through the existing database facade."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from decimal import Decimal

from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import intraday_t_observer as observer
from modules.etf_workspace.portfolio_signal_policy import remaining_allocation
from modules.etf_workspace.trading_account import account_view, sellable_quantities
from modules.etf_workspace import intraday_t_paper


def attach(store,registry,plan,report,feed,now):
    cfg=plan['config']
    metadata=cfg.get('intraday_observer')
    if not metadata:return {}
    selected=observer.entry_enabled(cfg['symbol'],metadata)
    account=account_view(store,registry)
    reserved_cash=Decimal(0);reserved_quantity=0;open_t=False;realized_loss=Decimal(0)
    for item in registry['plans']:
        state=monitor.load_state(store.context(item))
        open_t=open_t or bool(state.get('position'))
        realized_loss+=sum((max(Decimal(0),-Decimal(r['round_net'])) for r in state.get('history',[])
                            if r.get('round_net') is not None and r.get('at','')[:10]==now.date().isoformat()),Decimal(0))
        other=item['config']
        if other.get('portfolio_policy') and other['plan_date']==now.date().isoformat() and item['status']=='published':
            allocation=remaining_allocation(other,state)
            if allocation['action']=='buy':reserved_cash+=Decimal(allocation['remaining_cash_budget'])
            if allocation['action']=='sell' and other['symbol']==cfg['symbol']:
                reserved_quantity+=allocation['forecast_remaining_quantity']
    holdings={p['symbol']:dict(p) for p in account['holdings']}
    available=sellable_quantities(store,registry,now)
    for symbol,holding in holdings.items():holding['available_quantity']=available.get(symbol,0)
    own_sellable=available.get(cfg['symbol'],0)
    sellable_status='missing' if own_sellable is None else 'zero' if own_sellable==0 else 'available'
    account={**account,'holdings':list(holdings.values())}
    participants=max(1,sum(bool(p['config'].get('intraday_observer')) and
                            observer.entry_enabled(p['config']['symbol'],p['config']['intraday_observer']) for p in registry['plans']
                            if p['config']['plan_date']==cfg['plan_date'] and p['status']=='published'))
    free_cash=max(Decimal(0),Decimal(account['cash'])-reserved_cash)
    cash_share=min(Decimal(metadata['cash_limit_yuan']),free_cash/participants) if selected else Decimal(0)
    risk=report.get('portfolio_risk',{})
    remaining=Decimal(risk.get('remaining_loss_budget','0'))
    daily=max(Decimal(0),min(Decimal(account['initial_capital'])*Decimal('.005'),remaining*Decimal('.05'))-realized_loss)
    risk_share=min(Decimal(metadata['risk_limit_yuan']),daily/participants) if selected else Decimal(0)
    dynamic={**metadata,'cash_limit_yuan':str(cash_share),'risk_limit_yuan':str(risk_share)}
    result=observer.assess(dynamic,feed,now,account,reserved_cash=reserved_cash,reserved_quantity=reserved_quantity)
    result['actionable']=False
    risk=report.get('portfolio_risk',{})
    guards=[]
    if not selected:guards.append('instrument_not_selected_for_T')
    if selected:
        other_symbols={item['config']['symbol'] for item in registry['plans']}-{cfg['symbol']}
        for symbol in other_symbols:
            path=store.runtime/'research-forward'/'t-paper'/observer.VERSION/symbol/'state.json'
            saved=monitor.storage.read_document(path,{})
            if (saved.get('state') or {}).get('position'):
                guards.append('other_paper_position_winding_down')
                break
    if risk.get('status')!='ready':guards.append('account_NAV_unverifiable')
    elif Decimal(risk['nav'])<=Decimal(risk['floor']):guards.append('account_floor_reached')
    if account.get('pending_reconciliation_count'):guards.append('account_fills_pending_reconciliation')
    if open_t:guards.append('actual_T_position_still_open')
    if account.get('revision')!=cfg['allocation']['account_revision']:guards.append('account_revision_changed')
    if sellable_status=='missing':guards.append('sellable_quantity_missing')
    base_quantity=0 if own_sellable is None else max(0,own_sellable-reserved_quantity)
    result['joint_budget']={'reserved_core_cash':str(reserved_cash),'reserved_core_quantity':reserved_quantity,
                            'account_revision':account['revision'],'guards':guards,'actual_cash_unchanged':True,
                            'participants':participants,'available_cash_ceiling':str(cash_share),
                            'risk_limit_yuan':str(risk_share),'available_quantity_status':sellable_status,
                            'available_base_quantity':base_quantity}
    result['rejections'].extend(guards)
    for candidate in result['candidates']:
        if guards:
            candidate['eligible_for_paper_observation']=False
            candidate['rejections'].extend(guards)
    context=store.context(plan)
    path=context/'intraday-observer'/f'{now.date()}.json'
    ledger=monitor.storage.read_document(path,{'version':observer.VERSION,'date':now.date().isoformat(),'candidates':[]})
    seen={item['id'] for item in ledger['candidates']}
    for candidate in result['candidates']:
        if candidate['id'] not in seen:
            ledger['candidates'].append({**candidate,'first_observed_at':now.isoformat(),
                                         'first_quote_at':result.get('quote_at')});seen.add(candidate['id'])
    ledger.update(last_at=now.isoformat(),last_status=result['status'],last_rejections=result['rejections'],joint_budget=result['joint_budget'])
    result['unique_candidates_observed']=len(ledger['candidates'])
    paper_path=store.runtime/'research-forward'/'t-paper'/observer.VERSION/cfg['symbol']/'state.json'
    prior=monitor.storage.read_document(paper_path,{})
    if prior and (prior.get('symbol')!=cfg['symbol'] or prior.get('version')!=observer.VERSION):
        raise ValueError('纸面账本标的或策略版本不匹配')
    quote={'price':feed.price,'bid':feed.bid,'ask':feed.ask,'quote_at':feed.quote_at.isoformat()} if feed else {}
    start_path=context/'intraday-observer'/'paper-start-state.json'
    start=monitor.storage.read_document(start_path)
    documents={path:ledger}
    if start is None:
        documents[start_path]={'state':prior.get('state'),'at':now.isoformat(),'symbol':cfg['symbol'],'version':observer.VERSION}
    paper=intraday_t_paper.review([{'at':now.isoformat(),'symbol':cfg['symbol'],
                                    'report':{'intraday_observer':result},'feeds':{'etf':quote}}],prior.get('state'))
    documents.update({paper_path:{'symbol':cfg['symbol'],'version':observer.VERSION,
                                                 'state':paper['state'],'at':now.isoformat()},
                                     context/'intraday-observer'/'paper-state.json':{'symbol':cfg['symbol'],'version':observer.VERSION,'state':paper['state'],'at':now.isoformat()},
                                     context/'intraday-observer'/f'{now.date()}-paper.json':paper})
    result['paper']={key:value for key,value in paper.items() if key!='state'}
    report['intraday_observer']=result
    return documents
