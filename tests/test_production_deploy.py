"""Validate deployment guards without touching services or production data."""
from datetime import datetime
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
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

    def test_shadow_units_follow_release_only_when_installed(self):
        timer = self.templates / 'ai-invest-dbp-shadow.timer'
        service = self.templates / 'ai-invest-dbp-shadow.service'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(deploy.dbp_templates_for(self.release, root, {}), {})
            (root / timer.name).write_text(timer.read_text())
            templates = deploy.dbp_templates_for(self.release, root, {})
            self.assertEqual(set(templates), {timer.name, service.name})
            with patch.object(deploy, 'run') as run:
                run.side_effect = lambda *args, **kw: subprocess.CompletedProcess(
                    args, 0, stdout=templates[args[-1]].read_text())
                deploy.check_dbp_units(templates)
            self.assertEqual(deploy.dbp_unit_text(root / timer.name, timer.read_text(), templates[timer.name]),
                             timer.read_text())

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
            web = {'ok': True, 'service': 'workspace'}
            request.side_effect = lambda url, timeout: io.StringIO(
                json.dumps(dbp if ':8767' in url else web))
            deploy.health(self.release, dbp_active=False)
            request.assert_called_once_with('http://127.0.0.1:8766/healthz', timeout=3)
            with patch.dict(web, dbp):
                with self.assertRaisesRegex(ValueError, '8766'):
                    deploy.health(self.release, dbp_active=False)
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

    def test_guard_can_finish_but_cannot_block_indefinitely(self):
        guard = 'ai-invest-production-guard.service'
        def state(unit):
            return next(states, 'activating') if unit == guard else 'inactive'
        with patch.object(deploy, 'unit_state', side_effect=state), patch.object(deploy.time, 'sleep'):
            states = iter(['activating', 'inactive'])
            deploy.require_idle_jobs()
            with self.assertRaisesRegex(RuntimeError, 'production-guard'):
                deploy.require_idle_jobs()

    def test_each_running_dbp_job_blocks_switch(self):
        for job in ('plan', 'open', 'followup', 'close', 'prefetch', 'shadow'):
            unit = f'ai-invest-dbp-{job}.service'
            def state(name):
                return 'activating' if name == unit else 'inactive'

            with self.subTest(job=job), patch.object(deploy, 'unit_state', state):
                with self.assertRaisesRegex(RuntimeError, unit):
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

    def test_only_dbp_services_remain_and_former_units_are_retired(self):
        self.assertEqual(set(deploy.SERVICES), {'ai-invest-web.service', 'ai-invest-dbp-web.service', 'ai-invest-dbp-alerts.service'})
        self.assertEqual(set(deploy.TIMERS), {
            'ai-invest-web-tls.timer', 'ai-invest-production-guard.timer', 'ai-invest-dbp-plan.timer', 'ai-invest-dbp-open.timer',
            'ai-invest-dbp-followup.timer', 'ai-invest-dbp-close.timer', 'ai-invest-dbp-prefetch.timer',
            'ai-invest-dbp-audit.timer', 'ai-invest-dbp-shadow.timer',
        })
        self.assertNotIn('ai-invest-web.service', deploy.RETIRED_UNITS)
        for name in ('ai-invest-intraday.service', 'ai-invest-analysis.timer', 'ai-invest-review.timer',
                     'ai-invest-review-backup.timer', 'ai-invest-intraday-replan.timer',
                     'ai-invest-live-quotes.service',
                     'ai-invest-overnight-five.timer', 'ai-invest-overnight-update.timer',
                     'ai-invest-recent-one.timer', 'ai-invest-market-history.timer',
                     'ai-invest-market-history-backfill.service'):
            self.assertIn(name, deploy.RETIRED_UNITS)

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


