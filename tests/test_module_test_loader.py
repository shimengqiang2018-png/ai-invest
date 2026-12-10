"""Module collection must not change the caller's unittest discovery root."""
import unittest
import importlib
from pathlib import Path
import sys
from unittest.mock import patch
from tests import test_business_modules as collector


class ModuleCollectionTests(unittest.TestCase):
    def test_nested_discovery_keeps_outer_loader_root(self):
        loader = unittest.TestLoader()
        loader._top_level_dir = 'original-root'

        def discover(current, start, pattern=None, top_level_dir=None):
            current._top_level_dir = top_level_dir
            return unittest.TestSuite()

        with patch.object(unittest.TestLoader, 'discover', discover):
            collector.load_tests(loader, unittest.TestSuite(), 'test*.py')
        self.assertEqual(loader._top_level_dir, 'original-root')

    def test_nested_discovery_cannot_shadow_shared_test_package(self):
        root = Path(__file__).resolve().parents[1]

        def discover(current, start, pattern=None, top_level_dir=None):
            sys.path.insert(0, str(Path(start).parent))
            package = importlib.import_module('tests')
            self.assertEqual(Path(package.__file__).resolve(), root / 'tests/__init__.py')
            return unittest.TestSuite()

        with patch.object(sys, 'path', list(sys.path)), \
             patch.object(unittest.TestLoader, 'discover', discover):
            collector.load_tests(unittest.TestLoader(), unittest.TestSuite(), 'test*.py')
