"""Paired, restore-tested DBP archives. Never run the scheduler during recovery."""
from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from .store import Store, default_runtime, now_iso
from .strategy import corporate_actions, live

LEGACY_LEDGER = (
    "daily_plans", "paper_fills", "paper_sessions", "paper_windows", "account_snapshots",
    "paper_alerts", "data_snapshots", "corporate_actions", "orders", "fills",
)
LEDGER = LEGACY_LEDGER + ("risk_state", "paper_obligations", "signal_checkpoints")
DB = "dbp.sqlite3"
STATE = live.STATE_FILE
MANIFEST = "manifest.json"


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def readonly(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5))


def ledger(path):
    """Compare rows in stable order, without depending on SQLite page layout."""
    with readonly(path) as conn:
        conn.execute("BEGIN")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("DBP 库完整性检查失败")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("DBP 外键检查失败")
        result = {}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in LEDGER:
            if name not in tables and name in ("paper_obligations", "signal_checkpoints"):
                # Checkpoints and obligations were introduced after the original ledger.
                result[name] = None
                continue
            h = hashlib.sha256()
            h.update(b"[")
            count = 0
            for row in conn.execute(f"SELECT * FROM {name} ORDER BY rowid"):
                if count:
                    h.update(b",")
                if name == "signal_checkpoints":
                    row = (row[0], hashlib.sha256(row[1]).hexdigest())
                h.update(json.dumps(row, separators=(",", ":")).encode())
                count += 1
            h.update(b"]")
            result[name] = [count, h.hexdigest()]
        return result


def migrate(store):
    """Add only schema and the verified legacy checkpoint. Never edit paper records."""
    store.initialize()
    with store.tx() as conn:
        checkpoint = live.migrate_checkpoint(conn, store.runtime)
    if checkpoint:
        live.refresh_cache(store.runtime)
    return checkpoint


def _checked_migration(store, before):
    # A newly created legacy checkpoint is allowed. Existing risk controls
    # and verified decisions must not drift during an ordinary restore.
    protected = set(LEGACY_LEDGER)
    if before.get("paper_obligations") is not None:
        protected.update(("risk_state", "paper_obligations"))
    if before.get("signal_checkpoints") and before["signal_checkpoints"][0]:
        protected.add("signal_checkpoints")
    checkpoint = migrate(store)
    after = ledger(store.path)
    if any(after[k] != before[k] for k in protected):
        raise ValueError("迁移后账本不一致")
    return checkpoint, after


