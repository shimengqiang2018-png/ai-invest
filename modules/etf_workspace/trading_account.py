"""Account snapshot + projection of confirmed fills; signals never change balances."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import copy
from datetime import datetime
from decimal import Decimal
import math
import re
from pathlib import Path
from modules.etf_workspace import intraday_t_monitor as monitor


def money(value):
    result=Decimal(str(value))
    if not result.is_finite() or result<0:
        raise ValueError('金额必须是有限非负数')
    return result


def validate_account(a):
    for key in ('cash','other_assets','initial_capital'):
        money(a[key])
    if not 0<float(a['max_loss_fraction'])<=.2 or not math.isfinite(float(a['max_loss_fraction'])):
        raise ValueError('整体亏损额度须在0—20%之间')
    if money(a['initial_capital'])<=0 or not isinstance(a['holdings'],list) or len(a['holdings'])>20:
        raise ValueError('需要有效本金及不超过20个持仓')
    seen=set()
    for p in a['holdings']:
        if not re.fullmatch(r'(sh5\d{5}|sz1\d{5})',p['symbol']) or p['symbol'] in seen:
            raise ValueError('ETF代码无效或重复')
        seen.add(p['symbol'])
        if type(p['quantity']) is not int or p['quantity']<0 or p['quantity']%100:
            raise ValueError('持仓须为100的非负整数倍')
        if not isinstance(p['name'],str) or not 1<=len(p['name'])<=40:
            raise ValueError('标的名称无效')
        if money(p['cost'])<=0 or money(p['last_price'])<=0:
            raise ValueError('成本与参考价格须大于0')
        available=p.get('available_quantity')
        if available is not None and (type(available) is not int or available<0 or available>p['quantity'] or available%100):
            raise ValueError('可卖份额须为持仓范围内的100份整数倍')
    return a


def all_fills(store, data):
    seen=set()
    for plan in data['plans']:
        state=monitor.load_state(store.context(plan))  # caller holds registry lock; atomic JSON reads
        for r in state.get('history',[]):
            if r.get('id') not in seen and r.get('action') in ('buy','sell'):
                seen.add(r['id']);yield plan['config']['symbol'],r


def save_account(store, payload):
    a=validate_account(copy.deepcopy(payload['account']))
    with monitor.locked(store.runtime):
        data=store._read();old=data.get('account')
        if old and payload.get('revision')!=old['revision']:
            raise ValueError('账户已更新，请刷新后核对')
        # Do not rebase quantities in the middle of a T round.
        if any(monitor.load_state(store.context(p)).get('position') for p in data['plans']):
            raise ValueError('存在未结束T仓，先完成回转再校准账户')
        a.update(revision=old['revision']+1 if old else 1, confirmed_at=datetime.now(monitor.CN).isoformat(),
                 ledger_baseline=[r['id'] for _,r in all_fills(store,data)])
        data['account']=a;store._save(data)
        return account_view(store,data)


def account_view(store, data=None):
    if data is None:
        with monitor.locked(store.runtime):return account_view(store,store._read())
    if not data.get('account'):
        return None
    return project_account(data['account'],all_fills(store,data))


def project_account(snapshot,fills):
    a=copy.deepcopy(snapshot);cash=money(a['cash']);quantities={p['symbol']:p['quantity'] for p in a['holdings']};excluded=set(a['ledger_baseline'])
    count=0;new_assets={};pending=0;new_costs={}
    snapshot_symbols=set(quantities)
    for symbol,r in sorted(fills,key=lambda item:item[1].get('at','')):
        if r['id'] in excluded:continue
        sign=1 if r['action']=='buy' else -1
        cash-=sign*Decimal(str(r['price']))*r['quantity']+Decimal(str(r['fee']))
        before=quantities.get(symbol,0)
        quantities[symbol]=before+sign*r['quantity'];count+=1
        pending+=bool(r.get('pending_reconciliation'))
        if r.get('purpose')=='portfolio_rebalance':
            new_assets[symbol]=r
            if symbol not in snapshot_symbols:
                basis=new_costs.get(symbol,Decimal(0))
                if sign>0:basis+=Decimal(str(r['price']))*r['quantity']+Decimal(str(r['fee']))
                elif before>0:basis*=Decimal(quantities[symbol])/before
                new_costs[symbol]=basis
    for p in a['holdings']:p['quantity']=quantities.pop(p['symbol'])
    for symbol,quantity in quantities.items():
        record=new_assets.get(symbol)
        if not record:raise ValueError('成交涉及账户档案外标的，请先核对持仓档案')
        a['holdings'].append({'symbol':symbol,'name':record.get('name',symbol),'quantity':quantity,
                              'cost':str(new_costs.get(symbol,Decimal(0))/quantity) if quantity>0 else record['price'],
                              'last_price':record['price']})
    if cash<0 or any(p['quantity']<0 for p in a['holdings']):
        raise ValueError('成交投影出现负现金或负持仓，请校准实际账户')
    a['cash']=str(cash);a['projected_fills']=count
    a['pending_reconciliation_count']=pending
    a['nav_floor']=str(money(a['initial_capital'])*(1-Decimal(str(a['max_loss_fraction']))))
    a.pop('ledger_baseline',None)
    return a


def sellable_quantities(store,data,now):
    """T+1 availability keeps same-day acquisitions locked across rebasing.

    ``sh512880`` is the only symbol whose brokerage sellable quantity is
    confirmed separately. A value of ``None`` means the account was confirmed
    today but ``available_quantity`` was not recorded: the quantity is unknown,
    not zero. Callers must keep the sell/paper protection and report missing
    data explicitly. An integer (including 0) is a known fact.
    """
    account=account_view(store,data)
    snapshot=data.get('account',{})
    day=now.date().isoformat()
    baseline=set(snapshot.get('ledger_baseline',[]))
    known_buys={};post_sells={}
    for symbol,record in all_fills(store,data):
        if record.get('at','')[:10]!=day:continue
        if record['action']=='buy':known_buys[symbol]=known_buys.get(symbol,0)+record['quantity']
        elif record['id'] not in baseline:post_sells[symbol]=post_sells.get(symbol,0)+record['quantity']
    originals={p['symbol']:p for p in snapshot.get('holdings',[])}
    result={}
    for holding in account['holdings']:
        symbol=holding['symbol'];quantity=holding['quantity']
        if symbol not in ('sh512880','sz159915'):
            result[symbol]=quantity
            continue
        if snapshot.get('confirmed_at','')[:10]<day:
            available=quantity-known_buys.get(symbol,0)
        else:
            original=originals.get(symbol)
            if original is None:
                # Acquired after the confirmation snapshot: all of it came from
                # same-day buys, so zero is a known T+1 fact.
                available=0
            elif original.get('available_quantity') is None:
                # Absent and explicit null both mean unknown; explicit 0 is a fact.
                result[symbol]=None
                continue
            else:
                available=original['available_quantity']-post_sells.get(symbol,0)
        result[symbol]=max(0,min(quantity-known_buys.get(symbol,0),available))
    return result


def validate_pending_state(db,context,state):
    """Check proposed facts before persistence; caller holds the workspace lock."""
    data=db.workspace()
    if not data.get('account'):return
    def proposed_fills():
        seen=set()
        for plan in data['plans']:
            path=db.runtime if plan.get('legacy_runtime') else db.runtime/'plan-runs'/plan['id']
            proposed=state if path.resolve()==Path(context).resolve() else (db.read_state(path) or {})
            for row in proposed.get('history',[]):
                if row.get('id') not in seen and row.get('action') in ('buy','sell'):
                    seen.add(row['id']);yield plan['config']['symbol'],row
    project_account(data['account'],proposed_fills())


def nav_and_budget(account, prices):
    nav=money(account['cash'])+money(account['other_assets'])
    for p in account['holdings']:
        if p['quantity']:
            nav+=Decimal(str(prices[p['symbol']]))*p['quantity']
    remaining=nav-Decimal(account['nav_floor'])
    daily=max(Decimal(0),min(Decimal(account['initial_capital'])*Decimal('.005'), remaining*Decimal('.05')))
    return {'nav':str(nav),'floor':account['nav_floor'],'remaining_loss_budget':str(remaining),'daily_t_risk_budget':str(daily)}
