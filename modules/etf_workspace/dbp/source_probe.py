"""One-shot, read-only DBP source diagnostics. Run in the scheduler's service environment.

No notifications, trading jobs or production cache writes. Use the next decision date
whose US and domestic input sessions have already closed. Output is JSON Lines.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import Request, getproxies, urlopen

from modules.etf_workspace import etf_session_notices as notices
from modules.etf_workspace.dbp import backup, prefetch, settlement, store
from modules.etf_workspace.dbp.strategy import alternates, feeds, halts, issuer, live, tdx
from tools.service_logging import exception_text
from tools.trading_calendar import previous_session, trading_day


_output = Lock()


def emit(**fields):
    with _output:
        print(json.dumps(fields, ensure_ascii=False, allow_nan=False), flush=True)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check(name, call, *args, timeout=10):
    started = monotonic()
    try:
        with feeds.time_budget(timeout):
            result = call(*args)
        status, detail = "pass", result
    except Exception as exc:
        status, detail = "fail", exception_text(exc, 220)
    emit(check=name, status=status, ms=round((monotonic() - started) * 1000), detail=detail)
    return status == "pass"


def batch(jobs):
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda job: check(*job), jobs))
    return all(results)


def pinned(host):
    # Use the production URL builders and parsers, with exactly one HTTP attempt.
    def read(urls, parse):
        url, = [u for u in urls if urlsplit(u).hostname == host]
        data = parse(feeds._fetch_single(url))
        require(data, "空响应")
        return data
    return patch.object(feeds, "read_first", read)


def cold(runtime, day):
    result = prefetch.fetch(store.Store(runtime), day)
    return {k: [v["source"], v["latest"]] for k, v in result["latest"].items()}


def market(runtime, day):
    # The engine works only on an isolated snapshot, never committing the staged decision.
    staged = {}
    view = live.market(day, runtime, staged=staged)
    require(staged.get("decision_day") == day, "已有冻结计划，未重新获取盘前数据")
    require(view["asof"] == previous_session(date.fromisoformat(day)).isoformat()
            and set(view["prices"]) == set(feeds.POOL), "盘前输入日期或标的覆盖错误")
    return dict(asof=view["asof"], symbols=len(view["prices"]), daily=Counter(view["daily_sources"].values()))


def index_history(symbol, expected, history, host):
    rows = feeds.official_index(symbol, expected, host, feeds._fetch_single)
    require(expected in rows, "官方历史缺少目标收盘")
    tail = sorted(rows)[-21:]
    require(len(tail) == 21 and feeds._us_continuous(tail), "指数近期交易日断档")
    if symbol in history:
        require(rows == history[symbol], "两个 CBOE 入口历史不一致")
    history[symbol] = rows
    return max(rows)


def term(expected, history):
    raw = feeds._fetch_single(alternates.VIXTERM)
    for s in alternates.TENORS:
        prior = history[s][feeds.prior_us_session(expected)]
        close = alternates.term_close(s, expected, prior, raw)
        require(close == history[s][expected], s + " 与官方收盘冲突")
    return dict(day=expected, symbols=sorted(alternates.TENORS), upstream="Yahoo Finance")


def sina_extension(s, expected, series):
    tail = alternates.sina_etf(s, expected, series[s])
    ticker = {"QQQ": "usQQQ.OQ", "SPY": "usSPY.AM"}[s]
    primary = feeds._tencent_daily(ticker, "qfq")
    require(all(primary[d][0] == px for d, px in tail.items()), "腾讯复权与新浪接续区间冲突")
    return dict(start=min(tail), end=max(tail), count=len(tail))


def failover(runtime, day):
    """Drop first-choice providers and verify a *new* acquisition, including the staged plan."""
    require(not feeds._overseas_cache_path(day).exists(), "切源测试缓存非空")
    get = feeds._fetch_once
    def inject(url):
        if urlsplit(url).hostname == feeds.CBOE_HOSTS[0]:
            raise TimeoutError("probe: CBOE primary offline")
        return get(url)

    with (patch.object(feeds, "_fetch_once", inject),
          patch.object(feeds, "_tencent_daily", side_effect=TimeoutError("probe: Tencent offline")),
          patch.object(feeds, "_sina_fx", side_effect=TimeoutError("probe: Sina FX offline"))):
        coverage = cold(runtime, day)
    for s in ("VIX", "VIX3M", "VIX9D", "VXN"):
        require(coverage[s][0] == "CBOE", s + " 第二官方入口未通过")
    for s in ("QQQ", "SPY"):
        require(coverage[s][0] == "Sina post-action", s + " 新浪衔接未通过")
    for s in feeds.FX_LAGS:
        require(coverage[s][0].startswith("ECB"), s + " ECB 未通过")
    return dict(inputs=coverage, staged=market(runtime, day))


def bridge(symbol, expected, history):
    # Exclude today's close so CNBC must provide it, and validate against CBOE.
    rows = history.get(symbol, {})
    prior = {d: v for d, v in rows.items() if d < expected}
    if not prior:
        feeds._fetch_single("https://www.cnbc.com/quotes/." + symbol)
        raise ValueError("CNBC 可达，缺 CBOE 前收，无法核验")
    price = feeds.vix_close(prior, expected, read=feeds._fetch_single, symbol=symbol)
    require(abs(price - rows[expected]) <= .00001, "CNBC 与 CBOE 收盘冲突")
    return expected


def fx(day, name, load, *args):
    rows = load(*args)
    cutoff, used = feeds._fx_window(day, name, rows)
    return dict(cutoff=cutoff, latest=used[-1][0], count=len(used))


def equity(symbol, expected, tencent=False):
    if tencent:
        ticker = {"QQQ": "usQQQ.OQ", "SPY": "usSPY.AM"}[symbol]
        rows = feeds._tencent_daily(ticker, "qfq")
    else:
        rows = feeds.yahoo(symbol)
    rows = feeds._us_sessions(rows)
    require(expected in rows and len(rows) >= 21, "缺少最新收盘或历史不足")
    if symbol in ("QQQ", "SPY"):
        require(feeds._us_continuous(rows), "美股日线断档")
    return max(rows)


def overseas(day, series):
    expected = feeds.prior_us_session(day)
    indexes = ("VIX", "VIX3M", "VIX9D", "VXN")
    history = {}
    checks = [batch([(host+"/"+s, index_history, s, expected, history, host) for s in indexes])
              for host in feeds.CBOE_HOSTS]
    checks.append(check("VIXTerm/Yahoo", term, expected, history))
    checks.append(batch([("Sina/"+s, sina_extension, s, expected, series) for s in ("QQQ", "SPY")]))
    checks.append(batch([("CNBC/" + s, bridge, s, expected, history) for s in indexes]))
    eur, cny = "DEXUSEU", "CNY=X"
    checks.append(batch([
        ("Sina/EURUSD", fx, day, eur, feeds._sina_fx, eur, day),
        ("Sina/USDCNY", fx, day, cny, feeds._sina_fx, cny, day),
        ("ECB/USD", fx, day, eur, feeds.ecb, "USD"),
        ("ECB/cross", fx, day, cny, feeds._ecb_cross),
        ("ECB-XML/USD", fx, day, eur, feeds._ecb_reference_rates, eur),
        ("ECB-XML/cross", fx, day, cny, feeds._ecb_reference_rates, cny),
        ("FRED/EURUSD", fx, day, eur, feeds._fred_eur),
    ]))
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        with pinned(host):
            jobs = [(host+"/"+s, equity, s, expected) for s in ("QQQ", "SPY", *("^"+s for s in indexes))]
            checks.append(batch(jobs + [(host+"/"+cny, fx, day, cny, feeds.yahoo, cny)]))
    for base in feeds.TENCENT_BASES:
        host = urlsplit(base).hostname
        with pinned(host):
            checks.append(batch([(host+"/"+s, equity, s, expected, True) for s in ("QQQ", "SPY")]))
    return all(checks)


def station(host, day):
    symbol, exchange = tdx._symbol_info("510300")
    rows = host.run(lambda c: tdx._daily_from_client(c, symbol, exchange, False),
                    tdx._timeout(), tdx._cooldown_seconds())
    return max(tdx._validated_daily_rows(rows, [day]))


def daily(source, symbol, kind, day):
    load = {"tdx": feeds._tdx_daily, "sina": feeds._sina_daily_source, "tencent": feeds._tencent_daily}
    data = feeds._valid_daily(source, load[source](symbol, kind), [day])
    return [data.source, max(data)]


def minute(source, symbol, day, halt):
    rows = feeds.minutes(symbol, day, "1500", halt=halt, only=source)
    require(rows.source == source, "发生切源")
    return sum(t in rows for t in feeds.SESSION_MINUTES)


def quote(day):
    url = "https://qt.gtimg.cn/q=" + ",".join(map(feeds.code, feeds.POOL))
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=feeds.remaining(6)) as res:
        raw = res.read(1_000_000).decode("gbk", "replace")
    stamps = {}
    for line in raw.split(";"):
        if '"' in line:
            fields = line.split('"')[1].split("~")
            if len(fields) > 30 and fields[2] in feeds.POOL:
                feeds.positive(fields[3])
                stamps[fields[2]] = datetime.strptime(fields[30], "%Y%m%d%H%M%S").date().isoformat()
    require(set(stamps) == set(feeds.POOL) and min(stamps.values()) >= day, "实时报价覆盖或日期不符")
    return dict(symbols=len(stamps), dates=sorted(set(stamps.values())), auction="not_checked")


def halt_input(symbol, day, proof):
    prior = previous_session(date.fromisoformat(day)).isoformat()
    price = feeds.tencent(symbol, "", (prior,))[prior][0]
    halt = dict(symbol=symbol, day=day, resume="1030", evidence=proof, previous_close=price)
    halts.verify(halt, symbol, day)
    return halt


def replay_minute(source, symbol, day, proof):
    """Today's download may explain an old tape, never certify a live observation."""
    return minute(source, symbol, day, halt_input(symbol, day, proof))


