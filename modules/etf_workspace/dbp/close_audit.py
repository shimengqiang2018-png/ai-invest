"""Independent after-close audit. No settlement, trading, acknowledgement or risk writes."""
from datetime import date, timedelta
from decimal import Decimal as D
import fcntl
import json
from pathlib import Path
import sqlite3
from time import sleep
from uuid import uuid4

from tools import feishu_notify
from tools.service_logging import exception_text
from tools.trading_calendar import previous_session, trading_day
from . import account, backup, data, minute_review, paper, risk, scheduler, settlement
from .store import default_runtime, now_cn
from . import diagnostics
from .strategy import checkpoint, feeds, halts, live, quote_evidence as evidence

ARCHIVE = Path("/var/lib/ai-invest-dbp-audit")


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _compare(day, symbol, record, auction, halt):
    """Bypass the fallback chain. Never let the original source corroborate itself."""
    source = record["source"]
    provider = "tencent" if source == "tdx" else "tdx"
    try:
        tape = feeds.minutes(symbol, day, "1500", halt=halt, only=provider)
        _require(tape.source == provider and provider != source, "独立源身份不符")
        bars = {k: tape[k] for k in feeds.SESSION_MINUTES}
        other = feeds.MinuteTape(bars, source=provider, auction=tape.get("0930"))
        comparison = data.compare_prefix(record, other)
        changes = comparison["minutes"].copy()
        anchor = False
        if "0931" in changes:
            # Tencent separates the auction. TDX includes it in the first minute.
            if data.auction_equivalent(day, symbol, auction, record, other):
                anchor = True
                changes.remove("0931")
        return dict(source=provider, bars=bars, auction=tape.get("0930"),
                    auction_equivalent=anchor, differences=changes, prefix=comparison)
    except Exception as exc:
        return dict(source=provider, error=exception_text(exc, 2000))


def _valuation_basis(c, day, close):
    """Rebuild only the opening balances and marks. Never infer orders or decisions."""
    _require(close["valuation_only"] and not close["complete"] and not close["fills"] and not close["orders"]
             and not c.execute("""SELECT 1 FROM daily_plans WHERE plan_date=?
                                  UNION ALL SELECT 1 FROM paper_windows WHERE day=? AND phase!='close'
                                  UNION ALL SELECT 1 FROM paper_fills WHERE trade_date=?
                                  UNION ALL SELECT 1 FROM orders WHERE plan_date=? LIMIT 1""", (day,) * 4).fetchone(),
             "无计划结算存在执行记录或样本异常")
    prior = previous_session(date.fromisoformat(day)).isoformat()
    prices = (settlement.window(c, prior, "close") or {}).get("prices", {})
    peak = c.execute("SELECT peak FROM paper_sessions WHERE day<? ORDER BY day DESC LIMIT 1", (day,)).fetchone()
    return dict(settlement.opening_balance(c, day), prices=prices), peak[0] if peak else account.INITIAL


