"""Tests for the DBP strategy module (isolated temp SQLite, no broker calls)."""

import json
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime
from decimal import Decimal as D
from unittest.mock import patch

from modules.etf_workspace.dbp import risk, scheduler, server
from modules.etf_workspace.dbp.store import CN, Store
from modules.etf_workspace.dbp.strategy import factors, reference


class ParityTests(unittest.TestCase):
    def test_reference_metrics_match_frozen_dbp(self):
        s = reference.parity_summary()
        m = s["metrics"]
        self.assertEqual(s["strategy_version"], "dbp-paper-v2")
        self.assertAlmostEqual(m["cagr"], 0.13704161154413197, places=9)
        self.assertAlmostEqual(m["minute_drawdown"], 0.07735952482026576, places=9)
        self.assertAlmostEqual(m["minute_ratio"], 1.771489830922948, places=9)
        self.assertAlmostEqual(m["win_rate"], 0.5323741007194245, places=9)
        self.assertEqual(s["decisions"], 899)

    def test_target_lookup_and_future_fail_closed(self):
        day, w = reference.target_for("2026-12-01")
        self.assertLessEqual(day, "2026-12-01")
        self.assertLessEqual(sum(w.values()), 0.9500001)
        with self.assertRaises(ValueError):
            reference.target_for("2026-12-02")


class AccountRiskTests(unittest.TestCase):
    def test_fill_validation(self):
        ok, reasons = risk.validate_fill("buy", 150, D("4"), 0, D("60000"))
        self.assertFalse(ok)
        self.assertIn("buy_must_be_100_share_lots", reasons)
        ok, reasons = risk.validate_fill("sell", 100, D("4"), 0, D("60000"))
        self.assertFalse(ok)
        self.assertIn("sell_exceeds_position", reasons)


class SchedulerTests(unittest.TestCase):
    def test_preopen_rejects_wrong_day_frozen_sample_and_disabled_feed(self):
        for day, today, disabled, reason in (
            ("2026-12-01", 2, "0", "仅允许当前沪深交易日"),
            ("2026-12-01", 1, "0", "历史冻结样本禁止生成纸面交易"),
            ("2026-12-02", 2, "1", "DBP 行情已禁用"),
        ):
            now = datetime(2026, 12, today, 8, 45, tzinfo=CN)
            with (self.subTest(reason=reason), tempfile.TemporaryDirectory() as d,
                  patch.object(scheduler, "now_cn", return_value=now),
                  patch.dict("os.environ", ETF_DBP_LIVE_DISABLED=disabled),
                  patch.object(scheduler.feeds, "domestic", side_effect=AssertionError("unexpected fetch"))):
                store = Store(d)
                result = scheduler.preopen(store, day, do_notify=False)
                self.assertEqual(result["status"], "fail_closed")
                self.assertIn(reason, result["error"])
                with store.connect() as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)


class ServerTests(unittest.TestCase):
    def setUp(self):
        runtime = self.enterContext(tempfile.TemporaryDirectory())
        srv = server.make_server("127.0.0.1", 0, runtime, secret="s", password_hash=server.password_hash("pw"))
        self.url = f"http://127.0.0.1:{srv.server_port}"
        thread = threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def test_auth_and_api(self):
        req = urllib.request.Request(f"{self.url}/api/dbp/status")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 401)
        payload = json.dumps({"username": "admin", "password": "pw"}).encode()
        req = urllib.request.Request(
            f"{self.url}/api/dbp/login",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        resp = urllib.request.urlopen(req)
        cookie = resp.headers.get("Set-Cookie").split(";")[0]
        login = json.loads(resp.read())
        req = urllib.request.Request(
            f"{self.url}/api/dbp/status?date=2026-12-01", headers={"Cookie": cookie}
        )
        data = json.loads(urllib.request.urlopen(req).read())
        self.assertIn("plan", data)
        self.assertEqual(len(data["pool"]), 15)
        self.assertEqual({x["symbol"] for x in data["pool"]}, set(factors.POOL))
        body = json.dumps(
            {
                "symbol": "510300",
                "side": "buy",
                "shares": 100,
                "price": "4.0",
                "trade_date": "2026-12-01",
                "idempotency_key": "api1",
            }
        ).encode()
        req = urllib.request.Request(
            f"{self.url}/api/dbp/fills",
            data=body,
            headers={
                "Cookie": cookie,
                "X-CSRF-Token": login["csrf"],
                "Content-Type": "application/json",
            },
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(json.loads(ctx.exception.read())["error"], "paper_only")

    def test_static_dashboard_assets_served(self):
        for path, markers in (
            ("/dbp/", ("DBP策略台", "favicon.svg")),
            ("/dbp/favicon.svg", ("<svg",)),
            ("/dbp/theme.js", ("ai-invest-theme",)),
            ("/dbp/app.js", ("renderPool",)),
            ("/dbp/styles.css", ("--accent",)),
        ):
            with self.subTest(path=path), urllib.request.urlopen(self.url + path) as response:
                body = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
                for marker in markers:
                    self.assertIn(marker, body)


if __name__ == "__main__":
    unittest.main()
