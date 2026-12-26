"""Unit tests for the multi-station TDX adapter. No real network or sockets."""

import json
import math
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

from modules.etf_workspace.dbp.strategy import tdx

HOST = "probe-host"


class FakeResponse:
    def __init__(self, body):
        self.body = body.encode() if isinstance(body, str) else body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def daily_bars(count=25, start=date(2026, 11, 1), base=4.0):
    rows = []
    for i in range(count):
        day = start + timedelta(days=i)
        close = round(base + i * 0.01, 4)
        high = round(close + 0.05, 4)
        rows.append(
            {
                "datetime": datetime.combine(day, datetime.min.time()),
                "open": close,
                "close": close,
                "high": high,
                "low": round(close - 0.05, 4),
                "vol": 1000000.0 + i,
                "amount": 4000000.0,
            }
        )
    return rows


def tick_bars(count=240, base=4.0):
    return [
        {
            "price": round(base + (i % 17) * 0.001, 4),
            "avg": base,
            "vol": 100 + i,
        }
        for i in range(count)
    ]


class FakeClient:
    """Fake QuotationClient driven by per-host specifications."""

    def __init__(self, script, *args, **kwargs):
        self.script = script
        self.kwargs = kwargs
        self.spec = {}
        self.ip = None
        self.connected = False
        self.busy = False
        self.decimal_map = {}
        self._port = 7709
        script.clients.append(self)

    def _record(self, *items):
        with self.script.lock:
            self.script.records.append(items)

    def connect(self, ip=None, port=None, time_out=None, **kwargs):
        self._record("connect", ip, getattr(self, "_port", None), time_out)
        self.spec = self.script.specs.get(ip)
        if self.spec is None:
            raise RuntimeError(f"unconfigured fake host {ip}")
        error = self.spec.get("connect_error")
        if error:
            raise error if isinstance(error, Exception) else RuntimeError(str(error))
        self.connected = True
        self.ip = ip
        return self

    def login(self):
        self._record("login", self.ip)
        error = self.spec.get("login_error")
        if error:
            raise error if isinstance(error, Exception) else RuntimeError(str(error))
        return not self.spec.get("login_fail")

    def disconnect(self):
        self._record("disconnect", self.ip)
        self.connected = False

    def _enter(self):
        if self.busy:
            with self.script.lock:
                self.script.overlaps += 1
        self.busy = True

    def _leave(self):
        self.busy = False

    def _resolve(self, key, *args):
        value = self.spec.get(key)
        if callable(value):
            value = value(*args)
        if isinstance(value, type) and issubclass(value, Exception):
            raise value()
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise RuntimeError(f"fake {key} response missing")
        return value

    def get_kline(self, market, code, period, start=0, count=800, times=1, adjust=None):
        self._record(
            "kline",
            self.ip,
            code,
            getattr(period, "name", period),
            adjust,
            dict(self.decimal_map),
        )
        self._enter()
        try:
            delay = self.spec.get("delay")
            if delay:
                time.sleep(delay)
            return self._resolve("kline", market, code, period, count, adjust)
        finally:
            self._leave()

    def get_tick_chart(self, market, code, day=None, start=0, count=0xBA00):
        self._record(
            "tick",
            self.ip,
            code,
            day,
            getattr(getattr(market, "value", market), "__str__", lambda: market)(),
            dict(self.decimal_map),
        )
        self._enter()
        try:
            delay = self.spec.get("delay")
            if delay:
                time.sleep(delay)
            key = "tick" if day is not None else "tick_live"
            return self._resolve(key, market, code, day)
        finally:
            self._leave()

    def call(self, parser):
        name = type(parser).__name__
        self._record("call", self.ip, name)
        if name == "XDXR":
            return self._resolve("xdxr", parser)
        raise RuntimeError(f"unexpected parser {name}")

    # The vendored StandardClient stores its decimal map as ``_decimal_map``.
    @property
    def _decimal_map(self):
        return self.decimal_map

    @_decimal_map.setter
    def _decimal_map(self, value):
        self.decimal_map = value


