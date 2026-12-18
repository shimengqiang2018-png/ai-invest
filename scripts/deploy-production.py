#!/usr/bin/env python3
"""Pull a reviewed commit on the server and atomically deploy it.

Run as root on the production server. Preserve environment files, runtime data
and strategy documents. Only installed DBP timers follow release schedules.
No signal job is invoked.
"""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
import pwd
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
SERVICES = ('ai-invest-web.service', 'ai-invest-intraday.service', 'ai-invest-live-quotes.service',
            'ai-invest-dbp-web.service', 'ai-invest-dbp-alerts.service')
TIMERS = ('ai-invest-analysis.timer', 'ai-invest-review.timer', 'ai-invest-intraday-replan.timer',
          'ai-invest-live-tail-prepare.timer', 'ai-invest-live-tail-snapshot.timer',
          'ai-invest-live-tail-signal.timer', 'ai-invest-overnight-five.timer',
          'ai-invest-overnight-update.timer', 'ai-invest-recent-one.timer',
          'ai-invest-production-guard.timer', 'ai-invest-dbp-plan.timer',
          'ai-invest-dbp-open.timer', 'ai-invest-dbp-followup.timer',
          'ai-invest-dbp-close.timer', 'ai-invest-dbp-prefetch.timer')


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def unit_state(unit):
    return run('systemctl', 'show', '--property=ActiveState', '--value', unit, capture_output=True).stdout.strip()


def active(unit):
    return unit_state(unit) == 'active'


def require_idle_jobs():
    for name in ('analysis', 'review', 'intraday-replan', 'live-tail-prepare',
                 'live-tail-snapshot', 'live-tail-signal', 'overnight-five',
                 'overnight-update', 'recent-one', 'production-guard',
                 'dbp-plan', 'dbp-open', 'dbp-followup', 'dbp-close', 'dbp-prefetch'):
        unit = 'ai-invest-' + name + '.service'
        state = unit_state(unit)
        if state not in ('inactive', 'failed'):
            raise RuntimeError('A scheduled business job is not idle: ' + unit + ' (' + state + ')')


SNAPSHOT_CODE = """
import hashlib,json,sqlite3,sys
runtime=sys.argv[1]
def snapshot():
    db = sqlite3.connect(f'file:{runtime}/trading.sqlite3?mode=ro', uri=True)
    try:
        result = {}
        for table in ('account_snapshots', 'trade_fills', 'plans'):
            rows = db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
            result[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
        rows = db.execute("SELECT document_key,payload_json FROM documents WHERE document_key='strategy/active.json'").fetchall()
        result['active_strategy'] = hashlib.sha256(repr(rows).encode()).hexdigest()
        return result
    finally:
        db.close()

print(json.dumps(snapshot()))
"""

def business_snapshot():
    """Hash protected records without creating root-owned SQLite WAL files."""
    command = [sys.executable, "-c", SNAPSHOT_CODE, str(RUNTIME)]
    if os.geteuid() == 0:
        command = ["runuser", "-u", "ai-invest-monitor", "--", *command]
    return json.loads(run(*command, capture_output=True).stdout)


def backup_database(destination, code_root=None):
    """Back up the main database and referenced monthly archives as their owner."""
    code_root = Path(code_root or Path(__file__).resolve().parents[1])
    code = ('import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
            'from modules.etf_workspace.storage.backup import create_backup; '
            'create_backup(Path(sys.argv[2])/"trading.sqlite3",Path(sys.argv[3]))')
    run("runuser", "-u", "ai-invest-monitor", "--", sys.executable, "-c", code,
        str(code_root), str(RUNTIME), str(destination))


def rotate_database_backups(code_root):
    """Rotate recognized backups only after a successful deployment.

    Uses the default global retention policy (newest N across daily and release
    backups). No separate preview pass is needed: apply builds and validates its
    own plan inside the maintenance lock.
    """
    code = ('import json,sys; sys.path.insert(0,sys.argv[1]); '
            'from modules.etf_workspace.storage.backup import apply_rotation; '
            'print(json.dumps(apply_rotation(sys.argv[2])))')
    return json.loads(run('runuser', '-u', 'ai-invest-monitor', '--', sys.executable,
                          '-c', code, str(code_root), str(RUNTIME), capture_output=True).stdout)


