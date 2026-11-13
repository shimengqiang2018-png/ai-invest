#!/usr/bin/env python3
"""主升浪形态走前验证（walk-forward）研究脚本。

目的：在「底部 + 主力建仓 + 即将主升浪」这一原始需求的邻域内，用走前验证
（2014-2019 定形、2020-2026 只跑一次）检验 4 个预先注册的信号定义是否存在
对「同类股基准」的稳定超额。

4 个变体（全部 a priori 固定参数，不做网格搜索）：
  W1  基准参考：底部信号 → 60日内放量突破，买突破日次日（复现既有结论，做 sanity check）
  W2  突破回踩：放量突破后 30 日内回踩原阻力位且守住（≥0.97×阻力），买回踩日次日
  W3  建仓背离：价格处 750 日 30% 分位以下 + 60日价格不涨 + 60日OBV上升 + 量能温和放大
  W4  250日均线首次金叉：长期(≥120日)在年线下方后首次站上，放量，买次日

口径与 mainwave_backtest.cmd_backtest 完全一致：
  信号日 T → T+1 开盘买入（hfq）→ 持有 h 日开盘卖出；卖出端跌停顺延；
  价格过滤用 raw；同类股基准 = 同日、同价位(<max_price)、同流通市值十分档等权。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mainwave_backtest as mb  # noqa: E402

HOLDS = mb.HOLDS
MAX_PRICE = 50.0
MIN_PRICE = 0.0
IS_END = "2019-12-31"     # 走前验证：样本内终点
OOS_START = "2020-01-01"  # 样本外起点


# ---------------------------------------------------------------- 加载 + 基准

def load_universe(conn, max_price, min_price, limit=0):
    codes = [r[0] for r in conn.execute(
        "SELECT DISTINCT code FROM daily WHERE adjust='hfq' ORDER BY code")]
    if limit:
        codes = codes[:limit]
    all_dates = np.array([r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM daily WHERE adjust='hfq' ORDER BY date")])
    nd = len(all_dates)
    pool_pos, pool_size = [], []
    pool_ret = {h: [] for h in HOLDS}
    stored = []

    t0 = time.time()
    for ci, code in enumerate(codes):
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

        stored.append({
            "code": code,
            "dates": hfq["date"].to_numpy(),
            "hopen": hopen,
            "hhigh": hfq["high"].to_numpy(dtype=float),
            "hlow": hfq["low"].to_numpy(dtype=float),
            "hclose": hfq["close"].to_numpy(dtype=float),
            "hvol": hfq["volume"].to_numpy(dtype=float),
            "ropen": raw["open"].to_numpy(dtype=float),
            "rclose": rclose,
            "size": size,
            "pos": pos,
            "n": n,
        })
        if (ci + 1) % 400 == 0:
            print(f"  加载 {ci+1}/{len(codes)}  {time.time()-t0:.0f}s", flush=True)

    # 同类股基准：按日流通市值十分档等权（与 cmd_backtest 相同实现）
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
    return all_dates, edges, mkt2_ret, stored, codes


# ---------------------------------------------------------------- 信号定义

def sig_w1(d):
    """W1 基准：底部 → 60日内放量突破，买突破日。"""
    df = pd.DataFrame({"close": d["hclose"], "high": d["hhigh"],
                       "low": d["hlow"], "volume": d["hvol"]})
    s1, s3, low_pos = mb.compute_signals(df)
    a, _b, _d2, _d = mb._events(s1, s3, low_pos, mb.BOTTOM_WIN)
    return [s for _o, s in a]


def sig_w2(d):
    """W2 突破回踩：放量突破后 30 日内回踩原阻力位且守住，买回踩日。"""
    c, l, v = d["hclose"], d["hlow"], d["hvol"]
    n = len(c)
    cS = pd.Series(c)
    vS = pd.Series(v)
    hh = cS.rolling(120, min_periods=120).max().shift(1)          # 阻力位（不含当日）
    v20 = vS.rolling(20, min_periods=20).mean().shift(1)
    ma60 = cS.rolling(60).mean()
    breakout = ((cS > hh) & (vS > 1.8 * v20) & (cS > ma60)).to_numpy()
    res = hh.to_numpy()
    bdays = np.where(breakout)[0]
    out = set()
    for b in bdays:
        rl = res[b]
        if not np.isfinite(rl) or rl <= 0:
            continue
        for r in range(b + 1, min(b + 31, n)):
            if cS.iloc[r] <= rl and l[r] >= rl * 0.97:
                out.add(r)
                break
    return sorted(out)


def sig_w3(d):
    """W3 建仓背离：低位 + 价格不涨 + OBV上升 + 量能温和放大。"""
    c, v = d["hclose"], d["hvol"]
    cS = pd.Series(c)
    vS = pd.Series(v)
    price_rank = cS.rolling(750, min_periods=750).rank(pct=True)
    ret60 = cS.pct_change(60)
    sign = np.sign(np.diff(c, prepend=c[0]))
    obv = np.cumsum(sign * v)
    obv_chg60 = pd.Series(obv) - pd.Series(obv).shift(60)
    v20 = vS.rolling(20, min_periods=20).mean()
    v40prev = vS.rolling(40, min_periods=40).mean().shift(20)
    cond = ((price_rank <= 0.30) & (ret60 <= 0) & (obv_chg60 > 0)
            & (v20 >= v40prev)).fillna(False).to_numpy()
    idx = np.where(cond[1:] & ~cond[:-1])[0] + 1
    return list(idx)


def sig_w4(d):
    """W4 年线首次金叉：长期(≥120日)年线下方后首次站上，放量确认。"""
    c, v = d["hclose"], d["hvol"]
    cS = pd.Series(c)
    vS = pd.Series(v)
    ma250 = cS.rolling(250, min_periods=250).mean()
    below = (cS <= ma250)
    above_today = (cS > ma250)
    cross = (above_today & below.shift(1)).fillna(False)
    streak = below.groupby((~below).cumsum()).cumcount() + 1
    long_down = (streak.shift(1) >= 120)
    v20 = vS.rolling(20, min_periods=20).mean().shift(1)
    volok = (vS > 1.2 * v20)
    cond = (cross & long_down & volok).fillna(False).to_numpy()
    return list(np.where(cond)[0])


VARIANTS = [("W1", sig_w1), ("W2", sig_w2), ("W3", sig_w3), ("W4", sig_w4)]


# ---------------------------------------------------------------- 评估

def evaluate(name, sigfn, stored, all_dates, edges, mkt2_ret, max_price, min_price):
    recs = []
    for d in stored:
        idxs = sigfn(d)
        if not idxs:
            continue
        rclose, ropen = d["rclose"], d["ropen"]
        hopen, size, dates, n = d["hopen"], d["size"], d["dates"], d["n"]
        for i in idxs:
            if i >= n or i < 0:
                continue
            if not (min_price < rclose[i] < max_price):
                continue
            buy_i = i + 1
            if buy_i >= n:
                continue
            if rclose[i] > 0 and (ropen[buy_i] / rclose[i] - 1.0) >= 0.095:
                continue
            rec = {"sig_date": dates[i], "size": size[i]}
            ok = True
            for h in HOLDS:
                si = buy_i + h
                if si >= n:
                    ok = False
                    break
                si_s = mb._sellable_i(ropen, rclose, si)
                if si_s is None:
                    ok = False
                    break
                rec[f"ret{h}"] = hopen[si_s] / hopen[buy_i] - 1.0
            if ok:
                recs.append(rec)
    ev = pd.DataFrame(recs)
    if len(ev) == 0:
        return ev
    pos = np.searchsorted(all_dates, ev["sig_date"].to_numpy())
    sz = ev["size"].to_numpy(dtype=float)
    e = edges[pos]
    bad = ~np.isfinite(e).all(axis=1) | ~np.isfinite(sz)
    dec = np.where(bad, -1, (e < sz[:, None]).sum(axis=1))
    ev["pos"] = pos
    for h in HOLDS:
        v = np.full(len(ev), np.nan)
        okm = dec >= 0
        v[okm] = mkt2_ret[h][pos[okm], dec[okm]]
        ev[f"cm{h}"] = v
        ev[f"ex{h}"] = ev[f"ret{h}"] - v
    return ev


def _seg(ev, h):
    x = ev[f"ex{h}"].dropna()
    return len(x), x.mean() if len(x) else np.nan


def _cluster_t(ev, h):
    g = ev.groupby("sig_date")[f"ex{h}"].mean().dropna()
    if len(g) < 10:
        return len(g), np.nan, np.nan
    return len(g), g.mean(), mb._t1(g.to_numpy())[1]


def _cluster_stats(ev, h):
    g = ev.groupby("sig_date")[f"ex{h}"].mean().dropna()
    if len(g) < 10:
        return None
    return {"n": len(g), "mean": g.mean(), "median": g.median(),
            "win": (g > 0).mean(), "p": mb._t1(g.to_numpy())[1]}


def run(args):
    conn = mb.connect_ro()
    print(f"加载股票池与同类股基准 (max_price={args.max_price}, min_price={args.min_price}) ...",
          flush=True)
    all_dates, edges, mkt2_ret, stored, codes = load_universe(
        conn, args.max_price, args.min_price, args.limit)
    print(f"有效股票 {len(stored)}/{len(codes)}，交易日 {len(all_dates)}", flush=True)

    variants = [v for v in VARIANTS if not args.only or v[0] == args.only]
    oos_pvals = []
    for name, sigfn in variants:
        print(f"\n{'=' * 72}\n{name}\n{'=' * 72}", flush=True)
        ev = evaluate(name, sigfn, stored, all_dates, edges, mkt2_ret,
                      args.max_price, args.min_price)
        if len(ev) == 0:
            print("  无事件")
            continue
        is_ = ev[ev["sig_date"] <= IS_END]
        oos = ev[ev["sig_date"] >= OOS_START]
        print(f"  事件 {len(ev)}  (IS {len(is_)} / OOS {len(oos)})  "
              f"日期 {ev['sig_date'].min()} ~ {ev['sig_date'].max()}")
        for label, sub in (("IS ", is_), ("OOS", oos)):
            cells = []
            for h in HOLDS:
                s = _cluster_stats(sub, h)
                if s is None:
                    cells.append(f"{h}日:样本不足")
                    continue
                cells.append(f"{h}日:d={s['n']} 均值{s['mean']:+.2%} 中位{s['median']:+.2%} "
                             f"胜率{s['win']:.0%} p={s['p']:.3f}")
                if label == "OOS" and s["p"] == s["p"]:
                    oos_pvals.append((f"{name} {h}日", s["p"]))
            print(f"  {label} | " + " | ".join(cells))
        # OOS 分段：2020-2023 / 2024-2026
        segs = [("2020-2023", "2020-01-01", "2023-12-31"),
                ("2024-2026", "2024-01-01", "2026-12-31")]
        for sname, d0, d1 in segs:
            sub = ev[(ev["sig_date"] >= d0) & (ev["sig_date"] <= d1)]
            cells = []
            for h in HOLDS:
                s = _cluster_stats(sub, h)
                cells.append(f"{h}日:{s['mean']:+.2%}(p={s['p']:.2f})" if s else f"{h}日:--")
            print(f"     [{sname}] " + " | ".join(cells))

    print(f"\n{'=' * 72}\nHolm 校正（OOS 超额 p 值族，m={len(oos_pvals)}）\n{'=' * 72}")
    mb._holm(oos_pvals)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--max-price", type=float, default=MAX_PRICE)
    p.add_argument("--min-price", type=float, default=MIN_PRICE)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--only", default="", help="只跑某个变体，如 W3")
    args = p.parse_args()
    run(args)
