"""Observe verified DBP paper windows. Never modify plans, holdings or fills."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from time import monotonic, sleep
from uuid import uuid4

from tools import feishu_notify
from tools.service_logging import exception_text
from tools.trading_calendar import trading_day
from . import audit, data, paper, risk
from .store import Store, now_cn
from .scheduler import TIMES, minute_revisions
from .settlement import evidence_conflict, receipt_key
from .strategy import execution, live

SWITCH = "ETF_DBP_PAPER_ALERTS"


QUOTE_WAIT_SECONDS = 3
MINUTES = tuple(f"{m // 60:02d}{m % 60:02d}" for m in range(9 * 60 + 33, 11 * 60 + 31))
# Each committed window owns the receipts from the preceding observation interval.
RECEIPT_SLOTS = {
    "open": ("auction", "auction"),
    "followup": (MINUTES[0], "1032"),
    "close": ("1033", MINUTES[-1]),
}


def slot_for(now):
    t = now.strftime("%H%M")
    if t in MINUTES and now.second >= QUOTE_WAIT_SECONDS:
        return t
    for slot in ("preopen", "auction", "close"):
        low, high = TIMES[slot]
        if low <= t <= high:
            return slot
    return None


def _poll_delay(now, previous_slot, completed):
    """Wake on the next slot boundary without polling completed observations every second."""
    if slot_for(now) != previous_slot:
        return 0
    seconds = now.second + now.microsecond / 1_000_000
    if now.strftime("%H%M") in MINUTES:
        if seconds < QUOTE_WAIT_SECONDS:
            return QUOTE_WAIT_SECONDS - seconds
        if completed:
            return 60 - seconds
    return min(1 if previous_slot else 10, 60 - seconds)


def valid(conn, day, slot):
    if slot.startswith("review:"):
        return conn.execute(
            "SELECT 1 FROM paper_windows WHERE day=? AND phase=?", (day, slot.split(":")[1])
        ).fetchone() is not None
    row = conn.execute(
        """SELECT p.status,p.strategy_version,r.paused,r.breaker_active,r.pending_reconcile
           FROM daily_plans p JOIN risk_state r ON r.id=1 WHERE p.plan_date=?""",
        (day,),
    ).fetchone()
    return bool(row and row[0] == "paper" and row[1] == live.VERSION and not any(row[2:]))


def snapshot(conn, day, slot):
    windows = {}
    for phase, payload, created in conn.execute(
        "SELECT phase,payload,created_at FROM paper_windows WHERE day=?", (day,)
    ):
        windows[phase] = json.loads(payload)
        windows[phase]["created_at"] = datetime.fromisoformat(created)
    start = windows.get("preopen")
    if not start or start["plan"]["signal_source"] != live.SOURCE:
        raise ValueError("缺少已核验的盘前信号")
    return windows


def changes(plan):
    lines = []
    for s in sorted(set(plan["opening"]) | set(plan["wanted"])):
        delta = plan["wanted"].get(s, 0) - plan["opening"].get(s, 0)
        if delta < 0 or (delta > 0 and plan["buy_active"] and s not in plan["banned"]):
            lines.append(f"{s} 目标{'增加' if delta > 0 else '减少'} {abs(delta)} 份")
    return lines


def minute_events(day, stamp, windows, *, evidence=None):
    plan = windows["preopen"]["plan"]
    second = stamp >= "1033"
    prev = windows["followup" if second else "open"]
    fills = windows["open"]["fills"] + (prev["fills"] if second else [])
    if prev.get("blocked") or (second and not any(f["side"] == "sell" for f in fills)):
        return [], []
    positions = plan["opening"].copy()
    cash, _ = paper.apply(positions, Decimal(plan["opening_cash"]), fills)
    prior = {phase: windows[phase] for phase in ("open", "followup") if phase in windows}
    excluded = prev.get("excluded", {})
    # Once the first window satisfied the targets there are no second-window
    # tickets to observe. The close independently replays every exposed symbol.
    if second and not (execution.requests(plan, positions, cash, second=True).keys() - excluded.keys()):
        return [], []
    tape = data.minute_tapes(day, data.tracked(plan) - excluded.keys(), stamp, prior=prior,
                             halts=plan.get("halts"))
    if minute_revisions(prior, tape, day=day, auction=windows.get("auction"),
                        halts_by_symbol=plan.get("halts")):
        raise ValueError("分钟行情与已结算窗口不一致，暂停本次交易提醒")
    attempts, receipts = execution.simulated_window(
        day, plan, tape, positions, cash, fills, second, include_pending=True, excluded=excluded
    )
    orders = [o for o in attempts if o["priced_at"] == stamp]
    fills = [f for f in receipts if f["trade_time"][:5].replace(":", "") == stamp]
    if evidence is not None:
        for symbol in {item["symbol"] for item in orders + fills}:
            rows = tape[symbol]
            price, shares = rows[stamp]
            evidence[symbol] = dict(source=rows.source, minute=stamp, price=price, shares=shares)
    return orders, fills


def _corrections(missing, extra):
    """Pair only unambiguous repricings. Preserve partial receipts as a multiset."""
    notes = []
    for identity in sorted({k[:4] for k in missing} & {k[:4] for k in extra}):
        previous = [k for k in extra.elements() if k[:4] == identity]
        settled = [k for k in missing.elements() if k[:4] == identity]
        if len(previous) != 1 or len(settled) != 1:
            continue
        old, new = previous[0], settled[0]
        when, symbol, side, qty = identity
        action = "买入" if side == "buy" else "卖出"
        notes.append(f"{when[:5]} {symbol} {action} {qty} 份 · 预估价 {old[4]:f} 元 → "
                     f"入账价 {new[4]:f} 元，佣金 {old[5]:f} 元 → {new[5]:f} 元")
        del extra[old]
        del missing[new]
    return notes


def reconciliation(conn, day, phase, settled):
    """Report missed or revised receipts, never send historical limits as new tickets."""
    low, high = RECEIPT_SLOTS[phase]

    actual = Counter(map(receipt_key, settled.get("fills", [])))
    sent = Counter()
    uncertain = Counter()
    for state, raw in conn.execute(
        """SELECT state,payload FROM paper_alerts WHERE day=? AND slot BETWEEN ? AND ?
           AND state IN ('accepted','sending','unknown')""",
        (day, low, high),
    ):
        (sent if state == "accepted" else uncertain).update(map(receipt_key, json.loads(raw)["fills"]))
    # An unacknowledged send remains visible for manual review. It is never resent.
    missing = actual - sent - uncertain
    extra = sent - actual
    notes = []
    if phase == "close" and settled.get("valuation_only"):
        # A live observation is not a committed fill. Retract any provisional
        # receipts from a lost window without sending old tickets again.
        for lost in ("open", "followup"):
            if not conn.execute("SELECT 1 FROM paper_windows WHERE day=? AND phase=?", (day, lost)).fetchone():
                notes.extend(reconciliation(conn, day, lost, {}))
    corrections = _corrections(missing, extra)
    if corrections:
        notes.extend([f"历史成交核对 · 更正 {len(corrections)} 笔模拟成交，未重复入账。", *corrections])
    if missing or extra:
        times = sorted({f"{k[0][:5]} {k[1]}" for k in missing.keys() | extra.keys()})
        notes.extend([
            f"历史成交核对 · {phase} 时段共 {actual.total()} 笔模拟成交",
            f"漏报或变更 {missing.total()} 笔，撤销或修正 {extra.total()} 笔。以策略台账本为准。",
            "原成交时间及标的 · " + "、".join(times),
        ])
    if review := settled.get("minute_review"):
        symbols = "、".join(sorted({item["symbol"] for item in settled["revision_details"]}))
        notes.append(f"{day} {symbols} 分钟数据已自动复核，申报、成交及回撤一致，"
                     f"分钟净值最大差额 {review['max_nav_delta']} 元。该日不计入验证进度。")
    elif settled.get("revised"):
        for change in settled.get("revision_details", []):
            if "symbol" in change:
                stamps = change["minutes"]
                notes.append(
                    f"{change['symbol']} {change['phase']} 分钟证据冲突 "
                    f"{change['old_source']} → {change['source']}，"
                    f"差异 {len(stamps)} 分钟" + (f"，首处 {min(stamps)}" if stamps else "")
                )
        notes.append(f"{day} 行情变更，需复核收盘证据。")
    if settled.get("review_required"):
        notes.append(f"{day} 缺少完整分钟行情，仅核算已知回撤，需复核收盘证据。")
    if phase == "open" and settled.get("excluded"):
        notes.append("分钟行情不足，今日不再模拟买入 " + "、".join(sorted(settled["excluded"])))
    blocked = set(settled.get("blocked") or ())
    if "valuation_only" in blocked:
        if settled.get("valuation_halts"):
            notes.append("收盘补验停复牌公告 " + "、".join(settled["valuation_halts"]) + "，仅用于估值。")
        notes.append("本次仅按已确认的账务估值，未新增模拟成交，不计入完整交易日。")
    if risk.BREAKER in blocked:
        notes.append("8% 回撤熔断已触发，后续模拟申报暂停。")
    elif settled.get("paused") or "kill_switch_paused" in blocked:
        notes.append("结算时账户已暂停。")
    elif blocked - {"valuation_only", "minute_revision"}:
        notes.append("本窗口存在风控拦截，请核对策略台。")
    return notes


def _reviews(conn, day):
    """Check every settled phase, even if the first two notification slots were missed."""
    for phase, payload in conn.execute(
        """SELECT phase,payload FROM paper_windows w WHERE day=? AND phase IN ('open','followup','close')
           AND NOT EXISTS (SELECT 1 FROM paper_alerts a WHERE a.day=w.day
                           AND a.slot='review:'||w.phase AND a.state<>'failed')
           ORDER BY created_at""", (day,)
    ):
        yield phase, reconciliation(conn, day, phase, json.loads(payload))


def render(day, slot, event):
    heading = {"preopen": "盘前调仓", "auction": "集合竞价"}.get(slot, "分时交易")
    if slot.startswith("review:"):
        heading = "结算核对"
    clock = event["trigger"][11:19]
    lines = [f"DBP 纸面模拟 · {heading}", f"{day} {clock} 北京时间 · 未下实单", *event["notes"]]
    for f in event["fills"]:
        side = "买入" if f["side"] == "buy" else "卖出"
        lines.append(
            f"模拟成交 {f['trade_time'][:5]} · {f['symbol']} {side} {f['shares']} 份 × 预估价 {f['price']} 元，预估佣金 {Decimal(f['fee']):.2f} 元"
        )
    for o in event["orders"]:
        side = "买入" if o["side"] == "buy" else "卖出"
        lines.append(f"模拟申报 · {o['symbol']} {side} {o['shares']} 份，限价 {o['limit_price']} 元")
    if slot.isdigit() or slot == "auction":
        lines.append("根据行情模拟，待窗口结算核对。")
    return "\n".join(lines)


def observe(conn, day, slot, now, *, include_reviews=True):
    """Observe only the current minute. A review never contains an order."""
    if include_reviews and (slot == "close" or slot.isdigit()):
        notes = [line for _, lines in _reviews(conn, day) for line in lines]
        if notes:
            return dict(orders=[], fills=[], notes=notes, trigger=now.isoformat())
        if slot == "close":
            return {}
    if slot != "close" and evidence_conflict(conn, day):
        return None
    w = snapshot(conn, day, slot)
    start = w["preopen"]
    plan = start["plan"]
    trigger = now.replace(second=0, microsecond=0)
    orders, fills, notes = [], [], []
    evidence = {}
    if not slot.isdigit():
        if slot not in w:
            return None
        trigger = w[slot]["created_at"]
        if (now - trigger).total_seconds() > 120:
            return {}
    if slot == "preopen":
        notes = changes(plan)
        for symbol, proof in plan.get("halts", {}).items():
            resume = proof["resume"]
            notes.append(f"{symbol} 开市停牌，公告复牌时间 {resume[:2]}:{resume[2:]}，停牌期间不撮合。")
        orders = start["orders"]
    elif slot == "auction":
        prints = w["auction"]["prints"]
        missing = [o["symbol"] for o in start["orders"] if o["symbol"] not in prints]
        if missing and now.strftime("%H%M") < "0929":
            return None
        for o in start["orders"]:
            s = o["symbol"]
            f = execution.cross(o, prints.get(s))
            if f:
                fills.append(f)
            elif s not in prints:
                notes.append(f"{s} 缺少竞价行情，不计成交")
            else:
                notes.append(f"{s} 竞价模拟未成交")
    else:
        phase = "followup" if slot >= "1033" else "open"
        if phase not in w:
            return None
        if changes(plan):
            orders, fills = minute_events(day, slot, w, evidence=evidence)
    if not (notes or orders or fills):
        return {}
    event = dict(orders=orders, fills=fills, notes=notes, trigger=trigger.isoformat())
    if evidence:
        event["observations"] = evidence
    return event


def _record_check(store, day, slot, checked_at, status="checked"):
    with store.tx() as conn:
        conn.execute(
            """INSERT INTO alert_checks(day,slot,checked_at,status) VALUES(?,?,?,?)
               ON CONFLICT(day,slot) DO UPDATE SET status=excluded.status,checked_at=excluded.checked_at
               WHERE alert_checks.status NOT IN ('checked','missed') AND alert_checks.status<>excluded.status""",
            (day, slot, checked_at, status),
        )


def recover_missed_minutes(store, now):
    """Record gaps separately from completed observations, even on an afternoon restart."""
    if not trading_day(now.date()):
        return []
    day = now.date().isoformat()
    current = now.strftime("%H%M")
    missed = []
    with store.tx() as conn:
        # Network timeout is 8s. A claim still pending after 120s must never be auto-retried.
        expired = conn.execute(
            """UPDATE paper_alerts SET state='unknown',updated_at=?
               WHERE state='sending' AND julianday(updated_at)<julianday(?)""",
            (now.isoformat(), (now - timedelta(seconds=120)).isoformat()),
        ).rowcount
        seen = {r[0] for r in conn.execute("SELECT slot FROM alert_checks WHERE day=?", (day,))}
        missed = [slot for slot in MINUTES if slot < current and slot not in seen]
        conn.executemany(
            "INSERT INTO alert_checks(day,slot,checked_at,status) VALUES(?,?,?,'missed')",
            [(day, slot, now.isoformat()) for slot in missed],
        )
    if expired:
        audit.record(store, day, "delivery_unknown", count=expired, reason="stale_sending")
    for slot in missed:
        audit.log("minute_missed", day=day, slot=slot, status="missed")
    return missed


def _deliver(store, day, slot, event, started):
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM paper_alerts WHERE day=? AND slot=?", (day, slot)).fetchone()
    if row:
        if row["state"] != "failed" or row["attempts"] >= 3:
            return True
        event = json.loads(row["payload"])
    text = render(day, slot, event)
    attempt = row["attempts"] + 1 if row else 1
    event_id = f"{day}/{slot}"
    with store.tx() as conn:
        current = now_cn()
        if (
            current.date().isoformat() != day
            or (not slot.startswith("review:") and slot_for(current) != slot)
            or not valid(conn, day, slot)
            or (current - datetime.fromisoformat(event["trigger"])).total_seconds() > 120
        ):
            audit.log(
                "expired",
                day=day,
                slot=slot,
                status="expired",
                attempt=attempt,
                elapsed_ms=audit.elapsed(started),
            )
            return None
        # Claim before network I/O. On process death a pending claim is kept for audit.
        claimed = conn.execute(
            """INSERT INTO paper_alerts VALUES(?,?,'sending',?,?,?)
            ON CONFLICT(day,slot) DO UPDATE SET state='sending', attempts=excluded.attempts, updated_at=excluded.updated_at
            WHERE state='failed' AND attempts=excluded.attempts-1""",
            (day, slot, attempt, current.isoformat(), json.dumps(event, ensure_ascii=False)),
        ).rowcount
        if not claimed:
            return True
    audit.record(
        store,
        day,
        "alert_attempt",
        slot=slot,
        event_id=event_id,
        channel="feishu",
        attempt=attempt,
        orders=len(event["orders"]),
        fills=len(event["fills"]),
    )
    audit.text(
        "alert_attempt",
        day=day,
        slot=slot,
        event_id=event_id,
        channel="feishu",
        attempt=attempt,
        orders=len(event["orders"]),
        fills=len(event["fills"]),
    )
    dispatch = monotonic()
    state, error = "accepted", None
    try:
        feishu_notify.send_text(text)
    except (feishu_notify.DeliveryUnknown, OSError) as exc:
        state, error = "unknown", exception_text(exc)
    except Exception as exc:
        state, error = "failed", exception_text(exc)
    done = now_cn()
    with store.tx() as conn:
        conn.execute(
            "UPDATE paper_alerts SET state=?,updated_at=? WHERE day=? AND slot=?",
            (state, done.isoformat(), day, slot),
        )
    delivery = dict(
        slot=slot,
        event_id=event_id,
        channel="feishu",
        state=state,
        attempt=attempt,
        error=error,
        orders=len(event["orders"]),
        fills=len(event["fills"]),
        send_ms=audit.elapsed(dispatch),
        elapsed_ms=audit.elapsed(started),
        latency_ms=round(1000 * (done - datetime.fromisoformat(event["trigger"])).total_seconds()),
    )
    audit.record(store, day, "paper_delivery", **delivery)
    audit.text(
        "alert_delivery",
        day=day,
        slot=slot,
        event_id=event_id,
        state=state,
        attempt=attempt,
        orders=delivery["orders"],
        fills=delivery["fills"],
        send_ms=delivery["send_ms"],
        latency_ms=delivery["latency_ms"],
        error=error,
    )
    return state != "failed" or attempt >= 3


def _review_settlements(store, day, now):
    with store.connect() as conn:
        reviews = list(_reviews(conn, day))
    done = True
    for phase, notes in reviews:
        if notes:
            event = dict(orders=[], fills=[], notes=notes, trigger=now.isoformat())
            if _deliver(store, day, "review:" + phase, event, monotonic()) is False:
                done = False
                continue
        low, high = RECEIPT_SLOTS[phase]
        with store.tx() as conn:
            conn.execute(
                """UPDATE alert_checks SET recovered_at=? WHERE day=? AND slot BETWEEN ? AND ?
                   AND status IN ('missed','waiting','failed') AND recovered_at IS NULL""",
                (now.isoformat(), day, low, high),
            )
    return done


def _observe_live(store, day, slot, now):
    started = monotonic()
    with store.connect() as conn:
        if not valid(conn, day, slot):
            return "waiting"
        row = conn.execute("SELECT state,payload FROM paper_alerts WHERE day=? AND slot=?", (day, slot)).fetchone()
        event = json.loads(row["payload"]) if row else observe(conn, day, slot, now, include_reviews=False)
    if event is None:
        return "waiting"
    if slot.isdigit() and slot_for(now_cn()) != slot:
        return "missed"
    if event:
        delivered = _deliver(store, day, slot, event, started)
        if delivered is None and slot.isdigit():
            return "missed"
        if delivered is False:
            return "failed"
    if slot.isdigit():
        audit.log("minute_checked", day=day, slot=slot, status="event" if event else "idle",
                  start_offset_ms=now.second * 1000 + now.microsecond // 1000,
                  elapsed_ms=audit.elapsed(started))
    return "checked"


def tick(store):
    """Poll the live slot and reconcile earlier settlements with independent claims."""
    now = now_cn()
    day = now.date().isoformat()
    if os.getenv(SWITCH) != "1" or not trading_day(now.date()):
        return True
    slot = slot_for(now)
    recover_missed_minutes(store, now)
    if not slot and now.strftime("%H%M") in MINUTES:
        # Keep the pre-quote wait free of potentially blocking review deliveries.
        return True
    if not slot or slot == "close":
        reviews_done = _review_settlements(store, day, now)
        if slot == "close":
            with store.connect() as conn:
                if not conn.execute("SELECT 1 FROM paper_windows WHERE day=? AND phase='close'", (day,)).fetchone():
                    return False
        return reviews_done
    try:
        result = _observe_live(store, day, slot, now)
    except Exception:
        if slot.isdigit():
            _record_check(store, day, slot, now.isoformat(), "failed")
        raise
    else:
        if slot.isdigit():
            _record_check(store, day, slot, now.isoformat(), result)
    finally:
        # A slow historical correction must not delay this minute's ticket.
        reviews_done = _review_settlements(store, day, now)
    return result == "checked" and reviews_done


def main():
    audit.setup("alerts")
    started = monotonic()
    run_id = uuid4().hex[:12]
    if os.getenv(SWITCH) != "1" or not feishu_notify.is_configured():
        reason = "DBP 纸面提醒开关或飞书配置缺失"
        audit.log(
            "alert_startup_failed",
            reason=reason,
            switch=os.getenv(SWITCH),
            feishu_configured=feishu_notify.is_configured(),
        )
        store = None
        try:
            store = Store()
            store.initialize()
        except Exception:
            pass
        audit.task_end(
            store, now_cn().date().isoformat(), "alerts", "startup_failed", started,
            run_id=run_id, reason=reason, switch=os.getenv(SWITCH),
            feishu_configured=feishu_notify.is_configured(),
        )
        raise RuntimeError(reason)
    store = Store()
    store.initialize()
    audit.log("alert_watch_start", channel="feishu")
    audit.task_end(
        store, now_cn().date().isoformat(), "alerts", "started", started,
        run_id=run_id, channel="feishu",
    )
    last = None
    last_error = None
    try:
        while True:
            now = now_cn()
            slot = slot_for(now)
            # Outside live slots, a restart or a late settlement may still require a review.
            # Keep the first seconds of a minute distinct from the live observation at :03.
            key = (now.date(), slot or now.strftime("idle-%H%M"))
            if key != last:
                tick_started = monotonic()
                try:
                    if tick(store):
                        last = key
                    last_error = None
                except Exception as exc:
                    error = exception_text(exc)
                    if last_error != (key, error):
                        audit.record(
                            store,
                            now.date().isoformat(),
                            "alert_error",
                            run_id=run_id,
                            slot=slot,
                            reason=error,
                            elapsed_ms=audit.elapsed(tick_started),
                        )
                        audit.text("alert_error", day=now.date().isoformat(), slot=slot, reason=error)
                        last_error = (key, error)
                    sleep(3)
            sleep(_poll_delay(now_cn(), slot, key == last))
    except BaseException as exc:
        reason = exception_text(exc)
        audit.log("alert_loop_failed", reason=reason)
        audit.text("alert_loop_failed", reason=reason)
        audit.task_end(
            store, now_cn().date().isoformat(), "alerts", "error",
            run_id=run_id, reason=reason,
        )
        raise


if __name__ == "__main__":
    main()
