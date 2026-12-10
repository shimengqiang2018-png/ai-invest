"""Current portfolio reservations calculated from confirmed fills via DB facade."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from decimal import Decimal
from copy import copy
from modules.etf_workspace import intraday_t_monitor as m

D=lambda x: Decimal(str(x))
ZERO=Decimal(0)
SLIP=Decimal('.001')

def evaluate(store,registry,cfg,markets,now,account,budgets):
    loss=ZERO;full=ZERO;remaining=ZERO;cash_reserved=ZERO;reservations=[];issues=[];seen=set();contexts=set()
    for plan in registry['plans']:
        context=store.context(plan)
        if str(context.resolve()) in contexts:continue
        contexts.add(str(context.resolve()))
        state=m.load_state(context);pc=plan['config']
        for row in state.get('history',[]):
            key=row.get('id')
            if not key or key in seen:continue
            seen.add(key)
            if row.get('round_net') is not None and row.get('at','')[:10]==now.date().isoformat():
                loss+=max(ZERO,-D(row['round_net']))
        pos=state.get('position')
        if not pos:continue
        feed=markets.get(plan['id'],({},{}))[0].get('etf')
        if not feed or not m.fresh_quote(feed,now,pc):
            issues.append(plan['id']+'：未结束T仓报价缺失或过期');continue
        side=pos['side'];q=pos['quantity'];entry=D(pos['entry']);mark=D(feed.price)
        stop=D(pc['stop_loss'] if side=='long' else pc['reverse_stop'])+(-SLIP if side=='long' else SLIP)
        exit_fee=m.commission(stop,q,pc)
        stress=max(ZERO,(entry-stop if side=='long' else stop-entry)*q)+D(pos['entry_fee'])+exit_fee
        # Current NAV already includes entry fees and mark-to-market changes.
        future=max(ZERO,(mark-stop if side=='long' else stop-mark)*q)+exit_fee
        reserve=ZERO
        if side=='short':
            if feed.ask is None or feed.ask<=0:issues.append(plan['id']+'：未结束反T仓缺少卖一回补报价')
            else:
                worst=max(D(feed.ask)+SLIP,stop);reserve=worst*q+m.commission(worst,q,pc)
        if (side=='long' and mark<=D(pc['stop_loss'])) or (side=='short' and mark>=D(pc['reverse_stop'])):
            issues.append(plan['id']+'：已有T仓触及硬止损，先处理退出')
        full+=stress;remaining+=future;cash_reserved+=reserve
        reservations.append({'plan_id':plan['id'],'side':side,'quantity':q,'full_stress':str(stress),'remaining_stress':str(future),'buyback_cash':str(reserve)})
    daily=max(ZERO,D(budgets['daily_t_risk_budget'])-loss-full)
    floor=max(ZERO,D(budgets['remaining_loss_budget'])-remaining)
    count=max(1,sum(p['quantity']>0 for p in account['holdings']))
    share=max(ZERO,(D(budgets['daily_t_risk_budget'])-loss)/count)
    cap=min(daily,floor,share);cash=max(ZERO,D(account['cash'])-cash_reserved)
    holding=next((h for h in account['holdings'] if h['symbol']==cfg['symbol']),None)
    candidates=[(p,markets.get(p['id'],({},{}))[0].get('etf')) for p in registry['plans'] if p['config']['symbol']==cfg['symbol']]
    candidates.sort(key=lambda item:item[0]['config']!=cfg)
    feed=next((f for _,f in candidates if f and m.fresh_quote(f,now,cfg)),None)
    sides={};q=cfg['trade_quantity']
    for side in ('long','short'):
        checks={'configured':side in cfg.get('allowed_entry_sides',['long','short']),'holding':bool(holding and holding['quantity']>=q),'reservations_valid':not issues}
        quality={};needed=None;stress=None
        if feed:
            # Legacy standalone fixtures may have no book; production always enables the book gate.
            book=feed
            if not cfg.get('execution_quality_gate') and (book.bid is None or book.ask is None):
                book=copy(feed);book.bid=book.price;book.ask=book.price
            quality=m.execution_quality(book,cfg,side)
            if quality.get('stress_loss') is not None:
                stress=D(quality['stress_loss']);entry=D(quality['estimated_entry']);entry_fee=m.commission(entry,q,cfg)
                if side=='long':needed=entry*q+entry_fee;cash_ok=needed<=cash
                else:
                    worst=max(D(book.ask)+SLIP,D(cfg['reverse_stop'])+SLIP)
                    needed=worst*q+m.commission(worst,q,cfg);cash_ok=needed<=cash+entry*q-entry_fee
                checks.update(book_valid=True,daily_budget=stress<=daily,nav_floor=stress<=floor,asset_budget=stress<=share,cash=cash_ok)
            else:checks['book_valid']=False
        else:checks['book_valid']=False
        sides[side]={'passed':all(checks.values()),'checks':checks,'stress_loss':str(stress) if stress is not None else None,'cash_required':str(needed) if needed is not None else None,
                     'failed_checks':[k for k,v in checks.items() if not v]}
    allowed=[s for s,v in sides.items() if v['passed']]
    labels={'configured':'计划方向','holding':'可用底仓','reservations_valid':'已有T仓风险核算','book_valid':'有效盘口','daily_budget':'当日剩余风险额度','nav_floor':'账户剩余亏损额度','asset_budget':'标的风险额度','cash':'扣除反T回补预留后的现金'}
    return {'allowed':bool(allowed),'allowed_sides':allowed,'reason':'实时资金、底仓及新增压力损失校验通过' if allowed else '实时组合风控未通过：'+('；'.join(issues) if issues else '、'.join(('正T' if s=='long' else '反T')+':'+','.join(labels[k] for k in v['failed_checks']) for s,v in sides.items())),
            'risk_budget':{'version':'live-reservation-v1','realized_losses_today':str(loss),'open_full_stress':str(full),'open_remaining_stress':str(remaining),'short_cash_reserved':str(cash_reserved),
                           'daily_available':str(daily),'nav_available':str(floor),'asset_share':str(share),'candidate_cap':str(cap),'open_positions':reservations,'issues':issues,'sides':sides}}
