"""Independent, manual-only 5m screen over the existing raw history archive.

No API calls, broker orders, notifications or synthetic minute bars. Incomplete
market coverage is reported explicitly; this is not the original 1m strategy.
"""

import csv
from . import latest_universe
from datetime import date, datetime
from decimal import Decimal as D, ROUND_FLOOR, ROUND_HALF_UP
import gzip
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
from zoneinfo import ZoneInfo

VERSION = "five-minute-observation-v1"
CN = ZoneInfo("Asia/Shanghai")
SCOPE = re.compile(r"(?:sh\.60[0135]|sz\.00[0123])\d{3}")
CUTOFF = "14:50"
TAIL = ("14:35", "14:40", "14:45", "14:50")
# 5 分钟 bar 的「结束标签」：上午 09:35..11:30、下午 13:05..14:50（CUTOFF 之前）。
MARKS = [f"{m // 60:02d}:{m % 60:02d}"
         for base in (570, 780) for m in range(base + 5, base + 121, 5)
         if m <= 890]
RULES = ["昨收口径 MA5 > MA10 > MA20", "14:50 涨幅 3%～5%",
         "同时间累计量比 > 1（前5个交易日均值）", "截至14:50成交额不少于5000万元",
         "尾盘4根5分钟线至少3根收在累计VWAP之上，末价仍在VWAP之上",
         "距尾盘最高价回落不超过1%，无放量下跌；最多展示2只"]
LIMITATIONS = ["按已回填历史行情手动观察，非盘中实时选股；未验证盈利或胜率，不触发自动提醒。",
               "不使用原版的行业强度、全市场情绪、流通市值、换手率和历史涨停过滤。",
               "仅扫描已有足够数据的股票，部分样本结果不能代表全市场。"]


def history_root():
    """历史行情根目录：优先环境变量，其次 /var/lib，最后仓库内 data/。"""
    server = Path("/var/lib/ai-invest-market-history")
    return Path(os.getenv("AI_INVEST_MARKET_HISTORY_ROOT",
                          str(server if server.is_dir() else Path("data/market-history"))))


def _connection(root):
    """只读打开 manifest.sqlite；绝不创建或迁移历史库。"""
    return sqlite3.connect((Path(root) / "manifest.sqlite").resolve().as_uri() + "?mode=ro",
                           uri=True, timeout=10)


def status(root=None):
    """返回页面展示用的版本、最新日期、覆盖股票数与规则说明。"""
    root = Path(root) if root is not None else history_root()
    result = {"version": VERSION, "latest_day": None, "stocks_with_bars": 0,
              "target_stocks": 0, "rules": RULES, "limitations": LIMITATIONS,
              "manual_only": True, "source_available": False}
    try:
        with _connection(root) as conn:
            day, count = conn.execute("""SELECT MAX(max_key),COUNT(DISTINCT code)
                FROM partitions WHERE frequency='5' AND rows>0""").fetchone()
            result.update(latest_day=day, stocks_with_bars=count, source_available=True)
    except (OSError, sqlite3.Error):
        result["reason"] = "尚未接入5分钟历史行情库"
    pool_info, _ = latest_universe.load(root)
    result['universe'] = pool_info
    result['target_stocks'] = pool_info['stocks']
    return result


def _window(root, frequency, code, wanted):
    """按年份读取指定标的的原始分区，只返回 wanted 里的日期/分钟。

    读取时会校验 code、adjustflag=3、分钟标签格式与（按需）去重；
    frequency='5' 时丢弃晚于 CUTOFF 的 bar，保证复盘只使用同一时点之前的数据。
    """
    rows = {}
    for year in sorted({day[:4] for day in wanted}):
        path = Path(root) / frequency / code / (year + ".csv.gz")
        if not path.is_file():
            continue
        with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            fields = next(reader)
            date_index = fields.index("date")
            for values in reader:
                if len(values) <= date_index or values[date_index] not in wanted:
                    continue
                row = dict(zip(fields, values))
                if row.get("code") != code or row.get("adjustflag") != "3":
                    raise ValueError("wrong symbol or adjustment")
                if frequency == "5":
                    stamp = row.get("time", "")
                    if (len(stamp) != 17 or not stamp.isdigit()
                            or stamp[:8] != row["date"].replace("-", "")):
                        raise ValueError("invalid minute label")
                    time = stamp[8:10] + ":" + stamp[10:12]
                    if time > CUTOFF:
                        continue
                    key = (row["date"], time)
                else:
                    key = row["date"]
                if key in rows:
                    raise ValueError("duplicate bars")
                rows[key] = row
    return rows


