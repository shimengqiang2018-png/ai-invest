"""Point-in-time rules shared by the late-session scanner and historical replay."""

from collections import defaultdict
from statistics import median


SIGNAL_TIME = "14:50"
TAIL_TIMES = [f"14:{minute}" for minute in range(31, 51)]


def session_minutes(asof="15:00"):
    """End labels, with opening-auction amounts included in 09:30 or 09:31."""
    return [f"{minute // 60:02d}:{minute % 60:02d}"
            for minute in (*range(571, 691), *range(781, 901))
            if f"{minute // 60:02d}:{minute % 60:02d}" <= asof]


def _unavailable(day, variant, reason):
    return {"day": day, "variant": variant, "status": "data_unavailable",
            "reason": reason, "candidates": []}


def _totals(conn, days):
    if not days:
        return {}
    params = ",".join("?" for _ in days)
    totals = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='cutoff_totals'").fetchone():
        totals = {(day, code): (volume, amount) for day, code, volume, amount in conn.execute(f"""
            SELECT c.day,c.code,c.volume,c.amount FROM cutoff_totals c
            JOIN universe u ON c.day=u.day AND c.code=u.code
            WHERE c.day IN ({params}) AND u.eligible=1
        """, days)}
    # Partial caches cannot establish coverage for an entire market day.
    # Fill missing (day, code) entries from the original minute partition.
    rows = conn.execute(f"""
        SELECT m.day, m.code, SUM(m.volume), SUM(m.amount),
               COUNT(*) = COUNT(m.amount) AND COUNT(*) = COUNT(m.volume)
                 AND COUNT(CASE WHEN m.time>'09:30' THEN 1 END)=230
        FROM minute m JOIN universe u ON m.day=u.day AND m.code=u.code
        WHERE m.day IN ({params}) AND m.time<=? AND u.eligible=1
        GROUP BY m.day,m.code
    """, (*days, SIGNAL_TIME))
    for day, code, volume, amount, exact in rows:
        totals.setdefault((day, code), (volume if exact else None, amount if exact else None))
    return totals


def _breadth(values):
    return sum(change > 0 for change in values) / len(values)


def _tail(conn, day, code, price, asof=SIGNAL_TIME):
    rows = list(conn.execute("""
        SELECT time, high, close, volume, amount FROM minute
        WHERE day=? AND code=? AND time<=? ORDER BY time
    """, (day, code, asof)))
    expected = TAIL_TIMES + [f"14:{minute}" for minute in range(51, int(asof[-2:]) + 1)]
    tail = [row for row in rows if row[0] >= TAIL_TIMES[0]]
    if ([row[0] for row in rows if row[0] != "09:30"] != session_minutes(asof)
            or [row[0] for row in tail] != expected or any(
            any(value is None for value in row[1:]) for row in rows)):
        return None
    above = 0
    amount = volume = 0
    previous_close = None
    high_volume_drop = False
    volumes = []
    for time, _, close, shares, cash in rows:
        amount += cash
        volume += shares
        if time >= TAIL_TIMES[0]:
            if time <= SIGNAL_TIME:
                above += volume > 0 and close > amount / volume
            if len(volumes) >= 10 and previous_close:
                typical = median(volumes[-10:])
                if typical > 0 and shares >= 2 * typical and close / previous_close <= 0.997:
                    high_volume_drop = True
        volumes.append(shares)
        previous_close = close
    if volume <= 0:
        return None
    vwap = amount / volume
    pullback = 1 - price / max(row[1] for row in tail)
    return {
        "above_vwap_minutes": above, "vwap": vwap, "pullback_pct": pullback * 100,
        "high_volume_drop": high_volume_drop,
        "passed": above >= 16 and price > vwap and price >= max(row[1] for row in tail) * .99
        and not high_volume_drop,
    }


