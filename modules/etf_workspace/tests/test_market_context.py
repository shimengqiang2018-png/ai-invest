from datetime import datetime,timedelta
from pathlib import Path
import sys,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.market_context as c
import modules.etf_workspace.intraday_t_monitor as m
import modules.etf_workspace.daily_plan_generator as g

class ContextTests(unittest.TestCase):
    def setUp(self):self.now=datetime(2026,11,12,13,30,tzinfo=m.CN)
    def quote(self,price=1.05,reference=1.,at=None):
        at=at or self.now;q=['']*88;q[3]=str(price);q[30]=at.strftime('%Y%m%d%H%M%S');q[61]='ETF';q[77]=f'{(price/reference-1)*100:.2f}';q[78]=str(reference);q[81]='0.9';q[82]='CNY';return q
    def row(self,v):return {'report':{'premium_context':{'snapshot':v}}}
    def test_quote_is_reference_only_without_independent_iopv_timestamp(self):
        value=c.tencent_valuation(self.quote());self.assertAlmostEqual(value['premium_fraction'],.05)
        self.assertFalse(value['usable_for_entry']);self.assertIsNone(value['reference_at']);self.assertEqual(value['reference_value'],1.)
    def test_previous_nav_and_inconsistent_fields_are_never_iopv_substitutes(self):
        q=self.quote();q[78]='';self.assertIsNone(c.tencent_valuation(q))
        q=self.quote();q[77]='50';self.assertIsNone(c.tencent_valuation(q))
        q=self.quote();q[82]='USD';self.assertIsNone(c.tencent_valuation(q))
    def test_premium_expansion_decomposes_price_and_reference_multiplicatively(self):
        old=c.tencent_valuation(self.quote(at=self.now-timedelta(minutes=15)))
        value=c.tencent_valuation(self.quote(price=1.07,reference=1.01))
        result=c.premium_observation(value,[self.row(old)],self.now)
        change=result['change_15m'];self.assertEqual(change['state'],'expanding')
        self.assertAlmostEqual(1+change['price_return'],(1+change['reference_return'])*(1+change['premium_effect']))
        self.assertFalse(result['usable_for_entry'])
    def test_contraction_stale_and_missing_history_are_distinct(self):
        old=c.tencent_valuation(self.quote(at=self.now-timedelta(minutes=15)))
        value=c.tencent_valuation(self.quote(price=1.05,reference=1.01))
        self.assertEqual(c.premium_observation(value,[self.row(old)],self.now)['change_15m']['state'],'contracting')
        self.assertEqual(c.premium_observation(old,[],self.now)['status'],'stale')
        self.assertNotIn('change_15m',c.premium_observation(value,[],self.now))
        self.assertEqual(c.premium_observation(None,[],self.now)['status'],'unavailable')
    def test_relative_low_requires_sample_count_and_time_span(self):
        rows=[self.row(c.tencent_valuation(self.quote(price=1.02+i*.001,at=self.now-timedelta(seconds=30*(31-i))))) for i in range(31)]
        value=c.tencent_valuation(self.quote(price=1.01))
        result=c.premium_observation(value,rows,self.now)
        self.assertEqual(result['relative_position'],'low');self.assertFalse(result['usable_for_entry'])
        self.assertEqual(c.premium_observation(value,rows[:2],self.now)['relative_position'],'insufficient_samples')
    def test_sox_proxy_is_not_renamed_to_index_or_added_to_live_score(self):
        value=g.background_factors(g.PROFILES['sh513310'],{'^SOX':{'symbol':'SOXX','proxy_note':'ETF proxy','at':'2026-11-12T05:00:00+08:00'}})['sox']
        self.assertEqual(value['observation']['symbol'],'SOXX');self.assertEqual(value['scope'],'overnight_only');self.assertEqual(value['score_weight'],0)
        self.assertEqual(g.background_factors(g.PROFILES['sh512880'],{}),{})
    def test_bank_is_reverse_but_chinext_remains_dominant(self):
        profile=g.PROFILES['sh513310'];self.assertEqual(profile['weights']['chinext'],60)
        self.assertEqual(sum(profile['weights'].values()),100);self.assertEqual(profile['signs']['banks'],-1)
        self.assertLess(profile['weights']['banks'],profile['weights']['hynix'])

if __name__=='__main__':unittest.main()