class TdxTestBase(unittest.TestCase):
    def setUp(self):
        self._env_patch = patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        for key in (tdx.HOSTS_ENV, tdx.TIMEOUT_ENV, tdx.COOLDOWN_ENV):
            os.environ.pop(key, None)
        tdx.reset()

    def tearDown(self):
        tdx.reset()
        self._env_patch.stop()

    def install(self, hosts, specs, **env):
        env_values = {tdx.HOSTS_ENV: hosts}
        env_values.update(env)
        script = SimpleNamespace(
            specs=specs,
            records=[],
            overlaps=0,
            clients=[],
            lock=threading.Lock(),
        )
        env_patch = patch.dict(os.environ, env_values)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        client_patch = patch.object(
            tdx,
            "QuotationClient",
            lambda *args, **kwargs: FakeClient(script, *args, **kwargs),
        )
        client_patch.start()
        self.addCleanup(client_patch.stop)
        self.addCleanup(tdx.reset)
        tdx.reset()
        return script


class DailyMappingTests(TdxTestBase):
    def test_daily_raw_maps_dates_and_fails_over_hosts(self):
        bars = daily_bars(25)
        script = self.install(
            "h1:7709,h2:7709",
            {
                "h1": {"connect_error": OSError("connection refused")},
                "h2": {"kline": bars, "xdxr": []},
            },
        )
        result = tdx.daily("510300", False)
        self.assertEqual(len(result), 25)
        self.assertEqual(list(result)[0], "2026-11-01")
        self.assertEqual(list(result)[-1], "2026-11-25")
        self.assertEqual(result["2026-11-01"], (4.0, 4.05, 1000000.0))
        self.assertEqual(result["2026-11-25"], (4.24, 4.29, 1000024.0))
        connects = [r for r in script.records if r[0] == "connect"]
        self.assertEqual([r[1] for r in connects], ["h1", "h2"])
        self.assertEqual(connects[0][3], tdx.TIMEOUT)
        # Daily K-line always uses 3 decimal places (0.001 yuan raw units).
        kline = [r for r in script.records if r[0] == "kline"][0]
        self.assertEqual(kline[4], tdx.ADJUST.NONE)
        self.assertEqual(kline[5], {1: {"510300": 3}})

    def test_daily_validation_failure_fails_over_to_good_host(self):
        bad = daily_bars(25)
        bad[3]["high"] = bad[3]["close"] - 0.01
        script = self.install(
            "h1:7709,h2:7709",
            {"h1": {"kline": bad}, "h2": {"kline": daily_bars(25)}},
        )
        result = tdx.daily("510300", False)
        self.assertEqual(len(result), 25)
        self.assertEqual(result["2026-11-04"], (4.03, 4.08, 1000003.0))
        self.assertEqual(
            [r[1] for r in script.records if r[0] == "connect"], ["h1", "h2"]
        )

    def test_symbol_gap_does_not_disable_station_for_healthy_symbols(self):
        script = self.install("h1:7709", {
            "h1": {"kline": lambda market, code, *args: daily_bars(20 if code == "513100" else 25)}
        })
        with self.assertRaisesRegex(RuntimeError, "日线数据不足"):
            tdx.daily("513100", False)
        self.assertEqual(len(tdx.daily("510300", False)), 25)
        self.assertEqual(len([r for r in script.records if r[0] == "connect"]), 1)

    def test_daily_rejects_insufficient_rows(self):
        self.install("h1:7709", {"h1": {"kline": daily_bars(20)}})
        with self.assertRaises(RuntimeError) as ctx:
            tdx.daily("510300", False)
        message = str(ctx.exception)
        self.assertIn("h1:7709", message)
        self.assertIn("日线数据不足", message)

    def test_daily_rejects_duplicate_or_out_of_order_dates(self):
        for mutate in ("duplicate", "reverse", "future", "bad_datetime"):
            rows = daily_bars(25)
            if mutate == "duplicate":
                rows[5]["datetime"] = rows[4]["datetime"]
            elif mutate == "reverse":
                rows[5]["datetime"] = rows[2]["datetime"]
            elif mutate == "future":
                rows[-1]["datetime"] = datetime.combine(
                    date.today() + timedelta(days=5), datetime.min.time()
                )
            else:
                rows[5]["datetime"] = "not-a-date"
            with self.subTest(mutate=mutate):
                tdx.reset()
                self.install("h1:7709", {"h1": {"kline": rows}})
                with self.assertRaises(RuntimeError):
                    tdx.daily("510300", False)

    def test_daily_rejects_bad_prices_and_volume(self):
        cases = {
            "zero_close": ("close", 0.0),
            "negative_high": ("high", -1.0),
            "high_below_close": ("high", 1.0),
            "nan_close": ("close", float("nan")),
            "negative_volume": ("vol", -1.0),
            "inf_volume": ("vol", float("inf")),
        }
        for name, (field, value) in cases.items():
            rows = daily_bars(25)
            rows[7][field] = value
            with self.subTest(case=name):
                tdx.reset()
                self.install("h1:7709", {"h1": {"kline": rows}})
                with self.assertRaises(RuntimeError):
                    tdx.daily("510300", False)

    def test_daily_rejects_invalid_symbol_and_handles_quiet_etfs(self):
        with self.assertRaises(ValueError):
            tdx.daily("usQQQ")
        with self.assertRaises(ValueError):
            tdx.daily("bad")
        # SZ ETF uses market 0; SH ETF uses market 1.
        script = self.install(
            "h1:7709", {"h1": {"kline": daily_bars(25)}}
        )
        tdx.daily("159915", False)
        kline = [r for r in script.records if r[0] == "kline"][0]
        self.assertEqual(kline[1], "h1")
        self.assertEqual(kline[2], "159915")
        self.assertEqual(kline[5], {0: {"159915": 3}})


