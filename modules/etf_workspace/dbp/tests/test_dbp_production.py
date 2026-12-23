"""Production hardening tests: failure alerts and rolling live state."""

import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from modules.etf_workspace.dbp import scheduler
from modules.etf_workspace.dbp.store import Store
from modules.etf_workspace.dbp.strategy import live


class FailureAlertTests(unittest.TestCase):
    def test_failure_alert_sent_once_per_phase_and_logged(self):
        with TemporaryDirectory() as tmp:
            store = Store(tmp); store.initialize()
            with patch.dict("os.environ", {"ETF_DBP_FAILURE_ALERTS": "1"}), \
                 patch.object(scheduler.feishu_notify, "send_text") as send:
                scheduler._failure_alert(store, "2026-12-16", "preopen", "行情缺失测试", "r1", monotonic())
                scheduler._failure_alert(store, "2026-12-16", "open", "当日纸面计划无效", "r2", monotonic())
                self.assertEqual(send.call_count, 2)
                self.assertIn("阶段: open", send.call_args.args[0])
                text = send.call_args_list[0].args[0]
                self.assertIn("纸面任务失败", text)
                self.assertIn("2026-12-16", text)
                self.assertIn("行情缺失测试", text)
            with store.connect() as conn:
                row = conn.execute("SELECT state,attempts FROM paper_alerts WHERE day='2026-12-16' AND slot='failure:preopen'").fetchone()
                self.assertEqual((row["state"], row["attempts"]), ("accepted", 1))
                events = [r["event_type"] for r in conn.execute("SELECT event_type FROM events WHERE plan_date='2026-12-16'")]
                self.assertIn("paper_failure_alert", events)

    def test_failure_alert_disabled_and_redacts_errors(self):
        with TemporaryDirectory() as tmp:
            store = Store(tmp); store.initialize()
            with patch.object(scheduler.feishu_notify, "send_text") as send:
                scheduler._failure_alert(store, "2026-12-16", "preopen", "x", "r", monotonic())
                send.assert_not_called()
            with patch.dict("os.environ", {"ETF_DBP_FAILURE_ALERTS": "1"}), \
                 patch.object(scheduler.feishu_notify, "send_text", side_effect=RuntimeError("token=secret123")):
                scheduler._failure_alert(store, "2026-12-16", "preopen", "x", "r", monotonic())
            with store.connect() as conn:
                row = conn.execute("SELECT state,attempts,payload FROM paper_alerts WHERE day='2026-12-16'").fetchone()
                self.assertEqual(row["state"], "failed")
                self.assertNotIn("secret123", row["payload"])

    def test_failure_alert_respects_no_notify_and_deduplicates_claims(self):
        with TemporaryDirectory() as tmp:
            store = Store(tmp); store.initialize()
            with patch.dict("os.environ", {"ETF_DBP_FAILURE_ALERTS": "1"}), \
                 patch.object(scheduler.feishu_notify, "send_text") as send:
                scheduler._failure_alert(
                    store, "2026-12-16", "preopen", "boom", "r", monotonic(), notify=False
                )
                send.assert_not_called()
                scheduler._failure_alert(store, "2026-12-16", "preopen", "boom", "r1", monotonic())
                scheduler._failure_alert(store, "2026-12-16", "preopen", "boom", "r2", monotonic())
                self.assertEqual(send.call_count, 1)
            with store.connect() as conn:
                row = conn.execute(
                    "SELECT state,attempts FROM paper_alerts WHERE day='2026-12-16' AND slot='failure:preopen'"
                ).fetchone()
                self.assertEqual((row["state"], row["attempts"]), ("accepted", 1))

    def test_failure_alert_ignores_out_of_window_guard_rejections(self):
        with TemporaryDirectory() as tmp:
            store = Store(tmp); store.initialize()
            with patch.dict("os.environ", {"ETF_DBP_FAILURE_ALERTS": "1"}), \
                 patch.object(scheduler.feishu_notify, "send_text") as send:
                scheduler._failure_alert(
                    store, "2026-12-16", "preopen",
                    "ValueError: 不在纸面观察窗口", "r", monotonic(),
                )
                scheduler._failure_alert(
                    store, "2026-12-16", "preopen",
                    "ValueError: 仅允许当前沪深交易日", "r", monotonic(),
                )
                send.assert_not_called()
            with store.connect() as conn:
                rows = conn.execute("SELECT * FROM paper_alerts WHERE day='2026-12-16'").fetchall()
                self.assertEqual(rows, [])


