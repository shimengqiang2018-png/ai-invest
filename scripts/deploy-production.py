#!/usr/bin/env python3
"""Pull a reviewed commit on the server and atomically deploy it.

Run as root on the production server. Preserve environment files, runtime data
and strategy documents. Install the read-only audit alongside an enabled DBP close timer.
No signal job is invoked.
"""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
import sys
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

APP = Path('/opt/ai-invest-intraday')
REPO = Path('/opt/ai-invest-repository')
RUNTIME = Path('/var/lib/ai-invest-intraday')
REMOTE = 'https://github.com/shimengqiang2018-png/ai-invest.git'
UNITS_ROOT = Path('/etc/systemd/system')
NGINX_SITE = Path('/etc/nginx/conf.d/ai-invest-web.conf')
GUARD_SCRIPT = Path('/opt/ai-invest-ops/current/production_log_guard.py')
WEB = 'ai-invest-web.service'
GUARD = 'ai-invest-production-guard.service'
SERVICES = (WEB, 'ai-invest-dbp-web.service', 'ai-invest-dbp-alerts.service')
TLS_TIMER = 'ai-invest-web-tls.timer'
AUDIT_TIMER = 'ai-invest-dbp-audit.timer'
TIMERS = (TLS_TIMER, AUDIT_TIMER, 'ai-invest-production-guard.timer', 'ai-invest-dbp-plan.timer',
          'ai-invest-dbp-open.timer', 'ai-invest-dbp-followup.timer',
          'ai-invest-dbp-close.timer', 'ai-invest-dbp-prefetch.timer',
          'ai-invest-dbp-shadow.timer')
# The DBP station is the only remaining application. Retire the former trading
# desk, shared workspace, overnight and stock-data units before switching.
RETIRED_UNITS = (
    'ai-invest-intraday.service', 'ai-invest-analysis.service',
    'ai-invest-analysis.timer', 'ai-invest-review.service',
    'ai-invest-review.timer', 'ai-invest-review-backup.service',
    'ai-invest-review-backup.timer', 'ai-invest-intraday-replan.service',
    'ai-invest-intraday-replan.timer',
    'ai-invest-live-quotes.service', 'ai-invest-overnight-five.service',
    'ai-invest-overnight-five.timer', 'ai-invest-overnight-update.service',
    'ai-invest-overnight-update.timer', 'ai-invest-recent-one.service',
    'ai-invest-recent-one.timer', 'ai-invest-market-history.service',
    'ai-invest-market-history.timer', 'ai-invest-market-history-backfill.service',
    *(f'ai-invest-live-tail-{stage}.{kind}'
      for stage in ('prepare', 'snapshot', 'signal', 'result') for kind in ('timer', 'service')),
)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def unit_state(unit):
    return run('systemctl', 'show', '--property=ActiveState', '--value', unit, capture_output=True).stdout.strip()


def active(unit):
    return unit_state(unit) == 'active'


