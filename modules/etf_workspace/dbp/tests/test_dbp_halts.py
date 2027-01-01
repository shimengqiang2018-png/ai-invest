"""Opening suspension evidence and simulation with an isolated paper account."""
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from modules.etf_workspace import etf_session_notices as notices
from modules.etf_workspace.dbp import data, scheduler
from modules.etf_workspace.dbp.store import CN
from modules.etf_workspace.dbp.strategy import feeds, halts, issuer
from modules.etf_workspace.dbp.tests import test_dbp_settlement as scenario

S = "513100"
DAY = scenario.D1
ID = "AN202612151832994658"


def notice(*args, **kwargs):
    if "JJGG" in args[0]:
        return {"Data": [{"FUNDCODE": S, "TITLE": "临时停牌公告", "ID": ID}]}
    return {"data": {"security": [{"stock": S}], "art_code": ID, "eitime": DAY + "T08:10",
                     "notice_content": "基金代码：513100。本基金将于2026年12月16日开市起至当日10:30停牌。"}}


class HaltTests(TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(
            halts, "now_cn", return_value=datetime.fromisoformat(DAY + "T08:45").replace(tzinfo=CN)
        ))
        self.read = self.enterContext(patch.object(notices, "read_json", side_effect=notice))
        self.proof = halts.opening_halts(DAY, [S], {S: 2.0})[S]
        self.bars = {m: (2., 0 if m <= "1030" else 10000000) for m in feeds.SESSION_MINUTES}

    def test_matching_dated_notice_and_observed_zero_volume_are_both_required(self):
        for stamp in ("0932", "1032", "1500"):
            feeds.require_minutes(self.bars, stamp, halt=self.proof)
        with self.assertRaises(ValueError):
            feeds.require_minutes(self.bars, "0932")
        for symbol, day in (("513500", DAY), (S, scenario.D2)):
            with self.assertRaises(ValueError):
                feeds.minutes(symbol, day, "0932", halt=self.proof)
        for bar in ({"0930": (2., 100)}, {"1015": (2.01, 0)}, {"1030": (2., 100)}):
            with self.assertRaises(ValueError):
                feeds.require_minutes(self.bars | bar, "1032", halt=self.proof)
        del self.bars["1001"]
        with self.assertRaises(ValueError):
            feeds.require_minutes(self.bars, "1032", halt=self.proof)

    def test_one_notice_timeout_preserves_other_verified_proof(self):
        proof = self.proof
        def collect(symbol, *args):
            if symbol == S:
                return proof
            raise TimeoutError("provider stuck")
        with patch.object(halts, "_collect", side_effect=collect):
            self.assertEqual(halts._lookup(DAY, [S, "159941"], None), {S: proof})

    def test_prefetched_body_needs_live_unchanged_listing_and_valid_digest(self):
        runtime = Path(self.enterContext(TemporaryDirectory()))
        self.assertEqual(halts.prefetch(DAY, runtime), {S: ID})
        listing = notice(notices.LIST_URL)
        def outage(url, **kwargs):
            if "JJGG" in url:
                return listing
            raise ConnectionError("text endpoint unavailable")
        self.read.side_effect = outage

        def lookup():
            return halts.opening_halts(DAY, [S], {S: 2.2}, runtime=runtime)

        self.assertEqual(lookup()[S]["previous_close"], 2.2)
        self.assertFalse(halts.opening_halts(scenario.D2, [S], {S: 2.2}, runtime=runtime))
        listing["Data"].append(dict(FUNDCODE=S, TITLE="关于相关公告的更正", PUBLISHDATE=DAY))
        self.assertFalse(lookup())
        listing = notice(notices.LIST_URL)
        listing["Data"][0]["TITLE"] = "取消停牌"
        self.assertFalse(lookup())
        listing = notice(notices.LIST_URL)
        listing["Data"][0]["ID"] = "AN202612151832994659"
        self.assertFalse(lookup())
        listing = notice(notices.LIST_URL)
        with patch.object(notices, "read_json", side_effect=TimeoutError()):
            self.assertFalse(lookup())
        path = runtime / "cache" / f"opening-{S}.json"
        doc = json.loads(path.read_text())
        doc["record"]["payload"]["data"]["notice_content"] += "。"
        path.write_text(json.dumps(doc))
        self.assertFalse(lookup())

    def test_body_title_correction_conflicts_without_repeating_original_clause(self):
        other = "AN202612151832994659"
        def corrected(url, **kwargs):
            response = notice(url)
            if "Data" in response:
                response["Data"].append(dict(FUNDCODE=S, TITLE="停牌公告", ID=other))
            elif other in url:
                response["data"].update(art_code=other, notice_title="更正公告",
                                        notice_content="交易代码：513100。原10:30复牌更正为11:30。")
            return response
        self.read.side_effect = corrected
        self.assertFalse(halts.opening_halts(DAY, [S], {S: 2.}))

    def test_late_publication_and_unavailable_notice_fail_closed(self):
        self.clock.return_value = datetime.fromisoformat(DAY + "T15:25").replace(tzinfo=CN)
        def late(*args, **kwargs):
            response = notice(*args)
            if "data" in response:
                response["data"]["eitime"] = DAY + "T14:55"
            return response
        def corrected(*args, **kwargs):
            response = notice(*args)
            if "Data" in response:
                response["Data"].insert(0, dict(FUNDCODE=S, TITLE="取消停牌", PUBLISHDATE="2026-12-15"))
            return response
        for problem in (late, corrected, TimeoutError("unreachable")):
            self.read.side_effect = problem
            self.assertFalse(halts.opening_halts(DAY, [S], {S: 2.}))

    def test_zero_volume_halt_does_not_pin_reopening_to_fallback(self):
        prior = {"open": {"evidence": {S: {"source": "tencent", "bars": {
            "0931": [2., 0], "0932": [2., 0],
        }}}}}
        def fetch(stamp):
            return data.minute_tapes(DAY, {S}, stamp, prior=prior, halts={S: self.proof})
        def quote(symbol, day, cutoff, preferred=None, halt=None):
            return feeds.MinuteTape(self.bars, source=preferred or "tdx")
        with patch.object(feeds, "minutes", quote):
            self.assertEqual(fetch("1030")[S].source, "tencent")
            reopened = fetch("1032")
            self.assertEqual(reopened[S].source, "tdx")
            self.assertFalse(scheduler.minute_revisions(prior, reopened, day=DAY, halts_by_symbol={S: self.proof}))
            # Once a post-resume window commits it takes precedence even if it used the fallback.
            prior["followup"] = {"evidence": {S: {"source": "tencent", "bars": dict(reopened[S])}}}
            self.assertEqual(fetch("1500")[S].source, "tencent")
            self.bars["1031"] = (2., 1)
            self.assertTrue(scheduler.minute_revisions(prior, fetch("1500"), day=DAY, halts_by_symbol={S: self.proof}))

    def test_one_lot_boundary_requires_verified_idle_book_and_equal_prices_and_total(self):
        old = {k: v for k, v in self.bars.items() if k <= "1032"}
        prior = {"followup": {"evidence": {S: {"source": "tdx", "bars": old}}}}
        rows = feeds.MinuteTape(self.bars, source="tencent")
        rows.update({"1031": (2., 9999900), "1032": (2., 10000100)})
        def revisions(idle=True, proof=True):
            return scheduler.minute_revisions(prior, {S: rows}, day=DAY, unchanged_holdings=idle,
                                              halts_by_symbol={S: self.proof} if proof else {})
        self.assertFalse(revisions())
        self.assertTrue(revisions(idle=False))
        self.assertTrue(revisions(proof=False))
        for change in ({"1031": (2.01, 9999900)}, {"1032": (2., 10000200)},
                       {"1031": (2., 9999800), "1032": (2., 10000200)}, {"1030": (2., 100)}):
            with patch.dict(rows, change):
                self.assertTrue(revisions())

    def test_halted_symbol_cannot_cross_before_reopening_and_changed_bars_still_block(self):
        case = scenario.SettlementTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.start(DAY, {S: .6}, auction={S: 200})
        def tape(symbol, day, cutoff, halt, **kw):
            self.assertEqual(halt, self.proof)
            return feeds.MinuteTape(self.bars, source="tdx" if cutoff == "0932" else "tencent")
        with patch.object(feeds, "minutes", side_effect=tape):
            case.finish(3)
            start = case.row(DAY, "preopen")
            self.assertFalse(start["orders"] or data.auction_symbols(start))
            self.assertFalse(case.row(DAY, "open")["fills"])
            follow = case.row(DAY, "followup")
            self.assertFalse(follow["revised"])
            self.assertEqual([f["trade_time"] for f in follow["fills"]], ["10:32:00"])
            self.bars["1031"] = (2., 9000000)
            case.stage(4)
            self.assertTrue(case.row(DAY, "close")["revised"])
            self.assertTrue(case.store.get_risk()["pending_reconcile"])

    def test_empty_identity_needs_exact_independent_text_and_never_overrides_conflict(self):
        runtime = Path(self.enterContext(TemporaryDirectory()))
        title = issuer.TITLES[S]
        text = title + "。交易代码：513100。本基金将于2026年12月16日开市起至当日10:30停牌。"
        listing = {"Data": [
            dict(FUNDCODE=S, TITLE="关于调整费率并修订基金合同等法律文件的公告", PUBLISHDATE=DAY),
            dict(FUNDCODE=S, TITLE=title, PUBLISHDATE=DAY, ID=ID),
        ]}
        body = dict(notice("body")["data"], notice_date=DAY, notice_title=title,
                    notice_content=text, security=[])
        self.read.side_effect = lambda url, **kw: listing if "JJGG" in url else {"data": body}
        row = dict(SECURITY_CODE=S, SSEDATE=DAY, TITLE=title,
                   URL="/disclosure/fund/announcement/c/new/2026-12-16/513100_20261216_1234.pdf")
        def get(url):
            if url.startswith(issuer.SSE + "/"):
                return b"%PDF-test"
            return json.dumps({"pageHelp": {"data": [row]}}).encode()
        def check():
            return halts.opening_halts(DAY, [S], {S: 2.}, runtime=runtime, strict=True)
        with patch.object(issuer, "_read", side_effect=get), patch.object(issuer, "_extract", return_value=text) as extract:
            self.assertEqual(check()[S]["evidence"]["issuer"]["symbol"], S)
            extract.return_value = text.replace("10:30", "11:30")
            with self.assertRaisesRegex(ValueError, "issuer_content_mismatch"):
                check()
            extract.return_value = text
            body["security"] = [{"stock": "159941"}]
            with self.assertRaisesRegex(ValueError, "announcement_symbol_mismatch"):
                check()
            self.assertEqual(extract.call_count, 2)
            listing["Data"][0]["TITLE"] = "关于修订基金合同及延长停牌的公告"
            with self.assertRaisesRegex(ValueError, "存在变更"):
                check()
        records = [json.loads(p.read_text()) for p in (runtime / "notice-evidence" / DAY).glob("*.json")]
        self.assertTrue(all(r["sha256"] == notices.content_hash(r["record"]) for r in records))
        self.assertIn("issuer_content_mismatch", [r["record"].get("reason") for r in records])

    def test_lagging_issuer_index_requires_unique_dated_cninfo_pdf_and_full_text(self):
        symbol = "159941"
        title = issuer.TITLES[symbol]
        text = title + "。交易代码：159941。本基金将于2026年12月16日开市起至当日10:30停牌。"
        body = dict(notice("body")["data"], security=[], notice_date=DAY, notice_title=title, notice_content=text)
        listing = {"Data": [dict(FUNDCODE=symbol, TITLE=title, ID=ID, PUBLISHDATE=DAY)]}
        self.read.side_effect = lambda url, **kw: listing if "JJGG" in url else {"data": body}
        row = dict(secCode=symbol, orgId=issuer.GF_ORG, announcementId="1225758557", announcementTitle=title,
                   adjunctType="PDF", adjunctUrl=f"finalpage/{DAY}/1225758557.PDF")
        result = dict(totalAnnouncement=1, hasMore=False, announcements=[row])
        pdf = issuer.CNINFO_FILES + DAY + "/1225758557.PDF"

        def read(url, *, form=None):
            if url == issuer.BASE:
                return b'<span>2026-12-15</span><a href="./202612/P020261215333942998572.pdf" title="old">'
            if url == issuer.CNINFO_QUERY:
                self.assertEqual(form["seDate"], DAY + "~" + DAY)
                self.assertEqual(form["stock"], "159941," + issuer.GF_ORG)
                return json.dumps(result).encode()
            self.assertEqual(url, pdf)
            return b"%PDF-test"

        def lookup():
            return halts.opening_halts(DAY, [symbol], {symbol: 2.}, strict=True)[symbol]

        with patch.object(issuer, "_read", side_effect=read), patch.object(issuer, "_extract", return_value=text) as extract:
            proof = lookup()
            self.assertEqual(proof["evidence"]["issuer"]["url"], pdf)
            feeds.require_minutes(self.bars, "1032", halt=proof)
            for change in (dict(hasMore=True), dict(totalAnnouncement=2, announcements=[row, row]),
                           dict(announcements=[dict(row, secCode=S)]),
                           dict(announcements=[dict(row, adjunctUrl=row["adjunctUrl"].replace(DAY, scenario.D2))])):
                with patch.dict(result, change), self.assertRaisesRegex(ValueError, "cninfo_"):
                    lookup()
            extract.return_value = text.replace("10:30", "11:30")
            with self.assertRaisesRegex(ValueError, "issuer_content_mismatch"):
                lookup()
            self.assertEqual(extract.call_count, 2)

    def test_unavailable_notice_does_not_freeze_decision_before_retry(self):
        case = scenario.SettlementTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.start(DAY, {S: .6}, auction={S: 200})
        self.read.side_effect = TimeoutError()
        self.assertIn("公告未核验", case.stage(0, "fail_closed")["error"])
        self.assertIsNone(case.row(DAY, "preopen"))
        self.read.side_effect = notice
        case.stage(0)
        case.stage(0, "duplicate")
        self.assertIn(S, case.row(DAY, "preopen")["plan"]["halts"])
        self.assertFalse(case.row(DAY, "preopen")["orders"])

    def test_late_notice_values_idle_book_only_with_complete_path_and_preserves_gaps(self):
        case = scenario.SettlementTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        day = scenario.D3
        self.clock.return_value = datetime.fromisoformat(day + "T15:10").replace(tzinfo=CN)
        case.start(DAY, {S: .6})
        case.finish()
        case.start(scenario.D2)
        case.finish()
        case.start(day)
        self.read.side_effect = lambda *a, **kw: {"Data": [dict(FUNDCODE=S, TITLE="净值公告")]}
        with patch.object(data, "opening_prints", return_value={}):
            case.finish(1)
        start = case.row(day, "preopen")
        self.assertEqual(start["plan"]["kind"], "hold")
        with patch.object(feeds, "minutes", side_effect=TimeoutError()):
            case.stage(2, "fail_closed")
        case.stage(3, "fail_closed")
        case.stage(4, "fail_closed")

        def late(url, **kw):
            result = notice(url)
            if "data" in result:
                result["data"].update(eitime=day + "T08:20",
                    notice_content="交易代码：513100。本基金将于2026年12月18日开市起至当日10:30停牌。")
            return result
        self.read.side_effect = late
        with patch.object(feeds, "minutes", return_value=feeds.MinuteTape(self.bars, source="tdx")) as fetch:
            with patch.dict(fetch.return_value, {"1030": (2., 100)}):
                case.stage(4, "fail_closed")
            self.assertTrue(case.store.get_risk()["pending_reconcile"])
            case.stage(4)
            case.stage(4, "duplicate")
        result = case.row(day, "close")
        self.assertTrue(result["valuation_only"])
        self.assertEqual(result["valuation_halts"], [S])
        self.assertFalse(result["complete"] or result["orders"] or result["fills"])
        self.assertEqual(start, case.row(day, "preopen"))
        self.assertIsNone(case.row(day, "open"))
        self.assertIsNone(case.row(day, "followup"))
        with case.store.connect() as conn:
            self.assertFalse(scheduler._available(conn, scenario.D4, "preopen"))
