"""Isolated fault injections. December conditions are constructed, not captured production data."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal as D
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from .. import alerts, backup, data, diagnostics, minute_review, paper, prefetch, scheduler, settlement
from ..store import CN, Store
from ..strategy import deadlines, execution, feeds, halts, live, quote_evidence
from . import test_dbp_checkpoint as cp, test_dbp_halts as notices, test_dbp_settlement as scenario
from .test_dbp_feeds import FakeResponse

DAY = scenario.D1
S, B = scenario.S, scenario.B


def clock(at):
    return datetime.fromisoformat(DAY + "T" + at).replace(tzinfo=CN)


def prints(symbol, price=2.):
    result = data.AuctionPrints()
    result[symbol] = (price, 1000000)
    result.timestamps[symbol] = "20261216092503"
    return result


class WindowTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ETF_DBP_EXECUTION_AUDIT="1",
                                     ETF_DBP_NOTICE_RECHECK="1", ETF_DBP_WINDOW_BUDGET="1"))
        self.case = scenario.SettlementTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.store = self.case.store
        self.case.start(DAY, {S: .2, B: .2}, auction={S: 100, B: 100})

    def auction(self, *responses):
        self.case.stage(0)
        at = clock("09:26")
        with patch.object(data, "opening_prints", side_effect=responses):
            return [scheduler._advance(self.store, DAY, "auction", at) for _ in responses]

    def test_window_comparison_cannot_borrow_a_future_stage_or_write_a_receipt(self):
        from . import window_shadow
        self.case.start(DAY, {S: .2}, auction={S: 100})
        with (patch.object(data, "opening_prints", return_value=prints(S)),
              patch.object(scheduler, "now_iso", side_effect=lambda: scheduler.now_cn().isoformat())):
            self.case.finish()
        before = backup.ledger(self.store.path)
        early = window_shadow.inspect(self.store.path, clock("09:34"))
        self.assertIn("unknown", early["comparison"]["followup"])
        self.assertNotIn("close", early["comparison"])
        late = window_shadow.inspect(self.store.path, clock("15:11"))
        self.assertEqual(late["comparison"]["close"]["nav"], self.case.row(DAY, "close")["nav"])
        self.assertEqual(backup.ledger(self.store.path), before)
        windows = {p: self.case.row(DAY, p) for p in (*scheduler.PHASES, "auction")}
        removed = windows["followup"]["orders"].pop()
        removed_fill = windows["followup"]["fills"].pop()
        diff = window_shadow.compare(DAY, windows)["followup"]
        self.assertEqual(diff["orders"]["missing"], [window_shadow.ticket(removed)])
        self.assertEqual(diff["fills"]["missing"], [settlement.receipt_key(removed_fill)])

    def test_no_plan_valuation_reports_unknown_exit_then_rebound_stays_shadow(self):
        from .. import close_audit
        self.case.start(DAY, {S: .2})
        self.case.market.return_value.update(leader=None)
        self.case.finish()
        self.case.start(scenario.D2)
        self.case.market.return_value.update(leader=None)
        self.case.finish()
        self.case.start(scenario.D3)
        self.case.market.side_effect = TimeoutError("offline")
        self.case.stage(0, "fail_closed")
        self.case.closing.return_value = feeds.MarketRows({S: 2.}, source={S: "tdx"})
        self.case.stage(4)
        alternate = feeds.MinuteTape(self.case.minutes(S, scenario.D3), source="tencent")
        with (patch.object(close_audit.checkpoint, "latest", return_value=None),
              patch.object(live, "_load_runtime", return_value=None),
              patch.object(feeds, "minutes", return_value=alternate)):
            summary = close_audit.inspect(self.store.runtime, scenario.D3, self.store.runtime)
        self.assertFalse(summary["complete"])
        self.assertIsNone(summary["execution"]["gaps"])
        self.case.start(scenario.D4)
        view = dict(self.case.market.return_value, leader=None)

        def history(day, runtime, staged):
            staged["missed_steps"] = [dict(day=scenario.D3, index=3002, adjusted={S: 1.89},
                                           leader=None, signal=None)]
            return view

        self.case.market.side_effect = history
        with patch.object(live, "commit_checkpoint") as commit:
            self.case.stage(0)
            commit.assert_called_once()
        plan = self.case.row(scenario.D4, "preopen")["plan"]
        shadow = plan["execution_audit"]["exit_shadow"]
        self.assertEqual(shadow["pending"], {S: 6000})
        self.assertEqual(shadow["unknown_since"], scenario.D3)
        self.assertEqual(plan["wanted"], {S: 6000})
        self.assertFalse(plan["exiting"] or plan["buy_active"])
        self.assertEqual([row["index"] for row in shadow["steps"]], [3002, 3003])
        self.case.stage(0, "duplicate")
        self.assertEqual(self.case.row(scenario.D4, "preopen")["plan"], plan)

    def test_successful_recheck_after_transient_timeout_never_changes_plan(self):
        s = notices.S
        self.case.start(DAY, {s: .2})
        self.enterContext(patch.object(halts, "now_cn", side_effect=lambda: scheduler.now_cn()))
        bars = {t: (2., 0 if t <= "1030" else 1000000) for t in feeds.SESSION_MINUTES}
        with patch.object(notices.notices, "read_json", side_effect=notices.notice):
            self.case.finish(1)
            frozen = self.case.row(DAY, "preopen")
            with patch.object(notices.notices, "read_json", side_effect=TimeoutError()):
                self.case.stage(2, "fail_closed")
            with (patch.object(feeds, "minutes", return_value=feeds.MinuteTape(bars, source="tdx")),
                  patch.object(scheduler, "now_cn", return_value=clock("09:34"))):
                self.assertEqual(scheduler.open_orders(self.store, DAY, False)["status"], "ok")
                self.case.stage(3)
                self.case.stage(4)
        self.assertEqual(self.case.row(DAY, "preopen"), frozen)
        self.assertEqual([f["trade_time"] for f in self.case.row(DAY, "followup")["fills"]], ["10:32:00"])

    def test_two_processes_merge_disjoint_prints_no_stale_overwrite(self):
        results = self.auction(prints(S), prints(B), {}, prints(B))
        # Both processes calculated against the same missing window.
        code = """
