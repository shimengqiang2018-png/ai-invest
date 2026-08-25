"""ths_fetch 直连模块测试（mock subprocess，不实际调用 osascript）。"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "momentum-dashboard"))

from ths_fetch import (  # noqa: E402
    ThsError,
    _parse_table_output,
    _probe_login,
    fetch_snapshot,
    parse_probe_output,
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


if __name__ == "__main__":
    unittest.main()
