"""Tests for DBP manual/paper accounting (temporary SQLite only)."""

import tempfile
import unittest
from decimal import Decimal as D

from modules.etf_workspace.dbp import account, paper
from modules.etf_workspace.dbp.store import Store


def _store(d):
    store = Store(d)
    store.initialize()
    return store


def _buy(
    store,
    kind="manual",
    *,
    d="2026-12-01",
    t="09:33:00",
    sym="510300",
    n=100,
    px="10",
    fee="0",
    key=None,
):
    return account.register_fill(
        store,
        kind,
        trade_date=d,
        trade_time=t,
        symbol=sym,
        side="buy",
        shares=n,
        price=px,
        fee=fee,
        idempotency_key=key,
    )


def _sell(
    store,
    kind="manual",
    *,
    d="2026-12-02",
    t="09:33:00",
    sym="510300",
    n=100,
    px="10",
    fee="0",
    key=None,
):
    return account.register_fill(
        store,
        kind,
        trade_date=d,
        trade_time=t,
        symbol=sym,
        side="sell",
        shares=n,
        price=px,
        fee=fee,
        idempotency_key=key,
    )


class AccountCycleTests(unittest.TestCase):
    def test_complete_cycle_pnl_includes_fees_and_partial_sells(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            # Cycle 1: last sell alone looks profitable vs avg cost, but total
            # cycle after all fees is a loss (-104).
            _buy(store, d="2026-12-01", t="09:30:00", n=200, px="10", fee="2")
            _sell(store, d="2026-12-01", t="10:00:00", n=100, px="9", fee="100")
            _sell(store, d="2026-12-01", t="10:30:00", n=100, px="11", fee="2")
            # Cycle 2: last sell alone looks like a loss vs avg cost, but total
            # cycle after partial-sell profit and fees is a win (+86).
            _buy(store, d="2026-12-02", t="09:30:00", n=200, px="10", fee="2")
            _sell(store, d="2026-12-02", t="10:00:00", n=100, px="11", fee="1")
            _sell(store, d="2026-12-02", t="10:30:00", n=100, px="9.9", fee="1")

            pf = account.portfolio(store, "manual", {"510300": "10"})
            self.assertEqual(pf["wins"], 1)
            self.assertEqual(pf["closed"], 2)
            self.assertAlmostEqual(pf["win_rate"], 0.5)

    def test_time_ordering_and_as_of_truncation(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            _buy(store, d="2026-12-01", t="10:00:00", n=100, px="10")
            _sell(store, d="2026-12-03", t="10:00:00", n=100, px="11")
            # Inserted later (higher id) but chronologically before the sell.
            _buy(store, d="2026-12-02", t="10:00:00", n=100, px="5")

            full = account.portfolio(store, "manual", {"510300": "10"})
            self.assertEqual(full["positions"], {"510300": 100})
            self.assertEqual(full["closed"], 0)
            self.assertEqual(full["fills"], 3)

            cut = account.portfolio(store, "manual", {"510300": "10"}, as_of="2026-12-01")
            self.assertEqual(cut["positions"], {"510300": 100})
            self.assertEqual(cut["fills"], 1)

            cut2 = account.portfolio(store, "manual", {"510300": "10"}, as_of="2026-12-02")
            self.assertEqual(cut2["positions"], {"510300": 200})

    def test_as_of_closes_cycle_only_when_sell_included(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            _buy(store, d="2026-12-01", n=100, px="10", fee="1")
            _sell(store, d="2026-12-05", n=100, px="11", fee="1")

            before = account.portfolio(store, "manual", {"510300": "10"}, as_of="2026-12-04")
            self.assertEqual(before["positions"], {"510300": 100})
            self.assertEqual(before["closed"], 0)
            self.assertEqual(before["fills"], 1)

            after = account.portfolio(store, "manual", {"510300": "11"}, as_of="2026-12-05")
            self.assertEqual(after["positions"], {})
            self.assertEqual(after["closed"], 1)
            self.assertEqual(after["wins"], 1)
            self.assertEqual(after["fills"], 2)

    def test_missing_price_does_not_produce_zero_nav(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            _buy(store, n=100, px="4")
            with self.assertRaises(ValueError) as ctx:
                account.portfolio(store, "manual", {})
            self.assertIn("missing price", str(ctx.exception))
            with self.assertRaises(ValueError):
                account.portfolio(store, "manual", {"510300": "0"})
            # No holdings + empty prices is legitimate (nav == cash).
            empty = account.portfolio(store, "paper", {})
            self.assertEqual(D(empty["nav"]), D("60000.00"))


class RegisterValidationTests(unittest.TestCase):
    def test_lot_fee_and_cash_including_fee(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            with self.assertRaises(ValueError):
                _buy(store, n=150, px="4")
            with self.assertRaises(ValueError):
                _buy(store, n=100, px="4", fee="-0.01")
            # 15000 * 4 = 60000 exactly; the fee pushes cost over available cash.
            with self.assertRaises(ValueError) as ctx:
                _buy(store, n=15000, px="4", fee="0.2")
            self.assertEqual(str(ctx.exception), "insufficient_cash")
            # Sell cannot exceed held position.
            with self.assertRaises(ValueError) as ctx:
                _sell(store, n=100, px="4")
            self.assertEqual(str(ctx.exception), "sell_exceeds_position")
            # Buy then oversell.
            _buy(store, n=100, px="4", fee="0.2")
            with self.assertRaises(ValueError):
                _sell(store, n=200, px="4")

    def test_manual_paper_separation_and_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            r1 = _buy(store, "manual", n=1000, px="4", fee=None, key="same-key")
            self.assertFalse(r1["duplicate"])
            r2 = _buy(store, "manual", n=1000, px="4", fee=None, key="same-key")
            self.assertTrue(r2["duplicate"])
            self.assertEqual(r2["id"], r1["id"])

            # Same idempotency key in paper is a distinct account.
            p1 = _buy(store, "paper", n=200, px="4", key="same-key")
            self.assertFalse(p1["duplicate"])
            p2 = _buy(store, "paper", n=200, px="4", key="same-key")
            self.assertTrue(p2["duplicate"])
            self.assertEqual(p2["id"], p1["id"])

            with store.connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0], 1)

            manual = account.portfolio(store, "manual", {"510300": 4.0})
            paper = account.portfolio(store, "paper", {"510300": "4"})
            self.assertEqual(manual["positions"]["510300"], 1000)
            self.assertEqual(D(manual["cash"]), D("55999.80"))
            self.assertEqual(paper["positions"]["510300"], 200)

    def test_invalid_kind_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            with self.assertRaises(ValueError):
                _buy(store, "other", n=100, px="4")
            with self.assertRaises(ValueError):
                account.portfolio(store, "other", {})


class CorporateActionTests(unittest.TestCase):
    def test_split_and_cash_dividend_flow_and_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            _buy(store, "manual", d="2026-12-01", n=1000, px="4", fee="0.2")
            account.register_corporate_action(
                store,
                "manual",
                ex_date="2026-12-05",
                symbol="510300",
                share_factor="2",
                cash_per_share="0",
                pay_date=None,
            )
            account.register_corporate_action(
                store,
                "manual",
                ex_date="2026-12-06",
                symbol="510300",
                share_factor="1",
                cash_per_share="0.5",
                pay_date="2026-12-08",
            )
            # Paper action on the same symbol/date must not leak into manual.
            account.register_corporate_action(
                store,
                "paper",
                ex_date="2026-12-06",
                symbol="510300",
                share_factor="2",
                cash_per_share="99",
                pay_date="2026-12-08",
            )

            p1204 = account.portfolio(store, "manual", {"510300": "4"}, as_of="2026-12-04")
            self.assertEqual(p1204["positions"]["510300"], 1000)
            self.assertEqual(D(p1204["cash"]), D("55999.80"))

            p1205 = account.portfolio(store, "manual", {"510300": "2"}, as_of="2026-12-05")
            self.assertEqual(p1205["positions"]["510300"], 2000)
            self.assertEqual(D(p1205["cash"]), D("55999.80"))

            # Ex-date: 2000 * 0.5 = 1000 receivable, NOT available cash.
            p1206 = account.portfolio(store, "manual", {"510300": "2"}, as_of="2026-12-06")
            self.assertEqual(D(p1206["cash"]), D("55999.80"))
            self.assertEqual(D(p1206["receivable"]), D("1000.00"))
            # NAV includes receivable to avoid an artificial ex-date loss.
            self.assertEqual(D(p1206["nav"]), D("60999.80"))

            p1207 = account.portfolio(store, "manual", {"510300": "2"}, as_of="2026-12-07")
            self.assertEqual(D(p1207["cash"]), D("55999.80"))
            self.assertEqual(D(p1207["receivable"]), D("1000.00"))

            p1208 = account.portfolio(store, "manual", {"510300": "2"}, as_of="2026-12-08")
            self.assertEqual(D(p1208["cash"]), D("56999.80"))
            self.assertEqual(D(p1208["receivable"]), D("0.00"))

            paper = account.portfolio(store, "paper", {})
            self.assertEqual(paper["positions"], {})
            self.assertEqual(D(paper["cash"]), D("60000.00"))

    def test_bond_etf_ex_date_preserves_nav_until_exchange_payment(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            _buy(store, "paper", sym="511260", d="2026-12-21", n=100, px="136.784")
            def value(day, price):
                return account.portfolio(store, "paper", {"511260": price}, as_of=day)

            before = value("2026-12-21", "136.784")
            for day in ("2026-12-22", "2026-12-23", "2026-12-24"):
                ex = value(day, "134.7459")
                self.assertEqual(D(ex["exact_due"]), D("203.81"))
                self.assertEqual(D(ex["exact_cash"]), D(before["exact_cash"]))
                self.assertEqual(D(ex["exact_nav"]), D(before["exact_nav"]))
            paid = value("2026-12-25", "134.7459")
            self.assertEqual(D(paid["exact_cash"]), D(before["exact_cash"]) + D("203.81"))
            self.assertEqual(D(paid["exact_due"]), 0)
            self.assertEqual(D(paid["exact_nav"]), D(before["exact_nav"]))

    def test_minute_trace_counts_receivable_in_nav_but_cannot_spend_it(self):
        plan = {"opening": {"511260": 100}, "prices": {"511260": "134.7459"},
                "opening_cash": "100", "receivable": "203.81"}
        tapes = {"511260": {"0931": ("134.7459", 1000)}}
        path, _, worst = paper.trace(plan, tapes, [], "13778.40")
        self.assertEqual(path, [("0931", 13778.40)])
        self.assertEqual(worst, 0)
        buy = dict(side="buy", symbol="510300", trade_time="09:31:00", price="2", shares=100, fee="0")
        with self.assertRaisesRegex(ValueError, "超出资金"):
            paper.trace(plan, tapes, [buy], "13778.40")

    def test_dividend_uses_prior_day_holding(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            account.register_corporate_action(
                store,
                "manual",
                ex_date="2026-12-05",
                symbol="510300",
                share_factor="1",
                cash_per_share="1",
                pay_date="2026-12-05",
            )
            # Bought on the ex-date: not entitled (must hold before ex-date).
            _buy(store, d="2026-12-05", n=1000, px="4", fee="0")
            p = account.portfolio(store, "manual", {"510300": "4"}, as_of="2026-12-05")
            self.assertEqual(D(p["receivable"]), D("0.00"))
            self.assertEqual(D(p["cash"]), D("56000.00"))

    def test_dividend_in_cycle_pnl_and_split_sell(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            _buy(store, d="2026-12-01", n=1000, px="10", fee="0")
            account.register_corporate_action(
                store,
                "manual",
                ex_date="2026-12-02",
                symbol="510300",
                share_factor="1",
                cash_per_share="1",
                pay_date="2026-12-10",
            )
            _sell(store, d="2026-12-03", n=1000, px="9.5", fee="0")

            # Without the dividend this cycle loses 500; with it, +500.
            mid = account.portfolio(store, "manual", {}, as_of="2026-12-05")
            self.assertEqual(mid["closed"], 1)
            self.assertEqual(mid["wins"], 1)
            self.assertEqual(D(mid["cash"]), D("59500.00"))
            self.assertEqual(D(mid["receivable"]), D("1000.00"))
            paid = account.portfolio(store, "manual", {}, as_of="2026-12-10")
            self.assertEqual(D(paid["cash"]), D("60500.00"))
            self.assertEqual(D(paid["receivable"]), D("0.00"))

            # Split doubles shares so the post-split sell can close the cycle.
            _buy(store, d="2027-01-04", sym="510500", n=1000, px="10", fee="0")
            account.register_corporate_action(
                store,
                "manual",
                ex_date="2027-01-05",
                symbol="510500",
                share_factor="2",
                cash_per_share="0",
                pay_date="2027-01-05",
            )
            _sell(store, d="2027-01-06", sym="510500", n=2000, px="5.1", fee="0")
            end = account.portfolio(store, "manual", {}, as_of="2027-01-06")
            self.assertEqual(end["positions"], {})
            self.assertEqual(end["closed"], 2)
            self.assertEqual(end["wins"], 2)

    def test_corporate_action_validation_and_upsert(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            with self.assertRaises(ValueError):
                account.register_corporate_action(
                    store,
                    "manual",
                    ex_date="2026-12-05",
                    symbol="510300",
                    share_factor="0",
                    cash_per_share="0",
                    pay_date="2026-12-05",
                )
            with self.assertRaises(ValueError):
                account.register_corporate_action(
                    store,
                    "manual",
                    ex_date="2026-12-05",
                    symbol="510300",
                    share_factor="1",
                    cash_per_share="-1",
                    pay_date="2026-12-05",
                )
            with self.assertRaises(ValueError):
                account.register_corporate_action(
                    store,
                    "manual",
                    ex_date="2026-12-05",
                    symbol="510300",
                    share_factor="1",
                    cash_per_share="1",
                    pay_date="2026-12-04",
                )
            r1 = account.register_corporate_action(
                store,
                "manual",
                ex_date="2026-12-05",
                symbol="510300",
                share_factor="2",
                cash_per_share="0",
                pay_date="2026-12-05",
            )
            self.assertFalse(r1["duplicate"])
            r2 = account.register_corporate_action(
                store,
                "manual",
                ex_date="2026-12-05",
                symbol="510300",
                share_factor="3",
                cash_per_share="0",
                pay_date="2026-12-05",
            )
            self.assertTrue(r2["duplicate"])
            with store.connect() as conn:
                row = conn.execute(
                    "SELECT share_factor FROM corporate_actions WHERE account_kind='manual' "
                    "AND ex_date='2026-12-05' AND symbol='510300'"
                ).fetchone()
            self.assertEqual(row["share_factor"], "3")

    def test_fractional_split_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            store = _store(d)
            _buy(store, "manual", d="2026-12-01", n=100, px="4", fee="0")
            account.register_corporate_action(
                store,
                "manual",
                ex_date="2026-12-05",
                symbol="510300",
                share_factor="1.3333",
                cash_per_share="0",
                pay_date="2026-12-05",
            )
            with self.assertRaisesRegex(ValueError, "零碎份额"):
                account.portfolio(store, "manual", {"510300": "3"}, as_of="2026-12-05")


if __name__ == "__main__":
    unittest.main()
