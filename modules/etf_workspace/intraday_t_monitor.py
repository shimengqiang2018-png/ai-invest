#!/usr/bin/env python3
"""513310日内联动提醒。仅标准库；不连接券商，不自动下单。

行情：腾讯513310/创业板5分钟线；Naver韩股1分钟线聚合，Yahoo备用。
用 --fill buy|sell --quantity N --price P 手动登记实际成交。
"""
from __future__ import annotations

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]


import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request
import uuid
from zoneinfo import ZoneInfo

from tools import feishu_notify
from tools import service_logging
from modules.etf_workspace import storage as storage
from modules.etf_workspace import wyckoff_signal as wyckoff

ROOT = Path(__file__).resolve().parents[2]
CN = ZoneInfo("Asia/Shanghai")
DEFAULT_CONFIG = ROOT / "modules/etf_workspace/config/intraday_513310.json"
DEFAULT_RUNTIME = Path(__file__).resolve().parent / "data/runtime"
REFERENCE_CATALOG = {
    "chinext": {"name": "创业板指", "source": "tencent", "symbol": "sz399006"},
    "kc50": {"name": "科创50", "source": "tencent", "symbol": "sh000688"},
    "hs300": {"name": "沪深300", "source": "tencent", "symbol": "sh000300"},
    "shanghai": {"name": "上证指数", "source": "tencent", "symbol": "sh000001"},
    "hynix": {"name": "SK海力士", "source": "korea", "symbol": "000660.KS"},
    "samsung": {"name": "三星电子", "source": "korea", "symbol": "005930.KS"},
    "nasdaq_futures": {"name": "纳指期货", "source": "yahoo", "symbol": "NQ=F"},
    "securities_index": {"name":"证券公司指数","source":"tencent","symbol":"sz399975"},
    "banking": {"name":"中证银行","source":"tencent","symbol":"sz399986"},
    "biomed": {"name":"A股生物医药ETF（情绪代理）","source":"tencent","symbol":"sh512290"},
}
DEFAULT_REFERENCE_IDS = {"chinext": "chinext", "hynix": "hynix", "samsung": "samsung"}


@dataclass(frozen=True)
class Bar:
    end: datetime
    high: float
    low: float
    close: float
    volume: float
    open: float | None = None


@dataclass
class Feed:
    bars: list[Bar]
    price: float
    quote_at: datetime
    open: float | None = None
    previous: float | None = None
    delay_seconds: int = 0
    source: str = "unknown"
    bid: float | None = None
    ask: float | None = None
    vwap: float | None = None
    chart_points: list | None = None
    valuation: dict | None = None