def _drill(folder, expected):
    """Restore a copy using the application loader, including legacy migration."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(tmp)
        shutil.copyfile(folder / DB, store.path)
        state = folder / STATE
        if state.is_file():
            shutil.copyfile(state, store.runtime / STATE)
            document = live._load_runtime(store.runtime)
        else:
            document = None
        with readonly(store.path) as conn:
            latest = conn.execute(
                "SELECT plan_date,diagnostics_json FROM daily_plans ORDER BY plan_date DESC LIMIT 1"
            ).fetchone()
            if not latest and (expected["paper_fills"][0] or expected["paper_sessions"][0]):
                raise ValueError("DBP 账本缺少计划")
            if latest and not document:
                raise ValueError("DBP 备份缺少配对状态文件")
            if latest and document.get("decision_day") and document["decision_day"] != latest[0]:
                raise ValueError("DBP 决策日期不匹配")
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='signal_checkpoints'").fetchone():
                row = conn.execute("SELECT day,document FROM signal_checkpoints ORDER BY day DESC LIMIT 1").fetchone()
                if row and (not latest or row[0] != latest[0] or json.loads(gzip.decompress(row[1])) != document):
                    raise ValueError("DBP 数据库检查点与状态文件不一致")
        saved_live_config = live.CONFIG
        saved_actions = corporate_actions.CONFIG_ACTIONS
        try:
            # Restore must validate the archived evidence pair, not whatever
            # configuration happens to ship in the currently running release.
            live.CONFIG = folder
            corporate_actions.CONFIG_ACTIONS = folder / "corporate_actions_v1.json"
            _, restored_ledger = _checked_migration(store, expected)
            restored = live.seed(store.runtime)
        finally:
            live.CONFIG = saved_live_config
            corporate_actions.CONFIG_ACTIONS = saved_actions
        if latest:
            plan = json.loads(latest[1])
            frozen = restored.get("decision_state") or {}
            if (restored.get("decision_day") != latest[0] or frozen.get("reviewed") != latest[0]
                    or frozen.get("index") != plan["index"] or frozen.get("leader") != plan["leader"]
                    or frozen.get("last_target") != plan["target"]):
                raise ValueError("DBP 备份无法接续最后决策")
        return {
            "ledger": restored_ledger,
            "sessions": expected["paper_sessions"][0], "fills": expected["paper_fills"][0],
            "decision_day": restored.get("decision_day"), "state_day": restored["state"]["day"],
        }


def verify_files(folder):
    """Read-only manifest check suitable for the periodic production guard."""
    manifest = json.loads((folder / MANIFEST).read_text())
    files = manifest["files"]
    if (manifest.get("strategy") != live.VERSION
            or not {DB, "corporate_actions_v1.json", "signal_history_v1.gz"} <= files.keys()
            or (manifest["ledger"]["daily_plans"][0] and STATE not in files)):
        raise ValueError("DBP 备份清单不完整")
    for name, check in files.items():
        path = folder / name
        if (Path(name).name != name or path.is_symlink() or not path.is_file()
                or digest(path) != check):
            raise ValueError("DBP 备份缺件或摘要不一致")
    return manifest


def verify(folder):
    manifest = verify_files(folder)
    # Verify the response itself, not just the compressed file in the manifest.
    for name in manifest["files"]:
        if re.fullmatch(r"quote-[a-f0-9]{32}\.json", name):
            record = json.loads((folder / name).read_text())
            for body in record.get("bodies", []):
                raw_sha = body["sha256"]
                filename = f"quote-{raw_sha}.gz"
                if not re.fullmatch(r"[0-9a-f]{64}", raw_sha) or filename not in manifest["files"]:
                    raise ValueError("DBP 行情原始响应缺失")
                with gzip.open(folder / filename) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != raw_sha:
                        raise ValueError("DBP 行情原始响应摘要不一致")
    snapshot = ledger(folder / DB)
    expected = manifest["ledger"]
    if set(manifest["ledger"]) == set(LEGACY_LEDGER) and "format" not in manifest:
        # Old archives are still restorable. The full database hash was verified above.
        expected = {**snapshot, **expected}
    if snapshot != expected:
        raise ValueError("DBP 备份业务表摘要不一致")
    return _drill(folder, snapshot)


def _exchange(candidate, target):
    """Atomically publish a verified directory. The old bundle moves to the temporary path."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(candidate), os.fsencode(target)
    if hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 2)  # AT_FDCWD, RENAME_EXCHANGE
    elif hasattr(libc, "renamex_np"):
        result = libc.renamex_np(src, dst, 2)  # macOS RENAME_SWAP
    else:
        raise OSError("当前平台不支持原子交换备份目录")
    if result:
        raise OSError(ctypes.get_errno(), "无法原子更新回执备份")


def _check_receipts(previous, candidate, day):
    """Never erase a prior claim or replace a terminal delivery with a retryable state."""
    def rows(path):
        with readonly(path) as db:
            return {(d, slot): (state, attempts, at, payload)
                    for d, slot, state, attempts, at, payload in db.execute("SELECT * FROM paper_alerts")}

    old, new = rows(previous), rows(candidate)
    for key in old.keys() | new.keys():
        if old.get(key) == new.get(key):
            continue
        if key[0] != day or key not in new:
            raise ValueError("日备份回执缺失或跨日变更")
        if key in old:
            state, attempts, at, payload = old[key]
            if (state not in ("sending", "failed") or new[key][1] < attempts
                    or new[key][2] < at or new[key][3] != payload):
                raise ValueError("日备份回执倒退或冲突")


