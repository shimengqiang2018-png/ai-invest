"""Include business-owned regression suites in the repository test command."""
from pathlib import Path
import unittest


def load_tests(loader, tests, pattern):
    root = Path(__file__).resolve().parents[1]
    suite = unittest.TestSuite()
    for name in ('overnight', 'etf_workspace', 'etf_momentum'):
        suite.addTests(loader.discover(str(root / 'modules' / name / 'tests'),
                                      pattern=pattern or 'test*.py', top_level_dir=str(root)))
    return suite
