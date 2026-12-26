from contextlib import closing
import io
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
import zipfile
from modules.overnight import data
from modules.overnight.collect_one import marks


class DataTests(TestCase):
    def test_only_first_missing_daily_archive_defers_without_marking_complete(self):
        with closing(sqlite3.connect(":memory:")) as conn, patch.object(data, "_http") as get:
            data.init_db(conn)
            get.side_effect = HTTPError("tdx", 404, "missing", {}, None)
            result = data.update_daily(conn, "2026-12-25", awaiting_publication=True)
            self.assertEqual(result["status"], "pending_publication")
            self.assertFalse(conn.execute("SELECT 1 FROM sessions").fetchone())
            with self.assertRaises(HTTPError):
                data.update_daily(conn, "2026-12-25")
            get.side_effect = HTTPError("tdx", 503, "unavailable", {}, None)
            with self.assertRaises(HTTPError):
                data.update_daily(conn, "2026-12-25", awaiting_publication=True)

    def test_complete_minute_import_requires_continuous_day(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            data.init_db(conn)
            data.import_session(conn, {"day": "2026-11-18", "universe_complete": True,
                "universe": [dict(zip(data.UNIVERSE_COLUMNS,
                    ("600000", "测试", "银行", 1, 10, 11, 9, 1e9)))]})
            def bar(at):
                return dict(zip(data.MINUTE_COLUMNS, ("600000", at, 10, 10, 10, 10, 100, 1000)))
            document = {"day": "2026-11-18", "minute_complete": True,
                        "minute": [bar(at) for at in ("14:30", "14:50", "15:00")]}
            with self.assertRaises(ValueError):
                data.import_session(conn, document)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM minute").fetchone()[0], 0)
            document["minute"] = [bar(at) for at in marks()]
            data.import_session(conn, document)
            self.assertEqual(conn.execute("SELECT minute_complete FROM sessions").fetchone()[0], 1)

    def test_baostock_daily_enforces_exchange_st_and_adjustment(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "daily.csv"
            header = "date,code,close,volume,amount,adjustflag,isST,tradestatus\n"
            path.write_text(header + "2026-11-18,sh.600000,10.72,100,1072,3,0,1\n"
                            "2026-11-18,sh.601001,4.5,100,450,3,1,1\n"
                            "2026-11-18,sh.688001,4.5,100,450,3,0,1\n")
            rows = list(data._baostock_daily_records(path, "2026-11-18"))
            self.assertEqual(rows, [("600000", 10.72, 100, 1072)])
            with self.assertRaises(ValueError):
                list(data._baostock_daily_records(path, "2026-11-17"))

    def test_daily_package_uses_exchange_board_name_and_fixed_units(self):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
            for exchange, equity, excluded, count in (
                ("sh", "600000", "688000", 10000), ("sz", "000001", "300001", 3000),
            ):
                codes = bytearray(count * 150)
                bars = bytearray(count * 512)
                for index in range(count):
                    code = (equity, excluded)[index] if index < 2 else f"{800000 + index:06d}"
                    offset = index * 150
                    codes[offset:offset + 6] = code.encode("ascii")
                    struct.pack_into("<H", codes, offset + 32, index)
                    codes[offset + 40:offset + 44] = "测试".encode("gbk")
                    struct.pack_into("<5d", bars, index * 512 + 4, 10, 10, 11, 9, 10.5)
                    struct.pack_into("<Q", bars, index * 512 + 56, 123456)
                    struct.pack_into("<d", bars, index * 512 + 72, 1234567.89)
                archive.writestr(f"{exchange}261118.cod", codes)
                archive.writestr(f"{exchange}261118.md1", bars)
        rows = list(data._daily_records(payload.getvalue(), "2026-11-18"))
        self.assertEqual(rows, [("600000", 10.5, 123456, 1234567.89),
                                ("000001", 10.5, 123456, 1234567.89)])

    def test_scope_and_atomic_import(self):
        self.assertTrue(data.in_scope("600000", "浦发银行"))
        self.assertTrue(data.in_scope("003816", "中国广核"))
        for code, name in (("600000", "*ST 银行"), ("688001", "科创板"), ("300001", "创业板"),
                           ("920001", "北交所"), ("600000", "银行退")):
            self.assertFalse(data.in_scope(code, name))
        document = {"day": "2026-11-18", "universe_complete": True, "universe": [
            dict(zip(data.UNIVERSE_COLUMNS, ("600000", "测试", "银行", 1, 10, 11, 9, 1e9)))]}
        with closing(sqlite3.connect(":memory:")) as conn:
            data.init_db(conn)
            data.import_session(conn, document)
            with self.assertRaises(ValueError):
                data.import_session(conn, {"day": document["day"], "minute_complete": True, "minute": []})
            self.assertEqual(conn.execute("SELECT universe_complete,minute_complete FROM sessions").fetchone(),
                             (1, 0))
