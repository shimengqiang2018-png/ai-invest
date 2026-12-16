"""Resilience and parsing tests for live market feeds. No real network."""

import json
import ssl
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from modules.etf_workspace.dbp.strategy import feeds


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
        ):
            with self.assertRaises(RuntimeError) as ctx:
                feeds.minutes("510300", "2026-12-16")
            message = str(ctx.exception)
            self.assertIn("行情缺失", message)
            self.assertIn("非当日分时行情", message)


if __name__ == "__main__":
    unittest.main()
