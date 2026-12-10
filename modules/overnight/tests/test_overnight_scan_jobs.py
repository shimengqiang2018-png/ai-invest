import threading
import time
import tempfile
from pathlib import Path
import unittest
from modules.overnight.scan_jobs import ScanJobs

class ScanJobTests(unittest.TestCase):
    def test_nonblocking_singleflight_progress_cache_and_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            started=threading.Event();release=threading.Event();calls=[]
            def slow(day,root,progress):
                calls.append(day);progress(25,100);started.set();release.wait(2)
                return dict(day=day,status='ok',candidates=[],mode='5m')
            jobs=ScanJobs(slow,tmp)
            code,value=jobs.request('2026-12-01')
            self.assertEqual(code,202);self.assertTrue(started.wait(1))
            self.assertEqual(jobs.request('2026-12-01')[1]['progress']['processed'],25)
            self.assertEqual(jobs.request('2026-11-30')[1]['status'],'busy')
            job_id=value['job_id']
            Path(tmp,'manifest.sqlite').write_text('changed while scanning')
            self.assertEqual(jobs.request('2026-12-01')[1]['job_id'],job_id)
            self.assertEqual(jobs.request('2026-12-01',job_id)[1]['status'],'running')
            release.set()
            for _ in range(100):
                code,value=jobs.request('2026-12-01',job_id)
                if code==200:break
                time.sleep(.01)
            self.assertEqual(code,200);self.assertEqual(calls,['2026-12-01'])
            Path(tmp,'manifest.sqlite').write_text('new revision')
            self.assertEqual(jobs.request('2026-12-01')[0],202)
    def test_failure_returns_json_contract_and_can_retry(self):
        def broken(*a,**kw):raise RuntimeError('internal path must not leak')
        jobs=ScanJobs(broken,'/nonexistent')
        _,initial=jobs.request('2026-12-01')
        for _ in range(100):
            code,value=jobs.request('2026-12-01',initial['job_id'])
            if code==200:break
            time.sleep(.01)
        self.assertEqual(value['status'],'failed');self.assertNotIn('internal',value['reason'])
        # Same-date retry starts a fresh job after failure.
        _,retried=jobs.request('2026-12-01')
        self.assertNotEqual(retried['job_id'],initial['job_id'])
        for _ in range(100):
            if jobs.request('2026-12-01',retried['job_id'])[0]==200:break
            time.sleep(.01)
        # Another date starts a fresh job rather than being permanently blocked.
        self.assertEqual(jobs.request('2026-11-30')[0],202)

    def test_profiles_isolate_cache_job_ids_and_industry_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls=[]
            def scan(day,root,progress):
                calls.append(day)
                return dict(day=day,status='ok',candidates=[])
            jobs=ScanJobs(scan,tmp)
            def finish(profile):
                _,value=jobs.request('2026-12-01',profile=profile)
                token=value['job_id']
                for _ in range(100):
                    code,value=jobs.request('2026-12-01',token,profile=profile)
                    if code==200:return value
                    time.sleep(.01)
                self.fail('job did not finish')
            base=finish('baseline');enhanced=finish('enhanced')
            self.assertNotEqual(base['job_id'],enhanced['job_id'])
            self.assertEqual(enhanced['profile'],'enhanced')
            self.assertEqual(jobs.request('2026-12-01',base['job_id'],profile='enhanced')[0],404)
            Path(tmp,'industry-history.json').write_text('{}')
            self.assertEqual(jobs.request('2026-12-01')[1]['job_id'],base['job_id'])
            self.assertNotEqual(finish('enhanced')['job_id'],enhanced['job_id'])
            self.assertEqual(len(calls),3)
