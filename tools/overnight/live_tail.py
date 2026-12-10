"""Live 14:50 mainboard signals: prior-session cache + dated public feeds.

No broker integration. Signal != fill. No 1m input or fabricated turnover.
Snapshot market context is observed at 14:50..14:52, unlike the archival
exact-14:50 profile; decisions only follow that observation, never precede it.
"""
from contextlib import contextmanager
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal as D
import csv
import json
import logging
import os
from pathlib import Path
import sqlite3

from . import five_minute as base, five_enhanced as enhanced, industry_history, latest_universe
from .five_risk import build_plan
from .runtime import trading_day, previous_session, worker_lock
from .monitor_five import write_json

CN=base.CN
VERSION='live-tail-five-v1'
CUTOFF='14:50'
DEADLINE='14:55'
DECISION_CUTOFF='14:54:20'
LOG=logging.getLogger('ai_invest.overnight.live_tail')


def state_dir(path=None):
    return Path(path or os.getenv('AI_INVEST_LIVE_TAIL_ROOT','/var/lib/ai-invest-intraday/live-tail'))


def _result(now,status='data_unavailable',reason=''):
    return dict(day=now.date().isoformat(),at=now.isoformat(),status=status,reason=reason,
                version=VERSION,profile='enhanced',cutoff=CUTOFF,deadline=DEADLINE,candidates=[],
                coverage={},delivery={'status':'disabled'},manual_only=False,automatic_orders=False,
                context_note='市场/行业使用14:50至14:52实时报价；个股形态使用截至14:50的46根5分钟线；非历史版完全相同的截面',
                parameters=enhanced._plain(asdict(enhanced.Policy())))


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def read_status(runtime=None,now=None):
    now=now or datetime.now(CN)
    try:
        result=_read(state_dir(runtime)/'status.json')
    except (OSError,ValueError):return _result(now,'not_started','等待尾盘信号任务首次运行')
    if result.get('delivery',{}).get('status') in ('pending','sending'):
        try:
            uri=(state_dir(runtime)/'signals.sqlite').resolve().as_uri()+'?mode=ro'
            with sqlite3.connect(uri,uri=True,timeout=2) as conn:
                saved=conn.execute('SELECT status,at,detail FROM deliveries WHERE key=?',(result.get('delivery_key'),)).fetchone()
            if saved and saved[0]!='sending':
                result['delivery']={'status':saved[0],'at':saved[1],'reason':saved[2]}
            elif (now-datetime.fromisoformat(result['at'])).total_seconds()>20:
                result['delivery']={'status':'unknown','at':result['at'],'reason':'通知受理未确认，任务可能中断；不自动重复发送'}
        except (OSError,ValueError,TypeError,sqlite3.Error):
            result['delivery']={'status':'unknown','reason':'通知回执暂不可读，不等同于发送成功'}
    result['current_day']=result.get('day')==now.date().isoformat()
    if not result['current_day'] or (result.get('candidates') and now.strftime('%H:%M')>=DEADLINE):
        result['original_status']=result['status'];result['status']='expired'
        result['reason']='历史或已过14:55有效期的信号，不可作为当前买入指令'
    return result


def _cache(path,now):
    cache=_read(path/'prepared.json')
    if cache['day']!=now.date().isoformat() or cache['version']!=VERSION:
        raise ValueError('缺少当日盘前准备缓存')
    if cache['as_of']!=previous_session(now.date()).isoformat():
        raise ValueError('盘前缓存未覆盖上一交易日')
    return cache


