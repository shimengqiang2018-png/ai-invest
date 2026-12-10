#!/usr/bin/env python3
"""Offline tests for tools/ashare_history.py.

Every test uses a fake BaoStock session: no sockets, no credentials, no
network.  Run with::

    python3 -m unittest discover -s tests -p 'test_ashare_history.py' -v
"""

import csv
import gzip
import hashlib
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import tools.ashare_history as ah  # noqa: E402

BJ = timezone(timedelta(hours=8))
HOLIDAYS = {date(2018, 1, 1)}


def weekdays(start, end, holidays=HOLIDAYS):
    result = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5 and cursor not in holidays:
            result.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return result


def daily_row(code, day, *, is_st=False, suspended=False):
    return {
        "date": day,
        "code": code,
        "open": "10.00",
        "high": "10.50",
        "low": "9.90",
        "close": "10.20",
        "preclose": "10.00",
        "volume": "100000",
        "amount": "1020000.00",
        "adjustflag": "3",
        "turn": "0.10",
        "tradestatus": "0" if suspended else "1",
        "pctChg": "1.00",
        "peTTM": "10.00",
        "pbMRQ": "1.00",
        "psTTM": "2.00",
        "pcfNcfTTM": "3.00",
        "isST": "1" if is_st else "0",
        "source": "baostock",
    }


def bar_row(code, day, *, time=None):
    row = {
        "date": day,
        "code": code,
        "open": "10.00",
        "high": "10.50",
        "low": "9.90",
        "close": "10.20",
        "volume": "1000",
        "amount": "10200.00",
        "adjustflag": "3",
        "turn": "0.10",
        "pctChg": "1.00",
        "source": "baostock",
    }
    if time is not None:
        row["time"] = time
    return row


class FakeResult:
    def __init__(self, fields, rows, error_code="0", error_msg="success"):
        self.fields = list(fields)
        self.rows = rows
        self.error_code = error_code
        self.error_msg = error_msg
        self._index = -1

    def next(self):
        self._index += 1
        return self._index < len(self.rows)

    def get_row_data(self):
        return self.rows[self._index]


class FakeLogin:
    def __init__(self, error_code="0", error_msg="success"):
        self.error_code = error_code
        self.error_msg = error_msg


class FakeAPI:
    """Minimal BaoStock-shaped API used by the downloader."""

    def __init__(self):
        self.securities = []
        self.bars = {}            # (code, frequency) -> list[dict]
        self.calendar = set()     # trading day strings
        self.kline_calls = []
        self.fail_predicates = []
        self.logins = 0
        self.logouts = 0

    # -- session ---------------------------------------------------------
    def login(self):
        self.logins += 1
        return FakeLogin()

    def logout(self):
        self.logouts += 1

    # -- reference data --------------------------------------------------
    def query_stock_basic(self, code=""):
        fields = ["code", "code_name", "ipoDate", "outDate", "type", "status"]
        rows = [
            [s["code"], s.get("name", "name"), s.get("ipo_date", ""),
             s.get("out_date", ""), s.get("type", "1"), s.get("status", "1")]
            for s in self.securities
            if not code or s["code"] == code
        ]
        return fields, rows

    def query_trade_dates(self, start, end):
        rows = []
        cursor = start
        while cursor <= end:
            rows.append([cursor.isoformat(),
                         "1" if cursor.isoformat() in self.calendar else "0"])
            cursor += timedelta(days=1)
        return rows

    # -- bars ------------------------------------------------------------
    def query_history_k_data_plus(self, code, fields, start_date, end_date,
                                  frequency, adjustflag="3"):
        if isinstance(fields, str):
            fields = fields.split(",")
        fields = list(fields)
        self.kline_calls.append({
            "code": code, "frequency": frequency, "adjustflag": adjustflag,
            "start": start_date.isoformat() if isinstance(start_date, date) else str(start_date),
            "end": end_date.isoformat() if isinstance(end_date, date) else str(end_date),
        })
        for predicate in self.fail_predicates:
            if predicate(code, frequency, self.kline_calls[-1]["start"],
                         self.kline_calls[-1]["end"]):
                raise ConnectionError(
                    "simulated EOF before response terminator")
        start = (start_date.isoformat() if isinstance(start_date, date)
                 else str(start_date)[:10])
        end = (end_date.isoformat() if isinstance(end_date, date)
               else str(end_date)[:10])
        rows = []
        for bar in self.bars.get((code, frequency), []):
            if start <= bar["date"] <= end:
                rows.append([bar.get(field, "") for field in fields])
        return fields, rows

    # -- fixtures --------------------------------------------------------
    def add_security(self, code, name="name", ipo="1998-01-01", out="",
                     type_="1", status="1"):
        self.securities.append({
            "code": code, "name": name, "ipo_date": ipo, "out_date": out,
            "type": type_, "status": status})

    def set_calendar(self, start, end, holidays=HOLIDAYS):
        self.calendar.update(weekdays(start, end, holidays))

    def set_daily(self, code, days, st_days=(), suspended_days=()):
        rows = [
            daily_row(code, day, is_st=day in st_days, suspended=day in suspended_days)
            for day in days
        ]
        self.bars[(code, "d")] = rows

    def set_bars(self, code, frequency, days):
        self.bars[(code, frequency)] = [bar_row(code, day) for day in days]

    def set_minutes(self, code, frequency, days, times=("093500000", "094000000")):
        rows = []
        for day in days:
            for time in times:
                rows.append(bar_row(code, day, time=day.replace("-", "") + time))
        self.bars[(code, frequency)] = rows


class DownloaderTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "market-history"
        self.api = FakeAPI()
        self.end = "2018-12-31"

    def tearDown(self):
        self._tmp.cleanup()

    def downloader(self, **kwargs):
        kwargs.setdefault("start", "2018-01-01")
        kwargs.setdefault("end", self.end)
        kwargs.setdefault("frequencies", ["d"])
        kwargs.setdefault("years", [2018])
        # Legacy assertions deliberately exercise the native provider paths.
        # Optimization behavior has dedicated tests below.
        kwargs.setdefault("derive_periods", False)
        kwargs.setdefault("batch_daily", False)
        kwargs.setdefault("log", lambda message: None)
        kwargs.setdefault("universe_mode", "historical")
        dl = ah.Downloader(root=self.root, api=self.api, **kwargs)
        self.addCleanup(dl.close)
        return dl

    def manifest(self):
        manifest = ah.Manifest(self.root)
        self.addCleanup(manifest.close)
        return manifest

    def partition(self, frequency, code, year):
        return self.manifest().get_partition(frequency, code, year)

    def kline_calls(self):
        return list(self.api.kline_calls)


# ---------------------------------------------------------------------------
# universe / discovery
# ---------------------------------------------------------------------------

class DiscoveryTests(DownloaderTestBase):
    def test_main_board_universe_includes_delisted_and_skips_other_boards(self):
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 5))
        self.api.add_security("sh.600000", ipo="1999-11-10")
        self.api.add_security("sh.601398", ipo="2006-10-27")
        self.api.add_security("sh.603000", ipo="2012-04-18")
        self.api.add_security("sh.605001", ipo="2020-01-02")
        self.api.add_security("sz.000001", ipo="1991-04-03")
        self.api.add_security("sz.001979", ipo="2015-12-30")
        self.api.add_security("sz.002001", ipo="2004-06-25")
        self.api.add_security("sz.003000", ipo="2020-09-01")
        self.api.add_security("sh.600001", ipo="1998-01-22",
                              out="2009-12-29", status="0")
        self.api.add_security("sz.000003", ipo="1991-07-03",
                              out="2002-06-14", status="0")
        # out of scope
        self.api.add_security("sh.688001", ipo="2019-07-22")
        self.api.add_security("sz.300001", ipo="2009-10-30")
        self.api.add_security("sh.900901", ipo="1992-02-21")
        self.api.add_security("bj.430047", ipo="2020-07-27")
        self.api.add_security("sh.000001", ipo="1991-07-15", type_="2")

        result = self.downloader(frequencies=["d"], years=[2018]).plan()
        self.assertEqual(result["securities"], 10)
        codes = {row["code"] for row in self.manifest().load_securities()}
        self.assertIn("sh.600001", codes)
        self.assertIn("sz.000003", codes)
        self.assertIn("sh.605001", codes)
        for excluded in ("sh.688001", "sz.300001", "sh.900901",
                         "bj.430047", "sh.000001"):
            self.assertNotIn(excluded, codes)

    def test_weekly_monthly_fields_exclude_daily_only_columns(self):
        for field in ("preclose", "tradestatus", "isST"):
            self.assertNotIn(field, ah.FREQ_SPEC["w"]["fields"])
            self.assertNotIn(field, ah.FREQ_SPEC["m"]["fields"])
        self.assertIn("turn", ah.FREQ_SPEC["w"]["fields"])
        self.assertIn("isST", ah.FREQ_SPEC["d"]["fields"])
        self.assertIn("tradestatus", ah.FREQ_SPEC["d"]["fields"])


# ---------------------------------------------------------------------------
# daily: historical ST, raw retention, delisted range, gaps
# ---------------------------------------------------------------------------

