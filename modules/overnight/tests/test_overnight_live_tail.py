import json
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modules.overnight import live_tail as live
from modules.overnight import five_minute as base

DAY='2026-12-10'
NOW=datetime(2026,12,10,14,51,tzinfo=live.CN)
CODE='sh.600000'


def fixture():
    stocks={};quotes={};earlier={}
    for i in range(200):
        code='sh.'+str(600000+i)
        strong=i<100
        stocks[code]=dict(code=code,name='测试'+str(i),history_valid=True,trend=i==0,
                          sector='110000' if strong else '220000',typical_cash='100000000',
                          typical_volume='4600000',last_close='10')
        quotes[code]=dict(code=code,name='测试'+str(i),price=10.2 if strong else 10.05,
                          preclose=10,amount=120000000,volume=10000000,
                          quote_at=NOW.replace(second=0).isoformat(),upper_limit=11,lower_limit=9,source='tencent')
        earlier[code]={**quotes[code],'price':10.1 if strong else 10.05,'quote_at':'2026-12-10T14:30:30+08:00'}
    quotes[CODE]['price']=10.4
    bars=[]
    for t in base.MARKS:
        values=('10.10','10.20','10.00','10.10',200000)
        if t=='14:35':values=('10.20','10.35','10.19','10.30',400000)
        if t=='14:40':values=('10.30','10.32','10.20','10.28',100000)
        if t=='14:45':values=('10.28','10.34','10.27','10.32',100000)
        if t=='14:50':values=('10.32','10.40','10.30','10.40',200000)
        o,h,l,c,v=values
        bars.append(dict(day=DAY,time=t,open=o,high=h,low=l,close=c,volume=v,amount=str(D(c)*v)))
    feed=dict(code=CODE,period=5,adjustment='raw',source='sina',bars=bars)
    cache=dict(day=DAY,version=live.VERSION,as_of='2026-12-09',stocks=stocks)
    return cache,quotes,earlier,{CODE:feed}


