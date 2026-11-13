#!/usr/bin/env python3
"""主升浪形态有效性验证 —— 阶段1(底部) + 阶段3(启动) 的可回测版本。

验证目标（三组对照，详见技术方案）：
  A 组 = 曾处于阶段1(底部) ∧ 阶段3(启动)  实验组：等到放量突破确认才买
  B 组 = 曾处于阶段1(底部) ∧ ¬阶段3       关键对照：只凭底部信号就买
  C 组 = 同日全市场等权平均              基准对照（零假设）

  注意：阶段1 不是"当日状态"而是"前置窗口状态"（BOTTOM_WIN=60）。
  阶段1 的四条件与阶段3 反相关（突破新高必然撑大箱体、放量必然推高波动率），
  同日判定会使 A 组恒为 0 —— 2026-09-13 实测 60 只 2010-2026 全历史，
  完整阶段1 命中 1690 天、阶段3 命中 2575 天，交集 0 天；逐个剥离任一条件
  后交集仍仅 0~7 天。故按"底部事件配对"重定义，见 _events。
  A/B 两组源头相同（同一次底部信号），样本互斥，唯一差别是"有没有等到突破确认"。

子命令：
  fetch        拉全主板日线（不复权 + 后复权）落本地 sqlite
  fetch-index  抓基准指数（沪深300 / 中证全指）
  status       查看落盘进度
  sample       抽查个股原始数据，人工核对信号定义
  backtest     跑 A/B/C 三组对照回测

数据源：同花顺 d.10jqka.com.cn/v6/line/hs_{code}/{seg}/{year}.js（按年分片）。
  2026-09-13 实测：东财对本机 IP 全节点封禁（rc=000 ×9 节点）、新浪封 IP
  （rc=456 "你的 IP 存在异常访问"）、腾讯 fqkline 返回空，同花顺是唯一可用源。
  同花顺按段位直出复权序列，无需自建因子：

    seg=00  不复权  600519@2016-01-04 close=210.02  与真实价一致
    seg=01  前复权  同上 = -87.81                     高分红股回溯为负，不可用
    seg=02  后复权  同上 = 1309.56                    单调为正，可用

  注意：仓库 tools/etf_market_data.py 的 _ths_url 写死 seg=01。ETF 几乎不分红，
  前复权不会为负；个股则会，故其 validate_market_data 会以"单日收益>20%"拒收
  同花顺个股数据（如 600519 报 2017-01-04 +40.44%）。那不是数据错误，是段位选择
  问题——本次改用 00/02 直取 raw 与 hfq。字段顺序为 OHLC（非腾讯的 open,close,
  high,low），volume 单位=股，已归一化为手。

复权约定：信号在 hfq（后复权）序列上算；价格过滤用 raw；收益在 hfq 上算
  （hfq 含分红，是总回报口径）。见技术方案第四节第1条。

日期一律存 ISO "YYYY-MM-DD"，与库内既有行一致。
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

# akshare 内部 session 会走 macOS 系统代理并失败；个股/列表接口在 no_proxy 下直连正常。
# 必须在 import akshare 之前设置。
os.environ.setdefault("no_proxy", "*")
os.environ.setdefault("NO_PROXY", "*")

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "data", "ashare_daily.sqlite")

# 主板号段：沪(600/601/603/605) + 深(000/001/002/003)
# 002 为原中小板，2021 年 4 月并入深市主板
MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")

START_DATE = "20140101"
ADJUSTS = ("", "hfq")          # "" = 不复权(raw)，成交价用；"hfq" = 后复权，信号用

_COLS = ["日期", "股票代码", "开盘", "收盘", "最高", "最低",
         "成交量", "成交额", "振幅", "涨跌幅", "涨跌额", "换手率"]


# ---------------------------------------------------------------- 数据库

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily (
    code     TEXT NOT NULL,
    date     TEXT NOT NULL,
    adjust   TEXT NOT NULL,
    open     REAL, high REAL, low REAL, close REAL,
    volume   REAL,          -- 手
    amount   REAL,          -- 元
    turnover REAL,          -- 换手率 %
    pct_chg  REAL,          -- 涨跌幅 %
    PRIMARY KEY (code, date, adjust)
);
CREATE INDEX IF NOT EXISTS idx_daily_code ON daily(code, adjust);

CREATE TABLE IF NOT EXISTS stock_meta (
    code   TEXT PRIMARY KEY,
    name   TEXT,
    board  TEXT
);

CREATE TABLE IF NOT EXISTS fetch_log (
    code   TEXT NOT NULL,
    adjust TEXT NOT NULL,
    status TEXT,            -- ok / empty / error
    rows   INTEGER,
    err    TEXT,
    ts     TEXT,
    PRIMARY KEY (code, adjust)
);

-- 股东户数（主力建仓代理指标）。来源 ak.stock_zh_a_gdhs(symbol='YYYYMMDD') 按季度取全市场。
-- ann_date 是回测的生命线：统计截止日 ≠ 可用日，见 compute_s2 的说明。
CREATE TABLE IF NOT EXISTS holders (
    code     TEXT NOT NULL,
    cutoff   TEXT NOT NULL,   -- 股东户数统计截止日（季度末）
    ann_date TEXT,            -- 公告日期 —— 点对点可用的起点
    n_now    REAL,            -- 股东户数-本次
    n_prev   REAL,            -- 股东户数-上次
    chg_pct  REAL,            -- 增减比例 %，负 = 户数减少 = 筹码集中
    avg_mv   REAL,            -- 户均持股市值 (元)
    avg_qty  REAL,            -- 户均持股数量
    total_mv REAL,            -- 总市值
    PRIMARY KEY (code, cutoff)
);
CREATE INDEX IF NOT EXISTS idx_holders_code ON holders(code, cutoff);
"""


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def connect_ro() -> sqlite3.Connection:
    """只读连接：不建表、不切 WAL，避免与后台 fetch 抢写锁。"""
    if not os.path.exists(DB_PATH):
        raise SystemExit(f"数据库不存在: {DB_PATH}（先跑 fetch）")
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


# ---------------------------------------------------------------- 股票池

def main_board_codes() -> list[tuple[str, str, str]]:
    """返回 [(code, name, board), ...]，仅主板。"""
    import akshare as ak

    df = ak.stock_info_a_code_name()
    df["code"] = df["code"].astype(str).str.zfill(6)
    df = df[df["code"].str.startswith(MAIN_BOARD_PREFIX)].copy()
    df["board"] = df["code"].str[:3].map(lambda p: "SH" if p.startswith("6") else "SZ")
    return list(df[["code", "name", "board"]].itertuples(index=False, name=None))


# ---------------------------------------------------------------- 抓取

THS_BASE = "http://d.10jqka.com.cn/v6/line/hs_{code}/{seg}/{year}.js"
THS_REFERER = "http://stockpage.10jqka.com.cn/"
# 段位：00=不复权  01=前复权（高分红股回溯为负，不可用）  02=后复权
THS_SEG = {"": "00", "hfq": "02"}
# 抓取年份：方案约定信号自 2014 起；P_PRICE_WIN=750 交易日≈3 年，向前多抓 4 年预热
FETCH_YEARS = tuple(range(2010, datetime.now().year + 1))
THS_VOLUME_LOT = 100.0      # THS volume 单位=股，归一化为手
THS_MIN_INTERVAL = 0.04     # 全局最小请求间隔（≈25 req/s）；10 线程实测 42 req/s 仍不限流

_THS_LOCK = threading.Lock()
_THS_NEXT = 0.0


def _ths_throttle() -> None:
    """全局节流：保证任意两次请求间隔 >= THS_MIN_INTERVAL，多线程共享。"""
    global _THS_NEXT
    with _THS_LOCK:
        now = time.monotonic()
        wait = _THS_NEXT - now
        _THS_NEXT = max(now, _THS_NEXT) + THS_MIN_INTERVAL
    if wait > 0:
        time.sleep(wait)


def _ths_get(code: str, seg: str, year: str, tries: int = 6) -> "str | None":
    """抓一个 (code, 段位, 年份) 文件。

    返回文本；**None 表示该文件不存在**（未上市 / 已退市 / 代码不存在）——
    与网络故障严格区分：HTTP 层错误抛异常并由调用方重试，不会误判为"无数据"。
    实测：未上市年份与不存在代码均为 rc=0 + 空 body；502/504 为 rc=0 + HTML 错误页。

    重试要够深：THS 后端在并发下会随机吐 502/504（轻负载实测 76ms/200，
    10 并发时约 19% 的请求命中网关错误），属瞬时抖动而非限流。退避上限 1.5s。
    """
    url = THS_BASE.format(code=code, seg=seg, year=year)
    last = ""
    for i in range(tries):
        _ths_throttle()
        r = subprocess.run(
            ["/usr/bin/curl", "-s", "--noproxy", "*", "-m", "25", "--compressed",
             "-H", "User-Agent: Mozilla/5.0", "-H", f"Referer: {THS_REFERER}", url],
            capture_output=True)
        if r.returncode == 0:
            txt = r.stdout.decode("utf-8", "ignore")
            if not txt.strip():
                return None                       # 该年份无数据文件
            if '"data"' in txt or "marketType" in txt:
                return txt
            last = txt[:80].replace("\n", " ")    # 504/502 HTML 错误页
        else:
            last = f"curl rc={r.returncode}"
        time.sleep(min(1.5, 0.35 * (i + 1)))
    raise ConnectionError(f"THS {code}/{seg}/{year}: {last}")


def _ths_rows(code: str, seg: str, year: str) -> list[tuple]:
    """解析一个年份文件 → [(YYYY-MM-DD, open, high, low, close, volume手, amount, turnover%)]。

    字段顺序 OHL**C**：date,open,high,low,close,volume,amount,turnover,...
    （与腾讯的 date,open,close,high,low 不同，不可混用）
    """
    txt = _ths_get(code, seg, year)
    if txt is None:
        return []
    m = (re.search(r'"data":"(.*?)",\s*"marketType"', txt, re.S)
         or re.search(r'"data":"(.*)"', txt, re.S))
    if not m:
        return []
    out = []
    for row in m.group(1).split(";"):
        f = row.split(",")
        if len(f) < 6:
            continue
        d = f[0].strip()
        if len(d) != 8 or not d.isdigit():
            continue
        try:
            o, h, l, c = float(f[1]), float(f[2]), float(f[3]), float(f[4])
            v = float(f[5]) / THS_VOLUME_LOT
            amt = _f(f[6]) if len(f) > 6 else None
            tov = _f(f[7]) if len(f) > 7 else None
        except ValueError:
            continue
        if min(o, h, l, c) <= 0 or v < 0:
            continue                              # 脏行直接丢，不污染序列
        out.append((f"{d[:4]}-{d[4:6]}-{d[6:8]}", o, h, l, c, v, amt, tov))
    return out


def _fetch_one(code: str, _adjust: str = "", retries: int = 2) -> tuple[str, list[tuple], str, str]:
    """抓单只全历史：一次拿 raw(seg=00) + hfq(seg=02)，按年分片合并。

    调用方按 code 维度调度，返回该股票的 raw + hfq 两个序列（volume 单位=手）。
    amount/turnover 仅挂在 raw 行上（hfq 行做复权后这两列无意义）。
    """
    last_err = ""
    for attempt in range(retries):
        try:
            series: dict[str, dict[str, tuple]] = {"": {}, "hfq": {}}
            for adj, seg in THS_SEG.items():
                for y in FETCH_YEARS:
                    for r in _ths_rows(code, seg, str(y)):
                        series[adj][r[0]] = r      # 同年跨文件重复则后写覆盖，日期为键天然去重

            if not series[""]:
                return code, [], "empty", ""
            if not series["hfq"]:
                return code, [], "error", "raw 有数据但 hfq 全空"

            rows = []
            for adj in ("", "hfq"):
                for d in sorted(series[adj]):
                    d_, o, h, l, c, v, amt, tov = series[adj][d]
                    rows.append((code, d_, adj, o, h, l, c, v,
                                 amt if adj == "" else None,
                                 tov if adj == "" else None,
                                 None))
            return code, rows, "ok", ""
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"[:200]
            time.sleep(1.5 * (attempt + 1))
    return code, [], "error", last_err


def _f(v):
    try:
        f = float(v)
        return None if f != f else f        # NaN -> None
    except (TypeError, ValueError):
        return None