class DailyTests(DownloaderTestBase):
    def test_raw_keeps_st_and_suspended_rows_but_reader_filters(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        days = ["2018-01-02", "2018-01-03", "2018-01-04", "2018-01-05"]
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 5))
        self.api.set_daily(code, days, st_days={"2018-01-03"},
                           suspended_days={"2018-01-04"})
        self.downloader(end="2018-01-05").backfill()

        path = ah.partition_path(self.root, "d", code, 2018)
        raw = ah.read_partition_rows(path)
        self.assertEqual(len(raw), 4)  # raw keeps everything
        self.assertEqual(self.partition("d", code, 2018)["status"], ah.STATUS_COMPLETE)

        filtered = ah.read_bars(self.root, "d", code)
        self.assertEqual([r["date"] for r in filtered], ["2018-01-02", "2018-01-05"])
        self.assertTrue(all(r["eligibility"] == "eligible" for r in filtered))

        everything = ah.read_bars(self.root, "d", code, non_st=False)
        flags = {r["date"]: r["eligibility"] for r in everything}
        self.assertEqual(flags["2018-01-03"], "st")
        self.assertEqual(flags["2018-01-04"], "suspended")

    def test_all_fetched_rows_are_raw_adjustflag(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 5))
        self.api.set_daily(code, ["2018-01-02", "2018-01-03"])
        self.downloader(end="2018-01-03").backfill()
        self.assertTrue(self.kline_calls())
        self.assertTrue(all(call["adjustflag"] == "3" for call in self.kline_calls()))
        raw = ah.read_partition_rows(ah.partition_path(self.root, "d", code, 2018))
        self.assertTrue(all(row["adjustflag"] == "3" for row in raw))

    def test_delisted_stock_is_downloaded_until_out_date(self):
        code = "sh.600001"
        self.api.add_security(code, ipo="1998-01-22", out="2019-06-28", status="0")
        self.api.set_calendar(date(2018, 1, 1), date(2020, 12, 31))
        final_days = weekdays(date(2019, 1, 1), date(2019, 6, 28))
        self.api.set_daily(code, final_days)
        self.downloader(years=[2018, 2019, 2020], end="2020-12-31").backfill()

        record_2019 = self.partition("d", code, 2019)
        self.assertEqual(record_2019["status"], ah.STATUS_COMPLETE)
        self.assertEqual(record_2019["rows"], len(final_days))
        self.assertEqual(record_2019["max_key"], "2019-06-28")

        record_2020 = self.partition("d", code, 2020)
        self.assertEqual(record_2020["status"], ah.STATUS_EXPECTED_EMPTY)
        self.assertEqual(record_2020["expected_empty_reason"], "delisted")
        self.assertFalse(ah.partition_path(self.root, "d", code, 2020).exists())

        record_2018 = self.partition("d", code, 2018)
        self.assertEqual(record_2018["status"], ah.STATUS_GAP)
        self.assertEqual(record_2018["rows"], 0)

    def test_empty_response_is_coverage_gap_and_can_recover(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 5))
        self.downloader(end="2018-01-05").backfill()

        record = self.partition("d", code, 2018)
        self.assertEqual(record["status"], ah.STATUS_GAP)
        self.assertEqual(record["rows"], 0)
        self.assertEqual(record["gap_days"], 4)  # Jan 2-5
        self.assertFalse(ah.partition_path(self.root, "d", code, 2018).exists())

        # A second run without data must not mark it complete either.
        self.downloader(end="2018-01-05").backfill()
        self.assertEqual(self.partition("d", code, 2018)["status"], ah.STATUS_GAP)

        days = weekdays(date(2018, 1, 2), date(2018, 1, 5))
        self.api.set_daily(code, days)
        self.downloader(end="2018-01-05").backfill()
        self.assertEqual(self.partition("d", code, 2018)["status"], ah.STATUS_COMPLETE)

    def test_not_yet_listed_years_are_expected_empty(self):
        code = "sh.605001"
        self.api.add_security(code, ipo="2020-01-02")
        self.api.set_calendar(date(2018, 1, 1), date(2019, 12, 31))
        self.downloader(years=[2018, 2019], end="2019-12-31").backfill()
        for year in (2018, 2019):
            record = self.partition("d", code, year)
            self.assertEqual(record["status"], ah.STATUS_EXPECTED_EMPTY)
            self.assertEqual(record["expected_empty_reason"], "not_yet_listed")

    def test_resume_is_idempotent_and_skips_complete_partitions(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 12, 31))
        days = weekdays(date(2018, 1, 2), date(2018, 12, 31))
        self.api.set_daily(code, days)
        self.downloader().backfill()
        path = ah.partition_path(self.root, "d", code, 2018)
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        calls_before = len(self.kline_calls())

        self.downloader().backfill()
        after = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(calls_before, len(self.kline_calls()))

    def test_failed_partition_is_not_complete_and_recovers(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2019, 12, 31))
        all_days = (weekdays(date(2018, 1, 2), date(2018, 12, 31))
                    + weekdays(date(2019, 1, 1), date(2019, 12, 31)))
        self.api.set_daily(code, all_days)
        self.api.fail_predicates.append(
            lambda code_, freq, start, end: freq == "d" and start == "2018-01-01")
        self.downloader(years=[2018, 2019], end="2019-12-31").backfill()

        record = self.partition("d", code, 2018)
        self.assertEqual(record["status"], ah.STATUS_FAILED)
        self.assertIn("simulated EOF", record["last_error"])
        self.assertFalse(ah.partition_path(self.root, "d", code, 2018).exists())
        self.assertEqual(self.partition("d", code, 2019)["status"],
                         ah.STATUS_COMPLETE)

        self.api.fail_predicates.clear()
        self.downloader(years=[2018, 2019], end="2019-12-31").backfill()
        self.assertEqual(self.partition("d", code, 2018)["status"],
                         ah.STATUS_COMPLETE)

    def test_reader_rejects_adjusted_rows(self):
        code = "sh.600000"
        path = ah.partition_path(self.root, "d", code, 2018)
        bad = daily_row(code, "2018-01-02")
        bad["adjustflag"] = "2"
        ah.write_partition_atomic(path, "d", {("2018-01-02",): bad})
        with self.assertRaises(ah.DataIntegrityError):
            ah.read_bars(self.root, "d", code)


# ---------------------------------------------------------------------------
# weekly / monthly eligibility
# ---------------------------------------------------------------------------

