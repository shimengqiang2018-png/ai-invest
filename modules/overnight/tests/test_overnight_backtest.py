"""Synthetic-data tests for modules.overnight.backtest (no live strategy needed)."""

from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from modules.overnight import backtest as bt  # noqa: E402


SCHEMA = """
CREATE TABLE daily(day TEXT, code TEXT, close REAL, volume REAL, amount REAL,
                   PRIMARY KEY(day,code));
CREATE TABLE universe(day TEXT, code TEXT, name TEXT, industry TEXT, eligible INT,
                      prev_close REAL, upper_limit REAL, lower_limit REAL,
                      float_shares REAL, PRIMARY KEY(day,code));
CREATE TABLE minute(day TEXT, code TEXT, time TEXT, open REAL, high REAL, low REAL,
                    close REAL, volume REAL, amount REAL,
                    PRIMARY KEY(day,code,time));
CREATE TABLE sessions(day TEXT PRIMARY KEY, daily_complete INT, minute_complete INT,
                      universe_complete INT);
"""

SCHEMA_EXTRA = """
CREATE TABLE daily(day TEXT, code TEXT, close REAL, volume REAL, amount REAL,
                   vendor TEXT, PRIMARY KEY(day,code));
CREATE TABLE universe(day TEXT, code TEXT, name TEXT, industry TEXT, eligible INT,
                      prev_close REAL, upper_limit REAL, lower_limit REAL,
                      float_shares REAL, source_tag TEXT, PRIMARY KEY(day,code));
CREATE TABLE minute(day TEXT, code TEXT, time TEXT, open REAL, high REAL, low REAL,
                    close REAL, volume REAL, amount REAL, source_tag TEXT,
                    PRIMARY KEY(day,code,time));
CREATE TABLE sessions(day TEXT PRIMARY KEY, daily_complete INT, minute_complete INT,
                      universe_complete INT, adapter_note TEXT);
"""

D1 = "2023-08-25"   # old stamp duty
D2 = "2023-08-28"   # new stamp duty from this day
D3 = "2023-08-29"


def stub(plan):
    """plan: {day: [candidate dict, ...]}; variant-agnostic unless caller wraps."""
    def scan(conn, day, variant):
        return {"candidates": [dict(item) for item in plan.get(day, [])]}
    return scan


def candidate(code="000001", price=10.0, limit=10.0, industry="银行"):
    return {"code": code, "price": price, "limit_price": limit, "industry": industry}


