"""Tests for modules/etf_momentum/dashboard/intraday_data.py — minute data parsers."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch


from modules.etf_momentum.dashboard.intraday_data import (  # noqa: E402
    _hhmm,
    _market_symbol,
    fetch_backfill_minute,
    fetch_eastmoney_trends,
    fetch_sina_minute,
    fetch_today_minute,
    fetch_tencent_minute,
)


class SymbolAndTimeTests(unittest.TestCase):
    def test_market_symbol(self):
        self.assertEqual(_market_symbol("518880"), "sh518880")
        self.assertEqual(_market_symbol("159915"), "sz159915")
        self.assertEqual(_market_symbol("510300.SH"), "sh510300")

    def test_hhmm(self):
        self.assertEqual(_hhmm("9:30"), "09:30:00")
        self.assertEqual(_hhmm("14:30"), "14:30:00")
        self.assertEqual(_hhmm("11:5"), "11:05:00")


class EastmoneyTrendsTests(unittest.TestCase):
    def test_parses_today_minute(self):
        canned = {
            "data": {
                "trends": [
                    "2026-08-25 09:30,9.607,9.607,9.607,9.607,69838,67093367.000,9.6070",
                    "2026-08-25 09:31,9.612,9.612,9.613,9.611,163950,157526322.000,9.6110",
                ]
            }
        }
        with patch("modules.etf_momentum.dashboard.intraday_data._get_json", return_value=canned):
            rows = fetch_eastmoney_trends("518880")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["trade_date"], "2026-08-25")
        self.assertEqual(rows[0]["trade_time"], "09:30:00")
        self.assertEqual(rows[0]["price"], 9.607)
        self.assertEqual(rows[1]["trade_time"], "09:31:00")
        self.assertEqual(rows[1]["amount"], 157526322.0)
        self.assertEqual(rows[0]["source"], "eastmoney")


class SinaMinuteTests(unittest.TestCase):
    def test_parses_5min_bars(self):
        canned = [
            {
                "day": "2026-08-25 11:10:00",
                "open": "9.503", "high": "9.528", "low": "9.500",
                "close": "9.523", "volume": "24075500", "amount": "229119955.0905",
            },
            {
                "day": "2026-08-25 14:30:00",
                "open": "9.520", "high": "9.540", "low": "9.510",
                "close": "9.533", "volume": "18000000", "amount": "170000000.0",
            },
        ]
        with patch("modules.etf_momentum.dashboard.intraday_data._get_json", return_value=canned):
            rows = fetch_sina_minute("518880", scale=5)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["trade_time"], "14:30:00")
        self.assertEqual(rows[1]["price"], 9.533)
        self.assertEqual(rows[1]["source"], "sina")


class TencentMinuteTests(unittest.TestCase):
    def test_parses_today_minute(self):
        canned = {
            "data": {
                "sh518880": {
                    "date": "2026-08-25",
                    "data": {
                        "data": [
                            "0930 9.607 69838",
                            "0931 9.612 163950",
                        ]
                    },
                }
            }
        }
        with patch("modules.etf_momentum.dashboard.intraday_data._get_json", return_value=canned):
            rows = fetch_tencent_minute("518880")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["trade_time"], "09:30:00")
        self.assertEqual(rows[0]["price"], 9.607)
        self.assertEqual(rows[0]["source"], "tencent")

    def test_real_response_structure_nested_date_yyyymmdd(self):
        # 真实返回：日期在 data.data.date，格式 20260825（无横线）
        canned = {
            "data": {
                "sh518880": {
                    "data": {
                        "date": "20260825",
                        "data": ["0930 9.607 69838"],
                    }
                }
            }
        }
        with patch("modules.etf_momentum.dashboard.intraday_data._get_json", return_value=canned):
            rows = fetch_tencent_minute("518880")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trade_date"], "2026-08-25")
        self.assertEqual(rows[0]["trade_time"], "09:30:00")

    def test_invalid_date_rows_are_dropped(self):
        canned = {
            "data": {
                "sh518880": {
                    "data": {
                        "date": "",
                        "data": ["0930 9.607 69838"],
                    }
                }
            }
        }
        with patch("modules.etf_momentum.dashboard.intraday_data._get_json", return_value=canned):
            rows = fetch_tencent_minute("518880")
        # date 为空且无法解析 → 兜底今天；若兜底失败则行被丢弃
        self.assertLessEqual(len(rows), 1)
        for row in rows:
            self.assertRegex(row["trade_date"], r"^\d{4}-\d{2}-\d{2}$")


class FallbackChainTests(unittest.TestCase):
    def test_today_falls_back_to_tencent_when_eastmoney_fails(self):
        tencent_rows = [{"trade_date": "2026-08-25", "trade_time": "14:30:00",
                         "price": 9.53, "volume": 1, "amount": None, "source": "tencent"}]
        with patch("modules.etf_momentum.dashboard.intraday_data.fetch_eastmoney_trends", side_effect=RuntimeError("eastmoney down")), \
             patch("modules.etf_momentum.dashboard.intraday_data.fetch_tencent_minute", return_value=tencent_rows):
            rows, source = fetch_today_minute("518880")
        self.assertEqual(source, "tencent")
        self.assertEqual(len(rows), 1)

    def test_today_falls_back_to_sina1min_when_all_others_fail(self):
        sina_rows = [{"trade_date": "2026-08-25", "trade_time": "14:30:00",
                      "price": 9.53, "volume": 1, "amount": 1, "source": "sina"}]
        with patch("modules.etf_momentum.dashboard.intraday_data.fetch_eastmoney_trends", side_effect=RuntimeError("em")), \
             patch("modules.etf_momentum.dashboard.intraday_data.fetch_tencent_minute", side_effect=RuntimeError("tx")), \
             patch("modules.etf_momentum.dashboard.intraday_data.fetch_sina_minute", return_value=sina_rows):
            rows, source = fetch_today_minute("518880")
        self.assertEqual(source, "sina(1min)")
        self.assertEqual(len(rows), 1)

    def test_today_all_sources_fail_returns_empty_with_error(self):
        with patch("modules.etf_momentum.dashboard.intraday_data.fetch_eastmoney_trends", side_effect=RuntimeError("em")), \
             patch("modules.etf_momentum.dashboard.intraday_data.fetch_tencent_minute", side_effect=RuntimeError("tx")), \
             patch("modules.etf_momentum.dashboard.intraday_data.fetch_sina_minute", side_effect=RuntimeError("sina")):
            rows, source = fetch_today_minute("518880")
        self.assertEqual(rows, [])
        self.assertIn("sina(1min)", source)

    def test_backfill_falls_back_to_15min_when_5min_fails(self):
        rows_15 = [{"trade_date": "2026-08-24", "trade_time": "14:30:00",
                    "price": 9.53, "volume": 1, "amount": 1, "source": "sina"}]

        def fake_sina(code, scale=5, datalen=500, retries=3):
            if scale == 5:
                raise RuntimeError("sina 5min down")
            return rows_15

        with patch("modules.etf_momentum.dashboard.intraday_data.fetch_sina_minute", side_effect=fake_sina):
            rows, source = fetch_backfill_minute("518880", backfill_days=30)
        self.assertIn("sina(15min)", source)
        self.assertEqual(len(rows), 1)

    def test_backfill_merges_5min_and_15min_preferring_5min(self):
        rows_5 = [{"trade_date": "2026-08-20", "trade_time": "14:30:00",
                   "price": 9.50, "volume": 1, "amount": 1, "source": "sina"}]
        rows_15 = [
            {"trade_date": "2026-08-20", "trade_time": "14:30:00",
             "price": 9.51, "volume": 1, "amount": 1, "source": "sina"},
            {"trade_date": "2026-07-20", "trade_time": "14:30:00",
             "price": 9.10, "volume": 1, "amount": 1, "source": "sina"},
        ]

        def fake_sina(code, scale=5, datalen=500, retries=3):
            return rows_5 if scale == 5 else rows_15

        with patch("modules.etf_momentum.dashboard.intraday_data.fetch_sina_minute", side_effect=fake_sina):
            rows, source = fetch_backfill_minute("518880", backfill_days=30)
        self.assertIn("sina(5min)", source)
        self.assertIn("sina(15min)", source)
        by_date = {r["trade_date"]: r for r in rows}
        # 同一 14:30 点以 5 分钟为准（9.50），老日期来自 15 分钟（9.10）
        self.assertEqual(by_date["2026-08-20"]["price"], 9.50)
        self.assertEqual(by_date["2026-07-20"]["price"], 9.10)

    def test_backfill_skips_today(self):
        rows = [{"trade_date": "2026-08-25", "trade_time": "14:30:00",
                 "price": 9.53, "volume": 1, "amount": 1, "source": "sina"}]
        with patch("modules.etf_momentum.dashboard.intraday_data.fetch_sina_minute", return_value=rows):
            got, _ = fetch_backfill_minute(
                "518880", backfill_days=30, today="2026-08-25"
            )
        self.assertEqual(got, [])


if __name__ == "__main__":
    unittest.main()