def backup_dbp(log_dir, stamp):
    """Take and verify an independent SQLite-consistent backup of DBP."""
    database = Path('/var/lib/ai-invest-dbp/dbp.sqlite3')
    state = Path('/var/lib/ai-invest-dbp/signal_state_v2.gz')
    info = {'database': None, 'state': None, 'state_missing': not state.exists()}
    if database.exists():
        destination = RUNTIME / 'backups' / f'dbp-{stamp}.sqlite3'
        destination.parent.mkdir(parents=True, exist_ok=True)
        code = (
            'import sqlite3,sys; '
            'src=sqlite3.connect(f"file:{sys.argv[1]}?mode=ro",uri=True); '
            'dst=sqlite3.connect(sys.argv[2]); '
            'src.backup(dst); dst.close(); src.close()'
        )
        run('runuser', '-u', 'ai-invest-monitor', '--', sys.executable, '-c', code,
            str(database), str(destination))
        info['database'] = str(destination)
        info['database_sha256'] = hashlib.sha256(destination.read_bytes()).hexdigest()
    if state.exists():
        destination = RUNTIME / 'backups' / f'dbp-signal_state-{stamp}.gz'
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(state.read_bytes())
        os.chmod(destination, 0o640)
        try:
            os.chown(destination, -1, pwd.getpwnam('ai-invest-monitor').pw_gid)
        except (KeyError, OSError):
            pass
        info['state'] = str(destination)
        info['state_sha256'] = hashlib.sha256(destination.read_bytes()).hexdigest()
    if info.get('database') or info.get('state'):
        drill = (
            'import gzip,json,sqlite3,sys; '
            'db=sqlite3.connect(f"file:{sys.argv[1]}?mode=ro",uri=True); '
            'assert db.execute("PRAGMA quick_check").fetchone()[0]=="ok"; '
            'sessions=db.execute("SELECT COUNT(*) FROM paper_sessions").fetchone()[0]; '
            'fills=db.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0]; '
            'state=json.load(gzip.open(sys.argv[2],"rt")) if sys.argv[2] != "-" else {}; '
            'print(json.dumps({"sessions":sessions,"fills":fills,"state_day":state.get("state",{}).get("day")}))'
        )
        if info.get('database'):
            state_arg = info.get('state') or '-'
            verified = run(
                'runuser', '-u', 'ai-invest-monitor', '--', sys.executable, '-c', drill,
                str(info['database']), state_arg, capture_output=True,
            )
            info['restore_drill'] = json.loads(verified.stdout)
        else:
            info['restore_drill'] = {'state_only': True}
    manifest = Path(log_dir) / 'dbp-backup.json'
    manifest.write_text(json.dumps(info, indent=2))
    if info.get('database'):
        (Path(log_dir) / 'dbp-backup.sha256').write_text(
            f"{info['database_sha256']}  {Path(info['database']).name}\n"
            + (f"{info['state_sha256']}  {Path(info['state']).name}\n" if info.get('state') else '')
        )
    return info


def rotate_dbp_backups(keep=7):
    backup_dir = RUNTIME / 'backups'
    if not backup_dir.is_dir():
        return {'deleted': [], 'kept': []}
    groups = sorted(backup_dir.glob('dbp-*.sqlite3'), key=lambda p: p.stat().st_mtime, reverse=True)
    kept = groups[:keep]
    kept_names = {p.name for p in kept}
    deleted = []
    for sqlite_file in groups[keep:]:
        stamp = sqlite_file.stem.removeprefix('dbp-')
        state_file = backup_dir / f'dbp-signal_state-{stamp}.gz'
        for path in (sqlite_file, state_file):
            if path.exists():
                path.unlink()
                deleted.append(str(path))
    return {'deleted': deleted, 'kept': sorted(kept_names)}


