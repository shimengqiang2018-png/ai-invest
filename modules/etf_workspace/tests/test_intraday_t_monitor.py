import contextlib
import copy
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))
import modules.etf_workspace.intraday_t_monitor as m
from modules.etf_workspace import signal_notifications


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.cfg = m.load_config(m.DEFAULT_CONFIG)
        self.now = datetime(2026, 11, 12, 10, 0, 20, tzinfo=m.CN)
        self.state = {"position": None, "completed": {}, "notified": {}}

    def bars(self, rows):
        end = self.now.replace(second=0)
        return [m.Bar(end - timedelta(minutes=5*(len(rows)-i-1)), *r) for i, r in enumerate(rows)]

    def reference(self, sign=1):
        prices = [100, 101, 100.8, 102] if sign == 1 else [104, 103, 103.2, 102]
        return m.Feed(self.bars([(p+.1, p-.1, p, 100) for p in prices]), prices[-1], self.now)

    def snapshot(self):
        rows = [(3.665, 3.660, 3.661, 100), (3.672, 3.662, 3.670, 100),
                (3.670, 3.663, 3.666, 50), (3.675, 3.665, 3.674, 100)]
        return {"etf": m.Feed(self.bars(rows), 3.674, self.now, 3.69, 3.69),
                **{k: self.reference() for k in self.cfg["weights"]}}

    def kinds(self, feeds=None, state=None, now=None):
        r = m.assess(feeds or self.snapshot(), state or self.state, self.cfg, now or self.now)
        return [e["kind"] for e in r["events"]]

    def test_confirmed_buy_requires_all_conditions_and_does_not_assume_fill(self):
        original = copy.deepcopy(self.state)
        self.assertIn("BUY_T", self.kinds())
        self.assertEqual(self.state, original)

    def test_korean_disagreement_vetoes_buy_despite_strong_chinext(self):
        f = self.snapshot()
        f["hynix"] = self.reference(-1)
        f["samsung"] = self.reference(-1)
        r = m.assess(f, self.state, self.cfg, self.now)
        self.assertEqual(r["score"], 20)
        self.assertNotIn("BUY_T", [e["kind"] for e in r["events"]])

    def test_stale_korea_blocks_entry(self):
        f = self.snapshot()
        f["hynix"].quote_at -= timedelta(minutes=15)
        self.assertIn("REFERENCE_UNAVAILABLE", self.kinds(f))
        self.assertNotIn("BUY_T", self.kinds(f))

    def test_declared_delayed_data_blocks_entry(self):
        f = self.snapshot()
        f["hynix"].delay_seconds = 900
        self.assertNotIn("BUY_T", self.kinds(f))

    def test_live_price_cannot_confirm_incomplete_candle(self):
        f = self.snapshot()
        f["etf"].bars = f["etf"].bars[:-1]
        self.assertNotIn("BUY_T", self.kinds(f))

    def test_unaligned_reference_windows_block_entry(self):
        f = self.snapshot()
        f["hynix"].bars = [m.Bar(b.end-timedelta(minutes=5), b.high, b.low, b.close, b.volume) for b in f["hynix"].bars]
        self.assertNotIn("BUY_T", self.kinds(f))

    def test_plan_expires_and_gap_invalidates_entry(self):
        cfg = {**self.cfg, "plan_date": "2026-11-11"}
        self.assertEqual(m.assess(self.snapshot(), self.state, cfg, self.now)["status"], "plan_not_active")
        f = self.snapshot()
        f["etf"].open = 3.8
        self.assertIn("PLAN_INVALIDATED", self.kinds(f))

    def test_daily_completed_round_blocks_more_entries(self):
        self.state["completed"]["2026-11-12"] = 1
        self.assertNotIn("BUY_T", self.kinds())

    def test_stop_loss_works_without_any_korean_data_even_after_plan_expiry(self):
        m.record_fill(self.state, "buy", 500, 3.67, self.cfg, self.now)
        f = self.snapshot()
        f["etf"].price = 3.64
        del f["hynix"]
        cfg = {**self.cfg, "plan_date": "2026-11-11"}
        r = m.assess(f, self.state, cfg, self.now)
        self.assertIn("LONG_STOP", [e["kind"] for e in r["events"]])

    def test_stale_etf_does_not_issue_price_stop(self):
        m.record_fill(self.state, "buy", 500, 3.67, self.cfg, self.now)
        f = self.snapshot()
        f["etf"].price = 3.64
        f["etf"].quote_at -= timedelta(days=1)
        self.assertEqual(self.kinds(f), ["DATA_UNAVAILABLE"])

    def test_time_exit_and_weak_short_not_forced_buyback(self):
        now = self.now.replace(hour=14, minute=46)
        f = self.snapshot()
        f["etf"].quote_at = now
        m.record_fill(self.state, "sell", 500, 3.705, self.cfg, self.now)
        self.assertIn("REDUCTION_REVIEW", self.kinds(f, now=now))
        self.state["position"]["side"] = "long"
        self.assertIn("LONG_TIME_EXIT", self.kinds(f, now=now))

    def test_fill_accounting_and_round_limit(self):
        m.record_fill(self.state, "buy", 500, 3.67, self.cfg, self.now)
        r = m.record_fill(self.state, "sell", 500, 3.705, self.cfg, self.now)
        self.assertEqual(r["round_net"], "17.100")
        self.assertIsNone(self.state["position"])
        with self.assertRaises(ValueError):
            m.record_fill(self.state, "buy", 500, 3.67, self.cfg, self.now)

    def test_short_profit_and_no_pyramiding(self):
        m.record_fill(self.state, "sell", 500, 3.705, self.cfg, self.now)
        with self.assertRaises(ValueError):
            m.record_fill(self.state, "sell", 500, 3.71, self.cfg, self.now)
        with self.assertRaises(ValueError):
            m.record_fill(self.state, "buy", 1000, 3.67, self.cfg, self.now)
        self.assertEqual(m.record_fill(self.state, "buy", 500, 3.67, self.cfg, self.now)["round_net"], "17.100")

    def test_invalid_fill_and_nan_rejected(self):
        for qty, price in [(50, 3.67), (1500, 3.67), (500, float("nan"))]:
            with self.assertRaises(ValueError):
                m.record_fill(self.state, "buy", qty, price, self.cfg, self.now)

    def test_no_signals_on_weekend_lunch_or_after_close(self):
        for now in [self.now.replace(hour=12), self.now.replace(hour=16), self.now.replace(day=14)]:
            self.assertEqual(m.assess({}, self.state, self.cfg, now)["status"], "closed")

    def test_yahoo_open_timestamp_normalized_and_forming_bar_removed(self):
        start = self.now.replace(minute=55, hour=9, second=0)
        payload = {"chart": {"result": [{"timestamp": [start.timestamp(), (start+timedelta(minutes=5)).timestamp()],
                   "meta": {"regularMarketPrice": 102, "regularMarketTime": self.now.timestamp()},
                   "indicators": {"quote": [{"high": [103, 104], "low": [100, 101], "close": [102, 103], "volume": [20, 30]}]}}]}}
        with patch.object(m, "get_json", return_value=payload):
            f = m.fetch_yahoo_korea("000660.KS", self.now)
        self.assertEqual(len(f.bars), 1)
        self.assertEqual(f.bars[0].end, self.now.replace(second=0))

    def test_naver_aggregation_converts_korean_timezone_and_cumulative_volume(self):
        rows = [{"localDateTime": f"20261112105{i}00", "currentPrice": 102,
                 "highPrice": 103, "lowPrice": 100, "accumulatedTradingVolume": (i+1)*10}
                for i in range(10)]
        # 使用真实的1050..1059分钟字符串。
        for i, row in enumerate(rows):
            row["localDateTime"] = f"2026111210{50+i:02}00"
        with patch.object(m, "get_json", return_value={"code": "000660", "priceInfos": rows}):
            f = m.fetch_naver_korea("000660.KS", self.now)
        self.assertEqual(f.source, "naver")
        self.assertEqual([b.volume for b in f.bars], [50, 50])
        self.assertEqual(f.bars[-1].end, self.now.replace(second=0))
        self.assertEqual(f.quote_at.hour, 9)

    def test_korea_provider_fallback_preserves_source_and_freshness_checks(self):
        old = self.reference()
        old.quote_at -= timedelta(minutes=15)
        with patch.object(m, "fetch_naver_korea", side_effect=ValueError("bad")), patch.object(m, "fetch_yahoo_korea", return_value=old):
            f = m.fetch_korea("000660.KS", self.now)
        self.assertIsNone(m.direction(f, self.now, self.cfg))

    def test_top_volume_divergence_requires_break_of_neckline(self):
        highs = [3.695, 3.700, 3.706, 3.710, 3.705, 3.700, 3.704, 3.715, 3.710, 3.706, 3.700, 3.699]
        rows = [(p, p-.004, p-.002, 100 if i<5 else 40) for i, p in enumerate(highs)]
        rows[-1] = (3.699, 3.689, 3.690, 50)
        bars = self.bars(rows)
        self.assertTrue(m.top_failed(bars))
        bars[-1] = m.Bar(bars[-1].end, 3.71, 3.701, 3.705, 50)
        self.assertFalse(m.top_failed(bars))

    def test_confirmed_reverse_sell_and_breakout_hold(self):
        f = self.snapshot()
        highs = [3.695, 3.700, 3.706, 3.710, 3.705, 3.700, 3.704, 3.715, 3.710, 3.706, 3.700, 3.699]
        rows = [(p, p-.004, p-.002, 100 if i<5 else 40) for i, p in enumerate(highs)]
        rows[-1] = (3.699, 3.689, 3.690, 50)
        f["etf"].bars = self.bars(rows)
        f["etf"].price = 3.695
        for k in self.cfg["weights"]:
            f[k] = self.reference(-1)
        self.assertIn("SELL_T", self.kinds(f))
        for k in self.cfg["weights"]:
            f[k] = self.reference(1)
        f["etf"].bars = self.bars([(3.72, 3.705, 3.715, 100)]*4)
        f["etf"].price = 3.715
        self.assertIn("BREAKOUT_HOLD", self.kinds(f))
        self.assertNotIn("SELL_T", self.kinds(f))

    def test_time_exit_and_price_target_do_not_need_reference_data(self):
        m.record_fill(self.state, "buy", 500, 3.67, self.cfg, self.now)
        f = {"etf": self.snapshot()["etf"]}
        f["etf"].price = 3.705
        self.assertIn("LONG_TAKE_PROFIT", self.kinds(f))

    def test_dry_run_does_not_suppress_subsequent_live_notification(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = m.assess(self.snapshot(), self.state, self.cfg, self.now)
            with patch.object(m, "notify") as send:
                m.process_report(report, self.state, self.cfg, Path(tmp), self.now, "desktop", True)
                self.assertEqual(send.call_count, 0)
                self.assertEqual(self.state["notified"], {})

    def test_legacy_remote_channels_report_feishu_delivery(self):
        for channel in ("feishu", "wecom", "all"):
            with self.subTest(channel=channel), contextlib.redirect_stdout(io.StringIO()):
                with patch.object(m.feishu_notify, "send_text", return_value={"errcode": 0}) as send:
                    delivery = m.notify("交易工作台通知", channel)
                send.assert_called_once_with("交易工作台通知")
                self.assertEqual(delivery["accepted_channels"], ["feishu"])

    def test_dedup_survives_restart_and_failed_delivery_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            report = m.assess(self.snapshot(), self.state, self.cfg, self.now)
            with patch.object(m, "notify") as send:
                m.process_report(report, self.state, self.cfg, runtime, self.now, "desktop", False)
                m.save_state(runtime, self.state)
                restored = m.load_state(runtime)
                m.process_report(report, restored, self.cfg, runtime, self.now, "desktop", False)
                self.assertEqual(send.call_count, 1)
            self.state["notified"] = {}
            with patch.object(m, "notify", side_effect=RuntimeError("offline")):
                m.process_report(report, self.state, self.cfg, runtime, self.now, "desktop", False)
            self.assertEqual(self.state["notified"], {})

    def test_corrupt_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/"state.json").write_text("{}")
            with self.assertRaises(ValueError):
                m.load_state(Path(tmp))


