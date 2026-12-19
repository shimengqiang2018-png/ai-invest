#!/usr/bin/env python3
"""Validate the DBP Tongdaxin (TDX) adapter contracts and HTTP references.

The script is stdlib-only at import time.  It lazily imports the TDX adapter
(default ``modules.etf_workspace.dbp.strategy.tdx``), validates its ``daily``
and ``minutes`` outputs against the DBP data contract, and compares them with
public HTTP reference sources (Tencent fqkline / minute and Sina daily/minute).

Usage examples::

    python3 scripts/validate_dbp_tdx.py --symbols 518880,511010 --dates 2026-12-15
    python3 scripts/validate_dbp_tdx.py --symbols 518880 --dates 2016-07-21 --allow-unverified
    python3 scripts/validate_dbp_tdx.py --symbols 511010 --daily-only
    python3 scripts/validate_dbp_tdx.py --self-test
    python3 scripts/validate_dbp_tdx.py --dry-run --json-out /tmp/dbp_tdx.json

Exit codes:
    0  all checks passed (or only unverified checks with --allow-unverified)
    1  a contract or reference mismatch was found
    2  adapter/reference error, missing reference, or configuration error
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import inspect
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SHANGHAI = timezone(timedelta(hours=8))
DEFAULT_ADAPTER_MODULE = "modules.etf_workspace.dbp.strategy.tdx"
DEFAULT_SYMBOLS = ("518880", "511010")
DEFAULT_DRY_RUN_DAY = "2026-12-15"
TENCENT_BASES = (
    "https://web.ifzq.gtimg.cn",
    "https://ifzq.gtimg.cn",
    "https://proxy.finance.qq.com/ifzqgtimg",
)
SINA_DAILY_URL = (
    "https://quotes.sina.cn/cn/api/json_v2.php/"
    "CN_MarketDataService.getKLineData?symbol={name}&scale={scale}&ma=no&datalen={count}"
)
SINA_QFQ_URL = "https://finance.sina.com.cn/realstock/company/{name}/qfq.js"
LOCAL_TDX_SITE = (
    Path.home()
    / ".local/share/uv/tools/tdx-mcp/lib/python3.12/site-packages"
)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SYMBOL_RE = re.compile(r"^\d{6}$")

# A-share continuous auction minute labels expected from the TDX tick chart:
# 09:31..11:30 (120 bars) + 13:01..15:00 (120 bars) = 240 bars.
SESSION_STAMPS = tuple(
    f"{m // 60:02d}{m % 60:02d}"
    for m in (*range(571, 691), *range(781, 901))
)
SESSION_SET = frozenset(SESSION_STAMPS)
MINUTE_BARS = len(SESSION_STAMPS)


def _short(text: Any, limit: int = 300) -> str:
    value = str(text).strip().replace("\n", " ")
    if len(value) > limit:
        value = value[:limit] + "…"
    return value


def _local_exchange_code(symbol: str) -> str:
    return ("sh" if symbol.startswith("5") else "sz") + symbol


def normalize_symbol(value: str) -> str:
    raw = str(value).strip().lower()
    if raw.startswith(("sh", "sz", "bj")):
        raw = raw[2:]
    if not SYMBOL_RE.match(raw):
        raise ValueError(f"invalid symbol: {value!r}")
    return raw


def parse_iso_day(value: str) -> date:
    text = str(value).strip()
    if not DATE_RE.match(text):
        raise ValueError(f"invalid date (expected YYYY-MM-DD): {value!r}")
    return date.fromisoformat(text)


@dataclass(frozen=True)
class Tolerances:
    daily_price_abs: float = 0.005
    daily_price_rel: float = 1e-4
    daily_volume_abs: float = 500.0
    daily_volume_rel: float = 1e-5
    minute_price_abs: float = 0.01
    minute_price_rel: float = 2e-4
    minute_total_volume_abs: float = 1000.0
    minute_total_volume_rel: float = 1e-4
    minute_current_volume_abs: float = 100000.0
    minute_current_volume_rel: float = 0.02
    minute_l1_rel: float = 0.10
    crosscheck_close_abs: float = 0.01
    crosscheck_close_rel: float = 2e-4
    crosscheck_volume_abs: float = 1000.0
    crosscheck_volume_rel: float = 1e-4

    def price_tolerance(self, reference_price: float, *, minute: bool = False) -> float:
        if minute:
            return max(self.minute_price_abs, self.minute_price_rel * abs(reference_price))
        return max(self.daily_price_abs, self.daily_price_rel * abs(reference_price))

    def volume_tolerance(self, reference_volume: float, *, minute: bool = False) -> float:
        if minute:
            return max(
                self.minute_total_volume_abs,
                self.minute_total_volume_rel * max(abs(reference_volume), 1.0),
            )
        return max(
            self.daily_volume_abs,
            self.daily_volume_rel * max(abs(reference_volume), 1.0),
        )

    def crosscheck_close_tolerance(self, reference_close: float) -> float:
        return max(
            self.crosscheck_close_abs,
            self.crosscheck_close_rel * abs(reference_close),
        )

    def crosscheck_volume_tolerance(self, reference_volume: float) -> float:
        return max(
            self.crosscheck_volume_abs,
            self.crosscheck_volume_rel * max(abs(reference_volume), 1.0),
        )

    def to_dict(self) -> dict[str, float]:
        return {
            name: getattr(self, name)
            for name in self.__dataclass_fields__  # type: ignore[attr-defined]
        }


@dataclass
class ValidationOptions:
    symbols: list[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    dates: list[str] = field(default_factory=list)
    daily_dates: list[str] = field(default_factory=list)
    skip_daily: bool = False
    skip_minutes: bool = False
    min_daily_rows: int = 21
    reference_mode: str = "auto"  # auto | tencent | sina | none
    reference_daily_count: int = 200
    timeout: float = 8.0
    allow_unverified: bool = False
    today: str | None = None
    full_day: bool = False


class ReferenceUnavailable(RuntimeError):
    """Raised when no HTTP reference source can provide usable data."""


# ---------------------------------------------------------------------------
# Lazy adapter loading
# ---------------------------------------------------------------------------


def load_adapter(spec: str, add_paths: list[str] | None = None) -> tuple[Any, dict[str, Any]]:
    """Import the adapter lazily.  Accepts a dotted module name or a .py path."""
    repo_root = Path(__file__).resolve().parents[1]
    paths = [repo_root]
    paths.extend(Path(p) for p in (add_paths or []))
    if LOCAL_TDX_SITE.is_dir():
        paths.append(LOCAL_TDX_SITE)
    for path in paths:
        text = str(path)
        if text not in sys.path:
            sys.path.insert(0, text)

    spec_text = str(spec).strip()
    if not spec_text:
        raise RuntimeError("empty adapter module spec")
    path = Path(spec_text)
    if spec_text.endswith(".py") or path.is_file():
        resolved = path if path.is_absolute() else (Path.cwd() / path)
        resolved = resolved.resolve()
        module_name = "_dbp_tdx_validation_adapter"
        module_spec = importlib.util.spec_from_file_location(module_name, str(resolved))
        if module_spec is None or module_spec.loader is None:
            raise RuntimeError(f"cannot load adapter file: {resolved}")
        module = importlib.util.module_from_spec(module_spec)
        sys.modules[module_name] = module
        try:
            module_spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
        meta = {"spec": spec_text, "resolved": str(resolved)}
    else:
        module = importlib.import_module(spec_text)
        meta = {
            "spec": spec_text,
            "resolved": getattr(module, "__file__", None),
        }

    for name in ("daily", "minutes"):
        if not callable(getattr(module, name, None)):
            raise RuntimeError(f"adapter missing callable {name}()")
    return module, meta


# ---------------------------------------------------------------------------
# Contract validation
# ---------------------------------------------------------------------------


def _normalize_day_key(raw_key: Any) -> str:
    if isinstance(raw_key, datetime):
        return raw_key.date().isoformat()
    if isinstance(raw_key, date):
        return raw_key.isoformat()
    text = str(raw_key).strip()
    return text[:10] if len(text) >= 10 else text


def validate_daily_contract(
    payload: Any,
    *,
    min_rows: int = 21,
    today: date | None = None,
) -> dict[str, Any]:
    """Validate ``{date: (close, high, shares)}`` and normalise keys to ISO."""
    errors: list[str] = []
    warnings: list[str] = []
    rows: dict[str, tuple[float, float, float]] = {}
    today = today or date.today()

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "rows": rows,
            "count": 0,
            "min_date": None,
            "max_date": None,
            "errors": [f"daily payload is not a mapping ({type(payload).__name__})"],
            "warnings": warnings,
        }

    for raw_key, value in payload.items():
        day_text = _normalize_day_key(raw_key)
        try:
            parsed_day = parse_iso_day(day_text)
        except ValueError:
            errors.append(f"invalid daily date key: {raw_key!r}")
            continue
        if parsed_day > today:
            errors.append(f"daily date is in the future: {day_text}")
        if parsed_day.weekday() >= 5:
            errors.append(f"daily date falls on a weekend: {day_text}")
        if day_text in rows:
            errors.append(f"duplicate daily date key after normalisation: {day_text}")
            continue
        if not isinstance(value, (list, tuple)) or len(value) != 3:
            errors.append(f"{day_text}: daily row must be a 3-tuple")
            continue
        try:
            close = float(value[0])
            high = float(value[1])
            qty = float(value[2])
        except (TypeError, ValueError):
            errors.append(f"{day_text}: daily row has non-numeric fields")
            continue
        if not math.isfinite(close) or close <= 0:
            errors.append(f"{day_text}: invalid close {close!r}")
        if not math.isfinite(high) or high <= 0:
            errors.append(f"{day_text}: invalid high {high!r}")
        elif math.isfinite(close) and close > 0 and high + 1e-6 < close:
            errors.append(f"{day_text}: high {high} below close {close}")
        if not math.isfinite(qty) or qty < 0:
            errors.append(f"{day_text}: invalid volume {qty!r}")
        elif qty == 0:
            warnings.append(f"{day_text}: zero daily volume")
        if (
            math.isfinite(close)
            and close > 0
            and math.isfinite(high)
            and high > 0
            and math.isfinite(qty)
            and qty >= 0
        ):
            rows[day_text] = (close, high, qty)

    if not rows:
        errors.append("daily payload is empty")
    elif len(rows) < min_rows:
        errors.append(
            f"daily payload has {len(rows)} rows, fewer than required {min_rows}"
        )

    ordered = {day: rows[day] for day in sorted(rows)}
    days = sorted(ordered)
    return {
        "ok": not errors,
        "rows": ordered,
        "count": len(ordered),
        "min_date": days[0] if days else None,
        "max_date": days[-1] if days else None,
        "errors": errors,
        "warnings": warnings,
    }


def validate_minute_contract(
    payload: Any,
    day: str,
    *,
    today: date | None = None,
    full_day: bool = False,
) -> dict[str, Any]:
    """Validate ``{HHMM: (price, shares)}`` for a trading day."""
    errors: list[str] = []
    warnings: list[str] = []
    rows: dict[str, tuple[float, int]] = {}
    today = today or date.today()

    try:
        parsed_day = parse_iso_day(day)
    except ValueError as error:
        return {
            "ok": False,
            "rows": rows,
            "count": 0,
            "min_stamp": None,
            "max_stamp": None,
            "errors": [str(error)],
            "warnings": warnings,
        }
    if parsed_day > today:
        errors.append(f"minute date is in the future: {day}")
    if parsed_day.weekday() >= 5:
        errors.append(f"minute date falls on a weekend: {day}")

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "rows": rows,
            "count": 0,
            "min_stamp": None,
            "max_stamp": None,
            "errors": errors + [f"minute payload is not a mapping ({type(payload).__name__})"],
            "warnings": warnings,
        }
    if not payload:
        errors.append("minute payload is empty")

    for raw_stamp, value in payload.items():
        stamp = str(raw_stamp).strip()
        if len(stamp) != 4 or not stamp.isdigit():
            errors.append(f"invalid minute stamp: {raw_stamp!r}")
            continue
        if stamp not in SESSION_SET:
            errors.append(f"minute stamp outside session: {stamp}")
            continue
        if stamp in rows:
            errors.append(f"duplicate minute stamp after normalisation: {stamp}")
            continue
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            errors.append(f"{stamp}: minute row must be a 2-tuple")
            continue
        try:
            price = float(value[0])
            volume = float(value[1])
        except (TypeError, ValueError):
            errors.append(f"{stamp}: minute row has non-numeric fields")
            continue
        if not math.isfinite(price) or price <= 0:
            errors.append(f"{stamp}: invalid price {price!r}")
        if not math.isfinite(volume) or volume < 0:
            errors.append(f"{stamp}: invalid volume {volume!r}")
        elif abs(volume - round(volume)) > 1e-6:
            errors.append(f"{stamp}: volume must be an integer share count ({volume!r})")
        if (
            math.isfinite(price)
            and price > 0
            and math.isfinite(volume)
            and volume >= 0
            and abs(volume - round(volume)) <= 1e-6
        ):
            rows[stamp] = (price, int(round(volume)))

    ordered = {stamp: rows[stamp] for stamp in sorted(rows)}
    stamps = sorted(ordered)
    if errors:
        return {
            "ok": False,
            "rows": ordered,
            "count": len(ordered),
            "min_stamp": stamps[0] if stamps else None,
            "max_stamp": stamps[-1] if stamps else None,
            "errors": errors,
            "warnings": warnings,
        }

    if full_day or parsed_day < today:
        if len(ordered) != MINUTE_BARS or set(ordered) != SESSION_SET:
            missing = sorted(SESSION_SET - set(ordered))
            extra = sorted(set(ordered) - SESSION_SET)
            errors.append(
                "complete day requires 240 session bars, got "
                f"{len(ordered)}"
                + (f"; missing={missing[:8]}" if missing else "")
                + (f"; extra={extra[:8]}" if extra else "")
            )
    else:
        if len(ordered) > MINUTE_BARS:
            errors.append(f"minute payload has too many bars: {len(ordered)}")
        elif stamps and tuple(stamps) != SESSION_STAMPS[: len(stamps)]:
            errors.append("current-day partial minutes must be a contiguous prefix from 0931")

    return {
        "ok": not errors,
        "rows": ordered,
        "count": len(ordered),
        "min_stamp": stamps[0] if stamps else None,
        "max_stamp": stamps[-1] if stamps else None,
        "errors": errors,
        "warnings": warnings,
    }


def _public_contract(contract: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": contract["ok"],
        "count": contract["count"],
        "min_date": contract.get("min_date"),
        "max_date": contract.get("max_date"),
        "min_stamp": contract.get("min_stamp"),
        "max_stamp": contract.get("max_stamp"),
        "errors": list(contract["errors"]),
        "warnings": list(contract["warnings"]),
    }


# ---------------------------------------------------------------------------
# HTTP reference sources (stdlib only)
# ---------------------------------------------------------------------------


class ReferenceResult:
    __slots__ = ("source", "rows", "errors")

    def __init__(self, source: str, rows: dict[str, Any], errors: list[str] | None = None):
        self.source = source
        self.rows = rows
        self.errors = errors or []

    def as_meta(self) -> dict[str, Any]:
        return {"source": self.source, "rows": len(self.rows)}


def _http_text(url: str, timeout: float) -> str:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8-sig")


def _describe_url_error(url: str, error: Exception) -> str:
    host = url.split("//", 1)[-1].split("/", 1)[0]
    if isinstance(error, HTTPError):
        return f"{host} HTTP {error.code}"
    return f"{host} {type(error).__name__}" + (
        f": {_short(error, 100)}" if str(error).strip() else ""
    )


def _parse_tencent_daily_rows(node: dict[str, Any], adjusted: bool) -> dict[str, tuple[float, float, float]]:
    if adjusted:
        rows = node.get("qfqday") or node.get("day") or []
    else:
        rows = node.get("day") or []
    out: dict[str, tuple[float, float, float]] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        day = str(row[0])[:10]
        if not DATE_RE.match(day):
            continue
        try:
            close = float(row[2])
            high = float(row[3])
            lots = float(row[5])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(close) and close > 0):
            continue
        if not (math.isfinite(high) and high > 0):
            continue
        if not (math.isfinite(lots) and lots >= 0):
            continue
        # Tencent fqkline volume is in lots (手); contract uses shares.
        out[day] = (close, high, lots * 100.0)
    return out


def fetch_tencent_daily(
    symbol: str,
    adjusted: bool,
    *,
    start: str | None = None,
    end: str | None = None,
    count: int = 200,
    timeout: float = 8.0,
) -> ReferenceResult:
    name = _local_exchange_code(symbol)
    adj = "qfq" if adjusted else ""
    if start or end:
        param = f"{name},day,{start or ''},{end or ''},{count},{adj}"
    else:
        param = f"{name},day,,,{count},{adj}"
    errors: list[str] = []
    for base in TENCENT_BASES:
        url = f"{base}/appstock/app/fqkline/get?param={param}"
        try:
            raw = _http_text(url, timeout)
            data = json.loads(raw)
            node = data["data"][name]
            rows = _parse_tencent_daily_rows(node, adjusted)
            if not rows:
                raise ValueError("empty rows")
            return ReferenceResult("tencent", rows, errors)
        except Exception as error:  # try next mirror
            errors.append(_describe_url_error(url, error))
    raise ReferenceUnavailable(
        f"Tencent daily unavailable for {symbol} ({' ; '.join(errors)})"
    )


def fetch_sina_daily(
    symbol: str,
    adjusted: bool,
    *,
    start: str | None = None,
    end: str | None = None,
    timeout: float = 8.0,
) -> ReferenceResult:
    name = _local_exchange_code(symbol)
    url = SINA_DAILY_URL.format(name=name, scale=240, count=1023)
    try:
        raw = _http_text(url, timeout)
        rows = json.loads(raw)
    except Exception as error:
        raise ReferenceUnavailable(
            f"Sina daily unavailable for {symbol} ({_describe_url_error(url, error)})"
        ) from error
    if not isinstance(rows, list) or not rows:
        raise ReferenceUnavailable(f"Sina daily returned no rows for {symbol}")

    factors: list[tuple[str, float, float]] | None = None
    if adjusted:
        factor_url = SINA_QFQ_URL.format(name=name)
        try:
            text = _http_text(factor_url, timeout)
            brace = text.find("{")
            if brace < 0:
                raise ValueError("missing JSON object")
            doc, _ = json.JSONDecoder().raw_decode(text[brace:])
            factor_rows = doc.get("data") or []
            parsed = []
            for item in factor_rows:
                day = str(item.get("d", ""))[:10]
                if not DATE_RE.match(day):
                    raise ValueError("bad factor date")
                split = float(item.get("s") if item.get("s") not in (None, "") else 1.0)
                dividend = float(item.get("u") if item.get("u") not in (None, "") else 0.0)
                if not math.isfinite(split) or split <= 0 or not math.isfinite(dividend):
                    raise ValueError("bad factor value")
                parsed.append((day, split, dividend))
            if not parsed:
                raise ValueError("empty factor data")
            factors = sorted(parsed)
        except Exception as error:
            raise ReferenceUnavailable(
                f"Sina qfq factors unavailable for {symbol} "
                f"({_describe_url_error(factor_url, error)})"
            ) from error

    out: dict[str, tuple[float, float, float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = str(row.get("day", ""))[:10]
        if not DATE_RE.match(day):
            continue
        if start and day < start:
            continue
        if end and day > end:
            continue
        try:
            close = float(row["close"])
            high = float(row["high"])
            volume = float(row["volume"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(close) and close > 0 and math.isfinite(high) and high > 0):
            continue
        if not (math.isfinite(volume) and volume >= 0):
            continue
        if factors is not None:
            chosen = factors[0]
            for item in factors:
                if item[0] <= day:
                    chosen = item
                else:
                    break
            _, split, dividend = chosen
            if split <= 0:
                raise ReferenceUnavailable("Sina qfq factor has non-positive split")
            close = round(close / split - dividend, 4)
            high = round(high / split - dividend, 4)
            if close <= 0 or high <= 0:
                raise ReferenceUnavailable("Sina qfq adjusted price is non-positive")
        out[day] = (close, high, volume)
    if not out:
        raise ReferenceUnavailable(f"Sina daily has no rows in range for {symbol}")
    return ReferenceResult("sina", out)


def fetch_sina_minutes(symbol: str, day: str, *, timeout: float = 8.0) -> ReferenceResult:
    name = _local_exchange_code(symbol)
    url = SINA_DAILY_URL.format(name=name, scale=1, count=500)
    try:
        raw = _http_text(url, timeout)
        rows = json.loads(raw)
    except Exception as error:
        raise ReferenceUnavailable(
            f"Sina minutes unavailable for {symbol} {day} "
            f"({_describe_url_error(url, error)})"
        ) from error
    if not isinstance(rows, list) or not rows:
        raise ReferenceUnavailable(f"Sina minutes returned no rows for {symbol}")
    out: dict[str, tuple[float, int]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        stamp = str(row.get("day", ""))
        if not stamp.startswith(day + " "):
            continue
        hm = stamp[11:16].replace(":", "")
        if len(hm) != 4 or not hm.isdigit():
            continue
        try:
            price = float(row["close"])
            shares = int(round(float(row["volume"])))
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(price) and price > 0) or shares < 0:
            continue
        out[hm] = (price, shares)
    if not out:
        raise ReferenceUnavailable(f"Sina minutes have no bars for {symbol} {day}")
    return ReferenceResult("sina", out)


def fetch_tencent_minutes(symbol: str, day: str, *, timeout: float = 8.0) -> ReferenceResult:
    name = _local_exchange_code(symbol)
    errors: list[str] = []
    for base in TENCENT_BASES:
        url = f"{base}/appstock/app/minute/query?code={name}"
        try:
            raw = _http_text(url, timeout)
            data = json.loads(raw)
            block = data["data"][name]["data"]
            if str(block.get("date", "")) != day.replace("-", ""):
                raise ValueError(
                    f"not the requested day (got {block.get('date')!r})"
                )
            out: dict[str, tuple[float, int]] = {}
            previous = 0
            for line in block.get("data", []):
                parts = str(line).split()
                if len(parts) < 3:
                    continue
                stamp = parts[0]
                if stamp > "1500":
                    break
                price = float(parts[1])
                total_lots = float(parts[2])
                shares = int(round(total_lots * 100))
                if shares < previous or (out and stamp <= next(reversed(out))):
                    raise ValueError("invalid minute sequence or cumulative volume")
                if not (math.isfinite(price) and price > 0):
                    raise ValueError("invalid minute price")
                out[stamp] = (price, shares - previous)
                previous = shares
            if not out:
                raise ValueError("empty minute rows")
            return ReferenceResult("tencent", out, errors)
        except Exception as error:
            errors.append(_describe_url_error(url, error))
    raise ReferenceUnavailable(
        f"Tencent minutes unavailable for {symbol} {day} ({' ; '.join(errors)})"
    )


class HttpReference:
    """Composite reference client for Tencent/Sina daily and minute data."""

    def __init__(self, mode: str = "auto", timeout: float = 8.0):
        self.mode = mode
        self.timeout = timeout

    def daily(
        self,
        symbol: str,
        adjusted: bool = False,
        *,
        start: str | None = None,
        end: str | None = None,
        count: int = 200,
    ) -> ReferenceResult:
        if self.mode == "tencent":
            order = ("tencent",)
        elif self.mode == "sina":
            order = ("sina",)
        else:
            order = ("tencent", "sina")
        errors: list[str] = []
        for source in order:
            try:
                if source == "tencent":
                    return fetch_tencent_daily(
                        symbol,
                        adjusted,
                        start=start,
                        end=end,
                        count=count,
                        timeout=self.timeout,
                    )
                return fetch_sina_daily(
                    symbol,
                    adjusted,
                    start=start,
                    end=end,
                    timeout=self.timeout,
                )
            except ReferenceUnavailable as error:
                errors.append(str(error))
            except Exception as error:
                errors.append(f"{source} {type(error).__name__}: {_short(error)}")
        raise ReferenceUnavailable(
            f"daily reference unavailable for {symbol} "
            f"{'qfq' if adjusted else 'raw'} ({' | '.join(errors)})"
        )

    def minutes(self, symbol: str, day: str, *, full_day=False) -> ReferenceResult:
        if self.mode == "tencent":
            order = ("tencent",)
        elif self.mode == "sina":
            order = ("sina",)
        else:
            order = ("sina", "tencent")
        errors: list[str] = []
        for source in order:
            try:
                fetch = fetch_sina_minutes if source == "sina" else fetch_tencent_minutes
                result = fetch(symbol, day, timeout=self.timeout)
                missing = sorted(SESSION_SET - result.rows.keys())
                if full_day and self.mode == "auto" and missing:
                    # Decide eligibility before comparing to TDX. Never switch
                    # providers merely because a complete reference disagrees.
                    total = sum(qty for _, qty in result.rows.values())
                    errors.append(f"{source} incomplete: missing={missing}, total={total}")
                    continue
                result.errors.extend(errors)
                return result
            except ReferenceUnavailable as error:
                errors.append(str(error))
            except Exception as error:
                errors.append(f"{source} {type(error).__name__}: {_short(error)}")
        raise ReferenceUnavailable(
            f"minute reference unavailable for {symbol} {day} ({' | '.join(errors)})"
        )


# ---------------------------------------------------------------------------
# Comparison helpers
# ---------------------------------------------------------------------------


def _track_max(current: tuple[float, str | None], value: float, day: str) -> tuple[float, str | None]:
    if current[1] is None or value > current[0]:
        return value, day
    return current


def compare_daily_rows(
    adapter_rows: dict[str, tuple[float, float, float]],
    reference_rows: dict[str, tuple[float, float, float]],
    dates: list[str],
    tolerances: Tolerances,
) -> dict[str, Any]:
    max_close = (0.0, None)
    max_high = (0.0, None)
    max_volume = (0.0, None)
    max_volume_rel = (0.0, None)
    close_violations = 0
    high_violations = 0
    volume_violations = 0
    examples: list[dict[str, Any]] = []

    for day in dates:
        a_close, a_high, a_qty = adapter_rows[day]
        r_close, r_high, r_qty = reference_rows[day]

        for field_name, a_value, r_value, bucket in (
            ("close", a_close, r_close, "price"),
            ("high", a_high, r_high, "price"),
        ):
            diff = abs(a_value - r_value)
            limit = tolerances.price_tolerance(r_value, minute=False)
            if field_name == "close":
                max_close = _track_max(max_close, diff, day)
                if diff > limit:
                    close_violations += 1
            else:
                max_high = _track_max(max_high, diff, day)
                if diff > limit:
                    high_violations += 1
            if diff > limit and len(examples) < 5:
                examples.append(
                    {
                        "date": day,
                        "field": field_name,
                        "adapter": a_value,
                        "reference": r_value,
                        "diff": round(diff, 6),
                        "tolerance": round(limit, 6),
                    }
                )

        v_diff = abs(a_qty - r_qty)
        v_rel = v_diff / max(abs(r_qty), 1.0)
        v_limit = tolerances.volume_tolerance(r_qty, minute=False)
        max_volume = _track_max(max_volume, v_diff, day)
        max_volume_rel = _track_max(max_volume_rel, v_rel, day)
        if v_diff > v_limit:
            volume_violations += 1
            if len(examples) < 5:
                examples.append(
                    {
                        "date": day,
                        "field": "volume",
                        "adapter": a_qty,
                        "reference": r_qty,
                        "diff": round(v_diff, 3),
                        "tolerance": round(v_limit, 3),
                    }
                )

    return {
        "compared_dates": len(dates),
        "max_close_diff": round(max_close[0], 6),
        "max_close_diff_date": max_close[1],
        "max_high_diff": round(max_high[0], 6),
        "max_high_diff_date": max_high[1],
        "max_volume_diff": round(max_volume[0], 3),
        "max_volume_diff_date": max_volume[1],
        "max_volume_rel_diff": round(max_volume_rel[0], 9),
        "close_violations": close_violations,
        "high_violations": high_violations,
        "volume_violations": volume_violations,
        "examples": examples,
    }


def compare_minute_rows(
    adapter_rows: dict[str, tuple[float, int]],
    reference_rows: dict[str, tuple[float, int]],
    tolerances: Tolerances,
    *,
    current_day: bool = False,
) -> dict[str, Any]:
    common = sorted(set(adapter_rows) & set(reference_rows))
    max_price = (0.0, None)
    price_violations = 0
    examples: list[dict[str, Any]] = []
    for stamp in common:
        a_price, _ = adapter_rows[stamp]
        r_price, _ = reference_rows[stamp]
        diff = abs(a_price - r_price)
        limit = tolerances.price_tolerance(r_price, minute=True)
        max_price = _track_max(max_price, diff, stamp)
        if diff > limit:
            price_violations += 1
            if len(examples) < 5:
                examples.append(
                    {
                        "stamp": stamp,
                        "field": "price",
                        "adapter": a_price,
                        "reference": r_price,
                        "diff": round(diff, 6),
                        "tolerance": round(limit, 6),
                    }
                )

    adapter_total = sum(v[1] for v in adapter_rows.values())
    reference_total = sum(v[1] for v in reference_rows.values())
    total_diff = abs(adapter_total - reference_total)
    if current_day:
        # Intraday snapshots of the live day are not taken at the same instant;
        # allow a 2% volume drift while still catching unit errors (100x).
        total_limit = max(
            tolerances.minute_current_volume_abs,
            tolerances.minute_current_volume_rel * max(reference_total, 1.0),
        )
    else:
        total_limit = tolerances.volume_tolerance(reference_total, minute=True)
    total_rel = total_diff / max(reference_total, 1.0)

    union = set(adapter_rows) | set(reference_rows)
    l1 = 0.0
    for stamp in union:
        a_vol = adapter_rows.get(stamp, (0.0, 0))[1]
        r_vol = reference_rows.get(stamp, (0.0, 0))[1]
        l1 += abs(a_vol - r_vol)
    l1_rel = l1 / max(reference_total, 1.0)

    return {
        "common_bars": len(common),
        "adapter_bars": len(adapter_rows),
        "reference_bars": len(reference_rows),
        "reference_missing_bars": len(set(adapter_rows) - set(reference_rows)),
        "adapter_missing_bars": len(set(reference_rows) - set(adapter_rows)),
        "max_price_diff": round(max_price[0], 6),
        "max_price_diff_stamp": max_price[1],
        "price_violations": price_violations,
        "adapter_total_volume": adapter_total,
        "reference_total_volume": reference_total,
        "total_volume_diff": total_diff,
        "total_volume_rel_diff": round(total_rel, 9),
        "total_volume_tolerance": round(total_limit, 3),
        "volume_l1": round(l1, 3),
        "volume_l1_rel": round(l1_rel, 6),
        "examples": examples,
    }


# ---------------------------------------------------------------------------
# Adapter calls and checks
# ---------------------------------------------------------------------------


def _call_adapter_daily(adapter: Any, symbol: str, adjusted: bool) -> tuple[Any, str | None]:
    try:
        return adapter.daily(symbol, adjusted=adjusted), None
    except Exception as error:
        return None, f"{type(error).__name__}: {_short(error)}"


def check_daily(
    symbol: str,
    adjusted: bool,
    fetch_result: tuple[Any, str | None],
    ref_client: Any,
    options: ValidationOptions,
    tolerances: Tolerances,
    today: date,
    raw_rows: dict[str, tuple[float, float, float]] | None = None,
) -> tuple[dict[str, Any], dict[str, tuple[float, float, float]] | None]:
    label = "qfq" if adjusted else "raw"
    check: dict[str, Any] = {
        "kind": "daily",
        "symbol": symbol,
        "adjusted": bool(adjusted),
        "label": label,
        "status": "pass",
        "errors": [],
        "warnings": [],
        "contract": {},
        "reference": {"enabled": options.reference_mode != "none", "status": "pending"},
        "metrics": {},
    }
    data, fetch_error = fetch_result
    if fetch_error is not None:
        check["status"] = "error"
        check["errors"].append(f"adapter daily({symbol}, adjusted={adjusted}) failed: {fetch_error}")
        return check, None

    contract = validate_daily_contract(
        data, min_rows=options.min_daily_rows, today=today
    )
    check["contract"] = _public_contract(contract)
    check["warnings"].extend(contract["warnings"])
    if contract["errors"]:
        check["status"] = "fail"
        check["errors"].extend(contract["errors"])
        return check, None

    rows = contract["rows"]
    if adjusted and raw_rows is not None:
        raw_dates = set(raw_rows)
        qfq_dates = set(rows)
        if raw_dates != qfq_dates:
            missing = sorted(raw_dates - qfq_dates)
            extra = sorted(qfq_dates - raw_dates)
            message = (
                "raw/qfq date coverage differs"
                + (f"; missing in qfq={missing[:5]}" if missing else "")
                + (f"; extra in qfq={extra[:5]}" if extra else "")
            )
            check["errors"].append(message)
        for day in sorted(raw_dates & qfq_dates):
            raw_qty = raw_rows[day][2]
            qfq_qty = rows[day][2]
            limit = tolerances.volume_tolerance(raw_qty, minute=False)
            if abs(raw_qty - qfq_qty) > limit:
                check["errors"].append(
                    f"{day}: raw/qfq volume differs ({raw_qty} vs {qfq_qty})"
                )
                break
        if check["errors"]:
            check["status"] = "fail"
            return check, rows

    if options.reference_mode == "none":
        check["reference"] = {"enabled": False, "status": "disabled", "errors": []}
        check["warnings"].append("reference comparison disabled (--reference none)")
        return check, rows

    requested = list(options.daily_dates)
    try:
        if requested:
            start_day = min(parse_iso_day(d) for d in requested)
            end_day = max(parse_iso_day(d) for d in requested)
            reference = ref_client.daily(
                symbol,
                adjusted,
                start=(start_day - timedelta(days=10)).isoformat(),
                end=(end_day + timedelta(days=10)).isoformat(),
                count=max(640, options.reference_daily_count),
            )
        else:
            reference = ref_client.daily(
                symbol,
                adjusted,
                count=options.reference_daily_count,
            )
    except ReferenceUnavailable as error:
        check["reference"] = {
            "enabled": True,
            "status": "unavailable",
            "errors": [str(error)],
        }
        check["status"] = "unverified"
        return check, rows

    ref_rows = reference.rows
    reference_meta: dict[str, Any] = {
        "enabled": True,
        "status": "ok",
        "source": getattr(reference, "source", None),
        "reference_dates": len(ref_rows),
        "errors": [],
    }
    if not ref_rows:
        reference_meta["status"] = "unavailable"
        reference_meta["errors"].append("reference returned no rows")
        check["reference"] = reference_meta
        check["status"] = "unverified"
        return check, rows

    missing_in_reference: list[str] = []
    missing_in_adapter: list[str] = []
    if requested:
        missing_in_adapter = [d for d in requested if d not in rows]
        missing_in_reference = [d for d in requested if d not in ref_rows]
        if missing_in_adapter:
            check["errors"].append(
                f"adapter missing requested daily dates: {missing_in_adapter[:8]}"
            )
        if missing_in_reference:
            reference_meta["errors"].append(
                f"reference missing requested daily dates: {missing_in_reference[:8]}"
            )
        compare_dates = [d for d in requested if d in rows and d in ref_rows]
    else:
        adapter_dates = set(rows)
        reference_dates = set(ref_rows)
        compare_dates = sorted(adapter_dates & reference_dates)
        if compare_dates:
            lo = max(min(adapter_dates), min(reference_dates))
            hi = min(max(adapter_dates), max(reference_dates))
            expected_adapter = {d for d in reference_dates if lo <= d <= hi}
            expected_reference = {d for d in adapter_dates if lo <= d <= hi}
            missing_in_adapter = sorted(expected_adapter - adapter_dates)
            missing_in_reference = sorted(expected_reference - reference_dates)
            if missing_in_adapter:
                check["errors"].append(
                    "adapter missing dates present in reference range: "
                    f"{missing_in_adapter[:8]}"
                )
            if missing_in_reference:
                reference_meta["errors"].append(
                    "reference missing dates present in adapter range: "
                    f"{missing_in_reference[:8]}"
                )

    if not compare_dates:
        reference_meta["status"] = "unavailable"
        reference_meta["errors"].append("no overlapping dates between adapter and reference")
        check["reference"] = reference_meta
        if check["errors"]:
            check["status"] = "fail"
        else:
            check["status"] = "unverified"
        return check, rows

    metrics = compare_daily_rows(rows, ref_rows, compare_dates, tolerances)
    check["metrics"] = metrics
    reference_meta.update(
        {
            "compared_dates": metrics["compared_dates"],
            "overlap_start": compare_dates[0],
            "overlap_end": compare_dates[-1],
            "max_close_diff": metrics["max_close_diff"],
            "max_high_diff": metrics["max_high_diff"],
            "max_volume_diff": metrics["max_volume_diff"],
            "max_volume_rel_diff": metrics["max_volume_rel_diff"],
            "close_violations": metrics["close_violations"],
            "high_violations": metrics["high_violations"],
            "volume_violations": metrics["volume_violations"],
            "examples": metrics["examples"],
        }
    )
    if metrics["close_violations"] or metrics["high_violations"] or metrics["volume_violations"]:
        check["errors"].append(
            "daily reference mismatch: "
            f"close_violations={metrics['close_violations']} "
            f"high_violations={metrics['high_violations']} "
            f"volume_violations={metrics['volume_violations']} "
            f"max_close_diff={metrics['max_close_diff']} "
            f"max_volume_diff={metrics['max_volume_diff']}"
        )
    if reference_meta["errors"]:
        reference_meta["status"] = "incomplete"
    check["reference"] = reference_meta

    if check["errors"]:
        check["status"] = "fail"
    elif reference_meta["status"] != "ok":
        check["status"] = "unverified"
    else:
        check["status"] = "pass"
    return check, rows


def check_minutes(
    symbol: str,
    day: str,
    adapter: Any,
    ref_client: Any,
    options: ValidationOptions,
    tolerances: Tolerances,
    today: date,
    adapter_daily_rows: dict[str, tuple[float, float, float]] | None = None,
) -> dict[str, Any]:
    check: dict[str, Any] = {
        "kind": "minutes",
        "symbol": symbol,
        "day": day,
        "status": "pass",
        "errors": [],
        "warnings": [],
        "contract": {},
        "reference": {"enabled": options.reference_mode != "none", "status": "pending"},
        "daily_crosscheck": {"status": "pending"},
        "metrics": {},
    }
    at = datetime.now(SHANGHAI)
    full = options.full_day or parse_iso_day(day) < today or (
        day == at.date().isoformat() and at.strftime("%H%M") >= "1510"
    )
    check.update(full_day=full, sampled_at=at.isoformat(timespec="seconds"))
    try:
        if full and "cutoff" in inspect.signature(adapter.minutes).parameters:
            payload = adapter.minutes(symbol, day, cutoff="1500")
        else:
            payload = adapter.minutes(symbol, day)
    except Exception as error:
        check["status"] = "error"
        check["errors"].append(
            f"adapter minutes({symbol}, {day}) failed: {type(error).__name__}: {_short(error)}"
        )
        return check

    contract = validate_minute_contract(payload, day, today=today, full_day=full)
    check["contract"] = _public_contract(contract)
    check["warnings"].extend(contract["warnings"])
    if contract["errors"]:
        check["status"] = "fail"
        check["errors"].extend(contract["errors"])
        return check

    rows = contract["rows"]
    stamps = sorted(rows)
    total_volume = sum(v[1] for v in rows.values())
    check["metrics"] = {
        "bars": len(rows),
        "first_stamp": stamps[0],
        "last_stamp": stamps[-1],
        "total_volume": total_volume,
        "last_price": rows[stamps[-1]][0],
        "max_price": round(max(v[0] for v in rows.values()), 6),
    }

    reference_enabled = options.reference_mode != "none"
    reference_meta: dict[str, Any] = {
        "enabled": reference_enabled,
        "status": "disabled" if not reference_enabled else "pending",
        "errors": [],
    }
    reference_unavailable = False
    reference_violation = False

    if reference_enabled:
        try:
            if isinstance(ref_client, HttpReference):
                reference = ref_client.minutes(symbol, day, full_day=full)
            else:
                reference = ref_client.minutes(symbol, day)
            check["warnings"].extend(getattr(reference, "errors", []))
        except ReferenceUnavailable as error:
            reference_meta["status"] = "unavailable"
            reference_meta["errors"].append(str(error))
            reference_unavailable = True
        else:
            ref_rows = reference.rows
            if not ref_rows:
                reference_meta["status"] = "unavailable"
                reference_meta["errors"].append("reference returned no minute bars")
                reference_unavailable = True
            else:
                metrics = compare_minute_rows(
                    rows,
                    ref_rows,
                    tolerances,
                    current_day=not full,
                )
                min_common = max(
                    1, int(0.8 * (MINUTE_BARS if full else min(len(rows), len(ref_rows))))
                )
                if metrics["common_bars"] < min_common:
                    check["errors"].append(
                        "too few common minute bars: "
                        f"{metrics['common_bars']} < {min_common}"
                    )
                    reference_violation = True
                if metrics["price_violations"]:
                    check["errors"].append(
                        "minute price mismatch: "
                        f"violations={metrics['price_violations']} "
                        f"max_price_diff={metrics['max_price_diff']}"
                    )
                    reference_violation = True
                if metrics["total_volume_diff"] > metrics["total_volume_tolerance"]:
                    check["errors"].append(
                        "minute total volume mismatch: "
                        f"adapter={metrics['adapter_total_volume']} "
                        f"reference={metrics['reference_total_volume']} "
                        f"diff={metrics['total_volume_diff']} "
                        f"tolerance={metrics['total_volume_tolerance']}"
                    )
                    reference_violation = True
                if metrics["volume_l1_rel"] > tolerances.minute_l1_rel:
                    check["errors"].append(
                        "minute volume distribution mismatch: "
                        f"L1 ratio={metrics['volume_l1_rel']} > "
                        f"{tolerances.minute_l1_rel}"
                    )
                    reference_violation = True
                reference_meta.update(
                    {
                        "status": "fail" if reference_violation else "ok",
                        "total_volume_tolerance": metrics["total_volume_tolerance"],
                        "missing_stamps": sorted(set(rows) - set(ref_rows)),
                        "extra_stamps": sorted(set(ref_rows) - set(rows)),
                        "source": getattr(reference, "source", None),
                        "common_bars": metrics["common_bars"],
                        "reference_bars": metrics["reference_bars"],
                        "reference_missing_bars": metrics["reference_missing_bars"],
                        "adapter_missing_bars": metrics["adapter_missing_bars"],
                        "max_price_diff": metrics["max_price_diff"],
                        "price_violations": metrics["price_violations"],
                        "adapter_total_volume": metrics["adapter_total_volume"],
                        "reference_total_volume": metrics["reference_total_volume"],
                        "total_volume_diff": metrics["total_volume_diff"],
                        "total_volume_rel_diff": metrics["total_volume_rel_diff"],
                        "volume_l1_rel": metrics["volume_l1_rel"],
                        "examples": metrics["examples"],
                    }
                )
                if metrics["adapter_missing_bars"]:
                    check["warnings"].append(
                        f"reference has {metrics['adapter_missing_bars']} minute bars "
                        f"outside adapter stamps: {reference_meta['extra_stamps']}"
                    )
    check["reference"] = reference_meta

    # Cross-check the minute set against daily close/high/volume for the same
    # date.  This catches wrong-date returns and lots-vs-shares unit errors even
    # when an old day has no HTTP minute reference.
    daily_row: tuple[float, float, float] | None = None
    daily_source: str | None = None
    cross_errors: list[str] = []
    if reference_enabled:
        try:
            start = (parse_iso_day(day) - timedelta(days=10)).isoformat()
            end = (parse_iso_day(day) + timedelta(days=10)).isoformat()
            daily_ref = ref_client.daily(
                symbol, False, start=start, end=end, count=60
            )
            if day in daily_ref.rows:
                daily_row = daily_ref.rows[day]
                daily_source = f"reference:{getattr(daily_ref, 'source', 'http')}"
            else:
                reference_meta.setdefault("daily_errors", []).append(
                    f"reference daily has no bar for {day}"
                )
        except ReferenceUnavailable as error:
            reference_meta.setdefault("daily_errors", []).append(str(error))
    if daily_row is None and adapter_daily_rows and day in adapter_daily_rows:
        daily_row = adapter_daily_rows[day]
        daily_source = "adapter_daily"
    if daily_row is None:
        check["daily_crosscheck"] = {
            "status": "unavailable",
            "source": None,
            "errors": [],
        }
        check["warnings"].append("daily cross-check unavailable for this date")
    else:
        close, high, qty = daily_row
        last_price = rows[stamps[-1]][0]
        max_price = max(v[0] for v in rows.values())
        close_diff = abs(last_price - close)
        close_limit = tolerances.crosscheck_close_tolerance(close)
        high_limit = tolerances.price_tolerance(high, minute=True)
        volume_diff = abs(total_volume - qty)
        volume_limit = tolerances.crosscheck_volume_tolerance(qty)
        if close_diff > close_limit:
            cross_errors.append(
                f"minute last price {last_price} vs daily close {close} "
                f"(diff={round(close_diff, 6)} > {round(close_limit, 6)})"
            )
        if max_price > high + high_limit:
            cross_errors.append(
                f"minute max price {max_price} exceeds daily high {high} "
                f"(tolerance={round(high_limit, 6)})"
            )
        if volume_diff > volume_limit:
            cross_errors.append(
                f"minute total volume {total_volume} vs daily volume {qty} "
                f"(diff={volume_diff} > {round(volume_limit, 3)})"
            )
        check["daily_crosscheck"] = {
            "status": "fail" if cross_errors else "ok",
            "source": daily_source,
            "daily_close": close,
            "daily_high": high,
            "daily_volume": qty,
            "last_minute_price": last_price,
            "max_minute_price": round(max_price, 6),
            "close_diff": round(close_diff, 6),
            "close_tolerance": round(close_limit, 6),
            "volume_diff": volume_diff,
            "volume_tolerance": round(volume_limit, 3),
            "errors": cross_errors,
        }
        check["errors"].extend(cross_errors)

    if options.reference_mode == "none":
        check["warnings"].append("reference comparison disabled (--reference none)")

    if check["errors"]:
        check["status"] = "fail"
    elif reference_enabled and reference_unavailable:
        check["status"] = "unverified"
    elif reference_violation:
        check["status"] = "fail"
    else:
        check["status"] = "pass"
    return check


# ---------------------------------------------------------------------------
# Top-level validation runner
# ---------------------------------------------------------------------------


def _derive_minute_dates(
    raw_rows: dict[str, tuple[float, float, float]] | None,
    today: date,
) -> list[str]:
    if not raw_rows:
        return []
    days = sorted(raw_rows)
    earlier = [d for d in days if d < today.isoformat()]
    return [earlier[-1] if earlier else days[-1]]


def _overall_summary(checks: list[dict[str, Any]], allow_unverified: bool) -> dict[str, Any]:
    counts = {"pass": 0, "fail": 0, "unverified": 0, "error": 0}
    for check in checks:
        status = check.get("status", "error")
        counts[status] = counts.get(status, 0) + 1
    if counts["error"]:
        status, exit_code = "error", 2
    elif counts["fail"]:
        status, exit_code = "fail", 1
    elif counts["unverified"]:
        status = "unverified"
        exit_code = 0 if allow_unverified else 2
    else:
        status, exit_code = "pass", 0
    return {
        "status": status,
        "exit_code": exit_code,
        "checks_total": len(checks),
        "checks_passed": counts["pass"],
        "checks_failed": counts["fail"],
        "checks_unverified": counts["unverified"],
        "checks_error": counts["error"],
    }


def run_validation(
    options: ValidationOptions,
    adapter: Any,
    ref_client: Any = None,
    *,
    mode: str = "live",
    tolerances: Tolerances | None = None,
    adapter_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all configured checks and return a JSON-serialisable summary."""
    tolerances = tolerances or Tolerances()
    today_date = (
        parse_iso_day(options.today) if options.today else datetime.now(SHANGHAI).date()
    )
    if options.reference_mode == "none":
        ref_client = None
    elif ref_client is None:
        ref_client = HttpReference(options.reference_mode, timeout=options.timeout)

    symbols_result: dict[str, Any] = {}
    all_checks: list[dict[str, Any]] = []

    for symbol in options.symbols:
        checks: list[dict[str, Any]] = []
        raw_fetch: tuple[Any, str | None] | None = None
        raw_rows: dict[str, tuple[float, float, float]] | None = None

        need_raw = not options.skip_daily or (
            not options.skip_minutes and not options.dates
        )
        if need_raw:
            raw_fetch = _call_adapter_daily(adapter, symbol, False)

        if not options.skip_daily:
            assert raw_fetch is not None
            raw_check, raw_rows = check_daily(
                symbol,
                False,
                raw_fetch,
                ref_client,
                options,
                tolerances,
                today_date,
            )
            checks.append(raw_check)

            qfq_fetch = _call_adapter_daily(adapter, symbol, True)
            qfq_check, _ = check_daily(
                symbol,
                True,
                qfq_fetch,
                ref_client,
                options,
                tolerances,
                today_date,
                raw_rows=raw_rows,
            )
            checks.append(qfq_check)

        if not options.skip_minutes:
            if options.dates:
                minute_dates = list(options.dates)
            else:
                if raw_rows is None:
                    # --skip-daily without explicit dates: fetch raw only to pick
                    # the latest complete day and for optional cross-check.
                    raw_fetch = _call_adapter_daily(adapter, symbol, False)
                    data, fetch_error = raw_fetch
                    if fetch_error is None:
                        contract = validate_daily_contract(
                            data,
                            min_rows=options.min_daily_rows,
                            today=today_date,
                        )
                        if contract["ok"]:
                            raw_rows = contract["rows"]
                minute_dates = _derive_minute_dates(raw_rows, today_date)
            if not minute_dates:
                checks.append(
                    {
                        "kind": "minutes",
                        "symbol": symbol,
                        "day": None,
                        "status": "error",
                        "errors": [
                            "no minute date available; pass --dates explicitly"
                        ],
                        "warnings": [],
                        "contract": {},
                        "reference": {},
                        "daily_crosscheck": {},
                        "metrics": {},
                    }
                )
            for day in minute_dates:
                checks.append(
                    check_minutes(
                        symbol,
                        day,
                        adapter,
                        ref_client,
                        options,
                        tolerances,
                        today_date,
                        adapter_daily_rows=raw_rows,
                    )
                )

        symbols_result[symbol] = {"symbol": symbol, "checks": checks}
        all_checks.extend(checks)

    summary = _overall_summary(all_checks, options.allow_unverified)
    return {
        "schema": "dbp-tdx-validation-v1",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "mode": mode,
        "adapter": adapter_meta or {"spec": None, "resolved": None},
        "options": {
            "symbols": list(options.symbols),
            "dates": list(options.dates),
            "daily_dates": list(options.daily_dates),
            "skip_daily": options.skip_daily,
            "skip_minutes": options.skip_minutes,
            "min_daily_rows": options.min_daily_rows,
            "reference_mode": options.reference_mode,
            "reference_daily_count": options.reference_daily_count,
            "allow_unverified": options.allow_unverified,
            "today": today_date.isoformat(),
            "full_day": options.full_day,
        },
        "tolerances": tolerances.to_dict(),
        "symbols": symbols_result,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Synthetic backend for --dry-run and --self-test
# ---------------------------------------------------------------------------


def _syn_minutes(symbol: str, day: str) -> dict[str, tuple[float, int]]:
    seed = sum((idx + 1) * ord(ch) for idx, ch in enumerate(symbol))
    day_ord = parse_iso_day(day).toordinal()
    base = 1.0 + (seed % 500) / 1000.0
    close = round(base * (1.0 + 0.02 * math.sin(day_ord / 11.0 + seed)), 3)
    if close <= 0.2:
        close = 1.0
    rows: dict[str, tuple[float, int]] = {}
    for idx, stamp in enumerate(SESSION_STAMPS):
        if idx == MINUTE_BARS - 1:
            price = close
        else:
            price = round(
                close
                * (
                    1.0
                    - 0.004 * (1.0 - idx / max(MINUTE_BARS - 1, 1))
                    + 0.0007 * math.sin(idx * 0.13 + seed)
                ),
                3,
            )
            if price <= 0:
                price = close
        volume = 100 * (500 + ((idx * 37 + seed) % 150))
        rows[stamp] = (price, int(volume))
    return rows


def _syn_daily(symbol: str, adjusted: bool, days: list[str]) -> dict[str, tuple[float, float, float]]:
    factor = 0.97 if adjusted else 1.0
    rows: dict[str, tuple[float, float, float]] = {}
    for day in days:
        minute_rows = _syn_minutes(symbol, day)
        prices = [v[0] for v in minute_rows.values()]
        close = round(prices[-1] * factor, 4)
        high = round(max(prices) * 1.002 * factor, 4)
        if high + 1e-9 < close:
            high = round(close * 1.001, 4)
        volume = float(sum(v[1] for v in minute_rows.values()))
        rows[day] = (close, high, volume)
    return rows


def _syn_days(requested_dates: list[str], anchor: str = DEFAULT_DRY_RUN_DAY) -> list[str]:
    end = parse_iso_day(anchor)
    days = []
    probe = end - timedelta(days=45)
    while probe <= end:
        if probe.weekday() < 5:
            days.append(probe.isoformat())
        probe += timedelta(days=1)
    for day in requested_dates:
        try:
            parsed = parse_iso_day(day)
        except ValueError:
            continue
        if parsed.weekday() < 5 and parsed.isoformat() not in days:
            days.append(parsed.isoformat())
    return sorted(days)


class DictAdapter:
    """Small in-memory adapter used by self-tests and dry-run."""

    def __init__(
        self,
        daily: dict[tuple[str, bool], dict[str, tuple[float, float, float]]] | None = None,
        minutes: dict[tuple[str, str], dict[str, tuple[float, int]]] | None = None,
        *,
        daily_errors: dict[tuple[str, bool], str] | None = None,
        minute_errors: dict[tuple[str, str], str] | None = None,
    ):
        self.daily_map = daily or {}
        self.minutes_map = minutes or {}
        self.daily_errors = daily_errors or {}
        self.minute_errors = minute_errors or {}

    def daily(self, symbol: str, adjusted: bool = False):
        key = (symbol, bool(adjusted))
        if key in self.daily_errors:
            raise RuntimeError(self.daily_errors[key])
        if key not in self.daily_map:
            raise RuntimeError(f"mock daily missing for {key}")
        return dict(self.daily_map[key])

    def minutes(self, symbol: str, day: str):
        key = (symbol, day)
        if key in self.minute_errors:
            raise RuntimeError(self.minute_errors[key])
        if key not in self.minutes_map:
            raise RuntimeError(f"mock minutes missing for {key}")
        return dict(self.minutes_map[key])


class DictReference:
    """Small in-memory reference client used by self-tests and dry-run."""

    def __init__(
        self,
        daily: dict[tuple[str, bool], dict[str, tuple[float, float, float]]] | None = None,
        minutes: dict[tuple[str, str], dict[str, tuple[float, int]]] | None = None,
        *,
        source: str = "mock",
        daily_errors: dict[tuple[str, bool], str] | None = None,
        minute_errors: dict[tuple[str, str], str] | None = None,
    ):
        self.daily_map = daily or {}
        self.minutes_map = minutes or {}
        self.source = source
        self.daily_errors = daily_errors or {}
        self.minute_errors = minute_errors or {}

    def daily(
        self,
        symbol: str,
        adjusted: bool = False,
        *,
        start: str | None = None,
        end: str | None = None,
        count: int = 200,
    ) -> ReferenceResult:
        key = (symbol, bool(adjusted))
        if key in self.daily_errors:
            raise ReferenceUnavailable(self.daily_errors[key])
        if key not in self.daily_map:
            raise ReferenceUnavailable(f"mock daily missing for {key}")
        rows = self.daily_map[key]
        filtered = {
            day: value
            for day, value in rows.items()
            if (not start or day >= start) and (not end or day <= end)
        }
        if not start and not end and count and len(filtered) > count:
            keys = sorted(filtered)[-count:]
            filtered = {day: filtered[day] for day in keys}
        if not filtered:
            raise ReferenceUnavailable(f"mock daily has no rows in range for {key}")
        return ReferenceResult(self.source, dict(filtered))

    def minutes(self, symbol: str, day: str) -> ReferenceResult:
        key = (symbol, day)
        if key in self.minute_errors:
            raise ReferenceUnavailable(self.minute_errors[key])
        if key not in self.minutes_map:
            raise ReferenceUnavailable(f"mock minutes missing for {key}")
        return ReferenceResult(self.source, dict(self.minutes_map[key]))


def build_synthetic_backends(symbols: list[str], dates: list[str]) -> tuple[DictAdapter, DictReference]:
    days = _syn_days(dates)
    minute_days = sorted(set(dates) | {DEFAULT_DRY_RUN_DAY}) if dates else [DEFAULT_DRY_RUN_DAY]
    daily_map: dict[tuple[str, bool], dict[str, tuple[float, float, float]]] = {}
    minute_map: dict[tuple[str, str], dict[str, tuple[float, int]]] = {}
    for symbol in symbols:
        for adjusted in (False, True):
            daily_map[(symbol, adjusted)] = _syn_daily(symbol, adjusted, days)
        for day in minute_days:
            minute_map[(symbol, day)] = _syn_minutes(symbol, day)
    adapter = DictAdapter(daily_map, minute_map)
    reference = DictReference(daily_map, minute_map, source="synthetic")
    return adapter, reference


def _dry_run_options(options: ValidationOptions) -> ValidationOptions:
    options = ValidationOptions(**vars(options))
    if not options.dates:
        options.dates = [DEFAULT_DRY_RUN_DAY]
    return options


# ---------------------------------------------------------------------------
# Text report
# ---------------------------------------------------------------------------


def format_text(result: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"DBP TDX validation ({result.get('mode', 'live')})")
    adapter = result.get("adapter") or {}
    lines.append(
        f"Adapter: {adapter.get('spec') or 'n/a'}"
        + (f" -> {adapter['resolved']}" if adapter.get("resolved") else "")
    )
    tol = result.get("tolerances") or {}
    lines.append(
        "Tolerances: "
        + ", ".join(f"{key}={tol[key]}" for key in sorted(tol))
    )
    for symbol in result.get("symbols", {}).values():
        for check in symbol.get("checks", []):
            head = f"[{check['status'].upper()}] {check['symbol']}"
            if check["kind"] == "daily":
                head += f" daily {check.get('label', '')}"
                contract = check.get("contract", {})
                ref = check.get("reference", {})
                metrics = check.get("metrics", {})
                details = []
                if "full_day" in check:
                    details.append("full-day" if check["full_day"] else "intraday")
                if contract:
                    details.append(
                        f"rows={contract.get('count')}"
                        f" ({contract.get('min_date')}..{contract.get('max_date')})"
                    )
                if ref.get("status") in ("ok", "fail"):
                    details.append(
                        f"ref={ref.get('source')} compared={ref.get('compared_dates')}"
                        f" max_close_diff={ref.get('max_close_diff')}"
                        f" max_volume_diff={ref.get('max_volume_diff')}"
                    )
                elif ref.get("status"):
                    details.append(f"ref={ref.get('status')}")
                if metrics.get("examples"):
                    details.append(f"examples={metrics['examples'][:2]}")
                if details:
                    head += ": " + "; ".join(details)
            else:
                head += f" minutes {check.get('day')}"
                contract = check.get("contract", {})
                ref = check.get("reference", {})
                cross = check.get("daily_crosscheck", {})
                details = []
                if "full_day" in check:
                    details.append("full-day" if check["full_day"] else "intraday")
                if contract:
                    details.append(
                        f"bars={contract.get('count')}"
                        f" ({contract.get('min_stamp')}..{contract.get('max_stamp')})"
                    )
                if ref.get("status") in ("ok", "fail"):
                    details.append(
                        f"ref={ref.get('source')} common={ref.get('common_bars')}"
                        f" max_price_diff={ref.get('max_price_diff')}"
                        f" total_vol_diff={ref.get('total_volume_diff')}/{ref.get('total_volume_tolerance')}"
                        f" L1={ref.get('volume_l1_rel')}"
                    )
                elif ref.get("status"):
                    details.append(f"ref={ref.get('status')}")
                if cross.get("status") in ("ok", "fail"):
                    details.append(
                        f"cross({cross.get('source')}): close_diff={cross.get('close_diff')}"
                        f" vol_diff={cross.get('volume_diff')}"
                    )
                elif cross.get("status"):
                    details.append(f"cross={cross.get('status')}")
                if details:
                    head += ": " + "; ".join(details)
            lines.append(head)
            for error in check.get("errors", [])[:5]:
                lines.append(f"    error: {_short(error, 220)}")
            for ref_error in check.get("reference", {}).get("errors", [])[:3]:
                lines.append(f"    reference: {_short(ref_error, 220)}")
            for warning in check.get("warnings", [])[:5]:
                lines.append(f"    warning: {_short(warning, 220)}")
    summary = result.get("summary", {})
    lines.append(
        "Overall: "
        f"{str(summary.get('status', 'error')).upper()} "
        f"(exit={summary.get('exit_code')}; total={summary.get('checks_total')} "
        f"pass={summary.get('checks_passed')} fail={summary.get('checks_failed')} "
        f"unverified={summary.get('checks_unverified')} "
        f"error={summary.get('checks_error')})"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Self-test (no network, no real adapter)
# ---------------------------------------------------------------------------


def _self_test_base(
    symbols: tuple[str, ...] = ("518880", "511010"),
    day: str = "2026-12-15",
) -> tuple[DictAdapter, DictReference, list[str]]:
    days = _syn_days([day])
    daily_map: dict[tuple[str, bool], dict[str, tuple[float, float, float]]] = {}
    minute_map: dict[tuple[str, str], dict[str, tuple[float, int]]] = {}
    for symbol in symbols:
        for adjusted in (False, True):
            daily_map[(symbol, adjusted)] = _syn_daily(symbol, adjusted, days)
        minute_map[(symbol, day)] = _syn_minutes(symbol, day)
    return (
        DictAdapter(daily_map, minute_map),
        DictReference(daily_map, minute_map, source="mock"),
        days,
    )


def run_self_test() -> tuple[bool, list[str]]:
    lines: list[str] = []
    failures = 0

    def record(name: str, passed: bool, detail: str = ""):
        nonlocal failures
        if passed:
            lines.append(f"ok - {name}")
        else:
            failures += 1
            lines.append(f"FAIL - {name}" + (f": {detail}" if detail else ""))

    def run_case(name: str, fn):
        try:
            result = fn()
        except Exception as error:  # test harness records all exceptions
            record(name, False, f"{type(error).__name__}: {_short(error, 160)}")
            return
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
            record(name, result[0], result[1] if isinstance(result[1], str) else "")
        else:
            record(name, bool(result))

    def passing_case():
        adapter, reference, _ = _self_test_base()
        options = ValidationOptions(
            symbols=["518880", "511010"],
            dates=["2026-12-15"],
            reference_mode="auto",
            today="2026-12-16",
        )
        result = run_validation(options, adapter, reference, mode="self-test")
        json.dumps(result)  # must be serialisable
        text = format_text(result)
        if result["summary"]["status"] != "pass" or result["summary"]["exit_code"] != 0:
            return False, json.dumps(result["summary"])
        if "Overall: PASS" not in text:
            return False, "text summary missing PASS"
        return True

    def mismatch_case():
        adapter, reference, days = _self_test_base(symbols=("518880",))
        ref_daily = {k: dict(v) for k, v in reference.daily_map.items()}
        last_day = days[-1]
        close, high, qty = ref_daily[("518880", False)][last_day]
        ref_daily[("518880", False)][last_day] = (round(close + 0.1, 4), high, qty)
        bad_ref = DictReference(ref_daily, reference.minutes_map, source="mock")
        options = ValidationOptions(
            symbols=["518880"],
            skip_minutes=True,
            today="2026-12-16",
        )
        result = run_validation(options, adapter, bad_ref, mode="self-test")
        raw_check = result["symbols"]["518880"]["checks"][0]
        ok = (
            result["summary"]["status"] == "fail"
            and result["summary"]["exit_code"] == 1
            and raw_check["status"] == "fail"
            and raw_check["reference"]["examples"]
        )
        return ok, json.dumps(result["summary"])

    def minute_unit_case():
        adapter, reference, _ = _self_test_base(symbols=("518880",))
        bad_minutes = {}
        for key, rows in adapter.minutes_map.items():
            bad_minutes[key] = {stamp: (price, volume // 100) for stamp, (price, volume) in rows.items()}
        adapter_daily = dict(adapter.daily_map)
        bad_adapter = DictAdapter(adapter_daily, bad_minutes)
        options = ValidationOptions(
            symbols=["518880"],
            dates=["2026-12-15"],
            skip_daily=True,
            today="2026-12-16",
        )
        result = run_validation(options, bad_adapter, reference, mode="self-test")
        check = result["symbols"]["518880"]["checks"][0]
        ok = check["status"] == "fail" and any(
            "volume" in message for message in check["errors"]
        )
        return ok, json.dumps(check.get("errors", []))

    def contract_case():
        good_day = "2026-12-15"
        weekend = "2026-12-13"
        if date.fromisoformat(weekend).weekday() < 5:
            weekend = "2026-12-12"
        daily_bad = validate_daily_contract(
            {
                good_day: (2.0, 1.5, 1000.0),
                "2026-13-01": (2.0, 2.1, 1000.0),
                weekend: (2.0, 2.1, 1000.0),
                date.fromisoformat(good_day): (2.0, 2.1, 1000.0),
                "2026-12-16": (2.0, 2.1, -5.0),
            },
            min_rows=1,
            today=date(2026, 12, 16),
        )
        daily_ok = (
            not daily_bad["ok"]
            and any("high" in e for e in daily_bad["errors"])
            and any("weekend" in e for e in daily_bad["errors"])
            and any("duplicate" in e for e in daily_bad["errors"])
            and any("volume" in e for e in daily_bad["errors"])
        )
        minute_rows = _syn_minutes("518880", good_day)
        minute_rows.pop("1500")
        minute_bad = validate_minute_contract(
            minute_rows, good_day, today=date(2026, 12, 16)
        )
        minute_ok = not minute_bad["ok"] and any(
            "240 session bars" in e for e in minute_bad["errors"]
        )
        bad_stamp = _syn_minutes("518880", good_day)
        bad_stamp["0930"] = (1.0, 100)
        stamp_check = validate_minute_contract(
            bad_stamp, good_day, today=date(2026, 12, 16)
        )
        stamp_ok = not stamp_check["ok"] and any(
            "outside session" in e for e in stamp_check["errors"]
        )
        return daily_ok and minute_ok and stamp_ok, json.dumps(
            {
                "daily": daily_bad["errors"],
                "minute": minute_bad["errors"],
                "stamp": stamp_check["errors"],
            }
        )

    def reference_unavailable_case():
        adapter, reference, _ = _self_test_base(symbols=("518880",))
        unavailable = DictReference(
            {}, {}, source="mock", daily_errors={("518880", False): "blocked", ("518880", True): "blocked"}
        )
        options = ValidationOptions(
            symbols=["518880"], skip_minutes=True, today="2026-12-16"
        )
        result = run_validation(options, adapter, unavailable, mode="self-test")
        status_ok = (
            result["summary"]["status"] == "unverified"
            and result["summary"]["exit_code"] == 2
            and result["symbols"]["518880"]["checks"][0]["status"] == "unverified"
        )
        options.allow_unverified = True
        result_allowed = run_validation(options, adapter, unavailable, mode="self-test")
        allowed_ok = result_allowed["summary"]["exit_code"] == 0
        return status_ok and allowed_ok, json.dumps(
            {"summary": result["summary"], "allowed": result_allowed["summary"]}
        )

    def tolerance_case():
        adapter, reference, days = _self_test_base(symbols=("518880",))
        ref_daily = {k: dict(v) for k, v in reference.daily_map.items()}
        for adjusted in (False, True):
            last_day = days[-1]
            close, high, qty = ref_daily[("518880", adjusted)][last_day]
            ref_daily[("518880", adjusted)][last_day] = (
                round(close + 0.0005, 4),
                round(high + 0.0005, 4),
                qty + 100.0,
            )
        ref_minutes = {k: dict(v) for k, v in reference.minutes_map.items()}
        minute_rows = ref_minutes[("518880", "2026-12-15")]
        stamps = sorted(minute_rows)
        first_price, first_vol = minute_rows[stamps[0]]
        last_price, last_vol = minute_rows[stamps[-1]]
        minute_rows[stamps[0]] = (round(first_price + 0.001, 4), first_vol + 100)
        minute_rows[stamps[-1]] = (round(last_price + 0.001, 4), last_vol - 100)
        soft_ref = DictReference(ref_daily, ref_minutes, source="mock")
        options = ValidationOptions(
            symbols=["518880"],
            dates=["2026-12-15"],
            today="2026-12-16",
        )
        result = run_validation(options, adapter, soft_ref, mode="self-test")
        ok = result["summary"]["status"] == "pass" and result["summary"]["exit_code"] == 0
        return ok, json.dumps(result["summary"])

    def reference_disabled_case():
        adapter, _, _ = _self_test_base(symbols=("518880",))
        options = ValidationOptions(
            symbols=["518880"],
            skip_minutes=True,
            reference_mode="none",
            today="2026-12-16",
        )
        result = run_validation(options, adapter, None, mode="self-test")
        checks = result["symbols"]["518880"]["checks"]
        ok = (
            result["summary"]["status"] == "pass"
            and result["summary"]["exit_code"] == 0
            and all(c["status"] == "pass" for c in checks)
        )
        return ok, json.dumps(result["summary"])

    def adapter_error_case():
        adapter, reference, _ = _self_test_base(symbols=("518880",))
        bad_adapter = DictAdapter(
            adapter.daily_map,
            adapter.minutes_map,
            daily_errors={("518880", False): "all stations failed"},
        )
        options = ValidationOptions(
            symbols=["518880"], skip_minutes=True, today="2026-12-16"
        )
        result = run_validation(options, bad_adapter, reference, mode="self-test")
        ok = (
            result["summary"]["status"] == "error"
            and result["summary"]["exit_code"] == 2
            and result["symbols"]["518880"]["checks"][0]["status"] == "error"
        )
        return ok, json.dumps(result["summary"])

    def full_day_case():
        good_day = DEFAULT_DRY_RUN_DAY
        day = date.fromisoformat(good_day)
        rows = _syn_minutes("518880", good_day)
        same_day = validate_minute_contract(rows, good_day, today=day, full_day=True)
        rows.pop("1500")
        partial = validate_minute_contract(rows, good_day, today=day, full_day=True)
        return same_day["ok"] and not partial["ok"], str(partial["errors"])

    cases = [
        ("same-day close rejects incomplete minutes", full_day_case),
        ("synthetic passing pipeline", passing_case),
        ("daily price mismatch fails", mismatch_case),
        ("minute lots-vs-shares unit error fails", minute_unit_case),
        ("contract validation rejects bad rows", contract_case),
        ("missing reference is unverified", reference_unavailable_case),
        ("rounding tolerances allow small differences", tolerance_case),
        ("reference disabled contract-only", reference_disabled_case),
        ("adapter exception is error", adapter_error_case),
    ]
    for name, fn in cases:
        run_case(name, fn)
    lines.append(f"self-test: {len(cases) - failures}/{len(cases)} passed")
    return failures == 0, lines


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _split_values(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        for item in str(value).split(","):
            item = item.strip()
            if item and item not in out:
                out.append(item)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate the DBP Tongdaxin (TDX) adapter contract and compare "
            "daily/minute bars against Tencent/Sina HTTP references."
        )
    )
    parser.add_argument(
        "positional_symbols",
        nargs="*",
        metavar="SYMBOL",
        help="ETF symbol(s), e.g. 518880 511010",
    )
    parser.add_argument(
        "--symbols",
        "-s",
        action="append",
        default=[],
        help="comma-separated symbols (may repeat)",
    )
    parser.add_argument(
        "--dates",
        "-d",
        action="append",
        default=[],
        help="minute validation date(s) YYYY-MM-DD (comma-separated or repeatable)",
    )
    parser.add_argument(
        "--daily-dates",
        action="append",
        default=[],
        help="restrict daily comparison to specific dates (comma-separated or repeatable)",
    )
    parser.add_argument("--skip-daily", action="store_true", help="skip daily raw/qfq checks")
    parser.add_argument("--daily-only", action="store_true", help="skip minute checks")
    parser.add_argument("--skip-minutes", action="store_true", help="skip minute checks")
    parser.add_argument(
        "--module",
        default=os.environ.get("DBP_TDX_ADAPTER", DEFAULT_ADAPTER_MODULE),
        help=f"adapter dotted module or .py path (default: {DEFAULT_ADAPTER_MODULE})",
    )
    parser.add_argument(
        "--add-path",
        action="append",
        default=[],
        help="extra sys.path directory for lazy adapter import (repeatable)",
    )
    parser.add_argument(
        "--reference",
        choices=("auto", "tencent", "sina", "none"),
        default="auto",
        help="HTTP reference source (default: auto)",
    )
    parser.add_argument(
        "--reference-daily-count",
        type=int,
        default=200,
        help="number of recent daily bars requested from reference (default: 200)",
    )
    parser.add_argument(
        "--min-daily-rows",
        type=int,
        default=21,
        help="minimum daily rows required by contract (default: 21)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=8.0,
        help="HTTP timeout in seconds (default: 8)",
    )
    parser.add_argument(
        "--allow-unverified",
        action="store_true",
        help="exit 0 when checks are contract-valid but reference is unavailable",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run the pipeline with synthetic adapter/reference (no network)",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run built-in mocked self-tests and exit",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="stdout report format (default: text)",
    )
    parser.add_argument("--json-out", metavar="PATH", help="write JSON summary to PATH")
    parser.add_argument("--text-out", metavar="PATH", help="write text summary to PATH")
    parser.add_argument("--full-day", action="store_true", help="require 240 bars and strict closing volume tolerances")
    parser.add_argument(
        "--today",
        help=argparse.SUPPRESS,
    )
    return parser


def _options_from_args(args: argparse.Namespace) -> ValidationOptions:
    raw_symbols = _split_values(
        list(args.positional_symbols) + list(args.symbols)
    )
    if not raw_symbols:
        raw_symbols = list(DEFAULT_SYMBOLS)
    symbols = [normalize_symbol(item) for item in raw_symbols]
    dates = []
    for item in _split_values(args.dates):
        dates.append(parse_iso_day(item).isoformat())
    daily_dates = []
    for item in _split_values(args.daily_dates):
        daily_dates.append(parse_iso_day(item).isoformat())
    if args.timeout <= 0 or args.timeout != args.timeout:
        raise ValueError("--timeout must be a positive finite number")
    if args.min_daily_rows < 1:
        raise ValueError("--min-daily-rows must be >= 1")
    if args.reference_daily_count < 1:
        raise ValueError("--reference-daily-count must be >= 1")
    return ValidationOptions(
        symbols=symbols,
        dates=sorted(set(dates)),
        daily_dates=sorted(set(daily_dates)),
        skip_daily=bool(args.skip_daily),
        skip_minutes=bool(args.skip_minutes or args.daily_only),
        min_daily_rows=args.min_daily_rows,
        reference_mode=args.reference,
        reference_daily_count=args.reference_daily_count,
        timeout=args.timeout,
        allow_unverified=args.allow_unverified,
        today=args.today,
        full_day=args.full_day,
    )


def _write_text(path_text: str, content: str) -> None:
    path = Path(path_text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        ok, lines = run_self_test()
        print("\n".join(lines))
        return 0 if ok else 1

    try:
        options = _options_from_args(args)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if args.dry_run:
        options = _dry_run_options(options)
        adapter, reference = build_synthetic_backends(options.symbols, options.dates)
        result = run_validation(
            options,
            adapter,
            reference,
            mode="dry-run",
            adapter_meta={"spec": "synthetic", "resolved": None},
        )
    else:
        try:
            adapter, adapter_meta = load_adapter(args.module, args.add_path)
        except Exception as error:
            print(
                f"error: TDX adapter unavailable ({type(error).__name__}: {_short(error)})",
                file=sys.stderr,
            )
            return 2
        result = run_validation(
            options,
            adapter,
            mode="live",
            adapter_meta=adapter_meta,
        )

    text = format_text(result)
    json_text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.json_out:
        try:
            _write_text(args.json_out, json_text)
        except OSError as error:
            print(f"error: cannot write --json-out: {error}", file=sys.stderr)
            return 2
    if args.text_out:
        try:
            _write_text(args.text_out, text + "\n")
        except OSError as error:
            print(f"error: cannot write --text-out: {error}", file=sys.stderr)
            return 2
    if args.format == "json":
        print(json_text, end="")
    else:
        print(text)
    return int(result["summary"]["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
