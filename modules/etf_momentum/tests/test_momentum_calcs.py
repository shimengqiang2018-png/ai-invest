"""Tests for modules/etf_momentum/momentum_calcs.py — cifangquant momentum parity reproduction."""

import unittest

from modules.etf_momentum.momentum_calcs import (
    GOLD_EXAMPLE,
    apply_hfq_adjustment,
    compute_momentum,
    rsrs_momentum,
    simple_momentum,
    slope_momentum,
    trunc4,
    weighted_slope_momentum,
)


class TruncationTests(unittest.TestCase):
    def test_trunc4_truncates_not_rounds(self):
        self.assertEqual(trunc4(2.24559), 2.2455)
        self.assertEqual(trunc4(2.24549), 2.2454)
        self.assertEqual(trunc4(-1.23456), -1.2345)
        self.assertEqual(trunc4(0.0), 0.0)


class SlopeMomentumTests(unittest.TestCase):
    def test_gold_example_matches_platform(self):
        """518880 gold example published by the platform's momentum tool."""
        result = slope_momentum(GOLD_EXAMPLE, 25)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["slope"], 0.005219, places=6)
        self.assertAlmostEqual(result["intercept"], 2.1137, places=4)
        self.assertAlmostEqual(result["annualized_return"], 2.6870, places=4)
        self.assertAlmostEqual(result["r_squared"], 0.8357, places=4)
        self.assertAlmostEqual(result["ss_residual"], 0.006964, places=5)
        self.assertAlmostEqual(result["ss_total"], 0.042378, places=5)
        self.assertEqual(result["final_momentum"], 2.2454)

    def test_insufficient_data_returns_none(self):
        self.assertIsNone(slope_momentum([1.0, 2.0], 25))
        self.assertIsNone(slope_momentum([-1.0] * 30, 25))


class WeightedSlopeMomentumTests(unittest.TestCase):
    def test_v1_and_v2_use_different_r2_conventions(self):
        v1 = weighted_slope_momentum(GOLD_EXAMPLE, 25, "legacy")
        v2 = weighted_slope_momentum(GOLD_EXAMPLE, 25, "v2")
        self.assertIsNotNone(v1)
        self.assertIsNotNone(v2)
        # V1: weight w, unclamped; V2: weight w^2, clamped
        self.assertAlmostEqual(v1["r_squared"], 0.8563, places=4)
        self.assertAlmostEqual(v2["r_squared"], 0.8620, places=4)
        self.assertEqual(v1["final_momentum"], 2.6558)
        self.assertEqual(v2["final_momentum"], 2.6736)

    def test_weights_are_linspace_1_2(self):
        result = weighted_slope_momentum(GOLD_EXAMPLE, 25, "legacy")
        self.assertAlmostEqual(result["weights"][0], 1.0)
        self.assertAlmostEqual(result["weights"][-1], 2.0)
        self.assertAlmostEqual(result["weights"][12], 1.5)

    def test_unknown_variant_raises(self):
        with self.assertRaises(ValueError):
            weighted_slope_momentum(GOLD_EXAMPLE, 25, "nope")


class SimpleMomentumTests(unittest.TestCase):
    def test_basic(self):
        # past price index = len - period (platform frontend convention)
        result = simple_momentum([1.0, 1.1, 1.2], 2)
        self.assertAlmostEqual(result["raw_momentum"], 0.090909, places=5)
        self.assertEqual(result["final_momentum"], 0.0909)

    def test_truncation_to_four_decimals(self):
        result = simple_momentum([100.0], 1, current_price=112.3456, past_price=100.0)
        self.assertEqual(result["final_momentum"], 0.1234)

    def test_custom_prices(self):
        result = simple_momentum([1.0, 2.0, 3.0], 2, current_price=2.5, past_price=1.0)
        self.assertEqual(result["final_momentum"], 1.5)


class RsrsMomentumTests(unittest.TestCase):
    @staticmethod
    def _series():
        """Three regimes with slopes 1, 2, 3 -> current RSRS above history."""
        lows, highs = [], []
        for i in range(25):
            lows.append(100.0 + i)
            highs.append(105.0 + i)          # slope 1
        for i in range(25):
            lows.append(200.0 + i)
            highs.append(210.0 + 2 * i)      # slope 2
        for i in range(25):
            lows.append(300.0 + i)
            highs.append(310.0 + 3 * i)      # slope 3
        return highs, lows

    def test_current_rsrs_and_standardization(self):
        highs, lows = self._series()
        result = rsrs_momentum(highs, lows, 25)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["current_rsrs"], 3.0, places=6)
        self.assertEqual(result["valid_count"], 49)
        self.assertGreater(result["final_momentum"], 0.0)

    def test_insufficient_data_returns_none(self):
        self.assertIsNone(rsrs_momentum([1.0] * 50, [1.0] * 50, 25))


