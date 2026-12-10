"""独立、低频的近期 1 分钟备用数据源适配器（仅 std lib，未接入 CLI）。

三源均已实测可返回近期 1 分钟 K 线：腾讯 m1、东财 klt=1、新浪 getKLineData scale=1。
新浪的 scale=1 在 2026-11-22 实测为真正的 60 秒间隔（详见报告），因此纳入第三源；
不引入 akshare / stock_zh_a_hist_min_sina 等额外依赖。
本模块不自动重试、不轮换主机、不切换源、不发通知、不下单；源冷却由主 Agent 管理。
"""
from datetime import datetime, timedelta
import json
import math
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")
SCOPE = re.compile(r"(?:sh\.60[0135]|sz\.00[0123])\d{3}")

TIMEOUT_S = 5
MAX_BYTES = 1_000_000
GRACE_SECONDS = 20

TENCENT = "tencent"
EASTMONEY = "eastmoney"
SINA = "sina"
AVAILABLE_SOURCES = (TENCENT, EASTMONEY, SINA)

TENCENT_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
EASTMONEY_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
SINA_KLINE_URL = (
    "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_data=/"
    "CN_MarketDataService.getKLineData"
)
SINA_NOTE = (
    "2026-11-22 实测：CN_MarketDataService.getKLineData scale=1 返回 320 根、"
    "会话内相邻间隔 60 秒、volume 单位为股、amount 单位为元，末根与东财同根成交额一致。"
    "stock_zh_a_hist_min_sina 需引入 akshare 依赖，本适配器不采用。"
)

# 09:31-11:30 与 13:01-15:00 的完成分钟标签；09:30 单列为集合竞价。
MARKS = frozenset(
    f"{m // 60:02d}:{m % 60:02d}"
    for base in (570, 780)
    for m in range(base + 1, base + 121)
)


def available_sources():
    return AVAILABLE_SOURCES


def sina_status():
    return {"source": SINA, "available": True, "note": SINA_NOTE,
            "investigated_endpoint": SINA_KLINE_URL, "scale_probed": 1}


def _check_code(code):
    if not isinstance(code, str) or not SCOPE.fullmatch(code):
        raise ValueError("仅支持沪深主板 sh.60xxxx / sz.00xxxx")
    return code


def _number(value, positive=False, nullable=False):
    if isinstance(value, bool):
        raise ValueError("布尔值不是行情数值")
    if value is None and nullable:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("行情数值不是有效数字") from None
    if not math.isfinite(number) or number < 0 or (positive and number <= 0):
        raise ValueError("行情数值必须有限且满足正负约束")
    return number


def _label(at):
    return at.strftime("%H:%M")


def _bar(at, open_, close, high, low, volume_shares, amount, kind):
    label = _label(at)
    if label != "09:30" and label not in MARKS:
        raise ValueError("非法 1 分钟时间标签")
    if kind != ("opening_auction" if label == "09:30" else "continuous"):
        raise ValueError("分钟类型与标签不匹配")
    row = {"day": at.date().isoformat(), "time": label,
           "open": open_, "close": close, "high": high, "low": low,
           "volume": volume_shares, "amount": amount, "kind": kind}
    if not low <= min(open_, close) <= max(open_, close) <= high:
        raise ValueError("非法 OHLC")
    return row


def _completed_bars(raw_bars, now):
    """raw_bars: [(datetime, open, close, high, low, volume_shares, amount)]。

    拒绝重复/乱序/未来/非法时刻，按 20 秒宽限只保留已完成 bar；不补缺分钟。
    """
    completed, previous = [], None
    for at, open_, close, high, low, volume_shares, amount in raw_bars:
        if at.second or at.microsecond:
            raise ValueError("分钟标签须为整分")
        if previous is not None and at <= previous:
            raise ValueError("重复或乱序分钟线")
        previous = at
        if at > now + timedelta(minutes=1):
            raise ValueError("未来分钟线")
        row = _bar(at, open_, close, high, low, volume_shares, amount,
                   "opening_auction" if _label(at) == "09:30" else "continuous")
        if at <= now - timedelta(seconds=GRACE_SECONDS):
            completed.append(row)
    if not completed:
        raise ValueError("无已完成的最近 1 分钟线")
    return completed


def _last_bar_end(bars):
    return datetime.fromisoformat(bars[-1]["day"] + "T" + bars[-1]["time"]).replace(tzinfo=CN)


