"""Independent health checks must survive broken DBP services and unreadable ledgers."""
from datetime import datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from modules.etf_workspace.dbp import backup, production_checks as checks
from modules.etf_workspace.dbp.store import CN, Store
from modules.etf_workspace.dbp.strategy import live
from tools import production_log_guard as guard
from ..alerts import MINUTES

DAY = "2026-12-23"


def at(hm):
    return datetime.fromisoformat(f"{DAY}T{hm}").replace(tzinfo=CN)


def healthy(*args, **kwargs):
    stream = BytesIO(b'{"ok":true,"service":"etf-dbp","mode":"paper"}')
    stream.status = 200
    return stream


class GuardTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(self.root)
        self.store.initialize()
        self.enterContext(patch.dict(os.environ, ETF_DBP_RUNTIME=str(self.root)))
        self.units = {}
        for unit in checks.UNITS:
            task = unit.endswith(".service") and not unit.endswith(("-alerts.service", "-web.service"))
            self.units[unit] = dict(Id=unit, LoadState="loaded", Result="success",
                                    ActiveState="inactive" if task else "active",
                                    UnitFileState="static" if task else "enabled")
        self.command = self.enterContext(patch.object(guard, "command", side_effect=self.status))
        self.http = self.enterContext(patch.object(checks, "urlopen", side_effect=healthy))

    def status(self, command):
        self.assertEqual(command[:2], ["systemctl", "show"])
        return "\n\n".join("\n".join(f"{k}={v}" for k, v in fields.items()) for fields in self.units.values())

    def keys(self, hm):
        return {i["key"] for i in guard.collect_dbp(at(hm))[0]}

    def window(self, phase):
        asof = "2026-12-22" if phase == "preopen" else DAY
        with self.store.tx() as c:
            if phase == "preopen":
                c.execute("INSERT INTO daily_plans VALUES(?,?,'paper','{}',NULL,NULL,?,?)",
                          (DAY, live.VERSION, asof, DAY))
            if phase == "close":
                c.execute("INSERT INTO paper_sessions VALUES(?,'60000','0','[]',0,?)", (DAY, DAY))
                c.execute("""INSERT INTO account_snapshots
                             (account_kind,snapshot_date,cash,holdings_json,nav,drawdown,created_at)
                             VALUES('paper',?,'60000','{}','60000','0',?)""", (DAY, DAY))
            c.execute("INSERT INTO paper_windows VALUES(?,?,?,?)",
                      (DAY, phase, '{"plan":{"opening":{}},"orders":[]}', DAY))
        self.store.snapshot_put(f"paper:{DAY}:{phase}", {}, fetched_at=asof)

    def test_missing_evidence_respects_retry_windows_and_monitor_deadlines(self):
        self.assertEqual(self.keys("08:37"), set())
        self.assertEqual(self.keys("08:38"), {"dbp:prefetch"})
        self.store.event("prefetch_ok", {}, DAY)
        self.assertEqual(self.keys("08:57"), set())
        self.assertEqual(self.keys("08:58"), {"dbp:preopen"})
        self.window("preopen")
        self.assertEqual(self.keys("09:30"), {"dbp:auction"})
        self.window("auction")
        self.assertEqual(self.keys("09:34"), set())
        self.assertEqual(self.keys("09:35"), {"dbp:open"})
        self.window("open")
        self.assertEqual(self.keys("09:37"), {"dbp:observer"})
        with self.store.tx() as c:
            c.execute("INSERT INTO alert_checks VALUES(?,'1033',?,'checked',NULL)", (DAY, DAY))
        self.assertEqual(self.keys("10:34"), set())
        self.assertEqual(self.keys("10:35"), {"dbp:followup"})
        self.window("followup")
        self.assertEqual(self.keys("11:33"), {"dbp:observer_gaps"})
        with self.store.tx() as c:
            c.executemany("INSERT OR IGNORE INTO alert_checks VALUES(?,?,?,'checked',NULL)",
                          [(DAY, slot, DAY) for slot in MINUTES if slot < "1129"])
            c.execute("INSERT INTO alert_checks VALUES(?,'1129',?,'failed',?)", (DAY, DAY, DAY))
        self.assertEqual(self.keys("11:32"), {"dbp:observer_gaps"})
        self.assertEqual(self.keys("15:28"), {"dbp:observer_gaps"})
        self.assertEqual(self.keys("15:29"), {"dbp:close", "dbp:observer_gaps"})

    def test_valuation_only_is_settled_but_backup_and_delivery_must_be_verified(self):
        self.window("close")
        self.assertEqual(self.keys("15:28"), set())
        self.store.event("daily_backup_ok", {}, DAY)
        day_dir = self.root / "backups" / ("daily-" + DAY)
        day_dir.mkdir(parents=True)
        files = {}
        for name in (backup.DB, "corporate_actions_v1.json", "signal_history_v1.gz"):
            (day_dir / name).write_bytes(self.store.path.read_bytes() if name == backup.DB else b"test")
            files[name] = backup.digest(day_dir / name)
        manifest = dict(session=DAY, strategy=live.VERSION, ledger={"daily_plans": [0]}, files=files)
        (day_dir / "manifest.json").write_text(json.dumps(manifest))
        (day_dir / backup.DB).write_bytes(b"corrupted")
        self.assertEqual(self.keys("15:29"), {"dbp:backup", "dbp:incomplete"})
        (day_dir / backup.DB).write_bytes(self.store.path.read_bytes())
        self.assertEqual(self.keys("15:30"), {"dbp:incomplete"})
        self.store.event("task_failure", {"job": "daily_backup"}, DAY)
        self.assertEqual(self.keys("15:30"), {"dbp:backup", "dbp:incomplete"})
        self.store.event("daily_backup_ok", {}, DAY)
        self.assertEqual(self.keys("15:30"), {"dbp:incomplete"})
        with self.store.tx() as c:
            c.execute("INSERT INTO paper_alerts VALUES(?,'review:close','unknown',1,?,'private')", (DAY, DAY))
            c.execute("DELETE FROM account_snapshots")
        self.assertEqual(self.keys("15:31"), {"dbp:snapshot", "dbp:delivery", "dbp:incomplete", "dbp:backup"})

    def test_missing_retry_is_detected_but_verified_days_stop_polling(self):
        self.window("close")
        with patch.object(checks, "ARCHIVE", self.root):
            key = "dbp:audit_missing"
            self.assertIn(key, self.keys("15:34"))
            path = self.root / DAY / "state.json"
            path.parent.mkdir()
            state = dict(day=DAY, at=at("15:30").isoformat(), done=False)
            path.write_text(json.dumps(state))
            self.assertNotIn(key, self.keys("15:48"))
            self.assertIn(key, self.keys("15:49"))
            path.write_text(json.dumps(dict(state, done=True)))
            self.assertNotIn(key, self.keys("22:05"))

    def test_missing_close_when_paused_with_overnight_exposure(self):
        self.store.update_risk(paused=1)
        self.assertEqual(self.keys("15:29"), set())
        with self.store.tx() as c:
            c.execute("""INSERT INTO account_snapshots
                         (account_kind,snapshot_date,cash,holdings_json,nav,drawdown,created_at)
                         VALUES('paper','2026-12-22','59900','{"510300":100}','60000','0',?)""", (DAY,))
        self.assertEqual(self.keys("15:28"), set())
        self.assertEqual(self.keys("15:29"), {"dbp:close"})

    def test_guard_unknown_receipt_is_audited_once_across_restarts(self):
        from tools.feishu_notify import DeliveryUnknown
        issue = [guard.issue("dbp:backup", "备份", "需核验")]
        for lost, expected in (("alert", ["alert_unknown"]), ("recovery", ["alert", "recovery_unknown"])):
            outcomes = [DeliveryUnknown("no reply")]
            if lost == "recovery":
                outcomes.insert(0, {"errcode": 0})
            send, state = Mock(side_effect=outcomes), {}
            for minute in range(8):
                state = json.loads(json.dumps(state))
                guard.advance(state, issue if minute < 3 else [], at("15:30") + timedelta(minutes=minute), send)
            self.assertEqual([e["event"] for e in state["pending_events"]], expected)
            self.assertEqual(send.call_count, len(expected))
            self.assertEqual(state["incidents"], {})

    def test_holiday_and_pause_silence_missing_plan_but_not_unsettled_days(self):
        self.store.update_risk(paused=1)
        self.assertEqual(self.keys("11:00"), set())
        holiday = at("11:00") + timedelta(days=3)
        self.assertFalse(guard.collect_dbp(holiday)[0])
        with self.store.tx() as c:
            c.execute("INSERT INTO paper_obligations VALUES(?,'private','review',?,NULL,NULL)", (DAY, DAY))
        issues, evidence = guard.collect_dbp(holiday)
        self.assertEqual([i["key"] for i in issues], ["dbp:review"])
        self.assertNotIn("private", json.dumps((issues, evidence)))

    def test_installed_but_disabled_and_unreadable_db_never_create_database(self):
        self.store.path.unlink()
        for fields in self.units.values():
            fields.update(UnitFileState="disabled", ActiveState="inactive")
        self.assertIn("dbp:unit:ai-invest-dbp-web.service", self.keys("10:00"))
        self.http.assert_called_once()
        self.units["ai-invest-dbp-open.timer"].update(ActiveState="active", UnitFileState="enabled")
        keys = self.keys("10:00")
        self.assertIn("dbp:unit:ai-invest-dbp-plan.timer", keys)
        self.assertIn("dbp:database", keys)
        self.assertFalse(self.store.path.exists())

    def test_prolonged_dbp_failure_alerts_once_and_recovers_after_two_minutes(self):
        state = {}
        send = Mock(return_value={"errcode": 0})
        for hm in ("09:00", "09:01", "09:32"):
            guard.advance(state, guard.collect_dbp(at(hm))[0], at(hm), send)
        send.assert_called_once()
        self.window("close")
        for hm in ("09:34", "09:36", "09:37"):
            guard.advance(state, guard.collect_dbp(at(hm))[0], at(hm), send)
        self.assertEqual(send.call_count, 2)
        self.assertIn("恢复", send.call_args.args[0])
        self.assertEqual([e["event"] for e in state["pending_events"]], ["alert", "recovery"])

    def test_notice_outage_and_downstream_waiting_are_visible_without_duplicate_plan_alarm(self):
        self.store.event("prefetch_ok", {"notice_failures": {"159941": "private"}}, DAY)
        with patch.object(checks.settlement, "opening_balance", return_value={"opening": {"159941": 100}}):
            self.assertEqual(self.keys("08:38"), {"dbp:opening_notice"})
        self.window("preopen")
        self.window("auction")
        with self.store.tx() as conn:
            conn.executemany("INSERT INTO alert_checks VALUES(?,?,?,'waiting',NULL)",
                             [(DAY, slot, DAY) for slot in MINUTES[:63]])
        issues, evidence = guard.collect_dbp(at("10:35"))
        self.assertEqual({i["key"] for i in issues}, {"dbp:open", "dbp:followup", "dbp:observer"})
        self.assertEqual(evidence["ledger"]["observer"]["waiting"], 63)
        self.assertEqual(evidence["ledger"]["overdue"], ["open", "followup"])
        self.assertNotIn("private", json.dumps((issues, evidence)))
        self.assertIn("dbp:observer_gaps", self.keys("11:32"))
