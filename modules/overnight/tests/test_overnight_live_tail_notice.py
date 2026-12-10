from copy import deepcopy
import unittest

from modules.overnight import live_tail_notice as notice


class LiveTailNoticeTests(unittest.TestCase):
    def payload(self, **overrides):
        result = {
            'day': '2026-12-10', 'at': '2026-12-10T14:50:03+08:00', 'status': 'signals',
            'candidates': [{
                'code': '600000', 'symbol': 'sh600000', 'name': '浦发银行', 'price': 12.345,
                'limit_price': 12.4, 'change_pct': 2.156, 'volume_ratio': 1.35, 'vwap': 12.2,
                'industry': '银行',
                'structure': {'breakout_time': '10:30', 'retest_time': '13:45', 'support': 12.1},
                'trade_plan': {'status': 'pending', 'shares': 500},
            }],
            'reason': '', 'coverage': {'target_stocks': 30, 'quote_stocks': 28,
                                       'minute_required': 28, 'minute_complete': 26},
            'delivery': {'status': 'sent', 'at': '2026-12-10T14:50:10+08:00'},
            'cutoff': '14:50', 'deadline': '14:55', 'profile': 'enhanced', 'research_only': False,
        }
        result.update(overrides)
        return result

    def test_signals_shows_reference_prices_structure_and_disclaimers(self):
        md = notice.render(self.payload(), today='2026-12-10')
        for needle in ('600000 浦发银行', '银行', '12.35', '12.40', '12.10',
                       '10:30', '13:45', '14:50', '14:55', '1.35', '12.20',
                       '2026-12-10 14:50:03', '500 股', '未成交，需人工决策',
                       '非实际成交', '未自动下单', '不承诺收益'):
            with self.subTest(needle=needle):
                self.assertIn(needle, md)
        self.assertNotIn('100 股', md)

    def test_no_signal_is_distinct_from_missing_data(self):
        md = notice.render(self.payload(status='no_signal', candidates=[], reason='无标的满足规则'),
                           today='2026-12-10')
        self.assertIn('按规则无通过候选', md)
        self.assertIn('无标的满足规则', md)
        self.assertNotIn('行情数据不可用', md)
        self.assertNotIn('入选', md)

    def test_data_unavailable_shows_reason(self):
        md = notice.render(self.payload(status='data_unavailable', candidates=[],
                                        reason='分钟线覆盖不足'), today='2026-12-10')
        self.assertIn('行情数据不可用', md)
        self.assertIn('分钟线覆盖不足', md)
        self.assertIn('停止判断', md)

    def test_expired_result_is_flagged_as_not_current(self):
        md = notice.render(self.payload(status='expired'), today='2026-12-10')
        self.assertIn('已过期', md)
        self.assertIn('过期或非当天历史结果', md)
        self.assertIn('不可作为当前交易信号', md)
        self.assertIn('仅供复盘参考', md)

    def test_non_current_day_flagged_when_today_supplied(self):
        md = notice.render(self.payload(day='2026-12-09'), today='2026-12-10')
        self.assertIn('非当天历史结果', md)
        self.assertIn('不可作为当前交易信号', md)

    def test_percentages_have_two_decimals(self):
        rows = []
        for code, pct in (('600001', 2.156), ('600002', 0.5), ('600003', -1.2)):
            row = deepcopy(self.payload()['candidates'][0])
            row['code'] = code
            row['change_pct'] = pct
            rows.append(row)
        md = notice.render(self.payload(candidates=rows), today='2026-12-10')
        for needle in ('2.16%', '0.50%', '-1.20%'):
            with self.subTest(needle=needle):
                self.assertIn(needle, md)
        self.assertNotIn('2.156%', md)

    def test_missing_fields_render_without_error(self):
        for result in ({}, None, {'status': 'signals'},
                       {'status': 'signals', 'candidates': [{'code': 123}]},
                       {'status': 'data_unavailable', 'coverage': None, 'delivery': 'bad'},
                       {'status': 'signals', 'candidates': [{'structure': 'bad', 'trade_plan': 'bad'}]}):
            with self.subTest(result=result):
                md = notice.render(result)
                self.assertIsInstance(md, str)
                self.assertTrue(md)

    def test_render_does_not_mutate_input(self):
        result = self.payload()
        before = deepcopy(result)
        notice.render(result, today='2026-12-10')
        self.assertEqual(result, before)

    def test_delivery_status_labels(self):
        cases = {'pending': '通知受理回执请查看工作台', 'sent': '飞书已受理', 'failed': '发送失败',
                 'disabled': '通知未启用', 'unknown': '受理未确认'}
        for status, label in cases.items():
            with self.subTest(status=status):
                md = notice.render(self.payload(delivery={'status': status}), today='2026-12-10')
                self.assertIn(label, md)

    def test_current_quote_and_account_required_are_clear(self):
        result = self.payload()
        row = result['candidates'][0]
        row.update(current_price='12.37', quote_at='2026-12-10T14:51:30+08:00',
                   trade_plan={'status': 'needs_account_inputs', 'shares': None})
        md = notice.render(result)
        self.assertIn('最新报价 12.37', md)
        self.assertIn('报价时点 2026-12-10 14:51:30', md)
        self.assertIn('待输入账户资金测算仓位', md)
        self.assertNotIn('needs_account_inputs', md)
        self.assertNotIn('参考 100 股', md)
        self.assertIn('北京时间', md)

    def test_invalid_nonfinite_values_and_rounding(self):
        self.assertEqual(notice._num('12.345'), '12.35')
        self.assertEqual(notice._pct('2.005'), '2.01%')
        for value in (float('nan'), float('inf'), '-Infinity', True, 'invalid'):
            self.assertEqual(notice._num(value), '—')
            self.assertEqual(notice._pct(value), '—')

    def test_html_in_provider_text_does_not_create_rich_text(self):
        result = self.payload(reason='<font color="red">替换</font>')
        result['candidates'][0]['name'] = '<b>名称</b>'
        md = notice.render(result)
        self.assertNotIn('<b>名称</b>', md)
        self.assertIn('&lt;b&gt;名称&lt;/b&gt;', md)

    def test_current_day_false_is_historical_without_optional_clock(self):
        md = notice.render(self.payload(current_day=False))
        self.assertIn('已失效，不可执行', md)
        self.assertNotIn('入选 1 只', md)


if __name__ == '__main__':
    unittest.main()
