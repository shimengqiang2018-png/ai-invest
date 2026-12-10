"""Bounded public 5m feeds for the live tail worker (stdlib only).

Quotes: Tencent batches, Sina as an independent fallback. Tencent volume is
hands (mainboard -> shares), amount is CNY 10k; Sina quote volume/amount are
shares/CNY. Sina 5m and Eastmoney 5m provide actual turnover, never an estimate
from price*volume. Tencent m5's seventh field is NOT turnover and is not used.
"""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import logging
import re
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

CN=ZoneInfo('Asia/Shanghai')
SCOPE=re.compile(r'(?:sh\.60[0135]|sz\.00[0123])\d{3}')
BATCH_SIZE=80
TIMEOUT=4
MAX_BYTES=1_000_000
COOLDOWN_SECONDS=60
LOG=logging.getLogger('ai_invest.overnight.live_tail.sources')
SINA_KLINE='https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_data=/CN_MarketDataService.getKLineData'
EASTMONEY_KLINE='https://push2his.eastmoney.com/api/qt/stock/kline/get'
MARKS=frozenset(f'{m//60:02d}:{m%60:02d}' for base in (570,780) for m in range(base+5,base+121,5))


class SourceUnavailable(ValueError):
    """No usable feed, including provider cooldown. The caller must not pass it."""