def valid_number(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("价格必须为有限正数")
    return value


def load_config(path):
    cfg = json.loads(Path(path).read_text())
    return validate_config(cfg)


def validate_config(cfg):
    if cfg.get('portfolio_policy') is not None:
        try:
            from modules.etf_workspace.portfolio_signal_policy import validate_config as validate_portfolio
        except ModuleNotFoundError:
            from modules.etf_workspace.portfolio_signal_policy import validate_config as validate_portfolio
        return validate_portfolio(cfg)
    datetime.strptime(cfg["plan_date"], "%Y-%m-%d")
    try:
        from modules.etf_workspace import plan_gap_guard
    except ModuleNotFoundError:
        import modules.etf_workspace.plan_gap_guard as plan_gap_guard
    plan_gap_guard.validate(cfg)
    if cfg.get('entry_setup_policy') not in (None,setup_module().VERSION) or cfg.get('exit_policy') not in (None,setup_module().EXIT_VERSION):raise ValueError('未知触区确认或净价差回补策略')
    if cfg.get('entry_setup_policy') and (not cfg.get('execution_quality_gate') or cfg.get('signal_engine_policy')!='common-closed-v1' or cfg.get('wyckoff_new_structures','shadow')!='shadow'):raise ValueError('分阶段入场须启用同步数据、实际费用且新结构保持影子验证')
    if cfg.get('trade_logic_effective_at') and datetime.fromisoformat(cfg['trade_logic_effective_at']).tzinfo is None:raise ValueError('策略生效时间必须含时区')
    if cfg.get('reference_availability_policy') not in (None,'strict-v1',KOREA_AVAILABILITY_POLICY):raise ValueError('未知参照可用性策略')
    if cfg.get('reference_availability_policy')==KOREA_AVAILABILITY_POLICY and cfg.get('signal_engine_policy')!='common-closed-v1':raise ValueError('韩国辅助参照降级须使用核心共同闭合窗口')
    policy=cfg.get('entry_risk_policy')
    if policy is not None:
        try:
            from modules.etf_workspace import entry_risk_policy
        except ModuleNotFoundError:
            import modules.etf_workspace.entry_risk_policy as entry_risk_policy
        if not isinstance(policy,dict) or policy.get('version')!=entry_risk_policy.VERSION or policy.get('confidence_role')!='advisory':raise ValueError('未知盘中风险确认策略')
        if policy.get('model_confidence') not in ('low','medium','high') or policy.get('required_checks')!=list(entry_risk_policy.REQUIRED) or not isinstance(policy.get('tags'),list):raise ValueError('风险确认策略字段无效')
        if any(not isinstance(t,dict) or t.get('action') not in ('advisory','live_confirmation','observation_only') or not isinstance(t.get('code'),str) or not isinstance(t.get('label'),str) or (t.get('action')=='live_confirmation' and (not isinstance(t.get('required_checks'),list) or any(k not in entry_risk_policy.LABELS for k in t['required_checks']))) for t in policy['tags']):raise ValueError('风险标签结构无效')
        if cfg.get('signal_engine_policy')!='common-closed-v1' or cfg.get('execution_quality_gate') is not True or cfg.get('wyckoff_policy')!=wyckoff.VERSION or cfg.get('weekly_direction') is None:raise ValueError('风险确认策略必须启用共同闭合线、费用、标的量价及周线硬门槛')
        if cfg.get('policy_effective_at'):
            if datetime.fromisoformat(cfg['policy_effective_at']).tzinfo is None:raise ValueError('策略生效时间必须含时区')
    if cfg.get('wyckoff_policy') not in (None, wyckoff.VERSION):
        raise ValueError('未知量价规则版本')
    if cfg.get('wyckoff_new_structures', 'shadow') not in ('shadow', 'active'):
        raise ValueError('新增量价结构须为shadow或active')
    weekly=cfg.get('weekly_direction')
    if weekly is not None:
        if not isinstance(weekly,dict) or weekly.get('background') not in ('demand','supply','range','unknown'):
            raise ValueError('周线方向档案无效')
        expected={'demand':['long'],'supply':['short'],'range':['long','short'],'unknown':[]}[weekly['background']]
        if weekly.get('allowed_entry_sides')!=expected or (weekly['background']!='unknown' and weekly.get('cross_source_verified') is not True):
            raise ValueError('周线方向必须与双源证据及允许方向一致')
        datetime.strptime(weekly['source_cutoff'],'%Y-%m-%d')
        if weekly.get('as_of'):datetime.strptime(weekly['as_of'],'%Y-%m-%d')
        if weekly.get('as_of') and not weekly['as_of']<=weekly['source_cutoff']<cfg['plan_date']:
            raise ValueError('周线方向不可使用计划当日或未来数据')
    if not re.fullmatch(r"(?:sh5\d{5}|sz1\d{5})", cfg["symbol"]):
        raise ValueError("标的须为沪市5开头或深市1开头的6位ETF代码")
    if not isinstance(cfg["weights"],dict) or not 1<=len(cfg["weights"])<=8 or any(not re.fullmatch(r'[a-z][a-z0-9_]{0,31}',key) for key in cfg['weights']):
        raise ValueError("需配置1至8个独立命名的参照")
    primary=cfg.get('primary_reference','chinext')
    if primary not in cfg['weights'] or any(type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 100 for x in cfg["weights"].values()) or sum(cfg["weights"].values()) != 100 or cfg["weights"][primary] <= 0:
        raise ValueError("权重必须非负且合计100，主参照权重须大于0")
    ids = cfg.get("reference_ids", DEFAULT_REFERENCE_IDS)
    if set(ids) != set(cfg['weights']) or any(value not in REFERENCE_CATALOG for value in ids.values()):
        raise ValueError("参照必须从支持的行情列表中选择")
    signs=cfg.get('reference_signs',{})
    if not isinstance(signs,dict) or not set(signs)<=set(ids) or any(type(x) is not int or x not in (-1,1) for x in signs.values()) or signs.get(primary,1)!=1:
        raise ValueError("参照方向只能为+1/-1，主参照须同向")
    if not isinstance(cfg.get("name", "ETF"), str) or not 1 <= len(cfg.get("name", "ETF")) <= 40:
        raise ValueError("标的名称需为1—40个字符")
    for name in ("base_quantity", "trade_quantity", "max_trade_quantity"):
        if not isinstance(cfg[name], int) or cfg[name] <= 0 or cfg[name] % 100:
            raise ValueError(f"{name}必须为100的正整数倍")
    if not cfg["trade_quantity"] <= cfg["max_trade_quantity"] <= cfg["base_quantity"]:
        raise ValueError("T仓必须小于上限及底仓")
    for name in ("buy_zone", "sell_zone"):
        if len(cfg[name]) != 2 or not valid_number(cfg[name][0]) < valid_number(cfg[name][1]):
            raise ValueError(f"{name}必须为递增正价格区间")
    if not 0 < cfg["stop_loss"] < cfg["buy_zone"][0] < cfg["buy_zone"][1] < cfg["take_profit"] <= cfg["sell_zone"][1] < cfg["reverse_stop"]:
        raise ValueError("止损、买区、止盈、卖区、反T失效价顺序错误")
    for name in ("score_threshold", "gap_limit", "commission_rate", "minimum_commission",
                 "poll_seconds", "quote_max_age_seconds", "bar_max_age_seconds",
                 "notification_cooldown_seconds", "sell_floor", "breakout"):
        valid_number(cfg[name])
    if cfg["score_threshold"] > 100 or cfg["gap_limit"] >= 1:
        raise ValueError("评分阈值或跳空阈值错误")
    if not cfg["buy_zone"][1] <= cfg["sell_floor"] <= cfg["sell_zone"][1] or not cfg["sell_zone"][0] <= cfg["breakout"] <= cfg["reverse_stop"]:
        raise ValueError("反T最低卖价或突破观察价不在有效范围")
    if "entry_enabled" in cfg and type(cfg["entry_enabled"]) is not bool:
        raise ValueError("entry_enabled须为布尔值")
    if "allowed_entry_sides" in cfg and (not isinstance(cfg["allowed_entry_sides"], list) or any(x not in ("long", "short") for x in cfg["allowed_entry_sides"])):
        raise ValueError("入场方向必须为long/short列表")
    return cfg


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
    with urllib.request.urlopen(req, timeout=12) as response:
        return json.loads(response.read())


def completed_today(bars, now):
    # 接口可能包含正在形成的K线；闭合后再等待10秒，避免边界时刻误判。
    cutoff = now - timedelta(seconds=10)
    result = {}
    for b in bars:
        if b.end.date() == now.date() and b.end <= cutoff:
            if (not all(math.isfinite(x) for x in (b.high, b.low, b.close, b.volume))
                    or b.low <= 0 or b.low > b.close or b.close > b.high or b.volume < 0):
                raise ValueError("K线数值异常")
            result[b.end] = b
    return sorted(result.values(), key=lambda b: b.end)


def tencent_quote_metadata(q):
    def positive(index):
        try:
            x=float(q[index])
            return x if math.isfinite(x) and x>0 else None
        except (ValueError,TypeError,IndexError):return None
    volume,amount=positive(6),positive(57)
    average=amount*100/volume if volume and amount else None
    low,high=positive(34),positive(33)
    if average and low and high and not low-.001<=average<=high+.001:average=None
    try:
        from modules.etf_workspace.market_context import tencent_valuation
    except ModuleNotFoundError:
        from modules.etf_workspace.market_context import tencent_valuation
    return {'bid':positive(9),'ask':positive(19),'vwap':average,'valuation':tencent_valuation(q)}


def fetch_tencent(symbol, now):
    data = get_json(f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={symbol},m5,,100")["data"][symbol]
    q = data["qt"][symbol]
    bars = [Bar(datetime.strptime(str(r[0]), "%Y%m%d%H%M").replace(tzinfo=CN),
                float(r[3]), float(r[4]), float(r[2]), float(r[5]), float(r[1])) for r in data["m5"]]
    return Feed(completed_today(bars, now), valid_number(q[3]),
                datetime.strptime(q[30], "%Y%m%d%H%M%S").replace(tzinfo=CN),
                # 停牌/尚未开盘时开盘价可能为0，不能丢弃整份报价；入场仍需有效开盘价。
                valid_number(q[5]) if q[5] and float(q[5]) > 0 else None,
                valid_number(q[4]), source="tencent",
                **tencent_quote_metadata(q))


def fetch_yahoo_korea(symbol, now):
    root = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1d&interval=5m")
    data = root["chart"]["result"][0]
    meta = data["meta"]
    q = data["indicators"]["quote"][0]
    bars = []
    for i, stamp in enumerate(data["timestamp"]):
        values = [q[k][i] for k in ("high", "low", "close", "volume")]
        if any(v is None for v in values):
            continue
        # Yahoo时间戳是K线开始，腾讯时间戳是结束，必须先统一。
        end = datetime.fromtimestamp(stamp, CN) + timedelta(minutes=5)
        opening = (q.get("open") or [None]*len(data["timestamp"]))[i]
        bars.append(Bar(end, *map(float, values), open=float(opening) if opening is not None else None))
    return Feed(completed_today(bars, now), valid_number(meta["regularMarketPrice"]),
                datetime.fromtimestamp(meta["regularMarketTime"], CN),
                delay_seconds=int(meta.get("exchangeDataDelayedBy", 0)) * 60, source="yahoo")


def fetch_naver_korea(symbol, now):
    code = symbol.split(".")[0]
    data = get_json(f"https://api.stock.naver.com/chart/domestic/item/{code}?periodType=day")
    if str(data["code"]) != code:
        raise ValueError("韩股代码不匹配")
    rows = sorted(data["priceInfos"], key=lambda r: r["localDateTime"])
    if not rows:
        raise ValueError("韩股分钟行情为空")
    groups = {}
    kr = ZoneInfo("Asia/Seoul")
    previous_volume = 0.0
    for row in rows:
        start = datetime.strptime(row["localDateTime"], "%Y%m%d%H%M%S").replace(tzinfo=kr).astimezone(CN)
        bucket = start.replace(minute=start.minute//5*5, second=0)
        volume = float(row["accumulatedTradingVolume"])
        delta = volume - previous_volume
        if delta < 0:
            raise ValueError("韩股累计成交量倒退")
        previous_volume = volume
        groups.setdefault(bucket, []).append((start, row, delta))
    bars = []
    for start, group in groups.items():
        # 只有完整连续的5个一分钟桶，才构成一根5分钟线。
        if len(group) != 5 or [x[0] for x in group] != [start+timedelta(minutes=i) for i in range(5)]:
            continue
        bars.append(Bar(start+timedelta(minutes=5), max(float(x[1]["highPrice"]) for x in group),
                        min(float(x[1]["lowPrice"]) for x in group), float(group[-1][1]["currentPrice"]),
                        sum(x[2] for x in group), open=float(group[0][1].get("openPrice", group[0][1]["currentPrice"]))))
    # KRX continuous session: 09:00–15:20 Seoul (08:00–14:20 Beijing).
    # Closing auction and extended hours are display-only, never signal bars.
    closed_bars = [b for b in completed_today(bars, now) if "08:00" < b.end.strftime("%H:%M") <= "14:20"]
    chart_day = datetime.strptime(rows[-1]["localDateTime"], "%Y%m%d%H%M%S").date()
    chart_points = [{"at":b.end.isoformat(),"price":b.close,"session":"regular"}
                    for b in bars if b.end.date()==chart_day and b.end<=now and "08:00"<b.end.strftime("%H:%M")<="14:20"]
    for row in rows:
        at = datetime.strptime(row["localDateTime"], "%Y%m%d%H%M%S").replace(tzinfo=kr).astimezone(CN)
        if at.date()!=chart_day or at>now or not "14:30"<=at.strftime("%H:%M")<="15:00":continue
        time = at.strftime("%H:%M")
        session = "closing_auction" if time=="14:30" else "after_hours" if time>"14:30" else "regular"
        chart_points.append({"at":at.isoformat(),"price":valid_number(row["currentPrice"]),"session":session})
    last = rows[-1]
    quote_at = datetime.strptime(last["localDateTime"], "%Y%m%d%H%M%S").replace(tzinfo=kr).astimezone(CN)
    return Feed(closed_bars, valid_number(last["currentPrice"]), quote_at,
                open=float(data["openPrice"]) if data.get("openPrice") else None,
                previous=float(data["lastClosePrice"]) if data.get("lastClosePrice") else None, source="naver", chart_points=chart_points)


def fetch_korea(symbol, now):
    try:
        primary=fetch_naver_korea(symbol,now)
    except Exception:
        return fetch_yahoo_korea(symbol,now)
    if fresh_quote(primary,now,{'quote_max_age_seconds':120}):return primary
    # A successful HTTP response can still carry stale market data. Try the
    # backup without replacing timestamps or accepting a declared delayed feed.
    try:
        backup=fetch_yahoo_korea(symbol,now)
        if fresh_quote(backup,now,{'quote_max_age_seconds':120}):return backup
    except Exception:
        pass
    return primary # retain the real evidence; assess() still rejects stale data


def fetch_sina_futures(symbol, now):
    if symbol != "NQ=F":
        raise ValueError("不支持的期货采样代码")
    url = "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_data=/GlobalFuturesService.getGlobalFuturesMinLine?symbol=NQ"
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0", "Referer":"https://finance.sina.com.cn/"})
    with urllib.request.urlopen(req, timeout=12) as response:
        raw = response.read(2_000_000).decode()
    obj = json.loads(raw[raw.index("=(")+2:raw.rindex(")")])
    rows = obj["minLine_1d"]
    points = {}
    for row in rows:
        at = datetime.strptime(row[-1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN)
        if at > now + timedelta(seconds=30):
            continue
        # The first row includes metadata before the first price sample.
        price = valid_number(row[5] if len(row) > 6 else row[1])
        points[at] = price
    if not points:
        raise ValueError("纳指期货分钟采样为空")
    groups = {}
    for at, price in sorted(points.items()):
        end = at.replace(minute=at.minute//5*5, second=0)
        if at.minute % 5:
            end += timedelta(minutes=5)
        groups.setdefault(end, []).append((at, price))
    bars = []
    for end, group in groups.items():
        if len(group) != 5 or [r[0] for r in group] != [end-timedelta(minutes=i) for i in range(4,-1,-1)]:
            continue
        prices = [r[1] for r in group]
        # These are time-aligned price samples, not exchange OHLC or traded volume.
        bars.append(Bar(end, max(prices), min(prices), prices[-1], 0, prices[0]))
    last = max(points)
    return Feed(completed_today(bars, now), points[last], last, source="sina-futures-price-samples")


def fetch_nasdaq_futures(symbol, now):
    try:
        feed = fetch_yahoo_korea(symbol, now)
        if not fresh_quote(feed, now, {"quote_max_age_seconds":120}):
            raise ValueError("期货主源延迟，尝试备用源")
        return feed
    except Exception:
        return fetch_sina_futures(symbol, now)


def reference_specs(cfg):
    return {key: REFERENCE_CATALOG[value] for key, value in cfg.get("reference_ids", DEFAULT_REFERENCE_IDS).items()}


def fetch_reference(spec, now):
    if spec["symbol"] == "NQ=F":
        return fetch_nasdaq_futures(spec["symbol"], now)
    return {"tencent": fetch_tencent, "korea": fetch_korea, "yahoo": fetch_yahoo_korea}[spec["source"]](spec["symbol"], now)


def fetch_snapshot(now, cfg=None):
    cfg = cfg or {"symbol": "sh513310", "weights": {key: 1 for key in DEFAULT_REFERENCE_IDS}}
    providers = {"etf": lambda: fetch_tencent(cfg["symbol"], now)}
    for key, spec in reference_specs(cfg).items():
        if cfg["weights"][key]:
            providers[key] = lambda spec=spec: fetch_reference(spec, now)
    feeds, errors = {}, {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {k: pool.submit(fn) for k, fn in providers.items()}
        for name, job in jobs.items():
            try:
                feeds[name] = job.result()
            except Exception as exc:
                # 不输出完整URL或远端响应，避免把潜在凭据写入日志。
                errors[name] = type(exc).__name__
    return feeds, errors


def market_open(now):
    clock = now.strftime("%H:%M")
    return now.weekday() < 5 and ("09:30" <= clock <= "11:30" or "13:00" <= clock < "15:00")


def fresh_quote(feed, now, cfg):
    age = (now - feed.quote_at).total_seconds()
    return (feed.quote_at.date() == now.date() and -30 <= age <= cfg["quote_max_age_seconds"]
            and feed.delay_seconds <= cfg["quote_max_age_seconds"])


def reference_step(previous, current, lunch=False):
    return (current-previous == timedelta(minutes=5) or
            (lunch and previous.date()==current.date() and
             previous.strftime('%H:%M:%S')=='11:30:00' and current.strftime('%H:%M:%S')=='13:05:00'))


def direction(feed, now, cfg, *, lunch=False):
    if not fresh_quote(feed, now, cfg) or len(feed.bars) < 4:
        return None
    b = feed.bars[-4:]
    if (now - b[-1].end).total_seconds() > cfg["bar_max_age_seconds"]:
        return None
    if any(not reference_step(b[i-1].end,b[i].end,lunch) for i in range(1, 4)):
        return None
    if feed.source != "sina-futures-price-samples" and any(x.volume <= 0 for x in b):
        return None
    ma = sum(x.close for x in b[-3:]) / 3
    change = b[-1].close - b[0].close
    return 1 if b[-1].close > ma and change > 0 else -1 if b[-1].close < ma and change < 0 else 0


KOREA_AVAILABILITY_POLICY='korea-advisory-v1'

def optional_korea_roles(cfg):
    if cfg.get('reference_availability_policy')!=KOREA_AVAILABILITY_POLICY:return set()
    return {key for key,spec in reference_specs(cfg).items() if spec['source']=='korea' and key!=cfg.get('primary_reference','chinext') and cfg['weights'].get(key,0)>0}

def reference_ready(item):
    return item.get('code')=='ready' or (item.get('code')=='advisory_excluded' and item.get('required') is False)

def policy_rule_version(cfg):
    return setup_module().RULE_VERSION+('-korea-advisory' if optional_korea_roles(cfg) else '')

def aligned_feeds(feeds,now,cfg):
    optional=optional_korea_roles(cfg)
    if not optional:return _aligned_feeds_required(feeds,now,cfg)
    core={**cfg,'weights':{k:v for k,v in cfg['weights'].items() if k not in optional}}
    result,health,end=_aligned_feeds_required(feeds,now,core)
    for item in health.values():item['required']=True
    for role in sorted(optional):
        isolated={**cfg,'weights':{role:cfg['weights'][role]}}
        extra,diagnosis,extra_end=_aligned_feeds_required(feeds,now,isolated)
        item=diagnosis[role];item['required']=False
        if end is not None and extra_end==end and item['code']=='ready':
            result[role]=extra[role]
        else:
            item.update(original_code=item['code'],code='advisory_excluded',reason='韩国辅助参照未纳入本轮评分：'+item['reason']+'；不阻断主参照与标的信号，不使用旧报价或补齐K线')
            if extra_end!=end:item['reason']='韩国辅助参照与核心闭合窗口不同步；本轮剔除，不阻断主参照与标的信号'
        health[role]=item
    return result,health,end


def _aligned_feeds_required(feeds, now, cfg):
    """Only use observed closed bars shared by ETF and every active reference.

    No interpolation, forward fill, future bars or relaxation of quote freshness.
    The CN lunch break is valid for reference MA only, never ETF W/M patterns.
    """
    specs=reference_specs(cfg)
    roles=['etf']+[k for k,w in cfg['weights'].items() if w]
    health={};clean={}
    for role in roles:
        feed=feeds.get(role);name=cfg.get('name',cfg['symbol']) if role=='etf' else specs[role]['name']
        item={'name':name,'code':'ready','reason':'报价及闭合K线有效'}
        health[role]=item
        if feed is None:
            item.update(code='missing',reason='行情缺失');continue
        age=(now-feed.quote_at).total_seconds()
        bars=completed_today(feed.bars,now)
        item.update(quote_age_seconds=round(age,1),source=feed.source,
                    last_closed_bar=bars[-1].end.isoformat() if bars else None)
        if not fresh_quote(feed,now,cfg):
            item.update(code='quote_stale',reason=f'报价无效或过期（年龄{age:.1f}秒，上限{cfg["quote_max_age_seconds"]}秒，声明延迟{feed.delay_seconds}秒）');continue
        if len(bars)<4:
            item.update(code='insufficient_bars',reason=f'当日闭合K线{len(bars)}/4根，等待积累');continue
        bar_age=(now-bars[-1].end).total_seconds()
        if bar_age>cfg['bar_max_age_seconds']:
            scheduled=(role=='etf' or specs[role]['source']=='tencent') and '13:00'<=now.strftime('%H:%M')<='13:05' and bars[-1].end.strftime('%H:%M')=='11:30'
            item.update(code='lunch_warmup' if scheduled else 'bar_stale',reason='午休后等待13:05首根闭合K线' if scheduled else f'闭合K线过期（{bar_age:.0f}秒）');continue
        clean[role]=replace(feed,bars=bars)
    if len(clean)!=len(roles):return clean,health,None
    common=set(b.end for b in clean['etf'].bars)
    for role in roles[1:]:common.intersection_update(b.end for b in clean[role].bars)
    end=max(common) if common else None
    if end is None or (now-end).total_seconds()>cfg['bar_max_age_seconds']:
        for item in health.values():item.update(code='no_fresh_common_bar',reason='没有足够新鲜的共同闭合5分钟窗口')
        return clean,health,None
    result={role:replace(feed,bars=[b for b in feed.bars if b.end<=end]) for role,feed in clean.items()}
    for role,feed in result.items():
        lunch=role!='etf' and specs[role]['source']=='tencent'
        if role!='etf' and direction(feed,now,cfg,lunch=lunch) is None:
            health[role].update(code='invalid_bar_sequence',reason='共同窗口K线不足、存在非交易时段以外缺口或成交量无效')
        elif role=='etf' and len(feed.bars)<4:
            health[role].update(code='insufficient_bars',reason='共同窗口不足4根ETF闭合K线')
        health[role]['aligned_bar']=end.isoformat()
    return result,health,end


def setup_module():
    try:
        from modules.etf_workspace import entry_setup
    except ModuleNotFoundError:
        import modules.etf_workspace.entry_setup as entry_setup
    return entry_setup


def bottom_confirmed(bars):
    return setup_module().w_structure(bars) is not None


def top_failed(bars):
    return setup_module().m_structure(bars) is not None


def event(kind, message, quantity=0, **details):
    return {"kind": kind, "message": message, "quantity": quantity, **details}


def execution_quality(feed, cfg, side, entry_limit=None):
    """A cost/risk policy, not an empirically estimated success probability."""
    if feed.bid is None or feed.ask is None or feed.bid<=0 or feed.ask<feed.bid:
        return {"passed":False,"reason":"缺少有效实时买一卖一，不能核实可成交成本"}
    spread=Decimal(str(feed.ask))-Decimal(str(feed.bid));slip=Decimal('.001');quantity=cfg['trade_quantity']
    if spread>Decimal('.002') or spread/Decimal(str(feed.price))>Decimal('.0015'):
        return {"passed":False,"reason":"实时买卖价差超过预设流动性阈值","spread":str(spread)}
    entry=Decimal(str(feed.ask if side=='long' else feed.bid))+ (slip if side=='long' else -slip)
    target=Decimal(str(cfg['take_profit'] if side=='long' else cfg['buy_zone'][1]))+(-slip if side=='long' else slip)
    stop=Decimal(str(cfg['stop_loss'] if side=='long' else cfg['reverse_stop']))+(-slip if side=='long' else slip)
    direction=1 if side=='long' else -1
    reward=(target-entry)*quantity*direction-commission(entry,quantity,cfg)-commission(target,quantity,cfg)
    risk=abs(stop-entry)*quantity+commission(entry,quantity,cfg)+commission(stop,quantity,cfg)
    ratio=reward/risk if risk>0 else Decimal(0)
    limit=Decimal(str(entry_limit if entry_limit is not None else cfg['buy_zone'][1] if side=='long' else cfg['sell_floor']))
    limit_ok=entry<=limit+slip if side=='long' else entry>=limit-slip
    passed=reward>0 and ratio>=Decimal('1.2') and limit_ok
    return {"passed":passed,"reason":"盘口、双边佣金、滑点及盈亏比通过" if passed else "扣实时盘口、双边佣金与滑点后预期价差或盈亏比不足",
            "side":side,"bid":feed.bid,"ask":feed.ask,"spread":str(spread),"estimated_entry":str(entry),"target_net":str(reward),
            "stress_loss":str(risk),"reward_risk":str(ratio),"minimum_reward_risk":"1.2","slippage_per_side":"0.001",
            "note":"静态目标对应的条件收益，不是预期收益预测；止损跳空可能使实际损失超过估计"}


def short_net_buyback(feed,position,cfg):
    q=position['quantity']
    if feed.ask is None or feed.bid is None or feed.bid<=0 or feed.ask<feed.bid:return {'passed':False,'reason':'缺少有效盘口，不能核实回补净价差'}
    ask=Decimal(str(feed.ask));bid=Decimal(str(feed.bid));slip=Decimal('.001')
    if ask-bid>Decimal('.002') or (ask-bid)/Decimal(str(feed.price))>Decimal('.0015'):return {'passed':False,'reason':'回补盘口价差超过原流动性门槛'}
    price=ask+slip;entry=Decimal(str(position['entry']));fee=commission(price,q,cfg)
    net=(entry-price)*q-Decimal(str(position['entry_fee']))-fee
    reached=ask<=Decimal(str(cfg['buy_zone'][1]))
    return {'policy':setup_module().EXIT_VERSION,'passed':bool(reached and net>0),'target_reached':reached,'estimated_buyback':str(price),
            'estimated_net':str(net),'entry_fee':str(position['entry_fee']),'exit_fee':str(fee),'quantity':q,
            'reason':'实际登记卖出价与当前卖一价扣费后净价差为正且已达回补目标' if reached and net>0 else '尚未达到可兑现净价差目标',
            'note':'按卖一及单边0.001滑点估算，不代表真实成交或已实现收益；回补不要求联动转正'}


def assess(feeds, state, cfg, now):
    if cfg.get('portfolio_policy') and not state.get('position'):
        return {'status':'portfolio_context_required','events':[],
                'reasons':['组合信号需由多标的入口核对实时账户与独立预算']}
    report=_assess(feeds,state,cfg,now)
    try:
        from modules.etf_workspace import entry_risk_policy
    except ModuleNotFoundError:
        import modules.etf_workspace.entry_risk_policy as entry_risk_policy
    etf=feeds.get('etf')
    return entry_risk_policy.annotate(report,state,cfg,now,bool(etf and fresh_quote(etf,now,cfg)))


def _assess(feeds, state, cfg, now):
    """纯决策函数：从不修改持仓；行情缺失时只保留可验证的退出提醒。"""
    if not market_open(now):
        return {"status": "closed", "events": []}
    etf = feeds.get("etf")
    if etf is None or not fresh_quote(etf, now, cfg):
        return {"status": "unavailable", "events": [event("DATA_UNAVAILABLE", "标的实时行情缺失或过期，暂停价格信号，人工检查已有T仓") ]}
    price = etf.price
    health={};common_end=None
    synchronized=cfg.get('signal_engine_policy')=='common-closed-v1'
    raw_feeds=feeds
    if synchronized:
        aligned,health,common_end=aligned_feeds(feeds,now,cfg)
        feeds={**feeds,**aligned}
        etf=feeds['etf']
    raw_signals = {k: (0 if cfg["weights"][k] == 0 or health.get(k,{}).get("code")=="advisory_excluded" else direction(feeds[k], now, cfg,lunch=synchronized and reference_specs(cfg)[k]['source']=='tencent') if k in feeds else None) for k in cfg["weights"]}
    signals={k:(value*cfg.get('reference_signs',{}).get(k,1) if value is not None else None) for k,value in raw_signals.items()}
    primary_key=cfg.get('primary_reference','chinext')
    aligned = all(v is not None for v in signals.values())
    if synchronized:aligned=aligned and common_end is not None and all(reference_ready(x) for x in health.values())
    if aligned:
        ends = [feeds[k].bars[-1].end for k in cfg["weights"] if cfg["weights"][k] and health.get(k,{}).get("code")!="advisory_excluded"]
        aligned = max(ends) - min(ends) <= timedelta(seconds=60)
    score = sum(cfg["weights"][k] * v for k, v in signals.items()) if aligned else None
    details = {"price": price, "score": score, "directions": raw_signals,"adjusted_directions":signals,
               "reference_contributions":{k:cfg['weights'][k]*v if v is not None else None for k,v in signals.items()},
               "quote_at": etf.quote_at.isoformat(),
               "bar_ends": {k: f.bars[-1].end.isoformat() if f.bars else None for k, f in feeds.items()}}
    if synchronized:
        details.update(reference_availability={"policy":cfg.get("reference_availability_policy","strict-v1"),"excluded_roles":[k for k,v in health.items() if v["code"]=="advisory_excluded"],"weight_handling":"excluded_contribution_zero_no_renormalization","threshold":cfg["score_threshold"]},reference_health=health,aligned_bar_at=common_end.isoformat() if common_end else None,
                       raw_bar_ends={k:f.bars[-1].end.isoformat() if f.bars else None for k,f in raw_feeds.items()})
    try:
        from modules.etf_workspace import plan_gap_guard
    except ModuleNotFoundError:
        import modules.etf_workspace.plan_gap_guard as plan_gap_guard
    gap=plan_gap_guard.evaluate(etf,cfg,now,common_end)
    details['gap_check']=gap
    pv_enabled=cfg.get('wyckoff_policy')==wyckoff.VERSION
    pv=None
    if pv_enabled:
        # Position protection uses the ETF's own newest bars even if references lag.
        source=raw_feeds['etf'] if state.get('position') else etf
        pv=wyckoff.analyze(source.bars,now,cfg['bar_max_age_seconds'])
        pv['new_structures_mode']=cfg.get('wyckoff_new_structures','shadow')
        for c in pv['candidates']:
            side=c['side']
            c['gates']={'reference_ready':aligned,
                        'reference_score':score is not None and (score>=cfg['score_threshold'] if side=='long' else score<=-cfg['score_threshold']),
                        'plan_date':now.date().isoformat()==cfg['plan_date'],
                        'plan_enabled':cfg.get('entry_enabled',True),
                        'direction_allowed':side in cfg.get('allowed_entry_sides',['long','short']),
                        'weekly_direction':side in cfg.get('weekly_direction',{}).get('allowed_entry_sides',['long','short']),
                        'entry_time':'09:45'<=now.strftime('%H:%M')<'14:20',
                        'round_available':state.get('completed',{}).get(cfg['plan_date'],0)<1,
                        'position_free':not state.get('position'),
                        'primary_veto_passed':False,
                        'price_zone':cfg['buy_zone'][0]<=price<=cfg['buy_zone'][1] if side=='long' else cfg['sell_floor']<=price<=cfg['sell_zone'][1],
                        'gap_valid':gap['passed'],
                        'execution':execution_quality(etf,cfg,side)['passed'],
                        'portfolio_checked':False,'rollout_active':cfg.get('wyckoff_new_structures','shadow')=='active'}
            c['blocked_by']=[k for k,v in c['gates'].items() if not v]
        details['wyckoff']=pv
    position = state.get("position")
    events = []
    clock = now.strftime("%H:%M")
    if position:
        qty = position["quantity"]
        own_exit=wyckoff.position_evidence(pv,raw_feeds['etf'].bars,position,now,cfg['bar_max_age_seconds']) if pv_enabled else None
        if own_exit and own_exit['exit_confirmed']:
            still_broken=price<own_exit['anchor'] if position['side']=='long' else price>own_exit['anchor']
            if not still_broken:
                own_exit.update(exit_confirmed=False,state='recovery_observe',reason='闭合线曾破位，最新报价已收复，继续观察')
        if own_exit:details['position_evidence']=own_exit
        if position["side"] == "long":
            if price <= cfg["stop_loss"]:
                events.append(event("LONG_STOP", "新增T仓止损：卖出登记的T份额", qty))
            elif clock >= "14:45":
                events.append(event("LONG_TIME_EXIT", "14:45时间退出：卖出新增T仓，恢复底仓", qty))
            elif price >= cfg["take_profit"]:
                events.append(event("LONG_TAKE_PROFIT", "新增T仓达到止盈区：卖出T份额", qty))
            elif own_exit and own_exit['exit_confirmed']:
                events.append(event('LONG_EARLY_EXIT',own_exit['reason'],qty,evidence=own_exit))
            elif (all(signals[k] == -1 for k,w in cfg["weights"].items() if w>0 and health.get(k,{}).get("code")!="advisory_excluded")
                  and price < position.get("anchor_low", cfg["stop_loss"])):
                events.append(event("LONG_EARLY_EXIT", "有效参照调整后的方向同步转弱且跌破入场回踩低点：退出新增T仓", qty))
        else:
            net_exit=short_net_buyback(raw_feeds['etf'],position,cfg) if cfg.get('exit_policy')==setup_module().EXIT_VERSION else None
            if net_exit:details['buyback_evidence']=net_exit
            if (cfg.get("execution_quality_gate") and price >= cfg["reverse_stop"]) or (signals[primary_key] == 1 and etf.bars and etf.bars[-1].close > cfg["reverse_stop"]):
                events.append(event("SHORT_FAILURE", "反T失效：实时价格达到硬性回补线，或主参照转强且闭合线超过失效价", qty))
            elif own_exit and own_exit['exit_confirmed']:
                events.append(event('SHORT_FAILURE',own_exit['reason'],qty,evidence=own_exit))
            elif net_exit and net_exit['passed']:
                events.append(event('SHORT_BUYBACK','反T净价差回补：已达目标且实际盘口扣费后净价差为正，不等待联动转正',qty,exit_evidence=net_exit))
            elif clock >= "14:45":
                if score is not None and score >= 0:
                    events.append(event("SHORT_TIME_EXIT", "反T时间退出：考虑买回已卖份额", qty))
                else:
                    events.append(event("REDUCTION_REVIEW", "反T尚未回补，参照弱或不可用；勿机械追补，人工确认是否转减仓", qty))
            elif (not net_exit and score is not None and score >= 0 and cfg["buy_zone"][0] <= price <= cfg["buy_zone"][1]
                  and bottom_confirmed(etf.bars)):
                events.append(event("SHORT_BUYBACK", "反T回补：买区企稳且联动停止走弱", qty))
        if not aligned:
            events.append(event("REFERENCE_UNAVAILABLE", "联动行情缺失、延迟或不同步；价格止盈止损仍监控"))
        return {"status": "tracking_fill", **details, "events": events}
    if cfg.get("entry_enabled") is False:
        return {"status": "analysis_observe", **details, "events": []}
    if now.date().isoformat() != cfg["plan_date"]:
        return {"status": "plan_not_active", **details, "events": []}
    if state.get("completed", {}).get(cfg["plan_date"], 0) >= 1:
        return {"status": "daily_round_complete", **details, "events": []}
    if not "09:45" <= clock < "14:20":
        return {"status": "outside_entry_window", **details, "events": []}
    # 韩股常规盘通常北京时间14:30结束；本策略14:20后不开新仓。
    if not aligned:
        waiting=[v for v in health.values() if v['code'] in ('lunch_warmup','insufficient_bars')]
        faulty=[v for v in health.values() if not reference_ready(v) and v['code'] not in ('lunch_warmup','insufficient_bars')]
        warmup=bool(health) and not faulty
        parts=[]
        if faulty:parts.append('行情异常：'+'；'.join(f"{v['name']}：{v['reason']}" for v in faulty))
        if waiting:parts.append('K线积累等待：'+'；'.join(f"{v['name']}：{v['reason']}" for v in waiting))
        message='；'.join(parts) or '参照闭合窗口不同步或报价无效'
        return {"status": "reference_warmup" if warmup else "reference_unavailable", **details,
                "entry_rejection":message,
                "events": [] if warmup else [event("REFERENCE_UNAVAILABLE", message+'；暂停新增入场，已登记T仓退出继续监控')]}
    if not gap['passed']:
        return {"status":gap['status'],**details,'entry_rejection':gap['reason'],
                "events": [] if gap['status']=='replan_waiting_confirmation' else [event("PLAN_INVALIDATED",gap['reason'])]}
    b = etf.bars
    if len(b) < 4 or (now - b[-1].end).total_seconds() > cfg["bar_max_age_seconds"]:
        return {"status": "etf_bars_unavailable", **details, "events": []}
    # ETF与三个参照必须属于同一个闭合5分钟窗口。
    if abs((b[-1].end - feeds[primary_key].bars[-1].end).total_seconds()) > 60:
        return {"status": "etf_bars_unaligned", **details, "events": []}
    primary = feeds[primary_key]
    long_veto = primary.price < min(x.low for x in primary.bars[-3:])
    short_veto = primary.price > max(x.high for x in primary.bars[-3:])
    details["live_primary_veto"] = {"long":long_veto,"short":short_veto,
                                    "reference_price":primary.price,"reference_at":primary.quote_at.isoformat()}
    qty = cfg["trade_quantity"]
    touched=(cfg['sell_zone'][0]<=price<=cfg['sell_zone'][1] or any(x.low<=cfg['sell_zone'][1] and x.high>=cfg['sell_zone'][0] for x in b[-8:])) if synchronized else any(cfg['sell_zone'][0]<=x.high<=cfg['sell_zone'][1] for x in b[-8:])
    conditions={
        'long':{'score':score>=cfg['score_threshold'],'price_zone':cfg['buy_zone'][0]<=price<=cfg['buy_zone'][1], 'closed_pattern':bottom_confirmed(b),'primary_veto_passed':not long_veto},
        'short':{'score':score<=-cfg['score_threshold'],'price_zone':cfg['sell_floor']<=price<=cfg['sell_zone'][1], 'zone_touched':touched,'closed_pattern':top_failed(b),'primary_veto_passed':not short_veto}}
    setups={}
    if cfg.get('entry_setup_policy')==setup_module().VERSION:
        setups={side:setup_module().evaluate(b,cfg,price,side) for side in ('long','short')}
        details['entry_setup']=setups
        for side,checks in conditions.items():
            checks.update(price_zone=setups[side]['price_accepted'],closed_pattern=setups[side]['pattern_confirmed'],zone_touched=setups[side]['zone_touched'])
    if cfg.get('weekly_direction') is not None:
        details['weekly_direction']=cfg['weekly_direction']
        for side,checks in conditions.items():checks['weekly_direction']=side in cfg['weekly_direction']['allowed_entry_sides']
    if pv_enabled:
        for side,checks in conditions.items():
            confirmed=[c for c in pv['candidates'] if c['side']==side]
            if cfg.get('wyckoff_new_structures','shadow')=='active' and confirmed:
                checks['closed_pattern']=True
                if side=='short':checks['zone_touched']=True
            checks['own_price_volume']=pv['entry_allowed'][side]
            if checks['closed_pattern'] and not checks['own_price_volume']:
                details['entry_rejection']='已有几何形态，但标的自身量价背景或推进质量未通过'
        for c in pv['candidates']:
            c['gates']['primary_veto_passed']=not (long_veto if c['side']=='long' else short_veto)
            c['blocked_by']=[k for k,v in c['gates'].items() if not v]
    if synchronized:
        details['entry_checks']={}
        details['blocked_candidates']=[]
        for side,checks in conditions.items():
            checks={**checks,'direction_allowed':side in cfg.get('allowed_entry_sides',['long','short'])}
            quality=execution_quality(etf,cfg,side,setups.get(side,{}).get('entry_limit')) if cfg.get('execution_quality_gate') else {'passed':True,'reason':'历史规则未启用成本门槛'}
            checks['execution_quality']=quality['passed']
            details['entry_checks'][side]={'checks':checks,'execution':quality}
            if not checks['direction_allowed'] and all(v for k,v in checks.items() if k!='direction_allowed'):
                details['blocked_candidates'].append({'side':side,'quantity':0,'actionable':False,'reason':'盘前方向限制：仅允许'+ '/'.join(cfg.get('allowed_entry_sides',[])),'execution':quality})
        if details['blocked_candidates']:
            details['entry_rejection']='反向候选满足价格、形态、联动及成本要求，但盘前方向未允许；未发交易指令'
    if "long" in cfg.get("allowed_entry_sides", ["long", "short"]) and all(v for k,v in conditions['long'].items() if k!='primary_veto_passed'):
        events.append(event("BUY_T", "正T买点：主参照主导联动偏强、回踩不破后突破小高点", qty,
                            limit=setups.get('long',{}).get('entry_limit',cfg["buy_zone"][1]), anchor_low=min(x.low for x in b[-4:])))
    elif ("short" in cfg.get("allowed_entry_sides", ["long", "short"]) and all(v for k,v in conditions['short'].items() if k!='primary_veto_passed')):
        events.append(event("SELL_T", "反T卖点：联动偏弱、双峰量减后跌破中间低点", qty, limit=setups.get('short',{}).get('entry_limit',cfg["sell_floor"])))
    elif (score >= cfg["score_threshold"] and all(x.close > cfg["breakout"] for x in b[-2:])
          and b[-1].low >= cfg["sell_zone"][0]):
        events.append(event("BREAKOUT_HOLD", "放量确认尚需人工检查；价格已站上突破区，保留底仓，勿机械反T或追涨"))
    if pv_enabled:
        for e in events:
            if e['kind'] not in ('BUY_T','SELL_T'):continue
            side='long' if e['kind']=='BUY_T' else 'short'
            confirmed=[c for c in pv['candidates'] if c['side']==side]
            structure=confirmed[0] if cfg.get('wyckoff_new_structures','shadow')=='active' and confirmed else None
            e['structure']=structure['kind'] if structure else 'LEGACY_W' if side=='long' else 'LEGACY_M'
            e['message']=('量价买点：' if side=='long' else '量价反T卖点：')+e['structure']+'；标的自身背景、联动及成本分别核验'
            e['anchor_low']=min(x.low for x in b[-4:])
            e['anchor_high']=max(x.high for x in b[-4:])
            e['structure_evidence']=structure or {'background':pv['background'],'features':pv['features']}
    if cfg.get("execution_quality_gate"):
        accepted=[]
        for e in events:
            if e['kind'] not in ('BUY_T','SELL_T'):
                accepted.append(e);continue
            side='long' if e['kind']=='BUY_T' else 'short'
            quality=execution_quality(etf,cfg,side,setups.get(side,{}).get('entry_limit'))
            details['execution_quality']=quality
            if (long_veto if side=='long' else short_veto):
                details['entry_rejection']="主参照实时突破最近15分钟反向极值，取消尚未成交的入场信号"
            elif not quality['passed']:
                details['entry_rejection']=quality['reason']
            else:
                e.update(setup_evidence=setups.get(side),rule_version=cfg.get('rule_version','legacy-v1'),evidence_codes=['closed_bar_pattern','aligned_references','live_primary_veto_passed','cost_spread_risk_passed'],execution=quality)
                accepted.append(e)
        events=accepted
    status='entry_direction_blocked' if details.get('blocked_candidates') else 'entry_quality_rejected' if details.get('entry_rejection') else 'watching'
    return {"status":status, **details, "events":events}



def commission(price, quantity, cfg):
    return max(Decimal(str(cfg["minimum_commission"])),
               Decimal(str(price)) * quantity * Decimal(str(cfg["commission_rate"])))


def remember_manual(state, record, now):
    record = {**record, "id": uuid.uuid4().hex, "at": now.isoformat()}
    state.setdefault("history", []).append(record)
    # Retain confirmed fills: account projection and daily audit require the complete ledger.
    return record


def record_fill(state, action, quantity, price, cfg, now):
    if cfg.get('portfolio_policy') and not state.get('position'):
        raise ValueError('核心调仓成交须通过账户登记入口保存')
    if quantity <= 0 or quantity % 100 or quantity > cfg["max_trade_quantity"]:
        raise ValueError("成交数量必须为100的倍数且不超过T仓上限")
    price = valid_number(price)
    pos = state.get("position")
    fee = commission(price, quantity, cfg)
    if not pos:
        day = now.date().isoformat()
        if day != cfg["plan_date"] or state.get("completed", {}).get(day, 0):
            raise ValueError("不在计划日或当日已完成一轮，不能登记新T仓")
        state["position"] = {"side": "long" if action == "buy" else "short", "quantity": quantity,
                             "entry": price, "entry_fee": str(fee), "day": day,
                             "entry_at":now.isoformat(),
                             "anchor_low": state.get("last_buy_anchor", cfg["stop_loss"]),
                             "anchor_high":state.get('last_sell_anchor',cfg['reverse_stop']),
                             "rule_version":cfg.get('rule_version','legacy-v1')}
        return remember_manual(state, {"action": action, "quantity": quantity, "price": price, "fee": str(fee), "opened": True}, now)
    closing = "sell" if pos["side"] == "long" else "buy"
    if action != closing or quantity != pos["quantity"]:
        raise ValueError(f"已有{pos['side']} T仓；仅支持一次登记{closing} {pos['quantity']}份完整回转，不支持加码/拆单")
    gross = (Decimal(str(price)) - Decimal(str(pos["entry"]))) * quantity
    if pos["side"] == "short":
        gross = -gross
    net = gross - Decimal(pos["entry_fee"]) - fee
    state["position"] = None
    state.setdefault("completed", {})[pos["day"]] = 1
    return remember_manual(state, {"action": action, "quantity": quantity, "price": price, "fee": str(fee),
            "round_net": str(net), "meaning": "相对不做T的现金差额；不含滑点外的其他费用"}, now)


def keep_reduction(state, now):
    pos = state.get("position")
    if not pos or pos["side"] != "short":
        raise ValueError("没有待确认的反T仓位")
    state.setdefault("completed", {})[pos["day"]] = 1
    state["position"] = None
    state["base_reduction"] = state.get("base_reduction", 0) + pos["quantity"]
    return remember_manual(state, {"kept_reduction": pos["quantity"], "note": "未完成T，不计算价差盈利"}, now)


@contextmanager
def locked(runtime):
    import fcntl
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "state.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load_state(runtime):
    db = storage.database_for(runtime)
    state = db.read_state(runtime) if db else storage.read_document(runtime / "state.json")
    if state is None:
        return {"position": None, "completed": {}, "notified": {}}
    if not isinstance(state, dict) or not isinstance(state.get("completed"), dict) or not isinstance(state.get("notified"), dict):
        raise ValueError("状态文件格式异常，拒绝重置持仓")
    return state


def save_state(runtime, state):
    db = storage.database_for(runtime)
    if db:
        try:
            from modules.etf_workspace.trading_account import validate_pending_state
        except ModuleNotFoundError:
            from modules.etf_workspace.trading_account import validate_pending_state
        validate_pending_state(db,runtime,state)
        db.save_state(runtime, state)
    else:
        storage.write_document(runtime / "state.json", state)


def log_record(runtime, record):
    db = storage.database_for(runtime)
    if db:
        db.append_event(runtime, record)
        return
    with (runtime / "events.jsonl").open("a") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")


def default_notification_channel(fallback):
    return "feishu" if feishu_notify.is_configured() else fallback


def notify(message, channel):
    print(message, flush=True)
    if channel == "desktop":
        if sys.platform != "darwin":
            raise RuntimeError("桌面提醒仅支持macOS；其他平台使用--notify console")
        # 文本通过argv传递，不把内容拼进AppleScript代码。
        script = 'on run argv\ndisplay notification (item 1 of argv) with title "AI Invest 交易工作台" sound name "Glass"\nend run'
        subprocess.run(["osascript", "-e", script, message], check=True, timeout=10, capture_output=True)
    elif channel in ("wecom", "all", "feishu"):
        # Old launch arguments continue working after the Feishu migration.
        return {**feishu_notify.send_text(message), "accepted_channels": ["feishu"]}


def process_report(report, state, cfg, runtime, now, channel, dry_run):
    try:
        from modules.etf_workspace import entry_risk_policy
    except ModuleNotFoundError:
        import modules.etf_workspace.entry_risk_policy as entry_risk_policy
    entry_risk_policy.enforce_delivery(report,cfg)
    log_record(runtime, {"at": now.isoformat(), "report": report, "dry_run": dry_run})
    print(json.dumps({"at": now.isoformat(), **report}, ensure_ascii=False), flush=True)
    for e in report["events"]:
        key = f"{now.date()}:{e['kind']}"
        last = state["notified"].get(key)
        # 风险/退出信号冷却60秒，其他提醒15分钟，跨轮询/重启保持。
        cooldown = 60 if state.get("position") else cfg["notification_cooldown_seconds"]
        if (last and e['kind'] in ('PORTFOLIO_BUY', 'PORTFOLIO_SELL')
                and cfg.get('rebalance_reminder_once')):
            continue  # One accepted order reminder per plan and side. Live quotes remain on the dashboard.
        if last and now.timestamp() - last < cooldown:
            continue
        if cfg.get('portfolio_policy'):
            message = (f"{now:%m-%d %H:%M:%S} | {e['kind']}\n{e['message']}\n"
                       f"{cfg.get('name', cfg['symbol'])} {cfg['symbol']}｜计划 {cfg['plan_date']}\n"
                       f"参考限价={e.get('price_limit',report.get('price','未知'))}，份额={e['quantity']}\n"
                       f"按周调整仓位；请核对最新盘口，成交后登记核心调仓。")
        else:
            message = (f"{now:%m-%d %H:%M:%S} | {e['kind']}\n{e['message']}\n"
                   f"{cfg.get('name', cfg['symbol'])} {cfg['symbol']}｜计划 {cfg['plan_date']}\n"
                   f"价格={report.get('price', '未知')}，份额={e['quantity']}，联动评分={report.get('score')}\n"
                   f"参照={report.get('directions')}；仅提醒，成交后请登记。")
        if dry_run:
            print("[DRY-RUN] " + message, flush=True)
            continue
        try:
            delivery = notify(message, channel)
        except (Exception, SystemExit) as exc:
            print(f"通知失败: {type(exc).__name__}；未标记送达，下轮重试", file=sys.stderr)
            continue
        state["notified"][key] = now.timestamp()
        if e["kind"] == "BUY_T":
            state["last_buy_anchor"] = e["anchor_low"]
        if e['kind']=='SELL_T' and e.get('anchor_high') is not None:
            state['last_sell_anchor']=e['anchor_high']
        try:
            storage.append_signal(runtime, {**e, "at":now.isoformat(), "price":report.get("price"),
                                            "score":report.get("score"), "notification":"accepted",
                                            "delivery":delivery if isinstance(delivery,dict) else {'accepted_channels':[channel]}})
        except OSError:
            print("信号审计文件暂不可写；通知去重状态仍保留", file=sys.stderr)


def main(argv=None):
    log = service_logging.setup("intraday")
    log.info("start argv=%s", service_logging.redact(" ".join(sys.argv[1:]), 300))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--runtime", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--notify", choices=["console", "desktop", "wecom", "feishu", "all"],
                        default=default_notification_channel("desktop"))
    parser.add_argument("--once", action="store_true", help="读取一次行情后退出（闭市也可检查取数）")
    parser.add_argument("--dry-run", action="store_true", help="不发送通知、不改变成交状态或提醒去重状态")
    parser.add_argument("--test-notification", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--fill", choices=["buy", "sell"], help="只登记手工完成的实际成交，不发送订单")
    parser.add_argument("--quantity", type=int)
    parser.add_argument("--price", type=float)
    parser.add_argument("--keep-reduction", action="store_true", help="确认反T未买回，转为减仓并结束当日轮次")
    parser.add_argument("--request-id", help="幂等操作编号（16—80字符）。重试同一成交必须复用，相同编号不同参数会被拒绝")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.test_notification:
        notify("通知通道测试；不是买卖信号", "console" if args.dry_run else args.notify)
        return 0
    with locked(args.runtime):
        state = load_state(args.runtime)
        if args.status:
            print(json.dumps({"plan": cfg, "state": state}, ensure_ascii=False, indent=2))
            return 0
        if args.fill or args.keep_reduction:
            if args.dry_run:
                raise ValueError("成交登记不能与--dry-run合用")
            if args.fill and args.keep_reduction:
                raise ValueError("成交登记与确认减仓不能同时执行")
            now = datetime.now(CN)
            if args.request_id is None:
                print("警告：未提供--request-id。重复执行会重复登记成交。重试同一成交请复用操作编号。",
                      file=sys.stderr)
            payload = {"action": "keep_reduction" if args.keep_reduction else args.fill}
            if args.fill:
                if args.quantity is None or args.price is None:
                    raise ValueError("--fill必须同时提供--quantity与--price")
                payload.update(quantity=args.quantity, price=args.price)
            if args.request_id is not None:
                payload["request_id"] = args.request_id
            try:
                from modules.etf_workspace import trading_fills
            except ModuleNotFoundError:
                import modules.etf_workspace.trading_fills as trading_fills
            prior = trading_fills.saved_result(state, payload)
            if prior is not None:
                print(json.dumps(prior, ensure_ascii=False))
                return 0
            # Same registration core as the web dashboard and multi-plan CLI.
            record = trading_fills.register(state, cfg, payload, now)
            save_state(args.runtime, state)
            try:
                log_record(args.runtime, {"at": now.isoformat(), "manual": record,
                                          "request_id": trading_fills.request_id_of(payload)})
            except OSError as exc:
                trading_fills.warn_audit_failure(exc)
            print(json.dumps(record, ensure_ascii=False))
            return 0
    print(f"只提醒不交易 | 计划日 {cfg['plan_date']} | 通道 {args.notify} | 状态 {args.runtime}", flush=True)
    log.info("monitor start plan_day=%s notify=%s runtime=%s once=%s dry_run=%s",
             cfg["plan_date"], args.notify, args.runtime, args.once, args.dry_run)
    # 与短时state锁分开：只允许一个采集进程，成交登记仍可同时运行。
    import fcntl
    monitor_lock = (args.runtime / "monitor.lock").open("a+")
    try:
        fcntl.flock(monitor_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        log.warning("monitor lock busy runtime=%s", args.runtime)
        raise RuntimeError("此runtime目录已有监控进程，请勿重复启动") from exc
    monitor_lock.seek(0)
    monitor_lock.truncate()
    monitor_lock.write(str(os.getpid()))
    monitor_lock.flush()
    (args.runtime / "monitor.pid").write_text(str(os.getpid()))
    last_fetch_errors = None
    while True:
        stop_file = args.runtime / "stop.request"
        if stop_file.exists():
            stop_file.unlink()
            log.info("stop requested")
            print("已收到停止请求；成交状态保留。", flush=True)
            return 0
        started = datetime.now(CN)
        feeds, errors = fetch_snapshot(started, cfg) if args.once or market_open(started) else ({}, {})
        if errors and errors != last_fetch_errors:
            log.warning("fetch errors=%s", service_logging.redact(errors, 400))
        last_fetch_errors = errors or None
        now = datetime.now(CN)
        with locked(args.runtime):
            state = load_state(args.runtime)  # 每轮重读，支持另一个终端登记成交。
            report = assess(feeds, state, cfg, now)
            report["fetch_errors"] = errors
            report["source_health"] = {
                name: {"price": feed.price, "quote_at": feed.quote_at.isoformat(),
                       "source": feed.source,
                       "quote_age_seconds": round((now-feed.quote_at).total_seconds(), 1),
                       "declared_delay_seconds": feed.delay_seconds,
                       "last_closed_bar": feed.bars[-1].end.isoformat() if feed.bars else None,
                       "fresh_quote": fresh_quote(feed, now, cfg)}
                for name, feed in feeds.items()
            }
            if state.get("position") and now.strftime("%H:%M") >= "15:00":
                report["events"].append(event("UNRESOLVED_POSITION", "已闭市但仍登记着T仓：人工核对实际持仓，不能假设已成交", state["position"]["quantity"]))
            process_report(report, state, cfg, args.runtime, now, args.notify, args.dry_run)
            if not args.dry_run:
                save_state(args.runtime, state)
                storage.write_document(args.runtime / "snapshot.json", {"at":now.isoformat(), **report})
        if args.once:
            log.info("once done plan_day=%s errors=%s", cfg["plan_date"], len(errors))
            return 0
        time.sleep(max(5, cfg["poll_seconds"]))


if __name__ == "__main__":
    log = service_logging.setup("intraday")
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log.info("stopped by keyboard interrupt")
        print("监控已停止；登记持仓已保留。")
    except Exception as exc:
        log.exception("monitor failed error=%s", service_logging.exception_text(exc))
        print(f"监控停止: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
