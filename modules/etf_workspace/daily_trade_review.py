#!/usr/bin/env python3
"""After-close review of recorded decisions, actual fills and explicitly simulated signals."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from datetime import date, datetime, time, timedelta
from concurrent.futures import Future
from contextlib import contextmanager
import os
from queue import SimpleQueue
from threading import Thread
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import copy
import argparse
import fcntl
import json
import sys
from time import monotonic
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import model_skills
from modules.etf_workspace import entry_risk_policy
from tools import service_logging
from modules.etf_workspace.trading_workspace import PlanStore
from modules.etf_workspace.trading_account import account_view, nav_and_budget
from modules.etf_workspace.daily_plan_generator import atomic_json, load_report, model_json, fingerprint
from modules.etf_workspace.daily_plan_data import trading_day
from modules.etf_workspace.etf_session_notices import verified_opening_resume
from modules.etf_workspace.signal_research import performance,forward_signal_scores,rolling_performance,POLICY,SOURCES


def stats(trades):
    return performance(trades)


def actual_trades(history,day):
    history=[row for row in history if row.get('purpose')!='portfolio_rebalance']
    result=[];entry=None;cutoff=str(day)
    def trade(opening,closing=None,status='open'):
        key=opening.get('id') or str(opening['at'])+':'+str(opening.get('action'))+':'+str(opening.get('quantity'))
        value={'trade_id':key,'entry_at':opening['at'],'entry_price':opening['price'],'quantity':opening['quantity'],
               'entry_notional':str(Decimal(str(opening['price']))*opening['quantity']),
               'side':'long' if opening.get('action')=='buy' else 'short','net':None,'status':status,'source':'confirmed_manual_fills'}
        if closing:
            value.update(exit_at=closing['at'],exit_price=closing.get('price'),net=closing.get('round_net'),
                         fees=str(Decimal(opening['fee'])+Decimal(closing.get('fee','0'))))
        return value
    for r in history:
        if r['at'][:10]>cutoff:continue  # Historical review must not see later closures.
        if r.get('opened'):entry=r
        elif 'round_net' in r:
            if r['at'][:10]==cutoff:
                if entry:result.append(trade(entry,r,'completed'))
                else:result.append({'entry_at':None,'entry_notional':'0','entry_price':None,'exit_at':r['at'],'exit_price':r['price'],
                                    'quantity':r['quantity'],'net':r['round_net'],'status':'completed_missing_entry','source':'confirmed_manual_fills'})
            entry=None
        elif 'kept_reduction' in r:
            if entry and r['at'][:10]==cutoff:result.append(trade(entry,r,'reduction_not_round'))
            entry=None
    if entry:result.append(trade(entry))
    return result


def portfolio_asset_review(plan,rows,history,signals,bars,day,bar_error,coverage=None):
    cfg=plan['config']
    fills=[row for row in history if row.get('purpose')=='portfolio_rebalance' and row['at'][:10]==str(day)]
    notified=[row for row in signals if row['at'][:10]==str(day) and row['kind'] in ('PORTFOLIO_BUY','PORTFOLIO_SELL')]
    fees=sum((Decimal(row['fee']) for row in fills),Decimal(0))
    quantities={side:sum(row['quantity'] for row in fills if row['action']==side) for side in ('buy','sell')}
    if coverage is None:
        coverage=intraday_coverage(bars.values(),day,cfg)
    conclusion='核心组合按冻结目标、独立预算和实际成交复盘，检查调仓执行与账户净值'
    alignment={'status':'portfolio_allocation','signals':[], 'retrospective_turns':[], 'retrospective_swings':[],
               'unmatched_turns':[],
               'summary':{'signal_count':len(notified),'unmatched_turn_count':0,'retrospective_turn_count':0,
                          'matched_turn_count':0,'signal_classifications':{},'blocker_counts':{},
                          'replay_error_samples':0},
               'conclusion':conclusion}
    return {'plan_id':plan['id'],'symbol':cfg['symbol'],'name':cfg.get('name'),
            'rule_version':cfg['portfolio_policy'],'samples':len(rows),'data_complete':coverage['complete'],
            'data_coverage':coverage,'bar_error':bar_error,'bars':sorted(bars.values(),key=lambda row:row['at']),
            'signal_alignment':alignment,'actual':{'trades':[],**stats([])},'simulated':{'trades':[],**stats([])},
            'entries':[], 'exits':[],
            'portfolio_rebalance':{'fills':fills,'signals':notified,'fees':str(fees),
                                   'buy_quantity':quantities['buy'],'sell_quantity':quantities['sell'],
                                   'notified_count':len(notified),'recorded_fill_count':len(fills),
                                   'allocation':cfg['allocation'],
                                   'policy_violations':[{'fill_id':row['id'],'reasons':row['policy_violations']}
                                                        for row in fills if row.get('policy_violations')]}}


def restore_feeds(row):
    feeds={}
    for name,f in row.get('feeds',{}).items():
        bars=[monitor.Bar(datetime.fromisoformat(b['at']),b['high'],b['low'],b['close'],b['volume'],b.get('open')) for b in f.get('bars',[])]
        feeds[name]=monitor.Feed(bars,f['price'],datetime.fromisoformat(f['quote_at']),f.get('open'),f.get('previous'),delay_seconds=f.get('delay_seconds',0),source=f['source'],bid=f.get('bid'),ask=f.get('ask'),vwap=f.get('vwap'))
    return feeds


def simulate_first_round(rows,accepted_signals=None):
    """Walk forward actual recorded entry events, then the same exit rules; 1 completed round/day."""
    entry=None;entry_cfg=None;trade=None;excursions=[];last_price=None
    accepted={(s['at'],s['kind']) for s in accepted_signals} if accepted_signals is not None else None
    for row in rows:
        now=datetime.fromisoformat(row['at']);cfg=row['config'];feeds=restore_feeds(row);etf=feeds.get('etf')
        if etf is None or not monitor.fresh_quote(etf,now,cfg):continue
        if not entry:
            signal=next((e for e in row['report'].get('events',[]) if e['kind'] in ('BUY_T','SELL_T') and (accepted is None or (row['at'],e['kind']) in accepted)),None)
            if signal is None:continue
            side='long' if signal['kind']=='BUY_T' else 'short';q=signal['quantity'];slip=.001;entry_cfg=copy.deepcopy(cfg)
            price=((etf.ask if side=='long' else etf.bid) or etf.price)+(slip if side=='long' else -slip)
            entry={'side':side,'quantity':q,'entry':price,'entry_fee':str(monitor.commission(price,q,cfg)),'day':now.date().isoformat(),'entry_at':now.isoformat(),
                   'anchor_low':signal.get('anchor_low',cfg['stop_loss']),'anchor_high':signal.get('anchor_high',cfg['reverse_stop'])}
            trade={'entry_at':now.isoformat(),'entry_price':price,'quantity':q,'side':side,'entry_notional':str(Decimal(str(price))*q),'net':None,'status':'unresolved'}
            continue
        last_price=etf.price
        direction=1 if entry['side']=='long' else -1
        excursions.append(direction*(etf.price/entry['entry']-1))
        report=monitor.assess(feeds,{'position':entry},entry_cfg,now)
        event=next((e for e in report['events'] if e['kind'] in ('LONG_STOP','LONG_TIME_EXIT','LONG_TAKE_PROFIT','LONG_EARLY_EXIT','SHORT_FAILURE','SHORT_TIME_EXIT','SHORT_BUYBACK')),None)
        if event:
            price=((etf.bid if entry['side']=='long' else etf.ask) or etf.price)-(.001 if entry['side']=='long' else -.001)
            fee=monitor.commission(price,entry['quantity'],cfg)
            net=(Decimal(str(price))-Decimal(str(entry['entry'])))*entry['quantity']*direction-fee-Decimal(entry['entry_fee'])
            trade.update(exit_at=now.isoformat(),exit_price=price,exit_reason=event['kind'],net=str(net),fees=str(fee+Decimal(entry['entry_fee'])),status='simulated_complete')
            break
    if trade:
        if trade['net'] is None and last_price is not None:
            d=1 if entry['side']=='long' else -1
            marked=Decimal(str(last_price))-Decimal('.001')*d
            trade['unresolved_mark_net']=str((marked-Decimal(str(entry['entry'])))*entry['quantity']*d-Decimal(entry['entry_fee'])-monitor.commission(marked,entry['quantity'],entry_cfg))
            trade['mark_note']='按最后可观察报价估计的未完成敞口，不算实际回补或完整回转'
        trade.update(rule_version=entry_cfg.get('rule_version','legacy-v1'),mfe=max([0]+excursions),mae=min([0]+excursions),assumption='首次真实记录入场信号视为成交，按当轮报价加减单边0.001滑点；退出逐轮用原规则判断；每天最多1轮。并非实际委托成交。')
        return [trade]
    return []


def hindsight_closes(bars):
    values=sorted(bars,key=lambda b:b['at']);best={'gross_fraction':0};worst={'gross_fraction':0}
    low=high=None
    for b in values:
        if low and b['close']/low['close']-1>best['gross_fraction']:best={'buy_at':low['at'],'buy':low['close'],'sell_at':b['at'],'sell':b['close'],'gross_fraction':b['close']/low['close']-1}
        if high and (high['close']-b['close'])/high['close']>worst['gross_fraction']:worst={'sell_at':high['at'],'sell':high['close'],'buy_at':b['at'],'buy':b['close'],'gross_fraction':(high['close']-b['close'])/high['close']}
        if low is None or b['close']<low['close']:low=b
        if high is None or b['close']>high['close']:high=b
    return {'long':best,'reverse':worst,'note':'事后按5分钟收盘价寻找先后有序的最大毛价差，未扣费用；含事后信息，不计入胜率，不是可实现的策略收益'}


def intraday_coverage(bars,day,config=None,as_of=None):
    scheduled=set()
    for hour,minute in ((9,35),(13,5)):
        start=datetime.combine(day,time(hour,minute),tzinfo=monitor.CN)
        scheduled.update((start+timedelta(minutes=5*i)).isoformat() for i in range(24))
    proof=verified_opening_resume(config or {},day,as_of or datetime.combine(day,time(15),tzinfo=monitor.CN))
    halt_slots={at for at in scheduled if at[11:16]<='10:30'} if proof else set()
    expected=scheduled-halt_slots
    observed={datetime.fromisoformat(b['at']).astimezone(monitor.CN).isoformat() for b in bars}
    missing=sorted(expected-observed)
    unexpected=sorted(halt_slots&observed)
    return {'complete':not (missing or unexpected),'expected_count':len(expected),
            'present_count':len(expected&observed),'missing_bar_ends':missing,
            'unexpected_halt_bar_ends':unexpected,'excluded_halt_bar_count':len(halt_slots),
            'session_notice':proof,
            'note':'按经核验的停复牌时段计算5分钟K线覆盖率' if proof else
                   '按常规交易时段检查48个5分钟闭合点，未核实的缺失时段保留为待核对'}


MODEL_DEADLINE_SECONDS = 330


@contextmanager
def http_requests(deadline, workers=2):
    """Only read-only HTTP work may outlive the deadline, never ledger writes.

    ThreadPoolExecutor joins even hung requests at interpreter shutdown.
    Only the main thread consumes responses and persists the result.
    """
    pending = SimpleQueue()

    def submit(call, *args, **kwargs):
        job = Future()
        pending.put((job, call, args, kwargs))
        return job

    def worker():
        while (item := pending.get()) is not None:
            job, call, args, kwargs = item
            if monotonic() >= deadline:
                job.set_exception(TimeoutError())
                continue
            try:
                job.set_result(call(*args, **kwargs))
            except Exception as exc:
                job.set_exception(exc)

    for _ in range(workers):
        Thread(target=worker, daemon=True).start()
    try:
        yield submit
    finally:
        for _ in range(workers):
            pending.put(None)


def backup_review(store, day, now):
    if hasattr(store, 'db'):
        from modules.etf_workspace.review_backup import manual_backup
        manual_backup(store.db, day, now)


def scheduled_window(now):
    slots = (time(15, 15), time(15, 25), time(16, 0))
    return any(timedelta() <= now - now.replace(hour=slot.hour, minute=slot.minute, second=0, microsecond=0)
               < timedelta(minutes=5) for slot in slots)


def review(store,day=None,use_model=True,*,scheduled=False):
    started = monotonic()
    quote_deadline = started + 100
    model_deadline = started + MODEL_DEADLINE_SECONDS
    now=datetime.now(monitor.CN);day=day or now.date()
    if day==now.date() and now.time()<time(15,10):raise ValueError('收盘复盘需在15:10之后执行')
    if not trading_day(day):return {'status':'non_trading_day','date':str(day)}
    previous=store.runtime/'reviews'/f'{day}.json'
    prior=monitor.storage.read_document(previous)
    results=[];prices={};all_actual=[];all_sim=[]
    for plan in store.all():
        context=store.context(plan);path=context/'evaluations'/f'{day}.jsonl'
        rows=monitor.storage.read_journal(path)
        with monitor.locked(context):history=monitor.load_state(context).get('history',[])
        actual=actual_trades(history,day)
        if plan['config']['plan_date']!=str(day) and not rows and not actual:continue
        bars={};quote=None;bar_error=None
        for row in rows:
            f=row.get('feeds',{}).get('etf',{})
            for b in f.get('bars',[]):
                if b['at'][:10]==str(day):bars[b['at']]=b
            if f.get('quote_at','')[:10]==str(day):quote=f
        if day==now.date():
            try:
                symbol = plan['config']['symbol']
                if scheduled:
                    if monotonic() >= quote_deadline:
                        raise TimeoutError()
                    with http_requests(quote_deadline, workers=1) as submit:
                        f = submit(monitor.fetch_tencent, symbol, now).result(timeout=max(0, quote_deadline-monotonic()))
                else:
                    f = monitor.fetch_tencent(symbol, now)
                if f.quote_at.date()==day:
                    quote={'price':f.price,'previous':f.previous,'quote_at':f.quote_at.isoformat()}
                    for b in f.bars:bars[b.end.isoformat()]={'at':b.end.isoformat(),'open':b.open,'close':b.close,'high':b.high,'low':b.low,'volume':b.volume}
            except Exception as exc:bar_error=type(exc).__name__
        if quote:prices[plan['config']['symbol']]=quote['price']
        cfg=plan['config']
        reviewed_notice=monitor.storage.read_document(store.runtime/'reviews'/'session-notices'/str(day)/f"{cfg['symbol']}.json")
        if reviewed_notice and not verified_opening_resume(cfg,day,now):
            coverage=intraday_coverage(bars.values(),day,{**cfg,'session_notice':reviewed_notice},now)
        else:
            coverage=intraday_coverage(bars.values(),day,cfg,now)
        accepted_signals=monitor.storage.read_journal(context/'signals.jsonl')
        if plan['config'].get('portfolio_policy'):
            asset=portfolio_asset_review(plan,rows,history,accepted_signals,bars,day,bar_error,coverage)
            if plan['config'].get('intraday_observer'):
                try:
                    from modules.etf_workspace.intraday_t_paper import review as paper_review
                    from modules.etf_workspace.daily_plan_data import previous_session
                except ModuleNotFoundError:
                    from modules.etf_workspace.intraday_t_paper import review as paper_review
                    from modules.etf_workspace.daily_plan_data import previous_session
                previous_reports=store.db.reviews(before=str(previous_session(day)),limit=30)
                previous_state=None
                for old in sorted(previous_reports,key=lambda value:value['date'],reverse=True):
                    previous_asset=next((a for a in old.get('assets',[]) if a['symbol']==plan['config']['symbol']
                                         and a.get('intraday_observer',{}).get('paper',{}).get('state')),None)
                    if previous_asset:
                        previous_state=previous_asset['intraday_observer']['paper']['state'];break
                frozen_start=monitor.storage.read_document(context/'intraday-observer'/'paper-start-state.json')
                if frozen_start is not None:previous_state=frozen_start['state']
                paper=paper_review(rows,previous_state)
                live=monitor.storage.read_document(context/'intraday-observer'/'paper-state.json',{})
                matches=paper['state']==live.get('state') if live.get('at','')[:10]==str(day) else None
                paper['validation_status']='matched_live_replay' if matches else 'replay_mismatch' if matches is False else 'no_live_state_for_comparison'
                paper['valid_for_performance']=matches is True
                asset['intraday_observer']={'version':plan['config']['intraday_observer']['version'],
                                            'mode':'research_observation','paper':paper,
                                            'candidate_ledger':monitor.storage.read_document(context/'intraday-observer'/f'{day}.json',{}),
                                            'live_replay_state_matches':matches}
            results.append(asset)
            continue
        accepted_keys={(e['at'],e['kind']) for e in accepted_signals}
        forward_rows=[{**r,'report':{**r['report'],'events':[e for e in r['report'].get('events',[]) if (r['at'],e['kind']) in accepted_keys]}} for r in rows]
        simulated=simulate_first_round(rows,accepted_signals);all_actual+=actual;all_sim+=simulated
        reasons={};entries=[];exit_events=[]
        for r in rows:
            status=r['report']['status'];reasons[status]=reasons.get(status,0)+1
            for e in r['report'].get('events',[]):
                if (r['at'],e['kind']) not in accepted_keys:continue
                if e['kind'] in ('BUY_T','SELL_T'):entries.append({'at':r['at'],**e,'price':r['report'].get('price')})
                elif e['quantity']:exit_events.append({'at':r['at'],**e,'price':r['report'].get('price')})
        try:
            from modules.etf_workspace.market_context import premium_review
        except ModuleNotFoundError:
            from modules.etf_workspace.market_context import premium_review
        try:
            from modules.etf_workspace.signal_diagnostics import gate_summary
            from modules.etf_workspace.signal_chart_review import review_alignment
        except ModuleNotFoundError:
            from modules.etf_workspace.signal_diagnostics import gate_summary
            from modules.etf_workspace.signal_chart_review import review_alignment
        alignment=review_alignment(rows,list(bars.values()),{**plan['config'],'plan_date':str(day)},signals=accepted_signals)
        results.append({'plan_id':plan['id'],'name':plan['config'].get('name'), 'symbol':plan['config']['symbol'], 'samples':len(rows),'rule_version':plan['config'].get('rule_version','legacy-v1'),
                        'forward_signal_scores':forward_signal_scores(forward_rows,monitor.commission),'premium_observations':premium_review(rows),'signal_gate_summary':gate_summary(rows),'signal_alignment':alignment,
                        'wyckoff_shadow':monitor.wyckoff.shadow_summary(rows),
                        'plan_methodology_version':plan['config'].get('plan_methodology_version'),
                        'weekly_direction':plan['config'].get('weekly_direction'),
                        'first_sample':rows[0]['at'] if rows else None,'last_sample':rows[-1]['at'] if rows else None,
                        'risk_confirmation_summary':entry_risk_policy.review_summary(rows),'data_complete':coverage['complete'],'data_coverage':coverage,'bar_error':bar_error,
                        'bars':sorted(bars.values(),key=lambda b:b['at']),'decision_status_counts':reasons,'entries':entries,'exits':exit_events,
                        'actual':{'trades':actual,**stats(actual)},'simulated':{'trades':simulated,**stats(simulated)},'hindsight':hindsight_closes(list(bars.values()))})
    account=account_view(store);portfolio=None;morning=load_report(store.runtime,day)
    if day==now.date() and account and all(not p['quantity'] or p['symbol'] in prices for p in account['holdings']):
        budget=nav_and_budget(account,prices);baseline=morning.get('budgets',{}).get('nav')
        portfolio={**budget,'cash':account['cash'],'baseline_nav':baseline,'daily_pnl':str(Decimal(budget['nav'])-Decimal(baseline)) if baseline else None,
                   'daily_return':str((Decimal(budget['nav'])/Decimal(baseline)-1)) if baseline and Decimal(baseline) else None,
                   'note':'盘前按前收盘估值与收盘估值之差，包含底仓浮动及登记成交；未登记的外部出入金/交易不可见，不等于T仓独立收益'}
    skill_error=None;skill_registry=None
    if use_model:
        try:skill_registry=model_skills.load_bundle('review')['audit']
        except Exception as exc:skill_error='skill_bundle_unavailable:'+type(exc).__name__
    input_hash=fingerprint({'skill_registry':skill_registry,'assets':results,'account':account,'morning':morning,'portfolio':portfolio})
    if prior and prior.get('review_version')==5 and prior.get('model_policy_version')==4 and prior.get('input_fingerprint')==input_hash and (not use_model or (prior.get('model_review') and not prior.get('model_error'))):
        if not scheduled:backup_review(store,day,now)
        return prior
    result={'review_version':5,'model_policy_version':4,'input_fingerprint':input_hash,'research_policy':POLICY,'research_sources':SOURCES,'status':'complete' if results else 'no_data','date':str(day),'generated_at':now.isoformat(),'assets':results,'actual':stats(all_actual),'simulated':stats(all_sim),'portfolio':portfolio,
            'methodology':['真实成交使用已登记完整回转净额，扣除实际配置佣金；未回补的减仓不计为获胜交易','模拟信号与真实成交分别统计；模拟按时间向前回放，不使用信号之后的数据决定入场','信号模拟不代表真实成交或未来表现；收益率分母为完整回转入场名义金额','行情曲线来自当日五分钟线与盘中采样；缺失采样不会补造历史信号','事后最大价差仅帮助理解错过的波动，不计入策略胜率'], 'summary':'当日记录与分时统计已完成；请区分真实成交、模拟信号与事后机会。'}
    result['rolling']=rolling_performance(store.db.reviews(before=str(day),limit=30) if hasattr(store,'db') else [],result)
    if skill_error:result['model_error']=skill_error
    if use_model and results and not skill_error:
        opinions=[];metadata=[];errors=[];model_audit=[]
        # Only HTTP calls run concurrently; persistence stays on this thread.
        with http_requests(model_deadline) as submit:
            jobs=[]
            for asset in results:
                compact={k:v for k,v in asset.items() if k not in ('bars','entries','exits','signal_alignment')}
                a=asset['signal_alignment']
                compact['signal_alignment']={**{k:v for k,v in a.items() if k not in ('signals','retrospective_turns','retrospective_swings','unmatched_turns')},
                                             'signals':a['signals'][:12],'unmatched_turns':a['unmatched_turns'][:12]}
                payload={'date':str(day),'only_symbol':asset['symbol'],'assets':[compact],
                         'portfolio_context':{'valuation':portfolio,'risk_budget_source':'程序按已确认账户计算，不含其他标的逐项数据','holding':next((p for p in account.get('holdings',[]) if p['symbol']==asset['symbol']),None) if account else None}}
                jobs.append((asset,submit(model_json,payload,purpose='review')))
            for asset,job in jobs:
                symbol=asset['symbol']
                audit={'symbol':symbol,'status':'request_failed'};model_audit.append(audit)
                try:
                    opinion,meta=job.result(timeout=max(0, model_deadline-monotonic()));metadata.append({'symbol':symbol,**meta})
                    audit.update(status='rejected',response=opinion,skill_usage=meta.get('skill_usage'))
                    item=next((x for x in opinion.get('assets',[]) if isinstance(x,dict) and x.get('symbol')==symbol),None)
                    if item is None:raise ValueError('missing_asset_opinion')
                    value={'symbol':symbol,'summary':str(item.get('summary',''))[:2000],
                           **{k:[t[:1500] for t in item.get(k,[]) if isinstance(t,str)][:8] for k in ('findings','improvements')},'source':'isolated_asset_model'}
                    if any(re.search(r'[0-9０-９]',t) for t in [value['summary'],*value['findings'],*value['improvements']]):
                        raise ValueError('model_numeric_narrative')
                    opinions.append(value)
                    audit['status']='adopted'
                except Exception as exc:
                    audit['error']=type(exc).__name__
                    errors.append(symbol+':'+type(exc).__name__)
                    opinions.append({'symbol':symbol,'summary':asset['signal_alignment']['conclusion'],
                                     'findings':[],'improvements':[],'source':'deterministic_fallback'})
        result['model_review']={'assets':opinions,'scope':'one_instrument_per_request'}
        result['review_model_audit']=model_audit
        models={x.get('model') for x in metadata if x.get('model')}
        result['model']={'model':next(iter(models)) if len(models)==1 else 'mixed' if models else 'unavailable','per_asset':metadata}
        if errors:result['model_error']=';'.join(errors)
    atomic_json(store.runtime/'reviews'/'runs'/f'{day}-{now.strftime("%H%M%S")}.json',result)
    atomic_json(store.runtime/'reviews'/f'{day}.json',result)
    if not scheduled:backup_review(store,day,now)
    return result


def _review_number(value):
    """Return a finite Decimal for display, or None for missing/invalid values."""
    if value is None or isinstance(value,bool):return None
    try:
        number=Decimal(str(value))
    except (InvalidOperation,ValueError,TypeError):
        return None
    return number if number.is_finite() else None


def _review_amount(value):
    """Format CNY with thousands separators and two decimals; unknown stays unknown."""
    number=_review_number(value)
    if number is None:return '待确认'
    try:
        with localcontext() as context:
            context.prec=max(28,len(number.as_tuple().digits)+4)
            amount=number.quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)
    except InvalidOperation:return '待确认'
    if amount==0:amount=Decimal('0.00')
    return f"{amount:,.2f}元"


def _review_rate(value):
    """Format a raw return ratio as a two-decimal percentage without float arithmetic."""
    number=_review_number(value)
    if number is None:return '待确认'
    try:
        with localcontext() as context:
            context.prec=max(28,len(number.as_tuple().digits)+4)
            percent=(number*Decimal(100)).quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)
    except InvalidOperation:return '待确认'
    if percent==0:percent=Decimal('0.00')
    return f"{percent:.2f}%"


def notification_message(result):
    """Build a plain-text after-close notification: account first, then assets and T."""
    lines=[f"{result['date']} 收盘复盘",'','【账户表现】']
    portfolio=result.get('portfolio') or {}
    pnl=portfolio.get('daily_pnl');rate=portfolio.get('daily_return')
    lines.append(f"日盈亏：{_review_amount(pnl)}")
    lines.append(f"日收益率：{_review_rate(rate)}")
    if _review_number(pnl) is None or _review_number(rate) is None:
        lines.append("缺少完整收盘估值、账户或盘前净值基准。")
    lines.append("账户净值口径，不等于T独立收益，也不是组合成交毛额。")
    lines.extend(['','【逐标的调仓/复盘】'])
    for asset in result.get('assets',[]):
        name=asset.get('name') or asset.get('symbol')
        summary=(asset.get('signal_alignment') or {}).get('summary') or {}
        if asset.get('portfolio_rebalance') is not None:
            rebalance=asset['portfolio_rebalance']
            violations=rebalance.get('policy_violations') or []
            lines.append(f"{name}（核心组合）：买入{rebalance.get('buy_quantity',0)}份，"
                         f"卖出{rebalance.get('sell_quantity',0)}份，费用{_review_amount(rebalance.get('fees'))}，"
                         f"违规{len(violations)}条；通知信号{summary.get('signal_count',0)}")
        else:
            lines.append(f"{name}：通知信号{summary.get('signal_count',0)}，"
                         f"事后转折未对应{summary.get('unmatched_turn_count',0)}；已列明原因与待验证改进")
    actual_stats=result.get('actual') or {}
    rounds=actual_stats.get('completed_rounds',0)
    rounds=0 if rounds is None else rounds
    lines.extend(['','【T交易】'])
    lines.append(f"完整回转 {rounds} 笔，净额 {_review_amount(actual_stats.get('net'))}")
    lines.append("事后转折不是胜率")
    lines.extend(['','https://8.133.225.219/workspace'])
    return '\n'.join(lines)


def _run_main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--runtime',default=str(monitor.DEFAULT_RUNTIME));p.add_argument('--config',default=str(monitor.DEFAULT_CONFIG));p.add_argument('--date',type=date.fromisoformat);p.add_argument('--no-model',action='store_true');p.add_argument('--notify',choices=['console','wecom','feishu','all'],default=monitor.default_notification_channel('console'));a=p.parse_args()
    scheduled = os.environ.get('AI_INVEST_SCHEDULED_REVIEW') == '1' and a.date is None
    if scheduled and not scheduled_window(datetime.now(monitor.CN)):
        print(json.dumps({'status':'skipped','reason':'outside_review_window'}))
        return
    store=PlanStore(a.runtime,a.config);lock=(store.runtime/'review.lock').open('a+');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    result=review(store,a.date,not a.no_model,scheduled=scheduled)
    if result['status'] not in ('non_trading_day','no_data'):
        marker=store.runtime/'reviews'/f"{result['date']}.notified"
        if not marker.exists() and not monitor.storage.read_document(marker.with_suffix('.notification.json')):
            try:
                monitor.notify(notification_message(result),a.notify);atomic_json(marker.with_suffix('.notification.json'),{'at':result['generated_at'],'sent':True})
            except Exception:print('复盘通知失败，报告已保存')
    print(json.dumps({'status':result['status'],'date':result.get('date'),'assets':len(result.get('assets',[]))},ensure_ascii=False))


def main():
    """进程入口：安装按天日志，记录启动、退出和异常摘要。"""
    log = service_logging.setup('daily-review')
    started = monotonic()
    log.info('start argv=%s', service_logging.redact(' '.join(sys.argv[1:]), 300))
    try:
        _run_main()
    except SystemExit as exc:
        log.info('exit code=%s elapsed=%.2fs', exc.code, monotonic() - started)
        raise
    except BaseException as exc:
        log.exception('failed error=%s elapsed=%.2fs',
                      service_logging.exception_text(exc), monotonic() - started)
        raise
    else:
        log.info('done elapsed=%.2fs', monotonic() - started)


if __name__=='__main__':main()
