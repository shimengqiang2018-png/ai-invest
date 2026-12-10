from datetime import date, timedelta
import sqlite3
from unittest import TestCase
from modules.overnight import data, strategy


class StrategyTests(TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        data.init_db(self.conn)
        self.day = "2026-11-18"
        today = date.fromisoformat(self.day)
        past = [(today - timedelta(days=i)).isoformat() for i in range(20, 0, -1)]
        self.code = "600001"
        for index, day in enumerate([*past, self.day]):
            self.conn.execute("INSERT INTO sessions VALUES (?,1,1,1)", (day,))
            for number in range(1, 25):
                code = f"600{number:03d}"
                industry = "银行" if number <= 10 else "电子"
                past_close = 8 + index * 0.1
                limit = past_close if index == 5 else 11
                self.conn.execute("INSERT INTO universe VALUES (?,?,?,?,?,?,?,?,?)",
                                  (day, code, code, industry, 1, 10, limit, 9, 600e6))
                self.conn.execute("INSERT INTO daily VALUES (?,?,?,?,?)",
                                  (day, code, past_close, 50e6, 500e6))
                close = 10.2 if industry == "银行" else 10.1
                if day != self.day:
                    self._bar(day, code, "14:50", close, 10e6, close * 10e6)
                    self.conn.execute("INSERT INTO cutoff_totals VALUES (?,?,?,?)",
                                      (day, code, 10e6, close * 10e6))
                    continue
                if code == self.code:
                    for time in strategy.session_minutes("14:30"):
                        self._bar(day, code, time, 10.3, 30e6 / 210, 304e6 / 210)
                    for time in strategy.TAIL_TIMES:
                        self._bar(day, code, time, 10.4, 100000, 1040000)
                else:
                    for time in strategy.session_minutes("14:50"):
                        self._bar(day, code, time, close, 14e6 / 230, close * 14e6 / 230)
        self.conn.commit()

    def _bar(self, day, code, time, price, volume, amount):
        self.conn.execute("INSERT INTO minute VALUES (?,?,?,?,?,?,?,?,?)",
                          (day, code, time, price, price, price, price, volume, amount))

    def test_market_sector_and_tail(self):
        result = strategy.scan(self.conn, self.day)
        self.assertEqual(result["status"], "ok")
        [candidate] = result["candidates"]
        self.assertEqual(candidate["code"], self.code)
        self.assertEqual(candidate["above_vwap_minutes"], 20)
        self.assertEqual(candidate["limit_price"], 10.43)
        self._bar(self.day, self.code, "14:51", 10.4, 100000, 1040000)
        self.assertEqual(strategy.buy_trigger(self.conn, self.day, self.code, 10.43, "14:51"), 10.4)
        self._bar(self.day, self.code, "14:52", 10.36, 400000, 4144000)
        self.assertIsNone(strategy.buy_trigger(self.conn, self.day, self.code, 10.43, "14:52"))

    def test_missing_market_amount_and_no_future_bars(self):
        self._bar(self.day, self.code, "14:51", 11, 10000000, 110000000)
        self.assertEqual(len(strategy.scan(self.conn, self.day)["candidates"]), 1)
        self.conn.execute("UPDATE minute SET amount=NULL WHERE day=? AND code='600024'", (self.day,))
        self.assertEqual(strategy.scan(self.conn, self.day)["status"], "data_unavailable")

    def test_partial_total_cache_falls_back_per_stock(self):
        baseline = strategy.scan(self.conn, self.day)
        volume, amount = strategy._totals(self.conn, [self.day])[(self.day, self.code)]
        self.conn.execute("INSERT INTO cutoff_totals VALUES (?,?,?,?)",
                          (self.day, self.code, volume, amount))
        cached = strategy.scan(self.conn, self.day)
        self.assertEqual(cached, baseline)
        self.conn.execute("DELETE FROM minute WHERE day=? AND code='600024'", (self.day,))
        self.assertEqual(strategy.scan(self.conn, self.day)["status"], "data_unavailable")

    def test_missing_historical_limit_is_reported(self):
        self.conn.execute("DELETE FROM universe WHERE code=? AND day=(SELECT MIN(day) FROM sessions)",
                          (self.code,))
        result = strategy.scan(self.conn, self.day, "A")
        self.assertEqual(result["candidates"], [])
        self.assertIn(self.code, result["coverage"]["missing_candidate_history"])

    def test_locked_limit_up_does_not_trigger_notification(self):
        self._bar(self.day, self.code, "14:51", 11, 100000, 1100000)
        self.assertIsNone(strategy.buy_trigger(self.conn, self.day, self.code, 12, "14:51", "A"))

    def test_tail_only_partition_cannot_masquerade_as_day_vwap(self):
        self.conn.execute("DELETE FROM minute WHERE day=? AND time<'14:30'", (self.day,))
        self.assertEqual(strategy.scan(self.conn, self.day)["status"], "data_unavailable")
        self.assertIsNone(strategy._tail(self.conn, self.day, self.code, 10.4))
