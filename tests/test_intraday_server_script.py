"""Exercise the server wrapper's argument passing without touching the server."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'intraday-t-server.sh'


class ServerScriptTests(unittest.TestCase):
    def run_script(self, *args):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / 'bin'
            bin_dir.mkdir()
            record = Path(tmp) / 'runuser-args.txt'
            stub = bin_dir / 'runuser'
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$RECORD"\nexit 0\n')
            stub.chmod(0o755)
            env = {**os.environ, 'PATH': str(bin_dir) + os.pathsep + os.environ.get('PATH', ''),
                   'RECORD': str(record)}
            result = subprocess.run(['sh', str(SCRIPT), *args], capture_output=True, text=True, env=env)
            forwarded = record.read_text().splitlines() if record.exists() else []
            return result, forwarded

    def test_buy_forwards_optional_request_id(self):
        result, forwarded = self.run_script('buy', '3.670', '500', '2026-11-12_sh513310',
                                            '20261112-buy-0001')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--fill', forwarded)
        self.assertEqual(forwarded[forwarded.index('--fill') + 1], 'buy')
        self.assertEqual(forwarded[forwarded.index('--price') + 1], '3.670')
        self.assertEqual(forwarded[forwarded.index('--quantity') + 1], '500')
        self.assertEqual(forwarded[forwarded.index('--plan') + 1], '2026-11-12_sh513310')
        self.assertEqual(forwarded[forwarded.index('--request-id') + 1], '20261112-buy-0001')
        self.assertNotIn('警告', result.stderr)

    def test_legacy_buy_without_id_warns_but_still_forwards(self):
        result, forwarded = self.run_script('buy', '3.670', '500', '2026-11-12_sh513310')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--fill', forwarded)
        self.assertNotIn('--request-id', forwarded)
        self.assertIn('未提供操作编号', result.stderr)
        self.assertIn('重复执行会重复登记成交', result.stderr)

    def test_keep_reduction_accepts_optional_request_id(self):
        result, forwarded = self.run_script('keep-reduction', '2026-11-12_sh513310',
                                            '20261112-reduce-0001')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--keep-reduction', forwarded)
        self.assertEqual(forwarded[forwarded.index('--plan') + 1], '2026-11-12_sh513310')
        self.assertEqual(forwarded[forwarded.index('--request-id') + 1], '20261112-reduce-0001')

    def test_legacy_keep_reduction_without_id_warns_but_still_forwards(self):
        result, forwarded = self.run_script('keep-reduction', '2026-11-12_sh513310')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--keep-reduction', forwarded)
        self.assertNotIn('--request-id', forwarded)
        self.assertIn('未提供操作编号', result.stderr)

    def test_wrong_argument_counts_still_fail_with_usage(self):
        for args, marker in ((('buy', '3.670'), '用法'), (('buy', '1', '2', '3', '4', '5'), '用法'),
                             (('keep-reduction',), '用法'), (('keep-reduction', 'a', 'b', 'c'), '用法')):
            with self.subTest(args=args):
                result, forwarded = self.run_script(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(marker, result.stderr)
                self.assertEqual(forwarded, [])


if __name__ == '__main__':
    unittest.main()
