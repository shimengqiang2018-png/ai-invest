"""Tests for the DBP strategy module (isolated temp SQLite, no broker calls)."""

import json
import tempfile
import threading
import unittest
import urllib.request
from decimal import Decimal as D

from modules.etf_workspace.dbp import account, risk, scheduler
from modules.etf_workspace.dbp.store import Store
from modules.etf_workspace.dbp.strategy import factors, orders, reference
from modules.etf_workspace.dbp import server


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


class OrderTests(unittest.TestCase):
    def test_auction_lots_and_fee(self):
        prices = {"510300": 4.159, "501010": 1.0}
        out = orders.plan_orders(
            {"510300": 0.5}, D("60000"), prices, {}, window="auction", cash=D("60000")
        )
        self.assertTrue(out)
        o = out[0]
        self.assertEqual(o["shares"] % 100, 0)
        self.assertEqual(o["side"], "buy")
        self.assertGreaterEqual(D(o["limit_price"]), D("4.159"))

    def test_followup_requires_confirmed_proceeds(self):
        prices = {"510300": 4.159}
        self.assertEqual(
            orders.plan_orders({"510300": 0.5}, D("60000"), prices, {}, window="followup"), []
        )
        out = orders.plan_orders(
            {"510300": 0.5},
            D("60000"),
            prices,
            {},
            window="followup",
            confirmed_proceeds=D("10000"),
            latest_prices=prices,
        )
        self.assertEqual(len(out), 1)
        self.assertLessEqual(D(out[0]["limit_price"]) * out[0]["shares"], D("10000"))

    def test_sell_before_buy_and_lot_rules(self):
        prices = {"510300": 4.0, "510500": 6.0}
        out = orders.plan_orders(
            {"510500": 0.5}, D("60000"), prices, {"510300": 2000}, window="continuous", cash=D("50000")
        )
        self.assertEqual(out[0]["side"], "sell")
        self.assertEqual(out[0]["shares"], 2000)
        self.assertNotEqual(out[0]["window"], "followup")


class AccountRiskTests(unittest.TestCase):
    def test_fee_rule_minimum(self):
        self.assertEqual(orders.commission(D("1.0"), 100), D("0.20"))
        self.assertEqual(orders.commission(D("100.0"), 100), D("0.50"))

    def test_register_fill_and_portfolio(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            store.initialize()
            prices = {"510300": 4.0}
            r = account.register_fill(
                store,
                "manual",
                trade_date="2026-12-01",
                trade_time="09:33:00",
                symbol="510300",
                side="buy",
                shares=1000,
                price="4.0",
                idempotency_key="k1",
            )
            self.assertFalse(r["duplicate"])
            r2 = account.register_fill(
                store,
                "manual",
                trade_date="2026-12-01",
                trade_time="09:33:00",
                symbol="510300",
                side="buy",
                shares=1000,
                price="4.0",
                idempotency_key="k1",
            )
            self.assertTrue(r2["duplicate"])
            pf = account.portfolio(store, "manual", prices)
            self.assertEqual(pf["positions"]["510300"], 1000)
            self.assertLess(D(pf["cash"]), D("60000"))

    def test_fill_validation(self):
        ok, reasons = risk.validate_fill("buy", 150, D("4"), 0, D("60000"))
        self.assertFalse(ok)
        self.assertIn("buy_must_be_100_share_lots", reasons)
        ok, reasons = risk.validate_fill("sell", 100, D("4"), 0, D("60000"))
        self.assertFalse(ok)
        self.assertIn("sell_exceeds_position", reasons)


class SchedulerTests(unittest.TestCase):
    def test_frozen_records_never_create_orders(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            self.assertEqual(scheduler.preopen(store, "2026-12-01")["status"], "fail_closed")
            with store.connect() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_preopen_future_fail_closed(self):
        import os

        old = os.environ.get("ETF_DBP_LIVE_DISABLED")
        os.environ["ETF_DBP_LIVE_DISABLED"] = "1"
        try:
            with tempfile.TemporaryDirectory() as d:
                store = Store(d)
                r = scheduler.preopen(store, "2026-12-02", do_notify=False)
                self.assertEqual(r["status"], "fail_closed")
        finally:
            if old is None:
                os.environ.pop("ETF_DBP_LIVE_DISABLED", None)
            else:
                os.environ["ETF_DBP_LIVE_DISABLED"] = old


class ServerTests(unittest.TestCase):
    def test_auth_and_api(self):
        with tempfile.TemporaryDirectory() as d:
            srv = server.make_server(
                "127.0.0.1", 0, d, secret="s", password_hash=server.password_hash("pw")
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/dbp/status")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req)
                self.assertEqual(ctx.exception.code, 401)
                payload = json.dumps({"username": "admin", "password": "pw"}).encode()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/dbp/login",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                )
                resp = urllib.request.urlopen(req)
                cookie = resp.headers.get("Set-Cookie").split(";")[0]
                login = json.loads(resp.read())
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/dbp/status?date=2026-12-01", headers={"Cookie": cookie}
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
                    f"http://127.0.0.1:{port}/api/dbp/fills",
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
            finally:
                srv.shutdown()
                srv.server_close()

    def test_static_dashboard_assets_served(self):
        with tempfile.TemporaryDirectory() as d:
            srv = server.make_server(
                "127.0.0.1", 0, d, secret="s", password_hash=server.password_hash("pw")
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                for path, marker in (
                    ("/dbp/", "DBP策略台"),
                    ("/dbp/", "favicon.svg"),
                    ("/dbp/favicon.svg", "<svg"),
                    ("/dbp/theme.js", "ai-invest-theme"),
                    ("/dbp/app.js", "renderPool"),
                    ("/dbp/styles.css", "--accent"),
                ):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as response:
                        body = response.read().decode("utf-8")
                        self.assertEqual(response.status, 200)
                        self.assertIn(marker, body)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
