"""Wall-clock boundaries are converted once. Network jobs never own a ledger connection."""
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from datetime import timedelta
from queue import Empty, SimpleQueue
from threading import Thread
from time import monotonic

_DEADLINE = ContextVar("dbp_job_end", default=None)
_LIMITS = {"prefetch": 100, "preopen": 100, "auction": 25, "open": 50, "followup": 50, "close": 150}
_NETWORK = {"prefetch": 92, "preopen": 87, "auction": 20, "open": 40, "followup": 40, "close": 125}
_NEXT = {"prefetch": ("0825", "0835", "0845"), "preopen": ("0855",), "auction": ("0926", "0927", "0928"),
         "open": ("0934",), "followup": ("1034",), "close": ("1525",)}


def active():
    return _DEADLINE.get() is not None


def left(limit):
    if not active():
        return limit
    return min(limit, max(0, _DEADLINE.get() - monotonic()))


def check():
    if left(1) <= 0:
        raise TimeoutError("纸面任务超过提交时限")


@contextmanager
def window(phase, now, started, last=None):
    from . import feeds

    end = started + _LIMITS[phase]
    if last:
        final = now.replace(hour=int(last[:2]), minute=int(last[2:]), second=0, microsecond=0)
        end = min(end, monotonic() + (final + timedelta(minutes=1) - now).total_seconds() - 1)
        for stamp in _NEXT[phase]:
            tick = final.replace(hour=int(stamp[:2]), minute=int(stamp[2:]))
            if tick > now:
                end = min(end, monotonic() + (tick - now).total_seconds() - 1)
                break
    token = _DEADLINE.set(end)
    try:
        check()
        # Reserve the last fraction of a late invocation too. Never reset on fallback.
        network = min(_NETWORK[phase] - (monotonic() - started), left(150) * .9)
        yield feeds.time_budget(network)
    finally:
        _DEADLINE.reset(token)


def submit_reads(tasks, workers):
    """Only used by bounded one-shot jobs. A blocked DNS call cannot hold interpreter exit."""
    queue = SimpleQueue()
    futures = {}
    for key, (func, *args) in tasks.items():
        futures[key] = Future()
        queue.put((futures[key], copy_context(), func, args))

    def read():
        while True:
            try:
                future, context, func, args = queue.get_nowait()
            except Empty:
                return
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(context.run(func, *args))
            except BaseException as exc:
                future.set_exception(exc)

    for _ in range(min(workers, len(tasks))):
        Thread(target=read, daemon=True).start()
    return futures