def domestic(runtime, day, recent):
    with backup.readonly(runtime / backup.DB) as c:
        close = settlement.window(c, day, "close") or {}
    proofs = close.get("halts", {}).copy()
    # A non-held suspended ETF may have a prefetch proof but no closing ledger entry.
    for symbol in halts.SUPPORTED - proofs.keys():
        for p in sorted((runtime/"notice-evidence"/day).glob(symbol+"-*.json"), reverse=True):
            record = json.loads(p.read_text())
            trace = record["record"]
            if trace.get("status") == "verified" and notices.content_hash(trace) == record["sha256"]:
                with feeds.time_budget(15):
                    proofs[symbol] = halt_input(symbol, day, trace["proof"])
                break
    checks = [check("qt.gtimg.cn/snapshot", quote, day)]
    if "tdx" in feeds.source_order():
        checks.append(batch([(f"TDX/station-{i}", station, host, day)
                             for i, host in enumerate(tdx._get_pool().hosts, 1)]))
    for source in feeds.source_order():
        jobs = []
        for s in feeds.POOL:
            for kind in ("", "qfq"):
                jobs.append((f"{source}/{s}/{kind or 'raw'}", daily, source, s, kind, day))
            jobs.append((f"{source}/{s}/minute", minute, source, s, day, proofs.get(s)))
        checks.append(batch(jobs))
        # Keep the original result in the acceptance decision, even if replay succeeds.
        for symbol in recent.keys() - proofs.keys():
            proof = recent[symbol]
            if proof["verified_session_date"] == day:
                check(f"replay/{symbol}/{source}", replay_minute, source, symbol, day, proof)
    if "tencent" in feeds.source_order():
        for base in feeds.TENCENT_BASES:
            host = urlsplit(base).hostname
            with pinned(host):
                checks.append(batch([(host+"/daily", daily, "tencent", "510300", "", day),
                                     (host+"/minute", minute, "tencent", "510300", day, None)]))
    return all(checks)