def health(release, dbp_active):
    checks = {'http://127.0.0.1:8766/healthz': {}}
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
    if not allow_during_market and now.weekday() < 5 and '08:50' <= now.strftime('%H:%M') < '16:10':
        raise RuntimeError('Deploy before 08:50 or after 16:10; scheduled jobs must also be idle')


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
    pretest = business_snapshot()
    with (log_dir / 'tests.log').open('w') as output:
        # A separate systemd mount namespace prevents tests from opening runtime
        # databases, market archives, or credentials even as the service user.
        subprocess.run(['systemd-run', '--quiet', '--wait', '--pipe',
                        '--unit=ai-invest-release-tests-' + args.commit[:12],
                        '--property=User=ai-invest-monitor',
                        '--property=WorkingDirectory=' + str(release),
                        '--property=PrivateTmp=yes', '--property=ProtectSystem=strict',
                        '--property=InaccessiblePaths=-/var/lib/ai-invest-intraday -/var/lib/ai-invest-market-history '
                        '-/var/lib/ai-invest-dbp -/etc/ai-invest-dbp.env -/etc/ai-invest-web.env '
                        '-/etc/ai-invest-analysis.env -/etc/ai-invest-intraday.env',
                        '--setenv=AI_INVEST_RUN_MYSQL_TESTS=0',
                        '--setenv=HOME=/tmp/ai-invest-test-home',
                        '--setenv=AI_INVEST_NOTIFICATION_ENV=/tmp/ai-invest-test-notifications.env',
                        '--setenv=AI_INVEST_LOG_ROOT=/tmp/ai-invest-test-logs',
                        '--setenv=AI_INVEST_MOMENTUM_LOG_ROOT=/tmp/ai-invest-test-momentum-logs',
                        '--setenv=AI_INVEST_MOMENTUM_CACHE_DIR=/tmp/ai-invest-test-momentum-cache',
                        '--setenv=PYTHONPATH=/opt/ai-invest-live-tail-deps:' + str(release),
                        '/usr/bin/python3.11', '-m', 'unittest', 'discover', '-s', 'tests'],
                       stdout=output, stderr=subprocess.STDOUT, check=True)
    if business_snapshot() != pretest:
        raise RuntimeError('Protected business records changed during preflight tests')
    require_idle_jobs()
    previous = (APP / 'current').resolve(strict=True)
    enabled_before = {u: active(u) for u in (*TIMERS, *SERVICES)}
    # Keep local hardening, runtime arguments, environment files and memory limits.
    replacements = json.loads((release / 'modules/path-migrations.json').read_text())
    unit_changes = {}
    units_root = Path('/etc/systemd/system')
    dbp_templates = dbp_templates_for(release, units_root, enabled_before)
    unit_paths = set(units_root.glob('ai-invest-*.service'))
    unit_paths.update(units_root.glob('ai-invest-*.timer'))
    unit_paths.update(units_root.glob('ai-invest-*.service.d/*.conf'))
    for unit in sorted(unit_paths):
        original = unit.read_text()
        name = unit.parent.name.removesuffix('.d') if unit.suffix == '.conf' else unit.name
        template = dbp_templates.get(name)
        updated = dbp_unit_text(unit, original, template) if template else original
        for old, new in sorted(replacements.items(), key=lambda item: -len(item[0])):
            updated = updated.replace('/current/' + old, '/current/' + new)
        for old, new in replacements.items():
            if old.startswith('tools/'):
                updated = updated.replace('-m ' + old.removesuffix('.py').replace('/', '.'), '-m ' + new.removesuffix('.py').replace('/', '.'))
        if not template and '/opt/ai-invest-intraday/current' in updated and '[Service]' in updated and 'AI_INVEST_MOMENTUM_CACHE_DIR=' not in updated:
            updated = updated.replace('[Service]', '[Service]\nEnvironment=AI_INVEST_MOMENTUM_CACHE_DIR=/var/lib/ai-invest-intraday/etf-momentum/cache', 1)
        for relative in re.findall(r'/opt/ai-invest-intraday/current/([^\s\"\']+)', updated):
            if not (release / relative).exists():
                raise RuntimeError('Installed unit references missing release path: ' + relative)
        if updated != original:
            unit_changes[str(unit)] = (original, updated)
            (log_dir / (unit.parent.name + '-' + unit.name)).write_text(original)
    (log_dir / 'previous-release.txt').write_text(str(previous) + '\n')
    (log_dir / 'active-units.json').write_text(json.dumps(enabled_before, indent=2))
    file_changes = {}
    for destination, source_path in ((Path('/usr/local/bin/ai-invest-t'), release / 'scripts/intraday-t-server.sh'),
                                     (Path('/opt/ai-invest-ops/current/production_log_guard.py'), release / 'tools/production_log_guard.py')):
        if destination.is_symlink():
            raise RuntimeError("Refusing to overwrite a symlinked entry point: " + str(destination))
        if destination.is_file():
            file_changes[str(destination)] = (destination.read_bytes(), source_path.read_bytes())
            (log_dir / ('previous-' + destination.name)).write_bytes(destination.read_bytes())
    momentum_cache = RUNTIME / 'etf-momentum/cache'
    momentum_cache.mkdir(parents=True, exist_ok=True)
    owner = pwd.getpwnam('ai-invest-monitor')
    os.chown(momentum_cache.parent, owner.pw_uid, owner.pw_gid)
    os.chown(momentum_cache, owner.pw_uid, owner.pw_gid)
    os.chmod(momentum_cache.parent, 0o750)
    os.chmod(momentum_cache, 0o750)
    stopped = False
    try:
        require_maintenance_window(allow_during_market=args.allow_during_market)
        stopped = True
        run('systemctl', 'stop', *[u for u in TIMERS if enabled_before[u]])
        require_idle_jobs()
        run('systemctl', 'stop', *[u for u in SERVICES if enabled_before[u]])
        before = business_snapshot()
        release_backup = RUNTIME / 'backups' / (
            'release-' + now.strftime('%Y%m%dT%H%M%S') + '-' + args.commit[:12] + '.sqlite3')
        backup_database(release_backup, code_root=release)
        dbp_backup = backup_dbp(log_dir, now.strftime('%Y%m%dT%H%M%S'))
        (log_dir / 'database-backup.json').write_text(json.dumps({'path': str(release_backup)}))
        (log_dir / 'before.json').write_text(json.dumps(before, indent=2))
        for path, (_, content) in file_changes.items():
            Path(path).write_bytes(content)
        for path, (_, content) in unit_changes.items():
            Path(path).write_text(content)
        run('systemctl', 'daemon-reload')
        check_dbp_units(dbp_templates)
        link_release(release)
        if business_snapshot() != before:
            raise RuntimeError('Protected business records changed during code switch')
        run('systemctl', 'start', *[u for u in SERVICES if enabled_before[u]])
        health(release, dbp_active=enabled_before['ai-invest-dbp-web.service'])
        for unit in SERVICES:
            if enabled_before[unit] and not active(unit):
                raise RuntimeError('Service did not start: ' + unit)
        after = business_snapshot()
        if after != before:
            raise RuntimeError('Business data changed unexpectedly during deployment')
        run('systemctl', 'start', *[u for u in TIMERS if enabled_before[u]])
        result = {'commit': args.commit, 'release': str(release), 'previous': str(previous),
                  'business_unchanged': True, 'unit_paths_updated': list(unit_changes),
                  'health': 'ok', 'services': {u: active(u) for u in SERVICES},
                  'database_backup': str(release_backup), 'dbp_backup': dbp_backup}
        result['allow_during_market'] = args.allow_during_market
        try:
            result['releases_retention'] = prune_releases(release, previous)
        except OSError as error:
            # Housekeeping cannot invalidate a healthy code deployment.
            result['releases_retention'] = {'status': 'failed', 'error': str(error)}
        try:
            result['backup_rotation'] = rotate_database_backups(release)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            # Housekeeping cannot invalidate a healthy code deployment or erase
            # the freshly verified backup; leave extra copies and report it.
            result['backup_rotation'] = {'status': 'failed', 'error': str(error)}
        try:
            result['dbp_backup_rotation'] = rotate_dbp_backups()
        except OSError as error:
            result['dbp_backup_rotation'] = {'status': 'failed', 'error': str(error)}
        (log_dir / 'deployment.json').write_text(json.dumps(result, indent=2))
        print(json.dumps(result))
    except BaseException as failure:
        try:
            (log_dir / 'failure.json').write_text(json.dumps({'error': str(failure), 'previous': str(previous), 'release': str(release), 'database_restored': False}, indent=2))
        except OSError:
            pass
        if stopped:
            recovery_errors = []
            actions = [lambda: run('systemctl', 'stop', *SERVICES),
                       lambda: link_release(previous)]
            for path, (content, _) in unit_changes.items():
                actions.append(lambda path=path, content=content: Path(path).write_text(content))
            for path, (content, _) in file_changes.items():
                actions.append(lambda path=path, content=content: Path(path).write_bytes(content))
            actions.append(lambda: run('systemctl', 'daemon-reload'))
            for unit in (*SERVICES, *TIMERS):
                if enabled_before[unit]:
                    actions.append(lambda unit=unit: run('systemctl', 'start', unit))
            for action in actions:
                try:
                    action()
                except Exception as error:
                    recovery_errors.append(str(error))
            try:
                (log_dir / 'recovery.json').write_text(json.dumps({'errors': recovery_errors}, indent=2))
            except OSError:
                pass
        raise


if __name__ == '__main__':
    main()
