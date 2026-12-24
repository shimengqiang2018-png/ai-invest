"""Verified opening suspensions. Missing quotes alone are never proof of a halt."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from modules.etf_workspace import etf_session_notices as notices
from ..store import CN, now_cn
from . import feeds

# Only products whose issuer notice format has been checked against captured quotes.
SUPPORTED = frozenset({"513100", "513500", "159941"})
CHANGE = re.compile(r"取消|撤销|更正|修订|延长|变更|提前恢复|撤回|作废")


def _cached(path, day, listing, url):
    if not path:
        return None
    try:
        doc = json.loads(path.read_text())
        value = doc["record"]
        stamp = datetime.fromisoformat(value["at"])
        if (doc["sha256"] == notices.content_hash(value) and value["url"] == url
                and value["day"] == day and value["listing"] == listing
                and stamp <= now_cn() and stamp.date().isoformat() <= day):
            return value
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return None


def _save(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    out = NamedTemporaryFile("w", dir=path.parent, delete=False)
    try:
        with out:
            json.dump(dict(record=record, sha256=notices.content_hash(record)), out)
        Path(out.name).replace(path)
    finally:
        Path(out.name).unlink(missing_ok=True)


def _collect(symbol, day, runtime, warm):
    from .. import audit

    path = runtime / "cache" / f"opening-{symbol}.json" if runtime else None
    listing = None
    records = {}

    def fetch(url):
        nonlocal listing
        if url.startswith(notices.LIST_URL.split("?")[0]):
            payload = notices.read_json(url, timeout=feeds.remaining(2))
            # Don't fall through to an old notice when a correction withdraws its
            # original assertion without repeating the exact suspension wording.
            since = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            for row in payload["Data"]:
                title = str(row.get("TITLE", ""))
                stamp = str(row.get("PUBLISHDATE") or "")[:10]
                if (row.get("FUNDCODE") == symbol and CHANGE.search(title)
                        and (not stamp or stamp >= since)):
                    raise ValueError("停复牌公告存在变更")
            # These funds use the effective session as the nominal notice date.
            # A stale notice must not block the dated one when its body is unavailable.
            candidates = [r for r in payload["Data"] if r.get("FUNDCODE") == symbol
                          and str(r.get("PUBLISHDATE", day))[:10] == day
                          and re.search(r"停牌|停复牌", str(r.get("TITLE", "")))]
            listing = notices.content_hash(candidates)
            return {"Data": candidates}
        # The live listing above is mandatory. Replay only the matching body,
        # through the same identifier, publication-time and clause validation.
        record = _cached(path, day, listing, url)
        if not record:
            payload = notices.read_json(url, timeout=feeds.remaining(2))
            record = dict(day=day, listing=listing, url=url, at=now_cn().isoformat(), payload=payload)
        records[url] = record
        return record["payload"]

    try:
        with feeds.time_budget(5):
            notice = notices.fetch_session_notice(feeds.code(symbol), day, now_cn(), fetch)
        collected = now_cn()
        proof = notices.verified_opening_resume(
            {"symbol": feeds.code(symbol), "session_notice": notice}, day, collected
        )
        # A correction need not repeat the original session clause.
        changed = any(CHANGE.search(str(r["payload"]["data"].get("notice_title", "")))
                      for r in records.values())
        if changed or not proof or any(a["status"] == "unavailable" for a in notice["attempts"]):
            audit.log("opening_notice_unverified", symbol=symbol, day=day, status=notice["status"])
            return None
        proof = dict(proof, collected_at=collected.isoformat(), list_sha256=notice["list_sha256"],
                     verified_session_source=proof["text_source_url"])
        record = records[proof["text_source_url"]]
        proof["body_collected_at"] = record["at"]
        halt = dict(symbol=symbol, day=day, resume="1030", evidence=proof)
        verify(halt, symbol, day)
        if warm and path:
            _save(path, record)
        return halt
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        audit.log("opening_notice_unavailable", symbol=symbol, day=day, error_type=type(exc).__name__)
        return None


def _lookup(day, symbols, runtime, warm=False):
    """Bound the entire lookup; never backdate a newly discovered publication."""
    if day < now_cn().date().isoformat():
        return {}
    jobs = {s: (_collect, s, day, runtime, warm) for s in SUPPORTED.intersection(symbols)}
    if not jobs:
        return {}
    try:
        with feeds.time_budget(6):
            results = feeds.parallel(jobs, optional=jobs)
    except TimeoutError:
        from .. import audit
        audit.log("opening_notice_timeout", day=day, symbols=sorted(jobs))
        return {}
    timed_out = [s for s, proof in results.items() if isinstance(proof, TimeoutError)]
    if timed_out:
        from .. import audit
        audit.log("opening_notice_timeout", day=day, symbols=sorted(timed_out))
    return {s: proof for s, proof in results.items() if proof and s not in timed_out}


def prefetch(day, runtime):
    """Warm the three dated issuer notices independently from account positions."""
    return {s: v["evidence"]["announcement_id"] for s, v in _lookup(day, SUPPORTED, runtime, True).items()}


def opening_halts(day, symbols, prices, *, runtime=None):
    return {s: dict(v, previous_close=feeds.positive(prices[s]))
            for s, v in _lookup(day, set(symbols).intersection(prices), runtime).items()}


def verify(halt, symbol, day):
    """Recheck the dated, symbol-specific envelope after reading the paper ledger."""
    proof = halt["evidence"]
    cutoff = datetime.fromisoformat(day + "T09:25").replace(tzinfo=CN)
    published = datetime.fromisoformat(proof["published_at"])
    collected = datetime.fromisoformat(proof["collected_at"])
    acquired = datetime.fromisoformat(proof.get("body_collected_at", proof["collected_at"]))
    if (symbol not in SUPPORTED or halt["symbol"] != symbol or halt["day"] != day
            or halt["resume"] != "1030" or proof["verified_session_date"] != day
            or proof["verified_session_start"] != "10:30" or not proof["verified_session_source"]
            or not re.fullmatch(r"AN\d{10,30}", proof["announcement_id"])
            or not re.fullmatch(r"[0-9a-f]{64}", proof["content_sha256"])
            or not re.fullmatch(r"[0-9a-f]{64}", proof["list_sha256"])
            or proof["verified_session_source"] not in {
                url.format(identifier=proof["announcement_id"])
                for url in (notices.TEXT_URL, notices.FUND_TEXT_URL)
            }
            or published.tzinfo is None or collected.tzinfo is None
            or acquired.tzinfo is None or published > cutoff
            or not published <= acquired <= collected <= now_cn()):
        raise ValueError("停牌证据不符")
