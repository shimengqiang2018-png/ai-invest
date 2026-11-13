from __future__ import annotations

import unittest

from ths_bridge.parser import parse_assets, parse_positions


class TestParsePositions(unittest.TestCase):
    def test_header_driven_mapping(self):
        payload = {
            "ok": True,
            "stage": "positions_page",
            "logged_in": True,
            "scroll_area": 4,
            "headers": ["证券代码", "证券名称", "股票余额", "可用余额", "成本价", "当前价", "最新市值", "浮动盈亏", "盈亏比例"],
            "rows": [
                ["518880", "黄金ETF", "10000", "10000", "7.850", "9.530", "95300.00", "16800.00", "21.40%"],
                ["513100", "纳指ETF", "5000", "5000", "1.320", "1.388", "6940.00", "340.00", "5.15%"],
            ],
        }
        result = parse_positions(payload)
        self.assertEqual(result["position_count"], 2)
        first = result["positions"][0]
        self.assertEqual(first["code"], "518880")
        self.assertEqual(first["name"], "黄金ETF")
        self.assertEqual(first["_parsed"]["quantity"], 10000)
        self.assertEqual(first["_parsed"]["available"], 10000)
        self.assertEqual(first["_parsed"]["cost_price"], 7.85)
        self.assertEqual(first["_parsed"]["current_price"], 9.53)
        self.assertEqual(first["_parsed"]["market_value"], 95300.0)
        self.assertEqual(first["_parsed"]["float_pnl"], 16800.0)
        self.assertEqual(first["_parsed"]["pnl_ratio"], 21.4)

    def test_positional_fallback(self):
        payload = {
            "ok": True,
            "stage": "positions_page",
            "logged_in": True,
            "scroll_area": 5,
            "headers": [],
            "rows": [
                ["159915", "创业板100ETF", "8000", "8000", "0", "1.020", "1.031", "8248.00", "88.00", "1.08%"],
            ],
        }
        result = parse_positions(payload)
        self.assertEqual(result["position_count"], 1)
        pos = result["positions"][0]
        self.assertEqual(pos["code"], "159915")
        self.assertEqual(pos["_parsed"]["quantity"], 8000)
        self.assertEqual(pos["_parsed"]["current_price"], 1.031)

    def test_empty(self):
        result = parse_positions({"ok": False, "rows": [], "headers": []})
        self.assertEqual(result["position_count"], 0)


class TestParseAssets(unittest.TestCase):
    def test_same_text_label_value(self):
        payload = {
            "ok": True,
            "logged_in": True,
            "texts": ["总资产: 123,456.78", "可用资金 23,456.00", "参考市值: 100,000.00", "持仓盈亏 -1,234.56"],
            "table": {"headers": [], "rows": []},
        }
        result = parse_assets(payload)
        self.assertEqual(result["assets"]["total_assets"], 123456.78)
        self.assertEqual(result["assets"]["available_cash"], 23456.0)
        self.assertEqual(result["assets"]["market_value"], 100000.0)
        self.assertEqual(result["assets"]["float_pnl"], -1234.56)

    def test_adjacent_cells(self):
        payload = {
            "ok": True,
            "logged_in": True,
            "texts": ["可用资金", "8888.88", "总资产", "99999.99"],
            "table": {"headers": [], "rows": []},
        }
        result = parse_assets(payload)
        self.assertEqual(result["assets"]["available_cash"], 8888.88)
        self.assertEqual(result["assets"]["total_assets"], 99999.99)

    def test_table_fallback(self):
        payload = {
            "ok": True,
            "logged_in": True,
            "texts": [],
            "table": {"headers": [], "rows": [["可用资金", "5000.00"], ["总资产", "10000.00"]]},
        }
        result = parse_assets(payload)
        self.assertEqual(result["assets"]["available_cash"], 5000.0)
        self.assertEqual(result["assets"]["total_assets"], 10000.0)


if __name__ == "__main__":
    unittest.main()
