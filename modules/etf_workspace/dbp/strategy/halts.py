"""Verified opening suspensions. Missing quotes alone are never proof of a halt."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from modules.etf_workspace import etf_session_notices as notices
from ..store import CN, now_cn
from . import feeds, issuer

# Only products whose issuer notice format has been checked against captured quotes.
SUPPORTED = frozenset(issuer.TITLES)
CHANGE = re.compile(r"取消|撤销|更正|修订|延长|变更|提前恢复|撤回|作废")


def _change(title):
    # A contract amendment is unrelated only when its scope is explicit.
    # Ambiguous corrections and any mention of a session change still veto.
    if not CHANGE.search(title):
        return False
    return bool(CHANGE.search(title.replace("修订基金合同", ""))
                or re.search(r"停牌|复牌|停复|交易时间|溢价|临时交易", title))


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
    trace = dict(symbol=symbol, day=day, at=now_cn().isoformat(), bodies=records)
    candidates = []

    archive = runtime / "notice-evidence" / day if runtime else None

    def confirm(*args):
        try:
            return issuer.confirm(*args, archive=archive)
        except Exception as exc:
            trace["reason"] = str(exc)[:120] if isinstance(exc, ValueError) else type(exc).__name__
            raise

    def fetch(url):
        nonlocal listing, candidates
        if url.startswith(notices.LIST_URL.split("?")[0]):
            payload = feeds.read_transient(notices.read_json, url, timeout=feeds.remaining(2))
            trace["listing"] = payload
            if not isinstance(payload.get("Data"), list) or not any(
                    row.get("FUNDCODE") == symbol for row in payload["Data"]):
                raise ValueError("公告列表缺少基金")
            # Don't fall through to an old notice when a correction withdraws its
            # original assertion without repeating the exact suspension wording.
            since = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            for row in payload["Data"]:
                title = str(row.get("TITLE", ""))
                stamp = str(row.get("PUBLISHDATE") or "")[:10]
                if (row.get("FUNDCODE") == symbol and _change(title)
                        and (not stamp or stamp >= since)):
                    trace.update(reason="停复牌公告存在变更", conflict=row.get("ID"))
                    raise ValueError(trace["reason"])
            # These funds use the effective session as the nominal notice date.
            # A stale notice must not block the dated one when its body is unavailable.
            candidates = [r for r in payload["Data"] if r.get("FUNDCODE") == symbol
                          and str(r.get("PUBLISHDATE", day))[:10] == day
                          and re.search(r"停牌|停复牌", str(r.get("TITLE", "")))]
            trace["candidates"] = [row.get("ID") for row in candidates]
            listing = notices.content_hash(candidates)
            return {"Data": candidates}
        # The live listing above is mandatory. Replay only the matching body,
        # through the same identifier, publication-time and clause validation.
        record = _cached(path, day, listing, url)
        if not record:
            payload = feeds.read_transient(notices.read_json, url, timeout=feeds.remaining(2))
            record = dict(day=day, listing=listing, url=url, at=now_cn().isoformat(), payload=payload)
        records[url] = record
        return record["payload"]

    try:
        with feeds.time_budget(10):
            notice = notices.fetch_session_notice(
                feeds.code(symbol), day, now_cn(), fetch, confirm_issuer=confirm
            )
        collected = now_cn()
        trace["notice"] = notice
        if not candidates and notice["status"] == "no_matching_evidence":
            if path and path.exists() and json.loads(path.read_text())["record"]["day"] == day:
                raise ValueError("已预取的停复牌公告从列表消失")
            trace["status"] = "no_candidate"
            return None
        proof = notices.verified_opening_resume(
            {"symbol": feeds.code(symbol), "session_notice": notice}, day, collected
        )
        attempts = notice["attempts"]
        changed = any(_change(str(r["payload"]["data"].get("notice_title", "")))
                      for r in records.values())
        if (changed or not proof or len(attempts) != len(candidates)
                or len(candidates) != 1 or any(a["status"] != "verified" for a in attempts)):
            detail = next((a.get("reason") or a.get("error") for a in attempts
                           if a["status"] != "verified"), None)
            raise ValueError(trace.get("reason") or detail or notice.get("error") or "公告冲突或不完整")
        proof = dict(proof, collected_at=collected.isoformat(), list_sha256=notice["list_sha256"],
                     verified_session_source=proof["text_source_url"])
        record = records[proof["text_source_url"]]
        proof["body_collected_at"] = record["at"]
        halt = dict(symbol=symbol, day=day, resume="1030", evidence=proof)
        verify(halt, symbol, day)
        if warm and path:
            feeds.remaining()
            _save(path, record)
        trace.update(status="verified", proof=proof)
        return halt
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        trace.update(status="unverified", reason=str(exc)[:120] if isinstance(exc, ValueError)
                     else type(exc).__name__)
        return ValueError(trace["reason"])
    finally:
        if archive:
            file = archive / f"{symbol}-{trace['at'].replace(':', '')}-{uuid4().hex[:12]}.json"
            try:
                _save(file, trace)
            except OSError as exc:
                audit.log("opening_notice_archive_error", day=day, symbol=symbol, error_type=type(exc).__name__)
        audit.log("opening_notice_check", symbol=symbol, day=day, status=trace.get("status", "error"),
                  reason=trace.get("reason"), candidates=trace.get("candidates"),
                  identity=trace.get("proof", {}).get("identity_source"))


def _lookup(day, symbols, runtime, warm=False, *, failures=None):
    """Bound the entire lookup; never backdate a newly discovered publication."""
    if day < now_cn().date().isoformat():
        return {}
    jobs = {s: (_collect, s, day, runtime, warm) for s in symbols if s in SUPPORTED}
    if not jobs:
        return {}
    try:
        with feeds.time_budget(12):
            results = feeds.parallel(jobs, optional=jobs)
    except TimeoutError as exc:
        results = dict.fromkeys(jobs, exc)
    errors = {s: str(proof)[:120] for s, proof in results.items() if isinstance(proof, Exception)}
    if errors:
        from .. import audit
        audit.log("opening_notice_unverified", day=day, failures=errors)
        if failures is not None:
            failures.update(errors)
    return {s: proof for s, proof in results.items() if proof and s not in errors}


def prefetch(day, runtime, *, failures=None, priority=()):
    """Warm the three dated issuer notices independently from account positions."""
    found = _lookup(day, sorted(SUPPORTED, key=lambda s: s not in priority), runtime, True, failures=failures)
    return {s: v["evidence"]["announcement_id"] for s, v in found.items()}


def opening_halts(day, symbols, prices, *, runtime=None, strict=False):
    errors = {}
    found = _lookup(day, set(symbols).intersection(prices), runtime, failures=errors)
    if strict and errors:
        raise ValueError("停复牌公告未核验 " + ", ".join(f"{s} {err}" for s, err in sorted(errors.items())))
    return {s: dict(v, previous_close=feeds.positive(prices[s])) for s, v in found.items()}


def verify(halt, symbol, day):
    """Recheck the dated, symbol-specific envelope after reading the paper ledger."""
    proof = halt["evidence"]
    if "identity_source" in proof or "issuer" in proof:
        if proof.get("identity_source") != "issuer_pdf":
            raise ValueError("停牌来源不符")
        issuer.verify(proof["issuer"], symbol, day)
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


def resolve_for_window(day, start, phase, runtime, prints, *, known=None):
    """Compare against frozen proofs. New proofs never enter plan.halts or authorize fills."""
    from .. import data

    plan = start["plan"]
    frozen = plan.get("halts", {})
    symbols = SUPPORTED.intersection(data.tracked(plan))
    failures = {}
    found = _lookup(day, symbols, runtime, failures=failures)
    statuses, conflicts, new, pending = {}, [], {}, []
    for s in sorted(symbols):
        old = frozen.get(s) or (known or {}).get(s)
        fresh = found.get(s)
        if fresh:
            verify(fresh, s, day)
            if old:
                verify(old, s, day)
            if s in prints:
                statuses[s] = "positive_auction"
            elif old and any(old["evidence"][k] != fresh["evidence"][k]
                             for k in ("announcement_id", "content_sha256", "published_at")):
                statuses[s] = "changed"
            elif s in frozen:
                statuses[s] = "confirmed"
                continue
            else:
                statuses[s] = "late_shadow"
                new[s] = dict(fresh, previous_close=feeds.positive(plan["prices"][s]))
                continue
        elif s in failures:
            statuses[s] = "unverified"
            if not any(term in failures[s] for term in ("变更", "冲突", "消失", "corrected", "mismatch")):
                if old:
                    pending.append(s)
                continue
        elif old:
            statuses[s] = "withdrawn"
        else:
            statuses[s] = "no_candidate"
            continue
        conflicts.append(s)
    return dict(phase=phase, checked_at=now_cn().isoformat(), statuses=statuses, failures=failures,
                shadow=new, conflicts=conflicts, pending=pending)
