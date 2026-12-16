"""Focused tests for the pure-ETF DBP three-window order planner.

Everything is an offline suggestion: these tests never touch a broker, network
or the rest of the DBP store.  They cover the fixed window rules and the
backward-compatible keyword surface.
"""

import unittest
from decimal import Decimal as D

from modules.etf_workspace.dbp.strategy import orders


NAV = D("60000")


class CompatibilityTests(unittest.TestCase):
    def test_commission_two_argument_api(self):
        self.assertEqual(orders.commission(D("1.0"), 100), D("0.20"))
        self.assertEqual(orders.commission(D("100.0"), 100), D("0.50"))

    def test_auction_lots_and_fee_compatible(self):
        prices = {"510300": 4.159, "501010": 1.0}
        out = orders.plan_orders({"510300": 0.5}, NAV, prices, {}, window="auction", cash=NAV)
        self.assertTrue(out)
        o = out[0]
        self.assertEqual(o["shares"] % 100, 0)
        self.assertEqual(o["side"], "buy")
        self.assertGreaterEqual(D(o["limit_price"]), D("4.159"))

    def test_followup_requires_confirmed_proceeds(self):
        prices = {"510300": 4.159}
        self.assertEqual(orders.plan_orders({"510300": 0.5}, NAV, prices, {}, window="followup"), [])
        out = orders.plan_orders(
            {"510300": 0.5},
            NAV,
            prices,
            {},
            window="followup",
            confirmed_proceeds=D("10000"),
            latest_prices=prices,
        )
        self.assertEqual(len(out), 1)
        self.assertLessEqual(D(out[0]["limit_price"]) * out[0]["shares"], D("10000"))

    def test_sell_before_buy_and_lot_rules(self):
        prices = {"510300": 4.0, "510500": 6.0}
        out = orders.plan_orders(
            {"510500": 0.5}, NAV, prices, {"510300": 2000}, window="continuous", cash=D("50000")
        )
        self.assertEqual(out[0]["side"], "sell")
        self.assertEqual(out[0]["shares"], 2000)
        self.assertNotEqual(out[0]["window"], "followup")
        self.assertEqual(out[1]["side"], "buy")

    def test_invalid_window_rejected(self):
        with self.assertRaises(ValueError):
            orders.plan_orders({}, NAV, {}, {}, window="closing")

    def test_inputs_not_mutated(self):
        weights = {"510300": 0.5}
        prices = {"510300": 4.159}
        holdings = {"510300": 100}
        caps = {"510300": 500}
        orders.plan_orders(weights, NAV, prices, holdings, window="auction", caps=caps)
        self.assertEqual(weights, {"510300": 0.5})
        self.assertEqual(prices, {"510300": 4.159})
        self.assertEqual(holdings, {"510300": 100})
        self.assertEqual(caps, {"510300": 500})


class AuctionTests(unittest.TestCase):
    def test_risk_buys_only_and_limit_floored_to_millesimal(self):
        # A bond weight must never produce an auction order, and the buy limit
        # is prior close * 1.01 rounded down to 0.001 (4.159 -> 4.20059 -> 4.200).
        prices = {"510300": 4.159, "511010": 100.0}
        out = orders.plan_orders(
            {"510300": 0.5, "511010": 0.2}, NAV, prices, {}, window="auction", cash=NAV
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["symbol"], "510300")
        self.assertEqual(out[0]["side"], "buy")
        self.assertEqual(out[0]["limit_price"], "4.200")
        self.assertEqual(out[0]["reason"], "rebalance_auction_preorder")

    def test_caps_are_whole_share_ceiling_and_missing_symbol_means_zero(self):
        prices = {"510300": 4.0, "510500": 6.0}
        out = orders.plan_orders(
            {"510300": 0.5, "510500": 0.3},
            NAV,
            prices,
            {},
            window="auction",
            cash=NAV,
            caps={"510300": 300},
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["symbol"], "510300")
        self.assertEqual(out[0]["shares"], 300)

    def test_cap_floored_to_whole_lots(self):
        out = orders.plan_orders(
            {"510300": 0.5}, NAV, {"510300": 4.0}, {}, window="auction", cash=NAV, caps={"510300": 259}
        )
        self.assertEqual(out[0]["shares"], 200)

    def test_sell_only_and_blocked_suppress_buys(self):
        weights = {"510300": 0.5}
        prices = {"510300": 4.0}
        self.assertEqual(
            orders.plan_orders(weights, NAV, prices, {}, window="auction", cash=NAV, sell_only=True), []
        )
        self.assertEqual(
            orders.plan_orders(weights, NAV, prices, {}, window="auction", cash=NAV, blocked={"510300"}),
            [],
        )

    def test_auction_never_uses_sale_proceeds(self):
        # No cash passed -> opening cash fallback; confirmed proceeds are ignored.
        out = orders.plan_orders(
            {"510300": 0.5}, NAV, {"510300": 4.0}, {}, window="auction", confirmed_proceeds=D("100000")
        )
        self.assertEqual(len(out), 1)
        self.assertLessEqual(D(out[0]["limit_price"]) * out[0]["shares"], NAV * D("0.95"))


