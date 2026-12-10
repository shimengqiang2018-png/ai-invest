from copy import deepcopy
from datetime import date, timedelta
import unittest

from modules.etf_workspace.research import etf_volume_features as volume


class CausalVolumeFeatureTests(unittest.TestCase):
    def bar(self, day, clock="10:05", amount=100, close=1.09, opening=1.02):
        return {"at": f"{day}T{clock}:00+08:00", "open": opening,
                "high": 1.10, "low": 1.00, "close": close, "volume": amount}

    def history(self, count=6, clock="10:05"):
        start = date(2026, 10, 1)
        return [self.bar(str(start + timedelta(days=i)), clock, amount=100)
                for i in range(count)]

    def candidate(self, side="long"):
        return {"index": 0, "side": side, "stop": .99, "target": 1.2, "reason": "test"}

    def evidence(self, history, current):
        return volume.features_for_candidates(history, [current], [self.candidate()])[0]["volume_evidence"]

    def test_future_dates_and_later_same_day_bars_do_not_change_evidence(self):
        history = self.history()
        current = self.bar("2026-10-10", amount=150)
        original = self.evidence(history, current)
        future = [self.bar("2026-10-10", amount=100000),
                  self.bar("2026-10-10", clock="14:00", amount=200000),
                  self.bar("2026-10-11", amount=300000)]
        self.assertEqual(original, self.evidence(history + future, current))
        self.assertAlmostEqual(original["relative_volume"], 1.5)
        self.assertTrue(original["features_ready"])

    def test_only_same_clock_volume_is_compared(self):
        history = self.history()
        history += self.history(clock="09:35")
        for bar in history[6:]:
            bar["volume"] = 100000
        evidence = self.evidence(history, self.bar("2026-10-10", amount=120))
        self.assertEqual(evidence["reference_median_volume"], 100)
        self.assertEqual(evidence["reference_samples"], 6)
        self.assertAlmostEqual(evidence["relative_volume"], 1.2)

    def test_lunch_and_late_open_missing_clock_are_not_filled(self):
        history = self.history(count=4, clock="13:05")
        history += [self.bar("2026-10-05", "11:30", 500),
                    self.bar("2026-10-06", "13:10", 500)]
        evidence = self.evidence(history, self.bar("2026-10-10", "13:05", 150))
        self.assertEqual(evidence["reference_samples"], 4)
        self.assertFalse(evidence["features_ready"])
        history = self.history(count=4)
        history += [self.bar("2026-10-05", "10:35", 500),
                    self.bar("2026-10-06", "10:35", 500)]
        evidence = self.evidence(history, self.bar("2026-10-10", amount=150))
        self.assertEqual(evidence["reference_samples"], 4)

    def test_only_last_twenty_observed_days_are_used(self):
        history = self.history(count=25)
        for bar in history[:5]:
            bar["volume"] = 10000
        evidence = self.evidence(history, self.bar("2026-11-01", amount=150))
        self.assertEqual(evidence["reference_samples"], 20)
        self.assertEqual(evidence["reference_median_volume"], 100)
        self.assertEqual(evidence["lookback_dates"][0], "2026-10-06")

    def test_missing_clock_does_not_reach_back_before_twenty_day_window(self):
        history = self.history(count=25)
        for bar in history[5:]:
            bar["at"] = bar["at"].replace("10:05", "10:35")
        evidence = self.evidence(history, self.bar("2026-11-01", amount=150))
        self.assertEqual(evidence["reference_samples"], 0)
        self.assertFalse(evidence["features_ready"])

    def test_invalid_historical_and_current_volumes_are_excluded(self):
        history = self.history(count=5)
        for i, amount in enumerate((0, -1, float("nan"), float("inf"))):
            history.append(self.bar(f"2026-10-{i+6:02d}", amount=amount))
        evidence = self.evidence(history, self.bar("2026-10-10", amount=150))
        self.assertEqual(evidence["reference_samples"], 5)
        self.assertTrue(evidence["features_ready"])
        for amount in (0, -1, float("nan"), float("inf")):
            self.assertFalse(self.evidence(history, self.bar("2026-10-10", amount=amount))["features_ready"])

    def test_same_source_scale_change_preserves_relative_volume(self):
        history = self.history()
        current = self.bar("2026-10-10", amount=150)
        first = self.evidence(history, current)
        for bar in history:
            bar["volume"] *= 100
        current["volume"] *= 100
        second = self.evidence(history, current)
        self.assertEqual(first["relative_volume"], second["relative_volume"])
        self.assertEqual(second["reference_median_volume"], 10000)

    def test_filters_share_warmup_and_apply_directional_close(self):
        history = self.history()
        current = self.bar("2026-10-10", amount=150)
        enriched = volume.features_for_candidates(history, [current], [self.candidate("long"), self.candidate("short")])
        self.assertEqual(len(volume.filter_candidates(enriched, "baseline_ready")), 2)
        self.assertEqual(len(volume.filter_candidates(enriched, "relative_volume")), 2)
        self.assertEqual([item["side"] for item in volume.filter_candidates(enriched, "volume_price")], ["long"])
        current["close"] = 1.01
        enriched = volume.features_for_candidates(history, [current], [self.candidate("long"), self.candidate("short")])
        self.assertEqual([item["side"] for item in volume.filter_candidates(enriched, "volume_price")], ["short"])
        for variant in volume.VARIANTS:
            unready = volume.features_for_candidates(self.history(4), [current], [self.candidate()])
            self.assertEqual(volume.filter_candidates(unready, variant), [])

    def test_price_features_flat_bar_and_invalid_ohlc(self):
        history = self.history()
        current = self.bar("2026-10-10", amount=150)
        current.update(open=1.0, high=1.0, low=1.0, close=1.0)
        evidence = self.evidence(history, current)
        self.assertEqual(evidence["close_location"], .5)
        self.assertEqual(evidence["body_fraction"], 0)
        self.assertTrue(evidence["features_ready"])
        current["high"] = .9
        self.assertFalse(self.evidence(history, current)["features_ready"])

    def test_enrichment_and_filters_do_not_mutate_candidates(self):
        candidates = [self.candidate()]
        original = deepcopy(candidates)
        enriched = volume.features_for_candidates(self.history(), [self.bar("2026-10-10", amount=150)], candidates)
        accepted = volume.filter_candidates(enriched, "volume_price")
        accepted[0]["volume_evidence"]["relative_volume"] = -1
        self.assertEqual(candidates, original)
        self.assertAlmostEqual(enriched[0]["volume_evidence"]["relative_volume"], 1.5)

    def test_duplicate_same_clock_does_not_increase_sample_count(self):
        history = self.history(count=5)
        history.append(deepcopy(history[0]))
        evidence = self.evidence(history, self.bar("2026-10-10", amount=150))
        self.assertEqual(evidence["reference_samples"], 5)
        history.append(self.bar("2026-10-01", amount=200))
        evidence = self.evidence(history, self.bar("2026-10-10", amount=150))
        self.assertEqual(evidence["reference_samples"], 4)
        self.assertEqual(evidence["ambiguous_reference_dates"], ["2026-10-01"])

    def test_unknown_variant_rejected(self):
        with self.assertRaises(ValueError):
            volume.filter_candidates([], "unsupported")

    def test_inclusive_thresholds_resist_binary_price_rounding(self):
        for side, close in (("long", .97), ("short", .93)):
            current = self.bar("2026-10-10", amount=120)
            current.update(open=.95, low=.9, high=1., close=close)
            enriched = volume.features_for_candidates(self.history(), [current], [self.candidate(side)])
            self.assertEqual(len(volume.filter_candidates(enriched, "volume_price")), 1)


if __name__ == "__main__":
    unittest.main()