class WeeklyMonthlyTests(DownloaderTestBase):
    def test_cross_year_week_includes_prior_december_trade_when_january_suspended(self):
        code='sh.600000';self.api.add_security(code)
        days=weekdays(date(2018,12,24),date(2019,1,4),holidays={date(2019,1,1)})
        self.api.calendar.update(days)
        self.api.set_daily(code,days,suspended_days=[d for d in days if d>='2019-01-01'])
        for row in self.api.bars[(code,'d')]:
            if row['tradestatus']=='0':row.update(volume='0',amount='0',turn='0',pctChg='0')
        self.downloader(start='2018-12-24',end='2019-01-04',years=[2018,2019],
                        frequencies=['d','w'],derive_periods=True,batch_daily=True).backfill()
        saved=ah.read_partition_rows(ah.partition_path(self.root,'w',code,2019))
        self.assertEqual([r['date'] for r in saved],['2019-01-04'])
        self.assertEqual(saved[0]['volume'],'100000')
        self.assertEqual(self.partition('w',code,2019)['status'],ah.STATUS_COMPLETE)

    def test_unknown_daily_status_cannot_prove_no_trades(self):
        code='sh.600000';self.api.add_security(code)
        self.api.set_calendar(date(2018,1,1),date(2018,1,2))
        self.api.set_daily(code,['2018-01-02'])
        dl=self.downloader(end='2018-01-02');dl.backfill()
        path=ah.partition_path(self.root,'d',code,2018)
        row=ah.read_partition_rows(path)[0];row['tradestatus']=''
        ah.write_partition_atomic(path,'d',{(row['date'],):row})
        for frequency in ['w','m','5']:
            task=dl._task_for(dl.manifest.security(code),frequency,2018)
            expected=(dl._expected_weekly_dates(task) if frequency=='w' else
                      dl._expected_monthly_dates(task) if frequency=='m' else
                      dl._expected_minute_days(task))
            self.assertIsNone(expected)

    def test_fully_suspended_year_does_not_query_non_daily_bars(self):
        code = 'sh.600000'
        self.api.add_security(code)
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 5))
        days = weekdays(date(2018, 1, 2), date(2018, 1, 5))
        self.api.set_daily(code, days, suspended_days=days)
        self.downloader(end='2018-01-05', frequencies=['d','w','m','5','15']).backfill()
        self.assertEqual({x['frequency'] for x in self.kline_calls()}, {'d'})
        for frequency in ['w','m','5','15']:
            rec = self.partition(frequency, code, 2018)
            self.assertEqual(rec['status'], ah.STATUS_EXPECTED_EMPTY)
            self.assertEqual(rec['expected_empty_reason'], 'fully_suspended')

    def test_fully_suspended_week_is_not_a_missing_week(self):
        code = 'sh.600000'
        self.api.add_security(code)
        days = weekdays(date(2018, 1, 2), date(2018, 1, 12))
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 12))
        self.api.set_daily(code, days, suspended_days=[d for d in days if d >= '2018-01-08'])
        self.api.set_bars(code, 'w', ['2018-01-05'])
        self.downloader(end='2018-01-12', frequencies=['d','w']).backfill()
        self.assertEqual(self.partition('w',code,2018)['status'], ah.STATUS_COMPLETE)

    def test_suspended_minute_placeholders_preserved_but_conflicting_trades_rejected(self):
        code = 'sh.600000'; active = '2018-01-02'; suspended = '2018-01-03'
        self.api.add_security(code)
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 3))
        self.api.set_daily(code, [active, suspended], suspended_days=[suspended])
        for frequency in ['5','15']:
            marks = [f'{m//60:02d}{m%60:02d}00000' for b in [570,780]
                     for m in range(b+int(frequency), b+121,int(frequency))]
            self.api.set_minutes(code,frequency,[active,suspended],times=marks)
            for row in self.api.bars[(code,frequency)]:
                if row['date']==suspended:row.update(volume='0', amount='0')
            self.downloader(end=suspended,frequencies=['d',frequency]).backfill()
            self.assertEqual(self.partition(frequency,code,2018)['status'],ah.STATUS_COMPLETE)
            saved=ah.read_partition_rows(ah.partition_path(self.root,frequency,code,2018))
            self.assertEqual(len(saved),2*len(marks))
            self.api.bars[(code,frequency)][-1]['volume']='1'
            self.downloader(end=suspended,frequencies=[frequency],force=True).backfill()
            self.assertEqual(self.partition(frequency,code,2018)['status'],ah.STATUS_GAP)

    def test_monthly_update_replaces_moving_date_and_repairs_cached_duplicates(self):
        code = 'sh.600000'
        self.api.add_security(code, ipo='1999-11-10')
        self.api.set_calendar(date(2018, 1, 1), date(2018, 2, 2))
        self.api.set_daily(code, weekdays(date(2018, 1, 2), date(2018, 2, 2)))
        for recent_only in (False, True):
            with self.subTest(recent_only=recent_only):
                root = self.root / str(recent_only)
                self.api.set_bars(code, 'm', ['2018-01-30'])
                first = ah.Downloader(root, api=self.api, start='2018-01-01',
                                      end='2018-01-30', frequencies=['d', 'm'],
                                      derive_periods=False, log=lambda *a: None)
                self.addCleanup(first.close)
                first.backfill()
                path = ah.partition_path(root, 'm', code, 2018)
                old = ah.read_partition_rows(path)[0]
                duplicate = dict(old, date='2018-01-29')
                ah.write_partition_atomic(path, 'm',
                                          {(r['date'],): r for r in [old, duplicate]})
                for end in ['2018-01-31', '2018-02-02']:
                    month_ends = ['2018-01-31']
                    if end == '2018-02-02':
                        month_ends.append(end)
                    self.api.set_bars(code, 'm', month_ends)
                    updater = ah.Downloader(root, api=self.api, start='2018-01-01',
                                            end=end, frequencies=['d', 'm'],
                                            recent_only=recent_only, log=lambda *a: None)
                    self.addCleanup(updater.close)
                    updater.update()
                    saved = ah.read_partition_rows(path)
                    self.assertEqual([r['date'] for r in saved], month_ends)
                    self.assertEqual(updater.manifest.get_partition('m', code, 2018)['status'],
                                     ah.STATUS_COMPLETE)
                    before = path.read_bytes()
                    updater.update()
                    self.assertEqual(path.read_bytes(), before)

    def _setup_january(self, st_days=(), suspended_days=()):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 2, 28))
        days = weekdays(date(2018, 1, 2), date(2018, 1, 31))
        self.api.set_daily(code, days, st_days=set(st_days),
                           suspended_days=set(suspended_days))
        weekly = ["2018-01-05", "2018-01-12", "2018-01-19", "2018-01-26",
                  "2018-01-31"]
        monthly = ["2018-01-31"]
        self.api.set_bars(code, "w", weekly)
        self.api.set_bars(code, "m", monthly)
        return code, days, weekly

    def test_weekly_bar_with_st_day_is_excluded_using_historical_daily_state(self):
        code, _, _ = self._setup_january(st_days={"2018-01-10"})
        self.downloader(end="2018-01-31", frequencies=["d", "w"]).backfill()
        self.assertEqual(self.partition("w", code, 2018)["status"],
                         ah.STATUS_COMPLETE)

        rows = ah.read_bars(self.root, "w", code, end="2018-01-31")
        self.assertEqual([r["date"] for r in rows],
                         ["2018-01-05", "2018-01-19", "2018-01-26"])
        self.assertTrue(all(r["eligibility"] == "eligible" for r in rows))

        everything = ah.read_bars(self.root, "w", code, end="2018-01-31",
                                  non_st=False)
        flags = {r["date"]: r["eligibility"] for r in everything}
        self.assertEqual(flags["2018-01-12"], "st")

    def test_weekly_bar_with_suspended_or_missing_day_is_unknown(self):
        code, _, _ = self._setup_january(suspended_days={"2018-01-17"})
        self.downloader(end="2018-01-31", frequencies=["d", "w"]).backfill()
        rows = ah.read_bars(self.root, "w", code, end="2018-01-31")
        self.assertNotIn("2018-01-19", [r["date"] for r in rows])
        everything = ah.read_bars(self.root, "w", code, end="2018-01-31",
                                  non_st=False)
        flags = {r["date"]: r["eligibility"] for r in everything}
        self.assertEqual(flags["2018-01-19"], "gap_unknown")

    def test_weekly_bar_is_dropped_when_daily_partition_has_a_missing_day(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 2, 28))
        days = [d for d in weekdays(date(2018, 1, 2), date(2018, 1, 31))
                if d != "2018-01-24"]
        self.api.set_daily(code, days)
        self.api.set_bars(code, "w", ["2018-01-05", "2018-01-12", "2018-01-19",
                                      "2018-01-26", "2018-01-31"])
        self.downloader(end="2018-01-31", frequencies=["d", "w"]).backfill()
        self.assertEqual(self.partition("d", code, 2018)["status"], ah.STATUS_GAP)

        rows = ah.read_bars(self.root, "w", code, end="2018-01-31")
        self.assertNotIn("2018-01-26", [r["date"] for r in rows])
        everything = ah.read_bars(self.root, "w", code, end="2018-01-31",
                                  non_st=False)
        flags = {r["date"]: r["eligibility"] for r in everything}
        self.assertEqual(flags["2018-01-26"], "gap_unknown")

    def test_in_progress_weekly_period_is_flagged_and_filtered(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 2, 28))
        days = weekdays(date(2018, 1, 2), date(2018, 1, 17))
        self.api.set_daily(code, days)
        self.api.set_bars(code, "w", ["2018-01-05", "2018-01-12", "2018-01-17"])
        self.downloader(end="2018-01-17", frequencies=["d", "w"]).backfill()

        default = ah.read_bars(self.root, "w", code, end="2018-01-17")
        self.assertEqual([r["date"] for r in default], ["2018-01-05", "2018-01-12"])
        raw = ah.read_bars(self.root, "w", code, end="2018-01-17",
                           complete_periods_only=False)
        last = [r for r in raw if r["date"] == "2018-01-17"][0]
        self.assertFalse(last["period_complete"])

    def test_monthly_bar_st_state_and_partial_period(self):
        code, _, _ = self._setup_january(st_days={"2018-01-10"})
        self.downloader(end="2018-01-31", frequencies=["d", "m"],
                        years=[2018]).backfill()
        self.assertEqual(self.partition("m", code, 2018)["status"],
                         ah.STATUS_COMPLETE)

        rows = ah.read_bars(self.root, "m", code, end="2018-01-31")
        self.assertEqual(rows, [])
        everything = ah.read_bars(self.root, "m", code, end="2018-01-31",
                                  non_st=False)
        self.assertEqual(everything[0]["eligibility"], "st")

    def test_weekly_coverage_gap_when_a_week_is_missing(self):
        code, _, weekly = self._setup_january()
        self.api.set_bars(code, "w", [d for d in weekly if d != "2018-01-19"])
        self.downloader(end="2018-01-31", frequencies=["d", "w"]).backfill()
        record = self.partition("w", code, 2018)
        self.assertEqual(record["status"], ah.STATUS_GAP)
        self.assertGreaterEqual(record["gap_days"], 1)

    def test_fully_suspended_week_accepts_blank_activity_fields(self):
        code, _, weekly = self._setup_january()
        rows = [bar_row(code, day) for day in weekly]
        rows[1].update(open="10.00", high="10.00", low="10.00", close="10.00",
                       volume="", amount="", turn="")
        self.api.bars[(code, "w")] = rows
        self.downloader(end="2018-01-31", frequencies=["d", "w"]).backfill()

        self.assertEqual(self.partition("w", code, 2018)["status"],
                         ah.STATUS_COMPLETE)
        saved = {row["date"]: row for row in ah.read_partition_rows(
            ah.partition_path(self.root, "w", code, 2018))}
        self.assertEqual((saved["2018-01-12"]["volume"],
                          saved["2018-01-12"]["amount"],
                          saved["2018-01-12"]["turn"]), ("0", "0", "0"))