def cmd_fetch(args) -> int:
    conn = connect()
    lock = threading.Lock()

    codes = main_board_codes()
    if args.limit:
        codes = codes[:args.limit]

    conn.executemany("INSERT OR REPLACE INTO stock_meta(code,name,board) VALUES (?,?,?)", codes)
    conn.commit()
    print(f"主板股票池: {len(codes)} 只", flush=True)

    # 断点续跑：fetch_log 以 adjust='both' 记录单只完成状态
    done = set()
    if not args.force:
        done = {c for (c,) in conn.execute(
            "SELECT code FROM fetch_log WHERE adjust='both' AND status IN ('ok','empty')")}
    tasks = [c for c, _n, _b in codes if c not in done]
    print(f"已完成 {len(done)} 只，本次待抓 {len(tasks)} 只", flush=True)
    if not tasks:
        print("无待抓任务。")
        _print_status(conn)
        return 0

    t0 = time.time()
    n_ok = n_empty = n_err = 0
    finished = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(_fetch_one, c): c for c in tasks}
        for fut in as_completed(futs):
            code = futs[fut]
            try:
                _c, rows, status, err = fut.result()
            except Exception as e:  # noqa: BLE001
                rows, status, err = [], "error", f"{type(e).__name__}: {e}"[:200]

            with lock:
                if rows:
                    # 先清该股旧行：抓取源更换（新浪→同花顺）后，旧行日期集合可能与新行
                    # 不完全重合，留着会让 raw/hfq 行数不等而被回测静默跳过。
                    conn.execute("DELETE FROM daily WHERE code=?", (code,))
                    conn.executemany(
                        "INSERT OR REPLACE INTO daily"
                        "(code,date,adjust,open,high,low,close,volume,amount,turnover,pct_chg)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
                conn.execute(
                    "INSERT OR REPLACE INTO fetch_log(code,adjust,status,rows,err,ts)"
                    " VALUES (?,?,?,?,?,?)",
                    (code, "both", status, len(rows), err, datetime.now().isoformat(timespec="seconds")))
                finished += 1
                if finished % 100 == 0:
                    conn.commit()
                if status == "ok":
                    n_ok += 1
                elif status == "empty":
                    n_empty += 1
                else:
                    n_err += 1

            if finished % 200 == 0 or finished == len(tasks):
                el = time.time() - t0
                rate = finished / el if el else 0
                eta = (len(tasks) - finished) / rate if rate else 0
                print(f"  [{finished}/{len(tasks)}] ok={n_ok} empty={n_empty} err={n_err} "
                      f"| {rate:.2f}/s | ETA {eta/60:.1f}min", flush=True)

    conn.commit()
    print(f"\n抓取完成: ok={n_ok} empty={n_empty} err={n_err} 用时 {(time.time()-t0)/60:.1f}min", flush=True)
    if n_err:
        print("失败明细（前10条）:")
        for c, e in conn.execute(
                "SELECT code, err FROM fetch_log WHERE adjust='both' AND status='error' LIMIT 10"):
            print(f"  {c}: {e}")
    _print_status(conn)
    return 0


def _iso(v):
    """转 ISO 'YYYY-MM-DD'；无法识别返回 None（宁可丢记录，不可存错日期）。"""
    if v is None:
        return None
    s = str(v)[:10]
    return s if re.match(r"^\d{4}-\d{2}-\d{2}$", s) else None


def _quarter_ends(start: str = "2013-03-31", end: str | None = None) -> list:
    """生成 [start, end] 内所有季度末，格式 YYYYMMDD。"""
    s = start.replace("-", "")
    e = (end or datetime.now().strftime("%Y%m%d")).replace("-", "")
    out = []
    for y in range(int(s[:4]), int(e[:4]) + 1):
        for md in ("0331", "0630", "0930", "1231"):
            q = f"{y}{md}"
            if s <= q <= e:
                out.append(q)
    return out


def cmd_fetch_holders(args) -> int:
    """抓全市场股东户数（按季度）落 holders 表 —— 主力建仓代理指标的数据源。

    历史深度实测：2013Q1 起有数据，2012Q4 及更早返回空（TypeError/空表）。
    单季耗时 1.7–3.8 秒（早期约 2.1 千行，近期约 5.4 千行），2013Q1 至今约 54 季，
    全量抓取 3–5 分钟。

    ⚠️ 接口返回的是**最新修订值**，不是点对点快照。股东户数是事实性计数、回溯修
    正罕见，但这是已知缺陷；可用 stock_zh_a_gdhs_detail_em（单股完整历史）交叉验证。
    """
    import akshare as ak

    conn = connect()
    mb = {c for c, _n, _b in main_board_codes()}
    qs = _quarter_ends(args.start, getattr(args, "end", None))
    if args.limit:
        qs = qs[-args.limit:]
    if not qs:
        print("无季度可抓。")
        return 1
    print(f"主板股票池: {len(mb)} 只   季度数: {len(qs)}  ({qs[0]} ~ {qs[-1]})", flush=True)

    COL = {"code": "代码", "ann": "公告日期",
           "cutoff": "股东户数统计截止日-本次",
           "n_now": "股东户数-本次", "n_prev": "股东户数-上次",
           "chg": "股东户数-增减比例", "avg_mv": "户均持股市值",
           "avg_qty": "户均持股数量", "total_mv": "总市值"}

    t0 = time.time()
    n_ok = n_err = total = 0
    for i, q in enumerate(qs, 1):
        try:
            df = ak.stock_zh_a_gdhs(symbol=q)
        except Exception as e:  # noqa: BLE001
            n_err += 1
            print(f"  [{i}/{len(qs)}] {q}: 失败 {type(e).__name__}: {str(e)[:70]}", flush=True)
            continue

        miss = [v for v in COL.values() if v not in df.columns]
        if miss:
            n_err += 1
            print(f"  [{i}/{len(qs)}] {q}: 缺列 {miss}（接口字段变了？）", flush=True)
            continue

        recs = []
        for code, ann, cut, n0, n1, chg, amv, aq, tmv in zip(
                df[COL["code"]], df[COL["ann"]], df[COL["cutoff"]],
                df[COL["n_now"]], df[COL["n_prev"]], df[COL["chg"]],
                df[COL["avg_mv"]], df[COL["avg_qty"]], df[COL["total_mv"]]):
            c = str(code).zfill(6)
            if c not in mb:
                continue                       # 只留主板，剔掉创业/科创/北交
            ci = _iso(cut)
            if ci is None:
                continue
            recs.append((c, ci, _iso(ann), _f(n0), _f(n1), _f(chg),
                         _f(amv), _f(aq), _f(tmv)))

        if recs:
            conn.executemany(
                "INSERT OR REPLACE INTO holders"
                "(code,cutoff,ann_date,n_now,n_prev,chg_pct,avg_mv,avg_qty,total_mv)"
                " VALUES (?,?,?,?,?,?,?,?,?)", recs)
        conn.commit()
        n_ok += 1
        total += len(recs)
        print(f"  [{i}/{len(qs)}] {q}: {len(recs)} 行  累计 {total}", flush=True)

    print(f"\n抓取完成: 成功 {n_ok} / 失败 {n_err} 季，共 {total} 行，"
          f"用时 {(time.time()-t0)/60:.1f}min", flush=True)
    _print_holders_status(conn)
    return 0


def _hold_detail_one(code: str) -> tuple[str, list[tuple]]:
    """抓单只股票的完整股东户数历史（detail 接口）。"""
    import akshare as ak

    df = ak.stock_zh_a_gdhs_detail_em(symbol=code)
    cut_c, n0_c, n1_c = "股东户数统计截止日", "股东户数-本次", "股东户数-上次"
    chg_c, amv_c, aq_c, tmv_c = ("股东户数-增减比例", "户均持股市值",
                                 "户均持股数量", "总市值")
    ann_c = "股东户数公告日期"
    if cut_c not in df.columns:
        raise RuntimeError(f"列名变化: {list(df.columns)[:6]}")
    # 增减比例 detail 接口未直出，用本次/上次自算，与季度接口口径一致
    rows = []
    for i in range(len(df)):
        cut = _iso(df[cut_c].iloc[i])
        if cut is None:
            continue
        n0, n1 = _f(df[n0_c].iloc[i]), _f(df[n1_c].iloc[i])
        chg = _f(df[chg_c].iloc[i]) if chg_c in df.columns else None
        if chg is None and n0 and n1:
            chg = (n0 - n1) / n1 * 100.0
        rows.append((code, cut, _iso(df[ann_c].iloc[i]) if ann_c in df.columns else None,
                     n0, n1, chg,
                     _f(df[amv_c].iloc[i]) if amv_c in df.columns else None,
                     _f(df[aq_c].iloc[i]) if aq_c in df.columns else None,
                     _f(df[tmv_c].iloc[i]) if tmv_c in df.columns else None))
    return code, rows


def cmd_fetch_holders_detail(args) -> int:
    """用单股 detail 接口回填/补全股东户数。

    为什么需要它：全市场季度接口 ak.stock_zh_a_gdhs 有系统性缺口——实测主板
    3178 只里 **74 只(2.3%)完全无记录**，且集中在深市 000 段老股（含潍柴动力、
    中联重科这类大票）。2.3% 的缺口集中在特定代码段，可能引入偏差，故用逐股
    接口补齐。detail 接口同时给出更早的历史（000001 有 68 期 vs 季度接口 54 期）。

    断点续跑：以 fetch_log 中 adjust='holders' 记录完成状态。
    """
    conn = connect()
    codes = sorted(r[0] for r in conn.execute(
        "SELECT DISTINCT code FROM daily WHERE adjust='hfq'"))
    if args.limit:
        codes = codes[:args.limit]

    if args.only_missing:
        have = {r[0] for r in conn.execute("SELECT DISTINCT code FROM holders")}
        codes = [c for c in codes if c not in have]
        print(f"只补完全无记录的: {len(codes)} 只", flush=True)

    done = set()
    if not args.force:
        done = {c for (c,) in conn.execute(
            "SELECT code FROM fetch_log WHERE adjust='holders' AND status='ok'")}
    tasks = [c for c in codes if c not in done]
    print(f"股票池 {len(codes)} 只，已完成 {len(done)} 只，本次待抓 {len(tasks)} 只", flush=True)
    if not tasks:
        _print_holders_status(conn)
        return 0

    lock = threading.Lock()
    t0 = time.time()
    n_ok = n_err = n_rows = finished = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(_hold_detail_one, c): c for c in tasks}
        for fut in as_completed(futs):
            code = futs[fut]
            try:
                _c, rows = fut.result()
                status, err = ("ok" if rows else "empty"), ""
            except Exception as e:  # noqa: BLE001
                rows, status, err = [], "error", f"{type(e).__name__}: {e}"[:200]
            with lock:
                if rows:
                    conn.executemany(
                        "INSERT OR REPLACE INTO holders"
                        "(code,cutoff,ann_date,n_now,n_prev,chg_pct,avg_mv,avg_qty,total_mv)"
                        " VALUES (?,?,?,?,?,?,?,?,?)", rows)
                conn.execute(
                    "INSERT OR REPLACE INTO fetch_log(code,adjust,status,rows,err,ts)"
                    " VALUES (?,?,?,?,?,?)",
                    (code, "holders", status, len(rows), err,
                     datetime.now().isoformat(timespec="seconds")))
                finished += 1
                n_rows += len(rows)
                if status == "ok":
                    n_ok += 1
                elif status == "error":
                    n_err += 1
                if finished % 100 == 0:
                    conn.commit()
            if finished % 200 == 0 or finished == len(tasks):
                el = time.time() - t0
                rate = finished / el if el else 0.0
                eta = (len(tasks) - finished) / rate / 60 if rate > 0 else 0.0
                print(f"  [{finished}/{len(tasks)}] ok={n_ok} err={n_err} "
                      f"rows={n_rows} | {rate:.1f}/s | ETA {eta:.1f}min", flush=True)

    conn.commit()
    print(f"\n回填完成: ok={n_ok} err={n_err} 共 {n_rows} 行，"
          f"用时 {(time.time()-t0)/60:.1f}min", flush=True)
    if n_err:
        for c, e in conn.execute(
                "SELECT code, err FROM fetch_log WHERE adjust='holders' AND status='error' LIMIT 5"):
            print(f"  {c}: {e}")
    _print_holders_status(conn)
    return 0


def _print_holders_status(conn: sqlite3.Connection) -> None:
    n, nc = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM holders").fetchone()
    if not n:
        print("holders 表为空。")
        return
    lo, hi = conn.execute("SELECT MIN(cutoff), MAX(cutoff) FROM holders").fetchone()
    nann, = conn.execute(
        "SELECT COUNT(*) FROM holders WHERE ann_date IS NULL").fetchone()
    print(f"holders: {n} 行 / {nc} 只 / 截止日 {lo} ~ {hi}")
    if nann:
        print(f"  ⚠️ 其中 {nann} 行无公告日（回测中会被丢弃，不参与信号）")


def _print_status(conn: sqlite3.Connection) -> None:
    total, = conn.execute("SELECT COUNT(*) FROM daily").fetchone()
    ncode, = conn.execute("SELECT COUNT(DISTINCT code) FROM daily").fetchone()
    dmin, dmax = conn.execute("SELECT MIN(date), MAX(date) FROM daily").fetchone() or (None, None)
    print(f"\n本地数据: {total:,} 行 / {ncode} 只 / {dmin} ~ {dmax}")
    for adj, n in conn.execute("SELECT adjust, COUNT(DISTINCT code) FROM daily GROUP BY adjust"):
        print(f"  {adj or 'raw':>3}: {n} 只")
    err, = conn.execute("SELECT COUNT(*) FROM fetch_log WHERE status='error'").fetchone()
    if err:
        print(f"  ⚠️  失败 {err} 条，可重跑 fetch 自动续抓")


def cmd_status(args) -> int:
    _print_status(connect_ro())
    return 0


def cmd_sample(args) -> int:
    """抽查：打印指定股票的原始数据片段，用于人工核对信号定义。"""
    conn = connect_ro()
    for code in args.codes:
        print("=" * 70)
        print(f"{code}")
        for adj in ADJUSTS:
            rows = conn.execute(
                "SELECT date, close, volume, turnover FROM daily "
                "WHERE code=? AND adjust=? ORDER BY date LIMIT 3", (code, adj)).fetchall()
            tail = conn.execute(
                "SELECT date, close, volume, turnover FROM daily "
                "WHERE code=? AND adjust=? ORDER BY date DESC LIMIT 3", (code, adj)).fetchall()
            n, = conn.execute("SELECT COUNT(*) FROM daily WHERE code=? AND adjust=?",
                              (code, adj)).fetchone()
            print(f"  [{adj or 'raw'}] {n} 行")
            for r in rows + tail:
                print(f"     {r[0]}  close={r[1]:<10} vol={r[2]:<14} turn={r[3]}")
    return 0


# ---------------------------------------------------------------- 信号

# 阶段1 参数（固定，不做网格搜索——避免过拟合，见技术方案第四节第5条）
P_PRICE_WIN = 750      # 价格分位窗口（约3年）
P_PRICE_Q = 0.30       # 价格处于窗口内 30% 分位以下
P_BOX_WIN = 120        # 横盘箱体窗口
P_BOX_MAX = 1.25       # 箱体高/低 < 1.25 视为收敛
P_VOLPCT_WIN = 250     # 波动率分位窗口
P_VOLPCT_Q = 0.30      # 20日波动率处于近250日的 30% 分位以下
P_DRY_RATIO = 0.60     # 近20日均量 < 近250日均量 × 0.6 视为地量

# 阶段3 参数
L_BRK_WIN = 120        # 突破窗口：close > 近120日最高收盘(不含当日)
L_VOL_MULT = 1.80      # 放量倍数
L_VOL_WIN = 20         # 放量基准均量窗口

# 阶段1 前置窗口：突破日之前须出现过底部状态。见 _events 的说明——
# 阶段1 与阶段3 同日判定会使 A 组恒为 0（实测证伪），故阶段1 改为前置条件。
BOTTOM_WIN = 60

HOLDS = (20, 60, 120)  # 持有期（交易日）
COST_ROUND_TRIP = 0.0023   # 双边成本: 佣金0.03%×2 + 印花税0.05%(卖) + 滑点0.1%×2 ≈ 0.23%


def compute_signals(df):
    """在 hfq 序列上计算阶段1/阶段3信号。返回 (s1, s3, low_pos) 布尔 ndarray。

    只用 T 日及之前的数据；所有 rolling 均为右侧对齐，不引入未来信息。

    low_pos = 价格分位 <= P_PRICE_Q，即阶段1 四条件中的第一条。单独返回它是为了
    构造 D2 对照组（低位突破但无完整底部信号），把"低位"这个更宽泛的因素从
    "箱体收敛+波动收缩+地量"三条中剥离出来。
    """
    c, h, l, v = df["close"], df["high"], df["low"], df["volume"]

    # --- 阶段1: 底部 ---
    price_rank = c.rolling(P_PRICE_WIN, min_periods=P_PRICE_WIN).rank(pct=True)
    box = (h.rolling(P_BOX_WIN, min_periods=P_BOX_WIN).max()
           / l.rolling(P_BOX_WIN, min_periods=P_BOX_WIN).min())
    ret = c.pct_change()
    vol20 = ret.rolling(20, min_periods=20).std()
    vol_rank = vol20.rolling(P_VOLPCT_WIN, min_periods=P_VOLPCT_WIN).rank(pct=True)
    v20 = v.rolling(20, min_periods=20).mean()
    v250 = v.rolling(250, min_periods=250).mean()

    low_pos = price_rank <= P_PRICE_Q
    s1 = (low_pos
          & (box < P_BOX_MAX)
          & (vol_rank <= P_VOLPCT_Q)
          & (v20 < P_DRY_RATIO * v250))

    # --- 阶段3: 启动 ---
    ma5 = c.rolling(5).mean()
    ma10 = c.rolling(10).mean()
    ma20 = c.rolling(20).mean()
    ma60 = c.rolling(60).mean()
    hh = c.rolling(L_BRK_WIN, min_periods=L_BRK_WIN).max().shift(1)   # 不含当日
    vbase = v.rolling(L_VOL_WIN, min_periods=L_VOL_WIN).mean().shift(1)

    breakout = (c > hh) & (v > L_VOL_MULT * vbase)
    ma_bull = (ma20 > ma60) & (ma5 > ma10) & (ma10 > ma20)
    s3 = breakout & ma_bull & (c > ma60)

    return (s1.fillna(False).to_numpy(), s3.fillna(False).to_numpy(),
            low_pos.fillna(False).to_numpy())


