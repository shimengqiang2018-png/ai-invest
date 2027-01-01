"""Stage B daily shadow report: read-only, idempotent, and complete with reasons."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from .. import backup, shadow
from ..store import CN, Store

DAY = "2026-12-31"
AS_OF = datetime.fromisoformat(DAY + "T15:45:00+08:00")


class ShadowReportTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = self.root / "runtime"
        self.archive = self.root / "archive"
        self.store = Store(self.runtime)
        self.store.initialize()
        self.target = self.archive / DAY / "report.json"

    def event(self, kind, at, **detail):
        with self.store.connect() as conn:
            conn.execute("INSERT INTO events(created_at,event_type,plan_date,detail_json) VALUES (?,?,?,?)",
                         (DAY + "T" + at + ":00+08:00", kind, DAY, json.dumps(detail)))

    def read(self):
        return json.loads(self.target.read_text())

    def run_main(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            shadow.main(["--runtime", str(self.runtime), "--output", str(self.archive), *args])
        return json.loads(out.getvalue())

    def test_empty_ledger_writes_reasoned_report_and_is_idempotent(self):
        before = backup.ledger(self.store.path)
        result = shadow.report(DAY, self.runtime, AS_OF, self.archive)
        self.assertEqual(result, dict(status="ok", path=str(self.target),
                                      unexplained=0, failures=0, events=0))
        report = self.read()
        self.assertEqual(report["day"], DAY)
        self.assertEqual(report["as_of"], AS_OF.isoformat())
        self.assertEqual(report["scope"], "conditional_on_frozen_plan")
        self.assertEqual(report["comparison"], {"unknown": "no_plan"})
        self.assertEqual(report["execution"]["comparison"], "missing_evidence")
        self.assertFalse(report["execution"]["planned"])
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["unexplained"], [])
        self.assertEqual(backup.ledger(self.store.path), before)
        self.assertEqual(shadow.report(DAY, self.runtime, AS_OF, self.archive),
                         dict(status="already_verified", path=str(self.target)))
        self.assertEqual(self.read(), report)

    def test_failure_reasons_are_written_into_the_report(self):
        self.event("prefetch_failure", "08:20", run_id="r1", reason="blocked_provider")
        self.event("paper_fail_closed", "10:35", phase="open", status="fail_closed", reason="stale")
        result = shadow.report(DAY, self.runtime, AS_OF, self.archive)
        self.assertEqual((result["status"], result["failures"], result["events"]), ("ok", 2, 2))
        report = self.read()
        self.assertEqual([f["reason"] for f in report["failures"]],
                         ["blocked_provider", "stale"])
        self.assertEqual(report["failures"][1]["phase"], "open")
        self.assertEqual([e["kind"] for e in report["events"]],
                         ["prefetch_failure", "paper_fail_closed"])
        self.assertEqual(report["comparison"], {"unknown": "no_plan"})

    def test_late_reason_does_not_reach_an_earlier_cutoff(self):
        self.event("paper_fail_closed", "10:35", phase="open", reason="stale")
        self.event("paper_fail_closed", "15:46", phase="close", reason="late")
        result = shadow.report(DAY, self.runtime, AS_OF, self.archive)
        self.assertEqual(result["failures"], 1)
        self.assertEqual([f["reason"] for f in self.read()["failures"]], ["stale"])

    def test_unexplained_order_difference_changes_status(self):
        comparison = dict(open=dict(orders=dict(missing=["159915"], extra=[]),
                                    fills=dict(missing=[], extra=[])))
        with patch.object(shadow, "inspect", return_value=dict(
                day=DAY, as_of=AS_OF.isoformat(), scope="conditional_on_frozen_plan",
                inputs="x", events=[], comparison=comparison)):
            result = shadow.report(DAY, self.runtime, AS_OF, self.archive)
        self.assertEqual((result["status"], result["unexplained"]), ("differences", 1))
        self.assertEqual(self.read()["unexplained"],
                         [dict(phase="open", field="orders", missing=["159915"], extra=[])])

    def test_day_and_cutoff_mismatch_is_rejected_without_writing(self):
        with self.assertRaisesRegex(ValueError, "不一致"):
            shadow.report(DAY, self.runtime, AS_OF + timedelta(days=1), self.archive)
        self.assertFalse(self.target.exists())

    def test_backfill_freezes_evidence_at_the_daily_cutoff(self):
        result = self.run_main("--day", DAY)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.read()["as_of"], AS_OF.isoformat())

    def test_holiday_is_skipped_without_a_report(self):
        self.assertEqual(self.run_main("--day", "2027-01-01"),
                         dict(status="holiday", day="2027-01-01"))
        self.assertFalse((self.archive / "2027-01-01" / "report.json").exists())
