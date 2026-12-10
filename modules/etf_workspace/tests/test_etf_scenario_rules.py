import copy
from datetime import datetime, timedelta
import unittest

from modules.etf_workspace.research import etf_scenario_rules as rules


def bars_from_values(values, start="2026-11-13T09:35:00+08:00"):
    first = datetime.fromisoformat(start)
    return [
        {"at": (first + timedelta(minutes=5 * index)).isoformat(),
         "open": close, "high": high, "low": low, "close": close, "volume": volume}
        for index, (high, low, close, volume) in enumerate(values)
    ]


def mirror(bars):
    result = copy.deepcopy(bars)
    for item in result:
        item["high"], item["low"] = 20 - item["low"], 20 - item["high"]
        item["open"] = 20 - item["open"]
        item["close"] = 20 - item["close"]
    return result


class ScenarioRulesTests(unittest.TestCase):
    def reversal(self):
        values = [(10.08, 10.04, 10.06, 100)] * 6
        values += [(10.05, 10.02, 10.045, 100), (10.056, 10.046, 10.052, 100)]
        return bars_from_values(values)

    def trend(self):
        values = [(10.01, 9.99, 10, 100)] * 6
        values += [(10.08, 10, 10.06, 200), (10.045, 10.009, 10.035, 100),
                   (10.08, 10.03, 10.07, 150)]
        return bars_from_values(values)

    def fixture(self, scenario):
        return self.trend() if scenario == "trend_pullback" else self.reversal()

    def test_all_scenarios_can_trigger_both_sides(self):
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

    def test_future_bars_do_not_change_any_prefix_candidates(self):
        for scenario in rules.SCENARIOS:
            bars = self.fixture(scenario)
            before = copy.deepcopy(bars)
            end = datetime.fromisoformat(bars[-1]["at"])
            future = bars_from_values([(11, 8, 8.5, 1000000), (19, 8, 18, 9000000)],
                                      (end + timedelta(minutes=5)).isoformat())
            full = rules.signals(bars + future, scenario)
            for length in range(1, len(bars) + 1):
                prefix = rules.signals(bars[:length], scenario)
                expected = [item for item in full if item["index"] < length]
                self.assertEqual(prefix, expected, scenario)
            self.assertEqual(bars, before)

    def test_shapes_cannot_bridge_lunch(self):
        for scenario in rules.SCENARIOS:
            bars = self.fixture(scenario)
            # Keep the same OHLC shape while putting its latest test in afternoon.
            count = len(bars)
            afternoon = datetime.fromisoformat("2026-11-13T13:05:00+08:00")
            for index, item in enumerate(bars):
                when = (afternoon + timedelta(minutes=5 * (index - count + 2))
                        if index >= count - 2 else
                        datetime.fromisoformat("2026-11-13T11:30:00+08:00") -
                        timedelta(minutes=5 * (count - 3 - index)))
                item["at"] = when.isoformat()
            self.assertEqual(rules.signals(bars, scenario), [], scenario)

    def test_regular_missing_bar_prevents_confirmation(self):
        for scenario in rules.SCENARIOS:
            bars = self.fixture(scenario)
            for item in bars[-2:]:
                when = datetime.fromisoformat(item["at"])
                item["at"] = (when + timedelta(minutes=5)).isoformat()
            self.assertEqual(rules.signals(bars, scenario), [], scenario)

    def test_end_of_entry_window_prevents_new_signal(self):
        for scenario in rules.SCENARIOS:
            bars = self.fixture(scenario)
            last = datetime.fromisoformat("2026-11-13T14:20:00+08:00")
            for index, item in enumerate(bars):
                item["at"] = (last - timedelta(minutes=5 * (len(bars) - 1 - index))).isoformat()
            self.assertEqual(rules.signals(bars, scenario), [], scenario)

    def test_vwap_reversion_rejects_directional_vwap(self):
        bars = self.reversal()
        bars[-1]["volume"] = 1000000
        self.assertEqual(rules.signals(bars, "vwap_reversion"), [])

    def test_trend_rejects_expanding_volume_test(self):
        bars = self.trend()
        bars[-2]["volume"] = bars[-3]["volume"] * 2
        self.assertEqual(rules.signals(bars, "trend_pullback"), [])

    def test_invalid_scenario_and_multiple_dates_are_rejected(self):
        with self.assertRaises(ValueError):
            rules.signals(self.trend(), "future_best_trade")
        bars = self.trend()
        bars[-1]["at"] = "2026-11-16T10:15:00+08:00"
        with self.assertRaises(ValueError):
            rules.signals(bars, "trend_pullback")
        self.assertEqual(rules.signals([], "trend_pullback"), [])

    def test_no_duplicate_side_at_one_confirmation(self):
        for scenario in rules.SCENARIOS:
            found = rules.signals(self.fixture(scenario), scenario)
            identities = {(item["index"], item["side"]) for item in found}
            self.assertEqual(len(found), len(identities))


if __name__ == "__main__":
    unittest.main()