# ---------------------------------------------------------------------------
# minute bars
# ---------------------------------------------------------------------------

class MinuteTests(DownloaderTestBase):
    def test_minute_rows_filtered_by_historical_daily_st_and_unknown_dates(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 10))
        self.api.set_daily(code, ["2018-01-02", "2018-01-03", "2018-01-04"],
                           st_days={"2018-01-03"})
        self.api.set_minutes(code, "5",
                             ["2018-01-02", "2018-01-03", "2018-01-04",
                              "2018-01-05"])
        self.downloader(end="2018-01-10", frequencies=["d", "5"]).backfill()

        rows = ah.read_bars(self.root, "5", code, end="2018-01-10")
        dates = {r["date"] for r in rows}
        self.assertEqual(dates, {"2018-01-02", "2018-01-04"})  # Jan 5 unknown

        with_unknown = ah.read_bars(self.root, "5", code, end="2018-01-10",
                                    include_unknown=True)
        unknown_dates = {r["date"] for r in with_unknown if r["eligibility"] == "st_unknown"}
        self.assertEqual(unknown_dates, {"2018-01-05"})

        everything = ah.read_bars(self.root, "5", code, end="2018-01-10",
                                  non_st=False)
        flags = {r["date"]: r["eligibility"] for r in everything}
        self.assertEqual(flags["2018-01-03"], "st")

    def test_empty_minute_year_is_coverage_gap_not_complete(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 31))
        days = weekdays(date(2018, 1, 2), date(2018, 1, 31))
        self.api.set_daily(code, days)
        self.downloader(end="2018-01-31", frequencies=["d", "5"]).backfill()

        record = self.partition("5", code, 2018)
        self.assertEqual(record["status"], ah.STATUS_GAP)
        self.assertEqual(record["rows"], 0)
        self.assertEqual(record["gap_days"], len(days))
        self.assertFalse(ah.partition_path(self.root, "5", code, 2018).exists())

    def test_one_minute_is_explicitly_unsupported(self):
        with self.assertRaises(ah.UnsupportedFrequency):
            ah.parse_frequencies("d,1")
        with self.assertRaises(ah.UnsupportedFrequency):
            ah.read_bars(self.root, "1", "sh.600000")
        report = ah.status_report(self.root)
        self.assertIn("1", report["unsupported"])
        self.assertIn("10004012", report["unsupported"]["1"])


