from datetime import timedelta
import copy
import unittest
from unittest.mock import patch
import modules.etf_workspace.tests.test_intraday_t_monitor as fixtures
m=fixtures.m

class FreshnessTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.MonitorTests();self.f.setUp();self.primary=self.f.reference();self.primary.source='naver'
        self.backup=copy.deepcopy(self.primary);self.backup.source='yahoo'
    def test_fresh_primary_does_not_call_backup(self):
        with patch.object(m,'fetch_naver_korea',return_value=self.primary),patch.object(m,'fetch_yahoo_korea') as backup:
            self.assertIs(m.fetch_korea('005930.KS',self.f.now),self.primary);backup.assert_not_called()
    def test_stale_primary_tries_fresh_backup_preserving_original_time(self):
        self.primary.quote_at-=timedelta(seconds=134)
        with patch.object(m,'fetch_naver_korea',return_value=self.primary),patch.object(m,'fetch_yahoo_korea',return_value=self.backup) as backup:
            out=m.fetch_korea('005930.KS',self.f.now)
        self.assertIs(out,self.backup);self.assertEqual(out.quote_at,self.backup.quote_at);backup.assert_called_once()
        self.assertFalse(m.fresh_quote(self.primary,self.f.now,self.f.cfg))
    def test_delayed_backup_does_not_override_stale_primary_or_bypass_guard(self):
        self.primary.quote_at-=timedelta(seconds=134);self.backup.delay_seconds=900
        with patch.object(m,'fetch_naver_korea',return_value=self.primary),patch.object(m,'fetch_yahoo_korea',return_value=self.backup):out=m.fetch_korea('005930.KS',self.f.now)
        self.assertIs(out,self.primary);self.assertFalse(m.fresh_quote(out,self.f.now,self.f.cfg))
    def test_backup_failure_retains_source_evidence(self):
        self.primary.quote_at-=timedelta(seconds=134)
        with patch.object(m,'fetch_naver_korea',return_value=self.primary),patch.object(m,'fetch_yahoo_korea',side_effect=OSError('unavailable')):out=m.fetch_korea('005930.KS',self.f.now)
        self.assertIs(out,self.primary)
    def test_mixed_notification_separates_warmup_and_actual_staleness(self):
        feeds=self.f.snapshot();cfg={**self.f.cfg,'signal_engine_policy':'common-closed-v1'}
        for role in ('etf','chinext'):feeds[role].bars=feeds[role].bars[-3:]
        feeds['samsung'].quote_at-=timedelta(seconds=134)
        r=m.assess(feeds,self.f.state,cfg,self.f.now)
        notice=next(e['message'] for e in r['events'] if e['kind']=='REFERENCE_UNAVAILABLE')
        self.assertIn('行情异常：三星电子',notice);self.assertIn('K线积累等待',notice);self.assertIn('3/4根',notice)
        self.assertFalse(any(e['kind'] in ('BUY_T','SELL_T') for e in r['events']))
    def test_warmup_only_does_not_send_error_notice(self):
        feeds=self.f.snapshot();cfg={**self.f.cfg,'signal_engine_policy':'common-closed-v1'}
        for role in ('etf','chinext'):feeds[role].bars=feeds[role].bars[-3:]
        r=m.assess(feeds,self.f.state,cfg,self.f.now)
        self.assertEqual(r['status'],'reference_warmup');self.assertEqual(r['events'],[])

if __name__=='__main__':unittest.main()
