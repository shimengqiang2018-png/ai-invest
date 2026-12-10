"""Causal, observation-only ORB candidates with explicit cash/inventory estimates.

No persistence, notifications or inferred broker fills. Account-wide risk and
joint reservations belong to the calling portfolio coordinator.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
from zoneinfo import ZoneInfo

from modules.etf_workspace import daily_plan_data as calendar
from modules.etf_workspace.research import etf_profit_research as research
from modules.etf_workspace.research import etf_session_opening_research as opening
from modules.etf_workspace.research import etf_scenario_validation as execution

VERSION='t-orb30-observation-v1'
MODE='research_observation'
ENABLED_SYMBOLS=frozenset({'sh513310'})
MAXIMUM_QUANTITY=1500
PROFILE_ID='sh513310-orb30-q1500-c3750-r95-v1'
D=lambda value:Decimal(str(value))
CN=ZoneInfo('Asia/Shanghai')


def entry_enabled(symbol,metadata):
    return symbol in ENABLED_SYMBOLS and metadata.get('enabled',True) is True


def preopen(symbol,daily,target):
    target=date.fromisoformat(target) if isinstance(target,str) else target
    cutoff=calendar.previous_session(target).isoformat()
    reasons=[]
    history=[row for row in daily.get('bars',[]) if row['date']<target.isoformat()]
    if len({row['date'] for row in history})!=len(history):reasons.append('duplicate_prior_daily_dates')
    if any(not valid_positive(row['close']) for row in history):reasons.append('invalid_prior_daily_close')
    feature=research.daily_features(daily,target.isoformat()) if not reasons else {'status':'invalid_history','allowed_sides':[]}
    if feature.get('cutoff')!=cutoff:reasons.append('missing_expected_prior_daily_close')
    if feature.get('status')!='ready':reasons.append('insufficient_prior_MA20_history')
    return {'version':VERSION,'mode':MODE,'symbol':symbol,'plan_date':target.isoformat(),
            'daily_cutoff':cutoff,'daily_feature':feature,
            'allowed_sides':feature.get('allowed_sides',[]) if not reasons else [],
            'opening_start':'09:30','opening_minutes':30,'confirmation':'closed_first_breakout_and_same_side_VWAP',
            'enabled':symbol in ENABLED_SYMBOLS,'profile_id':PROFILE_ID,
            'maximum_quantity':MAXIMUM_QUANTITY,'risk_limit_yuan':'95','cash_limit_yuan':'3750',
            'commission_rate':'0.00005','minimum_commission_yuan':'0.2','slippage_per_side':'0.001',
            'entry_cutoff':'14:20','time_exit':'14:45','maximum_rounds':1,
            'quote_max_age_seconds':120,'bar_max_age_seconds':390,'close_safety_seconds':10,
            'rejections':reasons,'rule_status':'historical_candidate_forward_evidence_pending'}


def valid_positive(value):
    try:return D(value).is_finite() and D(value)>0
    except (InvalidOperation,TypeError,ValueError):return False


def assess(plan_metadata,feed,now,account,reserved_cash=0,reserved_quantity=0):
    plan=plan_metadata
    result={'version':VERSION,'mode':MODE,'status':'observing','candidates':[],
            'historical_candidates':[],'rejections':list(plan.get('rejections',[])),
            'quote_at':feed.quote_at.isoformat() if feed else None,
            'risk_scope':'single_instrument_estimate_account_guard_required','actionable':False}
    reject=result['rejections']
    if now.tzinfo is None:
        reject.append('current_time_timezone_missing');result['status']='blocked';return result
    now=now.astimezone(CN)
    if (not D(reserved_cash).is_finite() or D(reserved_cash)<0
            or type(reserved_quantity) is not int or reserved_quantity<0 or reserved_quantity%100):
        reject.append('invalid_joint_reservations');result['status']='blocked';return result
    if plan.get('version')!=VERSION or plan.get('mode')!=MODE:
        reject.append('unsupported_observer_version');result['status']='blocked';return result
    result['profile_id']=plan.get('profile_id','legacy-q500')
    if not entry_enabled(plan['symbol'],plan):
        reject.append('instrument_not_selected_for_T');result['status']='disabled';return result
    quantity_limit=plan.get('maximum_quantity',500)
    if type(quantity_limit) is not int or not 0<quantity_limit<=MAXIMUM_QUANTITY:
        reject.append('invalid_observer_quantity_limit');result['status']='blocked';return result
    if now.date().isoformat()!=plan['plan_date']:
        reject.append('plan_date_mismatch');result['status']='blocked';return result
    start='09:30'
    if plan.get('verified_session_start'):
        try:
            published=datetime.fromisoformat(plan['published_at'])
            collected=datetime.fromisoformat(plan['collected_at'])
            available=(published.tzinfo is not None and collected.tzinfo is not None
                       and published<=collected<=now)
        except (KeyError,ValueError,TypeError):available=False
        if (available and plan.get('verified_session_date')==plan['plan_date'] and plan.get('verified_session_source')
                and plan['verified_session_start'] in ('09:30','10:30')):
            start=plan['verified_session_start']
        else:reject.append('invalid_official_session_evidence')
    cutoff=now-timedelta(seconds=plan.get('close_safety_seconds',10))
    stamps=execution.slots(plan['plan_date'],'10:35' if start=='10:30' else '09:35')
    expected=[at for at in stamps if datetime.fromisoformat(at)<=cutoff]
    by_time={}
    duplicates=set()
    for bar in feed.bars if feed else []:
        if bar.end.tzinfo is None:
            reject.append('bar_timezone_missing');continue
        if bar.end.astimezone(CN).date()!=now.date() or bar.end>cutoff:continue
        at=bar.end.astimezone(CN).isoformat()
        if at in by_time:duplicates.add(at)
        by_time[at]={'at':at,'open':bar.open,'high':bar.high,'low':bar.low,'close':bar.close,'volume':bar.volume}
    prefix=[]
    for at in expected:
        bar=by_time.get(at)
        if bar is None or at in duplicates or not all(valid_positive(bar[key]) for key in ('open','high','low','close','volume')):
            reject.append('unknown_or_invalid_closed_bar_gap');result['gap_at']=at;break
        if not bar['low']<=min(bar['open'],bar['close'])<=max(bar['open'],bar['close'])<=bar['high']:
            reject.append('invalid_bar_extrema');result['gap_at']=at;break
        prefix.append(bar)
    result['closed_prefix_bars']=len(prefix)
    result['closed_prefix_end']=prefix[-1]['at'] if prefix else None
    if len(prefix)<6:reject.append('opening_range_incomplete')
    candidates=opening.opening_signals(prefix,start=='10:30') if prefix else []
    candidates=[candidate for candidate in candidates if candidate['side'] in plan.get('allowed_sides',[])]
    for candidate in candidates:
        confirmed=prefix[candidate['index']]['at']
        identifier=hashlib.sha256('|'.join((VERSION,plan['symbol'],plan['plan_date'],confirmed,candidate['side'])).encode()).hexdigest()
        result['historical_candidates'].append({'id':identifier,'symbol':plan['symbol'],'side':candidate['side'],'confirmed_at':confirmed,
                                                'stop':candidate['stop'],'target':candidate['target'],
                                                'reason':candidate['reason'],'actionable':False})
    if feed is None or feed.quote_at.tzinfo is None or not valid_positive(feed.price):
        reject.append('invalid_quote')
    else:
        age=(now-feed.quote_at).total_seconds()
        if age<0 or age>plan.get('quote_max_age_seconds',120) or feed.quote_at.date()!=now.date():reject.append('stale_or_future_quote')
        if feed.delay_seconds<0 or feed.delay_seconds>plan.get('quote_max_age_seconds',120):reject.append('declared_quote_delay')
    if prefix and (now-datetime.fromisoformat(prefix[-1]['at'])).total_seconds()>plan.get('bar_max_age_seconds',390):
        reject.append('stale_closed_bar')
    if now.strftime('%H:%M')>=plan.get('entry_cutoff','14:20'):reject.append('entry_window_closed')
    if not ('09:30'<=now.strftime('%H:%M')<'11:30' or '13:00'<=now.strftime('%H:%M')<'15:00'):
        reject.append('outside_continuous_session')
    if reject:
        result['status']='blocked';return result
    latest=[candidate for candidate in result['historical_candidates'] if candidate['confirmed_at']==result['closed_prefix_end']]
    cash=max(D(0),min(D(plan['cash_limit_yuan']),D(account['cash'])-D(reserved_cash)))
    holding=next((row for row in account['holdings'] if row['symbol']==plan['symbol']),{})
    quantity=holding.get('quantity',0)
    available_quantity_status='not_applicable'
    if plan['symbol']=='sh512880' and holding:
        confirmed_today=account.get('confirmed_at','')[:10]==plan['plan_date']
        if 'available_quantity' in holding:
            available=holding['available_quantity']
        else:
            # Missing on a same-day confirmed account is unknown data, not zero.
            available=None if confirmed_today else quantity
        if available is None:
            result['rejections'].append('available_quantity_missing')
            result['available_quantity_status']='missing'
            result['status']='blocked'
            return result
        quantity=min(quantity,available)
        available_quantity_status='zero' if available==0 else 'available'
    result['available_quantity_status']=available_quantity_status
    base=max(0,quantity-int(reserved_quantity))
    policy={**execution.POLICY,'maximum_quantity':quantity_limit,'cash_limit_yuan':str(cash),'risk_limit_yuan':plan['risk_limit_yuan']}
    slip=D(plan['slippage_per_side'])
    for candidate in latest:
        side=candidate['side'];direction=1 if side=='long' else -1
        quote=feed.ask if side=='long' else feed.bid
        reasons=[]
        if not valid_positive(quote) or not valid_positive(feed.bid) or not valid_positive(feed.ask) or feed.bid>feed.ask:
            result['rejections'].append('invalid_order_book');continue
        entry=D(quote)+slip*direction
        stop=D(candidate['stop']);target=D(candidate['target'])
        valid=stop<entry<target if side=='long' else target<entry<stop
        if not valid:
            result['rejections'].append('current_price_crossed_structure');continue
        q,risk=execution.size_trade(entry,stop,side,base,slip,policy=policy)
        exit_estimate=target-slip*direction
        target_net=(exit_estimate-entry)*q*direction-execution.fee(entry,q)-execution.fee(exit_estimate,q) if q else D(0)
        if not q:
            reasons.append('sellable_quantity_zero' if available_quantity_status=='zero'
                           else 'cash_inventory_or_risk_capacity_below_one_lot')
        if target_net<=0:reasons.append('nonpositive_estimated_net_target')
        result['candidates'].append({**candidate,'reference_entry':str(quote),'estimated_entry_after_slippage':str(entry),
                                     'quantity':q if not reasons else 0,'estimated_target_net':str(target_net),
                                     'estimated_stop_loss':str(risk),'available_cash_ceiling':str(cash),
                                     'available_base_quantity':base,'eligible_for_paper_observation':not reasons,
                                     'rejections':reasons,'actionable':False})
    result['status']='candidate' if result['candidates'] else 'observing'
    return result
