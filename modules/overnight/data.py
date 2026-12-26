"""Daily-history adapters and validated imports for overnight research."""

import csv
from datetime import date
import io
import json
import math
import os
from pathlib import Path
import re
import struct
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

TDX_URL = "https://www.tdx.com.cn/products/data/data/g4day/{}.zip"
MAINBOARD = re.compile(r"(?:60[0135]|00[0123])\d{3}")
TIMES = re.compile(r"(?:09:[3-5]\d|10:[0-5]\d|11:[0-2]\d|11:30|13:(?:0[1-9]|[1-5]\d)|14:[0-5]\d|15:00)")
MINUTE_COLUMNS = ("code", "time", "open", "high", "low", "close", "volume", "amount")
UNIVERSE_COLUMNS = ("code", "name", "industry", "eligible", "prev_close", "upper_limit",
                    "lower_limit", "float_shares")


def init_db(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS daily (
          day TEXT NOT NULL,code TEXT NOT NULL,close REAL NOT NULL,
          volume REAL NOT NULL,amount REAL NOT NULL,PRIMARY KEY(day,code)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS universe (
          day TEXT NOT NULL, code TEXT NOT NULL,name TEXT NOT NULL,industry TEXT,
          eligible INTEGER NOT NULL,prev_close REAL,upper_limit REAL,lower_limit REAL,
          float_shares REAL,PRIMARY KEY(day,code)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS minute (
          day TEXT NOT NULL,code TEXT NOT NULL,time TEXT NOT NULL,
          open REAL NOT NULL,high REAL NOT NULL,low REAL NOT NULL,close REAL NOT NULL,
          volume REAL NOT NULL,amount REAL,PRIMARY KEY(day,code,time)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS sessions (
          day TEXT PRIMARY KEY,daily_complete INTEGER NOT NULL DEFAULT 0,
          minute_complete INTEGER NOT NULL DEFAULT 0,universe_complete INTEGER NOT NULL DEFAULT 0
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS minute_source (
          day TEXT NOT NULL,code TEXT NOT NULL,source TEXT NOT NULL,
          PRIMARY KEY(day,code)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS cutoff_totals (
          day TEXT NOT NULL,code TEXT NOT NULL,volume REAL NOT NULL,amount REAL,
          PRIMARY KEY(day,code)
        ) WITHOUT ROWID;
    """)


def _http(url, limit=12_000_000, timeout=10):
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0",
                                       "Referer": "https://finance.qq.com/"}),
                 timeout=timeout) as response:
        content = response.read(limit + 1)
    if len(content) > limit:
        raise ValueError("行情响应超出允许大小")
    return content


def in_scope(code, name):
    upper_name = name.upper().lstrip()
    return bool(MAINBOARD.fullmatch(code)) and not (
        upper_name.startswith(("ST", "*ST", "SST", "S*ST", "退")) or upper_name.endswith("退"))


def _valid_time(value):
    return TIMES.fullmatch(value) is not None


def _number(value, nullable=False):
    if value is None and nullable:
        return None
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("行情数值必须有限且非负")
    return value


def _daily_records(content, day):
    """Read the official TDX daily ZIP layout documented in a-stock-data §1.3."""
    suffix = day.replace("-", "")[2:]
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        for market, minimum in (("sh", 10000), ("sz", 3000)):
            codes = archive.read(market + suffix + ".cod")
            blocks = archive.read(market + suffix + ".md1")
            if len(codes) % 150 or len(blocks) % 512 or len(codes) // 150 != len(blocks) // 512:
                raise ValueError(f"通达信 {market} 行情包格式或长度异常")
            seen, slots, priced = set(), set(), 0
            for offset in range(0, len(codes), 150):
                record = codes[offset:offset + 150]
                code = record[:6].decode("ascii")
                slot = struct.unpack_from("<H", record, 32)[0]
                if not code.isascii() or not code.isdigit() or code in seen or slot in slots:
                    raise ValueError(f"通达信 {market} 证券代码或序号异常")
                seen.add(code)
                slots.add(slot)
                block = blocks[slot * 512:(slot + 1) * 512]
                if len(block) != 512:
                    raise ValueError(f"通达信 {market} 行情序号越界")
                previous, open_, high, low, close = struct.unpack_from("<5d", block, 4)
                if not all(math.isfinite(value) for value in (previous, open_, high, low, close)):
                    raise ValueError("通达信行情包出现非法价格")
                if close <= 0:
                    continue
                priced += 1
                name = record[40:72].split(b"\0", 1)[0].decode("gbk").strip()
                belongs = (code.startswith("60") if market == "sh" else code.startswith("00"))
                if belongs and in_scope(code, name):
                    volume = struct.unpack_from("<Q", block, 56)[0]
                    amount = _number(struct.unpack_from("<d", block, 72)[0])
                    yield code, close, volume, amount
            if priced < minimum:
                raise ValueError(f"通达信 {market} 可用报价不足 {minimum} 条")


def _baostock_daily_records(path, day):
    """Read a BaoStock whole-market unadjusted daily export."""
    with Path(path).open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        required = {"date", "code", "close", "volume", "amount", "adjustflag", "isST", "tradestatus"}
        if not required <= set(reader.fieldnames or ()):
            raise ValueError("BaoStock 日线缺少市场、价格、复权或风险状态字段")
        seen = set()
        for row in reader:
            market, sep, code = row["code"].partition(".")
            if (
                not sep or market not in {"sh", "sz"} or not MAINBOARD.fullmatch(code)
                or market != ("sh" if code.startswith("60") else "sz")
            ):
                continue
            if row["date"] != day or row["adjustflag"] != "3":
                raise ValueError("BaoStock 日线须为同一指定交易日的不复权数据")
            if code in seen:
                raise ValueError(f"BaoStock 日线证券重复：{code}")
            seen.add(code)
            if row["isST"] not in {"0", "1"} or row["tradestatus"] not in {"0", "1"}:
                raise ValueError(f"BaoStock 日线缺少交易状态：{code}")
            if row["isST"] == "1":
                continue
            close = _number(row["close"] or 0)
            if not close and row["tradestatus"] == "0":
                continue
            volume, amount = _number(row["volume"] or 0), _number(row["amount"] or 0)
            if not close or (row["tradestatus"] == "1" and (not volume or not amount)):
                raise ValueError(f"BaoStock 日线成交字段无效：{code}")
            yield code, close, volume, amount


def update_daily(conn, day, archive=None, baostock_csv=None, *, awaiting_publication=False):
    day = date.fromisoformat(day).isoformat()
    status = conn.execute("SELECT daily_complete FROM sessions WHERE day=?", (day,)).fetchone()
    if status and status[0]:
        count = conn.execute("SELECT COUNT(*) FROM daily WHERE day=?", (day,)).fetchone()[0]
        return {"day": day, "status": "already_complete", "daily_rows": count}
    if baostock_csv:
        source = "BaoStock"
        rows = [(day, *row) for row in _baostock_daily_records(baostock_csv, day)]
    else:
        source = "TDX"
        try:
            content = (Path(archive).read_bytes() if archive else
                       _http(TDX_URL.format(day.replace("-", "")), timeout=45))
        except HTTPError as exc:
            if exc.code != 404 or not awaiting_publication:
                raise
            return {"day": day, "status": "pending_publication", "source": source,
                    "reason": "通达信日线包尚未发布（HTTP 404），等待18:05重试"}
        rows = [(day, *row) for row in _daily_records(content, day)]
    if len(rows) < 1500:
        raise ValueError(f"{source} 主板非风险警示样本不足，取消落库")
    with conn:
        conn.execute("INSERT OR IGNORE INTO sessions(day) VALUES (?)", (day,))
        conn.execute("DELETE FROM daily WHERE day=?", (day,))
        conn.executemany("INSERT INTO daily VALUES (?,?,?,?,?)", rows)
        conn.execute("UPDATE sessions SET daily_complete=1 WHERE day=?", (day,))
    return {"day": day, "status": "ok", "daily_rows": len(rows), "source": source}


def _validated_minute(day, row):
    code, time, open_, high, low, close, volume, amount = row
    values = [_number(n) for n in (open_, high, low, close, volume)]
    open_, high, low, close, volume = values
    if (not MAINBOARD.fullmatch(code) or not _valid_time(time)
            or not 0 < low <= min(open_, close) <= max(open_, close) <= high):
        raise ValueError(f"分钟线代码、时间或 OHLC 无效：{code}/{time}")
    return day, code, time, open_, high, low, close, volume, _number(amount, nullable=True)


def import_session(conn, document):
    """Replace normalized feed partitions atomically, preserving unprovided partitions."""
    day = date.fromisoformat(document["day"]).isoformat()
    ubars = document.get("universe")
    mbars = document.get("minute")
    if ubars is None and mbars is None:
        raise ValueError("导入内容缺少 universe 或 minute")
    assert_universe = document.get("universe_complete") is True
    assert_minute = document.get("minute_complete") is True
    with conn:
        conn.execute("INSERT OR IGNORE INTO sessions(day) VALUES (?)", (day,))
        if ubars is not None:
            rows = []
            for record in ubars:
                code, name, industry, eligible, previous, upper, lower, float_shares = (
                    record[key] for key in UNIVERSE_COLUMNS)
                if (not MAINBOARD.fullmatch(code) or eligible not in (0, 1)
                        or eligible and not in_scope(code, name)):
                    raise ValueError("时点股票池代码或资格无效")
                numbers = [_number(value, nullable=True)
                           for value in (previous, upper, lower, float_shares)]
                if eligible and (not industry or not all(numbers)
                                 or not numbers[2] < numbers[0] < numbers[1]):
                    raise ValueError("时点股票池缺少行业、涨跌停价或流通股本")
                rows.append((day, code, name, industry, eligible, *numbers))
            if assert_universe and not any(row[4] for row in rows):
                raise ValueError("完整股票池不能没有可交易主板股票")
            conn.execute("DELETE FROM universe WHERE day=?", (day,))
            conn.executemany("INSERT INTO universe VALUES (?,?,?,?,?,?,?,?,?)", rows)
            conn.execute("UPDATE sessions SET universe_complete=?,minute_complete=0 WHERE day=?",
                         (assert_universe, day))
        if mbars is not None:
            rows = [_validated_minute(day, [record[key] for key in MINUTE_COLUMNS])
                    for record in mbars]
            if len({row[:3] for row in rows}) != len(rows):
                raise ValueError("导入分钟线存在重复时间")
            conn.execute("DELETE FROM minute WHERE day=?", (day,))
            conn.executemany("INSERT INTO minute VALUES (?,?,?,?,?,?,?,?,?)", rows)
            conn.execute("DELETE FROM minute_source WHERE day=?", (day,))
            conn.execute("DELETE FROM cutoff_totals WHERE day=?", (day,))
            if assert_minute:
                missing = conn.execute("""
                    SELECT code FROM universe u WHERE day=? AND eligible=1
                    AND (NOT EXISTS (SELECT 1 FROM minute m WHERE m.day=u.day AND m.code=u.code
                                    AND m.time='14:50')
                         OR NOT EXISTS (SELECT 1 FROM minute m WHERE m.day=u.day AND m.code=u.code
                                        AND m.time='14:30')
                         OR NOT EXISTS (SELECT 1 FROM minute m WHERE m.day=u.day AND m.code=u.code
                                        AND m.time='15:00')
                         OR EXISTS (SELECT 1 FROM minute m WHERE m.day=u.day AND m.code=u.code
                                    AND m.amount IS NULL)
                         OR (SELECT COUNT(*) FROM minute m WHERE m.day=u.day AND m.code=u.code
                             AND m.time>'09:30') != 240)
                    LIMIT 1
                """, (day,)).fetchone()
                if not rows or missing or not conn.execute(
                        "SELECT universe_complete FROM sessions WHERE day=?", (day,)).fetchone()[0]:
                    raise ValueError("完整分钟线需要完整股票池和全部标的 14:50 成交额覆盖")
                conn.execute("""
                    INSERT INTO cutoff_totals
                    SELECT day,code,SUM(volume),CASE WHEN COUNT(amount)=COUNT(*) THEN SUM(amount) END
                    FROM minute WHERE day=? AND time<='14:50' GROUP BY day,code
                """, (day,))
            conn.execute("UPDATE sessions SET minute_complete=? WHERE day=?", (assert_minute, day))
    return {"day": day, "universe_rows": len(ubars or []), "minute_rows": len(mbars or [])}


def import_feed(conn, day, asof=None):
    """Read optional atomically published PIT snapshots from the configured feed directory."""
    directory = os.getenv("AI_INVEST_OVERNIGHT_FEED")
    if not directory:
        return None
    suffix = "." + asof.replace(":", "") if asof else ""
    path = Path(directory) / f"{day}{suffix}.json"
    if not path.is_file():
        return None
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("day") != day:
        raise ValueError("行情文件名与内容日期不一致")
    if asof:
        document["minute_complete"] = False
        if "minute" in document:
            document["minute"] = [row for row in document["minute"] if row["time"] <= asof]
    return import_session(conn, document)
