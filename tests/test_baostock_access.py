from datetime import datetime
from pathlib import Path
import json
import tempfile
import unittest

from tools.baostock_access import CN, CollectorBusy, RequestBudget, collector_lease


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 11, 22, 23, 59, 58, tzinfo=CN).timestamp()
        self.waits = []

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds

    def budget(self, **kwargs):
        return RequestBudget(self.root, clock=lambda: self.now, sleep=self.sleep, **kwargs)

    def state(self):
        return json.loads((self.root / 'baostock-request-budget.json').read_text())

    def test_restarts_share_request_count_and_minimum_interval(self):
        self.budget().before_send()
        self.budget().before_send()
        self.assertEqual(sum(self.waits), 2)
        # Midnight is reached: quota resets in China time, pacing does not.
        self.assertEqual(self.state()['requests'], 1)
        self.assertEqual(self.state()['limit'], 35000)
        self.assertEqual(self.state()['day'], '2026-11-23')

    def test_bootstrap_has_smaller_budget_and_persists_across_instances(self):
        self.now -= 3600
        self.budget().before_send()
        self.budget().before_send()
        self.assertEqual(self.state()['requests'], 2)
        self.assertEqual(self.state()['limit'], 2000)

    def test_quota_exhaustion_waits_until_new_day_without_consuming_requests(self):
        self.budget(first_day_limit=1).before_send()
        self.budget(first_day_limit=1).before_send()
        self.assertEqual(self.state()['day'], '2026-11-23')
        self.assertEqual(self.state()['requests'], 1)
        self.assertEqual(sum(self.waits), 2)

    def test_malformed_ledger_is_not_reset(self):
        path = self.root / 'baostock-request-budget.json'
        path.write_text('{bad')
        with self.assertRaises(ValueError):
            self.budget().before_send()
        self.assertEqual(path.read_text(), '{bad')

    def test_guard_rejects_unsafe_limits(self):
        for kwargs in [{'interval': 0.1}, {'interval': float('nan')},
                       {'daily_limit': 50000}, {'first_day_limit': 50001}]:
            with self.assertRaises(ValueError):
                self.budget(**kwargs)

    def test_lease_prevents_second_login_owner_and_releases_on_error(self):
        with self.assertRaisesRegex(RuntimeError, 'forced'):
            with collector_lease(self.root):
                with self.assertRaises(CollectorBusy):
                    with collector_lease(self.root):
                        self.fail('two owners')
                raise RuntimeError('forced')
        with collector_lease(self.root):
            pass


if __name__ == '__main__':
    unittest.main()
