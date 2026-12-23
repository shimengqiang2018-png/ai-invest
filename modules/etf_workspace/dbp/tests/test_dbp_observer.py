"""Faults between committed paper windows, the dashboard and the read-only observer."""

import io
import json
import os
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tools import feishu_notify
from .. import alerts, audit, prefetch, scheduler, server
from ..store import Store
from ..strategy import feeds, live
from .test_dbp_paper import DAY, sample, tape


def time_at(t):
    return datetime.fromisoformat(f"{DAY}T{t}+08:00")


class ObserverTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(directory)
        self.store.initialize()
        self.handler = SimpleNamespace(store=self.store)
        self.enterContext(patch.dict(os.environ, {alerts.SWITCH: "1", "ETF_DBP_RUNTIME": directory}))
        self.send = self.enterContext(patch.object(feishu_notify, "send_text"))
        self.market = self.enterContext(patch.object(live, "market", return_value=sample()))
        self.enterContext(patch.object(feeds, "minutes", side_effect=tape))
        self.enterContext(patch.object(scheduler.data, "closing", return_value=sample()["prices"]))
        self.enterContext(patch.object(scheduler.data, "opening_prints", return_value={"510300": (2., 200000)}))

    def phase(self, name, t, status="ok"):
        with patch.object(scheduler, "now_cn", return_value=time_at(t)), \
             patch.object(scheduler, "now_iso", return_value=time_at(t).isoformat()):
            result = scheduler.run(name, runtime=self.store.runtime, do_notify=False)
        self.assertEqual(result["status"], status, result)

    def tick(self, t):
        with patch.object(alerts, "now_cn", return_value=time_at(t)):
            return alerts.tick(self.store)

    def status(self, t):
        with patch.object(server, "now_cn", return_value=time_at(t)):
            out = server.Handler.status(self.handler, DAY)
            self.assertEqual(server.Handler.readiness(self.handler, DAY), out["readiness"])
        return out

    def test_readiness_tracks_deadlines_successful_retry_and_combined_locks(self):
        self.assertEqual(server.Handler.readiness(self.handler, "2026-12-19")["stage"], "holiday")
        self.store.snapshot_put("paper:2026-12-15:close", {"prices": sample()["prices"]})
        self.market.side_effect = RuntimeError("upstream unavailable")
        self.phase("preopen", "08:45", "fail_closed")
        failed = self.status("09:20")["readiness"]
        self.assertEqual(failed["stage"], "overdue")
        self.assertIn("missing_preopen", failed["reasons"])
        self.assertFalse(failed["ready"])
        self.assertIsNone(failed["data_coverage"])
        self.market.side_effect = None
        self.phase("preopen", "08:55")
        self.assertIsNone(self.status("09:20")["error"])
        self.phase("preopen", "09:26")
        self.phase("open", "09:33")
        progress = self.status("10:00")["readiness"]
        self.assertTrue(progress["ready"], progress)
        self.assertEqual(progress["expected_window"], "open")
        self.store.update_risk(paused=1, breaker_active=1)
        progress = self.status("10:00")["readiness"]
        self.assertTrue({"drawdown_breaker_active", "manual_paused"} <= set(progress["reasons"]))
        self.assertFalse(progress["ready"])

    def test_prefetch_failure_then_verified_coverage_and_late_timer_skip(self):
        day = date.fromisoformat(DAY)
        seq = {(day - timedelta(days=i)).isoformat(): 1.1 for i in range(1, 50)}
        values = {s: seq for s in feeds.FX_LAGS}
        values.update({s: {"2026-12-15": 2.0} for s in feeds.OVERSEAS_EQUITY_VOL})
        sources = {s: "local fixture" for s in values}
        with patch.object(prefetch.halts, "prefetch", return_value={}), patch.object(prefetch.audit, "setup"), redirect_stdout(io.StringIO()), \
             patch.object(feeds, "overseas", side_effect=[OSError("offline"), (values, sources)]) as get:
            with patch.object(prefetch, "now_cn", return_value=time_at("08:15")):
                self.assertEqual(prefetch.main([]), 1)
            self.assertIsNotNone(self.status("08:16")["error"])
            feeds._write_overseas_cache(DAY, values, sources)
            with patch.object(prefetch, "now_cn", return_value=time_at("08:25")):
                self.assertEqual(prefetch.main([]), 0)
            current = self.status("08:26")
            self.assertIsNone(current["error"])
            self.assertTrue(current["readiness"]["ready"])
            eur = current["readiness"]["prefetch"]["latest"]["DEXUSEU"]
            self.assertEqual((eur["latest"], eur["count"]), ("2026-12-06", 21))
            with patch.object(prefetch, "now_cn", return_value=time_at("19:20")):
                self.assertEqual(prefetch.main([]), 0)
            self.assertEqual(get.call_count, 2)

    def test_missed_minute_never_counts_as_live_even_after_recovery(self):
        with self.store.tx() as c:
            c.executemany(
                "INSERT INTO alert_checks(day,slot,checked_at,status) VALUES(?,?,?,'checked')",
                [(DAY, t, time_at(t[:2]+":"+t[2:]+":04").isoformat()) for t in alerts.MINUTES if t != "0958"],
            )
        self.assertEqual(alerts.recover_missed_minutes(self.store, time_at("11:31")), ["0958"])
        self.assertEqual(alerts.recover_missed_minutes(self.store, time_at("14:00")), [])
        with self.store.connect() as c:
            checks = audit.deliveries(c, DAY)["checks"]
            self.assertEqual((checks["checked"], checks["missed"]), (117, 1))

    def test_missing_first_slot_early_restart_and_invalid_plan(self):
        self.assertTrue(self.tick("09:35:01"))
        self.assertFalse(self.tick("09:35:04"))
        with self.store.connect() as c:
            rows = dict(c.execute("SELECT slot,status FROM alert_checks"))
        self.assertEqual(rows, {"0933":"missed", "0934":"missed", "0935":"waiting"})
        self.send.assert_not_called()

    def test_valuation_review_distinguishes_a_real_risk_lock_and_is_not_resent(self):
        receipt = dict(orders=[], fills=[], blocked=["valuation_only"], paused=0)
        with self.store.tx() as conn:
            conn.execute("INSERT INTO paper_windows VALUES(?,?,?,?)",
                         (DAY, "close", json.dumps(receipt), time_at("19:51").isoformat()))
        self.tick("19:52")
        self.tick("19:53")
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertIn("仅按已确认的账务估值", message)
        self.assertNotIn("暂停", message)
        self.assertNotIn("熔断", message)
        with self.store.connect() as conn:
            receipt["paused"] = 1
            paused = alerts.reconciliation(conn, DAY, "close", receipt)
            self.assertIn("结算时账户已暂停。", paused)
            receipt["blocked"].append(scheduler.risk.BREAKER)
            breached = alerts.reconciliation(conn, DAY, "close", receipt)
            self.assertIn("8% 回撤熔断已触发", " ".join(breached))

    def test_recovery_after_both_review_slots_is_once_and_contains_no_new_tickets(self):
        self.phase("preopen", "08:45")
        self.phase("preopen", "09:26")
        self.tick("09:26:04")
        self.phase("open", "09:33")
        self.tick("09:33:04")
        self.phase("followup", "10:33")
        with self.store.connect() as c:
            fills = [tuple(r) for r in c.execute("SELECT * FROM paper_fills")]
        self.send.reset_mock()
        self.tick("10:35:04")
        self.tick("13:00:00")
        self.phase("close", "15:10")
        self.tick("15:10:08")
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertIn("历史成交核对", message)
        self.assertIn("09:34", message)
        self.assertNotIn("模拟申报", message)
        self.assertNotIn("限价", message)
        with self.store.connect() as c:
            self.assertEqual(fills, [tuple(r) for r in c.execute("SELECT * FROM paper_fills")])
            row = c.execute("SELECT status,recovered_at FROM alert_checks WHERE slot='0934'").fetchone()
            self.assertEqual(row[0], "missed")
            self.assertTrue(row[1])

    def test_unknown_delivery_never_replayed_and_stale_claim_is_visible(self):
        self.phase("preopen", "08:45")
        self.send.side_effect = TimeoutError("no reliable acknowledgement")
        self.assertTrue(self.tick("08:45:04"))
        self.assertTrue(self.tick("08:45:09"))
        self.send.assert_called_once()
        with self.store.tx() as c:
            c.execute("INSERT INTO paper_alerts VALUES(?,?,'sending',1,?,?)",
                      (DAY, "failure", time_at("08:45:05").isoformat(), "{}"))
        self.tick("08:55:05")
        self.assertEqual(self.status("08:56")["delivery"]["unknown"], 2)
        self.send.assert_called_once()

    def test_alert_rejected_and_ambiguous_responses_are_distinct(self):
        cfg = {"webhook_url":"https://open.feishu.cn/open-apis/bot/v2/hook/mock"}
        with patch.object(feishu_notify.urllib.request,"urlopen") as fake:
            read = fake.return_value.__enter__.return_value.read
            read.side_effect = [TimeoutError(), b"{}", b'{ "code": 0, "StatusCode": 1 }', b'{"code": 99}']
            for _ in range(3):
                with self.assertRaises(feishu_notify.DeliveryUnknown):
                    feishu_notify._send(cfg, "text", "fixture")
            with self.assertRaisesRegex(RuntimeError, "未受理"):
                feishu_notify._send(cfg, "text", "fixture")

    def test_backup_failure_visible_after_close_until_successful_retry(self):
        for job, clock in (("preopen", "08:45"), ("preopen", "09:26"), ("open", "09:33"),
                           ("followup", "10:33"), ("close", "15:10")):
            self.phase(job, clock)
        with patch.dict(os.environ, ETF_DBP_DAILY_BACKUP="1"), patch.object(audit, "setup"), \
             patch.object(scheduler, "now_cn", return_value=time_at("15:25")), redirect_stdout(io.StringIO()), \
             patch("modules.etf_workspace.dbp.backup.daily_backup", side_effect=[OSError("disk full"), {}]):
            with self.assertRaises(SystemExit):
                scheduler.main(["--job", "close", "--no-notify"])
            status = self.status("15:26")
            self.assertFalse(status["readiness"]["ready"])
            self.assertIn("disk full", status["error"]["reason"])
            scheduler.main(["--job", "close", "--no-notify"])
            self.assertTrue(self.status("15:27")["readiness"]["ready"])