def announcement(symbol, day, proofs):
    listing = notices.read_json(notices.LIST_URL.format(code=symbol), timeout=feeds.remaining(2))
    rows = [r for r in listing["Data"] if r["FUNDCODE"] == symbol
            and "停" in r["TITLE"] and "牌" in r["TITLE"] and r["PUBLISHDATE"][:10] <= day]
    require(rows, "近期列表没有停牌样本")
    target = max(r["PUBLISHDATE"][:10] for r in rows)
    row, = [r for r in rows if r["PUBLISHDATE"][:10] == target]
    code = row["ID"]
    require(re.fullmatch(r"AN\d{10,30}", code), "公告编号异常")
    texts = []
    for template in (notices.TEXT_URL, notices.FUND_TEXT_URL):
        payload = notices.read_json(template.format(identifier=code), timeout=feeds.remaining(2))
        require(payload["data"]["art_code"] == code, "公告编号不匹配")
        texts.append(payload["data"]["notice_content"])
    require(texts[0] == texts[1] and texts[0], "公告正文不一致")
    proof, reason = notices.extract_evidence(feeds.code(symbol), date.fromisoformat(target), store.now_cn(),
                                              payload, code, confirm_issuer=issuer.confirm)
    require(proof, reason)
    proofs[symbol] = dict(proof, list_sha256=notices.content_hash(listing),
                          verified_session_source=proof["text_source_url"])
    return dict(day=target, published=proof["published_at"], source=proof.get("identity_source", "vendor"))


