import sys
import time
import unittest
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "momentum-dashboard"))

from scheduler import (  # noqa: E402
    CN,
    JOB_TIMEOUT,
    MISSED_THRESHOLD,
    PRE_MARKET,
    Scheduler,
    in_window,
    is_tick_minute,
    next_tick,
)


def dt(text):
    return datetime.fromisoformat(text).replace(tzinfo=CN)


class SchedulerTests(unittest.TestCase):
    def test_pre_market_window_included(self):
        self.assertTrue(in_window(8 * 60 + 40))
        self.assertFalse(in_window(8 * 60 + 10))
        self.assertFalse(in_window(9 * 60 + 3))

    def test_pre_market_tick_is_0840(self):
        self.assertTrue(is_tick_minute(8 * 60 + 40, 40))
        self.assertFalse(is_tick_minute(8 * 60 + 41, 41))
        self.assertFalse(is_tick_minute(8 * 60 + 40, 41))

    def test_next_tick_from_before_open(self):
        # 08:00 → 当日 08:40（盘前补数）
        tick = next_tick(dt("2026-08-10T08:00:00"))  # 周一
        self.assertEqual("2026-08-10T08:40:00", tick.strftime("%Y-%m-%dT%H:%M:%S"))

    def test_next_tick_after_pre_market_goes_to_0907(self):
        # 08:41 → 当日 09:07（盘前刻度已过，下一个是上午第一个刻度）
        tick = next_tick(dt("2026-08-10T08:41:00"))
        self.assertEqual("2026-08-10T09:07:00", tick.strftime("%Y-%m-%dT%H:%M:%S"))

    def test_morning_first_tick(self):
        # 09:05 → 当日 09:07
        tick = next_tick(dt("2026-08-10T09:05:00"))  # 周一
        self.assertEqual("2026-08-10T09:07:00", tick.strftime("%Y-%m-%dT%H:%M:%S"))

    def test_morning_tick_after_phase(self):
        # 09:08 → 09:17
        tick = next_tick(dt("2026-08-10T09:08:00"))
        self.assertEqual("2026-08-10T09:17:00", tick.strftime("%Y-%m-%dT%H:%M:%S"))

    def test_afternoon_transition(self):
        # 11:57 之后 → 下午 13:07
        tick = next_tick(dt("2026-08-10T11:58:00"))
        self.assertEqual("2026-08-10T13:07:00", tick.strftime("%Y-%m-%dT%H:%M:%S"))


class WatchdogTests(unittest.TestCase):
    def _sched(self, last_run):
        sched = Scheduler(job=lambda: None, log=lambda *a, **k: None, name="t")
        sched.last_run = last_run
        return sched

    def test_catch_up_due_when_stalled_in_window(self):
        now = dt("2026-08-10T14:05:00")  # 周一，交易窗口
        sched = self._sched((now - timedelta(minutes=30)).isoformat())
        self.assertTrue(sched._catch_up_due(now))

    def test_no_catch_up_when_recent(self):
        now = dt("2026-08-10T14:05:00")
        sched = self._sched((now - timedelta(minutes=5)).isoformat())
        self.assertFalse(sched._catch_up_due(now))

    def test_no_catch_up_outside_window(self):
        now = dt("2026-08-10T12:30:00")  # 午休，不在交易窗口
        sched = self._sched((now - timedelta(hours=2)).isoformat())
        self.assertFalse(sched._catch_up_due(now))

    def test_no_catch_up_on_weekend(self):
        now = dt("2026-08-15T10:00:00")  # 周六
        sched = self._sched((now - timedelta(hours=24)).isoformat())
        self.assertFalse(sched._catch_up_due(now))

    def test_fire_timeout_does_not_block_scheduler(self):
        sched = Scheduler(job=lambda: time.sleep(5), log=lambda *a, **k: None, name="t")
        started = time.monotonic()
        with patch("scheduler.JOB_TIMEOUT", 1):
            sched._fire(dt("2026-08-10T14:05:00"))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3)
        self.assertTrue(sched.last_result.startswith("timeout"))

    def test_constants_sane(self):
        self.assertGreater(MISSED_THRESHOLD, 0)
        self.assertGreater(JOB_TIMEOUT, 0)

    def test_after_window_rolls_to_next_day(self):
        # 15:30 后 → 次日 09:07
        tick = next_tick(dt("2026-08-10T15:30:00"))
        self.assertEqual("2026-08-11T08:40:00", tick.strftime("%Y-%m-%dT%H:%M:%S"))

    def test_weekend_rolls_to_monday(self):
        # 周六 10:00 → 下周一 09:07
        tick = next_tick(dt("2026-08-15T10:00:00"))  # 周六
        self.assertEqual("2026-08-17T08:40:00", tick.strftime("%Y-%m-%dT%H:%M:%S"))

    def test_in_window_boundaries(self):
        self.assertTrue(in_window(9 * 60 + 7))
        self.assertTrue(in_window(11 * 60 + 57))
        self.assertFalse(in_window(12 * 60))
        self.assertTrue(in_window(13 * 60 + 7))
        self.assertTrue(in_window(15 * 60 + 27))
        self.assertFalse(in_window(15 * 60 + 30))


if __name__ == "__main__":
    unittest.main()