def _number(row, key, positive=False):
    """用 Decimal 解析行情数值，拒绝 NaN/Inf/负数；positive 时要求 >0。"""
    value = D(row[key])
    if not value.is_finite() or value < 0 or positive and value <= 0:
        raise ValueError("invalid numeric value")
    return value


def _display(value):
    """展示层统一保留两位小数（四舍五入）。"""
    return float(value.quantize(D(".01"), rounding=ROUND_HALF_UP))


def _candidate(root, security, day, previous, *, daily=None, bars=None):
    """对一只股票执行完整的 5 分钟尾盘规则，返回 (候选, 原因)。

    原因值用于覆盖度统计：missing_daily / missing_minutes / invalid_data /
    ineligible / filtered_daily / filtered_intraday / filtered_tail。
    任何数据缺口都直接返回 missing_*，不会用更早的 bar 顶替。
    """
    code, name = security
    daily = _window(root, "d", code, {day, *previous}) if daily is None else daily
    if len(daily) != 21:
        return None, "missing_daily"
    today = daily[day]
    if today.get("tradestatus") not in {"0", "1"}:
        return None, "missing_daily"
    if today.get("tradestatus") != "1":
        return None, "ineligible"
    closes = [_number(daily[d], "close", True) for d in previous]
    averages = [sum(closes[-n:], D(0)) / n for n in (5, 10, 20)]
    if not averages[0] > averages[1] > averages[2]:
        return None, "filtered_daily"
    days = [*previous[-5:], day]
    bars = _window(root, "5", code, set(days)) if bars is None else bars
    totals = {}
    # 先要求最近 5 个交易日 + 当天的 5 分钟 bar 全部齐全，再计算量比与 VWAP。
    for d in days:
        marks = sorted(time for row_day, time in bars if row_day == d)
        if marks != MARKS:
            return None, "missing_minutes"
        for t in MARKS:
            row = bars[d, t]
            low, high, opening, close = (_number(row, key, True)
                                        for key in ("low", "high", "open", "close"))
            if not low <= min(opening, close) <= max(opening, close) <= high:
                return None, "invalid_data"
        totals[d] = (sum((_number(bars[d, t], "volume") for t in MARKS), D(0)),
                     sum((_number(bars[d, t], "amount") for t in MARKS), D(0)))
    typical = sum((totals[d][0] for d in previous[-5:]), D(0)) / 5
    return evaluate_completed(code, name, day, bars, today["preclose"], typical)


def evaluate_completed(code, name, day, bars, preclose, typical_volume):
    """Shared raw-5m rules; history statistics must be validated before calling.

    Live workers provide the prior five-session statistic from their pre-open
    cache, never synthetic historical bars. Only the day's 46 completed bars
    enter this function. Both historical and live scans use identical rules.
    """
    if sorted(t for rd,t in bars if rd==day) != MARKS:
        return None, "missing_minutes"
    for t in MARKS:
        row=bars[day,t]
        low,high,opening,close=(_number(row,k,True) for k in ('low','high','open','close'))
        quantity=_number(row,'volume');cash=_number(row,'amount')
        if not low<=min(opening,close)<=max(opening,close)<=high:
            return None,"invalid_data"
        if (quantity>0 and cash<=0) or (quantity==0 and cash!=0):
            return None,"invalid_data"
    price = _number(bars[day, CUTOFF], "close", True)
    previous_close = _number({'preclose':preclose}, 'preclose', True)
    change = price / previous_close - 1
    volume = sum((_number(bars[day,t],'volume') for t in MARKS),D(0))
    amount = sum((_number(bars[day,t],'amount') for t in MARKS),D(0))
    typical = _number({'volume':typical_volume},'volume',True)
    if not (D(".03") <= change <= D(".05") and volume > typical and amount >= D("50000000")):
        return None, "filtered_intraday"
    cash = shares = D(0)
    above = 0
    volumes = []
    last_close = None
    high_volume_drop = False
    # 尾盘规则：累计 VWAP 上方分钟数、末价站上 VWAP、回撤 <=1%、无放量下跌。
    for time in MARKS:
        row = bars[day, time]
        close = _number(row, "close", True)
        cash += _number(row, "amount")
        quantity = _number(row, "volume")
        shares += quantity
        if time in TAIL:
            above += bool(shares > 0 and close > cash / shares)
            if len(volumes) >= 10 and last_close:
                baseline = median(volumes[-10:])
                high_volume_drop |= (baseline > 0 and quantity >= baseline * 2
                                     and close <= last_close * D(".997"))
        volumes.append(quantity)
        last_close = close
    high = max(_number(bars[day, t], "high", True) for t in TAIL)
    vwap = amount / volume if volume else D(0)
    pullback = 1 - price / high
    if not (above >= 3 and price > vwap and pullback <= D(".01") and not high_volume_drop):
        return None, "filtered_tail"
    return {"code": code.split(".")[1], "symbol": code, "name": name or code,
            "industry": "未使用行业过滤", "price": float(price),
            "limit_price": float((price * D("1.003")).quantize(D(".01"), rounding=ROUND_FLOOR)),
            "change_pct": _display(change * 100), "volume_ratio": _display(volume / typical),
            "above_vwap_minutes": above, "tail_bar_count": 4,
            "pullback_pct": _display(pullback * 100), "vwap": _display(vwap)}, "candidate"


