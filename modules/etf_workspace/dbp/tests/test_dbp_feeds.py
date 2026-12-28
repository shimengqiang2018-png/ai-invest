"""Resilience and parsing tests for live market feeds. No real network."""

import json
import os
from pathlib import Path
import ssl
import sys
import types
from threading import Event
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from modules.etf_workspace.dbp import data, scheduler
from modules.etf_workspace.dbp.strategy import feeds

TDX_MODULE = "modules.etf_workspace.dbp.strategy.tdx"


def _raise(message):
    def fail(*args, **kwargs):
        raise RuntimeError(message)

    return fail


def fake_tdx(daily=None, minutes=None):
    """Inject a fake TDX module even before the real optional adapter exists."""
    module = types.ModuleType(TDX_MODULE)
    module.daily = daily or _raise("TDX 日线不可用")
    module.minutes = minutes or _raise("TDX 分时不可用")
    return patch.dict(sys.modules, {TDX_MODULE: module})


def tdx_daily_rows(count=21):
    return {
        f"2026-11-{i:02d}": (4.0 + i / 100, 4.1 + i / 100, 1000.0 + i)
        for i in range(1, count + 1)
    }


def sina_daily_payload(count=21):
    return json.dumps(
        [
            {
                "day": f"2026-11-{i:02d}",
                "open": "4.0",
                "high": str(4.1 + i / 100),
                "low": "3.9",
                "close": str(4.0 + i / 100),
                "volume": str(1000 + i),
            }
            for i in range(1, count + 1)
        ]
    )


class FakeResponse:
    def __init__(self, body):
        self.body = body.encode() if isinstance(body, str) else body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def http_error(url, code=503):
    return HTTPError(url, code, "Service Unavailable", {}, None)


def minute_payload(day="20261216"):
    return json.dumps(
        {
            "data": {
                "sh510300": {
                    "data": {
                        "date": day,
                        "data": [
                            "0930 4.045 87091 3522831",
                            "0931 4.050 87100 3523000",
                            "1501 4.100 90000 3599000",
                        ],
                    }
                }
            }
        }
    )


class FetchRetryTests(unittest.TestCase):
    def test_window_budget_reaches_parallel_requests_and_stops_retries(self):
        now = [10.0]

        def slow_host(request, timeout):
            self.assertEqual(timeout, 2.0)
            now[0] += 2
            raise TimeoutError("slow")

        with (
            patch.object(feeds, "urlopen", side_effect=slow_host) as request,
            patch.object(feeds.time, "monotonic", side_effect=lambda: now[0]),
            self.assertRaisesRegex(TimeoutError, "时限"),
            feeds.time_budget(2),
        ):
            feeds.parallel({"quote": (feeds.fetch, "https://a.test/1")})
        request.assert_called_once()
        self.assertEqual(feeds.remaining(8), 8)

    def test_blocked_new_target_cannot_starve_required_minutes(self):
        release = Event()
        def minutes(symbol, *args, **kwargs):
            if symbol == "159941":
                release.wait(3)
                raise TimeoutError("provider stuck")
            return {"0931": (2., 100), "0932": (2., 200)}
        excluded = {}
        try:
            with (feeds.time_budget(1), patch.object(feeds, "MAX_WORKERS", 1),
                  patch.object(feeds, "minutes", side_effect=minutes)):
                tapes = data.minute_tapes("2026-12-24", {"159941", "510880"}, "0932",
                                          optional={"159941"}, excluded=excluded)
            self.assertEqual(set(tapes), {"510880"})
            self.assertIn("超时", excluded["159941"])
        finally:
            release.set()
        with patch.object(feeds, "minutes", side_effect=minutes), self.assertRaises(TimeoutError):
            data.minute_tapes("2026-12-24", {"159941"}, "0932")

    def test_transient_http_error_retried_and_succeeds(self):
        url = "https://feed.test/data"
        with (
            patch.object(feeds, "urlopen") as urlopen,
            patch.object(feeds.time, "sleep") as sleep,
        ):
            urlopen.side_effect = [http_error(url), FakeResponse("ok")]
            self.assertEqual(feeds.fetch(url), "ok")
            self.assertEqual(urlopen.call_count, 2)
            sleep.assert_called_once_with(0.3)

    def test_timeout_and_ssl_error_retried_and_succeeds(self):
        url = "https://feed.test/data"
        with (
            patch.object(feeds, "urlopen") as urlopen,
            patch.object(feeds.time, "sleep") as sleep,
        ):
            urlopen.side_effect = [
                TimeoutError("timed out"),
                ssl.SSLError("handshake failed"),
                FakeResponse("ok"),
            ]
            self.assertEqual(feeds.fetch(url), "ok")
            self.assertEqual(urlopen.call_count, 3)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.3, 0.8])

    def test_all_attempts_fail_raises_useful_runtime_error(self):
        url = "https://feed.test/data"
        with (
            patch.object(feeds, "urlopen") as urlopen,
            patch.object(feeds.time, "sleep"),
        ):
            urlopen.side_effect = http_error(url, 503)
            with self.assertRaises(RuntimeError) as ctx:
                feeds.fetch(url)
            message = str(ctx.exception)
            self.assertIn("行情缺失", message)
            self.assertIn("feed.test", message)
            self.assertIn("HTTPError", message)
            self.assertIn("503", message)
            self.assertEqual(urlopen.call_count, feeds.MAX_ATTEMPTS)


