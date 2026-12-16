"""Expose every DBP module test to repository-wide unittest discovery."""
from pathlib import Path
import sys
import unittest

# Resolve the repository root from this file so discovery works regardless of
# the caller's working directory. Loading the shared `tests` package first
# prevents a module's tests/ directory from shadowing it on sys.path.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_DBP_TESTS = _ROOT / 'modules' / 'etf_workspace' / 'dbp' / 'tests'


def load_tests(loader, tests, pattern):
    """Dynamically collect all DBP module tests under the package root.

    A fresh TestLoader is used on purpose: TestLoader.discover mutates the
    loader's _top_level_dir, and reusing the caller's loader would corrupt the
    outer discovery root (and risk recursive/repeated collection).
    """
    module_loader = unittest.TestLoader()
    return module_loader.discover(
        str(_DBP_TESTS),
        pattern=pattern or 'test*.py',
        top_level_dir=str(_ROOT),
    )
