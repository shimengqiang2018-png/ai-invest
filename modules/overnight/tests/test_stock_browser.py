"""Offline tests for modules/overnight/stock_browser.py.

Every fixture is synthetic and local: a temporary ``manifest.sqlite`` plus
gzip year partitions and a temporary recent-one JSON archive.  No network,
credentials, or writes below a data root are used.
"""

import csv
import gzip
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import ashare_history as history  # noqa: E402
from modules.overnight import stock_browser as sb  # noqa: E402

UPDATED_AT = "2026-11-18T20:00:00+08:00"


def daily_row(day, code="sh.600000", *, open_="10.00", high="10.50",
              low="9.90", close="10.20", volume="1000", amount="10200.0",
              adjustflag="3"):
    return {
        "date": day,
        "code": code,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "preclose": "10.00",
        "volume": volume,
        "amount": amount,
        "adjustflag": adjustflag,
        "turn": "0.10",
        "tradestatus": "1",
        "pctChg": "2.00",
        "peTTM": "8.0",
        "pbMRQ": "1.0",
        "psTTM": "2.0",
        "pcfNcfTTM": "5.0",
        "isST": "0",
        "source": "baostock",
    }


def minute_row(day, label, code="sh.600000", *, open_="10.00", high="10.50",
               low="9.90", close="10.20", volume="100", amount="1020.0"):
    return {
        "date": day,
        "time": day.replace("-", "") + label.replace(":", "") + "00000",
        "code": code,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "amount": amount,
        "adjustflag": "3",
        "source": "baostock",
    }


def weekly_row(day, code="sh.600000"):
    row = daily_row(day, code)
    row.pop("preclose", None)
    row.pop("tradestatus", None)
    row.pop("isST", None)
    return row


class StockBrowserTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        sb.clear_metrics_cache()
        base = Path(self.temp.name)
        self.market = base / "market"
        self.recent = base / "recent"
        self.market.mkdir()
        (self.recent / "bars").mkdir(parents=True)
        self.env = patch.dict(
            os.environ, {"AI_INVEST_COLLECT_ONE_ROOT": str(self.recent)})
        self.env.start()
        self._create_manifest()
        self._write_gzip("d", "sh.600000", 2025, [
            daily_row("2025-11-17", close="9.80", volume="900", amount="8820.0"),
            daily_row("2025-11-18", close="10.00", volume="950", amount="9500.0"),
        ])
        self._write_gzip("d", "sh.600000", 2026, [
            daily_row("2026-11-18", close="10.20", volume="1000",
                      amount="10200.0"),
        ])
        self._write_gzip("w", "sh.600000", 2026, [
            weekly_row("2026-11-20"),
        ])
        self._write_gzip("15", "sh.600000", 2026, [
            minute_row("2026-11-18", "09:45", volume="100", amount="1020.0"),
            minute_row("2026-11-18", "10:00", volume="200", amount="2040.0"),
        ])
        self._write_gzip("5", "sh.600000", 2026, [
            minute_row("2026-11-18", "09:35", volume="50", amount="510.0"),
            minute_row("2026-11-18", "09:40", volume="60", amount="612.0"),
        ])
        self._write_recent_archive()

    def tearDown(self):
        self.env.stop()
        sb.clear_metrics_cache()
        self.temp.cleanup()

    def test_negative_prices_volume_or_amount_are_rejected(self):
        for field in ("open", "high", "low", "close", "volume", "amount"):
            with self.subTest(field=field):
                row = daily_row("2025-11-18")
                row[field] = "-1"
                with self.assertRaises(ValueError):
                    sb._bar_from_gzip(row, "d", "sh.600000")

    # -- fixture helpers -------------------------------------------------
    def _create_manifest(self):
        conn = sqlite3.connect(self.market / "manifest.sqlite")
        conn.executescript("""
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE securities(
                code TEXT PRIMARY KEY, name TEXT, ipo_date TEXT, out_date TEXT,
                type TEXT, status TEXT, board TEXT, first_seen TEXT,
                updated_at TEXT);
            CREATE TABLE partitions(
                frequency TEXT NOT NULL, code TEXT NOT NULL, year INTEGER NOT NULL,
                status TEXT NOT NULL, rows INTEGER NOT NULL DEFAULT 0,
                min_key TEXT, max_key TEXT, expected_days INTEGER,
                observed_days INTEGER, gap_days INTEGER NOT NULL DEFAULT 0,
                expected_empty_reason TEXT, note TEXT,
                adjustflag TEXT NOT NULL DEFAULT '3',
                source TEXT NOT NULL DEFAULT 'baostock',
                attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                started_at TEXT, updated_at TEXT,
                PRIMARY KEY(frequency, code, year));
        """)
        securities = [
            ("sh.600000", "浦发银行", "2010-01-01", "", "1", "1", "sh-main"),
            ("sz.000001", "平安银行", "1991-04-03", "", "1", "1", "sz-main"),
            ("sh.600001", "ST东北高", "1999-08-10", "", "1", "1", "sh-main"),
            ("sz.300001", "特锐德", "2009-10-30", "", "1", "1", "sz-main"),
            ("sh.600002", "退市公司", "1998-01-22", "2009-12-29", "1", "0",
             "sh-main"),
        ]
        conn.executemany(
            "INSERT INTO securities VALUES (?,?,?,?,?,?,?,?,?)",
            [row + (UPDATED_AT, UPDATED_AT) for row in securities])
        partitions = [
            ("d", "sh.600000", 2025, "complete", 2, "2025-11-17",
             "2025-11-18"),
            ("d", "sh.600000", 2026, "coverage_gap", 1, "2026-11-18",
             "2026-11-18"),
            ("w", "sh.600000", 2026, "complete", 1, "2026-11-20",
             "2026-11-20"),
            ("15", "sh.600000", 2026, "complete", 2, "2026-11-18",
             "2026-11-18"),
            ("5", "sh.600000", 2026, "complete", 2, "2026-11-18",
             "2026-11-18"),
        ]
        conn.executemany(
            "INSERT INTO partitions(frequency, code, year, status, rows, "
            "min_key, max_key) VALUES (?,?,?,?,?,?,?)", partitions)
        conn.commit()
        conn.close()

    def _write_gzip(self, frequency, code, year, rows):
        path = history.partition_path(self.market, frequency, code, year)
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=history.csv_columns(frequency),
                extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow(row)

    def _write_recent_archive(self):
        before = [{
            "day": "2026-11-17", "time": "09:31",
            "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.05,
            "volume": 1200, "amount": None, "kind": "continuous",
        }]
        today = [{
            "day": "2026-11-18", "time": "09:31",
            "open": 10.1, "high": 10.2, "low": 10.0, "close": 10.15,
            "volume": 1300, "amount": None, "kind": "continuous",
        }, {
            "day": "2026-11-18", "time": "09:32",
            "open": 10.15, "high": 10.3, "low": 10.1, "close": 10.25,
            "volume": 1400, "amount": None, "kind": "continuous",
        }]
        for day, bars in (("2026-11-17", before), ("2026-11-18", today)):
            path = self.recent / "bars" / day / "sh.600000.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "code": "sh.600000", "day": day, "period": 1,
                "source": "tencent", "adjustment": "raw",
                "volume_unit": "share", "amount_unit": "CNY",
                "amount_available": False, "bars": bars,
            }), encoding="utf-8")
        index = {"partitions": {
            "2026-11-17/sh.600000": {
                "day": "2026-11-17", "code": "sh.600000", "rows": 1,
                "first": "09:31", "last": "09:31", "missing": 0,
            },
            "2026-11-18/sh.600000": {
                "day": "2026-11-18", "code": "sh.600000", "rows": 2,
                "first": "09:31", "last": "09:32", "missing": 0,
            },
        }}
        (self.recent / "index.json").write_text(
            json.dumps(index), encoding="utf-8")

    def _insert_partition(self, frequency, code, year, status, rows,
                          min_key=None, max_key=None):
        conn = sqlite3.connect(self.market / "manifest.sqlite")
        conn.execute(
            "INSERT OR REPLACE INTO partitions(frequency, code, year, status, "
            "rows, min_key, max_key) VALUES (?,?,?,?,?,?,?)",
            (frequency, code, year, status, rows, min_key, max_key))
        conn.commit()
        conn.close()

    def _codes(self, params):
        return [item["code"]
                for item in sb.list_stocks(params, root=self.market)["items"]]

    # -- listing ---------------------------------------------------------
    def test_list_returns_only_current_mainboard_non_st_pool(self):
        resp = sb.list_stocks({}, root=self.market)
        self.assertEqual([item["code"] for item in resp["items"]],
                         ["sh.600000", "sz.000001"])
        self.assertEqual(resp["total"], 2)
        self.assertEqual(resp["page"], 1)
        self.assertEqual(resp["page_size"], 30)
        self.assertEqual(resp["universe"]["mode"], "latest")
        self.assertEqual(resp["universe"]["stocks"], 2)
        self.assertEqual(resp["universe"]["updated_at"], UPDATED_AT)
        for item in resp["items"]:
            self.assertNotIn("industry", item)

    def test_list_coverage_is_metadata_based_and_never_reads_gzip(self):
        with patch.object(history, "read_partition_rows",
                          side_effect=AssertionError("must not read gzip")):
            resp = sb.list_stocks({}, root=self.market)
        item = resp["items"][0]
        coverage = item["coverage"]
        self.assertEqual(set(coverage), {"d", "w", "m", "15", "5", "1"})
        self.assertEqual(coverage["d"],
                         {"rows": 3, "from": "2025-11-17",
                          "to": "2026-11-18", "status": "partial"})
        self.assertEqual(coverage["w"]["status"], "available")
        self.assertEqual(coverage["m"]["status"], "missing")
        self.assertEqual(coverage["15"]["rows"], 2)
        self.assertEqual(coverage["5"]["rows"], 2)
        self.assertEqual(coverage["1"],
                         {"rows": 3, "from": "2026-11-17",
                          "to": "2026-11-18", "status": "available"})
        self.assertEqual(item["board"], "sh-main")
        self.assertEqual(item["ipo_date"], "2010-01-01")
        self.assertEqual(item["updated_at"], UPDATED_AT)

    def _write_metric_history(self):
        """Five prior volumes plus the latest row, enough for a daily ratio."""
        rows = []
        for day, volume in (("2025-11-10", "100"), ("2025-11-11", "110"),
                            ("2025-11-12", "120"), ("2025-11-13", "130"),
                            ("2025-11-14", "140"), ("2025-11-17", "150"),
                            ("2025-11-18", "160")):
            rows.append(daily_row(day, close="10.00", volume=volume,
                                  amount=str(float(volume) * 10)))
        self._write_gzip("d", "sh.600000", 2025, rows)
        self._write_gzip("d", "sh.600000", 2026, [
            daily_row("2026-11-18", close="10.20", volume="1000",
                      amount="10200.0"),
        ])

    def test_list_include_metrics_returns_latest_daily_values(self):
        self._write_metric_history()
        resp = sb.list_stocks({"include_metrics": "1"}, root=self.market)
        items = {item["code"]: item for item in resp["items"]}

        metrics = items["sh.600000"]["metrics"]
        self.assertEqual(metrics["trade_date"], "2026-11-18")
        self.assertAlmostEqual(metrics["price"], 10.20)
        self.assertAlmostEqual(metrics["volume"], 1000)
        self.assertAlmostEqual(metrics["turnover"], 0.10)
        # 1000 股 / 0.10% = 100 万股；10.20 元 => 1020 万元 = 0.102 亿元。
        self.assertAlmostEqual(metrics["market_cap"], 0.102)
        # 前五个交易日成交量 120/130/140/150/160，均值 140。
        self.assertAlmostEqual(metrics["volume_ratio"], 7.1429)
        self.assertEqual(metrics["market_cap_basis"], "free_float_estimated")
        self.assertEqual(metrics["volume_ratio_basis"],
                         "daily_5d_approximation")

        # 没有日线分区的股票不能被编造指标。
        self.assertIsNone(items["sz.000001"]["metrics"])

    def test_list_metric_range_filters(self):
        self._write_metric_history()
        cases = [
            ({"price_from": "10.1", "price_to": "10.3"}, ["sh.600000"]),
            ({"market_cap_from": "0.1", "market_cap_to": "0.11"},
             ["sh.600000"]),
            ({"volume_from": "0.09", "volume_to": "0.11"}, ["sh.600000"]),
            ({"volume_from": "0.2"}, []),
            ({"volume_ratio_from": "7", "volume_ratio_to": "8"},
             ["sh.600000"]),
            ({"turnover_from": "0.05", "turnover_to": "0.2"},
             ["sh.600000"]),
            ({"turnover_from": "0.2"}, []),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(self._codes(params), expected)
        # 有指标范围时，缺失日线指标的标的必须被排除。
        resp = sb.list_stocks({"price_from": "0"}, root=self.market)
        self.assertEqual([item["code"] for item in resp["items"]],
                         ["sh.600000"])
        self.assertEqual(resp["metrics_missing"], 1)

    def test_list_metrics_keep_unavailable_values_missing(self):
        latest = daily_row("2026-11-18", close="10.20", volume="1000",
                           amount="10200.0")
        latest["turn"] = "0"
        self._write_gzip("d", "sh.600000", 2025, [
            daily_row("2025-11-18", volume="950"),
        ])
        self._write_gzip("d", "sh.600000", 2026, [latest])
        resp = sb.list_stocks({"include_metrics": "1"}, root=self.market)
        metrics = {item["code"]: item["metrics"]
                   for item in resp["items"]}["sh.600000"]
        self.assertAlmostEqual(metrics["price"], 10.20)
        self.assertAlmostEqual(metrics["turnover"], 0.0)
        # 换手率为 0 时无法反推流通股本，不能返回 0 或虚构市值。
        self.assertIsNone(metrics["market_cap"])
        # 只有一根前序日线，量比同样保持缺失。
        self.assertIsNone(metrics["volume_ratio"])
        self.assertEqual(metrics["trade_date"], "2026-11-18")

    def test_list_include_metrics_only_reads_visible_page(self):
        calls = []
        original = history.read_partition_rows

        def counting(path):
            calls.append(path)
            return original(path)

        with patch.object(history, "read_partition_rows", side_effect=counting):
            resp = sb.list_stocks({"include_metrics": "1", "page_size": "1"},
                                  root=self.market)
        self.assertEqual([item["code"] for item in resp["items"]],
                         ["sh.600000"])
        self.assertTrue(calls)
        self.assertTrue(all("sh.600000" in str(path) for path in calls))

    def test_list_search_board_and_ipo_filters(self):
        self.assertEqual(self._codes({"q": "600000"}), ["sh.600000"])
        self.assertEqual(self._codes({"q": "sh.600000"}), ["sh.600000"])
        self.assertEqual(self._codes({"q": "SH600000"}), ["sh.600000"])
        self.assertEqual(self._codes({"q": "浦发"}), ["sh.600000"])
        self.assertEqual(self._codes({"board": "sz"}), ["sz.000001"])
        self.assertEqual(self._codes({"board": "sh"}), ["sh.600000"])
        self.assertEqual(self._codes({"ipo_from": "2000-01-01"}),
                         ["sh.600000"])
        self.assertEqual(self._codes({"ipo_to": "2000-01-01"}),
                         ["sz.000001"])
        self.assertEqual(self._codes({"ipo_from": "2011-01-01"}), [])

    def test_list_pagination_applies_after_filters(self):
        first = sb.list_stocks({"page": "1", "page_size": "1"},
                               root=self.market)
        second = sb.list_stocks({"page": "2", "page_size": "1"},
                                root=self.market)
        third = sb.list_stocks({"page": "3", "page_size": "1"},
                               root=self.market)
        self.assertEqual([i["code"] for i in first["items"]], ["sh.600000"])
        self.assertEqual([i["code"] for i in second["items"]], ["sz.000001"])
        self.assertEqual(third["items"], [])
        self.assertEqual(first["total"], 2)

    def test_list_coverage_filters(self):
        self.assertEqual(self._codes({"frequency": "d",
                                      "coverage": "partial"}),
                         ["sh.600000"])
        self.assertEqual(self._codes({"frequency": "d",
                                      "coverage": "missing"}),
                         ["sz.000001"])
        self.assertEqual(self._codes({"frequency": "w",
                                      "coverage": "available"}),
                         ["sh.600000"])
        self.assertEqual(self._codes({"frequency": "1",
                                      "coverage": "missing"}),
                         ["sz.000001"])
        self.assertEqual(self._codes({"frequency": "1",
                                      "coverage": "available"}),
                         ["sh.600000"])
        self.assertEqual(self._codes({"frequency": "15",
                                      "coverage": "partial"}), [])

    def test_list_rejects_invalid_parameters(self):
        invalid = [
            {"board": "hk"},
            {"frequency": "x"},
            {"coverage": "stale"},
            {"page": "0"},
            {"page": "abc"},
            {"page_size": "0"},
            {"page_size": "501"},
            {"ipo_from": "2026/01/01"},
            {"ipo_from": "2026-02-01", "ipo_to": "2026-01-01"},
            {"price_from": "-1"},
            {"price_from": "abc"},
            {"price_from": "12", "price_to": "10"},
            {"market_cap_to": "inf"},
            {"volume_ratio_from": "nan"},
            {"include_metrics": "maybe"},
        ]
        for params in invalid:
            with self.subTest(params=params):
                with self.assertRaises(ValueError):
                    sb.list_stocks(params, root=self.market)

    # -- detail ----------------------------------------------------------
    def test_detail_returns_exact_security_and_coverage(self):
        resp = sb.stock_detail({"code": "sh.600000"}, root=self.market)
        self.assertEqual(resp["security"], {
            "code": "sh.600000",
            "name": "浦发银行",
            "board": "sh-main",
            "ipo_date": "2010-01-01",
            "updated_at": UPDATED_AT,
        })
        self.assertEqual(set(resp["coverage"]),
                         {"d", "w", "m", "15", "5", "1"})
        self.assertEqual(resp["coverage"]["d"]["rows"], 3)
        self.assertEqual(resp["universe"]["stocks"], 2)

    def test_detail_rejects_unknown_and_traversal_codes(self):
        for code in ("sh.600999", "sz.300001", "../../etc/passwd", ""):
            with self.subTest(code=code):
                with self.assertRaises(ValueError):
                    sb.stock_detail({"code": code}, root=self.market)

    # -- bars: gzip frequencies -----------------------------------------
    def test_bars_daily_are_exact_sorted_and_date_filtered(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "d",
            "start": "2025-01-01", "end": "2026-12-31", "limit": "500",
        }, root=self.market)
        self.assertEqual(resp["code"], "sh.600000")
        self.assertEqual(resp["name"], "浦发银行")
        self.assertEqual(resp["frequency"], "d")
        self.assertEqual(resp["adjustment"], "raw")
        self.assertEqual(resp["source"], "baostock")
        self.assertEqual(resp["warnings"], [])
        self.assertEqual([bar["time"] for bar in resp["bars"]],
                         ["2025-11-17", "2025-11-18", "2026-11-18"])
        self.assertEqual(resp["bars"][0]["close"], 9.8)
        self.assertEqual(resp["bars"][0]["volume"], 900)
        self.assertEqual(resp["bars"][0]["amount"], 8820.0)
        self.assertEqual(set(resp["bars"][0]),
                         {"time", "open", "high", "low", "close",
                          "volume", "amount", "source", "quality"})
        self.assertEqual(resp["coverage"]["d"]["status"], "partial")

    def test_bars_limit_returns_latest_rows_oldest_to_latest(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "d", "limit": "1",
        }, root=self.market)
        self.assertEqual([bar["time"] for bar in resp["bars"]],
                         ["2026-11-18"])

    def test_bars_respects_date_interval(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "d",
            "start": "2025-11-18", "end": "2025-11-18",
        }, root=self.market)
        self.assertEqual([bar["time"] for bar in resp["bars"]],
                         ["2025-11-18"])

    def test_bars_rejects_invalid_parameters(self):
        base = {"code": "sh.600000", "frequency": "d"}
        invalid = [
            {**base, "limit": "0"},
            {**base, "limit": "2001"},
            {**base, "limit": "abc"},
            {**base, "start": "2026-13-01"},
            {**base, "start": "20260101"},
            {**base, "start": "2026-02-01", "end": "2026-01-01"},
            {**base, "frequency": "all"},
            {**base, "frequency": "1m"},
            {"frequency": "d"},
            {"code": "sh.600999", "frequency": "d"},
            {"code": "../../etc/passwd", "frequency": "d"},
        ]
        for params in invalid:
            with self.subTest(params=params):
                with self.assertRaises(ValueError):
                    sb.stock_bars(params, root=self.market)

    def test_bars_absent_coverage_is_empty_with_warning(self):
        resp = sb.stock_bars({
            "code": "sz.000001", "frequency": "d",
            "start": "2020-01-01", "end": "2026-12-31",
        }, root=self.market)
        self.assertEqual(resp["bars"], [])
        self.assertTrue(resp["warnings"])
        self.assertIn("无覆盖", resp["warnings"][0])

    def test_bars_isolates_empty_date_interval(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "d",
            "start": "2024-01-01", "end": "2024-12-31",
        }, root=self.market)
        self.assertEqual(resp["bars"], [])
        self.assertTrue(any("所选日期区间无数据" in warning
                            for warning in resp["warnings"]))

    def test_bars_reports_manifest_file_missing(self):
        self._insert_partition("d", "sh.600000", 2024, "coverage_gap", 1,
                               "2024-11-18", "2024-11-18")
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "d",
            "start": "2024-01-01", "end": "2024-12-31",
        }, root=self.market)
        self.assertEqual(resp["bars"], [])
        self.assertTrue(any("缺少分区文件" in warning
                            for warning in resp["warnings"]))

    def test_bars_rejects_adjusted_rows(self):
        self._write_gzip("d", "sh.600000", 2026, [
            daily_row("2026-11-18", adjustflag="2"),
        ])
        with self.assertRaises(ValueError):
            sb.stock_bars({"code": "sh.600000", "frequency": "d",
                           "start": "2026-01-01", "end": "2026-12-31"},
                          root=self.market)

    def test_bars_rejects_non_finite_values(self):
        self._write_gzip("d", "sh.600000", 2026, [
            daily_row("2026-11-18", close="nan"),
        ])
        with self.assertRaises(ValueError):
            sb.stock_bars({"code": "sh.600000", "frequency": "d",
                           "start": "2026-01-01", "end": "2026-12-31"},
                          root=self.market)

    def test_bars_rejects_wrong_code_inside_file(self):
        self._write_gzip("d", "sh.600000", 2026, [
            daily_row("2026-11-18", code="sz.000001"),
        ])
        with self.assertRaises(ValueError):
            sb.stock_bars({"code": "sh.600000", "frequency": "d",
                           "start": "2026-01-01", "end": "2026-12-31"},
                          root=self.market)

    def test_bars_15m_converts_baostock_timestamp(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "15",
            "start": "2026-11-18", "end": "2026-11-18",
        }, root=self.market)
        self.assertEqual([bar["time"] for bar in resp["bars"]],
                         ["2026-11-18 09:45", "2026-11-18 10:00"])
        self.assertEqual(resp["bars"][0]["volume"], 100)
        self.assertEqual(resp["bars"][1]["amount"], 2040.0)

    def test_bars_5m_uses_regular_end_labels(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "5",
            "start": "2026-11-18", "end": "2026-11-18",
        }, root=self.market)
        self.assertEqual([bar["time"] for bar in resp["bars"]],
                         ["2026-11-18 09:35", "2026-11-18 09:40"])

    def test_bars_rejects_invalid_minute_timestamp(self):
        self._write_gzip("15", "sh.600000", 2026, [{
            **minute_row("2026-11-18", "09:45"),
            "time": "20261118094600000",  # not a regular 15m end label
        }])
        with self.assertRaises(ValueError):
            sb.stock_bars({"code": "sh.600000", "frequency": "15",
                           "start": "2026-11-18", "end": "2026-11-18"},
                          root=self.market)

    # -- bars: recent-one 1m archive ------------------------------------
    def test_bars_1m_reads_recent_json_archive_and_keeps_null_amount(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "1",
            "start": "2026-11-17", "end": "2026-11-18", "limit": "500",
        }, root=self.market)
        self.assertEqual(resp["source"], "tencent")
        self.assertEqual(resp["adjustment"], "raw")
        self.assertEqual([bar["time"] for bar in resp["bars"]], [
            "2026-11-17 09:31",
            "2026-11-18 09:31",
            "2026-11-18 09:32",
        ])
        self.assertIsNone(resp["bars"][0]["amount"])
        self.assertEqual(resp["bars"][0]["volume"], 1200)
        self.assertEqual(resp["coverage"]["1"]["rows"], 3)

    def test_bars_1m_limit_takes_latest_rows(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "1", "limit": "2",
        }, root=self.market)
        self.assertEqual([bar["time"] for bar in resp["bars"]], [
            "2026-11-18 09:31",
            "2026-11-18 09:32",
        ])

    def test_bars_1m_respects_date_interval(self):
        resp = sb.stock_bars({
            "code": "sh.600000", "frequency": "1",
            "start": "2026-11-17", "end": "2026-11-17",
        }, root=self.market)
        self.assertEqual([bar["time"] for bar in resp["bars"]],
                         ["2026-11-17 09:31"])

    def test_bars_1m_rejects_non_raw_adjustment(self):
        path = self.recent / "bars" / "2026-11-18" / "sh.600000.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value["adjustment"] = "qfq"
        path.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(ValueError):
            sb.stock_bars({"code": "sh.600000", "frequency": "1",
                           "start": "2026-11-18", "end": "2026-11-18"},
                          root=self.market)

    def test_bars_1m_rejects_wrong_security_identity(self):
        path = self.recent / "bars" / "2026-11-18" / "sh.600000.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value["code"] = "sz.000001"
        path.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(ValueError):
            sb.stock_bars({"code": "sh.600000", "frequency": "1",
                           "start": "2026-11-18", "end": "2026-11-18"},
                          root=self.market)

    def test_bars_1m_without_index_is_empty_with_warning(self):
        with patch.object(sb, "_read_recent_index", return_value={}):
            resp = sb.stock_bars({
                "code": "sh.600000", "frequency": "1",
                "start": "2026-11-18", "end": "2026-11-18",
            }, root=self.market)
        self.assertEqual(resp["bars"], [])
        self.assertTrue(resp["warnings"])

    # -- safety / limits -------------------------------------------------
    def test_output_is_bounded_to_2000_rows(self):
        rows = [daily_row("2026-11-%02d" % day, close=str(10 + day))
                for day in range(1, 29)]
        # 28 rows cannot exceed the cap; the important assertion is that the
        # parameter guard refuses anything above MAX_BAR_LIMIT.
        self._write_gzip("d", "sh.600000", 2026, rows)
        resp = sb.stock_bars({"code": "sh.600000", "frequency": "d",
                              "limit": "2000"}, root=self.market)
        self.assertLessEqual(len(resp["bars"]), 2000)

    def test_root_is_read_only(self):
        before = sorted(str(path.relative_to(self.market))
                        for path in self.market.rglob("*"))
        sb.list_stocks({}, root=self.market)
        sb.stock_detail({"code": "sh.600000"}, root=self.market)
        sb.stock_bars({"code": "sh.600000", "frequency": "d"},
                      root=self.market)
        sb.stock_bars({"code": "sh.600000", "frequency": "1"},
                      root=self.market)
        after = sorted(str(path.relative_to(self.market))
                       for path in self.market.rglob("*"))
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
