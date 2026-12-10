"""Forward paper ledger using subsequent observed executable-side quotes.

The caller persists the returned state and passes it into the next session.
This ledger models quotes and adverse slippage, never broker executions.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from copy import deepcopy
from datetime import datetime
from decimal import Decimal,InvalidOperation
import re

from modules.etf_workspace import daily_plan_data as calendar
from modules.etf_workspace.research import etf_scenario_validation as execution
from modules.etf_workspace.intraday_t_observer import VERSION,CN,MAXIMUM_QUANTITY

D=lambda value:Decimal(str(value))
SLIP=D('.001')


def positive(value):
    try:return D(value).is_finite() and D(value)>0
    except (InvalidOperation,ValueError,TypeError):return False


def valid_symbol(value):
    return isinstance(value,str) and re.fullmatch(r'(?:sh5|sz1)[0-9]{5}',value) is not None


def validate_identity(state,row):
    if state.get('version')!=VERSION:raise ValueError('Paper state version mismatch')
    symbol=row.get('symbol')
    if not valid_symbol(symbol):raise ValueError('Paper observation requires a valid ETF symbol')
    if state.get('symbol') is not None and state['symbol']!=symbol:
        raise ValueError('Paper observation symbol differs from persisted ledger identity')
    for key in ('position','pending_candidate'):
        value=state.get(key)
        if value:
            if value.get('symbol')!=symbol:raise ValueError('Paper '+key+' symbol mismatch')
            if value.get('version',VERSION)!=VERSION:raise ValueError('Paper '+key+' version mismatch')
            candidate=value.get('candidate')
            if candidate and candidate.get('symbol')!=symbol:raise ValueError('Pending candidate symbol mismatch')
    observation=row.get('report',{}).get('intraday_observer',{})
    for key in ('candidates','historical_candidates'):
        values=observation.get(key,[])
        if not isinstance(values,list):raise ValueError('Paper candidate collection is invalid')
        for candidate in values:
            if not isinstance(candidate,dict) or candidate.get('symbol')!=symbol:
                raise ValueError('Paper candidate symbol mismatch')
    state['symbol']=symbol


def entry_context(row):
    observation=row.get('report',{}).get('intraday_observer')
    if (not isinstance(observation,dict) or observation.get('version')!=VERSION
            or observation.get('mode')!='research_observation' or observation.get('actionable') is not False):
        return None,'invalid_observer_envelope'
    joint=observation.get('joint_budget')
    if not isinstance(joint,dict) or not isinstance(joint.get('guards'),list):
        return None,'missing_or_invalid_joint_budget'
    for key in ('available_cash_ceiling','risk_limit_yuan'):
        value=joint.get(key)
        try:
            if isinstance(value,bool) or not D(value).is_finite() or D(value)<0:
                return None,'invalid_joint_'+key
        except (InvalidOperation,ValueError,TypeError):return None,'invalid_joint_'+key
    base=joint.get('available_base_quantity')
    if type(base) is not int or base<0 or base%100:return None,'invalid_joint_available_base_quantity'
    return joint,'current_joint_guard' if joint['guards'] else None


def snapshot(row):
    now=datetime.fromisoformat(row['at'])
    if now.tzinfo is None:raise ValueError('Observation timezone is required')
    now=now.astimezone(CN)
    feed=row.get('feeds',{}).get('etf',{})
    if not positive(feed.get('bid')) or not positive(feed.get('ask')):return now,None,'missing_valid_book'
    bid,ask=D(feed['bid']),D(feed['ask'])
    if bid>ask:return now,None,'crossed_book'
    quote=datetime.fromisoformat(feed['quote_at'])
    if quote.tzinfo is None:raise ValueError('Quote timezone is required')
    quote=quote.astimezone(CN)
    age=(now-quote).total_seconds()
    if age<0 or age>120 or quote.date()!=now.date():return now,None,'stale_or_future_quote'
    clock=now.strftime('%H:%M')
    if not calendar.trading_day(now.date()) or not ('09:30'<=clock<'11:30' or '13:00'<=clock<'15:00'):
        return now,None,'outside_executable_session'
    return now,{'bid':bid,'ask':ask,'quote_at':quote},None


def review(rows,previous_position=None):
    previous=deepcopy(previous_position or {})
    if 'cash_balance' in previous:
        state=previous
    else:
        position=previous or None
        cash=D(3750)
        if position:
            principal=D(position['entry'])*position['quantity']
            cash+=-principal-D(position['entry_fee']) if position['side']=='long' else principal-D(position['entry_fee'])
        state={'position':position,'cash_balance':str(cash),'capital_ceiling':'3750',
               'version':VERSION,'symbol':position.get('symbol') if position else None,
               'blocked_days':[],'seen_candidate_ids':[]}
    if state.get('version')!=VERSION:raise ValueError('Paper state version mismatch')
    state.setdefault('pending_candidate',None)
    state.setdefault('seen_candidate_ids',[])
    state.setdefault('blocked_days',[])
    state.setdefault('daily_ledgers',{})
    cash=D(state['cash_balance']);position=state.get('position');pending=state.get('pending_candidate')
    completed=[];skipped=[];last_book=None
    blocked=set(state['blocked_days']);seen=set(state['seen_candidate_ids'])
    for row in sorted(rows,key=lambda item:item['at']):
        validate_identity(state,row)
        at=row.get('at')
        if state.get('last_observation_at') and at<=state['last_observation_at']:continue
        state['last_observation_at']=at
        try:now,book,error=snapshot(row)
        except (ValueError,KeyError,TypeError):
            skipped.append({'at':at,'reason':'invalid_observation_or_calendar'});continue
        day=now.date().isoformat()
        state['current_day']=day
        ledger=state['daily_ledgers'].setdefault(day,{'trades':[],'fees':'0'})
        if error:
            skipped.append({'at':at,'reason':error});continue
        last_book=book
        if position:
            side=position['side'];direction=1 if side=='long' else -1
            raw=book['bid'] if side=='long' else book['ask']
            cross=day>position['day']
            stop_hit=raw<=D(position['stop']) if side=='long' else raw>=D(position['stop'])
            target_hit=raw>=D(position['target']) if side=='long' else raw<=D(position['target'])
            if book['quote_at']>=datetime.fromisoformat(position['entry_at']) and (cross or stop_hit or target_hit or now.strftime('%H:%M')>='14:45'):
                price=raw-SLIP*direction;q=position['quantity'];fee=execution.fee(price,q)
                cash+=price*q-fee if side=='long' else -price*q-fee
                ledger['fees']=str(D(ledger['fees'])+fee)
                net=(price-D(position['entry']))*q*direction-D(position['entry_fee'])-fee
                reason='cross_session_first_observed_quote_exit' if cross else 'stop' if stop_hit else 'target' if target_hit else 'time_exit_observed_quote'
                completed.append({**position,'exit_at':at,'exit_quote_at':book['quote_at'].isoformat(),
                                  'exit':str(price),'exit_reason':reason,'net':str(net),
                                  'fees':str(D(position['entry_fee'])+fee),'mode':'paper_observation'})
                ledger['trades'].append(deepcopy(completed[-1]))
                state['round_completed_day']=day
                blocked.add(day);position=None;pending=None
            continue
        if pending:
            elapsed=(now-datetime.fromisoformat(pending['seen_at'])).total_seconds()
            # Entry needs a quote strictly newer than the quote first observed with
            # the candidate. A later poll returning the same quote_at is not a new
            # executable observation, even though the polling clock advanced.
            # Old pending states without seen_quote_at fall back to the candidate's
            # observation time, which is conservative (equal quotes still rejected).
            seen_at=datetime.fromisoformat(pending['seen_at'])
            seen_quote=datetime.fromisoformat(pending.get('seen_quote_at') or pending['seen_at'])
            # The executable quote must be strictly newer than both the first
            # observation of the candidate and the quote observed with it.
            # Otherwise a quote from before the candidate was seen (for example
            # 10:05:10 after the candidate appeared at 10:05:30) could enter.
            executable_after=max(seen_at,seen_quote)
            if day!=pending['day'] or elapsed>300 or now.strftime('%H:%M')>='14:20':
                skipped.append({'at':at,'id':pending['id'],'reason':'pending_candidate_expired'});pending=None
            elif book['quote_at']>executable_after and at>pending['seen_at']:
                joint,error=entry_context(row)
                if error:
                    skipped.append({'at':at,'id':pending['id'],'reason':error,
                                    'guards':list(joint.get('guards',[])) if joint else []})
                    pending=None;continue
                candidate=pending['candidate'];side=candidate['side'];direction=1 if side=='long' else -1
                raw=book['ask'] if side=='long' else book['bid'];entry=raw+SLIP*direction
                stop,target=D(candidate['stop']),D(candidate['target'])
                inside=stop<raw<target and stop<entry<target if side=='long' else target<raw<stop and target<entry<stop
                if not inside:
                    skipped.append({'at':at,'id':pending['id'],'reason':'next_quote_crossed_structure'});pending=None;continue
                available=min(D(3750),cash,D(candidate['available_cash_ceiling']),D(joint['available_cash_ceiling']))
                cap=min(MAXIMUM_QUANTITY,int(candidate['quantity']))
                policy={**execution.POLICY,'maximum_quantity':cap,'cash_limit_yuan':str(max(D(0),available)),
                        'risk_limit_yuan':str(min(D(95),D(joint['risk_limit_yuan'])))}
                base=min(int(candidate['available_base_quantity']),joint['available_base_quantity'])
                q,risk=execution.size_trade(entry,stop,side,base,SLIP,policy)
                target_fill=target-SLIP*direction
                reward=(target_fill-entry)*q*direction-execution.fee(entry,q)-execution.fee(target_fill,q) if q else D(0)
                if not q or reward<=0:
                    skipped.append({'at':at,'id':pending['id'],'reason':'next_quote_cash_inventory_risk_or_net_target'});pending=None;continue
                fee=execution.fee(entry,q);cash+=-entry*q-fee if side=='long' else entry*q-fee
                ledger['fees']=str(D(ledger['fees'])+fee)
                position={'id':pending['id'],'symbol':pending['symbol'],'version':VERSION,'side':side,
                          'day':day,'entry_at':at,'entry_quote_at':book['quote_at'].isoformat(),'entry':str(entry),
                          'entry_fee':str(fee),'quantity':q,'stop':str(stop),'target':str(target),'risk':str(risk)}
                blocked.add(day);pending=None;continue
        if day in blocked:continue
        observation=row.get('report',{}).get('intraday_observer',{})
        joint,error=entry_context(row)
        if error:
            if observation.get('candidates'):skipped.append({'at':at,'reason':error})
            continue
        for candidate in observation.get('candidates',[]):
            if not candidate.get('eligible_for_paper_observation') or candidate.get('id') in seen:continue
            identifier=candidate['id'];seen.add(identifier)
            if now.strftime('%H:%M')>='14:20':
                skipped.append({'at':at,'id':identifier,'reason':'entry_window_closed'});continue
            pending={'id':identifier,'day':day,'seen_at':at,'seen_quote_at':book['quote_at'].isoformat(),
                     'symbol':row.get('symbol',candidate.get('symbol')),'candidate':deepcopy(candidate)}
            break
    marked=None
    if position and last_book:
        direction=1 if position['side']=='long' else -1
        raw=last_book['bid'] if direction==1 else last_book['ask']
        price=raw-SLIP*direction;q=position['quantity']
        marked=str((price-D(position['entry']))*q*direction-D(position['entry_fee'])-execution.fee(price,q))
    state.update(position=position,cash_balance=str(cash),pending_candidate=pending,
                 blocked_days=sorted(blocked),seen_candidate_ids=sorted(seen),version=VERSION)
    daily=state['daily_ledgers'].get(state.get('current_day'),{'trades':[],'fees':'0'})
    return {'mode':'paper_observation','version':VERSION,'paper_trades':daily['trades'],'position':position,'state':state,
            'net':str(sum((D(trade['net']) for trade in daily['trades']),D(0))), 'fees':daily['fees'],
            'completed_rounds':len(daily['trades']),'unresolved_count':int(position is not None),'marked_net':marked,
            'mark_at':last_book['quote_at'].isoformat() if last_book else None,'skipped':skipped,
            'fill_assumption':'Subsequent fresh observed ask/bid plus adverse0.001; no intrabar extrema, queue, or broker fills.'}
