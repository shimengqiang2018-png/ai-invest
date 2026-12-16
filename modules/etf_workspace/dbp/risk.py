"""Risk guards for DBP execution suggestions."""

from __future__ import annotations

from decimal import Decimal as D
from datetime import datetime
from math import isfinite

from .store import CN, now_cn

DRAWDOWN_LIMIT = D("0.08")
BREAKER = "drawdown_circuit_breaker_8pct"


def drawdown(peak: D, nav: D) -> D:
    return max(D(0), (peak - nav) / peak)


def data_fresh(asof_iso: str | None, now: datetime | None = None, max_age_minutes: int = 30) -> bool:
    if not asof_iso:
        return False
    try:
        asof = datetime.fromisoformat(asof_iso)
    except ValueError:
        return False
    now = now or now_cn()
    if asof.tzinfo is None:
        asof = asof.replace(tzinfo=CN)
    age = (now - asof).total_seconds() / 60
    return 0 <= age <= max_age_minutes


def check_plan(
    weights: dict[str, float], risk_state: dict, data_ok: bool, drawdown: float | D
) -> tuple[bool, list[str]]:
    reasons = []
    if not data_ok:
        reasons.append("data_unavailable_or_stale")
    if int(risk_state.get("paused", 1)):
        reasons.append("kill_switch_paused")
    if not isfinite(drawdown) or any(not isfinite(float(v)) or float(v) < 0 for v in weights.values()):
        reasons.append("invalid_weight_or_drawdown")
    total = sum(float(v) for v in weights.values() if float(v) > 0)
    if total > 0.9500001:
        reasons.append("total_weight_exceeds_95pct")
    if any(float(v) > 0.6500001 for v in weights.values()):
        reasons.append("single_weight_exceeds_65pct")
    if "513100" in weights and "159941" in weights and weights["513100"] > 0 and weights["159941"] > 0:
        reasons.append("nasdaq_duplicate_exposure")
    if isfinite(drawdown) and D(str(drawdown)) >= DRAWDOWN_LIMIT:
        reasons.append(BREAKER)
    return not reasons, reasons


def validate_fill(side: str, shares: int, price: D, holdings: int, cash: D) -> tuple[bool, list[str]]:
    reasons = []
    if side not in ("buy", "sell"):
        reasons.append("invalid_side")
    if price <= 0:
        reasons.append("invalid_price")
    if side == "buy" and shares % 100 != 0:
        reasons.append("buy_must_be_100_share_lots")
    if shares <= 0:
        reasons.append("invalid_shares")
    if side == "sell" and shares > holdings:
        reasons.append("sell_exceeds_position")
    if side == "buy" and price * shares > cash:
        reasons.append("insufficient_cash")
    return not reasons, reasons
