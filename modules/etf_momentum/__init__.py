"""etf momentum business module.

Path contract after the 2026-12-10 restructure:

* REPO_ROOT            repository root (all shared data / tools live here)
* MODULE_ROOT          modules/etf_momentum
* DASHBOARD_ROOT       modules/etf_momentum/dashboard
* MODULE_CACHE_DIR     modules/etf_momentum/data/cache  (module's own default)
* LEGACY_CACHE_DIR     <repo>/data/cache                (read-only fallback)

The legacy repo cache is never deleted and is consulted only when a key is
missing from the module cache. Writes always target MODULE_CACHE_DIR.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = MODULE_ROOT.parent.parent
DASHBOARD_ROOT = MODULE_ROOT / "dashboard"

MODULE_CACHE_DIR = Path(os.environ.get("AI_INVEST_MOMENTUM_CACHE_DIR", str(MODULE_ROOT / "data" / "cache")))
LEGACY_CACHE_DIR = REPO_ROOT / "data" / "cache"


def ensure_repo_root_on_syspath() -> None:
    """Make `from modules.etf_momentum...` work for direct script execution."""
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def resolve_cache_path(filename: str) -> Path:
    """Return an existing cache file (module cache first, legacy read fallback.

    If neither copy exists, return the module-cache path so callers can create
    it there. Legacy files are only ever read, never moved or deleted.
    """
    new_path = MODULE_CACHE_DIR / filename
    if new_path.exists():
        return new_path
    legacy_path = LEGACY_CACHE_DIR / filename
    if legacy_path.exists():
        return legacy_path
    return new_path


def glob_cache(pattern: str) -> list[Path]:
    """Glob both cache directories, module cache first, de-duplicated by name."""
    found: dict[str, Path] = {}
    for directory in (MODULE_CACHE_DIR, LEGACY_CACHE_DIR):
        for path in sorted(directory.glob(pattern)):
            found.setdefault(path.name, path)
    return list(found.values())


def seed_module_cache_from_legacy(pattern: str) -> int:
    """Copy (never move/delete) matching legacy cache files into module cache.

    Lets consumers that only accept a single cache directory keep reading
    historical data after the move while all new writes go to the module dir.
    """
    copied = 0
    for path in LEGACY_CACHE_DIR.glob(pattern):
        target = MODULE_CACHE_DIR / path.name
        if not target.exists():
            MODULE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            copied += 1
    return copied


def resolve_script(name: str) -> Path:
    """Locate an existing dashboard command under its owning code directory."""
    if Path(name).name != name or not name.endswith(".py"):
        raise ValueError("Invalid dashboard command")
    for directory in (MODULE_ROOT, DASHBOARD_ROOT, REPO_ROOT / "tools"):
        candidate = directory / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(name)