def _load_industry(root,directory,now):
    """Refresh the official classification once/day; bounded 7-day outage cache."""
    path=directory/'industry-history.json'
    previous=None
    for candidate in (path,root/'industry-history.json'):
        try:
            value=industry_history.load(candidate)
            stamp=datetime.fromisoformat(value.metadata['downloaded_at']).astimezone(CN)
            age=(now.date()-stamp.date()).days
            if age<0:continue
            if previous is None or stamp>previous[0]:previous=(stamp,age,value)
            if age==0:return value,{'status':'available','downloaded_at':stamp.isoformat(),'age_days':0}
        except (OSError,ValueError,KeyError):continue
    try:
        raw,meta=industry_history.download(directory/'industry-source',timeout=12)
        industry_history.convert_xls(raw,path,provenance=_read(meta))
        value=industry_history.load(path)
        return value,{'status':'available','downloaded_at':value.metadata['downloaded_at'],'age_days':0}
    except (OSError,ValueError,ImportError) as exc:
        LOG.warning('industry refresh unavailable error=%s',type(exc).__name__)
        if previous is not None and previous[1]<=7:
            return previous[2],{'status':'cached','downloaded_at':previous[0].isoformat(),'age_days':previous[1],
                               'note':'官方分类刷新失败，使用不超过7日的已校验快照；并非已确认当日更新'}
        raise ValueError('官方行业刷新失败且无7日内可用分类快照') from None


def prepare(root=None,runtime=None,now=None):
    now=now or datetime.now(CN);day=now.date().isoformat();directory=state_dir(runtime)
    root=Path(root) if root is not None else base.history_root()
    directory.mkdir(parents=True,exist_ok=True)
    with worker_lock(directory/'worker') as acquired:
        if not acquired:return _result(now,'running','另一个尾盘任务正在运行')
        result=_result(now,'preparing','正在校验前20日日线与前5日同时间分钟数据')
        try:
            if not trading_day(now.date()):return _result(now,'market_closed','交易所日历确认休市')
            write_json(directory/'status.json',result)
            cutoff=previous_session(now.date()).isoformat()
            with base._connection(root) as conn:
                days=[r[0] for r in conn.execute('SELECT date FROM calendar WHERE date<=? AND is_trading_day=1 ORDER BY date DESC LIMIT 20',(cutoff,))][::-1]
            if len(days)!=20 or days[-1]!=cutoff:raise ValueError('历史日历或上一交易日日线未就绪')
            pool_info,stocks=latest_universe.load(root,now)
            if not pool_info['available']:raise ValueError(pool_info['reason'])
            if (now.date()-datetime.fromisoformat(pool_info['snapshot_date']).date()).days>7:
                raise ValueError('当前股票池超过7日未更新')
            industry,industry_state=_load_industry(root,directory,now)
            records={};reasons=Counter()
            for i,stock in enumerate(stocks):
                code=stock['code'];row={'code':code,'name':stock['name'],'history_valid':False,'trend':False,'sector':None}
                records[code]=row
                assigned=industry.as_of(code,day)
                if assigned:row['sector']=assigned['l1_code']
                try:
                    daily=base._window(root,'d',code,set(days))
                    if len(daily)!=20 or daily[cutoff].get('tradestatus')!='1':raise ValueError('日线不足或上一交易日停牌')
                    closes=[base._number(daily[d],'close',True) for d in days]
                    means=[sum(closes[-n:],D(0))/n for n in (5,10,20)]
                    row['trend']=means[0]>means[1]>means[2]
                    row['last_close']=str(closes[-1])
                    bars=base._window(root,'5',code,set(days[-5:]))
                    cash=volume=D(0)
                    for d in days[-5:]:
                        if sorted(t for rd,t in bars if rd==d)!=base.MARKS:raise ValueError('前5日同时间分钟线不足')
                        for t in base.MARKS:
                            r=bars[d,t];o,h,l,c=[base._number(r,k,True) for k in ('open','high','low','close')]
                            v=base._number(r,'volume');a=base._number(r,'amount')
                            if not l<=min(o,c)<=max(o,c)<=h or (v>0 and a<=0) or (v==0 and a!=0):raise ValueError('历史分钟数据损坏')
                            cash+=a;volume+=v
                    if cash<=0 or volume<=0:raise ValueError('前5日同时间成交为空')
                    row.update(history_valid=True,typical_cash=str(cash/5),typical_volume=str(volume/5))
                except (OSError,ValueError,KeyError,ArithmeticError,StopIteration,csv.Error):reasons['missing_or_invalid_history']+=1
                if i%250==0:LOG.info('prepare processed=%s total=%s',i,len(stocks))
            cache=dict(day=day,as_of=cutoff,version=VERSION,at=now.isoformat(),previous=days,
                       universe=pool_info,stocks=records,source=industry.metadata.get('source_url'),industry_state=industry_state,reasons=dict(reasons))
            # A compact statistic cache, not a second copy of annual bars.
            write_json(directory/'prepared.json',cache)
            result.update(status='ready',reason='盘前准备完成，等待14:30市场快照与14:50选股',
                          coverage={'target_stocks':len(records),'history_complete':sum(r['history_valid'] for r in records.values()),
                                    'trend_stocks':sum(r['trend'] and r['history_valid'] for r in records.values())},industry=industry_state)
        except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
            result.update(status='data_unavailable',reason=str(exc)[:180])
        write_json(directory/'status.json',result)
        return result