class LiveTailTests(unittest.TestCase):
    def test_full_rules_produce_buy_without_fake_position(self):
        c,q,e,f=fixture();r=live.evaluate(c,q,e,f,NOW)
        self.assertEqual(r['status'],'signals');self.assertEqual(len(r['candidates']),1)
        row=r['candidates'][0]
        self.assertEqual(row['side'],'buy');self.assertEqual(row['structure']['retest_time'],'14:40')
        self.assertIsNone(row['trade_plan']['shares'])
        self.assertEqual(r['coverage']['minute_complete'],1)

    def test_market_missing_is_not_no_signal(self):
        c,q,e,f=fixture();q={k:q[k] for k in list(q)[:100]}
        self.assertEqual(live.evaluate(c,q,e,f,NOW)['status'],'data_unavailable')

    def test_weak_market_is_valid_no_signal_without_minute_requests(self):
        c,q,e,f=fixture()
        for r in q.values():r['price']=9.5
        r=live.evaluate(c,q,e,{},NOW)
        self.assertEqual(r['status'],'no_signal');self.assertEqual(r['coverage']['minute_required'],0)

    def test_missing_real_amount_bar_or_industry_stops_candidate(self):
        c,q,e,f=fixture();del f[CODE]['bars'][8]['amount']
        self.assertEqual(live.evaluate(c,q,e,f,NOW)['status'],'data_unavailable')
        c,q,e,f=fixture();c['stocks'][CODE]['sector']=None
        self.assertEqual(live.evaluate(c,q,e,f,NOW)['status'],'data_unavailable')

    def test_after_cutoff_bars_do_not_change_result_and_duplicate_rejected(self):
        c,q,e,f=fixture();a=live.evaluate(c,q,e,f,NOW)
        f[CODE]['bars'].append({**f[CODE]['bars'][-1],'time':'14:55','close':'100'})
        self.assertEqual(live.evaluate(c,q,e,f,NOW),a)
        f[CODE]['bars'].insert(4,f[CODE]['bars'][3].copy())
        self.assertEqual(live.evaluate(c,q,e,f,NOW)['status'],'data_unavailable')

    def test_stale_risk_name_future_quotes_and_locked_limits(self):
        c,q,e,f=fixture()
        self.assertEqual(len(live._quotes_valid(q,c['stocks'],NOW,'14:50:00','14:52:00')),200)
        q[CODE]['quote_at']='2026-12-10T14:52:00+08:00'
        self.assertNotIn(CODE,live._quotes_valid(q,[CODE],NOW,'14:50:00','14:52:00'))
        q[CODE]['quote_at']=NOW.isoformat();q[CODE]['name']='*ST测试'
        self.assertNotIn(CODE,live._quotes_valid(q,[CODE],NOW,'14:50:00','14:52:00'))
        c,q,e,f=fixture();q[CODE]['upper_limit']=10.4
        self.assertFalse(live.evaluate(c,q,e,f,NOW)['candidates'])

    def test_chasing_or_support_break_not_buy_signal(self):
        for price in (10.5,10.19):
            c,q,e,f=fixture();q[CODE]['price']=price
            self.assertFalse(live.evaluate(c,q,e,f,NOW)['candidates'])

    def test_publish_durable_dedupe_and_ambiguous_acceptance(self):
        c,q,e,f=fixture();result=live.evaluate(c,q,e,f,NOW)
        with TemporaryDirectory() as d:
            calls=[]
            def notify(text):calls.append(text);return {'errcode':0,'accepted_channels':['feishu']}
            # Pure renderer is separately tested; replace to isolate outbox.
            with patch('modules.overnight.live_tail_notice.render',return_value='signal'):
                self.assertEqual(live.publish(result,d,notify,lambda:NOW)['delivery']['status'],'sent')
                self.assertEqual(live.publish(result,d,notify,lambda:NOW)['delivery']['status'],'sent')
            self.assertEqual(len(calls),1)
            with live._db(Path(d)) as db:self.assertEqual(db.execute('select count(*) from signals').fetchone()[0],1)
        with TemporaryDirectory() as d:
            def unknown(text):raise TimeoutError()
            with patch('modules.overnight.live_tail_notice.render',return_value='signal'):
                self.assertEqual(live.publish(result,d,unknown,lambda:NOW)['delivery']['status'],'unknown')
                self.assertEqual(live.publish(result,d,unknown,lambda:NOW)['delivery']['status'],'unknown')

    def test_expired_result_never_inserts_buy(self):
        c,q,e,f=fixture();result=live.evaluate(c,q,e,f,NOW)
        late=NOW.replace(hour=15,minute=1)
        with TemporaryDirectory() as d:
            r=live.publish(result,d,clock=lambda:late)
            self.assertEqual(r['status'],'expired');self.assertFalse(r['candidates'])
            with live._db(Path(d)) as db:self.assertEqual(db.execute('select count(*) from signals').fetchone()[0],0)

    def test_tick_cache_live_flow_and_latest_quote_recheck(self):
        c,q,e,f=fixture()
        with TemporaryDirectory() as d:
            root=Path(d);(root/'prepared.json').write_text(json.dumps(c))
            (root/'market-1430.json').write_text(json.dumps(dict(day=DAY,quotes=e)))
            calls=[]
            def quote_fetch(codes,now):calls.append(list(codes));return {x:q[x] for x in codes}
            r=live.tick(runtime=root,now=NOW,quote_fetcher=quote_fetch,bar_fetcher=lambda code,now:f[code],clock=lambda:NOW)
            self.assertEqual(r['status'],'signals');self.assertEqual([len(x) for x in calls],[200,1])
            # Running the same timer again makes no requests and no duplicate signal.
            r=live.tick(runtime=root,now=NOW,quote_fetcher=quote_fetch,bar_fetcher=lambda *a:None,clock=lambda:NOW)
            self.assertEqual(r['status'],'signals');self.assertEqual(len(calls),2)

    def test_tick_after_close_reports_expiry_without_requesting_feed(self):
        late=NOW.replace(hour=15,minute=30)
        with TemporaryDirectory() as d:
            def forbidden(*a):self.fail('after-close network requested')
            r=live.tick(runtime=d,now=late,quote_fetcher=forbidden,bar_fetcher=forbidden,clock=lambda:late)
            self.assertEqual(r['status'],'expired');self.assertFalse(r['candidates'])

    def test_missing_preopen_cache_is_not_zero_candidates(self):
        with TemporaryDirectory() as d:
            r=live.tick(runtime=d,now=NOW,clock=lambda:NOW)
            self.assertEqual(r['status'],'data_unavailable')

    def test_read_marks_yesterday_or_current_expired_signal_as_history(self):
        c,q,e,f=fixture();result=live.evaluate(c,q,e,f,NOW)
        with TemporaryDirectory() as d:
            Path(d,'status.json').write_text(json.dumps(result))
            r=live.read_status(d,NOW.replace(hour=15))
            self.assertEqual(r['status'],'expired');self.assertTrue(r['current_day'])
            r=live.read_status(d,NOW+__import__('datetime').timedelta(days=1))
            self.assertFalse(r['current_day']);self.assertEqual(r['status'],'expired')

    def test_missing_price_limits_is_data_gap_not_zero_candidates(self):
        c,q,e,f=fixture();q[CODE]['upper_limit']=None;q[CODE]['lower_limit']=None
        r=live.evaluate(c,q,e,f,NOW)
        self.assertEqual(r['status'],'data_unavailable')
        self.assertEqual(r['filter_reasons']['limit_state_unavailable'],1)

    def test_outbox_recovers_ack_after_status_json_write_was_lost(self):
        c,q,e,f=fixture();result=live.evaluate(c,q,e,f,NOW)
        with TemporaryDirectory() as d:
            with patch('modules.overnight.live_tail_notice.render',return_value='signal'):
                accepted=lambda text:{'errcode':0,'accepted_channels':['feishu']}
                saved=live.publish(result,d,accepted,lambda:NOW)
            # Model a crash after the durable receipt commit but before the JSON update.
            saved['delivery']['status']='pending'
            Path(d,'status.json').write_text(json.dumps(saved))
            self.assertEqual(live.read_status(d,NOW)['delivery']['status'],'sent')
            with live._db(Path(d)) as conn:
                conn.execute("update deliveries set status='sending'")
            self.assertEqual(live.read_status(d,NOW+__import__('datetime').timedelta(seconds=30))['delivery']['status'],'unknown')

    def test_capture_window_and_clock_are_enforced(self):
        c,q,e,f=fixture()
        with TemporaryDirectory() as d:
            Path(d,'prepared.json').write_text(json.dumps(c))
            early=NOW.replace(hour=14,minute=30,second=30)
            def fetch(codes,now):return e
            result=live.capture(runtime=d,now=early,fetcher=fetch,clock=lambda:early)
            self.assertEqual(result['quote_stocks'],200)
            self.assertTrue(Path(d,'market-1430.json').exists())
            self.assertEqual(live.capture(runtime=d,now=NOW,fetcher=fetch)['status'],'expired')

    def test_leave_delivery_budget_before_absolute_expiry(self):
        c,q,e,f=fixture();result=live.evaluate(c,q,e,f,NOW)
        late=NOW.replace(hour=14,minute=54,second=21)
        with TemporaryDirectory() as d:
            r=live.publish(result,d,clock=lambda:late)
            self.assertEqual(r['status'],'expired');self.assertFalse(r['candidates'])


