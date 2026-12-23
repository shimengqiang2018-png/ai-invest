"""Verified opening suspensions. Missing quotes alone are never proof of a halt."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import re

from modules.etf_workspace import etf_session_notices as notices
from ..store import CN, now_cn
from . import feeds

# Only products whose issuer notice format has been checked against captured quotes.
SUPPORTED = frozenset({"513100", "513500", "159941"})


def _collect(symbol, day, previous_close):
    from .. import audit

    def fetch(url):
        payload = notices.read_json(url, timeout=feeds.remaining(2))
        if url.startswith(notices.LIST_URL.split("?")[0]):
            # Don't fall through to an old notice when a correction withdraws its
            # original assertion without repeating the exact suspension wording.
            since = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            for row in payload["Data"]:
                title = str(row.get("TITLE", ""))
                stamp = str(row.get("PUBLISHDATE") or "")[:10]
                if (row.get("FUNDCODE") == symbol and re.search(r"停牌|复牌|恢复交易", title)
                        and re.search(r"取消|撤销|更正|修订|延长|变更|提前恢复", title)
                        and (not stamp or stamp >= since)):
                    raise ValueError("停复牌公告存在变更")
        return payload

    try:
        with feeds.time_budget(5):
            notice = notices.fetch_session_notice(feeds.code(symbol), day, now_cn(), fetch)
        collected = now_cn()
        proof = notices.verified_opening_resume(
            {"symbol": feeds.code(symbol), "session_notice": notice}, day, collected
        )
        if not proof or any(a["status"] == "unavailable" for a in notice["attempts"]):
            audit.log("opening_notice_unverified", symbol=symbol, day=day, status=notice["status"])
            return None
        proof = dict(proof, collected_at=collected.isoformat(), list_sha256=notice["list_sha256"],
                     verified_session_source=proof["text_source_url"])
        halt = dict(symbol=symbol, day=day, resume="1030",
                    previous_close=feeds.positive(previous_close), evidence=proof)
        verify(halt, symbol, day)
        return halt
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        audit.log("opening_notice_unavailable", symbol=symbol, day=day, error_type=type(exc).__name__)
        return None


def opening_halts(day, symbols, prices):
    """Bound the entire lookup; never backdate a newly discovered publication."""
    if day < now_cn().date().isoformat():
        return {}
    jobs = {s: (_collect, s, day, prices[s]) for s in SUPPORTED.intersection(symbols) if s in prices}
    if not jobs:
        return {}
    try:
        with feeds.time_budget(6):
            results = feeds.parallel(jobs)
    except TimeoutError:
        from .. import audit
        audit.log("opening_notice_timeout", day=day, symbols=sorted(jobs))
        return {}
    return {s: proof for s, proof in results.items() if proof}


def verify(halt, symbol, day):
    """Recheck the dated, symbol-specific envelope after reading the paper ledger."""
    proof = halt["evidence"]
    cutoff = datetime.fromisoformat(day + "T09:25").replace(tzinfo=CN)
    published = datetime.fromisoformat(proof["published_at"])
    collected = datetime.fromisoformat(proof["collected_at"])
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
            or not published <= min(collected, cutoff) or collected > now_cn()):
        raise ValueError("停牌证据不符")
