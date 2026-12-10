import copy
from datetime import date,timedelta
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch,MagicMock
import os

sys.path[:0]=[str(Path(__file__).resolve().parents[3]/'tools'),str(Path(__file__).resolve().parent)]
import modules.etf_workspace.wyckoff_methodology as book
import modules.etf_workspace.daily_plan_data as data
import modules.etf_workspace.daily_plan_generator as gen
import modules.etf_workspace.tests.test_daily_trading as daily_fixture
import modules.etf_workspace.tests.test_wyckoff_signal as live_fixture


def history(cutoff='2026-11-12',count=60,step=.02):
    days=[];day=date.fromisoformat(cutoff)
    while len(days)<count:
        if data.trading_day(day):days.append(day)
        day-=timedelta(days=1)
    return [{'date':d.isoformat(),'open':3+i*step-.005,'high':3+i*step+.01,
             'low':3+i*step-.01,'close':3+i*step,'volume':1000} for i,d in enumerate(reversed(days))]


class MethodologyTests(unittest.TestCase):
    def test_weekly_aggregation_keeps_partial_separate_and_no_future(self):
        rows=history();daily={'bars':rows,'verification_bars':copy.deepcopy(rows)}
        w=book.weekly_evidence(daily,'2026-11-12','sh513310',data.trading_day)
        self.assertEqual(w['as_of'],'2026-11-06');self.assertEqual(w['current_week']['sessions'],4)
        self.assertEqual(w['background'],'demand');self.assertEqual(w['allowed_entry_sides'],['long'])
        last=w['completed_bars'][-1];self.assertEqual(last['volume'],5000)
        self.assertEqual(last['open'],next(r['open'] for r in rows if r['date']=='2026-11-02'))
        changed=copy.deepcopy(daily)
        for values in changed.values():values.append({'date':'2026-11-13','open':100,'close':100,'high':101,'low':99,'volume':1e9})
        self.assertEqual(w,book.weekly_evidence(changed,'2026-11-12','sh513310',data.trading_day))

    def test_short_holiday_week_can_complete_before_friday(self):
        result=book.weekly_bars(history('2026-09-30'), '2026-10-01',data.trading_day)
        self.assertEqual(result['completed'][-1]['date'],'2026-09-30')
        self.assertEqual(result['completed'][-1]['sessions'],3)

    def test_missing_sessions_break_weekly_background(self):
        rows=[r for r in history() if r['date']!='2026-10-19']
        w=book.weekly_evidence({'bars':rows,'verification_bars':rows},'2026-11-12','sh513310',data.trading_day)
        self.assertEqual(w['background'],'unknown');self.assertEqual(w['allowed_entry_sides'],[])
        self.assertTrue(any(r['reason']=='missing_sessions' for r in w['incomplete_weeks']))

    def test_weekly_price_disagreement_cannot_become_model_direction(self):
        rows=history();other=copy.deepcopy(rows)
        for r in other:
            if r['date']=='2026-11-06':r['high']*=1.05
        w=book.weekly_evidence({'bars':rows,'verification_bars':other},'2026-11-12','sh513310',data.trading_day)
        self.assertFalse(w['cross_source_verified']);self.assertEqual(w['background'],'unknown')

    def test_preopen_evidence_ids_are_symbol_scoped_and_cutoff_safe(self):
        rows=history();d={'bars':rows,'verification_bars':rows}
        a=book.preopen_evidence(d,'2026-11-12','sh513310');b=book.preopen_evidence(d,'2026-11-12','sh512880')
        self.assertFalse(set(e['id'] for e in a['evidence'])&set(e['id'] for e in b['evidence']))
        self.assertEqual(a['intraday_status'],'not_started')
        self.assertTrue(all(s['status']!='confirmed' for s in a['scenarios']))
        with self.assertRaises(ValueError):book.preopen_evidence(d,'2026-11-13','sh513310')

    def test_live_and_preopen_share_exact_context_kernel(self):
        x=live_fixture.WyckoffTests();x.setUp();bars=x.long_bars()
        expected=book.context([{'high':b.high,'low':b.low,'close':b.close,'volume':b.volume} for b in bars])
        actual=gen.monitor.wyckoff.analyze(bars,x.now)
        self.assertEqual(actual['methodology']['version'],book.METHOD['version'])
        self.assertEqual(actual['background'],expected['background'])
        for key,value in expected['features'].items():self.assertEqual(actual['features'][key],value)

    def test_plan_requires_book_evidence_and_weekly_limits_model_both(self):
        x=daily_fixture.DailyTests();x.setUp()
        try:
            research=x.research();rows=history('2026-11-11')
            w=book.weekly_evidence({'bars':rows,'verification_bars':rows},'2026-11-11','sh513310',data.trading_day)
            evidence=research['assets'][0]['wyckoff_evidence'];evidence['weekly']=w
            for e in evidence['evidence']:
                if e['step']=='weekly_direction':e['value']=w
            decisions=x.decisions(research)
            record=gen.validate_decisions(decisions,research,date(2026,11,12),x.cfg,'id')[0]
            self.assertTrue(record['config']['entry_enabled']);self.assertEqual(record['config']['allowed_entry_sides'],['long'])
            self.assertEqual(record['config']['plan_methodology_version'],book.METHOD['version'])
            self.assertIn('weekly_direction',record['analysis']['wyckoff_analysis'])
            del decisions['assets'][0]['wyckoff_analysis']
            with self.assertRaises(ValueError):gen.validate_decisions(decisions,research,date(2026,11,12),x.cfg,'id')
            decisions=x.decisions(research);decisions['assets'][0]['wyckoff_analysis']['book_evidence_ids']=['WY:other:fake']
            with self.assertRaises(ValueError):gen.validate_decisions(decisions,research,date(2026,11,12),x.cfg,'id')
        finally:x.tearDown()

    def test_model_prompt_requests_weekly_and_full_method_chain(self):
        response=MagicMock();response.__enter__.return_value.read.return_value=json.dumps({'choices':[{'finish_reason':'stop','message':{'content':'{}'}}]}).encode()
        with patch.dict(os.environ,{'PLAN_MODEL_API_KEY':'test-only'},clear=True),patch.object(gen.urllib.request,'urlopen',return_value=response) as fetch:
            gen.model_json({'methodology':book.METHOD})
        instruction=json.loads(fetch.call_args.args[0].data)['messages'][0]['content']
        self.assertIn('wyckoff_analysis',instruction);self.assertIn('周线',instruction)
        self.assertIn('未完成',instruction);self.assertNotIn('盘中仍要求闭合5分钟W底/M顶确认',instruction)

    def test_preview_repairs_rejected_evidence_once_and_keeps_audit(self):
        x=daily_fixture.DailyTests();x.setUp()
        try:
            research=x.research();good=x.decisions(research);bad=copy.deepcopy(good)
            for group in research['news'].values():
                for item in group['items']:item.update(url='https://example.com/'+item['id'],at='2026-11-11T16:00:00+08:00')
            bad['assets'][0]['evidence_ids']=['WY:wrong-namespace']
            original=gen.fingerprint(x.store._read())
            with patch.object(gen,'collect_inputs',return_value={'cutoff':'2026-11-11','errors':{},'news':{},'overnight':{}}),patch.object(gen,'build_research',return_value=research),patch.object(gen,'model_json',side_effect=[(bad,{'model':'test'}),(good,{'model':'test'})]) as model:
                result=gen.generate(x.store,date(2026,11,12),preview=True)
            self.assertEqual(result['status'],'preview');self.assertEqual(model.call_count,2)
            self.assertEqual(result['model']['validation_attempts'],2)
            self.assertIn('validation_feedback',model.call_args.args[0])
            self.assertEqual(gen.fingerprint(x.store._read()),original)
            log=gen.monitor.storage.read_document(x.store.runtime/'analysis'/'2026-11-12'/'runs'/f"{result['analysis_id']}-validation.json")
            self.assertEqual(len(log['attempts']),1)
        finally:x.tearDown()

    def test_multi_asset_contract_keeps_symbol_index_separate_from_scenarios(self):
        x=daily_fixture.DailyTests();x.setUp()
        try:
            research=x.research();first=research['assets'][0]
            second=json.loads(json.dumps(first).replace('sh513310','sh512880'))
            second['profile']=gen.PROFILES['sh512880'];research['assets'].append(second)
            decision=x.decisions(research);decision['assets'][0]['quantity']=100
            answer=copy.deepcopy(decision['assets'][0]);answer['symbol']='sh512880'
            answer['wyckoff_analysis']['book_evidence_ids']=[e['id'] for e in second['wyckoff_evidence']['evidence']]
            decision['assets'].append(answer)
            records=gen.validate_decisions(decision,research,date(2026,11,12),x.cfg,'multi')
            self.assertEqual([r['config']['symbol'] for r in records],['sh513310','sh512880'])
        finally:x.tearDown()

    def test_weekly_direction_blocks_live_entry_without_blocking_stop(self):
        x=live_fixture.WyckoffTests();x.setUp();feeds=x.feeds(x.long_bars())
        cfg={**x.cfg,'wyckoff_new_structures':'active','weekly_direction':{'background':'supply','allowed_entry_sides':['short'],'cross_source_verified':True,'source_cutoff':'2026-11-11','as_of':'2026-11-06'}}
        gen.monitor.validate_config(cfg)
        r=gen.monitor.assess(feeds,{},cfg,x.now)
        self.assertNotIn('BUY_T',[e['kind'] for e in r['events']])
        self.assertFalse(r['entry_checks']['long']['checks']['weekly_direction'])
        from modules.etf_workspace.signal_chart_review import sample_blockers
        row={'at':x.now.isoformat(),'config':cfg,'report':r,'feeds':{
            k:{'price':f.price,'quote_at':f.quote_at.isoformat(),'open':f.open,'previous':f.previous,'source':f.source,
               'bid':f.bid,'ask':f.ask,'bars':[{'at':b.end.isoformat(),'high':b.high,'low':b.low,'close':b.close,'volume':b.volume} for b in f.bars]} for k,f in feeds.items()}}
        self.assertIn('weekly_direction',[v['code'] for v in sample_blockers(row,'buy',r)])
        feeds['etf'].price=3.0
        r=gen.monitor.assess({'etf':feeds['etf']},{'position':{'side':'long','quantity':100}},cfg,x.now)
        self.assertIn('LONG_STOP',[e['kind'] for e in r['events']])


if __name__=='__main__':unittest.main()