# ---------------------------------------------------------------------------
# update path
# ---------------------------------------------------------------------------

class UpdateTests(DownloaderTestBase):
    def test_update_fetches_only_the_tail_and_merges_idempotently(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 10))
        first_days = weekdays(date(2018, 1, 2), date(2018, 1, 5))
        self.api.set_daily(code, first_days)
        self.downloader(end="2018-01-05").backfill()
        self.assertEqual(self.partition("d", code, 2018)["status"],
                         ah.STATUS_COMPLETE)

        self.api.set_daily(code, weekdays(date(2018, 1, 2), date(2018, 1, 10)))
        update = self.downloader(end="2018-01-10")
        update.update()

        path = ah.partition_path(self.root, "d", code, 2018)
        raw = ah.read_partition_rows(path)
        self.assertEqual([r["date"] for r in raw],
                         weekdays(date(2018, 1, 2), date(2018, 1, 10)))
        self.assertEqual(self.partition("d", code, 2018)["status"],
                         ah.STATUS_COMPLETE)

        tail_calls = [c for c in self.kline_calls() if c["frequency"] == "d"
                      and c["start"] >= "2018-01-06"]
        self.assertTrue(tail_calls)
        full_reruns = [c for c in self.kline_calls()
                       if c["frequency"] == "d" and c["start"] == "2018-01-01"]
        self.assertEqual(len(full_reruns), 1)  # only the original backfill

        # Running update again changes nothing.
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        update2 = self.downloader(end="2018-01-10")
        update2.update()
        self.assertEqual(before, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_update_discovers_newly_listed_security(self):
        old = "sh.600000"
        new = "sh.605001"
        self.api.add_security(old, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2019, 1, 31))
        self.api.set_daily(old, weekdays(date(2018, 1, 2), date(2018, 1, 31)))
        self.downloader(end="2018-01-31").backfill()

        self.api.add_security(new, ipo="2019-01-02")
        new_days = weekdays(date(2019, 1, 2), date(2019, 1, 4))
        self.api.set_daily(new, new_days)
        update = self.downloader(end="2019-01-04", years=[2018, 2019])
        update.update()

        record = self.partition("d", new, 2019)
        self.assertEqual(record["status"], ah.STATUS_COMPLETE)
        self.assertEqual(record["rows"], 3)
        self.assertTrue(ah.partition_path(self.root, "d", new, 2019).exists())
        self.assertEqual(self.partition("d", new, 2018)["status"],
                         ah.STATUS_EXPECTED_EMPTY)