def _archive(store, name, day=None, *, retry_receipts=True):
    root = store.runtime / "backups"
    root.mkdir(mode=0o700, exist_ok=True)
    target = root / name
    if target.is_symlink() or (day and name != "daily-" + day):
        raise ValueError("DBP 备份目标不符")
    refresh = target.exists()
    if refresh:
        drill = verify(target)
        manifest = json.loads((target / MANIFEST).read_text())
        # Only late delivery receipts may justify refreshing an existing day.
        current = ledger(store.path)
        if any(manifest["ledger"].get(k) != current[k] for k in LEDGER if not (day and k == "paper_alerts")):
            raise ValueError("DBP 同名备份与当前账本内容冲突")
        if not day or manifest["ledger"]["paper_alerts"] == current["paper_alerts"]:
            return dict(path=str(target), restore_drill=drill, ledger=manifest["ledger"])
        baseline = manifest["ledger"]
    with tempfile.TemporaryDirectory(dir=root, prefix=".building-") as tmp:
        folder = Path(tmp)
        with readonly(store.path) as src, closing(sqlite3.connect(folder / DB)) as dst:
            src.backup(dst)
            if day and not dst.execute("SELECT 1 FROM paper_sessions WHERE day=?", (day,)).fetchone():
                raise ValueError("收盘备份缺少指定日结算")
            row = dst.execute("SELECT MAX(plan_date) FROM daily_plans").fetchone()
        if (store.runtime / STATE).exists():
            shutil.copyfile(store.runtime / STATE, folder / STATE)
        if row[0]:
            cache = store.runtime / "cache" / f"overseas-{row[0]}.json"
            if cache.is_file():
                shutil.copyfile(cache, folder / cache.name)
        evidence = store.runtime / "notice-evidence" / (day or row[0] or "none")
        if evidence.is_dir() and not evidence.is_symlink():
            for source in evidence.iterdir():
                if (source.is_file() and not source.is_symlink()
                        and re.fullmatch(r"\d{6}-[\w.+-]+\.(json|pdf)", source.name)):
                    shutil.copyfile(source, folder / source.name)
        quotes = store.runtime / "quote-evidence" / (day or row[0] or "none")
        if quotes.is_dir() and not quotes.is_symlink():
            for source in quotes.iterdir():
                if (source.is_file() and not source.is_symlink()
                        and re.fullmatch(r"[a-f0-9]{32}\.json|[a-f0-9]{64}\.gz", source.name)):
                    shutil.copyfile(source, folder / ("quote-" + source.name))
        for file in ("corporate_actions_v1.json", "signal_history_v1.gz"):
            shutil.copyfile(live.CONFIG / file, folder / file)
        snapshot = ledger(folder / DB)
        manifest = dict(
            format=2, created_at=now_iso(), release=Path(__file__).resolve().parents[3].name,
            strategy=live.VERSION, session=day, ledger=snapshot,
            files={f.name: digest(f) for f in folder.iterdir()},
        )
        (folder / MANIFEST).write_text(json.dumps(manifest, indent=2))
        drill = verify(folder)
        current = ledger(store.path)
        if snapshot != current:
            if day and retry_receipts and all(snapshot[k] == current[k] for k in LEDGER if k != "paper_alerts"):
                _check_receipts(folder / DB, store.path, day)
                return _archive(store, name, day, retry_receipts=False)
            raise ValueError("DBP 备份期间账本有变化")
        if refresh:
            if any(snapshot[k] != baseline[k] for k in LEDGER if k != "paper_alerts"):
                raise ValueError("DBP 更新回执期间账本有变化")
            _check_receipts(target / DB, folder / DB, day)
            _exchange(folder, target)
        else:
            os.rename(folder, target)
        return dict(path=str(target), restore_drill=drill, ledger=snapshot)


def rotate(root, keep=7):
    """Only verified bundles count toward retention. Preserve legacy/unreadable files."""
    if keep < 1:
        raise ValueError("至少保留一组已核验备份")
    valid = []
    for path in sorted(root.iterdir(), reverse=True):
        if path.is_symlink() or not path.is_dir() or not re.fullmatch(
            r"(?:daily-\d{4}-\d{2}-\d{2}|release-\d{8}T\d{6})", path.name
        ):
            continue
        try:
            verify(path)
        except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, EOFError, RuntimeError):
            continue
        valid.append(path)
    # Daily copies and deployment copies cannot evict each other.
    for kind in ("daily-", "release-"):
        group = [p for p in valid if p.name.startswith(kind)]
        for path in group[keep:]:
            shutil.rmtree(path)


def archive(store, name, *, day=None):
    if not re.fullmatch(r"(?:daily-\d{4}-\d{2}-\d{2}|release-\d{8}T\d{6})", name):
        raise ValueError("DBP 备份名称非法")
    with (store.runtime / "backup.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        info = _archive(store, name, day)
        rotate(store.runtime / "backups")
        return info


def daily_backup(store, day):
    # The independent observer may still be claiming a newly committed review.
    # Bound the wait. The scheduled close retry also refreshes late receipts.
    from .alerts import _reviews
    for _ in range(10):
        with readonly(store.path) as conn:
            sending = conn.execute("SELECT 1 FROM paper_alerts WHERE day=? AND state='sending'", (day,)).fetchone()
            if not sending and not any(notes for _, notes in _reviews(conn, day)):
                break
        time.sleep(.5)
    live.refresh_cache(store.runtime)
    return archive(store, "daily-" + day, day=day)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("snapshot", "archive", "migrate", "verify"))
    parser.add_argument("--runtime", type=Path, default=default_runtime())
    parser.add_argument("--stamp")
    parser.add_argument("--folder", type=Path)
    args = parser.parse_args()
    if args.command == "verify":
        if not args.folder:
            parser.error("--folder required")
        result = verify(args.folder)
    else:
        if not (args.runtime / DB).is_file():
            raise FileNotFoundError("DBP 账户库不存在")
        store = Store(args.runtime)
        if args.command == "archive":
            result = archive(store, "release-" + (args.stamp or ""))
        elif args.command == "migrate":
            before = ledger(store.path)
            checkpoint, after = _checked_migration(store, before)
            result = {"day": checkpoint and checkpoint.get("decision_day"), "before": before, "ledger": after}
        else:
            result = ledger(store.path)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
