"""Offline tests for year-boundary retention of canonical market-history data."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import ashare_history as history
from tools import market_history_retention as retention


def _write_partition(path, frequency, day, code):
    row = {"date": day, "code": code}
    key = (day,)
    if frequency in ("15", "5"):
        row["time"] = "09:35:00"
        key = (day, "09:35:00")
    history.write_partition_atomic(path, frequency, {key: row})


def _db_rows(root, sql):
    conn = sqlite3.connect(str(Path(root) / "manifest.sqlite"))
    try:
        return sorted(tuple(row) for row in conn.execute(sql))
    finally:
        conn.close()


def _db_snapshot(root):
    return {
        "partitions": _db_rows(root, "SELECT frequency, code, year FROM partitions"),
        "source_attempts": _db_rows(root, "SELECT frequency, code, year, policy FROM source_attempts"),
        "securities": _db_rows(root, "SELECT code, name, ipo_date, out_date FROM securities"),
        "calendar": _db_rows(root, "SELECT date, is_trading_day FROM calendar"),
        "meta": _db_rows(root, "SELECT key, value FROM meta"),
    }


def _data_files(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name in ("manifest.sqlite", ".lock"):
            continue
        rel = path.relative_to(root).as_posix()
        result[rel] = (path.stat().st_size, path.stat().st_mtime_ns, path.read_bytes())
    return result


class MarketHistoryRetentionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.manifest = history.Manifest(self.root)
        self.manifest.upsert_security({
            "code": "sh.600000", "name": "浦发银行", "ipo_date": "1999-11-10",
            "out_date": "", "type": "1", "status": "1", "board": "main",
        })
        self.manifest.conn.execute(
            "INSERT INTO calendar(date, is_trading_day) VALUES ('2019-01-02', 1)")
        self.manifest.conn.execute(
            "INSERT INTO calendar(date, is_trading_day) VALUES ('2020-01-02', 1)")
        self.manifest.conn.commit()
        self.manifest.set_meta("default_start", "2010-01-01")
        self.manifest.set_meta("stock_snapshot_at", "2026-11-20T00:00:00")

    def tearDown(self):
        self.manifest.close()
        self._tmp.cleanup()

    def populate(self, years, code="sh.600000"):
        for frequency in history.FREQ_ORDER:
            for year in years:
                day = "%d-01-02" % year
                path = history.partition_path(self.root, frequency, code, year)
                _write_partition(path, frequency, day, code)
                self.manifest.record_partition(
                    frequency=frequency, code=code, year=year,
                    status=history.STATUS_COMPLETE, rows=1,
                    min_key=day, max_key=day)
                self.manifest.conn.execute(
                    "INSERT OR REPLACE INTO source_attempts(frequency, code, year, policy) "
                    "VALUES (?, ?, ?, ?)",
                    (frequency, code, year, history.SOURCE))
        self.manifest.conn.commit()

    def staging_dirs(self):
        return [p for p in self.root.iterdir() if p.name.startswith(".retention-")]

    def test_inventory_dry_run_leaves_files_and_metadata_untouched(self):
        self.populate((2019, 2020))
        files_before = _data_files(self.root)
        db_before = _db_snapshot(self.root)

        plan = retention.inventory(self.root, "2020-01-01")

        self.assertEqual(plan["before"], "2020-01-01")
        self.assertEqual(plan["file_count"], len(history.FREQ_ORDER))
        self.assertEqual(plan["manifest_partitions"], len(history.FREQ_ORDER))
        self.assertEqual(plan["root"], str(self.root))
        self.assertTrue(all(entry["path"].endswith("2019.csv.gz") for entry in plan["files"]))
        self.assertEqual(_data_files(self.root), files_before)
        self.assertEqual(_db_snapshot(self.root), db_before)
        self.assertEqual(self.staging_dirs(), [])
        self.assertFalse((self.root / ".lock").exists())

    def test_apply_deletes_pre_2020_and_keeps_2020_boundary_inclusive(self):
        self.populate((2018, 2019, 2020, 2021))
        # One partitions row without a matching file: metadata cleanup must not
        # depend on the file inventory.
        self.manifest.record_partition(
            frequency="d", code="sz.000001", year=2019,
            status=history.STATUS_COMPLETE, rows=1,
            min_key="2019-01-02", max_key="2019-01-02")
        extra = self.root / "d/sh.600000/2019.qfq.csv.gz"
        extra.write_bytes(b"adjusted partition is not a canonical year file\n")
        backup = self.root / "d/sh.600000/2018.csv.bak"
        backup.write_bytes(b"backup")

        plan = retention.apply(self.root, "2020-01-01")

        self.assertTrue(plan["applied"])
        self.assertEqual(plan["file_count"], 2 * len(history.FREQ_ORDER))
        for frequency in history.FREQ_ORDER:
            for year in (2018, 2019):
                self.assertFalse(
                    history.partition_path(self.root, frequency, "sh.600000", year).exists())
            for year in (2020, 2021):
                self.assertTrue(
                    history.partition_path(self.root, frequency, "sh.600000", year).exists())
        self.assertTrue(extra.exists())
        self.assertTrue(backup.exists())
        self.assertEqual(self.staging_dirs(), [])

        self.assertEqual(
            _db_rows(self.root, "SELECT DISTINCT year FROM partitions"),
            [(2020,), (2021,)])
        self.assertEqual(
            _db_rows(self.root, "SELECT DISTINCT year FROM source_attempts"),
            [(2020,), (2021,)])
        self.assertEqual(
            _db_rows(self.root, "SELECT code, name, ipo_date, out_date FROM securities"),
            [("sh.600000", "浦发银行", "1999-11-10", "")])
        self.assertEqual(
            _db_rows(self.root, "SELECT date, is_trading_day FROM calendar"),
            [("2019-01-02", 1), ("2020-01-02", 1)])
        meta = dict(_db_rows(self.root, "SELECT key, value FROM meta"))
        self.assertEqual(meta["default_start"], "2020-01-01")
        self.assertEqual(meta["schema_version"], history.SCHEMA_VERSION)
        self.assertEqual(meta["stock_snapshot_at"], "2026-11-20T00:00:00")

    def test_lock_contention_fails_safely(self):
        self.populate((2019, 2020))
        files_before = _data_files(self.root)
        db_before = _db_snapshot(self.root)

        with history.file_lock(self.root):
            with self.assertRaises(history.LockBusy):
                retention.apply(self.root, "2020-01-01")

        self.assertEqual(_data_files(self.root), files_before)
        self.assertEqual(_db_snapshot(self.root), db_before)
        self.assertEqual(self.staging_dirs(), [])

    def test_metadata_cleanup_failure_restores_files_and_sql(self):
        self.populate((2019, 2020))
        files_before = _data_files(self.root)
        db_before = _db_snapshot(self.root)
        real_cleanup = retention.metadata_cleanup

        def cleanup_then_fail(conn, cutoff):
            real_cleanup(conn, cutoff)
            raise RuntimeError("injected metadata cleanup failure")

        with mock.patch.object(retention, "metadata_cleanup", cleanup_then_fail):
            with self.assertRaisesRegex(RuntimeError, "injected metadata cleanup failure"):
                retention.apply(self.root, "2020-01-01")

        self.assertEqual(_data_files(self.root), files_before)
        self.assertEqual(_db_snapshot(self.root), db_before)
        self.assertEqual(self.staging_dirs(), [])
        meta = dict(_db_rows(self.root, "SELECT key, value FROM meta"))
        self.assertEqual(meta["default_start"], "2010-01-01")

    def test_symlink_partition_resolving_outside_root_is_rejected(self):
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        outside = Path(outside_dir.name) / "2019.csv.gz"
        outside.write_bytes(b"outside")
        link_dir = self.root / "d/sh.600000"
        link_dir.mkdir(parents=True)
        link = link_dir / "2019.csv.gz"
        os.symlink(outside, link)

        with self.assertRaisesRegex(ValueError, "resolves outside history root"):
            retention.inventory(self.root, "2020-01-01")

        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_non_year_boundary_cutoff_is_rejected(self):
        self.populate((2019, 2020))
        files_before = _data_files(self.root)
        db_before = _db_snapshot(self.root)

        with self.assertRaisesRegex(ValueError, "year boundary"):
            retention.inventory(self.root, "2020-02-01")
        with self.assertRaisesRegex(ValueError, "year boundary"):
            retention.apply(self.root, "2020-12-31")

        self.assertEqual(_data_files(self.root), files_before)
        self.assertEqual(_db_snapshot(self.root), db_before)
        self.assertEqual(self.staging_dirs(), [])


if __name__ == "__main__":
    unittest.main()
