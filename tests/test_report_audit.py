import unittest

from tools.report_audit import extract_data_points, render_verdict
from contextlib import redirect_stdout
from io import StringIO


class ReportAuditSignTests(unittest.TestCase):
    def test_table_keeps_losses_negative_for_both_minus_characters(self):
        report = """|策略|净收益|\n|---|---:|\n|原始突破|-56.80|\n|趋势过滤|−68.70|\n|回踩确认|+13.40|"""
        points = extract_data_points(report)
        self.assertEqual([point['reported_value'] for point in points], [-56.8, -68.7, 13.4])
        for point in points:
            point.update(fetched_value=point['reported_value'], fetched_source='execution ledger')
        with redirect_stdout(StringIO()):
            verdict = render_verdict(points)
        self.assertEqual(verdict['verdict'], 'PASS')


if __name__ == '__main__':
    unittest.main()
