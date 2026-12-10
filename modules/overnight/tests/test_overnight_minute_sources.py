import copy
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch

from modules.overnight import minute_sources as ms


class MinuteSourcesTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 20, 9, 35, 25, tzinfo=ms.CN)
        self.code = "sh.600000"
        q = [""] * 60
        q[1], q[2], q[30] = "浦发银行", "600000", "20261120093524"
        rows = [[f"2026112009{m:02d}", "10", "10.1", "10.2", "9.9", "1.5", {}, "1.0"]
                for m in range(30, 36)]
        self.tx = {"data": {"sh600000": {"qt": {"sh600000": q}, "m1": rows}}}
        self.em = {"data": {"code": "600000", "market": 1, "name": "浦发银行",
                            "klines": [f"2026-11-20 09:{m:02d},10,10.1,10.2,9.9,150,150000.0"
                                       for m in range(30, 36)]}}
        sina_rows = [{"day": f"2026-11-20 09:{m:02d}:00", "open": "10", "high": "10.2",
                      "low": "9.9", "close": "10.1", "volume": "15000", "amount": "150000.0"}
                     for m in range(30, 36)]
        self.sina = ("/*<script>location.href='//sina.com';</script>*/\nvar _data=("
                     + json.dumps(sina_rows) + ");").encode()

    def test_tencent_contract(self):
        feed = ms.parse_tencent(self.tx, self.code, self.now)
        self.assertEqual(feed["source"], "tencent")
        self.assertEqual(feed["period"], 1)
        self.assertEqual(feed["adjustment"], "raw")
        self.assertEqual(feed["name"], "浦发银行")
        self.assertEqual(feed["quote_time_kind"], "provider_quote")
        self.assertEqual(feed["quote_at"], "2026-11-20T09:35:24+08:00")
        self.assertEqual(feed["fetched_at"], self.now.isoformat())
        self.assertTrue(feed["eligibility_verified"])
        self.assertFalse(feed["risk_excluded"])
        self.assertEqual(feed["bars"][0]["kind"], "opening_auction")
        self.assertEqual(feed["bars"][-1]["time"], "09:35")
        self.assertEqual(feed["bars"][0]["volume"], 150.0)
        self.assertTrue(all(bar["amount"] is None for bar in feed["bars"]))
        self.assertEqual(set(feed["bars"][0]),
                         {"day", "time", "open", "close", "high", "low",
                          "volume", "amount", "kind"})

    def test_tencent_no_quote_time_uses_bar_end_not_now(self):
        payload = copy.deepcopy(self.tx)
        payload["data"]["sh600000"]["qt"]["sh600000"][30] = ""
        feed = ms.parse_tencent(payload, self.code, self.now)
        self.assertEqual(feed["quote_time_kind"], "bar_end")
        self.assertEqual(feed["quote_at"], "2026-11-20T09:35:00+08:00")
        self.assertNotEqual(feed["quote_at"], self.now.isoformat())

    def test_tencent_without_name_forces_snapshot_verification(self):
        payload = copy.deepcopy(self.tx)
        payload["data"]["sh600000"]["qt"]["sh600000"][1] = ""
        feed = ms.parse_tencent(payload, self.code, self.now)
        self.assertEqual(feed["name"], "")
        self.assertFalse(feed["eligibility_verified"])
        self.assertIsNone(feed["risk_excluded"])

    def test_tencent_corrupt_payloads_rejected(self):
        for case in ("wrong_code", "duplicate", "bad_ohlc", "nan", "lunch", "future_quote"):
            with self.subTest(case=case):
                payload = copy.deepcopy(self.tx)
                node = payload["data"]["sh600000"]
                if case == "wrong_code":
                    node["qt"]["sh600000"][2] = "600001"
                elif case == "duplicate":
                    node["m1"][1] = node["m1"][0]
                elif case == "bad_ohlc":
                    node["m1"][0][3] = "9"
                elif case == "nan":
                    node["m1"][0][5] = "nan"
                elif case == "lunch":
                    node["m1"] = [["202611201200", "10", "10", "10", "10", "1", {}, "1"]]
                elif case == "future_quote":
                    node["qt"]["sh600000"][30] = "20261120093600"
                with self.assertRaises(ValueError):
                    ms.parse_tencent(payload, self.code, self.now)

    def test_eastmoney_contract(self):
        feed = ms.parse_eastmoney(self.em, self.code, self.now)
        self.assertEqual(feed["source"], "eastmoney")
        self.assertEqual(feed["quote_time_kind"], "bar_end")
        self.assertEqual(feed["quote_at"], "2026-11-20T09:35:00+08:00")
        self.assertEqual(feed["name"], "浦发银行")
        self.assertFalse(feed["risk_excluded"])
        self.assertEqual(feed["bars"][0]["volume"], 15000.0)
        self.assertEqual(feed["bars"][0]["amount"], 150000.0)
        self.assertEqual(feed["bars"][0]["open"], 10.0)
        self.assertEqual(feed["bars"][0]["close"], 10.1)

    def test_eastmoney_identity_and_no_name(self):
        for case in ("wrong_code", "wrong_market", "no_name"):
            with self.subTest(case=case):
                payload = copy.deepcopy(self.em)
                if case == "wrong_code":
                    payload["data"]["code"] = "600001"
                elif case == "wrong_market":
                    payload["data"]["market"] = 0
                else:
                    payload["data"].pop("name")
                if case == "no_name":
                    feed = ms.parse_eastmoney(payload, self.code, self.now)
                    self.assertEqual(feed["name"], "")
                    self.assertFalse(feed["eligibility_verified"])
                    self.assertIsNone(feed["risk_excluded"])
                else:
                    with self.assertRaises(ValueError):
                        ms.parse_eastmoney(payload, self.code, self.now)

    def test_eastmoney_corrupt_and_older_day_rejected_or_skipped(self):
        for case in ("duplicate", "bad_ohlc", "inf", "lunch"):
            with self.subTest(case=case):
                payload = copy.deepcopy(self.em)
                klines = payload["data"]["klines"]
                if case == "duplicate":
                    klines[1] = klines[0]
                elif case == "bad_ohlc":
                    klines[0] = "2026-11-20 09:30,10,10.1,9,9.9,150,150000.0"
                elif case == "inf":
                    klines[0] = "2026-11-20 09:30,10,10.1,inf,9.9,150,150000.0"
                else:
                    klines[0] = "2026-11-20 12:00,10,10.1,10.2,9.9,150,150000.0"
                with self.assertRaises(ValueError):
                    ms.parse_eastmoney(payload, self.code, self.now)
        payload = copy.deepcopy(self.em)
        payload["data"]["klines"].insert(0, "2026-11-19 09:31,0,10,10,10,100,1000")
        self.assertEqual(len(ms.parse_eastmoney(payload, self.code, self.now)["bars"]), 6)

    def test_sina_scale1_contract(self):
        feed = ms.parse_sina(self.sina, self.code, self.now)
        self.assertEqual(feed["source"], "sina")
        self.assertEqual(feed["quote_time_kind"], "bar_end")
        self.assertEqual(feed["name"], "")
        self.assertFalse(feed["eligibility_verified"])
        self.assertIsNone(feed["risk_excluded"])
        self.assertEqual(feed["bars"][0]["volume"], 15000.0)  # 已是股，不能再乘 100
        self.assertEqual(feed["bars"][0]["amount"], 150000.0)
        self.assertEqual(feed["bars"][0]["high"], 10.2)
        self.assertEqual(feed["bars"][0]["low"], 9.9)
        self.assertTrue(ms.sina_status()["available"])
        self.assertIn("sina", ms.available_sources())

    def test_sina_bad_jsonp_and_fields_rejected(self):
        for case in ("junk", "missing_field", "nan", "wrong_order"):
            with self.subTest(case=case):
                if case == "junk":
                    payload = b"not jsonp at all"
                else:
                    rows = json.loads(self.sina.split(b"(", 1)[1].rsplit(b")", 1)[0])
                    if case == "missing_field":
                        rows[0].pop("amount")
                    elif case == "nan":
                        rows[0]["close"] = "nan"
                    else:
                        rows[0]["day"] = "2026-11-20 12:00:00"
                    payload = ("var _data=(" + json.dumps(rows) + ")").encode()
                with self.assertRaises(ValueError):
                    ms.parse_sina(payload, self.code, self.now)

    def test_grace_period_excludes_unfinished_minute_without_filling(self):
        now = datetime(2026, 11, 20, 9, 35, 10, tzinfo=ms.CN)
        payload = copy.deepcopy(self.tx)
        payload["data"]["sh600000"]["qt"]["sh600000"][30] = "20261120093500"
        feed = ms.parse_tencent(payload, self.code, now)
        self.assertEqual(feed["bars"][-1]["time"], "09:34")
        self.assertNotIn("09:35", [bar["time"] for bar in feed["bars"]])

    def test_all_sources_reject_mainboard_out_of_scope_code(self):
        for source in ms.available_sources():
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    ms.fetch_source(source, "sh.688001", self.now, transport=self.fail_transport)

    def fail_transport(self, *args, **kwargs):
        self.fail("不应发起请求")

    def test_fetch_source_injectable_transport_is_called_once(self):
        cases = {"tencent": (self.tx, "param=sh600000%2Cm1%2C%2C320"),
                 "eastmoney": (self.em, "klt=1"),
                 "sina": (self.sina, "scale=1")}
        for source, (payload, fragment) in cases.items():
            with self.subTest(source=source):
                calls = []

                def transport(url, headers=None, timeout=None, max_bytes=None):
                    calls.append((url, headers, timeout, max_bytes))
                    return json.dumps(payload).encode() if source != "sina" else payload

                feed = ms.fetch_source(source, self.code, self.now, transport=transport)
                self.assertEqual(feed["source"], source)
                self.assertIn(fragment, calls[0][0])
                self.assertEqual(calls[0][2], 5)
                self.assertEqual(calls[0][3], 1_000_000)
                self.assertEqual(len(calls), 1)  # 无重试、无多源切换

    def test_http_get_enforces_limits(self):
        with self.assertRaises(ValueError):
            ms._http_get("https://example.invalid", timeout=6)
        with patch.object(ms, "urlopen") as opener:
            opener.return_value.__enter__.return_value.read.return_value = b"x" * 1_000_001
            with self.assertRaises(ValueError):
                ms._http_get("https://example.invalid")
        with patch.object(ms, "urlopen") as opener:
            opener.return_value.__enter__.return_value.read.return_value = b"{}"
            self.assertEqual(ms._http_get("https://example.invalid"), b"{}")

    def test_auction_bar_only_at_0930(self):
        for parse, payload in ((ms.parse_tencent, self.tx), (ms.parse_eastmoney, self.em),
                               (ms.parse_sina, self.sina)):
            with self.subTest(parse=parse.__name__):
                feed = parse(payload, self.code, self.now)
                kinds = [bar["kind"] for bar in feed["bars"]]
                self.assertEqual(kinds[0], "opening_auction")
                self.assertEqual(set(kinds[1:]), {"continuous"})


if __name__ == "__main__":
    unittest.main()


class MinuteCompletionBoundaryTests(unittest.TestCase):
    def test_forming_next_minute_is_ignored_and_bool_numbers_are_invalid(self):
        from modules.overnight import minute_sources as source
        now=datetime(2026,11,20,9,35,25,tzinfo=source.CN)
        payload={'data':{'code':'600000','market':1,'name':'浦发银行','klines':[
            '2026-11-20 09:35,10,10,10,10,100,100000',
            '2026-11-20 09:36,10,10,10,10,100,100000']}}
        feed=source.parse_eastmoney(payload,'sh.600000',now)
        self.assertEqual([b['time'] for b in feed['bars']],['09:35'])
        with self.assertRaises(ValueError):source._number(True)
