import io
import json
import sqlite3
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from modules.etf_workspace.dbp import account, scheduler, notify, alerts, audit, server
from modules.etf_workspace.dbp.store import Store, CN
from modules.etf_workspace.dbp.strategy import feeds, live, engine, factors
from tools import service_logging

DAY = "2026-12-16"


def sample():
    prices = {s: (100.0 if s in factors.BONDS else 2.0) for s in factors.POOL}
    return dict(
        signal_source=live.SOURCE,
        prices=prices,
        asof="2026-12-15",
        index=3000,
        signal={"511010": 0.35, "510300": 0.2},
        auction={"510300": 200},
        adjusted=prices,
        leader="510300",
        bond="511010",
        reference_day=DAY,
    )


def tape(s, d, cutoff=None):
    return {
        f"{n // 60:02d}{n % 60:02d}": (sample()["prices"][s], 1000000)
        for n in (*range(571, 691), *range(781, 901))
    }


class PaperTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.store.initialize()
        self.live = self.start("strategy.live.market", return_value=sample())
        self.start("strategy.feeds.minutes", side_effect=tape)
        self.start("data.closing", return_value=sample()["prices"])
        self.start("data.opening_prints", return_value={"510300": (2.0, 200000), "511010": (2.0, 100000)})
        self.notify = self.start("notify.send", side_effect=AssertionError("paper must stay silent"))

    def start(self, name, **kwargs):
        mock = patch("modules.etf_workspace.dbp." + name, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def phase(self, phase, clock, expected="ok"):
        with patch.object(
            scheduler,
            "now_cn",
            return_value=datetime.fromisoformat(DAY + "T" + clock).replace(tzinfo=CN),
        ):
            with patch.object(scheduler, "now_iso", return_value=scheduler.now_cn().isoformat()):
                out = scheduler.run(phase, runtime=self.store.runtime, do_notify=True)
        self.assertEqual(out["status"], expected, out)
        return out

    def tick(self, clock, enabled="1"):
        now = datetime.fromisoformat(DAY + "T" + clock).replace(tzinfo=CN)
        with (
            patch.dict("os.environ", {alerts.SWITCH: enabled}),
            patch.object(alerts, "now_cn", return_value=now),
        ):
            return alerts.tick(self.store)

    def log_root(self):
        service_logging.reset()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict("os.environ", {"AI_INVEST_LOG_ROOT": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(service_logging.reset)
        return Path(temp.name)

    def day_log(self, root):
        return root / ("dbp-%s.log" % service_logging.today())

    @staticmethod
    def json_lines(text):
        entries = []
        for line in text.splitlines():
            start = line.find('{"')
            if start >= 0:
                try:
                    entries.append(json.loads(line[start:]))
                except ValueError:
                    pass
        return entries

    def test_paper_alerts_independent_from_settlement(self):
        sender = self.start("alerts.feishu_notify.send_text")
        self.phase("preopen", "08:45")
        self.tick("08:45:04", "0")
        sender.assert_not_called()
        for _ in range(2):
            self.assertTrue(self.tick("08:45:04"))
        self.assertEqual(sender.call_count, 1)
        self.assertIn("限价", sender.call_args.args[0])
        self.phase("preopen", "09:26")
        self.tick("09:26:03")
        self.assertIn("模拟成交 09:25", sender.call_args.args[0])
        self.phase("open", "09:33")
        self.tick("09:33:05")
        self.assertIn("模拟申报", sender.call_args.args[0])
        self.assertNotIn("模拟成交", sender.call_args.args[0])
        self.tick("09:34:04")
        self.assertIn("模拟成交 09:34", sender.call_args.args[0])
        self.assertEqual(sender.call_count, 4)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM paper_fills").fetchone()[0], 1)
        self.phase("followup", "10:33")
        self.tick("10:33:06")
        self.phase("close", "15:10")
        self.tick("15:10:04")
        self.assertEqual(sender.call_count, 4)
        self.assertTrue(all("纸面模拟" in c.args[0] for c in sender.call_args_list))
        with self.store.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM paper_alerts WHERE state='accepted'").fetchone()[0], 4
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM fills").fetchone()[0], 0)
            r = conn.execute(
                "select detail_json from events where event_type='paper_followup'"
            ).fetchone()
            self.assertEqual(json.loads(r[0])["fills"], 2)

    def test_auction_alert_retracted_when_open_never_commits(self):
        sender = self.start("alerts.feishu_notify.send_text")
        self.phase("preopen", "08:45")
        self.phase("preopen", "09:26")
        self.tick("09:26:03")
        self.assertIn("模拟成交 09:25", sender.call_args.args[0])
        self.phase("close", "15:25")
        self.tick("15:25:04")
        self.assertEqual(sender.call_count, 2)
        self.assertIn("撤销或修正 1 笔", sender.call_args.args[0])
        self.assertNotIn("限价", sender.call_args.args[0])
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM paper_fills").fetchone()[0], 0)

    def test_lost_minute_reconciles_without_resending_expired_orders(self):
        sender = self.start("alerts.feishu_notify.send_text")
        self.phase("preopen", "08:45")
        self.tick("08:55:00")
        sender.assert_not_called()
        self.phase("open", "09:33")
        self.phase("followup", "10:33")
        self.tick("10:33:04")
        self.tick("10:34:04")
        sender.assert_called_once()
        self.assertIn("漏报或变更", sender.call_args.args[0])
        self.assertNotIn("限价", sender.call_args.args[0])

    def test_feishu_retry_and_redaction(self):
        sender = self.start(
            "alerts.feishu_notify.send_text", side_effect=[RuntimeError("token=hide_me"), {}]
        )
        self.phase("preopen", "08:45")
        self.assertFalse(self.tick("08:45:02"))
        self.assertTrue(self.tick("08:45:06"))
        self.tick("08:45:08")
        self.assertEqual(sender.call_count, 2)
        with self.store.connect() as conn:
            events = [
                json.loads(row[0])
                for row in conn.execute(
                    "select detail_json from events where event_type='paper_delivery' order by id"
                )
            ]
            self.assertEqual([e["state"] for e in events], ["failed", "accepted"])
            self.assertNotIn("hide_me", str(events))
            self.assertEqual(events[1]["latency_ms"], 6000)
            report = audit.summary(conn, DAY)
            self.assertEqual(report["delivery"]["retries"], 1)
            self.assertEqual(report["accepted_p95_ms"], 6000)

    def test_alert_pause_during_fetch_and_no_trade_day(self):
        sender = self.start("alerts.feishu_notify.send_text")
        self.phase("preopen", "08:45")
        self.phase("open", "09:33")

        def pause(s, d, cutoff=None):
            self.store.update_risk(paused=1)
            return tape(s, d)

        with patch.object(feeds, "minutes", side_effect=pause):
            self.tick("09:33:04")
        sender.assert_not_called()

    def test_alert_idle_day_silent(self):
        sender = self.start("alerts.feishu_notify.send_text")
        self.live.return_value.update(signal=None)
        self.phase("preopen", "08:45")
        self.tick("08:45:12")
        self.phase("open", "09:33")
        with patch.object(feeds, "minutes", side_effect=AssertionError("idle account")):
            self.tick("09:33:07")
        sender.assert_not_called()

    def test_full_paper_session_is_idempotent_and_isolated(self):
        for job, time in [
            ("preopen", "08:45"),
            ("preopen", "09:26"),
            ("open", "09:33"),
            ("followup", "10:33"),
            ("close", "15:10"),
        ]:
            self.phase(job, time)
            self.phase(job, time, "duplicate")
        self.notify.assert_not_called()
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("select count(*) from orders").fetchone()[0], 0)
            self.assertEqual(conn.execute("select count(*) from fills").fetchone()[0], 0)
            self.assertEqual(conn.execute("select count(*) from paper_windows").fetchone()[0], 5)
            self.assertEqual(
                conn.execute("select count(*) from paper_sessions where complete=1").fetchone()[0], 1
            )
            stamp = conn.execute("select trade_time from paper_fills where symbol='511010'").fetchone()[
                0
            ]
            self.assertEqual(stamp, "09:34:00")
            snapshot = conn.execute("select * from account_snapshots").fetchone()
        pf = account.portfolio(self.store, "paper", sample()["prices"], as_of=DAY)
        self.assertEqual(pf["positions"], {"511010": 200, "510300": 6000})
        self.assertEqual(Decimal(pf["exact_nav"]), Decimal(snapshot["nav"]))
        self.assertEqual(Decimal(pf["exact_cash"]), Decimal(snapshot["cash"]))

    def test_pause_invalidates_old_plan_and_blocks_later_phases(self):
        self.phase("preopen", "08:45")
        self.store.update_risk(paused=1)
        self.phase("open", "09:33", "fail_closed")
        self.store.update_risk(paused=0)
        self.phase("open", "09:34", "fail_closed")
        with self.store.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM orders WHERE status='suggested'").fetchone()[0], 0
            )
            self.assertEqual(conn.execute("SELECT status FROM daily_plans").fetchone()[0], "cancelled")

    def test_bad_quote_date_or_weight_rejected(self):
        self.live.return_value.update(asof="2026-12-14")
        self.phase("preopen", "08:45", "fail_closed")
        self.live.return_value = sample()
        self.live.return_value["signal"]["510300"] = -0.05
        self.phase("preopen", "08:45", "fail_closed")
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("select count(*) from daily_plans").fetchone()[0], 0)

    def test_missing_plan_keeps_window_failures_but_groups_accepted_preopen_notification(self):
        self.live.side_effect = ValueError("停复牌公告未核验")
        with (patch.dict("os.environ", {"ETF_DBP_FAILURE_ALERTS": "1"}),
              patch.object(scheduler.feishu_notify, "send_text") as send):
            self.phase("preopen", "08:45", "fail_closed")
            self.phase("preopen", "08:55", "fail_closed")
            self.phase("preopen", "09:26", "fail_closed")
            self.phase("open", "09:33", "fail_closed")
            self.phase("followup", "10:33", "fail_closed")
            send.assert_called_once()
            with self.store.tx() as conn:
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM events WHERE event_type='paper_fail_closed'").fetchone()[0], 5)
                self.assertFalse(conn.execute("SELECT 1 FROM paper_windows").fetchone())
                conn.execute("UPDATE paper_alerts SET state='failed' WHERE slot='failure:preopen'")
            self.phase("followup", "10:34", "fail_closed")
            self.assertEqual(send.call_count, 2)
            self.assertIn("followup", send.call_args.args[0])

    def test_auction_retry_fills_missing_prints(self):
        good = {"511010": (2.0, 100000)}
        with patch("modules.etf_workspace.dbp.data.opening_prints", side_effect=[{"510300": (2.0, 200000)}, good]) as prints:
            self.phase("preopen", "08:45")
            self.assertEqual(self.phase("preopen", "09:26")["status"], "ok")
            self.assertEqual(self.phase("preopen", "09:27")["status"], "ok")
            self.assertEqual(self.phase("preopen", "09:28", "duplicate")["status"], "duplicate")
        self.assertEqual(prints.call_count, 2)
        self.assertEqual(prints.call_args_list[0].args[1], ["510300", "511010"])
        self.assertEqual(prints.call_args_list[1].args[1], ["511010"])
        with self.store.connect() as conn:
            payload = json.loads(
                conn.execute("select payload from paper_windows where day=? and phase='auction'", (DAY,)).fetchone()[0]
            )
        self.assertEqual(payload["prints"], {"510300": [2.0, 200000], "511010": [2.0, 100000]})

    def test_no_auction_evidence_no_credit_for_auction_or_session(self):
        self.phase("preopen", "08:45")
        self.assertEqual(self.phase("open", "09:33")["fills"], 0)
        self.phase("followup", "10:33")
        self.phase("close", "15:10")
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("select complete from paper_sessions").fetchone()[0], 0)

    def test_stale_source_never_published(self):
        self.live.return_value["signal_source"] = "frozen_core_live_bond"
        self.phase("preopen", "08:45", "fail_closed")
        self.phase("open", "09:33", "fail_closed")

    def test_missing_minute_never_silently_reused(self):
        self.phase("preopen", "08:45")
        with patch(
            "modules.etf_workspace.dbp.strategy.feeds.minutes", return_value={"0932": (2.0, 1000)}
        ):
            self.phase("open", "09:33", "fail_closed")
        self.phase("open", "09:34")
        self.phase("followup", "09:35", "fail_closed")

    def test_cold_cash_never_copies_previous_weights(self):
        self.live.return_value.update(signal=None, target={"511010": 0.35})
        out = self.phase("preopen", "08:45")
        self.assertFalse(out["orders"])
        self.phase("open", "09:33")
        self.phase("followup", "10:33")
        self.phase("close", "15:10")
        self.assertEqual(account.portfolio(self.store, "paper", {})["cash"], "60000.00")

    def test_minute_breach_blocks_second_window_even_after_recovery(self):
        self.phase("preopen", "08:45")
        self.phase("preopen", "09:26")
        self.phase("open", "09:33")

        def dip(s, d, cutoff=None):
            ticks = tape(s, d)
            if s == "510300":
                ticks["1000"] = (1.0, 10000)
            return ticks

        with patch.object(feeds, "minutes", side_effect=dip):
            out = self.phase("followup", "10:33")
            self.assertIn("drawdown_circuit_breaker_8pct", out["blocked"])
            self.phase("close", "15:10")
        self.assertEqual(self.store.get_risk()["paused"], 1)
        with self.store.connect() as conn:
            self.assertGreater(
                float(conn.execute("select worst_drawdown from paper_sessions").fetchone()[0]), 0.08
            )
        self.assertLess(float(self.store.get_risk()["last_drawdown"]), 0.08)

    def test_bond_and_exit_guards(self):
        self.assertIsNone(
            factors.bond_pick({s: [[200 - i, 200 - i, 1e7] for i in range(121)] for s in factors.BONDS})
        )
        self.assertIsNone(
            factors.bond_pick({s: [[i + 1, i + 1, 10] for i in range(121)] for s in factors.BONDS})
        )
        state = {}
        engine.exits(state, 1, {"513100"}, {"513100": 1.0}, None)
        ban, fire = engine.exits(state, 2, {"513100"}, {"513100": 0.94}, None)
        self.assertEqual(ban, {"513100", "159941"})
        self.assertEqual(ban, fire)
        self.assertEqual(engine.exits(state, 7, set(), {}, None)[0], set())

    def test_scheduler_logs_structured_file_and_sqlite_events(self):
        root = self.log_root()
        audit.setup("scheduler")
        self.live.return_value.update(source="tencent", observed={"markets": ["cn"]})
        self.phase("preopen", "08:45")
        self.phase("preopen", "08:45", "duplicate")
        log_path = self.day_log(root)
        self.assertTrue(log_path.is_file())
        raw = log_path.read_text(encoding="utf-8")
        self.assertIn("phase_done day=%s phase=preopen status=ok" % DAY, raw)
        self.assertIn("phase_duplicate day=%s phase=preopen" % DAY, raw)
        self.assertIn("phase=preopen run_id=", raw)
        self.assertIn("status=duplicate", raw)
        lines = self.json_lines(raw)
        names = [entry["event"] for entry in lines]
        self.assertIn("phase_start", names)
        self.assertIn("paper_preopen", names)
        self.assertIn("duplicate", names)
        pre = next(entry for entry in lines if entry["event"] == "paper_preopen")
        self.assertEqual(pre["day"], DAY)
        self.assertEqual(pre["phase"], "preopen")
        self.assertEqual(pre["status"], "ok")
        self.assertTrue(pre["run_id"])
        self.assertGreaterEqual(pre["elapsed_ms"], 0)
        self.assertEqual(pre["orders"], 1)
        self.assertEqual(pre["fills"], 0)
        self.assertEqual(pre["asof"], "2026-12-15T15:00:00+08:00")
        self.assertEqual(pre["sources"], "tencent")
        self.assertEqual(pre["signal_source"], live.SOURCE)
        self.assertEqual(pre["plan_kind"], "rebalance")
        self.assertTrue(pre["host"])
        with self.store.connect() as conn:
            rows = {
                kind: json.loads(detail)
                for kind, detail in conn.execute(
                    "SELECT event_type,detail_json FROM events WHERE plan_date=?", (DAY,)
                )
            }
            self.assertIn("phase_start", rows)
            self.assertIn("paper_preopen", rows)
            self.assertIn("duplicate", rows)
            self.assertEqual(rows["paper_preopen"]["run_id"], pre["run_id"])
            self.assertEqual(rows["paper_preopen"]["orders"], 1)
            self.assertEqual(rows["paper_preopen"]["fills"], 0)
            self.assertEqual(rows["paper_preopen"]["asof"], pre["asof"])
            self.assertEqual(rows["paper_preopen"]["plan_kind"], "rebalance")
            self.assertTrue(rows["phase_start"]["run_id"])
            self.assertEqual(rows["duplicate"]["status"], "duplicate")
            self.assertGreaterEqual(rows["duplicate"]["elapsed_ms"], 0)
            self.assertTrue(
                conn.execute(
                    "SELECT 1 FROM paper_windows WHERE day=? AND phase='preopen'", (DAY,)
                ).fetchone()
            )

    def test_fail_closed_logs_reason_source_and_host(self):
        root = self.log_root()
        audit.setup("scheduler")
        self.live.return_value.update(asof="2026-12-14", source="tencent")
        out = self.phase("preopen", "08:45", "fail_closed")
        self.assertIn("asof=2026-12-14", out["error"])
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("phase_failed day=%s phase=preopen status=fail_closed" % DAY, raw)
        lines = self.json_lines(raw)
        fail = next(entry for entry in lines if entry["event"] == "paper_fail_closed")
        self.assertEqual(fail["phase"], "preopen")
        self.assertEqual(fail["status"], "fail_closed")
        self.assertEqual(fail["error_type"], "ValueError")
        self.assertFalse(fail["locked"])
        self.assertEqual(fail["fetch_asof"], "2026-12-14")
        self.assertEqual(fail["fetch_source"], "tencent")
        self.assertTrue(fail["host"])
        self.assertIn("asof=2026-12-14", fail["reason"])
        with self.store.connect() as conn:
            detail = json.loads(
                conn.execute(
                    "SELECT detail_json FROM events WHERE event_type='paper_fail_closed'"
                ).fetchone()[0]
            )
        self.assertEqual(detail["run_id"], fail["run_id"])
        self.assertEqual(detail["error_type"], "ValueError")
        self.assertEqual(detail["fetch_asof"], "2026-12-14")
        self.assertTrue(detail["host"])

    def test_audit_redacts_secrets_and_logging_failures_never_crash(self):
        root = self.log_root()
        audit.setup("scheduler")
        audit.record(
            self.store,
            DAY,
            "probe",
            reason=(
                "send failed https://open.feishu.cn/open-apis/bot/v2/hook/s3cr3t "
                "token=supersecret"
            ),
        )
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertNotIn("s3cr3t", raw)
        self.assertNotIn("supersecret", raw)
        self.assertIn("[webhook已隐藏]", raw)
        with self.store.connect() as conn:
            detail = conn.execute(
                "SELECT detail_json FROM events WHERE event_type='probe'"
            ).fetchone()[0]
        self.assertNotIn("s3cr3t", detail)
        self.assertNotIn("supersecret", detail)
        with patch.object(audit.logger, "info", side_effect=RuntimeError("logger broken")):
            self.phase("preopen", "08:45")
        with patch.object(Store, "event", side_effect=RuntimeError("db event broken")):
            out = self.phase("open", "09:33")
        self.assertEqual(out["status"], "ok")
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("audit_store_failure", raw)

    def test_unwritable_log_root_falls_back_to_stderr(self):
        service_logging.reset()
        self.addCleanup(service_logging.reset)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        blocker = Path(temp.name) / "blocker"
        blocker.write_text("not a directory")
        env = patch.dict("os.environ", {"AI_INVEST_LOG_ROOT": str(blocker)})
        env.start()
        self.addCleanup(env.stop)
        err = io.StringIO()
        with redirect_stderr(err):
            audit.setup("scheduler")
            self.phase("preopen", "08:45")
        text = err.getvalue()
        self.assertIn("phase_done", text)
        self.assertIn('"event":"paper_preopen"', text)
        with self.store.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM events WHERE event_type='paper_preopen'"
                ).fetchone()[0],
                1,
            )

    def test_lock_failure_logged_and_store_log_failure_never_crashes(self):
        root = self.log_root()
        audit.setup("scheduler")
        with patch.object(
            Store, "tx", side_effect=sqlite3.OperationalError("database is locked")
        ):
            out = self.phase("preopen", "08:45", "fail_closed")
        self.assertIn("locked", out["error"])
        raw = self.day_log(root).read_text(encoding="utf-8")
        lines = self.json_lines(raw)
        fail = next(entry for entry in lines if entry["event"] == "paper_fail_closed")
        self.assertTrue(fail["locked"])
        self.assertEqual(fail["error_type"], "OperationalError")
        self.assertGreaterEqual(fail["elapsed_ms"], 0)
        self.assertIn("audit_store_failure", raw)

    def test_holiday_logs_to_file_and_events(self):
        root = self.log_root()
        audit.setup("scheduler")
        holiday = datetime.fromisoformat("2026-12-19T10:00").replace(tzinfo=CN)
        with patch.object(scheduler, "now_cn", return_value=holiday):
            out = scheduler.run("preopen", runtime=self.store.runtime)
        self.assertEqual(out["status"], "holiday")
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("holiday day=2026-12-19 job=preopen status=holiday", raw)
        lines = self.json_lines(raw)
        entry = next(item for item in lines if item["event"] == "holiday")
        self.assertEqual(entry["day"], "2026-12-19")
        self.assertEqual(entry["job"], "preopen")
        with self.store.connect() as conn:
            detail = json.loads(
                conn.execute(
                    "SELECT detail_json FROM events WHERE event_type='holiday'"
                ).fetchone()[0]
            )
        self.assertEqual(detail["job"], "preopen")
        self.assertEqual(detail["status"], "holiday")

    def test_scheduler_main_logs_task_failure_without_secrets(self):
        root = self.log_root()
        output = io.StringIO()
        with redirect_stdout(output):
            with patch.object(
                scheduler,
                "run",
                side_effect=RuntimeError(
                    "boom https://open.feishu.cn/open-apis/bot/v2/hook/s3cr3t token=hide_me"
                ),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    scheduler.main(["--job", "preopen", "--runtime", str(self.store.runtime)])
        self.assertEqual(ctx.exception.code, 1)
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("task_failure", raw)
        self.assertIn("task_failure job=preopen", raw)
        self.assertNotIn("s3cr3t", raw)
        self.assertNotIn("hide_me", raw)
        with self.store.connect() as conn:
            detail = json.loads(
                conn.execute(
                    "SELECT detail_json FROM events WHERE event_type='task_end' ORDER BY id DESC"
                ).fetchone()[0]
            )
        self.assertEqual((detail["job"], detail["status"]), ("preopen", "error"))
        self.assertIn("boom", detail["reason"])
        self.assertNotIn("s3cr3t", detail["reason"])
        self.assertNotIn("hide_me", detail["reason"])

    def test_scheduler_main_records_task_end_for_success(self):
        root = self.log_root()
        audit.setup("scheduler")
        output = io.StringIO()
        with redirect_stdout(output), patch.object(
            scheduler,
            "run",
            return_value=dict(status="ok", orders=[{"symbol": "510300"}], fills=1, blocked=[]),
        ):
            scheduler.main(["--job", "open", "--date", DAY, "--runtime", str(self.store.runtime)])
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("task_end day=%s job=open status=ok" % DAY, raw)
        with self.store.connect() as conn:
            rows = audit.executions(conn, DAY, 100)
        row = next(item for item in rows if item["job"] == "open")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["summary"]["orders"], 1)
        self.assertEqual(row["summary"]["fills"], 1)
        self.assertGreaterEqual(row["elapsed_ms"], 0)

    def test_alerts_startup_failure_and_lifecycle_logged(self):
        root = self.log_root()
        audit.setup("alerts")
        with patch.dict("os.environ", {"ETF_DBP_RUNTIME": str(self.store.runtime), alerts.SWITCH: "0"}):
            with self.assertRaises(RuntimeError):
                alerts.main()
        today = datetime.now(CN).date().isoformat()
        with self.store.connect() as conn:
            rows = audit.executions(conn, today, 100)
        failure = next(item for item in rows if item["job"] == "alerts")
        self.assertEqual(failure["status"], "startup_failed")
        self.assertIn("缺失", failure["summary"]["reason"])
        with patch.dict("os.environ", {"ETF_DBP_RUNTIME": str(self.store.runtime), alerts.SWITCH: "1"}), \
             patch.object(alerts.feishu_notify, "is_configured", return_value=True), \
             patch.object(alerts, "tick", return_value=True), \
             patch.object(alerts, "sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                alerts.main()
        with self.store.connect() as conn:
            rows = audit.executions(conn, today, 100)
        alerts_rows = [item for item in rows if item["job"] == "alerts"]
        self.assertEqual([item["status"] for item in alerts_rows], ["error", "started", "startup_failed"])
        self.assertIn("KeyboardInterrupt", alerts_rows[0]["summary"]["reason"])
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("task_end day=%s job=alerts status=startup_failed" % today, raw)
        self.assertIn("task_end day=%s job=alerts status=started" % today, raw)

    def test_execution_history_normalizes_legacy_events_and_prefers_task_end(self):
        audit.setup("scheduler")
        audit.record(self.store, DAY, "prefetch_ok", elapsed_ms=5, fetched_at="2026-12-16T08:15:00+08:00")
        audit.record(self.store, DAY, "paper_preopen", phase="preopen", status="ok", elapsed_ms=7, orders=1, run_id="r1")
        audit.record(self.store, DAY, "paper_fail_closed", phase="open", status="fail_closed", reason="stale", elapsed_ms=3, run_id="r2")
        audit.record(self.store, DAY, "duplicate", phase="preopen", status="duplicate", elapsed_ms=1, run_id="r3")
        audit.record(self.store, DAY, "task_failure", job="close", reason="boom")
        audit.record(self.store, DAY, "holiday", job="preopen", status="holiday")
        audit.record(self.store, DAY, "daily_backup_ok", job="daily_backup")
        audit.record(self.store, DAY, "alert_error", slot="0933", reason="tick failed", elapsed_ms=2)
        audit.store_event(self.store, DAY, "phase_start", phase="preopen", run_id="r1")
        audit.store_event(self.store, DAY, "phase_start", phase="followup", run_id="r4")
        with self.store.connect() as conn:
            legacy = audit.executions(conn, DAY, 100)
        by_job = {}
        for row in legacy:
            by_job.setdefault(row["job"], []).append(row["status"])
        self.assertEqual(by_job["prefetch"], ["ok"])
        self.assertEqual(by_job["preopen"], ["holiday", "duplicate", "ok"])
        self.assertEqual(by_job["open"], ["fail_closed"])
        self.assertEqual(by_job["close"], ["error"])
        self.assertEqual(by_job["daily_backup"], ["ok"])
        self.assertEqual(by_job["alerts"], ["error"])
        self.assertEqual(by_job["followup"], ["started"])
        self.assertNotIn("started", [r["status"] for r in legacy if r["job"] == "preopen"])
        preopen_fail = next(row for row in legacy if row["job"] == "open")
        self.assertEqual(preopen_fail["summary"]["reason"], "stale")
        audit.task_end(self.store, DAY, "preopen", "ok", elapsed_ms=7, orders=2, run_id="r1")
        with self.store.connect() as conn:
            rows = audit.executions(conn, DAY, 100)
        preopen = [row for row in rows if row["job"] == "preopen"]
        self.assertEqual(sorted(row["status"] for row in preopen), ["duplicate", "holiday", "ok"])
        canonical = next(row for row in preopen if row["status"] == "ok")
        self.assertEqual(canonical["summary"]["orders"], 2)
        self.assertNotIn("started", [row["status"] for row in preopen])

    def test_executions_keep_alert_errors_and_other_run_failures(self):
        audit.task_end(self.store, DAY, "alerts", "started", elapsed_ms=1, run_id="a1")
        audit.record(self.store, DAY, "alert_error", run_id="a1", slot="0933", reason="tick failed", elapsed_ms=2)
        audit.store_event(self.store, DAY, "phase_start", phase="open", run_id="r1")
        audit.record(
            self.store, DAY, "paper_fail_closed", phase="open", status="fail_closed",
            reason="first", run_id="r1", elapsed_ms=11,
        )
        audit.store_event(self.store, DAY, "phase_start", phase="open", run_id="r2")
        audit.task_end(self.store, DAY, "open", "ok", elapsed_ms=12, orders=1, run_id="r2")
        audit.store_event(self.store, DAY, "phase_start", phase="followup", run_id="r3")
        with self.store.connect() as conn:
            rows = audit.executions(conn, DAY, 100)
        alerts = [row for row in rows if row["job"] == "alerts"]
        self.assertEqual([row["status"] for row in alerts], ["error", "started"])
        self.assertEqual(alerts[0]["summary"]["reason"], "tick failed")
        opens = [row for row in rows if row["job"] == "open"]
        self.assertEqual([row["status"] for row in opens], ["ok", "fail_closed"])
        self.assertEqual(opens[1]["summary"]["reason"], "first")
        self.assertNotIn("started", [row["status"] for row in opens])
        self.assertEqual(
            [row["status"] for row in rows if row["job"] == "followup"], ["started"]
        )

    def test_executions_correlate_legacy_task_end_without_run_id(self):
        audit.record(
            self.store, DAY, "paper_fail_closed", phase="open", status="fail_closed",
            reason="stale", run_id="r1", elapsed_ms=11,
        )
        audit.record(
            self.store, DAY, "paper_fail_closed", phase="open", status="fail_closed",
            reason="other", run_id="r2", elapsed_ms=12,
        )
        audit.task_end(self.store, DAY, "open", "fail_closed", elapsed_ms=11, reason="stale")
        with self.store.connect() as conn:
            rows = audit.executions(conn, DAY, 100)
        opens = [row for row in rows if row["job"] == "open"]
        self.assertEqual([row["status"] for row in opens], ["fail_closed", "fail_closed"])
        self.assertEqual(
            sorted(row["summary"]["reason"] for row in opens), ["other", "stale"]
        )

    def test_executions_mark_reconcile_and_minute_revision(self):
        audit.store_event(
            self.store, DAY, "phase_start", phase="close", run_id="rec1", reconcile=True
        )
        audit.record(
            self.store, DAY, "paper_close", phase="close", run_id="rec1", reconcile=True,
            blocked=["minute_revision"],
        )
        audit.task_end(
            self.store, DAY, "reconcile", "ok", run_id="rec1", blocked=["minute_revision"]
        )
        with self.store.connect() as conn:
            rows = audit.executions(conn, DAY, 100)
        self.assertEqual([(row["job"], row["status"]) for row in rows], [("reconcile", "ok")])
        self.assertIn("minute_revision", rows[0]["summary"]["blocked"])

    def test_scheduler_main_reconcile_task_end_is_not_plain_close(self):
        self.log_root()
        audit.setup("scheduler")
        output = io.StringIO()
        with redirect_stdout(output), patch.object(
            scheduler, "reconcile",
            return_value=dict(status="ok", phase="close", orders=[], fills=0, blocked=[]),
        ):
            scheduler.main(["--reconcile", "--date", DAY, "--runtime", str(self.store.runtime)])
        with self.store.connect() as conn:
            rows = audit.executions(conn, DAY, 100)
        self.assertEqual([(row["job"], row["status"]) for row in rows], [("reconcile", "ok")])

    def test_logs_api_returns_execution_history(self):
        audit.setup("web")
        audit.record(self.store, DAY, "paper_preopen", phase="preopen", status="ok", elapsed_ms=12, orders=1)
        audit.task_end(self.store, DAY, "open", "ok", elapsed_ms=7, orders=0)

        class FakeHandler:
            store = self.store

        out = server.Handler.logs(FakeHandler(), DAY, {"limit": ["10"]})
        self.assertEqual(out["date"], DAY)
        self.assertEqual([row["job"] for row in out["rows"]], ["open", "preopen"])
        self.assertEqual(out["rows"][0]["elapsed_ms"], 7)
        self.assertEqual(out["rows"][1]["summary"]["orders"], 1)

    def test_alert_delivery_attempts_and_results_logged(self):
        root = self.log_root()
        audit.setup("alerts")
        self.start(
            "alerts.feishu_notify.send_text",
            side_effect=[
                RuntimeError(
                    "failed https://open.feishu.cn/open-apis/bot/v2/hook/s3cr3t token=hide_me"
                ),
                {},
            ],
        )
        self.phase("preopen", "08:45")
        self.assertFalse(self.tick("08:45:02"))
        self.assertTrue(self.tick("08:45:06"))
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertNotIn("s3cr3t", raw)
        self.assertNotIn("hide_me", raw)
        self.assertIn("alert_attempt", raw)
        self.assertIn("alert_delivery", raw)
        self.assertIn("state=failed", raw)
        self.assertIn("state=accepted", raw)
        lines = self.json_lines(raw)
        attempts = [entry for entry in lines if entry["event"] == "alert_attempt"]
        deliveries = [entry for entry in lines if entry["event"] == "paper_delivery"]
        self.assertEqual([entry["attempt"] for entry in attempts], [1, 2])
        self.assertEqual([entry["state"] for entry in deliveries], ["failed", "accepted"])
        self.assertEqual(attempts[0]["channel"], "feishu")

    def test_server_logs_http_errors_without_query_or_cookies(self):
        root = self.log_root()
        audit.setup("web")
        handler = object.__new__(server.Handler)
        handler.command = "GET"
        handler.path = "/api/dbp/status?date=2026-12-01&token=supersecret"
        handler.log_message(
            '"%s" %s %s',
            "GET /api/dbp/status?token=supersecret",
            "500",
            "-",
        )
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("http_error", raw)
        self.assertNotIn("supersecret", raw)
        entry = next(item for item in self.json_lines(raw) if item["event"] == "http_error")
        self.assertEqual(entry["status"], 500)
        self.assertEqual(entry["method"], "GET")
        self.assertEqual(entry["path"], "/api/dbp/status")

    def test_control_pause_and_resume_logged(self):
        root = self.log_root()
        audit.setup("web")

        class FakeHandler:
            def __init__(self, store):
                self.store = store
                self.sent = []

            def send_json(self, code, payload):
                self.sent.append((code, payload))

        handler = FakeHandler(self.store)
        server.Handler.control(handler, {"paused": True})
        server.Handler.control(handler, {"paused": False})
        raw = self.day_log(root).read_text(encoding="utf-8")
        self.assertIn("action=pause", raw)
        self.assertIn("action=resume", raw)
        with self.store.connect() as conn:
            events = [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT detail_json FROM events WHERE event_type='control' ORDER BY id"
                )
            ]
        self.assertEqual([event["action"] for event in events], ["pause", "resume"])
        self.assertEqual([event["paused"] for event in events], [True, False])


