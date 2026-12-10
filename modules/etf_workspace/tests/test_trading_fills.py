import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from modules.etf_workspace import daily_plan_generator as g
from modules.etf_workspace import portfolio_signal_policy as p
from modules.etf_workspace import trading_account as account
from modules.etf_workspace import trading_fills
from modules.etf_workspace import intraday_plan_runner as runner

REQ1 = 'cli-request-00000001'
REQ2 = 'cli-request-00000002'


class CoreFillIdempotencyTests(unittest.TestCase):
    """CLI/shared registration: repeat, conflict, distinct facts, audit failure."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = g.PlanStore(self.root, g.monitor.DEFAULT_CONFIG)
        snapshot = {'cash': '13600', 'other_assets': '0', 'initial_capital': '76000', 'max_loss_fraction': .2,
                    'holdings': [{'symbol': s, 'name': s, 'quantity': 3900, 'cost': '4', 'last_price': '4'}
                                 for s in p.SYMBOLS]}
        self.account = account.save_account(self.store, {'account': snapshot})
        day = '2026-11-13'
        bar = {'date': day, 'open': 4, 'high': 4, 'low': 4, 'close': 4, 'volume': 1000}
        inputs = {'cutoff': day, 'daily': {s: {'bars': [bar], 'verification_bars': [bar]} for s in p.SYMBOLS},
                  'news': {}, 'overnight': {}, 'errors': {}}
        records = p.build_records(self.account, inputs, g.monitor.load_config(g.monitor.DEFAULT_CONFIG),
                                  date(2026, 11, 16), 'core-test')
        self.plans = g.publish_batch(self.store, records, g.fingerprint(self.account), 'core-test',
                                     datetime.fromisoformat('2026-11-16T09:00:00+08:00'))
        g.atomic_json(self.store.runtime / 'analysis/2026-11-16/report.json',
                      {'status': 'complete', 'analysis_id': 'core-test',
                       'strategy_policy': p.VERSION, 'plan_date': '2026-11-16'})
        self.plan_id = self.plans[0]['id']

    def payload(self, price=4, request_id=REQ1):
        return {'plan_id': self.plan_id, 'action': 'sell', 'quantity': 100, 'price': price,
                'request_id': request_id, '_source': 'cli'}

    def history(self):
        return g.monitor.load_state(self.store.context(self.store.get(self.plan_id))).get('history', [])

    def test_same_request_id_same_facts_returns_saved_record_once(self):
        first = trading_fills.apply_fill(self.store, self.payload())
        second = trading_fills.apply_fill(self.store, self.payload())
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(account.account_view(self.store)['cash'], '13999.8')

    def test_same_request_id_different_facts_is_rejected(self):
        trading_fills.apply_fill(self.store, self.payload())
        with self.assertRaises(ValueError):
            trading_fills.apply_fill(self.store, self.payload(price=4.1))
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(account.account_view(self.store)['cash'], '13999.8')

    def test_different_request_ids_register_legitimate_identical_facts(self):
        first = trading_fills.apply_fill(self.store, self.payload(request_id=REQ1))
        second = trading_fills.apply_fill(self.store, self.payload(request_id=REQ2))
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(len(self.history()), 2)
        self.assertEqual(account.account_view(self.store)['cash'], '14399.6')

    def test_missing_request_id_keeps_legacy_non_deduplicated_semantics(self):
        first = trading_fills.apply_fill(self.store, {'plan_id': self.plan_id, 'action': 'sell',
                                                      'quantity': 100, 'price': 4})
        second = trading_fills.apply_fill(self.store, {'plan_id': self.plan_id, 'action': 'sell',
                                                       'quantity': 100, 'price': 4})
        self.assertNotEqual(first['id'], second['id'])
        self.assertNotIn('request_id', first)
        self.assertEqual(len(self.history()), 2)

    def test_audit_log_failure_after_commit_is_not_a_false_failure(self):
        stderr = io.StringIO()
        with patch.object(g.monitor, 'log_record', side_effect=OSError('audit disk full')), \
             contextlib.redirect_stderr(stderr):
            first = trading_fills.apply_fill(self.store, self.payload())
        self.assertIn('审计副本写入失败', stderr.getvalue())
        second = trading_fills.apply_fill(self.store, self.payload())
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(account.account_view(self.store)['cash'], '13999.8')

    def test_invalid_request_id_is_rejected(self):
        for value in ('short', 123, 'x' * 81):
            with self.subTest(value=value), self.assertRaises(ValueError):
                trading_fills.apply_fill(self.store, {**self.payload(), 'request_id': value})
        self.assertEqual(self.history(), [])


class KeepReductionIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = g.monitor.load_config(g.monitor.DEFAULT_CONFIG)
        self.cfg['plan_date'] = datetime.now(g.monitor.CN).date().isoformat()
        config = self.root / 'plan.json'
        config.write_text(json.dumps(self.cfg))
        self.store = g.PlanStore(self.root / 'state', config)
        self.plan = self.store.get()
        self.now = datetime.now(g.monitor.CN)
        context = self.store.context(self.plan)
        with g.monitor.locked(context):
            state = g.monitor.load_state(context)
            state['position'] = {'side': 'short', 'quantity': 100, 'entry': '4', 'entry_fee': '.2',
                                 'day': self.cfg['plan_date'], 'entry_at': self.now.isoformat(),
                                 'anchor_low': self.cfg['stop_loss'], 'anchor_high': self.cfg['reverse_stop'],
                                 'rule_version': self.cfg.get('rule_version', 'legacy-v1')}
            g.monitor.save_state(context, state)

    def payload(self, request_id='cli-keep-0000000001'):
        return {'plan_id': self.plan['id'], 'action': 'keep_reduction',
                'request_id': request_id, '_source': 'cli'}

    def test_keep_reduction_retry_does_not_increment_base_twice(self):
        first = trading_fills.apply_fill(self.store, self.payload())
        second = trading_fills.apply_fill(self.store, self.payload())
        self.assertEqual(first['id'], second['id'])
        state = g.monitor.load_state(self.store.context(self.plan))
        self.assertEqual(state['base_reduction'], 100)
        self.assertEqual(len(state['history']), 1)

    def test_keep_reduction_request_id_conflict_is_rejected(self):
        trading_fills.apply_fill(self.store, self.payload())
        with self.assertRaises(ValueError):
            trading_fills.apply_fill(self.store, {**self.payload(), 'action': 'buy', 'quantity': 100, 'price': 4})
        state = g.monitor.load_state(self.store.context(self.plan))
        self.assertEqual(len(state['history']), 1)


class CliPathTests(unittest.TestCase):
    """The CLI entry point must use the shared idempotent registration."""

    def setUp(self):
        CoreFillIdempotencyTests.setUp(self)

    def history(self):
        return g.monitor.load_state(self.store.context(self.store.get(self.plan_id))).get('history', [])

    def run_cli(self, *extra):
        argv = ['intraday_plan_runner', '--config', str(g.monitor.DEFAULT_CONFIG),
                '--runtime', str(self.root), '--plan', self.plan_id, *extra]
        output = io.StringIO()
        with patch.object(sys, 'argv', argv), contextlib.redirect_stdout(output):
            runner.main()
        return json.loads(output.getvalue().strip().splitlines()[-1])

    def test_cli_retry_same_id_is_idempotent_and_conflict_rejected(self):
        base = ['--fill', 'sell', '--quantity', '100', '--price', '4', '--request-id', REQ1]
        first = self.run_cli(*base)
        second = self.run_cli(*base)
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(len(self.history()), 1)
        with self.assertRaises(ValueError):
            self.run_cli('--fill', 'sell', '--quantity', '100', '--price', '4.1', '--request-id', REQ1)
        self.assertEqual(len(self.history()), 1)

    def test_cli_different_ids_record_distinct_identical_facts(self):
        self.run_cli('--fill', 'sell', '--quantity', '100', '--price', '4', '--request-id', REQ1)
        self.run_cli('--fill', 'sell', '--quantity', '100', '--price', '4', '--request-id', REQ2)
        self.assertEqual(len(self.history()), 2)


if __name__ == '__main__':
    unittest.main()