def _feed(source, code, name, quote_at, quote_time_kind, now, bars, eligibility_verified):
    if eligibility_verified:
        risk_excluded = "ST" in name.upper() or "退" in name
    else:
        # 没有可核验的名称元数据：既不凭代码断定非 ST，也不报排除，交给主 Agent 快照核验。
        risk_excluded = None
    return {
        "source": source, "code": code, "period": 1, "adjustment": "raw",
        "name": name, "quote_at": quote_at.isoformat(),
        "quote_time_kind": quote_time_kind, "fetched_at": now.isoformat(),
        "risk_excluded": risk_excluded, "eligibility_verified": eligibility_verified,
        "bars": bars,
    }


def _provider_name(value):
    name = str(value).strip() if value is not None else ""
    if name in {"", "-", "未知", "None"}:
        return ""
    return name


def parse_tencent(payload, code, now):
    """纯函数：腾讯 mkline m1  payload -> feed。第 7 字段是换手率基点，不是成交额。"""
    _check_code(code)
    symbol = code.replace(".", "")
    try:
        node = payload["data"][symbol]
        quote = node["qt"][symbol]
    except (TypeError, KeyError):
        raise ValueError("腾讯响应缺少标的节点或报价") from None
    if len(quote) <= 2 or str(quote[2]).strip() != code[3:]:
        raise ValueError("腾讯报价标的代码不匹配")
    name = _provider_name(quote[1] if len(quote) > 1 else "")
    eligibility_verified = bool(name)

    quoted = None
    if len(quote) > 30 and quote[30]:
        try:
            quoted = datetime.strptime(str(quote[30]), "%Y%m%d%H%M%S").replace(tzinfo=CN)
        except (TypeError, ValueError):
            quoted = None
        else:
            if quoted > now + timedelta(seconds=5):
                raise ValueError("腾讯报价时间在未来")

    raw_bars = []
    try:
        rows = node["m1"]
    except (TypeError, KeyError):
        raise ValueError("腾讯响应缺少 m1 分钟线") from None
    for raw in rows:
        at = datetime.strptime(str(raw[0]), "%Y%m%d%H%M").replace(tzinfo=CN)
        # raw[2]=收盘、raw[3]=最高、raw[4]=最低、raw[5]=成交量(手)；无成交额。
        raw_bars.append((at, _number(raw[1], positive=True), _number(raw[2], positive=True),
                         _number(raw[3], positive=True), _number(raw[4], positive=True),
                         _number(raw[5]) * 100, None))
    bars = _completed_bars(raw_bars, now)
    if not eligibility_verified or quoted is None:
        # 有名无时间绝不能默认成 now；退化为最后一根完成 bar 的时间。
        quote_at, quote_time_kind = _last_bar_end(bars), "bar_end"
    else:
        quote_at, quote_time_kind = quoted, "provider_quote"
    return _feed(TENCENT, code, name, quote_at, quote_time_kind, now, bars, eligibility_verified)


def parse_eastmoney(payload, code, now):
    """纯函数：东财 kline klt=1 payload -> feed；fields2=f51..f57。"""
    _check_code(code)
    try:
        data = payload["data"]
    except (TypeError, KeyError):
        raise ValueError("东财响应缺少 data") from None
    if str(data.get("code", "")) != code[3:]:
        raise ValueError("东财分钟线标的代码不匹配")
    expected_market = 1 if code.startswith("sh.") else 0
    if str(data.get("market", "")) not in {str(expected_market)}:
        raise ValueError("东财分钟线市场与代码不匹配")
    name = _provider_name(data.get("name"))
    eligibility_verified = bool(name)

    klines = data.get("klines")
    if not isinstance(klines, list) or not klines:
        raise ValueError("东财响应缺少 klines")
    days = sorted({str(line).split(",", 1)[0][:10] for line in klines})
    latest_day = days[-1]
    raw_bars = []
    for line in klines:
        fields = str(line).split(",")
        if len(fields) < 7:
            raise ValueError("东财分钟线字段缺失")
        if fields[0][:10] != latest_day:
            # 东财 1m 旧交易日可能出现 open=0；只取最近交易日，其余不补造。
            continue
        at = datetime.strptime(fields[0][:16], "%Y-%m-%d %H:%M").replace(tzinfo=CN)
        # fields2 顺序：时间/开/收/高/低/成交量(手)/成交额(元)。
        raw_bars.append((at, _number(fields[1], positive=True), _number(fields[2], positive=True),
                         _number(fields[3], positive=True), _number(fields[4], positive=True),
                         _number(fields[5]) * 100, _number(fields[6], nullable=True)))
    bars = _completed_bars(raw_bars, now)
    # 东财 kline 不提供独立报价时刻；只能标注最后一根完成 bar 的时间。
    return _feed(EASTMONEY, code, name, _last_bar_end(bars), "bar_end", now, bars,
                 eligibility_verified)


