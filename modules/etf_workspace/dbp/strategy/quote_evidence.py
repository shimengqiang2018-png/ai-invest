"""DBP auction, daily and minute quotes. Capture before decoding, outside the trading database."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4
from time import monotonic
from collections import defaultdict
from math import ceil

from tools.service_logging import exception_text
from ..store import default_runtime, now_cn


_request = ContextVar("quote_evidence", default=None)
_run = ContextVar("quote_run", default=None)
_archive = ContextVar("audit_folder", default=None)


def capturing():
    return _run.get() is not None


def write(path, raw):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(raw)
            tmp.flush()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def save(path, obj):
    write(path, json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False).encode())


@contextmanager
def isolated():
    ctx = _request.get()
    token = _request.set(dict(ctx, responses=[]) if ctx else None)
    try:
        yield
    finally:
        _request.reset(token)


@contextmanager
def capture(runtime, day, phase, run_id):
    samples = []
    token = _run.set((runtime, day, phase, run_id, samples))
    try:
        yield samples
    finally:
        _run.reset(token)


def statistics(samples):
    grouped = defaultdict(list)
    for source, elapsed, error in samples:
        grouped[source].append((elapsed, error))
    return {s: dict(attempts=len(rows), failed=sum(error for _, error in rows),
                    p95_ms=sorted(rows)[ceil(len(rows)*.95)-1][0]) for s, rows in grouped.items()}


@contextmanager
def archive(folder):
    """During independent review retain successful responses as well, including conflicts."""
    token = _archive.set(folder)
    try:
        yield
    finally:
        _archive.reset(token)


@contextmanager
def request(symbol, day, cutoff, kind="minute"):
    folder = _archive.get()
    if _run.get() and folder is None:
        runtime, day, _, _, _ = _run.get()
        folder = runtime / "quote-evidence" / day
    if folder is None and not os.getenv("ETF_DBP_RUNTIME"):
        yield
        return
    if not day:
        day = now_cn().date().isoformat()
    if folder is None:
        folder = default_runtime() / "quote-evidence" / date.fromisoformat(day).isoformat()
    token = _request.set(dict(symbol=symbol, day=day, kind=kind, cutoff=cutoff, folder=folder, responses=[]))
    try:
        yield
        finish()
    except Exception as exc:
        finish(exc)
        raise
    finally:
        _request.reset(token)


def station(source, host):
    ctx = _request.get()
    if ctx is not None:
        if ctx.get("started") and ctx["responses"] and capturing():
            finish()
        ctx.update(clock=monotonic(), times={}, source=source, host=host, responses=[], started=now_cn().isoformat())


def http_error(error):
    if _request.get() is not None:
        try:
            body(error.read())
        except OSError:
            pass
        finish(error)


def body(raw):
    ctx = _request.get()
    if ctx is not None:
        ctx["responses"].append(bytes(raw))


def timestamps(bars, day, cutoff, session):
    ctx = _request.get()
    if ctx is None or not isinstance(bars, (tuple, list)):
        return
    stamps = [b.get("datetime") for b in bars if isinstance(b, dict)]
    seen = [t.strftime("%H%M") for t in stamps if isinstance(t, datetime) and t.date() == day]
    ctx["times"] = dict(stamps=seen, missing=sorted(t for t in set(session) - set(seen) if not cutoff or t <= cutoff))


def finish(error=None, *, retain=False):
    ctx = _request.get()
    if ctx is None or not ctx.get("started"):
        return
    record = {k: ctx[k] for k in ("symbol", "day", "kind", "cutoff", "source", "host", "started")}
    ctx["started"] = None
    if _run.get():
        from . import feeds
        _, _, phase, run_id, samples = _run.get()
        try:
            left = feeds.remaining()
        except TimeoutError:
            left = 0
        record.update(phase=phase, run_id=run_id, parser=1,
                      normalized_units="series" if ctx["kind"] == "overseas" else "CNY/shares",
                      remaining=left, elapsed_ms=round((monotonic() - ctx["clock"]) * 1000))
        samples.append((record["source"], record["elapsed_ms"], error is not None))
    if not retain and error is None and _archive.get() is None and not _run.get():
        return
    folder = ctx["folder"]
    record.update(**ctx["times"], at=now_cn().isoformat(),
                  error=exception_text(error, 1200) if error else None, bodies=[])
    try:
        for raw in ctx["responses"]:
            digest = hashlib.sha256(raw).hexdigest()
            path = folder / (digest + ".gz")
            if not path.exists():
                write(path, gzip.compress(raw, compresslevel=1, mtime=0))
            record["bodies"].append(dict(sha256=digest, size=len(raw)))
        save(folder / (uuid4().hex + ".json"), record)
    except OSError:
        # Never alter routing, fills or quote validation because a diagnostic disk failed.
        logging.getLogger("ai_invest.dbp").exception("quote_evidence_write_failed")
        if _archive.get() is not None:
            raise