def _number(value,positive=False):
    return base._number({'value':str(value)},'value',positive)


def _quotes_valid(quotes,codes,now,start,end,max_age=120):
    valid={}
    for code in codes:
        try:
            q=quotes[code]
            if q['code']!=code:continue
            stamp=datetime.fromisoformat(q['quote_at'])
            if stamp.tzinfo is None or stamp.date()!=now.date() or stamp>now+timedelta(seconds=2):continue
            if not start<=stamp.strftime('%H:%M:%S')<=end or (now-stamp).total_seconds()>max_age:continue
            if not str(q['name']).strip() or 'ST' in q['name'].upper() or '退' in q['name']:continue
            for k in ('price','preclose','volume','amount'):_number(q[k],True)
            valid[code]=q
        except (KeyError,TypeError,ValueError,ArithmeticError):continue
    return valid


def capture(root=None,runtime=None,now=None,fetcher=None,clock=None):
    clock=clock or (lambda:datetime.now(CN))
    now=now or clock();directory=state_dir(runtime)
    with worker_lock(directory/'worker') as acquired:
        if not acquired:return _result(now,'running','另一个尾盘任务正在运行')
        try:
            if not trading_day(now.date()):return _result(now,'market_closed','休市')
            if not '14:30:20'<=now.strftime('%H:%M:%S')<'14:32:00':
                return _result(now,'expired','14:30市场快照只能在14:30:20至14:32之间采集')
            cache=_cache(directory,now)
            try:
                existing=_read(directory/'market-1430.json')
                if existing.get('day')==cache['day'] and len(existing.get('quotes',{}))>=len(cache['stocks'])*.95:
                    return {'day':cache['day'],'status':'ready','quote_stocks':len(existing['quotes']),'target_stocks':len(cache['stocks'])}
            except (OSError,ValueError,KeyError):pass
            if fetcher is None:
                from .live_tail_sources import fetch_quotes as fetcher
            quotes=fetcher(list(cache['stocks']),now)
            valid=_quotes_valid(quotes,cache['stocks'],clock(),'14:30:00','14:32:00')
            result={'day':cache['day'],'at':now.isoformat(),'quotes':valid}
            write_json(directory/'market-1430.json',result)
            return {'day':cache['day'],'status':'ready','quote_stocks':len(valid),'target_stocks':len(cache['stocks'])}
        except (OSError,ValueError,KeyError) as exc:return _result(now,'data_unavailable',str(exc)[:180])


def market_inputs(cache,quotes,earlier,now):
    features={};assignments={}
    for code,stock in cache['stocks'].items():
        if stock.get('sector'):assignments[code]=stock['sector']
        if not stock.get('history_valid') or code not in quotes or code not in earlier:continue
        q=quotes[code];p=earlier[code]
        # The paired universe is chosen independently of trend or gain filters.
        features[code]={'code':code,'change':_number(q['price'],True)/_number(q['preclose'],True)-1,
                        'change_1430':_number(p['price'],True)/_number(p['preclose'],True)-1,
                        'cash':_number(q['amount'],True),'typical_cash':_number(stock['typical_cash'],True)}
    market=enhanced.market_context(features,len(cache['stocks']))
    sectors=enhanced.sector_context(features,assignments,market) if market['status']=='pass' else {}
    return features,market,sectors