class DispatcherTests(unittest.TestCase):
    def test_all_platform_types_dispatch(self):
        closes = [100 * (1.002 ** i) for i in range(80)]
        highs = [c * 1.02 for c in closes]
        lows = [c * 0.98 for c in closes]
        for momentum_type in (
            "simple",
            "simple_close",
            "slope",
            "slope_close",
            "weighted_slope",
            "weighted_slope_close",
            "weighted_slope_v2",
            "weighted_slope_close_v2",
            "rsrs",
        ):
            result = compute_momentum(
                momentum_type, closes, 25, highs=highs, lows=lows
            )
            self.assertIsNotNone(result, momentum_type)

    def test_weighted_variants_map_to_correct_r2(self):
        import math

        # noisy trend so R^2 < 1 and the V1/V2 weighting conventions diverge
        closes = [
            100 * (1.002 ** i) * (1 + 0.02 * math.sin(i * 0.7))
            for i in range(80)
        ]
        legacy = compute_momentum("weighted_slope", closes, 25)
        legacy_close = compute_momentum("weighted_slope_close", closes, 25)
        v2 = compute_momentum("weighted_slope_v2", closes, 25)
        v2_close = compute_momentum("weighted_slope_close_v2", closes, 25)
        self.assertEqual(legacy["variant"], "legacy")
        self.assertEqual(legacy_close["variant"], "legacy")
        self.assertEqual(v2["variant"], "v2")
        self.assertEqual(v2_close["variant"], "v2")
        # V1 (weight w, unclamped) and V2 (weight w^2, clamped) R^2 differ
        self.assertNotEqual(legacy["r_squared"], v2["r_squared"])
        self.assertNotEqual(legacy_close["r_squared"], v2_close["r_squared"])

    def test_unknown_type_raises(self):
        with self.assertRaises(ValueError):
            compute_momentum("bogus", [1.0] * 30, 25)


class HfqAdjustmentTests(unittest.TestCase):
    @staticmethod
    def _bars():
        return [
            {"date": "2022-06-28", "open": 2.40, "close": 2.44, "high": 2.45, "low": 2.39},
            {"date": "2022-06-29", "open": 2.42, "close": 2.41, "high": 2.43, "low": 2.40},
            {"date": "2022-07-01", "open": 2.38, "close": 2.37, "high": 2.39, "low": 2.36},
            {"date": "2022-07-04", "open": 2.39, "close": 2.38, "high": 2.40, "low": 2.37},
            {"date": "2022-07-05", "open": 0.60, "close": 0.604, "high": 0.61, "low": 0.599},
            {"date": "2022-07-06", "open": 0.605, "close": 0.611, "high": 0.615, "low": 0.603},
        ]

    def test_share_split_type0_multiplies_prices_after_event(self):
        bars = apply_hfq_adjustment(
            self._bars(), [{"date": "2022-07-04", "type": 0, "ratio4": 40000}]
        )
        # prices strictly after the event date are multiplied by 4 (1拆4)
        self.assertAlmostEqual(bars[0]["close"], 2.44)
        self.assertAlmostEqual(bars[3]["close"], 2.38)
        self.assertAlmostEqual(bars[4]["close"], 0.604 * 4)
        self.assertAlmostEqual(bars[5]["close"], 0.611 * 4)
        # continuity across the split: 07-04 close vs 07-05 adjusted close
        self.assertAlmostEqual(bars[3]["close"], bars[4]["close"], delta=0.05)

    def test_dividend_type1_uses_ratio_factor(self):
        bars = apply_hfq_adjustment(
            self._bars(),
            [{"date": "2022-07-04", "type": 1, "ratio4": 21420}],  # 2.142元/份
        )
        # last close strictly before event = 07-01 close 2.37
        factor = 2.37 / (2.37 - 2.142)
        self.assertAlmostEqual(bars[0]["close"], 2.44)
        # type 1 applies on/after the event date (>= event date)
        self.assertAlmostEqual(bars[3]["close"], 2.38 * factor)
        self.assertAlmostEqual(bars[4]["close"], 0.604 * factor)

    def test_event_before_data_range_ignored(self):
        bars = apply_hfq_adjustment(
            self._bars(), [{"date": "2020-01-01", "type": 0, "ratio4": 50000}]
        )
        self.assertAlmostEqual(bars[0]["close"], 2.44)
        self.assertAlmostEqual(bars[-1]["close"], 0.611)

    def test_no_events_returns_prices_unchanged(self):
        bars = apply_hfq_adjustment(self._bars(), [])
        self.assertAlmostEqual(bars[4]["close"], 0.604)


if __name__ == "__main__":
    unittest.main()
