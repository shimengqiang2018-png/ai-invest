"""DBP checks for the unprivileged phase of the production guard.

Never initialize a Store here. A missing database, stopped scheduler or missing
receipt must remain observable even when no DBP process is running.
"""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3
from time import monotonic
from urllib.request import urlopen

from . import backup, settlement
from .alerts import MINUTES
from .close_audit import ARCHIVE
from .readiness import readiness
from .store import default_runtime

SERVICES = ("web", "alerts")
JOBS = ("prefetch", "plan", "open", "followup", "close", "audit")
UNITS = tuple(f"ai-invest-dbp-{name}.service" for name in SERVICES + JOBS) + tuple(
    f"ai-invest-dbp-{name}.timer" for name in JOBS
)
# Last scheduled retry plus its execution budget. Do not page on the
# 15:10 attempt while the second close can still reconcile confirmed fills.
DEADLINES = {"preopen": "0858", "auction": "0930", "open": "0935", "followup": "1035", "close": "1529"}


def _units(command):
    raw = command(["systemctl", "show", *UNITS, "--no-pager",
                   "--property=Id,LoadState,ActiveState,UnitFileState,Result"])
    units = {}
    for block in raw.split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("Id") in UNITS:
            units[fields["Id"]] = fields
    return units


def _backup_present(runtime, day, conn):
    folder = runtime / "backups" / ("daily-" + day)
    try:
        if backup.verify_files(folder)["session"] != day:
            return False
        sql = "SELECT slot,state,attempts,updated_at,payload FROM paper_alerts WHERE day=? ORDER BY slot"
        with backup.readonly(folder / backup.DB) as archived:
            return archived.execute(sql, (day,)).fetchall() == [tuple(row) for row in conn.execute(sql, (day,))]
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return False