def is_enabled(unit):
    result = subprocess.run(['systemctl', 'is-enabled', unit], capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == 'enabled'


def require_idle_jobs():
    for name in ('production-guard', 'web-tls', 'dbp-plan', 'dbp-open', 'dbp-followup',
                 'dbp-close', 'dbp-prefetch', 'dbp-audit', 'dbp-shadow'):
        unit = 'ai-invest-' + name + '.service'
        state = unit_state(unit)
        # The one-minute health scan may have started just before timer stop.
        # Let that read finish, without stopping it or relaxing the idle check.
        if name == 'production-guard':
            for _ in range(10):
                if state != 'activating':
                    break
                time.sleep(0.5)
                state = unit_state(unit)
        if state not in ('inactive', 'failed'):
            raise RuntimeError('A scheduled business job is not idle: ' + unit + ' (' + state + ')')


DBP_RUNTIME = Path('/var/lib/ai-invest-dbp')


def dbp_command(release, action, *args):
    """Use the candidate's loader against an explicit runtime, without alert credentials."""
    result = run('runuser', '-u', 'ai-invest-monitor', '--', 'env', '-i',
                 'PATH=/usr/bin:/bin', 'ETF_DBP_LIVE_DISABLED=1', sys.executable, '-B',
                 '-m', 'modules.etf_workspace.dbp.backup', action,
                 '--runtime', str(DBP_RUNTIME), *args, cwd=release, capture_output=True)
    return json.loads(result.stdout)


def backup_dbp(log_dir, stamp, release):
    if not (DBP_RUNTIME / 'dbp.sqlite3').is_file():
        raise RuntimeError('Missing DBP production ledger')
    info = dbp_command(release, 'archive', '--stamp', stamp)
    (Path(log_dir) / 'dbp-backup.json').write_text(json.dumps(info, indent=2))
    return info


def check_dbp_ledger(release, info):
    if dbp_command(release, 'snapshot') != info['ledger']:
        raise RuntimeError('DBP business records changed during deployment')


def health(release, dbp_active):
    checks = {'http://127.0.0.1:8766/healthz': {'service': 'workspace'}}
    if dbp_active:
        reference = release / 'modules/etf_workspace/dbp/config/reference_v1.json'
        version = json.loads(reference.read_text())['strategy_version']
        if not version.startswith('dbp-paper-'):
            raise RuntimeError('Expected a DBP paper release')
        checks['http://127.0.0.1:8767/healthz'] = {
            'service': 'etf-dbp', 'mode': 'paper', 'version': version,
        }
    for url, expected in checks.items():
        for attempt in range(15):
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=3) as response:
                    body = json.load(response)
                if (not isinstance(body, dict) or body.get('ok') is not True
                        or any(body.get(k) != v for k, v in expected.items())):
                    raise ValueError('Unexpected service identity or health at ' + url)
                break
            except (OSError, ValueError):
                if attempt == 14:
                    raise
                time.sleep(1)


DBP_TIMING = re.compile(r'(?m)^[ \t]*(?:OnCalendar|AccuracySec|Persistent)[ \t]*=.*$')
DBP_EXTRA_TIMING = re.compile(
    r'(?m)^[ \t]*(?:On(?:ActiveSec|BootSec|StartupSec|UnitActiveSec|UnitInactiveSec|ClockChange|TimezoneChange)'
    r'|Randomized\w+)[ \t]*=')


def dbp_unit_text(unit, original, template):
    """Migrate only DBP code paths and timer settings, preserving local hardening."""
    if unit.is_symlink() or unit.parent.is_symlink():
        raise RuntimeError('Refusing to edit a linked DBP unit: ' + str(unit))
    if template.suffix == '.service':
        updated = original.replace('/opt/ai-invest-dbp/current', '/opt/ai-invest-intraday/current').replace(
            'modules.etf_dbp.', 'modules.etf_workspace.dbp.')
        if (unit.name == 'ai-invest-dbp-close.service'
                and 'Environment=ETF_DBP_DAILY_BACKUP=1' not in updated.splitlines()):
            updated = updated.replace('[Service]\n', '[Service]\nEnvironment=ETF_DBP_DAILY_BACKUP=1\n', 1)
        timeout = re.search(r'(?m)^TimeoutStartSec=.*$', template.read_text())
        if timeout:
            if re.search(r'(?m)^TimeoutStartSec=.*$', updated):
                updated = re.sub(r'(?m)^TimeoutStartSec=.*$', timeout.group(0), updated)
            else:
                updated = updated.replace('[Service]\n', '[Service]\n' + timeout.group(0) + '\n', 1)
        return updated
    schedule = DBP_TIMING.findall(template.read_text())
    if 'Persistent=false' not in schedule or not any(s.startswith('OnCalendar=') for s in schedule):
        raise RuntimeError('Invalid DBP timer in release: ' + template.name)
    current = DBP_TIMING.findall(original)
    # Refuse to silently remove locally added times or rewrite unrelated sections.
    if any(s.strip().startswith('OnCalendar') and s.strip() not in schedule for s in current):
        raise RuntimeError('Custom DBP calendar needs review: ' + str(unit))
    if original.splitlines().count('[Timer]') != 1:
        raise RuntimeError('Invalid DBP timer section: ' + str(unit))
    if current == schedule:
        return original
    cleaned = re.sub(DBP_TIMING.pattern + r'\n?', '', original)
    return re.sub(r'(?m)^\[Timer\]$', '[Timer]\n' + '\n'.join(schedule), cleaned)


