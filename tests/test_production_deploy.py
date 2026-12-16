"""Validate deployment guards without touching services or production data."""
from datetime import datetime
import importlib.util
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('production_deploy', Path(__file__).resolve().parents[1]/'scripts/deploy-production.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class DeploymentGuardsTests(unittest.TestCase):
    def test_running_oneshot_blocks_switch(self):
        with patch.object(deploy, 'unit_state', return_value='activating'):
            with self.assertRaises(RuntimeError):
                deploy.require_idle_jobs()

    def test_idle_jobs_allow_switch(self):
        with patch.object(deploy, 'unit_state', return_value='inactive'):
            deploy.require_idle_jobs()

    def test_missing_production_database_is_never_created(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(deploy, 'RUNTIME', Path(directory)):
                with self.assertRaises(subprocess.CalledProcessError):
                    deploy.business_snapshot()
            self.assertFalse((Path(directory)/'trading.sqlite3').exists())

    def test_root_snapshot_uses_business_user(self):
        with patch.object(deploy.os, 'geteuid', return_value=0), patch.object(deploy, 'run') as run:
            run.return_value.stdout = '{}'
            self.assertEqual(deploy.business_snapshot(), {})
            self.assertEqual(run.call_args.args[:4], ('runuser', '-u', 'ai-invest-monitor', '--'))

    def test_maintenance_window_leaves_preopen_analysis_buffer(self):
        deploy.require_maintenance_window(datetime(2026, 12, 11, 8, 49))
        with self.assertRaises(RuntimeError):
            deploy.require_maintenance_window(datetime(2026, 12, 11, 8, 50))
        deploy.require_maintenance_window(datetime(2026, 12, 11, 16, 10))

    def test_market_hours_override_requires_explicit_option(self):
        now = datetime(2026, 12, 11, 10, 15)
        with self.assertRaises(RuntimeError):
            deploy.require_maintenance_window(now)
        deploy.require_maintenance_window(now, allow_during_market=True)

    def test_dbp_jobs_checked_for_idle_before_switch(self):
        calls = []
        def state(unit):
            calls.append(unit)
            return 'inactive'
        with patch.object(deploy, 'unit_state', side_effect=state):
            deploy.require_idle_jobs()
        for unit in ('ai-invest-dbp-plan.service', 'ai-invest-dbp-open.service',
                     'ai-invest-dbp-followup.service', 'ai-invest-dbp-close.service',
                     'ai-invest-dbp-prefetch.service'):
            self.assertIn(unit, calls)

    def test_write_checksums_manifest(self):
        import hashlib
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            (release / 'a.txt').write_text('hello')
            (release / 'sub').mkdir()
            (release / 'sub' / 'b.bin').write_bytes(b'abc')
            deploy.write_checksums(release)
            manifest = (release / 'SHA256SUMS').read_text()
            self.assertIn(f"{hashlib.sha256(b'hello').hexdigest()}  a.txt\n", manifest)
            self.assertIn(f"{hashlib.sha256(b'abc').hexdigest()}  sub/b.bin\n", manifest)
            self.assertNotIn('SHA256SUMS', manifest)

    def test_prune_releases_keeps_current_previous_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            releases = root / 'releases'
            for name in ('current-release', 'previous-release', 'old-a', 'old-b'):
                target = releases / name
                target.mkdir(parents=True)
                (target / 'file.txt').write_text(name)
            outside = root / 'outside'
            outside.mkdir()
            (outside / 'keep.txt').write_text('keep')
            (releases / 'linked').symlink_to(outside)
            with patch.object(deploy, 'APP', root):
                result = deploy.prune_releases(releases / 'current-release', releases / 'previous-release')
            self.assertEqual(sorted(Path(p).name for p in result['deleted']), ['old-a', 'old-b'])
            self.assertTrue((releases / 'current-release').is_dir())
            self.assertTrue((releases / 'previous-release').is_dir())
            self.assertFalse((releases / 'old-a').exists())
            self.assertFalse((releases / 'old-b').exists())
            self.assertTrue((outside / 'keep.txt').exists())
            self.assertTrue((releases / 'linked').is_symlink())