class ReadFirstTests(unittest.TestCase):
    def test_transient_error_rotates_host_and_succeeds(self):
        urls = ["https://a.test/1", "https://b.test/2", "https://c.test/3"]
        with (
            patch.object(feeds, "urlopen") as urlopen,
            patch.object(feeds.time, "sleep") as sleep,
        ):
            urlopen.side_effect = [http_error(urls[0]), FakeResponse('{"ok": true}')]
            self.assertEqual(feeds.read_first(urls, json.loads), {"ok": True})
            self.assertEqual(urlopen.call_count, 2)
            self.assertEqual(
                [call.args[0].full_url for call in urlopen.call_args_list],
                [urls[0], urls[1]],
            )
            sleep.assert_called_once_with(0.3)

    def test_all_hosts_fail_raises_runtime_error_with_host_details(self):
        urls = ["https://a.test/1", "https://b.test/2", "https://c.test/3"]
        with (
            patch.object(feeds, "urlopen") as urlopen,
            patch.object(feeds.time, "sleep") as sleep,
        ):
            urlopen.side_effect = [
                http_error(urls[0], 503),
                http_error(urls[1], 502),
                TimeoutError("timed out"),
            ]
            with self.assertRaises(RuntimeError) as ctx:
                feeds.read_first(urls, json.loads)
            message = str(ctx.exception)
            self.assertIn("行情缺失", message)
            self.assertIn("a.test HTTPError HTTP 503", message)
            self.assertIn("b.test HTTPError HTTP 502", message)
            self.assertIn("c.test TimeoutError", message)
            self.assertEqual(urlopen.call_count, feeds.MAX_ATTEMPTS)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.3, 0.8])

    def test_mocked_fetch_is_retried_and_rotates_hosts(self):
        urls = ["https://a.test/1", "https://b.test/2"]
        with (
            patch.object(feeds, "fetch") as fetch,
            patch.object(feeds.time, "sleep"),
        ):
            fetch.side_effect = [TimeoutError("timed out"), '{"ok": true}']
            self.assertEqual(feeds.read_first(urls, json.loads), {"ok": True})
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(
                [call.args[0] for call in fetch.call_args_list],
                ["https://a.test/1", "https://b.test/2"],
            )

    def test_empty_parse_result_fails_closed(self):
        urls = ["https://a.test/1", "https://b.test/2", "https://c.test/3"]
        with patch.object(feeds, "urlopen", return_value=FakeResponse("{}")):
            with self.assertRaises(RuntimeError) as ctx:
                feeds.read_first(urls, lambda raw: json.loads(raw) or None)
            message = str(ctx.exception)
            self.assertIn("行情缺失", message)
            self.assertIn("a.test empty", message)
            self.assertIn("c.test empty", message)