def _verify_close(c, day, rt, close, start, auction, records):
    settlement.verify_window(c, day, "close")
    if start:
        plan, opening_peak = start["plan"], start["day_start_peak"]
    else:
        plan, opening_peak = _valuation_basis(c, day, close)
    fills = account._rows(c, "paper_fills", day)
    exposed = set(plan["opening"]) | {f["symbol"] for f in fills} | set(close["positions"])
    _require(exposed <= records.keys() and not close.get("minute_fallback"), "缺少完整持仓分钟行情")
    tapes = {}
    for sym, rec in records.items():
        bars = dict(rec["bars"])
        _require(rec["source"] in feeds.VALID_SOURCES and minute_review.digest(rec) == rec["sha256"]
                 and set(bars) == set(feeds.SESSION_MINUTES), f"{sym} 分钟摘要、来源或覆盖异常")
        halt = close.get("halts", {}).get(sym)
        if halt:
            halts.verify(halt, sym, day)
            _require(halt["previous_close"] == plan["prices"][sym], f"{sym} 停牌前收异常")
            if not start or sym in close.get("valuation_halts", ()):
                _require(any(q for t, (_, q) in bars.items() if t > halt["resume"]), f"{sym} 缺复牌成交")
            issuer = halt["evidence"].get("issuer")
            if issuer:
                digest = issuer["pdf_sha256"]
                name = f"{sym}-{digest}.pdf"
                _require(backup.digest(rt/"notice-evidence"/day/name) ==
                         backup.digest(rt/"backups"/("daily-"+day)/name) == digest, "停复牌公告摘要异常")
        raw = dict(bars)
        if rec.get("auction"):
            raw["0930"] = rec["auction"]
        feeds.require_minutes(raw, "1500", halt=halt)
        if sym in exposed:
            _require(close["closing_sources"][sym] and
                     abs(D(str(close["prices"][sym])) - D(str(bars["1500"][0]))) <= D(".00101"),
                     f"{sym} 分钟与日线收盘冲突")
        if sym in auction.get("prints", {}):
            bars["0925"] = auction["prints"][sym]
        tapes[sym] = bars

    prior = [settlement.window(c, day, key) for key in ("open", "followup")]
    if close["valuation_only"]:
        _require(not close["orders"] and not close["fills"] and not close["complete"], "只估值窗口异常")
    if close.get("minute_review"):
        prior_records = dict(zip(("open", "followup"), prior))
        fresh = {s: feeds.MinuteTape(rec["bars"], source=rec["source"], auction=rec.get("auction"))
                 for s, rec in records.items()}
        changes = scheduler.minute_revisions(prior_records, fresh, day=day, auction=auction,
                                             halts_by_symbol=close.get("halts"), unchanged_holdings=not fills)
        review = minute_review.review_close(day, start, auction, prior_records, fresh, changes)
        _require(review and review == close["minute_review"], "分钟差异复核结论无法重现")
    if close["complete"]:
        _require(auction and all(prior) and not prior[0].get("unverified") and not close.get("revised")
                 and not close.get("excluded"), "不完整样本被计入")
    if close.get("valuation_halts"):
        _require(set(close["valuation_halts"]) == scheduler._idle_halt_gap(c, day)
                 and set(close["valuation_halts"]) <= close["halts"].keys()
                 and close["valuation_only"] and not fills, "只估值停复牌证据异常")

    path, peak, worst = paper.trace(plan, tapes, fills, max(account.INITIAL, D(opening_peak)))
    nav = D(close["nav"])
    peak = max(peak, nav)
    dd = risk.drawdown(peak, nav)
    worst = max(worst, dd, *(D(w["worst"]) for w in prior if w and "worst" in w))
    session = c.execute("SELECT * FROM paper_sessions WHERE day=?", (day,)).fetchone()
    snapshot = c.execute("SELECT drawdown FROM account_snapshots WHERE snapshot_date=? AND account_kind='paper'",
                         (day,)).fetchone()
    state = c.execute("SELECT * FROM risk_state WHERE id=1").fetchone()
    _require(json.loads(session["minute_nav"]) == [list(v) for v in path]
             and session["complete"] == close["complete"]
             and D(session["peak"]) == peak == D(close["peak"]) == D(state["peak_nav"])
             and D(session["worst_drawdown"]) == worst == D(close["worst"])
             and D(snapshot[0]) == dd == D(close["drawdown"]) == D(state["last_drawdown"]),
             "净值、回撤或样本标记不符")
    _require(checkpoint.latest(c, rt) == live._load_runtime(rt), "信号检查点不符")
    return dict(marks=len(path), fills=len(fills), nav=str(nav), worst=str(worst), complete=close["complete"])


def inspect(rt, day, folder):
    with backup.readonly(rt / backup.DB) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        start, auction, close = (settlement.window(c, day, k) or {} for k in ("preopen", "auction", "close"))
        _require(close, "缺少收盘结算")
        records = close["evidence"]
        report = _verify_close(c, day, rt, close, start, auction, records)
        report["execution"] = diagnostics.summary(c, day)
        decision_day = c.execute("SELECT max(plan_date) FROM daily_plans WHERE plan_date<=?", (day,)).fetchone()[0]
        report["decision_day"] = decision_day
        issues = [] if start else ["无盘前计划，仅复核估值，执行不可核"]
        if report["execution"]["conflict"]:
            issues.append("执行证据冲突")
        try:
            scheduler._available(c, (date.fromisoformat(day) + timedelta(days=1)).isoformat(), "preopen")
            _require(not c.execute("SELECT manual_paused FROM risk_state WHERE id=1").fetchone()[0], "手动暂停")
        except ValueError:
            issues.append("次日账务准入阻断，请检查待复核、暂停或熔断状态")
        report["observer"] = dict(c.execute("SELECT status,count(*) FROM alert_checks WHERE day=? GROUP BY status",
                                           (day,)))
        report["sources"] = {sym: r["source"] for sym, r in records.items()}
        report["digests"] = {sym: r["sha256"] for sym, r in records.items()}
        report["receipts"] = dict(c.execute("SELECT slot,state FROM paper_alerts WHERE day=?", (day,)))
        report["jobs"] = []
        for at, raw in c.execute(
                "SELECT created_at,detail_json FROM events WHERE plan_date=? AND event_type='task_end' ORDER BY id",
                (day,)):
            item = json.loads(raw)
            if item.get("job") == "close" and not item.get("skipped"):
                report["jobs"].append((at, item["status"], item.get("run_id")))
    if any(state != "accepted" for state in report["receipts"].values()):
        issues.append("飞书业务回执异常")
    if close["valuation_only"] and "review:close" not in report["receipts"]:
        issues.append("缺少只估值复盘回执")
    jobs = report["jobs"]
    if ([s for _, s, _ in jobs] not in (["ok", "duplicate"], ["fail_closed", "ok"])
            or not "15:10" <= jobs[0][0][11:16] <= "15:13"
            or not "15:25" <= jobs[1][0][11:16] <= "15:28"
            or len({run_id for _, _, run_id in jobs if run_id}) != 2):
        issues.append("收盘调度或判重异常")
    with evidence.archive(folder / "quotes"), feeds.time_budget(65):
        results = feeds.parallel({sym: (_compare, day, sym, rec, auction, close.get("halts", {}).get(sym))
                                  for sym, rec in records.items()})
    report["comparisons"] = results
    for sym, check in results.items():
        if check.get("error"):
            issues.append(f"{sym} {check['source']} 独立分钟源未通过")
        elif check["differences"]:
            stamps = check["differences"]
            issues.append(f"{sym} 量价差异 {len(stamps)} 分钟，首处 {stamps[0]}")
    try:
        restored = backup.verify(rt / "backups" / ("daily-" + day))
        _require(restored["decision_day"] == decision_day and restored["ledger"] == backup.ledger(rt / backup.DB),
                 "日备与生产业务表不一致")
        report["backup"] = "verified"
    except Exception as exc:
        report["backup"] = exception_text(exc)
        issues.append("日备隔离恢复或业务表校验失败")
    return dict(report, issues=issues)


