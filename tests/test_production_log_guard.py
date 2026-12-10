import copy
from datetime import datetime,timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
import production_log_guard as g

class GuardTests(unittest.TestCase):
    def setUp(self):self.now=datetime(2026,11,13,10,tzinfo=g.CN)
    def test_log_parser_ignores_normal_401_and_json_error_fields_and_never_copies_secret_text(self):
        rows=[{'_SYSTEMD_UNIT':'web','MESSAGE':'web GET /.env 401'}, {'_SYSTEMD_UNIT':'monitor','MESSAGE':'{"fetch_errors":{},"status":"watching"}'},
              {'_SYSTEMD_UNIT':'monitor','MESSAGE':'Traceback (most recent call last):'}, {'_SYSTEMD_UNIT':'monitor','MESSAGE':'PermissionError: sk-sensitive-test-value'},
              {'_SYSTEMD_UNIT':'web','MESSAGE':'web GET /api/state 500'}]
        errors,http=g.parse_journal('\n'.join(json.dumps(x) for x in rows))
        self.assertEqual(errors['monitor'],{'Traceback':1,'PermissionError':1});self.assertEqual(http,{'web':1})
        self.assertNotIn('sk-sensitive',json.dumps(errors))
    def test_data_outage_waits_five_minutes_and_deduplicates(self):
        send=Mock(return_value={'errcode':0});state={};items=[g.issue('feed:x','行情延迟','年龄过期',300)]
        for seconds in (0,60,120,180,240):g.advance(state,items,self.now+timedelta(seconds=seconds),send)
        send.assert_not_called();g.advance(state,items,self.now+timedelta(seconds=300),send);self.assertEqual(send.call_count,1)
        g.advance(state,items,self.now+timedelta(seconds=600),send);self.assertEqual(send.call_count,1)
        g.advance(state,items,self.now+timedelta(seconds=2100),send);self.assertEqual(send.call_count,2)
    def test_short_recovery_resets_unsent_outage_duration(self):
        send=Mock(return_value={'errcode':0});state={};items=[g.issue('feed:x','行情延迟','未更新',300)]
        g.advance(state,items,self.now,send);g.advance(state,[],self.now+timedelta(seconds=240),send)
        g.advance(state,items,self.now+timedelta(seconds=300),send);send.assert_not_called()
        g.advance(state,items,self.now+timedelta(seconds=600),send);send.assert_called_once()
    def test_recovery_requires_two_minutes_and_sends_once(self):
        send=Mock(return_value={'errcode':0});state={};items=[g.issue('fatal','程序异常','PermissionError')]
        g.advance(state,items,self.now,send);g.advance(state,[],self.now+timedelta(seconds=60),send)
        g.advance(state,[],self.now+timedelta(seconds=120),send);self.assertEqual(send.call_count,1)
        g.advance(state,[],self.now+timedelta(seconds=180),send);self.assertEqual(send.call_count,2)
        g.advance(state,[],self.now+timedelta(seconds=240),send);self.assertEqual(send.call_count,2);self.assertEqual(state['incidents'],{})
    def test_failed_notification_does_not_acknowledge_and_retries(self):
        send=Mock(side_effect=[{'errcode':45009},{'errcode':0}]);state={};items=[g.issue('fatal','异常','错误类型')]
        g.advance(state,items,self.now,send);self.assertIsNone(state['incidents']['fatal']['last_sent'])
        g.advance(state,items,self.now+timedelta(seconds=60),send);self.assertIsNotNone(state['incidents']['fatal']['last_sent'])
    def test_many_faults_are_batched_under_webhook_limit(self):
        send=Mock(return_value={'errcode':0});state={};items=[g.issue(str(i),'异常服务名称'*5,'错误详情'*25) for i in range(30)]
        g.advance(state,items,self.now,send);send.assert_called_once();self.assertLess(len(send.call_args.args[0].encode()),2048)
        self.assertTrue(any(x['last_sent'] is None for x in state['incidents'].values()))
    def context(self):
        cfg={'symbol':'sh513310','name':'中韩半导体','plan_date':'2026-11-13','reference_ids':{'samsung':'samsung'}}
        p={'id':'plan','config':cfg,'status':'published'}
        snap={'at':self.now.isoformat(),'status':'watching','reference_health':{'samsung':{'code':'quote_stale','name':'三星','reason':'过期'}}}
        return {'plans':[p]},{'status':'complete','plan_date':'2026-11-13'},{'status':'complete'},{'plan':snap}
    def test_opening_warmup_is_not_fault_and_strategy_observe_never_fault(self):
        ws,report,review,snaps=self.context();now=self.now.replace(hour=9,minute=48);snaps['plan']['at']=now.isoformat()
        issues=g.app_checks(now,ws,report,review,snaps,True,True);self.assertEqual(issues,[])
        snaps['plan'].update(at=self.now.isoformat(),status='gap_invalidated',reference_health={})
        self.assertEqual(g.app_checks(self.now,ws,report,review,snaps,True,True),[])
    def test_data_fault_is_deferred_and_heartbeat_detected(self):
        ws,report,review,snaps=self.context();issues=g.app_checks(self.now,ws,report,review,snaps,True,True)
        self.assertEqual(issues[0]['delay_seconds'],300)
        snaps['plan']['at']=(self.now-timedelta(minutes=4)).isoformat()
        issues=g.app_checks(self.now,ws,report,review,snaps,True,True);self.assertEqual(issues[0]['key'],'heartbeat:sh513310')
    def test_missing_etf_report_without_reference_health_is_detected(self):
        ws,report,review,snaps=self.context();snaps['plan'].update(status='portfolio_blocked',underlying_status='unavailable',reference_health={})
        issues=g.app_checks(self.now,ws,report,review,snaps,True,True)
        self.assertEqual(issues[0]['key'],'feed:sh513310');self.assertEqual(issues[0]['delay_seconds'],300)
    def test_task_deadlines_and_holidays(self):
        ws,_,_,snaps=self.context();before=self.now.replace(hour=9,minute=5)
        self.assertEqual(g.app_checks(before,ws,{}, {},snaps,True,False),[])
        issues=g.app_checks(self.now,ws,{}, {},snaps,True,False);self.assertEqual(issues[0]['key'],'preopen:2026-11-13')
        late=self.now.replace(hour=15,minute=25);issues=g.app_checks(late,ws,{'status':'complete','plan_date':'2026-11-13'}, {},snaps,True,False)
        self.assertEqual(issues[0]['key'],'review:2026-11-13')
        self.assertEqual(g.app_checks(late,ws,{}, {},snaps,False,False),[])
    def test_operational_fallback_state_atomic_restricted_and_reusable(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';state={};send=Mock(return_value={'errcode':0})
            g.advance(state,[g.issue('a','异常','异常类型')],self.now,send);g.atomic_file(path,state)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            restored=json.loads(path.read_text());g.advance(restored,[g.issue('a','异常','异常类型')],self.now+timedelta(seconds=60),send)
            self.assertEqual(send.call_count,1)

    def test_main_reports_database_failure_using_only_ops_fallback(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            args=SimpleNamespace(state=str(Path(d)/'guard.json'),runtime=str(Path(d)/'business'),app_root=str(Path(d)/'app'))
            with patch.object(g,'collect_system',return_value=([],{})),patch.object(g,'collect_app',side_effect=OSError('private credential value')),patch('feishu_notify.send_text',return_value={'errcode':0}) as send,patch('builtins.print'):
                g.run(args)
            send.assert_called_once();self.assertNotIn('private credential',send.call_args.args[0])
            state=json.loads(Path(args.state).read_text());self.assertIn('database',state['incidents']);self.assertTrue(state['pending_events'])
    def test_main_writes_only_health_documents_and_detects_restart_increment(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            args=SimpleNamespace(state=str(Path(d)/'guard.json'),runtime=str(Path(d)/'business'),app_root=str(Path(d)/'app'))
            g.atomic_file(Path(args.state),{'restart_counts':{'ai-invest-web.service':0}})
            repo=Mock();system={'units':{'ai-invest-web.service':{'NRestarts':'1'}}}
            with patch.object(g,'collect_system',return_value=([],system)),patch.object(g,'collect_app',return_value=(repo,[],{})),patch('feishu_notify.send_text',return_value={'errcode':0}) as send,patch('builtins.print'):
                g.run(args)
            send.assert_called_once();self.assertIn('自动重启',send.call_args.args[0])
            self.assertTrue(all('/health/' in str(call.args[0]) for call in repo.write_document.call_args_list))

if __name__=='__main__':unittest.main()
