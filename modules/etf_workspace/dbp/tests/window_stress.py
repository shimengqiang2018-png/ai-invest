"""Local-only scheduler fault rehearsal. No service, network, or delivery calls."""
from concurrent.futures import ThreadPoolExecutor
from statistics import quantiles
import subprocess
import sys
from threading import Event
from time import monotonic

from .test_dbp_stability import TransportTests, WindowTests, clock
from ..strategy import deadlines, feeds


def fallback():
    release = Event()
    second = {"0931": (2., 200), "0932": (2., 100)}
    short = {"0931": (1., 300)}
    first = dict(second, **{"0931": (1., 200)})

    def stalled():
        release.wait(5)
        return first

    def validate(source, value):
        feeds.require_minutes(value, "0932")
        return value

    def fetch(a, b):
        with feeds.time_budget(.8):
            return feeds._with_fallback({"a": a, "b": b}, "stress", validate, order=("a", "b"))

    def timeout():
        raise TimeoutError("injected")

    with deadlines.window("followup", clock("10:33"), monotonic(), "1034") as budget, budget:
        try:
            chosen = fetch(stalled, lambda: second)
        finally:
            release.set()
        assert fetch(lambda: short, lambda: second) == second
        try:
            fetch(timeout, timeout)
        except RuntimeError:
            pass
        else:
            raise AssertionError("all failed but accepted")
        assert chosen == second and chosen is not first


def run_case(case):
    result = case.run()
    if not result.wasSuccessful():
        raise AssertionError(result.errors + result.failures)


def exit_test(_):
    code = """
from modules.etf_workspace.dbp.tests.window_stress import *
with deadlines.window('followup', clock('10:33'), monotonic(), '1034') as budget, budget, feeds.time_budget(.8):
    assert feeds._with_fallback({'a':lambda:Event().wait(60),'b':lambda:2},'test',lambda _,x:x,order=('a','b'))==2
"""
    at = monotonic()
    subprocess.run([sys.executable, "-B", "-c", code], timeout=10, check=True)
    return monotonic() - at


def main():
    if not __debug__:
        raise RuntimeError("Assertions required")
    for _ in range(100):
        fallback()
        run_case(TransportTests("test_db_lock_cannot_consume_whole_window_or_bypass_guard"))
        run_case(WindowTests("test_parent_changed_or_clock_expired_during_commit_rolls_back"))
    print("100/100 each: stalled primary, late return, short prefix, all failed, SQLite lock, stale parent, expired commit")
    with ThreadPoolExecutor(3) as pool:
        times = list(pool.map(exit_test, range(100)))
    print("blocked 60s, exit seconds", len(times), "p95", quantiles(times, n=20)[-1], "max", max(times))


if __name__ == "__main__":
    main()