# ---------------------------------------------------------- S2 主力建仓代理（股东户数）
# 用户原始需求里的「主力建仓完成」在纯量价上无法表达——前一轮已证伪：那份「底部建仓」
# 清单只用了箱体收敛/波动收缩/地量三条，一个字的建仓数据都没用，标签是误名。
# 这里用 A 股最常用的筹码集中度指标做代理：股东户数下降 = 散户在减少、筹码在向
# 少数账户集中。「建仓完成」的语义 = 已经集中了一段时间（连续 N 期）且股价还没被拉起来。
G_HOLD_QUARTERS = 2       # 连续 N 个已公告季度股东户数下降
G_MAX_GAP_DAYS = 200      # 相邻两次披露的截止日间隔上限（挡掉半年报口径）
G_REQUIRE_AVG_MV = True   # 要求户均持股市值同时上升
G_PRICE_WIN = 120         # 「同期股价未涨」的回看窗口（交易日）
G_PRICE_MAX = 0.20        # 同期涨幅上限


def compute_s2(dates, closes, hrows):
    """主力建仓代理信号。返回 (s2, hold_only) 两个等长布尔 ndarray。

    dates  : 该股 hfq 交易日 ISO 字符串数组（升序）
    closes : 对应的复权收盘价（用于「同期股价未涨」）
    hrows  : [(cutoff, ann_date, chg_pct, avg_mv), ...] 该股全部股东户数记录

    ---- 为什么必须用公告日期而不是统计截止日 ----
    实测 2014Q1（统计截止 2014-03-31）的公告日是 2014-06-24 —— 滞后近 3 个月。
    按截止日回测，等于 4 月就用了 6 月才公开的数据，是**未来函数**，整个回测作废。
    故一律以 ann_date 为可用起点；ann_date 缺失的记录**直接丢弃**——
    宁可少数据，不可用假数据。

    ---- hold_only vs s2 ----
    hold_only = 只看股东户数（连续下降 + 户均上升），不含价格条件。
    s2        = hold_only ∧ 同期股价未涨。
    拆开返回是为了在报告里能看「价格条件过滤掉了多少」。

    为什么必须有「同期股价未涨」：筹码集中 + 股价不涨 = 还在建仓；
    筹码集中 + 股价大涨 = 已经拉完了，此时买入是追高。缺这条会选出追高标的。
    """
    import numpy as np

    n = len(dates)
    hold_only = np.zeros(n, dtype=bool)
    s2 = np.zeros(n, dtype=bool)

    # 只保留有公告日的记录，按公告日升序。ann_date 缺失 = 无法点对点，丢弃。
    recs = []
    for cutoff, ann, chg, avg_mv in hrows:
        if not ann or chg is None:
            continue
        recs.append((str(ann)[:10], str(cutoff)[:10], float(chg), avg_mv))
    if len(recs) < G_HOLD_QUARTERS:
        return s2, hold_only
    recs.sort(key=lambda r: r[0])

    def _d(s):
        return datetime.strptime(s, "%Y-%m-%d")

    # 先对「每个公告期」判断其窗口是否合格（O(n_recs)），交易日再查表——避免逐日重算。
    qual = []
    for k in range(len(recs)):
        if k < G_HOLD_QUARTERS - 1:
            qual.append(False)
            continue
        win = recs[k - G_HOLD_QUARTERS + 1: k + 1]
        if any(r[2] >= 0 for r in win):          # 有任一期没下降
            qual.append(False)
            continue
        # 相邻披露的截止日间隔不能过大，否则「连续 2 期」实为半年/一年口径
        cds = [_d(r[1]) for r in win]
        if any((cds[j + 1] - cds[j]).days > G_MAX_GAP_DAYS
               for j in range(len(cds) - 1)):
            qual.append(False)
            continue
        if G_REQUIRE_AVG_MV:
            mvs = [r[3] for r in win]
            if any(m is None for m in mvs) or not (mvs[-1] > mvs[0]):
                qual.append(False)
                continue
        qual.append(True)

    anns = np.array([r[0] for r in recs])
    kidx = np.searchsorted(anns, np.asarray(dates), side="right") - 1
    qarr = np.array(qual, dtype=bool)
    good = kidx >= 0
    hold_only[good] = qarr[kidx[good]]

    # 同期股价未涨。窗口不足（上市初期）→ 不算，与「不满足条件」区分开。
    j = np.arange(n) - G_PRICE_WIN
    ok = j >= 0
    p0 = np.full(n, np.nan)
    p0[ok] = closes[j[ok]]
    with np.errstate(divide="ignore", invalid="ignore"):
        r = closes / p0 - 1.0
    s2 = hold_only & ok & np.isfinite(r) & (r < G_PRICE_MAX)

    return s2, hold_only


def _events(s1, s3, low_pos, win: int = BOTTOM_WIN, s2=None):
    """构造 A / B / D2 / D / E 五组样本，返回五个「买入信号日索引」列表。

    阶段1 的四条件与阶段3 在构造上反相关（突破新高必然撑大箱体、放量必然推高
    波动率），同日判定会得到 A 组恒为 0——2026-09-13 实测 60 只样本、2010-2026
    全历史，完整阶段1 命中 1690 天，与阶段3 交集 0 天。故把阶段1 从"当日状态"
    改为"前置窗口状态"：

      每个底部事件 episode = S1 由 False→True 的首日
        A: episode 起点之后 win 个交易日内出现首个阶段3 触发日
           → 信号日 = 该突破日
           （等价于 ∃t∈[T-win, T-1] S1(t) ∧ S3(T) ∧ ¬S3(T-1)）
        B: episode 起点之后 win 日内没有阶段3
           → 信号日 = episode 起点（"只凭底部信号就买，不等待突破确认"）

    A/B 两组源头相同（同一次底部信号），样本互斥，唯一差别是"有没有等到突破确认"。
    但 A 与 B 的**买入时点不同**（A 在突破后、B 在下跌中），所以 A 跑赢 B 有多少来自
    "突破有预测力"、有多少来自"躲开了下跌"，A vs B 一个检验答不了。需要两个额外的
    对照组，把"突破"这个更宽泛的因素本身扣掉：

        D2: 阶段3 触发日，且前 win 日内无任何 S1，且当日仍处低位(low_pos)
            → "低位放量突破，但没有底部信号"。与 A 同一天买入、同样是低位突破，
              差别只在 A 额外满足 箱体收敛 + 波动收缩 + 地量 三条。故
              A vs D2 = 那三条条件的增量价值
        D : 阶段3 触发日，且前 win 日内无任何 S1（不限低位）
            → "任意放量突破"。D2 vs D = "低位"这个更宽泛因素的贡献

    注意 D2 ⊂ D、A ⊂ D2（S1 ⇒ low_pos），三组是嵌套关系而非互斥分组，这是刻意的：
    嵌套才能逐层剥离。A 与 D2 在同一天买入（都是 S3 触发日），差异干净地落在
    "A 比 D2 多满足的三条底部条件"上。

    A 组按信号日去重：相邻的两个底部 episode 可能指向同一个突破日，不去重会
    对同一天重复计数、虚增样本量。

    E 组（s2 传入时才有）: S2 即"筹码集中"由 False→True 的首日，不限底部/突破。
        → 回答"股东户数这个条件**单独**有没有超额"。与 A/B/D/D2 用同一套基准、
          同一套成本与聚类口径，故可直接横向对比。
        S2 与 A 的**交叉**不在 _events 里做——那样要枚举 5×2 个分组。改为给每个
        事件打一个 s2 布尔列，报告里按子集切，见 _report 的 S2 增量段。
    """
    import bisect

    n = len(s1)
    # 预热期：阶段1 里最长的滚动链是「750 日价格分位」再叠「250 日波动率分位」，
    # 在其之前 s1 恒为 False（min_periods 未满足 → NaN → False），**不是因为不在底部，
    # 而是因为没有数据**。不挡住这一段，这些「s1=False 的突破日」会被误判成
    # 「无底部信号的突破」全部灌进 D 组——实测会凭空多出上万条 2006-2012 的 D 事件。
    warm = P_PRICE_WIN + P_VOLPCT_WIN

    # 阶段3 触发日：S3 由 False→True 的首日
    s3_starts = [j for j in range(max(1, warm), n) if s3[j] and not s3[j - 1]]

    # last_s1[t] = 不超过 t 的最后一个 S1 命中日；-1 表示从来没有
    last_s1 = [-1] * n
    cur = -1
    for t in range(n):
        if s1[t]:
            cur = t
        last_s1[t] = cur

    a, b, d, d2 = [], [], [], []
    for i in range(max(1, warm), n):
        if not (s1[i] and not s1[i - 1]):
            continue
        # 该 episode 起点之后 win 日内的首个阶段3 触发日
        k = bisect.bisect_left(s3_starts, i)
        t = s3_starts[k] if k < len(s3_starts) and s3_starts[k] < i + win else None
        # 返回 (底部 episode 起点, 信号日)。带上起点是为了让 A/B 能用**同一个**
        # 价格过滤时点（都按底部信号当日的价格筛），否则 A 筛在突破日、B 筛在底部日，
        # 一只底部 45 元、突破后 55 元的票会进 B 而不进 A，两组人群不可比。
        (a if t is not None else b).append((i, t if t is not None else i))

    def _dedup(pairs):
        seen, out = set(), []
        for o, s in sorted(pairs, key=lambda x: (x[1], x[0])):
            if s in seen:                 # 同一信号日只保留一个 episode
                continue
            seen.add(s)
            out.append((o, s))
        return out

    for t in s3_starts:
        # t 之前 win 日内（含 t-1）是否存在 S1 —— 用前缀最近命中日 O(1) 判定
        if last_s1[t - 1] >= t - win:
            continue                      # 有底部信号 → 属 A 组，不是对照
        d.append((-1, t))
        if low_pos[t]:
            d2.append((-1, t))

    # E 组：S2 由 False→True 的首日。
    #
    # 这里刻意沿用 S1 的 warm=1000，虽然 S2 自己只需要 G_PRICE_WIN=120 天。
    # 理由不是「S2 需要预热」，而是**样本期对齐**：warm=1000 是 A/B/D2/D 四组
    # 事实上的起点（2014-02-27），E 若用自己的 120 天预热会从 2013-10 左右开始，
    # 那样 E 与 A/B/D/D2 就不在同一时间窗上，横向对比「S2 有没有超额」会混入
    # 时期差异。宁可与对照组同时段、少 4 个月样本。
    # （2026-09-13 曾误以为是这里导致了 backtest E 60 日 +0.55% 与 screen
    #   筹码集中 60 日 +0.28% 的差异；实际原因是 screen 缺 2014 围栏，
    #   见 _screen_excess。此处未改动。）
    e = []
    if s2 is not None:
        for i in range(max(1, warm), n):
            if s2[i] and not s2[i - 1]:
                e.append((-1, i))

    return _dedup(a), _dedup(b), _dedup(d2), _dedup(d), _dedup(e)


def _drop_st(conn, codes: list) -> list:
    """剔除名称含 ST 的股票（风险警示股）。

    ⚠️ 这是一个**近似**，不是点对点的历史 ST 状态：`stock_meta` 只有**当前**名称，
    没有历史名称变更记录。所以一只 2022 年才被 ST 的股票，会被从它**全部历史**
    （含 2014 年）里剔掉。而股票被 ST 之前必然先下跌，等于把一批坏结果从历史里
    删掉了 —— **方向上是抬高历史收益**，对策略有利。要真做对，需要逐日的历史
    名称/ST 状态表（当前数据源没有）。

    剔除 ST 的实际理由与偏差无关：ST 股日涨跌幅限 5%、多数券商限制买入、
    且有退市风险，本身不是同一类可交易标的。
    """
    st = {r[0] for r in conn.execute(
        "SELECT code FROM stock_meta WHERE name LIKE '%ST%'")}
    kept = [c for c in codes if c not in st]
    n = len(codes) - len(kept)
    if n:
        print(f"已剔除 ST/*ST: {n} 只（剩余 {len(kept)} 只）"
              f"  ⚠️ 按当前名称剔除，非历史点对点 ST 状态，会略微抬高历史收益")
    return kept


# ---------------------------------------------------------------- 回测

