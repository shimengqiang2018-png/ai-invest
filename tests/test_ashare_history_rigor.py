"""Independent regressions for provider corruption and intraday coverage."""

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_ashare_history import FakeAPI, bar_row, daily_row
from tools import ashare_history as ah


class HistoryIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.api = FakeAPI()
        self.code = "sh.600000"
        self.api.add_security(self.code)
        self.api.set_calendar(date(2018, 1, 2), date(2018, 1, 3))
        self.api.bars[(self.code, "d")] = [daily_row(self.code, d)
                                         for d in ("2018-01-02", "2018-01-03")]

    def run_download(self, frequencies):
        downloader = ah.Downloader(self.root, api=self.api, start="2018-01-02",
                                   end="2018-01-03", frequencies=frequencies,
                                   log=lambda _: None)
        try:
            downloader.backfill()
            return dict(downloader.manifest.get_partition(frequencies[-1], self.code, 2018))
        finally:
            downloader.close()

    def test_one_minute_bar_per_day_is_not_complete_five_minute_history(self):
        self.api.bars[(self.code, "5")] = [
            bar_row(self.code, d, time=d.replace("-", "") + "093500000")
            for d in ("2018-01-02", "2018-01-03")]
        record = self.run_download(["d", "5"])
        self.assertEqual(record["status"], ah.STATUS_GAP)
        self.assertGreater(record["gap_days"], 0)

    def test_minutes_without_daily_reference_are_not_complete(self):
        self.api.bars[(self.code, "5")] = [
            bar_row(self.code, "2018-01-02", time="20180102093500000")]
        record = self.run_download(["5"])
        self.assertEqual(record["status"], ah.STATUS_GAP)

    def test_wrong_security_in_response_is_rejected(self):
        self.api.bars[(self.code, "d")] = [daily_row("sh.600001", d)
                                         for d in ("2018-01-02", "2018-01-03")]
        record = self.run_download(["d"])
        self.assertEqual(record["status"], ah.STATUS_FAILED)

    def test_invalid_price_envelope_is_rejected(self):
        self.api.bars[(self.code, "d")][0]["high"] = "1.00"
        record = self.run_download(["d"])
        self.assertEqual(record["status"], ah.STATUS_FAILED)

    def test_later_page_error_does_not_return_partial_response_as_success(self):
        class BrokenPage:
            fields = ["code"]
            error_code = "0"
            error_msg = "success"
            count = 0

            def next(self):
                self.count += 1
                if self.count == 1:
                    return True
                self.error_code = "10002007"
                self.error_msg = "connection lost on second page"
                return False

            def get_row_data(self):
                return ["sh.600000"]

        with self.assertRaises(ah.BaoStockQueryError):
            ah.BaoStockAPI._drain(BrokenPage())

    def test_recent_update_preserves_old_rows_and_does_not_claim_full_year(self):
        self.api.set_calendar(date(2018, 1, 2), date(2018, 11, 20))
        self.api.bars[(self.code, "d")] = [daily_row(self.code, "2018-11-20")]
        old = daily_row(self.code, "2018-01-02")
        path = ah.partition_path(self.root, "d", self.code, 2018)
        ah.write_partition_atomic(path, "d", {("2018-01-02",): old})
        downloader = ah.Downloader(self.root, api=self.api, start="2018-01-01",
                                   end="2018-11-20", frequencies=["d"], recent_only=True,
                                   log=lambda _: None)
        try:
            downloader.update()
            record = downloader.manifest.get_partition("d", self.code, 2018)
            self.assertEqual(record["status"], ah.STATUS_GAP)
            self.assertEqual({row["date"] for row in ah.read_partition_rows(path)},
                             {"2018-01-02", "2018-11-20"})
            self.assertTrue(self.api.kline_calls)
            self.assertTrue(all(call["start"] >= "2018-10-01"
                                for call in self.api.kline_calls))
        finally:
            downloader.close()

    def test_confirmed_old_source_gaps_do_not_starve_resumed_backfill(self):
        self.api.bars[(self.code, "5")] = [
            bar_row(self.code, d, time=d.replace("-", "") + "093500000")
            for d in ("2018-01-02", "2018-01-03")]
        def run(retry=False):
            dl = ah.Downloader(self.root, api=self.api, start="2018-01-01",
                               end="2026-11-20", frequencies=["d", "5"], years=[2018],
                               retry_gaps=retry, log=lambda _: None)
            try:
                return dl.backfill()
            finally:
                dl.close()
        run()
        calls = len(self.api.kline_calls)
        result = run()
        self.assertEqual(len(self.api.kline_calls), calls)
        self.assertEqual(result["coverage_gap"], 1)
        run(retry=True)
        self.assertGreater(len(self.api.kline_calls), calls)

    def test_page_truncated_old_year_resumes_from_last_cached_day(self):
        days=['2018-01-02','2018-01-03','2018-01-04']
        self.api.calendar.update(days)
        self.api.set_daily(self.code,days)
        marks=[f'{m//60:02d}{m%60:02d}00000' for b in (570,780)
               for m in range(b+5,b+121,5)]
        self.api.set_minutes(self.code,'5',days,times=marks)
        dl=ah.Downloader(self.root,api=self.api,start='2018-01-01',end='2026-11-20',
                         years=[2018],frequencies=['d','5'],log=lambda *a:None)
        try:
            dl.backfill()
            path=ah.partition_path(self.root,'5',self.code,2018)
            rows=ah.read_partition_rows(path)[:60]
            ah.write_partition_atomic(path,'5',{ah.partition_key('5',r):r for r in rows})
            dl.manifest.record_partition(frequency='5',code=self.code,year=2018,
                status=ah.STATUS_GAP,rows=60,max_key='2018-01-03',gap_days=2,attempts=1)
            previous=len(self.api.kline_calls)
            dl.backfill()
            fetched=[r for r in self.api.kline_calls[previous:] if r['frequency']=='5']
            self.assertEqual(len(fetched),1)
            self.assertEqual(fetched[0]['start'],'2018-01-03')
            self.assertEqual(len(ah.read_partition_rows(path)),144)
            self.assertEqual(dl.manifest.get_partition('5',self.code,2018)['status'],ah.STATUS_COMPLETE)
        finally:dl.close()

    def test_invalid_provider_response_counts_a_failed_partition_attempt(self):
        row=bar_row(self.code,'2018-01-02',time='20180102093500000')
        row.update(low='11',high='12',close='10')
        self.api.bars[(self.code,'5')]=[row]
        dl=ah.Downloader(self.root,api=self.api,start='2018-01-01',end='2018-01-03',
                         frequencies=['5'],log=lambda *a:None)
        try:
            dl.backfill()
            rec=dl.manifest.get_partition('5',self.code,2018)
            self.assertEqual(rec['status'],ah.STATUS_FAILED)
            self.assertEqual(rec['attempts'],1)
        finally:dl.close()