class ContinuousTests(unittest.TestCase):
    def test_bond_buy_restored_and_limit_floored(self):
        out = orders.plan_orders(
            {"511010": 0.2}, NAV, {"511010": 100.0}, {}, window="continuous", cash=NAV
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["symbol"], "511010")
        self.assertEqual(out[0]["side"], "buy")
        self.assertEqual(out[0]["limit_price"], "100.500")  # floor(100 * 1.005)

    def test_uncleared_bond_blocks_different_bond(self):
        out = orders.plan_orders(
            {"511010": 0.2}, NAV, {"511010": 100.0}, {"511220": 100}, window="continuous", cash=NAV
        )
        self.assertEqual(out, [])

    def test_same_bond_can_be_added_to(self):
        # Target is 300 shares, 100 already held, so a 200-share add is allowed.
        out = orders.plan_orders(
            {"511010": 0.5}, NAV, {"511010": 100.0}, {"511010": 100}, window="continuous", cash=NAV
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["symbol"], "511010")
        self.assertEqual(out[0]["shares"], 200)

    def test_nasdaq_families_are_mutually_exclusive(self):
        # Holding one Nasdaq tracker forbids buying the other.
        out = orders.plan_orders(
            {"159941": 0.3}, NAV, {"159941": 1.0}, {"513100": 100}, window="continuous", cash=NAV
        )
        self.assertEqual(out, [])
        # A weight containing both is sanitized down to a single order.
        out = orders.plan_orders(
            {"513100": 0.2, "159941": 0.2},
            NAV,
            {"513100": 1.0, "159941": 1.0},
            {},
            window="continuous",
            cash=NAV,
        )
        self.assertEqual(len(out), 1)
        self.assertIn(out[0]["symbol"], ("513100", "159941"))

    def test_sell_before_buy_and_only_opening_cash(self):
        args = dict(
            weights={"510500": 0.5},
            nav=NAV,
            prices={"510300": 4.0, "510500": 6.0},
            holdings={"510300": 2000},
            window="continuous",
        )
        no_cash = orders.plan_orders(**args, cash=D(0))
        self.assertEqual(len(no_cash), 1)
        self.assertEqual(no_cash[0]["side"], "sell")
        self.assertEqual(no_cash[0]["limit_price"], "3.980")  # ceil(4.0 * 0.995)
        with_cash = orders.plan_orders(**args, cash=D("50000"))
        self.assertEqual([o["side"] for o in with_cash], ["sell", "buy"])

    def test_missing_price_never_creates_sell(self):
        out = orders.plan_orders(
            {}, NAV, {"510300": 4.0}, {"510300": 2000, "510500": 1000}, window="continuous", cash=NAV
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["symbol"], "510300")
        self.assertEqual(out[0]["side"], "sell")
        self.assertEqual(out[0]["shares"], 2000)

    def test_sell_only_drops_buy_leg(self):
        out = orders.plan_orders(
            {"510500": 0.5},
            NAV,
            {"510300": 4.0, "510500": 6.0},
            {"510300": 2000},
            window="continuous",
            cash=NAV,
            sell_only=True,
        )
        self.assertEqual([o["side"] for o in out], ["sell"])


class FollowupTests(unittest.TestCase):
    def test_confirmed_proceeds_only_and_floor_limit(self):
        weights = {"510300": 0.5}
        prices = {"510300": 4.159}
        out = orders.plan_orders(
            weights, NAV, prices, {}, window="followup", confirmed_proceeds=D("10000")
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["side"], "buy")
        self.assertEqual(out[0]["limit_price"], "4.179")  # floor(4.159 * 1.005)
        self.assertLessEqual(D(out[0]["limit_price"]) * out[0]["shares"], D("10000"))

    def test_blocked_and_caps_apply(self):
        weights = {"510300": 0.5}
        prices = {"510300": 4.0}
        out = orders.plan_orders(
            weights,
            NAV,
            prices,
            {},
            window="followup",
            confirmed_proceeds=D("10000"),
            blocked={"510300"},
        )
        self.assertEqual(out, [])
        out = orders.plan_orders(
            weights,
            NAV,
            prices,
            {},
            window="followup",
            confirmed_proceeds=D("10000"),
            caps={"510300": 200},
        )
        self.assertEqual(out[0]["shares"], 200)


class FeeOverrideTests(unittest.TestCase):
    def test_commission_override(self):
        self.assertEqual(
            orders.commission(D("4.04"), 100, fee_min=D("1"), fee_rate=D("0.001")), D("1.00")
        )

    def test_fee_override_changes_affordability(self):
        kwargs = dict(
            weights={"510300": 0.5},
            nav=NAV,
            prices={"510300": 4.0},
            holdings={},
            window="auction",
            cash=D("410"),
        )
        self.assertEqual(len(orders.plan_orders(**kwargs)), 1)  # default min fee 0.2
        self.assertEqual(orders.plan_orders(**kwargs, fee_min=D("10")), [])


if __name__ == "__main__":
    unittest.main()
