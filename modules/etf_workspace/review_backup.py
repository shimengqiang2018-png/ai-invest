"""Back up the final shared review independently of model calls and delivery."""
import argparse
from datetime import datetime, time
import json
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from . import storage
from .storage import backup
from .storage.repository import digest

CN = ZoneInfo('Asia/Shanghai')
HEALTH = 'health/backup.json'
LOCK_WAIT = 180


def observe_capacity(repo, now):
    try:
        capacity = backup.capacity_status(repo.runtime)
        status = {'status': 'warning' if capacity['alerts'] else 'complete', **capacity}
    except Exception as exc:
        status = {'status': 'failed', 'error': type(exc).__name__}
    repo.write_document(repo.runtime / 'health/storage-capacity.json', {'at': now.isoformat(), **status})


def manual_backup(repo, day, now):
    """Preserve the synchronous backup for explicit CLI and library callers."""
    try:
        with backup.maintenance_lock(repo.runtime):
            observe_capacity(repo, now)
            path = repo.daily_backup(day)
            # A historical rerun still copies the entire current ledger.
            for target in dict.fromkeys((now.date(), day)):
                report = repo.read_document(repo.runtime / f'reviews/{target}.json')
                if report:
                    return record_copy(repo, target, report, path, 'manual')
            status = {'status': 'complete', 'path': str(path)}
    except Exception as exc:
        status = {'status': 'failed', 'error': type(exc).__name__}
        if completed(repo, now.date()):
            repo.write_document(repo.runtime / 'health/backup-attempt.json', {'at': now.isoformat(), **status})
            return
    repo.write_document(repo.runtime / HEALTH, {'at': now.isoformat(), 'date': str(day), **status})


def completed(repo, day):
    report = repo.read_document(repo.runtime / f'reviews/{day}.json')
    return report and current_receipt(repo.runtime, day, report, repo.read_document(repo.runtime / HEALTH, {}))


def current_receipt(runtime, day, report, receipt):
    return (receipt.get('status') == 'complete' and receipt.get('date') == str(day)
            and receipt.get('report_sha256') == digest(report)
            and backup.matches_backup_files(runtime, receipt))


def record_copy(repo, day, report, path, operation, *, started=None, **metrics):
    key = f'reviews/{day}.json'
    proof = backup.verified_document_copy(path, key, report)
    if repo.read_document(repo.runtime / key) != report:
        raise backup.BackupError('review changed during backup')
    if started is not None:
        metrics['elapsed_seconds'] = round(monotonic() - started, 2)
    result = dict(at=datetime.now(CN).isoformat(), date=str(day), status='complete',
                  operation=operation, path=str(path), report_sha256=digest(report), **proof, **metrics)
    repo.write_document(repo.runtime / HEALTH, result)
    return result


def rotate_after_release(runtime):
    """When global retention replaces a daily copy, attest the surviving release."""
    repo = storage.open_repository(runtime)
    def verify_replacement(retained, removed):
        day = datetime.now(CN).date()
        receipt = repo.read_document(repo.runtime / HEALTH, {})
        # Older releases recorded only the timestamp and destination.
        if (receipt.get('date', receipt.get('at', '')[:10]) != str(day)
                or receipt.get('status') != 'complete' or Path(receipt.get('path', '')) not in removed):
            return
        report = repo.read_document(repo.runtime / f'reviews/{day}.json')
        if len(retained) != 1 or not report:
            raise backup.BackupError('cannot confirm replacement of review backup')
        record_copy(repo, day, report, retained[0], 'release')

    return backup.apply_rotation(runtime, before_delete=verify_replacement)


def run_backup(repo, day):
    if completed(repo, day):
        return {'status': 'already_complete', 'date': str(day)}
    started = monotonic()
    attempts = 0
    health = repo.runtime / HEALTH
    try:
        while True:
            attempts += 1
            try:
                with backup.maintenance_lock(repo.runtime):
                    report = repo.read_document(repo.runtime / f'reviews/{day}.json', {})
                    if report.get('date') != str(day) or report.get('status') not in ('complete', 'no_data'):
                        raise backup.BackupError('final review missing')
                    if current_receipt(repo.runtime, day, report, repo.read_document(health, {})):
                        return {'status': 'already_complete', 'date': str(day)}
                    now = datetime.now(CN)
                    repo.write_document(health, dict(at=now.isoformat(), date=str(day), status='running',
                                                     attempts=attempts))
                    observe_capacity(repo, now)
                    path = repo.daily_backup(day)
                    return record_copy(repo, day, report, path, 'daily', attempts=attempts,
                                       started=started)
            except backup.MaintenanceBusy:
                remaining = LOCK_WAIT - (monotonic() - started)
                if remaining <= 0:
                    raise
                sleep(min(10, remaining))
    except Exception as exc:
        if isinstance(exc, backup.MaintenanceBusy) and completed(repo, day):
            return {'status': 'already_complete', 'date': str(day)}
        repo.write_document(health, dict(at=datetime.now(CN).isoformat(), date=str(day), status='failed',
                                         error=type(exc).__name__, attempts=attempts))
        raise


def main():
    from .daily_plan_data import trading_day
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', required=True, type=Path)
    args = parser.parse_args()
    now = datetime.now(CN)
    if now.time() < time(16, 12) or not trading_day(now.date()):
        print('outside trading day backup window')
        return
    storage.require_database(args.runtime)
    print(json.dumps(run_backup(storage.open_repository(args.runtime), now.date())))


if __name__ == '__main__':
    main()
