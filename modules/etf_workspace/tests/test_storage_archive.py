"""SQLite 月度归档验收：真实临时库，绝不访问生产 runtime/data。"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import modules.etf_workspace.storage.archive as archive_module
from modules.etf_workspace.storage.archive import (
    CATALOG_PREFIX, HISTORY_TABLES, MAX_BATCH_SIZE, SKIPPED_SAMPLE_CAP,
    MaintenanceBusy, archive_month, archive_status, assert_archivable,
    evaluation_evidence, maintenance_lock, month_of, parse_day, parse_month,
    prepare_sqlite_session, preview_archive, retained_months, shanghai_today,
    verify_archive, verify_archives,
)
from modules.etf_workspace.storage.backup import create_backup
from modules.etf_workspace.storage.repository import StorageError, TradingRepository

TODAY = date(2026, 12, 11)
OLD = '2026-09'
DAY = '2026-09-15'


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'runtime'
        self.root.mkdir()
        self.repo = TradingRepository(self.root)
        self.repo.initialize({'version': 1, 'plans': []})

    def tearDown(self):
        self.temp.cleanup()

    # ---------------- helpers ----------------
    def eval_value(self, at, tag='a'):
        return {
            'at': at, 'symbol': '513310', 'tag': tag,
            'config': {'rule_version': 'v1', 'reference_ids': {'hs300': '000300'}},
            'report': {'status': 'pass', 'price': '1.2345', 'score': 0.5,
                       'reasons': [tag], 'events': [], 'wyckoff': {'candidates': []}},
            'feeds': {
                'etf': {'source': 'sina', 'quote_at': at, 'price': '1.2345',
                        'delay_seconds': 0, 'tag': tag},
                'hs300': {'source': 'sina', 'quote_at': at,
                          'price': '4000.123456789012345678', 'delay_seconds': 1, 'tag': tag},
            },
        }

    def add_eval(self, at, tag='a'):
        self.repo.append_evaluation(self.root, self.eval_value(at, tag))

    def add_event(self, at, tag='a'):
        self.repo.append_event(self.root, {'at': at, 'tag': tag})

    def add_snapshot(self, at, tag='a'):
        self.repo.write_document(self.root / 'market.json',
                                 {'at': at, 'tag': tag, 'close': '1.234567890123456789'})

    def rows(self, db_path, table):
        with sqlite3.connect(str(db_path)) as conn:
            return [tuple(r) for r in conn.execute('SELECT * FROM ' + table)]

    def history(self, db_path):
        return {t: sorted(self.rows(db_path, t)) for t in HISTORY_TABLES}

    def catalog_entry(self, month=OLD):
        with sqlite3.connect(self.repo.path) as conn:
            row = conn.execute('SELECT value FROM db_metadata WHERE key=?',
                               (CATALOG_PREFIX + month,)).fetchone()
        return json.loads(row[0]) if row else None

    def archive_path(self, month=OLD):
        return self.root / self.catalog_entry(month)['path']

    def seed_month(self, month=OLD, day=DAY):
        self.add_eval(day + 'T10:00:00+08:00', 'seed')
        self.add_event(day + 'T10:00:00+08:00', 'seed')
        self.add_snapshot(day + 'T10:00:00+08:00', 'seed')

    # ---------------- retention & date legality ----------------
    def test_retention_rejects_current_previous_and_future(self):
        for month in ('2026-12', '2026-11', '2027-01'):
            with self.assertRaises(StorageError):
                archive_month(self.repo, month, today=TODAY)
        preview = preview_archive(self.repo, '2026-10', today=TODAY)
        self.assertEqual(preview['retained'], ['2026-11', '2026-12'])
        self.assertEqual(shanghai_today('2026-12-11'), TODAY)

    def test_keep_months_positive_parameter(self):
        self.assertEqual(sorted(retained_months(TODAY, 3)),
                         ['2026-10', '2026-11', '2026-12'])
        with self.assertRaises(StorageError):
            archive_month(self.repo, OLD, today=TODAY, keep_months=0)
        with self.assertRaises(StorageError):
            archive_month(self.repo, OLD, today=TODAY, keep_months=True)

    def test_strict_month_and_date_parsing(self):
        for bad in ('2026-1', '2026-13', '2026-00', 'abcd-01', '2026-02-30'):
            with self.assertRaises(StorageError):
                parse_month(bad)
        self.assertEqual(parse_month('2026-09').isoformat(), '2026-09-01')
        self.assertIsNone(parse_day('2026-02-30'))
        self.assertIsNone(parse_day('garbage'))
        self.assertIsNotNone(parse_day('2026-09-15T10:00:00+08:00'))
        self.assertEqual(month_of('2026-09-15T10:00:00+08:00'), '2026-09')

    def test_illegal_dates_stay_online_and_reported(self):
        self.repo.append_evaluation(self.root, {
            'at': '2026-10-99T10:00:00+08:00', 'symbol': '513310',
            'config': {'rule_version': 'v1'},
            'report': {'status': 'pass', 'price': '1', 'reasons': []}, 'feeds': {},
        })
        self.add_event('not-a-date', 'bad')
        preview = preview_archive(self.repo, '2026-10', today=TODAY)
        self.assertFalse(preview['would_archive'])
        self.assertEqual(preview['skipped_total'], 2)
        result = archive_month(self.repo, '2026-10', today=TODAY)
        self.assertFalse(result['created'])
        before = self.history(self.repo.path)
        self.assertEqual(len(before['evaluations']), 1)
        self.assertEqual(len(before['event_journal']), 1)

    def test_invalid_calendar_day_in_all_three_tables_stays_online(self):
        # 2026-09-31 落入 9 月字符串区间，但不是合法日历日期，三表均不得归档。
        self.repo.append_evaluation(self.root, {
            'at': '2026-09-31T10:00:00+08:00', 'symbol': '513310',
            'config': {'rule_version': 'v1'},
            'report': {'status': 'pass', 'price': '1', 'reasons': []}, 'feeds': {},
        })
        self.repo.write_document(self.root / 'market.json',
                                 {'at': '2026-09-31T10:00:00+08:00', 'bad': True})
        self.add_event('2026-09-31T10:00:00+08:00', 'bad')
        preview = preview_archive(self.repo, OLD, today=TODAY)
        self.assertEqual(preview['skipped_total'], 3)
        self.assertEqual({t: preview['online_counts'][t] for t in HISTORY_TABLES},
                         dict.fromkeys(HISTORY_TABLES, 0))
        result = archive_month(self.repo, OLD, today=TODAY)
        self.assertFalse(result['created'])
        self.assertEqual(result['skipped_total'], 3)
        self.assertEqual(len(self.rows(self.repo.path, 'evaluations')), 1)
        self.assertEqual(len(self.rows(self.repo.path, 'market_snapshots')), 1)
        self.assertEqual(len(self.rows(self.repo.path, 'event_journal')), 1)

    def test_temp_store_forced_to_file(self):
        conn = sqlite3.connect(':memory:')
        try:
            prepare_sqlite_session(conn)
            self.assertEqual(conn.execute('PRAGMA temp_store').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA cache_size').fetchone()[0], -4096)
        finally:
            conn.close()

    def test_missing_runtime_rejected_without_creating_directory(self):
        missing = Path(self.temp.name) / 'missing-runtime'
        repo = TradingRepository(missing)
        with self.assertRaises(StorageError):
            archive_month(repo, OLD, today=TODAY)
        self.assertFalse(missing.exists())

    def test_hash_cache_is_shared_across_repo_instances(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        archived = self.archive_path()
        journal_path = self.root / 'evaluations' / (DAY + '.jsonl')
        original = archive_module._file_sha256
        calls = []

        def counted(path):
            calls.append(path)
            return original(path)

        archive_module._HASH_CACHE.clear()
        with patch.object(archive_module, '_file_sha256', counted):
            self.repo.journal(journal_path)
            TradingRepository(self.root).journal(journal_path)
            self.assertEqual(len(calls), 1)
            os.utime(archived, None)  # mtime/ctime 变化必须使缓存失效
            TradingRepository(self.root).journal(journal_path)
            self.assertEqual(len(calls), 2)
            archived.write_bytes(b'corrupted')
            with self.assertRaises(StorageError):
                TradingRepository(self.root).journal(journal_path)
            self.assertEqual(len(calls), 3)

    def test_archive_sidecar_rejected(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        Path(str(self.archive_path()) + '-wal').write_bytes(b'sidecar')
        with self.assertRaises(StorageError):
            self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))
        with self.assertRaises(StorageError):
            verify_archive(self.repo, OLD)

    def test_reserve_and_batch_validation(self):
        for bad in (True, -1, 1.5, '1'):
            with self.assertRaises(ValueError):
                preview_archive(self.repo, OLD, today=TODAY, reserve_bytes=bad)
            with self.assertRaises(ValueError):
                archive_month(self.repo, OLD, today=TODAY, reserve_bytes=bad)
        for bad in (True, 0, -1, MAX_BATCH_SIZE + 1, 1.5, '2'):
            with self.assertRaises(ValueError):
                preview_archive(self.repo, OLD, today=TODAY, batch_size=bad)
            with self.assertRaises(ValueError):
                archive_month(self.repo, OLD, today=TODAY, batch_size=bad)
        preview = preview_archive(self.repo, OLD, today=TODAY, reserve_bytes=0)
        self.assertEqual(preview['reserve_bytes'], 0)

    # ---------------- roundtrip integrity ----------------
    def test_four_tables_roundtrip_and_non_history_untouched(self):
        self.repo.write_document(self.root / 'proof.json',
                                 {'cash': '123.4567890123456789'})
        self.repo.append_signal(self.root, {
            'at': '2026-09-10T10:00:00+08:00', 'kind': 'BUY_T', 'quantity': 100,
            'price': '1.2345', 'message': 'notify',
        })
        self.repo.save_state(self.root, {'position': None, 'completed': {},
                                         'notified': {}, 'history': []})
        self.seed_month()
        before_history = self.history(self.repo.path)
        other_tables = [t for t in (
            'plans', 'documents', 'account_snapshots', 'holdings', 'positions',
            'trade_fills', 'signals', 'news_items', 'analysis_runs', 'daily_reviews')
        ]
        before_other = {t: sorted(self.rows(self.repo.path, t)) for t in other_tables}

        result = archive_month(self.repo, OLD, today=TODAY)
        self.assertTrue(result['created'])
        self.assertEqual(result['counts'], {t: len(before_history[t]) for t in HISTORY_TABLES})
        for table in HISTORY_TABLES:
            self.assertEqual(self.rows(self.repo.path, table), [], table)
            self.assertEqual(sorted(self.rows(self.archive_path(), table)),
                             before_history[table], table)
        for table in other_tables:
            self.assertEqual(sorted(self.rows(self.repo.path, table)),
                             before_other[table], table)
        with sqlite3.connect(self.repo.path) as conn:
            keys = {r[0] for r in conn.execute('SELECT key FROM db_metadata')}
        self.assertIn(CATALOG_PREFIX + OLD, keys)
        entry = self.catalog_entry()
        self.assertEqual(set(('month', 'path', 'sha256', 'counts')) - set(entry), set())

    def test_archive_file_immutable_path_and_permissions(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        entry = self.catalog_entry()
        self.assertRegex(Path(entry['path']).name, r'^2026-09-[0-9a-f]{8,}\.sqlite3$')
        archived = self.archive_path()
        self.assertFalse(archived.is_symlink())
        self.assertEqual(archived.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / 'archives').stat().st_mode & 0o777, 0o700)

    def test_quotes_foreign_key_and_verify(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        with sqlite3.connect(self.archive_path()) as conn:
            self.assertEqual(conn.execute('PRAGMA quick_check').fetchone()[0], 'ok')
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertGreater(conn.execute('SELECT COUNT(*) FROM market_quotes').fetchone()[0], 0)
        report = verify_archive(self.repo, OLD)
        self.assertEqual(report['foreign_key_errors'], [])
        self.assertEqual(report['month'], OLD)

    # ---------------- journal / limit / merge ----------------
    def test_journal_limit_across_months_and_late_merge(self):
        for i in range(3):
            self.add_eval(DAY + 'T10:%02d:00+08:00' % i, 'm%d' % i)
        archive_month(self.repo, OLD, today=TODAY)
        self.add_eval(DAY + 'T10:03:00+08:00', 'late')
        result = archive_month(self.repo, OLD, today=TODAY)
        self.assertTrue(result['merged'])
        self.assertEqual(result['archived']['evaluations'], 1)
        path = self.root / 'evaluations' / (DAY + '.jsonl')
        self.assertEqual([r['tag'] for r in self.repo.journal(path, 2)], ['m2', 'late'])
        self.assertEqual(len(self.repo.journal(path)), 4)

    def test_journal_only_opens_relevant_month(self):
        self.add_eval('2026-08-10T10:00:00+08:00', 'aug')
        self.add_eval(DAY + 'T10:00:00+08:00', 'sep')
        archive_month(self.repo, '2026-08', today=TODAY)
        archive_month(self.repo, OLD, today=TODAY)
        aug = self.repo.journal(self.root / 'evaluations' / '2026-08-10.jsonl')
        sep = self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))
        self.assertEqual([r['tag'] for r in aug], ['aug'])
        self.assertEqual([r['tag'] for r in sep], ['sep'])

    def test_event_journal_limit_merges_archived_and_online(self):
        self.add_event(DAY + 'T10:00:00+08:00', 'old')
        archive_month(self.repo, OLD, today=TODAY)
        self.add_event('2026-12-10T10:00:00+08:00', 'online')
        rows = self.repo.journal(self.root / 'events.jsonl', 1)
        self.assertEqual([r['tag'] for r in rows], ['online'])

    def test_journal_detects_index_column_conflict(self):
        self.add_eval(DAY + 'T10:00:00+08:00', 'field')
        archive_month(self.repo, OLD, today=TODAY)
        with sqlite3.connect(self.archive_path()) as ac:
            row = ac.execute('SELECT * FROM evaluations LIMIT 1').fetchone()
        with sqlite3.connect(self.repo.path) as conn:
            cols = [d[0] for d in conn.execute('SELECT * FROM evaluations LIMIT 0').description]
        values = list(row)
        values[cols.index('status')] = 'tampered'
        with sqlite3.connect(self.repo.path) as conn:
            conn.execute('INSERT INTO evaluations (%s) VALUES (%s)' % (
                ','.join(cols), ','.join('?' for _ in cols)), values)
        with self.assertRaises(StorageError):
            self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))

    def test_export_legacy_includes_archived_evaluation_groups(self):
        self.add_eval(DAY + 'T10:00:00+08:00', 'export')
        archive_month(self.repo, OLD, today=TODAY)
        self.repo.export_legacy()
        path = self.root / 'evaluations' / (DAY + '.jsonl')
        self.assertTrue(path.exists())
        exported = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        self.assertEqual([r['tag'] for r in exported], ['export'])

    # ---------------- idempotency, conflicts, failure ----------------
    def test_second_archive_is_idempotent(self):
        self.seed_month()
        first = archive_month(self.repo, OLD, today=TODAY)
        self.assertEqual(len(sorted((self.root / 'archives').glob('*.sqlite3'))), 1)
        again = archive_month(self.repo, OLD, today=TODAY)
        self.assertFalse(again['created'])
        self.assertTrue(again['unchanged'])
        self.assertEqual(again['path'], first['path'])
        self.assertEqual(len(sorted((self.root / 'archives').glob('*.sqlite3'))), 1)

    def test_conflicting_late_record_rejected_and_rolled_back(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        with sqlite3.connect(self.archive_path()) as conn:
            row = conn.execute('SELECT * FROM evaluations LIMIT 1').fetchone()
        with sqlite3.connect(self.repo.path) as conn:
            cols = [d[0] for d in conn.execute('SELECT * FROM evaluations LIMIT 0').description]
        values = list(row)
        values[cols.index('payload_json')] = '{"tampered":true}'
        with sqlite3.connect(self.repo.path) as conn:
            conn.execute('INSERT INTO evaluations (%s) VALUES (%s)' % (
                ','.join(cols), ','.join('?' for _ in cols)), values)
        before = len(self.rows(self.repo.path, 'evaluations'))
        with self.assertRaises(StorageError):
            archive_month(self.repo, OLD, today=TODAY)
        self.assertEqual(len(self.rows(self.repo.path, 'evaluations')), before)
        self.assertEqual(len(sorted((self.root / 'archives').glob('*.sqlite3'))), 1)

    def test_failure_after_publish_keeps_all_online_rows(self):
        self.seed_month()
        before = self.history(self.repo.path)

        def boom(_final):
            raise RuntimeError('injected failure after publish')

        with self.assertRaises(RuntimeError):
            archive_month(self.repo, OLD, today=TODAY, _fail_after_publish=boom)
        self.assertEqual(self.history(self.repo.path), before)
        self.assertIsNone(self.catalog_entry())
        self.assertEqual(len(sorted((self.root / 'archives').glob('*.sqlite3'))), 1)
        retry = archive_month(self.repo, OLD, today=TODAY)
        self.assertTrue(retry['created'])
        for table in HISTORY_TABLES:
            self.assertEqual(sorted(self.rows(self.archive_path(), table)), before[table])

    # ---------------- error paths ----------------
    def test_missing_archive_file_raises(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        self.archive_path().unlink()
        with self.assertRaises(StorageError):
            self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))
        with self.assertRaises(StorageError):
            verify_archive(self.repo, OLD)

    def test_corrupt_archive_raises(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        self.archive_path().write_bytes(b'not a sqlite database')
        with self.assertRaises(StorageError):
            self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))

    def test_out_of_bounds_catalog_path_raises(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        with sqlite3.connect(self.repo.path) as conn:
            entry = self.catalog_entry()
            entry['path'] = '../../outside.sqlite3'
            conn.execute('UPDATE db_metadata SET value=? WHERE key=?',
                         (json.dumps(entry, ensure_ascii=False), CATALOG_PREFIX + OLD))
        with self.assertRaises(StorageError):
            self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))

    def test_hash_mismatch_raises(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        with sqlite3.connect(self.repo.path) as conn:
            entry = self.catalog_entry()
            entry['sha256'] = '0' * 64
            conn.execute('UPDATE db_metadata SET value=? WHERE key=?',
                         (json.dumps(entry, ensure_ascii=False), CATALOG_PREFIX + OLD))
        with self.assertRaises(StorageError):
            self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))

    def test_symlink_archive_directory_rejected(self):
        self.seed_month()
        archive_month(self.repo, OLD, today=TODAY)
        real = self.root / 'archives'
        real.rename(self.root / 'archives-real')
        target = Path(self.temp.name) / 'outside'
        target.mkdir()
        real.symlink_to(target, target_is_directory=True)
        with self.assertRaises(StorageError):
            self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))

    # ---------------- lock, streaming, precision ----------------
    def test_maintenance_lock_excludes_archive_and_backup_across_threads(self):
        self.seed_month()
        acquired = threading.Event()
        release = threading.Event()
        errors = []

        def holder():
            try:
                with maintenance_lock(self.root):
                    acquired.set()
                    release.wait(10)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                acquired.set()

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(acquired.wait(10))
            with self.assertRaises(MaintenanceBusy):
                archive_month(self.repo, OLD, today=TODAY)
            with self.assertRaises(MaintenanceBusy):
                create_backup(self.root, Path(self.temp.name) / 'locked.sqlite3')
        finally:
            release.set()
            thread.join(10)
        self.assertFalse(errors)
        self.assertTrue(archive_month(self.repo, OLD, today=TODAY)['created'])

    def test_streaming_batch_boundary(self):
        for i in range(5):
            self.add_eval(DAY + 'T10:%02d:00+08:00' % i, 's%d' % i)
        before = self.history(self.repo.path)
        result = archive_month(self.repo, OLD, today=TODAY, batch_size=1)
        self.assertEqual(result['counts']['evaluations'], 5)
        self.assertEqual(sorted(self.rows(self.archive_path(), 'evaluations')),
                         before['evaluations'])

    def test_large_sample_multiple_batch_sizes(self):
        for i in range(120):
            self.add_eval(DAY + 'T10:%02d:%02d+08:00' % (i // 60, i % 60), 'big%d' % i)
        before = self.history(self.repo.path)
        first = archive_month(self.repo, OLD, today=TODAY, batch_size=3)
        self.assertEqual(first['counts']['evaluations'], 120)
        self.assertEqual(first['counts']['market_quotes'], 240)
        self.assertEqual(sorted(self.rows(self.archive_path(), 'evaluations')),
                         before['evaluations'])
        self.assertEqual(sorted(self.rows(self.archive_path(), 'market_quotes')),
                         before['market_quotes'])
        for i in range(30):
            self.add_eval(DAY + 'T11:%02d:00+08:00' % i, 'late%d' % i)
        merged = archive_month(self.repo, OLD, today=TODAY, batch_size=MAX_BATCH_SIZE)
        self.assertTrue(merged['merged'])
        self.assertEqual(merged['counts']['evaluations'], 150)
        self.assertEqual(len(self.repo.journal(self.root / 'evaluations' / (DAY + '.jsonl'))), 150)

    def test_skipped_report_is_bounded_without_false_positives(self):
        self.add_eval('2026-08-10T10:00:00+08:00', 'normal-other-month')
        for i in range(25):
            self.add_event('bad-date-%d' % i, 'bad%d' % i)
        with sqlite3.connect(self.repo.path) as conn:
            conn.execute("INSERT INTO market_quotes VALUES (?,?,?,?,?,?,?,?,?)", (
                'orphan-quote', 'missing-eval', 'etf', '513310', 'sina',
                '2026-09-15T10:00:00+08:00', '1', 0, '{}'))
        preview = preview_archive(self.repo, OLD, today=TODAY)
        self.assertEqual(preview['skipped_total'], 26)
        self.assertEqual(len(preview['skipped']), SKIPPED_SAMPLE_CAP)
        self.assertTrue(preview['skipped_truncated'])
        self.assertTrue(all(item['table'] in ('event_journal', 'market_quotes')
                            for item in preview['skipped']))
        self.assertFalse(preview['would_archive'])

    def test_decimal_precision_preserved_verbatim(self):
        value = self.eval_value(DAY + 'T10:00:00+08:00', 'decimal')
        value['report']['price'] = '123.456789012345678901234567890'
        value['feeds']['etf']['price'] = '0.000000000000000000000000001'
        self.repo.append_evaluation(self.root, value)
        archive_month(self.repo, OLD, today=TODAY)
        with sqlite3.connect(self.archive_path()) as conn:
            payload = conn.execute(
                'SELECT payload_json FROM evaluations WHERE payload_json LIKE ?',
                ('%123.456789012345678901234567890%',)).fetchone()[0]
            quote_price = conn.execute(
                'SELECT price FROM market_quotes WHERE feed_role=?', ('etf',)).fetchone()[0]
        self.assertIn('123.456789012345678901234567890', payload)
        self.assertEqual(quote_price, '0.000000000000000000000000001')

    def test_archive_status_and_verify_archives(self):
        self.seed_month()
        self.assertEqual(archive_status(self.repo)['archives'], [])
        self.add_eval('2026-08-10T10:00:00+08:00', 'aug')
        archive_month(self.repo, '2026-08', today=TODAY)
        archive_month(self.repo, OLD, today=TODAY)
        status = archive_status(self.repo)
        self.assertEqual([a['month'] for a in status['archives']], ['2026-08', OLD])
        self.assertEqual(status['online_counts']['evaluations'], 0)
        reports = verify_archives(self.repo)
        self.assertEqual([r['month'] for r in reports], ['2026-08', OLD])
        self.assertTrue(all(r['foreign_key_errors'] == [] for r in reports))

    def test_evidence_includes_online_and_archived_quotes(self):
        self.add_eval(DAY + 'T10:00:00+08:00', 'evidence')
        with sqlite3.connect(self.repo.path) as conn:
            evaluation_id = conn.execute(
                'SELECT evaluation_id FROM evaluations LIMIT 1').fetchone()[0]
        online = evaluation_evidence(self.repo, evaluation_id)
        self.assertEqual(len(online['quotes']), 2)
        self.assertEqual(online['source'], 'online')
        archive_month(self.repo, OLD, today=TODAY)
        archived = evaluation_evidence(self.repo, evaluation_id)
        self.assertEqual(len(archived['quotes']), 2)
        self.assertEqual(archived['evaluation']['tag'], 'evidence')

    def test_evidence_keeps_signals_linkage(self):
        self.add_eval(DAY + 'T10:00:00+08:00', 'linked-eval')
        with sqlite3.connect(self.repo.path) as conn:
            evaluation_id = conn.execute(
                'SELECT evaluation_id FROM evaluations LIMIT 1').fetchone()[0]
        archive_month(self.repo, OLD, today=TODAY)
        with sqlite3.connect(self.repo.path) as conn:
            conn.execute(
                "INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?)",
                ('linked-signal', 'legacy', evaluation_id, DAY + 'T11:00:00+08:00',
                 'BUY_T', 'notification', 100, '1.2345', 'linked',
                 json.dumps({'message': 'linked', 'kind': 'BUY_T'})))
        evidence = evaluation_evidence(self.repo, evaluation_id)
        self.assertTrue(any(s.get('message') == 'linked' for s in evidence['signals']))
        self.assertEqual(len(evidence['quotes']), 2)


if __name__ == '__main__':
    unittest.main()
