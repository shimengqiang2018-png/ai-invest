"""Bounded independent HTTP backups for the raw A-share history collector.

故障转移顺序：BaoStock -> Sina -> Eastmoney -> Tencent
（腾讯的多个域名别名视为同一个源，避免把同一份数据当成「多源交叉验证」）。

统一口径：
* 只抓主板、只保留 adjustflag=3 的原始价；
* 成交量统一换算成「股」，成交额单位统一为「元」；
* 源不提供的字段保持空值，不做估算；
* 每一行都记录真实来源 source 与质量标记 quality，便于审计和后续重采。

新浪的日线解码器 vendor 自 MIT 许可的 AKShare，只在本地 MiniRacer 中执行，
不会执行供应商返回的任意网络 JS。
"""
from collections import OrderedDict, defaultdict
import calendar as month_calendar
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

try:
    from . import ashare_history as history
except ImportError:
    import ashare_history as history

CN = ZoneInfo('Asia/Shanghai')
PROVIDERS = ('baostock', 'sina', 'eastmoney', 'tencent')
# 数据质量优先级：同一天/同一分钟只能选一个源，绝不把多个源拼进同一段序列。
SOURCE_RANK = {'baostock': 4, 'sina': 3, 'sina_daily_aggregate': 3, 'eastmoney': 2, 'tencent': 1}


class SourceUnavailable(history.BaoStockFatal):
    pass


def number(value, optional=False):
    """把供应商数值规范成 Decimal 字符串；optional 时空值/'-' 原样返回 ''。"""
    if value in ('', None, '-') and optional:
        return ''
    if isinstance(value, bool):
        raise ValueError('boolean is not a market numeric value')
    n = Decimal(str(value))
    if not n.is_finite() or n < 0:
        raise ValueError('invalid market numeric value')
    return format(n, 'f')


def validate_bar(row):
    """校验单根 bar 的 OHLC 包络、成交额与日期；不合法直接抛 ValueError。"""
    values = {k: Decimal(number(row[k])) for k in ('open','high','low','close','volume')}
    if not (0 < values['low'] <= min(values['open'],values['close'])
            <= max(values['open'],values['close']) <= values['high']):
        raise ValueError('source OHLC envelope is invalid')
    number(row.get('amount'), optional=True)
    date.fromisoformat(row['date'])
    return row