class LiveTailRecoveryReviewTests(unittest.TestCase):
    def test_incomplete_snapshot_can_recover_before_capture_deadline(self):
        cache, quotes, earlier, feeds = fixture()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'prepared.json').write_text(json.dumps(cache))
            (root / 'market-1430.json').write_text(json.dumps({'day': DAY, 'quotes': earlier}))
            # First source attempt was incomplete; a still-in-window retry must
            # not pin this invalid coverage forever after the source recovers.
            (root / 'market-1450.json').write_text(json.dumps({
                'day': DAY, 'quotes': {k: quotes[k] for k in list(quotes)[:100]}}))
            calls = []

            def recovered_quote_fetcher(codes, now):
                calls.append(list(codes))
                return {code: quotes[code] for code in codes}

            result = live.tick(runtime=root, now=NOW,
                               quote_fetcher=recovered_quote_fetcher,
                               bar_fetcher=lambda code, now: feeds[code],
                               clock=lambda: NOW)
            self.assertEqual(result['status'], 'signals')
            self.assertEqual([len(codes) for codes in calls], [200, 1])

    def test_changed_selection_does_not_redeliver_an_already_accepted_symbol(self):
        cache, quotes, earlier, feeds = fixture()
        result = live.evaluate(cache, quotes, earlier, feeds, NOW)
        second = deepcopy(result)
        other = deepcopy(second['candidates'][0])
        other.update(code='600001', symbol='sh.600001', name='另一标的')
        second['candidates'].append(other)
        accepted = []

        def notify(message):
            accepted.append(message.split(','))
            return {'errcode': 0, 'accepted_channels': ['feishu']}

        def rendered(payload):
            return ','.join(row['code'] for row in payload['candidates'])

        with TemporaryDirectory() as tmp, patch('modules.overnight.live_tail_notice.render', side_effect=rendered):
            live.publish(result, tmp, notify=notify, clock=lambda: NOW)
            live.publish(second, tmp, notify=notify, clock=lambda: NOW)
        self.assertEqual(sum(CODE[3:] in codes for codes in accepted), 1)


    def test_industry_refresh_failure_allows_only_bounded_cache(self):
        for age in (0, 7, 8):
            snapshot = SimpleNamespace(metadata={
                'downloaded_at': (NOW - timedelta(days=age)).isoformat()})
            with self.subTest(age=age), TemporaryDirectory() as tmp:
                with patch('modules.overnight.live_tail.industry_history.load', return_value=snapshot), \
                     patch('modules.overnight.live_tail.industry_history.download', side_effect=OSError('offline')) as download:
                    if age > 7:
                        with self.assertRaisesRegex(ValueError, '无7日内'):
                            live._load_industry(Path(tmp), Path(tmp), NOW)
                    else:
                        value, status = live._load_industry(Path(tmp), Path(tmp), NOW)
                        self.assertIs(value, snapshot)
                        self.assertEqual(status['status'], 'available' if age == 0 else 'cached')
                        self.assertEqual(status['age_days'], age)
                    if age == 0:
                        download.assert_not_called()

    def test_at_deadline_notification_is_diagnostic_without_buy_symbols(self):
        cache, quotes, earlier, feeds = fixture()
        result = live.evaluate(cache, quotes, earlier, feeds, NOW)
        deadline = NOW.replace(hour=14, minute=55, second=0)
        messages = []

        def notify(message):
            messages.append(message)
            return {'errcode': 0, 'accepted_channels': ['feishu']}

        with TemporaryDirectory() as tmp:
            published = live.publish(result, tmp, notify=notify, clock=lambda: deadline)
            self.assertEqual(published['status'], 'expired')
            self.assertEqual(published['candidates'], [])
            self.assertEqual(len(messages), 1)
            self.assertIn('已过期', messages[0])
            self.assertNotIn(CODE[3:], messages[0])
            with live._db(Path(tmp)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM signals').fetchone()[0], 0)