class ProviderTests(unittest.TestCase):
    def test_tencent_falls_back_to_proxy_host(self):
        urls = [
            f"{base}/appstock/app/fqkline/get?param=sh518880,day,,,200,qfq"
            for base in feeds.TENCENT_BASES
        ]
        rows = [
            [f"2026-11-{i:02d}", "4.0", str(4.0 + i / 100), str(4.1 + i / 100), "4.2", str(1000 + i)]
            for i in range(1, 22)
        ]
        raw = json.dumps({"data": {"sh518880": {"qfqday": rows}}})
        with (
            patch.object(feeds, "urlopen") as urlopen,
            patch.object(feeds.time, "sleep"),
        ):
            urlopen.side_effect = [
                http_error(urls[0], 503),
                http_error(urls[1], 502),
                FakeResponse(raw),
            ]
            result = feeds.tencent("518880")
            self.assertEqual(len(result), 21)
            close, high, qty = result["2026-11-01"]
            self.assertAlmostEqual(close, 4.01)
            self.assertAlmostEqual(high, 4.11)
            self.assertAlmostEqual(qty, 100100.0)
            requested = [call.args[0].full_url for call in urlopen.call_args_list]
            self.assertEqual(requested, urls)
            self.assertTrue(
                requested[2].startswith(
                    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param="
                )
            )

    def test_tencent_all_hosts_fail_raises_without_data(self):
        with (
            patch.object(feeds, "urlopen", side_effect=http_error("https://x", 503)),
            patch.object(feeds.time, "sleep"),
            fake_tdx(),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                feeds.tencent("518880")
            message = str(ctx.exception)
            for host in ("web.ifzq.gtimg.cn", "ifzq.gtimg.cn", "proxy.finance.qq.com"):
                self.assertIn(host, message)
            self.assertIn("HTTPError HTTP 503", message)

    def test_minutes_falls_back_to_proxy_host_and_preserves_parse(self):
        urls = [
            f"{base}/appstock/app/minute/query?code=sh510300"
            for base in feeds.TENCENT_BASES
        ]
        with (
            patch.object(feeds, "urlopen") as urlopen,
            patch.object(feeds.time, "sleep"),
        ):
            urlopen.side_effect = [
                http_error(urls[0], 503),
                http_error(urls[1], 503),
                FakeResponse(minute_payload()),
            ]
            result = feeds.minutes("510300", "2026-12-16")
            self.assertEqual(
                result,
                {"0930": (4.045, 8709100.0), "0931": (4.05, 900.0)},
            )
            requested = [call.args[0].full_url for call in urlopen.call_args_list]
            self.assertEqual(requested, urls)
            self.assertTrue(
                requested[2].startswith(
                    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query?code="
                )
            )

    def test_minutes_rejects_wrong_day_without_fabricating_data(self):
        with (
            patch.object(feeds, "urlopen", return_value=FakeResponse(minute_payload("20261215"))),
            patch.object(feeds.time, "sleep"),
            fake_tdx(),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                feeds.minutes("510300", "2026-12-16")
            message = str(ctx.exception)
            self.assertIn("行情缺失", message)
            self.assertIn("非当日分时行情", message)


class DomesticWindowTests(unittest.TestCase):
    day = "2026-12-16"
    symbol = "510300"

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tencent,sina,tdx"}))

    def test_auction_needs_valid_exchange_timestamp_and_records_it(self):
        fields = [""] * 31
        fields[2], fields[3], fields[5], fields[6] = self.symbol, "1.9", "1.9", "500"
        for time in ("092599", "092A00", "093000", "092459", "092503"):
            fields[30] = "20261216" + time
            raw = 'v_sh510300="' + "~".join(fields) + '";'
            with self.subTest(time=time), patch("urllib.request.urlopen", return_value=FakeResponse(raw)):
                prints = data.opening_prints(self.day, [self.symbol])
                if time == "092503":
                    self.assertEqual(prints[self.symbol], (1.9, 50000))
                    self.assertEqual(prints.timestamps[self.symbol], fields[30])
                else:
                    self.assertFalse(prints)

    def test_lagging_endpoint_retries_same_provider_without_splicing_bars(self):
        def quote(rows):
            return json.dumps({"data": {"sh510300": {"data": {"date": "20261216", "data": rows}}}})

        with (
            patch.object(feeds, "_fetch_single", side_effect=[
                quote(["0931 3.9 12"]), quote(["0931 4.1 5", "0932 4.2 8"]),
            ]) as request,
            patch.object(feeds, "_tdx_minutes") as tdx,
        ):
            tape = feeds.minutes(self.symbol, self.day, "0932")
        self.assertEqual(tape.source, "tencent")
        self.assertEqual(tape, {"0931": (4.1, 500), "0932": (4.2, 300)})
        self.assertEqual(request.call_count, 2)
        tdx.assert_not_called()

    def test_minute_preference_is_independent_and_last_accepted_window_wins(self):
        full = {k: (4., 100) for k in feeds.SESSION_MINUTES}
        with (
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx,sina,tencent",
                                    feeds.MINUTE_ORDER_ENV: "tencent,tdx,sina"}),
            patch.object(feeds, "_tdx_minutes", return_value=full) as tdx,
            patch.object(feeds, "_tencent_minutes", return_value=full) as qq,
        ):
            def read(stamp, **prior):
                return data.minute_tapes(self.day, {self.symbol}, stamp, prior=prior)[self.symbol].source

            self.assertEqual(feeds.source_order(), ("tdx", "sina", "tencent"))
            self.assertEqual(read("0932"), "tencent")
            tdx.assert_not_called()
            opening = {"evidence": {self.symbol: {"source": "tdx"}}}
            tdx.side_effect = TimeoutError()
            self.assertEqual(read("1032", open=opening), "tencent")
            tdx.side_effect = None
            follow = {"evidence": {self.symbol: {"source": "tencent"}}}
            self.assertEqual(read("1500", open=opening, followup=follow), "tencent")
            tdx.assert_called_once()
            follow["revised"] = True
            self.assertEqual(read("1500", open=opening, followup=follow), "tdx")
            with patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx"}):
                self.assertEqual(read("1500", followup=follow), "tdx")
            self.assertEqual(qq.call_count, 3)

    def test_tdx_timeout_keeps_full_day_fallback_across_windows(self):
        full = {t: (4, 100) for t in feeds.SESSION_MINUTES}
        with (
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx,sina,tencent"}),
            patch.object(feeds, "_tdx_minutes", side_effect=[TimeoutError(), full]) as tdx,
            patch.object(feeds, "_tencent_minutes", return_value=full) as tencent,
            patch.object(feeds, "_sina_minutes_source", return_value={k: v for k, v in full.items() if k != "1458"}),
        ):
            opening = data.minute_tapes(self.day, {self.symbol}, "0932")[self.symbol]
            self.assertEqual(opening.source, "tencent")
            prior = {"open": {"evidence": {self.symbol: {"source": opening.source, "bars": opening}}}}
            close = data.minute_tapes(self.day, {self.symbol}, "1500", prior=prior)[self.symbol]
            self.assertEqual(close.source, opening.source)
            self.assertEqual(len(close), 240)
            tdx.assert_called_once()
            tencent.side_effect = TimeoutError()
            changed = data.minute_tapes(self.day, {self.symbol}, "1500", prior=prior)
            self.assertEqual(scheduler.minute_revisions(prior, changed)[0]["source"], "tdx")

    def test_rejected_source_and_selected_fallback_are_logged_without_credentials(self):
        rows = {"0931": (4., 100), "0932": (4., 100)}
        with (
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx,tencent"}),
            patch.object(feeds, "_tdx_minutes", side_effect=TimeoutError("timeout token=hidden_value")),
            patch.object(feeds, "_tencent_minutes", return_value=rows),
            self.assertLogs("ai_invest.dbp", level="INFO") as logs,
        ):
            self.assertEqual(feeds.minutes(self.symbol, self.day, "0932").source, "tencent")
        rejected, chosen = [json.loads(record.getMessage()) for record in logs.records]
        self.assertEqual((rejected["event"], rejected["source"]), ("market_source_rejected", "tdx"))
        self.assertIn("TimeoutError", rejected["reason"])
        self.assertEqual((chosen["event"], chosen["source"]), ("market_fallback", "tencent"))
        self.assertIn(self.symbol, chosen["request"])
        self.assertIn("0932", chosen["request"])
        self.assertNotIn("hidden_value", str(logs.output))

    def test_keyword_only_cutoff_reaches_adapter_and_cash_never_fetches(self):
        def adapter(symbol, day, *, cutoff):
            self.assertEqual((symbol, day, cutoff), (self.symbol, self.day, "0932"))
            return {"0931": (4, 100), "0932": (4, 0), "0933": (3, 0)}

        with (
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx"}),
            fake_tdx(minutes=adapter),
        ):
            bars = data.minute_tapes(self.day, [self.symbol], "0932")
            self.assertEqual(bars[self.symbol], {"0931": (4, 100), "0932": (4, 0)})
        with patch.object(feeds, "parallel", side_effect=AssertionError("no positions")):
            self.assertEqual(data.minute_tapes(self.day, set(), "0932"), {})

    def test_zero_volume_price_change_triggers_fallback_and_never_marks_a_dip(self):
        bogus = {"0931": (4, 100), "0932": (3.5, 0)}
        good = {"0931": (4, 100), "0932": (4, 0)}
        with (
            patch.object(feeds, "_tencent_minutes", return_value=bogus),
            patch.object(feeds, "_sina_minutes_source", return_value=good) as backup,
            patch.object(feeds, "_tdx_minutes", return_value=bogus),
        ):
            self.assertEqual(data.minute_tapes(self.day, [self.symbol], "0932")[self.symbol], good)
            backup.return_value = bogus
            with self.assertRaisesRegex(RuntimeError, "0932 零量异价"):
                data.minute_tapes(self.day, [self.symbol], "0932")
        with patch.object(feeds, "minutes", return_value=bogus), self.assertRaisesRegex(ValueError, "零量异价"):
            data.minute_tapes(self.day, [self.symbol], "0932")

    def test_stale_tencent_and_gapped_sina_switch_to_complete_tdx(self):
        rows = [
            {"day": self.day + " " + stamp, "close": 4.01, "volume": 100}
            for stamp in ("09:31:00", "15:00:00")
        ]
        full = {"0931": (4.05, 800), "0932": (4.05, 0), "0933": (4.08, 1000)}
        with (
            patch.object(feeds, "_tencent_minutes", return_value={"0931": (4.05, 100)}),
            patch.object(feeds, "fetch", return_value=json.dumps(rows)) as sina,
            patch.object(feeds, "_tdx_minutes", return_value=full) as tdx,
        ):
            bars = data.minute_tapes(self.day, [self.symbol], "0932")[self.symbol]
        sina.assert_called_once()
        tdx.assert_called_once_with(self.symbol, self.day, "0932")
        self.assertEqual(bars, {"0931": (4.05, 800), "0932": (4.05, 0)})

    def test_no_source_can_supply_the_required_session(self):
        incomplete = {key: (4.05, 100) for key in feeds.SESSION_MINUTES if key != "1301"}
        rows = [
            {"day": self.day + " " + stamp, "close": 4.01, "volume": 100}
            for stamp in ("09:31:00", "15:00:00")
        ]
        with (
            patch.object(feeds, "_tencent_minutes", return_value=incomplete),
            patch.object(feeds, "fetch", return_value=json.dumps(rows)),
            patch.object(feeds, "_tdx_minutes", return_value=incomplete),
            self.assertRaisesRegex(RuntimeError, r"tencent: .*1301.*sina: .*0932.*tdx: .*1301"),
        ):
            data.minute_tapes(self.day, [self.symbol], "1500")

    def test_malformed_price_or_volume_cannot_pass_as_an_observed_bar(self):
        for row in ((float("nan"), 100), (1, -1), (1, 0.5)):
            with (
                self.subTest(row=row),
                patch.object(feeds, "_tencent_minutes", return_value={"0931": row}),
                patch.object(feeds, "_sina_minutes_source", return_value={"0931": row}),
                patch.object(feeds, "_tdx_minutes", return_value={"0931": row}),
                self.assertRaises(RuntimeError),
            ):
                data.minute_tapes(self.day, [self.symbol], "0931")

    def test_preopen_requires_intermediate_days_for_both_daily_series(self):
        required = ("2026-12-14", "2026-12-15", self.day)
        valid = {**tdx_daily_rows(), **dict.fromkeys(required, (4.0, 4.1, 500))}
        gap = valid.copy()
        del gap[required[1]]
        with (
            patch.object(feeds, "POOL", (self.symbol,)),
            patch.object(feeds, "_tencent_daily", return_value=gap),
            patch.object(feeds, "_sina_daily_source", return_value=valid) as backup,
        ):
            rows = feeds.domestic(required_days=required)
        self.assertEqual({c.args for c in backup.call_args_list}, {(self.symbol, ""), (self.symbol, "qfq")})
        self.assertEqual(rows, {(self.symbol, ""): valid, (self.symbol, "qfq"): valid})

    def test_close_retries_stale_and_untraded_daily_rows(self):
        stale = tdx_daily_rows()
        untraded = {**stale, self.day: (4.0, 4.0, 0)}
        valid = {**stale, self.day: (4.01, 4.1, 500)}
        with (
            patch.object(data, "POOL", (self.symbol,)),
            patch.object(feeds, "_tencent_daily", return_value=stale),
            patch.object(feeds, "_sina_daily_source", return_value=untraded),
            patch.object(feeds, "_tdx_daily", return_value=valid) as tdx,
        ):
            self.assertEqual(data.closing(self.day), {self.symbol: 4.01})
            tdx.return_value = {**stale, self.day: (4.05, 4.0, 500)}
            with self.assertRaisesRegex(RuntimeError, "全部来源失败"):
                data.closing(self.day)

    def test_tencent_rounded_anchor_requires_independent_factor(self):
        day = "2026-12-23"
        def source(s, kind, days):
            return feeds.MarketRows({day: (4.0 if kind else 4.003, 4.02, 100)}, source="tencent")
        with patch.object(feeds, "POOL", ["510300"]), patch.object(feeds, "tencent", side_effect=source), \
             patch.object(feeds, "_sina_factors", return_value=[(day, 1., 0.)]) as factors:
            adjusted = feeds.domestic([day])["510300", "qfq"]
            self.assertEqual(adjusted.source, "tencent+sina_qfq")
            self.assertEqual(adjusted[day][0], 4.003)
            factors.return_value = [(day, 1., .003)]
            with self.assertRaises(ValueError):
                feeds.domestic([day])

    def test_raw_day_requires_separate_adjustment_evidence(self):
        raw = [[d, c, c, h, c, v] for d, (c, h, v) in tdx_daily_rows().items()]
        tencent = json.dumps({"data": {"sh510300": {"day": raw}}})

        def provider(url):
            if "fqkline" in url:
                return tencent
            if "qfq.js" in url:
                return json.dumps({"data": [factor]})
            return sina_daily_payload()

        with (
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tencent,sina"}),
            patch.object(feeds, "fetch", side_effect=provider),
        ):
            self.assertAlmostEqual(feeds.tencent(self.symbol, "")["2026-11-01"][0], 4.01)
            factor = {"d": "1900-01-01", "s": 1, "u": 0.2}
            self.assertAlmostEqual(feeds.tencent(self.symbol, "qfq")["2026-11-01"][0], 3.81)
            factor = {"d": "1900-01-01"}
            with self.assertRaisesRegex(RuntimeError, "qfqday.*复权因子缺失"):
                feeds.tencent(self.symbol, "qfq")