def _ledger(conn, now, runtime, issue):
    day, clock = now.date().isoformat(), now.strftime("%H%M")
    progress = readiness(conn, day, now)
    phases = progress["phases"]
    stage = progress["stage"]
    risk = progress["risk"]
    blocked_day = risk["pending_reconcile_day"]
    historical = progress["historical_unsettled"]
    paused = progress["manual_paused"] or progress["breaker_active"]
    closed = "close" in phases
    issues = []
    # Keep raw provider errors, account data and notification payloads out
    # of the shared operations dashboard.
    evidence = dict(day=day, stage=stage, phases=phases, reasons=progress["reasons"],
                    paused=paused, pending=progress["pending_reconcile"])

    def report(key, title, detail, level="critical"):
        issues.append(issue("dbp:" + key, "DBP " + title, detail, 0, level))

    if stage == "unverified":
        report("unverified", "交易日或账本校验失败", day)
    if historical or (progress["pending_reconcile"] and (
            blocked_day != day or risk["pending_reconcile_window"] == "review" or clock >= DEADLINES["close"])):
        report("review", "账务待复核", f"最早未结日期 {historical[0] if historical else blocked_day}，检查次日准入")
    if progress["breaker_active"]:
        report("breaker", "回撤熔断生效", "禁止新增计划，请核验净值路径")
    if stage in ("holiday", "unverified"):
        return issues, evidence

    execution = progress["execution"]
    if execution["conflict"]:
        report("conflict", "执行证据冲突", f"{day} 暂停核验受影响窗口，请核对竞价和停复牌凭证")
    if execution["unknown_exit"]:
        report("exit", "退出状态待核", f"自 {execution['unknown_exit']} 缺少当时的退出判断依据")
    gaps = execution["gaps"] or {}
    evidence["execution"] = dict(planned=execution["planned"], settled=closed,
                                 blocked=len([r for r in gaps.values() if r["suppressed"]]),
                                 pending_sell=sum(r["execution_gap"] < 0 for r in gaps.values()))
    if any(r["suppressed"] for r in gaps.values()) and execution["blocked_previous"]:
        report("blocked_buy", "异常日后存在未满目标", f"{day} 旧买入资格受阻，成交可能性待核", "warning")
    if any("late_shadow" in row.values() for row in execution["notices"].values()):
        report("late_notice", "盘前后新增公告", f"{day} 新证明未加入执行计划", "warning")
    if "0838" <= clock < "0858" and not phases and (
            (progress["prefetch"] or {}).get("domestic", {}).get("status") == "failed"):
        report("domestic", "境内日线预检失败", f"{day} 盘前需重新核验", "warning")
    if clock >= "0933":
        counts = dict(conn.execute(
            "SELECT status,count(*) FROM alert_checks WHERE day=? GROUP BY status", (day,)
        ))
        evidence["observer"] = {k: counts.get(k, 0) for k in ("checked", "waiting", "missed", "failed")}

    if not closed and not paused and not historical and stage != "cancelled":
        if "0838" <= clock < "0858" and not phases and (progress["prefetch"] or {}).get("status") != "prefetch_ok":
            report("prefetch", "海外预取未完成", f"{day} 末次预取后缺少有效数据，关注盘前决策", "warning")
        if "0838" <= clock < "0858" and not phases:
            failures = (progress["prefetch"] or {}).get("notice_failures") or {}
            if failures:
                held = settlement.opening_balance(conn, day)["opening"]
                unresolved = sorted(set(held).intersection(failures))
                if unresolved:
                    report("opening_notice", "持仓停复牌公告未核验", f"{day} {','.join(unresolved)}，盘前将重试", "warning")
        evidence["overdue"] = []
        for phase, label in (("preopen", "盘前决策"), ("auction", "竞价采集"),
                             ("open", "开盘核验"), ("followup", "跟进核验")):
            if clock >= DEADLINES[phase] and phase not in phases:
                evidence["overdue"].append(phase)
                # Without a plan none of the downstream jobs can start.
                if phase == "preopen" or "preopen" in phases:
                    report(phase, label + "缺失", f"{day} 重试后仍无窗口记录")
        if "preopen" in phases and (progress["current_plan_status"] != "paper" or
                                    "strategy_version_mismatch" in progress["reasons"]):
            report("plan", "计划状态异常", f"{day} 决策与计划不一致")
        if clock >= DEADLINES["auction"] and "incomplete_auction" in progress["reasons"]:
            report("auction_evidence", "竞价记录不完整", day, "warning")
        if "preopen" in phases and "0937" <= clock <= "1132":
            cutoff = (now - timedelta(minutes=1)).strftime("%H%M")
            expected = [slot for slot in MINUTES if slot <= cutoff][-3:]
            if not conn.execute(
                "SELECT 1 FROM alert_checks WHERE day=? AND slot BETWEEN ? AND ? AND status='checked'",
                (day, expected[0], expected[-1]),
            ).fetchone():
                waiting = evidence["observer"]["waiting"]
                report("observer", "盘中提醒检查停滞", f"{day} 最近三个完整分钟无成功检查，累计等待 {waiting} 次")

    if clock >= "1132" and "preopen" in phases and not paused and stage != "cancelled":
        checked = {r[0] for r in conn.execute(
            "SELECT slot FROM alert_checks WHERE day=? AND status='checked'", (day,)
        )}
        gaps = [slot for slot in MINUTES if slot not in checked]
        if gaps:
            report("observer_gaps", "盘中提醒检查不完整",
                   f"{day} 缺少 {len(gaps)} 次实时检查，首个缺口 {gaps[0]}，请核对窗口回执", "warning")

    # Keep the close obligation independent of a missing plan or manual pause.
    if not closed and clock >= DEADLINES["close"] and (
            phases or historical or progress["pending_reconcile"] or (not paused and stage != "cancelled")
            or settlement.exposure_reason(conn, day)):
        report("close", "收盘估值缺失", f"{day} 最后一次收盘任务后仍无结算")
    if closed and clock >= "1534":
        # Leave enough time for the service deadline. Missing invocations must be
        # visible even when the timer is enabled and systemd reports no failure.
        due = max(t for t in ("1530", "1545", *(f"{h}00" for h in range(16, 23)))
                  if t <= (now - timedelta(minutes=4)).strftime("%H%M"))
        try:
            entry = json.loads((ARCHIVE / day / "state.json").read_text())
            current = (entry["day"] == day and entry["at"][:10] == day
                       and (entry.get("done") or entry["at"][11:16].replace(":", "") >= due))
        except (OSError, ValueError, KeyError, TypeError):
            current = False
        if not current:
            report("audit_missing", "收盘独立复核未按时运行", f"{day} 应于 {due} 复核，请核对服务日志")
    if closed:
        if (clock >= DEADLINES["close"] and "incomplete_session" in progress["reasons"]
                and not paused and not progress["pending_reconcile"] and progress["current_plan_status"] != "cancelled"):
            report("incomplete", "收盘未计入完整交易日", f"{day} 已结算，需核对缺失的执行或行情证据", "warning")
        if not conn.execute(
            """SELECT 1 FROM paper_sessions s JOIN account_snapshots a ON s.day=a.snapshot_date
               WHERE s.day=? AND a.account_kind='paper'""", (day,)
        ).fetchone():
            report("snapshot", "收盘记录不完整", f"{day} 缺少账户快照或结算记录")
        if clock >= DEADLINES["close"]:
            ok = conn.execute(
                "SELECT 1 FROM events WHERE plan_date=? AND event_type='daily_backup_ok'", (day,)
            ).fetchone()
            last_failed = (progress["error"] or {}).get("job") == "daily_backup"
            if not ok or last_failed or not _backup_present(runtime, day, conn):
                report("backup", "日备份未通过", f"{day} 请核对恢复演练记录、归档清单和提醒回执")
    if phases and {"stale_data", "no_data_coverage"}.intersection(progress["reasons"]):
        report("coverage", "窗口行情缺失或过期", day)
    failed = conn.execute(
        """SELECT count(*) FROM paper_alerts WHERE day=? AND
           (state IN ('failed','unknown') OR (state='sending' AND julianday(updated_at)<julianday(?)))""",
        (day, (now - timedelta(seconds=120)).isoformat()),
    ).fetchone()[0]
    if failed:
        report("delivery", "提醒发送异常", f"{day} {failed} 条失败或送达状态未知，核对后再处理", "warning")
    return issues, evidence


