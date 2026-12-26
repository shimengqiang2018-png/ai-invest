"""Bounded public-market collectors for reproducible pre-open analysis (stdlib only)."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from datetime import date, datetime, timedelta
from http.client import HTTPException
import html
import json
import math
import re
import urllib.parse
import urllib.request
import urllib.error
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace.dbp.strategy.feeds import TENCENT_BASES

from tools.trading_calendar import CALENDAR_SOURCE, HOLIDAYS, trading_day, previous_session

def read_url(url, timeout=12):
    req = urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0', 'Referer':'https://finance.sina.com.cn/'})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read(4_000_001)
            break
        except (urllib.error.URLError, TimeoutError):
            if attempt:raise
    if len(raw) > 4_000_000:
        raise ValueError('source response too large')
    return raw.decode('utf-8')

def read_json(url):
    return json.loads(read_url(url))

def tencent_kline(path):
    """Rotate Tencent endpoints on transport failures only. Preserve the actual source URL."""
    for index, base in enumerate(TENCENT_BASES):
        url = base + '/appstock/app/' + path
        try:
            return read_json(url), url
        except (OSError, HTTPException) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code < 500:
                raise
            if index == len(TENCENT_BASES) - 1:
                raise

def daily_tencent(symbol):
    response, url = tencent_kline(f'fqkline/get?param={symbol},day,,,90,')
    data=response['data'][symbol]['day']
    return [{'date':r[0], 'open':float(r[1]),'close':float(r[2]),'high':float(r[3]),'low':float(r[4]),'volume':float(r[5])*100} for r in data], url

def daily_sina(symbol):
    url=f'https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_data=/CN_MarketDataService.getKLineData?symbol={symbol}&scale=240&ma=no&datalen=90'
    text=read_url(url); start=text.index('([')+1; end=text.rindex(']')+1
    return [{'date':r['day'][:10], **{k:float(r[k]) for k in ('open','close','high','low','volume')}} for r in json.loads(text[start:end])],url

def checked_bars(rows, cutoff):
    result={}
    for r in rows:
        date.fromisoformat(r['date'])
        if r['date'] > cutoff:
            continue  # no future bars, including accidentally returned current-session data
        if not all(math.isfinite(r[k]) for k in ('open','close','high','low','volume')) or not 0 < r['low'] <= min(r['open'],r['close']) <= max(r['open'],r['close']) <= r['high'] or r['volume'] < 0:
            raise ValueError('invalid daily OHLCV')
        result[r['date']]=r
    values=sorted(result.values(),key=lambda x:x['date'])
    if len(values)<25 or values[-1]['date']!=cutoff:
        raise ValueError('缺少上一交易日完整日线或不足25根历史线')
    return values

def daily_verified(symbol, cutoff):
    a,ua=daily_tencent(symbol); b,ub=daily_sina(symbol)
    a,b=checked_bars(a,cutoff),checked_bars(b,cutoff)
    for k in ('open','close','high','low'):
        if abs(a[-1][k]-b[-1][k])/a[-1][k] > .002:
            raise ValueError('腾讯与新浪上一交易日OHLC差异超过0.2%')
    return {'bars':a,'verification_bars':b, 'sources':[{'provider':'tencent','url':ua,'date':cutoff},{'provider':'sina','url':ub,'date':cutoff}], 'cross_check':'Latest OHLC difference <= 0.2%; volume units normalized'}


def reference_correlations(target,reference,sign=1):
    def estimate(a,b,window):
        left={r['date']:r['close'] for r in a};right={r['date']:r['close'] for r in b}
        days=sorted(set(left)&set(right))[-window-1:]
        if len(days)<window+1:return None,len(days)-1
        x=[left[d]/left[p]-1 for p,d in zip(days,days[1:])]
        y=[right[d]/right[p]-1 for p,d in zip(days,days[1:])]
        mx=sum(x)/len(x);my=sum(y)/len(y)
        variance=math.sqrt(sum((v-mx)**2 for v in x)*sum((v-my)**2 for v in y))
        return sum((u-mx)*(v-my) for u,v in zip(x,y))/variance if variance else None,len(x)
    results={}
    for window in (20,60):
        main,n=estimate(target['bars'],reference['bars'],window)
        other,n2=estimate(target.get('verification_bars',[]),reference.get('verification_bars',[]),window)
        verified=main is not None and other is not None and abs(main-other)<=.05
        results[str(window)]={'correlation':main,'secondary_correlation':other,'samples':max(n,0),'secondary_samples':max(n2,0),
                              'sources_agree':verified,'supports_configured_sign':(main*sign>0 and other*sign>0) if verified else None}
    return {'configured_sign':sign,'windows':results,'cutoff':target['bars'][-1]['date'],'sources':{'target':target.get('sources',[]),'reference':reference.get('sources',[])},
            'note':'腾讯/新浪按共同交易日收盘收益分别估计Pearson相关；日收益相关不证明日内择时优势，反向配置仍是待验证假设'}

def indicators(rows):
    closes=[r['close'] for r in rows]; last=rows[-1]
    tr=[max(r['high']-r['low'],abs(r['high']-p['close']),abs(r['low']-p['close'])) for p,r in zip(rows[:-1],rows[1:])]
    delta=[b-a for a,b in zip(closes[-15:-1],closes[-14:])]
    gain=sum(max(x,0) for x in delta)/14; loss=sum(max(-x,0) for x in delta)/14
    return {'previous':last, 'ma5':sum(closes[-5:])/5,'ma10':sum(closes[-10:])/10,'ma20':sum(closes[-20:])/20,
            'atr14':sum(tr[-14:])/14,'rsi14':100 if loss==0 else 100-100/(1+gain/loss),
            'return_1d':closes[-1]/closes[-2]-1,'return_5d':closes[-1]/closes[-6]-1,
            'volume_ratio':last['volume']/(sum(r['volume'] for r in rows[-6:-1])/5) if sum(r['volume'] for r in rows[-6:-1]) else 0,
            'support_5d':min(r['low'] for r in rows[-5:]),'resistance_5d':max(r['high'] for r in rows[-5:]),
            'pivot':(last['high']+last['low']+last['close'])/3}

def clean(text):
    return html.unescape(re.sub('<[^>]+>','',str(text)))[:1200]

def news_search(keyword, now):
    param={'uid':'','keyword':keyword,'type':['cmsArticleWebOld'],'client':'web','clientType':'web','clientVersion':'curr','param':{'cmsArticleWebOld':{'searchScope':'default','sort':'default','pageIndex':1,'pageSize':30,'preTag':'','postTag':''}}}
    url='https://search-api-web.eastmoney.com/search/jsonp?cb=callback&param='+urllib.parse.quote(json.dumps(param,ensure_ascii=False))
    raw=read_url(url); data=json.loads(raw[raw.index('(')+1:raw.rindex(')')])
    if data.get('code')!=0 or not isinstance(data.get('result',{}).get('cmsArticleWebOld'),list):
        raise ValueError('新闻接口结构异常')
    rows=[]
    for r in data['result']['cmsArticleWebOld']:
        at=datetime.fromisoformat(r['date']).replace(tzinfo=monitor.CN)
        if now-timedelta(hours=72) <= at <= now and urllib.parse.urlsplit(r.get('url','')).scheme in ('http','https'):
            rows.append({'at':at.isoformat(),'title':clean(r['title']),'text':clean(r.get('content','')),'publisher':clean(r.get('mediaName','')),'url':r['url']})
    return {'keyword':keyword,'retrieved_at':now.isoformat(),'url':url,'items':rows[:15], 'coverage':'最近72小时搜索结果摘录；非全部公告与新闻，不能据此证明无重大事件'}

def overnight(symbol, now):
    from urllib.parse import quote
    url=f'https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol,safe="")}?range=5d&interval=1d'
    d=read_json(url)['chart']['result'][0];meta=d['meta'];at=datetime.fromtimestamp(meta['regularMarketTime'],monitor.CN)
    if at>now+timedelta(minutes=2) or now-at>timedelta(days=5):
        raise ValueError('海外行情时间过期或未来时间')
    closes=[v for stamp,v in zip(d.get('timestamp',[]),d['indicators']['quote'][0].get('close',[])) if v is not None and stamp<=meta['regularMarketTime']]
    previous=meta.get('previousClose') or (closes[-2] if len(closes)>=2 else None)
    price=monitor.valid_number(meta['regularMarketPrice'])
    return {'symbol':symbol,'price':price,'at':at.isoformat(),'source':url,
            'previous':previous,'return_1d':price/previous-1 if previous else None,'delay_minutes':meta.get('exchangeDataDelayedBy'),'timestamps':d.get('timestamp',[])[-5:],
            'closes':closes[-5:]}


def _regional_overnight(symbol, now):
    if symbol == 'NQ=F':
        f=monitor.fetch_sina_futures(symbol,now)
        if now-f.quote_at>timedelta(days=5):raise ValueError('期货采样过期')
        return {'symbol':symbol,'price':f.price,'at':f.quote_at.isoformat(),'source':'https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_data=/GlobalFuturesService.getGlobalFuturesMinLine?symbol=NQ','provider':'sina','volume_note':'分钟价格采样，不提供可靠成交量，不作为成交量确认依据'}
    if symbol == 'USDCNY=X':
        url='https://qt.gtimg.cn/q=whUSDCNY'
        with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'}),timeout=12) as r:raw=r.read().decode('gb18030')
        parts=raw.split('"')[1].split('~');at=datetime.strptime(parts[5],'%Y%m%d%H%M%S').replace(tzinfo=monitor.CN)
        if at>now+timedelta(minutes=2) or now-at>timedelta(days=5):raise ValueError('人民币行情过期')
        return {'symbol':symbol,'price':monitor.valid_number(parts[3]),'at':at.isoformat(),'source':url,'provider':'tencent'}
    if symbol in ('000660.KS','005930.KS'):
        f=monitor.fetch_naver_korea(symbol,now)
        if f.quote_at>now+timedelta(minutes=2) or now-f.quote_at>timedelta(days=5):raise ValueError('韩股行情过期')
        return {'symbol':symbol,'price':f.price,'previous':f.previous,'at':f.quote_at.isoformat(),
                'return_1d':f.price/f.previous-1 if f.previous else None,'source':f'https://api.stock.naver.com/chart/domestic/item/{symbol[:6]}?periodType=day','provider':'naver'}
    if symbol in ('^IXIC','^SOX'):
        code='usIXIC' if symbol=='^IXIC' else 'usSOXX'
        url='https://qt.gtimg.cn/q='+code
        req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'})
        with urllib.request.urlopen(req,timeout=12) as r:raw=r.read().decode('gb18030')
        parts=raw.split('"')[1].split('~')
        from zoneinfo import ZoneInfo
        at=datetime.strptime(parts[30],'%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('America/New_York')).astimezone(monitor.CN)
        if at>now+timedelta(minutes=2) or now-at>timedelta(days=5):raise ValueError('美国行情过期')
        price,previous=monitor.valid_number(parts[3]),monitor.valid_number(parts[4])
        return {'symbol':symbol if symbol=='^IXIC' else 'SOXX','requested_symbol':symbol,'name':parts[1],
                'price':price,'previous':previous,'return_1d':price/previous-1,'at':at.isoformat(),'source':url,'provider':'tencent',
                'proxy_note':None if symbol=='^IXIC' else 'SOXX半导体ETF代理，仅反映相关行业走势，不是费城半导体指数本身'}
    raise ValueError('不支持的参考代码 '+symbol)


def overnight_resilient(symbol, now):
    if symbol in ('NQ=F', 'USDCNY=X', '^IXIC'):
        try:
            return _regional_overnight(symbol, now)
        except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, HTTPException):
            return {**overnight(symbol, now), 'provider': 'yahoo',
                    'fallback_from': 'sina' if symbol == 'NQ=F' else 'tencent'}
    # SOXX is a proxy, so it cannot take precedence over an actual SOX quote.
    try:
        return overnight(symbol, now)
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, HTTPException):
        if symbol not in ('^SOX', '000660.KS', '005930.KS'):
            raise
        return {**_regional_overnight(symbol, now), 'fallback_from': 'yahoo'}
