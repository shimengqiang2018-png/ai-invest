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
