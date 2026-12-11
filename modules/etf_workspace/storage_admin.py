#!/usr/bin/env python3
"""Preview and apply SQLite storage maintenance without initializing a ledger."""
if __package__ in (None, ''):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))

import argparse
import json
import os
from pathlib import Path
import tempfile


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return number


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError('must be nonnegative')
    return number


def parser():
    from modules.etf_workspace.storage.backup import DEFAULT_KEEP_TOTAL
    command = argparse.ArgumentParser(description=__doc__)
    commands = command.add_subparsers(dest='action', required=True)
    capacity = commands.add_parser('capacity', help='read-only capacity inventory')
    capacity.add_argument('--runtime', type=Path, required=True)
    backup = commands.add_parser('backup', help='back up the ledger and referenced monthly files')
    backup.add_argument('--runtime', type=Path, required=True)
    backup.add_argument('--destination', type=Path, required=True)
    backup.add_argument('--reserve-bytes', type=nonnegative_int, default=1024**3)
    rotate = commands.add_parser('rotate', help='preview rotation, or apply an unchanged saved plan')
    rotate.add_argument('--runtime', type=Path, required=True)
    rotate.add_argument('--keep-total', type=positive_int, default=None,
                        help='retain the newest N backups across daily and release files '
                             f'(default: {DEFAULT_KEEP_TOTAL})')
    rotate.add_argument('--keep-daily', type=positive_int, default=None,
                        help='legacy category mode: retain N daily backups')
    rotate.add_argument('--keep-release', type=positive_int, default=None,
                        help='legacy category mode: retain N release backups')
    rotate.add_argument('--legacy-release', action='append', default=None, metavar='BASENAME',
                        help='explicitly enroll an old release backup by exact filename')
    rotate.add_argument('--plan', type=Path, required=True)
    rotate.add_argument('--apply', action='store_true')
    archive = commands.add_parser('archive', help='preview one closed month; --apply archives it')
    archive.add_argument('--runtime', type=Path, required=True)
    archive.add_argument('--month', required=True)
    archive.add_argument('--keep-months', type=positive_int, default=2,
                         help='online calendar months to retain, including this month (default: 2)')
    archive.add_argument('--apply', action='store_true')
    archive.add_argument('--reserve-bytes', type=nonnegative_int, default=1024**3)
    verify = commands.add_parser('verify', help='verify referenced monthly archives')
    verify.add_argument('--runtime', type=Path, required=True)
    restore = commands.add_parser('restore', help='restore a complete backup into a new directory')
    restore.add_argument('--backup', type=Path, required=True)
    restore.add_argument('--destination-runtime', type=Path, required=True)
    return command


def save_plan(path, value):
    """Never overwrite an existing review artifact or follow a destination link."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        # link is an atomic exclusive publication; the target cannot be replaced.
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    args = parser().parse_args(argv)
    result = execute(args)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return result


def execute(args):
    from modules.etf_workspace.storage import open_repository
    from modules.etf_workspace.storage import backup

    if args.action == 'restore':
        return {'restored_runtime': backup.restore_backup(args.backup, args.destination_runtime)}

    runtime = args.runtime.absolute()
    if not runtime.is_dir() or not (runtime / 'trading.sqlite3').is_file():
        raise OSError('Existing runtime/trading.sqlite3 is required; maintenance never initializes a ledger')
    if args.action == 'capacity':
        return backup.capacity_status(runtime)
    if args.action == 'backup':
        return {'backup': backup.create_backup(runtime / 'trading.sqlite3', args.destination,
                                                reserve_bytes=args.reserve_bytes)}
    if args.action == 'rotate':
        options = {'keep_total': args.keep_total,
                   'keep_daily': args.keep_daily, 'keep_release': args.keep_release,
                   'legacy_release_names': args.legacy_release}
        if args.apply:
            if args.plan.is_symlink():
                raise ValueError('A review plan cannot be a symbolic link')
            reviewed = json.loads(args.plan.read_text())
            if not isinstance(reviewed, dict) or reviewed.get('runtime') != str(runtime):
                raise ValueError('The saved plan belongs to a different runtime')
            return backup.apply_rotation(runtime, expected_plan=reviewed, **options)
        result = backup.backup_inventory(runtime, **options)
        save_plan(args.plan, result)
        return result

    from modules.etf_workspace.storage import archive
    repository = open_repository(runtime)
    if args.action == 'archive':
        if args.apply:
            return archive.archive_month(repository, args.month, reserve_bytes=args.reserve_bytes,
                                         keep_months=args.keep_months)
        return archive.preview_archive(repository, args.month, reserve_bytes=args.reserve_bytes,
                                       keep_months=args.keep_months)
    if args.action == 'verify':
        return archive.verify_archives(repository)
    raise ValueError('Unsupported maintenance action')


if __name__ == '__main__':
    import sys
    try:
        main()
    except (OSError, ValueError) as error:
        print(json.dumps({'error': str(error), 'type': type(error).__name__}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
