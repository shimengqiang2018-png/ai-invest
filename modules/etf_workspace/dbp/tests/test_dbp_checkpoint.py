"""A decision and its input window belong to the same committed paper plan."""

from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modules.etf_workspace.dbp import account, backup, paper, scheduler
from modules.etf_workspace.dbp.store import CN, Store
from modules.etf_workspace.dbp.strategy import corporate_actions, feeds, live

DAY = "2026-12-02"


class DecisionTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.store = Store(root)
        self.store.initialize()
        self.path = Path(root) / live.STATE_FILE
        self.enterContext(patch.dict("os.environ", ETF_DBP_RUNTIME=root, ETF_DBP_LIVE_DISABLED="0"))
        self.enterContext(patch.object(
            scheduler, "now_cn", return_value=datetime.fromisoformat(DAY + "T08:45").replace(tzinfo=CN)
        ))
        doc = live.seed()
        day = doc["state"]["day"]
        self.bars = {
            (s, kind): {day: (h[-1][4], h[-1][4], 100000)}
            for s, h in doc["state"]["hist"].items() for kind in ("", "qfq")
        }
        self.values = {
            k: {**v, day: v[max(v)]} for k, v in doc["series"].items() if k != "VIX_OPTIONS"
        }
        self.sources = {k: "CBOE" for k in self.values}
        self.sources.update({"DEXUSEU": "ECB", "CNY=X": "ECB cross", "QQQ": "Yahoo", "SPY": "Yahoo"})
        self.enterContext(patch.object(feeds, "domestic", return_value=self.bars))

    def start(self):
        with patch.object(feeds, "overseas", return_value=(self.values, self.sources)):
            return scheduler._start(self.store, DAY)

    def commit(self, result):
        return scheduler._commit(self.store, DAY, "preopen", result)

    def test_migrate_pre_decision_file_verifies_and_freezes_original_signal(self):
        doc = live.seed()
        plan = live.extend(doc, DAY, self.bars, self.values, self.sources)
        plan = paper.prepare(plan, {}, dict(positions={}, cash="60000", nav="60000"))
        live._save_state(doc, self.store.runtime)
        old = self.path.read_bytes()
        bad = deepcopy(plan)
        bad["target"]["159985"] = 0
        with self.assertRaisesRegex(ValueError, "原始决策"):
            live.freeze_legacy(doc, DAY, bad)
        self.assertNotIn("decision_state", doc)
        with self.store.tx() as conn:
            conn.execute(
                "INSERT INTO daily_plans VALUES(?,?,'closed',?,?,?,?,?)",
                (DAY, live.VERSION, "{}", plan["bond"], json.dumps(plan), plan["asof"], DAY),
            )
            with self.assertRaisesRegex(ValueError, "盘前记录"):
                live.migrate_checkpoint(conn, self.store.runtime)
            conn.execute("INSERT INTO paper_windows VALUES(?,?,?,?)",
                         (DAY, "preopen", json.dumps({"plan": plan}), DAY))
            for key in ("wanted", "memory"):
                changed = dict(plan, **{key: {"159915": 100}})
                conn.execute("UPDATE daily_plans SET diagnostics_json=?", (json.dumps(changed),))
                conn.execute("UPDATE paper_windows SET payload=?", (json.dumps({"plan": changed}),))
                with self.assertRaisesRegex(ValueError, key):
                    live.migrate_checkpoint(conn, self.store.runtime)
            conn.execute("UPDATE daily_plans SET diagnostics_json=?", (json.dumps(plan),))
            conn.execute("UPDATE paper_windows SET payload=?", (json.dumps({"plan": plan}),))
            frozen = live.migrate_checkpoint(conn, self.store.runtime)
            self.assertEqual(frozen["decision_state"]["last_target"], plan["signal"])
            self.assertEqual(frozen["decision_state"]["index"], plan["index"])
            self.assertEqual(live.migrate_checkpoint(conn, self.store.runtime), frozen)
            self.assertEqual(conn.execute("SELECT count(*) FROM signal_checkpoints").fetchone()[0], 1)
        self.assertEqual(self.path.read_bytes(), old)
        self.path.write_bytes(b"stale")
        self.assertEqual(live.seed(self.store.runtime), frozen)
        live.refresh_cache(self.store.runtime)
        self.assertEqual(live._load_runtime(self.store.runtime), frozen)

    def test_two_snapshots_only_winning_transaction_changes_the_cursor(self):
        first = self.start()
        start = first["plan"]["provenance"]["DEXUSEU"]["start"]
        self.sources["DEXUSEU"] = "FRED"
        self.values["DEXUSEU"][start] *= 1.04
        winner = self.start()
        self.assertNotEqual(first["plan"]["signal"], winner["plan"]["signal"])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.commit(winner)["status"], "ok")
        self.assertEqual(self.commit(first)["status"], "duplicate")
        with self.store.connect() as conn:
            committed = scheduler._record(conn, DAY, "preopen")
        self.assertNotIn("_checkpoint", committed)
        doc = live.seed(self.store.runtime)
        self.assertEqual(doc["decision_state"]["last_target"], committed["plan"]["target"])
        self.assertEqual(doc["decision_view"]["signal"], winner["plan"]["signal"])
        self.assertEqual(committed["plan"]["provenance"]["DEXUSEU"]["source"], "FRED")

    def test_sql_abort_rolls_back_plan_and_decision_before_retry(self):
        with self.store.tx() as conn:
            conn.execute("""CREATE TRIGGER fail_window BEFORE INSERT ON paper_windows
                         BEGIN SELECT raise(ABORT, 'disk failure'); END""")
        failed = self.start()
        with self.assertRaises(sqlite3.IntegrityError):
            self.commit(failed)
        with self.store.tx() as conn:
            for table in ("signal_checkpoints", "daily_plans", "paper_windows"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            conn.execute("DROP TRIGGER fail_window")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.commit(self.start())["status"], "ok")

    def test_full_source_replacement_in_both_directions_and_on_late_first_use(self):
        doc = live.seed()
        provenance = feeds.fx_provenance(DAY, self.values, self.sources)
        for code, supplier in (("DEXUSEU", "FRED"), ("CNY=X", "Yahoo")):
            self.sources[code] = supplier
            self.values[code][provenance[code]["start"]] *= 1.01
        view = live.extend(doc, DAY, self.bars, self.values, self.sources)
        for code in feeds.FX_LAGS:
            meta = view["provenance"][code]
            self.assertNotEqual(meta["sha256"], provenance[code]["sha256"])
            self.assertEqual(meta["count"], 21)
            self.assertEqual(meta["latest"], view["observed"][code])
            self.assertEqual(doc["series"][code], self.values[code])
        self.assertLessEqual(view["observed"]["DEXUSEU"], "2026-11-22")

    def test_raw_length_does_not_count_future_fx_observations_and_cache_refreshes(self):
        short = deepcopy(self.values)
        name = "DEXUSEU"
        short[name] = {k: short[name][k] for k in sorted(short[name])[-21:]}
        with self.assertRaisesRegex(ValueError, "21"):
            live.extend(live.seed(), DAY, self.bars, short, self.sources)
        feeds._write_overseas_cache(DAY, short, self.sources)
        refreshed = {k: (v, self.sources[k]) for k, v in self.values.items()}
        with patch.object(feeds, "parallel", return_value=refreshed) as fetch:
            for _ in range(2):
                values, _ = feeds.overseas(DAY, anchors=live._anchors(live.seed()))
                self.assertEqual(values[name], self.values[name])
        fetch.assert_called_once()
        short = deepcopy(self.values)
        short["CNY=X"] = {"2026-11-30": 6.5, "2026-12-01": 6.6}
        with self.assertRaisesRegex(ValueError, "CNY"):
            live.extend(live.seed(), DAY, self.bars, short, self.sources)

    def test_db_dividend_affects_signal_and_receivable_exactly_once(self):
        s = "159915"
        px = Decimal(str(self.bars[s, ""]["2026-12-01"][0]))
        account.register_fill(self.store, "paper", trade_date="2026-12-01", trade_time="10:00",
                              symbol=s, price=px, shares=100, side="buy", fee=0)
        account.register_corporate_action(self.store, "paper", DAY, s, "1", "0.03", "2026-12-03")
        adjusted = float(px - Decimal("0.03"))
        self.bars[s, "qfq"][live.BASE_ANCHOR] = (adjusted, adjusted, 100000)
        with patch.object(feeds, "overseas", return_value=(self.values, self.sources)):
            view = live.market(DAY, self.store.runtime, staged={})
        self.assertEqual(Decimal(str(view["prices"][s])), px - Decimal("0.03"))
        self.assertEqual(view["auction"][s], 0)
        pf = account.portfolio(self.store, "paper", view["prices"], DAY)
        self.assertEqual(Decimal(pf["exact_nav"]), Decimal(60000))
        self.assertEqual(Decimal(pf["exact_due"]), Decimal("3"))

    def test_unverified_and_future_events_cannot_change_the_signed_adjustment(self):
        event = {"symbol": "511220", "ex_date": DAY, "cash_per_share": "0.1853", "verified": True}
        future = dict(event, ex_date="2026-12-17", announced_at="2026-12-12")
        absent = dict(event, symbol="159915")
        del absent["verified"]
        path = self.store.runtime / "actions.json"
        path.write_text(json.dumps({"actions": [event, event, future, absent]}))
        with patch.object(corporate_actions, "CONFIG_ACTIONS", path):
            actions = live._verified_actions(DAY)
            self.assertNotIn("159915", actions)
            self.assertEqual(live._event_on(actions, "511220", DAY)[1], Decimal("0.1853"))
            self.assertTrue(live._adjustment_explained(actions, "511220", "2026-12-01", 10.334, 10.1487))
            self.assertFalse(live._adjustment_explained(actions, "511220", "2026-12-01", 10.334, 10.5193))
            path.write_text(json.dumps({"actions": [event, dict(event, cash_per_share="0.2")]}))
            with self.assertRaisesRegex(ValueError, "冲突"):
                live._verified_actions(DAY)

    def test_verified_split_explains_adjustment_and_scales_carried_targets(self):
        actions = {
            "159915": [
                {
                    "symbol": "159915",
                    "ex_date": "2026-12-03",
                    "share_factor": "2",
                    "cash_per_share": "0",
                    "pay_date": "2026-12-03",
                    "account_kind": "paper",
                }
            ]
        }
        self.assertTrue(live._adjustment_explained(actions, "159915", "2026-12-02", 4.0, 2.0))
        self.assertFalse(live._adjustment_explained(actions, "159915", "2026-12-02", 4.0, 1.9))
        view = dict(
            signal_source=live.SOURCE,
            signal=None,
            prices={"159915": 2.0},
            auction={"159915": 0},
            adjusted={"159915": 2.0},
            leader="510300",
            index=5,
            actions=[
                {
                    "symbol": "159915",
                    "ex_date": "2026-12-17",
                    "share_factor": "2",
                    "cash_per_share": "0",
                    "pay_date": "2026-12-17",
                    "account_kind": "paper",
                }
            ],
        )
        previous = {
            "wanted": {"159915": 1000},
            "asof": "2026-12-15",
            "kind": "hold",
            "index": 4,
            "memory": {},
            "exiting": [],
        }
        portfolio = {
            "positions": {"159915": 2000},
            "cash": "0",
            "nav": "4000",
            "receivable": "0",
        }
        plan = paper.prepare(view, previous, portfolio)
        self.assertEqual(plan["wanted"]["159915"], 2000)
        self.assertEqual(plan["exiting"], [])

    def test_orphan_action_and_changed_amount_cannot_enter_plan(self):
        account.register_corporate_action(self.store, "paper", DAY, "159915", "1", "0.03", DAY)
        with self.store.tx() as conn:
            conn.execute("UPDATE corporate_actions SET cash_per_share='0.04'")
            with self.assertRaisesRegex(ValueError, "核验记录"):
                live._verified_actions(DAY, conn)
            conn.execute("DELETE FROM events")
            with self.assertRaisesRegex(ValueError, "核验记录"):
                live._verified_actions(DAY, conn)

    def test_restore_rejects_missing_wrong_version_and_unpaired_state_before_rotation(self):
        import gzip

        self.commit(self.start())
        live.refresh_cache(self.store.runtime)
        name = "release-20261219T115900"
        original = self.path.read_bytes()
        folder = Path(backup.archive(self.store, name)["path"])
        self.assertEqual(backup.verify(folder)["decision_day"], DAY)
        doc = json.loads(gzip.decompress(original))
        for i, bad in enumerate((None, b"truncated", dict(doc, version=999), dict(doc, decision_day="2026-12-01"))):
            if bad is None:
                self.path.unlink()
            else:
                self.path.write_bytes(bad if isinstance(bad, bytes) else gzip.compress(json.dumps(bad).encode()))
            failed = "release-20261219T12000" + str(i)
            with self.assertRaises(ValueError):
                backup.archive(self.store, failed)
            self.assertFalse((folder.parent / failed).exists())
            (folder.parent / failed).mkdir()
        backup.rotate(folder.parent, keep=1)
        self.assertEqual(backup.verify(folder)["decision_day"], DAY)
        self.path.write_bytes(original)
        with patch.object(backup.shutil, "copyfile", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                backup.archive(self.store, "release-20261219T130000")
        self.assertEqual(backup.verify(folder)["decision_day"], DAY)

    def test_migrate_accepts_legacy_plan_without_analysis_diagnostics(self):
        doc = live.seed()
        plan = live.extend(doc, DAY, self.bars, self.values, self.sources)
        plan = paper.prepare(plan, {}, dict(positions={}, cash="60000", nav="60000"))
        plan.pop("analysis", None)
        live._save_state(doc, self.store.runtime)
        with self.store.tx() as conn:
            conn.execute(
                "INSERT INTO daily_plans VALUES(?,?,'closed',?,?,?,?,?)",
                (DAY, live.VERSION, "{}", plan["bond"], json.dumps(plan), plan["asof"], DAY),
            )
            conn.execute(
                "INSERT INTO paper_windows VALUES(?,?,?,?)",
                (DAY, "preopen", json.dumps({"plan": plan}), DAY),
            )
            frozen = live.migrate_checkpoint(conn, self.store.runtime)
        self.assertEqual(frozen["decision_day"], DAY)
        self.assertEqual(frozen["decision_state"]["last_target"], plan["signal"])

    def test_restore_drill_uses_archived_config_not_running_release(self):
        from modules.etf_workspace.dbp.strategy import corporate_actions

        folder = Path(backup.archive(self.store, "release-20261219T150000")["path"])
        with TemporaryDirectory() as empty:
            empty_path = Path(empty)
            with patch.object(live, "CONFIG", empty_path), patch.object(
                corporate_actions, "CONFIG_ACTIONS", empty_path / "missing.json"
            ):
                self.assertIsNone(backup.verify(folder)["decision_day"])

    def test_reverse_split_requires_adjusted_history(self):
        s = "159915"
        account.register_corporate_action(self.store, "paper", DAY, s, "0.5", "0", DAY)
        raw = self.bars[s, ""][live.BASE_ANCHOR][0]
        with self.assertRaisesRegex(ValueError, "分红或拆分"):
            self.start()
        self.bars[s, "qfq"][live.BASE_ANCHOR] = (2 * raw, 2 * raw, 100000)
        self.assertEqual(self.start()["plan"]["prices"][s], 2 * raw)

    def test_legacy_archive_rehearses_the_same_checkpoint_as_migration(self):
        doc = live.seed()
        view = live.extend(doc, DAY, self.bars, self.values, self.sources)
        plan = paper.prepare(view, {}, dict(positions={}, cash="60000", nav="60000"))
        live._save_state(doc, self.store.runtime)
        with self.store.tx() as c:
            c.execute("INSERT INTO daily_plans VALUES(?,?,'paper',?,?,?,?,?)",
                      (DAY, live.VERSION, "{}", plan["bond"], json.dumps(plan), plan["asof"], DAY))
            c.execute("INSERT INTO paper_windows VALUES(?,?,?,?)",
                      (DAY, "preopen", json.dumps({"plan": plan}), DAY))
            c.execute("DROP TABLE signal_checkpoints")
            c.execute("DROP TABLE paper_obligations")
        info = backup.archive(self.store, "release-20261220T094500")
        self.assertIsNone(info["ledger"]["signal_checkpoints"])
        path = Path(info["path"]) / backup.MANIFEST
        manifest = json.loads(path.read_text())
        manifest.pop("format")
        manifest["ledger"] = {k: info["ledger"][k] for k in backup.LEGACY_LEDGER}
        path.write_text(json.dumps(manifest))
        self.assertEqual(backup.verify(path.parent), info["restore_drill"])
        backup.migrate(self.store)
        self.assertEqual(backup.ledger(self.store.path), info["restore_drill"]["ledger"])

    def test_late_receipt_replaces_only_verified_day_backup_and_cannot_regress(self):
        self.commit(self.start())
        live.refresh_cache(self.store.runtime)
        with self.store.tx() as c:
            c.execute("INSERT INTO paper_sessions VALUES(?, '60000','0','[]',0,?)", (DAY, DAY))
        name = "daily-" + DAY
        first = backup.archive(self.store, name, day=DAY)
        folder = Path(first["path"])
        with self.store.tx() as c:
            c.execute("INSERT INTO paper_alerts VALUES(?,'review:close','accepted',1,?,'{}')", (DAY, DAY))
        with patch.object(backup, "_exchange", side_effect=OSError("disk failure")), self.assertRaises(OSError):
            backup.archive(self.store, name, day=DAY)
        self.assertEqual(backup.verify(folder)["ledger"], first["ledger"])
        backup.archive(self.store, name, day=DAY)
        expected = backup.ledger(self.store.path)
        self.assertEqual(backup.verify(folder)["ledger"], expected)
        with self.store.tx() as c:
            c.execute("DELETE FROM paper_alerts")
        with self.assertRaisesRegex(ValueError, "回执缺失"):
            backup.archive(self.store, name, day=DAY)
        self.assertEqual(backup.verify(folder)["ledger"], expected)

    def test_repeat_archive_detects_control_and_checkpoint_changes(self):
        self.commit(self.start())
        live.refresh_cache(self.store.runtime)
        name = "release-20261220T091500"
        folder = Path(backup.archive(self.store, name)["path"])
        with self.store.tx() as c:
            c.execute("UPDATE risk_state SET breaker_active=1")
        with self.assertRaisesRegex(ValueError, "冲突"):
            backup.archive(self.store, name)
        with self.store.tx() as c:
            c.execute("UPDATE risk_state SET breaker_active=0")
            c.execute("INSERT INTO paper_obligations(day,reason,phase,created_at) VALUES(?,?,?,?)",
                      (DAY, "test", "review", DAY))
        with self.assertRaisesRegex(ValueError, "冲突"):
            backup.archive(self.store, name)
        with self.store.tx() as c:
            c.execute("DELETE FROM paper_obligations")
            c.execute("DELETE FROM signal_checkpoints")
        with self.assertRaisesRegex(ValueError, "冲突"):
            backup.archive(self.store, name)
        self.assertEqual(backup.verify(folder)["decision_day"], DAY)
