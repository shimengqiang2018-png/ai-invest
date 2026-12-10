import copy
from datetime import datetime, timedelta
import unittest

from modules.etf_workspace.research import etf_profit_candidates as rules


def bars_from_values(values, start="2026-11-13T09:35:00+08:00"):
    first = datetime.fromisoformat(start)
    return [
        {"at": (first + timedelta(minutes=5 * index)).isoformat(),
         "open": close, "high": high, "low": low, "close": close, "volume": volume}
        for index, (high, low, close, volume) in enumerate(values)
    ]


def mirror(bars):
    result = copy.deepcopy(bars)
    for bar in result:
        bar["high"], bar["low"] = 20 - bar["low"], 20 - bar["high"]
        bar["open"] = 20 - bar["open"]
        bar["close"] = 20 - bar["close"]
    return result


class ProfitCandidateTests(unittest.TestCase):
    def fixture(self, scenario):
        if scenario == "opening_range_breakout":
            return bars_from_values([(10.01, 9.99, 10, 100)] * 6 +
                                    [(10.04, 10, 10.03, 200)])
        if scenario == "vwap_reclaim":
            return bars_from_values([(10.2, 10, 10.1, 1000)] +
                                    [(10.01, 9.99, 10, 100)] * 3 +
                                    [(10.2, 10, 10.15, 1000)])
        if scenario == "momentum_15m":
            return bars_from_values([(10.01, 9.99, 10, 100)] * 4 +
                                    [(10.03, 10, 10.02, 100),
                                     (10.05, 10.02, 10.04, 100),
                                     (10.07, 10.04, 10.06, 100)])
        return bars_from_values([(10.08, 10.04, 10.06, 100)] * 6 +
                                [(10.05, 10.02, 10.045, 100),
                                 (10.056, 10.046, 10.052, 100)])

    def test_every_candidate_can_trigger_both_directions(self):
        for scenario in rules.SCENARIOS:
            for side in ("long", "short"):
                bars = self.fixture(scenario)
                if side == "short":
                    bars = mirror(bars)
                with self.subTest(scenario=scenario, side=side):
                    found = rules.signals(bars, scenario)
                    self.assertTrue(any(item["side"] == side for item in found))
                    for item in found:
                        price = bars[item["index"]]["close"]
                        if item["side"] == "long":
                            self.assertLess(item["stop"], price)
                            self.assertGreater(item["target"], price)
                        else:
                            self.assertGreater(item["stop"], price)
                            self.assertLess(item["target"], price)

    def test_all_prefixes_match_when_extreme_future_data_is_added(self):
        for scenario in rules.SCENARIOS:
            bars = self.fixture(scenario)
            original = copy.deepcopy(bars)
            end = datetime.fromisoformat(bars[-1]["at"])
            future = bars_from_values([(19, 8, 18, 9000000), (19, 8, 8.5, 1000000)],
                                      (end + timedelta(minutes=5)).isoformat())
            full = rules.signals(bars + future, scenario)
            for length in range(1, len(bars) + 1):
                self.assertEqual(rules.signals(bars[:length], scenario),
                                 [item for item in full if item["index"] < length], scenario)
            self.assertEqual(bars, original)

    def test_late_opening_has_no_opening_range_signal(self):
        bars = self.fixture("opening_range_breakout")
        start = datetime.fromisoformat("2026-11-13T10:35:00+08:00")
        for index, bar in enumerate(bars):
            bar["at"] = (start + timedelta(minutes=5 * index)).isoformat()
        self.assertEqual(rules.signals(bars, "opening_range_breakout"), [])

    def test_other_candidates_use_observed_late_session(self):
        for scenario in ("vwap_reclaim", "momentum_15m", "range_fade"):
            bars = self.fixture(scenario)
            start = datetime.fromisoformat("2026-11-13T10:35:00+08:00")
            for index, bar in enumerate(bars):
                bar["at"] = (start + timedelta(minutes=5 * index)).isoformat()
            self.assertTrue(rules.signals(bars, scenario), scenario)

    def test_lunch_cannot_form_local_structure(self):
        for scenario in rules.SCENARIOS:
            bars = self.fixture(scenario)
            # Preserve all six opening observations. The next breakout must
            # not use an afternoon open as a continuous morning follow-through.
            if scenario == "opening_range_breakout":
                morning = copy.deepcopy(bars[-2])
                morning["at"] = "2026-11-13T11:30:00+08:00"
                bars[-1]["at"] = "2026-11-13T13:05:00+08:00"
                bars.insert(-1, morning)
            else:
                bars[-2]["at"] = "2026-11-13T11:30:00+08:00"
                bars[-1]["at"] = "2026-11-13T13:05:00+08:00"
            self.assertEqual(rules.signals(bars, scenario), [], scenario)

    def test_regular_data_gap_prevents_local_confirmation(self):
        for scenario in rules.SCENARIOS:
            bars = self.fixture(scenario)
            bars[-1]["at"] = (datetime.fromisoformat(bars[-1]["at"]) +
                               timedelta(minutes=5)).isoformat()
            self.assertEqual(rules.signals(bars, scenario), [], scenario)

    def test_momentum_run_emits_only_its_first_confirmation(self):
        bars = self.fixture("momentum_15m")
        end = datetime.fromisoformat(bars[-1]["at"])
        future = bars_from_values([(10.09, 10.06, 10.08, 100),
                                   (10.11, 10.08, 10.10, 100)],
                                  (end + timedelta(minutes=5)).isoformat())
        found = rules.signals(bars + future, "momentum_15m")
        self.assertEqual(len(found), 1)

    def test_opening_breakout_only_first_each_direction(self):
        bars = self.fixture("opening_range_breakout")
        end = datetime.fromisoformat(bars[-1]["at"])
        future = bars_from_values([(10.01, 9.99, 10, 100),
                                   (10.04, 10, 10.03, 100),
                                   (10, 9.95, 9.96, 100),
                                   (10.01, 9.98, 10, 100),
                                   (10, 9.95, 9.96, 100)],
                                  (end + timedelta(minutes=5)).isoformat())
        found = rules.signals(bars + future, "opening_range_breakout")
        self.assertEqual([item["side"] for item in found], ["long", "short"])

    def test_range_target_is_existing_midpoint(self):
        found = rules.signals(self.fixture("range_fade"), "range_fade")
        self.assertEqual(found[-1]["target"], 10.06)

    def test_fourteen_twenty_disallows_confirmation(self):
        for scenario in ("vwap_reclaim", "momentum_15m", "range_fade"):
            bars = self.fixture(scenario)
            last = datetime.fromisoformat("2026-11-13T14:20:00+08:00")
            for index, bar in enumerate(bars):
                bar["at"] = (last - timedelta(minutes=5 * (len(bars) - 1 - index))).isoformat()
            self.assertEqual(rules.signals(bars, scenario), [], scenario)

    def test_unknown_scenario_and_multiple_days_fail(self):
        with self.assertRaises(ValueError):
            rules.signals(self.fixture("momentum_15m"), "future_peak")
        bars = self.fixture("momentum_15m")
        bars[-1]["at"] = "2026-11-16T10:05:00+08:00"
        with self.assertRaises(ValueError):
            rules.signals(bars, "momentum_15m")
        self.assertEqual(rules.signals([], "momentum_15m"), [])


if __name__ == "__main__":
    unittest.main()
