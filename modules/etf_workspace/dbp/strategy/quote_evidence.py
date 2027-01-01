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

from tools.service_logging import exception_text
from ..store import default_runtime, now_cn


_request = ContextVar("quote_evidence", default=None)
_archive = ContextVar("audit_folder", default=None)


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
    except Exception as exc:
        finish(exc)
        raise
    finally:
        _request.reset(token)


def station(source, host):
    ctx = _request.get()
    if ctx is not None:
        ctx.update(times={}, source=source, host=host, responses=[], started=now_cn().isoformat())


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
    if not retain and error is None and _archive.get() is None:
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
