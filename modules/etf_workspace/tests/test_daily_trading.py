import copy
from datetime import date,datetime,timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.daily_plan_data as data
import modules.etf_workspace.daily_plan_generator as gen
import modules.etf_workspace.daily_trade_review as review
import modules.etf_workspace.trading_account as account
import modules.etf_workspace.trading_audit as audit
from modules.etf_workspace.trading_workspace import PlanStore
m=gen.monitor


def bars(cutoff='2026-11-11'):
    end=date.fromisoformat(cutoff)
    dates=[];d=end
    while len(dates)<30:
        if d.weekday()<5:dates.append(d)
        d-=timedelta(days=1)
    return [{'date':d.isoformat(),'open':3.69,'close':3.69,'low':3.66,'high':3.72,'volume':100000} for d in reversed(dates)]

class DailyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.cfg=m.load_config(m.DEFAULT_CONFIG);self.store=PlanStore(self.root/'runtime',m.DEFAULT_CONFIG)
        self.a={'cash':'30000','other_assets':'22517.62','initial_capital':'76000','max_loss_fraction':.2,
                'holdings':[{'symbol':'sh513310','name':'中韩半导体','quantity':3900,'cost':'4.988','last_price':'3.690'}]}
    def tearDown(self):self.temp.cleanup()
    def init(self):return account.save_account(self.store,{'account':self.a})
    def research(self):
        a=self.init();daily={'bars':bars(),'verification_bars':bars(),'sources':[]}
        inputs={'daily':{'sh513310':daily,'sz399006':daily,'sh000300':daily},'news':{'market':{'items':[{'id':'N1','title':'test'}]},'sh513310':{'items':[{'id':'N2','title':'test'}]}},'overnight':{},'errors':{}}
        return gen.build_research(a,inputs,self.cfg)
    def decisions(self,r):
        book=r['assets'][0]['wyckoff_evidence']
        analysis={k:'根据已计算证据等待盘中确认' for k in ('weekly_direction','background','price_volume','test','follow_through','invalidation')}
        analysis.update(book_evidence_ids=[e['id'] for e in book['evidence']],conditional_scenario_ids=['LONG_RETEST','SHORT_REBOUND'])
        return {'assets':[{'symbol':'sh513310','candidate_index':0,'mode':'both','quantity':r['assets'][0]['candidates'][0]['cap'],'confidence':'medium','technical':'technical data','news':'news evidence','fundamental':'structure facts','rationale':'risk assessed','risks':['试行参数'],'evidence_ids':['N2'],'wyckoff_analysis':analysis}]}
    def test_openai_primary_uses_supported_parameters_and_reports_provider(self):
        import os
        from unittest.mock import MagicMock
        response=MagicMock();response.__enter__.return_value.read.return_value=json.dumps({'model':'gpt-5.4','choices':[{'finish_reason':'stop','message':{'content':'{"summary":"ok"}'}}],'usage':{'total_tokens':20}}).encode()
        env={'PLAN_MODEL_BASE_URL':'https://api.openai.com/v1','PLAN_MODEL_API_KEY':'test-only-secret','PLAN_MODEL':'gpt-5.4','PLAN_FALLBACK_API_KEY':'backup-only-secret'}
        with patch.dict(os.environ,env,clear=True),patch.object(gen.urllib.request,'urlopen',return_value=response) as fetch:
            value,meta=gen.model_json({'test':True},purpose='review')
        self.assertEqual(fetch.call_count,1);body=json.loads(fetch.call_args.args[0].data)
        self.assertEqual(body['reasoning_effort'],'none');self.assertFalse(body['store']);self.assertIn('max_completion_tokens',body);self.assertNotIn('max_tokens',body)
        self.assertFalse(meta['fallback_used']);self.assertEqual(meta['provider'],'api.openai.com')

    def test_model_failure_uses_backup_without_logging_secret(self):
        import os,urllib.error
        from unittest.mock import MagicMock
        response=MagicMock();response.__enter__.return_value.read.return_value=json.dumps({'model':'deepseek-flash','choices':[{'finish_reason':'stop','message':{'content':'{"summary":"backup"}'}}]}).encode()
        env={'PLAN_MODEL_BASE_URL':'https://api.openai.com/v1','PLAN_MODEL_API_KEY':'test-only-secret','PLAN_MODEL':'gpt-5.4','PLAN_FALLBACK_API_KEY':'backup-only-secret'}
        with patch.dict(os.environ,env,clear=True),patch.object(gen.urllib.request,'urlopen',side_effect=[urllib.error.URLError('test-only-secret'),response]) as fetch:
            value,meta=gen.model_json({'test':True},purpose='review')
        self.assertEqual(fetch.call_count,2);self.assertTrue(meta['fallback_used']);self.assertEqual(meta['primary_model'],'gpt-5.4');self.assertEqual(meta['provider'],'api.deepseek.com')
        self.assertNotIn('test-only-secret',json.dumps(meta));self.assertNotIn('backup-only-secret',json.dumps(meta))

    def test_holidays_weekends_and_unknown_year(self):
        self.assertFalse(data.trading_day(date(2026,10,5)))
        self.assertFalse(data.trading_day(date(2026,11,14)))
        self.assertEqual(data.previous_session(date(2026,11,16)),date(2026,11,13))
        with self.assertRaises(ValueError):data.trading_day(date(2028,1,5))
    def test_bars_reject_stale_future_invalid_and_cross_source(self):
        values=bars();self.assertEqual(len(data.checked_bars(values+[dict(values[-1],date='2026-11-12')],'2026-11-11')),30)
        with self.assertRaises(ValueError):data.checked_bars(values[:-1],'2026-11-11')
        bad=copy.deepcopy(values);bad[-1]['low']=4
        with self.assertRaises(ValueError):data.checked_bars(bad,'2026-11-11')
        with patch.object(data,'daily_tencent',return_value=(values,'a')),patch.object(data,'daily_sina',return_value=([*values[:-1],dict(values[-1],close=3.71)],'b')):
            with self.assertRaises(ValueError):data.daily_verified('sh513310','2026-11-11')
    def test_tencent_501_uses_another_host_and_still_checks_sina(self):
        symbol = 'sh513310'
        rows = bars()
        payload = {'data': {symbol: {'day': [[r['date'],3.69,3.69,3.72,3.66,1000] for r in rows]}}}
        error = data.urllib.error.HTTPError('https://web.ifzq.gtimg.cn', 501, 'unavailable', {}, None)
        with patch.object(data, 'read_json', side_effect=[error, payload]), patch.object(
                data, 'daily_sina', return_value=(rows, 'sina')):
            result = data.daily_verified(symbol, '2026-11-11')
        self.assertTrue(result['sources'][0]['url'].startswith(data.TENCENT_BASES[1] + '/'))
        self.assertEqual(result['bars'], rows)
        with patch.object(data, 'read_json', side_effect=[error, payload]) as fetch, patch.object(
                data, 'daily_sina', return_value=([*rows[:-1], dict(rows[-1],close=3.71)], 'sina')):
            with self.assertRaisesRegex(ValueError, 'OHLC'):
                data.daily_verified(symbol, '2026-11-11')
            self.assertEqual(fetch.call_count, 2)

    def test_indicators_use_latest_rsi_window(self):
        values=bars()
        for i,r in enumerate(values):r.update(close=3+i*.01,open=3+i*.01,high=3.1+i*.01,low=2.9+i*.01)
        ind=data.indicators(values);self.assertEqual(ind['rsi14'],100);self.assertGreater(ind['ma5'],ind['ma20'])
    def test_account_confirmed_fills_change_cash_quantities_not_signal(self):
        self.init();p=self.store.get();state=m.load_state(self.store.runtime);now=datetime(2026,11,12,10,tzinfo=m.CN)
        m.record_fill(state,'buy',500,3.67,p['config'],now);m.save_state(self.store.runtime,state)
        a=account.account_view(self.store);self.assertEqual(a['holdings'][0]['quantity'],4400);self.assertEqual(Decimal(a['cash']),Decimal('28164.8'));self.assertEqual(Decimal(a['nav_floor']),Decimal('60800.00'))
        m.record_fill(state,'sell',500,3.70,p['config'],now+timedelta(minutes=10));m.save_state(self.store.runtime,state)
        a=account.account_view(self.store);self.assertEqual(a['holdings'][0]['quantity'],3900);self.assertEqual(Decimal(a['cash']),Decimal('30014.6'))
        self.assertEqual(account.account_view(self.store)['cash'],a['cash'])
    def test_account_rebase_no_double_count_and_reject_open_position(self):
        self.init();state=m.load_state(self.store.runtime);now=datetime(2026,11,12,10,tzinfo=m.CN)
        m.record_fill(state,'buy',500,3.67,self.cfg,now);m.save_state(self.store.runtime,state)
        with self.assertRaises(ValueError):account.save_account(self.store,{'account':self.a,'revision':1})
        m.record_fill(state,'sell',500,3.7,self.cfg,now);m.save_state(self.store.runtime,state)
        account.save_account(self.store,{'account':self.a,'revision':1});self.assertEqual(account.account_view(self.store)['cash'],'30000')
    def test_caps_cash_risk_fees_and_validated_allocation(self):
        r=self.research();dec=self.decisions(r);out=gen.validate_decisions(dec,r,date(2026,11,12),self.cfg,'id')
        self.assertTrue(out[0]['config']['entry_enabled']);self.assertLessEqual(out[0]['config']['trade_quantity'],900)
        self.assertLessEqual(Decimal(out[0]['analysis']['chosen_candidate']['risk']['cash_reserved']),Decimal('15000'))
        self.assertEqual(out[0]['config']['weights']['chinext'],60)
    def test_model_cannot_invent_news_or_overspend_or_add_symbol(self):
        r=self.research()
        for change in ({'quantity':100000},{'evidence_ids':['N999']},{'symbol':'sh512880'},{'candidate_index':100}):
            dec=self.decisions(r);dec['assets'][0].update(change)
            with self.assertRaises(ValueError):gen.validate_decisions(dec,r,date(2026,11,12),self.cfg,'id')
    def test_low_confidence_is_advisory_but_missing_news_blocks(self):
        r=self.research();dec=self.decisions(r);dec['assets'][0]['confidence']='low'
        out=gen.validate_decisions(dec,r,date(2026,11,12),self.cfg,'id');self.assertTrue(out[0]['config']['entry_enabled']);self.assertEqual(out[0]['analysis']['risk_policy']['confidence_role'],'advisory')
        r['assets'][0]['news_complete']=False;out=gen.validate_decisions(self.decisions(r),r,date(2026,11,12),self.cfg,'id');self.assertFalse(out[0]['config']['entry_enabled'])
    def test_cash_zero_no_fake_executable_lot(self):
        a=self.init();holding=a['holdings'][0];ind=data.indicators(bars());c=gen.candidates(ind)[0]
        q,_=gen.cap_quantity(a,holding,c,0,100,self.cfg);self.assertEqual(q,0)
    def test_atomic_publish_rejects_account_change_and_retains_original(self):
        r=self.research();records=gen.validate_decisions(self.decisions(r),r,date(2026,11,12),self.cfg,'id')
        with self.assertRaises(ValueError):gen.publish_batch(self.store,records,'wrong','id',datetime.now(m.CN))
        self.assertEqual(self.store.get()['revision'],1)
        plans=gen.publish_batch(self.store,records,gen.fingerprint(account.account_view(self.store)),'id',datetime.now(m.CN))
        self.assertEqual(plans[0]['revision'],2);self.assertTrue(plans[0]['legacy_runtime']);self.assertEqual(plans[0]['previous_versions'][0]['config']['buy_zone'],[3.66,3.675])
    def test_overnight_uses_previous_session_not_five_day_range_start(self):
        now=datetime(2026,11,12,8,55,tzinfo=m.CN);stamp=int(now.replace(hour=5,minute=0).timestamp())
        payload={'chart':{'result':[{'meta':{'regularMarketTime':stamp,'regularMarketPrice':110,'chartPreviousClose':80},
          'timestamp':[stamp-86400,stamp],'indicators':{'quote':[{'close':[100,110]}]}}]}}
        with patch.object(data,'read_json',return_value=payload):value=data.overnight('^SOX',now)
        self.assertEqual(value['previous'],100);self.assertAlmostEqual(value['return_1d'],.1)

    def test_independent_profiles_and_direction_validation(self):
        self.assertEqual(gen.PROFILES['sh513310']['references']['hynix'],'hynix')
        self.assertEqual(gen.PROFILES['sz159941']['primary'],'nasdaq')
        self.assertEqual(gen.PROFILES['sh513290']['references']['biomed'],'biomed')
        profile=gen.PROFILES['sh512880']
        self.assertEqual(set(profile['references']),{'securities','banks','technology'})
        self.assertEqual(profile['signs'],{'banks':-1,'technology':-1})
        for p in gen.PROFILES.values():
            cfg={**copy.deepcopy(self.cfg),'reference_ids':p['references'],'weights':p['weights'],'primary_reference':p['primary'],'reference_signs':p['signs']}
            m.validate_config(cfg)

    def test_dual_source_correlation_reports_support_and_disagreement(self):
        values=bars()
        # Generate nonconstant daily return patterns, with a true inverse peer.
        target=100.;inverse=100.;positive=[];negative=[]
        for i,b in enumerate(values):
            move=[.01,-.02,.015,-.005][i%4];target*=1+move;inverse*=1-move
            positive.append({**b,'close':target});negative.append({**b,'close':inverse})
        a={'bars':positive,'verification_bars':positive};b={'bars':negative,'verification_bars':negative}
        result=data.reference_correlations(a,b,-1)
        self.assertTrue(result['windows']['20']['sources_agree']);self.assertTrue(result['windows']['20']['supports_configured_sign'])
        self.assertIsNone(result['windows']['60']['correlation'])
        b['verification_bars']=positive
        self.assertFalse(data.reference_correlations(a,b,-1)['windows']['20']['sources_agree'])

    def test_reference_upgrade_preserves_prices_eligibility_and_versions(self):
        plan=self.store.get();old=copy.deepcopy(plan['config'])
        updated=gen.upgrade_reference_policies(self.store,{},datetime(2026,11,12,12,tzinfo=m.CN))
        self.assertEqual(updated,[plan['id']]);new=self.store.get()
        self.assertEqual(new['config']['buy_zone'],old['buy_zone'])
        self.assertEqual(new['config'].get('entry_enabled'),old.get('entry_enabled'))
        self.assertEqual(new['revision'],plan['revision']+1)
        self.assertEqual(new['previous_versions'][-1]['config'],old)
        self.assertEqual(gen.upgrade_reference_policies(self.store,{},datetime(2026,11,12,12,tzinfo=m.CN)),[])

    def test_reference_upgrade_refuses_existing_fills(self):
        state=m.load_state(self.store.runtime)
        m.record_fill(state,'buy',500,3.67,self.cfg,datetime(2026,11,12,10,tzinfo=m.CN));m.save_state(self.store.runtime,state)
        with self.assertRaises(ValueError):gen.upgrade_reference_policies(self.store,{},datetime(2026,11,12,12,tzinfo=m.CN))
        self.assertEqual(self.store.get()['revision'],1)

    def test_observe_plan_is_not_misreported_as_insufficient_cash(self):
        a=self.init();cfg={**self.cfg,'analysis_id':'daily-id','entry_enabled':False,'allowed_entry_sides':[]}
        gen.atomic_json(self.store.runtime/'analysis/2026-11-12/report.json',{'status':'complete','analysis_id':'daily-id','account':a})
        now=datetime(2026,11,12,10,tzinfo=m.CN);plan=self.store.get()
        guard=audit.live_guard(self.store,self.store._read(),cfg,{plan['id']:({'etf':m.Feed([],3.69,now)},{})},now)
        self.assertFalse(guard['allowed']);self.assertEqual(guard['category'],'analysis_observe')
        self.assertGreater(Decimal(guard['budgets']['remaining_loss_budget']),0)

    def test_generation_deadline_and_preview_no_publish(self):
        with self.assertRaises(ValueError):gen.generate(self.store,date(2026,11,12),datetime(2026,11,12,9,10,tzinfo=m.CN))
        old=self.store.all()
        result=gen.generate(self.store,date(2026,11,12),preview=True)
        self.assertEqual(result['status'],'failed');self.assertEqual(self.store.all(),old)

    def test_timer_restart_after_deadline_never_opens_store_or_sends(self):
        with patch.object(sys, 'argv', ['daily_plan_generator.py']), patch.object(gen, 'datetime') as clock, \
             patch.object(gen, 'PlanStore') as store, patch.object(m, 'notify') as notify, patch('builtins.print') as out:
            clock.now.return_value=datetime(2026,12,21,19,58,tzinfo=m.CN)
            gen._run_main()
            self.assertEqual(json.loads(out.call_args.args[0])['reason'], 'past_deadline')
            store.assert_not_called()
            notify.assert_not_called()

    def test_failed_preview_is_not_a_production_notification(self):
        args=['daily_plan_generator.py','--runtime',str(self.store.runtime),'--preview','--notify','feishu']
        with patch.object(sys, 'argv', args), patch.object(m, 'notify') as notify, \
             patch.object(gen, 'generate', return_value={'status':'failed','plan_date':'2026-12-21'}), \
             patch('builtins.print'), self.assertRaises(SystemExit) as error:
            gen._run_main()
        self.assertEqual(error.exception.code, 1)
        notify.assert_not_called()
        self.assertIsNone(self.store.db.read_document(self.store.runtime/'analysis/2026-12-21/notification.json'))
    def test_entry_disabled_does_not_disable_exit(self):
        now=datetime(2026,11,12,10,tzinfo=m.CN);feed=m.Feed([],3.64,now)
        cfg={**self.cfg,'entry_enabled':False};r=m.assess({'etf':feed},{'position':{'side':'long','quantity':500,'entry':3.67}},cfg,now)
        self.assertIn('LONG_STOP',[x['kind'] for x in r['events']])
        r=m.assess({'etf':feed},{},cfg,now);self.assertEqual(r['status'],'analysis_observe')
    def test_domestic_reference_priority_and_stale_futures_backup(self):
        now = datetime(2026, 12, 21, 10, tzinfo=m.CN)
        feed = m.Feed([], 110., now, source='sina-futures-price-samples')
        with patch.object(m, 'fetch_sina_futures', return_value=feed), \
             patch.object(m, 'fetch_yahoo_korea', return_value=m.Feed([], 111., now)) as backup, \
             patch.object(data, 'overnight') as remote:
            self.assertEqual(data.overnight_resilient('NQ=F', now)['provider'], 'sina')
            remote.assert_not_called()
            self.assertIs(m.fetch_nasdaq_futures('NQ=F', now), feed)
            backup.assert_not_called()
            feed.quote_at -= timedelta(minutes=3)
            self.assertEqual(m.fetch_nasdaq_futures('NQ=F', now).price, 111.)
            backup.assert_called_once()
            with patch.object(data, '_regional_overnight', side_effect=TimeoutError):
                remote.return_value = {'price': 7}
                self.assertEqual(data.overnight_resilient('USDCNY=X', now)['fallback_from'], 'tencent')

    def test_futures_uses_real_price_samples_without_inventing_volume(self):
        now=datetime(2026,11,12,10,0,20,tzinfo=m.CN);rows=[]
        for i in range(20):
            at=now.replace(hour=9,minute=41,second=0)+timedelta(minutes=i)
            row=[at.strftime('%H:%M'),str(100+i),'0','0','0',at.strftime('%Y-%m-%d %H:%M:%S')]
            if not i:row=['2026-11-12','99','cme','',at.strftime('%H:%M'),str(100+i),'0','0','0',at.strftime('%Y-%m-%d %H:%M:%S')]
            rows.append(row)
        raw=('var _data=('+json.dumps({'minLine_1d':rows})+');').encode()
        from unittest.mock import MagicMock
        response=MagicMock();response.__enter__.return_value.read.return_value=raw
        with patch.object(m.urllib.request,'urlopen',return_value=response):feed=m.fetch_sina_futures('NQ=F',now)
        self.assertEqual(len(feed.bars),4);self.assertTrue(all(b.volume==0 for b in feed.bars));self.assertEqual(feed.price,119)
        self.assertEqual(m.direction(feed,now,self.cfg),1)
        feed.source='tencent';self.assertIsNone(m.direction(feed,now,self.cfg))

    def test_live_risk_missing_generation_blocks(self):
        self.init()
        with m.locked(self.store.runtime):r=audit.live_guard(self.store,self.store._read(),self.cfg,{},datetime(2026,11,12,10,tzinfo=m.CN))
        self.assertFalse(r['allowed'])
    def test_live_risk_recalculates_with_current_prices_and_fills(self):
        a=self.init();cfg={**self.cfg,'analysis_id':'daily-id','allowed_entry_sides':['long','short']}
        folder=self.store.runtime/'analysis'/'2026-11-12';gen.atomic_json(folder/'report.json',{'status':'complete','analysis_id':'daily-id','account':a})
        now=datetime(2026,11,12,10,tzinfo=m.CN);p=self.store.get()
        with m.locked(self.store.runtime):
            fresh=m.Feed([],3.69,now);r=audit.live_guard(self.store,self.store._read(),cfg,{p['id']:({'etf':fresh},{})},now)
            self.assertTrue(r['allowed']);nav=Decimal(r['budgets']['nav'])
            fresh.price=1.0;r=audit.live_guard(self.store,self.store._read(),cfg,{p['id']:({'etf':fresh},{})},now)
            self.assertFalse(r['allowed']);self.assertLess(Decimal(r['budgets']['nav']),nav)
            stale=m.Feed([],3.69,now-timedelta(minutes=10));r=audit.live_guard(self.store,self.store._read(),cfg,{p['id']:({'etf':stale},{})},now)
            self.assertFalse(r['allowed'])

    def test_real_stats_exclude_reductions_and_use_net_fees(self):
        rows=[{'opened':True,'action':'buy','price':3.67,'quantity':500,'fee':'0.20','at':'2026-11-12T10:00:00+08:00'},
              {'round_net':'14.60','price':3.70,'quantity':500,'fee':'0.20','at':'2026-11-12T10:10:00+08:00'},
              {'kept_reduction':500,'at':'2026-11-12T11:00:00+08:00'}]
        trades=review.actual_trades(rows,date(2026,11,12));s=review.stats(trades)
        self.assertEqual(s['completed_rounds'],1);self.assertEqual(s['win_rate'],1);self.assertEqual(s['net'],'14.60');self.assertEqual(review.stats([])['win_rate'],None)
    def test_signal_simulation_walks_forward_and_applies_slippage(self):
        def row(at,price,events):return {'at':at,'config':self.cfg,'report':{'events':events},'feeds':{'etf':{'price':price,'quote_at':at,'source':'test','bars':[]}}}
        rows=[row('2026-11-12T10:00:00+08:00',3.67,[{'kind':'BUY_T','quantity':500}]),row('2026-11-12T10:00:30+08:00',3.71,[])]
        result=review.simulate_first_round(rows);self.assertEqual(result[0]['exit_reason'],'LONG_TAKE_PROFIT');self.assertEqual(Decimal(result[0]['net']),Decimal('18.60'))
        result=review.simulate_first_round(rows[:1]);self.assertIsNone(result[0]['net']);self.assertIsNone(review.stats(result)['win_rate'])
    def test_hindsight_never_counted_as_trade_stats(self):
        r=review.hindsight_closes([{'at':'10:00','close':3.7},{'at':'10:05','close':3.6},{'at':'10:10','close':3.8}]);self.assertEqual(r['long']['buy_at'],'10:05');self.assertEqual(review.stats([])['completed_rounds'],0)
    def test_simulation_does_not_enter_from_unnotified_decision(self):
        at='2026-11-12T10:00:00+08:00'
        row={'at':at,'config':self.cfg,'report':{'events':[{'kind':'BUY_T','quantity':500}]},'feeds':{'etf':{'price':3.67,'quote_at':at,'source':'test','bars':[]}}}
        self.assertEqual(review.simulate_first_round([row],[]),[])
        result=review.simulate_first_round([row],[{'at':at,'kind':'BUY_T'}])
        self.assertEqual(len(result),1)
    def test_after_close_report_written_without_fabricating_missing_trades(self):
        day=date(2026,11,10);now=datetime(2026,11,10,10,tzinfo=m.CN)
        feed=m.Feed([],3.69,now);report={"status":"outside_entry_window","events":[],"at":now.isoformat()}
        audit.archive_evaluation(self.store.runtime,self.cfg,report,{'etf':feed},{},now)
        result=review.review(self.store,day,use_model=False)
        self.assertEqual(result['actual']['completed_rounds'],0);self.assertIsNone(result['actual']['win_rate'])
        self.assertEqual(result['assets'][0]['samples'],1);self.assertFalse(result['assets'][0]['data_complete'])
        self.assertEqual(m.storage.read_document(self.store.runtime/'reviews'/'2026-11-10.json')['date'],'2026-11-10')

    def test_audit_saves_failed_checks_and_exact_data_times(self):
        now=datetime(2026,11,12,10,tzinfo=m.CN);feed=m.Feed([],3.69,now);report={'status':'watching','events':[],'at':now.isoformat()}
        audit.archive_evaluation(self.store.runtime,self.cfg,report,{'etf':feed},{},now)
        row=m.storage.read_journal(self.store.runtime/'evaluations/2026-11-12.jsonl')[0];self.assertTrue(row['report']['checks']['etf_quote_fresh']);self.assertFalse(row['report']['checks']['w_bottom_confirmed']);self.assertEqual(row['feeds']['etf']['quote_at'],now.isoformat())

    def review_rows(self,day,full=True):
        times=[datetime.combine(day,datetime.min.time(),tzinfo=m.CN).replace(hour=h,minute=minute)+timedelta(minutes=5*i)
               for h,minute in ((9,35),(13,5)) for i in range(24)]
        values=[{'at':at.isoformat(),'open':3.69,'high':3.70,'low':3.68,'close':3.69,'volume':100} for at in times]
        at=times[-1].isoformat()
        row={'at':at,'symbol':self.cfg['symbol'],'config':self.cfg,'report':{'status':'closed','events':[]},
             'feeds':{'etf':{'price':3.69,'quote_at':at,'source':'test','bars':values if full else values[-1:]}}}
        m.storage.append_evaluation(self.store.runtime,row)
        return values

    def test_coverage_checks_all_regular_bars_and_excludes_lunch(self):
        day=date(2026,11,10);values=self.review_rows(day,full=False)
        result=review.review(self.store,day,use_model=False)
        asset=result['assets'][0]
        self.assertFalse(asset['data_complete']);self.assertEqual(len(asset['data_coverage']['missing_bar_ends']),47)
        self.assertTrue(review.intraday_coverage(values,day)['complete'])
        missing=review.intraday_coverage(values[:8]+values[9:],day)
        self.assertFalse(missing['complete']);self.assertEqual(missing['missing_bar_ends'],[values[8]['at']])
        self.assertFalse(any('12:' in at for at in missing['missing_bar_ends']))

    def test_verified_halt_excludes_only_pre_resume_slots(self):
        day=date(2026,11,10);values=self.review_rows(day)
        proof={'verified_session_date':str(day),'verified_session_start':'10:30',
               'verified_session_source':'https://example.test/notice',
               'published_at':'2026-11-09T19:00:00+08:00','collected_at':'2026-11-10T08:55:00+08:00'}
        notice={'status':'verified','symbol':self.cfg['symbol'],'evidence':proof}
        cfg={**self.cfg,'intraday_observer':{'session_notice':notice}}
        coverage=review.intraday_coverage(values[12:],day,cfg)
        self.assertTrue(coverage['complete'])
        self.assertEqual((coverage['expected_count'],coverage['present_count']), (36,36))
        self.assertEqual(coverage['excluded_halt_bar_count'],12)
        missing=review.intraday_coverage(values[13:],day,cfg)
        self.assertEqual(missing['missing_bar_ends'],[values[12]['at']])
        conflicting=review.intraday_coverage(values[11:],day,cfg)
        self.assertFalse(conflicting['complete'])
        self.assertEqual(conflicting['unexpected_halt_bar_ends'],[values[11]['at']])
        proof['verified_session_date']='2026-11-09'
        self.assertEqual(review.intraday_coverage(values[12:],day,cfg)['expected_count'],48)

    def test_late_fills_invalidate_completed_review_cache(self):
        day=date(2026,11,10);self.review_rows(day)
        first=review.review(self.store,day,use_model=False)
        self.assertTrue(first['assets'][0]['data_complete']);self.assertEqual(first['actual']['completed_rounds'],0)
        state=m.load_state(self.store.runtime);cfg={**self.cfg,'plan_date':str(day)}
        m.record_fill(state,'buy',500,3.6,cfg,datetime(2026,11,10,10,tzinfo=m.CN))
        m.record_fill(state,'sell',500,3.7,cfg,datetime(2026,11,10,11,tzinfo=m.CN));m.save_state(self.store.runtime,state)
        second=review.review(self.store,day,use_model=False)
        self.assertEqual(second['actual']['completed_rounds'],1)
        self.assertEqual(second['actual']['net'],'49.6')
        self.assertNotEqual(first['input_fingerprint'],second['input_fingerprint'])
        self.assertEqual(review.review(self.store,day,use_model=False),second)

    def test_scheduled_review_does_not_wait_for_backup_or_a_stalled_model(self):
        from threading import Event
        day = date(2026, 11, 10)
        self.review_rows(day)
        release = Event()
        self.addCleanup(release.set)
        with patch.object(self.store.db, 'daily_backup', side_effect=AssertionError), \
             patch.object(review, 'model_json', side_effect=lambda *a, **kw: release.wait(5)), \
             patch.object(review, 'MODEL_DEADLINE_SECONDS', 0.1):
            result = review.review(self.store, day, scheduled=True)
            self.assertIn('TimeoutError', result['model_error'])
            self.assertEqual(result['model_review']['assets'][0]['source'], 'deterministic_fallback')
            self.assertEqual(self.store.db.read_document(self.store.runtime/f'reviews/{day}.json'), result)
            fresh = review.review(self.store, day, use_model=False, scheduled=True)
            self.assertEqual(review.review(self.store, day, use_model=False, scheduled=True), fresh)
            self.assertIsNone(self.store.db.read_document(self.store.runtime/'health/backup.json'))

    def test_out_of_window_service_replay_does_not_open_ledger(self):
        import os
        with patch.dict(os.environ, AI_INVEST_SCHEDULED_REVIEW='1'), patch.object(sys, 'argv', ['review']), \
             patch.object(review, 'datetime') as clock, patch.object(review, 'PlanStore') as store:
            clock.now.return_value = datetime(2026, 12, 24, 17, 36)
            review._run_main()
            store.assert_not_called()
        for h, m in [(15, 15), (15, 25), (16, 0)]:
            self.assertTrue(review.scheduled_window(datetime(2026, 12, 24, h, m)))

    def test_new_bars_refresh_report_and_cached_review_retries_backup(self):
        day=date(2026,11,10);self.review_rows(day,full=False)
        first=review.review(self.store,day,use_model=False)
        self.review_rows(day)
        original = self.store.db.daily_backup
        with patch.object(self.store.db,'daily_backup',side_effect=OSError('temporary')) as backup:
            second=review.review(self.store,day,use_model=False)
            self.assertTrue(second['assets'][0]['data_complete'])
            self.assertNotEqual(second['input_fingerprint'],first['input_fingerprint'])
            self.assertEqual(m.storage.read_document(self.store.runtime/'health/backup.json')['status'],'failed')
            backup.side_effect = original
            third=review.review(self.store,day,use_model=False)
            self.assertEqual(third,second);self.assertEqual(backup.call_count,2)
            self.assertEqual(m.storage.read_document(self.store.runtime/'health/backup.json')['status'],'complete')

    def test_review_signal_ledger_change_invalidates_cache_without_inventing_fills(self):
        day=date(2026,11,10);self.review_rows(day)
        first=review.review(self.store,day,use_model=False)
        m.storage.append_signal(self.store.runtime,{'at':'2026-11-10T14:00:00+08:00','kind':'BUY_T','quantity':500,'price':3.69,'notification':'accepted'})
        second=review.review(self.store,day,use_model=False)
        self.assertNotEqual(first['input_fingerprint'],second['input_fingerprint'])
        self.assertEqual(second['assets'][0]['signal_alignment']['summary']['signal_count'],1)
        self.assertEqual(second['actual']['completed_rounds'],0)
        self.assertEqual(second['review_version'],5)

    def test_model_review_is_filtered_to_known_assets_without_duplicates(self):
        day=date(2026,11,10);self.review_rows(day)
        opinion={'summary':'all','assets':[{'symbol':self.cfg['symbol'],'summary':'chip','findings':['evidence'],'improvements':['validate']},
                                          {'symbol':'sh000000','summary':'unknown'},{'symbol':self.cfg['symbol'],'summary':'duplicate'}]}
        with patch.object(review,'model_json',return_value=(opinion,{'model':'test'})):
            result=review.review(self.store,day,use_model=True)
        self.assertEqual([a['symbol'] for a in result['model_review']['assets']],[self.cfg['symbol']])
        self.assertEqual(result['model_review']['assets'][0]['summary'],'chip')

    def test_next_plan_receives_per_symbol_alignment_and_pending_validation(self):
        research=self.research()
        for group in research['news'].values():
            for item in group['items']:item.update(url='https://example.com/'+item['id'],at='2026-11-11T16:00:00+08:00')
        prior={'date':'2026-11-11','assets':[{'symbol':'sh513310','signal_alignment':{'summary':{'signal_count':0},'improvements':[{'code':'plan_price','auto_apply':False}]}}]}
        with patch.object(gen,'collect_inputs',return_value={'cutoff':'2026-11-11','errors':{},'news':{},'overnight':{}}),patch.object(gen,'build_research',return_value=research),patch.object(self.store.db,'reviews',return_value=[prior]),patch.object(gen,'model_json',return_value=(self.decisions(research),{'model':'test'})) as model:
            result=gen.generate(self.store,date(2026,11,12),preview=True)
        self.assertEqual(result['status'],'preview')
        asset=model.call_args.args[0]['previous_reviews'][0]['assets'][0]
        self.assertEqual(asset['symbol'],'sh513310')
        self.assertEqual(asset['signal_alignment'],{'signal_count':0})
        self.assertFalse(asset['pending_validation'][0]['auto_apply'])

    def test_model_calls_are_isolated_to_one_instrument(self):
        day=date(2026,11,10);self.review_rows(day)
        registry=self.store._read();second=copy.deepcopy(registry['plans'][0]);second.update(id='2026-11-10_sh512880',legacy_runtime=False)
        second['config'].update(symbol='sh512880',name='证券ETF',plan_date=str(day));registry['plans'].append(second);self.store._save(registry)
        def answer(payload,**kwargs):
            self.assertEqual(len(payload['assets']),1)
            asset=payload['assets'][0];self.assertEqual(payload['only_symbol'],asset['symbol'])
            return {'assets':[{'symbol':asset['symbol'],'summary':'仅分析本标的','findings':['已有独立证据'],'improvements':['继续验证']}]},{'model':'test'}
        with patch.object(review,'model_json',side_effect=answer) as model:
            result=review.review(self.store,day,use_model=True)
        self.assertEqual(model.call_count,2)
        self.assertEqual({call.args[0]['only_symbol'] for call in model.call_args_list},{'sh513310','sh512880'})
        self.assertEqual(result['model_review']['scope'],'one_instrument_per_request')

    def test_model_numeric_assertion_is_rejected_and_retried(self):
        day=date(2026,11,10);self.review_rows(day)
        opinion={'assets':[{'symbol':self.cfg['symbol'],'summary':'价格是1.919','findings':[],'improvements':[]}]}
        with patch.object(review,'model_json',return_value=(opinion,{'model':'test'})) as model:
            first=review.review(self.store,day,use_model=True)
            second=review.review(self.store,day,use_model=True)
        self.assertEqual(model.call_count,2)
        self.assertEqual(first['model_review']['assets'][0]['source'],'deterministic_fallback')
        self.assertNotIn('1.919',first['model_review']['assets'][0]['summary'])
        self.assertEqual(first['review_model_audit'][0]['status'],'rejected')
        self.assertIn('1.919',first['review_model_audit'][0]['response']['assets'][0]['summary'])
        self.assertTrue(second['model_error'])

    def test_portfolio_asset_review_summary_has_unmatched_turn_count(self):
        plan={'id':'p','config':{'symbol':'sh512880','name':'证券ETF','portfolio_policy':'v','allocation':{}}}
        asset=review.portfolio_asset_review(plan,[],[],[],{},date(2026,11,16),None)
        summary=asset['signal_alignment']['summary']
        self.assertEqual(summary['unmatched_turn_count'],0)
        self.assertEqual(summary['signal_count'],0)

    def test_notification_separates_core_t_and_account_daily_pnl(self):
        result={'date':'2026-11-16','assets':[
                    {'name':'证券ETF','portfolio_rebalance':{'buy_quantity':100,'sell_quantity':200,'fees':'0.60',
                     'policy_violations':[{'fill_id':'x','reasons':['a']}]},'signal_alignment':{'summary':{'signal_count':1}}},
                    {'name':'中韩半导体','signal_alignment':{'summary':{'signal_count':2,'unmatched_turn_count':3}}}],
                'actual':{'completed_rounds':2,'net':'14.60'},
                'portfolio':{'daily_pnl':'123.45','daily_return':'.0016'}}
        message=review.notification_message(result)
        self.assertIn('证券ETF（核心组合）：买入100份，卖出200份，费用0.60元，违规1条',message)
        self.assertIn('中韩半导体：通知信号2，事后转折未对应3',message)
        self.assertIn('完整回转 2 笔，净额 14.60元',message)
        self.assertIn('日盈亏：123.45元',message)
        self.assertIn('日收益率：0.16%',message)
        self.assertIn('不是组合成交毛额',message)
        self.assertIn('事后转折不是胜率',message)

    def test_notification_missing_pnl_and_legacy_summary_do_not_raise(self):
        result={'date':'2026-11-16','assets':[{'name':'中韩半导体','signal_alignment':{'summary':{'signal_count':1}}}],
                'actual':{'completed_rounds':0,'net':'0'},'portfolio':None}
        message=review.notification_message(result)
        self.assertIn('事后转折未对应0',message)
        self.assertIn('日盈亏：待确认',message)
        self.assertIn('日收益率：待确认',message)
        self.assertIn('缺少完整收盘估值、账户或盘前净值基准',message)


if __name__=='__main__':unittest.main()
