import copy
from datetime import datetime,timedelta
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.signal_chart_review as r
m=r.m


class ChartReviewTests(unittest.TestCase):
    def setUp(self):
        self.cfg=m.load_config(m.DEFAULT_CONFIG)
        self.start=datetime(2026,11,12,9,35,tzinfo=m.CN)

    def bars(self,prices,start=None):
        return [{'at':((start or self.start)+timedelta(minutes=5*i)).isoformat(),'close':p,'high':p+.002,'low':p-.002,'volume':100} for i,p in enumerate(prices)]

    def fixture(self):
        row=json.loads((Path(__file__).parent/'fixtures/signal_20261112_135313.json').read_text())
        row['config'].update(signal_engine_policy='common-closed-v1',allowed_entry_sides=['long','short'])
        row['report']={'events':[],'quote_at':row['feeds']['etf']['quote_at'],'bar_ends':{'etf':row['feeds']['etf']['bars'][-1]['at']}}
        bars=row['feeds']['etf']['bars']+[{'at':'2026-11-12T13:55:00+08:00','high':3.712,'low':3.690,'close':3.700,'volume':100}]
        event={'at':row['at'],'kind':'SELL_T','price':3.706,'quantity':900,'notification':'accepted'}
        return row,bars,event

    def test_signal_quote_maps_to_containing_candle_and_original_rule(self):
        row,bars,e=self.fixture();original=copy.deepcopy(row)
        result=r.review_alignment([row],bars,row['config'],[e]);p=result['signals'][0]
        self.assertTrue(p['price_chart_consistent']);self.assertTrue(p['original_rule_reproduced'])
        self.assertEqual(p['chart_bar_at'],'2026-11-12T13:55:00+08:00')
        self.assertEqual(row,original)

    def test_price_mismatch_and_rule_mismatch_are_separate(self):
        row,bars,e=self.fixture()
        result=r.review_alignment([row],bars,row['config'],[{**e,'price':4.8}])
        self.assertEqual(result['signals'][0]['classification'],'price_chart_mismatch')
        row['config']['allowed_entry_sides']=['long']
        result=r.review_alignment([row],bars,row['config'],[e])
        self.assertEqual(result['signals'][0]['classification'],'rule_replay_mismatch')

    def test_portfolio_rejection_is_part_of_original_signal_validity(self):
        row,bars,e=self.fixture();row['report']['portfolio_risk']={'allowed':False,'reason':'净值底线'}
        p=r.review_alignment([row],bars,row['config'],[e])['signals'][0]
        self.assertFalse(p['original_rule_reproduced'])

    def test_duplicate_notifications_same_closed_window_are_one_point(self):
        row,bars,e=self.fixture()
        result=r.review_alignment([row],bars,row['config'],[e,{**e,'at':'2026-11-12T13:53:45+08:00'}])
        self.assertEqual(result['summary']['signal_count'],1)

    def test_empty_accepted_ledger_never_promotes_eligible_decision_to_signal(self):
        row,bars,e=self.fixture();row['report']['events']=[e]
        result=r.review_alignment([row],bars,row['config'],[])
        self.assertEqual(result['signals'],[])
        self.assertEqual(result['signal_source'],'accepted_notification_ledger')

    def test_missing_original_sample_is_unverifiable_not_rule_failure(self):
        row,bars,e=self.fixture()
        p=r.review_alignment([],bars,row['config'],[e])['signals'][0]
        self.assertIsNone(p['original_rule_reproduced'])
        self.assertEqual(p['classification'],'insufficient_evidence')

    def test_missing_chart_candle_is_not_price_mismatch(self):
        row,bars,e=self.fixture();p=r.review_alignment([row],bars[:-1],row['config'],[e])['signals'][0]
        self.assertIsNone(p['price_chart_consistent'])

    def test_local_turns_require_future_confirmation_and_material_costed_swing(self):
        bars=self.bars([3.72,3.71,3.69,3.71,3.73,3.75,3.73,3.71,3.69,3.71,3.72])
        turns,swings=r.retrospective_turns(bars,self.cfg)
        self.assertEqual([p['action'] for p in turns],['buy','sell','buy'])
        self.assertEqual(turns[0]['confirmed_after'],bars[4]['at'])
        self.assertTrue(all(p['hindsight_only'] for p in turns))
        self.assertEqual(len(swings),2)
        small=self.bars([3.700,3.699,3.698,3.699,3.700,3.701,3.700,3.699,3.698,3.699,3.700])
        self.assertEqual(r.retrospective_turns(small,self.cfg),([],[]))

    def test_no_turn_or_swing_across_missing_bar_or_lunch(self):
        bars=self.bars([3.72,3.71,3.69,3.71,3.73,3.75,3.73,3.71,3.69,3.71,3.72])
        for missing in (True,False):
            broken=copy.deepcopy(bars)
            if missing:broken=broken[:3]+broken[4:]
            else:
                for b in broken[3:]:b['at']=(r.stamp(b['at'])+timedelta(minutes=90)).isoformat()
            turns,swings=r.retrospective_turns(broken,self.cfg)
            self.assertFalse(any(p['at']==bars[2]['at'] for p in turns))
            self.assertTrue(all(r.continuous([b for b in broken if s['start_at']<=b['at']<=s['end_at']]) for s in swings))

    def test_unmatched_turns_with_no_poll_are_missing_evidence_not_fake_trades(self):
        bars=self.bars([3.72,3.71,3.69,3.71,3.73,3.75,3.73,3.71,3.69,3.71,3.72])
        result=r.review_alignment([],bars,self.cfg,[])
        self.assertEqual(result['summary']['unmatched_turn_count'],3)
        self.assertEqual(result['summary']['blocker_counts'],{'missing_sampling':3})
        self.assertNotIn('win_rate',result['summary'])
        self.assertTrue(all(not p['auto_apply'] for p in result['improvements']))

    def test_direction_price_and_shape_blockers_are_explicit_and_deduplicated(self):
        row,bars,e=self.fixture();row['config']['allowed_entry_sides']=['long']
        assessment=r.replay(row);blocks=r.sample_blockers(row,'sell',assessment)
        self.assertIn('plan_direction',[b['code'] for b in blocks])
        blocks=r.sample_blockers(row,'buy',assessment)
        self.assertIn('plan_price',[b['code'] for b in blocks])
        self.assertEqual(len({b['code'] for b in blocks}),len(blocks))

    def test_risk_exit_is_not_judged_as_failure_to_sell_at_top(self):
        row,bars,e=self.fixture();row['report']['position']={'side':'long','quantity':900};event={**e,'kind':'LONG_STOP'}
        with patch.object(m,'assess',return_value={'status':'tracking_fill','events':[event]}):
            p=r.review_alignment([row],bars,row['config'],[event])['signals'][0]
        self.assertEqual(p['classification'],'risk_exit_not_turn_target')

    def test_other_day_ledger_signals_are_excluded(self):
        row,bars,e=self.fixture();e['at']='2026-11-11T13:53:13+08:00'
        self.assertEqual(r.review_alignment([row],bars,row['config'],[e])['signals'],[])

    def test_one_to_one_matching_maximizes_count_before_nearest_distance(self):
        points=[{'action':'buy','kind':'BUY_T','price_chart_consistent':True,'chart_segment':0,'at':'2026-11-12T09:51:00+08:00'},
                {'action':'buy','kind':'BUY_T','price_chart_consistent':True,'chart_segment':0,'at':'2026-11-12T10:01:00+08:00'}]
        turns=[{'action':'buy','segment':0,'at':'2026-11-12T10:00:00+08:00'},{'action':'buy','segment':0,'at':'2026-11-12T10:09:00+08:00'}]
        self.assertEqual(r.match_turns(points,turns),[(0,0),(1,1)])
        points[0]['chart_segment']=1
        self.assertEqual(len(r.match_turns(points,turns)),1)

    def test_risk_or_invalid_price_signal_cannot_consume_turn_match(self):
        turn={'action':'sell','segment':0,'at':'2026-11-12T10:00:00+08:00'}
        for kind,price_ok in [('LONG_STOP',True),('SELL_T',False)]:
            point={**turn,'kind':kind,'price_chart_consistent':price_ok,'chart_segment':0}
            self.assertEqual(r.match_turns([point],[turn]),[])

    def test_existing_long_exit_does_not_use_short_entry_direction_gate(self):
        row,bars,e=self.fixture();row['config']['allowed_entry_sides']=['long'];row['report']['position']={'side':'long','quantity':900}
        blockers=r.sample_blockers(row,'sell',{'events':[]})
        self.assertEqual([b['code'] for b in blockers],['exit_policy'])
        self.assertNotIn('plan_direction',[b['code'] for b in blockers])

    def test_zero_volume_bar_cannot_confirm_turn_or_bridge_swing(self):
        bars=self.bars([3.72,3.71,3.69,3.71,3.73,3.75,3.73,3.71,3.69,3.71,3.72])
        bars[2]['volume']=0
        turns,swings=r.retrospective_turns(bars,self.cfg)
        self.assertFalse(any(p['at']==bars[2]['at'] for p in turns))
        self.assertTrue(all(r.trading_sequence([b for b in bars if s['start_at']<=b['at']<=s['end_at']]) for s in swings))

    def test_observe_plan_placeholder_does_not_hide_chart_swings(self):
        bars=self.bars([.997,.995,.993,.995,.997,.999,.997,.995,.993,.995,.997])
        cfg={**self.cfg,'entry_enabled':False,'trade_quantity':100,'planned_quantity':0,'base_quantity':8700}
        turns,swings=r.retrospective_turns(bars,cfg)
        self.assertEqual(len(turns),3)
        self.assertTrue(all(s['reference_quantity']==1000 for s in swings))
        self.assertEqual(cfg['planned_quantity'],0)

    def test_material_swing_can_hold_across_normal_lunch_without_fabricating_bars(self):
        morning=self.bars([3.72,3.73,3.75,3.73,3.72,3.71],self.start.replace(hour=11,minute=5))
        afternoon=self.bars([3.70,3.69,3.67,3.68,3.69],self.start.replace(hour=13,minute=5))
        bars=morning+afternoon;turns,swings=r.retrospective_turns(bars,self.cfg)
        self.assertEqual(len(turns),2);self.assertEqual(len(swings),1)
        self.assertEqual(swings[0]['start_at'],morning[2]['at'])
        self.assertEqual(swings[0]['end_at'],afternoon[2]['at'])
        self.assertEqual(len(bars),11)
        self.assertFalse(r.trading_sequence(bars));self.assertTrue(r.holding_sequence(bars))


if __name__=='__main__':unittest.main()