def web_unit_text(original, *, fragment=True):
    """Upgrade installed command lines without replacing local limits or environment."""
    def dependency(match):
        current = match[2].split()
        kept = [unit for unit in current if unit not in RETIRED_UNITS]
        if kept == current:
            return match[0]
        return match[1] + ' '.join(kept) if kept else ''

    def command(match):
        line = re.sub(r"""\s+--config(?:=|\s+)(?:"[^"]*"|'[^']*'|\S+)""", '', match[0])
        if 'intraday_web' in line and not re.search(r'\s--runtime(?:=|\s)', line):
            line += ' --runtime ' + str(RUNTIME)
            if str(RUNTIME) not in writable:
                line += '\nReadWritePaths=' + str(RUNTIME)
        return line

    writable = {path for paths in re.findall(r'(?m)^ReadWritePaths=(.*)$', original)
                for path in paths.split()}
    # systemd allows commands and dependency lists to continue onto the next line.
    original = re.sub(r'\\\n[ \t]*', ' ', original)
    original = re.sub(r'(?m)^([ \t]*(?:After|Before|Requires|Wants|BindsTo|PartOf|Requisite)'
                      r'[ \t]*=[ \t]*)(.*)$', dependency, original)
    updated = re.sub(r'(?m)^[ \t]*ExecStart[ \t]*=.*$', command, original)
    if fragment and '[Install]' not in updated.splitlines():
        updated = updated.rstrip() + '\n\n[Install]\nWantedBy=multi-user.target\n'
    return updated


def shared_env_text(name, original):
    """Keep the existing Feishu source and support a separate notifications file."""
    def write_paths(match):
        paths = match[1].split()
        if '/var/lib/ai-invest-intraday' not in paths:
            return match[0]
        kept = [path for path in paths if path != '/var/lib/ai-invest-intraday']
        return 'ReadWritePaths=' + ' '.join(kept) if kept else ''

    if name == GUARD:
        original = re.sub(r'(?m)^Environment=TRADING_DB_REQUIRE_EXISTING=1\n?', '', original)
        original = re.sub(r'(?m)^ReadWritePaths=(.*)$', write_paths, original)
        original = re.sub(r'(?m)^ExecStart=.*$', lambda m: re.sub(
            r'(--runtime(?:=|\s+))/var/lib/ai-invest-intraday(?=\s|$)',
            r'\1/var/lib/ai-invest-ops', m[0]), original)
    elif name != WEB and not (name.startswith('ai-invest-dbp-') and name.endswith('.service')):
        return original
    legacy = 'EnvironmentFile=-/etc/ai-invest-intraday.env'
    dedicated = 'EnvironmentFile=-/etc/ai-invest-notifications.env'
    original = re.sub(r'(?m)^[ \t]*EnvironmentFile[ \t]*=[ \t]*-?/etc/ai-invest-intraday\.env[ \t]*$',
                      legacy, original)
    if name not in (WEB, 'ai-invest-dbp-web.service') and dedicated not in original.splitlines():
        original = re.sub(r'(?m)^' + re.escape(legacy) + '$', legacy + '\n' + dedicated, original, count=1)
    return original


def systemctl_units(action, units):
    if units:
        run('systemctl', action, *units)


def check_routes(release, dbp_active):
    """Run exactly the same unauthenticated checks as the minute guard."""
    for attempt in range(3):
        try:
            run('runuser', '-u', 'ai-invest-monitor', '--', sys.executable, '-B',
                str(release / 'tools/production_log_guard.py'), '--check-routes',
                'dbp' if dbp_active else 'workspace')
            return
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            time.sleep(1)


def drop_momentum_env(original):
    """Remove retired ETF momentum cache settings from an installed unit."""
    return "\n".join(line for line in original.splitlines()
                     if not line.startswith('Environment=AI_INVEST_MOMENTUM_')) + (
        "\n" if original.endswith("\n") else "")


def dbp_templates_for(release, units_root, enabled_before):
    source = release / 'config/systemd'
    known = {n for n in (*TIMERS, *SERVICES) if n.startswith('ai-invest-dbp-')}
    known |= {n.replace('.timer', '.service') for n in known}
    installed = {n for n in known if (units_root / n).is_file() or enabled_before.get(n)}
    # A timer's oneshot is normally inactive and must still follow this release.
    targets = {n.removesuffix('.timer') + '.service' for n in installed if n.endswith('.timer')}
    templates = {name: source / name for name in sorted(installed | targets)}
    for path in templates.values():
        if not path.is_file():
            raise RuntimeError('Missing DBP unit in release: ' + path.name)
    return templates


