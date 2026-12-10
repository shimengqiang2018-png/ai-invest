import copy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]/"tools"))
import modules.etf_workspace.intraday_t_monitor as m
import modules.etf_workspace.intraday_plan_runner as runner
from modules.etf_workspace.trading_workspace import PlanStore, fetch_plan_markets
import modules.etf_workspace.trading_workspace as workspace


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = m.load_config(m.DEFAULT_CONFIG)
        self.now = datetime.now(m.CN)
        self.cfg["plan_date"] = self.now.date().isoformat()
        self.seed = self.root/"seed.json"
        self.seed.write_text(json.dumps(self.cfg))
        self.store = PlanStore(self.root/"runtime", self.seed)

    def tearDown(self):
        self.temp.cleanup()

    def test_seed_migration_preserves_existing_ledger_and_only_once(self):
        with m.locked(self.store.runtime):
            state = m.load_state(self.store.runtime)
            state["base_reduction"] = 500
            m.save_state(self.store.runtime, state)
        again = PlanStore(self.store.runtime, self.seed)
        self.assertEqual(len(again.all()), 1)
        self.assertEqual(again.context(again.get()), self.store.runtime)
        self.assertEqual(m.load_state(self.store.runtime)["base_reduction"], 500)

    def fixture_plan(self, cfg, status="published"):
        data=self.store._read()
        plan={"id":self.store.plan_id(cfg),"config":cfg,"status":status,"revision":1,"legacy_runtime":False,
              "created_at":self.now.isoformat(),"updated_at":self.now.isoformat()}
        data["plans"]=[p for p in data["plans"] if p["id"]!=plan["id"]]+[plan]
        self.store._save(data)
        return plan

    def test_manual_plan_write_method_removed(self):
        self.assertFalse(hasattr(self.store,"save"))

    def test_registry_corruption_not_silently_reseeded(self):
        self.store.db.write_document(self.store.path,{})
        with self.assertRaises(ValueError):
            self.store.all()
        self.assertEqual(self.store.db.read_document(self.store.path), {})

    def test_reference_cache_deduplicates_multiple_etfs(self):
        other = self.fixture_plan({**copy.deepcopy(self.cfg), "symbol": "sh512880", "name": "证券ETF"})
        with patch.object(workspace.monitor, "fetch_reference", return_value="feed") as fetch:
            results = fetch_plan_markets(self.store.all(), self.now)
        self.assertEqual(fetch.call_count, 5)
        self.assertEqual(results[other["id"]][0]["etf"], "feed")

    def test_runner_does_not_monitor_drafts_and_future_does_not_fetch(self):
        base = self.store.get()
        self.fixture_plan(base["config"], "draft")
        cfg = {**copy.deepcopy(self.cfg), "plan_date": (self.now+timedelta(days=1)).date().isoformat()}
        future = self.fixture_plan(cfg)
        with patch.object(runner, "fetch_plan_markets") as fetch:
            runner.run_once(self.store, "console", self.now.replace(hour=10, minute=0))
        fetch.assert_not_called()
        report = m.storage.read_document(self.store.context(future)/"snapshot.json")
        self.assertEqual(report["status"], "plan_not_active")
        self.assertEqual(report["events"], [])

    def test_generic_etf_and_reference_validation(self):
        cfg = {**copy.deepcopy(self.cfg), "symbol": "sz159941", "reference_ids": {"chinext": "nasdaq_futures", "hynix": "chinext", "samsung": "hs300"}}
        self.assertEqual(m.validate_config(cfg)["symbol"], "sz159941")
        cfg["reference_ids"]["chinext"] = "http://internal"
        with self.assertRaises(ValueError):
            m.validate_config(cfg)

    def test_runner_rechecks_time_after_previous_notification_delay(self):
        from modules.etf_workspace.tests import test_intraday_t_monitor as fixtures
        base=fixtures.MonitorTests();base.setUp()
        # Only the two frozen fixture plans belong in this timing scenario.
        # The setup seed uses today's date and would otherwise add a future plan.
        registry=self.store._read();registry['plans']=[];self.store._save(registry)
        self.fixture_plan(base.cfg)
        self.fixture_plan({**copy.deepcopy(base.cfg),'symbol':'sz159941'})
        start=base.now+timedelta(seconds=118);clock=[start];feeds=base.snapshot()
        for feed in feeds.values():feed.quote_at=start-timedelta(seconds=119)
        markets={p['id']:(copy.deepcopy(feeds),{}) for p in self.store.all()}
        seen=[]
        class Clock:
            @staticmethod
            def now(tz):return clock[0]
        def process(report,state,cfg,runtime,now,channel,dry_run):
            seen.append(report);clock[0]+=timedelta(seconds=10)
        with patch.object(runner,'datetime',Clock),patch.object(runner,'fetch_plan_markets',return_value=markets),patch.object(runner.monitor,'process_report',side_effect=process):
            runner.run_once(self.store,'console',start)
        self.assertTrue(any(e['kind']=='BUY_T' for e in seen[0]['events']))
        self.assertEqual(seen[1]['status'],'unavailable')
        self.assertFalse(any(e['kind']=='BUY_T' for e in seen[1]['events']))


if __name__ == "__main__":
    unittest.main()
