import unittest
from datetime import datetime
from unittest.mock import patch

from modules.etf_workspace import trading_account as account


class SellableQuantityTests(unittest.TestCase):
    def now(self):
        return datetime.fromisoformat('2026-11-16T10:00:00+08:00')

    def holding(self, **extra):
        return {'symbol': 'sh512880', 'name': '证券ETF', 'quantity': 500,
                'cost': '4', 'last_price': '4', **extra}

    def data(self, holding, confirmed, holdings=None):
        return {'plans': [], 'account': {'cash': '0', 'other_assets': '0',
                                         'initial_capital': '10000', 'max_loss_fraction': '.1',
                                         'holdings': [holding] if holdings is None else holdings,
                                         'confirmed_at': confirmed,
                                         'ledger_baseline': []}}

    def test_missing_available_quantity_on_same_day_is_unknown_not_zero(self):
        result = account.sellable_quantities(None, self.data(self.holding(), '2026-11-16T08:00:00+08:00'), self.now())
        self.assertIsNone(result['sh512880'])

    def test_explicit_none_available_quantity_on_same_day_is_unknown_not_a_crash(self):
        result = account.sellable_quantities(
            None, self.data(self.holding(available_quantity=None), '2026-11-16T08:00:00+08:00'), self.now())
        self.assertIsNone(result['sh512880'])

    def test_explicit_zero_available_quantity_stays_zero(self):
        result = account.sellable_quantities(
            None, self.data(self.holding(available_quantity=0), '2026-11-16T08:00:00+08:00'), self.now())
        self.assertEqual(result['sh512880'], 0)

    def test_prior_day_confirmation_derives_quantity(self):
        result = account.sellable_quantities(
            None, self.data(self.holding(), '2026-11-13T08:00:00+08:00'), self.now())
        self.assertEqual(result['sh512880'], 500)

    def test_prior_day_confirmation_ignores_null_available_quantity(self):
        result = account.sellable_quantities(
            None, self.data(self.holding(available_quantity=None), '2026-11-13T08:00:00+08:00'), self.now())
        self.assertEqual(result['sh512880'], 500)

    def test_no_holding_returns_no_sellable_entry(self):
        result = account.sellable_quantities(
            None, self.data(None, '2026-11-16T08:00:00+08:00', holdings=[]), self.now())
        self.assertEqual(result, {})

    def test_same_day_position_opened_after_confirmation_is_known_zero(self):
        # The snapshot had no holding; the projected account acquired it today.
        with patch.object(account, 'account_view', return_value={'holdings': [self.holding()]}):
            result = account.sellable_quantities(
                None, self.data(None, '2026-11-16T08:00:00+08:00', holdings=[]), self.now())
        self.assertEqual(result['sh512880'], 0)


if __name__ == '__main__':
    unittest.main()