class SourceFallbackTests(unittest.TestCase):
    def test_tencent_then_sina_fail_falls_back_to_tdx(self):
        calls = []

        def tdx_daily(symbol, adjusted=False):
            calls.append((symbol, adjusted))
            return tdx_daily_rows()

        with (
            patch.object(feeds, "urlopen", side_effect=http_error("https://x", 503)),
            patch.object(feeds.time, "sleep"),
            fake_tdx(daily=tdx_daily),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(feeds.SOURCE_ORDER_ENV, None)
            result = feeds.tencent("518880")
        self.assertEqual(calls, [("518880", True)])
        self.assertEqual(len(result), 21)
        self.assertAlmostEqual(result["2026-11-01"][0], 4.01)
        self.assertAlmostEqual(result["2026-11-01"][1], 4.11)
        self.assertAlmostEqual(result["2026-11-01"][2], 1001.0)

    def test_source_order_env_prefers_tdx_then_falls_back_to_tencent(self):
        events = []
        rows = [
            [f"2026-11-{i:02d}", "4.0", str(4.0 + i / 100), str(4.1 + i / 100), "4.2", str(1000 + i)]
            for i in range(1, 22)
        ]
        raw = json.dumps({"data": {"sh518880": {"qfqday": rows}}})

        def tdx_daily(symbol, adjusted=False):
            events.append("tdx")
            raise RuntimeError("TDX站点失败")

        def fake_urlopen(request, timeout=None):
            events.append("tencent")
            return FakeResponse(raw)

        with (
            patch.object(feeds, "urlopen", side_effect=fake_urlopen),
            patch.object(feeds.time, "sleep"),
            fake_tdx(daily=tdx_daily),
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx,tencent,sina"}),
        ):
            result = feeds.tencent("518880")
        self.assertEqual(events, ["tdx", "tencent"])
        self.assertEqual(len(result), 21)
        self.assertAlmostEqual(result["2026-11-01"][0], 4.01)

    def test_source_order_env_falls_back_to_sina_after_tdx_and_tencent_fail(self):
        def tdx_daily(symbol, adjusted=False):
            raise RuntimeError("TDX站点失败")

        # First 3 attempts are Tencent hosts; the 4th is Sina and succeeds.
        side_effect = [
            http_error("https://web.ifzq.gtimg.cn", 503),
            http_error("https://ifzq.gtimg.cn", 502),
            http_error("https://proxy.finance.qq.com", 503),
            FakeResponse(sina_daily_payload()),
        ]
        with (
            patch.object(feeds, "urlopen", side_effect=side_effect),
            patch.object(feeds.time, "sleep"),
            fake_tdx(daily=tdx_daily),
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx,tencent,sina"}),
        ):
            result = feeds.tencent("518880", "")
        self.assertIsInstance(result, dict)
        self.assertEqual(result.source, "sina")
        self.assertEqual(len(result), 21)
        self.assertAlmostEqual(result["2026-11-01"][0], 4.01)
        self.assertAlmostEqual(result["2026-11-01"][1], 4.11)
        self.assertAlmostEqual(result["2026-11-01"][2], 1001.0)

    def test_all_sources_fail_error_includes_sources_and_hosts(self):
        def tdx_daily(symbol, adjusted=False):
            raise RuntimeError("站点1 10.1.1.1 失败; 站点2 10.1.1.2 失败")

        with (
            patch.object(feeds, "urlopen", side_effect=http_error("https://x", 503)),
            patch.object(feeds.time, "sleep"),
            fake_tdx(daily=tdx_daily),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(feeds.SOURCE_ORDER_ENV, None)
            with self.assertRaises(RuntimeError) as ctx:
                feeds.tencent("518880")
            message = str(ctx.exception)
        self.assertIn("行情缺失", message)
        for source in ("tencent", "sina", "tdx"):
            self.assertIn(source, message)
        for host in ("web.ifzq.gtimg.cn", "ifzq.gtimg.cn", "proxy.finance.qq.com", "quotes.sina.cn"):
            self.assertIn(host, message)
        self.assertIn("10.1.1.1", message)
        self.assertIn("10.1.1.2", message)

    def test_missing_tdx_module_is_treated_as_unavailable_with_error(self):
        with (
            patch.object(feeds, "urlopen", side_effect=http_error("https://x", 503)),
            patch.object(feeds.time, "sleep"),
            patch.object(
                feeds.importlib,
                "import_module",
                side_effect=ModuleNotFoundError("No module named 'tdx'"),
            ),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(feeds.SOURCE_ORDER_ENV, None)
            with self.assertRaises(RuntimeError) as ctx:
                feeds.tencent("518880")
            message = str(ctx.exception)
        self.assertIn("tdx", message)
        self.assertIn("TDX不可用", message)
        self.assertIn("ModuleNotFoundError", message)

    def test_tdx_invalid_daily_payload_fails_closed(self):
        def tdx_daily(symbol, adjusted=False):
            return {"2026-11-01": (4.0, 4.1, 1000.0)}

        with (
            patch.object(feeds, "urlopen", side_effect=http_error("https://x", 503)),
            patch.object(feeds.time, "sleep"),
            fake_tdx(daily=tdx_daily),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(feeds.SOURCE_ORDER_ENV, None)
            with self.assertRaises(RuntimeError) as ctx:
                feeds.tencent("518880")
            message = str(ctx.exception)
        self.assertIn("TDX 日线数据不足", message)

    def test_minutes_falls_back_to_tdx_after_sina_fails(self):
        calls = []

        def tdx_minutes(symbol, day):
            calls.append((symbol, day))
            return {"0930": (4.045, 8709100), "0931": (4.05, 900)}

        with (
            patch.object(feeds, "urlopen", side_effect=http_error("https://x", 503)),
            patch.object(feeds.time, "sleep"),
            fake_tdx(minutes=tdx_minutes),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(feeds.SOURCE_ORDER_ENV, None)
            result = feeds.minutes("510300", "2026-12-16")
        self.assertEqual(calls, [("510300", "2026-12-16")])
        self.assertEqual(
            result,
            {"0930": (4.045, 8709100), "0931": (4.05, 900)},
        )

    def test_minutes_source_order_env_prefers_tdx_then_tencent(self):
        events = []

        def tdx_minutes(symbol, day):
            events.append("tdx")
            raise RuntimeError("TDX分时失败")

        def fake_urlopen(request, timeout=None):
            events.append("tencent")
            return FakeResponse(minute_payload())

        with (
            patch.object(feeds, "urlopen", side_effect=fake_urlopen),
            patch.object(feeds.time, "sleep"),
            fake_tdx(minutes=tdx_minutes),
            patch.dict(os.environ, {feeds.SOURCE_ORDER_ENV: "tdx,tencent,sina"}),
        ):
            result = feeds.minutes("510300", "2026-12-16")
        self.assertEqual(events, ["tdx", "tencent"])
        self.assertEqual(
            result,
            {"0930": (4.045, 8709100.0), "0931": (4.05, 900.0)},
        )

    def test_minutes_all_sources_fail_includes_all_errors(self):
        with (
            patch.object(feeds, "urlopen", side_effect=http_error("https://x", 503)),
            patch.object(feeds.time, "sleep"),
            fake_tdx(minutes=_raise("TDX分时站点全失败")),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(feeds.SOURCE_ORDER_ENV, None)
            with self.assertRaises(RuntimeError) as ctx:
                feeds.minutes("510300", "2026-12-16")
            message = str(ctx.exception)
        for source in ("tencent", "sina", "tdx"):
            self.assertIn(source, message)
        self.assertIn("web.ifzq.gtimg.cn", message)
        self.assertIn("quotes.sina.cn", message)
        self.assertIn("TDX分时站点全失败", message)


class OverseasHolidayTests(unittest.TestCase):
    def overseas_values(self, day, latest=None, cny=None, eur="2026-11-16"):
        latest = latest or feeds.prior_us_session(day)
        cny = cny or latest
        values = {
            name: {"2026-01-02": 1.0, latest: 1.0}
            for name in feeds.OVERSEAS_EQUITY_VOL
        }
        values["CNY=X"] = {"2026-01-02": 7.0, cny: 7.0}
        values["DEXUSEU"] = {"2026-01-02": 1.0, eur: 1.1}
        return values

    def test_known_nyse_holidays_and_prior_session(self):
        from datetime import date

        def holiday(stamp):
            return date.fromisoformat(stamp) in feeds.us_holidays(int(stamp[:4]))

        self.assertTrue(holiday("2026-11-26"))  # Thanksgiving
        self.assertTrue(holiday("2026-12-25"))  # Christmas
        self.assertTrue(holiday("2026-07-03"))  # July 4 observed Friday
        self.assertTrue(holiday("2027-03-26"))  # Good Friday
        self.assertTrue(holiday("2027-06-18"))  # Juneteenth observed Friday
        self.assertEqual(feeds.prior_us_session("2026-12-16"), "2026-12-15")
        self.assertEqual(feeds.prior_us_session("2026-11-27"), "2026-11-25")
        self.assertEqual(feeds.prior_us_session("2026-12-28"), "2026-12-24")
        self.assertEqual(feeds.prior_us_session("2027-03-29"), "2027-03-25")
        self.assertEqual(feeds.prior_us_session("2027-06-21"), "2027-06-17")
        self.assertEqual(feeds.prior_us_session("2026-07-06"), "2026-07-02")
        # New Year's Day on Saturday is not observed on the preceding Friday.
        self.assertEqual(feeds.prior_us_session("2028-01-03"), "2027-12-31")

    def test_us_session_close_uses_nyse_early_closes(self):
        from datetime import time
        self.assertEqual(feeds.us_session_close("2026-12-21"), time(16, 0))
        self.assertEqual(feeds.us_session_close("2026-12-24"), time(13, 0))  # Christmas Eve
        self.assertEqual(feeds.us_session_close("2026-11-27"), time(13, 0))  # Black Friday
        self.assertEqual(feeds.us_session_close("2026-07-02"), time(16, 0))  # July 3 holiday
        self.assertEqual(feeds.us_session_close("2027-07-02"), time(16, 0))  # July 4 observed 7/5
        self.assertEqual(feeds.us_session_close("2028-07-03"), time(13, 0))  # July 4 on Tuesday
        self.assertEqual(feeds.us_session_close("2027-12-23"), time(16, 0))  # Christmas on Saturday
        for holiday in ("2026-12-25", "2026-07-03", "2027-07-05", "2027-12-24"):
            with self.subTest(holiday=holiday), self.assertRaises(ValueError):
                feeds.us_session_close(holiday)

    def test_early_closes_only_on_listed_trading_days(self):
        from datetime import date
        self.assertEqual(feeds.us_early_closes(2026), {date(2026, 11, 27), date(2026, 12, 24)})
        self.assertEqual(feeds.us_early_closes(2027), {date(2027, 11, 26)})
        self.assertEqual(feeds.us_early_closes(2028), {date(2028, 7, 3), date(2028, 11, 24)})

    def test_cboe_close_uses_unified_cash_close_plus_fifteen_minutes(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        ny = ZoneInfo("America/New_York")
        expected = {
            "2026-07-02": datetime(2026, 7, 2, 16, 15, tzinfo=ny),
            "2027-07-02": datetime(2027, 7, 2, 16, 15, tzinfo=ny),
            "2026-12-24": datetime(2026, 12, 24, 13, 15, tzinfo=ny),
            "2028-07-03": datetime(2028, 7, 3, 13, 15, tzinfo=ny),
        }
        for day, close in expected.items():
            with self.subTest(day=day):
                actual = feeds._cboe_close(day)
                self.assertEqual(actual, close)
                self.assertEqual(actual.utcoffset(), close.utcoffset())
                self.assertEqual(feeds.us_session_available(day), close)
        with self.assertRaises(ValueError):
            feeds._cboe_close("2026-07-03")

    def test_historical_unscheduled_closures_are_not_trading_days(self):
        for day in ("2001-09-11", "2012-10-29", "2012-10-30", "2018-12-05", "2025-01-09"):
            with self.subTest(day=day):
                self.assertFalse(feeds.us_trading_day(day))
        self.assertEqual(feeds.prior_us_session("2025-01-10"), "2025-01-08")
        self.assertEqual(feeds.prior_us_session("2018-12-06"), "2018-12-04")
        self.assertTrue(feeds._us_continuous({"2025-01-08": 1.0, "2025-01-10": 1.0}))

    def test_validate_overseas_accepts_prior_us_session_after_holiday(self):
        day = "2026-11-27"
        values = self.overseas_values(day, latest="2026-11-25", cny="2026-11-26")
        self.assertEqual(feeds.validate_overseas(day, values), "2026-11-25")

    def test_validate_overseas_rejects_stale_equity_session(self):
        day = "2026-11-27"
        values = self.overseas_values(day, latest="2026-11-25")
        for name in ("QQQ", "SPY", "VIX", "VXN"):
            values[name] = {"2026-11-24": 1.0}
        with self.assertRaises(ValueError) as ctx:
            feeds.validate_overseas(day, values)
        self.assertIn("2026-11-25", str(ctx.exception))

    def test_validate_overseas_cny_three_day_tolerance(self):
        day = "2026-12-16"
        values = self.overseas_values(day, latest="2026-12-15", cny="2026-12-12", eur="2026-12-04")
        feeds.validate_overseas(day, values)
        values["CNY=X"] = {"2026-12-11": 7.0}
        with self.assertRaises(ValueError):
            feeds.validate_overseas(day, values)

    def test_early_close_requires_exact_time_prior_and_same_index(self):
        with self.assertRaises(ValueError):
            feeds._cboe_close("2026-07-03")
        rows = {"2026-12-23": 17.20}
        q = dict(symbol=".VIX", code=0, type="INDEX", last_time="2026-12-24T13:15:03-0500",
                 previous_day_closing=17.20, last=17.35, change="+0.15")
        def html(**changes):
            return '"quote":{"data":[' + json.dumps(q | changes) + "]}"
        with patch.object(feeds, "cboe_history", side_effect=TimeoutError()), \
             patch.object(feeds, "_read_overseas_cache", return_value=({"VIX": rows}, {"VIX": "CBOE"})), \
             patch.object(feeds, "fetch", return_value=html()), \
             patch.object(feeds, "yahoo", side_effect=TimeoutError()):
            values, source = feeds.cboe("VIX", "2026-12-24")
            self.assertEqual(values["2026-12-24"], 17.35)
            self.assertEqual(source, "CBOE cache + CNBC")
            self.assertNotIn("2026-12-24", rows)
            for bad in (dict(last_time="2026-12-24T13:00:00-0500"),
                        dict(last_time="2026-12-24T16:15:00-0500"), dict(last_time="2026-12-24"),
                        dict(symbol=".VXN"), dict(change="NaN"), dict(previous_day_closing=17.21)):
                with patch.object(feeds, "fetch", return_value=html(**bad)), self.assertRaises(RuntimeError):
                    feeds.cboe("VIX", "2026-12-24")

    def test_cboe_filters_us_holiday_rows(self):
        raw = (
            "DATE,OPEN,HIGH,LOW,CLOSE\n"
            "11/25/2026,28,29,27,28.29\n"
            "11/26/2026,27,28,26,26.80\n"
        )
        with patch.object(feeds, "fetch", return_value=raw):
            rows, source = feeds.cboe("VIX", "2026-11-25")
        self.assertEqual(source, "CBOE")
        self.assertEqual(rows, {"2026-11-25": 28.29})

    def test_overseas_cache_accepts_holiday_last_session(self):
        from tempfile import TemporaryDirectory

        day = "2026-12-28"
        values = self.overseas_values(day, latest="2026-12-24", cny="2026-12-24", eur="2026-12-18")
        from datetime import date, timedelta
        for key in feeds.FX_LAGS:
            end = date.fromisoformat(max(values[key]))
            values[key] = {(end - timedelta(days=i)).isoformat(): 1.1 for i in range(21)}
        sources = {k: "cache-test" for k in values}
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"ETF_DBP_RUNTIME": tmp}):
            feeds._write_overseas_cache(day, values, sources)
            with patch.object(feeds, "parallel", side_effect=AssertionError("should not fetch")):
                got, got_sources = feeds.overseas(day)
            self.assertEqual(got_sources["QQQ"], "cache-test")
            self.assertEqual(got["QQQ"], values["QQQ"])

    def test_tencent_us_only_uses_yahoo_if_date_window_is_incomplete(self):
        latest = "2026-12-18"
        values = {latest: 700.}
        for _ in range(25):
            values[feeds.prior_us_session(min(values))] = 699.
        quotes = {day: (price, price, 100) for day, price in values.items()}
        with patch.object(feeds, "_tencent_daily", return_value=quotes) as cn, \
             patch.object(feeds, "yahoo", return_value=values) as backup:
            self.assertEqual(feeds.etf("SPY", latest), (values, "Tencent"))
            cn.assert_called_once_with("usSPY.AM", "qfq")
            backup.assert_not_called()
            del quotes["2026-12-17"]
            self.assertEqual(feeds.etf("SPY", latest), (values, "Yahoo"))
            backup.side_effect = TimeoutError()
            with self.assertRaisesRegex(RuntimeError, "Tencent.*Yahoo"):
                feeds.etf("SPY", latest)

    def test_sina_fx_uses_closed_days_only_and_original_lags(self):
        from datetime import date, timedelta
        day = "2026-12-21"
        dates = [str(date.fromisoformat(day)-timedelta(days=i)) for i in reversed(range(55))]
        body = "|".join(f"{d},1.2,1.1,1.4,1.25," for d in dates)
        with patch.object(feeds, "_fetch_once", return_value='var _data=("' + body + '");') as fetch:
            eur, e = feeds.currency("DEXUSEU", day)
            cny, c = feeds.currency("CNY=X", day)
        self.assertEqual((e, c), ("Sina EURUSD", "Sina USDCNY"))
        self.assertEqual(fetch.call_count, 2)
        self.assertTrue(fetch.call_args_list[0].args[0].endswith("symbol=fx_seurusd"))
        self.assertTrue(fetch.call_args_list[1].args[0].endswith("symbol=fx_susdcny"))
        self.assertNotIn(day, cny)
        self.assertEqual(feeds._fx_window(day, "DEXUSEU", eur)[1][-1], ["2026-12-11", 1.25])
        self.assertEqual(feeds._fx_window(day, "CNY=X", cny)[1][-1], ["2026-12-18", 1.25])

    def test_dexuseu_uses_ecb_after_sina_outage(self):
        values = {f"2026-11-{i:02d}": 1.1 for i in range(1, 22)}
        with patch.object(feeds, "_sina_fx", side_effect=TimeoutError), patch.object(feeds, "ecb", return_value=values) as ecb, patch.object(
            feeds, "fetch", side_effect=AssertionError("FRED should not be called")
        ):
            seq, source = feeds.currency("DEXUSEU")
        self.assertEqual(source, "ECB")
        self.assertEqual(seq, values)
        ecb.assert_called_once_with("USD")

    def test_ecb_timeout_uses_complete_xml_fixings_with_original_lags(self):
        from datetime import date, timedelta

        dates = [(date(2026, 12, 21) - timedelta(days=n)).isoformat() for n in range(35)]
        xml = '<Envelope xmlns="urn:ecb"><Cube>' + "".join(
            f'<Cube time="{stamp}"><Cube currency="USD" rate="1.25"/>'
            '<Cube currency="CNY" rate="8.75"/></Cube>' for stamp in dates
        ) + "</Cube></Envelope>"

        def load(url):
            if "www.ecb.europa.eu" in url:
                return xml
            raise TimeoutError("upstream timeout")

        with patch.object(feeds, "yahoo", side_effect=TimeoutError), patch.object(
            feeds, "_fetch_once", side_effect=load
        ) as fetch:
            eur, eur_source = feeds.currency("DEXUSEU", dates[0])
            cny, cny_source = feeds.currency("CNY=X", dates[0])
        self.assertEqual(fetch.call_count, 6)
        self.assertEqual((eur_source, cny_source), ("ECB XML", "ECB XML cross"))
        proof = feeds.fx_provenance(dates[0], {"DEXUSEU": eur, "CNY=X": cny},
                                    {"DEXUSEU": eur_source, "CNY=X": cny_source})
        self.assertEqual(proof["DEXUSEU"]["rows"][-1], [dates[10], 1.25])
        self.assertEqual(proof["CNY=X"]["rows"][-1], [dates[1], 7.0])

    def test_broken_xml_never_joins_another_providers_usd_leg(self):
        for bad in ('<Cube>', '<Cube time="2026-12-18"><Cube currency="CNY" rate="7"/></Cube>',
                    '<Cube time="2026-12-18"><Cube currency="USD" rate="0"/></Cube>'):
            with self.subTest(bad=bad), patch.object(feeds, "yahoo", side_effect=TimeoutError), \
                 patch.object(feeds, "ecb", side_effect=[{"2026-12-18": 1.1}, TimeoutError()]), \
                 patch.object(feeds, "_fetch_once", return_value=f"<root>{bad}</root>"):
                with self.assertRaisesRegex(RuntimeError, "CNY=X.*ECB XML cross"):
                    feeds.currency("CNY=X", "2026-12-21")

    def test_macro_strict_accepts_same_prior_us_session_after_holiday(self):
        from datetime import date, timedelta
        from modules.etf_workspace.dbp.strategy.macro import Overseas

        end = date(2026, 11, 25)
        days = []
        d = end - timedelta(days=400)
        while d <= end:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        series = {name: {stamp: 10.0 for stamp in days} for name in ("QQQ", "SPY", "VIX", "VIX3M", "VIX9D", "VXN", "VIX_OPTIONS", "CNY=X", "DEXUSEU")}
        series["CNY=X"] = {stamp: 7.0 for stamp in days}
        series["DEXUSEU"] = {stamp: 1.1 for stamp in days}
        for stamp in days:
            series["VXN"][stamp] = 20.0
            series["VIX_OPTIONS"][stamp] = 15.0
        context = Overseas(series).before({}, "2026-11-27", strict=True)
        self.assertEqual(context["sources"]["QQQ"], "2026-11-25")
        self.assertEqual(context["sources"]["SPY"], "2026-11-25")
        self.assertEqual(context["sources"]["term"], "2026-11-25")
        self.assertEqual(context["sources"]["ratio"], "2026-11-25")

    def test_overseas_trims_history_and_prunes_old_cache_files(self):
        from datetime import date, timedelta
        from tempfile import TemporaryDirectory

        day = "2026-12-16"
        end = date.fromisoformat(feeds.prior_us_session(day))
        days = []
        d = end - timedelta(days=700)
        while d <= end:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        values = {}
        for name in feeds.OVERSEAS_EQUITY_VOL:
            values[name] = {s: (20.0 if name == "VXN" else 1.0) for s in days}
        values["CNY=X"] = {s: 7.0 for s in days}
        values["DEXUSEU"] = {s: 1.1 for s in days}
        results = {name: (values[name], "fixture") for name in values}
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"ETF_DBP_RUNTIME": tmp}):
            cache = os.path.join(tmp, "cache")
            os.makedirs(cache)
            for i in range(20):
                Path(cache, f"overseas-2026-01-{i + 1:02d}.json").write_text("{}")
            with patch.object(feeds, "parallel", return_value=results):
                got, _ = feeds.overseas(day)
            self.assertEqual(len(got["QQQ"]), 400)
            self.assertIn("2026-12-15", got["QQQ"])
            files = sorted(os.listdir(cache))
            self.assertLessEqual(len(files), 14)
            self.assertIn(f"overseas-{day}.json", files)
            self.assertNotIn("overseas-2026-01-01.json", files)


if __name__ == "__main__":
    unittest.main()
