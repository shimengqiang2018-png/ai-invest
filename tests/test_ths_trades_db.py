"""ths_trades 存取逻辑测试（mock db._exec，不依赖 MySQL）。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "momentum-dashboard"))

try:
    import db
except ModuleNotFoundError as exc:
    if (exc.name or "").split(".")[0] not in {"sqlalchemy", "pymysql"}:
        raise
    raise unittest.SkipTest("Trade-storage tests require SQLAlchemy/PyMySQL") from exc


class SaveThsTradesTest(unittest.TestCase):
    def test_delete_then_insert_per_kind_date(self):
        orders = [{
            "kind": "entrust", "trade_date": "2026-08-25", "trade_time": "09:30:00",
            "code": "510300", "name": "300ETF", "side": "buy", "price": 4.10,
            "shares": 1000, "amount": 4100.0, "status": "已成",
            "contract_no": "A001", "fee": None, "revocable": 0, "raw_row": "…",
            "source": "同花顺",
        }]
        deals = [{
            "kind": "deal", "trade_date": "2026-08-25", "trade_time": "09:31:00",
            "code": "510300", "name": "300ETF", "side": "buy", "price": 4.10,
            "shares": 1000, "amount": 4100.0, "status": None,
            "contract_no": "D001", "fee": 5.0, "revocable": None, "raw_row": "…",
            "source": "同花顺",
        }]
        calls = []
        def fake_exec(sql, params=None):
            calls.append((sql, params))
            return mock.Mock()
        with mock.patch.object(db, "_exec", side_effect=fake_exec):
            inserted = db.save_ths_trades(orders, deals)
        self.assertEqual(inserted, 2)
        # 首次 DELETE 按 entrust + 当日
        del_sql, del_params = calls[0]
        self.assertIn("DELETE FROM ths_trades", del_sql)
        self.assertIn("kind = ?", del_sql)
        self.assertIn("trade_date = ?", del_sql)
        self.assertEqual(del_params, ["entrust", "2026-08-25"])
        # 第二组 DELETE 按 deal + 当日（每个 kind 先删后插，故 deal 的 DELETE 是第 3 个调用）
        del_sql2, del_params2 = calls[2]
        self.assertIn("DELETE FROM ths_trades", del_sql2)
        self.assertEqual(del_params2, ["deal", "2026-08-25"])
        # 两段 INSERT 各带全部行
        self.assertEqual(sum(1 for s, _ in calls if s.startswith("INSERT")), 2)
        insert_sql = [s for s, _ in calls if s.startswith("INSERT")][0]
        for col in ("kind", "trade_date", "code", "name", "side", "price", "shares",
                    "amount", "status", "contract_no", "fee", "revocable", "raw_row"):
            self.assertIn(col, insert_sql)


class LoadThsTradesTest(unittest.TestCase):
    def test_load_filters_and_maps(self):
        fake = mock.MagicMock()
        fake.fetchall.return_value = [
            {"id": 1, "kind": "entrust", "trade_date": "2026-08-25", "trade_time": "09:30:00",
             "code": "510300", "name": "300ETF", "side": "buy", "price": 4.1, "shares": 1000,
             "amount": 4100.0, "status": "已成", "contract_no": "A001", "fee": None,
             "revocable": 0, "raw_row": "…", "source": "同花顺"},
        ]
        def fake_exec(sql, params=None):
            return fake
        with mock.patch.object(db, "_exec", side_effect=fake_exec):
            rows = db.load_ths_trades(kind="entrust", trade_date="2026-08-25")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["code"], "510300")
        self.assertEqual(rows[0]["revocable"], 0)


if __name__ == "__main__":
    unittest.main()