class ReleaseSwitchTests(unittest.TestCase):
    """Exercise the switch with real files and links, simulating only host services."""
    release = Path(__file__).resolve().parents[1]
    templates = release / 'config/systemd'

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.units = root / 'units'
        self.previous = root / 'previous'
        self.logs = root / 'log'
        for folder in (self.units, self.previous, self.logs):
            folder.mkdir()
        (root / 'current').symlink_to(self.previous)
        self.site = root / 'site.conf'
        self.site.write_text('old DBP-only site')
        self.guard = root / 'guard.py'
        self.guard.write_text('old guard')
        self.web = self.units / deploy.WEB
        self.tail = {f'ai-invest-live-tail-{stage}.{suffix}' for suffix in ('timer', 'service')
                     for stage in ('prepare', 'snapshot', 'signal', 'result')}
        for unit in self.tail:
            (self.units / unit).write_text('ExecStart=/opt/ai-invest-intraday/current/deleted.py')
        self.active = {deploy.TLS_TIMER, 'ai-invest-live-tail-prepare.timer', 'ai-invest-live-tail-signal.service'}
        self.enabled = {u for u in self.tail if u.endswith('.timer')} | {'ai-invest-production-guard.timer'}
        self.calls = []
        self.enterContext(patch.multiple(
            deploy, APP=root, UNITS_ROOT=self.units, RUNTIME=root, DBP_RUNTIME=root/'dbp',
            GUARD_SCRIPT=self.guard, NGINX_SITE=self.site, run=self.command,
            is_enabled=self.enabled.__contains__, unit_state=lambda u: 'active' if u in self.active else 'inactive',
        ))
        self.enterContext(patch.object(deploy, 'require_maintenance_window'))
        self.enterContext(patch.object(deploy, 'health'))
        self.routes = self.enterContext(patch.object(deploy, 'check_routes'))
        self.enterContext(patch('builtins.print'))

    def command(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'nginx':
            self.assertNotIn(deploy.TLS_TIMER, self.active)
            self.assertEqual(args, ('nginx', '-t'))
            return
        if args[0] == 'runuser':
            # Run the real backup/restore and migration CLI only against our temporary DB.
            self.assertIn(str(deploy.DBP_RUNTIME), args)
            return subprocess.run(args[args.index('-B')-1:], check=True, text=True, **kwargs)
        self.assertEqual(args[0], 'systemctl')
        action, *units = args[1:]
        if action == 'cat':
            return SimpleNamespace(stdout=(self.units / units[0]).read_text())
        if action in ('daemon-reload', 'reload'):
            return
        self.assertTrue(units)
        {'start': self.active.update, 'stop': self.active.difference_update,
         'enable': self.enabled.update, 'disable': self.enabled.difference_update}[action](units)

    def switch(self):
        deploy.switch_release(self.release, self.logs, datetime(2026, 12, 26, 14),
                              SimpleNamespace(allow_during_market=False, commit='a'*40))

    def test_missing_login_and_site_installed_once_and_complete_tail_retired(self):
        self.site.unlink()
        self.switch()
        self.assertTrue(deploy.WEB in self.active and deploy.WEB in self.enabled)
        self.assertFalse(self.tail & (self.active | self.enabled))
        self.assertEqual(self.web.read_text(), (self.templates / deploy.WEB).read_text())
        self.assertEqual(self.site.read_text(), (self.release / 'config/intraday_web_nginx.conf').read_text())
        self.assertLess(self.calls.index(('nginx', '-t')), self.calls.index(('systemctl', 'reload', 'nginx')))
        self.switch()
        self.assertEqual(self.calls.count(('systemctl', 'enable', deploy.WEB)), 1)
        self.assertEqual(self.calls.count(('systemctl', 'reload', 'nginx')), 1)
        self.assertEqual(self.routes.call_count, 2)
        self.assertEqual(json.loads((self.logs / 'deployment.json').read_text())['unit_paths_updated'], [])

    def test_tls_writer_blocks_switch_and_stopped_timer_stays_stopped(self):
        self.active.add('ai-invest-web-tls.service')
        with self.assertRaisesRegex(RuntimeError, 'web-tls'):
            self.switch()
        self.assertEqual(self.calls, [])
        self.active.remove('ai-invest-web-tls.service')
        self.active.remove(deploy.TLS_TIMER)
        self.enabled.add(deploy.TLS_TIMER)
        self.switch()
        self.assertNotIn(deploy.TLS_TIMER, self.active)

    def test_legacy_login_without_runtime_gets_durable_writable_revocation_path(self):
        self.web.write_text('[Service]\nProtectSystem=strict\n'
                            'ExecStart=/usr/bin/python3.11 tools/intraday_web.py --config=old\n')
        self.switch()
        migrated = self.web.read_text()
        self.assertIn('modules/etf_workspace/intraday_web.py --runtime ' + str(deploy.RUNTIME), migrated)
        self.assertIn('ReadWritePaths=' + str(deploy.RUNTIME), migrated)
        self.assertEqual(deploy.web_unit_text(migrated), migrated)

    def test_disabled_legacy_login_preserves_runtime_hardening_and_logging(self):
        self.web.write_text(
            '[Unit]\nAfter=network-online.target ai-invest-intraday.service\n'
            'Requires=ai-invest-live-quotes.service\n[Service]\n'
            'ExecStart=/usr/bin/python3.11 /opt/ai-invest-intraday/current/tools/intraday_web.py '
            '--config /opt/ai-invest-intraday/current/deleted.json --runtime /custom/runtime --port 8766\n'
            'MemoryMax=128M\nEnvironmentFile=/etc/ai-invest-web.env\n'
            'ReadWritePaths=/custom/runtime /data/log/ai-invest\n[Install]\nWantedBy=multi-user.target\n')
        dropin = self.units / (deploy.WEB + '.d') / '90-local.conf'
        dropin.parent.mkdir()
        dropin.write_text('[Service]\nExecStart=\nExecStart=/usr/bin/python3.11 -m tools.intraday_web '
                          '--config="old file" --runtime=/custom/runtime\nProtectHome=true\n')
        self.switch()
        self.assertIn(deploy.WEB, self.active & self.enabled)
        text = self.web.read_text() + dropin.read_text()
        for value in ('--config', 'ai-invest-intraday.service', 'ai-invest-live-quotes.service'):
            self.assertNotIn(value, text)
        for value in ('After=network-online.target', 'current/modules/etf_workspace/intraday_web.py',
                      '--runtime /custom/runtime --port 8766', 'MemoryMax=128M', 'ProtectHome=true',
                      'ReadWritePaths=/custom/runtime /data/log/ai-invest', 'EnvironmentFile=/etc/ai-invest-web.env',
                      'ExecStart=\nExecStart=/usr/bin/python3.11 -m modules.etf_workspace.intraday_web --runtime=/custom/runtime'):
            self.assertIn(value, text)

    def test_route_failure_restores_files_links_and_distinct_activity_and_enablement(self):
        before = self.active.copy(), self.enabled.copy()
        self.routes.side_effect = RuntimeError('bad /workspace')
        with self.assertRaisesRegex(RuntimeError, '/workspace'):
            self.switch()
        self.assertEqual((self.active, self.enabled), before)
        self.assertEqual((deploy.APP / 'current').resolve(), self.previous.resolve())
        self.assertFalse(self.web.exists())
        self.assertEqual(self.site.read_text(), 'old DBP-only site')
        self.assertEqual(self.guard.read_text(), 'old guard')
        self.assertEqual(self.calls.count(('systemctl', 'reload', 'nginx')), 2)
        self.assertEqual(json.loads((self.logs / 'recovery.json').read_text())['errors'], [])

    def test_health_failure_rolls_back_enabled_and_disabled_login_independently(self):
        legacy = (self.templates / deploy.WEB).read_text().replace('--port', '--config old.json --port')
        self.web.write_text(legacy)
        for active, enabled in ((True, False), (False, True), (False, False)):
            with self.subTest(active=active, enabled=enabled):
                (self.active.add if active else self.active.discard)(deploy.WEB)
                (self.enabled.add if enabled else self.enabled.discard)(deploy.WEB)
                before = self.active.copy(), self.enabled.copy()
                with patch.object(deploy, 'health', side_effect=ValueError('8766')), self.assertRaises(ValueError):
                    self.switch()
                self.assertEqual((self.active, self.enabled), before)
                self.assertEqual(self.web.read_text(), legacy)
                self.assertEqual(self.site.read_text(), 'old DBP-only site')

    def test_nginx_validation_failure_leaves_disabled_login_disabled_and_never_reloads(self):
        old = (self.templates / deploy.WEB).read_text().replace('--port', '--config old.json --port')
        self.web.write_text(old)
        def fail_validation(*args, **kwargs):
            if args[0] == 'nginx':
                raise subprocess.CalledProcessError(1, args)
            return self.command(*args, **kwargs)
        with patch.object(deploy, 'run', fail_validation), self.assertRaises(subprocess.CalledProcessError):
            self.switch()
        self.assertEqual(self.web.read_text(), old)
        self.assertNotIn(deploy.WEB, self.active | self.enabled)
        self.assertNotIn(('systemctl', 'reload', 'nginx'), self.calls)
        self.assertEqual(self.site.read_text(), 'old DBP-only site')

    def test_upgrade_preserves_dbp_ledger_and_daily_backup_job(self):
        from modules.etf_workspace.dbp import backup
        from modules.etf_workspace.dbp.store import Store
        store = Store(deploy.DBP_RUNTIME)
        store.initialize()
        store.update_risk(paused=1)
        before = backup.ledger(store.path)
        for name in ('ai-invest-dbp-web.service', 'ai-invest-dbp-close.timer', 'ai-invest-dbp-close.service',
                     'ai-invest-dbp-alerts.service', deploy.GUARD):
            settings = (self.templates / name).read_text().replace('Environment=ETF_DBP_DAILY_BACKUP=1\n', '')
            settings = settings.replace('EnvironmentFile=-/etc/ai-invest-notifications.env\n', '')
            if name in (deploy.GUARD, 'ai-invest-dbp-alerts.service'):
                settings = settings.replace('=-/etc/ai-invest-intraday.env', '=/etc/ai-invest-intraday.env')
            if name == deploy.GUARD:
                settings = settings.replace('ReadWritePaths=', 'ReadWritePaths=/var/lib/ai-invest-intraday ')
            (self.units / name).write_text(settings)
        self.enabled.update(('ai-invest-dbp-web.service', 'ai-invest-dbp-close.timer', 'ai-invest-dbp-alerts.service'))
        self.switch()
        self.assertEqual(before, backup.ledger(store.path))
        self.assertEqual(before, json.loads((self.logs/'dbp-backup.json').read_text())['restore_drill']['ledger'])
        for name in (deploy.GUARD, 'ai-invest-dbp-close.service', 'ai-invest-dbp-alerts.service'):
            self.assertCountEqual((self.units / name).read_text().splitlines(),
                                  (self.templates / name).read_text().splitlines())
        self.routes.assert_called_once_with(self.release, True)
        self.assertIn('ai-invest-dbp-close.timer', self.active)
        self.assertNotIn('ai-invest-dbp-close.service', self.active)
        self.assertIn(deploy.AUDIT_TIMER, self.enabled & self.active)
        self.assertNotIn('ai-invest-dbp-audit.service', self.active)
        self.assertIn('ReadOnlyPaths=/var/lib/ai-invest-dbp',
                      (self.units / 'ai-invest-dbp-audit.service').read_text())
