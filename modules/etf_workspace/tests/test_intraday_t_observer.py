from copy import deepcopy
from datetime import date,datetime,timedelta
import unittest
from unittest.mock import patch
from modules.etf_workspace import intraday_t_observer as observer
from modules.etf_workspace import intraday_t_monitor as monitor


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.day='2026-11-16'
        start=date(2026,10,1)
        rows=[]
        for offset in range(44):
            day=start+timedelta(days=offset)
            if day.weekday()<5:rows.append({'date':str(day),'close':3+offset*.02})
        self.plan=observer.preopen('sh513310',{'bars':rows},self.day)
        self.account={'cash':'10000','confirmed_at':'2026-11-13T09:00:00+08:00',
                      'holdings':[{'symbol':'sh513310','quantity':3900}]}

    def feed(self,first='09:35',clock='10:05'):
        stamps=[at for at in observer.execution.slots(self.day,first) if at[11:16]<=clock]
        bars=[monitor.Bar(datetime.fromisoformat(at),3.71,3.69,3.70,1000,3.70) for at in stamps]
        bars[-1]=monitor.Bar(bars[-1].end,3.73,3.715,3.725,1000,3.72)
        now=datetime.fromisoformat(self.day+'T'+clock+':20+08:00')
        return monitor.Feed(bars,3.725,now,bid=3.724,ask=3.726),now

    def test_fresh_first_breakout_has_costed_quantity_but_no_order(self):
        feed,now=self.feed()
        result=observer.assess(self.plan,feed,now,self.account)
        self.assertEqual(result['status'],'candidate',result)
        candidate=result['candidates'][0]
        self.assertEqual(candidate['quantity'],1000)
        self.assertFalse(candidate['actionable'])
        self.assertTrue(candidate['eligible_for_paper_observation'])
        self.assertEqual(self.account['cash'],'10000')

    def test_incomplete_and_unclosed_opening_range(self):
        feed,now=self.feed(clock='10:00')
        result=observer.assess(self.plan,feed,now-timedelta(seconds=15),self.account)
        self.assertIn('opening_range_incomplete',result['rejections'])

    def test_no_inferred_late_open(self):
        feed,now=self.feed(first='10:35',clock='11:05')
        result=observer.assess(self.plan,feed,now,self.account)
        self.assertEqual(result['candidates'],[])
        self.assertIn('unknown_or_invalid_closed_bar_gap',result['rejections'])
        plan={**self.plan,'verified_session_start':'10:30','verified_session_date':self.day,'verified_session_source':'official-test',
              'published_at':(now-timedelta(minutes=2)).isoformat(),'collected_at':(now-timedelta(minutes=1)).isoformat()}
        result=observer.assess(plan,feed,now,self.account)
        self.assertEqual(result['status'],'candidate',result)

    def test_session_evidence_must_be_published_and_collected_before_use(self):
        feed,now=self.feed(first='10:35',clock='11:05')
        plan={**self.plan,'verified_session_start':'10:30','verified_session_date':self.day,'verified_session_source':'official-test',
              'published_at':(now-timedelta(minutes=2)).isoformat(),'collected_at':(now-timedelta(minutes=1)).isoformat()}
        for change in ({'published_at':None},{'published_at':now.replace(tzinfo=None).isoformat()},
                       {'published_at':now.isoformat()}, {'collected_at':(now+timedelta(seconds=1)).isoformat()}):
            result=observer.assess({**plan,**change},feed,now,self.account)
            self.assertIn('invalid_official_session_evidence',result['rejections'])
            self.assertFalse(result['candidates'])

    def test_later_unknown_gap_retains_prior_candidate_ledger(self):
        feed,now=self.feed()
        original=observer.assess(self.plan,feed,now,self.account)
        now+=timedelta(minutes=10)
        feed.quote_at=now
        result=observer.assess(self.plan,feed,now,self.account)
        self.assertEqual(result['candidates'],[])
        self.assertEqual(result['historical_candidates'],original['historical_candidates'])

    def test_cash_reservation_and_inventory_reservation_limit_quantity(self):
        feed,now=self.feed()
        result=observer.assess(self.plan,feed,now,self.account,reserved_cash=9950)
        self.assertEqual(result['candidates'][0]['quantity'],0)
        result=observer.assess(self.plan,feed,now,self.account,reserved_quantity=3900)
        self.assertEqual(result['candidates'][0]['quantity'],0)

    def test_stale_quote_and_duplicate_bar_block_current_candidate(self):
        feed,now=self.feed()
        feed.quote_at-=timedelta(seconds=121)
        self.assertIn('stale_or_future_quote',observer.assess(self.plan,feed,now,self.account)['rejections'])
        feed.quote_at=now;feed.bars.append(feed.bars[-1])
        self.assertIn('unknown_or_invalid_closed_bar_gap',observer.assess(self.plan,feed,now,self.account)['rejections'])

    def test_preopen_ignores_future_rows_and_needs_expected_previous_close(self):
        feature=self.plan['daily_feature']
        self.assertEqual(feature['cutoff'],'2026-11-13')
        self.assertLess(feature['cutoff'],self.day)
        plan=observer.preopen('sh513310',{'bars':[{'date':'2026-11-16','close':10000}]},self.day)
        self.assertFalse(plan['allowed_sides'])

    @patch.object(observer,'ENABLED_SYMBOLS',frozenset({'sh512880'}))
    def test_512880_missing_available_quantity_is_blocked_not_zero(self):
        plan=observer.preopen('sh512880',{'bars':[{'date':str(date(2026,10,1)+timedelta(days=i)),'close':3+i*.02}
                                                  for i in range(44) if (date(2026,10,1)+timedelta(days=i)).weekday()<5]},self.day)
        self.assertTrue(plan['allowed_sides'],plan)
        feed,now=self.feed()
        account={'cash':'10000','confirmed_at':self.day+'T09:00:00+08:00',
                 'holdings':[{'symbol':'sh512880','quantity':3900}]}  # available_quantity absent
        result=observer.assess(plan,feed,now,account)
        self.assertEqual(result['status'],'blocked')
        self.assertIn('available_quantity_missing',result['rejections'])
        self.assertEqual(result['available_quantity_status'],'missing')
        self.assertEqual(result['candidates'],[])

    @patch.object(observer,'ENABLED_SYMBOLS',frozenset({'sh512880'}))
    def test_512880_explicit_zero_is_a_known_fact(self):
        feed,now=self.feed()
        account={'cash':'10000','confirmed_at':self.day+'T09:00:00+08:00',
                 'holdings':[{'symbol':'sh512880','quantity':3900,'available_quantity':0}]}
        plan=observer.preopen('sh512880',{'bars':[{'date':str(date(2026,10,1)+timedelta(days=i)),'close':3+i*.02}
                                                   for i in range(44) if (date(2026,10,1)+timedelta(days=i)).weekday()<5]},self.day)
        result=observer.assess(plan,feed,now,account)
        self.assertEqual(result['available_quantity_status'],'zero')
        self.assertEqual(result['candidates'][0]['quantity'],0)
        self.assertIn('sellable_quantity_zero',result['candidates'][0]['rejections'])

    @patch.object(observer,'ENABLED_SYMBOLS',frozenset({'sh512880'}))
    def test_512880_confirmed_available_quantity_limits_base(self):
        feed,now=self.feed()
        account={'cash':'10000','confirmed_at':self.day+'T09:00:00+08:00',
                 'holdings':[{'symbol':'sh512880','quantity':3900,'available_quantity':300}]}
        plan=observer.preopen('sh512880',{'bars':[{'date':str(date(2026,10,1)+timedelta(days=i)),'close':3+i*.02}
                                                   for i in range(44) if (date(2026,10,1)+timedelta(days=i)).weekday()<5]},self.day)
        result=observer.assess(plan,feed,now,account)
        self.assertEqual(result['available_quantity_status'],'available')
        self.assertEqual(result['candidates'][0]['quantity'],300)

    def test_afternoon_does_not_reuse_morning_confirmation(self):
        feed,now=self.feed(clock='11:30')
        now=now.replace(hour=13,minute=0);feed.quote_at=now
        result=observer.assess(self.plan,feed,now,self.account)
        self.assertEqual(result['candidates'],[])
        self.assertIn('stale_closed_bar',result['rejections'])


if __name__=='__main__':unittest.main()
