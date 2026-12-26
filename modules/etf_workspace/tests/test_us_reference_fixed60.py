from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
import math
import json
import gzip
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from modules.etf_workspace import us_reference_fixed60 as policy
from modules.etf_workspace import portfolio_signal_policy as core
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import daily_plan_data as data
from modules.etf_workspace import activate_us_reference as activation
from modules.etf_workspace.trading_workspace import PlanStore
from modules.etf_workspace import us_reference_signal_generator as production
from modules.etf_workspace import refresh_us60_references as refresh


class Fixed60Tests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026,12,16)  # Wednesday: explicitly not the old weekly buy day.
        self.cutoff = '2026-12-15'
        self.account = dict(cash='100000',other_assets='0',initial_capital='100000',
                            max_loss_fraction='.2',revision=3,confirmed_at=self.cutoff+'T16:00:00+08:00',holdings=[])
        days = [self.day-timedelta(days=i) for i in range(200,0,-1)]
        days = [d for d in days if data.trading_day(d)]
        self.inputs = {'cutoff':self.cutoff,'daily':{},'references':{},'macro':{'date':self.cutoff,'term':True}}
        for i,s in enumerate(policy.SYMBOLS):
            rows = [{'date':str(d),'open':4*1.001**j,'high':4.01*1.001**j,'low':3.99*1.001**j,
                     'close':4*1.001**j,'volume':1000000+i*100} for j,d in enumerate(days)]
            self.inputs['daily'][s] = {'bars':deepcopy(rows[-90:]),'signal_bars':rows,
                                     'raw_history':{r['date']:deepcopy(r) for r in rows}}
        for ref in ('QQQ','SPY'):
            self.inputs['references'][ref] = {'bars':[{'date':str(d),'close':100*1.001**j} for j,d in enumerate(days)]}

    def records(self, selected=None, account=None):
        a = account or self.account
        chosen = selected or policy.decision(self.inputs,a,self.day)
        return policy.build_records(a,self.inputs,{},self.day,'new-analysis',chosen)

    def quotes(self,now):
        return {s:monitor.Feed([],4,now,bid=3.999,ask=4.001) for s in self.inputs['daily']}

    def test_regression_matches_exact_exponential_and_no_future_data_needed(self):
        values = [math.exp(.001*i) for i in range(100)]
        self.assertAlmostEqual(policy.score(values),math.expm1(.25),places=11)

    def test_pool_representative_and_fixed_weights(self):
        chosen = policy.decision(self.inputs,self.account,self.day)
        self.assertEqual(chosen['representative'],'sh513100')
        self.assertNotIn('sz159941',chosen['scores'])
        self.assertEqual(Decimal(chosen['weights'][chosen['selected']]),Decimal('.60'))
        self.assertEqual(Decimal(chosen['weights']['sh511010']),Decimal('.35'))
        self.assertEqual(sum(map(Decimal,chosen['weights'].values())),Decimal('.95'))

    def test_vix_blocks_equities_not_gold_and_soybean(self):
        self.inputs['macro']['term'] = False
        chosen = policy.decision(self.inputs,self.account,self.day)
        self.assertTrue(set(chosen['scores']) <= {'sz159985','sh518880'})

    def test_stop_and_cooldown_follow_actual_holdings(self):
        self.account['holdings'] = [{'symbol':'sh518880','quantity':100}]
        chosen = policy.decision(self.inputs,self.account,self.day,{'peak':{'sh518880':100}})
        self.assertIn('sh518880',chosen['stopped'])
        self.assertEqual(chosen['state']['cooldown']['sh518880'],'2026-12-23')
        self.assertNotIn('sh518880',chosen['scores'])

    def test_new_validator_does_not_relax_legacy_weights(self):
        cfg = next(r['config'] for r in self.records() if r['config']['allocation']['action']=='buy')
        monitor.validate_config(cfg)
        bad = deepcopy(cfg);bad['allocation']['target_weight']='.9'
        with self.assertRaises(ValueError):monitor.validate_config(bad)
        bad = deepcopy(cfg);bad.update(portfolio_policy=core.VERSION,rule_version=core.VERSION)
        with self.assertRaises(ValueError):monitor.validate_config(bad)

    def test_midweek_buy_and_fill_use_new_version(self):
        cfg = next(r['config'] for r in self.records() if r['config']['allocation']['action']=='buy')
        now = datetime(2026,12,16,10,tzinfo=monitor.CN)
        report = core.assess(cfg,{'history':[]},self.account,self.quotes(now),now)
        self.assertEqual(report['status'],'portfolio_ready')
        self.assertEqual(report['events'][-1]['rule_version'],policy.VERSION)
        state = {'history':[]}
        core.record_fill(state,'buy',100,4,cfg,now,self.account)
        self.assertEqual(state['history'][-1]['rule_version'],policy.VERSION)
        self.assertEqual(core.remaining_allocation(cfg,state)['completed_quantity'],100)

    def test_stale_account_cannot_emit_buy(self):
        cfg = next(r['config'] for r in self.records() if r['config']['allocation']['action']=='buy')
        now = datetime(2026,12,16,10,tzinfo=monitor.CN)
        a = deepcopy(self.account);a['confirmed_at']='2026-11-29T16:00:00+08:00'
        report = core.assess(cfg,{'history':[]},a,self.quotes(now),now)
        self.assertEqual(report['status'],'portfolio_blocked')
        self.assertFalse(any(e['kind']=='PORTFOLIO_BUY' for e in report['events']))

    def test_no_spending_unconfirmed_sales_and_no_reentry_drift(self):
        self.account['cash']='1000'
        self.account['holdings']=[{'symbol':'sh512880','quantity':1000}]
        self.inputs['daily']['sh512880']=deepcopy(self.inputs['daily']['sh511010'])
        records = self.records()
        buys = [r['config'] for r in records if r['config']['allocation']['action']=='buy']
        self.assertLessEqual(sum(Decimal(r['allocation']['cash_budget']) for r in buys),Decimal('1000'))
        for cfg in buys:
            report = core.assess(cfg,{'history':[]},self.account,self.quotes(datetime(2026,12,16,10,tzinfo=monitor.CN)),datetime(2026,12,16,10,tzinfo=monitor.CN))
            self.assertEqual(report['status'],'portfolio_blocked')
        chosen = policy.decision(self.inputs,self.account,self.day)
        self.records(chosen)
        next_decision = policy.decision(self.inputs,self.account,self.day,chosen['state'])
        self.assertFalse(next_decision['changed'])
        next_records = self.records(next_decision)
        self.assertTrue(any(r['config']['allocation']['action']=='sell' for r in next_records))

    def test_activation_is_idempotent_and_preserves_account_and_floor(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PlanStore(tmp,monitor.DEFAULT_CONFIG)
            old = {'version':core.VERSION,'enabled':True,'revision':3,'buy_floor':'57234.65'}
            store.db.write_document(store.runtime/'strategy/active.json',old)
            before = deepcopy(store._read().get('account'))
            now = datetime(2026,12,10,16,tzinfo=monitor.CN)
            active = activation.activate(store,now=now)
            self.assertEqual(active['effective_date'],'2026-12-11')
            self.assertEqual(active['previous_policy'],old)
            self.assertEqual(active['buy_floor'],old['buy_floor'])
            self.assertEqual(activation.activate(store,now=now),active)
            self.assertEqual(store._read().get('account'),before)

    def test_future_and_stale_inputs_fail_closed(self):
        for mutate in (
            lambda x:x.update(cutoff='2026-12-14'),
            lambda x:x['references']['QQQ']['bars'][-1].update(date=str(self.day)),
            lambda x:x['daily']['sh511010']['signal_bars'][-1].update(date=str(self.day)),
        ):
            inputs = deepcopy(self.inputs);mutate(inputs)
            with self.assertRaises(ValueError):policy.decision(inputs,self.account,self.day)

    def test_stale_account_blocks_generation_before_data_or_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PlanStore(tmp,monitor.DEFAULT_CONFIG)
            stale = deepcopy(self.account);stale['confirmed_at']='2026-11-29T16:00:00+08:00'
            before = store.all()
            with patch('modules.etf_workspace.daily_plan_generator.account_view',return_value=stale), patch.object(policy,'collect') as collect:
                result = production.generate(store,self.day,datetime(2026,12,16,9,tzinfo=monitor.CN),True,
                                             {'activated_at':'2026-12-10T16:00:00+08:00'})
            self.assertEqual(result['status'],'failed')
            self.assertIn('2026-11-29',result['message'])
            collect.assert_not_called()
            self.assertEqual(store.all(),before)

    def test_overseas_fallback_preserves_levels_and_rejects_corporate_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'references.json.gz'
            rows = [{'date':str(date(2026,12,15)-timedelta(days=600-i)),
                     'close':100+i*.1,'raw_close':200+i*.2} for i in range(601)]
            archive = rows[:-5]
            with gzip.open(path,'wt') as f:json.dump({'QQQ':{'bars':archive,'source':'frozen-yahoo'}},f)
            raw = [{'d':r['date'],'c':str(r['raw_close'])} for r in rows]
            factors = [{'d':'2020-01-01','f':'1','c':'0'}]
            def read(url):
                if 'getDailyK' in url:return 'var x=('+json.dumps(raw)+');'
                return 'var x='+json.dumps({'data':factors})+';'
            now = datetime(2026,12,16,8,tzinfo=monitor.CN)
            quote = {'close': str(rows[-1]['raw_close']), 'previous': str(rows[-2]['raw_close']), 'dividend':'0'}
            with patch.object(policy,'REFERENCE_SEED',path),patch.object(data,'read_url',side_effect=read), \
                 patch.object(policy, 'tencent_session', return_value=quote):
                result = policy.foreign_from_seed('QQQ',self.day,now)
                self.assertEqual(result['bars'][-1]['close'],rows[-1]['close'])
                self.assertEqual(len(result['bars']),len(rows))
                factors.append({'d':'2026-12-12','f':'1','c':'.5'})
                with self.assertRaisesRegex(ValueError,'分红或拆股'):
                    policy.foreign_from_seed('QQQ',self.day,now)

    def test_refresh_refuses_unadjusted_dividend_then_restores_server_fallback(self):
        target = date(2026, 12, 21)
        now = datetime(2026, 12, 21, 8, 55, tzinfo=monitor.CN)
        days = [str(date(2026, 12, 18)-timedelta(days=i)) for i in reversed(range(502))]
        rows = [{'date': d, 'raw_close': 100., 'close': 100.} for d in days]
        prior = {s: {'bars': rows[:-1], 'source': 'Yahoo'} for s in ('QQQ', 'SPY')}
        candidates = {s: {'bars': deepcopy(rows), 'source': 'Yahoo'} for s in prior}

        def read(url):
            if 'getDailyK' in url:
                return 'var x=('+json.dumps([{'d': d, 'c': 100} for d in days])+');'
            events = [{'d': '2020-01-01', 'f': 1, 'c': -1}]
            if 'SPY' in url:
                events.append({'d': days[-1], 'f': 1, 'c': 0})
            return 'var x='+json.dumps({'data': events})+';'

        with tempfile.TemporaryDirectory() as tmp, patch.object(data, 'read_url', side_effect=read):
            path = Path(tmp)/'references.json.gz'
            original = gzip.compress(json.dumps(prior).encode())
            path.write_bytes(original)
            with patch.object(policy, 'yahoo_history', side_effect=lambda s, *_: candidates[s]):
                with self.assertRaisesRegex(ValueError, '未反映分红'):
                    refresh.refresh(target, now, path)
                self.assertEqual(path.read_bytes(), original)
                for r in candidates['SPY']['bars'][:-1]:
                    r['close'] = 99.
                refresh.refresh(target, now, path)
            with patch.object(policy, 'REFERENCE_SEED', path), patch.object(policy, 'yahoo_history') as remote:
                live = policy.foreign('SPY', target, now)
                remote.assert_not_called()
            self.assertEqual(live['archive_cutoff'], '2026-12-18')
            self.assertEqual([r['close'] for r in live['bars'][-2:]], [99., 100.])
            self.assertEqual(live['cross_check_overlap'], 21)

    def test_foreign_recovers_from_network_failure_but_not_price_conflict(self):
        now = datetime(2026, 12, 16, 9, tzinfo=monitor.CN)
        prior = self.cutoff
        days = [prior]
        for _ in range(26):
            days.append(policy.prior_us_session(days[-1]))
        bars = [{'date': d, 'close': 10.} for d in reversed(days)]
        with patch.object(policy, 'foreign_from_seed', side_effect=TimeoutError) as cn, \
             patch.object(policy, 'yahoo_history', return_value={'bars': bars}) as remote:
            self.assertEqual(policy.foreign('QQQ', self.day, now)['fallback_from'], 'sina')
            bars.pop()
            with self.assertRaisesRegex(ValueError, '最近美股收盘'):
                policy.foreign('QQQ', self.day, now)
            cn.side_effect = policy.ReferenceConflict('分红冲突')
            with self.assertRaisesRegex(ValueError, '分红冲突'):
                policy.foreign('QQQ', self.day, now)
            self.assertEqual(remote.call_count, 2)

    def test_macro_reads_only_same_day_official_prefetch_and_rejects_stale_online(self):
        from modules.etf_workspace.dbp.strategy import feeds
        now = datetime(2026, 12, 16, 9, tzinfo=monitor.CN)
        values = {s: {self.cutoff: 15.} for s in feeds.OVERSEAS_EQUITY_VOL}
        for s in feeds.FX_LAGS:
            values[s] = {str(self.day-timedelta(days=i)): 1. for i in range(1, 40)}
        labels = feeds.OverseasSources({s: 'CBOE' for s in values}, now.isoformat())
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {'ETF_DBP_RUNTIME': tmp}), \
             patch.object(feeds, 'datetime', wraps=datetime) as clock, patch.object(data, 'read_url') as remote:
            clock.now.return_value = now
            feeds._write_overseas_cache(str(self.day), values, labels)
            self.assertEqual(policy.macro(self.day, now)['via'], 'dbp_prefetch')
            remote.assert_not_called()
            labels['VIX'] = 'CBOE + CNBC'
            values['VIX'][policy.prior_us_session(self.cutoff)] = 14.
            feeds._write_overseas_cache(str(self.day), values, labels)
            self.assertEqual(policy.macro(self.day, now)['source'], 'CBOE + CNBC')
            remote.assert_not_called()
            labels['VIX3M'] = 'Yahoo'
            feeds._write_overseas_cache(str(self.day), values, labels)
            remote.return_value = 'DATE,CLOSE\n12/14/2026,12\n'
            with self.assertRaisesRegex(ValueError, '过期'):
                policy.macro(self.day, now)
            remote.assert_called()

    def test_macro_uses_early_close_and_regular_availability_in_new_york(self):
        prefetched = ({'VIX': 15.0, 'VIX3M': 16.0}, 'CBOE')
        with patch.object(policy, 'cached_cboe_term', return_value=prefetched) as cached:
            with self.assertRaisesRegex(ValueError, 'VIX尚未收盘'):
                policy.macro(date(2026, 12, 25), datetime(2026, 12, 25, 2, 14, tzinfo=monitor.CN))
            cached.assert_not_called()
            self.assertEqual(
                policy.macro(date(2026, 12, 25), datetime(2026, 12, 25, 2, 16, tzinfo=monitor.CN))['date'],
                '2026-12-24')
            for now in (datetime(2026, 7, 3, 1, 16, tzinfo=monitor.CN),   # 13:16 ET July 2
                        datetime(2026, 7, 3, 4, 14, tzinfo=monitor.CN)):  # 16:14 ET July 2
                with self.subTest(now=now), self.assertRaisesRegex(ValueError, 'VIX尚未收盘'):
                    policy.macro(date(2026, 7, 6), now)
            self.assertEqual(
                policy.macro(date(2026, 7, 6), datetime(2026, 7, 3, 4, 16, tzinfo=monitor.CN))['date'],
                '2026-07-02')

    def test_foreign_from_seed_uses_session_availability_not_fixed_1615(self):
        target = date(2026, 12, 28)
        end = date(2026, 12, 23)
        days = [str(end - timedelta(days=i)) for i in reversed(range(502))]
        archive = {'source': 'test',
                   'bars': [{'date': d, 'close': 100., 'raw_close': 100.} for d in days]}
        raw = [{'d': d, 'c': '100'} for d in days] + [{'d': '2026-12-24', 'c': '100'}]

        def read(url):
            if 'getDailyK' in url:
                return 'var x=(' + json.dumps(raw) + ');'
            return 'var x=' + json.dumps({'data': [{'d': '2020-01-01', 'f': '1', 'c': '0'}]}) + ';'

        quote = {'date': '2026-12-24', 'close': '100', 'previous': '100', 'dividend': '0'}
        with patch.object(data, 'read_url', side_effect=read), \
             patch.object(policy, 'tencent_session', return_value=quote) as session:
            before = policy.foreign_from_seed(
                'QQQ', target, datetime(2026, 12, 25, 2, 14, tzinfo=monitor.CN), archive=archive)
            self.assertEqual(before['bars'][-1]['date'], '2026-12-23')
            session.assert_not_called()
            after = policy.foreign_from_seed(
                'QQQ', target, datetime(2026, 12, 25, 2, 16, tzinfo=monitor.CN), archive=archive)
            self.assertEqual(after['bars'][-1]['date'], '2026-12-24')
            session.assert_called_once_with('QQQ', '2026-12-24')

    def test_yahoo_history_uses_session_close_plus_fifteen_in_exchange_timezone(self):
        ny = ZoneInfo('America/New_York')

        def chart_for(end):
            days = [end - timedelta(days=i) for i in reversed(range(502))]
            stamps = [int(datetime.combine(d, time(12), ny).timestamp()) for d in days]
            values = [100.0] * len(days)
            return {'chart': {'result': [{
                'meta': {'exchangeTimezoneName': ny.key, 'symbol': 'QQQ'},
                'timestamp': stamps,
                'indicators': {'adjclose': [{'adjclose': values}],
                               'quote': [{'close': values}]}}]}}

        with patch.object(data, 'read_json', return_value=chart_for(date(2026, 12, 24))):
            before = policy.yahoo_history(
                'QQQ', date(2026, 12, 28), datetime(2026, 12, 25, 2, 14, tzinfo=monitor.CN))
            self.assertEqual(before['bars'][-1]['date'], '2026-12-23')
            after = policy.yahoo_history(
                'QQQ', date(2026, 12, 28), datetime(2026, 12, 25, 2, 16, tzinfo=monitor.CN))
            self.assertEqual(after['bars'][-1]['date'], '2026-12-24')
        with patch.object(data, 'read_json', return_value=chart_for(date(2026, 7, 2))):
            before = policy.yahoo_history(
                'QQQ', date(2026, 7, 6), datetime(2026, 7, 3, 1, 16, tzinfo=monitor.CN))
            self.assertEqual(before['bars'][-1]['date'], '2026-07-01')
            after = policy.yahoo_history(
                'QQQ', date(2026, 7, 6), datetime(2026, 7, 3, 4, 16, tzinfo=monitor.CN))
            self.assertEqual(after['bars'][-1]['date'], '2026-07-02')

    def test_foreign_continuity_skips_historical_unscheduled_closure(self):
        days = []
        day = date(2025, 1, 10)
        skipped = {date(2025, 1, 9), date(2025, 1, 1), date(2024, 12, 25)}
        while len(days) < 27:
            if day.weekday() < 5 and day not in skipped:
                days.append(day.isoformat())
            day -= timedelta(days=1)
        bars = [{'date': d, 'close': 10.} for d in reversed(days)]
        with patch.object(policy, 'foreign_from_seed', return_value={'bars': bars}), \
             patch.object(policy, 'yahoo_history', side_effect=AssertionError('unexpected fallback')):
            result = policy.foreign('QQQ', date(2025, 1, 13),
                                    datetime(2025, 1, 13, 9, tzinfo=monitor.CN))
        self.assertEqual(result['bars'][-1]['date'], '2025-01-10')

    def test_domestic_cash_update_requires_both_closes_adjusted_previous_and_event(self):
        now = datetime(2026, 12, 22, 8, tzinfo=monitor.CN)
        prior = {'bars': [{'date': '2026-12-17', 'close': 98., 'raw_close': 98.},
                          {'date': '2026-12-18', 'close': 100., 'raw_close': 100.}]}
        current = {'date': '2026-12-21', 'close': '102', 'previous': '99', 'dividend': '1'}
        confirm = dict(current)
        with patch.object(policy, 'tencent_session', return_value=current), \
             patch.object(refresh, '_sina_close', return_value=confirm):
            result = refresh._domestic_update('QQQ', prior, current['date'], now)
            self.assertEqual([r['close'] for r in result['bars']], [97.02, 99., 102.])
            self.assertEqual(prior['bars'][-1]['close'], 100.)
            policy._check_known_actions(result, result, current['date'])
            result['bars'][-2]['close'] = 100.
            with self.assertRaisesRegex(policy.ReferenceConflict, '分红'):
                policy._check_known_actions(result, result, current['date'])
            for field, value in [('previous','99.002'), ('close','102.01')]:
                with patch.dict(confirm, {field: value}), self.assertRaisesRegex(ValueError, '不符'):
                    refresh._domestic_update('QQQ', prior, current['date'], now)
            with patch.dict(current, {'dividend':'0'}), self.assertRaisesRegex(ValueError, '不符'):
                refresh._domestic_update('QQQ', prior, current['date'], now)

    def test_tencent_cash_session_rejects_after_hours_and_split(self):
        row = ['']*36
        row[2:5] = ['QQQ.OQ','102','99']
        row[30], row[35] = '2026-12-21 16:00:01', 'USD'
        event = {'FHcontent':'每股分配1美元', 'cqr':'2026-12-21', 'hgcgContent':''}
        bar = [event['cqr'], '100', '102', '103', '99', '125', event]
        node = {'qt': {'usQQQ.OQ': row}, 'qfqday': [bar], 'pandata': {'last': '108'}}
        with patch.object(data, 'read_json', return_value={'data': {'usQQQ.OQ': node}}):
            result = policy.tencent_session('QQQ', '2026-12-21')
            self.assertEqual((result['close'], result['dividend']), ('102', '1'))
            with patch.dict(event, {'hgcgContent':'1拆2'}), self.assertRaises(policy.ReferenceConflict):
                policy.tencent_session('QQQ', '2026-12-21')
            row[30] = '2026-12-21 18:01:00'
            with self.assertRaises(ValueError):
                policy.tencent_session('QQQ', '2026-12-21')

    def test_tencent_early_close_session_uses_official_close(self):
        row = ['']*36
        row[2:5], row[30], row[35] = ['QQQ.OQ','102','99'], '2026-12-24 13:00:01', 'USD'
        bar = ['2026-12-24', '100', '102', '103', '99', '125']
        node = {'qt': {'usQQQ.OQ': row}, 'qfqday': [bar], 'pandata': {'last': '108'}}
        with patch.object(data, 'read_json', return_value={'data': {'usQQQ.OQ': node}}):
            result = policy.tencent_session('QQQ', '2026-12-24')
            self.assertEqual((result['close'], result['timestamp']), ('102', '2026-12-24 13:00:01'))
            for stamp in ('2026-12-24 16:00:01', '2026-12-24 18:01:00'):
                row[30] = stamp
                with self.assertRaisesRegex(ValueError, '腾讯美股收盘标的或日期不符'):
                    policy.tencent_session('QQQ', '2026-12-24')

    def test_sina_close_uses_official_early_close_stamp(self):
        fields = ['']*30
        fields[1], fields[4], fields[26] = '680.84', '3.58', '677.26'
        fields[25], fields[29] = 'Dec 24 01:00PM EST', '2026'
        response = MagicMock()
        response.__enter__.return_value = response
        def quoted():
            return ('var hq_str_gb_qqq="' + ','.join(fields) + '";').encode('gb18030')
        response.read.return_value = quoted()
        with patch.object(refresh, 'urlopen', return_value=response):
            result = refresh._sina_close('QQQ', '2026-12-24')
            self.assertEqual(result['timestamp'], 'Dec 24 01:00PM EST')
            fields[25] = 'Dec 24 04:00PM EST'
            response.read.return_value = quoted()
            with self.assertRaisesRegex(ValueError, '非目标常规收盘'):
                refresh._sina_close('QQQ', '2026-12-24')

    def test_maintenance_fallback_verifies_daily_prices_and_cash_event_independently(self):
        now = datetime(2026, 12, 25, 8, tzinfo=monitor.CN)
        prior = {'bars': [{'date': '2026-12-23', 'close': 100., 'raw_close': 100.}]}
        current = {'date': '2026-12-24', 'close': '102', 'previous': '99', 'dividend': '1'}
        bars = [dict(d='2026-12-23', l=98, h=101, c=100, v=200),
                dict(d='2026-12-24', l=99, h=103, c=102, v=300)]
        factors = [dict(d='2025-01-02', f=1, c=-1), dict(d='2026-12-24', f=1, c=0)]
        def update():
            return refresh._domestic_update('QQQ', prior, current['date'], now)
        with patch.object(policy, 'tencent_session', return_value=current), \
             patch.object(refresh, '_sina_close', side_effect=OSError('403')), \
             patch.object(policy, 'sina_us_daily', return_value=(bars, 'daily')), \
             patch.object(policy, 'sina_us_factors', return_value=(factors, 'factors')):
            self.assertEqual(update()['bars'][0]['close'], 99.)
            for row, changes in [(bars[1], dict(c=101)), (factors[1], dict(f=2)), (factors[1], dict(c=-1))]:
                with patch.dict(row, changes), self.assertRaises(ValueError):
                    update()
            bars.pop()
            with self.assertRaisesRegex(ValueError, '相邻交易日'):
                update()

    def test_domestic_update_accepts_early_close_after_1315_et(self):
        now = datetime(2026, 12, 25, 2, 16, tzinfo=monitor.CN)  # 13:16 ET on 12-24
        prior = {'bars': [{'date': '2026-12-23', 'close': 100., 'raw_close': 100.}]}
        current = {'date': '2026-12-24', 'close': '102', 'previous': '100', 'dividend': '0'}
        with patch.object(policy, 'tencent_session', return_value=current), \
             patch.object(refresh, '_sina_close', return_value=dict(current)):
            result = refresh._domestic_update('QQQ', prior, current['date'], now)
        self.assertEqual(result['bars'][-1], {'date': '2026-12-24', 'close': 102., 'raw_close': 102.})

    def test_late_sina_daily_file_needs_a_complete_cash_session(self):
        now = datetime(2026, 12, 22, 8, tzinfo=monitor.CN)
        days = [str(date(2026,12,18)-timedelta(days=i)) for i in reversed(range(502))]
        archive = {'source': 'history', 'bars': [{'date': d,'close':100.,'raw_close':100.} for d in days]}
        def read(url):
            if 'getDailyK' in url:
                return 'var x=('+json.dumps([{'d': d, 'c': 100} for d in days])+');'
            return 'var x={"data":[{"d":"2020-01-01","f":"1","c":"0"}]};'
        quote = {'date':'2026-12-21','close':'101','previous':'100','dividend':'0'}
        with patch.object(data, 'read_url', side_effect=read), patch.object(policy, 'tencent_session', return_value=quote):
            result = policy.foreign_from_seed('SPY', now.date(), now, archive=archive)
            self.assertEqual(result['bars'][-1], {'date':'2026-12-21','close':101.,'raw_close':101.})
            quote.update(previous='99', dividend='1')
            with self.assertRaisesRegex(policy.ReferenceConflict, '分红或拆股'):
                policy.foreign_from_seed('SPY', now.date(), now, archive=archive)

    def test_refresh_blocks_missing_session_and_unrelated_price_revision(self):
        prior = {'bars': [dict(date='2026-12-16', raw_close=100., close=100.)]}
        candidate = {'bars': prior['bars'] + [dict(date='2026-12-18', raw_close=99., close=99.)]}
        with self.assertRaisesRegex(ValueError, '增量日线缺失'):
            refresh._verify_history('SPY', prior, candidate, '2026-12-18')
        candidate['bars'][0] = dict(prior['bars'][0], raw_close=102.)
        with self.assertRaisesRegex(ValueError, '被修订'):
            refresh._verify_history('SPY', prior, candidate, '2026-12-18')


if __name__ == '__main__':unittest.main()