def collect(now, command, issue, runtime=None):
    runtime = runtime or default_runtime()
    issues, evidence = [], {}
    try:
        units = _units(command)
        evidence["units"] = units
        watched = [unit for unit in UNITS if unit.endswith(".timer") or unit.endswith(("-web.service", "-alerts.service"))]
        for unit in UNITS:
            row = units.get(unit, {})
            missing = row.get("LoadState") != "loaded"
            failed_audit = unit == "ai-invest-dbp-audit.service" and row.get("ActiveState") == "failed"
            if missing or failed_audit or (unit in watched and (row.get("ActiveState") != "active"
                                               or row.get("UnitFileState") != "enabled")):
                issues.append(issue("dbp:unit:" + unit, "DBP 服务或计时器异常", unit, 60, "critical"))
    except Exception as exc:
        issues.append(issue("dbp:system", "DBP 服务状态读取失败", type(exc).__name__, 60, "critical"))
    try:
        with urlopen("http://127.0.0.1:8767/healthz", timeout=2) as response:
            body = json.loads(response.read(512))
            if (response.status != 200 or body.get("ok") is not True or body.get("service") != "etf-dbp"
                    or body.get("mode") != "paper"):
                raise ValueError("DBP service identity")
        evidence["health"] = "ok"
    except Exception as exc:
        issues.append(issue("dbp:health", "DBP 接口健康检查失败", type(exc).__name__, 60, "critical"))
    try:
        uri = (runtime / "dbp.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            deadline = monotonic() + 3
            conn.set_progress_handler(lambda: int(monotonic() > deadline), 10000)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            business, evidence["ledger"] = _ledger(conn, now, runtime, issue)
            issues.extend(business)
    except Exception as exc:
        issues.append(issue("dbp:database", "DBP 业务证据读取失败", type(exc).__name__, 60, "critical"))
    return issues, evidence
