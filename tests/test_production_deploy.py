"""Validate deployment guards without touching services or production data."""
from datetime import datetime
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('production_deploy', Path(__file__).resolve().parents[1]/'scripts/deploy-production.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class DbpDeploymentTests(unittest.TestCase):
    release = Path(__file__).resolve().parents[1]
    templates = release / 'config/systemd'

    def test_timer_upgrade_keeps_local_policy_and_skips_uninstalled_units(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(deploy.dbp_templates_for(self.release, root, {}), {})
            timer = root / 'ai-invest-dbp-plan.timer'
            timer.write_text(
                '[Unit]\nOnFailure=notify.service\n[Timer]\n'
                'OnCalendar=Mon..Fri *-*-* 08:45:00 Asia/Shanghai\n'
                'Persistent=true\nAccuracySec=5s\nUnit=ai-invest-dbp-plan.service\n'
                '[Install]\nWantedBy=local.target\n')
            templates = deploy.dbp_templates_for(self.release, root, {})
            self.assertEqual(set(templates), {timer.name, 'ai-invest-dbp-plan.service'})
            original = timer.read_text()
            migrated = deploy.dbp_unit_text(timer, original, templates[timer.name])
            for minute in ('08:45', '08:55', '09:26', '09:27', '09:28'):
                self.assertIn('OnCalendar=Mon..Fri *-*-* ' + minute + ':00 Asia/Shanghai', migrated)
            self.assertIn('OnFailure=notify.service', migrated)
            self.assertIn('WantedBy=local.target', migrated)
            self.assertIn('Persistent=false', migrated)
            self.assertIn('AccuracySec=1s', migrated)
            self.assertNotIn('Persistent=true', migrated)
            self.assertEqual(deploy.dbp_unit_text(timer, migrated, templates[timer.name]), migrated)
            self.assertEqual(timer.read_text(), original)  # Planning must not change the host.
            with self.assertRaisesRegex(RuntimeError, 'Custom DBP calendar'):
                deploy.dbp_unit_text(timer, original.replace('08:45', '08:47'), templates[timer.name])
            with patch.object(deploy, 'run') as run:
                run.side_effect = lambda *args, **kw: subprocess.CompletedProcess(
                    args, 0, stdout=migrated if args[-1] == timer.name else templates[args[-1]].read_text())
                deploy.check_dbp_units(templates)
                migrated += '\n[Timer]\nPersistent=true\n'
                with self.assertRaisesRegex(RuntimeError, 'Conflicting DBP timer'):
                    deploy.check_dbp_units(templates)

    def test_legacy_dbp_service_dropin_follows_shared_release(self):
        template = self.templates / 'ai-invest-dbp-plan.service'
        settings = ('[Service]\nWorkingDirectory=/opt/ai-invest-dbp/current\n'
                    'ExecStart=\nExecStart=/usr/bin/python3.11 -m modules.etf_dbp.scheduler --job preopen\n'
                    'MemoryMax=1G\nUnsetEnvironment=ETF_DBP_NOTIFY_ENABLE ETF_DBP_NOTIFY_CHANNELS\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '90-paper-only.conf'
            updated = deploy.dbp_unit_text(path, settings, template)
        self.assertIn('WorkingDirectory=/opt/ai-invest-intraday/current', updated)
        self.assertIn('modules.etf_workspace.dbp.scheduler --job preopen', updated)
        self.assertIn('MemoryMax=1G\nUnsetEnvironment=ETF_DBP_NOTIFY_ENABLE ETF_DBP_NOTIFY_CHANNELS', updated)
        with patch.object(deploy, 'run') as run:
            run.return_value.stdout = template.read_text() + updated
            deploy.check_dbp_units({template.name: template})
            run.return_value.stdout += 'WorkingDirectory=/opt/ai-invest-dbp/releases/old\n'
            with self.assertRaisesRegex(RuntimeError, 'working directory'):
                deploy.check_dbp_units({template.name: template})

    def test_close_enables_verified_archive_once(self):
        template = self.templates / 'ai-invest-dbp-close.service'
        old = template.read_text().replace('Environment=ETF_DBP_DAILY_BACKUP=1\n', '')
        upgraded = deploy.dbp_unit_text(template, old, template)
        self.assertEqual(upgraded.count('Environment=ETF_DBP_DAILY_BACKUP=1'), 1)
        self.assertEqual(deploy.dbp_unit_text(template, upgraded, template), upgraded)

    def test_dbp_health_requires_active_paper_release_identity(self):
        dbp = dict(ok=True, service='etf-dbp', version='dbp-paper-v2', mode='paper')
        with (patch.object(deploy.urllib.request, 'build_opener') as opener,
              patch.object(deploy.time, 'sleep')):
            request = opener.return_value.open
            request.side_effect = lambda url, timeout: io.StringIO(
                json.dumps(dbp if ':8767' in url else {'ok': True}))
            deploy.health(self.release, dbp_active=False)
            request.assert_called_once_with('http://127.0.0.1:8766/healthz', timeout=3)
            deploy.health(self.release, dbp_active=True)
            for key, wrong in [('mode', 'live'), ('version', 'dbp-paper-v1'), ('service', 'other')]:
                with self.subTest(key=key), patch.dict(dbp, {key: wrong}):
                    with self.assertRaisesRegex(ValueError, '8767'):
                        deploy.health(self.release, dbp_active=True)


class DeploymentGuardsTests(unittest.TestCase):
    def test_momentum_env_is_removed_from_installed_unit_text(self):
        original = (
            "[Service]\nEnvironment=AI_INVEST_MOMENTUM_CACHE_DIR=/var/lib/ai-invest-intraday/etf-momentum/cache\n"
            "Environment=PYTHONUNBUFFERED=1\n"
        )
        updated = deploy.drop_momentum_env(original)
        self.assertNotIn('AI_INVEST_MOMENTUM', updated)
        self.assertIn('Environment=PYTHONUNBUFFERED=1\n', updated)

    def test_web_unit_drops_retired_intraday_config_and_dependency(self):
        original = (
            "[Unit]\nAfter=network-online.target ai-invest-intraday.service\n"
            "[Service]\n"
            "ExecStart=/usr/bin/python3.11 /opt/ai-invest-intraday/current/modules/etf_workspace/intraday_web.py "
            "--config /opt/ai-invest-intraday/current/modules/etf_workspace/config/intraday_513310.json "
            "--runtime /var/lib/ai-invest-intraday --port 8766\n"
        )
        updated = deploy.web_unit_text(original)
        self.assertNotIn('--config', updated)
        self.assertNotIn('ai-invest-intraday.service', updated)
        self.assertIn('After=network-online.target\n', updated)
        self.assertIn('intraday_web.py --runtime /var/lib/ai-invest-intraday --port 8766', updated)


    def test_guard_can_finish_but_cannot_block_indefinitely(self):
        guard = 'ai-invest-production-guard.service'
        def state(unit):
            return next(states, 'activating') if unit == guard else 'inactive'
        with patch.object(deploy, 'unit_state', side_effect=state), patch.object(deploy.time, 'sleep') as wait:
            states = iter(['activating', 'inactive'])
            deploy.require_idle_jobs()
            wait.assert_called_once_with(0.5)
            with self.assertRaisesRegex(RuntimeError, 'production-guard'):
                deploy.require_idle_jobs()

    def test_running_oneshot_blocks_switch(self):
        with patch.object(deploy, 'unit_state', return_value='activating'):
            with self.assertRaises(RuntimeError):
                deploy.require_idle_jobs()

    def test_idle_jobs_allow_switch(self):
        with patch.object(deploy, 'unit_state', return_value='inactive'):
            deploy.require_idle_jobs()

    def test_maintenance_window_leaves_preopen_analysis_buffer(self):
        deploy.require_maintenance_window(datetime(2026, 12, 11, 8, 14))
        with self.assertRaises(RuntimeError):
            deploy.require_maintenance_window(datetime(2026, 12, 11, 8, 15))
        deploy.require_maintenance_window(datetime(2026, 12, 11, 16, 10))

    def test_market_hours_override_requires_explicit_option(self):
        now = datetime(2026, 12, 11, 10, 15)
        with self.assertRaises(RuntimeError):
            deploy.require_maintenance_window(now)
        deploy.require_maintenance_window(now, allow_during_market=True)

    def test_retired_trading_desk_units_are_not_managed_as_active_services(self):
        self.assertNotIn('ai-invest-intraday.service', deploy.SERVICES)
        for name in ('ai-invest-analysis.timer', 'ai-invest-review.timer',
                     'ai-invest-review-backup.timer', 'ai-invest-intraday-replan.timer'):
            self.assertIn(name, deploy.RETIRED_UNITS)
            self.assertNotIn(name, deploy.TIMERS)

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