def scan(conn, day, variant="C"):
    if variant not in {"A", "B", "C"}:
        raise ValueError("回测版本须为 A、B 或 C")
    session = conn.execute("SELECT universe_complete FROM sessions WHERE day=?", (day,)).fetchone()
    if not session or not session[0]:
        return _unavailable(day, variant, "缺少当日时点股票池")
    history = list(conn.execute("""
        SELECT day,daily_complete,minute_complete,universe_complete
        FROM sessions WHERE day<? ORDER BY day DESC LIMIT 20
    """, (day,)))
    if len(history) != 20 or not all(row[1] and row[3] for row in history):
        return _unavailable(day, variant, "缺少前20个交易日的完整日线或时点股票池")
    baseline = history if variant != "A" else history[:5]
    if not all(row[2] for row in baseline):
        return _unavailable(day, variant, "缺少同时间量比或成交额所需历史分钟数据")

    pool = {row[0]: tuple(row[1:]) for row in conn.execute("""
        SELECT code,name,industry,prev_close,lower_limit,float_shares,upper_limit
        FROM universe WHERE day=? AND eligible=1
    """, (day,))}
    prices = defaultdict(dict)
    # The normalized feed must provide exact cutoff marks, including flat no-trade bars.
    for code, time, close in conn.execute("""
        SELECT m.code,m.time,m.close FROM minute m
        JOIN universe u ON m.day=u.day AND m.code=u.code
        WHERE m.day=? AND u.eligible=1 AND m.time IN ('14:30','14:50')
    """, (day,)):
        if close is not None:
            prices[time][code] = close
    if not pool or any(len(prices[t]) != len(pool) for t in ("14:30", SIGNAL_TIME)):
        return _unavailable(day, variant, "盘中行情未覆盖当日股票池")
    if not all(item[2] and item[3] and item[4] and item[5] for item in pool.values()):
        return _unavailable(day, variant, "股票池存在缺失的昨收、跌停价或流通股本")

    days = [row[0] for row in baseline]
    totals = _totals(conn, [day, *days])
    market_change = {code: prices[SIGNAL_TIME][code] / info[2] - 1
                     for code, info in pool.items()}
    result = {"day": day, "variant": variant, "status": "ok", "candidates": []}
    strengths = {}
    if variant != "A":
        amounts = defaultdict(float)
        sectors = defaultdict(lambda: defaultdict(float))
        counts = defaultdict(int)
        for hist_day, code, industry in conn.execute("""
            SELECT day,code,industry FROM universe WHERE eligible=1 AND day BETWEEN ? AND ?
        """, (days[-1], day)):
            shares, amount = totals.get((hist_day, code), (None, None))
            if amount is None:
                return _unavailable(day, variant, "缺少全市场同时间成交额覆盖")
            amounts[hist_day] += amount
            sectors[hist_day][industry] += amount
            counts[hist_day] += 1
        typical = median(amounts[d] for d in days)
        if not typical or not all(counts[d] for d in days):
            return _unavailable(day, variant, "历史市场成交额基线无效")
        breadth_now = _breadth(market_change.values())
        breadth_earlier = _breadth([prices["14:30"][c] / p[2] - 1 for c, p in pool.items()])
        down_limit = sum(prices[SIGNAL_TIME][c] <= p[3] for c, p in pool.items()) / len(pool)
        market_ratio = amounts[day] / typical
        result["market"] = {"breadth": breadth_now, "breadth_1430": breadth_earlier,
                            "limit_down_ratio": down_limit, "amount_ratio": market_ratio}
        if not (breadth_now >= .55 and breadth_now >= breadth_earlier - .05 - 1e-12
                and down_limit <= .005 and market_ratio >= .9):
            result["reason"] = "市场情绪过滤未通过"
            return result
        if variant == "C":
            if any(not info[1] for info in pool.values()):
                return _unavailable(day, variant, "当日行业归属缺失")
            for historical_day in days:
                if sectors[historical_day].get(None) or sectors[historical_day].get(""):
                    return _unavailable(day, variant, "历史行业归属缺失")
            groups = defaultdict(list)
            for code, change in market_change.items():
                groups[pool[code][1]].append(change)
            market_median = median(market_change.values())
            for industry, changes in groups.items():
                relative = median(changes) - market_median
                sector_baseline = [sectors[d].get(industry) for d in days]
                if len(changes) >= 10 and relative >= .008 and _breadth(changes) >= .65:
                    if all(sector_baseline) and sectors[day][industry] >= 1.2 * median(sector_baseline):
                        strengths[industry] = relative

    previous = defaultdict(list)
    for code, close, limit, eligible in conn.execute("""
        SELECT d.code,d.close,u.upper_limit,u.eligible FROM daily d
        LEFT JOIN universe u ON u.day=d.day AND u.code=d.code
        JOIN universe today ON today.day=? AND today.code=d.code AND today.eligible=1
        WHERE d.day>=? AND d.day<? ORDER BY d.day DESC
    """, (day, history[-1][0], day)):
        previous[code].append((close, limit, eligible))
    result["coverage"] = {"missing_candidate_history": []}
    candidates = []
    for code, change in market_change.items():
        name, industry, _, _, float_shares, upper_limit = pool[code]
        if variant == "C" and industry not in strengths:
            continue
        price = prices[SIGNAL_TIME][code]
        shares = totals.get((day, code), (None, None))[0]
        if shares is None:
            return _unavailable(day, variant, "缺少当日累计成交量覆盖")
        refs = [totals.get((d, code), (None, None))[0] for d in days[:5]]
        if not (.03 - 1e-12 <= change <= .05 + 1e-12 and 5e9 <= price * float_shares <= 20e9
                and .05 <= shares / float_shares <= .1 and all(v is not None for v in refs)
                and sum(refs) > 0 and shares * 5 > sum(refs)):
            continue
        rows = previous[code]
        closes = [row[0] for row in rows]
        if len(closes) != 20 or any(cap is None or eligible is None for _, cap, eligible in rows):
            result["coverage"]["missing_candidate_history"].append(code)
            continue
        if not any(eligible and cap and close >= cap for close, cap, eligible in rows):
            continue
        if not sum(closes[:5]) / 5 > sum(closes[:10]) / 10 > sum(closes) / 20:
            continue
        tail = _tail(conn, day, code, price) if variant == "C" else None
        if variant == "C" and (not tail or not tail["passed"]):
            continue
        candidates.append({
            "code": code, "name": name, "industry": industry, "price": price,
            "limit_price": min(upper_limit, int((price * 1.003 + 1e-9) * 100) / 100),
            "industry_relative_pct": strengths.get(industry, 0) * 100,
            "change_pct": change * 100, "turnover_pct": shares / float_shares * 100,
            "volume_ratio": shares * 5 / sum(refs), **(tail or {}),
        })
    ranked = sorted(candidates, key=lambda row: (-row["industry_relative_pct"],
                    -row.get("above_vwap_minutes", 0), row.get("pullback_pct", 0), row["code"]))
    selected = set()
    for row in ranked:
        if row["industry"] and row["industry"] in selected:
            continue
        result["candidates"].append(row)
        selected.add(row["industry"])
        if len(result["candidates"]) == 2:
            break
    return result


def buy_trigger(conn, day, code, limit_price, asof, variant="C"):
    """Evaluate the last completed bar using only quotes available at the time."""
    row = conn.execute("""
        SELECT m.close,m.volume,u.prev_close,u.upper_limit,m.low
        FROM minute m JOIN universe u ON u.day=m.day AND u.code=m.code
        WHERE m.day=? AND m.code=? AND m.time=? AND u.eligible=1
    """, (day, code, asof)).fetchone()
    if row:
        close, volume, previous, upper, low = row
        if (upper is None or low is None or low >= upper):
            return None
        if not (close is not None and volume is not None and previous is not None
                and volume > 0 and previous > 0 and close <= previous * 1.05 + 1e-9
                and close <= limit_price):
            return None
        if variant == "C":
            tail = _tail(conn, day, code, close, asof)
            if not tail or not tail["passed"]:
                return None
        return close
    return None
