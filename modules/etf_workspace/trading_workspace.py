"""Durable per-date/per-symbol plans and isolated monitoring contexts."""
from __future__ import annotations

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]


from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import copy
import json
from pathlib import Path

from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace.intraday_reversal_observer import reference_bindings
from modules.etf_workspace.storage import open_repository
from modules.etf_workspace.signal_research import POLICY,SOURCES


class PlanStore:
    def __init__(self, runtime, seed_config):
        self.seed_config = seed_config
        self.runtime = Path(runtime)
        self.path = self.runtime / "plans.json"
        self.db = open_repository(self.runtime)
        with monitor.locked(self.runtime):
            cfg = monitor.load_config(seed_config)
            cfg.setdefault("name", "中韩半导体ETF" if cfg["symbol"] == "sh513310" else cfg["symbol"])
            now = datetime.now(monitor.CN).isoformat()
            seed = {"version":1,"plans":[{"id":self.plan_id(cfg),"config":cfg,"status":"published",
                    "legacy_runtime":True,"revision":1,"created_at":now,"updated_at":now}]}
            self.db.initialize(seed)
            self.db.write_document(self.runtime / "research/rules.json", {"policy":POLICY,"sources":SOURCES})

    @staticmethod
    def plan_id(cfg):
        return cfg["plan_date"] + "_" + cfg["symbol"]

    def _read(self):
        return self.db.workspace()

    def _save(self, data):
        self.db.save_workspace(data)

    def all(self):
        with monitor.locked(self.runtime):
            return copy.deepcopy(self._read()["plans"])

    def context(self, plan):
        return self.runtime if plan.get("legacy_runtime") else self.runtime / "plan-runs" / plan["id"]

    def get(self, plan_id=None):
        plans = self.all()
        if plan_id:
            for plan in plans:
                if plan["id"] == plan_id:
                    return plan
            raise ValueError("计划不存在")
        today = datetime.now(monitor.CN).date().isoformat()
        current = sorted([p for p in plans if p["config"]["plan_date"] == today], key=lambda p: (p["status"] != "published", p["config"]["symbol"]))
        upcoming = sorted([p for p in plans if p["config"]["plan_date"] > today and p["status"] != "archived"], key=lambda p: (p["config"]["plan_date"], p["status"] != "published", p["config"]["symbol"]))
        past = sorted(plans, key=lambda p: p["config"]["plan_date"], reverse=True)
        candidates = current or upcoming or past
        if not candidates:
            raise ValueError("尚无交易计划")
        return candidates[0]



def fetch_plan_markets(plans, now):
    """Deduplicate common reference requests across plans within one polling cycle."""
    specs, bindings = {}, {}
    for plan in plans:
        cfg = plan["config"]
        refs = {"etf": {"source": "tencent", "symbol": cfg["symbol"]},
                **{name: spec for name, spec in monitor.reference_specs(cfg).items() if cfg['weights'][name]},
                **reference_bindings(cfg)}
        bindings[plan["id"]] = {}
        for name, spec in refs.items():
            key = (spec["source"], spec["symbol"])
            specs[key] = spec
            bindings[plan["id"]][name] = key
    feeds, errors = {}, {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {key: pool.submit(monitor.fetch_reference, spec, now) for key, spec in specs.items()}
        for key, future in jobs.items():
            try:
                feeds[key] = future.result()
            except Exception as exc:
                errors[key] = type(exc).__name__
    return {plan_id: ({name: feeds[key] for name, key in mapping.items() if key in feeds},
                     {name: errors[key] for name, key in mapping.items() if key in errors})
            for plan_id, mapping in bindings.items()}
