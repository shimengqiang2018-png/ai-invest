"""ths_fetch 直连模块测试（mock subprocess，不实际调用 osascript）。"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "momentum-dashboard"))

from ths_fetch import ThsError, _probe_login, parse_probe_output, probe_client, run_osascript  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