class ProviderGate:
    """Process-wide, thread-safe 1 request/sec and circuit after 2 failures.

    Keep the lock through a request as well, so provider calls never overlap.
    Wall-time sleeps are at most one second, network calls have a hard socket
    timeout. There is no tight retry loop and no host/domain rotation.
    """
    def __init__(self, monotonic=time.monotonic, sleep=time.sleep):
        self.lock=threading.Lock();self.clock=monotonic;self.sleep=sleep
        self.next_at=0.;self.failures=0;self.cooldown_until=0.

    def run(self, action):
        with self.lock:
            now=self.clock()
            if now<self.cooldown_until:raise SourceUnavailable('provider cooldown')
            delay=self.next_at-now
            if delay>0:self.sleep(min(delay,1.))
            self.next_at=self.clock()+1.
            try:value=action()
            except (OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
                self.failures+=1
                if self.failures>=2:self.cooldown_until=self.clock()+COOLDOWN_SECONDS
                raise SourceUnavailable(type(exc).__name__) from None
            self.failures=0;return value


_GATES={name:ProviderGate() for name in ('tencent','sina','eastmoney')}


def _codes(codes):
    values=list(codes)
    if not values or len(values)!=len(set(values)) or any(not isinstance(c,str) or not SCOPE.fullmatch(c) for c in values):
        raise ValueError('only unique current mainboard symbols are supported')
    return {c.replace('.',''):c for c in values}


def _number(value, *, positive=False, factor=1):
    if isinstance(value,bool) or value is None:raise ValueError('missing numeric data')
    try:number=Decimal(str(value))*factor
    except (InvalidOperation,TypeError,ValueError):raise ValueError('invalid numeric data') from None
    if not number.is_finite() or number<0 or positive and number<=0:raise ValueError('invalid numeric range')
    return format(number,'f')


def _quote(code,name,price,preclose,volume,amount,stamp,now,source,upper=None,lower=None):
    if now.tzinfo is None or stamp.tzinfo is None or stamp>now+timedelta(seconds=2):raise ValueError('future/naive quote')
    if stamp.date()!=now.date():raise ValueError('quote is not from the current day')
    name=str(name).strip()
    if name in ('','-','未知','None','null'):raise ValueError('missing security name')
    return dict(code=code,name=name,price=_number(price,positive=True),preclose=_number(preclose,positive=True),
                volume=_number(volume),amount=_number(amount),quote_at=stamp.isoformat(),source=source,
                upper_limit=_number(upper,positive=True) if upper not in (None,'','-','0',0) else None,
                lower_limit=_number(lower,positive=True) if lower not in (None,'','-','0',0) else None)


def parse_tencent_quotes(content,codes,now):
    wanted=_codes(codes);result={}
    text=content.decode('gb18030') if isinstance(content,bytes) else str(content)
    for symbol,body in re.findall(r'v_((?:sh|sz)\d{6})="([^"]*)"',text):
        if symbol not in wanted or wanted[symbol] in result:raise ValueError('unexpected or duplicate quote symbol')
        values=body.split('~')
        if len(values)<49:continue
        code=wanted[symbol]
        if values[2]!=code[3:]:raise ValueError('quote code mismatch')
        try:
            stamp=datetime.strptime(values[30],'%Y%m%d%H%M%S').replace(tzinfo=CN)
            result[code]=_quote(code,values[1],values[3],values[4],_number(values[6],factor=100),
                                _number(values[37],factor=10_000),stamp,now,'tencent',values[47],values[48])
        except (ValueError,TypeError,OverflowError):continue
    if not result:raise ValueError('Tencent returned no usable quotes')
    return result


def parse_sina_quotes(content,codes,now):
    wanted=_codes(codes);result={}
    text=content.decode('gb18030') if isinstance(content,bytes) else str(content)
    for symbol,body in re.findall(r'hq_str_((?:sh|sz)\d{6})="([^"]*)"',text):
        if symbol not in wanted or wanted[symbol] in result:raise ValueError('unexpected or duplicate quote symbol')
        q=body.split(',')
        if len(q)<32:continue
        try:
            stamp=datetime.strptime(q[30]+' '+q[31],'%Y-%m-%d %H:%M:%S').replace(tzinfo=CN)
            code=wanted[symbol]
            # Sina does not publish price limits in this payload. Never infer
            # +/-10%: IPOs and special treatment have different exchange rules.
            result[code]=_quote(code,q[0],q[3],q[2],q[8],q[9],stamp,now,'sina')
        except (ValueError,TypeError,OverflowError):continue
    if not result:raise ValueError('Sina returned no usable quotes')
    return result


def _http_get(url,*,headers=None,timeout=TIMEOUT,max_bytes=MAX_BYTES):
    if timeout>TIMEOUT or max_bytes>MAX_BYTES:raise ValueError('request exceeds adapter budget')
    with urlopen(Request(url,headers=headers or {'User-Agent':'Mozilla/5.0'}),timeout=timeout) as response:
        content=response.read(max_bytes+1)
    if len(content)>max_bytes:raise ValueError('response exceeds 1MB')
    return content


def fetch_quotes(codes,now=None,*,transport=None,clock=None,gates=None,deadline=None):
    """Bounded batches; partial output is explicit via missing dict keys.

    Missing Tencent rows get one Sina fallback. If both providers fail a batch,
    the whole call still returns successful other batches; if none succeeded,
    raise SourceUnavailable. Parent coverage checks decide whether to proceed.
    """
    wanted=_codes(codes);transport=transport or _http_get;gates=gates or _GATES
    clock=clock or (lambda:datetime.now(CN));now=now or clock();result={}
    if deadline is None:
        label=now.strftime('%H:%M:%S')
        if '14:30:00'<=label<'14:32:00':deadline=now.replace(hour=14,minute=32,second=0,microsecond=0)
        elif '14:50:00'<=label<'14:52:00':deadline=now.replace(hour=14,minute=52,second=0,microsecond=0)
    if deadline is not None and deadline.tzinfo is None:raise ValueError('quote deadline must include timezone')
    all_codes=list(wanted.values())
    for start in range(0,len(all_codes),BATCH_SIZE):
        if deadline is not None and clock()>=deadline:break
        batch=all_codes[start:start+BATCH_SIZE]
        for source in ('tencent','sina'):
            if deadline is not None and clock()>=deadline:break
            missing=[c for c in batch if c not in result]
            if not missing:break
            symbols=','.join(c.replace('.','') for c in missing)
            url=('https://qt.gtimg.cn/q=' if source=='tencent' else 'https://hq.sinajs.cn/list=')+symbols
            def request():
                if deadline is not None and clock()>=deadline:raise SourceUnavailable('snapshot deadline expired')
                raw=transport(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn/'},timeout=TIMEOUT,max_bytes=MAX_BYTES)
                parser=parse_tencent_quotes if source=='tencent' else parse_sina_quotes
                return parser(raw,missing,clock())
            try:result.update(gates[source].run(request))
            except (SourceUnavailable,OSError,ValueError) as exc:
                LOG.warning('quotes source=%s unavailable=%s batch=%s',source,type(exc).__name__,start//BATCH_SIZE)
    if not result:raise SourceUnavailable('all quote sources unavailable or cooling down')
    return result


def _bar(stamp,row,now):
    if stamp.second or stamp.minute%5 or stamp.strftime('%H:%M') not in MARKS:raise ValueError('invalid 5m end label')
    if stamp.date()>now.date() or stamp>now+timedelta(minutes=5):raise ValueError('future 5m timestamp')
    opening,high,low,close=(_number(row[k],positive=True) for k in ('open','high','low','close'))
    if not Decimal(low)<=min(Decimal(opening),Decimal(close))<=max(Decimal(opening),Decimal(close))<=Decimal(high):raise ValueError('invalid OHLC')
    volume=_number(row['volume']);amount=_number(row['amount'])
    if (Decimal(volume)>0 and Decimal(amount)<=0) or (Decimal(volume)==0 and Decimal(amount)!=0):raise ValueError('inconsistent volume/turnover')
    return dict(day=stamp.date().isoformat(),time=stamp.strftime('%H:%M'),open=opening,high=high,low=low,close=close,volume=volume,amount=amount)


def _feed(raw_rows,code,now,source,identity_verified):
    _codes([code])
    if now.tzinfo is None:raise ValueError('now must be timezone aware')
    bars=[];previous=None
    for stamp,row in raw_rows:
        if previous is not None and stamp<=previous:raise ValueError('duplicate/unsorted 5m timestamps')
        previous=stamp
        bar=_bar(stamp,row,now)
        if stamp.date()==now.date() and stamp<=now-timedelta(seconds=20):bars.append(bar)
    if not bars:raise ValueError('no completed current-day 5m bars')
    return dict(code=code,source=source,period=5,adjustment='raw',identity_verified=identity_verified,
                fetched_at=now.isoformat(),bars=bars)


def parse_sina_bars(content,code,now):
    """Sina scale=5 uses shares/CNY; symbol is request-bound, not echoed."""
    text=content.decode('utf-8') if isinstance(content,bytes) else str(content)
    start,end=text.find('['),text.rfind(']')
    if start<0 or end<=start:raise ValueError('Sina 5m payload is not an array')
    rows=json.loads(text[start:end+1])
    if not isinstance(rows,list) or not rows:raise ValueError('empty Sina 5m array')
    normalized=[]
    for row in rows:
        if not isinstance(row,dict) or not {'day','open','high','low','close','volume','amount'}<=set(row):raise ValueError('Sina 5m is missing real turnover')
        stamp=datetime.strptime(str(row['day']),'%Y-%m-%d %H:%M:%S').replace(tzinfo=CN)
        normalized.append((stamp,row))
    return _feed(normalized,code,now,'sina',False)


def parse_eastmoney_bars(payload,code,now):
    _codes([code]);data=payload.get('data')
    if payload.get('rc')!=0 or not isinstance(data,dict):raise ValueError('Eastmoney data unavailable')
    if str(data.get('code'))!=code[3:] or str(data.get('market'))!=('1' if code.startswith('sh.') else '0'):
        raise ValueError('Eastmoney 5m code/exchange mismatch')
    rows=data.get('klines')
    if not isinstance(rows,list) or not rows:raise ValueError('empty Eastmoney 5m bars')
    normalized=[]
    for raw in rows:
        fields=str(raw).split(',')
        if len(fields)<7:raise ValueError('Eastmoney 5m is missing real turnover')
        stamp=datetime.strptime(fields[0],'%Y-%m-%d %H:%M').replace(tzinfo=CN)
        normalized.append((stamp,dict(open=fields[1],close=fields[2],high=fields[3],low=fields[4],
                                      volume=_number(fields[5],factor=100),amount=fields[6])))
    return _feed(normalized,code,now,'eastmoney',True)


def fetch_bars(code,now=None,*,transport=None,gates=None):
    """One Sina attempt then independent Eastmoney fallback; never m1 synthesis."""
    _codes([code]);now=now or datetime.now(CN);transport=transport or _http_get;gates=gates or _GATES
    for source in ('sina','eastmoney'):
        if source=='sina':
            url=SINA_KLINE+'?'+urlencode({'symbol':code.replace('.',''),'scale':5,'ma':'no','datalen':320})
        else:
            url=EASTMONEY_KLINE+'?'+urlencode({'secid':('1.' if code.startswith('sh.') else '0.')+code[3:],
                 'beg':now.strftime('%Y%m%d'),'end':now.strftime('%Y%m%d'),'klt':5,'fqt':0,'lmt':1000,
                 'fields1':'f1,f2,f3,f4,f5,f6','fields2':'f51,f52,f53,f54,f55,f56,f57'})
        def request():
            raw=transport(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn/'},timeout=TIMEOUT,max_bytes=MAX_BYTES)
            value=parse_sina_bars(raw,code,now) if source=='sina' else parse_eastmoney_bars(json.loads(raw),code,now)
            if now.strftime('%H:%M:%S')>='14:50:20':
                marks=[r['time'] for r in value['bars'] if r['time']<='14:50']
                expected=sorted(t for t in MARKS if t<='14:50')
                if marks!=expected:raise ValueError('incomplete 46-bar cutoff slice')
            return value
        try:return gates[source].run(request)
        except (SourceUnavailable,OSError,ValueError) as exc:
            LOG.warning('5m source=%s code=%s unavailable=%s',source,code,type(exc).__name__)
    raise SourceUnavailable('no real-amount 5m feed available (sources failed or cooling down)')
