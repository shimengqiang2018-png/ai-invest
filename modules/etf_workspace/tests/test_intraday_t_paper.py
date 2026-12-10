import unittest
from copy import deepcopy
from modules.etf_workspace import intraday_t_paper as paper


def row(clock,price=3.70,candidate=False,day='2026-11-16'):
    at=day+'T'+clock+':00+08:00'
    c={'id':'test-id-'+day,'symbol':'sh513310','side':'long','confirmed_at':day+'T10:05:00+08:00','stop':3.65,'target':3.80,
       'quantity':500,'available_cash_ceiling':'3750','available_base_quantity':3900,
       'eligible_for_paper_observation':True}
    return {'at':at,'symbol':'sh513310','feeds':{'etf':{'price':price,'bid':price,'ask':price,'quote_at':at}},
            'report':{'intraday_observer':{'version':paper.VERSION,'mode':'research_observation','actionable':False,
                       'joint_budget':{'guards':[],'available_cash_ceiling':'3750','risk_limit_yuan':'95','available_base_quantity':3900},
                       'candidates':[c] if candidate else []}}}


class PaperTests(unittest.TestCase):
    def test_candidate_same_row_cannot_fill(self):
        result=paper.review([row('10:05',candidate=True)])
        self.assertIsNone(result['position']);self.assertEqual(result['completed_rounds'],0)
        self.assertIsNotNone(result['state']['pending_candidate'])

    def test_next_quote_entry_and_future_target_include_both_costs(self):
        result=paper.review([row('10:05',candidate=True),row('10:06'),row('10:07',3.81)])
        self.assertEqual(result['completed_rounds'],1)
        self.assertEqual(result['paper_trades'][0]['entry'],'3.701')
        self.assertEqual(result['paper_trades'][0]['exit'],'3.809')
        self.assertEqual(result['net'],'53.600')
        self.assertEqual(result['state']['cash_balance'],'3803.600')

    def test_quote_changes_can_expire_or_cross_the_setup(self):
        expired=paper.review([row('10:05',candidate=True),row('10:11')])
        self.assertEqual(expired['skipped'][0]['reason'],'pending_candidate_expired')
        crossed=paper.review([row('10:05',candidate=True),row('10:06',3.81)])
        self.assertEqual(crossed['skipped'][0]['reason'],'next_quote_crossed_structure')
        self.assertIsNone(crossed['position'])

    def test_lunch_no_fill_then_next_real_quote(self):
        result=paper.review([row('11:25',candidate=True),row('11:26'),row('12:00',3.6),row('13:01',3.6)])
        self.assertEqual(result['paper_trades'][0]['exit_at'],'2026-11-16T13:01:00+08:00')
        self.assertLess(float(result['net']),-50)

    def test_unresolved_and_next_session_exit_preserve_cash_gap(self):
        first=paper.review([row('10:05',candidate=True),row('10:06')])
        self.assertIsNotNone(first['position'])
        second=paper.review([row('09:31',3.4,True,'2026-11-17'),row('09:32',3.41,True,'2026-11-17')],first['state'])
        self.assertEqual(second['completed_rounds'],1)
        self.assertEqual(second['paper_trades'][0]['exit_reason'],'cross_session_first_observed_quote_exit')
        self.assertIsNone(second['position'])
        self.assertLess(float(second['state']['cash_balance']),3750)

    def test_loss_carries_into_later_flat_session_cash(self):
        first=paper.review([row('10:05',candidate=True),row('10:06'),row('10:07',3.60)])
        second=paper.review([row('10:05',candidate=True,day='2026-11-17'),row('10:06',day='2026-11-17')],first['state'])
        self.assertIsNotNone(second['position'])
        self.assertEqual(second['state']['capital_ceiling'],'3750')
        self.assertLess(float(second['state']['cash_balance']),float(first['state']['cash_balance']))

    def test_one_round_and_missing_book_never_infer_fill(self):
        observations=[row('10:05',candidate=True),row('10:06'),row('10:07',3.81),row('10:08',candidate=True)]
        self.assertEqual(paper.review(observations)['completed_rounds'],1)
        observations[1]['feeds']['etf']['bid']=None
        result=paper.review(observations[:2])
        self.assertIsNone(result['position']);self.assertEqual(result['skipped'][0]['reason'],'missing_valid_book')

    def test_repeated_observations_do_not_duplicate_entry(self):
        observations=[row('10:05',candidate=True),row('10:06')]
        result=paper.review(observations)
        again=paper.review(observations,result['state'])
        self.assertEqual(again['position'],result['position'])
        self.assertEqual(again['state']['cash_balance'],result['state']['cash_balance'])

    def test_incremental_and_full_day_ledger_are_equal(self):
        observations=[row('10:05',candidate=True),row('10:06'),row('10:07',3.81),row('10:08')]
        full=paper.review(observations)
        state=None
        for observation in observations:
            incremental=paper.review([observation],state)
            state=incremental['state']
        self.assertEqual(full['state'],incremental['state'])
        self.assertEqual(full['paper_trades'],incremental['paper_trades'])
        self.assertEqual(full['net'],incremental['net'])

    def test_reverse_T_uses_bid_entry_and_ask_buyback(self):
        signal=row('10:05',candidate=True)
        signal['report']['intraday_observer']['candidates'][0].update(side='short',stop=3.75,target=3.60)
        result=paper.review([signal,row('10:06'),row('10:07',3.58)])
        self.assertEqual(result['paper_trades'][0]['entry'],'3.699')
        self.assertEqual(result['paper_trades'][0]['exit'],'3.581')
        self.assertEqual(result['net'],'58.600')
        self.assertEqual(result['state']['cash_balance'],'3808.600')

    def test_next_quote_resizes_risk_instead_of_reusing_original_quantity(self):
        signal=row('10:05',candidate=True)
        signal['report']['intraday_observer']['candidates'][0].update(stop=3.20,target=4.90)
        result=paper.review([signal,row('10:06')])
        self.assertEqual(result['position']['quantity'],100)
        self.assertLessEqual(float(result['position']['risk']),95)

    def test_next_quote_rechecks_current_joint_guard(self):
        next_row=row('10:06')
        next_row['report']['intraday_observer']['joint_budget']['guards']=['NAV_floor']
        result=paper.review([row('10:05',candidate=True),next_row])
        self.assertIsNone(result['position'])
        self.assertEqual(result['skipped'][0]['reason'],'current_joint_guard')
        self.assertEqual(result['skipped'][0]['guards'],['NAV_floor'])

    def test_current_joint_guard_never_prevents_existing_exit(self):
        exit_row=row('10:07',3.81)
        exit_row['report']['intraday_observer']['joint_budget']={'guards':['NAV_floor']}
        result=paper.review([row('10:05',candidate=True),row('10:06'),exit_row])
        self.assertEqual(result['completed_rounds'],1)

    def test_next_quote_uses_lower_current_cash_and_base(self):
        next_row=row('10:06')
        next_row['report']['intraday_observer']['joint_budget']={
            'guards':[],'available_cash_ceiling':'1000','available_base_quantity':100,'risk_limit_yuan':'95'}
        result=paper.review([row('10:05',candidate=True),next_row])
        self.assertEqual(result['position']['quantity'],100)

    def test_empty_next_joint_budget_cannot_fall_back_to_assumed_capital(self):
        next_row=row('10:06')
        next_row['report']['intraday_observer']['joint_budget']={}
        result=paper.review([row('10:05',candidate=True),next_row])
        self.assertIsNone(result['position'])
        self.assertEqual(result['skipped'][0]['reason'],'missing_or_invalid_joint_budget')

    def test_all_joint_fields_and_observer_envelope_are_required(self):
        changes=[('guards',None),('available_cash_ceiling',None),('available_cash_ceiling','NaN'),
                 ('available_cash_ceiling',-1),('risk_limit_yuan','Infinity'),('risk_limit_yuan',True),
                 ('available_base_quantity',99),('available_base_quantity',True)]
        for key,value in changes:
            with self.subTest(key=key,value=value):
                next_row=row('10:06');next_row['report']['intraday_observer']['joint_budget'][key]=value
                result=paper.review([row('10:05',candidate=True),next_row])
                self.assertIsNone(result['position']);self.assertTrue(result['skipped'])
        for key,value in [('version','other'),('mode','live'),('actionable',True),('actionable',None)]:
            with self.subTest(key=key,value=value):
                next_row=row('10:06');next_row['report']['intraday_observer'][key]=value
                result=paper.review([row('10:05',candidate=True),next_row])
                self.assertIsNone(result['position'])
                self.assertEqual(result['skipped'][0]['reason'],'invalid_observer_envelope')

    def test_missing_context_still_allows_existing_position_exit(self):
        exit_row=row('10:07',3.81);exit_row['report']={}
        result=paper.review([row('10:05',candidate=True),row('10:06'),exit_row])
        self.assertEqual(result['completed_rounds'],1)

    def test_wrong_symbol_cannot_liquidate_existing_position(self):
        first=paper.review([row('10:05',candidate=True),row('10:06')])
        state=deepcopy(first['state']);wrong=row('10:07',1.60);wrong['symbol']='sz159941'
        with self.assertRaises(ValueError):paper.review([wrong],state)
        self.assertEqual(state,first['state'])
        self.assertEqual(state['position']['entry'],'3.701')

    def test_candidate_pending_and_state_identities_are_strict(self):
        wrong=row('10:05',candidate=True)
        wrong['report']['intraday_observer']['candidates'][0]['symbol']='sz159941'
        with self.assertRaises(ValueError):paper.review([wrong])
        original=paper.review([row('10:05',candidate=True)])['state']
        for mutation in ('pending','state','version'):
            state=deepcopy(original)
            if mutation=='pending':state['pending_candidate']['symbol']='sz159941'
            elif mutation=='state':state['symbol']='sz159941'
            else:state['version']='unknown'
            before=deepcopy(state)
            with self.assertRaises(ValueError):paper.review([row('10:06')],state)
            self.assertEqual(state,before)

    def test_empty_ledger_binds_once_and_bare_position_retains_identity(self):
        first=paper.review([row('10:05',candidate=True),row('10:06')])
        self.assertEqual(first['state']['symbol'],'sh513310')
        wrong=row('10:07',1.60);wrong['symbol']='sz159941'
        with self.assertRaises(ValueError):paper.review([wrong],first['position'])
        correct=paper.review([row('10:07',3.81)],first['position'])
        self.assertEqual(correct['completed_rounds'],1)

    def test_same_quote_at_after_poll_cannot_fill(self):
        observations=[row('10:05',candidate=True),row('10:06')]
        # The 10:06 poll still returns the 10:05 executable quote: not a new fill.
        observations[1]['feeds']['etf']['quote_at']='2026-11-16T10:05:00+08:00'
        result=paper.review(observations)
        self.assertIsNone(result['position'])
        self.assertEqual(result['completed_rounds'],0)
        self.assertEqual(result['state']['pending_candidate']['seen_quote_at'],'2026-11-16T10:05:00+08:00')

    def test_strictly_newer_quote_after_same_quote_polls_can_fill(self):
        observations=[row('10:05',candidate=True),row('10:06')]
        observations[1]['feeds']['etf']['quote_at']='2026-11-16T10:05:00+08:00'
        observations.append(row('10:07',3.71))
        result=paper.review(observations)
        self.assertIsNotNone(result['position'])
        self.assertEqual(result['state']['position']['entry_quote_at'],'2026-11-16T10:07:00+08:00')

    def test_quote_older_than_first_observation_cannot_fill_after_poll(self):
        first=row('10:05',candidate=True)
        first['at']='2026-11-16T10:05:30+08:00'
        first['feeds']['etf']['quote_at']='2026-11-16T10:05:00+08:00'
        second=row('10:06')
        second['feeds']['etf']['quote_at']='2026-11-16T10:05:10+08:00'
        blocked=paper.review([first,second])
        self.assertIsNone(blocked['position'])
        self.assertEqual(blocked['completed_rounds'],0)
        self.assertEqual(blocked['state']['pending_candidate']['seen_at'],'2026-11-16T10:05:30+08:00')
        self.assertEqual(blocked['state']['pending_candidate']['seen_quote_at'],'2026-11-16T10:05:00+08:00')
        # Equal to the first observation is still not strictly newer.
        equal=row('10:06')
        equal['feeds']['etf']['quote_at']='2026-11-16T10:05:30+08:00'
        self.assertIsNone(paper.review([first,equal])['position'])
        # A quote strictly after both recorded timestamps can enter.
        third=row('10:07')
        third['feeds']['etf']['quote_at']='2026-11-16T10:06:00+08:00'
        entered=paper.review([first,second,third])
        self.assertIsNotNone(entered['position'])
        self.assertEqual(entered['state']['position']['entry_quote_at'],'2026-11-16T10:06:00+08:00')

    def test_legacy_pending_without_seen_quote_at_remains_safe_and_replayable(self):
        state=paper.review([row('10:05',candidate=True)])['state']
        state['pending_candidate'].pop('seen_quote_at')
        same_quote=row('10:06');same_quote['feeds']['etf']['quote_at']='2026-11-16T10:05:00+08:00'
        blocked=paper.review([same_quote],state)
        self.assertIsNone(blocked['position'])
        self.assertEqual(blocked['completed_rounds'],0)
        entry=paper.review([same_quote,row('10:07',3.71)],state)
        self.assertIsNotNone(entry['position'])
        # Incremental replay from the legacy state equals the fresh full replay.
        fresh=paper.review([row('10:05',candidate=True),row('10:07',3.71)])
        self.assertEqual(entry['state']['position'],fresh['state']['position'])

    def test_missing_row_symbol_is_rejected_before_state_advance(self):
        first=paper.review([row('10:05',candidate=True)])
        state=deepcopy(first['state']);missing=row('10:06');missing.pop('symbol')
        with self.assertRaises(ValueError):paper.review([missing],state)
        self.assertEqual(state,first['state'])


if __name__=='__main__':unittest.main()