class RollingStateTests(unittest.TestCase):
    def test_live_merge_backfills_late_eur_inside_unconsumed_window(self):
        base = {
            "DEXUSEU": {"2026-12-15": 1.1},
            "VIX": {"2026-12-15": 1.0},
            "VIX_OPTIONS": {"2026-12-14": 1.0},
        }
        updates = {
            "DEXUSEU": {"2026-12-15": 1.1, "2026-12-11": 1.05},
            "VIX": {"2026-12-15": 1.0},
        }
        live.merge(base, updates, "2026-12-17")
        self.assertEqual(base["DEXUSEU"]["2026-12-11"], 1.05)

    def test_live_merge_does_not_readd_pruned_old_history(self):
        base = {
            "VIX": {"2026-12-15": 1.0},
            "VIX_OPTIONS": {"2026-12-14": 1.0},
        }
        updates = {
            "VIX": {"2020-01-01": 0.5, "2026-12-15": 1.0, "2026-12-16": 1.1},
        }
        live.merge(base, updates, "2026-12-17")
        self.assertNotIn("2020-01-01", base["VIX"])
        self.assertEqual(base["VIX"]["2026-12-16"], 1.1)
        self.assertEqual(base["VIX_OPTIONS"]["2026-12-16"], 1.1)

    def test_seed_uses_runtime_state_and_never_rolls_back(self):
        with TemporaryDirectory() as tmp:
            base = live.seed()
            self.assertEqual(base["state"]["day"], live.BASE_ANCHOR)
            doc = json.loads(json.dumps(base))
            doc["state"]["day"] = "2026-12-15"
            live._save_state(doc, tmp)
            self.assertEqual(live.seed(tmp)["state"]["day"], "2026-12-15")
            older = json.loads(json.dumps(base))
            older["state"]["day"] = "2026-12-10"
            live._save_state(older, tmp)
            self.assertEqual(live.seed(tmp)["state"]["day"], "2026-12-15")

    def test_corrupt_runtime_state_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / live.STATE_FILE
            path.write_bytes(gzip.compress(b"not-json"))
            with self.assertRaises(ValueError):
                live.seed(tmp)

    def test_prune_series_keeps_latest_window(self):
        series = {"X": {f"2026-{i:04d}": float(i) for i in range(500)}}
        live._prune_series(series, keep=400)
        keys = sorted(series["X"])
        self.assertEqual(len(keys), 400)
        self.assertNotIn("2026-0000", keys)
        self.assertIn("2026-0499", keys)


if __name__ == "__main__":
    unittest.main()


class OverseasCacheTests(unittest.TestCase):
    def test_overseas_cache_roundtrip_and_validation(self):
        from modules.etf_workspace.dbp.strategy import feeds
        import os
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"ETF_DBP_RUNTIME": tmp}):
            day = "2026-12-16"
            expected = feeds.prior_weekday(day)
            values = {}
            for name in ("QQQ", "SPY", "CNY=X", "VIX", "VIX3M", "VIX9D", "VXN"):
                values[name] = {expected: 1.0}
            values["DEXUSEU"] = {"2026-12-04": 1.0}
            from datetime import date, timedelta
            for key in feeds.FX_LAGS:
                end = date.fromisoformat(max(values[key]))
                values[key] = {(end - timedelta(days=i)).isoformat(): 1.0 for i in range(21)}
            sources = {k: "cache-test" for k in values}
            feeds._write_overseas_cache(day, values, sources)
            with patch.object(feeds, "parallel", side_effect=AssertionError("should not fetch")):
                got_values, got_sources = feeds.overseas(day)
            self.assertEqual(got_sources["QQQ"], "cache-test")
            self.assertEqual(got_values["DEXUSEU"], values["DEXUSEU"])
            # stale cache for a different day is not used
            with patch.object(feeds, "parallel", side_effect=RuntimeError("fetch called")):
                with self.assertRaises(RuntimeError):
                    feeds.overseas("2026-12-17")
