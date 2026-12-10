import unittest
from modules.etf_workspace.research import etf_minute_bar_audit as audit


class MinuteBarAuditTests(unittest.TestCase):
    def observations(self):
        return [{'at': f'2026-11-13T09:{minute:02d}:00+08:00', 'open': 3.0,
                 'high': 3.01+minute*.001, 'low': 2.99, 'close': 3.01, 'volume': 100}
                for minute in range(31, 36)]

    def test_five_completed_minutes_preserve_extrema_and_volume(self):
        bars, rejected = audit.aggregate(self.observations())
        self.assertFalse(rejected)
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]['at'], '2026-11-13T09:35:00+08:00')
        self.assertEqual(bars[0]['high'], max(row['high'] for row in self.observations()))
        self.assertEqual(bars[0]['volume'], 500)

    def test_missing_minute_and_duplicate_are_unavailable(self):
        for bars in (self.observations()[:-1], self.observations()+self.observations()[:1]):
            values, rejected = audit.aggregate(bars)
            self.assertFalse(values)
            self.assertTrue(rejected)

    def test_zero_volume_valid_minute_keeps_price_observation(self):
        rows = self.observations()
        rows[1]['volume'] = 0
        values, rejected = audit.aggregate(rows)
        self.assertFalse(rejected)
        self.assertEqual(values[0]['volume'], 400)


if __name__ == '__main__':
    unittest.main()