class NotificationTests(TestCase):
    def test_disable_switch_precedes_channel_list(self):
        with patch.dict("os.environ", ETF_DBP_NOTIFY_ENABLE="0", ETF_DBP_NOTIFY_CHANNELS="feishu"):
            self.assertEqual(notify.send("test"), {"skipped": True})


class MarketTests(TestCase):
    def test_vix_single_day_bridge_requires_verified_exchange_close(self):
        q = dict(
            symbol=".VIX",
            code=0,
            type="INDEX",
            last_time="2026-12-15T16:15:01.000-0500",
            last="25.40",
            change="+0.79",
            previous_day_closing="24.61",
        )

        def quote(**changes):
            with patch.object(
                feeds, "fetch", return_value='"quote":{"data":[' + json.dumps(q | changes) + "]}"
            ):
                return feeds.vix_close({"2026-12-14": 24.61}, "2026-12-15")

        self.assertEqual(quote(), 25.4)
        for bad in (
            dict(symbol=".VXN"),
            dict(previous_day_closing=24.5),
            dict(last=25.7),
            dict(last_time="2026-12-15T15:58:00-0500"),
            dict(last_time="2026-12-14T16:15:00-0500"),
        ):
            with self.assertRaises(ValueError):
                quote(**bad)
        with self.assertRaises(ValueError):
            feeds.vix_close({"2026-12-11": 24.61}, "2026-12-15")