class MultiSourceAPI:
    """与 BaoStockAPI 接口兼容的多源门面。

    对上层保持 ``query_stock_basic / query_trade_dates / query_history_k_data_plus``
    三个方法不变；内部按优先级尝试不同源，并把每个源的冷却状态持久化到
    ``source-health.json``，避免进程重启后立刻再次冲击故障源。
    """
    def __init__(self, root, primary=None, *, timeout=10, throttle=1.5, clock=time.time,
                 log=history.log_stdio, fetcher=None):
        self.root=Path(root);self.primary=primary or history.BaoStockAPI(retries=1,transport_seconds=timeout)
        self.timeout=min(20,max(1,float(timeout)));self.throttle=max(1.5,float(throttle))
        self.clock=clock;self.log=log;self.fetcher=fetcher;self.cache=OrderedDict()
        self.last_call=0;self.metadata_origin='';self.calendar_origin='';self._calendar=None
        self._vm=None;self._primary_ready=False;self._last_source='';self.health={}
        try:
            value=json.loads((self.root/'source-health.json').read_text())
            if isinstance(value,dict):self.health={k:v for k,v in value.items() if isinstance(v,dict)}
        except (OSError,ValueError):pass

    @property
    def policy_version(self):
        """写入 manifest 的策略版本，便于区分「BaoStock 在线」与「纯 HTTP 降级」结果。"""
        return 'independent-v1-' + ('bao-live' if self._primary_ready else 'http')

    @property
    def last_history_source(self):
        """最近一次历史行情实际使用的源（'baostock' 或降级 HTTP 源）。"""
        return self._last_source

    def _save(self):
        """原子写 source-health.json（临时文件 + replace）。"""
        self.root.mkdir(parents=True,exist_ok=True)
        temp=self.root/('source-health.tmp.'+str(os.getpid()))
        temp.write_text(json.dumps(self.health,ensure_ascii=False,indent=2));temp.replace(self.root/'source-health.json')

    def _ready(self,key):
        """该源当前是否已过冷却期；没有记录或 retry_after 非有限值都视为可用。"""
        try:until=float(self.health.get(key,{}).get('retry_after_epoch',0))
        except (TypeError,ValueError):until=0
        return not math.isfinite(until) or until<=self.clock()

    def _primary_wait_seconds(self,key='baostock',limit=45):
        """Seconds worth waiting for a short primary cooldown, else 0.

        During a 30s transient cooldown the old fast-fail path marked every
        pending 5m/15m partition as failed, one after another.  Waiting out a
        short cooldown is cheaper than retrying dozens of partitions later.
        Long quota bans are never waited on.
        """
        try:until=float(self.health.get(key,{}).get('retry_after_epoch',0))
        except (TypeError,ValueError):return 0
        delay=until-self.clock()
        return delay if math.isfinite(delay) and 0<delay<=limit else 0

    def _ok(self,key,**detail):
        """记录一次成功；相同细节 60 秒内不重复落盘，减少高频写。"""
        old=self.health.get(key,{})
        if old.get('state')=='ok' and all(old.get(k)==v for k,v in detail.items()) and self.clock()-old.get('last_success_epoch',0)<60:return
        self.health[key]={'state':'ok','at':datetime.now(CN).isoformat(),'retry_after_epoch':0,'last_success_epoch':self.clock(),**detail};self._save()

    def _fail(self,key,exc):
        """记录失败并按错误类型决定冷却时长。

        * BaoStock 10001011：6 小时（额度/封禁类）
        * HTTP 403/429：15 分钟
        * 瞬时网络错误（连接超时/断开、10002007）：30 秒
        * 普通 ValueError/404：前两次不冷却，第三次起 120 秒
        * 其他：120 秒

        A six-worker run can lose one TCP connect while the other workers are
        still healthy.  The old blanket 120s cooldown then idled every worker
        for two minutes.  Transient transport errors are retried quickly; a
        real quota/ban signal still uses the long cooldown above.
        """
        message=str(exc)[:300];failures=int(self.health.get(key,{}).get('failures',0))+1
        transient=(isinstance(exc,(TimeoutError,ConnectionError))
                   or getattr(exc,'errno',None) in (32,101,104,110)
                   or any(token in message.lower() for token in
                          ('timed out','timeout','网络接收错误','10002007',
                           'connection reset','connection aborted')))
        seconds=(21600 if '10001011' in message
                 else 900 if getattr(exc,'code',0) in (403,429)
                 else 30 if transient else 120)
        if isinstance(exc,ValueError) or getattr(exc,'code',0)==404:
            seconds=0 if failures<3 else 120
        until=self.clock()+seconds
        self.health[key]={'state':'cooldown' if seconds else 'rejected','at':datetime.now(CN).isoformat(),'error':message,
            'retry_after_epoch':until,'retry_after':datetime.fromtimestamp(until,CN).isoformat(),'failures':failures}
        self._save();self.log('[source cooldown] %s %ss: %s'%(key,seconds,message))

    def _http(self,url):
        """带节流、超时与 12MB 上限的单次 HTTP GET，返回 UTF-8 文本。"""
        wait=self.throttle-(self.clock()-self.last_call)
        if wait>0:time.sleep(wait)
        self.last_call=self.clock()
        if self.fetcher:return self.fetcher(url)
        with urlopen(Request(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn/'}),timeout=self.timeout) as response:
            body=response.read(12_000_001)
        if len(body)>12_000_000:raise ValueError('source response exceeds bounded size')
        return body.decode('utf-8')

    def _cached(self,key,fn):
        """15 分钟内存缓存（最多 8 项），用于同一轮采集内复用股票列表/日历/日线。"""
        entry=self.cache.get(key)
        if entry and self.clock()-entry[0]<900:
            self.cache.move_to_end(key);return entry[1]
        value=fn();self.cache[key]=(self.clock(),value);self.cache.move_to_end(key)
        while len(self.cache)>8:self.cache.popitem(last=False)
        return value

    @staticmethod
    def _backup_minute_covers(start,end,frequency):
        """Whether the whole requested minute window is in backup-source range.

        Vendors only expose a short recent tail (Sina 5m ≈2 months, 15m ≈6
        months).  Trying them for a 2020-2025 partition only burns HTTP
        timeouts and cannot produce a complete year.
        """
        lookback=45 if frequency=='5' else 150
        return start >= datetime.now(CN).date()-timedelta(days=lookback)

    def _decode(self,text):
        """用 MiniRacer 执行 vendor 的新浪日线解码函数；首次调用才初始化 VM。"""
        match=re.search(r'=\s*"([^"\r\n]+)"',text)
        if not match:raise ValueError('Sina encoded payload not found')
        if self._vm is None:
            from py_mini_racer import py_mini_racer
            self._vm=py_mini_racer.MiniRacer()
            self._vm.eval((Path(__file__).parent/'vendor/sina_kline_decode.js').read_text(),timeout=3000)
        result=self._vm.call('d',match[1],timeout=5000,max_memory=64*1024*1024)
        if not isinstance(result,list) or not result:raise ValueError('Sina decoder returned empty payload')
        return result

    def login(self):
        """登录 BaoStock 主源；失败不抛出，后续调用会自动走 HTTP 备用源。"""
        if self._ready('baostock'):
            try:self.primary.login();self._primary_ready=True;self._ok('baostock')
            except Exception as exc:self._primary_ready=False;self._fail('baostock',exc)
        self.log('[sources] auto failover enabled: baostock,sina,eastmoney,tencent')

    def logout(self):
        """只在主源确实登录成功时登出。"""
        if self._primary_ready:self.primary.logout()

    def _primary(self,method,*args,**kwargs):
        """调用 BaoStock 主源；任何异常都转成 SourceUnavailable 交给上层降级。"""
        if not self._ready('baostock'):raise SourceUnavailable('BaoStock is in cooldown')
        try:
            if not self._primary_ready:self.primary.login();self._primary_ready=True
            value=getattr(self.primary,method)(*args,**kwargs);self._ok('baostock');return value
        except Exception as exc:
            self._primary_ready=False;self._fail('baostock',exc);raise SourceUnavailable(str(exc)) from exc

    def _connection(self):
        """只读打开 manifest.sqlite，用于读取缓存的股票/日历。"""
        return sqlite3.connect((self.root/'manifest.sqlite').resolve().as_uri()+'?mode=ro',uri=True)

    def _stock_stamps(self):
        with self._connection() as conn:return conn.execute('SELECT MAX(updated_at) FROM securities').fetchall()

    def query_stock_basic(self,code=''):
        """股票基础信息：BaoStock -> 新浪全量列表 -> 当日已有缓存。"""
        try:
            result=self._primary('query_stock_basic',code);self.metadata_origin='baostock';return result
        except SourceUnavailable:pass
        fields=['code','code_name','ipoDate','outDate','type','status']
        with self._connection() as conn:
            existing={r[0]:list(r) for r in conn.execute('SELECT code,name,ipo_date,out_date,type,status FROM securities')}
        stamp=max((str(r[0] or '') for r in self._stock_stamps()),default='')
        if len(existing)>=1500 and stamp[:10]==datetime.now(CN).date().isoformat():
            self.metadata_origin='cache';self._ok('stocks:cache',updated_at=stamp)
            return fields,[r for r in existing.values() if not code or r[0]==code]
        if self._ready('sina:stocks'):
            try:
                def fetch():
                    url='https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/'
                    count=json.loads(self._http(url+'Market_Center.getHQNodeStockCount?node=hs_a'))
                    total=int(count)
                    if not 3500<=total<=10000:raise ValueError('Sina stock-list total is invalid')
                    records=[];seen=set()
                    for page in range(1,(total+99)//100+1):
                        raw=json.loads(self._http(url+'Market_Center.getHQNodeData?'+urlencode(dict(page=page,num=100,sort='symbol',asc=1,node='hs_a'))))
                        if not isinstance(raw,list) or not raw:raise ValueError('Sina stock-list page is empty')
                        for r in raw:
                            symbol=r['symbol'];ticker=symbol[:2]+'.'+symbol[2:]
                            if ticker in seen:raise ValueError('duplicate source stock')
                            seen.add(ticker)
                            if not history.MAIN_BOARD_RE.fullmatch(ticker):continue
                            old=existing.get(ticker,[ticker,r['name'],'','','1','1'])
                            records.append([ticker,r['name'],old[2],'','1','1'])
                    if len(seen)!=total or len(records)<1500:raise ValueError('Sina full stock-list count mismatch')
                    return records
                rows=self._cached('stock_basic',fetch);self.metadata_origin='sina';self._ok('sina:stocks',rows=len(rows))
                return fields,[r for r in rows if not code or r[0]==code]
            except history.GuardExceeded:raise
            except Exception as exc:self._fail('sina:stocks',exc)
        if not existing:raise SourceUnavailable('No current stock metadata or cached universe available')
        self.metadata_origin='cache';self.log('[source] cached stock metadata retained with original timestamps')
        return fields,[r for r in existing.values() if not code or r[0]==code]

    def query_trade_dates(self,start,end):
        """交易日历：BaoStock -> 新浪交易日文件 -> manifest 缓存。"""
        try:self.calendar_origin='baostock';return self._primary('query_trade_dates',start,end)
        except SourceUnavailable:pass
        if self._ready('sina:calendar'):
            try:
                def fetch():
                    rows=self._decode(self._http('https://finance.sina.com.cn/realstock/company/klc_td_sh.txt'))
                    days=sorted({str(r)[:10] for r in rows})
                    for d in days:date.fromisoformat(d)
                    if len(days)<5000 or days[0]>'2018-01-01':raise ValueError('Sina calendar coverage is invalid')
                    return days
                days=self._cached('calendar',fetch);known=set(days);last=days[-1]
                if end.isoformat()>last:raise ValueError('Sina calendar does not cover requested end')
                result=[];cursor=start
                while cursor<=end:result.append((cursor.isoformat(),int(cursor.isoformat() in known)));cursor+=timedelta(days=1)
                self.calendar_origin='sina';self._calendar=known;self._ok('sina:calendar',last=last);return result
            except history.GuardExceeded:raise
            except Exception as exc:self._fail('sina:calendar',exc)
        with self._connection() as conn:
            rows=conn.execute('SELECT date,is_trading_day FROM calendar WHERE date BETWEEN ? AND ? ORDER BY date',(start.isoformat(),end.isoformat())).fetchall()
        if len(rows)!=(end-start).days+1:raise SourceUnavailable('No provider/calendar cache covers requested dates')
        self.calendar_origin='cache';return rows

    def _daily(self,provider,code):
        """抓取并规范化单个源的日线；返回按日期升序、无重复的行。"""
        symbol=code.replace('.','')
        def fetch():
            if provider=='sina':
                raw=self._decode(self._http('https://finance.sina.com.cn/realstock/company/'+symbol+'/hisdata_klc2/klc_kl.js'))
                rows=[];previous=None
                for record in raw:
                    day=str(record['date'])[:10]
                    # Sina compression carries explicit prevclose overrides on corporate-action
                    # dates; otherwise its preceding raw close is the reference close.
                    prev=record.get('prevclose',previous)
                    row={'date':day,'code':code,'adjustflag':'3','source':'sina','quality':'historical_st_unknown',
                         'preclose':number(prev,True),'isST':'','tradestatus':'1' if Decimal(str(record['volume']))>0 else ''}
                    row.update({k:number(record.get(k),k=='amount') for k in ('open','high','low','close','volume','amount')})
                    previous=record['close']
                    if min(Decimal(row[k]) for k in ('open','high','low','close'))<=0:continue
                    rows.append(validate_bar(row))
            elif provider=='eastmoney':
                url='https://push2his.eastmoney.com/api/qt/stock/kline/get?'+urlencode(dict(secid=('1.' if code.startswith('sh.') else '0.')+code[3:],klt=101,fqt=0,beg='19900101',end='20991231',lmt=100000,fields1='f1,f2,f3,f4,f5,f6',fields2='f51,f52,f53,f54,f55,f56,f57'))
                reply=json.loads(self._http(url));data=reply.get('data') or {}
                if data.get('code')!=code[3:]:raise ValueError('Eastmoney identity missing/mismatched')
                rows=[]
                for line in data.get('klines',[]):
                    day,o,c,h,l,v,a,*_=line.split(',')
                    row=dict(date=day,code=code,open=number(o),close=number(c),high=number(h),low=number(l),volume=number(Decimal(v)*100),amount=number(a),adjustflag='3',source='eastmoney',quality='historical_st_preclose_unknown',isST='',tradestatus='1' if Decimal(v)>0 else '',preclose='')
                    rows.append(validate_bar(row))
            else:
                rows=[]
                for year in range(2020,datetime.now(CN).year+1):
                    param=f'{symbol},day,{year}-01-01,{year}-12-31,640,'
                    reply=json.loads(self._http('https://ifzq.gtimg.cn/appstock/app/fqkline/get?'+urlencode({'param':param})))
                    node=(reply.get('data') or {}).get(symbol)
                    if not isinstance(node,dict) or not isinstance(node.get('day'),list):raise ValueError('Tencent raw daily identity/key missing')
                    for day,o,c,h,l,v,*_ in node['day']:
                        if not f'{year}-01-01'<=day<=f'{year}-12-31':raise ValueError('Tencent daily outside requested year')
                        row=dict(date=day,code=code,open=number(o),close=number(c),high=number(h),low=number(l),volume=number(Decimal(v)*100),amount='',adjustflag='3',source='tencent',quality='amount_historical_st_preclose_unknown',isST='',tradestatus='1' if Decimal(v)>0 else '',preclose='')
                        rows.append(validate_bar(row))
            if not rows:raise ValueError('source daily response is empty')
            dates=[r['date'] for r in rows]
            if dates!=sorted(set(dates)):raise ValueError('daily source dates duplicate/unordered')
            return rows
        return self._cached((provider,'d',code),fetch)

    def _minute(self,provider,code,frequency):
        """抓取并规范化单个源的 5/15 分钟线；只接受交易所规则的结束标签。"""
        symbol=code.replace('.','')
        def fetch():
            if provider=='sina':
                text=self._http('https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData?'+urlencode(dict(symbol=symbol,scale=frequency,ma='no',datalen=1970)))
                raw=json.loads(text.split('=(',1)[1].rsplit(');',1)[0]);items=[]
                if not isinstance(raw,list):raise ValueError('Sina minute response is not a list')
                for r in raw:items.append((r['day'],r['open'],r['close'],r['high'],r['low'],r['volume'],r.get('amount','')))
                multiplier=1
            elif provider=='eastmoney':
                url='https://push2his.eastmoney.com/api/qt/stock/kline/get?'+urlencode(dict(secid=('1.' if code.startswith('sh.') else '0.')+code[3:],klt=frequency,fqt=0,beg='19900101',end='20991231',lmt=10000,fields1='f1,f2,f3,f4,f5,f6',fields2='f51,f52,f53,f54,f55,f56,f57'))
                node=json.loads(self._http(url)).get('data') or {}
                if node.get('code')!=code[3:]:raise ValueError('Eastmoney minute identity missing/mismatched')
                items=[tuple(line.split(',')[:7]) for line in node.get('klines',[])];multiplier=100
            else:
                reply=json.loads(self._http('https://ifzq.gtimg.cn/appstock/app/kline/mkline?'+urlencode(dict(param=f'{symbol},m{frequency},,320'))))
                node=(reply.get('data') or {}).get(symbol)
                if not isinstance(node,dict) or not isinstance(node.get('m'+frequency),list):raise ValueError('Tencent raw minute identity/key missing')
                items=[(r[0][:4]+'-'+r[0][4:6]+'-'+r[0][6:8]+' '+r[0][8:10]+':'+r[0][10:12],*r[1:6],'') for r in node['m'+frequency]];multiplier=100
            rows=[]
            for stamp,o,c,h,l,v,a in items:
                at=datetime.fromisoformat(stamp);minute=at.hour*60+at.minute;step=int(frequency)
                if not any(base<minute<=base+120 and (minute-base)%step==0 for base in (570,780)):raise ValueError('minute is not an exchange end label')
                row=dict(date=at.date().isoformat(),time=at.strftime('%Y%m%d%H%M')+'00000',code=code,open=number(o),high=number(h),low=number(l),close=number(c),volume=number(Decimal(v)*multiplier),amount=number(a,True),adjustflag='3',source=provider,quality='vendor_minute_boundaries'+('_amount_unknown' if a in ('',None) else ''))
                rows.append(validate_bar(row))
            if not rows:raise ValueError('recent minute source returned empty payload')
            keys=[r['time'] for r in rows]
            if keys!=sorted(set(keys)):raise ValueError('minute source duplicate/unordered timestamps')
            return rows
        return self._cached((provider,frequency,code),fetch)

    def _aggregate(self,rows,frequency):
        """把日线聚合成周线/月线，只输出已经自然结束且日历确认的周期。"""
        groups=defaultdict(list)
        for r in rows:
            d=date.fromisoformat(r['date']);key=d.isocalendar()[:2] if frequency=='w' else (d.year,d.month)
            groups[key].append(r)
        calendar=self._calendar
        if calendar is None:
            with self._connection() as conn:calendar={r[0] for r in conn.execute('SELECT date FROM calendar WHERE is_trading_day=1')}
        ends={}
        for day in sorted(calendar):
            d=date.fromisoformat(day);key=d.isocalendar()[:2] if frequency=='w' else (d.year,d.month);ends[key]=day
        output=[]
        for key,part in sorted(groups.items()):
            first=date.fromisoformat(part[0]['date'])
            natural_end=(date(first.year,first.month,month_calendar.monthrange(first.year,first.month)[1])
                         if frequency=='m' else first+timedelta(days=4-first.weekday()))
            today=datetime.now(CN).date()
            # A cache ending at the requested cutoff is not proof that a period ended.
            if natural_end>today and (not calendar or max(calendar)<natural_end.isoformat()):continue
            # Exclude incomplete weeks/months; no future closing price is invented.
            if ends.get(key)!=part[-1]['date']:continue
            item=dict(part[-1]);item.update(open=part[0]['open'],high=number(max(Decimal(r['high']) for r in part)),low=number(min(Decimal(r['low']) for r in part)),volume=number(sum(Decimal(r['volume']) for r in part)),amount=number(sum(Decimal(r['amount']) for r in part)) if all(r.get('amount') not in ('',None) for r in part) else '',source=part[-1]['source']+'_daily_aggregate',quality='derived_from_daily')
            output.append(item)
        return output

    def query_history_k_data_plus(self,code,fields,start,end,frequency,adjustflag='3'):
        """统一历史行情入口：主源优先，失败后按 sina -> eastmoney -> tencent 降级。

        返回值始终附带 source/quality 两列；所有源都不可用时抛
        SourceUnavailable，而不是返回空数据冒充成功。
        """
        if not history.MAIN_BOARD_RE.fullmatch(code) or adjustflag!='3' or frequency not in history.FREQ_SPEC:
            raise ValueError('only normalized current mainboard raw history is supported')
        minute_only=(frequency in ('5','15')
                     and not self._backup_minute_covers(start,end,frequency))
        if minute_only:
            wait=self._primary_wait_seconds()
            if wait>0:
                time.sleep(wait+0.2)
        try:
            names,rows=self._primary('query_history_k_data_plus',code,fields,start,end,frequency,adjustflag=adjustflag)
            if rows or minute_only:
                # A successful empty historical response is a source gap,
                # not an outage. Recent-only backups cannot fill this window.
                self._last_source='baostock'
                return [*names,'source','quality'],[list(r)+['baostock',''] for r in rows]
        except SourceUnavailable:pass
        if minute_only:
            raise history.BaoStockQueryError(
                'primary unavailable; %s backup covers only a recent window' % frequency)
        attempts=0;empty_window=False
        for provider in ('sina','eastmoney','tencent'):
            key=provider+(':minute' if frequency in ('5','15') else ':daily')
            if not self._ready(key):continue
            try:
                attempts+=1
                rows=self._minute(provider,code,frequency) if frequency in ('5','15') else self._daily(provider,code)
                if frequency in ('w','m'):rows=self._aggregate(rows,frequency)
                selected=[r for r in rows if start.isoformat()<=r['date']<=end.isoformat()]
                self._ok(key,actual_first=rows[0]['date'] if rows else None,actual_last=rows[-1]['date'] if rows else None)
                if not selected:empty_window=True;continue
                self._last_source=provider
                names=[*fields,'source','quality']
                return names,[[r.get(f,'') for f in names] for r in selected]
            except history.GuardExceeded:raise
            except Exception as exc:self._fail(key,exc)
        if empty_window:return [*fields,'source','quality'],[]
        if attempts:
            raise history.BaoStockQueryError('No valid provider rows for this security; inspect source-health.json')
        raise SourceUnavailable('All independent sources in cooldown; inspect source-health.json')


def merge_rows(existing, incoming, frequency, stats=None):
    """Keep richer/high-priority bars; never splice providers within one minute day.

    日/周：按行优先保留「有成交额 + 源优先级更高」的版本。
    月：同月仅保留截至日期最新的整根 bar；同日期再比较完整性与来源。
    5/15 分钟：以「天」为单位整段选择，绝不出现同一天一半来自 A 源、一半来自 B 源。

    stats 是可选的可变字典，目前只在月线合并时填充，供调用方汇总日志：
      input_rows / output_rows  合并前后行数
      duplicate_rows            被丢弃的旧快照数（input_rows - output_rows）
      superseded_existing       被 incoming 新快照取代的 existing 月份数
    """
    def rank(row):
        source=row.get('source','baostock').split('_daily_aggregate')[0]
        return (int(row.get('amount') not in ('',None)),SOURCE_RANK.get(source,0))
    def bump(name):
        if stats is not None:
            stats[name] = stats.get(name, 0) + 1
    if frequency in {'m', 'w'}:
        months = {}
        origins = {}
        if stats is not None:
            stats.setdefault('duplicate_rows', 0)
            stats.setdefault('superseded_existing', 0)
        # 月线口径：同一自然月只保留一根 bar。
        # 未收盘月线的日期会随交易日推进（如 11-20 → 11-23 → 11-27），
        # 这些是同一根累计 bar 的不同快照，既不能按日期并存，也不能相加量额。
        # 先比截至日期，日期新者胜；同日期再比「成交额是否齐全 + 源优先级」，
        # 同级时接受后到的值，便于用供应商修正覆盖旧值。
        # 只挑选整行，不从旧快照补字段，也不做跨快照拼接。
        for origin, part in (('existing', existing), ('incoming', incoming)):
            for row in part.values():
                at = date.fromisoformat(row['date'])
                month = ((at.year, at.month) if frequency == 'm' else at.isocalendar()[:2])
                previous = months.get(month)
                if (previous is None
                        or (at.isoformat(), rank(row)) >= (previous['date'], rank(previous))):
                    if previous is not None:
                        bump('duplicate_rows')
                        if origins[month] == 'existing' and origin == 'incoming':
                            bump('superseded_existing')
                    months[month] = row
                    origins[month] = origin
                else:
                    bump('duplicate_rows')
        output = {(row['date'],): row for row in months.values()}
        if stats is not None:
            stats['input_rows'] = len(existing) + len(incoming)
            stats['output_rows'] = len(output)
        return output
    if frequency not in {'5','15'}:
        output=dict(existing)
        for key,row in incoming.items():
            if key not in output or rank(row)>=rank(output[key]):output[key]=row
        return output
    output={};old_days=defaultdict(dict);new_days=defaultdict(dict)
    for k,r in existing.items():old_days[k[0]][k]=r
    for k,r in incoming.items():new_days[k[0]][k]=r
    for day in sorted(set(old_days)|set(new_days)):
        old=dict(old_days[day]);new=new_days[day]
        old_sources={r.get('source','baostock') for r in old.values()};new_sources={r.get('source','baostock') for r in new.values()}
        if old_sources==new_sources:
            old.update(new);chosen=old
        else:
            def score(part):
                return (len(part),sum(r.get('amount') not in ('',None) for r in part.values()),max((rank(r)[1] for r in part.values()),default=0))
            chosen=new if score(new)>score(old) else old
        output.update(chosen)
    return output
