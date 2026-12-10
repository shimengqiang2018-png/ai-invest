"""Bounded background scans so HTTP requests never wait for archive traversal."""
from copy import deepcopy
from pathlib import Path
import threading
import uuid
from . import five_minute


class ScanJobs:
    def __init__(self, scan=None, root=None):
        self.scan = scan
        self.root = Path(root) if root is not None else five_minute.history_root()
        self.lock = threading.Lock()
        self.jobs = {}
        self.active = None

    def _revision(self, profile):
        revision = []
        for suffix in ('', '-wal'):
            try:
                stat = (self.root / ('manifest.sqlite' + suffix)).stat()
                revision.append((stat.st_mtime_ns, stat.st_size))
            except OSError:
                revision.append(None)
        if profile == 'enhanced':
            try:
                stat=(self.root/'industry-history.json').stat()
                revision.append((stat.st_mtime_ns,stat.st_size))
            except OSError:
                revision.append(None)
            from .five_enhanced import VERSION
            revision.append(VERSION)
        return tuple(revision)

    def request(self, day, job_id=None, *, profile='baseline'):
        if profile not in {'baseline','enhanced'}:raise ValueError('策略版本无效')
        key = (day, profile, self._revision(profile))
        with self.lock:
            if job_id:
                for saved_key, saved in self.jobs.items():
                    if saved_key[:2] == (day,profile) and saved.get('job_id') == job_id:
                        return (202 if saved['status'] == 'running' else 200), deepcopy(saved)
                return 404, {'error':'筛选任务已过期，请重新筛选'}
            if self.active is not None and self.active[:2] == (day,profile):
                return 202, deepcopy(self.jobs[self.active])
            if key in self.jobs and self.jobs[key]['status'] == 'failed':
                del self.jobs[key]
            if key in self.jobs:
                value = deepcopy(self.jobs[key])
                return (202 if value['status'] == 'running' else 200), value
            if self.active is not None:
                return 202, dict(day=day, mode='5m', profile=profile, status='busy', candidates=[],
                                 reason=f'正在筛选 {self.active[0]}，完成后自动继续当前日期', retry_after=2)
            self.jobs = {k:v for k,v in self.jobs.items() if v['status'] != 'failed'}
            while len(self.jobs) >= 8:
                del self.jobs[next(iter(self.jobs))]
            self.jobs[key] = dict(day=day, mode='5m', profile=profile, status='running', candidates=[],
                                  reason='正在后台筛选历史行情', progress={'processed':0}, retry_after=2, job_id=uuid.uuid4().hex)
            self.active = key
            threading.Thread(target=self._run, args=(key,day,profile), daemon=True,
                             name='overnight-five-scan').start()
            return 202, deepcopy(self.jobs[key])

    def _run(self, key, day, profile):
        def progress(processed, total):
            with self.lock:
                self.jobs[key]['progress'] = {'processed':processed, 'total':total}
        try:
            if profile == 'enhanced' and self.scan is None:
                from .five_enhanced import scan
            else:
                scan=self.scan or five_minute.scan
            value = scan(day, self.root, progress=progress)
            # Same-day incomplete archives can improve without a manifest commit.
            # Terminal responses are reusable only for this archive generation.
        except Exception:
            value = dict(day=day, mode='5m', profile=profile, status='failed', candidates=[],
                         reason='历史筛选失败，请稍后重试')
        with self.lock:
            value['profile'] = profile
            value['job_id'] = self.jobs[key]['job_id']
            self.jobs[key] = value
            self.active = None
