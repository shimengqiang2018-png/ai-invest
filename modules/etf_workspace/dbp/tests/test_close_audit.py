"""Failure evidence and one alert/recovery per independent audit, across process restarts."""
from datetime import datetime
import gzip
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from tools import feishu_notify
from .. import close_audit as audit, data
from ..store import CN
from ..strategy import feeds, quote_evidence, tdx


DAY = "2026-12-29"


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.inspect = self.enterContext(patch.object(audit, "inspect"))
        self.send = Mock(return_value={"errcode": 0})
        self.delay = self.enterContext(patch.object(audit, "sleep"))
        self.bad = {"issues": ["159941 tdx 未通过"]}
        self.good = dict(issues=[], comparisons={"159941": {}}, marks=241, nav="60000", complete=False)

    def run_at(self, stamp):
        now = datetime.fromisoformat(DAY + "T" + stamp).replace(tzinfo=CN)
        return audit.run(self.root / "db", self.root, now, self.send)

    def test_first_alert_only_then_single_recovery_and_retained_failures(self):
        self.inspect.side_effect = [self.bad, self.bad, self.good]
        self.assertEqual(self.run_at("15:29"), "not_due")
        self.assertEqual(self.run_at("15:30"), "retry_pending")
        self.assertEqual(self.run_at("15:45"), "retry_pending")
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.run_at("17:00"), "verified")
        self.assertEqual(self.run_at("18:00"), "already_verified")
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("恢复", self.send.call_args.args[0])
        self.assertIn("不完整样本", self.send.call_args.args[0])
        reports = list((self.root/DAY).glob("*/result.json"))
        self.assertEqual(sum(bool(json.loads(p.read_text())["issues"]) for p in reports), 2)

    def test_rejected_recovery_retries_after_rechecking(self):
        self.inspect.side_effect = [self.bad, self.good, self.good]
        self.send.side_effect = [{"errcode": 0}] + [RuntimeError("rejected")] * 3 + [{"errcode": 0}]
        self.run_at("15:30")
        with self.assertRaises(RuntimeError):
            self.run_at("16:00")
        self.assertEqual(self.run_at("17:00"), "verified")
        self.assertEqual(self.send.call_count, 5)

    def test_fast_retry_preserves_evidence_without_repeating_accepted_delivery(self):
        self.inspect.side_effect = [self.bad, self.good]
        self.send.side_effect = [{"errcode": 0}, {"errcode": 123}, {"errcode": 0}]
        self.run_at("15:30")
        self.assertEqual(self.run_at("15:45"), "verified")
        self.delay.assert_called_once_with(8)
        state = json.loads((self.root/DAY/"state.json").read_text())
        log = json.loads((self.root/DAY/state["attempt"]/"delivery.json").read_text())
        self.assertEqual([a["status"] for a in log["attempts"]], ["rejected", "accepted"])
        self.assertIn("123", log["attempts"][0]["reason"])
        self.assertEqual(self.run_at("16:00"), "already_verified")
        self.assertEqual(self.send.call_count, 3)

    def test_unknown_alert_is_not_resent_or_reported_as_recovered(self):
        self.inspect.side_effect = [self.bad, self.bad, self.good]
        self.send.side_effect = feishu_notify.DeliveryUnknown("ambiguous")
        for t in ("15:30", "15:45", "16:00"):
            with self.assertRaises(RuntimeError):
                self.run_at(t)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(json.loads((self.root/DAY/"state.json").read_text())["alert"], "unknown")

    def test_no_alert_for_initial_success_and_no_success_when_inspection_crashes(self):
        self.inspect.side_effect = [self.good, ValueError("invalid")]
        self.assertEqual(self.run_at("15:30"), "verified")
        self.send.assert_not_called()
        self.root = self.root / "second"
        self.assertEqual(self.run_at("15:30"), "retry_pending")
        self.assertIn("异常", self.send.call_args.args[0])


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, ETF_DBP_RUNTIME=str(self.root),
                                     ETF_DBP_SOURCE_ORDER="tdx,tencent"))
        self.folder = self.root / "quote-evidence" / DAY

    def test_http_raw_body_preserved_before_fallback_and_no_same_source_validation(self):
        raw = b'{"data":{"sz159941":{"data":{"date":"20261229","data":["0931 1.641 0"]}}}}'
        with patch.object(feeds, "urlopen", side_effect=lambda *a, **kw: BytesIO(raw)), \
             patch.object(feeds, "_tdx_minutes") as fallback, self.assertRaises(RuntimeError):
            feeds.minutes("159941", DAY, "0931", only="tencent")
        fallback.assert_not_called()
        rows = [json.loads(f.read_text()) for f in self.folder.glob("*.json")]
        self.assertEqual(len(rows), len(feeds.TENCENT_BASES))
        for row in rows:
            self.assertIn("0931", row["error"])
            sha = row["bodies"][0]["sha256"]
            self.assertEqual(hashlib.sha256(raw).hexdigest(), sha)
            self.assertEqual(gzip.decompress((self.folder/(sha+".gz")).read_bytes()), raw)

    def test_tdx_malformed_response_preserved_before_deserialization(self):
        client = tdx._make_client()
        raw = b"\x01"
        with patch.object(client._t, "send", return_value=raw), self.assertRaises(Exception):
            with quote_evidence.request("159941", DAY, "1500"):
                quote_evidence.station("tdx", "mock:7709")
                client.call(tdx.quotation.K_Line(tdx.MARKET.SZ, "159941", tdx.PERIOD.MIN_1))
        record, = self.folder.glob("*.json")
        result = json.loads(record.read_text())
        self.assertEqual(result["host"], "mock:7709")
        self.assertEqual(result["bodies"][0]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertTrue(result["error"])

    def test_partial_auction_keeps_bytes_without_inventing_print(self):
        raw = b'v_sz159941="";'
        with patch("urllib.request.urlopen", return_value=BytesIO(raw)):
            self.assertEqual(data.opening_prints(DAY, ["159941"]), {})
        record, = self.folder.glob("*.json")
        self.assertIn("159941", json.loads(record.read_text())["error"])
        self.assertEqual(gzip.decompress(next(self.folder.glob("*.gz")).read_bytes()), raw)

    def test_conflict_is_retained_and_fallback_is_rejected(self):
        bars = {k: (1.1, 100) for k in feeds.SESSION_MINUTES}
        saved = dict(source="tencent", bars=bars)
        tape = feeds.MinuteTape(bars, source="tdx")
        tape["1301"] = (1.1, 200)
        with patch.object(feeds, "minutes", return_value=tape):
            outcome = audit._compare(DAY, "159920", saved, {}, None)
            self.assertEqual(outcome["differences"], ["1301"])
            tape.source = "tencent"
            self.assertIn("error", audit._compare(DAY, "159920", saved, {}, None))