def _sina_array(content):
    """从新浪 JSONP 包装里取出 JSON 数组；不依赖第三方库。"""
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)
    match = re.search(r"var\s+_data\s*=\s*\(?(\[.*\])\s*\)?\s*;?\s*$", text, re.S)
    if not match:
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end <= start:
            raise ValueError("新浪 JSONP 响应格式异常")
        match_text = text[start:end + 1]
    else:
        match_text = match.group(1)
    rows = json.loads(match_text)
    if not isinstance(rows, list) or not rows:
        raise ValueError("新浪分钟线为空")
    return rows


def parse_sina(payload, code, now):
    """纯函数：新浪 getKLineData scale=1 JSONP 数组 -> feed。

    volume 已是股、amount 已是元；响应无代码/名称元数据，name 置空并要求主 Agent 快照核验。
    """
    _check_code(code)
    rows = _sina_array(payload)
    raw_bars = []
    for row in rows:
        if not isinstance(row, dict) or not {"day", "open", "high", "low", "close", "volume",
                                             "amount"} <= set(row):
            raise ValueError("新浪分钟线字段缺失")
        at = datetime.strptime(str(row["day"])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN)
        # 新浪列序为 open/high/low/close，与东财 open/close/high/low 不同。
        raw_bars.append((at, _number(row["open"], positive=True),
                         _number(row["close"], positive=True),
                         _number(row["high"], positive=True),
                         _number(row["low"], positive=True),
                         _number(row["volume"]),
                         _number(row["amount"], nullable=True)))
    bars = _completed_bars(raw_bars, now)
    # 新浪此接口不返回报价时刻或名称；不得默认 now，也不得凭代码构造非 ST 结论。
    return _feed(SINA, code, "", _last_bar_end(bars), "bar_end", now, bars, False)


def _http_get(url, headers=None, timeout=TIMEOUT_S, max_bytes=MAX_BYTES):
    if timeout > TIMEOUT_S or max_bytes > MAX_BYTES:
        raise ValueError("超出适配器允许的超时或读取上限")
    request = Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=timeout) as response:
        content = response.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ValueError("行情响应超过 1MB 读取限额")
    return content


def _fetch_tencent(code, now, transport):
    url = TENCENT_URL + "?" + urlencode({"param": code.replace(".", "") + ",m1,,320"})
    content = transport(url, headers={"User-Agent": "Mozilla/5.0",
                                      "Referer": "https://gu.qq.com/"},
                        timeout=TIMEOUT_S, max_bytes=MAX_BYTES)
    return parse_tencent(json.loads(content), code, now)


def _fetch_eastmoney(code, now, transport):
    params = {"secid": ("1." if code.startswith("sh.") else "0.") + code[3:],
              "beg": "19790101", "end": "20500101", "klt": 1, "fqt": 0, "lmt": 1000,
              "fields1": "f1,f2,f3,f4,f5,f6",
              "fields2": "f51,f52,f53,f54,f55,f56,f57"}
    url = EASTMONEY_URL + "?" + urlencode(params)
    content = transport(url, headers={"User-Agent": "Mozilla/5.0",
                                      "Referer": "https://quote.eastmoney.com/"},
                        timeout=TIMEOUT_S, max_bytes=MAX_BYTES)
    return parse_eastmoney(json.loads(content), code, now)


def _fetch_sina(code, now, transport):
    params = {"symbol": code.replace(".", ""), "scale": 1, "ma": "no", "datalen": 320}
    url = SINA_KLINE_URL + "?" + urlencode(params)
    content = transport(url, headers={"User-Agent": "Mozilla/5.0",
                                      "Referer": "https://finance.sina.com.cn/"},
                        timeout=TIMEOUT_S, max_bytes=MAX_BYTES)
    return parse_sina(content, code, now)


def fetch_source(source, code, now=None, transport=None):
    """统一入口：fetch_source(source, 'sh.600000', now, transport)。

    source ∈ {'tencent', 'eastmoney', 'sina'}，三者均已实测可用。
    transport(url, headers, timeout, max_bytes) -> bytes，默认 std lib；注入用于离线测试。
    now=None 时取 Asia/Shanghai 当前时刻。本函数不重试、不切换源。
    """
    _check_code(code)
    now = now or datetime.now(CN)
    transport = transport or _http_get
    if source == SINA:
        return _fetch_sina(code, now, transport)
    if source == TENCENT:
        return _fetch_tencent(code, now, transport)
    if source == EASTMONEY:
        return _fetch_eastmoney(code, now, transport)
    raise ValueError("未知数据源：" + str(source))
