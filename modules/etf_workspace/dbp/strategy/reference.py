"""Frozen DBP v1 reference decisions and metrics (parity source of truth)."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / "config"
REFERENCE_FILE = CONFIG / "reference_v1.json"
PRICES_FILE = CONFIG / "prices_20261201.json"


@lru_cache(None)
def reference():
    return json.loads(REFERENCE_FILE.read_text())


@lru_cache(None)
def reference_prices():
    return json.loads(PRICES_FILE.read_text())


def decisions():
    return reference()["reference_decisions"]


def latest_decision_on_or_before(day: str):
    keys = sorted(decisions())
    candidates = [d for d in keys if d <= day]
    if not candidates:
        return None, None
    d = candidates[-1]
    return d, dict(decisions()[d])


def target_for(day: str):
    """Return (effective_reference_day, weights) or raise ValueError if outside frozen range."""
    ref = reference()
    if day > ref["last_reference_date"]:
        raise ValueError(
            f"live signal adapter not configured for {day}; frozen DBP reference ends {ref['last_reference_date']}")
    return latest_decision_on_or_before(day)


def parity_summary():
    ref = reference()
    return {"strategy_version": ref["strategy_version"], "last_reference_date": ref["last_reference_date"],
            "metrics": ref["metrics"], "decisions": len(ref["reference_decisions"])}
