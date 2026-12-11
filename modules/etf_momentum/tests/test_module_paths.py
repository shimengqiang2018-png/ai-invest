"""Exercise relocated commands and legacy cache read compatibility."""
from pathlib import Path
import tempfile
import os
import subprocess
import sys
import unittest
from unittest.mock import patch
from modules import etf_momentum as module


class ModulePathsTests(unittest.TestCase):
    def test_momentum_command_uses_module(self):
        self.assertEqual(module.resolve_script('momentum_signal.py').parent, module.MODULE_ROOT)

    def test_dashboard_command_uses_dashboard(self):
        self.assertEqual(module.resolve_script('walkforward_fixed.py').parent, module.DASHBOARD_ROOT)

    def test_common_command_uses_shared_tools(self):
        self.assertEqual(module.resolve_script('etf_market_data.py').parent, module.REPO_ROOT / 'tools')

    def test_command_cannot_escape_directory(self):
        with self.assertRaises(ValueError):
            module.resolve_script('../momentum_signal.py')

    def test_missing_command_fails_explicitly(self):
        with self.assertRaises(FileNotFoundError):
            module.resolve_script('removed-command.py')

    def test_legacy_cache_is_read_without_moving_or_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            new, old = Path(directory)/'new', Path(directory)/'old'
            old.mkdir(); (old/'key.json').write_text('old')
            with patch.object(module, 'MODULE_CACHE_DIR', new), patch.object(module, 'LEGACY_CACHE_DIR', old):
                self.assertEqual(module.resolve_cache_path('key.json'), old/'key.json')
                self.assertFalse(new.exists())
                new.mkdir(); (new/'key.json').write_text('new')
                self.assertEqual(module.resolve_cache_path('key.json'), new/'key.json')
                self.assertEqual((old/'key.json').read_text(), 'old')

    def test_metadata_paths_preserve_names_and_t0_classification(self):
        from modules.etf_momentum import grid_trading, momentum_pool, momentum_etf_backtest
        self.assertTrue(grid_trading._is_t0('513100'))
        self.assertNotEqual(momentum_pool._load_name_map().get('513100'), '513100')
        self.assertTrue(momentum_pool._load_name_map().get('513100'))
        self.assertTrue(Path(momentum_etf_backtest._META_FILE).is_file())

    def test_direct_clis_work_outside_checkout_without_pythonpath(self):
        environment = dict(os.environ)
        environment.pop('PYTHONPATH', None)
        with tempfile.TemporaryDirectory() as directory:
            for name in ('grid_trading.py', 'monitor_alert.py', 'walk_forward.py', 'enumerate_pool_backtest.py'):
                result = subprocess.run([sys.executable, str(module.MODULE_ROOT/name), '--help'],
                                        cwd=directory, env=environment, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_empty_legacy_cache_does_not_create_module_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            new, old = Path(directory)/'new', Path(directory)/'old'
            old.mkdir()
            with patch.object(module, 'MODULE_CACHE_DIR', new), patch.object(module, 'LEGACY_CACHE_DIR', old):
                self.assertEqual(module.seed_module_cache_from_legacy('*.json'), 0)
                self.assertFalse(new.exists())