class BackfillOptimizationTests(DownloaderTestBase):
    def minute_marks(self, step):
        return ["%02d%02d00000" % (minute // 60, minute % 60)
                for base in (570, 780)
                for minute in range(base + step, base + 121, step)]

    def optimized(self, **kwargs):
        kwargs.setdefault("derive_periods", True)
        kwargs.setdefault("batch_daily", True)
        return self.downloader(**kwargs)

    def test_daily_range_is_requested_once_and_split_into_years(self):
        code = "sh.600000"
        days = ["2018-12-28", "2018-12-31", "2019-01-02", "2019-01-03"]
        self.api.add_security(code, ipo="1999-11-10")
        self.api.calendar.update(days)
        self.api.set_daily(code, days)
        self.optimized(start="2018-01-01", end="2019-01-03",
                       frequencies=["d"], years=[2018, 2019]).backfill()

        calls = [call for call in self.kline_calls() if call["frequency"] == "d"]
        self.assertEqual(len(calls), 1)
        self.assertLess(calls[0]["start"], "2018-01-01")
        self.assertEqual(len(ah.read_partition_rows(
            ah.partition_path(self.root, "d", code, 2018))), 2)
        self.assertEqual(len(ah.read_partition_rows(
            ah.partition_path(self.root, "d", code, 2019))), 2)

    def test_batch_daily_normalizes_blank_activity_fields_on_suspension(self):
        code = "sh.600000"
        days = ["2018-12-28", "2019-01-02"]
        self.api.add_security(code, ipo="1999-11-10")
        self.api.calendar.update(days)
        suspended = daily_row(code, days[0], suspended=True)
        for field in ("volume", "amount", "turn", "pctChg"):
            suspended[field] = ""
        self.api.bars[(code, "d")] = [suspended, daily_row(code, days[1])]
        self.optimized(start="2018-01-01", end="2019-01-02",
                       frequencies=["d"], years=[2018, 2019]).backfill()

        self.assertEqual(self.partition("d", code, 2018)["status"],
                         ah.STATUS_COMPLETE)
        row = ah.read_partition_rows(
            ah.partition_path(self.root, "d", code, 2018))[0]
        self.assertEqual((row["volume"], row["amount"], row["turn"]),
                         ("0", "0", "0"))
        self.assertEqual(row["close"], "10.20")

    def test_cross_year_week_is_one_complete_bar_in_the_ending_year(self):
        code = 'sh.600000'
        days = ['2018-12-24', '2018-12-25', '2018-12-26', '2018-12-27',
                '2018-12-28', '2018-12-31', '2019-01-02', '2019-01-03', '2019-01-04']
        self.api.add_security(code, ipo='1999-11-10')
        self.api.calendar.update(days)
        self.api.set_daily(code, days)
        dl = self.optimized(start='2018-12-24', end='2019-01-04',
                            frequencies=['d', 'w'], years=[2018, 2019])
        dl.backfill()
        old = ah.read_partition_rows(ah.partition_path(self.root, 'w', code, 2018))
        new = ah.read_partition_rows(ah.partition_path(self.root, 'w', code, 2019))
        self.assertEqual([r['date'] for r in old], ['2018-12-28'])
        self.assertEqual([r['date'] for r in new], ['2019-01-04'])
        self.assertEqual(new[0]['volume'], '400000')
        self.assertEqual(self.partition('w', code, 2018)['status'], ah.STATUS_COMPLETE)
        self.assertEqual(self.partition('w', code, 2019)['status'], ah.STATUS_COMPLETE)
        self.assertEqual({c['frequency'] for c in self.kline_calls()}, {'d'})

        # A resumed run must remove a cached pre-fix Dec-31 fragment, rather
        # than merge the obsolete extra row back into the corrected series.
        bad = dict(old[0], date='2018-12-31', quality='derived_from_daily')
        path = ah.partition_path(self.root, 'w', code, 2018)
        ah.write_partition_atomic(path, 'w', {(r['date'],): r for r in [*old, bad]})
        dl.backfill()
        repaired = ah.read_partition_rows(path)
        self.assertEqual([r['date'] for r in repaired], ['2018-12-28'])
        self.assertEqual(self.partition('w', code, 2018)['status'], ah.STATUS_COMPLETE)

    def test_weekly_and_monthly_are_derived_without_native_requests(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 2, 28))
        days = weekdays(date(2018, 1, 2), date(2018, 1, 31))
        self.api.set_daily(code, days)
        self.optimized(end="2018-01-31", frequencies=["d", "w", "m"],
                       years=[2018]).backfill()

        self.assertEqual({call["frequency"] for call in self.kline_calls()}, {"d"})
        self.assertEqual(self.partition("w", code, 2018)["status"],
                         ah.STATUS_COMPLETE)
        self.assertEqual(self.partition("m", code, 2018)["status"],
                         ah.STATUS_COMPLETE)
        weekly = ah.read_partition_rows(
            ah.partition_path(self.root, "w", code, 2018))
        monthly = ah.read_partition_rows(
            ah.partition_path(self.root, "m", code, 2018))
        self.assertEqual(len(weekly), 5)
        self.assertEqual(len(monthly), 1)
        first = weekly[0]
        self.assertEqual((first["date"], first["open"], first["close"]),
                         ("2018-01-05", "10.0000", "10.2000"))
        self.assertEqual(first["volume"], str(4 * 100000))
        self.assertEqual(first["source"], "baostock_daily_aggregate")
        self.assertEqual(first["quality"], "derived_from_daily_weekly_v2")

    def test_fifteen_minute_bars_are_derived_from_complete_five_minute_data(self):
        code = "sh.600000"
        day = "2018-01-02"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.calendar.add(day)
        self.api.set_daily(code, [day])
        self.api.set_minutes(code, "5", [day], times=self.minute_marks(5))
        self.optimized(start=day, end=day, frequencies=["d", "5", "15"],
                       years=[2018]).backfill()

        self.assertNotIn("15", {call["frequency"] for call in self.kline_calls()})
        self.assertEqual(self.partition("15", code, 2018)["status"],
                         ah.STATUS_COMPLETE)
        rows = ah.read_partition_rows(
            ah.partition_path(self.root, "15", code, 2018))
        self.assertEqual(len(rows), 16)
        self.assertEqual(rows[0]["time"], "20180102094500000")
        self.assertEqual(rows[-1]["time"], "20180102150000000")
        self.assertTrue(all(row["source"] == "baostock_5m_aggregate"
                            for row in rows))

    def test_incomplete_five_minute_partition_falls_back_to_native_fifteen(self):
        code = "sh.600000"
        day = "2018-01-02"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.calendar.add(day)
        self.api.set_daily(code, [day])
        self.api.set_minutes(code, "5", [day], times=("093500000",))
        self.api.set_minutes(code, "15", [day], times=self.minute_marks(15))
        self.optimized(start=day, end=day, frequencies=["d", "5", "15"],
                       years=[2018]).backfill()

        self.assertIn("15", {call["frequency"] for call in self.kline_calls()})
        self.assertEqual(self.partition("15", code, 2018)["status"],
                         ah.STATUS_COMPLETE)

    def test_period_return_handles_ex_dividend_at_a_year_boundary(self):
        rows = [
            {"date": "2019-01-02", "close": "9.09", "preclose": "9.00"},
            {"date": "2019-01-03", "close": "9.18", "preclose": "9.09"},
        ]
        value = ah.Downloader._period_pct_chg(rows, Decimal("10.00"))
        self.assertEqual(value.quantize(Decimal("0.0001")), Decimal("2.0000"))

    def test_daily_cache_is_evicted_when_the_security_changes(self):
        downloader = self.optimized()
        downloader._daily_cache_code = "sh.600000"
        downloader._daily_range_cache["sh.600000"] = {2018: {("x",): {}}}
        downloader._daily_range_failed.add("sh.600000")
        downloader._select_daily_cache("sh.600001")
        self.assertEqual(downloader._daily_cache_code, "sh.600001")
        self.assertEqual(downloader._daily_range_cache, {})
        self.assertEqual(downloader._daily_range_failed, set())


