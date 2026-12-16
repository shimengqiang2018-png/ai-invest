import unittest
from datetime import date
from tools.trading_calendar import previous_session, trading_day


class CalendarTests(unittest.TestCase):
    def test_2027_holidays_and_sessions(self):
        self.assertFalse(trading_day(date(2027, 1, 1)))
        self.assertTrue(trading_day(date(2027, 1, 4)))
        self.assertFalse(trading_day(date(2027, 2, 5)))
        self.assertTrue(trading_day(date(2027, 2, 15)))
        self.assertFalse(trading_day(date(2027, 6, 9)))
        self.assertFalse(trading_day(date(2027, 9, 15)))
        self.assertFalse(trading_day(date(2027, 10, 1)))
        self.assertTrue(trading_day(date(2027, 10, 8)))
        self.assertEqual(previous_session(date(2027, 1, 4)), date(2026, 12, 31))

    def test_unknown_year_fails_closed(self):
        with self.assertRaises(ValueError):
            trading_day(date(2028, 1, 3))


if __name__ == "__main__":
    unittest.main()
