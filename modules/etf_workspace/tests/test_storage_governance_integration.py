"""Exercise maintenance entry points, actual recovery and production integration."""
from datetime import datetime, timezone
from contextlib import redirect_stdout
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.etf_workspace import daily_trade_review, storage_admin
from modules.etf_workspace.storage import backup
from modules.etf_workspace.storage import archive
from modules.etf_workspace.storage.archive import archive_month, evaluation_evidence
from modules.etf_workspace.storage.repository import TradingRepository


ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('governance_deploy', ROOT / 'scripts/deploy-production.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class GovernanceIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.runtime = self.folder / 'runtime'
        self.repo = TradingRepository(self.runtime)
        self.repo.initialize({'version': 1, 'plans': []})

    def tearDown(self):
        self.temp.cleanup()

    def admin(self, arguments):
        with redirect_stdout(io.StringIO()):
            return storage_admin.main(arguments)

    def seed_evidence(self):
        at = '2020-01-15T10:00:00+08:00'
        value = {'at': at, 'symbol': 'sh513310',
                 'config': {'rule_version': 'test-v1'},
                 'report': {'status': 'pass', 'price': '1.000000000000000001', 'events': []},
                 'feeds': {'etf': {'source': 'test', 'quote_at': at,
                                   'price': '1.000000000000000001', 'delay_seconds': 0}}}
        self.repo.append_evaluation(self.runtime, value)
        self.repo.append_event(self.runtime, {'at': at, 'evidence': 'retained'})
        with self.repo.backend.transaction() as connection:
            return connection.execute('SELECT evaluation_id FROM evaluations').fetchone()[0]

    def test_missing_runtime_maintenance_never_initializes_database(self):
        missing = self.folder / 'missing'
        commands = [
            ['capacity'], ['backup', '--destination', str(self.folder / 'backup.sqlite3')],
            ['rotate', '--plan', str(self.folder / 'plan.json')],
            ['archive', '--month', '2020-01'], ['verify'],
        ]
        for command in commands:
            with self.subTest(command=command), self.assertRaises(OSError):
                self.admin([*command, '--runtime', str(missing)])
        self.assertFalse(missing.exists())
        self.assertFalse((self.folder / 'plan.json').exists())

    def test_complete_archive_backup_recovers_history_and_exact_prices(self):
        evaluation_id = self.seed_evidence()
        before = self.repo.journal(self.runtime / 'evaluations/2020-01-15.jsonl')
        archive_month(self.repo, '2020-01', today='2026-12-11', reserve_bytes=0)
        destination = self.folder / 'backups' / 'complete.sqlite3'
        self.admin(['backup', '--runtime', str(self.runtime), '--destination', str(destination)])
        restored = self.folder / 'restored'
        self.admin(['restore', '--backup', str(destination), '--destination-runtime', str(restored)])
        recovered = TradingRepository(restored)
        self.assertEqual(recovered.journal(restored / 'evaluations/2020-01-15.jsonl'), before)
        self.assertEqual(evaluation_evidence(recovered, evaluation_id)['quotes'][0]['price'],
                         '1.000000000000000001')
        self.assertEqual(recovered.journal(restored / 'events.jsonl')[0]['evidence'], 'retained')
        self.assertTrue((restored / '.trading-db-required').is_file())

    def test_saved_rotation_plan_is_exclusive_and_cannot_target_another_runtime(self):
        plan = self.folder / 'review.json'
        command = ['rotate', '--runtime', str(self.runtime), '--plan', str(plan)]
        self.admin(command)
        original = plan.read_bytes()
        with self.assertRaises(FileExistsError):
            self.admin(command)
        self.assertEqual(plan.read_bytes(), original)
        value = json.loads(original)
        value['runtime'] = str(self.folder / 'someone-else')
        plan.write_text(json.dumps(value))
        with self.assertRaises(ValueError):
            self.admin([*command, '--apply'])

    def test_default_global_retention_keeps_only_newest_backup(self):
        # 默认策略是全局只留最新 1 份（跨日备/发布），不再是日备 1 + 发布 1。
        release = self.runtime / 'backups/release-20261201T120000.sqlite3'
        self.repo.backup(release)
        for day in ('2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04'):
            self.repo.daily_backup(day)
        remaining = sorted(p.name for p in (self.runtime / 'backups').glob('*.sqlite3'))
        self.assertEqual(remaining, ['2026-12-04.sqlite3'])
        self.assertFalse(release.is_file())

    def test_invalid_daily_retention_cannot_create_a_backup(self):
        for keep in (0, -1, True):
            with self.subTest(keep=keep), self.assertRaises(ValueError):
                self.repo.daily_backup('2026-12-11', keep=keep)
        with self.assertRaises(ValueError):
            self.repo.daily_backup('../escape')
        self.assertFalse((self.runtime / 'backups').exists())

    def test_old_and_new_release_backups_share_one_retention_budget(self):
        old_names = ['pre-release-a.sqlite3', 'pre-release-b.sqlite3']
        for name in [*old_names, 'release-20261210T160000.sqlite3', 'release-20261211T160000.sqlite3']:
            self.repo.backup(self.runtime / 'backups' / name)
        plan = backup.backup_inventory(self.runtime, keep_release=3, legacy_release_names=old_names)
        self.assertEqual(len(plan['delete']), 1)
        backup.apply_rotation(self.runtime, keep_release=3, legacy_release_names=old_names,
                              expected_plan=plan)
        self.assertEqual(len(list((self.runtime / 'backups').glob('*.sqlite3'))), 3)

    def test_directory_sync_failure_preserves_previous_backup(self):
        destination = self.folder / 'saved.sqlite3'
        self.repo.backup(destination)
        original = destination.read_bytes()
        self.repo.write_document(self.runtime / 'new-proof.json', {'proof': 'new'})
        with patch.object(backup, '_fsync_dir', side_effect=OSError('directory sync failed')):
            with self.assertRaises(OSError):
                self.repo.backup(destination)
        self.assertEqual(destination.read_bytes(), original)

    def test_review_observes_capacity_and_retains_completed_backup(self):
        store = SimpleNamespace(runtime=self.runtime, db=self.repo)
        now = datetime(2026, 12, 11, 16, tzinfo=timezone.utc)
        daily_trade_review.backup_review(store, now.date(), now)
        health = self.repo.read_document(self.runtime / 'health/storage-capacity.json')
        self.assertIn('disk_free_bytes', health)
        self.assertEqual(self.repo.read_document(self.runtime / 'health/backup.json')['status'], 'complete')
        with patch.object(backup, 'capacity_status', side_effect=OSError('capacity unavailable')):
            daily_trade_review.backup_review(store, now.date(), now)
        self.assertEqual(self.repo.read_document(self.runtime / 'health/storage-capacity.json')['status'], 'failed')
        self.assertEqual(self.repo.read_document(self.runtime / 'health/backup.json')['status'], 'complete')

    def test_deployment_backup_carries_monthly_evidence_as_business_user(self):
        evaluation_id = self.seed_evidence()
        archive_month(self.repo, '2020-01', today='2026-12-11', reserve_bytes=0)
        destination = self.runtime / 'backups/release-20261211T160000.sqlite3'

        def run_as_local(*args, **kwargs):
            self.assertEqual(args[:4], ('runuser', '-u', 'ai-invest-monitor', '--'))
            return subprocess.run(args[4:], check=True, text=True, **kwargs)

        with patch.object(deploy, 'RUNTIME', self.runtime), patch.object(deploy, 'run', side_effect=run_as_local):
            deploy.backup_database(destination, code_root=ROOT)
        restored = self.folder / 'restored-release'
        backup.restore_backup(destination, restored)
        self.assertEqual(evaluation_evidence(TradingRepository(restored), evaluation_id)['evaluation_id'],
                         evaluation_id)

    def test_direct_script_capacity_requires_no_config_or_business_initialization(self):
        result = subprocess.run([sys.executable, str(ROOT / 'modules/etf_workspace/storage_admin.py'),
                                 'capacity', '--runtime', str(self.runtime)],
                                check=True, text=True, capture_output=True)
        self.assertEqual(Path(json.loads(result.stdout)['database']).resolve(), self.repo.path)

    def test_history_reader_keeps_one_snapshot_while_archive_commits(self):
        self.seed_evidence()
        expected = self.repo.journal(self.runtime / 'evaluations/2020-01-15.jsonl')
        catalog_read = threading.Event()
        continue_reader = threading.Event()
        original = archive.read_catalog

        def pause_reader(connection):
            result = original(connection)
            if threading.current_thread().name.startswith('history-reader'):
                catalog_read.set()
                if not continue_reader.wait(10):
                    raise RuntimeError('Archive coordination timed out')
            return result

        with patch.object(archive, 'read_catalog', side_effect=pause_reader):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='history-reader') as pool:
                future = pool.submit(self.repo.journal, self.runtime / 'evaluations/2020-01-15.jsonl')
                try:
                    self.assertTrue(catalog_read.wait(10))
                    archive_month(self.repo, '2020-01', today='2026-12-11', reserve_bytes=0)
                finally:
                    continue_reader.set()
                self.assertEqual(future.result(timeout=10), expected)
        self.assertEqual(self.repo.journal(self.runtime / 'evaluations/2020-01-15.jsonl'), expected)

    def test_invalid_calendar_days_inside_month_range_stay_online(self):
        self.seed_evidence()
        invalid = '2020-01-32T10:00:00+08:00'
        self.repo.append_event(self.runtime, {'at': invalid, 'evidence': 'invalid-day'})
        self.repo.write_document(self.runtime / 'market.json', {'at': invalid})
        result = archive_month(self.repo, '2020-01', today='2026-12-11', reserve_bytes=0)
        with self.repo.backend.transaction() as connection:
            self.assertEqual(connection.execute('SELECT recorded_at FROM event_journal').fetchone()[0], invalid)
            self.assertEqual(connection.execute('SELECT collected_at FROM market_snapshots').fetchone()[0], invalid)
        self.assertGreaterEqual(result['skipped_total'], 2)

    def test_insufficient_space_is_rejected_before_copying_or_allocating_month(self):
        self.seed_evidence()
        with patch.object(archive.shutil, 'disk_usage', return_value=SimpleNamespace(free=0)):
            with patch.object(archive, '_create_temp_archive') as create:
                with self.assertRaises(OSError):
                    archive_month(self.repo, '2020-01', today='2026-12-11', reserve_bytes=0)
                create.assert_not_called()
        self.assertFalse((self.runtime / 'archives').exists())
        self.assertEqual(len(self.repo.journal(self.runtime / 'events.jsonl')), 1)


if __name__ == '__main__':
    unittest.main()
