"""Tests for modules/etf_momentum/momentum_versions.py — multi-version momentum engine."""

import math
import unittest

from modules.etf_momentum.momentum_calcs import GOLD_EXAMPLE, slope_momentum
from modules.etf_momentum.momentum_core import MomentumConfig, evaluate_momentum_signal
from modules.etf_momentum.momentum_versions import (
    apply_version_to_snapshot,
    parse_momentum_type,
    version_label,
    version_momentum_score,
    version_scores_for_bars,
)
from modules.etf_momentum.strategy_monitor import build_monitor_report


def make_bars(count=300, drift=0.0008):
    bars = []
    previous = 100.0
    for index in range(count):
        close = 100.0 * math.exp(
            drift * index + 0.012 * math.sin(index * 0.7)
        )
        bars.append({
            "date": f"2025-{index + 1:03d}",
            "open": previous,
            "high": max(previous, close) * 1.003,
            "low": min(previous, close) * 0.997,
            "close": close,
            "volume": 1_000_000 + (index % 5) * 10_000,
        })
        previous = close
    return tuple(bars)


def gold_bars():
    bars = []
    dates = [
        "2026-07-22", "2026-07-23", "2026-07-24", "2026-07-27", "2026-07-28",
        "2026-07-29", "2026-07-30", "2026-07-31", "2026-08-03", "2026-08-04",
        "2026-08-05", "2026-08-06", "2026-08-07", "2026-08-10", "2026-08-11",
        "2026-08-12", "2026-08-13", "2026-08-14", "2026-08-17", "2026-08-18",
        "2026-08-19", "2026-08-20", "2026-08-21", "2026-08-24", "2026-08-25",
    ]
    for date, close in zip(dates, GOLD_EXAMPLE):
        bars.append({
            "date": date,
            "open": close * 0.998,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1_000_000,
        })
    return tuple(bars)


class ParseMomentumTypeTests(unittest.TestCase):
    def test_default_is_legacy(self):
        self.assertEqual(parse_momentum_type(None), "legacy")
        self.assertEqual(parse_momentum_type(""), "legacy")

    def test_canonical_and_close_variants(self):
        self.assertEqual(parse_momentum_type("slope"), "slope")
        self.assertEqual(parse_momentum_type("slope_close"), "slope_close")
        self.assertEqual(parse_momentum_type("weighted_slope_v2"), "weighted_slope_v2")

    def test_chinese_aliases(self):
        self.assertEqual(parse_momentum_type("加权斜率(分时版)-V2"), "weighted_slope_v2")
        self.assertEqual(parse_momentum_type("斜率"), "slope")
        self.assertEqual(parse_momentum_type("RSRS动量"), "rsrs")

    def test_unknown_raises(self):
        with self.assertRaises(ValueError):
            parse_momentum_type("不存在的动量")

    def test_labels(self):
        self.assertEqual(version_label("weighted_slope_v2"), "加权斜率-V2")


class VersionMomentumScoreTests(unittest.TestCase):
    def test_slope_matches_platform_example(self):
        bars = gold_bars()
        score = version_momentum_score(bars, len(bars) - 1, "slope", 25)
        self.assertEqual(score, 2.2454)

    def test_score_equals_calcs_on_same_window(self):
        bars = make_bars(300)
        idx = 299
        closes = [float(b["close"]) for b in bars[: idx + 1]]
        expected = slope_momentum(closes, 25)["final_momentum"]
        self.assertEqual(version_momentum_score(bars, idx, "slope", 25), expected)

    def test_insufficient_data_returns_none(self):
        bars = make_bars(20)
        self.assertIsNone(version_momentum_score(bars, 19, "slope", 25))
        self.assertIsNone(version_momentum_score(bars, 19, "rsrs", 25))

    def test_series_aligned_to_bars(self):
        bars = make_bars(80)
        series = version_scores_for_bars(bars, "slope", 25)
        self.assertEqual(len(series), len(bars))
        self.assertIsNone(series[10])
        self.assertIsNotNone(series[-1])
        # legacy 返回空序列
        self.assertEqual(version_scores_for_bars(bars, "legacy", 25), [])


class ApplyVersionToSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.bars = make_bars(300)
        self.config = MomentumConfig()
        self.snapshot = evaluate_momentum_signal(
            "AAA", self.bars, len(self.bars) - 1, self.config
        )

    def test_legacy_returns_unchanged(self):
        applied = apply_version_to_snapshot(
            self.snapshot, self.bars, "legacy", 25, config=self.config
        )
        self.assertIs(applied, self.snapshot)

    def test_slope_replaces_ranking_score(self):
        applied = apply_version_to_snapshot(
            self.snapshot, self.bars, "slope", 25, config=self.config
        )
        expected = version_momentum_score(self.bars, len(self.bars) - 1, "slope", 25)
        self.assertEqual(applied.raw_rsrs_score, expected)
        self.assertEqual(applied.metrics["display_rsrs_score"], expected)
        self.assertEqual(applied.metrics["momentum_type"], "slope")
        self.assertIsInstance(applied.passed, bool)

    def test_threshold_controls_pass(self):
        applied_high = apply_version_to_snapshot(
            self.snapshot, self.bars, "slope", 25,
            threshold=1e9, config=self.config,
        )
        self.assertFalse(applied_high.passed)

    def test_price_series_overrides_momentum_window(self):
        # 把最后一根收盘价替换为显著更高的分时价，斜率动量应上升
        last_date = self.bars[-1]["date"]
        base = version_momentum_score(self.bars, len(self.bars) - 1, "slope", 25)
        series = {last_date: self.bars[-1]["close"] * 1.15}
        boosted = version_momentum_score(
            self.bars, len(self.bars) - 1, "slope", 25, price_series=series
        )
        self.assertGreater(boosted, base)
        applied = apply_version_to_snapshot(
            self.snapshot, self.bars, "slope", 25,
            config=self.config, price_series=series,
        )
        self.assertEqual(applied.raw_rsrs_score, boosted)


class MonitorWiringTests(unittest.TestCase):
    """调度器前置链路：strategy_monitor 把动量版本传给扫描器。"""

    def _provider(self, captured):
        def provider(
            pool,
            momentum_period=25,
            switch_buffer=1.0,
            holding=None,
            momentum_type="legacy",
            momentum_prices_by_code=None,
        ):
            captured["momentum_type"] = momentum_type
            captured["momentum_prices_by_code"] = momentum_prices_by_code
            return {
                "status": "no_signal",
                "as_of": None,
                "items": [],
                "errors": [],
                "selected": None,
                "position_fraction": 0.0,
                "position_advice": "",
                "position_rule": {},
                "pool_complete": True,
                "momentum_type": momentum_type,
            }
        return provider

    def test_default_is_legacy(self):
        captured = {}
        build_monitor_report(
            momentum_provider=self._provider(captured),
            include_momentum=True,
            include_grid=False,
            include_audit=False,
        )
        self.assertEqual(captured["momentum_type"], "legacy")

    def test_explicit_slope_passed_through(self):
        captured = {}
        report = build_monitor_report(
            momentum_provider=self._provider(captured),
            include_momentum=True,
            include_grid=False,
            include_audit=False,
            momentum_type="slope",
        )
        self.assertEqual(captured["momentum_type"], "slope")
        self.assertEqual(report["momentum"]["momentum_type"], "slope")

    def test_intraday_prices_passed_through(self):
        captured = {}
        series = {"518880": {"2026-08-24": 9.551}}
        build_monitor_report(
            momentum_provider=self._provider(captured),
            include_momentum=True,
            include_grid=False,
            include_audit=False,
            momentum_type="slope",
            momentum_prices_by_code=series,
        )
        self.assertIs(captured["momentum_prices_by_code"], series)


if __name__ == "__main__":
    unittest.main()
