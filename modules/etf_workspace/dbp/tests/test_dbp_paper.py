import json
from datetime import datetime
from decimal import Decimal
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from modules.etf_workspace.dbp import account, scheduler, notify
from modules.etf_workspace.dbp.store import Store, CN
from modules.etf_workspace.dbp.strategy import feeds, live, engine, factors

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


def tape(s, d):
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
        self.start("data.opening_prints", return_value={"510300": (2.0, 200000)})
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
            out = scheduler.run(phase, runtime=self.store.runtime, do_notify=True)
        self.assertEqual(out["status"], expected, out)
        return out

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

        def dip(s, d):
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
