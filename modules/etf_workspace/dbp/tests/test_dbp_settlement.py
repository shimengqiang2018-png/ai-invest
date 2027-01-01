"""Cross-day accounting and time-ordered risk using real windows and an isolated ledger."""

import hashlib
import json
from datetime import datetime
from decimal import Decimal as D
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from modules.etf_workspace.dbp import account, alerts, data, scheduler, settlement
from modules.etf_workspace.dbp.readiness import readiness
from modules.etf_workspace.dbp.store import CN, Store
from modules.etf_workspace.dbp.strategy import feeds, live
from modules.etf_workspace.dbp.tests.test_dbp_paper import sample

D1, D2, D3, D4 = DAYS = ("2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21")
S, B = "159915", "510300"
SLOTS = (("preopen", "08:45"), ("preopen", "09:26"), ("open", "09:33"),
         ("followup", "10:33"), ("close", "15:10"))


class SettlementTests(TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(TemporaryDirectory()))
        self.store.initialize()
        self.market = self.enterContext(patch.object(live, "market"))
        self.enterContext(patch.object(live, "refresh_cache"))
        self.enterContext(patch.object(data, "opening_prints", side_effect=lambda d, ss: {
            s: (2.0, 10000000) for s in ss
        }))
        self.closing = self.enterContext(patch.object(data, "closing", return_value=sample()["prices"]))
        self.enterContext(patch.object(feeds, "minutes", side_effect=self.minutes))
        self.source = "tdx"
        self.bars = {}

    def minutes(self, symbol, day, cutoff=None):
        rows = {t: (2.0, 10000000) for t in feeds.SESSION_MINUTES}
        rows.update(self.bars.get(symbol, {}))
        return feeds.MinuteTape(rows, source=self.source)

    def start(self, day, signal=None, *, auction=None):
        self.market.side_effect = None
        self.market.return_value = dict(
            sample(), asof=scheduler.previous_session(datetime.fromisoformat(day).date()).isoformat(),
            reference_day=day, index=3000 + DAYS.index(day), signal=signal,
            auction=auction or {}, leader=S,
        )
        self.day = day

    def stage(self, i, expected="ok"):
        job, clock = SLOTS[i]
        now = datetime.fromisoformat(self.day + "T" + clock).replace(tzinfo=CN)
        with patch.object(scheduler, "now_cn", return_value=now):
            out = scheduler.run(job, runtime=self.store.runtime, do_notify=False)
        self.assertEqual(out["status"], expected, out)
        return out

    def finish(self, last=4):
        for i in range(last + 1):
            self.stage(i)

    def recover(self, day, expected="ok"):
        now = datetime.fromisoformat(D4 + "T08:00").replace(tzinfo=CN)
        with patch.object(scheduler, "now_cn", return_value=now):
            out = scheduler.reconcile(day, runtime=self.store.runtime, do_notify=False)
        self.assertEqual(out["status"], expected, out)
        self.assertFalse(out["orders"])
        self.assertFalse(out.get("fills"))

    def row(self, day, phase):
        with self.store.connect() as conn:
            return settlement.window(conn, day, phase)

    def buy(self):
        self.start(D1, {S: .6})
        self.finish()

    def test_valuation_without_plan_replays_marks_checks_prior_decision_and_rejects_path_corruption(self):
        from .. import backup, close_audit

        self.buy()
        self.start(D2)
        self.market.side_effect = TimeoutError("offline")
        self.stage(0, "fail_closed")
        self.closing.return_value = feeds.MarketRows({S: 2.}, source={S: "tdx"})
        self.stage(4)
        alternate = feeds.MinuteTape(self.minutes(S, D2), source="tencent")
        restored = dict(decision_day=D1, ledger=backup.ledger(self.store.path))
        with (patch.object(close_audit.checkpoint, "latest", return_value=None),
              patch.object(live, "_load_runtime", return_value=None),
              patch.object(backup, "verify", return_value=restored),
              patch.object(feeds, "minutes", return_value=alternate) as independent):
            summary = close_audit.inspect(self.store.runtime, D2, self.store.runtime)
            independent.assert_called_once_with(S, D2, "1500", halt=None, only="tencent")
            self.assertEqual(summary["marks"], 240)
            self.assertEqual(summary["decision_day"], D1)
            self.assertEqual(summary["backup"], "verified")
            self.assertFalse(summary["complete"])
            self.assertTrue(any("无盘前计划" in msg for msg in summary["issues"]))
            with self.store.tx() as c:
                c.execute("UPDATE paper_sessions SET minute_nav='[]' WHERE day=?", (D2,))
            with self.assertRaisesRegex(ValueError, "净值"):
                close_audit.inspect(self.store.runtime, D2, self.store.runtime)

    def test_cash_gap_skips_credit_without_blocking_preopen(self):
        self.start(D1)
        self.market.side_effect = ValueError("upstream unavailable")
        for i in range(5):
            self.stage(i, "fail_closed")
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        self.start(D2, {S: .6})
        self.finish()
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT sum(complete) FROM paper_sessions").fetchone()[0], 1)

    def test_calendar_gap_and_two_obligations_recover_in_order(self):
        self.buy()
        # D2 was skipped entirely. D3 attempts must not obscure the older obligation.
        self.start(D3)
        self.stage(0, "fail_closed")
        self.stage(1, "fail_closed")
        self.assertEqual(self.store.get_risk()["pending_reconcile_day"], D2)
        self.recover(D3, "fail_closed")
        self.recover(D2)
        self.recover(D2, "duplicate")
        self.assertEqual(self.store.get_risk()["pending_reconcile_day"], D3)
        self.recover(D3)
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        for day in (D2, D3):
            self.assertIsNone(self.row(day, "preopen"))
            self.assertFalse(self.row(day, "close")["complete"])
            self.assertEqual(self.row(day, "close")["positions"], {S: 18000})
        self.start(D4)
        self.stage(0)
        self.assertEqual(self.row(D4, "preopen")["plan"]["kind"], "hold")

    def test_invalid_reconcile_writes_nothing(self):
        self.buy()
        with self.store.connect() as conn:
            before = list(conn.iterdump())
        for invalid in ("bad", "20261218", "2026-12-19", D4, "2026-12-22"):
            self.recover(invalid, "fail_closed")
        with self.store.connect() as conn:
            self.assertEqual(before, list(conn.iterdump()))

    def test_missing_open_then_missing_followup_never_create_receipts(self):
        self.buy()
        for day, last in ((D2, 1), (D3, 2)):
            self.start(day, {B: .6}, auction={B: 200})
            self.finish(last)
            self.stage(4, "fail_closed")
            self.recover(day)
            self.assertFalse(self.row(day, "close")["complete"])
        self.assertEqual(self.row(D2, "close")["positions"], {S: 18000})
        self.assertEqual(self.row(D3, "close")["positions"], {S: 18000, B: 200})

    def test_cancel_before_commit_discards_computed_fills_and_keeps_pause(self):
        self.buy()
        self.start(D2, {B: .6})
        self.finish(3)
        real = scheduler._advance

        def pause(*args, **kwargs):
            result = real(*args, **kwargs)
            self.assertEqual(result["fills"][0]["shares"], 6000)
            self.store.update_risk(paused=1)
            return result

        with patch.object(scheduler, "_advance", side_effect=pause):
            self.stage(4, "fail_closed")
        self.assertIsNone(self.row(D2, "close"))
        self.stage(4)
        self.stage(4, "duplicate")
        close = self.row(D2, "close")
        self.assertTrue(close["cancelled"])
        self.assertFalse(close["complete"])
        self.assertFalse(close["orders"] or close["fills"])
        self.assertEqual(close["positions"], {B: 11900})
        self.assertEqual(self.store.get_risk()["manual_paused"], 1)
        self.start(D3)
        self.stage(0, "fail_closed")
        self.store.update_risk(paused=0)
        self.finish(3)
        self.assertEqual(self.row(D3, "preopen")["plan"]["wanted"], {B: 11900})
        self.assertFalse(self.row(D3, "followup")["fills"])

    def test_cancel_after_sale_cannot_bypass_pending_with_zero_shares(self):
        self.buy()
        self.start(D2, {})
        self.finish(3)
        self.store.update_risk(paused=1)
        self.store.update_risk(paused=0)
        self.start(D3)
        self.stage(0, "fail_closed")
        self.recover(D2)
        self.assertEqual(self.row(D2, "close")["positions"], {})
        self.stage(0)

    def test_close_race_is_idempotent_even_after_status_changed(self):
        self.start(D1, {S: .6})
        self.finish(3)
        now = datetime.fromisoformat(D1 + "T15:10").replace(tzinfo=CN)
        late = scheduler._advance(self.store, D1, "close", now)
        self.stage(4)
        with patch.object(scheduler, "now_cn", return_value=now):
            out = scheduler._commit(self.store, D1, "close", late)
        self.assertEqual(out["status"], "duplicate")
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        with self.store.connect() as conn:
            for table in ("paper_sessions", "paper_fills", "account_snapshots"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)

    def test_revision_cannot_join_a_replaced_peak_to_its_own_low(self):
        self.buy()
        self.start(D2)
        self.bars[S] = {"0932": (2.15, 10000000)}
        self.finish(2)
        self.bars[S] = {"0932": (1.85, 10000000)}
        self.stage(3)
        self.stage(4)
        close = self.row(D2, "close")
        self.assertEqual(D(close["worst"]), D(".045330015"))
        self.assertFalse(self.store.get_risk()["breaker_active"])
        self.assertFalse(close["complete"])
        self.assertTrue(self.store.get_risk()["pending_reconcile"])
        evidence = dict(day=D2, reviewer="offline", reason="validated close", close_sha256="wrong")
        with self.assertRaises(ValueError):
            scheduler.acknowledge_revision(self.store, D2, evidence)
        with self.store.connect() as conn:
            raw = conn.execute(
                "SELECT payload FROM paper_windows WHERE phase='close' AND day=?", (D2,)
            ).fetchone()[0]
        evidence["close_sha256"] = hashlib.sha256(raw.encode()).hexdigest()
        scheduler.acknowledge_revision(self.store, D2, evidence)
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        self.assertFalse(self.row(D2, "close")["complete"])
        with self.store.connect() as conn:
            progress = readiness(conn, D2, datetime.fromisoformat(D2 + "T15:30").replace(tzinfo=CN))
            self.assertEqual(progress["minute_review"], "manual")
            self.assertTrue(progress["business_ready"])

    def test_source_change_blocks_matching_before_first_fill_and_survives_reversion(self):
        self.start(D1, {S: .6})
        self.finish(2)
        self.source = "sina"
        self.stage(3)
        self.assertFalse(self.row(D1, "followup")["fills"])
        self.source = "tdx"
        self.stage(4)
        self.assertTrue(self.row(D1, "close")["revised"])
        self.assertFalse(self.row(D1, "close")["complete"])

    def test_verified_auction_switch_matches_alerts_fills_and_close_in_both_directions(self):
        self.buy()
        self.start(D2, {})
        prints = data.AuctionPrints()
        prints[S] = (2., 14033200)
        prints.timestamps[S] = "20261217092524"
        # Actual 159915 volumes. The TDX float32 representation rounds up four shares.
        self.bars[S] = {"0931": (2., 68319504)}
        with patch.object(data, "opening_prints", return_value=prints):
            self.finish(2)
        self.source = "tencent"
        self.bars[S] = {"0930": prints[S], "0931": (2., 54286300)}
        with self.store.connect() as conn:
            windows = alerts.snapshot(conn, D2, "0934")
        _, alerted = alerts.minute_events(D2, "0934", windows)
        self.assertEqual(alerted[0]["shares"], 18000)
        self.stage(3)
        follow = self.row(D2, "followup")
        self.assertEqual(follow["fills"], alerted)
        self.assertEqual(follow["evidence"][S]["auction"], list(prints[S]))
        self.assertNotIn("0930", follow["evidence"][S]["bars"])
        self.assertEqual(follow["evidence"][S]["bars"]["0931"][1], 54286300)
        self.source = "tdx"
        self.bars[S] = {"0931": (2., 68319504)}
        self.stage(4)
        close = self.row(D2, "close")
        self.assertTrue(close["complete"])
        self.assertEqual(close["equivalent_auctions"][0]["old_source"], "tencent")
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        with self.store.connect() as conn:
            settlement.verify_window(conn, D2, "close")
            event = conn.execute(
                "SELECT detail_json FROM events WHERE plan_date=? AND event_type='paper_close'", (D2,)
            ).fetchone()
            self.assertEqual(json.loads(event[0])["equivalent_auctions"], close["equivalent_auctions"])

    def test_cross_source_exception_requires_exact_evidence_and_only_first_volume_changed(self):
        before = {"source": "tdx", "bars": {"0931": [2., 68319504], "0932": [2., 300]}}
        prior = {"open": {"evidence": {S: before}}}
        anchor = (2., 14033200)
        def conflicts(first=(2., 54286300), second=(2., 300), stamp="20261216092524",
                      observed=anchor, qq=anchor, source="tencent"):
            auction = dict(source="tencent", prints={S: observed}, timestamps={S: stamp})
            rows = feeds.MinuteTape({"0931": first, "0932": second}, source=source, auction=qq)
            return scheduler.minute_revisions(prior, {S: rows}, day=D1, auction=auction)

        self.assertFalse(conflicts())
        for change in (
            dict(first=(2., 54286400)), dict(first=(2.001, 54286300)),
            dict(first=(2., 82352704)), dict(second=(2., 400)), dict(second=(1.99, 300)),
            dict(stamp="20261217092524"), dict(stamp="20261216093000"), dict(stamp=None),
            dict(observed=None), dict(qq=None), dict(qq=(2., 14033100)), dict(qq=(2.01, 14033200)),
            dict(source="sina"), dict(source="tdx"),
        ):
            with self.subTest(change=change):
                self.assertTrue(conflicts(**change))

    def test_close_separates_auction_from_boundary_revision_and_preserves_credit(self):
        self.start(D1, {S: .1})
        prints = data.AuctionPrints()
        prints[S] = (2., 1000000)
        prints.timestamps[S] = "20261216092521"
        self.bars[S] = {"0931": (2., 11000000), "0940": (1.98, 10000000)}
        with patch.object(data, "opening_prints", return_value=prints):
            self.finish(3)
        before = self.row(D1, "followup")
        self.source = "tencent"
        self.bars[S].update({"0930": prints[S], "0931": (2., 10000000),
                             "1027": (1.999, 10001000), "1028": (2., 9999000)})
        self.stage(4)
        self.stage(4, "duplicate")
        close = self.row(D1, "close")
        self.assertEqual(close["revision_details"][0]["minutes"], ["1027", "1028"])
        self.assertEqual(len(close["equivalent_auctions"]), 2)
        self.assertEqual(D(close["minute_review"]["max_nav_delta"]), 3)
        self.assertFalse(close["complete"] or close["blocked"] or close["fills"])
        self.assertEqual(self.row(D1, "followup"), before)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM paper_fills").fetchone()[0], 1)
            self.assertIn("已自动复核", " ".join(alerts.reconciliation(conn, D1, "close", close)))
            progress = readiness(conn, D1, datetime.fromisoformat(D1 + "T15:30").replace(tzinfo=CN))
            self.assertEqual(progress["minute_review"], "automatic")
            self.assertTrue(progress["business_ready"])
            self.assertEqual(progress["complete_sessions"], 0)
            self.assertFalse(scheduler._available(conn, D2, "preopen"))

    def test_close_keeps_review_for_changed_execution_risk_or_unverified_boundary(self):
        self.start(D1, {S: .1})
        self.bars[S] = {"0940": (1.98, 10000000)}
        self.finish(3)
        now = datetime.fromisoformat(D1 + "T15:10").replace(tzinfo=CN)
        for reason, change in {
            "different fill": {"0934": (1.999, 10001000), "0935": (2., 9999000)},
            "different drawdown": {"0940": (1.9805, 10001000), "0941": (2., 9999000)},
            "excess price move": {"1027": (1.998, 10001000), "1028": (2., 9999000)},
            "unbalanced volume": {"1027": (1.999, 10001000), "1028": (2., 9999100)},
            "not adjacent": {"1027": (1.999, 10001000), "1029": (2., 9999000)},
        }.items():
            with self.subTest(reason=reason), patch.dict(self.bars[S], change):
                close = scheduler._advance(self.store, D1, "close", now)
                self.assertEqual(close["blocked"], ["minute_revision"])
                self.assertNotIn("minute_review", close)
        with self.store.tx() as c:
            follow = settlement.window(c, D1, "followup")
            follow["evidence"][S]["sha256"] = "0" * 64
            c.execute("UPDATE paper_windows SET payload=? WHERE day=? AND phase='followup'",
                      (json.dumps(follow), D1))
        self.stage(4)
        self.assertTrue(self.store.get_risk()["pending_reconcile"])
        self.assertEqual(self.row(D1, "close")["revision_details"][0]["reason"], "digest_mismatch")

    def test_boundary_review_cannot_mask_later_breaker_or_missing_auction_anchor(self):
        self.buy()
        self.start(D2)
        self.source = "tencent"
        self.bars[S] = {"0930": (2., 10000000)}
        self.finish(3)
        now = datetime.fromisoformat(D2 + "T15:10").replace(tzinfo=CN)
        with patch.dict(self.bars[S], {"0930": (2., 9900000)}):
            close = scheduler._advance(self.store, D2, "close", now)
            self.assertEqual(close["revision_details"][0]["minutes"], ["0930"])
            self.assertNotIn("minute_review", close)
        self.bars[S].update({"1027": (2., 10001000), "1028": (2., 9999000)})
        self.assertIn("minute_review", scheduler._advance(self.store, D2, "close", now))
        self.bars[S]["1430"] = (1.60, 10000000)
        self.stage(4)
        close = self.row(D2, "close")
        self.assertNotIn("minute_review", close)
        self.assertIn(scheduler.risk.BREAKER, close["blocked"])
        self.assertTrue(self.store.get_risk()["breaker_active"])
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def test_boundary_review_must_not_waive_unmatched_second_window(self):
        self.buy()
        self.start(D2, {B: .6})
        self.finish(3)
        self.assertTrue(self.row(D2, "followup")["fills"])
        now = datetime.fromisoformat(D2 + "T15:10").replace(tzinfo=CN)
        baseline = scheduler._advance(self.store, D2, "close", now)
        self.assertTrue(baseline["orders"])
        self.bars[S] = {"1027": (2., 10001000), "1028": (2., 9999000)}
        self.stage(4)
        close = self.row(D2, "close")
        self.assertFalse(close["orders"] or close["fills"])
        self.assertNotIn("minute_review", close)
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def test_volume_revision_preserves_committed_receipts_and_marks_incomplete(self):
        self.start(D1, {S: .6})
        self.finish(3)
        self.bars[S] = {"0934": (2., 0)}
        self.stage(4)
        close = self.row(D1, "close")
        self.assertTrue(close["revised"])
        self.assertEqual(close["revision_details"][0]["minutes"], ["0934"])
        self.assertFalse(close["complete"])
        self.assertEqual(close["positions"], {S: 18000})
        with self.store.connect() as c:
            notice = " ".join(alerts.reconciliation(c, D1, "close", close))
        for evidence in (S, "0934", D1, "复核"):
            self.assertIn(evidence, notice)

    def test_same_tape_replayed_from_day_start_and_true_breach_kept(self):
        self.buy()
        self.start(D2)
        self.bars[S] = {k: (p, 10000000) for k, p in (
            ("0931", 1.85), ("0932", 2.15), ("0933", 2.30)
        )}
        self.finish()
        self.assertEqual(self.row(D2, "followup")["worst"], self.row(D2, "close")["worst"])
        self.assertEqual(D(self.row(D2, "close")["worst"]), D(".08259381394266815562511800304"))
        self.store.update_risk(paused=0)
        self.assertTrue(self.store.get_risk()["breaker_active"])
        self.start(D3)
        self.stage(0, "fail_closed")

    def test_rounding_for_display_does_not_trip_preopen_guard(self):
        self.start(D1, {S: .399})
        self.market.return_value["prices"][S] = 1.85
        self.bars[S] = {k: (1.859 if k < "1500" else 1.488, 10000000) for k in feeds.SESSION_MINUTES}
        self.closing.return_value[S] = 1.488
        self.finish()
        self.assertEqual(D(self.row(D1, "close")["worst"]), D(".079999995"))
        self.start(D2)
        self.market.return_value["prices"][S] = 1.488
        self.stage(0)

    def test_partial_rebalance_cancelled_then_reconciled_and_resumed(self):
        self.buy()
        self.start(D2, {B: .6})
        self.finish(3)
        self.store.update_risk(paused=1)
        self.recover(D2)
        self.recover(D2, "duplicate")
        close = self.row(D2, "close")
        self.assertTrue(close["cancelled"] and close["valuation_only"])
        self.assertFalse(close["orders"] or close["fills"] or close["complete"])
        self.assertTrue(self.store.get_risk()["paused"])
        self.store.update_risk(paused=0)
        self.start(D3)
        self.finish()
        self.assertEqual(self.row(D3, "preopen")["plan"]["kind"], "hold")
        self.assertEqual(close["positions"], self.row(D3, "close")["positions"])

    def test_no_plan_reconciliation_rejects_lost_receipts(self):
        self.buy()
        with self.store.tx() as conn:
            conn.execute("DELETE FROM paper_fills")
        self.recover(D2, "fail_closed")
        self.assertIsNone(self.row(D2, "close"))
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def test_preopen_outage_still_values_overnight_holdings_and_checks_intraday_breaker(self):
        self.buy()
        self.start(D2)
        self.market.side_effect = RuntimeError("FX unavailable")
        for phase in range(4):
            self.stage(phase, "fail_closed")
        self.assertTrue(self.store.get_risk()["pending_reconcile"])
        self.bars[S] = {"1045": (1.70, 10000)}
        self.stage(4)
        self.stage(4, "duplicate")
        close = self.row(D2, "close")
        self.assertTrue(close["valuation_only"])
        self.assertFalse(close["complete"] or close["orders"] or close["fills"])
        self.assertEqual(close["positions"], {S: 18000})
        self.assertLess(D(close["drawdown"]), D(".08"))
        self.assertGreaterEqual(D(close["worst"]), D(".08"))
        self.assertTrue(self.store.get_risk()["breaker_active"])
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        with self.store.connect() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM daily_plans WHERE plan_date=?", (D2,)).fetchone())
            self.assertEqual(c.execute("SELECT sum(complete) FROM paper_sessions").fetchone()[0], 1)
        self.start(D3)
        self.stage(0, "fail_closed")

    def test_orphaned_window_cannot_be_treated_as_a_missed_preopen(self):
        self.buy()
        self.start(D2)
        self.stage(0)
        with self.store.tx() as c:
            c.execute("DELETE FROM daily_plans WHERE plan_date=?", (D2,))
        self.stage(4, "fail_closed")
        self.assertIsNone(self.row(D2, "close"))
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def test_revised_close_preserves_pending_stop_exit(self):
        self.buy()
        self.start(D2, None)
        self.finish()
        self.start(D3, None)
        self.market.return_value["prices"][S] = 1.88
        self.market.return_value["leader"] = B
        self.bars[S] = {t: (2.0, 10000) for t in feeds.SESSION_MINUTES}
        for i in range(4):
            self.stage(i)
        follow = self.row(D3, "followup")
        self.assertTrue(follow["fills"])
        self.assertLess(sum(f["shares"] for f in follow["fills"]), 18000)
        self.bars[S] = {"0934": (2.0, 0)}
        self.stage(4)
        close = self.row(D3, "close")
        self.assertTrue(close["revised"])
        with self.store.connect() as conn:
            raw = conn.execute(
                "SELECT payload FROM paper_windows WHERE day=? AND phase='close'", (D3,)
            ).fetchone()[0]
        scheduler.acknowledge_revision(
            self.store,
            D3,
            dict(day=D3, reviewer="offline", reason="validated", close_sha256=hashlib.sha256(raw.encode()).hexdigest()),
        )
        self.start(D4, None)
        self.stage(0)
        plan = self.row(D4, "preopen")["plan"]
        self.assertEqual(plan["kind"], "stop")
        self.assertIn(S, plan["exiting"])
        self.assertEqual(plan["wanted"][S], 0)

    def test_reconcile_falls_back_to_closing_when_history_minutes_unavailable(self):
        self.buy()
        self.start(D3)
        self.stage(0, "fail_closed")
        self.assertEqual(self.store.get_risk()["pending_reconcile_day"], D2)
        with patch.object(feeds, "minutes", side_effect=RuntimeError("历史分时不可用")):
            self.recover(D2)
        close = self.row(D2, "close")
        self.assertTrue(close["valuation_only"])
        self.assertEqual(close["positions"], {S: 18000})
        self.assertFalse(close["complete"])

    def test_reconcile_fallback_keeps_prior_revision_obligation(self):
        self.buy()
        self.start(D2)
        self.finish(2)
        self.bars[S] = {"0932": (2.0, 0)}
        self.stage(3)
        self.assertTrue(self.row(D2, "followup")["revised"])
        with patch.object(feeds, "minutes", side_effect=RuntimeError("历史分时不可用")):
            self.stage(4, "fail_closed")
            self.recover(D2)
        close = self.row(D2, "close")
        self.assertTrue(close["revised"])
        self.assertTrue(close["valuation_only"])
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def test_forced_hold_does_not_double_scale_split_positions(self):
        self.buy()
        self.start(D2, None)
        self.finish(3)
        self.bars[S] = {"0934": (2.0, 0)}
        self.stage(4)
        self.assertTrue(self.row(D2, "close")["revised"])
        with self.store.connect() as conn:
            raw = conn.execute(
                "SELECT payload FROM paper_windows WHERE day=? AND phase='close'", (D2,)
            ).fetchone()[0]
        scheduler.acknowledge_revision(
            self.store,
            D2,
            dict(day=D2, reviewer="offline", reason="validated", close_sha256=hashlib.sha256(raw.encode()).hexdigest()),
        )
        account.register_corporate_action(self.store, "paper", D3, S, "2", "0", D3)
        self.start(D3, None)
        self.market.return_value["prices"][S] = 1.0
        with self.store.connect() as conn:
            self.market.return_value["actions"] = account._load_actions(conn, "paper", as_of=D3)
        self.stage(0)
        plan = self.row(D3, "preopen")["plan"]
        self.assertEqual(plan["opening"][S], 36000)
        self.assertEqual(plan["wanted"][S], 36000)

    def test_cancelled_plan_does_not_double_scale_split_positions(self):
        self.buy()
        self.start(D2, None)
        self.stage(0)
        self.store.update_risk(paused=1)
        self.recover(D2)
        self.store.update_risk(paused=0)
        account.register_corporate_action(self.store, "paper", D3, S, "2", "0", D3)
        self.start(D3, None)
        self.market.return_value["prices"][S] = 1.0
        with self.store.connect() as conn:
            self.market.return_value["actions"] = account._load_actions(conn, "paper", as_of=D3)
        self.stage(0)
        plan = self.row(D3, "preopen")["plan"]
        self.assertEqual(plan["opening"][S], 36000)
        self.assertEqual(plan["wanted"][S], 36000)

    def test_reconcile_fallback_uses_closing_marks_for_filled_trades(self):
        self.buy()
        x = "510500"
        self.start(D2, {x: 0.65})
        self.market.return_value["prices"][x] = 1.9
        self.finish(3)
        self.assertIn(x, {f["symbol"] for f in self.row(D2, "followup")["fills"]})
        with patch.object(feeds, "minutes", side_effect=RuntimeError("历史分时不可用")):
            self.stage(4, "fail_closed")
            self.recover(D2)
        close = self.row(D2, "close")
        self.assertTrue(close["valuation_only"])
        self.assertFalse(self.store.get_risk()["breaker_active"])
        self.assertLess(D(close["worst"]), D("0.01"))

    def test_forced_hold_preserves_sell_absent_from_previous_wanted(self):
        self.buy()
        self.start(D2, {})
        self.finish(2)
        self.bars[S] = {t: (2.0, 10000) for t in feeds.SESSION_MINUTES}
        self.stage(3)
        self.assertLess(sum(f["shares"] for f in self.row(D2, "followup")["fills"]), 18000)
        self.bars[S] = {"0934": (2.0, 0)}
        self.stage(4)
        self.assertTrue(self.row(D2, "close")["revised"])
        with self.store.connect() as conn:
            raw = conn.execute(
                "SELECT payload FROM paper_windows WHERE day=? AND phase='close'", (D2,)
            ).fetchone()[0]
        scheduler.acknowledge_revision(
            self.store,
            D2,
            dict(day=D2, reviewer="offline", reason="validated", close_sha256=hashlib.sha256(raw.encode()).hexdigest()),
        )
        self.start(D3, None)
        self.stage(0)
        plan = self.row(D3, "preopen")["plan"]
        self.assertGreater(plan["opening"].get(S, 0), 0)
        self.assertEqual(plan["wanted"].get(S, 0), 0)

    def test_exact_eight_percent_blocks_even_after_recovery_and_review(self):
        # The trade leaves 23980.1991 cash. At 1.880 the NAV is exactly
        # 57820.1991 = 92% of the previous high. At 09:32 price recovers.
        self.store.update_risk(peak_nav="62848.0425")
        self.buy()
        self.start(D2, {})
        self.bars[S] = {"0931": (1.88, 10000000)}
        self.finish(2)
        self.assertEqual(D(self.row(D2, "open")["worst"]), D("0.08"))
        self.assertTrue(self.store.get_risk()["breaker_active"])
        self.assertFalse(self.stage(3)["fills"])
        with patch.object(data, "minute_tapes", side_effect=RuntimeError("历史分钟不可用")):
            self.recover(D2)
        self.assertEqual(D(self.row(D2, "close")["worst"]), D("0.08"))
        with self.store.connect() as c:
            raw = c.execute("SELECT payload FROM paper_windows WHERE day=? AND phase='close'", (D2,)).fetchone()[0]
        self.assertTrue(self.store.get_risk()["pending_reconcile"])
        scheduler.acknowledge_revision(self.store, D2, dict(
            day=D2, reviewer="offline", reason="verified prefix", close_sha256=hashlib.sha256(raw.encode()).hexdigest(),
        ))
        self.store.update_risk(paused=0)
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        self.assertTrue(self.store.get_risk()["breaker_active"])
        self.start(D3)
        self.stage(0, "fail_closed")

    def test_missing_minutes_keep_observed_peak_and_lock_next_plan(self):
        self.buy()
        self.start(D2)
        self.bars[S] = {"0932": (2.2, 10000000)}
        self.finish(2)
        opening = self.row(D2, "open")
        self.closing.return_value[S] = 1.9
        with patch.object(data, "minute_tapes", side_effect=RuntimeError("历史分钟不可用")):
            self.recover(D2)
        close = self.row(D2, "close")
        peak = D(opening["peak"])
        self.assertEqual(D(close["peak"]), peak)
        self.assertEqual(D(close["worst"]), (peak - D(close["nav"])) / peak)
        self.assertTrue(self.store.get_risk()["breaker_active"])
        self.assertFalse(close["complete"])
        with self.store.connect() as c:
            path = json.loads(c.execute("SELECT minute_nav FROM paper_sessions WHERE day=?", (D2,)).fetchone()[0])
        self.assertEqual(path, opening["path"] + [["1500", float(close["nav"])]])
        self.store.update_risk(paused=0)
        self.start(D3)
        self.market.return_value["prices"][S] = 1.9
        self.stage(0, "fail_closed")

    def test_missing_sale_cannot_reappear_at_reconciliation(self):
        self.buy()
        self.start(D2, {})
        self.finish(3)
        with self.store.tx() as c:
            self.assertEqual(c.execute("DELETE FROM paper_fills WHERE trade_date=?", (D2,)).rowcount, 1)
        self.recover(D2, "fail_closed")
        self.assertIsNone(self.row(D2, "close"))
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def test_normal_preopen_refuses_lost_or_inconsistent_receipts(self):
        self.buy()
        self.start(D2)
        with self.store.tx() as c:
            c.execute("UPDATE paper_fills SET trade_time='09:35:00'")
        self.stage(0, "fail_closed")
        with self.store.tx() as c:
            c.execute("DELETE FROM paper_fills")
        self.stage(0, "fail_closed")
        self.assertIsNone(self.row(D2, "preopen"))

    def test_late_dividend_between_valuation_and_commit_rolls_back(self):
        self.buy()
        self.start(D2)
        self.finish(3)
        advance = scheduler._advance

        def register(*args, **kwargs):
            result = advance(*args, **kwargs)
            account.register_corporate_action(self.store, "paper", D2, S, "1", "0.03", D2)
            return result

        with patch.object(scheduler, "_advance", side_effect=register):
            self.stage(4, "fail_closed")
        self.assertIsNone(self.row(D2, "close"))
        self.assertTrue(self.store.get_risk()["pending_reconcile"])
        self.recover(D2, "fail_closed")

    def test_retry_restores_live_receipts_without_clearing_review(self):
        self.buy()
        self.start(D2, {B: .4})
        self.finish(1)
        with patch.object(data, "minute_tapes", side_effect=RuntimeError("timeout")):
            self.stage(2, "fail_closed")
        self.assertTrue(self.store.get_risk()["pending_reconcile"])
        self.stage(2)
        now = datetime.fromisoformat(D2 + "T09:34:05").replace(tzinfo=CN)
        with self.store.connect() as c:
            self.assertTrue(alerts.valid(c, D2, "0934"))
            event = alerts.observe(c, D2, "0934", now, include_reviews=False)
        self.stage(3)
        self.assertEqual(len(event["fills"]), 2)
        self.assertEqual(event["fills"], self.row(D2, "followup")["fills"])
        self.source = "tencent"
        self.stage(4)
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def final_close(self, expected="ok"):
        now = datetime.fromisoformat(self.day + "T15:25").replace(tzinfo=CN)
        with patch.object(scheduler, "now_cn", return_value=now):
            out = scheduler.run("close", runtime=self.store.runtime, do_notify=False)
        self.assertEqual(out["status"], expected, out)
        self.assertFalse(out["orders"] or out.get("fills"))

    def test_final_close_then_next_plan_after_two_lost_windows(self):
        self.buy()
        for day, last in ((D2, 1), (D3, 2)):
            self.start(day, {B: .6}, auction={B: 200})
            self.finish(last)
            with patch.object(feeds, "minutes", side_effect=TimeoutError("outage")):
                for _ in range(2):
                    self.stage(last + 1, "fail_closed")
            self.stage(4, "fail_closed")
            self.final_close()
            self.final_close("duplicate")
            close = self.row(day, "close")
            self.assertTrue(close["valuation_only"])
            self.assertFalse(close["complete"] or self.store.get_risk()["pending_reconcile"])
            self.assertEqual(close["positions"], {S: 18000} if day == D2 else {S: 18000, B: 200})
            with self.store.connect() as conn:
                path = conn.execute("SELECT minute_nav FROM paper_sessions WHERE day=?", (day,)).fetchone()
            self.assertEqual(json.loads(path[0])[-1][0], "1500")
        self.start(D4)
        self.stage(0)

    def test_final_close_rejects_missing_receipt_and_unpriced_exposure(self):
        self.buy()
        self.start(D2, {B: .6}, auction={B: 200})
        self.finish(2)
        self.closing.side_effect = ValueError("missing close")
        self.final_close("fail_closed")
        self.closing.assert_called_with(D2, {S, B})
        self.closing.side_effect = None
        with self.store.tx() as c:
            c.execute("DELETE FROM paper_fills WHERE trade_date=?", (D2,))
        self.final_close("fail_closed")
        self.assertIsNone(self.row(D2, "close"))
        self.assertTrue(self.store.get_risk()["pending_reconcile"])

    def test_final_close_only_daily_prices_preserves_breaker_and_review(self):
        self.buy()
        self.start(D2)
        self.bars[S] = {"0932": (2.4, 10000000)}
        self.finish(3)
        with patch.object(feeds, "minutes", side_effect=TimeoutError("outage")):
            self.stage(4, "fail_closed")
            self.final_close()
        self.assertTrue(self.row(D2, "close")["review_required"])
        risk = self.store.get_risk()
        self.assertTrue(risk["breaker_active"] and risk["pending_reconcile"])
        self.start(D3)
        self.stage(0, "fail_closed")

    def test_never_held_target_cannot_break_valuation_or_reappear_after_open(self):
        self.buy()
        self.start(D2, {B: .6})
        self.finish(1)
        self.assertEqual(set(self.row(D2, "auction")["prints"]), {S, B})
        self.assertFalse(self.row(D2, "preopen")["orders"])
        def missing(symbol, day, cutoff=None):
            if symbol == B:
                raise ValueError("no usable intraday data")
            return self.minutes(symbol, day, cutoff)
        with patch.object(feeds, "minutes", side_effect=missing):
            self.stage(2)
        self.stage(3)
        self.stage(4)
        self.closing.assert_called_with(D2, {S})
        close = self.row(D2, "close")
        self.assertEqual(set(close["excluded"]), {B})
        self.assertFalse(close["complete"] or close["positions"])
        self.assertFalse(self.store.get_risk()["pending_reconcile"])
        self.start(D3)
        self.stage(0)
        self.assertNotIn(B, self.row(D3, "preopen")["plan"]["wanted"])

    def test_followup_with_all_targets_filled_skips_idle_quotes_but_close_still_checks(self):
        self.buy()
        self.start(D2, {B: .2})
        self.finish(3)
        with self.store.connect() as c:
            windows = alerts.snapshot(c, D2, "1129")
        self.assertEqual({f["side"] for f in windows["followup"]["fills"]}, {"sell", "buy"})
        with patch.object(data, "minute_tapes", side_effect=RuntimeError("unavailable")) as read:
            self.assertEqual(alerts.minute_events(D2, "1129", windows), ([], []))
            read.assert_not_called()
            self.stage(4, "fail_closed")
            read.assert_called_once()
        self.stage(4)
        self.assertTrue(self.row(D2, "close")["complete"])

    def test_prior_revision_survives_daily_fallback_without_exposure(self):
        self.start(D1, {S: .6})
        self.finish(2)
        self.bars[S] = {"0932": (2.0, 0)}
        self.stage(3)
        self.assertTrue(self.row(D1, "followup")["revised"])
        with patch.object(feeds, "minutes", side_effect=TimeoutError("outage")):
            self.final_close()
        self.assertTrue(self.store.get_risk()["pending_reconcile"])