class HostHealthTests(TdxTestBase):
    def test_default_pool_reuses_reachable_host_before_another_cold_timeout(self):
        specs = {"h1": {"kline": daily_bars(21)}, "h2": {"connect_error": TimeoutError()}}
        script = self.install("", specs)
        with patch.object(tdx, "DEFAULT_HOSTS", (("h1", 7709), ("h2", 7709))):
            for symbol in ("159915", "511260"):
                tdx.daily(symbol)
        self.assertEqual([r[1] for r in script.records if r[0] == "connect"], ["h1"])

    def test_total_timeout_limits_station_attempts_and_last_connection_timeout(self):
        now = [1000.0]

        def slow_kline(*args):
            now[0] += 3
            raise TimeoutError("slow station")

        script = self.install("h1,h2,h3", {h: {"kline": slow_kline} for h in ("h1", "h2", "h3")})
        with (
            patch.object(tdx.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(tdx, "STATION_BUDGET", 5.0),
            self.assertRaisesRegex(RuntimeError, "TDX 超时"),
        ):
            tdx.daily("510300")
        connects = [(r[1], r[3]) for r in script.records if r[0] == "connect"]
        self.assertEqual(connects, [("h1", 4.0), ("h2", 2.0)])

    def test_round_robin_rotates_starting_host(self):
        script = self.install(
            "h1:7709,h2:7709,h3:7709",
            {
                "h1": {"kline": daily_bars(21)},
                "h2": {"kline": daily_bars(21)},
                "h3": {"kline": daily_bars(21)},
            },
        )
        for _ in range(4):
            self.assertEqual(len(tdx.daily("510300", False)), 21)
        connects = [r[1] for r in script.records if r[0] == "connect"]
        self.assertEqual(connects, ["h1", "h2", "h3"])
        kline_hosts = [r[1] for r in script.records if r[0] == "kline"]
        self.assertEqual(kline_hosts, ["h1", "h2", "h3", "h1"])

    def test_failed_host_cools_down_and_recovers_after_cooldown(self):
        now = [1000.0]
        script = self.install(
            "h1:7709,h2:7709",
            {
                "h1": {"kline": RuntimeError("station down")},
                "h2": {"kline": daily_bars(21)},
            },
            ETF_DBP_TDX_COOLDOWN="30",
        )
        with patch.object(tdx.time, "monotonic", side_effect=lambda: now[0]):
            self.assertEqual(len(tdx.daily("510300", False)), 21)
            hosts = [r[1] for r in script.records if r[0] == "kline"]
            self.assertEqual(hosts, ["h1", "h2"])

            # h1 is now cooling: the next call must not touch it (h2's
            # persistent connection is reused).
            self.assertEqual(len(tdx.daily("510300", False)), 21)
            hosts = [r[1] for r in script.records if r[0] == "kline"]
            self.assertEqual(hosts, ["h1", "h2", "h2"])
            connects = [r[1] for r in script.records if r[0] == "connect"]
            self.assertEqual(connects, ["h1", "h2"])

            # After the cooldown expires h1 is eligible again and succeeds.
            script.specs["h1"]["kline"] = daily_bars(21)
            now[0] += 31.0
            self.assertEqual(len(tdx.daily("510300", False)), 21)
            hosts = [r[1] for r in script.records if r[0] == "kline"]
            self.assertEqual(hosts, ["h1", "h2", "h2", "h1"])
            connects = [r[1] for r in script.records if r[0] == "connect"]
            self.assertEqual(connects, ["h1", "h2", "h1"])

    def test_all_hosts_fail_raises_runtime_error_with_host_errors(self):
        script = self.install(
            "h1:7709,h2:7719",
            {
                "h1": {"connect_error": OSError("connection refused")},
                "h2": {"kline": RuntimeError("timeout on recv")},
            },
        )
        with self.assertRaises(RuntimeError) as ctx:
            tdx.daily("510300", False)
        message = str(ctx.exception)
        self.assertIn("行情缺失", message)
        self.assertIn("TDX", message)
        self.assertIn("h1:7709", message)
        self.assertIn("ConnectionRefused", message.replace("OSError", "ConnectionRefused"))
        self.assertIn("h2:7719", message)
        self.assertIn("timeout on recv", message)
        connects = [r for r in script.records if r[0] == "connect"]
        self.assertEqual(len(connects), 2)

        # All hosts now cooling -> fail closed without new connections.
        with self.assertRaises(RuntimeError) as ctx2:
            tdx.daily("510300", False)
        message2 = str(ctx2.exception)
        self.assertIn("冷却", message2)
        self.assertIn("h1:7709", message2)
        self.assertIn("h2:7719", message2)
        connects2 = [r for r in script.records if r[0] == "connect"]
        self.assertEqual(len(connects2), 2)

    def test_hosts_and_timeout_env_override(self):
        script = self.install(
            "alpha:7709,beta:7719",
            {
                "alpha": {"login_fail": True},
                "beta": {"kline": daily_bars(21)},
            },
            ETF_DBP_TDX_TIMEOUT="1.5",
        )
        self.assertEqual(len(tdx.daily("510300", False)), 21)
        connects = [r for r in script.records if r[0] == "connect"]
        self.assertEqual([(r[1], r[2], r[3]) for r in connects], [
            ("alpha", 7709, 1.5),
            ("beta", 7719, 1.5),
        ])
        logins = [r for r in script.records if r[0] == "login"]
        self.assertEqual([r[1] for r in logins], ["alpha", "beta"])

    def test_invalid_env_configuration_fails_closed(self):
        self.install("alpha:notaport", {"alpha": {"kline": daily_bars(21)}})
        with self.assertRaises(RuntimeError):
            tdx.daily("510300", False)
        tdx.reset()
        script = self.install(
            "alpha:7709", {"alpha": {"kline": daily_bars(21)}}
        )
        os.environ[tdx.TIMEOUT_ENV] = "-1"
        with self.assertRaises(RuntimeError):
            tdx.daily("510300", False)
        self.assertEqual([r for r in script.records if r[0] == "connect"], [])


class QfqTests(TdxTestBase):
    def test_qfq_applies_tdx_xdxr_cash_and_bonus_adjustment(self):
        rows = daily_bars(25, base=10.0)
        script = self.install(
            "h1:7709",
            {
                "h1": {
                    "kline": rows,
                    "xdxr": [
                        {
                            "date": datetime(2026, 11, 10, 15, 0),
                            "name": "除权除息",
                            "fenhong": 10.0,  # 1.0 per share
                            "peigujia": 0.0,
                            "songzhuangu": 10.0,  # 1 bonus share per share
                            "peigu": 0.0,
                        }
                    ],
                }
            },
        )
        raw = tdx.daily("510300", False)
        adjusted = tdx.daily("510300", True)
        self.assertEqual(len(adjusted), 25)
        # Before ex-date: (close - 1.0) / 2; on/after ex-date: unchanged.
        self.assertEqual(adjusted["2026-11-09"], (round((raw["2026-11-09"][0] - 1.0) / 2, 4),
                                                  round((raw["2026-11-09"][1] - 1.0) / 2, 4),
                                                  1000008.0))
        self.assertEqual(adjusted["2026-11-10"], raw["2026-11-10"])
        self.assertEqual(adjusted["2026-11-25"], raw["2026-11-25"])
        self.assertNotEqual(adjusted["2026-11-01"][0], raw["2026-11-01"][0])
        self.assertTrue(any(r[0] == "call" and r[2] == "XDXR" for r in script.records))

        self.assertTrue(any(r[0] == "call" and r[2] == "XDXR" for r in script.records))

    def test_qfq_ignores_future_announced_xdxr_event(self):
        rows = daily_bars(21)
        self.install(
            "h1:7709",
            {
                "h1": {
                    "kline": rows,
                    "xdxr": [
                        {
                            "date": datetime.combine(
                                date.today() + timedelta(days=2),
                                datetime.min.time(),
                            ),
                            "name": "除权除息",
                            "fenhong": 100.0,
                            "peigujia": 0.0,
                            "songzhuangu": 0.0,
                            "peigu": 0.0,
                        }
                    ],
                }
            },
        )
        raw = tdx.daily("510300", False)
        adjusted = tdx.daily("510300", True)
        self.assertEqual(adjusted, raw)

    def test_qfq_falls_back_to_sina_factors_when_xdxr_unavailable(self):
        rows = daily_bars(21, start=date(2026, 11, 1), base=4.0)
        payload = (
            'var sh510300qfq={"total":2,"data":['
            '{"d":"2026-11-15","s":"1","u":"0.2"},'
            '{"d":"2026-11-01","s":"2","u":"0.1"}]}\n/* trailing */'
        )
        self.install(
            "h1:7709",
            {
                "h1": {
                    "kline": rows,
                    "xdxr": RuntimeError("xdxr unsupported"),
                }
            },
        )
        with patch.object(tdx, "urlopen", return_value=FakeResponse(payload)) as urlopen:
            adjusted = tdx.daily("510300", True)
        self.assertEqual(urlopen.call_count, 1)
        request = urlopen.call_args.args[0]
        self.assertIsInstance(request, Request)
        self.assertIn("finance.sina.com.cn", request.full_url)
        self.assertIn("sh510300/qfq.js", request.full_url)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], tdx.SINA_TIMEOUT)
        # Before 2026-11-15: close/2 - 0.1; on/after: close/1 - 0.2.
        self.assertEqual(adjusted["2026-11-01"][0], round(4.0 / 2 - 0.1, 4))
        self.assertEqual(adjusted["2026-11-14"][0], round(4.13 / 2 - 0.1, 4))
        self.assertEqual(adjusted["2026-11-15"][0], round(4.14 / 1 - 0.2, 4))
        self.assertEqual(adjusted["2026-11-21"][0], round(4.20 / 1 - 0.2, 4))

    def test_qfq_empty_xdxr_is_cross_checked_with_sina(self):
        rows = daily_bars(21)
        payload = json.dumps(
            {
                "total": 1,
                "data": [{"d": "2026-11-01", "s": "1", "u": "0.5"}],
            }
        )
        self.install("h1:7709", {"h1": {"kline": rows, "xdxr": []}})
        with patch.object(tdx, "urlopen", return_value=FakeResponse(payload)):
            adjusted = tdx.daily("510300", True)
        self.assertEqual(adjusted["2026-11-01"][0], round(4.0 - 0.5, 4))
        self.assertEqual(adjusted["2026-11-21"][0], round(4.20 - 0.5, 4))

    def test_qfq_unsupported_xdxr_event_falls_back_to_sina(self):
        rows = daily_bars(21)
        payload = json.dumps(
            {
                "total": 1,
                "data": [{"d": "1900-01-01", "s": "2", "u": "0"}],
            }
        )
        self.install(
            "h1:7709",
            {
                "h1": {
                    "kline": rows,
                    "xdxr": [
                        {
                            "date": datetime(2026, 11, 10, 15, 0),
                            "name": "扩缩股",
                            "suogu": 0.5,
                        }
                    ],
                }
            },
        )
        with patch.object(tdx, "urlopen", return_value=FakeResponse(payload)):
            adjusted = tdx.daily("510300", True)
        self.assertEqual(adjusted["2026-11-01"][0], round(4.0 / 2, 4))
        self.assertEqual(adjusted["2026-11-10"][0], round(4.09 / 2, 4))

    def test_qfq_never_returns_unadjusted_when_adjustment_sources_fail(self):
        self.install(
            "h1:7709",
            {
                "h1": {
                    "kline": daily_bars(21),
                    "xdxr": RuntimeError("xdxr failed"),
                }
            },
        )
        with patch.object(tdx, "urlopen", side_effect=OSError("sina down")):
            with self.assertRaises(RuntimeError) as ctx:
                tdx.daily("510300", True)
        message = str(ctx.exception)
        self.assertIn("h1:7709", message)
        self.assertIn("sina down", message)

    def test_qfq_rejects_bad_sina_factor_payload(self):
        bad_payloads = [
            "not json",
            '{"total":0,"data":[]}',
            '{"total":1,"data":[{"d":"2026-11-01","s":"0","u":"0"}]}',
            '{"total":1,"data":[{"d":"bad-date","s":"1","u":"0"}]}',
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                tdx.reset()
                self.install(
                    "h1:7709",
                    {
                        "h1": {
                            "kline": daily_bars(21),
                            "xdxr": RuntimeError("xdxr failed"),
                        }
                    },
                )
                with patch.object(
                    tdx, "urlopen", return_value=FakeResponse(payload)
                ):
                    with self.assertRaises(RuntimeError):
                        tdx.daily("510300", True)


class MinutesTests(TdxTestBase):
    def test_full_tape_requires_real_morning_close_and_redundant_lunch_marker(self):
        day = date.today()
        def bar(hm, vol=200):
            return dict(datetime=datetime.strptime(f"{day} {hm}", "%Y-%m-%d %H%M"), close=2., vol=vol)
        rows = [bar(hm) for hm in tdx.SESSION_STAMPS]
        for vol in (0, 200):
            tape = tdx._parse_minute_kline(rows[:120] + [bar("1300", vol)] + rows[120:], day, "1500")
            self.assertEqual(list(tape), list(tdx.SESSION_STAMPS))
        for extra in ([bar("1300", 100)], [bar("1300"), bar("1300")], [dict(bar("1300"), close=3.)]):
            with self.assertRaises(ValueError):
                tdx._parse_minute_kline(rows[:120] + extra + rows[120:], day, "1500")

    def test_lunch_label_does_not_poison_earlier_prefix_or_substitute_for_1130(self):
        day = date.today()
        start = datetime.combine(day, datetime.min.time()).replace(hour=9, minute=31)
        rows = [dict(datetime=start + timedelta(minutes=i), close=2., vol=100) for i in range(119)]
        rows.append(dict(datetime=start.replace(hour=13, minute=0), close=2.01, vol=200))
        self.assertEqual(len(tdx._parse_minute_kline(rows, day, "1129")), 119)
        with self.assertRaisesRegex(ValueError, "缺少 1130"):
            tdx._parse_minute_kline(rows, day, "1130")
        with self.assertRaisesRegex(ValueError, "时间异常 1300"):
            tdx._parse_minute_kline(rows, day, "1500")

    def test_cutoff_rejects_known_gap_or_zero_volume_jump_before_using_another_station(self):
        start = datetime.combine(date.today(), datetime.min.time()).replace(hour=9, minute=31)
        rows = [
            {"datetime": start + timedelta(minutes=i), "close": 4 + i / 100, "vol": 1200}
            for i in range(4)
        ]
        bad = [
            [rows[0], *rows[2:]],
            [rows[0], dict(rows[1], vol=0), *rows[2:]],
            [rows[0], dict(rows[1], vol=0.5), *rows[2:]],
        ]
        for bars in bad:
            with self.subTest(bars=bars):
                script = self.install("h1,h2", {
                    "h1": {"kline": bars, "tick": tick_bars(3, base=9)},
                    "h2": {"kline": rows},
                })
                result = tdx.minutes("510300", start.date().isoformat(), cutoff="0933")
                self.assertEqual(result, {"0931": (4, 1200), "0932": (4.01, 1200), "0933": (4.02, 1200)})
                requests = [r[:2] for r in script.records if r[0] in ("tick", "kline")]
                self.assertEqual(requests, [("kline", "h1"), ("kline", "h2")])

    def test_bounded_fetch_never_relabels_chart_data_without_timestamps(self):
        script = self.install("h1", {"h1": {"kline": [], "tick": tick_bars(3)}})
        with self.assertRaisesRegex(RuntimeError, "K线为空"):
            tdx.minutes("510300", date.today().isoformat(), cutoff="0933")
        self.assertNotIn("tick", [r[0] for r in script.records])

    def test_minutes_maps_240_bars_to_session_minutes_and_shares(self):
        day = (date.today() - timedelta(days=1)).isoformat()
        bars = tick_bars(240)
        script = self.install(
            "h1:7709",
            {"h1": {"tick": bars}},
        )
        result = tdx.minutes("510300", day)
        self.assertEqual(len(result), 240)
        keys = list(result)
        self.assertEqual(keys[0], "0931")
        self.assertEqual(keys[119], "1130")
        self.assertEqual(keys[120], "1301")
        self.assertEqual(keys[-1], "1500")
        self.assertNotIn("0930", result)
        self.assertNotIn("1131", result)
        self.assertNotIn("1300", result)
        self.assertNotIn("1501", result)
        self.assertEqual(result["0931"], (4.0, 10000))
        self.assertEqual(result[keys[119]], (round(bars[119]["price"], 4), (100 + 119) * 100))
        self.assertEqual(result["1500"], (round(bars[239]["price"], 4), (100 + 239) * 100))
        tick = [r for r in script.records if r[0] == "tick"][0]
        # ETF tick chart uses 3 decimals; volume is converted from lots to shares.
        self.assertEqual(tick[5], {1: {"510300": 3}})
        self.assertEqual(tick[3], date.fromisoformat(day))

    def test_minutes_stock_uses_two_tick_decimals(self):
        day = (date.today() - timedelta(days=1)).isoformat()
        script = self.install(
            "h1:7709",
            {"h1": {"tick": tick_bars(240, base=11.9)}},
        )
        result = tdx.minutes("000001", day)
        self.assertEqual(len(result), 240)
        tick = [r for r in script.records if r[0] == "tick"][0]
        self.assertEqual(tick[2], "000001")
        self.assertEqual(tick[5], {0: {"000001": 2}})
        self.assertAlmostEqual(result["0931"][0], 11.9)

    def test_minutes_current_day_may_be_partial(self):
        today = date.today()
        bars = tick_bars(5, base=4.05)
        self.install("h1:7709", {"h1": {"tick": bars}})
        result = tdx.minutes("510300", today.isoformat())
        self.assertEqual(list(result), ["0931", "0932", "0933", "0934", "0935"])
        self.assertEqual(result["0935"], (round(bars[4]["price"], 4), 10400))

    def test_minutes_current_day_falls_back_to_live_tick_parser(self):
        today = date.today()
        script = self.install(
            "h1:7709",
            {"h1": {"tick": [], "tick_live": tick_bars(3)}},
        )
        result = tdx.minutes("510300", today.isoformat())
        self.assertEqual(list(result), ["0931", "0932", "0933"])
        tick_days = [r[3] for r in script.records if r[0] == "tick"]
        self.assertEqual(tick_days, [today, None])

    def test_minutes_rejects_incomplete_and_empty_days(self):
        day = (date.today() - timedelta(days=1)).isoformat()
        for bars, needle in (
            ([], "分时行情为空"),
            (tick_bars(239), "不完整"),
            (tick_bars(241), "条数异常"),
        ):
            with self.subTest(count=len(bars)):
                tdx.reset()
                self.install("h1:7709", {"h1": {"tick": bars}})
                with self.assertRaises(RuntimeError) as ctx:
                    tdx.minutes("510300", day)
                message = str(ctx.exception)
                self.assertIn("h1:7709", message)
                self.assertIn(needle, message)

    def test_minutes_rejects_bad_prices_and_volumes(self):
        day = (date.today() - timedelta(days=1)).isoformat()
        cases = [
            ("price", 0.0),
            ("price", -1.0),
            ("price", float("nan")),
            ("vol", -1),
            ("vol", float("inf")),
            ("vol", 12.5),
        ]
        for field, value in cases:
            bars = tick_bars(240)
            bars[10][field] = value
            with self.subTest(field=field, value=value):
                tdx.reset()
                self.install("h1:7709", {"h1": {"tick": bars}})
                with self.assertRaises(RuntimeError):
                    tdx.minutes("510300", day)

    def test_minutes_rejects_future_and_malformed_day(self):
        future = (date.today() + timedelta(days=1)).isoformat()
        self.install("h1:7709", {"h1": {"tick": tick_bars(240)}})
        with self.assertRaises(RuntimeError):
            tdx.minutes("510300", future)
        tdx.reset()
        self.install("h1:7709", {"h1": {"tick": tick_bars(240)}})
        for bad in ("20261216", "2026-13-01", "bad"):
            with self.subTest(day=bad):
                with self.assertRaises(ValueError):
                    tdx.minutes("510300", bad)

    def test_minutes_no_data_fails_closed_with_host_error(self):
        day = (date.today() - timedelta(days=1)).isoformat()
        self.install("h1:7709", {"h1": {"tick": []}})
        with self.assertRaises(RuntimeError) as ctx:
            tdx.minutes("510300", day)
        self.assertIn("h1:7709", str(ctx.exception))
        self.assertIn("分时行情为空", str(ctx.exception))


class ThreadSafetyTests(TdxTestBase):
    def test_parallel_calls_never_share_one_tcp_client(self):
        day = (date.today() - timedelta(days=1)).isoformat()
        hosts = "h1:7709,h2:7709,h3:7709,h4:7709"
        specs = {
            host: {"tick": tick_bars(240), "delay": 0.02}
            for host in ("h1", "h2", "h3", "h4")
        }
        script = self.install(hosts, specs)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(lambda _: tdx.minutes("510300", day), range(8))
            )
        self.assertTrue(all(len(result) == 240 for result in results))
        self.assertEqual(script.overlaps, 0)
        used = {r[1] for r in script.records if r[0] == "connect"}
        self.assertTrue(used.issubset({"h1", "h2", "h3", "h4"}))
        self.assertGreaterEqual(len(used), 2)
        # Each host's persistent client is reused rather than rebuilt per call.
        self.assertLessEqual(len(script.clients), 4)


if __name__ == "__main__":
    unittest.main()
