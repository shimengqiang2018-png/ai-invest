from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import unittest

from tools import portfolio_signal_policy as policy
from tools import intraday_t_monitor as monitor


class PortfolioPolicyTests(unittest.TestCase):
    def setUp(self):
        self.template = monitor.load_config(monitor.DEFAULT_CONFIG)
        self.account = {'cash': '60000', 'other_assets': '16000', 'initial_capital': '76000',
                        'max_loss_fraction': '.2', 'revision': 3,
                        'holdings': [{'symbol': s, 'name': policy.NAMES[s], 'quantity': 0,
                                      'cost': '4', 'last_price': '4'} for s in policy.SYMBOLS]}

    def inputs(self, cutoff):
        bars = [{'date': cutoff, 'open': 4, 'high': 4.1, 'low': 3.9, 'close': 4, 'volume': 1000}]
        return {'daily': {s: {'bars': deepcopy(bars), 'verification_bars': deepcopy(bars)} for s in policy.SYMBOLS},
                'news': {}, 'errors': {}}

    def records(self, target='2026-11-17', account=None, previous=None):
        day = date.fromisoformat(target)
        if previous is None:
            previous = {'status': 'complete', 'strategy_policy': policy.VERSION,
                        'plan_date': policy.data.previous_session(day).isoformat()}
        return policy.build_records(account or self.account, self.inputs(policy.data.previous_session(day).isoformat()),
                                    self.template, day, 'analysis-1', previous)

    def config(self, target='2026-11-17', account=None, previous=None):
        return self.records(target, account, previous)[0]['config']

    def now(self, day='2026-11-17'):
        return datetime.fromisoformat(day+'T10:40:00+08:00')

    def quotes(self, now, price=4):
        return {s: monitor.Feed([], price, now, bid=price, ask=price) for s in policy.SYMBOLS}

    def test_builds_all_four_zero_holdings_and_drops_old_strategy(self):
        original = deepcopy(self.template)
        self.template.update(entry_setup_policy='old', entry_risk_policy={}, wyckoff_policy='old', weekly_direction={})
        records = self.records()
        self.assertEqual({x['config']['symbol'] for x in records}, set(policy.SYMBOLS))
        for record in records:
            cfg = record['config']
            self.assertEqual(cfg['base_quantity'], 0)
            self.assertFalse(cfg['entry_enabled'])
            self.assertEqual(cfg['weights'], {})
            self.assertEqual(cfg['reference_ids'], {})
            for old in ('entry_setup_policy', 'entry_risk_policy', 'wyckoff_policy', 'weekly_direction', 'buy_zone'):
                self.assertNotIn(old, cfg)
        self.assertIn('buy_zone', original)
        self.assertIn('buy_zone', self.template)

    def test_first_week_session_sell_targets_use_prior_nav(self):
        account = deepcopy(self.account)
        account['cash'] = '40000'
        account['other_assets'] = '12000'
        account['holdings'][0]['quantity'] = 6000
        cfg = self.config('2026-11-16', account)
        self.assertEqual(cfg['allocation']['phase'], 'sell')
        self.assertEqual(cfg['allocation']['target_quantity'], 3800)
        self.assertEqual(cfg['allocation']['planned_quantity'], 2200)
        self.assertEqual(cfg['allocation']['cash_budget'], '0')

    def test_missing_previous_report_and_midweek_hold(self):
        for previous in ({}, {'status': 'failed'}, {'status': 'complete', 'strategy_policy': 'wrong', 'plan_date': '2026-11-16'}):
            self.assertEqual(self.config(previous=previous)['allocation']['phase'], 'hold')
        self.assertEqual(self.config('2026-11-18')['allocation']['phase'], 'hold')

    def test_holiday_first_session_sell_preempts_old_buy(self):
        cfg = self.config('2026-10-08', previous={'status': 'complete', 'strategy_policy': policy.VERSION, 'plan_date': '2026-09-30'})
        self.assertEqual(cfg['allocation']['phase'], 'sell')
        self.assertEqual(self.config('2026-10-09')['allocation']['phase'], 'buy')

    def test_rejects_future_stale_missing_and_nonzero_extra_daily(self):
        day = date(2026, 11, 17)
        for mode in ('future', 'stale', 'missing', 'verification'):
            inputs = self.inputs('2026-11-16')
            if mode == 'future':
                inputs['daily']['sh513310']['bars'].append(dict(inputs['daily']['sh513310']['bars'][0], date='2026-11-17'))
            elif mode == 'stale':
                inputs['daily']['sh513310']['bars'][0]['date'] = '2026-11-13'
            elif mode == 'verification':
                inputs['daily']['sh513310']['verification_bars'][0]['date'] = '2026-11-13'
            else:
                inputs['daily'].pop('sh513310')
            with self.assertRaises(ValueError):
                policy.build_records(self.account, inputs, self.template, day, 'id')
        extra = deepcopy(self.account)
        extra['holdings'].append({'symbol': 'sh510300', 'quantity': 100, 'name': '沪深300'})
        with self.assertRaises(ValueError):
            self.records(account=extra)

    def test_buy_budgets_include_other_assets_and_never_exceed_cash(self):
        records = self.records()
        budgets = [Decimal(r['config']['allocation']['cash_budget']) for r in records]
        self.assertEqual(sum(budgets), Decimal('60000'))
        self.assertEqual(budgets, [Decimal('15000')]*4)
        self.assertEqual(records[0]['config']['allocation']['portfolio_risk']['nav'], '76000')

    def test_live_buy_uses_own_budget_and_current_ask_beyond_forecast(self):
        cfg = self.config()
        now = self.now()
        before_cfg, before_account = deepcopy(cfg), deepcopy(self.account)
        report = policy.assess(cfg, {}, self.account, self.quotes(now, 3), now)
        self.assertEqual(report['events'][0]['kind'], 'PORTFOLIO_BUY')
        self.assertEqual(report['events'][0]['quantity'], 4900)
        self.assertGreater(report['allocation']['remaining_quantity'], cfg['planned_quantity'])
        self.assertEqual(cfg, before_cfg)
        self.assertEqual(self.account, before_account)

    def test_partial_fills_consume_budget_without_T_state(self):
        cfg = self.config()
        state = {}
        now = self.now()
        record = policy.record_fill(state, 'buy', 500, '3', cfg, now, self.account)
        self.assertNotIn('position', state)
        self.assertNotIn('round_net', record)
        self.assertEqual(record['purpose'], 'portfolio_rebalance')
        account = deepcopy(self.account)
        account['cash'] = '58499.8'
        account['holdings'][0]['quantity'] = 500
        report = policy.assess(cfg, state, account, self.quotes(now, 3), now)
        self.assertEqual(report['allocation']['completed_quantity'], 500)
        self.assertEqual(Decimal(report['allocation']['spent_cash']), Decimal('1500.2'))
        self.assertEqual(Decimal(report['allocation']['remaining_cash_budget']), Decimal('13499.8'))
        self.assertEqual(report['events'][0]['quantity'], 4400)

    def test_sell_remaining_uses_actual_fills_current_stock_and_sellable(self):
        account = deepcopy(self.account)
        account.update(cash='40000', other_assets='12000')
        account['holdings'][0]['quantity'] = 6000
        cfg = self.config('2026-11-16', account)
        state = {}
        now = self.now('2026-11-16')
        policy.record_fill(state, 'sell', 500, 4, cfg, now, account)
        account['holdings'][0]['quantity'] = 5500
        report = policy.assess(cfg, state, account, self.quotes(now), now, sellable={cfg['symbol']: 900})
        self.assertEqual(report['allocation']['forecast_remaining_quantity'], 1700)
        self.assertEqual(report['events'][0]['quantity'], 900)

    def test_stale_quote_bad_book_revision_and_pending_T_block(self):
        cfg, now = self.config(), self.now()
        cases = []
        stale = self.quotes(now)
        stale[cfg['symbol']].quote_at -= timedelta(minutes=3)
        cases.append(({}, self.account, stale, {}))
        bad = self.quotes(now)
        bad[cfg['symbol']].ask = None
        cases.append(({}, self.account, bad, {}))
        changed = deepcopy(self.account)
        changed['revision'] += 1
        cases.append(({}, changed, self.quotes(now), {}))
        cases.append(({}, self.account, self.quotes(now), {'open_t': True}))
        cases.append(({}, self.account, self.quotes(now), {'analysis_ready': False}))
        for state, account, quotes, flags in cases:
            self.assertFalse(policy.assess(cfg, state, account, quotes, now, **flags)['events'])

    def test_buy_requires_all_nonzero_prices_but_sell_can_reduce_below_floor(self):
        cfg, now = self.config(), self.now()
        account = deepcopy(self.account)
        account['holdings'][1]['quantity'] = 100
        quotes = self.quotes(now)
        quotes.pop('sh513290')
        self.assertFalse(policy.assess(cfg, {}, account, quotes, now)['events'])
        account.update(cash='0', other_assets='0')
        account['holdings'][0]['quantity'] = 6000
        sell_cfg = self.config('2026-11-16', account)
        report = policy.assess(sell_cfg, {}, account, self.quotes(self.now('2026-11-16')), self.now('2026-11-16'))
        self.assertEqual(report['events'][0]['kind'], 'PORTFOLIO_SELL')

    def test_floor_blocks_buy_and_records_real_off_policy_facts(self):
        account = deepcopy(self.account)
        account.update(cash='50000', other_assets='0')
        cfg = self.config(account=account)
        self.assertEqual(cfg['allocation']['action'], 'hold')
        self.assertFalse(policy.assess(cfg, {}, account, self.quotes(self.now()), self.now())['events'])
        state = {}
        record = policy.record_fill(state, 'buy', 1000, 100, cfg, self.now(), account)
        self.assertIn('actual_buy_exceeds_frozen_cash_budget', record['policy_violations'])
        self.assertEqual(len(state['history']), 1)
        later = policy.record_fill(state, 'sell', 100, 4, cfg, self.now('2026-11-18'), account)
        self.assertTrue(later['pending_reconciliation'])
        self.assertNotIn('round_net', later)

    def test_previous_plan_fills_do_not_consume_new_analysis_budget(self):
        cfg = self.config()
        state = {'history': [{'purpose': policy.PURPOSE, 'rule_version': policy.VERSION, 'symbol': cfg['symbol'],
                              'analysis_id': 'old-analysis', 'at': self.now().isoformat(),
                              'action': 'buy', 'quantity': 500, 'price': '4', 'fee': '.2'}]}
        self.assertEqual(policy.remaining_allocation(cfg, state)['completed_quantity'], 0)

    def test_off_policy_fact_requires_reconciliation_and_blocks_new_buy(self):
        cfg = self.config()
        state = {}
        record = policy.record_fill(state, 'sell', 100, 4, cfg, self.now(), self.account)
        self.assertTrue(record['pending_reconciliation'])
        account = deepcopy(self.account)
        account['pending_reconciliation_count'] = 1
        report = policy.assess(cfg, {}, account, self.quotes(self.now()), self.now())
        self.assertFalse(report['events'])
        self.assertEqual(report['allocation']['remaining_quantity'], 0)

    def test_validator_rejects_corrupted_versions_allocations_and_runtime(self):
        cfg = self.config()
        for field, value in [('portfolio_policy', 'wrong'), ('weights', {'x': 1}), ('entry_enabled', True),
                             ('poll_seconds', 0), ('quote_max_age_seconds', 'NaN'), ('trade_quantity', 1)]:
            bad = deepcopy(cfg)
            bad[field] = value
            with self.assertRaises(ValueError):
                policy.validate_config(bad)
        for field, value in [('cash_budget', '-1'), ('target_quantity', 10), ('reference_close', 0),
                             ('target_weight', '.3'), ('price_cutoff', '2026-11-17'), ('account_revision', None)]:
            bad = deepcopy(cfg)
            bad['allocation'][field] = value
            with self.assertRaises(ValueError):
                policy.validate_config(bad)


if __name__ == '__main__':
    unittest.main()