def scan(day, root=None, now=None, *, progress=None):
    """手动扫描某一天的 5 分钟候选（最多 2 只）。

    status 语义：ok=全池评估完成；partial=有股票缺数据；data_unavailable=
    日历/股票池/历史库不可用。不会联网、不会下单、不会发通知。
    """
    day = date.fromisoformat(day).isoformat()
    now = now or datetime.now(CN)
    root = Path(root) if root is not None else history_root()
    result = {"day": day, "version": VERSION, "mode": "5m", "manual_only": True,
              "status": "data_unavailable", "candidates": [], "rules": RULES,
              "limitations": [*LIMITATIONS, latest_universe.NOTE]}
    if day > now.date().isoformat():
        return {**result, "reason": "不能使用未来日期的行情"}
    if day == now.date().isoformat() and now.strftime("%H:%M") < CUTOFF:
        return {**result, "reason": "5分钟版需等待14:50分钟线完成"}
    try:
        with _connection(root) as conn:
            trading = conn.execute("SELECT is_trading_day FROM calendar WHERE date=?", (day,)).fetchone()
            if not trading or not trading[0]:
                return {**result, "reason": "所选日期不是已确认的交易日，请选择最近有行情的交易日"}
            previous = [r[0] for r in conn.execute("""SELECT date FROM calendar
                WHERE date<? AND is_trading_day=1 ORDER BY date DESC LIMIT 20""", (day,))][::-1]
            if len(previous) != 20:
                return {**result, "reason": "缺少前20个交易日的交易日历"}
            pool_info, current = latest_universe.load(root, now)
            result['universe'] = pool_info
            if not pool_info['available']:
                return {**result, 'reason': pool_info['reason']}
            pool = [(r['code'], r['name']) for r in current if not r['ipo_date'] or r['ipo_date']<=day]
            available = {r[0] for r in conn.execute("""SELECT code FROM partitions
                WHERE frequency='5' AND year=? AND rows>0 AND min_key<=? AND max_key>=?""",
                (int(day[:4]), day, day))}
        coverage = {"target_stocks": len(pool), "stocks_with_day_bars": 0,
                    "evaluated_stocks": 0, "missing_data_stocks": 0, "ineligible_stocks": 0,
                    "reasons": {}}
        candidates = []
        for index, security in enumerate(pool):
            if progress is not None and index % 25 == 0:
                progress(index, len(pool))
            if security[0] not in available:
                coverage["missing_data_stocks"] += 1
                continue
            coverage["stocks_with_day_bars"] += 1
            try:
                candidate, reason = _candidate(root, security, day, previous)
            except (OSError, ValueError, KeyError, ArithmeticError, csv.Error, StopIteration):
                candidate, reason = None, "invalid_data"
            coverage["reasons"][reason] = coverage["reasons"].get(reason, 0) + 1
            if reason in {"missing_daily", "missing_minutes", "invalid_data"}:
                coverage["missing_data_stocks"] += 1
            elif reason == "ineligible":
                coverage["ineligible_stocks"] += 1
            else:
                coverage["evaluated_stocks"] += 1
            if candidate:
                candidates.append(candidate)
        if progress is not None:
            progress(len(pool), len(pool))
        result["coverage"] = coverage
        result["candidates"] = sorted(candidates, key=lambda r: (
            -r["above_vwap_minutes"], r["pullback_pct"], -r["volume_ratio"], r["code"]))[:2]
        if not coverage["evaluated_stocks"]:
            result["reason"] = "所选日期尚无足够数据完成5分钟筛选；请等待历史数据补齐或选择其他日期"
        else:
            partial = coverage["missing_data_stocks"] > 0
            result["status"] = "partial" if partial else "ok"
            result["reason"] = ("样本覆盖不完整，仅展示已有数据的观察候选。" if partial else "扫描完成。") + (
                f"已评估 {coverage['evaluated_stocks']} 只，目标池 {coverage['target_stocks']} 只；"
                f"入选 {len(result['candidates'])} 只。")
    except (OSError, sqlite3.Error):
        result["reason"] = "5分钟历史行情库尚未接入或暂不可读"
    return result
