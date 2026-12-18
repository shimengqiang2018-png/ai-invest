"""Observe verified DBP paper windows. Never modify plans, holdings or fills."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
import os
from time import monotonic, sleep

from tools import feishu_notify
from tools.service_logging import exception_text
from tools.trading_calendar import trading_day
from . import audit, data, paper
from .store import Store, now_cn
from .strategy import execution, live

SWITCH = "ETF_DBP_PAPER_ALERTS"


def slot_for(now):
    t = now.strftime("%H%M")
    if "0830" <= t <= "0918":
        return "preopen"
    if "0925" <= t <= "0929":
        return "auction"
    if "0933" <= t <= "1130" and now.second >= 3:
        return t
    if "1510" <= t <= "1540":
        return "close"
    return None


def valid(conn, day, slot):
    row = conn.execute(
        """SELECT p.status,p.strategy_version,r.paused FROM daily_plans p
            JOIN risk_state r ON r.id=1 WHERE p.plan_date=?""",
        (day,),
    ).fetchone()
    if not row:
        return False
    status, version, paused = tuple(row)
    if status != ("closed" if slot == "close" else "paper") or version != live.VERSION:
        return False
    # A close-triggered circuit breaker must still allow the reconciliation notice.
    return slot == "close" or not paused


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


def minute_events(day, stamp, windows):
    plan = windows["preopen"]["plan"]
    second = stamp >= "1033"
    prev = windows["followup" if second else "open"]
    fills = windows["open"]["fills"] + (prev["fills"] if second else [])
    if prev.get("blocked") or (second and not any(f["side"] == "sell" for f in fills)):
        return [], []
    positions = plan["opening"].copy()
    cash, _ = paper.apply(positions, Decimal(plan["opening_cash"]), fills)
    tape = data.minute_tapes(day, set(plan["wanted"]) | set(plan["opening"]), stamp)
    attempts, receipts = execution.simulated_window(
        day, plan, tape, positions, cash, fills, second, include_pending=True
    )
    return (
        [o for o in attempts if o["priced_at"] == stamp],
        [f for f in receipts if f["trade_time"][:5].replace(":", "") == stamp],
    )


def reconciliation(conn, day, phase, settled):
    """Report missed or revised receipts, never send historical limits as new tickets."""
    low, high = {
        "open": ("auction", "auction"),
        "followup": ("0933", "1032"),
        "close": ("1033", "1130"),
    }[phase]

    def key(f):
        return f["trade_time"], f["symbol"], f["side"], f["shares"], f["price"], f["fee"]

    actual = Counter(map(key, settled["fills"]))
    sent = Counter()
    for row in conn.execute(
        "SELECT payload FROM paper_alerts WHERE day=? AND slot BETWEEN ? AND ? AND state='accepted'",
        (day, low, high),
    ):
        sent.update(map(key, json.loads(row[0])["fills"]))
    if actual == sent:
        return []
    return [
        f"结算核对 · {phase} 时段共 {actual.total()} 笔模拟成交",
        f"漏报或变更 {(actual - sent).total()} 笔，撤销或修正 {(sent - actual).total()} 笔。以策略台账本为准。",
    ]


def render(day, slot, event):
    heading = {"preopen": "盘前调仓", "auction": "集合竞价", "close": "收盘核对"}.get(slot, "分时交易")
    clock = event["trigger"][11:19]
    lines = [f"DBP 纸面模拟 · {heading}", f"{day} {clock} 北京时间 · 未下实单", *event["notes"]]
    for f in event["fills"]:
        side = "买入" if f["side"] == "buy" else "卖出"
        lines.append(
            f"模拟成交 {f['trade_time'][:5]} · {f['symbol']} {side} {f['shares']} 份 × {f['price']} 元，佣金 {Decimal(f['fee']):.2f} 元"
        )
    for o in event["orders"]:
        side = "买入" if o["side"] == "buy" else "卖出"
        lines.append(f"模拟申报 · {o['symbol']} {side} {o['shares']} 份，限价 {o['limit_price']} 元")
    if slot.isdigit() or slot == "auction":
        lines.append("根据行情模拟，待窗口结算核对。")
    return "\n".join(lines)


def observe(conn, day, slot, now):
    w = snapshot(conn, day, slot)
    start = w["preopen"]
    plan = start["plan"]
    trigger = now.replace(second=0, microsecond=0)
    orders, fills, notes = [], [], []
    if not slot.isdigit():
        if slot not in w:
            return None
        trigger = w[slot]["created_at"]
        if (now - trigger).total_seconds() > 120:
            return {}
    if slot == "preopen":
        notes = changes(plan)
        orders = start["orders"]
    elif slot == "auction":
        prints = w["auction"]["prints"]
        missing = [
            o["symbol"] for o in start["orders"] if o["symbol"] not in prints
        ]
        if missing and now.strftime("%H%M") < "0929":
            # 09:27/09:28 are retry collection slots; do not publish a final
            # "missing" conclusion before the last collection attempt.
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
        phase = "close" if slot == "close" else "followup" if slot >= "1033" else "open"
        if phase not in w:
            return None
        if slot == "close" or slot in ("0933", "0934", "1033", "1034"):
            notes = reconciliation(conn, day, phase, w[phase])
            if w[phase].get("blocked"):
                notes.append("风控拦截，后续模拟申报暂停。")
            if slot.isdigit():
                prior = "0933" if phase == "open" else "1033"
                if (
                    slot != prior
                    and conn.execute(
                        "SELECT 1 FROM paper_alerts WHERE day=? AND slot=? AND state='accepted'",
                        (day, prior),
                    ).fetchone()
                ):
                    notes = []
        if slot != "close" and changes(plan):
            orders, fills = minute_events(day, slot, w)
    if not (notes or orders or fills):
        return {}
    return dict(orders=orders, fills=fills, notes=notes, trigger=trigger.isoformat())


def _record_check(store, day, slot, checked_at):
    try:
        with store.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO alert_checks(day,slot,checked_at) VALUES(?,?,?)",
                (day, slot, checked_at),
            )
    except Exception:
        pass


def _session_minutes():
    return [f"{m // 60:02d}{m % 60:02d}" for m in (*range(573, 691), *range(781, 901))]


def recover_missed_minutes(store, now):
    """Log and record minute checks missed while the alert service was down."""
    day = now.date().isoformat()
    if not trading_day(now.date()):
        return []
    current = now.strftime("%H%M")
    if not ("0933" <= current <= "1130" and now.second >= 3):
        return []
    minutes = _session_minutes()
    try:
        with store.tx() as conn:
            rows = {
                row[0]
                for row in conn.execute(
                    "SELECT slot FROM alert_checks WHERE day=? AND slot BETWEEN '0933' AND '1130'",
                    (day,),
                )
            }
            previous = sorted(rows)
            if not previous:
                return []
            last = previous[-1]
            missed = [
                slot for slot in minutes
                if last < slot < current and slot not in rows
            ]
            for slot in missed:
                conn.execute(
                    "INSERT OR IGNORE INTO alert_checks(day,slot,checked_at) VALUES(?,?,?)",
                    (day, slot, now.isoformat()),
                )
    except Exception:
        return []
    for slot in missed:
        audit.log("minute_missed", day=day, slot=slot, status="missed_restart")
        audit.text("minute_missed", day=day, slot=slot, status="missed_restart")
    return missed


def tick(store):
    """Return False to poll again while a stage, fresh bar or delivery is pending."""
    now = now_cn()
    day = now.date().isoformat()
    slot = slot_for(now)
    if not slot or os.getenv(SWITCH) != "1" or not trading_day(now.date()):
        return True
    started = monotonic()
    if slot.isdigit():
        _record_check(store, day, slot, now.isoformat())
    with store.connect() as conn:
        if not valid(conn, day, slot):
            return False
        row = conn.execute("SELECT * FROM paper_alerts WHERE day=? AND slot=?", (day, slot)).fetchone()
        if row and (row["state"] != "failed" or row["attempts"] >= 3):
            return True
        event = json.loads(row["payload"]) if row else observe(conn, day, slot, now)
    if event is None:
        return False
    if not event:
        if slot.isdigit():
            audit.log(
                "minute_checked",
                day=day,
                slot=slot,
                status="idle",
                elapsed_ms=audit.elapsed(started),
            )
        return True
    text = render(day, slot, event)
    attempt = row["attempts"] + 1 if row else 1
    event_id = f"{day}/{slot}"
    with store.tx() as conn:
        current = now_cn()
        if (
            current.date() != now.date()
            or slot_for(current) != slot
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
            return True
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
    return state == "accepted" or attempt >= 3


def main():
    audit.setup("alerts")
    if os.getenv(SWITCH) != "1" or not feishu_notify.is_configured():
        reason = "DBP 纸面提醒开关或飞书配置缺失"
        audit.log(
            "alert_startup_failed",
            reason=reason,
            switch=os.getenv(SWITCH),
            feishu_configured=feishu_notify.is_configured(),
        )
        raise RuntimeError(reason)
    store = Store()
    store.initialize()
    recover_missed_minutes(store, now_cn())
    audit.log("alert_watch_start", channel="feishu")
    last = None
    last_error = None
    try:
        while True:
            now = now_cn()
            slot = slot_for(now)
            key = (now.date(), slot)
            if slot and key != last:
                started = monotonic()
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
                            slot=slot,
                            reason=error,
                            elapsed_ms=audit.elapsed(started),
                        )
                        audit.text("alert_error", day=now.date().isoformat(), slot=slot, reason=error)
                        last_error = (key, error)
                    sleep(3)
            sleep(1 if slot else 2 if "0933" <= now.strftime("%H%M") <= "1130" else 10)
    except BaseException as exc:
        reason = exception_text(exc)
        audit.log("alert_loop_failed", reason=reason)
        audit.text("alert_loop_failed", reason=reason)
        raise


if __name__ == "__main__":
    main()