def check_dbp_units(templates):
    """Check installed fragments including systemd drop-ins before starting jobs."""
    for name, template in templates.items():
        merged = run('systemctl', 'cat', name, capture_output=True).stdout
        if template.suffix == '.timer':
            if (DBP_TIMING.findall(merged) != DBP_TIMING.findall(template.read_text())
                    or DBP_EXTRA_TIMING.search(merged)
                    or re.findall(r'(?m)^[ \t]*Unit[ \t]*=[ \t]*(.*)$', merged) != [template.stem + '.service']):
                raise RuntimeError('Conflicting DBP timer settings: ' + name)
        else:
            dirs = re.findall(r'(?m)^[ \t]*WorkingDirectory[ \t]*=[ \t]*(.*)$', merged)
            starts = re.findall(r'(?m)^[ \t]*ExecStart[ \t]*=[ \t]*(.*)$', merged)
            entry = re.search(r' -m (\S+(?: --job \S+)?)', template.read_text())
            if (not dirs or dirs[-1] != '/opt/ai-invest-intraday/current'
                    or re.search(r'(?m)^[ \t]*(?:ExecStart|Environment)\s*=.*?/opt/ai-invest-dbp/', merged)
                    or not starts or not entry or entry.group() + ' ' not in starts[-1] + ' '):
                raise RuntimeError('Unexpected DBP working directory or entry point: ' + name)


