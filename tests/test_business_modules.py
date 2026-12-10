"""Include business-owned regression suites in the repository test command."""
from pathlib import Path
import sys
import unittest

# Strategy scripts can add their own module directory to sys.path. Load the
# shared tests package first so its name cannot bind to a module's tests/.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
import tests as _infrastructure_tests


def load_tests(loader, tests, pattern):
    root = _ROOT
    suite = unittest.TestSuite()
    for name in ('overnight', 'etf_workspace', 'etf_momentum'):
        module_loader = unittest.TestLoader()
        suite.addTests(module_loader.discover(str(root / 'modules' / name / 'tests'),
                                      pattern=pattern or 'test*.py', top_level_dir=str(root)))
    return suite
