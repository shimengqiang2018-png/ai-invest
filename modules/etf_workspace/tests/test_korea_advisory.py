import copy
from datetime import timedelta
from dataclasses import replace
import unittest
import modules.etf_workspace.tests.test_entry_risk_policy as f
m=f.m

class KoreaAdvisoryTests(unittest.TestCase):
    def setUp(self):
        self.h=f.RiskPolicyTests();self.h.setUp();self.base,self.feeds,self.cfg=self.h.market_case()
        self.cfg['reference_availability_policy']=m.KOREA_AVAILABILITY_POLICY
    def tearDown(self):self.h.tearDown()
    def report(self):return m.assess(self.feeds,self.base.state,self.cfg,self.base.now)
    def test_both_korean_quotes_stale_do_not_block_valid_core_entry(self):
        for role in ('hynix','samsung'):self.feeds[role].quote_at-=timedelta(seconds=900)
        r=self.report();self.assertEqual(r['score'],60)
        self.assertTrue(r['risk_confirmation']['sides']['long']['technical_ready'])
        self.assertIn('BUY_T',[e['kind'] for e in r['events']])
        self.assertEqual(r['reference_health']['hynix']['code'],'advisory_excluded')
        self.assertEqual(r['reference_contributions']['hynix'],0)
    def test_missing_korean_feeds_are_optional(self):
        del self.feeds['hynix'];del self.feeds['samsung'];r=self.report()
        self.assertEqual(r['score'],60);self.assertIn('BUY_T',[e['kind'] for e in r['events']])
    def test_healthy_korean_contributions_unchanged(self):
        r=self.report();self.assertEqual(r['score'],100)
        self.assertFalse(r['reference_availability']['excluded_roles'])
    def test_bad_korean_sequence_or_volume_excluded(self):
        self.feeds['hynix'].bars=self.feeds['hynix'].bars[-3:]
        self.feeds['samsung'].bars=[replace(b,volume=0) for b in self.feeds['samsung'].bars]
        self.assertEqual(self.report()['score'],60)
    def test_korean_lag_does_not_pull_core_window_back(self):
        old=self.feeds['hynix'].bars[-1].end-timedelta(minutes=5)
        self.feeds['hynix'].bars=[replace(b,end=b.end-timedelta(minutes=5)) for b in self.feeds['hynix'].bars]
        r=self.report();self.assertEqual(r['aligned_bar_at'],self.feeds['etf'].bars[-1].end.isoformat())
        self.assertNotEqual(r['aligned_bar_at'],old.isoformat());self.assertEqual(r['score'],80)
    def test_primary_and_etf_staleness_still_block(self):
        for role in ('chinext','etf'):
            feeds=copy.deepcopy(self.feeds);feeds[role].quote_at-=timedelta(seconds=900)
            r=m.assess(feeds,self.base.state,self.cfg,self.base.now)
            self.assertNotIn('BUY_T',[e['kind'] for e in r['events']])
    def test_non_korean_reference_never_becomes_optional(self):
        self.cfg['reference_ids']=dict(m.DEFAULT_REFERENCE_IDS);self.cfg['reference_ids']['hynix']='nasdaq_futures';self.feeds['hynix'].quote_at-=timedelta(seconds=900)
        self.assertIsNone(self.report()['score'])
    def test_negative_healthy_korean_signal_still_counts(self):
        for role in ('hynix','samsung'):self.feeds[role]=self.base.reference(-1)
        self.assertEqual(self.report()['score'],20)
    def test_core_warmup_not_misreported_as_optional_outage(self):
        self.feeds['etf'].bars=self.feeds['etf'].bars[-3:];del self.feeds['hynix']
        r=self.report();self.assertEqual(r['status'],'reference_warmup');self.assertFalse(r['events'])
    def test_legacy_strict_policy_remains_reproducible(self):
        del self.cfg['reference_availability_policy'];del self.feeds['hynix']
        self.assertIsNone(self.report()['score'])
    def test_optional_health_does_not_create_blocking_ops_alert(self):
        from tests.test_production_log_guard import GuardTests
        import production_log_guard as ops
        fixture=GuardTests();fixture.setUp();ws,report,review,snaps=fixture.context()
        snaps['plan']['reference_health']['samsung'].update(code='advisory_excluded',required=False)
        self.assertEqual(ops.app_checks(fixture.now,ws,report,review,snaps,True,True),[])
        snaps['plan']['reference_health']['samsung']['required']=True
        self.assertTrue(ops.app_checks(fixture.now,ws,report,review,snaps,True,True))


if __name__=='__main__':unittest.main()