def _release_in_use(path):
    target = str(path.resolve()) + os.sep
    try:
        entries = list(Path('/proc').iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        for link in ('cwd', 'exe'):
            try:
                if str((entry / link).resolve()).startswith(target):
                    return True
            except OSError:
                continue
    return False


def prune_releases(current, previous):
    """Keep current and previous releases; remove older release copies safely."""
    releases = APP / 'releases'
    if not releases.is_dir():
        return {'deleted': [], 'skipped_in_use': [], 'kept': []}
    releases = releases.resolve()
    keep = {Path(current).resolve(), Path(previous).resolve()}
    deleted, skipped = [], []
    for entry in sorted(releases.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        resolved = entry.resolve()
        if resolved.parent != releases or resolved in keep:
            continue
        if _release_in_use(resolved):
            skipped.append(str(entry))
            continue
        shutil.rmtree(entry)
        deleted.append(str(entry))
    return {'deleted': deleted, 'skipped_in_use': skipped,
            'kept': sorted(str(path) for path in keep)}


def write_checksums(release):
    """Write a SHA256SUMS manifest for every file in the extracted release."""
    release = Path(release)
    entries = []
    for path in sorted(p for p in release.rglob('*') if p.is_file()):
        relative = path.relative_to(release).as_posix()
        if relative == 'SHA256SUMS':
            continue
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        entries.append(f'{digest.hexdigest()}  {relative}\n')
    manifest = release / 'SHA256SUMS'
    manifest.write_text(''.join(entries))
    os.chmod(manifest, 0o644)


def link_release(target):
    next_link = APP / 'current.module-next'
    if next_link.is_symlink():
        next_link.unlink()
    next_link.symlink_to(target)
    os.replace(next_link, APP / 'current')


def require_maintenance_window(now=None, allow_during_market=False):
    now = now or datetime.now(ZoneInfo('Asia/Shanghai'))
    if not allow_during_market and now.weekday() < 5 and '08:15' <= now.strftime('%H:%M') < '16:10':
        raise RuntimeError('Deploy before 08:15 or after 16:10; scheduled jobs must also be idle')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--allow-during-market', action='store_true',
                        help='use only for an explicitly authorized brief market-hours interruption')
    args = parser.parse_args()
    if os.geteuid() != 0 or not re.fullmatch(r'[0-9a-f]{40}', args.commit):
        parser.error('root and a full 40-character commit hash are required')
    os.umask(0o077)
    lock = open('/run/ai-invest-deploy.lock', 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    now = datetime.now(ZoneInfo('Asia/Shanghai'))
    require_maintenance_window(now, allow_during_market=args.allow_during_market)
    if not (APP / 'current').is_symlink():
        raise RuntimeError('Expected an existing production release')
    if not REPO.exists():
        run('git', 'clone', '--depth=1', '--no-checkout', REMOTE, str(REPO))
    if run('git', '-C', str(REPO), 'remote', 'get-url', 'origin', capture_output=True).stdout.strip() != REMOTE:
        raise RuntimeError('Unexpected production Git remote')
    run('git', '-C', str(REPO), 'fetch', 'origin', 'main')
    run('git', '-C', str(REPO), 'merge-base', '--is-ancestor', args.commit, 'origin/main')
    release = APP / 'releases' / ('modules-' + args.commit[:12] + '-' + now.strftime('%H%M%S'))
    if release.exists():
        raise RuntimeError('Release already exists; inspect it before retrying')
    release.mkdir(parents=True)
    with tempfile.TemporaryFile() as archive:
        subprocess.run(['git', '-C', str(REPO), 'archive', args.commit], stdout=archive, check=True)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as tar:
            # Git archive contains only reviewed repository paths.
            tar.extractall(release, filter='data')
    run('chown', '-R', 'root:ai-invest-monitor', str(release))
    run('chmod', '-R', 'g+rX,o-rwx', str(release))
    write_checksums(release)
    # Tests are run before touching the current link or stopping any service.
    log_dir = Path('/var/backups/ai-invest') / release.name
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(log_dir, 0o700)
    with (log_dir / 'tests.log').open('w') as output:
        # A separate systemd mount namespace prevents tests from opening runtime
        # databases, market archives, or credentials even as the service user.
        subprocess.run(['systemd-run', '--quiet', '--wait', '--pipe',
                        '--unit=ai-invest-release-tests-' + args.commit[:12],
                        '--property=User=ai-invest-monitor',
                        '--property=WorkingDirectory=' + str(release),
                        '--property=PrivateTmp=yes', '--property=ProtectSystem=strict',
                        '--property=InaccessiblePaths=-/var/lib/ai-invest-intraday -/var/lib/ai-invest-market-history '
                        '-/var/lib/ai-invest-dbp -/var/lib/ai-invest-dbp-audit -/etc/ai-invest-dbp.env -/etc/ai-invest-web.env '
                        '-/etc/ai-invest-analysis.env -/etc/ai-invest-intraday.env -/etc/ai-invest-notifications.env',
                        '--setenv=AI_INVEST_RUN_MYSQL_TESTS=0',
                        '--setenv=HOME=/tmp/ai-invest-test-home',
                        '--setenv=AI_INVEST_NOTIFICATION_ENV=/tmp/ai-invest-test-notifications.env',
                        '--setenv=AI_INVEST_LOG_ROOT=/tmp/ai-invest-test-logs',
                        '--setenv=PYTHONPATH=' + str(release),
                        '/usr/bin/python3.11', '-m', 'unittest', 'discover', '-s', 'tests'],
                       stdout=output, stderr=subprocess.STDOUT, check=True)
    switch_release(release, log_dir, now, args)


def switch_release(release, log_dir, now, args):
    require_idle_jobs()
    previous = (APP / 'current').resolve(strict=True)
    units_root = UNITS_ROOT
    retired_units = [name for name in RETIRED_UNITS if (units_root / name).is_file()]
    managed = (*TIMERS, *SERVICES, *retired_units)
    web_unit = units_root / WEB
    if web_unit.is_symlink():
        raise RuntimeError('Refusing to replace a linked login unit')
    missing_web = not web_unit.exists()
    active_before = {u: False if u == WEB and missing_web else active(u) for u in managed}
    enabled_before = {u: False if u == WEB and missing_web else is_enabled(u) for u in managed}
    desired = {u: u == WEB or active_before[u] or enabled_before[u] for u in (*TIMERS, *SERVICES)}
    # The certificate job also installs and reloads the site. Pause its timer
    # during the switch, but never activate a deliberately stopped timer.
    desired[TLS_TIMER] = active_before[TLS_TIMER]
    install_audit = desired['ai-invest-dbp-close.timer'] and not (units_root / AUDIT_TIMER).exists()
    if install_audit:
        desired[AUDIT_TIMER] = True
    services = [u for u in SERVICES if desired[u]]
    timers = [u for u in TIMERS if desired[u]]
    replacements = json.loads((release / 'modules/path-migrations.json').read_text())
    unit_changes = {}
    if missing_web:
        unit_changes[web_unit] = (None, (release / 'config/systemd' / WEB).read_bytes())
    dbp_templates = dbp_templates_for(release, units_root, desired)
    if install_audit:
        for name in (AUDIT_TIMER, AUDIT_TIMER.replace('.timer', '.service')):
            path = units_root / name
            if not path.exists():
                unit_changes[path] = (None, dbp_templates[name].read_bytes())
    unit_paths = set(units_root.glob('ai-invest-*.service'))
    unit_paths.update(units_root.glob('ai-invest-*.timer'))
    unit_paths.update(units_root.glob('ai-invest-*.service.d/*.conf'))
    for unit in sorted(unit_paths):
        name = unit.parent.name.removesuffix('.d') if unit.suffix == '.conf' else unit.name
        if name in RETIRED_UNITS:
            continue
        original_bytes = unit.read_bytes()
        original = original_bytes.decode()
        template = dbp_templates.get(name)
        updated = dbp_unit_text(unit, original, template) if template else original
        if name == WEB:
            updated = web_unit_text(updated, fragment=unit == web_unit)
        updated = shared_env_text(name, updated)
        for old, new in sorted(replacements.items(), key=lambda item: -len(item[0])):
            updated = updated.replace('/current/' + old, '/current/' + new)
        for old, new in replacements.items():
            if old.startswith('tools/'):
                old_module = re.escape(old.removesuffix('.py').replace('/', '.'))
                new_module = new.removesuffix('.py').replace('/', '.')
                updated = re.sub(r'(-m\s+)' + old_module + r'\b', r'\1' + new_module, updated)
                if name == WEB:
                    updated = re.sub(r'(?<![\w./])' + re.escape(old) + r'\b', new, updated)
        updated = drop_momentum_env(updated)
        for relative in re.findall(r'/opt/ai-invest-intraday/current/([^\s\"\']+)', updated):
            if not (release / relative).exists():
                raise RuntimeError('Installed unit references missing release path: ' + relative)
        if updated != original:
            if unit.is_symlink() or unit.parent.is_symlink():
                raise RuntimeError('Refusing to edit a linked unit: ' + str(unit))
            unit_changes[unit] = (original_bytes, updated.encode())
            (log_dir / (unit.parent.name + '-' + unit.name)).write_text(original)
    (log_dir / 'previous-release.txt').write_text(str(previous) + '\n')
    (log_dir / 'active-units.json').write_text(json.dumps(active_before, indent=2))
    (log_dir / 'enabled-units.json').write_text(json.dumps(enabled_before, indent=2))
    file_changes = {}
    for destination, source_path in (
            (GUARD_SCRIPT, release / 'tools/production_log_guard.py'),
            (NGINX_SITE, release / 'config/intraday_web_nginx.conf')):
        if destination.is_symlink():
            raise RuntimeError("Refusing to overwrite a symlinked entry point: " + str(destination))
        if destination == GUARD_SCRIPT and not destination.exists():
            if desired['ai-invest-production-guard.timer']:
                raise RuntimeError('Missing installed guard script')
            continue
        before = destination.read_bytes() if destination.exists() else None
        after = source_path.read_bytes()
        if before != after:
            file_changes[destination] = (before, after)
            if before is not None:
                (log_dir / ('previous-' + destination.name)).write_bytes(before)
    # Keep the existing auth/revoked store. Create only a missing default runtime,
    # without changing ownership or permissions of an existing directory.
    if not RUNTIME.exists():
        run('install', '-d', '-o', 'ai-invest-monitor', '-g', 'ai-invest-monitor',
            '-m', '0750', str(RUNTIME))
    require_maintenance_window(allow_during_market=args.allow_during_market)
    written = []
    enabling_web = reloading_nginx = False
    starting_services = starting_timers = False
    try:
        systemctl_units('stop', [u for u in timers if not (install_audit and u == AUDIT_TIMER)])
        systemctl_units('stop', [u for u in retired_units if u.endswith('.timer')])
        systemctl_units('stop', [u for u in retired_units if u.endswith('.service')])
        systemctl_units('disable', [u for u in retired_units if enabled_before[u]])
        require_idle_jobs()
        systemctl_units('stop', [u for u in services if not (u == WEB and missing_web)])
        dbp_backup = None
        if dbp_templates or DBP_RUNTIME.exists():
            dbp_backup = backup_dbp(log_dir, now.strftime('%Y%m%dT%H%M%S'), release)
            migration = dbp_command(release, 'migrate')
            if (migration['before'] != dbp_backup['ledger']
                    or migration['ledger'] != dbp_backup['restore_drill']['ledger']):
                raise RuntimeError('DBP migration failed to preserve business records')
            check_dbp_ledger(release, migration)
            (log_dir / 'dbp-migration.json').write_text(json.dumps(migration, indent=2))
        for path, (before, content) in (unit_changes | file_changes).items():
            if path.is_symlink() or (path.read_bytes() if path.exists() else None) != before:
                raise RuntimeError('Configuration changed during deployment: ' + str(path))
            written.append((path, before))
            path.write_bytes(content)
            if before is None:
                path.chmod(0o644)
        run('nginx', '-t')
        run('systemctl', 'daemon-reload')
        check_dbp_units(dbp_templates)
        require_maintenance_window(allow_during_market=args.allow_during_market)
        require_idle_jobs()
        link_release(release)
        if not enabled_before[WEB]:
            enabling_web = True
            run('systemctl', 'enable', WEB)
            if not is_enabled(WEB):
                raise RuntimeError('Login service could not be enabled')
        starting_services = True
        systemctl_units('start', services)
        dbp_active = desired['ai-invest-dbp-web.service']
        health(release, dbp_active=dbp_active)
        if NGINX_SITE in file_changes:
            reloading_nginx = True
            run('systemctl', 'reload', 'nginx')
        check_routes(release, dbp_active)
        for unit in services:
            if not active(unit):
                raise RuntimeError('Service did not start: ' + unit)
        if dbp_backup:
            check_dbp_ledger(release, migration)
        if install_audit:
            run('systemctl', 'enable', AUDIT_TIMER)
            if not is_enabled(AUDIT_TIMER):
                raise RuntimeError('DBP audit timer could not be enabled')
        starting_timers = True
        systemctl_units('start', timers)
        result = {'commit': args.commit, 'release': str(release), 'previous': str(previous),
                  'unit_paths_updated': [str(path) for path in unit_changes],
                  'retired_units': retired_units, 'nginx_updated': NGINX_SITE in file_changes,
                  'health': 'ok', 'services': {u: active(u) for u in SERVICES},
                  'dbp_backup': dbp_backup}
        result['allow_during_market'] = args.allow_during_market
        try:
            result['releases_retention'] = prune_releases(release, previous)
        except OSError as error:
            # Housekeeping cannot invalidate a healthy code deployment.
            result['releases_retention'] = {'status': 'failed', 'error': str(error)}
        (log_dir / 'deployment.json').write_text(json.dumps(result, indent=2))
        print(json.dumps(result))
    except BaseException as failure:
        try:
            (log_dir / 'failure.json').write_text(json.dumps({'error': str(failure), 'previous': str(previous), 'release': str(release)}, indent=2))
        except OSError:
            pass
        recovery_errors = []

        def recover(fn, *params, **kwargs):
            try:
                fn(*params, **kwargs)
            except Exception as error:
                recovery_errors.append(str(error))

        if starting_timers:
            recover(systemctl_units, 'stop', timers)
        if install_audit and is_enabled(AUDIT_TIMER):
            recover(run, 'systemctl', 'disable', AUDIT_TIMER)
        if starting_services:
            recover(systemctl_units, 'stop', services)
        if enabling_web:
            recover(run, 'systemctl', 'disable', WEB)
        recover(link_release, previous)
        for path, before in reversed(written):
            if before is None:
                recover(path.unlink, missing_ok=True)
            else:
                recover(path.write_bytes, before)
        recover(run, 'systemctl', 'daemon-reload')
        if reloading_nginx:
            recover(run, 'nginx', '-t')
            recover(run, 'systemctl', 'reload', 'nginx')
        for unit in retired_units:
            if enabled_before[unit]:
                recover(run, 'systemctl', 'enable', unit)
        for unit in (*SERVICES, *retired_units, *TIMERS):
            if active_before[unit]:
                recover(run, 'systemctl', 'start', unit)
        try:
            (log_dir / 'recovery.json').write_text(json.dumps({'errors': recovery_errors}, indent=2))
        except OSError:
            pass
        raise


if __name__ == '__main__':
    main()
