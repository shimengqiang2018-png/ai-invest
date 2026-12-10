#!/usr/bin/env python3
"""Causal gap-triggered replanning. No order execution or historical signal replay."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from contextlib import nullcontext
from datetime import datetime,timedelta
from decimal import Decimal
import argparse
import copy
import fcntl
import json
import time
from statistics import median
import uuid
from modules.etf_workspace import daily_plan_generator as g
from modules.etf_workspace import intraday_t_monitor as m
from modules.etf_workspace import daily_plan_data as data
from modules.etf_workspace import plan_gap_guard as gap
from tools import service_logging
from modules.etf_workspace.trading_workspace import PlanStore,fetch_plan_markets
from modules.etf_workspace.trading_account import account_view,nav_and_budget

VERSION=gap.VERSION
MAX_ATTEMPTS=3
RETRY_SECONDS=900

def work_time(now):
    clock=now.strftime('%H:%M')
    return data.trading_day(now.date()) and ('10:10'<=clock<'11:25' or '13:05'<=clock<'14:05')

def status_path(store,plan):
    return store.runtime/'analysis'/plan['config']['plan_date']/'intraday'/plan['config']['symbol']/'latest.json'

def secondary_bars(symbol,now):
    if not m.re.fullmatch(r'(?:sh5\d{5}|sz1\d{5})',symbol):raise ValueError('Invalid ETF symbol')
    url=f'https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_data=/CN_MarketDataService.getKLineData?symbol={symbol}&scale=5&ma=no&datalen=120'
    raw=data.read_url(url);start=raw.find('[');end=raw.rfind(']')
    if start<0 or end<start:raise ValueError('新浪分钟线结构缺失')
    rows=json.loads(raw[start:end+1]);bars=[]
    for row in rows:
        at=datetime.strptime(row['day'],'%Y-%m-%d %H:%M:%S').replace(tzinfo=m.CN)
        bars.append(m.Bar(at,float(row['high']),float(row['low']),float(row['close']),float(row['volume']),float(row['open'])))
    return m.completed_today(bars,now)

def normal_step(left,right):
    return right-left==timedelta(minutes=5) or (left.date()==right.date() and left.strftime('%H:%M')=='11:30' and right.strftime('%H:%M')=='13:05')

def verified_window(primary,secondary,now):
    first={b.end:b for b in m.completed_today(primary,now)};second={b.end:b for b in m.completed_today(secondary,now)}
    common=sorted(set(first)&set(second))
    if not common or (now-common[-1]).total_seconds()>390:raise ValueError('双源共同闭合线过期或缺失')
    tail=[common[-1]]
    for end in reversed(common[:-1]):
        if not normal_step(end,tail[0]):break
        tail.insert(0,end)
        if len(tail)>=18:break
    if len(tail)<8:raise ValueError('双源连续当日闭合线不足8根')
    for end in tail:
        a,b=first[end],second[end]
        if any(abs(Decimal(str(getattr(a,k)))/Decimal(str(getattr(b,k)))-1)>Decimal('.002') for k in ('open','high','low','close') if getattr(a,k) and getattr(b,k)):
            raise ValueError('双源闭合OHLC分歧超过0.2%')
        if a.open is None or b.open is None or not a.low<=a.open<=a.high or not b.low<=b.open<=b.high or a.volume<=0 or b.volume<=0:raise ValueError('双源OHLCV缺少完整证据')
    rows=lambda source:[{'open':source[t].open,'high':source[t].high,'low':source[t].low,'close':source[t].close,'volume':source[t].volume} for t in tail]
    c1=g.methodology.context(rows(first));c2=g.methodology.context(rows(second))
    if c1['status']!='ready' or c2['status']!='ready' or c1['background']!=c2['background']:raise ValueError('双源日内量价背景未一致')
    return [first[t] for t in tail],{'sources':['tencent_m5','sina_m5'],'sources_verified':True,'cutoff':tail[-1].isoformat(),
        'background':c1['background'],'features':c1['features'],'secondary_background':c2['background'],
        'ohlc_tolerance_fraction':'.002','volume_note':'两源成交量单位可能不同，不直接比较绝对量；量价背景分别计算后核对方向',
        'bars':[{'at':t.isoformat(),**row} for t,row in zip(tail,rows(first))]}

def level_candidates(bars):
    """Observed support/resistance only; no targets expanded just to pass costs."""
    out=[]
    for window in (8,12,18):
        if len(bars)<window:continue
        b=bars[-window:];prior=b[:-1]
        support=min(x.low for x in prior);resistance=max(x.high for x in prior)
        typical=median(x.high-x.low for x in b)
        width=max(.002,min(typical*.16,b[-1].close*.004))
        stopwidth=max(.003,min(typical*.25,b[-1].close*.006))
        buy_low=g.tick(support+.001);buy_high=g.tick(buy_low+width)
        sell_high=g.tick(resistance);sell_low=g.tick(sell_high-width)
        choice={'label':f'当日{window}根闭合线支撑压力','buy_zone':[buy_low,buy_high],
                'stop_loss':g.tick(support-stopwidth),'take_profit':sell_low,'sell_zone':[sell_low,sell_high],
                'sell_floor':g.tick(sell_low-width),'reverse_stop':g.tick(resistance+stopwidth),'breakout':g.tick(resistance+.001),
                'level_basis':{'support':support,'resistance':resistance,'window':window,'known_at':b[-2].end.isoformat()},
                'confirmation':'requires_closed_follow_through_after_publication'}
        if 0<choice['stop_loss']<buy_low<buy_high<sell_low<=sell_high<choice['reverse_stop'] and choice['sell_floor']>buy_high:out.append(choice)
    return out

def portfolio_inputs(store,plans,now):
    start=time.monotonic();markets=fetch_plan_markets(plans,now);now=now+timedelta(seconds=time.monotonic()-start);prices={}
    for plan in plans:
        feed=markets.get(plan['id'],({},{}))[0].get('etf')
        if feed and m.fresh_quote(feed,now,plan['config']):prices[plan['config']['symbol']]=feed.price
    account=account_view(store)
    if any(h['quantity'] and h['symbol'] not in prices for h in account['holdings']):raise ValueError('持仓报价缺失或过期，不能重算组合预算')
    return account,markets,nav_and_budget(account,prices),now

def prepare(store,plan,plans,now):
    morning=g.load_report(store.runtime,now.date())
    if morning.get('status')!='complete' or morning.get('analysis_id')!=plan.get('analysis_id'):raise ValueError('缺少该计划原盘前完整分析')
    account,markets,budgets,now=portfolio_inputs(store,plans,now)
    if account['revision']!=morning['account']['revision']:raise ValueError('账户档案已校准，原盘前研究不可直接复用')
    feeds,errors=markets[plan['id']]
    aligned,health,end=m.aligned_feeds(feeds,now,plan['config'])
    if not end or any(not m.reference_ready(h) for h in health.values()):raise ValueError('标的及参照未通过新鲜度和共同闭合窗口校验')
    etf=feeds['etf'];original_gap=gap.evaluate(etf,{k:v for k,v in plan['config'].items() if k!='intraday_replan'},now,end)
    if original_gap['passed'] or not etf.open or not etf.previous:raise ValueError('没有已核实的开盘跳空失效，不启动重规划')
    bars,evidence=verified_window(aligned['etf'].bars,secondary_bars(plan['config']['symbol'],now),now)
    path=store.runtime/'analysis'/str(now.date())/'runs'/f"{morning['analysis_id']}-research.json"
    frozen=m.storage.read_document(path)
    if not frozen:raise ValueError('缺少原始日线、周线及基金研究输入')
    research=copy.deepcopy(frozen);asset=next(a for a in research['assets'] if a['holding']['symbol']==plan['config']['symbol'])
    holding=next(h for h in account['holdings'] if h['symbol']==plan['config']['symbol']);asset['holding']=holding
    per_cash=Decimal(account['cash'])*Decimal('.5')/max(len([h for h in account['holdings'] if h['quantity']]),1)
    per_risk=Decimal(budgets['daily_t_risk_budget'])/max(len([h for h in account['holdings'] if h['quantity']]),1)
    choices=level_candidates(bars)
    max_quantity=plan['config'].get('planned_quantity',plan['config']['trade_quantity'])
    for c in choices:
        cap,risk=g.cap_quantity(account,{**holding,'quantity':min(holding['quantity'],max_quantity*4)},c,per_cash,per_risk,plan['config']);c.update(cap=cap,risk=risk)
    if not choices or not any(c['cap'] for c in choices):raise ValueError('当日已观察支撑压力无法满足原费用和1.2收益风险比门槛，继续观望')
    asset['candidates']=choices
    identifier=f"WY:{plan['config']['symbol']}:{now.date()}:intraday:{end.strftime('%H%M')}"
    asset['wyckoff_evidence']['evidence'].append({'id':identifier,'step':'intraday_replan','value':evidence})
    queries={'market':'A股',plan['config']['symbol']:g.PROFILES[plan['config']['symbol']]['keyword'],'fund':plan['config']['symbol'][2:]}
    with g.ThreadPoolExecutor(max_workers=3) as pool:
        jobs={name:pool.submit(data.news_search,query,now) for name,query in queries.items()}
        news={name:job.result() for name,job in jobs.items()}
    n=0
    for value in news.values():
        for item in value['items']:n+=1;item['id']=f'NR{n}'
    if any(not news[name]['items'] for name in ('market',plan['config']['symbol'])):raise ValueError('盘中市场或标的新闻缺失，保持旧计划失效')
    asset['valuation_snapshot']=etf.valuation
    asset['news_complete']=True
    snapshot=m.assess(feeds,{},plan['config'],now)
    asset['intraday_reference_evidence']={'as_of':now.isoformat(),'aligned_bar_at':end.isoformat(),
        'score':snapshot.get('score'),'adjusted_directions':snapshot.get('adjusted_directions'),
        'reference_contributions':snapshot.get('reference_contributions'),
        'quotes':{role:{'price':f.price,'quote_at':f.quote_at.isoformat(),'source':f.source,'health':health[role],'bid':f.bid,'ask':f.ask,'valuation':f.valuation} for role,f in feeds.items()},
        'fund_news_available':bool(news['fund']['items']),'note':'权重与代理关系仍为试行假设；新闻检索结果不等同基金官方公告已核实。'}
    research['limitations']=[text for text in research.get('limitations',[]) if not text.startswith('候选价格由前收盘')]+['本次候选仅使用当日闭合支撑压力；原日线指标只作背景，单源参考溢价不当作已核实IOPV。']
    research.update(analysis_phase='intraday_replan',account=account,budgets=budgets,assets=[asset],news=news,
                    intraday_replan={'version':VERSION,'as_of':now.isoformat(),'old_revision':plan['revision'],'old_config':plan['config'],
                                    'original_gap':original_gap,'evidence':evidence,'required_evidence_id':identifier,
                                    'allowed_sides':plan['config']['allowed_entry_sides'],'maximum_quantity':max_quantity,
                                    'note':'日线与完整周方向保留；日内价格仅由已闭合支撑压力重建。新版本发布后仍须新的闭合线及所有实时门槛。'})
    return research,evidence,g.fingerprint(account)

def model_payload(research):
    value=copy.deepcopy(research);symbols={a['holding']['symbol'] for a in value['assets']}
    value['portfolio_scope']={'holding_count':len(value['account']['holdings']),'nav':value['budgets']['nav'],
                              'note':'全部持仓已由程序计入净值和候选额度；模型仅决定本次assets中的目标，不输出其他持仓。'}
    value['account']['holdings']=[h for h in value['account']['holdings'] if h['symbol'] in symbols]
    return value


def proposal(decision,research,plan,job_id):
    records=g.validate_decisions(decision,research,datetime.fromisoformat(research['intraday_replan']['as_of']).date(),plan['config'],plan['analysis_id'])
    item=records[0];cfg=item['config'];a=item['analysis'];req=research['intraday_replan']
    if req['required_evidence_id'] not in a['wyckoff_analysis']['book_evidence_ids']:raise ValueError('模型没有引用当日双源闭合量价证据')
    if a['mode']=='observe' or not cfg['entry_enabled']:return item
    if not set(cfg['allowed_entry_sides']).issubset(set(req['allowed_sides'])):raise ValueError('盘中重规划不得扩大原计划方向')
    if cfg['trade_quantity']>req['maximum_quantity']:raise ValueError('盘中重规划不得增加原每笔份额上限')
    cfg.update(rule_version=m.policy_rule_version(cfg) if cfg.get('entry_setup_policy') else 'wm-v8-gap-replan',replan_parent_revision=plan['revision'])
    a['intraday_replan_evidence']=req['evidence']
    return item

def check_total_budget(plans,target,new_cfg,account,budgets):
    cash=Decimal(0);risk=Decimal(0)
    for p in plans:
        cfg=new_cfg if p['id']==target['id'] else p['config']
        if not cfg.get('entry_enabled',True):continue
        q=cfg['trade_quantity'];price=Decimal(str(cfg['buy_zone'][1]));stop=Decimal(str(cfg['stop_loss']))
        cash+=price*q+m.commission(price,q,cfg)
        risk+=max(price-stop+Decimal('.002'),Decimal(str(cfg['reverse_stop']))-Decimal(str(cfg['sell_floor']))+Decimal('.002'))*q+m.commission(price,q,cfg)+m.commission(stop,q,cfg)
    if cash>Decimal(account['cash'])*Decimal('.5') or risk>Decimal(budgets['daily_t_risk_budget']):raise ValueError('重规划后合计资金或压力损失超过组合预算')

def publish(store,old,item,research,evidence,account_hash,model,job_id,now):
    started=time.monotonic();base_now=now
    if not work_time(now):raise ValueError('已离开盘中重规划工作时段，不发布')
    plans=[p for p in store.all() if p['status']=='published' and p['config']['plan_date']==str(now.date())]
    current_account,markets,budgets,now=portfolio_inputs(store,plans,now)
    if g.fingerprint(current_account)!=account_hash:raise ValueError('模型分析期间账户或成交变化，拒绝发布')
    feeds,_=markets[old['id']];cfg=item['config'];etf=feeds['etf']
    _,health,end=m.aligned_feeds(feeds,now,cfg)
    if not end or any(not m.reference_ready(h) for h in health.values()):raise ValueError('发布前实时参照过期或不同步')
    cutoff=datetime.fromisoformat(evidence['cutoff'])
    if (now-cutoff).total_seconds()>cfg['bar_max_age_seconds']:raise ValueError('模型处理后双源基准已过期')
    anchor=Decimal(str(evidence['bars'][-1]['close']))
    if abs(Decimal(str(etf.price))/anchor-1)>Decimal(str(cfg['gap_limit'])):raise ValueError('模型处理期间价格偏离新基准超过原1%门槛')
    if not cfg['stop_loss']<etf.price<cfg['reverse_stop']:raise ValueError('新候选在发布前已突破自身失效边界')
    with m.locked(store.runtime):
        now=base_now+timedelta(seconds=time.monotonic()-started)
        if not work_time(now):raise ValueError('发布锁等待后已离开工作时段')
        _,health,end=m.aligned_feeds(feeds,now,cfg)
        if not end or any(not m.reference_ready(h) for h in health.values()) or (now-cutoff).total_seconds()>cfg['bar_max_age_seconds']:raise ValueError('发布锁等待后行情或基准过期')
        registry=store._read();plan=next(p for p in registry['plans'] if p['id']==old['id'])
        if plan['revision']!=old['revision'] or plan['config'].get('intraday_replan'):raise ValueError('计划版本已变化或当天已重规划')
        if g.fingerprint(account_view(store,registry))!=account_hash:raise ValueError('发布锁内账户已变化')
        for p in registry['plans']:
            if p['config']['symbol']!=cfg['symbol']:continue
            context=store.context(p)
            with (nullcontext() if context==store.runtime else m.locked(context)):
                state=m.load_state(context)
                if state.get('position') or state.get('completed',{}).get(str(now.date()),0)>=1 or any(x.get('at','').startswith(str(now.date())) for x in state.get('history',[])):
                    raise ValueError('已有持仓、当日回转或成交，拒绝改价')
        check_total_budget([p for p in registry['plans'] if p['status']=='published' and p['config']['plan_date']==str(now.date())],old,cfg,current_account,budgets)
        previous=copy.deepcopy(plan)
        cfg['policy_effective_at']=now.isoformat()
        cfg['intraday_replan']={'version':VERSION,'id':job_id,'source_revision':old['revision'],'basis_kind':'verified_closed_bar_close',
            'basis_price':str(anchor),'cutoff':evidence['cutoff'],'published_at':now.isoformat(),'sources_verified':True,
            'evidence_sha256':g.fingerprint(evidence),'original_gap_fraction':research['intraday_replan']['original_gap']['opening_gap_fraction']}
        m.validate_config(cfg)
        item['analysis'].update(skill_usage=model.get('skill_usage'),replan_model=model,replan_id=job_id)
        plan.update(config=cfg,analysis=item['analysis'],revision=plan['revision']+1,updated_at=now.isoformat(),
                    previous_versions=(plan.get('previous_versions',[])+[{'revision':previous['revision'],'config':previous['config'],'analysis':previous.get('analysis'),'updated_at':previous['updated_at'],'change':'gap_intraday_replan'}])[-10:])
        g.apply_execution_explanation(plan)
        report=g.load_report(store.runtime,now.date());report['plans']=[copy.deepcopy(plan) if p['id']==plan['id'] else p for p in report['plans']]
        report.update(summary=g.execution_summary(report['plans']),intraday_updated_at=now.isoformat())
        latest=m.storage.read_document(status_path(store,plan),{})
        latest.update(status='published',analysis_id=job_id,plan_date=str(now.date()),symbol=cfg['symbol'],revision=plan['revision'],finished_at=now.isoformat(),model=model,message='跳空后新计划已发布，等待发布后的闭合线及实时确认')
        store.db.save_workspace(registry,documents={status_path(store,plan):latest,store.runtime/'analysis'/str(now.date())/'report.json':report,
            store.runtime/'analysis'/str(now.date())/'intraday'/'publications'/f'{job_id}.json':
                {'analysis_id':job_id,'plan_date':str(now.date()),'status':'published','finished_at':now.isoformat(),'previous_plan':previous,'new_plan':plan,'model':model,'evidence':evidence}})
        return copy.deepcopy(plan)

def run(store,preview=False,now=None):
    now=now or datetime.now(m.CN)
    if not work_time(now):return {'status':'outside_replan_window','at':now.isoformat()}
    plans=[p for p in store.all() if p['status']=='published' and p['config']['plan_date']==str(now.date())]
    eligible=[];blocked_symbols=set()
    for existing in store.all():
        context=store.context(existing)
        with m.locked(context):state=m.load_state(context)
        if state.get('position') or state.get('completed',{}).get(str(now.date()),0)>=1 or any(x.get('at','').startswith(str(now.date())) for x in state.get('history',[])):blocked_symbols.add(existing['config']['symbol'])
    for plan in plans:
        cfg=plan['config'];latest=m.storage.read_document(status_path(store,plan),{})
        if cfg['symbol'] in blocked_symbols or cfg.get('intraday_replan') or not cfg.get('entry_enabled') or latest.get('attempts',0)>=MAX_ATTEMPTS:continue
        if latest.get('last_attempt_at') and (now-datetime.fromisoformat(latest['last_attempt_at'])).total_seconds()<RETRY_SECONDS:continue
        snap=m.storage.read_document(store.context(plan)/'snapshot.json',{})
        if snap.get('gap_check',{}).get('basis')!='opening' or snap['gap_check'].get('passed') is not False:continue
        eligible.append((latest.get('last_checked_at',''),plan,latest))
    if not eligible:return {'status':'no_eligible_gap_plan','at':now.isoformat()}
    _,plan,latest=min(eligible,key=lambda x:x[0]);job_id=uuid.uuid4().hex
    result={'status':'waiting','analysis_id':job_id,'plan_date':str(now.date()),'symbol':plan['config']['symbol'],'started_at':now.isoformat(),
            'last_checked_at':now.isoformat(),'attempts':latest.get('attempts',0),'last_attempt_at':latest.get('last_attempt_at'),'parent_revision':plan['revision']}
    folder=store.runtime/'analysis'/str(now.date())/'intraday'/'runs'
    try:
        research,evidence,account_hash=prepare(store,plan,plans,now)
        result.update(status='running',attempts=result['attempts']+1,last_attempt_at=now.isoformat())
        if not preview:g.atomic_json(status_path(store,plan),result)
        g.atomic_json(folder/f'{job_id}-inputs.json',research)
        request=model_payload(research);g.atomic_json(folder/f'{job_id}-model-inputs.json',request)
        try:decision,model=g.model_json(request,purpose='plan')
        except Exception as exc:
            result['model_request_error']=str(exc)[:240] if isinstance(exc,ValueError) else type(exc).__name__
            raise RuntimeError('model_request_failed') from None
        result['model']=model
        g.atomic_json(folder/f'{job_id}-model.json',{'decision':decision,'model':model})
        item=proposal(decision,research,plan,job_id)
        if not item['config']['entry_enabled']:
            result.update(status='model_observe',message='盘中重评估后模型或硬约束仍要求观望',disabled_reasons=item['analysis']['disabled_reasons'])
        elif preview:result.update(status='preview',candidate=item,model=model,evidence=evidence)
        else:
            published=publish(store,plan,item,research,evidence,account_hash,model,job_id,datetime.now(m.CN))
            result.update(status='published',message='跳空后新计划已发布，等待发布后的闭合线及实时确认',revision=published['revision'],model=model,
                prices={k:published['config'][k] for k in ('buy_zone','sell_zone','sell_floor','stop_loss','reverse_stop','take_profit')})
            try:m.notify(f"{plan['config']['symbol']} 日内重规划已发布｜版本{published['revision']}\n{g.execution_summary([published])}\n旧开盘跳空已留档；新版本按已验证闭合价格基准及原1%偏离门槛校验，必须等待发布后闭合线。仅通知，不自动下单。",'feishu')
            except (Exception,SystemExit) as exc:result['notification_error']=type(exc).__name__
    except ValueError as exc:result.update(status='waiting' if result['status']=='waiting' else 'rejected',message=str(exc)[:240])
    except Exception as exc:result.update(status='failed',message=type(exc).__name__)
    result['finished_at']=datetime.now(m.CN).isoformat()
    if result['attempts']>=MAX_ATTEMPTS and result['status'] not in ('published','preview'):
        result['retry_exhausted']=True;result['message']=result.get('message','')+'；已达当日3次模型重评估上限，保持观望'
    g.atomic_json(folder/f'{job_id}.json',result)
    if not preview:g.atomic_json(status_path(store,plan),result)
    return result

def main(argv=None):
    log=service_logging.setup('intraday-replan');started=time.monotonic()
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--runtime',default=str(m.DEFAULT_RUNTIME));parser.add_argument('--config',default=str(m.DEFAULT_CONFIG));parser.add_argument('--preview',action='store_true');args=parser.parse_args(argv)
    log.info('start preview=%s runtime=%s',args.preview,args.runtime)
    store=PlanStore(args.runtime,args.config);lock=(store.runtime/'intraday-replan.lock').open('a+')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        log.info('skipped reason=replan_busy elapsed=%.2fs',time.monotonic()-started)
        print(json.dumps({'status':'replan_busy'}));raise SystemExit(0)
    try:
        result=run(store,args.preview)
    except BaseException as exc:
        log.exception('failed error=%s elapsed=%.2fs',service_logging.exception_text(exc),time.monotonic()-started);raise
    g.atomic_json(store.runtime/'health/intraday-replan.json',{k:result.get(k) for k in ('status','at','started_at','finished_at','symbol','message')})
    log.info('done status=%s symbol=%s revision=%s elapsed=%.2fs',result.get('status'),result.get('symbol'),result.get('revision'),time.monotonic()-started)
    print(json.dumps({k:result.get(k) for k in ('status','analysis_id','symbol','revision','message')},ensure_ascii=False),flush=True)
    if result['status']=='failed':raise SystemExit(1)

if __name__=='__main__':main()
