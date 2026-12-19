"""全局保留策略独立验收测试（仅临时库，不联网、不访问生产）。

覆盖范围来自 agents/claude-task.txt 协议：

* backup_inventory/apply_rotation 接受 keep_daily / keep_release / keep_total，
  三者全省略=全局 1；显式 keep_total=N=全局 N；显式任一分类参数=旧分类模式，
  另一分类缺省补 1；总量与分类混用拒绝；bool/0/负数拒绝。
* 全局模式按 mtime 选最新的 N 份，跨日备/发布/显式登记的旧快照统一预算。
* 只对最新保留副本做整库校验；待删旧副本只核对路径/非链接/强指纹。
  最新保留副本坏了整批不删；未知命名、目录、符号链接一律保护；
  旧坏副本只有显式登记才进入删除候选。
* CLI rotate 支持 --keep-total，输出 policy/mode/keep_total，分类参数默认 None。
* expected_plan 严格绑定模式、N、runtime 与保留/删除指纹。

测试使用的契约字段（若实现命名不同，应优先修正实现而不是放宽这些断言）：
全局模式 plan["policy"] == "global"、plan["mode"] == "total"、
plan["keep_total"] == N，plan["keep_daily"] / plan["keep_release"] 为 None；
分类模式 plan["policy"] == plan["mode"] == "category"、plan["keep_total"] 为 None；
顶层结果 / plan 含 "runtime"，plan 含 "retain"/"delete" 指纹列表；
CLI JSON 输出含 "policy"/"mode"/"keep_total"。
"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from modules.etf_workspace.storage import backup as b
from modules.etf_workspace.storage.repository import TradingRepository
from modules.etf_workspace.storage.schema import SCHEMA_VERSION, schema_sql


ROOT = Path(__file__).resolve().parents[3]
ADMIN = ROOT / "modules/etf_workspace/storage_admin.py"
BASE_NS = 1_700_000_000 * 10**9


def sha256(path):
    import hashlib

    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def make_trading_db(path):
    """用真实 schema 写一个可校验的本项目交易库（无归档引用）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(schema_sql())
        conn.execute(
            "INSERT OR REPLACE INTO db_metadata VALUES ('schema_version',?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO db_metadata VALUES ('legacy_import_complete',?)",
            ("2026-12-11T00:00:00+00:00",),
        )
        conn.commit()
    finally:
        conn.close()
    os.chmod(path, 0o600)
    return path


def make_source(runtime):
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    return make_trading_db(runtime / "trading.sqlite3")


def make_archive(runtime, month, name, rows=2):
    archives = Path(runtime) / "archives"
    archives.mkdir(parents=True, exist_ok=True)
    path = archives / name
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE evaluations (evaluation_id TEXT PRIMARY KEY)")
        for index in range(rows):
            conn.execute("INSERT INTO evaluations VALUES (?)", (f"e{index}",))
        conn.commit()
    finally:
        conn.close()
    return path, sha256(path), {"evaluations": rows}


def add_archive_metadata(db, archive, digest, counts, month="2026-10"):
    payload = {
        "month": month,
        "path": f"archives/{Path(archive).name}",
        "sha256": digest,
        "counts": counts,
        "version": 1,
    }
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO db_metadata VALUES (?,?)",
            (f"history_archive:{month}", json.dumps(payload)),
        )
        conn.commit()
    finally:
        conn.close()


def set_stamp(path, ns):
    os.utime(path, ns=(ns, ns))
    return path


class TotalRetentionAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.work = Path(self.temp.name)
        self.runtime = self.work / "runtime"
        self.repo = TradingRepository(self.runtime)
        self.repo.initialize({"version": 1, "plans": []})
        self.backups = self.runtime / "backups"

    def tearDown(self):
        self.temp.cleanup()

    def saved_backup(self, name, *, stamp=None):
        path = Path(self.repo.backup(self.backups / name))
        if stamp is not None:
            set_stamp(path, stamp)
        return path

    def backup_names(self):
        return sorted(p.name for p in self.backups.glob("*.sqlite3"))

    # -- 默认全局保留：日备 + 发布 + 明确登记的旧快照，总共只留 1 ----------

    def test_default_global_keeps_single_newest_across_all_categories(self):
        legacy = "pre-old-snapshot.sqlite3"
        self.saved_backup(legacy, stamp=BASE_NS)
        self.saved_backup("release-20261201T120000.sqlite3", stamp=BASE_NS + 10**9)
        newest = self.saved_backup("2026-12-02.sqlite3", stamp=BASE_NS + 2 * 10**9)

        options = {"legacy_release_names": [legacy]}
        preview = b.backup_inventory(self.runtime, **options)
        self.assertEqual(preview["plan"].get("policy"), "global")
        self.assertEqual(preview["plan"].get("mode"), "total")
        self.assertEqual(preview["plan"].get("keep_total"), 1)
        self.assertIsNone(preview["plan"].get("keep_daily"))
        self.assertIsNone(preview["plan"].get("keep_release"))
        self.assertEqual(preview["retained"], [newest.name])
        self.assertEqual(
            sorted(preview["delete"]),
            sorted([legacy, "release-20261201T120000.sqlite3"]),
        )

        report = b.apply_rotation(self.runtime, expected_plan=preview, **options)
        self.assertEqual(
            sorted(report["deleted"]),
            sorted([legacy, "release-20261201T120000.sqlite3"]),
        )
        self.assertEqual(self.backup_names(), [newest.name])
        self.assertTrue(newest.is_file())

    # -- 连续新日备默认删除旧发布 ----------------------------------------

    def test_consecutive_default_daily_backups_drop_old_release(self):
        release = self.saved_backup(
            "release-20261201T120000.sqlite3", stamp=BASE_NS
        )
        for offset, day in enumerate(("2026-12-01", "2026-12-02", "2026-12-03"), start=1):
            self.repo.daily_backup(day)
            # 每次调用后，全库（跨类别）只应剩一份。
            self.assertEqual(len(self.backup_names()), 1, day)
        self.assertEqual(self.backup_names(), ["2026-12-03.sqlite3"])
        self.assertFalse(release.is_file())

    def test_new_release_replaces_old_daily_under_default(self):
        old = self.saved_backup("2026-12-01.sqlite3", stamp=BASE_NS)
        release = self.saved_backup(
            "release-20261211T160000.sqlite3", stamp=BASE_NS + 10**9
        )
        preview = b.backup_inventory(self.runtime)
        self.assertEqual(preview["retained"], [release.name])
        self.assertEqual(preview["delete"], [old.name])
        b.apply_rotation(self.runtime, expected_plan=preview)
        self.assertTrue(release.is_file())
        self.assertFalse(old.is_file())

    # -- keep_total=N 与非法/混用参数 -------------------------------------

    def test_explicit_keep_total_controls_global_count(self):
        for index in range(3):
            self.saved_backup(
                f"2026-12-0{index + 1}.sqlite3", stamp=BASE_NS + index * 10**9
            )
        preview = b.backup_inventory(self.runtime, keep_total=2)
        self.assertEqual(preview["plan"].get("policy"), "global")
        self.assertEqual(preview["plan"].get("mode"), "total")
        self.assertEqual(preview["plan"].get("keep_total"), 2)
        self.assertEqual(
            sorted(preview["retained"]),
            ["2026-12-02.sqlite3", "2026-12-03.sqlite3"],
        )
        self.assertEqual(preview["delete"], ["2026-12-01.sqlite3"])
        b.apply_rotation(self.runtime, keep_total=2, expected_plan=preview)
        self.assertEqual(
            self.backup_names(), ["2026-12-02.sqlite3", "2026-12-03.sqlite3"]
        )

    def test_invalid_and_mixed_parameters_are_rejected(self):
        for value in (0, -1, True, False, 1.5, "2"):
            with self.subTest(keep_total=value):
                with self.assertRaises(ValueError):
                    b.backup_inventory(self.runtime, keep_total=value)
                with self.assertRaises(ValueError):
                    b.apply_rotation(self.runtime, keep_total=value)

        mixed = (
            {"keep_total": 2, "keep_daily": 1},
            {"keep_total": 2, "keep_release": 1},
            {"keep_total": 2, "keep_daily": 1, "keep_release": 1},
        )
        for options in mixed:
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    b.backup_inventory(self.runtime, **options)
                with self.assertRaises(ValueError):
                    b.apply_rotation(self.runtime, **options)

    # -- 显式分类模式保持旧语义 -------------------------------------------

    def test_explicit_category_mode_preserves_old_semantics(self):
        for index in range(2):
            self.saved_backup(
                f"2026-12-0{index + 1}.sqlite3", stamp=BASE_NS + index * 10**9
            )
        for index in range(2):
            self.saved_backup(
                f"release-2026120{index + 1}T120000.sqlite3",
                stamp=BASE_NS + (10 + index) * 10**9,
            )
        preview = b.backup_inventory(
            self.runtime, keep_daily=1, keep_release=1
        )
        self.assertEqual(preview["plan"].get("policy"), "category")
        self.assertEqual(preview["plan"].get("mode"), "category")
        self.assertIsNone(preview["plan"].get("keep_total"))
        self.assertEqual(preview["plan"].get("keep_daily"), 1)
        self.assertEqual(preview["plan"].get("keep_release"), 1)
        self.assertEqual(len(preview["retained"]), 2)
        self.assertEqual(len(preview["delete"]), 2)
        b.apply_rotation(
            self.runtime, keep_daily=1, keep_release=1, expected_plan=preview
        )
        self.assertEqual(len(self.backup_names()), 2)

        # 只显式给一个分类参数时保持分类模式，另一类缺省补 1。
        follow = b.backup_inventory(self.runtime, keep_daily=1)
        self.assertEqual(follow["plan"].get("policy"), "category")
        self.assertEqual(follow["plan"].get("mode"), "category")
        self.assertEqual(follow["plan"].get("keep_release"), 1)
        self.assertEqual(follow["delete"], [])

    def test_explicit_daily_keep_stays_compatible_with_category_mode(self):
        base = BASE_NS
        self.repo.daily_backup("2026-12-01", keep=2)
        self.repo.daily_backup("2026-12-02", keep=2)
        release = self.saved_backup(
            "release-20261201T120000.sqlite3", stamp=base + 50 * 10**9
        )
        # 显式 keep=2 -> 分类模式 keep_daily=2 / keep_release 补 1，当前全部保留。
        preview = b.backup_inventory(self.runtime, keep_daily=2, keep_release=1)
        self.assertEqual(preview["delete"], [])

        self.repo.daily_backup("2026-12-03", keep=2)
        after = b.backup_inventory(self.runtime, keep_daily=2, keep_release=1)
        # daily_backup 已执行分类轮换；后续预览不应再次列出已删副本。
        self.assertFalse((self.backups / "2026-12-01.sqlite3").exists())
        self.assertEqual(after["delete"], [])
        b.apply_rotation(
            self.runtime,
            keep_daily=2,
            keep_release=1,
            expected_plan=after,
        )
        self.assertTrue(release.is_file())
        self.assertEqual(
            self.backup_names(),
            [
                "2026-12-02.sqlite3",
                "2026-12-03.sqlite3",
                "release-20261201T120000.sqlite3",
            ],
        )

    # -- 安全语义：坏副本、未知、链接、月库引用 ---------------------------

    def test_corrupt_newest_retained_copy_blocks_all_deletions(self):
        older = self.saved_backup("2026-12-01.sqlite3", stamp=BASE_NS)
        middle = self.saved_backup("2026-12-02.sqlite3", stamp=BASE_NS + 10**9)
        newest = self.saved_backup("2026-12-03.sqlite3", stamp=BASE_NS + 2 * 10**9)
        newest.write_bytes(b"not-a-sqlite-database")
        set_stamp(newest, BASE_NS + 2 * 10**9)

        preview = b.backup_inventory(self.runtime)
        self.assertIn(newest.name, preview["errors"])
        self.assertEqual(preview["delete"], [])

        b.apply_rotation(self.runtime, expected_plan=preview)
        for path in (older, middle, newest):
            self.assertTrue(path.is_file(), path.name)

    def test_bad_old_copy_deleted_only_when_explicitly_registered(self):
        newest = self.saved_backup("2026-12-11.sqlite3", stamp=BASE_NS + 2 * 10**9)
        stale = self.backups / "migration-old.sqlite3"
        stale.write_bytes(b"not-a-sqlite-database")
        set_stamp(stale, BASE_NS)

        plain = b.backup_inventory(self.runtime)
        self.assertIn(stale.name, plain["protected"])
        self.assertNotIn(stale.name, plain["delete"])

        options = {"legacy_release_names": [stale.name]}
        preview = b.backup_inventory(self.runtime, **options)
        self.assertIn(stale.name, preview["delete"])
        b.apply_rotation(self.runtime, expected_plan=preview, **options)
        self.assertFalse(stale.is_file())
        self.assertTrue(newest.is_file())

    def test_unknown_and_symlink_entries_are_never_deleted(self):
        newest = self.saved_backup("2026-12-11.sqlite3", stamp=BASE_NS + 3 * 10**9)
        unknown = self.backups / "migration-unknown.sqlite3"
        make_trading_db(unknown)
        set_stamp(unknown, BASE_NS)

        outside = self.work / "outside.sqlite3"
        make_trading_db(outside)
        link = self.backups / "2026-12-01.sqlite3"
        link.symlink_to(outside)

        preview = b.backup_inventory(self.runtime)
        self.assertIn(unknown.name, preview["protected"])
        self.assertIn(link.name, preview["protected"])
        self.assertEqual(preview["delete"], [])
        b.apply_rotation(self.runtime, expected_plan=preview)
        self.assertTrue(unknown.is_file())
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.is_file())
        self.assertTrue(newest.is_file())

    def test_rotation_cleans_stale_temps_and_orphan_metadata(self):
        newest = self.saved_backup("2026-12-11.sqlite3", stamp=BASE_NS + 3 * 10**9)
        stale = self.backups / "2026-12-01.sqlite3.deadbeef.tmp"
        stale.write_bytes(b"stale-temp")
        orphan_manifest = self.backups / "2026-12-01.sqlite3.manifests"
        orphan_manifest.mkdir()
        (orphan_manifest / "manifest.json").write_text("{}")
        orphan_sidecar = self.backups / "2026-12-01.sqlite3-wal"
        orphan_sidecar.write_bytes(b"sidecar")
        unknown_manifest = self.backups / "custom.sqlite3.manifests"
        unknown_manifest.mkdir()
        (unknown_manifest / "manifest.json").write_text("{}")
        unknown_tmp = self.backups / "custom.sqlite3.abc12345.tmp"
        unknown_tmp.write_bytes(b"unknown")

        preview = b.backup_inventory(self.runtime)
        self.assertIn(stale.name, preview["protected"])
        self.assertIn(unknown_manifest.name, preview["protected"])
        report = b.apply_rotation(self.runtime, expected_plan=preview)
        self.assertIn(stale.name, report["cleaned_artifacts"])
        self.assertFalse(stale.exists())
        self.assertFalse(orphan_manifest.exists())
        self.assertFalse(orphan_sidecar.exists())
        self.assertTrue(unknown_manifest.is_dir())
        self.assertTrue(unknown_tmp.exists())
        self.assertTrue(newest.is_file())
        self.assertTrue(b._manifest_dir(newest).is_dir())

    def test_create_backup_cleans_stale_temporary_files_before_backup(self):
        self.backups.mkdir(parents=True, exist_ok=True)
        stale = self.backups / "2026-12-12.sqlite3.deadbeef.tmp"
        stale.write_bytes(b"stale-temp")
        destination = Path(
            b.create_backup(self.runtime / "trading.sqlite3", self.backups / "2026-12-12.sqlite3")
        )
        self.assertTrue(destination.is_file())
        self.assertFalse(stale.exists())

    def test_missing_monthly_archive_reference_blocks_retained_copy(self):
        referenced = self.work / "referenced-runtime"
        make_source(referenced)
        archive, digest, counts = make_archive(
            referenced, "2026-10", "2026-10-a.sqlite3"
        )
        add_archive_metadata(
            referenced / "trading.sqlite3", archive, digest, counts
        )
        backups = referenced / "backups"
        plain = self.work / "plain-runtime"
        make_source(plain)
        older = Path(b.create_backup(plain, backups / "2026-12-01.sqlite3"))
        newer = Path(b.create_backup(referenced, backups / "2026-12-02.sqlite3"))
        set_stamp(older, BASE_NS)
        set_stamp(newer, BASE_NS + 10**9)

        (backups / "archives" / archive.name).unlink()

        preview = b.backup_inventory(referenced)
        self.assertIn(newer.name, preview["errors"])
        self.assertEqual(preview["delete"], [])
        b.apply_rotation(referenced, expected_plan=preview)
        self.assertTrue(newer.is_file())
        self.assertTrue(older.is_file())

    # -- 预览只读 / 配置不注册 --------------------------------------------

    def test_preview_is_read_only_and_does_not_register_allowlist(self):
        self.saved_backup("pre-old.sqlite3", stamp=BASE_NS)
        self.saved_backup("2026-12-02.sqlite3", stamp=BASE_NS + 10**9)
        before = {
            str(p): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in self.runtime.rglob("*")
            if p.is_file()
        }
        preview = b.backup_inventory(
            self.runtime, legacy_release_names=["pre-old.sqlite3"]
        )
        self.assertGreaterEqual(len(preview["delete"]), 1)
        after = {
            str(p): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in self.runtime.rglob("*")
            if p.is_file()
        }
        self.assertEqual(before, after)
        self.assertFalse(b.allowlist_path(self.runtime).exists())

    # -- expected_plan 严格绑定模式/N/runtime/指纹 ------------------------

    def test_expected_plan_bound_to_mode_count_runtime_and_fingerprints(self):
        for index in range(3):
            self.saved_backup(
                f"2026-12-0{index + 1}.sqlite3", stamp=BASE_NS + index * 10**9
            )

        preview = b.backup_inventory(self.runtime, keep_total=2)

        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(self.runtime, keep_total=1, expected_plan=preview)

        category_plan = b.backup_inventory(
            self.runtime, keep_daily=1, keep_release=1
        )
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(
                self.runtime, keep_total=2, expected_plan=category_plan
            )

        moved = dict(preview)
        moved["runtime"] = str(self.work / "another-runtime")
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(self.runtime, keep_total=2, expected_plan=moved)

        swapped = json.loads(json.dumps(preview))
        swapped["plan"]["retain"], swapped["plan"]["delete"] = (
            swapped["plan"]["delete"],
            swapped["plan"]["retain"],
        )
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(self.runtime, keep_total=2, expected_plan=swapped)

        candidate = self.backups / "2026-12-01.sqlite3"
        stat_before = candidate.stat()
        os.utime(
            candidate,
            ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 10**9),
        )
        with self.assertRaises(b.RotationConflict):
            b.apply_rotation(self.runtime, keep_total=2, expected_plan=preview)

        self.assertEqual(len(self.backup_names()), 3)

    # -- 效率：全局只整库校验保留副本，且同一锁内不重复 -------------------

    def test_global_apply_validates_only_retained_copy_once(self):
        for index in range(4):
            self.saved_backup(
                f"2026-12-0{index + 1}.sqlite3", stamp=BASE_NS + index * 10**9
            )
        calls = []
        real = b._check_backup_file

        def spy(path):
            calls.append(Path(path).name)
            return real(path)

        with patch.object(b, "_check_backup_file", side_effect=spy):
            b.apply_rotation(self.runtime, keep_total=1)

        self.assertEqual(calls.count("2026-12-04.sqlite3"), 1)
        for older in ("2026-12-01.sqlite3", "2026-12-02.sqlite3", "2026-12-03.sqlite3"):
            self.assertNotIn(older, calls)
        self.assertEqual(
            self.backup_names(),
            ["2026-12-04.sqlite3"],
        )

    def test_daily_backup_does_not_rescan_all_copies_twice(self):
        for index in range(3):
            self.saved_backup(
                f"2026-12-0{index + 1}.sqlite3", stamp=BASE_NS + index * 10**9
            )
        calls = []
        real = b._check_backup_file

        def spy(path):
            calls.append(Path(path).name)
            return real(path)

        with patch.object(b, "_check_backup_file", side_effect=spy):
            self.repo.daily_backup("2026-12-04")

        self.assertEqual(calls.count("2026-12-04.sqlite3"), 1)
        for older in ("2026-12-01.sqlite3", "2026-12-02.sqlite3", "2026-12-03.sqlite3"):
            self.assertNotIn(older, calls)
        self.assertEqual(self.backup_names(), ["2026-12-04.sqlite3"])

    # -- CLI 真实入口 ------------------------------------------------------

    def test_cli_rotate_exposes_global_policy_and_applies_saved_plan(self):
        for index in range(3):
            self.saved_backup(
                f"2026-12-0{index + 1}.sqlite3", stamp=BASE_NS + index * 10**9
            )
        plan = self.work / "plan.json"

        def run(*extra):
            return subprocess.run(
                [
                    sys.executable,
                    str(ADMIN),
                    "rotate",
                    "--runtime",
                    str(self.runtime),
                    "--plan",
                    str(plan),
                    *extra,
                ],
                cwd=str(ROOT),
                check=True,
                text=True,
                capture_output=True,
            )

        preview = run("--keep-total", "2")
        payload = json.loads(preview.stdout)
        self.assertEqual(payload.get("policy"), "global")
        self.assertEqual(payload.get("mode"), "total")
        self.assertEqual(payload.get("keep_total"), 2)
        saved = json.loads(plan.read_text())
        self.assertEqual(saved["plan"].get("keep_total"), 2)

        applied = json.loads(run("--keep-total", "2", "--apply").stdout)
        self.assertEqual(
            sorted(applied.get("deleted", [])), ["2026-12-01.sqlite3"]
        )
        self.assertEqual(
            self.backup_names(), ["2026-12-02.sqlite3", "2026-12-03.sqlite3"]
        )

    def test_cli_rotate_defaults_to_global_one_without_category_args(self):
        for index in range(2):
            self.saved_backup(
                f"2026-12-0{index + 1}.sqlite3", stamp=BASE_NS + index * 10**9
            )
        result = subprocess.run(
            [
                sys.executable,
                str(ADMIN),
                "rotate",
                "--runtime",
                str(self.runtime),
                "--plan",
                str(self.work / "default-plan.json"),
            ],
            cwd=str(ROOT),
            check=True,
            text=True,
            capture_output=True,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload.get("policy"), "global")
        self.assertEqual(payload.get("mode"), "total")
        self.assertEqual(payload.get("keep_total"), 1)


if __name__ == "__main__":
    unittest.main()
