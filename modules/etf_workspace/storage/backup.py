"""SQLite 备份、恢复、轮换预览与容量治理（仅标准库）。

设计约束
--------
* 主库只以 ``mode=rw``/``mode=ro`` 打开，绝不创建缺失数据库。
* 备份写入独占唯一临时文件（0600），在线 backup 后用 ``quick_check`` 与
  ``foreign_key_check`` 校验，fsync 后 ``os.replace`` 原子发布并 fsync 目录。
* 每个主备份旁有一个以主库 SHA-256 命名的确定性 manifest，指向该主库版本
  引用的不可变月库副本。月库副本放在 ``<destination.parent>/archives/``，
  与源文件名相同；写入使用硬链接独占发布，绝不原地覆盖已有文件。
* ``db_metadata`` 中的 ``history_archive:YYYY-MM`` 只从“备份出来的主库”读取，
  不从另一个时点的源库读取。
* 备份、轮换、归档共用 ``.storage-maintenance.lock``（``fcntl.flock``，
  ``LOCK_NB``）。同一线程可重入；其他线程/进程立即得到 ``MaintenanceBusy``。
  该锁与 SQLite 自身写锁无关，只用于维护互斥。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
from typing import Any, Callable, Iterator

from .repository import DB_MARKER, DB_NAME, StorageError
from .schema import SCHEMA_VERSION, TABLES


RESERVE_BYTES = 1024 * 1024 * 1024
DEFAULT_KEEP_TOTAL = 1
DEFAULT_KEEP_DAILY = 1
DEFAULT_KEEP_RELEASE = 1
LOCK_NAME = ".storage-maintenance.lock"
MANIFEST_FORMAT = "etf-storage-backup/v1"
CHUNK = 1024 * 1024

_DAILY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.sqlite3$")
_RELEASE_RE = re.compile(
    r"^release-(\d{8}T\d{6})([-_][A-Za-z0-9][A-Za-z0-9._-]*)?\.sqlite3$"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_ARCHIVE_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.sqlite3$")
_BACKUP_TEMP_RE = re.compile(r"^(?P<base>.+\.sqlite3)\.[A-Za-z0-9_-]+\.tmp$")
MANIFEST_SUFFIX = ".manifests"
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


class BackupError(StorageError):
    """备份/恢复/容量治理失败；调用方不得把它当成“无备份可用”。"""


class MaintenanceBusy(BackupError):
    """另一个线程或进程持有维护锁。"""


class RotationConflict(BackupError):
    """预览后文件或保留副本发生变化，拒绝执行清理。"""


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------

def validate_keep(value: Any, name: str = "keep") -> int:
    """保留份数必须是 >=1 的 int；明确拒绝 bool、0、负数和非整数。"""
    if type(value) is bool or not isinstance(value, int):
        raise ValueError(f"{name} 必须是正整数，拒绝 bool/非整数：{value!r}")
    if value < 1:
        raise ValueError(f"{name} 必须 >=1，拒绝 0 或负数：{value!r}")
    return value


def _resolve_retention(
    keep_daily: Any = None,
    keep_release: Any = None,
    keep_total: Any = None,
) -> dict[str, Any]:
    """在“全局总量”和旧的“按分类”之间做唯一、无歧义的决策。

    * 都未传：默认全局保留 ``DEFAULT_KEEP_TOTAL`` 份。
    * 只传 ``keep_total``：全局保留 N 份。
    * 传任一分类参数：旧分类模式，另一分类缺省补 1。
    * 混传总量与分类参数：拒绝，避免两种语义互相覆盖。
    """
    if keep_total is not None:
        if keep_daily is not None or keep_release is not None:
            raise ValueError("keep_total 不能与 keep_daily/keep_release 同时指定")
        total = validate_keep(keep_total, "keep_total")
        return {
            "policy": "global",
            "mode": "total",
            "keep_total": total,
            "keep_daily": None,
            "keep_release": None,
        }
    if keep_daily is None and keep_release is None:
        total = validate_keep(DEFAULT_KEEP_TOTAL, "keep_total")
        return {
            "policy": "global",
            "mode": "total",
            "keep_total": total,
            "keep_daily": None,
            "keep_release": None,
        }
    return {
        "policy": "category",
        "mode": "category",
        "keep_total": None,
        "keep_daily": validate_keep(
            DEFAULT_KEEP_DAILY if keep_daily is None else keep_daily, "keep_daily"
        ),
        "keep_release": validate_keep(
            DEFAULT_KEEP_RELEASE if keep_release is None else keep_release,
            "keep_release",
        ),
    }


def _validate_reserve(value: Any) -> int:
    if type(value) is bool or not isinstance(value, int):
        raise ValueError(f"reserve_bytes 必须是非负整数：{value!r}")
    if value < 0:
        raise ValueError(f"reserve_bytes 不能为负数：{value!r}")
    return value


ALLOWLIST_NAME = ".backup-release-allowlist.json"
ALLOWLIST_VERSION = 1


def allowlist_path(runtime: Path | str) -> Path:
    """显式登记的旧发布备份名单（运维配置，不进入主库备份）。"""
    return Path(runtime) / ALLOWLIST_NAME


def _read_allowlist(runtime: Path | str) -> frozenset[str]:
    """读取已登记名单；文件损坏/链接/越界必须明确报错，绝不回退为空名单。"""
    runtime = Path(runtime)
    path = allowlist_path(runtime)
    if not os.path.lexists(path):
        return frozenset()
    _reject_symlink(runtime, "旧发布名单目录")
    _reject_symlink(path, "旧发布名单配置")
    if not _is_regular_file(path):
        raise BackupError(f"旧发布名单配置不是普通文件：{path}")
    try:
        if path.resolve().parent != runtime.resolve():
            raise BackupError(f"旧发布名单配置越界：{path}")
        data = json.loads(path.read_text(encoding="utf-8"))
    except BackupError:
        raise
    except (OSError, ValueError) as exc:
        raise BackupError(f"旧发布名单配置损坏：{path}") from exc
    if not isinstance(data, dict) or data.get("version") != ALLOWLIST_VERSION:
        raise BackupError(f"旧发布名单配置版本不受支持：{path}")
    names = data.get("names")
    if not isinstance(names, list):
        raise BackupError(f"旧发布名单配置 names 非法：{path}")
    try:
        return _normalize_legacy_release_names(names)
    except ValueError as exc:
        raise BackupError(f"旧发布名单配置内容非法：{path}") from exc


def _write_allowlist(runtime: Path | str, names: Any) -> None:
    try:
        _write_allowlist_file(runtime, names)
    except BackupError:
        raise
    except OSError as error:
        raise BackupError("旧发布名单配置持久化失败") from error


def _write_allowlist_file(runtime: Path | str, names: Any) -> None:
    """0600 原子发布名单；空名单删除配置，绝不创建无意义空文件。"""
    runtime = Path(runtime)
    clean = frozenset(names)
    _reject_symlink(runtime, "旧发布名单目录")
    path = allowlist_path(runtime)
    _reject_symlink(path, "旧发布名单配置")
    if not clean:
        if os.path.lexists(path):
            if not _is_regular_file(path):
                raise BackupError(f"旧发布名单配置不是普通文件：{path}")
            path.unlink()
            _fsync_dir(runtime)
        return
    payload = (
        json.dumps(
            {"version": ALLOWLIST_VERSION, "names": sorted(clean)},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    temp = _unique_temp(runtime, ALLOWLIST_NAME + ".", ".tmp")
    try:
        with open(temp, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        _reject_symlink(path, "旧发布名单配置")
        os.replace(temp, path)
        _fsync_dir(runtime)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _validated_allowlist_names(
    runtime: Path | str, names: Any, *, metadata_only: bool = False
) -> frozenset[str]:
    """登记当前存在且安全的普通文件；缺失/链接/目录不登记。

    ``metadata_only=True`` 用于全局保留模式：待删除的旧副本可能已经损坏，
    此时只做路径、非链接和普通文件的元数据检查，不再为登记而读取旧库。
    分类模式仍要求完整校验，保持既有语义。
    """
    runtime = Path(runtime)
    backups_dir = runtime / "backups"
    result: set[str] = set()
    for name in names:
        path = backups_dir / name
        if os.path.islink(path) or not _is_regular_file(path):
            continue
        try:
            if path.resolve().parent != backups_dir.resolve():
                continue
        except OSError:
            continue
        if metadata_only:
            result.add(name)
            continue
        valid, _ = _check_backup_file(path)
        if valid:
            result.add(name)
    return frozenset(result)


def _normalize_legacy_release_names(names: Any) -> frozenset[str]:
    """显式旧发布备份白名单：只接受精确、安全的 basename，绝不推断 pre-*。"""
    if names is None:
        return frozenset()
    if isinstance(names, str):
        names = [names]
    if isinstance(names, (bytes, bytearray)):
        raise ValueError("legacy_release_names 必须是文件名字符串集合")
    try:
        iterator = iter(names)
    except TypeError as exc:
        raise ValueError("legacy_release_names 必须是可迭代的文件名集合") from exc
    result: set[str] = set()
    for name in iterator:
        if not isinstance(name, str) or not name:
            raise ValueError(f"legacy_release_names 项必须是非空字符串：{name!r}")
        if name in (".", "..") or "\x00" in name or "/" in name or "\\" in name:
            raise ValueError(f"legacy_release_names 只允许精确 basename：{name!r}")
        if PurePosixPath(name).name != name:
            raise ValueError(f"legacy_release_names 不允许路径：{name!r}")
        result.add(name)
    return frozenset(result)


# ---------------------------------------------------------------------------
# 维护锁
# ---------------------------------------------------------------------------

_local = threading.local()


def _held_locks() -> dict[str, int]:
    held = getattr(_local, "held", None)
    if held is None:
        held = {}
        _local.held = held
    return held


@contextmanager
def maintenance_lock(runtime: Path | str) -> Iterator[None]:
    """固定 ``.storage-maintenance.lock`` 的进程/线程维护互斥。

    同一线程重入直接放行（计数），其他线程/进程 ``LOCK_NB`` 失败抛
    ``MaintenanceBusy``。异常退出也会释放。锁文件永不删除，避免删除后
    两个进程锁住不同 inode。
    """
    runtime = Path(runtime)
    if not runtime.is_dir():
        raise BackupError(f"维护锁所需运行目录不存在：{runtime}")
    lock_path = runtime.resolve() / LOCK_NAME
    key = str(lock_path)
    held = _held_locks()
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
            if held[key] <= 0:
                held.pop(key, None)
        return

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise BackupError(f"无法打开维护锁文件：{lock_path}") from exc
    # 唯一一次 close 放在最外层 finally：任何异常路径都不会 double close，
    # 避免 fd 已被其他线程复用时误关。
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MaintenanceBusy("另一个备份/归档/清理任务正在运行") from exc
        except OSError as exc:
            raise BackupError("无法获取维护锁") from exc
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        held[key] = 1
        try:
            yield
        finally:
            held.pop(key, None)
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# 通用 IO 工具
# ---------------------------------------------------------------------------

def _fsync_dir(path: Path | str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _unique_temp(directory: Path, prefix: str, suffix: str) -> Path:
    """O_EXCL 唯一临时文件，创建即 0600。"""
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(directory))
    os.close(fd)
    os.chmod(name, 0o600)
    return Path(name)


def _sha256_file(path: Path | str) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _is_regular_file(path: Path | str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _reject_symlink(path: Path | str, label: str) -> None:
    if os.path.lexists(path) and os.path.islink(path):
        raise BackupError(f"{label}不能是符号链接：{path}")


def _sidecars(path: Path | str) -> list[Path]:
    return [
        Path(str(path) + suffix)
        for suffix in SQLITE_SIDECARS
        if os.path.lexists(str(path) + suffix)
    ]


def _safe_manifest_directory(path: Path, backups_dir: Path) -> bool:
    """A manifest directory is removable only when it is a real directory of plain JSON files."""
    try:
        if path.parent.resolve() != backups_dir.resolve():
            return False
    except OSError:
        return False
    if not path.name.endswith(MANIFEST_SUFFIX) or _classify_backup(
        path.name[: -len(MANIFEST_SUFFIX)]
    ) is None:
        return False
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
        for child in path.iterdir():
            child_st = os.lstat(child)
            if stat.S_ISLNK(child_st.st_mode) or not stat.S_ISREG(child_st.st_mode):
                return False
            if not child.name.endswith(".json"):
                return False
        return True
    except OSError:
        return False


def _stale_artifact_candidates(runtime: Path) -> list[dict[str, Any]]:
    """Known backup-adjacent leftovers safe to clean while holding the maintenance lock."""
    backups_dir = runtime / "backups"
    if not backups_dir.is_dir() or backups_dir.is_symlink():
        return []
    try:
        children = sorted(backups_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    candidates: list[dict[str, Any]] = []
    for child in children:
        name = child.name
        kind = None
        if name.endswith(MANIFEST_SUFFIX):
            base = name[: -len(MANIFEST_SUFFIX)]
            if os.path.lexists(backups_dir / base):
                continue
            if _safe_manifest_directory(child, backups_dir):
                kind = "orphan_manifest_dir"
        else:
            temp = _BACKUP_TEMP_RE.fullmatch(name)
            if temp and _classify_backup(temp.group("base")) is not None:
                kind = "stale_temp"
            else:
                for suffix in SQLITE_SIDECARS:
                    if name.endswith(suffix):
                        base = name[: -len(suffix)]
                        if (
                            _classify_backup(base) is not None
                            and not os.path.lexists(backups_dir / base)
                        ):
                            kind = "orphan_sidecar"
                        break
        if kind is None:
            continue
        try:
            st = os.lstat(child)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or (st.st_mode & 0o170000) not in (stat.S_IFREG, stat.S_IFDIR):
            continue
        if kind == "orphan_manifest_dir" and not stat.S_ISDIR(st.st_mode):
            continue
        candidates.append(
            {"kind": kind, "path": child, "fingerprint": _fingerprint(st, name), "size": st.st_size}
        )
    return candidates


def _cleanup_stale_artifacts(
    runtime: Path, *, expected: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    candidates = _stale_artifact_candidates(runtime)
    if expected is not None and [item["fingerprint"] for item in candidates] != expected:
        raise RotationConflict("清理计划已变化：临时文件/孤立清单列表不一致")
    removed: list[str] = []
    errors: list[str] = []
    for item in candidates:
        path = item["path"]
        try:
            if item["kind"] == "orphan_manifest_dir":
                shutil.rmtree(path)
                removed.append(path.name)
            else:
                os.unlink(path)
                removed.append(path.name)
                if item["kind"] == "stale_temp":
                    for suffix in SQLITE_SIDECARS:
                        side = Path(str(path) + suffix)
                        if not os.path.lexists(side):
                            continue
                        side_st = os.lstat(side)
                        if stat.S_ISLNK(side_st.st_mode) or not stat.S_ISREG(side_st.st_mode):
                            continue
                        os.unlink(side)
                        removed.append(side.name)
        except OSError as exc:
            errors.append(f"{path.name}: {type(exc).__name__}")
    return {"removed": removed, "errors": errors}


def _remove_deleted_backup_metadata(path: Path, backups_dir: Path) -> list[str]:
    removed: list[str] = []
    path = Path(path)
    manifest_dir = path.parent / (path.name + MANIFEST_SUFFIX)
    if os.path.lexists(manifest_dir) and _safe_manifest_directory(manifest_dir, backups_dir):
        try:
            shutil.rmtree(manifest_dir)
            removed.append(manifest_dir.name)
        except OSError:
            pass
    for suffix in SQLITE_SIDECARS:
        side = Path(str(path) + suffix)
        if not os.path.lexists(side):
            continue
        try:
            st = os.lstat(side)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            os.unlink(side)
            removed.append(side.name)
        except OSError:
            pass
    return removed


def _reject_sqlite_sidecars(path: Path | str, label: str) -> None:
    found = _sidecars(path)
    if found:
        raise BackupError(
            f"{label}存在附属文件 {', '.join(item.name for item in found)}，"
            f"拒绝视为不可变单文件：{path}"
        )


def _stream_copy_verified(
    source: Path,
    target: Path,
    expected_sha256: str | None = None,
    *,
    exclusive: bool = False,
) -> tuple[str, int]:
    """流式复制并计算哈希；exclusive=True 时绝不原地覆盖目标。"""
    if exclusive and os.path.lexists(target):
        if not _is_regular_file(target):
            raise BackupError(f"目标已存在且不是普通文件，拒绝覆盖：{target}")
        existing_sha, existing_size = _sha256_file(target)
        expected = (expected_sha256 or "").lower()
        if expected and existing_sha != expected:
            raise BackupError(f"目标已存在但内容哈希不一致，拒绝覆盖：{target}")
        return existing_sha, existing_size

    temp = _unique_temp(target.parent, target.name + ".", ".tmp")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(source, "rb") as src, open(temp, "wb") as dst:
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                dst.write(chunk)
                size += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.chmod(temp, 0o600)
        actual = digest.hexdigest()
        if expected_sha256 and actual != expected_sha256.lower():
            raise BackupError(f"复制后哈希不一致：{source}")
        if exclusive:
            try:
                os.link(temp, target)
            except FileExistsError:
                existing_sha, existing_size = _sha256_file(target)
                if existing_sha != actual:
                    raise BackupError(f"并发创建的目标内容不一致：{target}")
                size = existing_size
            except OSError:
                if os.path.lexists(target):
                    existing_sha, existing_size = _sha256_file(target)
                    if existing_sha != actual:
                        raise BackupError(f"并发创建的目标内容不一致：{target}")
                    size = existing_size
                else:
                    os.replace(temp, target)
            else:
                os.unlink(temp)
        else:
            os.replace(temp, target)
        _fsync_dir(target.parent)
        return actual, size
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _write_immutable_file(directory: Path, name: str, data: bytes) -> Path:
    """写 manifest；同名文件必须内容完全一致，否则拒绝覆盖。"""
    directory.mkdir(parents=True, exist_ok=True)
    _reject_symlink(directory, "清单目录")
    final = directory / name
    if os.path.lexists(final):
        if not _is_regular_file(final):
            raise BackupError(f"清单路径不是普通文件：{final}")
        if final.read_bytes() != data:
            raise BackupError(f"同名清单内容不一致，拒绝覆盖：{final}")
        return final
    temp = _unique_temp(directory, ".manifest-", ".tmp")
    try:
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temp, final)
        except FileExistsError:
            if not _is_regular_file(final) or final.read_bytes() != data:
                raise BackupError(f"同名清单内容不一致，拒绝覆盖：{final}")
        except OSError:
            if os.path.lexists(final):
                if not _is_regular_file(final) or final.read_bytes() != data:
                    raise BackupError(f"同名清单内容不一致，拒绝覆盖：{final}")
            else:
                os.replace(temp, final)
        else:
            os.unlink(temp)
        _fsync_dir(directory)
        return final
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _disk_usage(path: Path | str):
    return shutil.disk_usage(path)


def _free_bytes(path: Path | str) -> int:
    return _disk_usage(path).free


def _tree_bytes(root: Path | str) -> int:
    root = Path(root)
    try:
        if root.is_symlink() or not root.exists():
            return 0
    except OSError:
        return 0
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


# ---------------------------------------------------------------------------
# SQLite 连接与校验
# ---------------------------------------------------------------------------

def _connect_ro(path: Path | str, *, immutable: bool = True) -> sqlite3.Connection:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    if immutable:
        uri += "&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    except sqlite3.Error as exc:
        raise BackupError(f"数据库只读打开失败：{path}") from exc


def _connect_rw_existing(path: Path | str) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=30
        )
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    except sqlite3.Error as exc:
        raise BackupError(f"权威数据库不可打开，禁止自动创建：{path}") from exc


def _quick_check(conn: sqlite3.Connection) -> list[str]:
    try:
        rows = conn.execute("PRAGMA quick_check").fetchall()
    except sqlite3.Error as exc:
        raise BackupError("quick_check 执行失败") from exc
    return [str(row[0]) for row in rows]


def _foreign_key_errors(conn: sqlite3.Connection) -> list[tuple]:
    try:
        return [tuple(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
    except sqlite3.Error as exc:
        raise BackupError("foreign_key_check 执行失败") from exc


def _validate_database_file(path: Path | str) -> None:
    conn = _connect_ro(path)
    try:
        result = _quick_check(conn)
        if result != ["ok"]:
            raise BackupError(f"备份完整性校验失败：{'; '.join(result[:5])}")
        foreign = _foreign_key_errors(conn)
        if foreign:
            raise BackupError(f"备份外键校验失败：{len(foreign)} 条错误")
    finally:
        conn.close()


def _validate_trading_database(path: Path | str) -> None:
    """确认是已完成初始化、结构完整的本项目交易库，而不是任意 SQLite 文件。"""
    _validate_database_file(path)
    conn = _connect_ro(path)
    try:
        try:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        except sqlite3.Error as exc:
            raise BackupError("无法读取数据库表结构") from exc
        missing = sorted(set(TABLES) - tables)
        if missing:
            raise BackupError(
                "不是本项目交易库，缺少关键表：" + ",".join(missing)
            )
        rows = dict(
            conn.execute(
                "SELECT key,value FROM db_metadata WHERE key IN "
                "('schema_version','legacy_import_complete')"
            ).fetchall()
        )
        if not rows.get("legacy_import_complete"):
            raise BackupError("数据库缺少 legacy_import_complete 初始化完成标记")
        version = rows.get("schema_version")
        if version is None:
            raise BackupError("数据库缺少 schema_version")
        try:
            parsed_version = int(version)
        except (TypeError, ValueError) as exc:
            raise BackupError("数据库 schema_version 非法") from exc
        if parsed_version != SCHEMA_VERSION:
            raise BackupError(
                f"数据库版本 {parsed_version} 不受当前程序支持（需要 {SCHEMA_VERSION}）"
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 归档引用解析
# ---------------------------------------------------------------------------

def _safe_archive_relpath(month: str, relpath: Any) -> str:
    """只接受 ``archives/YYYY-MM-unique.sqlite3`` 形式的相对路径。"""
    if not _MONTH_RE.fullmatch(month or ""):
        raise BackupError(f"非法归档月份：{month!r}")
    try:
        datetime.strptime(month, "%Y-%m")
    except ValueError as exc:
        raise BackupError(f"非法归档月份：{month!r}") from exc
    if not isinstance(relpath, str) or not relpath:
        raise BackupError("归档 metadata 缺少 path")
    if "\\" in relpath or "\x00" in relpath or relpath.startswith("/"):
        raise BackupError(f"归档路径不安全：{relpath!r}")
    pure = PurePosixPath(relpath)
    if any(part in ("", ".", "..") for part in pure.parts):
        raise BackupError(f"归档路径不安全：{relpath!r}")
    if len(pure.parts) != 2 or pure.parts[0] != "archives":
        raise BackupError(f"归档路径必须位于 archives/ 下一层：{relpath!r}")
    name = pure.parts[1]
    if not _ARCHIVE_SUFFIX_RE.fullmatch(name):
        raise BackupError(f"归档文件名不安全：{name!r}")
    if not name.startswith(month + "-"):
        raise BackupError(f"归档文件名与月份不一致：{month} / {name!r}")
    return f"archives/{name}"


_ARCHIVE_KEY_PREFIX = "history_archive:"


def _parse_archive_refs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        # LIKE 中 '_' 是单字符通配符；这里改用 substr 精确匹配前缀。
        rows = conn.execute(
            "SELECT key,value FROM db_metadata "
            "WHERE substr(key,1,?)=? ORDER BY key",
            (len(_ARCHIVE_KEY_PREFIX), _ARCHIVE_KEY_PREFIX),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise BackupError("读取 history_archive metadata 失败") from exc
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key, value in rows:
        month = str(key).split(":", 1)[1]
        try:
            payload = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise BackupError(f"归档 metadata 不是合法 JSON：{month}") from exc
        if not isinstance(payload, dict):
            raise BackupError(f"归档 metadata 必须是对象：{month}")
        if str(payload.get("month")) != month:
            raise BackupError(f"归档 metadata month 不一致：{month}")
        relpath = _safe_archive_relpath(month, payload.get("path"))
        digest = str(payload.get("sha256") or "").lower()
        if not _SHA256_RE.fullmatch(digest):
            raise BackupError(f"归档 metadata sha256 非法：{month}")
        if relpath in seen:
            raise BackupError(f"归档 metadata 重复引用：{relpath}")
        seen.add(relpath)
        refs.append(
            {
                "month": month,
                "path": relpath,
                "file": PurePosixPath(relpath).name,
                "sha256": digest,
                "counts": payload.get("counts"),
            }
        )
    return refs


def _validate_archive_source(runtime: Path, ref: dict[str, Any]) -> Path:
    archives_dir = runtime / "archives"
    if archives_dir.is_symlink():
        raise BackupError(f"源归档目录不能是符号链接：{archives_dir}")
    path = runtime / ref["path"]
    if not os.path.lexists(path):
        raise BackupError(f"归档引用文件缺失：{ref['path']}")
    if os.path.islink(path) or not _is_regular_file(path):
        raise BackupError(f"归档引用必须是普通文件且不能是符号链接：{ref['path']}")
    _reject_sqlite_sidecars(path, "归档引用")
    resolved = path.resolve()
    try:
        expected_parent = archives_dir.resolve()
    except OSError as exc:
        raise BackupError(f"源归档目录不可用：{archives_dir}") from exc
    if resolved.parent != expected_parent:
        raise BackupError(f"归档路径越界：{ref['path']}")
    actual_sha, actual_size = _sha256_file(resolved)
    if actual_sha != ref["sha256"]:
        raise BackupError(f"归档 hash 与 metadata 不一致：{ref['path']}")
    ref["size"] = actual_size
    ref["_source"] = resolved
    return resolved


# ---------------------------------------------------------------------------
# 目标校验
# ---------------------------------------------------------------------------

def _resolve_source(source: Path | str) -> tuple[Path, Path]:
    source = Path(source)
    if source.is_dir():
        runtime = source.resolve()
        db = runtime / DB_NAME
    else:
        try:
            db = source.resolve(strict=True)
        except OSError as exc:
            raise BackupError(f"源数据库不存在：{source}") from exc
        runtime = db.parent
    if not _is_regular_file(db):
        raise BackupError(f"源数据库必须是普通文件：{db}")
    return runtime, db


def _precheck_destination(runtime: Path, db: Path, destination: Path) -> None:
    destination = Path(destination)
    if not destination.name:
        raise BackupError("备份目标不能为空")
    if os.path.lexists(destination):
        if os.path.islink(destination):
            raise BackupError(f"备份目标不能是符号链接：{destination}")
        if not _is_regular_file(destination):
            raise BackupError(f"备份目标必须是普通文件路径：{destination}")
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(destination) + suffix):
            raise BackupError(
                f"备份目标旁存在 {suffix}，疑似活跃数据库，拒绝覆盖：{destination}"
            )
    parent = destination.parent
    if os.path.lexists(parent) and parent.is_symlink():
        raise BackupError(f"备份目标父目录不能是符号链接：{parent}")
    target_resolved = destination.resolve()
    if target_resolved == db.resolve():
        raise BackupError("备份目标不能与源数据库相同")
    if target_resolved == (runtime / DB_NAME).resolve():
        raise BackupError("备份目标不能覆盖运行目录的 trading.sqlite3")
    archives_resolved = (runtime / "archives").resolve()
    if target_resolved == archives_resolved or archives_resolved in target_resolved.parents:
        raise BackupError("备份目标不能位于源归档目录内")
    store_resolved = (parent / "archives").resolve()
    if (
        parent.name == "archives"
        or target_resolved == store_resolved
        or store_resolved in target_resolved.parents
    ):
        raise BackupError("备份目标不能位于备份归档存储目录内")


def _postcheck_destination(
    runtime: Path, db: Path, destination: Path, refs: list[dict[str, Any]]
) -> None:
    _precheck_destination(runtime, db, destination)
    target = destination.resolve()
    for ref in refs:
        if ref.get("_source") is not None and target == Path(ref["_source"]).resolve():
            raise BackupError(f"备份目标不能是当前归档引用文件：{ref['path']}")


# ---------------------------------------------------------------------------
# 在线备份
# ---------------------------------------------------------------------------

def _online_backup(source_db: Path, temp_db: Path) -> None:
    """独占临时文件上的 SQLite online backup；源库缺失时绝不创建。"""
    source = _connect_rw_existing(source_db)
    try:
        target = sqlite3.connect(str(temp_db), timeout=30)
        try:
            target.execute("PRAGMA synchronous=FULL")
            source.backup(target)
            target.commit()
        finally:
            target.close()
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"在线备份失败：{exc}") from exc
    finally:
        source.close()


# ---------------------------------------------------------------------------
# 公开 API：备份
# ---------------------------------------------------------------------------

def _manifest_dir(destination: Path) -> Path:
    return Path(destination).parent / (Path(destination).name + ".manifests")


def manifest_path(backup: Path | str) -> Path:
    """返回某个备份主文件对应的清单路径（按主库 SHA-256 命名）。"""
    backup = Path(backup)
    digest, _ = _sha256_file(backup)
    return _manifest_dir(backup) / (digest + ".json")


def create_backup(
    source: Path | str,
    destination: Path | str,
    reserve_bytes: int = RESERVE_BYTES,
) -> str:
    """创建完整备份并返回 ``str(destination)``。

    ``source`` 可以是运行目录（取 ``trading.sqlite3``）或主库文件。
    备份包含主库引用的全部不可变月库副本及其哈希清单。
    """
    reserve = _validate_reserve(reserve_bytes)
    runtime, db = _resolve_source(source)
    destination = Path(destination)
    _precheck_destination(runtime, db, destination)

    with maintenance_lock(runtime):
        _precheck_destination(runtime, db, destination)
        _cleanup_stale_artifacts(runtime)
        destination.parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink(destination.parent, "备份目标父目录")
        if not destination.parent.is_dir():
            raise BackupError(f"备份目标父目录不可用：{destination.parent}")

        main_stat = db.stat()
        wal_path = Path(str(db) + "-wal")
        main_estimate = main_stat.st_size
        if _is_regular_file(wal_path):
            main_estimate += wal_path.stat().st_size
        if _free_bytes(destination.parent) < main_estimate + reserve:
            raise BackupError(
                "磁盘可用空间不足：主库备份至少需要 "
                f"{main_estimate + reserve} 字节（含预留 {reserve} 字节）"
            )

        temp_main = _unique_temp(destination.parent, destination.name + ".", ".tmp")
        try:
            _online_backup(db, temp_main)
            os.chmod(temp_main, 0o600)
            with open(temp_main, "rb") as handle:
                os.fsync(handle.fileno())
            _validate_trading_database(temp_main)

            main_sha, main_size = _sha256_file(temp_main)

            conn = _connect_ro(temp_main)
            try:
                refs = _parse_archive_refs(conn)
            finally:
                conn.close()

            _postcheck_destination(runtime, db, destination, refs)
            for ref in refs:
                _validate_archive_source(runtime, ref)

            archive_dir = destination.parent / "archives"
            if refs:
                archive_dir.mkdir(parents=True, exist_ok=True)
                _reject_symlink(archive_dir, "备份归档目录")
                if not archive_dir.is_dir():
                    raise BackupError(f"备份归档目录不可用：{archive_dir}")

            missing = 0
            for ref in refs:
                target = archive_dir / ref["file"]
                if not os.path.lexists(target):
                    missing += ref["size"]
                elif not _is_regular_file(target):
                    raise BackupError(f"备份归档路径不是普通文件：{target}")
            if _free_bytes(destination.parent) < missing + reserve:
                raise BackupError(
                    "磁盘可用空间不足：复制归档至少需要 "
                    f"{missing + reserve} 字节（含预留 {reserve} 字节）"
                )

            manifest_entries: list[dict[str, Any]] = []
            for ref in sorted(refs, key=lambda item: item["path"]):
                target = archive_dir / ref["file"]
                actual_sha, actual_size = _stream_copy_verified(
                    ref["_source"], target, ref["sha256"], exclusive=True
                )
                entry = {
                    "month": ref["month"],
                    "path": ref["path"],
                    "file": ref["file"],
                    "sha256": actual_sha,
                    "size": actual_size,
                }
                if ref.get("counts") is not None:
                    entry["counts"] = ref["counts"]
                manifest_entries.append(entry)

            manifest = {
                "format": MANIFEST_FORMAT,
                "main": {"sha256": main_sha, "size": main_size},
                "archives": manifest_entries,
            }
            payload = (
                json.dumps(
                    manifest,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
            )
            _write_immutable_file(_manifest_dir(destination), main_sha + ".json", payload)

            # 最后一步：原子发布主库。失败时旧 destination 完全不受影响。
            _postcheck_destination(runtime, db, destination, refs)
            os.replace(temp_main, destination)
            _fsync_dir(destination.parent)
        finally:
            if temp_main.exists():
                try:
                    temp_main.unlink()
                except OSError:
                    pass
            for suffix in ("-wal", "-shm", "-journal"):
                side = Path(str(temp_main) + suffix)
                if side.exists():
                    try:
                        side.unlink()
                    except OSError:
                        pass

    return str(destination)


# ---------------------------------------------------------------------------
# 公开 API：恢复
# ---------------------------------------------------------------------------

def _load_manifest(path: Path) -> dict[str, Any]:
    _reject_symlink(path.parent, "备份清单目录")
    _reject_symlink(path, "备份清单")
    if not path.is_file():
        raise BackupError(f"备份清单缺失，不能证明归档完整：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"备份清单损坏：{path}") from exc
    if not isinstance(data, dict) or data.get("format") != MANIFEST_FORMAT:
        raise BackupError(f"备份清单格式不受支持：{path}")
    main = data.get("main")
    if not isinstance(main, dict):
        raise BackupError(f"备份清单缺少 main：{path}")
    sha = str(main.get("sha256") or "").lower()
    if not _SHA256_RE.fullmatch(sha):
        raise BackupError(f"备份清单主库哈希非法：{path}")
    archives = data.get("archives")
    if not isinstance(archives, list):
        raise BackupError(f"备份清单 archives 非法：{path}")
    return data


def _manifest_entries_by_path(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    by_path: dict[str, dict[str, Any]] = {}
    for entry in manifest["archives"]:
        if not isinstance(entry, dict):
            raise BackupError("备份清单归档条目非法")
        relpath = _safe_archive_relpath(
            str(entry.get("month") or ""), entry.get("path")
        )
        if relpath in by_path:
            raise BackupError(f"备份清单归档重复：{relpath}")
        by_path[relpath] = entry
    return by_path


def _validate_restore_archive(
    backup: Path, entry: Any, ref: dict[str, Any]
) -> Path:
    if not isinstance(entry, dict):
        raise BackupError("备份清单归档条目非法")
    month = str(entry.get("month") or "")
    relpath = _safe_archive_relpath(month, entry.get("path"))
    file_name = str(entry.get("file") or "")
    if file_name != PurePosixPath(relpath).name:
        raise BackupError(f"备份清单归档文件名不一致：{file_name!r}")
    if month != ref["month"] or relpath != ref["path"]:
        raise BackupError(f"备份清单与主库 metadata 不一致：{relpath}")
    digest = str(entry.get("sha256") or "").lower()
    if not _SHA256_RE.fullmatch(digest):
        raise BackupError(f"备份清单归档哈希非法：{relpath}")
    if digest != ref["sha256"]:
        raise BackupError(f"备份清单归档哈希与 metadata 不一致：{relpath}")
    if entry.get("counts") is not None and ref.get("counts") is not None:
        if entry.get("counts") != ref.get("counts"):
            raise BackupError(f"备份清单归档 counts 与 metadata 不一致：{relpath}")

    _reject_symlink(backup.parent / "archives", "备份归档目录")
    source = backup.parent / "archives" / file_name
    if os.path.islink(source) or not _is_regular_file(source):
        raise BackupError(f"备份归档副本缺失或不是普通文件：{source}")
    _reject_sqlite_sidecars(source, "备份归档副本")
    actual_sha, actual_size = _sha256_file(source)
    if actual_sha != digest:
        raise BackupError(f"备份归档副本哈希不匹配：{source}")
    if "size" in entry:
        try:
            declared_size = int(entry["size"])
        except (TypeError, ValueError) as exc:
            raise BackupError(f"备份清单归档大小非法：{source}") from exc
        if declared_size != actual_size:
            raise BackupError(f"备份归档副本大小不匹配：{source}")
    _validate_database_file(source)
    return source


def restore_backup(
    backup: Path | str, destination_runtime: Path | str
) -> str:
    """从完整备份恢复到全新/空运行目录；失败不留下貌似可用的部分恢复。"""
    backup = Path(backup)
    destination = Path(destination_runtime)
    _reject_symlink(backup, "备份主文件")
    if not _is_regular_file(backup):
        raise BackupError(f"备份主文件不存在或不是普通文件：{backup}")
    _reject_sqlite_sidecars(backup, "备份主文件")
    _reject_symlink(destination, "恢复目标")
    if os.path.lexists(destination):
        if not destination.is_dir():
            raise BackupError(f"恢复目标必须是目录：{destination}")
        try:
            occupied = any(destination.iterdir())
        except OSError as exc:
            raise BackupError(f"恢复目标不可读：{destination}") from exc
        if occupied:
            raise BackupError(f"恢复目标必须是空目录：{destination}")
    if not destination.parent.is_dir():
        raise BackupError(f"恢复目标父目录不存在：{destination.parent}")

    main_sha, main_size = _sha256_file(backup)
    _validate_trading_database(backup)
    conn = _connect_ro(backup)
    try:
        refs = _parse_archive_refs(conn)
    finally:
        conn.close()

    manifest_file = _manifest_dir(backup) / (main_sha + ".json")
    sources: list[tuple[dict[str, Any], Path]] = []
    if manifest_file.is_file():
        manifest = _load_manifest(manifest_file)
        declared = manifest["main"]
        if str(declared.get("sha256", "")).lower() != main_sha:
            raise BackupError("备份清单与主库哈希不一致")
        if "size" in declared:
            try:
                declared_size = int(declared["size"])
            except (TypeError, ValueError) as exc:
                raise BackupError("备份清单主库大小非法") from exc
            if declared_size != main_size:
                raise BackupError("备份清单与主库大小不一致")
        by_path = _manifest_entries_by_path(manifest)
        if set(by_path) != {ref["path"] for ref in refs}:
            raise BackupError("备份清单归档集合与主库 metadata 引用不一致")
        for ref in refs:
            source = _validate_restore_archive(backup, by_path[ref["path"]], ref)
            sources.append((ref, source))
    elif refs:
        raise BackupError(
            "备份有 history_archive 引用但缺少 manifest，拒绝降级为不完整恢复"
        )
    # 旧版无 manifest 且无归档引用的主库备份：初始化与完整性校验后可恢复。

    temp_dir = Path(
        tempfile.mkdtemp(prefix="." + destination.name + ".restore-", dir=str(destination.parent))
    )
    published = False
    try:
        os.chmod(temp_dir, 0o700)
        copied_sha, _ = _stream_copy_verified(backup, temp_dir / DB_NAME, main_sha)
        if copied_sha != main_sha:
            raise BackupError("恢复主库复制后哈希不一致")
        _fsync_dir(temp_dir)

        archives_temp = temp_dir / "archives"
        archives_temp.mkdir(mode=0o700, exist_ok=True)
        for ref, source in sources:
            target = temp_dir / ref["path"]
            copied, _ = _stream_copy_verified(source, target, ref["sha256"])
            if copied != ref["sha256"]:
                raise BackupError(f"恢复归档复制后哈希不一致：{ref['path']}")
        _fsync_dir(archives_temp)
        _fsync_dir(temp_dir)

        marker = temp_dir / DB_MARKER
        with open(marker, "w", encoding="ascii") as handle:
            handle.write(f"sqlite:{DB_NAME}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(marker, 0o600)
        _fsync_dir(temp_dir)

        if os.path.lexists(destination):
            try:
                os.rename(temp_dir, destination)
            except OSError:
                try:
                    destination.rmdir()
                    os.rename(temp_dir, destination)
                except OSError as exc:
                    raise BackupError(
                        f"恢复目录原子发布失败，目标保持为空：{destination}"
                    ) from exc
        else:
            os.rename(temp_dir, destination)
        published = True
        _fsync_dir(destination.parent)
    finally:
        if not published and temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
    return str(destination)


# ---------------------------------------------------------------------------
# 公开 API：轮换预览/执行
# ---------------------------------------------------------------------------

def _classify_backup(name: str) -> tuple[str, str] | None:
    """只识别合法日期备份和 release 备份；返回 (kind, 排序键)。"""
    daily = _DAILY_RE.fullmatch(name)
    if daily:
        try:
            datetime.strptime(daily.group(1), "%Y-%m-%d")
        except ValueError:
            return None
        return "daily", daily.group(1) + "T00:00:00"
    release = _RELEASE_RE.fullmatch(name)
    if release:
        try:
            stamp = datetime.strptime(release.group(1), "%Y%m%dT%H%M%S")
        except ValueError:
            return None
        return "release", stamp.strftime("%Y-%m-%dT%H:%M:%S")
    return None


def _fingerprint(st: os.stat_result, name: str) -> dict[str, Any]:
    return {
        "name": name,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "inode": st.st_ino,
        "device": st.st_dev,
    }


def _check_backup_file(path: Path) -> tuple[bool, str]:
    """校验一个备份是否可作为保留副本：主库、外键、catalog 引用、月库与 manifest。"""
    try:
        st = os.lstat(path)
    except OSError as exc:
        return False, f"无法读取: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return False, "符号链接"
    if not stat.S_ISREG(st.st_mode):
        return False, "不是普通文件"
    if st.st_size <= 0:
        return False, "空文件"
    if _sidecars(path):
        return False, "存在 WAL/SHM/journal 附属文件，不是自包含备份"
    try:
        _validate_trading_database(path)
        main_sha, main_size = _sha256_file(path)
        conn = _connect_ro(path)
        try:
            refs = _parse_archive_refs(conn)
        finally:
            conn.close()
        manifest_file = _manifest_dir(path) / (main_sha + ".json")
        if manifest_file.is_file():
            manifest = _load_manifest(manifest_file)
            declared = manifest["main"]
            if str(declared.get("sha256", "")).lower() != main_sha:
                return False, "manifest 主库哈希不一致"
            if "size" in declared:
                try:
                    declared_size = int(declared["size"])
                except (TypeError, ValueError):
                    return False, "manifest 主库大小非法"
                if declared_size != main_size:
                    return False, "manifest 主库大小不一致"
            by_path = _manifest_entries_by_path(manifest)
            ref_paths = {ref["path"] for ref in refs}
            if set(by_path) != ref_paths:
                return False, "manifest 归档集合与主库 metadata 引用不一致"
            for ref in refs:
                _validate_restore_archive(path, by_path[ref["path"]], ref)
        elif refs:
            return False, "有 history_archive 引用但缺少 manifest，不是完整备份"
        # 旧版无 manifest 且无归档引用的自包含主库备份可兼容。
        return True, "ok"
    except BackupError as exc:
        return False, str(exc)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return False, f"备份校验失败: {exc}"


def _entry_for_path(
    backups_dir: Path,
    path: Path,
    legacy_names: frozenset[str] = frozenset(),
    *,
    validate: bool = True,
) -> dict[str, Any]:
    whitelisted = path.name in legacy_names
    entry: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "kind": "unknown",
        "recognized": False,
        "legacy_release": False,
        "valid": False,
        "reason": "",
        "action": "protected",
        "size": 0,
        "mtime_ns": 0,
        "fingerprint": None,
    }
    try:
        st = os.lstat(path)
    except OSError as exc:
        entry["reason"] = f"无法读取: {exc}"
        return entry
    entry["size"] = st.st_size
    entry["mtime_ns"] = st.st_mtime_ns
    entry["fingerprint"] = _fingerprint(st, path.name)

    def blocked_whitelisted(reason: str) -> dict[str, Any]:
        entry.update(
            recognized=True,
            kind="release",
            legacy_release=True,
            reason=reason,
            action="error",
        )
        return entry

    if stat.S_ISLNK(st.st_mode):
        if whitelisted:
            return blocked_whitelisted("白名单文件是符号链接，拒绝")
        entry["reason"] = "符号链接，保护"
        return entry
    if not stat.S_ISREG(st.st_mode):
        if whitelisted:
            return blocked_whitelisted("白名单路径不是普通文件，拒绝")
        entry["reason"] = "不是普通文件，保护"
        return entry
    classified = _classify_backup(path.name)
    if classified is not None:
        entry["recognized"] = True
        entry["kind"] = classified[0]
        entry["sort_key"] = classified[1]
    elif whitelisted:
        # 旧发布备份命名不可解析，白名单内按 mtime 排序保留最近 N 份。
        entry["recognized"] = True
        entry["kind"] = "release"
        entry["legacy_release"] = True
        entry["sort_key"] = f"{st.st_mtime_ns:020d}"
    else:
        entry["reason"] = "未知/迁移备份命名，保护"
        return entry
    if not validate:
        # 全局模式先只收集元数据；仅对最终保留的最新 N 份做完整校验。
        entry["valid"] = None
        entry["reason"] = "未校验（全局模式只校验保留副本）"
        entry["action"] = "candidate"
        return entry
    valid, reason = _check_backup_file(path)
    entry["valid"] = valid
    entry["reason"] = reason
    entry["action"] = "retain" if valid else "error"
    return entry


def _missing_legacy_entry(path: Path, name: str) -> dict[str, Any]:
    return {
        "path": str(path),
        "name": name,
        "kind": "release",
        "recognized": True,
        "legacy_release": True,
        "valid": False,
        "reason": "白名单文件不存在，拒绝",
        "action": "error",
        "size": 0,
        "mtime_ns": 0,
        "fingerprint": None,
    }


def _total_rotation_inventory(
    runtime: Path,
    backups_dir: Path,
    entries: list[dict[str, Any]],
    retention: dict[str, Any],
    legacy_names: frozenset[str],
) -> dict[str, Any]:
    """全局保留：日备、发布与显式登记的旧名称共用一个保留总额度。

    只对“将要保留的最新 N 份”做完整数据库/归档校验；更旧的删除候选仅依赖
    路径、非链接和强 stat 指纹。最新保留副本无效时整批失败，一份都不删，
    也不会退而选择更旧的副本。
    """
    keep_total = retention["keep_total"]
    whitelist_errors = [
        entry
        for entry in entries
        if entry["recognized"] and entry["action"] == "error"
    ]
    candidates = [
        entry
        for entry in entries
        if entry["recognized"] and entry["action"] == "candidate"
    ]
    ordered = sorted(
        candidates,
        key=lambda item: (item["mtime_ns"], item["name"]),
        reverse=True,
    )
    retain_n = min(keep_total, len(ordered))
    window = ordered[:retain_n]
    invalid: list[dict[str, Any]] = []
    for entry in window:
        valid, reason = _check_backup_file(Path(entry["path"]))
        entry["valid"] = valid
        entry["reason"] = reason
        if valid:
            entry["action"] = "retain"
        else:
            entry["action"] = "error"
            invalid.append(entry)

    older = ordered[retain_n:]
    blocks: list[str] = []
    if invalid:
        blocks.append(
            "最新保留副本校验失败：" + ", ".join(item["name"] for item in invalid)
        )
    if whitelist_errors:
        blocks.append(
            "旧发布名单登记异常："
            + ", ".join(item["name"] for item in whitelist_errors)
        )
    sufficient = not blocks

    delete_entries: list[dict[str, Any]] = []
    if sufficient:
        for entry in older:
            entry["action"] = "delete"
            delete_entries.append(entry)
    else:
        for entry in older:
            entry["action"] = "protected"
            entry["reason"] = "全局批量未执行，保留未校验副本"

    retained = [entry for entry in entries if entry["action"] == "retain"]
    protected = [entry for entry in entries if entry["action"] == "protected"]
    errors = [entry for entry in entries if entry["action"] == "error"]
    delete_entries.sort(key=lambda item: item["name"])

    categories = {
        "total": {
            "recognized": len(ordered),
            "keep": keep_total,
            "retained": len(retained),
            "delete_count": len(delete_entries),
            "shortfall": max(0, keep_total - len(ordered)),
            "sufficient": sufficient,
        },
        "daily": {
            "recognized": sum(1 for item in candidates if item["kind"] == "daily"),
            "keep": None,
            "delete_count": sum(
                1 for item in delete_entries if item["kind"] == "daily"
            ),
        },
        "release": {
            "recognized": sum(1 for item in candidates if item["kind"] == "release"),
            "keep": None,
            "delete_count": sum(
                1 for item in delete_entries if item["kind"] == "release"
            ),
        },
    }
    used = _disk_usage(runtime) if runtime.exists() else None
    capacity = {
        "backups_bytes": _tree_bytes(backups_dir),
        "backup_archives_bytes": _tree_bytes(backups_dir / "archives"),
        "archives_bytes": _tree_bytes(runtime / "archives"),
        "delete_bytes": sum(entry["size"] for entry in delete_entries),
        "disk_total_bytes": used.total if used else 0,
        "disk_free_bytes": used.free if used else 0,
    }
    cleanup = _stale_artifact_candidates(runtime)
    cleanup_fingerprints = [item["fingerprint"] for item in cleanup]
    cleanup_names = [item["fingerprint"]["name"] for item in cleanup]
    plan = {
        "policy": "global",
        "mode": "total",
        "keep_total": keep_total,
        "keep_daily": None,
        "keep_release": None,
        "sufficient": sufficient,
        "blocked_reason": "; ".join(blocks) or None,
        "categories": categories,
        "retain": [entry["fingerprint"] for entry in retained],
        "delete": [entry["fingerprint"] for entry in delete_entries],
        "cleanup": cleanup_fingerprints,
        "protected": [entry["name"] for entry in protected],
        "errors": [entry["name"] for entry in errors],
        "legacy_release_names": sorted(legacy_names),
    }
    return {
        "runtime": str(runtime),
        "backups_dir": str(backups_dir),
        "entries": entries,
        "retained": [entry["name"] for entry in retained],
        "delete": [entry["name"] for entry in delete_entries],
        "cleanup": cleanup_names,
        "protected": [entry["name"] for entry in protected],
        "errors": [entry["name"] for entry in errors],
        "sufficient": sufficient,
        "policy": "global",
        "mode": "total",
        "keep_total": keep_total,
        "keep_daily": None,
        "keep_release": None,
        "categories": categories,
        "legacy_release_names": sorted(legacy_names),
        "plan": plan,
        "capacity": capacity,
    }


def backup_inventory(
    runtime: Path | str,
    keep_daily: int | None = None,
    keep_release: int | None = None,
    legacy_release_names: Any = None,
    keep_total: int | None = None,
) -> dict[str, Any]:
    """只读预览：精确清单、删除候选、保护项与容量信息。

    默认使用全局总量策略：日备与发布备份共享 ``DEFAULT_KEEP_TOTAL`` 份额度。
    显式传入任一分类参数时保持旧的分类保留语义。
    """
    retention = _resolve_retention(keep_daily, keep_release, keep_total)
    keep_daily = retention["keep_daily"]
    keep_release = retention["keep_release"]
    runtime = Path(runtime)
    if legacy_release_names is None:
        # 默认使用已登记名单；配置损坏必须显式失败，不能当作空名单。
        legacy_names = _read_allowlist(runtime)
    else:
        legacy_names = _normalize_legacy_release_names(legacy_release_names)
    backups_dir = runtime / "backups"
    entries: list[dict[str, Any]] = []

    if runtime.exists() and not runtime.is_dir():
        raise BackupError(f"运行目录不是目录：{runtime}")
    if backups_dir.is_symlink():
        raise BackupError(f"备份目录不能是符号链接：{backups_dir}")
    if os.path.lexists(backups_dir) and not backups_dir.is_dir():
        raise BackupError(f"备份路径不是目录：{backups_dir}")
    if backups_dir.is_dir():
        try:
            children = sorted(backups_dir.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise BackupError(f"备份目录不可读：{backups_dir}") from exc
        for child in children:
            entries.append(
                _entry_for_path(
                    backups_dir,
                    child,
                    legacy_names,
                    validate=retention["policy"] == "category",
                )
            )
    seen_names = {entry["name"] for entry in entries}
    for name in sorted(legacy_names - seen_names):
        entries.append(_missing_legacy_entry(backups_dir / name, name))

    if retention["mode"] == "total":
        return _total_rotation_inventory(
            runtime, backups_dir, entries, retention, legacy_names
        )

    recognized = [entry for entry in entries if entry["recognized"]]
    daily = [entry for entry in recognized if entry["kind"] == "daily"]
    # Explicitly enrolled old release files share the same retention budget as
    # new release files. Separate budgets would silently double storage.
    release = [entry for entry in recognized if entry["kind"] == "release"]
    daily_valid = [entry for entry in daily if entry["valid"]]
    release_valid = [entry for entry in release if entry["valid"]]

    def category_state(
        valid: list[dict[str, Any]],
        candidates: list[dict[str, Any]],
        keep: int,
    ) -> dict[str, Any]:
        available = len(valid)
        ok = (not candidates) or available >= keep
        return {
            "available": available,
            "recognized": len(candidates),
            "keep": keep,
            "shortfall": 0 if ok else keep - available,
            "sufficient": ok,
            "delete_count": 0,
        }

    categories = {
        "daily": category_state(daily_valid, daily, keep_daily),
        "release": category_state(release_valid, release, keep_release),
    }
    blocks: list[str] = []
    for key, label in (
        ("daily", "daily"),
        ("release", "release"),
    ):
        category = categories[key]
        if not category["sufficient"]:
            blocks.append(
                f"{label} 有效副本不足：{category['available']}<{category['keep']}"
            )
    # 顶层 sufficient 只是汇总状态；是否删除由各类别独立决定。
    sufficient = not blocks

    def order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            items,
            key=lambda item: ((item["mtime_ns"], item["name"]) if item["kind"] == "release"
                              else (item.get("sort_key", ""), item["mtime_ns"], item["name"])),
            reverse=True,
        )

    delete_entries: list[dict[str, Any]] = []
    for valid, category in (
        (daily_valid, categories["daily"]),
        (release_valid, categories["release"]),
    ):
        if not category["sufficient"]:
            # 本组有效副本不足：保留本组全部有效副本，不删除任何一份。
            continue
        for entry in order(valid)[category["keep"]:]:
            entry["action"] = "delete"
            delete_entries.append(entry)
            category["delete_count"] += 1

    retained = [entry for entry in entries if entry["action"] == "retain"]
    protected = [entry for entry in entries if entry["action"] == "protected"]
    errors = [entry for entry in entries if entry["action"] == "error"]
    delete_entries.sort(key=lambda item: item["name"])

    used = _disk_usage(runtime) if runtime.exists() else None
    capacity = {
        "backups_bytes": _tree_bytes(backups_dir),
        "backup_archives_bytes": _tree_bytes(backups_dir / "archives"),
        "archives_bytes": _tree_bytes(runtime / "archives"),
        "delete_bytes": sum(entry["size"] for entry in delete_entries),
        "disk_total_bytes": used.total if used else 0,
        "disk_free_bytes": used.free if used else 0,
    }
    cleanup = _stale_artifact_candidates(runtime)
    cleanup_fingerprints = [item["fingerprint"] for item in cleanup]
    cleanup_names = [item["fingerprint"]["name"] for item in cleanup]
    plan = {
        "policy": "category",
        "mode": "category",
        "keep_total": None,
        "keep_daily": keep_daily,
        "keep_release": keep_release,
        "sufficient": sufficient,
        "blocked_reason": "; ".join(blocks) or None,
        "categories": categories,
        "retain": [entry["fingerprint"] for entry in retained],
        "delete": [entry["fingerprint"] for entry in delete_entries],
        "cleanup": cleanup_fingerprints,
        "protected": [entry["name"] for entry in protected],
        "errors": [entry["name"] for entry in errors],
        "legacy_release_names": sorted(legacy_names),
    }
    return {
        "runtime": str(runtime),
        "backups_dir": str(backups_dir),
        "entries": entries,
        "retained": [entry["name"] for entry in retained],
        "delete": [entry["name"] for entry in delete_entries],
        "cleanup": cleanup_names,
        "protected": [entry["name"] for entry in protected],
        "errors": [entry["name"] for entry in errors],
        "sufficient": sufficient,
        "policy": "category",
        "mode": "category",
        "keep_total": None,
        "keep_daily": keep_daily,
        "keep_release": keep_release,
        "categories": categories,
        "legacy_release_names": sorted(legacy_names),
        "plan": plan,
        "capacity": capacity,
    }


def _expected_fingerprints(
    expected_plan: Any, key: str = "delete"
) -> list[dict[str, Any]] | None:
    plan = expected_plan
    if isinstance(plan, dict) and "plan" in plan:
        plan = plan["plan"]
    if isinstance(plan, dict):
        if key not in plan:
            return None
        items = plan.get(key)
    elif isinstance(plan, list) and key == "delete":
        items = plan
    else:
        raise ValueError("expected_plan 必须是预览结果、plan 字典或删除清单")
    if not isinstance(items, list):
        raise ValueError(f"expected_plan.{key} 必须是列表")
    result: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            result.append({"name": item})
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            result.append(
                {
                    field: item[field]
                    for field in ("name", "size", "mtime_ns", "inode", "device")
                    if field in item
                }
            )
        else:
            raise ValueError(
                f"expected_plan.{key} 项必须是文件名字符串或含 name 的字典"
            )
    return result


def _compare_fingerprint_list(
    actual: list[dict[str, Any]],
    expected: list[dict[str, Any]],
    label: str,
) -> None:
    if [item["name"] for item in actual] != [item["name"] for item in expected]:
        raise RotationConflict(f"清理计划已变化：{label}列表不一致")
    for current, planned in zip(actual, expected):
        for field, value in planned.items():
            if current.get(field) != value:
                raise RotationConflict(
                    f"清理计划已变化：{label} {current['name']} 的 {field} 不一致"
                )


def _compare_expected(
    preview: dict[str, Any],
    expected_plan: Any,
    retention: dict[str, Any],
    legacy_names: frozenset[str],
) -> None:
    plan = expected_plan
    if isinstance(plan, dict) and "plan" in plan:
        if "runtime" in plan:
            try:
                expected_runtime = Path(plan["runtime"]).resolve()
            except (OSError, TypeError) as exc:
                raise RotationConflict("清理计划 runtime 非法") from exc
            if expected_runtime != Path(preview["runtime"]).resolve():
                raise RotationConflict("清理计划 runtime 与当前运行目录不一致")
        plan = plan["plan"]
    if retention["mode"] == "total":
        # 全局计划必须自带模式标记；旧分类计划没有该标记，绝不能被误执行。
        if not isinstance(plan, dict):
            raise RotationConflict("全局清理计划必须是包含 mode/policy 的字典")
        if plan.get("policy") != "global" or plan.get("mode") != "total":
            raise RotationConflict(
                "清理计划不是全局总量计划，拒绝按全局模式执行"
            )
        if plan.get("keep_total") != retention["keep_total"]:
            raise RotationConflict("清理计划 keep_total 与本次参数不一致")
    elif isinstance(plan, dict):
        policy = plan.get("policy")
        mode = plan.get("mode")
        if policy is not None and policy != "category":
            raise RotationConflict("清理计划是全局总量计划，拒绝按分类模式执行")
        if mode is not None and mode != "category":
            raise RotationConflict("清理计划是全局总量计划，拒绝按分类模式执行")
        for key, expected_value in (
            ("keep_daily", retention["keep_daily"]),
            ("keep_release", retention["keep_release"]),
        ):
            if key in plan and plan[key] != expected_value:
                raise RotationConflict(f"清理计划 {key} 与本次参数不一致")
    if isinstance(plan, dict) and "legacy_release_names" in plan:
        names = plan["legacy_release_names"]
        if not isinstance(names, list) or set(map(str, names)) != set(legacy_names):
            raise RotationConflict("清理计划 legacy_release_names 与本次白名单不一致")

    actual_delete = [
        entry["fingerprint"]
        for entry in preview["entries"]
        if entry["action"] == "delete"
    ]
    expected_delete = _expected_fingerprints(expected_plan, "delete") or []
    _compare_fingerprint_list(actual_delete, expected_delete, "删除候选")

    expected_retain = _expected_fingerprints(expected_plan, "retain")
    if expected_retain is not None:
        actual_retain = [
            entry["fingerprint"]
            for entry in preview["entries"]
            if entry["action"] == "retain"
        ]
        _compare_fingerprint_list(actual_retain, expected_retain, "保留副本")

    expected_cleanup = _expected_fingerprints(expected_plan, "cleanup")
    if expected_cleanup is not None:
        actual_cleanup = _expected_fingerprints(preview, "cleanup") or []
        _compare_fingerprint_list(actual_cleanup, expected_cleanup, "清理残留")


def apply_rotation(
    runtime: Path | str,
    keep_daily: int | None = None,
    keep_release: int | None = None,
    expected_plan: Any = None,
    legacy_release_names: Any = None,
    keep_total: int | None = None,
    *,
    before_delete: Callable[[list[Path], list[Path]], None] | None = None,
) -> dict[str, Any]:
    """显式执行清理：重新校验候选身份与保留副本后才删除明确候选。

    默认全局保留最新 ``DEFAULT_KEEP_TOTAL`` 份；显式分类参数保持旧语义。
    """
    retention = _resolve_retention(keep_daily, keep_release, keep_total)
    runtime = Path(runtime)
    if not runtime.is_dir():
        raise BackupError(f"运行目录不存在：{runtime}")

    with maintenance_lock(runtime):
        if legacy_release_names is None:
            effective_names = _read_allowlist(runtime)
        else:
            # 显式 iterable 表示本次精确名单（空列表即清空登记）。
            effective_names = _normalize_legacy_release_names(legacy_release_names)
        preview = backup_inventory(
            runtime,
            keep_daily=retention["keep_daily"],
            keep_release=retention["keep_release"],
            legacy_release_names=effective_names,
            keep_total=retention["keep_total"],
        )
        if expected_plan is not None:
            _compare_expected(preview, expected_plan, retention, effective_names)
        cleanup_expected = _expected_fingerprints(preview, "cleanup") or []

        delete_entries = [
            entry for entry in preview["entries"] if entry["action"] == "delete"
        ]
        retain_entries = [
            entry for entry in preview["entries"] if entry["action"] == "retain"
        ]

        # Extra business checks run under the same lock, before final stat
        # checks and before any deletion. A rejected replacement keeps both.
        if delete_entries and before_delete is not None:
            before_delete([Path(e["path"]) for e in retain_entries],
                          [Path(e["path"]) for e in delete_entries])

        backups_dir = (runtime / "backups").resolve()
        # 先完整校验，任何异常都不删除文件。
        for entry in delete_entries:
            path = Path(entry["path"])
            if path.parent.resolve() != backups_dir:
                raise RotationConflict(f"清理候选越界：{path}")
            if (
                _classify_backup(path.name) is None
                and path.name not in effective_names
            ):
                raise RotationConflict(f"清理候选命名非法：{path}")
            try:
                st = os.lstat(path)
            except OSError as exc:
                raise RotationConflict(f"清理候选已变化或消失：{path}") from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise RotationConflict(f"清理候选不再是普通文件：{path}")
            if _fingerprint(st, path.name) != entry["fingerprint"]:
                raise RotationConflict(f"清理候选 stat 已变化：{path}")
        for entry in retain_entries:
            path = Path(entry["path"])
            try:
                st = os.lstat(path)
            except OSError as exc:
                raise RotationConflict(f"保留副本已变化或消失：{path}") from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise RotationConflict(f"保留副本已不再是普通文件：{path}")
            if _fingerprint(st, path.name) != entry["fingerprint"]:
                raise RotationConflict(f"保留副本 stat 已变化：{path}")
            # 全局模式的 inventory 已对保留副本做过完整校验；这里只确认
            # 强指纹未变，避免同一批次重复扫描整个数据库。
            if retention["policy"] == "category":
                valid, reason = _check_backup_file(path)
                if not valid:
                    raise RotationConflict(f"保留副本校验失败：{path}（{reason}）")

        # 删除前先可靠登记名单；登记失败则一份都不删。全局模式下待删旧副本
        # 可能已损坏，只做路径/非链接/普通文件的元数据登记。
        registered_before = _read_allowlist(runtime)
        safe_names = _validated_allowlist_names(
            runtime,
            effective_names,
            metadata_only=retention["mode"] == "total",
        )
        registration_changed = safe_names != registered_before
        if registration_changed:
            _write_allowlist(runtime, safe_names)

        freed = 0
        deleted: list[str] = []
        metadata_deleted: list[str] = []
        try:
            for entry in delete_entries:
                path = Path(entry["path"])
                st = os.lstat(path)
                # 删除前再次核对，缩小 TOCTOU 窗口。
                if _fingerprint(st, path.name) != entry["fingerprint"]:
                    raise RotationConflict(f"清理候选 stat 已变化：{path}")
                os.unlink(path)
                freed += st.st_size
                deleted.append(path.name)
                metadata_deleted.extend(_remove_deleted_backup_metadata(path, backups_dir))
        except BaseException:
            # 失败时保留安全名单：未删除则恢复旧名单；部分删除则剔除已删项。
            if registration_changed or deleted:
                rollback = (
                    safe_names - set(deleted) if deleted else registered_before
                )
                try:
                    _write_allowlist(runtime, rollback)
                except BackupError as rollback_exc:
                    raise BackupError(
                        "轮换失败，且旧发布名单未能回滚：" + str(rollback_exc)
                    ) from rollback_exc
            raise
        if deleted or metadata_deleted:
            _fsync_dir(runtime / "backups")
        cleanup = _cleanup_stale_artifacts(runtime, expected=cleanup_expected)

        # 成功后收敛名单：合法轮换删除的旧发布项不再制造缺失告警。
        remaining = safe_names - set(deleted)
        allowlist_error = None
        if remaining != safe_names:
            try:
                _write_allowlist(runtime, remaining)
            except BackupError as exc:
                allowlist_error = str(exc)
        return {
            "deleted": deleted,
            "freed_bytes": freed,
            "metadata_deleted": metadata_deleted,
            "cleaned_artifacts": cleanup["removed"],
            "cleanup_errors": cleanup["errors"],
            "retained": preview["retained"],
            "protected": preview["protected"],
            "errors": preview["errors"],
            "sufficient": preview["sufficient"],
            "policy": retention["policy"],
            "mode": retention["mode"],
            "keep_total": retention["keep_total"],
            "keep_daily": retention["keep_daily"],
            "keep_release": retention["keep_release"],
            "blocked": preview["plan"]["blocked_reason"],
            "categories": preview["plan"]["categories"],
            "legacy_release_names": sorted(effective_names),
            "allowlist_registered": sorted(remaining),
            "allowlist_error": allowlist_error,
            "plan_matched": expected_plan is not None,
        }


# ---------------------------------------------------------------------------
# 公开 API：容量
# ---------------------------------------------------------------------------

def _capacity_connection(db: Path) -> sqlite3.Connection:
    uri = db.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    except sqlite3.Error as error:
        raise BackupError("无法读取包含 WAL 的实时容量状态") from error


def capacity_status(
    runtime: Path | str, reserve_bytes: int = RESERVE_BYTES
) -> dict[str, Any]:
    """只读容量状态；缺失数据库时报错且绝不创建。"""
    reserve = _validate_reserve(reserve_bytes)
    runtime = Path(runtime)
    db = runtime / DB_NAME
    if not os.path.lexists(db):
        raise BackupError(f"数据库不存在，容量查询拒绝创建空库：{db}")
    if not _is_regular_file(db):
        raise BackupError(f"数据库不是普通文件：{db}")

    conn = _capacity_connection(db)
    try:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
    finally:
        conn.close()

    db_size = db.stat().st_size
    wal_path = Path(str(db) + "-wal")
    wal_size = wal_path.stat().st_size if _is_regular_file(wal_path) else 0
    backups_dir = runtime / "backups"
    archives_dir = runtime / "archives"
    usage = _disk_usage(runtime)
    backups_bytes = _tree_bytes(backups_dir)
    archives_bytes = _tree_bytes(archives_dir)

    alerts: list[str] = []
    if usage.free < reserve:
        alerts.append("disk_free_below_reserve")
    if usage.free - db_size < reserve:
        alerts.append("database_near_disk_limit")
    if page_count > 0 and freelist_count / page_count >= 0.2:
        alerts.append("freelist_ratio_high")
    if wal_size >= 256 * 1024 * 1024:
        alerts.append("wal_size_large")
    if not backups_dir.is_dir():
        alerts.append("backups_directory_missing")

    return {
        "runtime": str(runtime),
        "database": str(db),
        "size_bytes": db_size,
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist_count,
        "used_bytes": max(0, page_count - freelist_count) * page_size,
        "reclaimable_bytes": freelist_count * page_size,
        "wal_bytes": wal_size,
        "journal_mode": journal_mode,
        "backups_bytes": backups_bytes,
        "backup_archives_bytes": _tree_bytes(backups_dir / "archives"),
        "archives_bytes": archives_bytes,
        "disk_total_bytes": usage.total,
        "disk_free_bytes": usage.free,
        "reserve_bytes": reserve,
        "alerts": alerts,
    }


def capacity_budget(
    runtime: Path | str,
    required_bytes: int,
    reserve_bytes: int = RESERVE_BYTES,
) -> dict[str, Any]:
    """归档/备份前预算检查（只读，不创建任何文件）。"""
    if type(required_bytes) is bool or not isinstance(required_bytes, int):
        raise ValueError(f"required_bytes 必须是非负整数：{required_bytes!r}")
    if required_bytes < 0:
        raise ValueError(f"required_bytes 不能为负数：{required_bytes!r}")
    reserve = _validate_reserve(reserve_bytes)
    runtime = Path(runtime)
    if not runtime.exists():
        raise BackupError(f"运行目录不存在：{runtime}")
    usage = _disk_usage(runtime)
    remaining = usage.free - required_bytes
    return {
        "ok": remaining >= reserve,
        "required_bytes": required_bytes,
        "reserve_bytes": reserve,
        "disk_total_bytes": usage.total,
        "disk_free_bytes": usage.free,
        "remaining_after_bytes": remaining,
        "deficit_bytes": max(0, reserve - remaining),
    }


def ensure_capacity_budget(
    runtime: Path | str,
    required_bytes: int,
    reserve_bytes: int = RESERVE_BYTES,
) -> dict[str, Any]:
    """预算不足时抛 ``BackupError``，否则返回预算结果。"""
    result = capacity_budget(runtime, required_bytes, reserve_bytes)
    if not result["ok"]:
        raise BackupError(
            "磁盘可用空间不足：需要 "
            f"{result['required_bytes'] + result['reserve_bytes']} 字节，"
            f"当前可用 {result['disk_free_bytes']} 字节"
        )
    return result


def verified_document_copy(path: Path | str, key: str, expected: Any) -> dict[str, Any]:
    """Bind a just-validated backup to the actual document inside the copy."""
    path = Path(path)
    manifest = manifest_path(path)
    if not manifest.is_file() or manifest.is_symlink() or path.is_symlink() or _sidecars(path):
        raise BackupError("备份文件或清单不可用")
    conn = _connect_ro(path)
    try:
        row = conn.execute("SELECT payload_json FROM documents WHERE document_key=?", (key,)).fetchone()
        if not row or json.loads(row[0]) != expected:
            raise BackupError("备份中复盘记录与源记录不一致")
    finally:
        conn.close()
    return {"sha256": manifest.stem, "file": _fingerprint(path.stat(), path.name),
            "manifest": _fingerprint(manifest.stat(), manifest.name)}


def matches_backup_files(runtime: Path, receipt: dict[str, Any]) -> bool:
    """Cheap health check between full validations. Never open a receipt-supplied path."""
    path = Path(receipt.get("path") or "")
    sha = receipt.get("sha256") or ""
    if path.parent != runtime / "backups" or not re.fullmatch("[a-f0-9]{64}", sha):
        return False
    manifest = _manifest_dir(path) / (sha + ".json")
    try:
        return (not _sidecars(path) and not manifest.parent.is_symlink()
                and receipt.get("file") == _fingerprint(path.lstat(), path.name)
                and receipt.get("manifest") == _fingerprint(manifest.lstat(), manifest.name))
    except OSError:
        return False