def completed_bars(feed,code,day):
    if feed.get('code')!=code or feed.get('period')!=5 or feed.get('adjustment')!='raw':raise ValueError('分钟代码/周期/复权不匹配')
    bars={};previous=None
    for row in feed['bars']:
        if row['day']!=day:continue
        t=row['time']
        if t>CUTOFF:continue
        if t not in base.MARKS or (previous is not None and t<=previous):raise ValueError('5分钟标签错误或重复乱序')
        previous=t
        bars[day,t]={k:str(row[k]) for k in ('open','high','low','close','volume','amount')}
    if len(bars)!=46:raise ValueError('当日截至14:50的46根5分钟线不完整')
    return bars


def evaluate(cache,quotes,earlier,feeds,now):
    """Deterministic decision; no clock/network/database/notifications inside."""
    result=_result(now);features,market,sectors=market_inputs(cache,quotes,earlier,now)
    result['market']=enhanced._plain(market);result['sectors']=enhanced._plain(sectors)
    result['industry']=cache.get('industry_state',{})
    coverage=result['coverage']={'target_stocks':len(cache['stocks']),'quote_stocks':len(quotes),
                                'paired_stocks':len(features),'minute_required':0,'minute_complete':0}
    if market['status']!='pass':
        result.update(status='no_signal' if market['status']=='blocked' else 'data_unavailable',reason=market['reason'])
        return result
    reasons=Counter();selected=[]
    for code,stock in cache['stocks'].items():
        if not stock['history_valid'] or not stock['trend'] or code not in features:continue
        # Wider prefilter protects exact-bar 3%-5% candidates from small quote drift.
        # It is only an acquisition optimization; final 3%-5% applies to the bar.
        if not D('.025')<=features[code]['change']<=D('.055'):continue
        sector=stock.get('sector')
        sector_status=sectors.get(sector,{}).get('status')
        if sector_status!='pass':
            reasons['industry_unavailable' if sector_status in (None,'data_unavailable') else 'industry_blocked']+=1
            continue
        if features[code]['change']-market['median_change']<enhanced.Policy().relative_strength:
            reasons['relative_strength']+=1;continue
        coverage['minute_required']+=1
        try:
            if code not in feeds:raise ValueError('未取得5分钟线')
            bars=completed_bars(feeds[code],code,result['day'])
            q=quotes[code]
            if abs(_number(q['preclose'],True)/_number(stock['last_close'],True)-1)>D('.002'):
                reasons['corporate_action_or_preclose_conflict']+=1;continue
            row,reason=base.evaluate_completed(code,q['name'],result['day'],bars,str(q['preclose']),stock['typical_volume'])
            if reason in ('invalid_data','missing_minutes'):raise ValueError(reason)
            coverage['minute_complete']+=1;reasons[reason]+=1
            if not row:continue
            sector=stock.get('sector')
            if not sector or sectors.get(sector,{}).get('status')!='pass':reasons['industry_blocked']+=1;continue
            if features[code]['change']-market['median_change']<enhanced.Policy().relative_strength:reasons['relative_strength']+=1;continue
            cash=volume=D(0);vwaps={}
            for t in base.MARKS:
                cash+=_number(bars[result['day'],t]['amount']);volume+=_number(bars[result['day'],t]['volume'])
                vwaps[t]=cash/volume if volume else None
            structure=enhanced.breakout_retest(result['day'],bars,vwaps)
            if not structure:reasons['ordered_retest_missing']+=1;continue
            current=_number(q['price'],True);cap=_number(row['limit_price'],True)
            # A stale reference is not a current buy signal; do not chase above cap.
            if not max(_number(structure['support'],True),_number(row['price'],True)*D('.997'))<current<=cap:reasons['price_outside_entry']+=1;continue
            upper=_number(q.get('upper_limit') or 0)
            lower=_number(q.get('lower_limit') or 0)
            if upper<=0 or lower<=0:reasons['limit_state_unavailable']+=1;continue
            if not lower<current<upper:reasons['limit_locked']+=1;continue
            row.update(industry='申万 '+sector,structure=enhanced._plain(structure),side='buy',
                       quote_at=q['quote_at'],current_price=float(current),source=feeds[code]['source'],
                       relative_strength_pct=float((features[code]['change']-market['median_change'])*100),
                       trade_plan=build_plan(str(row['limit_price']),str(structure['support']),support_time=structure['retest_time'],symbol=code))
            selected.append(row)
        except (OSError,KeyError,TypeError,ValueError,ArithmeticError):reasons['missing_or_invalid_live_bars']+=1
    selected.sort(key=lambda r:(-r['relative_strength_pct'],r['pullback_pct'],-r['volume_ratio'],r['code']))
    seen=set()
    for row in selected:
        if row['industry'] in seen:continue
        result['candidates'].append(row);seen.add(row['industry'])
        if len(result['candidates'])==2:break
    incomplete=coverage['minute_complete']<coverage['minute_required'] or reasons['industry_unavailable']>0 or reasons['limit_state_unavailable']>0
    result.update(status=('partial' if incomplete else 'signals') if result['candidates'] else ('data_unavailable' if incomplete else 'no_signal'),
                  reason=f"已核验 {coverage['minute_complete']}/{coverage['minute_required']} 只候选所需分钟数据，符合完整增强规则 {len(result['candidates'])} 只；信号不代表成交",
                  filter_reasons=dict(reasons))
    return result