class ManualCliIdempotencyTests(unittest.TestCase):
    """The legacy single-symbol CLI must share the idempotent registration core."""

    REQ = 'cli-monitor-000001'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = m.load_config(m.DEFAULT_CONFIG)
        self.cfg['plan_date'] = datetime.now(m.CN).date().isoformat()
        self.config = self.root / 'plan.json'
        self.config.write_text(json.dumps(self.cfg))
        self.runtime = self.root / 'state'

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            m.main(['--config', str(self.config), '--runtime', str(self.runtime), *args])
        lines = out.getvalue().strip().splitlines()
        return (json.loads(lines[-1]) if lines else None), err.getvalue()

    def state(self):
        return m.load_state(self.runtime)

    def test_fill_retry_same_id_is_idempotent_and_conflict_rejected(self):
        args = ('--fill', 'buy', '--quantity', '500', '--price', '3.67', '--request-id', self.REQ)
        first, err = self.run_cli(*args)
        second, _ = self.run_cli(*args)
        self.assertEqual(err, '')
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(len(self.state()['history']), 1)
        with self.assertRaises(ValueError):
            self.run_cli('--fill', 'buy', '--quantity', '500', '--price', '3.68', '--request-id', self.REQ)
        self.assertEqual(len(self.state()['history']), 1)

    def test_missing_id_warns_and_does_not_pretend_to_deduplicate(self):
        record, err = self.run_cli('--fill', 'buy', '--quantity', '500', '--price', '3.67')
        self.assertIn('未提供--request-id', err)
        self.assertIn('重复执行会重复登记成交', err)
        self.assertNotIn('request_id', record)
        self.assertEqual(len(self.state()['history']), 1)

    def test_invalid_request_id_is_rejected_before_any_change(self):
        with self.assertRaises(ValueError):
            self.run_cli('--fill', 'buy', '--quantity', '500', '--price', '3.67', '--request-id', 'short')
        self.assertFalse(self.state().get('history'))

    def test_keep_reduction_retry_and_conflict(self):
        m.save_state(self.runtime, {'position': {'side': 'short', 'quantity': 100, 'entry': '4',
                                                 'entry_fee': '.2', 'day': self.cfg['plan_date'],
                                                 'entry_at': datetime.now(m.CN).isoformat()},
                                    'completed': {}, 'notified': {}})
        args = ('--keep-reduction', '--request-id', 'cli-reduce-0000001')
        first, _ = self.run_cli(*args)
        second, _ = self.run_cli(*args)
        self.assertEqual(first['id'], second['id'])
        state = self.state()
        self.assertEqual(state['base_reduction'], 100)
        self.assertEqual(len(state['history']), 1)
        with self.assertRaises(ValueError):
            self.run_cli('--fill', 'buy', '--quantity', '100', '--price', '4',
                         '--request-id', 'cli-reduce-0000001')
        self.assertEqual(self.state()['base_reduction'], 100)
        self.assertEqual(len(self.state()['history']), 1)

    def test_audit_failure_after_commit_returns_the_record_and_warns(self):
        with patch.object(m, 'log_record', side_effect=OSError('audit disk full')):
            record, err = self.run_cli('--fill', 'buy', '--quantity', '500', '--price', '3.67',
                                       '--request-id', self.REQ)
        self.assertIn('审计副本写入失败', err)
        self.assertIsNotNone(record)
        self.assertEqual(self.state()['position']['quantity'], 500)
        self.assertEqual(len(self.state()['history']), 1)
        # A retry after the warning returns the saved fact without a second fill.
        again, _ = self.run_cli('--fill', 'buy', '--quantity', '500', '--price', '3.67',
                                '--request-id', self.REQ)
        self.assertEqual(again['id'], record['id'])
        self.assertEqual(len(self.state()['history']), 1)


class NotificationPresentationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = m.load_config(m.DEFAULT_CONFIG)
        self.now = datetime(2026, 11, 12, 10, 0, 20, tzinfo=m.CN)
        self.new = {**self.cfg, "portfolio_policy": "portfolio-us-reference-fixed60-v1"}

    def test_notification_uses_frozen_plan_policy_and_order_limit(self):
        for version, cadence in [("portfolio-equal20-weekly-v1", "按周调整仓位"),
                                 ("portfolio-us-reference-fixed60-v1", "先卖后买")]:
            cfg = {**self.cfg, "portfolio_policy": version}
            event = m.event("PORTFOLIO_SELL", "目标0%", 8700, price_limit="0.962")
            text = signal_notifications.build_notification(event, {"price": 0.965}, cfg, self.now)
            self.assertIn(cadence, text)
            self.assertIn("参考限价=0.962，份额=8700", text)
            if cfg == self.new:
                self.assertNotIn("按周", text)

    def test_process_report_dedup_retry_and_audit_with_new_strategy(self):
        event = m.event(
            "PORTFOLIO_BUY",
            "海外参考动量＋固定60%仓位，目标60%，本次buy建议500份，限价3.66；根据真实成交更新剩余预算与份额",
            500, action="buy", price_limit="3.66")
        report = {"events": [event], "price": 3.67}
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            state = {"position": None, "completed": {}, "notified": {}}
            with patch.object(m, "notify", return_value={"accepted_channels": ["feishu"]}) as send, \
                    contextlib.redirect_stdout(io.StringIO()):
                m.process_report(report, state, self.new, runtime, self.now, "feishu", False)
                self.assertEqual(send.call_count, 1)
                self.assertIn("先卖后买", send.call_args.args[0])
                m.process_report(report, state, self.new, runtime, self.now, "feishu", False)
                self.assertEqual(send.call_count, 1)
            signals = [json.loads(line) for line in (runtime / "signals.jsonl").read_text().splitlines()]
            self.assertEqual(len(signals), 1)
            self.assertEqual(signals[0]["kind"], "PORTFOLIO_BUY")
            self.assertEqual(signals[0]["notification"], "accepted")
            state["notified"] = {}
            with patch.object(m, "notify", side_effect=RuntimeError("offline")), \
                    contextlib.redirect_stdout(io.StringIO()):
                m.process_report(report, state, self.new, runtime, self.now, "feishu", False)
            self.assertEqual(state["notified"], {})
            with patch.object(m, "notify") as retry, contextlib.redirect_stdout(io.StringIO()):
                m.process_report(report, state, self.new, runtime, self.now, "feishu", False)
            self.assertEqual(retry.call_count, 1)
            signals = [json.loads(line) for line in (runtime / "signals.jsonl").read_text().splitlines()]
            self.assertEqual(len(signals), 2)

    def test_rebalance_reminder_once_still_suppresses_repeat(self):
        cfg = {**self.new, "rebalance_reminder_once": True}
        report = {"events": [m.event("PORTFOLIO_SELL", "目标0%", 500, price_limit="3.70")]}
        with tempfile.TemporaryDirectory() as tmp:
            state = {"position": None, "completed": {}, "notified": {}}
            with patch.object(m, "notify") as send, contextlib.redirect_stdout(io.StringIO()):
                m.process_report(report, state, cfg, Path(tmp), self.now, "feishu", False)
                later = self.now + timedelta(hours=1)
                m.process_report(report, state, cfg, Path(tmp), later, "feishu", False)
            self.assertEqual(send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
