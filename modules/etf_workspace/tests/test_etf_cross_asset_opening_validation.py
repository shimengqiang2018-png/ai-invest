from decimal import Decimal
import unittest
from modules.etf_workspace.research import etf_cross_asset_opening_validation as validation


class CrossAssetValidationTests(unittest.TestCase):
    def test_unknown_day_is_excluded_from_performance_slices(self):
        cell = {'daily': [
            {'day': '2026-10-14', 'source_status': 'verified_session', 'net': '0', 'trade': None},
            {'day': '2026-10-15', 'source_status': 'excluded_unknown_session', 'net': '-10', 'trade': None}]}
        result = validation.summarize(cell)
        self.assertEqual(result['periods']['full']['sessions'], 1)
        self.assertEqual(result['periods']['full']['net'], '0')
        self.assertEqual(result['periods']['known_recent_development']['sessions'], 0)
        self.assertEqual(result['measured_session_dates'], ['2026-10-14'])

    def test_capital_diagnostic_preserves_per_symbol_quantity(self):
        trade = {'net': '5', 'entry_notional': '1500', 'quantity': 300,
                 'risk': '50', 'side': 'long'}
        cell = {'daily': [{'day': '2026-10-15', 'source_status': 'verified_session',
                           'net': '5', 'trade': trade}]}
        result = validation.summarize(cell)
        self.assertEqual(Decimal(result['mean_quantity']), Decimal(300))
        self.assertEqual(Decimal(result['cash_budget_utilization_mean']), Decimal('.4'))
        self.assertEqual(result['side_counts'], {'long': 1})

    def test_completed_trade_survives_later_unknown_coverage(self):
        trade = {'net': '5', 'entry_notional': '1500', 'quantity': 300,
                 'risk': '50', 'side': 'long'}
        cell = {'daily': [{'day': '2026-10-15', 'source_status': 'partial_or_unknown_session',
                           'net': '5', 'trade': trade}]}
        result = validation.summarize(cell)
        self.assertEqual(result['periods']['full']['sessions'], 1)
        self.assertEqual(result['periods']['full']['net'], '5')

    def test_unresolved_position_can_outlast_original_source_gap(self):
        cell = {'daily': [{'day': '2026-10-15', 'source_status': 'partial_or_unknown_session',
                           'execution_status': 'unresolved', 'net': '0', 'trade': None}],
                'source_exclusions': {}, 'metrics': validation.engine.metrics([]),
                'periods': validation.research.slices([])}
        audit = validation.audit_result([cell])
        self.assertEqual(audit['trade_instances'], 0)


if __name__ == '__main__':
    unittest.main()