@contextmanager
def _db(directory):
    directory.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(directory/'signals.sqlite',timeout=10)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY,day TEXT,at TEXT,status TEXT,payload TEXT);
        CREATE TABLE IF NOT EXISTS signals(day TEXT,code TEXT,side TEXT,payload TEXT,created_at TEXT,
            PRIMARY KEY(day,code,side));
        CREATE TABLE IF NOT EXISTS deliveries(key TEXT PRIMARY KEY,day TEXT,status TEXT,at TEXT,detail TEXT);
        CREATE TABLE IF NOT EXISTS signal_deliveries(day TEXT,code TEXT,status TEXT,at TEXT,PRIMARY KEY(day,code));
    ''')
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def publish(result,directory,notify=None,clock=None):
    """Persist before POST; dedupe both messages and individual signal symbols.

    HTTP timeouts have ambiguous remote acceptance. Those signals remain
    visible as unknown and are not automatically sent twice after a crash.
    """
    clock=clock or (lambda:datetime.now(CN));directory=state_dir(directory)
    result=dict(result);now=clock()
    if result.get('candidates') and (result['day']!=now.date().isoformat() or now.strftime('%H:%M:%S')>=DECISION_CUTOFF):
        result.update(status='expired',candidates=[],reason='已过决策窗口或跨日，禁止补发买入信号；14:55全部失效')
    result['at']=now.isoformat()
    with _db(directory) as conn:
        issued={r[0] for r in conn.execute('SELECT code FROM signals WHERE day=?',(result['day'],))}
        room=max(0,2-len(issued));allowed=[]
        for row in result['candidates']:
            if row['code'] in issued:allowed.append(row)
            elif room>0:
                allowed.append(row);issued.add(row['code']);room-=1
        if result['candidates'] and not allowed:
            result.update(status='no_signal',reason='当天已产生2只信号，不新增标的；请核验已收到的信号与实际持仓')
        result['candidates']=allowed
        result['issued_today_count']=len(issued)
        identity=','.join(sorted(r['code'] for r in allowed))
        key=result['day']+':'+VERSION+':'+('buy:'+identity if identity else result['status'])
        result['delivery_key']=key
        conn.execute('INSERT INTO runs(day,at,status,payload) VALUES(?,?,?,?)',
                     (result['day'],result['at'],result['status'],json.dumps(result,ensure_ascii=False)))
        for row in allowed:
            conn.execute('INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?)',
                         (result['day'],row['code'],'buy',json.dumps(row,ensure_ascii=False),result['at']))
        saved=conn.execute('SELECT status,at,detail FROM deliveries WHERE key=?',(key,)).fetchone()
        if saved:
            result['delivery']={'status':'unknown' if saved[0]=='sending' else saved[0],'at':saved[1],'reason':saved[2]}
            write_json(directory/'status.json',result)
            return result
        states={r[0]:(r[1],r[2]) for r in conn.execute('SELECT code,status,at FROM signal_deliveries WHERE day=?',(result['day'],))}
        fresh=[r for r in allowed if r['code'] not in states]
        if allowed and not fresh:
            unknown=any(states[r['code']][0]!='sent' for r in allowed)
            result['delivery']={'status':'unknown' if unknown else 'sent',
                                'at':max(states[r['code']][1] for r in allowed),
                                'reason':'逐标的去重：不重复发送已受理或受理未确认的信号'}
            write_json(directory/'status.json',result)
            return result
        if notify is None:
            result['delivery']={'status':'disabled','reason':'通知未启用'}
        else:
            # Reserve the symbols before POST; status-file loss cannot duplicate them.
            conn.execute('INSERT INTO deliveries VALUES(?,?,?,?,?)',(key,result['day'],'sending',result['at'],'等待飞书受理'))
            for row in fresh:
                conn.execute('INSERT INTO signal_deliveries VALUES(?,?,?,?)',(result['day'],row['code'],'sending',result['at']))
            conn.commit()
            result['delivery']={'status':'pending','at':result['at']}
            write_json(directory/'status.json',result)
            try:
                from .live_tail_notice import render
                payload={**result,'candidates':fresh if allowed else []}
                accepted=notify(render(payload))
                if not isinstance(accepted,dict) or accepted.get('errcode')!=0 or 'feishu' not in accepted.get('accepted_channels',[]):
                    raise RuntimeError('未取得飞书受理回执')
                state='sent';detail='飞书已受理，非成交确认'
            except (Exception,SystemExit) as exc:
                state='unknown';detail='通知受理未确认（'+type(exc).__name__+'），停止自动重复发送，请查看工作台'
                LOG.warning('notification unconfirmed type=%s',type(exc).__name__)
            result['delivery']={'status':state,'at':clock().isoformat(),'reason':detail}
            conn.execute('UPDATE deliveries SET status=?,at=?,detail=? WHERE key=?',
                         (state,result['delivery']['at'],detail,key))
            for row in fresh:
                conn.execute('UPDATE signal_deliveries SET status=?,at=? WHERE day=? AND code=?',
                             (state,result['delivery']['at'],result['day'],row['code']))
    write_json(directory/'status.json',result)
    return result


def _required(cache,features,sectors,median_change):
    return [code for code,s in cache['stocks'].items() if s['history_valid'] and s['trend']
            and code in features and D('.025')<=features[code]['change']<=D('.055')
            and sectors.get(s.get('sector'),{}).get('status')=='pass'
            and features[code]['change']-median_change>=enhanced.Policy().relative_strength]


def tick(root=None,runtime=None,now=None,*,quote_fetcher=None,bar_fetcher=None,notify=None,clock=None):
    """One bounded live decision, retriable until 14:54. No backdated signal."""
    clock=clock or (lambda:datetime.now(CN));now=now or clock()
    directory=state_dir(runtime);directory.mkdir(parents=True,exist_ok=True)
    with worker_lock(directory/'worker') as acquired:
        if not acquired:return _result(now,'running','另一个尾盘任务正在运行')
        result=_result(now)
        try:
            if not trading_day(now.date()):return _result(now,'market_closed','交易所日历确认休市')
            if now.strftime('%H:%M:%S')<'14:50:25':return _result(now,'ready','等待14:50完成线发布宽限结束')
            if now.strftime('%H:%M:%S')>='14:54:20':
                # Diagnostics are allowed after close, actionable buys are not.
                prior=read_status(directory,now)
                if prior['day']==now.date().isoformat() and prior['status'] in ('signals','no_signal','partial','expired'):
                    return prior
                return publish(_result(now,'expired','本次已错过尾盘采集决策窗口；不补发买入信号'),directory,notify,clock)
            prior=read_status(directory,now)
            if prior['day']==now.date().isoformat() and (prior.get('candidates') or prior['status']=='no_signal'):
                return prior
            cache=_cache(directory,now)
            if quote_fetcher is None or bar_fetcher is None:
                from . import live_tail_sources as sources
                quote_fetcher=quote_fetcher or sources.fetch_quotes
                bar_fetcher=bar_fetcher or sources.fetch_bars
            earlier=_read(directory/'market-1430.json')
            if earlier['day']!=cache['day']:raise ValueError('缺少当日14:30市场快照')
            running=_result(now,'running','正在采集市场快照并核验5分钟增强规则')
            write_json(directory/'status.json',running)
            try:captured=_read(directory/'market-1450.json')
            except (OSError,ValueError):captured={}
            reusable=captured.get('day')==cache['day']
            if reusable:
                cached_market=market_inputs(cache,captured['quotes'],earlier['quotes'],clock())[1]
                reusable=cached_market['status']!='data_unavailable'
            if reusable:
                quotes=captured['quotes']
            else:
                if clock().strftime('%H:%M:%S')>='14:52:00':raise ValueError('缺少14:50至14:52的有效市场快照，不能用更晚行情冒充')
                raw=quote_fetcher(list(cache['stocks']),clock())
                quotes=_quotes_valid(raw,cache['stocks'],clock(),'14:50:00','14:52:00')
                write_json(directory/'market-1450.json',{'day':cache['day'],'at':clock().isoformat(),'quotes':quotes})
            features,market,sectors=market_inputs(cache,quotes,earlier['quotes'],clock())
            feeds={}
            if market['status']=='pass':
                from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
                required=_required(cache,features,sectors,market['median_change'])
                minutes=directory/'minutes'/cache['day'];minutes.mkdir(parents=True,exist_ok=True)
                pending_codes=[]
                for code in required:
                    try:
                        feed=_read(minutes/(code+'.json'));completed_bars(feed,code,cache['day']);feeds[code]=feed
                    except (OSError,ValueError,KeyError,TypeError):pending_codes.append(code)
                def collect(code):
                    if clock().strftime('%H:%M:%S')>='14:53:50':return None
                    value=bar_fetcher(code,clock());completed_bars(value,code,cache['day'])
                    write_json(minutes/(code+'.json'),value)
                    return value
                # At most two in-flight requests, no unbounded queued market work.
                with ThreadPoolExecutor(max_workers=2) as pool:
                    todo=iter(pending_codes);active={}
                    def submit():
                        if clock().strftime('%H:%M:%S')>='14:53:50':return
                        code=next(todo,None)
                        if code is not None:active[pool.submit(collect,code)]=code
                    submit();submit()
                    while active:
                        done,_=wait(active,return_when=FIRST_COMPLETED)
                        for future in done:
                            code=active.pop(future)
                            try:
                                value=future.result()
                                if value:feeds[code]=value
                            except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:
                                LOG.warning('5m unavailable code=%s error=%s',code,type(exc).__name__)
                            submit()
            result=evaluate(cache,quotes,earlier['quotes'],feeds,clock())
            if result['candidates']:
                # Refresh only the selected names, after the full computation.
                fresh=quote_fetcher([r['symbol'] for r in result['candidates']],clock())
                valid=_quotes_valid(fresh,[r['symbol'] for r in result['candidates']],clock(),'14:50:00','14:54:59',max_age=30)
                kept=[]
                for row in result['candidates']:
                    q=valid.get(row['symbol'])
                    if not q:continue
                    price=_number(q['price'],True);support=_number(row['structure']['support'],True)
                    upper=_number(q.get('upper_limit') or 0);lower=_number(q.get('lower_limit') or 0)
                    if not (max(support,_number(row['price'],True)*D('.997'))<price<=_number(row['limit_price'],True)
                            and lower>0 and upper>0 and lower<price<upper):continue
                    row.update(current_price=float(price),quote_at=q['quote_at']);kept.append(row)
                if len(kept)!=len(result['candidates']):
                    result['reason']='部分或全部候选的最新报价/价格区间已失效；停止追价'
                result['candidates']=kept
                if not kept:result['status']='data_unavailable'
            return publish(result,directory,notify,clock)
        except (OSError,ValueError,KeyError,TypeError,RuntimeError,sqlite3.Error) as exc:
            result.update(status='data_unavailable',reason=str(exc)[:180],candidates=[])
            LOG.warning('live decision unavailable error=%s',type(exc).__name__)
            return publish(result,directory,notify,clock)