def cmd_backtest(args) -> int:
    import numpy as np
    import pandas as pd

    conn = connect_ro()
    codes = [r[0] for r in conn.execute(
        "SELECT DISTINCT code FROM daily WHERE adjust='hfq' ORDER BY code")]
    if args.limit:
        codes = codes[:args.limit]
    if args.exclude_st:
        codes = _drop_st(conn, codes)
    print(f"回测股票数: {len(codes)}")

    bench = load_benchmark(conn)
    if bench is None:
        print("⚠️  无基准数据，超额收益将无法计算。先跑 fetch-index。")
    bench_close = bench["close"].to_numpy() if bench is not None else None
    bench_dates = list(bench["date"]) if bench is not None else []

    # C 组基准：全市场等权的前向收益表，按信号日索引
    import numpy as np
    all_dates = np.array([r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM daily WHERE adjust='hfq' ORDER BY date")])
    nd = len(all_dates)
    mkt_sum = {h: np.zeros(nd) for h in HOLDS}
    mkt_cnt = {h: np.zeros(nd) for h in HOLDS}
    # 同类股基准的原始池子：逐股 append，循环结束后拼成大数组再按日切档
    pool_pos, pool_size = [], []
    pool_ret = {h: [] for h in HOLDS}

    recs = []
    skipped = {"short": 0, "nohist": 0}
    n_s2 = n_nohold = 0     # 有/无股东户数记录的股票数（诊断数据可用性）

    for ci, code in enumerate(codes):
        raw = pd.read_sql_query(
            "SELECT date, open, high, low, close, volume, amount, turnover, pct_chg "
            "FROM daily WHERE code=? AND adjust='' ORDER BY date", conn, params=(code,))
        hfq = pd.read_sql_query(
            "SELECT date, open, high, low, close, volume FROM daily "
            "WHERE code=? AND adjust='hfq' ORDER BY date", conn, params=(code,))
        if len(raw) != len(hfq):
            skipped["nohist"] += 1
            continue

        _hopen = hfq["open"].to_numpy()
        _pos = np.searchsorted(all_dates, hfq["date"].to_numpy())
        _n = len(hfq)

        # 两条基准同时累加，都按「信号日 i 买入次日开盘、持有 h 日」口径：
        #   mkt_*  = 全市场等权（旧口径，保留供对照）
        #   mkt2_* = 同价位、同流通市值档的同类股等权（新口径）
        _rclose = raw["close"].to_numpy()
        _amt = raw["amount"].to_numpy(dtype=float)
        _tov = raw["turnover"].to_numpy(dtype=float)
        # 流通市值代理：换手率 = 成交量/流通股本，故 流通股本 = 成交量/(换手率/100)，
        # 流通市值 = 收盘价 × 流通股本 ≈ 成交额 × 100 / 换手率。
        # 同花顺的 amount 单位为元、turnover 为百分数，已用 000001 核对量级。
        with np.errstate(divide="ignore", invalid="ignore"):
            _size = np.where(_tov > 0, _amt * 100.0 / _tov, np.nan)
        # 同类股基准的候选池：当日 raw 价与 A/B 同一区间（< max_price），且市值可算
        _inpool = ((_rclose > args.min_price) & (_rclose < args.max_price)
                   & np.isfinite(_size) & (_size > 0))

        # 三个持有期必须共用同一个信号日索引区间 _mm，否则 pool_* 三个数组
        # 长度不同、无法对齐（早期写法让 pool_pos 在持有期循环里被 append 三遍，
        # 直接导致 concatenate 后下标越界）。取 max(HOLDS) 为公共前缀。
        _mm = _n - max(HOLDS) - 1
        if _mm > 0:
            _keep = _inpool[:_mm]
            pool_pos.append(_pos[:_mm][_keep])
            pool_size.append(_size[:_mm][_keep])
            for _h in HOLDS:
                _r = _hopen[1 + _h: 1 + _h + _mm] / _hopen[1: 1 + _mm] - 1.0
                mkt_sum[_h] += np.bincount(_pos[:_mm], weights=_r, minlength=nd)
                mkt_cnt[_h] += np.bincount(_pos[:_mm], minlength=nd)
                pool_ret[_h].append(_r[_keep])

        if len(hfq) < P_PRICE_WIN + max(HOLDS) + 5:
            skipped["short"] += 1
            continue

        s1, s3, low_pos = compute_signals(hfq)

        # 价格过滤用 raw（点位价，非复权）；成交与收益用 hfq（含分红，总回报口径）
        r_open = raw["open"].to_numpy()
        r_close = raw["close"].to_numpy()
        h_open = hfq["open"].to_numpy()
        dates = hfq["date"].to_numpy()

        # S2 主力建仓代理（股东户数）。dates/closes 必须是 hfq 的，与事件索引同一坐标系。
        hrows = list(conn.execute(
            "SELECT cutoff, ann_date, chg_pct, avg_mv FROM holders "
            "WHERE code=? ORDER BY cutoff", (code,)))
        if hrows:
            _z = np.zeros(len(hfq), dtype=bool)
            s2, s2_hold = compute_s2(dates, hfq["close"].to_numpy(), hrows)
            n_s2 += 1
        else:
            s2 = s2_hold = np.zeros(len(hfq), dtype=bool)
            n_nohold += 1

        a_idx, b_idx, d2_idx, d_idx, e_idx = _events(
            s1, s3, low_pos, args.bottom_win, s2)

        bidx_map = {d: i for i, d in enumerate(bench_dates)}

        for group, idxs in (("A", a_idx), ("B", b_idx), ("D2", d2_idx),
                            ("D", d_idx), ("E", e_idx)):
            for origin_i, i in idxs:
                buy_i = i + 1
                if buy_i >= len(hfq):
                    continue
                # 用户约束: 价格 < 50 元（按信号日的 raw 收盘判定）
                if args.max_price and not (args.min_price < r_close[i] < args.max_price):
                    continue
                # A/B 额外要求「底部信号当日」也在价格区间内。见 _events 的说明：
                # 不加这条，A 筛在突破日、B 筛在底部日，两组人群的价格分布不可比。
                # D/D2 没有底部起点(origin_i=-1)，不受此约束。
                if origin_i >= 0 and args.max_price and \
                        not (args.min_price < r_close[origin_i] < args.max_price):
                    continue
                # 一字/接近涨停买不进：次日开盘相对前收涨幅 ≥ 9.5%
                if r_close[i] > 0 and (r_open[buy_i] / r_close[i] - 1) >= 0.095:
                    continue

                entry = {
                    "code": code, "group": group, "sig_date": dates[i],
                    "buy_date": dates[buy_i],
                    "buy_px": h_open[buy_i],
                    "size": _size[i],          # 信号日流通市值代理，用于匹配同类股基准
                    "origin_date": dates[origin_i] if origin_i >= 0 else None,
                    # S2 在「底部 episode 起点」取值 —— 用户需求是「底部 + 建仓完成 +
                    # 即将拉升」，建仓是在底部完成的，故按 origin 判定；且 A/B 两组的
                    # origin 相同，这样 A∧s2 与 B∧s2 仍是同一人群，可比。
                    # D/D2/E 无底部起点(origin_i=-1)，取信号日。
                    "s2": bool(s2[origin_i]) if origin_i >= 0 else bool(s2[i]),
                    "s2_hold": bool(s2_hold[origin_i]) if origin_i >= 0
                               else bool(s2_hold[i]),
                }
                ok = True
                for hh in HOLDS:
                    si = buy_i + hh
                    if si >= len(hfq):
                        ok = False
                        break
                    # 卖出端对称过滤：开盘一字跌停时按开盘价成交是不现实的
                    # （卖单排不到），顺延到第一个非跌停开盘日；顺延超限则本档作废。
                    si_s = _sellable_i(r_open, r_close, si)
                    if si_s is None:
                        ok = False
                        break
                    entry[f"ret{hh}"] = h_open[si_s] / h_open[buy_i] - 1.0
                    entry[f"defer{hh}"] = si_s - si
                    # 基准同期收益（跟随实际卖出日，保证口径一致）
                    bd0, bd1 = dates[buy_i], dates[si_s]
                    if bd0 in bidx_map and bd1 in bidx_map:
                        j0, j1 = bidx_map[bd0], bidx_map[bd1]
                        entry[f"bench{hh}"] = bench_close[j1] / bench_close[j0] - 1.0
                        entry[f"ex{hh}"] = entry[f"ret{hh}"] - entry[f"bench{hh}"]
                    else:
                        entry[f"bench{hh}"] = None
                        entry[f"ex{hh}"] = None
                if ok:
                    entry["max_dd"] = _fwd_max_dd(h_open, buy_i, max(HOLDS))
                    recs.append(entry)

        if (ci + 1) % 500 == 0:
            print(f"  {ci+1}/{len(codes)}  累计事件 {len(recs)}", flush=True)

    print(f"\n事件总数: {len(recs)}  (跳过: {skipped})")
    print(f"股东户数覆盖: {n_s2} 只有记录 / {n_nohold} 只无记录"
          + ("" if n_s2 else "   ⚠️ 全无记录——先跑 fetch-holders，否则 E 组为空、s2 恒为 False"))
    if not recs:
        print("无事件。检查参数是否过严。")
        return 1

    mkt_ret = {}
    for _h in HOLDS:
        _good = mkt_cnt[_h] > 0
        _arr = np.full(nd, np.nan)
        _arr[_good] = mkt_sum[_h][_good] / mkt_cnt[_h][_good]
        mkt_ret[_h] = _arr

    # ---- 同类股基准：按日内的流通市值十分档取等权平均 ----
    # 每个交易日在「同样是低价股」的池子里按市值切 10 档，事件取自己所在档的均值。
    # 档位边界用当日横截面分位数，故基准自动跟随市场风格漂移（2014 的小盘和 2026
    # 的小盘各按各自的标准划分），不会用今天的市值分布去套 2014 年。
    NQ = 9
    edges = np.full((nd, NQ), np.nan)
    mkt2_ret = {h: np.full((nd, NQ + 1), np.nan) for h in HOLDS}
    if pool_pos:
        _pp = np.concatenate(pool_pos)
        _ps = np.concatenate(pool_size)
        _ord = np.argsort(_pp, kind="stable")
        _pp, _ps = _pp[_ord], _ps[_ord]
        # 每个日期的起止切片，避免逐日 groupby 的 Python 开销
        _starts = np.searchsorted(_pp, np.arange(nd), side="left")
        _ends = np.searchsorted(_pp, np.arange(nd), side="right")
        _dec = np.full(len(_pp), -1, dtype=np.int8)
        for _p in range(nd):
            _s, _e = _starts[_p], _ends[_p]
            if _e - _s < 20:          # 当日同类股太少，不建基准（留 NaN，事件侧会跳过）
                continue
            _v = _ps[_s:_e]
            _q = np.quantile(_v, np.arange(1, NQ + 1) / (NQ + 1))
            edges[_p] = _q
            _dec[_s:_e] = np.searchsorted(_q, _v)      # 0..NQ，并列归低档
        _ok = _dec >= 0
        _flat = _pp[_ok] * (NQ + 1) + _dec[_ok]
        for _h in HOLDS:
            _rr = np.concatenate(pool_ret[_h])[_ord][_ok]
            _s = np.bincount(_flat, weights=_rr, minlength=nd * (NQ + 1))
            _c = np.bincount(_flat, minlength=nd * (NQ + 1))
            _s = _s.reshape(nd, NQ + 1)
            _c = _c.reshape(nd, NQ + 1)
            _g = _c > 0
            _arr = np.full((nd, NQ + 1), np.nan)
            _arr[_g] = _s[_g] / _c[_g]
            mkt2_ret[_h] = _arr

    ev = pd.DataFrame(recs)
    _add_control_c(ev, mkt_ret, mkt2_ret, edges, all_dates, NQ)
    _report(ev, args)
    if args.out:
        ev.to_csv(args.out, index=False)
        print(f"\n事件明细已写出: {args.out}")
    return 0


def _sellable_i(r_open, r_close, si: int, max_defer: int = 10):
    """从 si 起找第一个「开盘不是一字跌停」的交易日；找不到返回 None。

    买入端挡了「次日开盘涨停买不进」，卖出端必须对称：开盘跌停时卖单排队排不到，
    按开盘价成交是虚的。B 组持有的恰是「地量+低位+缩量阴跌」的困境股，
    持有期内向下触及跌停的概率显著高于随机股，不设这道防线会系统性低估亏损。

    max_defer=10：顺延 10 个交易日（约两周）还卖不掉，视为流动性陷阱，
    该持有期作废，不计入样本——而不是编一个能成交的价格。
    """
    n = len(r_close)
    for k in range(si, min(si + max_defer + 1, n)):
        if k - 1 >= 0 and r_close[k - 1] > 0:
            if (r_open[k] / r_close[k - 1] - 1.0) <= -0.095:
                continue
        return k
    return None


def _fwd_max_dd(px: np.ndarray, buy_i: int, horizon: int) -> float:
    """买入后 horizon 日内的最大回撤（相对买入价）。"""
    import numpy as np
    end = min(buy_i + horizon, len(px) - 1)
    seg = px[buy_i:end + 1]
    if len(seg) < 2:
        return 0.0
    peak = np.maximum.accumulate(seg)
    return float((seg / peak - 1.0).min())


def _add_control_c(ev, mkt_ret, mkt2_ret, edges, all_dates, nq) -> None:
    """C 组：对照组基准的前向收益。两个口径都给。

    c{h}  = 同日**全市场**等权（旧口径）。作为风格对照保留，不是主基准。
    cm{h} = 同日、同价位、同流通市值档的**同类股**等权（主基准）。

    为什么主基准必须换：A/B 被 max_price 过滤到低价区，而全市场等权含全部主板
    股票。A 股低价小盘溢价是结构性的（2014-2017 壳价值、小盘因子长期有效），
    只要这个溢价存在，**随便一只低价票对"全市场等权"都会显示正超额**。
    用 c{h} 算出来的"超额"测的是低价小盘风格 beta，不是形态 alpha。
    把池子限制到"同日、同样 <max_price、同一市值档"，风格维度被消掉，
    剩下的差才是形态本身的增量。

    口径与 A/B 严格一致：信号日 T → T+1 开盘买入 → 持有 h 日后开盘卖出。
    档位边界由当日横截面分位数给出，故基准随市场风格自动漂移。
    """
    import numpy as np

    pos = np.searchsorted(all_dates, ev["sig_date"].to_numpy())
    sz = ev["size"].to_numpy(dtype=float)
    e = edges[pos]                                  # (M, nq)
    _bad = ~np.isfinite(e).all(axis=1) | ~np.isfinite(sz)
    dec = np.where(_bad, -1, (e < sz[:, None]).sum(axis=1))

    for hh in HOLDS:
        ev[f"c{hh}"] = mkt_ret[hh][pos]
        ev[f"exc{hh}"] = ev[f"ret{hh}"] - ev[f"c{hh}"]
        v = np.full(len(ev), np.nan)
        _ok = dec >= 0
        v[_ok] = mkt2_ret[hh][pos[_ok], dec[_ok]]
        ev[f"cm{hh}"] = v
        ev[f"excm{hh}"] = ev[f"ret{hh}"] - v


def _report(ev, args) -> None:
    import numpy as np
    import pandas as pd

    print("\n" + "=" * 78)
    print("三组对照结果")
    print("=" * 78)

    print(f"\n样本分布: " + "  ".join(
        f"{g}={n}" for g, n in ev['group'].value_counts().sort_index().items()))
    print(f"时间跨度: {ev['sig_date'].min()} ~ {ev['sig_date'].max()}")

    for grp in sorted(ev["group"].unique()):
        sub = ev[ev["group"] == grp]
        print(f"\n--- {grp} 组 (n={len(sub)}, 独立信号日 {sub['sig_date'].nunique()}) ---")
        hdr = (f"{'持有期':<8}{'样本':>7}{'均值':>10}{'中位数':>10}{'胜率':>8}"
               f"{'盈亏比':>9}{'对指数超额':>11}{'对全市场':>11}{'对同类股':>11}")
        print(hdr)
        for hh in HOLDS:
            r = sub[f"ret{hh}"].dropna()
            ex = sub[f"ex{hh}"].dropna()
            exc = sub[f"exc{hh}"].dropna()
            excm = sub[f"excm{hh}"].dropna()
            if len(r) == 0:
                continue
            win = (r > 0).mean()
            gains, losses = r[r > 0], r[r <= 0]
            pl = (gains.mean() / abs(losses.mean())) if len(losses) and losses.mean() != 0 else float("nan")
            exs = f"{ex.mean():>11.2%}" if len(ex) else f"{'--':>11}"
            cms = f"{excm.mean():>11.2%}" if len(excm) else f"{'--':>11}"
            print(f"{hh:<8}{len(r):>7}{r.mean():>10.2%}{r.median():>10.2%}"
                  f"{win:>8.1%}{pl:>9.2f}{exs}{exc.mean():>11.2%}{cms}")

    print("\n--- 基准对照 ---")
    print("  全市场 = 同日全部主板股票等权（风格未匹配，测的是风格 beta）")
    print("  同类股 = 同日、同价位(<max_price)、同流通市值十分档等权（主基准）")
    for hh in HOLDS:
        c = ev[f"c{hh}"].dropna()
        cm = ev[f"cm{hh}"].dropna()
        seg = f"  同类股: 均值 {cm.mean():>7.2%}  中位数 {cm.median():>7.2%}  覆盖 {len(cm)}" if len(cm) else "  同类股: --"
        print(f"  {hh:>3}日: 全市场 均值 {c.mean():>7.2%}  中位数 {c.median():>7.2%}  "
              f"覆盖 {len(c)}")
        print(seg)
    print("  两者之差 = 低价小盘风格在这段样本里贡献的超额。主基准与全市场的差距越大，")
    print("  说明旧口径把越多风格溢价记成了形态 alpha。")

    # 扣成本后的净收益 + 成本敏感性
    # A/B 的信号天然落在「地量」股上——地量意味着买入时流动性最差、买卖价差最大，
    # 0.23% 的双边成本（约等于万分之一佣金+千分之一印花税，几乎零冲击成本）
    # 对这类票明显偏乐观。给出 0.5% / 1.0% 两档看结论是否对成本稳健。
    print(f"\n--- 扣双边成本后（敏感性：{COST_ROUND_TRIP:.2%} / 0.50% / 1.00%）---")
    print(f"{'组':<4}{'持有期':>7}" + "".join(f"{c:>11}" for c in
                                              (f"{COST_ROUND_TRIP:.2%}", "0.50%", "1.00%")))
    for grp in sorted(ev["group"].unique()):
        sub = ev[ev["group"] == grp]
        for hh in HOLDS:
            r = sub[f"ret{hh}"].dropna()
            if not len(r):
                continue
            cells = "".join(f"{r.mean() - c:>11.2%}" for c in
                            (COST_ROUND_TRIP, 0.005, 0.010))
            print(f"{grp:<4}{hh:>7}{cells}")

    # A vs B 的显著性检验（H2 的核心）
    if {"A", "B"}.issubset(set(ev["group"])):
        print("\n" + "=" * 78)
        print("H2 检验：突破确认(阶段3)是否有增量价值  A vs B")
        print("=" * 78)
        for hh in HOLDS:
            a = ev.loc[ev["group"] == "A", f"ret{hh}"].dropna()
            b = ev.loc[ev["group"] == "B", f"ret{hh}"].dropna()
            if len(a) < 10 or len(b) < 10:
                print(f"  {hh:>3}日: 样本不足 (A={len(a)}, B={len(b)})")
                continue
            t, p = _welch(a, b)
            ea, eb = ev.loc[ev["group"] == "A", f"excm{hh}"].dropna(), \
                     ev.loc[ev["group"] == "B", f"excm{hh}"].dropna()
            te, pe = _welch(ea, eb) if len(ea) >= 10 and len(eb) >= 10 else (float("nan"),) * 2
            print(f"  {hh:>3}日: A均值 {a.mean():>7.2%}  B均值 {b.mean():>7.2%}  "
                  f"差 {a.mean()-b.mean():>7.2%}  Welch-t={t:>6.2f} p={p:.4f}"
                  + ("  ← 显著" if p == p and p < 0.05 else ""))
            print(f"       对同类股超额: A {ea.mean():>7.2%}  B {eb.mean():>7.2%}  "
                  f"差 {ea.mean()-eb.mean() if len(ea) and len(eb) else float('nan'):>7.2%}  "
                  f"t={te:>6.2f} p={pe:.4f}"
                  + ("  ← 显著" if pe == pe and pe < 0.05 else ""))

        # ⚠️ 解读警告：A vs B 的差**不能**读成"突破有预测力"。
        # A 是"底部信号里后续 60 日内涨到突破的那批"、B 是"没涨到突破的那批"，
        # 分组依据本身含未来结果；且两组买入时点不同（A 在突破后、B 在下跌中）。
        # 它只能读成"两条可执行规则的收益差"：'见底部信号就买' vs '等突破确认才买、
        # 60 日不来就不买'。要拆出"等待确认的净代价"，见下面的匹配样本表。
        print("\n  ⚠️ 上面这个差只能读作「两条可执行规则的收益差」，不能读作"
              "\n     「突破有预测力」：A/B 的分组依据含未来结果，且买入时点不同。")

    # D2 / D：把「突破」本身的价值从「形态」里剥出来
    if {"A", "D2", "D"}.issubset(set(ev["group"])):
        print("\n" + "=" * 78)
        print("分解检验：形态的增量价值（嵌套对照，A ⊂ D2 ⊂ D）")
        print("  A  = 底部信号 + 突破确认（买在突破日次日）")
        print("  D2 = 低位放量突破，但前 60 日内无底部信号（同日买入）")
        print("  D  = 任意放量突破，前 60 日内无底部信号（同日买入）")
        print("  A vs D2 = 箱体收敛+波动收缩+地量 三条条件的增量")
        print("  D2 vs D = 「低位」这一条更宽泛因素的贡献")
        print("=" * 78)
        for hh in HOLDS:
            for g1, g2 in (("A", "D2"), ("D2", "D")):
                x = ev.loc[ev["group"] == g1, f"excm{hh}"].dropna()
                y = ev.loc[ev["group"] == g2, f"excm{hh}"].dropna()
                if len(x) < 10 or len(y) < 10:
                    continue
                t, p = _welch(x, y)
                print(f"  {hh:>3}日 {g1:>2} vs {g2:<2}: {g1} {x.mean():>7.2%} (n={len(x)})  "
                      f"{g2} {y.mean():>7.2%} (n={len(y)})  差 {x.mean()-y.mean():>7.2%}  "
                      f"t={t:>6.2f} p={p:.4f}" + ("  ← 显著" if p == p and p < 0.05 else ""))
        print("  注：D 组不限低位，含高位突破（趋势加速），人群与 A 差异最大；")
        print("      D2 与 A 同为低位突破、同日买入，是 A 最干净的对照。")

    # H1（绝对收益）与 H3（对同类股超额）的单样本检验
    print("\n" + "=" * 78)
    print("H1/H3 检验：扣成本后，绝对收益与对同类股超额是否显著为正")
    print("  ⚠️ 事件存在同日聚集与同股跨年重复，t 检验把每个事件当独立样本，")
    print("     p 值偏乐观（低估标准误）。仅作参考，最终以聚类表与分段稳健性为准。")
    print("=" * 78)
    print(f"{'组':<4}{'持有期':>7}{'净收益':>10}{'t':>8}{'p':>9}"
          f"{'净超额':>10}{'t':>8}{'p':>9}")
    for grp in sorted(ev["group"].unique()):
        sub = ev[ev["group"] == grp]
        for hh in HOLDS:
            r = (sub[f"ret{hh}"] - COST_ROUND_TRIP).dropna()
            e = (sub[f"excm{hh}"] - COST_ROUND_TRIP).dropna()
            if len(r) < 10:
                continue
            t1, p1 = _t1(r)
            t3, p3 = _t1(e) if len(e) >= 10 else (float("nan"), float("nan"))
            print(f"{grp:<4}{hh:>7}{r.mean():>10.2%}{t1:>8.2f}{p1:>9.4f}"
                  f"{e.mean():>10.2%}{t3:>8.2f}{p3:>9.4f}")

    # 按信号日聚类：同一交易日触发的事件收益高度相关（同涨同跌），
    # 逐事件 t 检验会严重低估标准误。把同一信号日的事件取均值当 1 个观测重算。
    print("\n" + "=" * 78)
    print("按信号日聚类后重算（同一信号日的事件取均值 = 1 个观测）")
    print("  这才是应对「事件聚集」的正确口径；上表的逐事件 p 值偏乐观。")
    print("=" * 78)
    print(f"{'组':<4}{'持有期':>7}{'事件':>7}{'信号日':>7}{'净收益':>10}{'t':>8}{'p':>9}"
          f"{'净超额':>10}{'t':>8}{'p':>9}")
    # 同时收集所有 p 值，最后做 Holm 校正——本报告会打印 20+ 个 p 值，
    # 不做校正的话 α=0.05 下期望有 ~1 个假阳性，"显著"两个字不值钱。
    pvals: list[tuple[str, float]] = []

    for grp in sorted(ev["group"].unique()):
        sub = ev[ev["group"] == grp]
        for hh in HOLDS:
            by = sub.groupby("sig_date")
            gr = by[f"ret{hh}"].mean().dropna() - COST_ROUND_TRIP
            ge = by[f"excm{hh}"].mean().dropna() - COST_ROUND_TRIP
            if len(gr) < 10:
                continue
            t1, p1 = _t1(gr)
            t3, p3 = _t1(ge) if len(ge) >= 10 else (float("nan"), float("nan"))
            pvals.append((f"{grp} 净收益 {hh}日", p1))
            pvals.append((f"{grp} 净超额 {hh}日", p3))
            print(f"{grp:<4}{hh:>7}{len(sub):>7}{len(gr):>7}{gr.mean():>10.2%}"
                  f"{t1:>8.2f}{p1:>9.4f}{ge.mean():>10.2%}{t3:>8.2f}{p3:>9.4f}")

    # A vs B 同样按信号日聚类
    if {"A", "B"}.issubset(set(ev["group"])):
        print("\nA vs B（按信号日聚类后）：")
        for hh in HOLDS:
            ga = ev.loc[ev["group"] == "A"].groupby("sig_date")[f"excm{hh}"].mean().dropna()
            gb = ev.loc[ev["group"] == "B"].groupby("sig_date")[f"excm{hh}"].mean().dropna()
            if len(ga) < 10 or len(gb) < 10:
                continue
            t, p = _welch(ga, gb)
            pvals.append((f"A vs B {hh}日", p))
            print(f"  {hh:>3}日: A {ga.mean():>7.2%} (n={len(ga)})  "
                  f"B {gb.mean():>7.2%} (n={len(gb)})  差 {ga.mean()-gb.mean():>7.2%}  "
                  f"t={t:>6.2f} p={p:.4f}" + ("  ← 显著" if p < 0.05 else ""))

    # ---- S2 增量分析：主力建仓代理（股东户数）----
    # 这是用户原始需求里唯一从未验证过的部分（前两轮全在量价上打转）。
    # 核心对照：在**已被证伪**的形态上叠加「筹码集中」能不能救回来。
    #    A ∧ S2  vs  A ∧ ¬S2   ← 最关键
    #    B ∧ S2  vs  B ∧ ¬S2
    #    E（S2 单独）          ← 股东户数本身有没有超额，不含任何形态条件
    # S2 对 A/B 按 origin（底部 episode 起点）判定 —— 建仓是在底部完成的；
    # 因 A/B 的 origin 相同，「A∧S2 与 B∧S2」仍是同一人群，可比。
    print("\n" + "=" * 78)
    print("S2 增量分析：主力建仓代理（股东户数连续下降 + 户均持股上升 + 同期股价未涨）")
    print("=" * 78)
    if "s2" not in ev.columns or not ev["s2"].any():
        print("  无 S2 命中事件——先跑 `fetch-holders`。本节跳过。")
    else:
        _n_h = int(ev["s2_hold"].sum())
        print(f"  命中数：S2={int(ev['s2'].sum())}  hold_only（不含价格条件）={_n_h}"
              f"  → 价格条件额外滤掉 {_n_h - int(ev['s2'].sum())} 条")
        print(f"{'子集':<20}{'持有期':>7}{'事件':>7}{'信号日':>7}{'净超额':>10}{'t':>8}{'p':>9}")

        def _cl(sub, hh):
            if sub.empty:
                return None
            g = sub.groupby("sig_date")[f"excm{hh}"].mean().dropna() - COST_ROUND_TRIP
            return g if len(g) >= 10 else None

        def _line(tag, sub, hh):
            g = _cl(sub, hh)
            if g is None:
                print(f"{tag:<20}{hh:>7}{len(sub):>7}{'--':>7}{'样本不足':>10}")
                return None
            t, p = _t1(g)
            pvals.append((f"{tag} {hh}日", p))
            print(f"{tag:<20}{hh:>7}{len(sub):>7}{len(g):>7}{g.mean():>10.2%}"
                  f"{t:>8.2f}{p:>9.4f}")
            return g

        # E 组本身就是 S2 单独信号，s2 恒真 → 不做子集切分
        ebase = ev[ev["group"] == "E"]
        if not ebase.empty:
            print("  ── E 组：S2 单独（无底部/突破条件）──")
            for hh in HOLDS:
                _line("E 单独", ebase, hh)

        for grp in ("A", "B", "D2", "D"):
            base = ev[ev["group"] == grp]
            if base.empty:
                continue
            print(f"  ── {grp} 组 ──")
            for hh in HOLDS:
                g1 = _line(f"{grp} ∧ S2", base[base["s2"]], hh)
                g0 = _line(f"{grp} ∧ ¬S2", base[~base["s2"]], hh)
                if g1 is not None and g0 is not None:
                    t, p = _welch(g1, g0)
                    pvals.append((f"{grp} S2减¬S2 {hh}日", p))
                    mark = "  ← 显著" if p < 0.05 else ""
                    print(f"{'  ' + grp + ': S2减¬S2':<20}{hh:>7}{'':>7}{'':>7}"
                          f"{g1.mean()-g0.mean():>10.2%}{t:>8.2f}{p:>9.4f}{mark}")

    # Holm 校正：把上面所有 p 值当成一个检验族
    _holm(pvals)

    # 分段稳健性 + 走前验证视角
    # 原版只印均值，看不出「+2.57%」是 edge 还是噪声。这里补上按信号日聚类后的
    # t 与 p；并把 2014-2019 / 2020-2026 明确当「定形期 vs 留出期」呈现。
    segs = [("2014-2019", "2014-01-01", "2019-12-31"),
            ("2020-2023", "2020-01-01", "2023-12-31"),
            ("2024-2026", "2024-01-01", "2026-12-31")]

    def _seg_cell(sub, hh):
        """区间内、聚类后的净超额。返回 (均值, t, p, 独立信号日数)，样本不足返回 None。"""
        if sub.empty:
            return None
        g = sub.groupby("sig_date")[f"excm{hh}"].mean().dropna() - COST_ROUND_TRIP
        if len(g) < 10:
            return None
        t, p = _t1(g)
        return g.mean(), t, p, len(g)

    print("\n" + "=" * 78)
    print("分段稳健性（对同类股**净**超额，已扣 %.2f%% 成本；括号内为聚类后 p）"
          % (COST_ROUND_TRIP * 100))
    print("=" * 78)
    print(f"{'区间':<11}{'组':<4}{'信号日':>6}"
          + "".join(f"{str(h)+'日':>21}" for h in HOLDS))
    for name, d0, d1 in segs:
        seg = ev[(ev["sig_date"] >= d0) & (ev["sig_date"] <= d1)]
        for grp in sorted(seg["group"].unique()):
            sub = seg[seg["group"] == grp]
            cells = []
            for hh in HOLDS:
                c = _seg_cell(sub, hh)
                if c is None:
                    cells.append(f"{'--':>21}")
                else:
                    cells.append(f"{c[0]:>13.2%}({c[2]:.3f})"
                                 f"{'*' if c[2] < 0.05 else ' '}")
            print(f"{name:<11}{grp:<4}{sub['sig_date'].nunique():>6}" + "".join(cells))
    print("  （-- 表示该区间独立信号日 <10，样本不足；* 表示 p<0.05）")

    # 走前验证：定形期 vs 留出期。留出期是**独立检验族**，单独做一次 Holm，
    # 不混进全样本那个族里——否则一个 27 项的族会掩盖留出期自己的多重检验问题。
    print("\n" + "=" * 78)
    print("走前验证视角：2014-2019（定形期） vs 2020-2026（留出期）")
    print("=" * 78)
    print(f"{'子集':<12}{'持有期':>7}{'定形期超额':>13}{'p':>9}"
          f"{'留出期超额':>13}{'p':>9}{'方向':>7}")
    # 子集 = 整组 + S2 切分。S2 切分必须一起走前验证——A∧S2 是全样本里唯一
    # 出现正读数的组合，只看全样本就下结论正是前两轮踩过的坑。
    subsets = [(g, ev["group"] == g) for g in sorted(ev["group"].unique())]
    if "s2" in ev.columns and ev["s2"].any():
        for g in ("A", "B", "D", "D2"):
            m = ev["group"] == g
            subsets.append((f"{g}∧S2", m & ev["s2"]))
            subsets.append((f"{g}∧¬S2", m & ~ev["s2"]))

    oos_p = []
    for label, mask in subsets:
        sub = ev[mask]
        for hh in HOLDS:
            ci = _seg_cell(sub[sub["sig_date"] <= "2019-12-31"], hh)
            co = _seg_cell(sub[sub["sig_date"] >= "2020-01-01"], hh)
            if ci is None or co is None:
                continue
            oos_p.append((f"{label} 留出期超额 {hh}日", co[2]))
            flip = ("转负" if ci[0] > 0 >= co[0]
                    else "转正" if ci[0] <= 0 < co[0] else "同向")
            print(f"{label:<12}{hh:>7}{ci[0]:>13.2%}{ci[2]:>9.3f}"
                  f"{co[0]:>13.2%}{co[2]:>9.3f}{flip:>7}")
    print("  ⚠️ 这不是严格样本外：参数是先验常数（未做网格搜索），形态定义也先于"
          "留出期固定，\n     但设计过程中看过全样本的三段表，留出期只能算「准留出」。"
          "\n     真正的走前验证是 docs/mainwave_selection_20260913.md 的 W1–W4。")
    _holm(oos_p)


def _holm(pvals: list) -> None:
    """对一族 p 值做 Holm–Bonferroni 校正并打印。

    本报告会打印 20+ 个 p 值（4 组 × 3 持有期 × 2 口径 + A/B/D 对比 + 分段），
    不校正的话 α=0.05 下期望有 ~1 个假阳性，任何单个 p<0.05 都不值得当结论。
    Holm 比 Bonferroni 略强（step-down），且不假设检验间独立。

    ⚠️ 这只是多重检验的一个补丁，解决不了更根本的问题：标准误本身因重叠持有期
    （t 日与 t+1 日触发的事件，持有窗口重叠 119 天）而被低估。故即使 Holm 后仍
    显著，也只应读作「值得进一步用样本外数据验证」，不是已证实的结论。
    """
    import numpy as np

    ok = [(n, p) for n, p in pvals if p == p]
    if not ok:
        return
    m = len(ok)
    order = sorted(range(m), key=lambda i: ok[i][1])
    print("\n" + "=" * 78)
    print(f"Holm–Bonferroni 多重检验校正（检验族 m={m}）")
    print("  上表打印了这么多 p 值，不校正的话 α=0.05 下期望约 "
          f"{m * 0.05:.1f} 个假阳性。")
    print("=" * 78)
    print(f"{'检验':<22}{'原始 p':>10}{'Holm 阈值':>12}{'校正后':>10}  结论")
    prev_reject = True
    rows = []
    for rank, i in enumerate(order):
        name, p = ok[i]
        thr = 0.05 / (m - rank)
        if prev_reject and p <= thr:
            verdict = "仍显著"
        else:
            prev_reject = False
            verdict = "不再显著"
        rows.append((name, p, thr, verdict))
    # 只打印通过校正的 + 一个分界，避免刷屏；完整表落在 CSV
    shown = [r for r in rows if r[3] == "仍显著"]
    cut = next((i for i, r in enumerate(rows) if r[3] != "仍显著"), None)
    if cut is not None and cut < len(rows):
        shown.append(rows[cut])
    for name, p, thr, verdict in shown:
        print(f"{name:<22}{p:>10.4f}{thr:>12.4f}{'':>10}  {verdict}")
    if cut is None:
        print(f"  全部 {m} 个检验在 Holm 校正后仍显著。")
    elif cut == 0:
        print(f"  ⚠️ 没有任何一个检验能通过 Holm 校正（最小 p={rows[0][1]:.4f} "
              f"> 阈值 {rows[0][2]:.4f}）。")
    else:
        print(f"  其余 {m - cut} 个检验在 Holm 校正后不再显著。")


def _t1(x) -> tuple[float, float]:
    """单样本 t 检验 H0: 均值=0。返回 (t, p)。"""
    import numpy as np
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 3:
        return float("nan"), float("nan")
    se = float(x.std(ddof=1)) / np.sqrt(n)
    if se == 0:
        return float("nan"), float("nan")
    t = float(x.mean()) / se
    return t, _t_two_sided_p(t, n - 1)


# --- t 分布尾概率（自带实现：本机未安装 scipy，p 值不能留空） -------------

def _betacf(a: float, b: float, x: float) -> float:
    """不完全贝塔函数的连分式展开（Lentz 法，Numerical Recipes 6.4）。"""
    MAXIT, EPS, FPMIN = 200, 3e-16, 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < FPMIN:
        d = FPMIN
    d = 1.0 / d
    h = d
    for m in range(1, MAXIT + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < FPMIN:
            d = FPMIN
        c = 1.0 + aa / c
        if abs(c) < FPMIN:
            c = FPMIN
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < FPMIN:
            d = FPMIN
        c = 1.0 + aa / c
        if abs(c) < FPMIN:
            c = FPMIN
        d = 1.0 / d
        de = d * c
        h *= de
        if abs(de - 1.0) < EPS:
            break
    return h


def _betai(a: float, b: float, x: float) -> float:
    """正则化不完全贝塔函数 I_x(a,b)。"""
    import math
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                  + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _t_two_sided_p(t: float, df: float) -> float:
    """双侧 t 检验 p 值 = I_{df/(df+t²)}(df/2, 1/2)。

    注意只依赖 t²，**不可**按 t 的符号分支：早期写法对 t<0 返回 2*(1-p1)，
    使所有负向结果（如 B 组）的 p 值恒为 1.0。
    """
    if df <= 0 or t != t:
        return float("nan")
    return _betai(df / 2.0, 0.5, df / (df + t * t))


def _welch(a, b) -> tuple[float, float]:
    """Welch t 检验（不假设方差齐性）。返回 (t, p)。"""
    import numpy as np
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    na, nb = len(a), len(b)
    if na < 3 or nb < 3:
        return float("nan"), float("nan")
    va, vb = a.var(ddof=1) / na, b.var(ddof=1) / nb
    if va + vb == 0:
        return float("nan"), float("nan")
    t = float((a.mean() - b.mean()) / np.sqrt(va + vb))
    df = (va + vb) ** 2 / (va ** 2 / (na - 1) + vb ** 2 / (nb - 1))   # Welch–Satterthwaite
    return t, _t_two_sided_p(t, df)


def load_benchmark(conn) -> "pd.DataFrame | None":
    import pandas as pd
    try:
        df = pd.read_sql_query(
            "SELECT date, close FROM benchmark WHERE code=? ORDER BY date",
            conn, params=("000300",))
        return df if len(df) else None
    except Exception:
        return None


def cmd_fetch_index(args) -> int:
    """抓基准指数（沪深300）日线。

    ⚠️ 2026-09-13 实测不可用：akshare 的 index_zh_a_hist 走东财（本机 IP 被全节点
    封禁），同花顺 d.10jqka.com.cn 只有 hs_{6位股票代码} 端点、无指数端点
    （hs_000300 / 48_000300 / 1A0001 / 16_000300 全部返回空）。
    故基准改用 C 组（同日全市场等权），对主板股票池而言比沪深300更贴切。
    本子命令保留：换到可用网络环境后仍可补齐指数序列。
    """
    import akshare as ak
    import pandas as pd

    conn = connect()
    conn.execute("""CREATE TABLE IF NOT EXISTS benchmark (
        code TEXT, date TEXT, close REAL, PRIMARY KEY (code, date))""")
    end = datetime.now().strftime("%Y%m%d")
    for code, name in (("000300", "沪深300"), ("000985", "中证全指")):
        try:
            df = ak.index_zh_a_hist(symbol=code, period="daily",
                                    start_date=START_DATE, end_date=end)
            if df is None or df.empty:
                print(f"  {code} {name}: 空")
                continue
            rows = [(code, str(r[0])[:10], float(r[2])) for r in df.itertuples(index=False)]
            conn.executemany("INSERT OR REPLACE INTO benchmark(code,date,close) VALUES (?,?,?)", rows)
            conn.commit()
            print(f"  {code} {name}: {len(rows)} 行 {rows[0][1]} ~ {rows[-1][1]}")
        except Exception as e:  # noqa: BLE001
            print(f"  {code} {name}: 失败 {type(e).__name__}: {e}")
    return 0


# ---------------------------------------------------------------- screen

# 候选筛选：当前时点（数据最新日）满足「阶段1底部」或「近15日底部→突破」的主板股。
# 每条条件都附带其在全历史上单独出现时的 60 日前向超额（对同类股基准），让用户知道
# 自己在赌什么。同类股基准 = 同日、同价位(<max_price)、同流通市值十分档等权。

def _screen_load(conn, max_price, min_price, exclude_st=False):
    """加载全市场 + 建同类股基准。返回 (all_dates, edges, mkt2_ret, stored)。"""
    import numpy as np
    import pandas as pd

    codes = [r[0] for r in conn.execute(
        "SELECT DISTINCT code FROM daily WHERE adjust='hfq' ORDER BY code")]
    if exclude_st:
        codes = _drop_st(conn, codes)
    all_dates = np.array([r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM daily WHERE adjust='hfq' ORDER BY date")])
    nd = len(all_dates)
    pool_pos, pool_size = [], []
    pool_ret = {h: [] for h in HOLDS}
    stored = []

    for code in codes:
        raw = pd.read_sql_query(
            "SELECT date, open, high, low, close, volume, amount, turnover "
            "FROM daily WHERE code=? AND adjust='' ORDER BY date", conn, params=(code,))
        hfq = pd.read_sql_query(
            "SELECT date, open, high, low, close, volume FROM daily "
            "WHERE code=? AND adjust='hfq' ORDER BY date", conn, params=(code,))
        if len(raw) != len(hfq):
            continue
        hopen = hfq["open"].to_numpy(dtype=float)
        pos = np.searchsorted(all_dates, hfq["date"].to_numpy())
        n = len(hfq)
        rclose = raw["close"].to_numpy(dtype=float)
        amt = raw["amount"].to_numpy(dtype=float)
        tov = raw["turnover"].to_numpy(dtype=float)
        with np.errstate(divide="ignore", invalid="ignore"):
            size = np.where(tov > 0, amt * 100.0 / tov, np.nan)
        inpool = ((rclose > min_price) & (rclose < max_price)
                  & np.isfinite(size) & (size > 0))
        mm = n - max(HOLDS) - 1
        if mm > 0:
            keep = inpool[:mm]
            pool_pos.append(pos[:mm][keep])
            pool_size.append(size[:mm][keep])
            for h in HOLDS:
                r = hopen[1 + h: 1 + h + mm] / hopen[1: 1 + mm] - 1.0
                pool_ret[h].append(r[keep])
        stored.append({"code": code, "dates": hfq["date"].to_numpy(),
                       "hopen": hopen, "hhigh": hfq["high"].to_numpy(dtype=float),
                       "hlow": hfq["low"].to_numpy(dtype=float),
                       "hclose": hfq["close"].to_numpy(dtype=float),
                       "hvol": hfq["volume"].to_numpy(dtype=float),
                       "ropen": raw["open"].to_numpy(dtype=float), "rclose": rclose,
                       "size": size, "pos": pos, "n": n,
                       # 换手率（%）。原先只在算 size 时用过就丢，因子检验需要它本身。
                       "rturn": tov})

    NQ = 9
    edges = np.full((nd, NQ), np.nan)
    mkt2_ret = {h: np.full((nd, NQ + 1), np.nan) for h in HOLDS}
    if pool_pos:
        pp = np.concatenate(pool_pos)
        ps = np.concatenate(pool_size)
        ord_ = np.argsort(pp, kind="stable")
        pp, ps = pp[ord_], ps[ord_]
        starts = np.searchsorted(pp, np.arange(nd), side="left")
        ends = np.searchsorted(pp, np.arange(nd), side="right")
        dec = np.full(len(pp), -1, dtype=np.int8)
        for p in range(nd):
            s, e = starts[p], ends[p]
            if e - s < 20:
                continue
            q = np.quantile(ps[s:e], np.arange(1, NQ + 1) / (NQ + 1))
            edges[p] = q
            dec[s:e] = np.searchsorted(q, ps[s:e])
        okd = dec >= 0
        flat = pp[okd] * (NQ + 1) + dec[okd]
        for h in HOLDS:
            rr = np.concatenate(pool_ret[h])[ord_][okd]
            ssum = np.bincount(flat, weights=rr, minlength=nd * (NQ + 1))
            ccnt = np.bincount(flat, minlength=nd * (NQ + 1))
            ssum = ssum.reshape(nd, NQ + 1)
            ccnt = ccnt.reshape(nd, NQ + 1)
            g = ccnt > 0
            arr = np.full((nd, NQ + 1), np.nan)
            arr[g] = ssum[g] / ccnt[g]
            mkt2_ret[h] = arr
    return all_dates, edges, mkt2_ret, stored


def _screen_components(d):
    """计算单股的全部条件组件（布尔 + 关键数值），信号在 hfq 上、价格用 raw。"""
    import numpy as np
    import pandas as pd

    c = pd.Series(d["hclose"]); h = pd.Series(d["hhigh"])
    l = pd.Series(d["hlow"]); v = pd.Series(d["hvol"])
    price_pct = c.rolling(P_PRICE_WIN, min_periods=P_PRICE_WIN).rank(pct=True)
    hh = h.rolling(P_BOX_WIN, min_periods=P_BOX_WIN).max()
    ll = l.rolling(P_BOX_WIN, min_periods=P_BOX_WIN).min()
    box_ratio = hh / ll
    ret = c.pct_change()
    vol20 = ret.rolling(20, min_periods=20).std()
    vol_pct = vol20.rolling(P_VOLPCT_WIN, min_periods=P_VOLPCT_WIN).rank(pct=True)
    v20 = v.rolling(20, min_periods=20).mean()
    v250 = v.rolling(250, min_periods=250).mean()
    ma5 = c.rolling(5).mean(); ma10 = c.rolling(10).mean()
    ma20 = c.rolling(20).mean(); ma60 = c.rolling(60).mean()
    hh120 = c.rolling(L_BRK_WIN, min_periods=L_BRK_WIN).max().shift(1)
    vbase = v.rolling(L_VOL_WIN, min_periods=L_VOL_WIN).mean().shift(1)

    return {
        "c_price": (price_pct <= P_PRICE_Q).to_numpy(),
        "c_box": (box_ratio < P_BOX_MAX).to_numpy(),
        "c_vol": (vol_pct <= P_VOLPCT_Q).to_numpy(),
        "c_dry": (v20 < P_DRY_RATIO * v250).to_numpy(),
        "c_brk": (c > hh120).to_numpy(),
        "c_volbk": (v > L_VOL_MULT * vbase).to_numpy(),
        "c_mabull": ((ma20 > ma60) & (ma5 > ma10) & (ma10 > ma20)).to_numpy(),
        "price_pct": price_pct.to_numpy(), "box_ratio": box_ratio.to_numpy(),
        "vol_pct": vol_pct.to_numpy(), "v20_v250": (v20 / v250).to_numpy(),
    }


def _screen_excess(stored, all_dates, edges, mkt2_ret, cond_key, hold=60,
                   max_price=50.0, min_price=0.0, cond_arrays=None):
    """条件 cond_key 单独出现时（取 episode 首日）的 hold 日前向超额（对同类股基准）。

    cond_arrays: {cond_key: {code: bool数组}}，用于价格量价之外、无法从
    _screen_components 复算的条件（如 S2 股东户数）。无该股记录时**跳过**——
    数据缺失不等于条件不成立，混进去会虚增样本。
    """
    import numpy as np
    import pandas as pd

    recs = []
    # ⚠️ 本表的时间窗与 backtest **不一致**：backtest 的起点是各股 index warm=1000
    # （事实上的 2014-02-27），本函数没有任何围栏，用的是该股全部历史（约 2010 起）。
    # 2026-09-13 试过在此加 START_DATE 围栏，结果 S2 从 +0.28% 变成 +0.15%，
    # **离 backtest 的 +0.55% 更远**，证明日期窗不是差异主因，遂回退。
    # 两条路径对同一信号给出的读数为 +0.15% vs +0.55%、事件数差 17%，
    # 根因未查明。本表只作「每条条件在赌什么」的诊断参考，不作为结论依据。
    for d in stored:
        if cond_arrays is not None and cond_key in cond_arrays:
            cond = cond_arrays[cond_key].get(d["code"])
            if cond is None:
                continue
        else:
            comp = _screen_components(d)
            cond = comp[cond_key]
        n = d["n"]
        idx = np.where(cond[1:] & ~cond[:-1])[0] + 1
        rclose, ropen = d["rclose"], d["ropen"]
        hopen, size, dates = d["hopen"], d["size"], d["dates"]
        for i in idx:
            if i >= n or not (min_price < rclose[i] < max_price):
                continue
            buy_i = i + 1
            if buy_i >= n or rclose[i] <= 0:
                continue
            if (ropen[buy_i] / rclose[i] - 1.0) >= 0.095:
                continue
            si = buy_i + hold
            if si >= n:
                continue
            si_s = _sellable_i(ropen, rclose, si)
            if si_s is None:
                continue
            recs.append({"sig_date": dates[i], "size": size[i],
                         "ret": hopen[si_s] / hopen[buy_i] - 1.0})
    if not recs:
        return None
    ev = pd.DataFrame(recs)
    pos = np.searchsorted(all_dates, ev["sig_date"].to_numpy())
    sz = ev["size"].to_numpy(dtype=float)
    e = edges[pos]
    bad = ~np.isfinite(e).all(axis=1) | ~np.isfinite(sz)
    dec = np.where(bad, -1, (e < sz[:, None]).sum(axis=1))
    cm = np.full(len(ev), np.nan)
    okm = dec >= 0
    cm[okm] = mkt2_ret[hold][pos[okm], dec[okm]]
    ev["ex"] = ev["ret"] - cm
    g = ev.groupby("sig_date")["ex"].mean().dropna()
    if len(g) < 10:
        return None
    t, p = _t1(g.to_numpy())
    return {"n_events": len(ev), "n_days": len(g), "mean": g.mean(),
            "median": g.median(), "win": (g > 0).mean(), "t": t, "p": p}


# ---------------------------------------------------------------- 因子分层检验

FACTORS = ("rev20", "turn20")
FACTOR_LABELS = {
    "rev20": "过去20日收益（短期反转；D1=跌最多）",
    "turn20": "过去20日平均换手率（LSY-4 PMO；D1=换手最低）",
}


def _factor_arrays(d):
    """单股的因子序列，与 d["dates"] 等长，无值处 nan。"""
    import numpy as np
    import pandas as pd

    c = pd.Series(d["hclose"])
    tov = pd.Series(d["rturn"], dtype=float)
    # 换手率为 0 = 当日停牌，不是「换手极低」。当 0 算进去会把长期停牌股
    # 做成「低换手因子」的头号持仓，那是数据假象。
    tov = tov.where(tov > 0)
    return {
        "rev20": (c / c.shift(20) - 1.0).to_numpy(),
        "turn20": tov.rolling(20, min_periods=20).mean().to_numpy(),
    }


def cmd_factor(args) -> int:
    """横截面分层检验：因子十分档的前向超额 vs 同类股基准。

    与 backtest/screen 的「事件触发」口径**刻意不同**，原因见 v4 归档 §二：
    事件触发的信号是稀疏事件（A 组一年几十次），统计功效极低；因子检验用
    **月末调仓 + 全市场横截面十分档**，每月每档都有持仓，功效高一个数量级。

    基准仍沿用同类股（同日 + 同价位 + 同流通市值十分档等权），故本表测的是
    **扣掉规模与价格风格之后**的因子增量信息。对换手率尤其严格——它与市值高度
    相关，能与市值基准拉开差距才说明它自身有信息。

    关键统计量是 D1−D10 的档间差，按调仓日聚类后做 t 检验（每个月末算一个观测，
    持有期不重叠，这正是 block bootstrap 想解决的问题在因子口径下的天然缓解）。
    """
    import numpy as np
    import pandas as pd

    conn = connect_ro()
    max_price, min_price = args.max_price, args.min_price
    all_dates, edges, mkt2_ret, stored = _screen_load(
        conn, max_price, min_price, exclude_st=args.exclude_st)
    print(f"有效股票 {len(stored)}，交易日 {len(all_dates)}", flush=True)

    # 月末调仓日 = 每月最后一个交易日
    dser = pd.Series(all_dates)
    me_dates = dser.groupby(dser.str[:7]).max().to_numpy()
    _fence = START_DATE[:4] + "-" + START_DATE[4:6] + "-" + START_DATE[6:]
    me_dates = me_dates[me_dates >= _fence]
    print(f"月末调仓日 {len(me_dates)} 个：{me_dates[0]} ~ {me_dates[-1]}"
          f"（起点围栏 {_fence}，与 backtest 事实起点 2014-02-27 可比）", flush=True)

    cols = {k: [] for k in ("g", "size", "amt", "rev20", "turn20")}
    for h in HOLDS:
        cols[f"r{h}"] = []
        cols[f"b{h}"] = []

    for d in stored:
        n = d["n"]
        if n < 30:
            continue
        ds = d["dates"]
        mi = np.searchsorted(ds, me_dates)
        mi = mi[mi < n]
        if not len(mi):
            continue
        mi = mi[ds[mi] == me_dates[np.searchsorted(me_dates, ds[mi])]]
        if not len(mi):
            continue
        fa = _factor_arrays(d)
        gp = d["pos"][mi]
        rclose, ropen, hopen = d["rclose"], d["ropen"], d["hopen"]
        size = d["size"]
        for j, i in enumerate(mi):
            gi = int(gp[j])
            if not (min_price < rclose[i] < max_price):
                continue
            if not np.isfinite(size[i]) or size[i] <= 0:
                continue
            e = edges[gi]
            if not np.isfinite(e).all():
                continue
            dec = int((e < size[i]).sum())
            buy_i = i + 1
            if buy_i >= n or rclose[i] <= 0:
                continue
            if (ropen[buy_i] / rclose[i] - 1.0) >= 0.095:   # 次日开盘涨停买不进
                continue
            rr, bad = {}, False
            for h in HOLDS:
                si = buy_i + h
                if si >= n:
                    bad = True
                    break
                si_s = _sellable_i(ropen, rclose, si)
                if si_s is None:
                    bad = True
                    break
                rr[h] = hopen[si_s] / hopen[buy_i] - 1.0
            if bad:
                continue
            cols["g"].append(gi)
            cols["size"].append(size[i])
            # 日成交额(万元) = 流通市值(元) × 换手率(%) / 100 / 1e4。
            # 低换手档 = 低流动性档，0.23% 的双边成本假设对它们可能严重偏低，
            # 这个数决定「能不能真的买进去」。
            cols["amt"].append(size[i] * d["rturn"][i] / 100.0 / 1e4)
            for fk in FACTORS:
                cols[fk].append(fa[fk][i])
            for h in HOLDS:
                cols[f"r{h}"].append(rr[h])
                cols[f"b{h}"].append(mkt2_ret[h][gi, dec])

    if not cols["g"]:
        print("无有效样本。")
        return 1
    df = pd.DataFrame({k: np.asarray(v, dtype=float) for k, v in cols.items()})
    df["g"] = df["g"].astype(int)
    df["date"] = all_dates[df["g"].to_numpy()]
    for h in HOLDS:
        df[f"x{h}"] = df[f"r{h}"] - df[f"b{h}"] - COST_ROUND_TRIP

    print(f"\n样本 {len(df)} 条（月末 × 股票），实际使用调仓日 {df['g'].nunique()} 个")
    print(f"成本：各档统扣 {COST_ROUND_TRIP:.2%} 双边（与 backtest/screen 一致）")

    # 零轴校验。x{h} = r{h} − b{h} − COST_ROUND_TRIP，而 b{h} **没有**扣成本，
    # 所以全样本均值按构造就该等于 **−COST_ROUND_TRIP**，不是 0。
    # （2026-09-13 第一版这里写成「应 ≈ 0」，是错的：实测 −0.33%，其中 −0.23% 是成本，
    #   剩下 −0.09~−0.12% 疑似来自 _sellable_i 延期卖出与因子 NaN 剔除造成的子集错位。）
    # 用途：读「D3 有 +1.43% 超额」这类**绝对档位**读数时，零点要落在 −0.23% 而不是 0；
    # D1−D10 是两档之差，成本与偏移同时抵消，不受影响。
    for h in HOLDS:
        _mu = df[f"x{h}"].mean()
        print(f"  零轴校验：全样本 x{h} 均值 = {_mu:+.3%}"
              f"   应 = −成本 {COST_ROUND_TRIP:.2%}，"
              f"残余偏差 {_mu + COST_ROUND_TRIP:+.3%}")
    _nan = "、".join(f"{fk} {int((~np.isfinite(df[fk])).sum())} 条"
                     for fk in FACTORS)
    print(f"  因子缺失被剔除：{_nan}（剔除后子集不再与基准同人口，"
          f"这是零轴偏离的可能来源之一）")

    segs = [("全样本", df),
            ("定形期 ≤2019", df[df["date"] <= "2019-12-31"]),
            ("留出期 ≥2020", df[df["date"] >= "2020-01-01"])]

    # (因子, 段, 持有期) -> (点估计, t, p, 调仓日数)，供后面的 Holm 族使用
    stats = {}

    for fk in FACTORS:
        print("\n" + "=" * 78)
        print(f"因子：{FACTOR_LABELS[fk]}")
        print("=" * 78)
        # 分档必须在每段内重算，否则跨段比较的档位口径不同
        for seg_name, seg_df in segs:
            sg = seg_df[np.isfinite(seg_df[fk])]
            sg = sg[sg.groupby("g")[fk].transform("size") >= 50]
            if sg.empty:
                continue
            sg = sg.assign(fd=sg.groupby("g")[fk].transform(
                lambda x: pd.qcut(x.rank(method="first"), 10, labels=False,
                                  duplicates="drop")))
            print(f"\n  ── {seg_name}（{sg['g'].nunique()} 个调仓日）──")
            print(f"  {'档':<6}{'样本':>8}{'成交额中位(万)':>15}", end="")
            for h in HOLDS:
                print(f"{str(h) + '日':>11}", end="")
            print()
            for fd in sorted(sg["fd"].dropna().unique()):
                g_ = sg[sg["fd"] == fd]
                print(f"  D{int(fd) + 1:<5}{len(g_):>8}"
                      f"{g_['amt'].median():>15,.0f}", end="")
                for h in HOLDS:
                    print(f"{g_[f'x{h}'].mean():>11.2%}", end="")
                print()
            # 档间差：逐调仓日算 D1−D10，再对这条日序列做单样本 t（按日聚类）
            for h in HOLDS:
                piv = sg.groupby(["g", "fd"])[f"x{h}"].mean().unstack()
                if 0.0 not in piv.columns or 9.0 not in piv.columns:
                    continue
                sp = (piv[0.0] - piv[9.0]).dropna()
                if len(sp) < 10:
                    continue
                t, p = _t1(sp.to_numpy())
                stats[(fk, seg_name, h)] = (sp.mean(), t, p, len(sp), sp)

    print("\n" + "=" * 78)
    print("档间差 D1−D10（预期为正 = 因子有效）")
    print("=" * 78)
    for name, _ in segs:
        print(f"\n  ── {name} ──")
        for fk in FACTORS:
            line = f"    {fk:<8}"
            for h in HOLDS:
                s = stats.get((fk, name, h))
                if s is None:
                    line += f"   {h}日 --"
                    continue
                line += (f"   {h}日 {s[0]:>7.2%} "
                         f"(t={s[1]:>5.2f} p={s[2]:.4f}"
                         f"{' *' if s[2] < 0.05 else ''})")
            print(line)

    # Holm 步降。族 = 该段内 2 因子 × 3 持有期 = 6 个检验。
    # 全样本与留出期**分开各自成族**（与 v3/v4 的做法一致：留出期单独校正，
    # 不混进全样本族，否则全样本的 6 个检验会稀释留出期的阈值）。
    # 注意：60/120 日持有期与 1 个月调仓周期重叠，p 本身偏乐观，Holm 只解决多重比较，
    # 不解决这个。此表是「通过 Holm」的必要条件，不是充分条件。
    print("\n  ── Holm 步降（族内 m = 2 因子 × 3 持有期 = 6，α=0.05）──")
    for name, _ in segs:
        items = [(fk, h) + stats[(fk, name, h)][:4] for fk in FACTORS
                 for h in HOLDS if (fk, name, h) in stats]
        if not items:
            continue
        m = len(items)
        # items 元素 = (fk, h, mean, t, p, n)，**p 在 index 4**。
        # 2026-09-13 连错两次：先按 x[3]（=t）排，再按 x[5]（=n）排，都不是 p；
        # 后者因各检验的 n 几乎相同，退化成按插入顺序，看起来"有序"但完全不是 p 序，
        # 步降第一个就判失败、后面全被连坐。按 n 排序是这个 bug 最隐蔽的形态。
        items.sort(key=lambda x: x[4])
        print(f"    {name}（m={m}）：")
        still = True
        for i, (fk, h, sp_, t_, p_, n_) in enumerate(items):
            thr = 0.05 / (m - i)
            ok = still and p_ <= thr
            if not ok:
                still = False
            print(f"      {fk:<8}{h:>4}日  {sp_:>7.2%}  p={p_:.4f}  "
                  f"阈值={thr:.4f}  {'✅ 仍显著' if ok else '❌ 未通过'}")

    print("\n    注 1：档间差按调仓日聚类（每月末 1 个观测）。持仓 20/60/120 交易日而"
          "调仓周期为 1 个月，60/120 日档仍有重叠，p 值偏乐观。")
    print("    注 2：D1−D10 是「多空」读数。A 股个股无法卖空，D10 那条腿不可执行；"
          "能不能用只看 D1..D5 各档的绝对超额，见上方分档表。")

    return 0


def cmd_screen(args) -> int:
    import numpy as np
    import pandas as pd

    conn = connect_ro()
    max_price = args.max_price
    min_price = args.min_price

    # 数据截止日与覆盖
    dmax, = conn.execute("SELECT MAX(date) FROM daily").fetchone()
    ncov, = conn.execute("SELECT COUNT(DISTINCT code) FROM daily").fetchone()
    nmeta, = conn.execute("SELECT COUNT(*) FROM stock_meta").fetchone()
    name_of = dict(conn.execute("SELECT code, name FROM stock_meta"))

    # 覆盖状态按实际数字判断，不写死——写死过一版，fetch 跑完后还一直打印
    # 「仍在进行」，会让人以为清单是在残缺数据上算的。
    _cov_note = "已完整" if ncov >= nmeta else f"未完成，缺 {nmeta - ncov} 只"
    print(f"数据截止日: {dmax}  覆盖股票: {ncov}/{nmeta}（fetch {_cov_note}）", flush=True)
    print("加载全市场 + 同类股基准 ...", flush=True)
    all_dates, edges, mkt2_ret, stored = _screen_load(
        conn, max_price, min_price, exclude_st=args.exclude_st)
    print(f"有效股票 {len(stored)}，交易日 {len(all_dates)}", flush=True)

    # 逐股算信号，找当前候选
    # 股东户数一次性载入内存（约 13.8 万行），避免逐股查库 3178 次
    hold_map = {}
    for c_, cut_, ann_, chg_, amv_ in conn.execute(
            "SELECT code, cutoff, ann_date, chg_pct, avg_mv FROM holders"):
        hold_map.setdefault(c_, []).append((cut_, ann_, chg_, amv_))
    print(f"股东户数: {len(hold_map)} 只有记录", flush=True)

    rows = []
    n_s2_hit = n_nohold = 0
    s2_map = {}
    for d in stored:
        comp = _screen_components(d)
        n = d["n"]
        s1 = (comp["c_price"] & comp["c_box"] & comp["c_vol"] & comp["c_dry"])
        s3 = (comp["c_brk"] & comp["c_volbk"] & comp["c_mabull"])
        dates = d["dates"]; rclose = d["rclose"]; size = d["size"]

        # S2 主力建仓代理（股东户数）。无记录的股票 → 全 False，不是「不满足」而是
        # 「无法判定」；报告里用 n_nohold 单独计数，避免把数据缺失读成条件不成立。
        _hr = hold_map.get(d["code"])
        if _hr:
            s2, s2_hold = compute_s2(dates, d["hclose"], _hr)
            s2_map[d["code"]] = s2          # 供单一条件历史证据表使用
            s2_row, s2h_row = s2, s2_hold   # 可判定
        else:
            s2 = s2_hold = np.zeros(n, dtype=bool)
            # 清单里必须传 None 而不是全 False 数组：_screen_row 靠 None 把该列
            # 留空，传 False 会写成 "0"，等于把「无数据」冒充成「条件不成立」。
            s2_row = s2h_row = None
            n_nohold += 1                    # 不写进 s2_map：无法判定 ≠ 不满足
        if s2[n - 1]:
            n_s2_hit += 1

        # 类型1：当前处于底部（阶段1 四条件全真，最后一日）
        if s1[n - 1] and (min_price < rclose[n - 1] < max_price):
            rows.append(_screen_row(d, comp, n - 1, "底部建仓", name_of,
                                    s2_row, s2h_row))

        # 类型2：近15日触发「底部→突破」（A组信号，突破日）
        low_pos = comp["c_price"]
        a_idx, _b, _d2, _dd, _e = _events(
            s1.astype(bool), s3.astype(bool), low_pos.astype(bool),
            args.bottom_win, s2)
        for _o, sig_i in a_idx:
            if sig_i >= n - args.recent:
                if min_price < rclose[sig_i] < max_price:
                    rows.append(_screen_row(d, comp, sig_i, "刚突破", name_of,
                                            s2_row, s2h_row))
    print(f"当前 S2（筹码集中）命中: {n_s2_hit} 只；无股东户数记录: {n_nohold} 只",
          flush=True)

    # 历史证据
    hist = {}
    cond_names = {
        "c_price": "价格分位≤30%", "c_box": "箱体收敛", "c_vol": "波动收缩", "c_dry": "地量",
    }
    for key, label in cond_names.items():
        s = _screen_excess(stored, all_dates, edges, mkt2_ret, key,
                           hold=60, max_price=max_price, min_price=min_price)
        hist[label] = s
    # S2 用预计算数组（量价之外的条件）。缺数据的股票被跳过而非计为 False。
    hist["筹码集中(S2)"] = _screen_excess(
        stored, all_dates, edges, mkt2_ret, "s2", hold=60,
        max_price=max_price, min_price=min_price,
        cond_arrays={"s2": s2_map} if s2_map else None)

    print("\n" + "=" * 78)
    print("历史证据：每个单一条件单独出现时的 60 日前向超额（对同类股基准）")
    print("=" * 78)
    print(f"{'条件':<14}{'事件':>8}{'信号日':>8}{'均值':>10}{'中位':>10}{'胜率':>8}{'t':>8}{'p':>9}")
    for label, s in hist.items():
        if s is None:
            print(f"{label:<14}{'--':>8}")
            continue
        print(f"{label:<14}{s['n_events']:>8}{s['n_days']:>8}{s['mean']:>10.2%}"
              f"{s['median']:>10.2%}{s['win']:>8.1%}{s['t']:>8.2f}{s['p']:>9.4f}")
    print("  注：这些 p 值同样受重叠持有期与幸存者偏差影响，偏乐观，只作参考。")

    # 输出候选
    print("\n" + "=" * 78)
    print(f"当前候选（数据截止 {dmax}，覆盖 {ncov} 只，价格区间 ({min_price}, {max_price})）")
    print("=" * 78)
    if not rows:
        print("  无候选。")
    else:
        print(f"{'代码':<8}{'名称':<10}{'类型':<10}{'信号日':<12}{'价':>8}{'流通市值(亿)':>14}  触发条件")
        for r in rows:
            print(f"{r['code']:<8}{r['name']:<10}{r['type']:<10}{r['sig_date']:<12}"
                  f"{r['price']:>8.2f}{r['float_mkt_cap_yi']:>14.2f}  {r['cond_str']}")

    # 写 CSV
    import csv
    out = args.out or f"data/mainwave_candidates_{datetime.now().strftime('%Y%m%d')}.csv"
    if rows:
        # c_s2 / c_s2_hold 必须列出：DictWriter 的 extrasaction="ignore" 会把
        # _screen_row 产出但未在此声明的列**静默丢弃**（2026-09-13 踩过，
        # 清单文件里看不到筹码集中标记，而终端表格里看得到）。
        # 取值三态：True / False / ""（无股东户数记录，不可判定，不是「不满足」）。
        keys = ["code", "name", "type", "sig_date", "price", "float_mkt_cap_yi",
                "price_pctile", "box_ratio", "vol_pctile", "v20_v250",
                "c_price", "c_box", "c_vol", "c_dry", "c_brk", "c_volbk", "c_mabull",
                "c_s2", "c_s2_hold"]
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in keys})
        print(f"\n候选清单已写出: {out}  (共 {len(rows)} 只)")
    else:
        print(f"\n无候选，未写文件。")

    print(f"\n⚠️ 可信度提示：")
    print("  - 走前验证未发现稳定 edge：阶段1+阶段3 规则对同类股基准的超额在样本外不显著，")
    print("    2024-2026 转负；W2(突破回踩)/W3(建仓背离)/W4(年线金叉) 同样未能通过样本外验证。")
    print("  - 幸存者偏差无法修复：本策略画像（低价+低位+缩量阴跌）正是退市概率最高的群体。")
    print("  - 本清单是「规则命中」结果，不是「推荐买入」；历史上该规则并不跑赢同类股。")
    return 0


def _screen_row(d, comp, i, typ, name_of, s2=None, s2_hold=None):
    """生成一行候选。s2/s2_hold 为该股对齐到 dates 的布尔数组（可为 None）。"""
    def b(x):
        try:
            return bool(x[i])
        except Exception:
            return False
    conds = []
    if b(comp["c_price"]):
        conds.append("价格分位")
    if b(comp["c_box"]):
        conds.append("箱体收敛")
    if b(comp["c_vol"]):
        conds.append("波动收缩")
    if b(comp["c_dry"]):
        conds.append("地量")
    if b(comp["c_brk"]):
        conds.append("突破新高")
    if b(comp["c_volbk"]):
        conds.append("放量")
    if b(comp["c_mabull"]):
        conds.append("均线多头")
    if s2 is not None and b(s2):
        conds.append("筹码集中")
    sz = d["size"][i]
    # s2 无法判定（无股东户数记录）时留空，与「判定为 False」区分开
    _s2v = None if s2 is None else int(b(s2))
    _s2h = None if s2_hold is None else int(b(s2_hold))
    return {
        "code": d["code"], "name": name_of.get(d["code"], "").strip(), "type": typ,
        "sig_date": str(d["dates"][i]), "price": float(d["rclose"][i]),
        "float_mkt_cap_yi": float(sz / 1e8) if sz == sz else None,
        "price_pctile": _scalar(comp["price_pct"], i), "box_ratio": _scalar(comp["box_ratio"], i),
        "vol_pctile": _scalar(comp["vol_pct"], i), "v20_v250": _scalar(comp["v20_v250"], i),
        "c_price": int(b(comp["c_price"])), "c_box": int(b(comp["c_box"])),
        "c_vol": int(b(comp["c_vol"])), "c_dry": int(b(comp["c_dry"])),
        "c_brk": int(b(comp["c_brk"])), "c_volbk": int(b(comp["c_volbk"])),
        "c_mabull": int(b(comp["c_mabull"])),
        "c_s2": _s2v, "c_s2_hold": _s2h,
        "cond_str": " ".join(conds) if conds else "—",
    }


def _scalar(arr, i):
    try:
        v = arr[i]
        return None if v != v else round(float(v), 4)
    except Exception:
        return None


# ---------------------------------------------------------------- main

def main() -> int:
    p = argparse.ArgumentParser(description="主升浪形态有效性验证")
    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("fetch", help="抓全主板日线落 sqlite")
    pf.add_argument("--workers", type=int, default=10,
                    help="并发数(默认10)。实际速率由 THS_MIN_INTERVAL 全局节流兜底")
    pf.add_argument("--limit", type=int, default=0, help="只抓前N只(调试用)")
    pf.add_argument("--force", action="store_true", help="忽略断点，全部重抓")
    pf.set_defaults(func=cmd_fetch)

    ph = sub.add_parser("fetch-holders",
                        help="抓全市场股东户数(按季度)落 holders 表——主力建仓代理")
    ph.add_argument("--start", default="2013-03-31",
                    help="起始季度末(默认2013-03-31，实测更早无数据)")
    ph.add_argument("--end", default=None, help="结束季度末(默认今天)")
    ph.add_argument("--limit", type=int, default=0, help="只抓最近N季(调试用)")
    ph.set_defaults(func=cmd_fetch_holders)

    phd = sub.add_parser("fetch-holders-detail",
                         help="用单股接口逐只回填/补全股东户数（补齐季度接口的系统性缺口）")
    phd.add_argument("--workers", type=int, default=6, help="并发数(默认6)")
    phd.add_argument("--limit", type=int, default=0, help="只抓前N只(调试用)")
    phd.add_argument("--only-missing", action="store_true",
                     help="只补完全无记录的股票")
    phd.add_argument("--force", action="store_true", help="忽略断点，全部重抓")
    phd.set_defaults(func=cmd_fetch_holders_detail)

    ps = sub.add_parser("status", help="查看落盘进度")
    ps.set_defaults(func=cmd_status)

    pm = sub.add_parser("sample", help="抽查个股原始数据")
    pm.add_argument("codes", nargs="+")
    pm.set_defaults(func=cmd_sample)

    pi = sub.add_parser("fetch-index", help="抓基准指数(沪深300/中证全指)")
    pi.set_defaults(func=cmd_fetch_index)

    pb = sub.add_parser("backtest", help="跑三组对照回测")
    pb.add_argument("--limit", type=int, default=0, help="只用前N只(调试)")
    pb.add_argument("--max-price", type=float, default=50.0, help="价格上限(默认50元，0=不限)")
    pb.add_argument("--min-price", type=float, default=0.0,
                    help="价格下限(默认0=不限)。做 2.0/5.0 敏感性：幸存者偏差对本策略"
                         "是**非对称**的——A/B 持有的正是最像面值退市的画像(低价+低位+"
                         "地量+缩量阴跌)，比全市场基准受害更重，故超额也被抬高。"
                         "抬高下限把样本推离退市区，若结论随之下滑，说明结论依赖幸存者偏差")
    pb.add_argument("--bottom-win", type=int, default=BOTTOM_WIN,
                    help=f"阶段1 前置窗口(交易日，默认{BOTTOM_WIN})。做 60/250 双档稳健性对照："
                         "窗口越长越能覆盖「长期横盘后突破」，但对照组 B 的时点也越早")
    pb.add_argument("--out", default="data/mainwave_events.csv", help="事件明细输出路径")
    pb.add_argument("--exclude-st", action="store_true",
                    help="剔除名称含 ST 的风险警示股。理由：ST 股日限 5%%、多数券商限制"
                         "买入、有退市风险，不是同一类可交易标的。⚠️ 按**当前**名称剔除，"
                         "非历史点对点 ST 状态，会略微抬高历史收益（见 _drop_st 注释）")
    pb.set_defaults(func=cmd_backtest)

    psc = sub.add_parser("screen", help="输出当前时点符合条件的候选股票清单")
    psc.add_argument("--max-price", type=float, default=50.0, help="价格上限(默认50元)")
    psc.add_argument("--min-price", type=float, default=0.0, help="价格下限(默认0)")
    psc.add_argument("--bottom-win", type=int, default=BOTTOM_WIN,
                     help=f"阶段1 前置窗口(交易日，默认{BOTTOM_WIN})")
    psc.add_argument("--recent", type=int, default=15,
                     help="「刚突破」候选：突破日距今多少交易日内(默认15)")
    psc.add_argument("--out", default="", help="输出CSV路径(默认 data/mainwave_candidates_YYYYMMDD.csv)")
    psc.add_argument("--exclude-st", action="store_true",
                    help="剔除名称含 ST 的风险警示股（推荐：ST 股不是同一类可交易标的）")
    psc.set_defaults(func=cmd_screen)

    pf = sub.add_parser("factor",
                        help="横截面因子分层检验（短期反转 / 换手率），月末调仓")
    pf.add_argument("--max-price", type=float, default=50.0, help="价格上限(默认50元)")
    pf.add_argument("--min-price", type=float, default=0.0, help="价格下限(默认0)")
    pf.add_argument("--exclude-st", action="store_true",
                    help="剔除名称含 ST 的风险警示股")
    pf.set_defaults(func=cmd_factor)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
