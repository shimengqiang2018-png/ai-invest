"""Backup/restore/rotation/capacity tests. All work stays in tempfile directories."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from modules.etf_workspace.storage import backup as b
from modules.etf_workspace.storage.schema import SCHEMA_VERSION, schema_sql


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_db(path, *, wal=True, rows=1):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE payload (value TEXT)")
    for index in range(rows):
        conn.execute("INSERT INTO payload VALUES (?)", (f"row-{index}",))
    conn.commit()
    conn.close()
    os.chmod(path, 0o600)
    return path


def make_trading_db(path, *, wal=False, documents=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema_sql())
    conn.execute(
        "INSERT OR REPLACE INTO db_metadata VALUES ('schema_version',?)",
        (str(SCHEMA_VERSION),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO db_metadata VALUES ('legacy_import_complete',?)",
        ("2026-12-11T00:00:00+00:00",),
    )
    if documents:
        conn.execute(
            "INSERT INTO documents VALUES ('plans.json','plans','2026-12-11','{}')"
        )
    conn.commit()
    conn.close()
    os.chmod(path, 0o600)
    return path


def make_source(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    return make_trading_db(root / "trading.sqlite3", wal=True, documents=True)


def make_archive(root, month, name, rows=2):
    archives = Path(root) / "archives"
    archives.mkdir(parents=True, exist_ok=True)
    path = archives / name
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE evaluations (evaluation_id TEXT PRIMARY KEY)")
    for index in range(rows):
        conn.execute("INSERT INTO evaluations VALUES (?)", (f"e{index}",))
    conn.commit()
    conn.close()
    digest = sha256(path)
    return path, digest, {"evaluations": rows}


def add_archive_metadata(db, path, digest, counts, *, month=None, relpath=None, sha=None):
    month = month or path.name[:7]
    relpath = relpath if relpath is not None else f"archives/{path.name}"
    payload = {
        "month": month,
        "path": relpath,
        "sha256": sha if sha is not None else digest,
        "counts": counts,
        "version": 1,
    }
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT OR REPLACE INTO db_metadata VALUES (?,?)",
        (f"history_archive:{month}", json.dumps(payload)),
    )
    conn.commit()
    conn.close()


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "runtime"
        self.work = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    # -- create_backup -----------------------------------------------------

    def test_create_backup_validates_and_returns_str(self):
        db = make_source(self.root)
        destination = self.work / "out" / "2026-12-11.sqlite3"
        result = b.create_backup(self.root, destination)
        self.assertEqual(result, str(destination))
        self.assertTrue(destination.is_file())
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        with sqlite3.connect(destination) as conn:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(
                conn.execute("SELECT value FROM db_metadata WHERE key='schema_version'").fetchone()[0],
                "1",
            )
        manifest = b.manifest_path(destination)
        self.assertTrue(manifest.is_file())
        payload = json.loads(manifest.read_text())
        self.assertEqual(payload["main"]["sha256"], sha256(destination))
        self.assertEqual(payload["archives"], [])
        self.assertTrue((self.root / b.LOCK_NAME).is_file())
        self.assertEqual(
            stat.S_IMODE((self.root / b.LOCK_NAME).stat().st_mode), 0o600
        )
        self.assertEqual(list(destination.parent.glob("*.tmp")), [])

    def test_backup_failure_keeps_existing_destination(self):
        make_source(self.root)
        destination = self.work / "out" / "backup.sqlite3"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old-valid-backup-sentinel")
        with patch.object(b, "_online_backup", side_effect=b.BackupError("injected")):
            with self.assertRaises(b.BackupError):
                b.create_backup(self.root, destination)
        self.assertEqual(destination.read_bytes(), b"old-valid-backup-sentinel")
        self.assertEqual(list(destination.parent.glob("*.tmp")), [])

    def test_backup_space_shortage_keeps_destination(self):
        make_source(self.root)
        destination = self.work / "out" / "backup.sqlite3"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old")
        with patch.object(b, "_free_bytes", return_value=0):
            with self.assertRaisesRegex(b.BackupError, "磁盘可用空间不足"):
                b.create_backup(self.root, destination)
        self.assertEqual(destination.read_bytes(), b"old")
        self.assertEqual(list(destination.parent.glob("*.tmp")), [])

    def test_archive_copy_space_shortage_keeps_destination(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(self.root, "2026-10", "2026-10-a1.sqlite3")
        add_archive_metadata(db, archive, digest, counts)
        destination = self.work / "out" / "backup.sqlite3"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old")
        with patch.object(b, "_free_bytes", side_effect=[1 << 50, 0]):
            with self.assertRaisesRegex(b.BackupError, "复制归档"):
                b.create_backup(self.root, destination)
        self.assertEqual(destination.read_bytes(), b"old")
        self.assertFalse((destination.parent / "archives" / archive.name).exists())
        self.assertEqual(list(destination.parent.glob("*.tmp")), [])

    def test_temp_file_is_exclusive_and_0600(self):
        make_source(self.root)
        destination = self.work / "out" / "backup.sqlite3"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old-sentinel")
        seen = []
        real = b._online_backup

        def spy(source_db, temp_db):
            temp = Path(temp_db)
            seen.append(temp)
            self.assertTrue(temp.exists())
            self.assertEqual(stat.S_IMODE(temp.stat().st_mode), 0o600)
            self.assertTrue(temp.name.startswith(destination.name + "."))
            if len(seen) == 1:
                self.assertEqual(destination.read_bytes(), b"old-sentinel")
            return real(source_db, temp_db)

        with patch.object(b, "_online_backup", side_effect=spy):
            b.create_backup(self.root, destination)
            b.create_backup(self.root, destination)
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1])
        for temp in seen:
            self.assertFalse(temp.exists())
        self.assertEqual(list(destination.parent.glob("*.tmp")), [])

    def test_destination_symlink_and_same_source_rejected(self):
        db = make_source(self.root)
        target = self.work / "real.sqlite3"
        target.write_bytes(b"not-a-backup")
        link = self.work / "link.sqlite3"
        link.symlink_to(target)
        with self.assertRaisesRegex(b.BackupError, "符号链接"):
            b.create_backup(self.root, link)
        self.assertEqual(target.read_bytes(), b"not-a-backup")

        with self.assertRaisesRegex(b.BackupError, "源数据库相同"):
            b.create_backup(self.root, db)
        self.assertTrue(db.is_file())

        active = self.work / "active.sqlite3"
        active.write_bytes(b"x")
        Path(str(active) + "-wal").write_bytes(b"wal")
        with self.assertRaisesRegex(b.BackupError, "活跃数据库"):
            b.create_backup(self.root, active)

        ghost = self.work / "ghost.sqlite3"
        Path(str(ghost) + "-wal").write_bytes(b"wal")
        with self.assertRaisesRegex(b.BackupError, "活跃数据库"):
            b.create_backup(self.root, ghost)
        self.assertFalse(ghost.exists())

        store_target = self.work / "out" / "archives" / "stored.sqlite3"
        with self.assertRaisesRegex(b.BackupError, "归档存储目录"):
            b.create_backup(self.root, store_target)

    def test_destination_never_overwrites_current_archive_reference(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(self.root, "2026-10", "2026-10-a2.sqlite3")
        add_archive_metadata(db, archive, digest, counts)
        before = sha256(archive)
        with self.assertRaisesRegex(b.BackupError, "归档目录"):
            b.create_backup(self.root, archive)
        self.assertEqual(sha256(archive), before)

    def test_archive_metadata_validation(self):
        cases = [
            ("../evil.sqlite3", "归档路径"),
            ("/abs/2026-10-x.sqlite3", "归档路径"),
            ("archives/2026-11-wrong-month.sqlite3", "月份不一致"),
            ("archives/../2026-10-x.sqlite3", "归档路径"),
        ]
        for index, (relpath, message) in enumerate(cases):
            with self.subTest(relpath=relpath):
                root = self.work / f"case-{index}"
                db = make_source(root)
                archive, digest, counts = make_archive(
                    root, "2026-10", f"2026-10-x{index}.sqlite3"
                )
                add_archive_metadata(
                    db, archive, digest, counts, relpath=relpath
                )
                with self.assertRaisesRegex(b.BackupError, message):
                    b.create_backup(root, self.work / f"out-{index}.sqlite3")

        root = self.work / "bad-hash"
        db = make_source(root)
        archive, digest, counts = make_archive(root, "2026-10", "2026-10-h1.sqlite3")
        add_archive_metadata(db, archive, digest, counts, sha="0" * 64)
        with self.assertRaisesRegex(b.BackupError, "hash"):
            b.create_backup(root, self.work / "bad-hash-out.sqlite3")

        root = self.work / "symlink-archive"
        db = make_source(root)
        archive, digest, counts = make_archive(root, "2026-10", "2026-10-s1.sqlite3")
        link = archive.parent / "2026-10-s2.sqlite3"
        link.symlink_to(archive)
        add_archive_metadata(db, link, digest, counts)
        with self.assertRaisesRegex(b.BackupError, "符号链接"):
            b.create_backup(root, self.work / "symlink-out.sqlite3")

    def test_archive_with_sidecar_is_rejected(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(self.root, "2026-10", "2026-10-s1.sqlite3")
        Path(str(archive) + "-wal").write_bytes(b"pending")
        add_archive_metadata(db, archive, digest, counts)
        with self.assertRaisesRegex(b.BackupError, "附属文件"):
            b.create_backup(self.root, self.work / "out.sqlite3")

    def test_backup_reads_metadata_from_backup_snapshot(self):
        db = make_source(self.root)
        archive_a, digest_a, counts_a = make_archive(
            self.root, "2026-09", "2026-09-a.sqlite3"
        )
        add_archive_metadata(db, archive_a, digest_a, counts_a)
        archive_b, digest_b, counts_b = make_archive(
            self.root, "2026-10", "2026-10-b.sqlite3"
        )
        real = b._online_backup

        def mutate_source_after_snapshot(source_db, temp_db):
            real(source_db, temp_db)
            # Simulate another writer changing metadata after the snapshot.
            add_archive_metadata(db, archive_b, digest_b, counts_b)

        destination = self.work / "out" / "snapshot.sqlite3"
        with patch.object(b, "_online_backup", side_effect=mutate_source_after_snapshot):
            b.create_backup(self.root, destination)
        manifest = json.loads(b.manifest_path(destination).read_text())
        self.assertEqual([item["path"] for item in manifest["archives"]], ["archives/2026-09-a.sqlite3"])
        self.assertTrue((destination.parent / "archives" / archive_a.name).is_file())

    # -- restore -----------------------------------------------------------

    def test_backup_includes_archives_and_restore_to_new_directory(self):
        db = make_source(self.root)
        archive_a, digest_a, counts_a = make_archive(
            self.root, "2026-09", "2026-09-a.sqlite3", rows=2
        )
        archive_b, digest_b, counts_b = make_archive(
            self.root, "2026-10", "2026-10-b.sqlite3", rows=5
        )
        add_archive_metadata(db, archive_a, digest_a, counts_a)
        add_archive_metadata(db, archive_b, digest_b, counts_b)
        source_before = {p.name: (sha256(p), p.stat().st_mtime_ns) for p in (archive_a, archive_b)}

        destination = self.work / "out" / "full.sqlite3"
        b.create_backup(self.root, destination)
        copied = destination.parent / "archives"
        self.assertEqual(sha256(copied / archive_a.name), digest_a)
        self.assertEqual(sha256(copied / archive_b.name), digest_b)
        manifest = json.loads(b.manifest_path(destination).read_text())
        self.assertEqual(len(manifest["archives"]), 2)
        self.assertEqual(
            {item["path"] for item in manifest["archives"]},
            {f"archives/{archive_a.name}", f"archives/{archive_b.name}"},
        )

        restore_root = self.work / "restored"
        b.restore_backup(destination, restore_root)
        self.assertTrue((restore_root / "trading.sqlite3").is_file())
        self.assertEqual(
            (restore_root / b.DB_MARKER).read_text(), "sqlite:trading.sqlite3\n"
        )
        self.assertEqual(sha256(restore_root / "archives" / archive_a.name), digest_a)
        self.assertEqual(sha256(restore_root / "archives" / archive_b.name), digest_b)
        self.assertEqual(
            stat.S_IMODE((restore_root / "trading.sqlite3").stat().st_mode), 0o600
        )
        conn = sqlite3.connect(restore_root / "trading.sqlite3")
        try:
            for month in ("2026-09", "2026-10"):
                value = conn.execute(
                    "SELECT value FROM db_metadata WHERE key=?", (f"history_archive:{month}",)
                ).fetchone()[0]
                relpath = json.loads(value)["path"]
                self.assertTrue((restore_root / relpath).is_file())
        finally:
            conn.close()
        self.assertEqual(
            {p.name: (sha256(p), p.stat().st_mtime_ns) for p in (archive_a, archive_b)},
            source_before,
        )

        empty = self.work / "empty-target"
        empty.mkdir()
        b.restore_backup(destination, empty)
        self.assertTrue((empty / "trading.sqlite3").is_file())

        non_empty = self.work / "non-empty"
        non_empty.mkdir()
        (non_empty / "keep.txt").write_text("keep")
        with self.assertRaisesRegex(b.BackupError, "空目录"):
            b.restore_backup(destination, non_empty)
        self.assertEqual((non_empty / "keep.txt").read_text(), "keep")

    def test_restore_rejects_corrupt_archive_without_partial_restore(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(self.root, "2026-10", "2026-10-c1.sqlite3")
        add_archive_metadata(db, archive, digest, counts)
        destination = self.work / "out" / "full.sqlite3"
        b.create_backup(self.root, destination)
        with open(destination.parent / "archives" / archive.name, "ab") as handle:
            handle.write(b"corruption")
        restore_root = self.work / "restored"
        with self.assertRaises(b.BackupError):
            b.restore_backup(destination, restore_root)
        self.assertFalse(restore_root.exists())
        self.assertEqual(
            [p.name for p in self.work.iterdir() if ".restore-" in p.name], []
        )
        self.assertEqual(
            [p.name for p in (self.work / "out").iterdir() if ".restore-" in p.name], []
        )

    def test_restore_rejects_backup_with_sidecar(self):
        make_source(self.root)
        destination = self.work / "out" / "sidecar.sqlite3"
        b.create_backup(self.root, destination)
        Path(str(destination) + "-wal").write_bytes(b"pending")
        with self.assertRaisesRegex(b.BackupError, "附属文件"):
            b.restore_backup(destination, self.work / "restored")

    def test_legacy_standalone_restore_and_nonempty_rejection(self):
        db = make_source(self.root)
        manual = self.work / "manual.sqlite3"
        manual.write_bytes(db.read_bytes())
        restored = self.work / "new-runtime"
        b.restore_backup(manual, restored)
        self.assertTrue((restored / "trading.sqlite3").is_file())
        self.assertEqual(
            (restored / b.DB_MARKER).read_text(), "sqlite:trading.sqlite3\n"
        )
        destination = self.work / "out" / "ok.sqlite3"
        b.create_backup(self.root, destination)
        occupied = self.work / "occupied"
        occupied.mkdir()
        (occupied / "x").write_text("x")
        with self.assertRaisesRegex(b.BackupError, "空目录"):
            b.restore_backup(destination, occupied)

    def test_restore_refuses_archive_refs_without_manifest(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(
            self.root, "2026-10", "2026-10-m1.sqlite3"
        )
        add_archive_metadata(db, archive, digest, counts)
        destination = self.work / "out" / "full.sqlite3"
        b.create_backup(self.root, destination)
        shutil.rmtree(b._manifest_dir(destination))
        with self.assertRaisesRegex(b.BackupError, "缺少 manifest"):
            b.restore_backup(destination, self.work / "restored")

    def test_backup_overwrites_existing_destination_atomically(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(self.root, "2026-10", "2026-10-r1.sqlite3")
        add_archive_metadata(db, archive, digest, counts)
        destination = self.work / "out" / "daily.sqlite3"
        b.create_backup(self.root, destination)
        first_manifest = b.manifest_path(destination)
        copied = destination.parent / "archives" / archive.name
        copied_stat = copied.stat()
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO documents VALUES ('second.json','x','2026-12-11','{}')")
        conn.commit()
        conn.close()
        b.create_backup(self.root, destination)
        with sqlite3.connect(destination) as check:
            self.assertIsNotNone(
                check.execute(
                    "SELECT 1 FROM documents WHERE document_key='second.json'"
                ).fetchone()
            )
        self.assertNotEqual(b.manifest_path(destination), first_manifest)
        self.assertEqual(sha256(copied), digest)
        self.assertEqual(copied.stat().st_ino, copied_stat.st_ino)
        self.assertEqual(copied.stat().st_mtime_ns, copied_stat.st_mtime_ns)

    # -- inventory / rotation ---------------------------------------------

    def _dailies(self, days, *, valid=True):
        folder = self.root / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for day in days:
            path = folder / f"{day}.sqlite3"
            if valid:
                make_trading_db(path)
            else:
                path.write_bytes(b"not-a-sqlite-database")
            paths.append(path)
        return paths

    def test_invalid_keep_values_rejected(self):
        make_source(self.root)
        for value in (True, False, 0, -1, 1.5, "3"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    b.backup_inventory(self.root, keep_daily=value)
                with self.assertRaises(ValueError):
                    b.apply_rotation(self.root, keep_release=value)
                with self.assertRaises(ValueError):
                    b.apply_rotation(self.root, keep_total=value)
        # 混传全局总量与旧分类参数必须拒绝，避免两种语义互相覆盖。
        with self.assertRaises(ValueError):
            b.backup_inventory(self.root, keep_total=2, keep_daily=1)
        with self.assertRaises(ValueError):
            b.apply_rotation(self.root, keep_total=2, keep_release=1)
        self.assertEqual(b.validate_keep(3), 3)

    def test_rotation_preview_and_apply_are_exact(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"])
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        self.assertTrue(preview["sufficient"])
        self.assertEqual(
            preview["delete"], ["2026-12-01.sqlite3", "2026-12-02.sqlite3"]
        )
        report = b.apply_rotation(
            self.root, keep_daily=3, keep_release=3, expected_plan=preview
        )
        self.assertEqual(
            report["deleted"], ["2026-12-01.sqlite3", "2026-12-02.sqlite3"]
        )
        self.assertEqual(
            sorted(path.name for path in (self.root / "backups").glob("*.sqlite3")),
            ["2026-12-03.sqlite3", "2026-12-04.sqlite3", "2026-12-05.sqlite3"],
        )
        again = b.apply_rotation(self.root, keep_daily=3, keep_release=3)
        self.assertEqual(again["deleted"], [])

    def test_rotation_protects_unknown_links_directories_and_archives(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        backups = self.root / "backups"
        (backups / "post-migration.sqlite3").write_bytes(b"migration")
        (backups / "release-20261201T120000.sqlite3.bak").write_bytes(b"unknown")
        (backups / "2026-12-09.sqlite3").mkdir()
        target = backups / "2026-12-10-target.sqlite3"
        make_trading_db(target)
        (backups / "2026-12-10.sqlite3").symlink_to(target)
        archive_dir = self.root / "archives"
        archive_dir.mkdir()
        shared = archive_dir / "2026-10-shared.sqlite3"
        shared.write_bytes(b"archive-bytes")
        shared_hash = sha256(shared)

        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        self.assertEqual(preview["delete"], ["2026-12-01.sqlite3"])
        for name in (
            "post-migration.sqlite3",
            "release-20261201T120000.sqlite3.bak",
            "2026-12-09.sqlite3",
            "2026-12-10.sqlite3",
        ):
            self.assertIn(name, preview["protected"])
        b.apply_rotation(self.root, keep_daily=3, keep_release=3, expected_plan=preview)
        for name in (
            "post-migration.sqlite3",
            "release-20261201T120000.sqlite3.bak",
            "2026-12-09.sqlite3",
            "2026-12-10.sqlite3",
        ):
            self.assertTrue(os.path.lexists(backups / name))
        self.assertTrue(shared.is_file())
        self.assertEqual(sha256(shared), shared_hash)

    def test_rotation_keeps_shared_backup_archive_copies(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(self.root, "2026-10", "2026-10-z1.sqlite3")
        add_archive_metadata(db, archive, digest, counts)
        folder = self.root / "backups"
        b.create_backup(self.root, folder / "2026-12-01.sqlite3")
        copied = folder / "archives" / archive.name
        manifests = folder / "2026-12-01.sqlite3.manifests"
        self.assertTrue(copied.is_file())
        self.assertTrue(manifests.is_dir())
        for day in ("2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"):
            make_trading_db(folder / f"{day}.sqlite3")
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        self.assertEqual(
            preview["delete"], ["2026-12-01.sqlite3", "2026-12-02.sqlite3"]
        )
        self.assertIn("archives", preview["protected"])
        b.apply_rotation(self.root, keep_daily=3, keep_release=3, expected_plan=preview)
        self.assertTrue(copied.is_file())
        self.assertEqual(sha256(copied), digest)
        self.assertFalse(manifests.exists())

    def test_rotation_release_names_and_safe_suffix(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        names = [
            "release-20261201T120000.sqlite3",
            "release-20261202T120000-abc.sqlite3",
            "release-20261203T120000_x1.sqlite3",
            "release-20261204T120000.sqlite3.bak",
        ]
        for name in names:
            make_trading_db(folder / name)
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=2)
        self.assertEqual(preview["delete"], ["release-20261201T120000.sqlite3"])
        self.assertIn("release-20261204T120000.sqlite3.bak", preview["protected"])
        report = b.apply_rotation(
            self.root, keep_daily=3, keep_release=2, expected_plan=preview
        )
        self.assertEqual(report["deleted"], ["release-20261201T120000.sqlite3"])

    def test_insufficient_valid_copies_never_deletes(self):
        self._dailies(["2026-12-01", "2026-12-02"])
        corrupt = self.root / "backups" / "2026-12-03.sqlite3"
        corrupt.write_bytes(b"corrupt")
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        self.assertFalse(preview["sufficient"])
        self.assertEqual(preview["delete"], [])
        self.assertIn("2026-12-03.sqlite3", preview["errors"])
        report = b.apply_rotation(self.root, keep_daily=3, keep_release=3)
        self.assertEqual(report["deleted"], [])
        self.assertFalse(report["sufficient"])
        for name in ("2026-12-01.sqlite3", "2026-12-02.sqlite3", "2026-12-03.sqlite3"):
            self.assertTrue((self.root / "backups" / name).is_file())

    def test_corrupt_backup_never_deleted_to_pad_retention(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        corrupt = self.root / "backups" / "2026-12-05.sqlite3"
        corrupt.write_bytes(b"corrupt")
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        self.assertTrue(preview["sufficient"])
        self.assertEqual(preview["delete"], ["2026-12-01.sqlite3"])
        self.assertIn("2026-12-05.sqlite3", preview["errors"])
        b.apply_rotation(self.root, keep_daily=3, keep_release=3, expected_plan=preview)
        self.assertTrue(corrupt.is_file())

    def test_underfilled_release_group_does_not_block_daily_rotation(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        folder = self.root / "backups"
        release = make_trading_db(folder / "release-20261201T120000.sqlite3")
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        # 顶层 sufficient 只表示汇总状态；daily 组仍独立轮换。
        self.assertFalse(preview["sufficient"])
        self.assertTrue(preview["categories"]["daily"]["sufficient"])
        self.assertEqual(preview["categories"]["daily"]["available"], 4)
        self.assertEqual(preview["categories"]["daily"]["delete_count"], 1)
        self.assertFalse(preview["categories"]["release"]["sufficient"])
        self.assertEqual(preview["categories"]["release"]["shortfall"], 2)
        self.assertEqual(preview["delete"], ["2026-12-01.sqlite3"])
        report = b.apply_rotation(
            self.root, keep_daily=3, keep_release=3, expected_plan=preview
        )
        self.assertEqual(report["deleted"], ["2026-12-01.sqlite3"])
        self.assertTrue(release.is_file())
        self.assertEqual(
            sorted(p.name for p in folder.glob("2026-??-??.sqlite3")),
            ["2026-12-02.sqlite3", "2026-12-03.sqlite3", "2026-12-04.sqlite3"],
        )

    def test_underfilled_daily_does_not_block_release_rotation(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        daily = make_trading_db(folder / "2026-12-01.sqlite3")
        releases = [
            "release-20261201T120000.sqlite3",
            "release-20261202T120000.sqlite3",
            "release-20261203T120000.sqlite3",
            "release-20261204T120000.sqlite3",
        ]
        for name in releases:
            make_trading_db(folder / name)
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        self.assertFalse(preview["sufficient"])
        self.assertFalse(preview["categories"]["daily"]["sufficient"])
        self.assertTrue(preview["categories"]["release"]["sufficient"])
        self.assertEqual(preview["categories"]["release"]["delete_count"], 1)
        self.assertEqual(preview["delete"], [releases[0]])
        report = b.apply_rotation(
            self.root, keep_daily=3, keep_release=3, expected_plan=preview
        )
        self.assertEqual(report["deleted"], [releases[0]])
        self.assertTrue(daily.is_file())
        for name in releases[1:]:
            self.assertTrue((folder / name).is_file())

    def test_broken_release_group_does_not_affect_daily_or_complete_release(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        for day in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"):
            make_trading_db(folder / f"{day}.sqlite3")

        plain = make_source(self.work / "release-plain")
        complete_release = folder / "release-20261201T120000.sqlite3"
        b.create_backup(plain, complete_release)

        broken_runtime = self.work / "release-broken"
        make_source(broken_runtime)
        archive, digest, counts = make_archive(
            broken_runtime, "2026-10", "2026-10-broken.sqlite3"
        )
        add_archive_metadata(
            broken_runtime / "trading.sqlite3", archive, digest, counts
        )
        broken_release = folder / "release-20261202T120000.sqlite3"
        b.create_backup(broken_runtime, broken_release)
        (folder / "archives" / archive.name).unlink()

        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=1)
        self.assertIn(broken_release.name, preview["errors"])
        self.assertTrue(preview["categories"]["daily"]["sufficient"])
        self.assertTrue(preview["categories"]["release"]["sufficient"])
        self.assertEqual(preview["categories"]["release"]["available"], 1)
        self.assertEqual(preview["categories"]["release"]["delete_count"], 0)
        self.assertEqual(preview["delete"], ["2026-12-01.sqlite3"])

        report = b.apply_rotation(
            self.root, keep_daily=3, keep_release=1, expected_plan=preview
        )
        self.assertEqual(report["deleted"], ["2026-12-01.sqlite3"])
        self.assertTrue(complete_release.is_file())
        self.assertTrue(broken_release.is_file())

    def test_backup_with_sidecar_is_error_and_never_deleted(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        sidecar_backup = self.root / "backups" / "2026-12-05.sqlite3"
        make_trading_db(sidecar_backup)
        Path(str(sidecar_backup) + "-wal").write_bytes(b"pending")
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        self.assertTrue(preview["sufficient"])
        self.assertEqual(preview["delete"], ["2026-12-01.sqlite3"])
        self.assertIn("2026-12-05.sqlite3", preview["errors"])
        b.apply_rotation(self.root, keep_daily=3, keep_release=3, expected_plan=preview)
        self.assertTrue(sidecar_backup.is_file())
        self.assertTrue(Path(str(sidecar_backup) + "-wal").is_file())

    def test_apply_rejects_changed_candidate(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        candidate = self.root / "backups" / "2026-12-01.sqlite3"
        with open(candidate, "ab") as handle:
            handle.write(b"changed")
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root, keep_daily=3, keep_release=3, expected_plan=preview
            )
        self.assertTrue(candidate.is_file())
        self.assertTrue((self.root / "backups" / "2026-12-02.sqlite3").is_file())

    def test_apply_rejects_corrupt_retained_copy(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        retained = self.root / "backups" / "2026-12-04.sqlite3"
        retained.write_bytes(b"corrupt-after-preview")
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root, keep_daily=3, keep_release=3, expected_plan=preview
            )
        self.assertTrue((self.root / "backups" / "2026-12-01.sqlite3").is_file())
        self.assertTrue((self.root / "backups" / "2026-12-02.sqlite3").is_file())

    def test_apply_rejects_changed_retained_stat(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        retained = self.root / "backups" / "2026-12-04.sqlite3"
        stat_before = retained.stat()
        os.utime(
            retained,
            ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000),
        )
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root, keep_daily=3, keep_release=3, expected_plan=preview
            )
        self.assertTrue(retained.is_file())
        self.assertTrue((self.root / "backups" / "2026-12-01.sqlite3").is_file())

    def test_apply_rejects_tampered_expected_plan(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root,
                keep_daily=3,
                keep_release=3,
                expected_plan={"delete": [{"name": "2026-12-03.sqlite3"}]},
            )
        self.assertEqual(
            len(list((self.root / "backups").glob("*.sqlite3"))), 4
        )

    # -- lock --------------------------------------------------------------

    def test_maintenance_lock_mutual_exclusion_and_reentrancy(self):
        make_source(self.root)
        results = []
        with b.maintenance_lock(self.root):
            with b.maintenance_lock(self.root):
                pass
            lock_file = self.root / b.LOCK_NAME
            self.assertTrue(lock_file.is_file())
            self.assertEqual(stat.S_IMODE(lock_file.stat().st_mode), 0o600)

            def contender():
                try:
                    with b.maintenance_lock(self.root):
                        results.append("acquired")
                except b.MaintenanceBusy:
                    results.append("busy")

            thread = threading.Thread(target=contender)
            thread.start()
            thread.join(5)
            self.assertEqual(results, ["busy"])
            # Same-thread reentrancy also applies to public maintenance APIs.
            b.backup_inventory(self.root)

        def after_release():
            try:
                with b.maintenance_lock(self.root):
                    results.append("acquired")
            except b.MaintenanceBusy:
                results.append("busy")

        thread = threading.Thread(target=after_release)
        thread.start()
        thread.join(5)
        self.assertIn("acquired", results)

    def test_create_backup_is_reentrant_under_maintenance_lock(self):
        make_source(self.root)
        with b.maintenance_lock(self.root):
            b.create_backup(self.root, self.work / "out" / "inside-lock.sqlite3")
        self.assertTrue((self.work / "out" / "inside-lock.sqlite3").is_file())

    # -- capacity ----------------------------------------------------------

    def test_capacity_status_missing_database_is_not_created(self):
        self.root.mkdir(parents=True)
        with self.assertRaisesRegex(b.BackupError, "拒绝创建"):
            b.capacity_status(self.root)
        self.assertFalse((self.root / "trading.sqlite3").exists())

    def test_capacity_status_reports_sizes_and_alerts(self):
        self.root.mkdir(parents=True)
        db = make_db(self.root / "trading.sqlite3", wal=False, rows=200)
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE payload")
        conn.commit()
        conn.close()
        backups = self.root / "backups"
        backups.mkdir()
        (backups / "x.bin").write_bytes(b"x" * 1000)
        archives = self.root / "archives"
        archives.mkdir()
        (archives / "a.bin").write_bytes(b"a" * 2000)
        before = sorted(p.name for p in self.root.iterdir())
        status = b.capacity_status(self.root, reserve_bytes=1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)
        self.assertGreater(status["page_count"], 0)
        self.assertGreater(status["freelist_count"], 0)
        self.assertEqual(status["size_bytes"], db.stat().st_size)
        self.assertGreaterEqual(status["backups_bytes"], 1000)
        self.assertGreaterEqual(status["archives_bytes"], 2000)
        self.assertEqual(status["reserve_bytes"], 1)
        self.assertIn("freelist_ratio_high", status["alerts"])

        class Usage:
            total = 10 << 30
            used = 1 << 30
            free = 0

        with patch.object(b, "_disk_usage", return_value=Usage):
            low = b.capacity_status(self.root, reserve_bytes=1 << 30)
        self.assertIn("disk_free_below_reserve", low["alerts"])
        self.assertIn("database_near_disk_limit", low["alerts"])

    def test_capacity_budget_helper(self):
        make_source(self.root)
        with patch.object(b, "_disk_usage", return_value=type("U", (), {"total": 10, "used": 1, "free": 100})()):
            self.assertTrue(b.capacity_budget(self.root, 50, reserve_bytes=50)["ok"])
            self.assertFalse(b.capacity_budget(self.root, 60, reserve_bytes=50)["ok"])
            with self.assertRaisesRegex(b.BackupError, "磁盘可用空间不足"):
                b.ensure_capacity_budget(self.root, 60, reserve_bytes=50)
        for value in (True, -1, 1.5, "1"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    b.capacity_budget(self.root, value)

    def test_inventory_without_backups_directory_is_empty_and_read_only(self):
        make_source(self.root)
        preview = b.backup_inventory(self.root)
        self.assertEqual(preview["entries"], [])
        self.assertEqual(preview["delete"], [])
        self.assertTrue(preview["sufficient"])
        self.assertFalse((self.root / "backups").exists())

    # -- global (total) retention -----------------------------------------

    def _stamp(self, path, seconds):
        stamp = seconds * 10**9
        os.utime(path, ns=(stamp, stamp))
        return path

    def test_global_total_retention_keeps_newest_across_daily_and_release(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        names = [
            "2026-12-01.sqlite3",
            "2026-12-02.sqlite3",
            "release-20261203T120000.sqlite3",
        ]
        for index, name in enumerate(names):
            self._stamp(make_trading_db(folder / name), 1_700_000_000 + index)
        preview = b.backup_inventory(self.root)
        self.assertEqual(preview["policy"], "global")
        self.assertEqual(preview["mode"], "total")
        self.assertEqual(preview["keep_total"], 1)
        self.assertEqual(preview["categories"]["total"]["keep"], 1)
        self.assertEqual(preview["retained"], [names[2]])
        self.assertEqual(preview["delete"], names[:2])
        report = b.apply_rotation(self.root, expected_plan=preview)
        self.assertEqual(report["policy"], "global")
        self.assertEqual(report["deleted"], names[:2])
        self.assertEqual(
            sorted(path.name for path in folder.glob("*.sqlite3")), [names[2]]
        )

    def test_global_keep_total_selects_newest_n_by_mtime(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        names = [f"2026-12-0{day}.sqlite3" for day in range(1, 5)]
        for index, name in enumerate(names):
            self._stamp(make_trading_db(folder / name), 1_700_000_000 + index)
        preview = b.backup_inventory(self.root, keep_total=2)
        self.assertEqual(preview["mode"], "total")
        self.assertEqual(preview["keep_total"], 2)
        self.assertEqual(sorted(preview["retained"]), names[2:])
        self.assertEqual(preview["delete"], names[:2])
        b.apply_rotation(self.root, keep_total=2, expected_plan=preview)
        self.assertEqual(sorted(path.name for path in folder.glob("*.sqlite3")), names[2:])

    def test_global_retention_fails_closed_when_newest_is_invalid(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        older = self._stamp(make_trading_db(folder / "2026-12-01.sqlite3"), 1_700_000_000)
        newer = folder / "2026-12-02.sqlite3"
        newer.write_bytes(b"corrupt-newest")
        self._stamp(newer, 1_700_000_100)
        preview = b.backup_inventory(self.root)
        self.assertFalse(preview["sufficient"])
        self.assertEqual(preview["delete"], [])
        self.assertIn(newer.name, preview["errors"])
        report = b.apply_rotation(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(older.is_file())
        self.assertTrue(newer.is_file())

    def test_global_retention_deletes_older_corrupt_without_rescanning(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        corrupt = folder / "2026-12-01.sqlite3"
        corrupt.write_bytes(b"corrupt-old")
        self._stamp(corrupt, 1_700_000_000)
        newest = self._stamp(
            make_trading_db(folder / "2026-12-02.sqlite3"), 1_700_000_100
        )
        real = b._check_backup_file
        calls = []

        def spy(path):
            calls.append(Path(path).name)
            return real(path)

        with patch.object(b, "_check_backup_file", side_effect=spy):
            preview = b.backup_inventory(self.root)
        # 只有最新保留副本被完整校验，旧损坏副本不再被读取。
        self.assertEqual(calls, [newest.name])
        self.assertTrue(preview["sufficient"])
        self.assertEqual(preview["delete"], [corrupt.name])

        calls.clear()
        with patch.object(b, "_check_backup_file", side_effect=spy):
            report = b.apply_rotation(self.root, expected_plan=preview)
        # apply 在锁内生成的 inventory 已校验保留副本，后续不再重复全库扫描。
        self.assertEqual(calls, [newest.name])
        self.assertEqual(report["deleted"], [corrupt.name])
        self.assertFalse(corrupt.exists())
        self.assertTrue(newest.is_file())

    def test_global_and_category_plans_cannot_be_mixed(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        category = b.backup_inventory(self.root, keep_daily=1, keep_release=1)
        self.assertEqual(category["mode"], "category")
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(self.root, expected_plan=category)
        global_plan = b.backup_inventory(self.root)
        self.assertEqual(global_plan["mode"], "total")
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root,
                keep_daily=1,
                keep_release=1,
                expected_plan=global_plan,
            )
        self.assertEqual(len(list((self.root / "backups").glob("*.sqlite3"))), 4)

    def test_global_retention_protects_unknown_links_and_directories(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        self._stamp(
            make_trading_db(folder / "2026-12-01.sqlite3"), 1_700_000_000
        )
        self._stamp(
            make_trading_db(folder / "2026-12-02.sqlite3"), 1_700_000_100
        )
        (folder / "post-migration.sqlite3").write_bytes(b"migration")
        (folder / "2026-12-09.sqlite3").mkdir()
        target = make_trading_db(folder / "2026-12-10-target.sqlite3")
        (folder / "2026-12-10.sqlite3").symlink_to(target)
        preview = b.backup_inventory(self.root)
        self.assertEqual(preview["delete"], ["2026-12-01.sqlite3"])
        for name in (
            "post-migration.sqlite3",
            "2026-12-09.sqlite3",
            "2026-12-10.sqlite3",
        ):
            self.assertIn(name, preview["protected"])
        b.apply_rotation(self.root, expected_plan=preview)
        for name in (
            "post-migration.sqlite3",
            "2026-12-09.sqlite3",
            "2026-12-10.sqlite3",
        ):
            self.assertTrue(os.path.lexists(folder / name))

    # -- initialization / catalog / legacy whitelist -----------------------

    def test_uninitialized_sqlite_is_not_recoverable(self):
        plain = self.work / "plain"
        plain.mkdir()
        db = make_db(plain / "trading.sqlite3", wal=False)
        with self.assertRaisesRegex(b.BackupError, "交易库"):
            b.create_backup(plain, self.work / "plain-backup.sqlite3")
        with self.assertRaises(b.BackupError):
            b.restore_backup(db, self.work / "plain-restored")
        self.assertFalse((self.work / "plain-restored").exists())

        folder = self.root / "backups"
        folder.mkdir(parents=True)
        make_db(folder / "2026-12-01.sqlite3", wal=False)
        preview = b.backup_inventory(self.root, keep_daily=1, keep_release=1)
        self.assertIn("2026-12-01.sqlite3", preview["errors"])
        self.assertEqual(preview["delete"], [])

    def test_like_prefix_does_not_match_other_underscore_keys(self):
        db = make_source(self.root)
        archive, digest, counts = make_archive(
            self.root, "2026-10", "2026-10-like.sqlite3"
        )
        payload = {
            "month": "2026-10",
            "path": f"archives/{archive.name}",
            "sha256": digest,
            "counts": counts,
        }
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO db_metadata VALUES (?,?)",
            ("historyXarchive:2026-10", json.dumps(payload)),
        )
        conn.commit()
        conn.close()
        destination = self.work / "out" / "like.sqlite3"
        b.create_backup(self.root, destination)
        manifest = json.loads(b.manifest_path(destination).read_text())
        self.assertEqual(manifest["archives"], [])

    def test_rotation_rejects_backup_with_missing_or_corrupt_month(self):
        for index, mutation in enumerate(("missing", "corrupt")):
            with self.subTest(mutation=mutation):
                root = self.work / f"refs-{index}"
                folder = root / "backups"
                plain = make_source(self.work / f"plain-{index}")
                b.create_backup(plain, folder / "2026-12-01.sqlite3")
                make_source(root)
                archive, digest, counts = make_archive(
                    root, "2026-10", f"2026-10-{mutation}.sqlite3"
                )
                add_archive_metadata(
                    root / "trading.sqlite3", archive, digest, counts
                )
                b.create_backup(root, folder / "2026-12-02.sqlite3")
                copy = folder / "archives" / archive.name
                if mutation == "missing":
                    copy.unlink()
                else:
                    copy.write_bytes(copy.read_bytes() + b"corruption")
                preview = b.backup_inventory(root, keep_daily=1, keep_release=3)
                self.assertIn("2026-12-02.sqlite3", preview["errors"])
                self.assertEqual(preview["delete"], [])
                report = b.apply_rotation(
                    root, keep_daily=1, keep_release=3, expected_plan=preview
                )
                self.assertEqual(report["deleted"], [])
                self.assertTrue((folder / "2026-12-01.sqlite3").is_file())

    def test_legacy_release_whitelist_rotation_by_mtime(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        names = [
            "pre-20261112-100000.sqlite3",
            "pre-20261113-231117.sqlite3",
            "pre-trade-logic-v1.sqlite3",
        ]
        for index, name in enumerate(names):
            path = make_trading_db(folder / name)
            stamp = (1_700_000_000 + index * 1000) * 10**9
            os.utime(path, ns=(stamp, stamp))

        plain = b.backup_inventory(self.root, keep_daily=3, keep_release=2)
        self.assertEqual(plain["delete"], [])
        for name in names:
            self.assertIn(name, plain["protected"])

        preview = b.backup_inventory(
            self.root,
            keep_daily=3,
            keep_release=2,
            legacy_release_names=names,
        )
        self.assertTrue(preview["sufficient"])
        self.assertEqual(preview["plan"]["legacy_release_names"], sorted(names))
        self.assertEqual(preview["delete"], [names[0]])
        report = b.apply_rotation(
            self.root,
            keep_daily=3,
            keep_release=2,
            expected_plan=preview,
            legacy_release_names=names,
        )
        self.assertEqual(report["deleted"], [names[0]])
        self.assertTrue((folder / names[1]).is_file())
        self.assertTrue((folder / names[2]).is_file())

    def test_legacy_release_whitelist_is_strict(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        first = make_trading_db(folder / "pre-20261113-231117.sqlite3")
        second = make_trading_db(folder / "pre-trade-logic-v1.sqlite3")
        names = [first.name, second.name]
        preview = b.backup_inventory(
            self.root, keep_daily=3, keep_release=1, legacy_release_names=names
        )
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root,
                keep_daily=3,
                keep_release=1,
                expected_plan=preview,
                legacy_release_names=[second.name],
            )
        self.assertTrue(first.is_file())
        self.assertTrue(second.is_file())

        for bad in ("../x.sqlite3", "dir/x.sqlite3", "/abs.sqlite3", "..", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    b.backup_inventory(
                        self.root, legacy_release_names=[bad]
                    )

        link = folder / "pre-link.sqlite3"
        link.symlink_to(first)
        linked = b.backup_inventory(
            self.root, keep_release=1, legacy_release_names=[link.name]
        )
        self.assertIn(link.name, linked["errors"])
        self.assertFalse(linked["sufficient"])
        self.assertEqual(linked["delete"], [])

        missing = b.backup_inventory(
            self.root, keep_release=1, legacy_release_names=["pre-missing.sqlite3"]
        )
        self.assertIn("pre-missing.sqlite3", missing["errors"])
        self.assertFalse(missing["sufficient"])

    def test_expected_plan_validates_runtime_and_keep(self):
        self._dailies(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
        preview = b.backup_inventory(self.root, keep_daily=3, keep_release=3)
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root, keep_daily=2, keep_release=3, expected_plan=preview
            )
        moved = dict(preview)
        moved["runtime"] = str(self.work / "other-runtime")
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root, keep_daily=3, keep_release=3, expected_plan=moved
            )
        self.assertEqual(
            len(list((self.root / "backups").glob("*.sqlite3"))), 4
        )

    def test_lock_error_path_closes_fd_once_and_recovers(self):
        make_source(self.root)
        with patch.object(b.fcntl, "flock", side_effect=BlockingIOError):
            with self.assertRaises(b.MaintenanceBusy):
                with b.maintenance_lock(self.root):
                    pass
        with b.maintenance_lock(self.root):
            pass

    # -- persisted legacy release allowlist --------------------------------

    def _legacy(self, name, stamp):
        path = make_trading_db(self.root / "backups" / name)
        os.utime(path, ns=(stamp, stamp))
        return path

    def _allowlist_payload(self):
        path = b.allowlist_path(self.root)
        return json.loads(path.read_text())

    def test_preview_never_writes_allowlist(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        names = ["pre-20261112-100000.sqlite3", "pre-trade-logic-v1.sqlite3"]
        for index, name in enumerate(names):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        b.backup_inventory(self.root, legacy_release_names=names)
        b.backup_inventory(self.root)
        self.assertFalse(b.allowlist_path(self.root).exists())

    def test_first_explicit_apply_registers_allowlist(self):
        names = [
            "pre-20261112-100000.sqlite3",
            "pre-20261113-231117.sqlite3",
            "pre-trade-logic-v1.sqlite3",
        ]
        for index, name in enumerate(names):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        preview = b.backup_inventory(
            self.root, keep_release=3, legacy_release_names=names
        )
        self.assertEqual(preview["delete"], [])
        report = b.apply_rotation(
            self.root,
            keep_release=3,
            expected_plan=preview,
            legacy_release_names=names,
        )
        self.assertEqual(report["deleted"], [])
        config = b.allowlist_path(self.root)
        self.assertTrue(config.is_file())
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        payload = self._allowlist_payload()
        self.assertEqual(payload, {"version": 1, "names": sorted(names)})

    def test_pair_of_processes_read_registered_allowlist(self):
        names = ["pre-20261112-100000.sqlite3", "pre-trade-logic-v1.sqlite3"]
        for index, name in enumerate(names):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        preview = b.backup_inventory(
            self.root, keep_release=2, legacy_release_names=names
        )
        b.apply_rotation(
            self.root,
            keep_release=2,
            expected_plan=preview,
            legacy_release_names=names,
        )
        root = Path(__file__).resolve().parents[3]
        script = (
            "import json,sys;"
            "from modules.etf_workspace.storage import backup;"
            "print(json.dumps(backup.backup_inventory(sys.argv[1])))"
        )
        for _ in range(2):
            result = subprocess.run(
                [sys.executable, "-c", script, str(self.root)],
                cwd=str(root),
                check=True,
                text=True,
                capture_output=True,
            )
            payload = json.loads(result.stdout)
            self.assertEqual(
                payload["legacy_release_names"], sorted(names)
            )
            self.assertEqual(payload["protected"], [])
        self.assertTrue(b.allowlist_path(self.root).is_file())

    def test_new_standard_releases_gradually_rotate_registered_legacy(self):
        base = 1_700_000_000 * 10**9
        legacy = [
            "pre-20261112-100000.sqlite3",
            "pre-20261113-231117.sqlite3",
            "pre-trade-logic-v1.sqlite3",
        ]
        for index, name in enumerate(legacy):
            self._legacy(name, base + index * 10**9)
        preview = b.backup_inventory(
            self.root, keep_release=3, legacy_release_names=legacy
        )
        b.apply_rotation(
            self.root,
            keep_release=3,
            expected_plan=preview,
            legacy_release_names=legacy,
        )

        folder = self.root / "backups"
        remaining_legacy = list(legacy)
        for index in range(1, 4):
            release = f"release-202612{index:02d}T120000.sqlite3"
            path = make_trading_db(folder / release)
            stamp = base + (100 + index) * 10**9
            os.utime(path, ns=(stamp, stamp))
            preview = b.backup_inventory(self.root, keep_release=3)
            self.assertEqual(
                preview["categories"]["release"]["available"], 4
            )
            self.assertEqual(preview["delete"], [remaining_legacy[0]])
            b.apply_rotation(
                self.root, keep_release=3, expected_plan=preview
            )
            remaining_legacy.pop(0)
            if remaining_legacy:
                self.assertEqual(
                    self._allowlist_payload()["names"],
                    sorted(remaining_legacy),
                )
            else:
                self.assertFalse(b.allowlist_path(self.root).exists())

        final = b.backup_inventory(self.root, keep_release=3)
        self.assertEqual(final["errors"], [])
        self.assertEqual(len(final["retained"]), 3)
        self.assertFalse(
            any(name.startswith("pre-") for name in final["retained"])
        )

    def test_corrupt_or_symlink_allowlist_fails_closed(self):
        folder = self.root / "backups"
        folder.mkdir(parents=True)
        self._legacy("pre-a.sqlite3", 1_700_000_000 * 10**9)
        config = b.allowlist_path(self.root)
        cases = [
            ("{not json", "损坏"),
            (json.dumps({"version": 99, "names": []}), "版本"),
            (json.dumps({"version": 1, "names": ["../escape.sqlite3"]}), "非法"),
            (json.dumps({"version": 1, "names": "not-a-list"}), "非法"),
        ]
        for payload, message in cases:
            with self.subTest(payload=payload):
                if config.is_symlink() or config.exists():
                    config.unlink()
                config.write_text(payload)
                with self.assertRaisesRegex(b.BackupError, message):
                    b.backup_inventory(self.root)
                with self.assertRaises(b.BackupError):
                    b.apply_rotation(self.root)

        target = self.work / "allowlist-target.json"
        target.write_text(json.dumps({"version": 1, "names": []}))
        config.unlink()
        config.symlink_to(target)
        with self.assertRaisesRegex(b.BackupError, "符号链接"):
            b.backup_inventory(self.root)
        config.unlink()
        config.mkdir()
        with self.assertRaisesRegex(b.BackupError, "不是普通文件"):
            b.backup_inventory(self.root)

    def test_allowlist_write_failure_does_not_delete(self):
        names = [
            "pre-20261112-100000.sqlite3",
            "pre-20261113-231117.sqlite3",
            "pre-trade-logic-v1.sqlite3",
            "pre-extra.sqlite3",
        ]
        for index, name in enumerate(names):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        preview = b.backup_inventory(
            self.root, keep_release=3, legacy_release_names=names
        )
        self.assertEqual(len(preview["delete"]), 1)
        with patch.object(
            b, "_write_allowlist", side_effect=b.BackupError("injected")
        ):
            with self.assertRaises(b.BackupError):
                b.apply_rotation(
                    self.root,
                    keep_release=3,
                    expected_plan=preview,
                    legacy_release_names=names,
                )
        for name in names:
            self.assertTrue((self.root / "backups" / name).is_file())
        self.assertFalse(b.allowlist_path(self.root).exists())

    def test_old_plan_rejected_after_registered_allowlist_changes(self):
        names = [
            "pre-20261112-100000.sqlite3",
            "pre-20261113-231117.sqlite3",
            "pre-trade-logic-v1.sqlite3",
        ]
        for index, name in enumerate(names):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        preview = b.backup_inventory(
            self.root, keep_release=3, legacy_release_names=names
        )
        b.apply_rotation(
            self.root,
            keep_release=3,
            expected_plan=preview,
            legacy_release_names=names,
        )
        old_plan = b.backup_inventory(self.root, keep_release=3)
        b._write_allowlist(self.root, names[:2])
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.root, keep_release=3, expected_plan=old_plan
            )
        for name in names:
            self.assertTrue((self.root / "backups" / name).is_file())

    def test_explicit_missing_item_reported_but_not_registered(self):
        existing = ["pre-a.sqlite3", "pre-b.sqlite3"]
        for index, name in enumerate(existing):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        explicit = [*existing, "pre-missing.sqlite3"]
        preview = b.backup_inventory(
            self.root, keep_release=2, legacy_release_names=explicit
        )
        self.assertIn("pre-missing.sqlite3", preview["errors"])
        b.apply_rotation(
            self.root,
            keep_release=2,
            expected_plan=preview,
            legacy_release_names=explicit,
        )
        self.assertEqual(
            self._allowlist_payload()["names"], sorted(existing)
        )
        again = b.backup_inventory(self.root, keep_release=2)
        self.assertNotIn("pre-missing.sqlite3", again["errors"])

    def test_empty_explicit_list_clears_registration(self):
        names = ["pre-a.sqlite3", "pre-b.sqlite3"]
        for index, name in enumerate(names):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        preview = b.backup_inventory(
            self.root, keep_release=2, legacy_release_names=names
        )
        b.apply_rotation(
            self.root,
            keep_release=2,
            expected_plan=preview,
            legacy_release_names=names,
        )
        self.assertTrue(b.allowlist_path(self.root).is_file())
        clear = b.backup_inventory(
            self.root, keep_release=2, legacy_release_names=[]
        )
        b.apply_rotation(
            self.root,
            keep_release=2,
            expected_plan=clear,
            legacy_release_names=[],
        )
        self.assertFalse(b.allowlist_path(self.root).exists())

    def test_delete_failure_rolls_back_allowlist_registration(self):
        names = [
            "pre-a.sqlite3",
            "pre-b.sqlite3",
            "pre-c.sqlite3",
            "pre-d.sqlite3",
        ]
        for index, name in enumerate(names):
            self._legacy(name, (1_700_000_000 + index) * 10**9)
        preview = b.backup_inventory(
            self.root, keep_release=3, legacy_release_names=names
        )
        oldest = preview["delete"][0]
        real_unlink = b.os.unlink

        def maybe_fail(path, *args, **kwargs):
            if Path(path).name == oldest:
                raise OSError("injected unlink failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(b.os, "unlink", side_effect=maybe_fail):
            with self.assertRaises(OSError):
                b.apply_rotation(
                    self.root,
                    keep_release=3,
                    expected_plan=preview,
                    legacy_release_names=names,
                )
        for name in names:
            self.assertTrue((self.root / "backups" / name).is_file())
        self.assertFalse(b.allowlist_path(self.root).exists())


if __name__ == "__main__":
    unittest.main()
