from datetime import datetime,timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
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
    def test_operational_fallback_state_atomic_restricted_and_reusable(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';state={};send=Mock(return_value={'errcode':0})
            g.advance(state,[g.issue('a','异常','异常类型')],self.now,send);g.atomic_file(path,state)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            restored=json.loads(path.read_text());g.advance(restored,[g.issue('a','异常','异常类型')],self.now+timedelta(seconds=60),send)
            self.assertEqual(send.call_count,1)
    def test_run_checks_dbp_and_persists_health_without_trading_database(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            args=SimpleNamespace(state=str(Path(d)/'guard.json'),runtime=str(Path(d)/'business'),app_root=str(Path(d)/'app'))
            system={'units':{'ai-invest-web.service':{'NRestarts':'1'},'nginx.service':{'NRestarts':'0'}}}
            with patch.object(g,'collect_system',return_value=([],system)), \
                 patch.object(g,'collect_dbp',return_value=([],{'ok':True})) as dbp, \
                 patch('builtins.print'):
                g.run(args)
            self.assertEqual(dbp.call_count,1)
            health=json.loads((Path(d)/'business'/'health'/'production-monitor.json').read_text())
            self.assertEqual(health['status'],'ok')
            self.assertIn('dbp',health['system'])
            state=json.loads((Path(d)/'guard.json').read_text())
            self.assertIn('restart_counts',state)

    def test_run_surfaces_dbp_issues(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            args=SimpleNamespace(state=str(Path(d)/'guard.json'),runtime=str(Path(d)/'business'),app_root=str(Path(d)/'app'))
            issue=[g.issue('dbp:database','DBP 业务证据读取失败','sqlite3.OperationalError')]
            with patch.object(g,'collect_system',return_value=([],{'units':{}})), \
                 patch.object(g,'collect_dbp',return_value=(issue,{})), \
                 patch('feishu_notify.send_text',return_value={'errcode':0}) as send, patch('builtins.print'):
                g.run(args)
            self.assertEqual(send.call_count,1)
            health=json.loads((Path(d)/'business'/'health'/'production-monitor.json').read_text())
            self.assertEqual(health['status'],'issues')


if __name__=='__main__':unittest.main()