# ---------------------------------------------------------------------------
# lock / status / CLI parsing
# ---------------------------------------------------------------------------

class OperationalTests(DownloaderTestBase):
    def test_process_lock_is_exclusive(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with ah.file_lock(self.root):
            with self.assertRaises(ah.LockBusy):
                with ah.file_lock(self.root):
                    pass
        # released: acquiring again works
        with ah.file_lock(self.root):
            pass

    def test_status_reports_partitions_rows_range_and_unsupported_1m(self):
        code = "sh.600000"
        self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 5))
        self.api.set_daily(code, weekdays(date(2018, 1, 2), date(2018, 1, 5)))
        self.downloader(end="2018-01-05").backfill()

        report = ah.status_report(self.root)
        daily = report["frequencies"]["d"]
        self.assertEqual(daily["complete_partitions"], 1)
        self.assertEqual(daily["complete_rows"], 4)
        self.assertEqual(daily["min_key"], "2018-01-02")
        self.assertEqual(daily["max_key"], "2018-01-05")
        text = ah.render_status(report)
        self.assertIn("1-minute: NOT SUPPORTED", text)
        self.assertIn("10004012", text)

    def test_latest_closed_trading_day_uses_beijing_1500_cutoff(self):
        from tools.ashare_history import Manifest, latest_closed_trading_day
        manifest = Manifest(self.root)
        self.addCleanup(manifest.close)
        calendar_start = date(2026, 10, 1)
        calendar_end = date(2026, 11, 21)
        trading = set(weekdays(calendar_start, calendar_end, holidays=set()))
        manifest.replace_calendar([
            ((calendar_start + timedelta(days=i)).isoformat(),
             1 if (calendar_start + timedelta(days=i)).isoformat() in trading else 0)
            for i in range((calendar_end - calendar_start).days + 1)])

        before_close = datetime(2026, 11, 18, 14, 30, tzinfo=BJ)
        self.assertEqual(
            latest_closed_trading_day(manifest, now=before_close), "2026-11-17")
        after_close = datetime(2026, 11, 18, 15, 30, tzinfo=BJ)
        self.assertEqual(
            latest_closed_trading_day(manifest, now=after_close), "2026-11-18")
        weekend = datetime(2026, 11, 21, 12, 0, tzinfo=BJ)
        self.assertEqual(
            latest_closed_trading_day(manifest, now=weekend), "2026-11-20")

    def test_cli_rejects_one_minute_with_clear_message(self):
        self.assertEqual(
            ah.main(["plan", "--root", str(self.root), "--frequencies", "d,1"]), 2)

    def test_shards_split_stocks_disjointly_and_keep_order(self):
        codes = ["sh.600000", "sh.600001", "sh.600002", "sh.600003", "sh.600004"]
        for code in codes:
            self.api.add_security(code, ipo="1999-11-10")
        self.api.set_calendar(date(2018, 1, 1), date(2018, 1, 5))
        self.downloader().discover()
        shards = []
        for index in range(2):
            downloader = self.downloader(shard=(index, 2))
            shards.append([row["code"] for row in downloader._selected_securities()])
        self.assertEqual(sorted(sum(shards, [])), codes)
        self.assertFalse(set(shards[0]) & set(shards[1]))
        self.assertEqual(shards[0], codes[0::2])
        self.assertEqual(shards[1], codes[1::2])

    def test_parse_shard_rejects_invalid_index(self):
        self.assertEqual(ah.parse_shard("1/3"), (1, 3))
        self.assertIsNone(ah.parse_shard(""))
        with self.assertRaises(ah.AShareHistoryError):
            ah.parse_shard("3/3")
        with self.assertRaises(ah.AShareHistoryError):
            ah.parse_shard("x")


if __name__ == "__main__":
    unittest.main(verbosity=2)
