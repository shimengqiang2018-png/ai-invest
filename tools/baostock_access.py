"""Single collector lease and persistent BaoStock wire-request budget.

All collectors using the same root share this policy. Unmanaged programs on
the same public IP are outside its accounting; the first day is conservative.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta
import fcntl
import json
import math
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

CN = ZoneInfo('Asia/Shanghai')


class CollectorBusy(Exception):
    pass


@contextmanager
def collector_lease(root):
    """Hold before login, including discovery, retries and logout."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'baostock-collector.lock').open('a+') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CollectorBusy('another collector already owns the BaoStock session') from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class RequestBudget:
    def __init__(self, root, interval=2.0, daily_limit=35000, first_day_limit=2000,
                 clock=time.time, sleep=time.sleep, log=lambda message: None):
        self.root = Path(root)
        self.interval = float(interval)
        self.daily_limit = int(daily_limit)
        self.first_day_limit = int(first_day_limit)
        if not math.isfinite(self.interval) or self.interval < 2:
            raise ValueError('BaoStock wire interval must be at least 2 seconds')
        if not 1 <= self.first_day_limit <= self.daily_limit <= 40000:
            raise ValueError('BaoStock request budget must reserve headroom below 50000')
        self.clock, self.sleep, self.log = clock, sleep, log
        self.root.mkdir(parents=True, exist_ok=True)
        self.last_pause_day = None

    def before_send(self):
        """Count every send, including pagination/login/retry, before transmission.

        Reserve a slot atomically. Exhaustion waits for the next China calendar
        day without sending probes; termination remains interruptible by SIGTERM.
        Malformed accounting fails closed rather than silently resetting quota.
        """
        state_path = self.root / 'baostock-request-budget.json'
        while True:
            with (self.root / 'baostock-request-budget.lock').open('a+') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                now = self.clock()
                at = datetime.fromtimestamp(now, CN)
                day = at.date().isoformat()
                try:
                    state = json.loads(state_path.read_text())
                except FileNotFoundError:
                    state = {'day': day, 'requests': 0, 'limit': self.first_day_limit,
                             'bootstrap_day': day, 'last_send_epoch': 0}
                if (not isinstance(state, dict) or not isinstance(state.get('requests'), int)
                        or state['requests'] < 0 or not isinstance(state.get('day'), str)):
                    raise ValueError('invalid BaoStock request-budget state; refusing to reset')
                if state['day'] > day:
                    raise ValueError('BaoStock accounting day is in the future; refusing quota reset')
                if state['day'] != day:
                    state.update(day=day, requests=0, limit=self.daily_limit)
                limit = min(int(state.get('limit', self.daily_limit)), self.daily_limit)
                if not 1 <= limit <= 40000:
                    raise ValueError('invalid persisted BaoStock quota')
                if state['requests'] >= limit:
                    tomorrow = (at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    wait = max(0.1, (tomorrow - at).total_seconds())
                    if self.last_pause_day != day:
                        self.log('[request budget] quota=%s/%s; pause until %s' %
                                 (state['requests'], limit, tomorrow.isoformat()))
                        self.last_pause_day = day
                else:
                    last = float(state.get('last_send_epoch', 0))
                    if not math.isfinite(last):
                        raise ValueError('invalid BaoStock last-send timestamp')
                    wait = max(0, self.interval - (now - last))
                    if wait <= 0:
                        state.update(requests=state['requests'] + 1, last_send_epoch=now,
                                     interval_seconds=self.interval)
                        temp = state_path.with_name(state_path.name + '.tmp.' + str(os.getpid()))
                        with temp.open('w') as output:
                            json.dump(state, output, ensure_ascii=False)
                            output.flush()
                            os.fsync(output.fileno())
                        temp.replace(state_path)
                        return
            # Never keep the state-file lock while waiting; it is also used by
            # status readers and a later collector after a restart.
            self.sleep(min(30, wait))
