import logging
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from tools import service_logging


class ServiceLoggingTests(unittest.TestCase):
    def setUp(self):
        service_logging.reset()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(service_logging.reset)
        self.root = Path(self.temp.name)
        self.today = datetime.now(service_logging.CN)

    def day(self, offset=0):
        return (self.today + timedelta(days=offset)).strftime("%Y-%m-%d")

    def test_writes_daily_file_and_keeps_three_most_recent(self):
        for offset in range(1, 6):
            (self.root / ("unit-%s.log" % self.day(-offset))).write_text("old\n")
        logger = service_logging.setup("unit", root=self.root)
        logger.info("hello")
        for handler in logging.getLogger().handlers:
            handler.flush()

        current = self.root / ("unit-%s.log" % self.day())
        self.assertTrue(current.is_file())
        self.assertIn("hello", current.read_text())
        kept = sorted(path.name for path in self.root.glob("unit-*.log"))
        self.assertEqual(kept, sorted("unit-%s.log" % self.day(-n) for n in (0, 1, 2)))

    def test_redact_masks_webhooks_keys_and_passwords(self):
        text = ("失败 https://open.feishu.cn/open-apis/bot/v2/hook/abc123 "
                "key=sk-abcdefghijklmnop password=hunter2 token: xyz")
        cleaned = service_logging.redact(text)
        self.assertNotIn("abc123", cleaned)
        self.assertNotIn("sk-abcdefghijklmnop", cleaned)
        self.assertNotIn("hunter2", cleaned)
        self.assertNotIn("xyz", cleaned)
        self.assertIn("[webhook已隐藏]", cleaned)

    def test_file_handler_redacts_even_when_caller_forgets(self):
        logger = service_logging.setup("secret", root=self.root, console=False)
        logger.info("hook https://open.feishu.cn/open-apis/bot/v2/hook/abc123 "
                    "password=hunter2")
        for handler in logger.handlers:
            handler.flush()
        text = (self.root / ("secret-%s.log" % self.day())).read_text()
        self.assertNotIn("abc123", text)
        self.assertNotIn("hunter2", text)

    def test_unwritable_directory_falls_back_to_stderr(self):
        blocker = self.root / "not-a-directory"
        blocker.write_text("x")
        logger = service_logging.setup("fallback", root=blocker)
        logger.info("still works")
        self.assertTrue(any(getattr(handler, "_ai_invest_handler", False)
                            for handler in logger.handlers))

    def test_setup_twice_does_not_duplicate_handlers(self):
        service_logging.setup("unit", root=self.root)
        count = len(logging.getLogger().handlers)
        service_logging.setup("unit", root=self.root)
        self.assertEqual(len(logging.getLogger().handlers), count)

    def test_services_keep_separate_files(self):
        alpha = service_logging.setup("alpha", root=self.root, console=False)
        beta = service_logging.setup("beta", root=self.root, console=False)
        alpha.info("alpha-line")
        beta.info("beta-line")
        for logger in (alpha, beta):
            for handler in logger.handlers:
                handler.flush()
        alpha_text = (self.root / ("alpha-%s.log" % self.day())).read_text()
        beta_text = (self.root / ("beta-%s.log" % self.day())).read_text()
        self.assertIn("alpha-line", alpha_text)
        self.assertNotIn("beta-line", alpha_text)
        self.assertIn("beta-line", beta_text)

    def test_file_handler_retries_after_directory_becomes_writable(self):
        blocker = self.root / "late-directory"
        blocker.write_text("not a directory")
        logger = service_logging.setup("late", root=blocker, console=False)
        logger.info("before")
        blocker.unlink()
        blocker.mkdir()
        logger.info("after")
        for handler in logger.handlers:
            handler.flush()
        current = blocker / ("late-%s.log" % self.day())
        self.assertTrue(current.is_file())
        self.assertIn("after", current.read_text())

    def test_prune_is_dry_run_unless_apply(self):
        for offset in range(0, 5):
            (self.root / ("svc-%s.log" % self.day(-offset))).write_text("rows\n")
        dry = service_logging.prune(self.root, keep_days=3, apply=False)
        self.assertTrue(all(path.exists() for path in self.root.glob("svc-*.log")))
        self.assertEqual(sum(1 for row in dry if row["deleted"]), 0)

        applied = service_logging.prune(self.root, keep_days=3, apply=True)
        self.assertEqual(sum(1 for row in applied if row["deleted"]), 2)
        self.assertEqual(len(list(self.root.glob("svc-*.log"))), 3)

    def test_prune_groups_by_service_prefix(self):
        for prefix in ("alpha", "beta"):
            for offset in range(0, 4):
                (self.root / ("%s-%s.log" % (prefix, self.day(-offset)))).write_text("x\n")
        service_logging.prune(self.root, keep_days=2, apply=True)
        self.assertEqual(len(list(self.root.glob("alpha-*.log"))), 2)
        self.assertEqual(len(list(self.root.glob("beta-*.log"))), 2)


if __name__ == "__main__":
    unittest.main()
