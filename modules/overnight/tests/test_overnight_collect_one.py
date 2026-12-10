import copy
from datetime import datetime,timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from modules.overnight import collect_one as c


class CollectOneTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,11,20,9,35,25,tzinfo=c.CN)
        q=['']*60;q[1]='浦发银行';q[2]='600000';q[30]='20261120093524'
        rows=[[f'2026112009{m:02d}','10','10.1','10.2','9.9','1.5'] for m in range(30,37)]
        self.payload={'data':{'sh600000':{'qt':{'sh600000':q},'m1':rows}}}
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'recent-one'
        self.pool={'stocks':[{'code':'sh.600000','name':'浦发银行'}],'limit':8}

    def feed(self):return c.parse_feed(self.payload,'sh.600000',self.now)

    def test_parser_keeps_auction_separate_and_only_completed_bars(self):
        feed=self.feed()
        self.assertEqual(feed['period'],1)
        self.assertEqual(feed['bars'][0]['kind'],'opening_auction')
        self.assertEqual(feed['bars'][-1]['time'],'09:35')
        self.assertEqual(feed['bars'][0]['volume'],150)
        self.assertTrue(all(b['amount'] is None for b in feed['bars']))

    def test_corrupt_provider_data_is_rejected(self):
        for case in ('wrong_code','duplicate','bad_ohlc','nan','lunch'):
            with self.subTest(case=case):
                p=copy.deepcopy(self.payload);node=p['data']['sh600000']
                if case=='wrong_code':node['qt']['sh600000'][2]='600001'
                if case=='duplicate':node['m1'][1]=node['m1'][0]
                if case=='bad_ohlc':node['m1'][0][3]='9'
                if case=='nan':node['m1'][0][5]='nan'
                if case=='lunch':node['m1']=[['202611201200','10','10','10','10','1']]
                with self.assertRaises(ValueError):c.parse_feed(p,'sh.600000',self.now)

    def test_rolling_window_merge_preserves_older_minutes_and_counts_revisions(self):
        feed=self.feed();c.merge_feed(self.root,feed)
        later=copy.deepcopy(feed);later['bars']=later['bars'][3:]
        later['bars'][0]['volume']=250
        result=c.merge_feed(self.root,later)
        saved=json.loads((self.root/'bars/2026-11-20/sh.600000.json').read_text())
        self.assertEqual(len(saved['bars']),6)
        self.assertEqual(saved['bars'][0]['time'],'09:30')
        self.assertEqual(result['revised_this_feed'],1)
        self.assertEqual(saved['volume_unit'],'share')
        self.assertFalse(saved['complete_for_original_strategy'])
        self.assertFalse(saved['historical_tradability_verified'])
        self.assertEqual(saved['missing_continuous_until_last'],[])

    def test_missing_minutes_are_recorded_without_fabricating_bars(self):
        feed=self.feed();feed['bars']=[b for b in feed['bars'] if b['time']!='09:32']
        c.merge_feed(self.root,feed)
        saved=json.loads((self.root/'bars/2026-11-20/sh.600000.json').read_text())
        self.assertEqual(saved['missing_continuous_until_last'],['09:32'])
        self.assertEqual(len(saved['bars']),5)

    def test_archive_identity_errors_do_not_overwrite_existing_partition(self):
        c.merge_feed(self.root,self.feed())
        path=self.root/'bars/2026-11-20/sh.600000.json'
        old=json.loads(path.read_text());old['code']='sh.600001';path.write_text(json.dumps(old))
        before=path.read_bytes()
        with self.assertRaises(ValueError):c.merge_feed(self.root,self.feed())
        self.assertEqual(path.read_bytes(),before)

    def test_seed_can_archive_recent_history_on_weekend_without_live_claim(self):
        sunday=self.now+timedelta(days=2)
        with patch.object(c.monitor,'prepare',return_value=self.pool):
            state=c.tick(runtime=self.root,now=sunday,seed_recent=True,
                         fetcher=lambda *a:self.feed(),pause=lambda x:None)
        self.assertEqual(state['archive']['rows'],6)
        self.assertEqual(c.read_status(self.root,sunday)['status'],'market_closed')
        self.assertEqual(state['archive']['latest_day'],'2026-11-20')
        self.assertFalse(state['automatic_notifications'])
        self.assertFalse((self.root.parent/'overnight-monitor').exists())

    def test_regular_weekend_tick_never_requests_market_data(self):
        state=c.tick(runtime=self.root,now=self.now+timedelta(days=2),
                     fetcher=lambda *a:self.fail('weekend requests'))
        self.assertEqual(state['status'],'market_closed')

    def test_st_quotes_are_not_collected(self):
        feed=self.feed();feed['risk_excluded']=True
        with patch.object(c.monitor,'prepare',return_value=self.pool):
            state=c.tick(runtime=self.root,now=self.now,fetcher=lambda *a:feed,pause=lambda x:None)
        self.assertEqual(state['rows'][0]['status'],'excluded')
        self.assertFalse((self.root/'bars').exists())

    def test_source_failure_cools_and_future_cache_is_invalid(self):
        def fail(*a):raise OSError('source failed')
        with patch.object(c.monitor,'prepare',return_value=self.pool):
            state=c.tick(runtime=self.root,now=self.now,fetcher=fail,pause=lambda x:None)
        self.assertEqual(state['status'],'source_error')
        state=c.tick(runtime=self.root,now=self.now+timedelta(minutes=5),
                     fetcher=lambda *a:self.fail('cooldown requests'))
        self.assertEqual(state['status'],'cooldown')
        state['at']=(self.now+timedelta(hours=1)).isoformat()
        c.monitor.write_json(self.root/'status.json',state)
        self.assertEqual(c.read_status(self.root,self.now)['status'],'data_unavailable')

    def test_corrupt_index_is_rebuilt_without_losing_archived_rows(self):
        c.merge_feed(self.root,self.feed())
        (self.root/'index.json').write_text('{broken')
        result=c.merge_feed(self.root,self.feed())
        self.assertEqual(result['rows'],6)
        self.assertEqual(len(list(self.root.glob('index.invalid-*.json'))),1)
        (self.root/'index.json').unlink()
        self.assertEqual(c.merge_feed(self.root,self.feed())['rows'],6)

    def test_both_jobs_respect_each_others_provider_cooldown(self):
        five=self.root.parent/'overnight-monitor'
        until=(self.now+timedelta(minutes=30)).isoformat()
        c.monitor.write_json(five/'status.json',{'at':self.now.isoformat(),'retry_after':until})
        feed=self.feed();feed['source']='eastmoney';feed['eligibility_verified']=True
        with patch.object(c.monitor,'prepare',return_value=self.pool), \
                patch.object(c,'fetch_with_fallback',return_value=feed) as fallback:
            result=c.tick(runtime=self.root,now=self.now,pause=lambda x:None)
        self.assertEqual(result['status'],'ok')
        self.assertIn('eastmoney',result['backup_archives'])
        self.assertEqual(result['minute_sources']['tencent']['retry_after'],until)
        fallback.assert_called_once()
        c.monitor.write_json(self.root/'status.json',{'at':self.now.isoformat(),'retry_after':until})
        (five/'status.json').unlink()
        result=c.monitor.tick(runtime=five,now=self.now,
                              fetcher=lambda *a:self.fail('reverse cooldown'))
        self.assertEqual(result['status'],'cooldown')
        self.assertEqual(result['retry_after'],until)

    def test_independent_source_fallback_is_cooled_and_kept_in_separate_archive(self):
        calls=[];health={}
        def source(which,code):
            calls.append(which)
            if which=='tencent':raise TimeoutError('primary down')
            feed=self.feed();feed.update(source=which,eligibility_verified=True)
            for row in feed['bars']:row['amount']=1500
            return feed
        feed=c.fetch_with_fallback(self.root,'sh.600000',
                                  self.now,health,source)
        self.assertEqual(feed['source'],'eastmoney')
        self.assertEqual(calls,['tencent','eastmoney'])
        c.merge_feed(self.root,feed)
        self.assertFalse((self.root/'bars').exists())
        saved=json.loads((self.root/'providers/eastmoney/bars/2026-11-20/sh.600000.json').read_text())
        self.assertTrue(saved['amount_available'])
        self.assertEqual(saved['source'],'eastmoney')
        self.assertEqual(saved['bars'][0]['amount'],1500)
        calls.clear();c.fetch_with_fallback(self.root,'sh.600000',self.now,health,source)
        self.assertEqual(calls,['eastmoney'])

    def test_unverified_source_identity_is_not_assumed_eligible(self):
        def source(which,code):
            if which!='sina':raise TimeoutError('primary unavailable')
            feed=self.feed();feed.update(source='sina',name='',risk_excluded=None,eligibility_verified=False)
            return feed
        feed=c.fetch_with_fallback(self.root,'sh.600000',self.now,{},source)
        self.assertIsNone(feed['risk_excluded'])
        self.assertFalse(feed['eligibility_verified'])

    def test_programming_error_is_not_classified_as_network_failure(self):
        def bug(*a):raise RuntimeError('test internal bug')
        with patch.object(c.monitor,'prepare',return_value=self.pool):
            state=c.tick(runtime=self.root,now=self.now,fetcher=bug,pause=lambda x:None)
        self.assertEqual(state['status'],'internal_error')
        self.assertNotIn('retry_after',state)

    def test_archive_updates_do_not_drop_previous_day(self):
        feed=self.feed();c.merge_feed(self.root,feed)
        later=copy.deepcopy(feed)
        for bar in later['bars']:bar['day']='2026-11-23'
        result=c.merge_feed(self.root,later)
        self.assertEqual(result['rows'],12)
        self.assertEqual(result['stocks'],1)
        self.assertEqual(result['partitions'],2)
        self.assertTrue((self.root/'bars/2026-11-20/sh.600000.json').exists())


if __name__=='__main__':unittest.main()
