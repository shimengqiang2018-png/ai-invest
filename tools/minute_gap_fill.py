"""Validate and aggregate public minute snapshots for targeted archive repairs.

No network access here. The caller must preserve source URL, pinned revision,
raw-day evidence and checksums. Original providers' good days are never mixed
with a second provider inside the same trading day.
"""
from datetime import datetime
from decimal import Decimal

SOURCE='hf_neigezhu_1m'
QUALITY='public_1m_derived;raw_price_daily_verified;float_storage;upstream_undisclosed'


def decimal(value):
    result=Decimal(str(value))
    if not result.is_finite() or result<0:raise ValueError('non-finite or negative numeric value')
    return result


def price(value):
    raw=decimal(value);rounded=raw.quantize(Decimal('.01'))
    if abs(raw-rounded)>Decimal('.0005'):raise ValueError('price is not an unadjusted cent price')
    return rounded


def expected_labels(frequency):
    return {f'{m//60:02d}{m%60:02d}' for b in (570,780)
            for m in range(b+int(frequency),b+121,int(frequency))}


def validate_day(bars,reference,code,day,frequency):
    if frequency not in ('5','15'):raise ValueError('unsupported patch frequency')
    labels=set();active=[]
    if reference['date']!=day or reference['code']!=code:raise ValueError('reference identity mismatch')
    for row in bars:
        if row['date']!=day or row['code']!=code or row.get('adjustflag')!='3':raise ValueError('bar identity/adjustment mismatch')
        stamp=row['time']
        if len(stamp)!=17 or not stamp.isdigit() or stamp[:8]!=day.replace('-','') or stamp[12:]!='00000':raise ValueError('invalid timestamp')
        mark=stamp[8:12]
        if mark in labels:raise ValueError('duplicate interval')
        labels.add(mark)
        nums={k:decimal(row[k]) for k in ('open','high','low','close','volume','amount')}
        if nums['volume']!=nums['volume'].to_integral_value():raise ValueError('fractional shares')
        zero=nums['volume']==0 and nums['amount']==0
        if not(zero and all(nums[k]==0 for k in ('open','high','low','close'))):
            if not 0<nums['low']<=min(nums['open'],nums['close'])<=max(nums['open'],nums['close'])<=nums['high']:raise ValueError('OHLC inconsistent')
        if nums['volume']>0:
            if nums['amount']<=0:raise ValueError('traded interval lacks amount')
            active.append(row)
        elif nums['amount']!=0:raise ValueError('amount without traded shares')
    if labels!=expected_labels(frequency):raise ValueError('incomplete day interval labels')
    if not active:raise ValueError('no traded bars in candidate day')
    active.sort(key=lambda r:r['time'])
    ohlc=[decimal(active[0]['open']),max(decimal(r['high']) for r in active),
          min(decimal(r['low']) for r in active),decimal(active[-1]['close'])]
    for k,v in zip(('open','high','low','close'),ohlc):
        if v!=decimal(reference[k]):raise ValueError('daily raw '+k+' mismatch')
    volume=sum(decimal(r['volume']) for r in bars)
    if volume!=decimal(reference['volume']):raise ValueError('daily volume mismatch')
    amount=sum(decimal(r['amount']) for r in bars);error=abs(amount-decimal(reference['amount']))
    tolerance=max(Decimal('1'),decimal(reference['amount'])*Decimal('.000001'))
    if error>tolerance:raise ValueError('daily amount mismatch beyond float-storage allowance')
    return {'volume':str(volume),'amount':str(amount),'amount_error':str(error),'amount_tolerance':str(tolerance)}


def aggregate_1m(rows,reference,code,day,frequency):
    if frequency not in ('5','15'):raise ValueError('unsupported aggregation')
    exchange=code[:2].upper();symbol=code.split('.')[1];minutes={}
    for row in rows:
        at=row['timestamp']
        if isinstance(at,str):at=datetime.fromisoformat(at)
        if at.date().isoformat()!=day or row['symbol']!=symbol or row['exchange']!=exchange:raise ValueError('minute identity/date mismatch')
        if at.second or at.microsecond:raise ValueError('non-minute timestamp')
        m=at.hour*60+at.minute
        if m in minutes:raise ValueError('duplicate minute')
        vals={k:price(row[k]) for k in ('open','high','low','close')}
        vals['volume']=decimal(row['volume']);vals['amount']=decimal(row['turnover'])
        if vals['volume']!=vals['volume'].to_integral_value():raise ValueError('fractional shares')
        zero=vals['volume']==0 and vals['amount']==0
        if not(zero and all(vals[k]==0 for k in ('open','high','low','close'))):
            if not 0<vals['low']<=min(vals['open'],vals['close'])<=max(vals['open'],vals['close'])<=vals['high']:raise ValueError('minute OHLC inconsistent')
        if vals['volume']>0 and vals['amount']<=0:raise ValueError('minute amount missing')
        if vals['volume']==0 and vals['amount']!=0:raise ValueError('minute amount without shares')
        minutes[m]=vals
    required={m for b in (570,780) for m in range(b+1,b+121)}
    if not required.issubset(minutes):raise ValueError('incomplete source minute labels')
    extra=set(minutes)-required
    if not extra.issubset({570,780}):raise ValueError('unexpected session label')
    if 780 in minutes and (minutes[780]['volume'] or minutes[780]['amount']):raise ValueError('13:00 traded label has ambiguous boundary')
    bars=[]
    for base in (570,780):
        for end in range(base+int(frequency),base+121,int(frequency)):
            part=[minutes[m] for m in range(end-int(frequency)+1,end+1)]
            # 09:30 is a separate auction minute. Include actual auction
            # turnover once; zero-volume reference prices must not set open.
            if base==570 and end==base+int(frequency) and 570 in minutes:part=[minutes[570],*part]
            traded=[r for r in part if r['volume']>0]
            prices=traded or [r for r in part if r['close']>0]
            if prices:
                o,h,l,c=prices[0]['open'],max(r['high'] for r in prices),min(r['low'] for r in prices),prices[-1]['close']
            else:o=h=l=c=Decimal(0)
            fmt=lambda n:format(n.quantize(Decimal('.0001')),'f')
            bars.append({'date':day,'time':day.replace('-','')+f'{end//60:02d}{end%60:02d}'+'00000',
                         'code':code,'open':fmt(o),'high':fmt(h),'low':fmt(l),'close':fmt(c),
                         'volume':str(int(sum(r['volume'] for r in part))),
                         'amount':fmt(sum(r['amount'] for r in part)),'adjustflag':'3','source':SOURCE,'quality':QUALITY})
    validate_day(bars,reference,code,day,frequency)
    return bars