def _notify(state, path, kind, message, send):
    # Persist intent first. An interrupted send has unknown delivery, never retry it blindly.
    delivery = path.parent / state["attempt"] / "delivery.json"
    attempts = []
    for delay in (0, 8, 20):
        if delay:
            sleep(delay)
        state[kind] = "sending"
        evidence.save(path, state)
        detail = dict(at=now_cn().isoformat())
        try:
            response = send(message)
            if not isinstance(response, dict) or type(response.get("errcode")) is not int:
                raise feishu_notify.DeliveryUnknown("飞书回执格式异常")
            if response["errcode"]:
                raise RuntimeError(f"飞书返回码 {response['errcode']}")
        except feishu_notify.DeliveryUnknown as error:
            state[kind] = "unknown"
            detail["reason"] = exception_text(error)
        except (RuntimeError, ValueError) as error:
            state[kind] = "rejected"
            detail["reason"] = exception_text(error)
        except Exception as error:
            state[kind] = "unknown"
            detail["reason"] = type(error).__name__
        else:
            state[kind] = "accepted"
        evidence.save(path, state)
        attempts.append(dict(detail, status=state[kind]))
        evidence.save(delivery, dict(kind=kind, status=state[kind], attempts=attempts))
        if state[kind] != "rejected":
            return


def run(rt, root, now, send):
    day = now.date().isoformat()
    if not trading_day(now.date()) or now.strftime("%H%M") < "1530":
        return "not_due"
    folder = root / day
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = folder / "state.json"
        state = json.loads(path.read_text()) if path.exists() else dict(day=day)
        _require(state["day"] == day, "复核日期不符")
        if state.get("done"):
            return "already_verified"
        attempt = folder / (now.strftime("%H%M%S") + "-" + uuid4().hex)
        attempt.mkdir(mode=0o700)
        try:
            report = inspect(rt, day, attempt)
        except Exception as exc:
            report = dict(issues=["收盘账务或证据校验失败"], error=exception_text(exc, 1500))
        report.update(day=day, at=now.isoformat(), release=Path.cwd().resolve().name)
        evidence.save(attempt / "result.json", report)
        issues = report["issues"]
        state.update(at=now.isoformat(), attempt=attempt.name, issues=issues)
        evidence.save(path, state)
        if issues:
            if state.get("alert") in (None, "rejected"):
                message = f"【运维】DBP {day} 收盘复核异常\n" + "\n".join(issues)[:1800]
                message += "\n请核对服务器复核记录。仅检查，未更改账本或风控。"
                _notify(state, path, "alert", message, send)
        elif state.get("alert") == "accepted" and state.get("recovery") in (None, "rejected"):
            n = len(report["comparisons"])
            message = (f"【运维】DBP {day} 收盘复核恢复\n"
                       f"{now:%H:%M} 已核验 {n} 只标的、{n * len(feeds.SESSION_MINUTES)} 根分钟行情。"
                       f"净值 {report['nav']} 元，{report['marks']} 个净值点与账本一致，日备恢复通过。")
            if not report["complete"]:
                message += "\n当日仍保留不完整样本标记。"
            message += "\n未补单、未改账或解除风控。"
            _notify(state, path, "recovery", message, send)
        if any(state.get(k) in ("sending", "unknown", "rejected") for k in ("alert", "recovery")):
            raise RuntimeError("飞书未受理或回执不明，检查复核状态文件")
        state["done"] = not issues
        evidence.save(path, state)
        return "retry_pending" if issues else "verified"


if __name__ == "__main__":
    print(run(default_runtime(), ARCHIVE, now_cn(), feishu_notify.send_text))