class OvernightBacktestTests(unittest.TestCase):
    def db(self, days, extra=False):
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA_EXTRA if extra else SCHEMA)
        for day in days:
            conn.execute(
                "INSERT INTO sessions(day,daily_complete,minute_complete,universe_complete) "
                "VALUES (?,1,1,1)", (day,)
            )
        return conn

    def u(self, conn, day, code="000001", *, industry="银行", eligible=1,
          lower=8.0, upper=12.0):
        conn.execute(
            "INSERT OR REPLACE INTO universe(day,code,name,industry,eligible,prev_close,"
            "upper_limit,lower_limit,float_shares) VALUES (?,?,?,?,?,?,?,?,?)",
            (day, code, "测试股", industry, eligible, 10.0, upper, lower, 1e8),
        )

    def d(self, conn, day, code="000001", close=10.5, volume=1e6, amount=1e7):
        conn.execute(
            "INSERT OR REPLACE INTO daily(day,code,close,volume,amount) VALUES (?,?,?,?,?)",
            (day, code, close, volume, amount),
        )

    def m(self, conn, day, code, time, o, h, low, close, volume=100000):
        conn.execute(
            "INSERT OR REPLACE INTO minute(day,code,time,open,high,low,close,volume,amount) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (day, code, time, o, h, low, close, volume, volume * close),
        )

    def seed(self, conn, day, code="000001", *, signal=10.0, buy_low=10.0,
             buy_high=10.02, exit_close=11.0, exit_high=11.02, exit_low=10.98,
             exit_volume=100000, close=10.5, with_signal=True, with_buy=True,
             with_exit=True):
        if with_signal:
            self.m(conn, day, code, bt.SIGNAL_TIME, signal, signal + 0.02,
                   signal - 0.02, signal)
        if with_buy:
            for time in bt.BUY_WINDOW:
                self.m(conn, day, code, time, buy_low, buy_high, buy_low,
                       buy_low)
        if with_exit:
            # 09:35 is the completed confirmation bar; 09:36 is the next
            # trading minute whose OPEN drives the exit fill price.
            self.m(conn, day, code, bt.EXIT_TIME, exit_close, exit_high,
                   exit_low, exit_close, exit_volume)
            self.m(conn, day, code, "09:36", exit_close, exit_high,
                   exit_low, exit_close, exit_volume)
        self.d(conn, day, code, close)

    def run_bt(self, conn, plan, start, end, split, capital=100000, variant="C"):
        with mock.patch.object(bt, "_scanner", stub(plan)), mock.patch.object(bt, "_entry_check", return_value=True):
            return bt.backtest(conn, start, end, split, capital, variant)

    # -- fee model ---------------------------------------------------------
    def test_fee_helpers_including_stamp_change(self):
        self.assertEqual(float(bt.commission(1000)), 5.0)            # minimum
        self.assertEqual(float(bt.commission(100000)), 25.0)         # 0.025%
        self.assertAlmostEqual(float(bt.transfer_fee(10000)), 0.10)
        self.assertAlmostEqual(float(bt.stamp_fee(10000, "2023-08-27")), 10.00)
        self.assertAlmostEqual(float(bt.stamp_fee(10000, D2)), 5.00)

    # -- core fill / exit / fees ------------------------------------------
    def test_buy_exit_fees_metrics_and_disclosure(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
            self.seed(conn, day)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["quantity"], 400)             # 5% cap, 100-lot
        self.assertAlmostEqual(trade["entry_price"], 10.00)  # price capped by limit
        self.assertAlmostEqual(trade["exit_price"], 10.99)   # 09:35 close - slip
        self.assertAlmostEqual(trade["entry_fee"], 5.04)     # 5 min + transfer
        self.assertAlmostEqual(trade["exit_fee"], 7.24)      # 5 + 0.04 + 2.20
        self.assertAlmostEqual(trade["net"], 383.72)
        self.assertAlmostEqual(result["final_equity"], 100383.72, places=2)
        self.assertAlmostEqual(result["net_return"], 0.003837, places=5)
        self.assertEqual(trade["exit_time"], "09:36")   # next trading minute, not 09:35
        self.assertEqual(trade["exit_reason"], "scheduled")
        self.assertEqual(result["metrics"]["train"]["trades"], 1)  # by signal day
        self.assertEqual(result["metrics"]["oos"]["trades"], 0)
        self.assertAlmostEqual(result["metrics"]["all"]["win_rate"], 1.0)
        self.assertTrue(result["is_simulation"])
        self.assertIn("simulation", result["disclaimer"].lower())
        self.assertEqual(result["coverage"]["rejections"]["filled"], 1)

    def test_stamp_duty_change_affects_only_sell_side(self):
        old_days, new_days = ["2023-08-24", D1], [D1, D2]
        nets = []
        for days in (old_days, new_days):
            conn = self.db(days)
            for day in days:
                self.u(conn, day)
                self.seed(conn, day, exit_close=11.0)
            plan = {days[0]: [candidate()]}
            result = self.run_bt(conn, plan, days[0], days[1], days[1])
            nets.append(result["trades"][0]["net"])
        self.assertAlmostEqual(nets[0], 381.52)   # old stamp 4.40
        self.assertAlmostEqual(nets[1], 383.72)   # new stamp 2.20
        self.assertAlmostEqual(nets[1] - nets[0], 2.20, places=2)

    def test_limit_must_be_touched_and_execution_capped_by_pit_upper_limit(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day, upper=10.5)
            self.seed(conn, day, buy_low=10.05 if day == D1 else 10.0)
        missed = self.run_bt(conn, {D1: [candidate(limit=10.0)]}, D1, D2, D2)
        self.assertEqual(missed["trades"], [])
        self.assertEqual(missed["coverage"]["rejections"]["limit_not_touched"], 1)

        conn2 = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn2, day, upper=10.5)
            self.seed(conn2, day, buy_low=10.0)
        filled = self.run_bt(conn2, {D1: [candidate(limit=12.0)]}, D1, D2, D2)
        self.assertAlmostEqual(filled["trades"][0]["entry_price"], 10.01)

    # -- delayed exits -----------------------------------------------------
    def test_limit_down_delays_exit_and_blocks_new_positions(self):
        conn = self.db([D1, D2, D3])
        for day in (D1, D2, D3):
            self.u(conn, day)
        self.seed(conn, D1)
        # D2 is a genuinely limit-down session: only the early limit-down
        # bars exist, so later retry slots have no data and cannot fill.
        self.seed(conn, D2, with_signal=False, with_buy=False,
                  exit_close=8.0, exit_high=8.0, exit_low=7.8, close=8.0)
        self.seed(conn, D3, with_signal=False, with_buy=False,
                  exit_close=11.0, close=11.0)
        plan = {day: [candidate(code="000001")] for day in (D1, D2, D3)}
        result = self.run_bt(conn, plan, D1, D3, D2)

        self.assertEqual(result["scan_calls"], [D1, D3])       # D2 blocked
        self.assertEqual(result["coverage"]["rejections"]["blocked_by_delayed_exit"], 1)
        self.assertEqual(len(result["delayed_exit_events"]), 1)
        self.assertEqual(result["delayed_exit_events"][0]["reason"], "limit_down")
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["exit_day"], D3)
        self.assertEqual(result["trades"][0]["exit_reason"], "after_delay")
        self.assertEqual(result["trades"][0]["delayed_days"], 1)

    def test_partial_liquidity_sells_lot_and_delays_remainder(self):
        conn = self.db([D1, D2, D3])
        for day in (D1, D2, D3):
            self.u(conn, day)
        self.seed(conn, D1)
        self.seed(conn, D2, with_signal=False, with_buy=False,
                  exit_close=11.0, exit_volume=2500, close=11.0)
        self.seed(conn, D3, with_signal=False, with_buy=False,
                  exit_close=11.0, close=11.0)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D3, D2)
        self.assertEqual([t["quantity"] for t in result["trades"]], [200, 200])
        self.assertEqual(result["trades"][0]["exit_reason"], "partial_liquidity")
        self.assertEqual(result["trades"][1]["exit_reason"], "after_delay")
        self.assertEqual(result["coverage"]["rejections"]["delayed_partial_liquidity"], 1)

    def test_missing_exit_bar_delays_and_reports_gap(self):
        conn = self.db([D1, D2, D3])
        for day in (D1, D2, D3):
            self.u(conn, day)
        self.seed(conn, D1)
        self.seed(conn, D2, with_signal=False, with_buy=False,
                  with_exit=False, close=10.0)
        self.seed(conn, D3, with_signal=False, with_buy=False,
                  exit_close=11.0, close=11.0)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D3, D2)
        self.assertIn([D2, "000001", "missing_bar"], result["coverage"]["missing_exit_bar"])
        self.assertEqual(result["trades"][0]["exit_day"], D3)

    # -- PIT discipline ----------------------------------------------------
    def test_missing_pit_universe_is_explicit_and_never_backfilled(self):
        conn = self.db([D1, D2])
        self.u(conn, D1)                       # only the earlier day has PIT row
        self.seed(conn, D1)
        # Deliberately no universe row on D2: no fallback to D1 data is allowed.
        self.seed(conn, D2)
        self.m(conn, D2, "000002", bt.SIGNAL_TIME, 10, 10.02, 9.98, 10)
        result = self.run_bt(conn, {D2: [candidate(code="000002")]}, D1, D2, D2)
        self.assertEqual(result["trades"], [])
        self.assertIn([D2, "000002"], result["coverage"]["missing_pit_universe"])
        self.assertEqual(result["coverage"]["rejections"]["missing_pit_universe"], 1)
        self.assertEqual(result["coverage"]["coverage_pct"], 0.0)

    def test_pit_industry_and_eligibility_are_authoritative(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day, industry="银行")
            self.seed(conn, day)
        result = self.run_bt(
            conn, {D1: [candidate(industry="地产")]}, D1, D2, D2
        )
        trade = result["trades"][0]
        self.assertEqual(trade["industry"], "银行")     # PIT, not candidate value
        self.assertIn([D1, "000001", "地产", "银行"],
                      result["coverage"]["pit_industry_mismatch"])

        conn2 = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn2, day, eligible=0)
            self.seed(conn2, day)
        blocked = self.run_bt(conn2, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(blocked["trades"], [])
        self.assertIn([D1, "000001"], blocked["coverage"]["not_eligible"])

    def test_missing_signal_bar_invalidates_candidate(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
            self.seed(conn, day, with_signal=(day == D2))
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(result["trades"], [])
        self.assertEqual(result["coverage"]["rejections"]["missing_signal_bar"], 1)
        self.assertIn([D1, "000001"], result["coverage"]["missing_signal_bar"])

    # -- allocation and units ---------------------------------------------
    def test_single_total_allocation_and_100_share_lots(self):
        codes = ["000001", "000002", "000003", "000004"]
        conn = self.db([D1, D2])
        for day in (D1, D2):
            for code in codes:
                self.u(conn, day, code)
                self.seed(conn, day, code)
        plan = {D1: [candidate(code=code) for code in codes]}
        result = self.run_bt(conn, plan, D1, D2, D2, capital=50000)
        positions = result["equity"][0]
        self.assertEqual(positions["open_positions"], 2)     # 10% total cap binds
        self.assertEqual(len(result["trades"]), 2)
        for trade in result["trades"]:
            self.assertEqual(trade["quantity"] % 100, 0)
            self.assertLessEqual(trade["quantity"] * trade["entry_price"], 2500.0)

    # -- end-of-range state ------------------------------------------------
    def test_terminal_unliquidated_position_marked_not_realized(self):
        conn = self.db([D1])
        self.u(conn, D1)
        self.seed(conn, D1, close=10.2)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D1, D1)
        self.assertEqual(result["trades"], [])
        terminal = result["terminal_unliquidated_positions"]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["status"], "unliquidated_at_end")
        self.assertEqual(terminal[0]["quantity"], 400)
        self.assertAlmostEqual(terminal[0]["last_mark"], 10.2)
        self.assertGreater(terminal[0]["marked_value_net_of_sell_fees"], 0)
        self.assertGreater(result["final_equity"], 100000)

    def test_chronology_no_lookahead_and_valid_api(self):
        calls = []

        def scan(conn, day, variant):
            calls.append((day, variant))
            self.assertIn(day, (D1, D2))       # scan only ever sees a real session
            return {"candidates": [candidate()] if day == D1 else []}

        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
            self.seed(conn, day)
        with mock.patch.object(bt, "_scanner", scan), mock.patch.object(bt, "_entry_check", return_value=True):
            result = bt.backtest(conn, D1, D2, D2, 100000, "B")
        self.assertEqual(calls, [(D1, "B"), (D2, "B")])
        self.assertEqual(result["variant"], "B")
        self.assertEqual(result["trades"][0]["signal_day"], D1)
        self.assertTrue(result["trades"][0]["exit_day"] > result["trades"][0]["entry_day"])
        self.assertEqual(result["api"]["backtest"],
                         "backtest(conn, start, end, split, capital=100000, variant='C')")
        self.assertEqual(result["api"]["report"],
                         "report(conn, start, end, split, capital=100000)")

    def test_invalid_dates_variant_and_missing_strategy(self):
        conn = self.db([D1])
        with self.assertRaises(ValueError):
            bt.backtest(conn, D2, D1, D1)
        with self.assertRaises(ValueError):
            bt.backtest(conn, D1, D2, D2, variant="Z")
        with mock.patch.object(bt, "_scanner", side_effect=ImportError("no strategy")):
            with self.assertRaises(RuntimeError):
                bt.backtest(conn, D1, D2, D2)

    # -- comparative report ------------------------------------------------
    def test_report_compares_abc_with_frozen_config(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            for code in ("000001", "000002", "000003"):
                self.u(conn, day, code)
                self.seed(conn, day, code)

        def scan(conn, day, variant):
            code = {"A": "000001", "B": "000002", "C": "000003"}[variant]
            return {"candidates": [candidate(code=code, limit=10.0)] if day == D1 else []}

        with mock.patch.object(bt, "_scanner", scan), mock.patch.object(bt, "_entry_check", return_value=True):
            out = bt.report(conn, D1, D2, D2, 100000)
        self.assertEqual(tuple(sorted(out["variants"])), bt.VARIANTS)
        fingerprints = {r["config_fingerprint"] for r in out["variants"].values()}
        self.assertEqual(len(fingerprints), 1)
        self.assertEqual(out["config_fingerprint"], bt.config_fingerprint())
        for variant in bt.VARIANTS:
            self.assertEqual(out["variants"][variant]["scan_calls"], [D1, D2])
            self.assertEqual(out["comparison"][variant]["train"]["trades"], 1)
            self.assertEqual(out["comparison"][variant]["oos"]["trades"], 0)
            self.assertEqual(out["comparison"][variant]["all"]["trades"], 1)
            self.assertAlmostEqual(out["variants"][variant]["net_return"], 0.0038372, places=5)
        self.assertTrue(all(v["is_simulation"] for v in out["variants"].values()))

    def test_adapter_added_columns_are_tolerated(self):
        conn = self.db([D1, D2], extra=True)
        for day in (D1, D2):
            conn.execute(
                "INSERT INTO universe(day,code,name,industry,eligible,prev_close,upper_limit,"
                "lower_limit,float_shares,source_tag) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (day, "000001", "测试股", "银行", 1, 10.0, 12.0, 8.0, 1e8, "adapter"),
            )
            conn.execute(
                "INSERT INTO daily(day,code,close,volume,amount,vendor) VALUES (?,?,?,?,?,?)",
                (day, "000001", 10.5, 1e6, 1e7, "adapter"),
            )
            for time, o, h, low, close, volume in (
                (bt.SIGNAL_TIME, 10, 10.02, 9.98, 10, 100000),
                *[(t, 10, 10.02, 10, 10, 100000) for t in bt.BUY_WINDOW],
                (bt.EXIT_TIME, 11, 11.02, 10.98, 11, 100000),
                ("09:36", 11, 11.02, 10.98, 11, 100000),
            ):
                conn.execute(
                    "INSERT INTO minute(day,code,time,open,high,low,close,volume,amount,"
                    "source_tag) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (day, "000001", time, o, h, low, close, volume, volume * close, "adapter"),
                )
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(len(result["trades"]), 1)

    # -- regression: review findings B1/B2/B6/B10/B11/B12 -----------------
    def test_buy_fills_when_low_touches_limit_even_if_close_recovers(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
            self.seed(conn, day)
        # 14:51 dips to the 10.00 limit then closes back at 10.50.  A limit
        # order resting since 14:50 must fill; deciding from the close (old
        # B2 behaviour) would wrongly reject this legitimate fill.
        for time in bt.BUY_WINDOW:
            self.m(conn, D1, "000001", time, 9.90, 10.60, 9.80, 10.50, 100000)
        result = self.run_bt(conn, {D1: [candidate(limit=10.0)]}, D1, D2, D2)
        self.assertEqual(len(result["trades"]), 1)
        self.assertAlmostEqual(result["trades"][0]["entry_price"], 9.91)

    def test_exit_uses_only_fill_bar_open_not_its_future_low_or_volume(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
            self.seed(conn, day)
        # 09:36 opens at 11.00 (fillable), but its own low breaks the lower
        # limit and volume is zero -- both only knowable after the bar closes.
        # They must not cancel the open fill.
        self.m(conn, D2, "000001", "09:36", 11.0, 11.02, 7.5, 7.5, 0)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(len(result["trades"]), 1)
        self.assertAlmostEqual(result["trades"][0]["exit_price"], 10.99)
        self.assertEqual(result["trades"][0]["exit_time"], "09:36")

    def test_open_limit_down_delays_then_retries_same_day(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
            self.seed(conn, day)
        # 09:35 confirms, but 09:36 OPENS at the lower limit -> no fill.
        # 09:37 confirms and 09:38 opens normally -> fill at 09:38.
        self.m(conn, D2, "000001", "09:36", 8.0, 8.0, 8.0, 8.0, 100000)
        self.m(conn, D2, "000001", "09:37", 11.0, 11.02, 10.98, 11.0, 100000)
        self.m(conn, D2, "000001", "09:38", 11.0, 11.02, 10.98, 11.0, 100000)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["exit_time"], "09:38")
        self.assertAlmostEqual(result["trades"][0]["exit_price"], 10.99)

    def test_exit_participation_comes_from_confirmation_bar_volume(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
        self.seed(conn, D1)
        self.seed(conn, D2, with_signal=False, with_buy=False, with_exit=False)
        # Confirmation bar volume 2500 -> sellable 200 shares; the fill bar's
        # million-share volume is future information and must not inflate it.
        self.m(conn, D2, "000001", bt.EXIT_TIME, 11.0, 11.02, 10.98, 11.0, 2500)
        self.m(conn, D2, "000001", "09:36", 11.0, 11.02, 10.98, 11.0, 1000000)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        day_two = [t for t in result["trades"] if t["exit_day"] == D2]
        self.assertEqual([t["quantity"] for t in day_two], [200])
        self.assertEqual(day_two[0]["exit_reason"], "partial_liquidity")

    def test_exit_confirm_last_slot_1456_fills_1457(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
        self.seed(conn, D1)
        self.seed(conn, D2, with_signal=False, with_buy=False, with_exit=False)
        self.m(conn, D2, "000001", "14:56", 11.0, 11.02, 10.98, 11.0, 100000)
        self.m(conn, D2, "000001", "14:57", 11.0, 11.02, 10.98, 11.0, 100000)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["exit_time"], "14:57")

    def test_exit_confirm_after_1456_is_ignored(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
        self.seed(conn, D1)
        self.seed(conn, D2, with_signal=False, with_buy=False, with_exit=False)
        # Only 14:57/14:58 look tradable -- beyond the last valid confirm.
        self.m(conn, D2, "000001", "14:57", 11.0, 11.02, 10.98, 11.0, 100000)
        self.m(conn, D2, "000001", "14:58", 11.0, 11.02, 10.98, 11.0, 100000)
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(result["trades"], [])
        self.assertEqual(len(result["delayed_exit_events"]), 1)

    def test_exit_uses_per_symbol_bars_without_full_market_minute_complete(self):
        conn = self.db([D1, D2])
        for day in (D1, D2):
            self.u(conn, day)
            self.seed(conn, day)
        # D2's minute feed is flagged incomplete market-wide, yet this
        # symbol's own 09:35/09:36 bars are valid: the exit still fills (B10).
        conn.execute("UPDATE sessions SET minute_complete=0 WHERE day=?", (D2,))
        result = self.run_bt(conn, {D1: [candidate()]}, D1, D2, D2)
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["exit_day"], D2)
        self.assertIn(D2, result["coverage"]["sessions_incomplete"])

    def test_total_cap_reserves_buy_fees(self):
        # Synthetic price makes the fixed minimum commission a large share of
        # each order, exposing whether the total cap reserves buy fees (B11).
        codes = ["000001", "000002", "000003"]
        conn = self.db([D1, D2])
        for day in (D1, D2):
            for code in codes:
                self.u(conn, day, code)
                self.seed(conn, day, code, buy_low=0.05, buy_high=0.06)
        plan = {D1: [candidate(code=code, price=0.05, limit=0.05) for code in codes]}
        result = self.run_bt(conn, plan, D1, D2, D2, capital=2100)
        self.assertEqual(len(result["trades"]), 2)
        self.assertEqual(result["coverage"]["rejections"]["total_cap_reached"], 1)

    def test_zero_usable_days_nulls_all_money_metrics(self):
        conn = self.db([D1])
        self.u(conn, D1)
        self.seed(conn, D1)

        def unavailable(conn, day, variant):
            return {"status": "data_unavailable", "reason": "no pit", "candidates": []}

        with mock.patch.object(bt, "_scanner", unavailable):
            result = bt.backtest(conn, D1, D1, D1)
        keys = ("base_equity", "final_equity", "net_profit", "net_return",
                "max_drawdown", "max_drawdown_pct", "average_trade_net", "win_rate")
        for window in ("all", "train", "oos"):
            metric = result["metrics"][window]
            self.assertEqual(metric["usable_days"], 0)
            for key in keys:
                self.assertIsNone(metric[key], key)
            self.assertIsNotNone(metric["days"])    # factual counts survive
        self.assertEqual(result["metrics"]["all"]["days"], 1)
        self.assertIsNone(result["final_equity"])
        self.assertIsNone(result["net_return"])


if __name__ == "__main__":
    unittest.main()