def alternate(proofs):
    proof = proofs["159941"]
    day = proof["verified_session_date"]
    url = issuer._cninfo_url(day)
    document = issuer._normalize(issuer._extract(issuer._read(url)))
    require(hashlib.sha256(document.encode()).hexdigest() == proof["issuer"]["text_sha256"],
            "巨潮与广发 PDF 正文不一致")
    return day


def run(day):
    target = date.fromisoformat(day)
    require(trading_day(target), "目标日未开市")
    prior = previous_session(target).isoformat()
    runtime = store.default_runtime()
    emit(at=store.now_cn().isoformat(), release=Path.cwd().resolve().name, uid=os.getuid(),
         day=day, domestic_asof=prior, us_asof=feeds.prior_us_session(day),
         proxy_types=sorted(getproxies()), order=feeds.source_order(), minute=os.getenv(feeds.MINUTE_ORDER_ENV))
    with TemporaryDirectory() as tmp, patch.dict(os.environ, ETF_DBP_RUNTIME=tmp):
        scratch = Path(tmp)
        with backup.readonly(runtime / backup.DB) as src, closing(sqlite3.connect(scratch / backup.DB)) as dst:
            src.backup(dst)
        if (runtime / backup.STATE).is_file():
            shutil.copyfile(runtime / backup.STATE, scratch / backup.STATE)
        primary = check("prefetch/cold", cold, scratch, day, timeout=100)
        plan = check("market/staged", market, scratch, day, timeout=100)
        series = live.seed(scratch, ledger_only=True)["series"]
        with TemporaryDirectory() as folder, patch.dict(os.environ, ETF_DBP_RUNTIME=folder):
            isolated = Path(folder)
            with backup.readonly(runtime / backup.DB) as src, closing(sqlite3.connect(isolated / backup.DB)) as dst:
                src.backup(dst)
            fallback = check("prefetch/failover", failover, isolated, day, timeout=100)
        providers = overseas(day, series)
        proofs = {}
        evidence = batch([("notice/"+s, announcement, s, prior, proofs) for s in sorted(halts.SUPPORTED)])
        if hasattr(issuer, "_cninfo_url"):
            evidence = check("notice/CNINFO", alternate, proofs) and evidence
        local = domestic(runtime, prior, proofs)
        emit(finished=store.now_cn().isoformat(), cold=primary, market=plan,
             failover=fallback, overseas_all=providers, domestic_all=local, notices=evidence)
        return 2 if not (primary and plan) else int(not (fallback and providers and local and evidence))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, help="目标决策日 YYYY-MM-DD，使用已收盘数据")
    raise SystemExit(run(parser.parse_args().day))
