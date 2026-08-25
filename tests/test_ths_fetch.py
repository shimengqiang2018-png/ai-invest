"""ths_fetch 直连模块测试（mock subprocess，不实际调用 osascript）。"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "momentum-dashboard"))

from ths_fetch import (  # noqa: E402
    HOLDING_ALIASES,
    ThsError,
    _build_col_map,
    _parse_num,
    _parse_table_output,
    _probe_login,
    fetch_snapshot,
    parse_probe_output,
    parse_snapshot,
    probe_client,
    run_osascript,
)


class RunOsascriptTest(unittest.TestCase):
    def test_ok_returns_trimmed_output(self):
        fake = mock.Mock()
        fake.returncode = 0
        fake.stdout = "  app_running=true  \n"
        fake.stderr = ""
        with mock.patch("ths_fetch.subprocess.run", return_value=fake) as m:
            out = run_osascript("tell application 'x'")
        m.assert_called_once()
        args = m.call_args.args
        self.assertIn("osascript", args[0][0])
        self.assertEqual(out, "app_running=true")

    def test_permission_error_raises_code(self):
        fake = mock.Mock()
        fake.returncode = 1
        fake.stdout = ""
        fake.stderr = "osascript is not allowed assistive access"
        with mock.patch("ths_fetch.subprocess.run", return_value=fake):
            with self.assertRaises(ThsError) as ctx:
                run_osascript("x")
        self.assertEqual(ctx.exception.code, "osascript_permission")

    def test_timeout_raises_code(self):
        with mock.patch("ths_fetch.subprocess.run", side_effect=subprocess.TimeoutExpired("osascript", 90)):
            with self.assertRaises(ThsError) as ctx:
                run_osascript("x")
        self.assertEqual(ctx.exception.code, "osascript_timeout")


class ParseProbeOutputTest(unittest.TestCase):
    def test_parses_pipe_fields(self):
        out = parse_probe_output(
            "app_running=true|window=同花顺|buttons=交易,行情,自选,A股,模拟,游客登录|login=guest"
        )
        self.assertTrue(out["app_running"])
        self.assertEqual(out["window"], "同花顺")
        self.assertIn("游客登录", out["buttons"])
        self.assertEqual(out["login"], "guest")

    def test_missing_buttons_defaults_empty(self):
        out = parse_probe_output("app_running=false")
        self.assertFalse(out["app_running"])
        self.assertEqual(out["buttons"], [])

    def test_unknown_fields_ignored(self):
        out = parse_probe_output("app_running=true|foo=1|bar=2")
        self.assertNotIn("foo", out)


class ProbeLoginTest(unittest.TestCase):
    def test_guest_detected(self):
        self.assertEqual(_probe_login(["游客登录", "登录"], "同花顺"), "guest")

    def test_logged_in_detected(self):
        self.assertEqual(_probe_login(["A股", "退出"], "同花顺"), "logged_in")

    def test_unknown_when_no_signal(self):
        self.assertEqual(_probe_login(["行情", "自选"], "同花顺"), "unknown")


class ProbeClientTest(unittest.TestCase):
    def test_returns_parsed_probe_with_mode(self):
        raw = ("app_running=true|window=同花顺|"
               "buttons=交易,行情,自选,A股,模拟,游客登录|login=guest")
        with mock.patch("ths_fetch.run_osascript", return_value=raw) as m:
            info = probe_client()
        self.assertEqual(info["login"], "guest")
        self.assertEqual(info["mode"], "sim")  # 按钮含「模拟」
        self.assertTrue(m.called)

    def test_mode_real_when_no_sim_button(self):
        raw = "app_running=true|buttons=交易,A股,退出|login=logged_in"
        with mock.patch("ths_fetch.run_osascript", return_value=raw):
            info = probe_client()
        self.assertEqual(info["mode"], "real")
        self.assertEqual(info["login"], "logged_in")


class ParseTableOutputTest(unittest.TestCase):
    def test_headers_and_rows(self):
        headers, rows = _parse_table_output(
            "代码,名称,持仓|ROWS|510300,300ETF,1000|159915,创业板,200"
        )
        self.assertEqual(headers, ["代码", "名称", "持仓"])
        self.assertEqual(rows, [["510300", "300ETF", "1000"], ["159915", "创业板", "200"]])

    def test_no_rows(self):
        headers, rows = _parse_table_output("代码,名称|ROWS|")
        self.assertEqual(headers, ["代码", "名称"])
        self.assertEqual(rows, [])


class FetchSnapshotTest(unittest.TestCase):
    def test_reads_four_pages(self):
        probe = {"app_running": True, "login": "logged_in", "mode": "real",
                 "buttons": ["交易", "A股", "股票", "持仓", "委托", "成交"]}
        fake_outputs = [
            "|ROWS|总资产,123456.78|可用资金,5000.00",       # account (scroll area 1)
            "代码,名称,持仓|ROWS|510300,300ETF,1000",      # holdings
            "时间,代码,操作,状态|ROWS|09:30,510300,买入,已成",  # orders
            "时间,代码,成交价|ROWS|09:31,510300,4.10",       # deals
        ]
        with mock.patch("ths_fetch.run_osascript", side_effect=fake_outputs) as m:
            raw = fetch_snapshot(probe)
        self.assertEqual(len(m.call_args_list), 4)
        self.assertEqual(raw["holding_rows"], [["510300", "300ETF", "1000"]])
        self.assertEqual(raw["order_rows"], [["09:30", "510300", "买入", "已成"]])
        self.assertEqual(raw["account_rows"], [["总资产", "123456.78"], ["可用资金", "5000.00"]])

    def test_guest_raises(self):
        probe = {"app_running": True, "login": "guest", "mode": "real", "buttons": []}
        with self.assertRaises(ThsError) as ctx:
            fetch_snapshot(probe)
        self.assertEqual(ctx.exception.code, "not_logged_in")


class ColMapTest(unittest.TestCase):
    def test_maps_known_and_skips_unknown(self):
        fields = _build_col_map(["代码", "名称", "持仓", "现价", "市盈率"], HOLDING_ALIASES)
        self.assertEqual(fields, ["code", "name", "shares", "price", ""])

    def test_no_headers(self):
        self.assertEqual(_build_col_map([], HOLDING_ALIASES), [])


class ParseNumTest(unittest.TestCase):
    def test_parse_variants(self):
        self.assertEqual(_parse_num("4,100.000"), 4100.0)
        self.assertEqual(_parse_num("-1,234.50"), -1234.5)
        self.assertEqual(_parse_num("--"), None)
        self.assertEqual(_parse_num(""), None)
        self.assertAlmostEqual(_parse_num("+5.88%"), 5.88)


class ParseSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.raw = {
            "mode": "real",
            "account_rows": [
                ["总资产", "123,456.78"], ["证券市值", "100,000.00"],
                ["可用资金", "23,456.78"], ["持仓盈亏", "1,234.50"],
                ["当日盈亏", "56.70"],
            ],
            "holding_headers": ["代码", "名称", "持仓", "可用", "现价", "成本", "市值", "盈亏", "盈亏率"],
            "holding_rows": [["510300", "300ETF", "1000", "500", "4.100", "3.900", "4100.000", "200.000", "5.13"]],
            "order_headers": ["时间", "代码", "名称", "操作", "委托价", "委托数量", "状态", "合同编号", "可撤"],
            "order_rows": [["09:30:00", "510300", "300ETF", "买入", "4.100", "1000", "已成", "A001", "0"]],
            "deal_headers": ["时间", "代码", "名称", "操作", "成交价", "成交数量", "成交金额", "费用", "合同编号"],
            "deal_rows": [["09:31:00", "510300", "300ETF", "买入", "4.100", "1000", "4100.000", "5.00", "D001"]],
        }

    def test_parses_holdings_and_account(self):
        verified = parse_snapshot(self.raw, today="2026-08-25")
        self.assertEqual(verified["status"], "ok")
        h = verified["holdings"][0]
        self.assertEqual(h["code"], "510300")
        self.assertEqual(h["shares"], 1000)
        self.assertAlmostEqual(h["price"], 4.1)
        self.assertEqual(h["source"], "同花顺")
        self.assertTrue(h["verified"])
        self.assertEqual(verified["account_summary"]["total_assets"], 123456.78)

    def test_parses_orders_and_trades(self):
        verified = parse_snapshot(self.raw, today="2026-08-25")
        self.assertEqual(verified["orders"][0]["kind"], "entrust")
        self.assertEqual(verified["orders"][0]["contract_no"], "A001")
        self.assertEqual(verified["trades"][0]["kind"], "deal")
        self.assertEqual(verified["trades"][0]["action"], "buy")

    def test_empty_holdings_still_ok(self):
        raw = {**self.raw, "holding_headers": ["代码"], "holding_rows": []}
        verified = parse_snapshot(raw, today="2026-08-25")
        self.assertEqual(verified["holdings"], [])
        self.assertEqual(verified["status"], "ok")

    def test_bad_holding_code_flags_error(self):
        raw = {**self.raw, "holding_rows": [["ABCDEF", "300ETF", "1000", "500", "4.1", "3.9", "4100", "200", "5.13"]]}
        verified = parse_snapshot(raw, today="2026-08-25")
        self.assertEqual(verified["status"], "error")
        self.assertIn("代码格式", verified["holdings"][0]["errors"][0])


from ths_fetch import ThsError, run_pipeline


class RunPipelineTest(unittest.TestCase):
    def test_ok_path_returns_verified(self):
        probe = {"app_running": True, "login": "logged_in", "mode": "real",
                 "buttons": ["交易", "A股", "股票", "持仓", "委托", "成交"]}
        raw = {
            "mode": "real",
            "account_rows": [["总资产", "100000.00"], ["证券市值", "80000.00"]],
            "holding_headers": ["代码", "名称", "持仓", "现价", "市值"],
            "holding_rows": [["510300", "300ETF", "1000", "4.100", "4100.000"]],
            "order_headers": [], "order_rows": [],
            "deal_headers": [], "deal_rows": [],
        }
        verified = run_pipeline(
            probe=lambda: probe, fetch=lambda p: raw, parse=parse_snapshot,
            today="2026-08-25",
        )
        self.assertEqual(verified["status"], "ok")
        self.assertEqual(verified["holdings"][0]["code"], "510300")

    def test_verify_error_raises(self):
        probe = {"app_running": True, "login": "logged_in", "mode": "real", "buttons": []}
        raw = {
            "mode": "real",
            "account_rows": [],
            "holding_headers": ["代码", "名称", "持仓"],
            "holding_rows": [["ABC", "坏代码", "0"]],  # 代码非法 + 数量0 → error
            "order_headers": [], "order_rows": [],
            "deal_headers": [], "deal_rows": [],
        }
        with self.assertRaises(ThsError) as ctx:
            run_pipeline(probe=lambda: probe, fetch=lambda p: raw, parse=parse_snapshot,
                         today="2026-08-25")
        self.assertEqual(ctx.exception.code, "verify_failed")

    def test_guest_probe_raises_before_fetch(self):
        probe = {"app_running": True, "login": "guest", "mode": "real", "buttons": []}
        with self.assertRaises(ThsError) as ctx:
            run_pipeline(probe=lambda: probe)
        self.assertEqual(ctx.exception.code, "not_logged_in")


from services import position_service


class ThsSyncTest(unittest.TestCase):
    def test_auto_writes_and_saves_trades(self):
        verified = {
            "status": "ok", "account_summary": {"total_assets": 100000.0},
            "holdings": [{"code": "510300", "status": "ok"}],
            "orders": [{"kind": "entrust", "trade_date": "2026-08-25"}],
            "trades": [], "cross_validation": [], "counts": {}, "verified_at": "…",
        }
        snapshot = {"date": "2026-08-25", "holdings": []}
        with mock.patch("ths_fetch.run_pipeline", return_value=verified), \
             mock.patch("positions_parser.update_positions", return_value=snapshot) as up, \
             mock.patch("db.save_ths_trades", return_value=1) as st:
            result = position_service.ths_sync()
        up.assert_called_once()
        self.assertEqual(up.call_args.args[1], "同花顺直连")
        st.assert_called_once_with(verified["orders"], verified["trades"])
        self.assertTrue(result["ok"])

    def test_trades_write_failure_does_not_block(self):
        verified = {"status": "ok", "orders": [], "trades": []}
        with mock.patch("ths_fetch.run_pipeline", return_value=verified), \
             mock.patch("positions_parser.update_positions", return_value={"date": "…"}), \
             mock.patch("db.save_ths_trades", side_effect=RuntimeError("db down")):
            result = position_service.ths_sync()
        self.assertTrue(result["ok"])
        self.assertEqual(result["trades_written"], 0)
        self.assertIn("trades_error", result)


if __name__ == "__main__":
    unittest.main()
