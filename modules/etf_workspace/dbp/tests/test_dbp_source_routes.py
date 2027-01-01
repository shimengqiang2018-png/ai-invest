"""Failure injection for provider boundaries; no live requests."""
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from .. import data
from ..store import CN
from ..strategy import alternates, feeds, halts, live
from .test_dbp_feeds import FakeResponse, sina_daily_payload
from .test_dbp_halts import DAY, S, notice, notices


class SourceTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, ETF_DBP_RUNTIME=str(self.root)))
        self.network = self.enterContext(patch.object(feeds, "urlopen", side_effect=AssertionError("网络未隔离")))

    def test_cboe_second_host_rejects_gaps_and_conflicting_prior(self):
        expected, anchor = "2026-12-31", "2026-12-29"
        complete = {anchor: 10., "2026-12-30": 11., expected: 12.}
        with patch.object(feeds, "official_index", side_effect=[{anchor: 10., expected: 12.}, complete]):
            self.assertEqual(feeds.cboe("VXN", expected, anchor), (complete, "CBOE"))
        with (patch.object(feeds, "official_index", side_effect=[{anchor: 10., "2026-12-30": 12.}, complete]),
              self.assertRaisesRegex(ValueError, "冲突")):
            feeds.cboe("VXN", expected, anchor)

    def test_only_one_session_and_exact_early_close_can_bridge(self):
        expected, prior = "2026-12-24", "2026-12-23"
        row = dict(symbol="VIX9D", tenor_days=9, stale=False, lagging=False,
                   price=14.5, prev_close=14., change=.5, as_of=expected+"T18:15:01Z")
        def html(**kw):
            panel = dict(items=[row | kw], ok=True, error=None, fallbacks=[], source="Yahoo Finance",
                         stale=False, fetched_at=expected+"T19:00:00Z")
            return '<script type="application/json" id="initial">' + json.dumps(
                dict(mode="live", indices=panel)) + '</script>'
        for bad in (dict(stale=True), dict(lagging=True), dict(as_of=expected+"T18:00:00Z"),
                    dict(as_of=expected), dict(prev_close=13.), dict(change=-.5), dict(symbol="VXN")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                alternates.term_close("VIX9D", expected, 14., html(**bad))
        labels = {"VIX9D": "CBOE"}
        with (patch.object(feeds, "official_index", side_effect=TimeoutError()),
              patch.object(feeds, "_read_overseas_cache", return_value=({"VIX9D": {prior: 14.}}, labels)),
              patch.object(feeds, "_fetch_single", return_value=html()) as read,
              patch.object(feeds, "yahoo", side_effect=TimeoutError())):
            values, labels["VIX9D"] = feeds.cboe("VIX9D", expected)
            self.assertEqual(values[expected], 14.5)
            with self.assertRaises(RuntimeError):
                feeds.cboe("VIX9D", expected)
            read.assert_called_once_with(alternates.VIXTERM)

    def test_etf_extension_only_within_one_action_and_matching_frozen_returns(self):
        dates = ["2026-12-31"]
        for _ in range(24):
            dates.insert(0, feeds.prior_us_session(dates[0]))
        bars = [dict(d=d, l=90, h=130, c=100+i, v=10) for i, d in enumerate(dates)]
        factor = dict(d=dates[-7], f=1, c=0)
        history = {r["d"]: r["c"] * 1.01 for r in bars[:-2]}
        def get(url):
            if url.endswith("QQQ_qfq.js"):
                return "var QQQ_qfq=" + json.dumps(dict(total=2, data=[factor, dict(d="2026-09-21")]))
            return "var QQQ=(" + json.dumps(bars) + ");"
        with (patch.object(feeds, "_fetch_single", side_effect=get),
              patch.object(feeds, "_tencent_daily", side_effect=TimeoutError()),
              patch.object(feeds, "yahoo", side_effect=TimeoutError())):
            prices, label = feeds.etf("QQQ", dates[-1], history)
            self.assertEqual((label, sorted(prices)), ("Sina post-action", dates[-3:]))
            merged = {"QQQ": history.copy()}
            live.merge(merged, {"QQQ": prices})
            self.assertAlmostEqual(merged["QQQ"][dates[-1]], 124 * 1.01)
            for obj, change in ((factor, dict(d=dates[-2])), (factor, dict(c=.5)), (bars[-4], dict(c=119)),
                                (bars[-10], dict(d=dates[-11])), (bars[-1], dict(v=0))):
                with patch.dict(obj, change), self.assertRaisesRegex(RuntimeError, "Sina"):
                    feeds.etf("QQQ", dates[-1], history)

    def test_sina_raw_and_adjusted_share_only_one_batch_and_archive_empty_response(self):
        self.network.side_effect = [FakeResponse("[]"), FakeResponse(sina_daily_payload()), FakeResponse(sina_daily_payload())]
        with (patch.dict(os.environ, ETF_DBP_SOURCE_ORDER="sina"), patch.object(feeds, "POOL", ["510300"]),
              patch.object(feeds, "_sina_factors", return_value=[("1900-01-01", 1, .1)]),
              patch.object(feeds.time, "sleep")):
            for _ in range(2):
                result = feeds.domestic()
                self.assertAlmostEqual(result["510300", "qfq"]["2026-11-01"][0], 3.91)
            self.assertEqual(self.network.call_count, 3)
        records = [json.loads(p.read_text()) for p in (self.root / "quote-evidence").rglob("*.json")]
        self.assertTrue(any("日线为空" in str(r["error"]) and r["bodies"] for r in records))

    def test_auction_endpoints_and_conflict_within_one_response(self):
        def quote(stamp, volume=50):
            fields = [""] * 31
            fields[2], fields[3], fields[5], fields[6] = S, "2", "2", str(volume)
            fields[30] = DAY.replace("-", "") + stamp
            return 'v_sh' + S + '="' + "~".join(fields) + '";'
        for stamp in ("092459", "092500", "092959", "093000"):
            with patch("urllib.request.urlopen", return_value=FakeResponse(quote(stamp))):
                self.assertEqual(bool(data.opening_prints(DAY, [S])), stamp in ("092500", "092959"))
        with (patch("urllib.request.urlopen", return_value=FakeResponse(quote("092501")+quote("092601", 60))),
              self.assertRaisesRegex(ValueError, "竞价成交冲突")):
            data.opening_prints(DAY, [S])

    def test_late_notice_cannot_backdate_or_cross_auction_deadline(self):
        def get(url, **kw):
            result = notice(url)
            if "data" in result:
                result["data"]["eitime"] = DAY + "T" + published
            return result
        with patch.object(notices, "read_json", side_effect=get), patch.object(halts, "now_cn") as clock:
            for collected, published, ok in (("08:55", "09:21:06", False), ("09:26", "09:21:06", True),
                                              ("09:26", "09:25:00", True), ("09:26", "09:25:01", False)):
                clock.return_value = datetime.fromisoformat(DAY+"T"+collected).replace(tzinfo=CN)
                proof = halts.opening_halts(DAY, [S], {S: 2.})
                self.assertEqual(bool(proof), ok)
                if ok:
                    with self.assertRaisesRegex(ValueError, "竞价成交冲突"):
                        feeds.require_minutes({"0930": (2., 100)}, "0931", halt=proof[S])