from modules.etf_workspace.dbp import scheduler
from modules.etf_workspace.dbp.tests.test_dbp_stability import DAY, clock
import json,sys
scheduler.now_cn = lambda: clock("09:26")
print(scheduler._commit(scheduler.Store(sys.argv[1]), DAY, "auction", json.loads(sys.argv[2]))["status"])
"""
        jobs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(self.store.runtime), json.dumps(row)],
                                 stdout=subprocess.PIPE, text=True) for row in results[:2]]
        for job in jobs:
            output, _ = job.communicate(timeout=15)
            self.assertEqual((job.returncode, output.strip()), (0, "ok"))
        before = self.case.row(DAY, "auction")
        self.assertEqual(set(before["timestamps"]), {S, B})
        self.assertEqual(before["attempts"], 2)
        with patch.object(scheduler, "now_cn", return_value=clock("09:27")):
            for row in results[2:]:
                self.assertEqual(scheduler._commit(self.store, DAY, "auction", row)["status"], "duplicate")
        self.assertEqual(before, self.case.row(DAY, "auction"))
        self.assertEqual(self.case.stage(2)["fills"], 2)
        self.case.stage(2, "duplicate")
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0], 2)
            settlement.verify_window(conn, DAY, "open")

    def test_conflict_blocks_open_and_never_replaces_winner(self):
        a, b, invalid = self.auction(prints(S), prints(S, 2.01), prints(B))
        invalid["timestamps"][B] = "20261215092500"
        with patch.object(scheduler, "now_cn", return_value=clock("09:26")):
            scheduler._commit(self.store, DAY, "auction", a)
            with self.assertRaisesRegex(ValueError, "凭证"):
                scheduler._commit(self.store, DAY, "auction", invalid)
            self.assertEqual(scheduler._commit(self.store, DAY, "auction", b)["status"], "fail_closed")
        self.assertEqual(self.case.row(DAY, "auction")["prints"], {S: [2., 1000000]})
        self.case.stage(2, "fail_closed")
        with self.store.connect() as c:
            self.assertTrue(settlement.evidence_conflict(c, DAY))
            self.assertIsNone(alerts.observe(c, DAY, "auction", clock("09:28")))
            self.assertFalse(c.execute("SELECT 1 FROM paper_fills").fetchone())

    def test_parent_changed_or_clock_expired_during_commit_rolls_back(self):
        self.case.finish(1)
        at = clock("09:33")
        stale = scheduler._advance(self.store, DAY, "open", at)
        with self.store.tx() as c:
            payload = settlement.window(c, DAY, "auction")
            payload["prints"][S][0] += .01
            c.execute("UPDATE paper_windows SET payload=? WHERE phase='auction'", (json.dumps(payload),))
        with patch.object(scheduler, "now_cn", return_value=at):
            with self.assertRaisesRegex(ValueError, "上游窗口"):
                scheduler._commit(self.store, DAY, "open", stale)
        retry = scheduler._advance(self.store, DAY, "open", at)
        with patch.object(scheduler, "now_cn", side_effect=[at, clock("09:35")]):
            with self.assertRaisesRegex(ValueError, "窗口"):
                scheduler._commit(self.store, DAY, "open", retry)
        self.assertIsNone(self.case.row(DAY, "open"))
        with self.store.connect() as c:
            self.assertFalse(c.execute("SELECT 1 FROM paper_fills").fetchone())
        self.case.stage(2)

    def test_no_candidate_then_new_at_0855_then_positive_auction(self):
        case = self.case
        s = notices.S
        case.start(DAY, {s: .2}, auction={s: 100})
        self.enterContext(patch.object(halts, "now_cn", side_effect=lambda: scheduler.now_cn()))
        with patch.object(notices.notices, "read_json", return_value={"Data": [dict(FUNDCODE=s, TITLE="净值")]}):
            case.stage(0)
        frozen = case.row(DAY, "preopen")
        self.assertTrue(frozen["orders"])
        with patch.object(notices.notices, "read_json", side_effect=notices.notice):
            with patch.object(scheduler, "now_cn", return_value=clock("08:55")):
                self.assertEqual(scheduler.preopen(self.store, DAY, False)["status"], "duplicate")
            self.assertEqual(case.market.call_count, 1)
            with self.store.connect() as c:
                self.assertEqual(diagnostics.summary(c, DAY)["notices"]["preopen"][s], "late_shadow")
            case.stage(1, "fail_closed")
            case.stage(2, "fail_closed")
        self.assertEqual(case.row(DAY, "preopen"), frozen)
        self.assertIsNone(case.row(DAY, "open"))

    def test_late_proof_never_supplies_missing_opening_anchor(self):
        s = notices.S
        self.case.start(DAY, {s: .2}, auction={s: 100})
        self.enterContext(patch.object(halts, "now_cn", side_effect=lambda: scheduler.now_cn()))
        with patch.object(notices.notices, "read_json", return_value={"Data": [dict(FUNDCODE=s, TITLE="净值")]}):
            self.case.stage(0)
        with (patch.object(notices.notices, "read_json", side_effect=notices.notice),
              patch.object(data, "opening_prints", return_value={}),
              patch.object(feeds, "minutes", return_value={"0931": (2., 0), "0932": (2., 0)})):
            self.case.stage(1)
            self.case.stage(2, "fail_closed")
            self.case.stage(3, "fail_closed")
        self.assertFalse(self.case.row(DAY, "preopen")["plan"]["halts"])
        self.assertIsNone(self.case.row(DAY, "open"))
        with self.store.connect() as c:
            self.assertEqual(diagnostics.summary(c, DAY)["notices"]["open"][s], "late_shadow")

    def test_frozen_notice_withdrawn_at_open(self):
        s = notices.S
        self.case.start(DAY, {s: .2})
        self.enterContext(patch.object(halts, "now_cn", side_effect=lambda: scheduler.now_cn()))
        with patch.object(notices.notices, "read_json", side_effect=notices.notice):
            self.case.finish(1)
        with patch.object(notices.notices, "read_json", return_value={"Data": [dict(FUNDCODE=s, TITLE="净值")]}):
            self.case.stage(2, "fail_closed")
        self.assertIn(s, self.case.row(DAY, "preopen")["plan"]["halts"])
        with self.store.connect() as c:
            self.assertTrue(settlement.evidence_conflict(c, DAY))

    def test_revised_day_reports_gap_without_buying_and_verified_zero_gap(self):
        self.case.bars[S] = {t: (2., 100) for t in feeds.SESSION_MINUTES}
        self.case.finish(3)
        self.case.bars[B] = {"1027": (2.002, 10000000)}
        self.case.stage(4)
        self.assertTrue(self.case.row(DAY, "close")["revised"])
        with self.store.connect() as conn:
            raw = conn.execute("SELECT payload FROM paper_windows WHERE phase='close'").fetchone()[0]
        import hashlib
        scheduler.acknowledge_revision(self.store, DAY, dict(day=DAY, reviewer="fixture", reason="fixture",
                                       close_sha256=hashlib.sha256(raw.encode()).hexdigest()))
        self.case.start(scenario.D2)
        self.case.finish()
        with self.store.connect() as conn:
            report = diagnostics.summary(conn, scenario.D2)
        self.assertEqual(report["blocked_previous"], ["revised"])
        self.assertEqual(report["gaps"][B]["gap"], 0)
        self.assertEqual(report["gaps"][S]["suppressed"], 5900)
        self.assertEqual((report["fills"], report["orders"]), (0, 0))
        self.assertFalse(self.case.row(scenario.D2, "preopen")["plan"]["buy_active"])


class ShadowTests(TestCase):
    def test_20211013_missing_stop_rebound_and_partial_sale(self):
        s = "513500"
        previous = dict(index=100, memory={"peak": {s: 2.780}})
        first = dict(index=101, day="2021-10-13", opening={s: 1000}, signal=None,
                     leader=None, adjusted={s: 2.638}, point_in_time=True)
        second = dict(first, index=102, day="2021-10-14", adjusted={s: 2.652})
        for quantity in (1000, 700):
            second["opening"] = {s: quantity}
            result = diagnostics.exit_history(previous, [first, second])
            self.assertEqual(result["pending"], {s: quantity})
            self.assertEqual(result["memory"]["cool"][s], 106)
            self.assertIsNone(result["unknown_since"])
        self.assertFalse(diagnostics.exit_history(previous, [second])["pending"])
        self.assertFalse(diagnostics.exit_history(previous, [first, dict(second, signal={})])["pending"])
        first["point_in_time"] = False
        self.assertEqual(diagnostics.exit_history(previous, [first, second])["unknown_since"], first["day"])
        self.assertNotIn("cool", previous["memory"])

    def test_1229_qualification_is_not_an_execution_and_no_d_plus_two(self):
        s = "159941"
        previous = dict(kind="rebalance", index=8, wanted={s: 11400}, weights={s: .3})
        view = dict(signal=None, index=9, adjusted={s: 1.5}, prices={s: 1.5}, leader=s,
                    auction={}, signal_source=live.SOURCE)
        for qty in (11400, 11100):
            positions = {s: qty}
            pf = dict(positions=positions, cash=str(D("24345.542485") + (11400-qty)*D("1.5")
                                                   + (D(".2") if qty < 11400 else D(0))))
            pf["nav"] = str(D(pf["cash"]) + qty * D("1.5"))
            origin = "2026-12-28"
            carry, scaled, reasons = paper.carry_state(previous, origin, "closed", {"revised": True},
                                                      origin, view, positions)
            plan = paper.prepare(view, carry, pf, scale_wanted=False)
            info = diagnostics.plan_evidence(None, "2026-12-29", plan, previous, origin, scaled, reasons, {})
            self.assertEqual(info["gaps"][s]["suppressed"], 11400 - qty)
            self.assertFalse(execution.requests(plan, positions, D(pf["cash"])))
            self.assertFalse(paper.prepare(dict(view, index=10), previous, pf)["buy_active"])
            if qty == 11400:
                continue
            retry = paper.prepare(view, previous, pf)
            tape = {"1031": (1.5, 10000), "1032": (1.5, 10000)}
            for first, second, expected in [(10000, 10000, 100), (9900, 10100, 0)]:
                tape.update({"1031": (1.5, first), "1032": (1.5, second)})
                sent, filled = execution.simulated_window("2026-12-29", retry, {s: tape},
                                                          positions, D(pf["cash"]), [])
                self.assertEqual(sum(o["shares"] for o in sent), expected)
                self.assertEqual(sum(o["shares"] for o in filled), expected)

    def test_identical_cross_source_stays_a_revision(self):
        bars = {"0931": (2., 100), "0932": (2., 100)}
        old = dict(source="tdx", bars=bars)
        old.update(sha256=minute_review.digest(old))
        tape = feeds.MinuteTape(bars, source="sina")
        revisions = scheduler.minute_revisions({"open": {"evidence": {S: old}}}, {S: tape})
        self.assertTrue(revisions[0]["same_values"])
        tape["0932"] = (2., 101)
        self.assertEqual(data.compare_prefix(old, tape)["first"], "0932")

    def test_paired_audit_restore_and_tamper_detection(self):
        case = cp.DecisionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with patch.dict(os.environ, ETF_DBP_EXECUTION_AUDIT="1"):
            result = case.start()
        case.commit(result)
        live.refresh_cache(case.store.runtime)
        doc = live.seed(case.store.runtime)
        plan = result["plan"]
        live.checkpoint._check(doc, cp.DAY, plan)
        bad = deepcopy(plan)
        bad["execution_audit"]["index"] = -1
        with self.assertRaisesRegex(ValueError, "执行证据"):
            live.checkpoint._check(doc, cp.DAY, bad)
        with (quote_evidence.capture(case.store.runtime, cp.DAY, "preopen", "case") as samples,
              quote_evidence.request(S, cp.DAY, None)):
            quote_evidence.station("fixture", "local")
            quote_evidence.body(b"correct")
        self.assertEqual(quote_evidence.statistics(samples)["fixture"]["attempts"], 1)
        backup.archive(case.store, "release-20261230T084500")
        folder = case.store.runtime / "backups/release-20261230T084500"
        self.assertEqual(backup.verify(folder)["decision_day"], cp.DAY)
        import gzip
        raw = next(folder.glob("quote-*.gz"))
        raw.write_bytes(gzip.compress(b"wrong"))
        manifest = json.loads((folder / backup.MANIFEST).read_text())
        manifest["files"][raw.name] = backup.digest(raw)
        (folder / backup.MANIFEST).write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "原始响应摘要"):
            backup.verify(folder)


class TransportTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, ETF_DBP_RUNTIME=str(self.root), ETF_DBP_WINDOW_BUDGET="1"))

    def test_retry_only_on_transient_and_respect_retry_after(self):
        url = "https://feed.test"
        with (deadlines.window("open", clock("09:33"), monotonic(), "0934") as budget, budget,
              patch.object(feeds.time, "sleep") as sleep, patch.object(feeds, "urlopen") as get):
            get.side_effect = [TimeoutError(), FakeResponse("ok")]
            self.assertEqual(feeds.fetch(url), "ok")
            self.assertEqual(get.call_count, 2)
            sleep.assert_called_once()
            for code in (403, 429, 503):
                get.reset_mock()
                get.side_effect = HTTPError(url, code, "rejected", {"Retry-After": "60"}, None)
                with self.assertRaises(RuntimeError):
                    feeds.fetch(url)
                self.assertEqual(get.call_count, 1)
            get.reset_mock()
            get.side_effect = [FakeResponse("bad"), FakeResponse("7")]
            with self.assertRaises(RuntimeError):
                feeds.read_first([url], int)
            self.assertEqual(get.call_count, 1)

    def test_success_and_rejected_payloads_are_separate_and_digest_bound(self):
        first = {"date": "20261216", "data": ["0931 2.0 100"]}
        second = dict(first, data=first["data"] + ["0932 2.0 150"])
        payloads = [FakeResponse(json.dumps({"data": {"sz159915": {"data": r}}})) for r in (first, second)]
        with (deadlines.window("open", clock("09:33"), monotonic(), "0934") as budget, budget,
              quote_evidence.capture(self.root, DAY, "open", "example"),
              patch.object(feeds, "urlopen", side_effect=payloads)):
            rows = feeds.minutes(S, DAY, "0932", only="tencent")
            self.assertEqual(rows["0932"], (2., 5000))
        directory = self.root / "quote-evidence" / DAY
        records = [json.loads(f.read_text()) for f in directory.glob("*.json")]
        self.assertEqual(len(records), 2)
        self.assertEqual(sum(bool(row["error"]) for row in records), 1)
        for row in records:
            self.assertEqual(row["run_id"], "example")
            self.assertGreater(row["remaining"], 0)
            self.assertTrue((directory / (row["bodies"][0]["sha256"] + ".gz")).is_file())

    def test_independent_domestic_coverage_survives_overseas_outage(self):
        case = cp.DecisionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        details = {}
        with (patch.dict(os.environ, ETF_DBP_DOMESTIC_PREFLIGHT="1"),
              patch.object(halts, "prefetch", return_value={}),
              patch.object(prefetch, "fetch", side_effect=TimeoutError("FX"))):
            with self.assertRaises(TimeoutError):
                prefetch.collect(case.store, cp.DAY, details)
        self.assertEqual(details["overseas_status"], "failed")
        self.assertEqual(len(details["domestic"]["coverage"]), 15)
        self.assertFalse((case.store.runtime / live.STATE_FILE).exists())

    def test_blocked_provider_does_not_hold_up_real_process_exit(self):
        code = """
from modules.etf_workspace.dbp.tests.test_dbp_stability import *
with deadlines.window("followup", clock("10:33"), monotonic(), "1034") as budget, budget, feeds.time_budget(.8):
    result = feeds._with_fallback({"a": lambda: Event().wait(60), "b": lambda: "good"},
                                  "slow", lambda _, v: v, order=("a","b"))
    assert result == "good"
"""
        child = subprocess.run([sys.executable, "-B", "-c", code], timeout=8, capture_output=True)
        self.assertEqual(child.returncode, 0, child.stderr)

    def test_db_lock_cannot_consume_whole_window_or_bypass_guard(self):
        store = Store(self.root)
        store.initialize()
        with (store.tx(), deadlines.window("open", clock("09:33"), monotonic(), "0934") as budget,
              budget, patch.object(deadlines, "left", return_value=.01)):
            with self.assertRaises(sqlite3.OperationalError):
                with store.tx():
                    self.fail("second writer admitted")
        with self.assertRaises(TimeoutError):
            with deadlines.window("open", clock("09:34:59"), monotonic(), "0934"):
                self.fail("late transaction admitted")
