from datetime import datetime, timedelta
import fcntl
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modules.etf_workspace import review_backup as job
from modules.etf_workspace.storage import backup, open_repository
from tools.production_log_guard import backup_issues


class ReviewBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = open_repository(Path(temp.name) / 'runtime')
        self.repo.initialize({'version': 1, 'plans': []})
        self.now = datetime.now(job.CN).replace(hour=17, minute=30)
        self.day = self.now.date()
        self.report = {'date': str(self.day), 'status': 'complete', 'assets': [{'samples': 50}]}
        self.key = self.repo.runtime / f'reviews/{self.day}.json'
        self.repo.write_document(self.key, self.report)

    def receipt(self):
        return self.repo.read_document(self.repo.runtime / job.HEALTH)

    def test_real_contention_retries_then_verifies_copy_and_is_idempotent(self):
        with (self.repo.runtime / backup.LOCK_NAME).open('a+') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with patch.object(job, 'sleep', side_effect=lambda seconds: fcntl.flock(held, fcntl.LOCK_UN)):
                result = job.run_backup(self.repo, self.day)
        self.assertEqual((result['status'], result['attempts']), ('complete', 2))
        path = Path(result['path'])
        self.assertEqual(result['sha256'], backup.manifest_path(path).stem)
        self.assertFalse(backup_issues(self.repo.runtime, self.now, self.report, result))
        with patch.object(self.repo, 'daily_backup', side_effect=AssertionError):
            self.assertEqual(job.run_backup(self.repo, self.day)['status'], 'already_complete')
        backup.manifest_path(path).unlink()
        self.assertTrue(backup_issues(self.repo.runtime, self.now, self.report, result))
        self.assertEqual(job.run_backup(self.repo, self.day)['status'], 'complete')

    def test_busy_budget_and_hard_error_propagate_and_can_recover(self):
        with (self.repo.runtime / backup.LOCK_NAME).open('a+') as held, patch.object(job, 'LOCK_WAIT', 0):
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(backup.MaintenanceBusy):
                job.run_backup(self.repo, self.day)
        self.assertEqual(self.receipt()['error'], 'MaintenanceBusy')
        with patch.object(self.repo, 'daily_backup', side_effect=OSError), patch.object(job, 'sleep') as wait:
            with self.assertRaises(OSError):
                job.run_backup(self.repo, self.day)
            wait.assert_not_called()
        self.assertEqual(self.receipt()['status'], 'failed')
        self.assertEqual(job.run_backup(self.repo, self.day)['status'], 'complete')

    def test_report_changes_during_copy_require_another_backup(self):
        original = self.repo.daily_backup

        def changed(day):
            path = original(day)
            self.repo.write_document(self.key, {**self.report, 'revision': 2})
            return path

        with patch.object(self.repo, 'daily_backup', side_effect=changed):
            with self.assertRaises(backup.BackupError):
                job.run_backup(self.repo, self.day)
        self.assertEqual(self.receipt()['status'], 'failed')
        self.assertEqual(job.run_backup(self.repo, self.day)['status'], 'complete')

    def test_deployment_rotation_attests_surviving_backup(self):
        first = job.run_backup(self.repo, self.day)
        release = self.repo.runtime / 'backups' / f'release-{self.day:%Y%m%d}T180000-123456789abc.sqlite3'
        self.repo.backup(release)
        result = job.rotate_after_release(self.repo.runtime)
        self.assertIn(Path(first['path']).name, result['deleted'])
        self.assertEqual(self.receipt()['path'], str(release))
        self.assertEqual(job.run_backup(self.repo, self.day)['status'], 'already_complete')
        self.repo.write_document(self.key, {**self.report, 'revision': 3})
        self.assertEqual(job.run_backup(self.repo, self.day)['operation'], 'daily')

    def test_rejected_release_retains_old_copy_and_receipt(self):
        receipt = job.run_backup(self.repo, self.day)
        release = self.repo.runtime / 'backups' / f'release-{self.day:%Y%m%d}T180000-123456789abc.sqlite3'
        self.repo.backup(release)
        self.repo.write_document(self.key, {**self.report, 'revision': 2})
        with self.assertRaises(backup.BackupError):
            job.rotate_after_release(self.repo.runtime)
        self.assertTrue(Path(receipt['path']).is_file())
        self.assertTrue(release.is_file())
        self.assertEqual(self.receipt(), receipt)

    def test_manual_copy_is_accepted_and_lock_conflict_preserves_receipt(self):
        job.manual_backup(self.repo, self.day, self.now)
        receipt = self.receipt()
        self.assertEqual(receipt['operation'], 'manual')
        with (self.repo.runtime / backup.LOCK_NAME).open('a+') as held, patch.object(job, 'LOCK_WAIT', 0):
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(job.run_backup(self.repo, self.day)['status'], 'already_complete')
            job.manual_backup(self.repo, self.day, self.now)
        self.assertEqual(receipt, self.receipt())

    def test_guard_missing_stale_or_killed_job(self):
        def issues(receipt):
            return backup_issues(self.repo.runtime, self.now, self.report, receipt)

        self.assertTrue(issues({}))
        self.assertFalse(backup_issues(self.repo.runtime, self.now.replace(hour=16), self.report, {}))
        running = {'status': 'running', 'date': str(self.day), 'at': self.now.isoformat()}
        self.assertFalse(issues(running))
        self.assertTrue(issues({**running, 'at': (self.now-timedelta(minutes=31)).isoformat()}))
        self.assertTrue(issues({**running, 'status': 'failed'}))
        result = job.run_backup(self.repo, self.day)
        self.assertTrue(issues({**result, 'date': '2000-01-01'}))
        self.assertTrue(issues({**result, 'report_sha256': 'bad'}))
