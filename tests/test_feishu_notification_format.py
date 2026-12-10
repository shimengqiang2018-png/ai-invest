"""Offline format tests for the project-wide Feishu presentation layer."""
import base64
import hashlib
import hmac
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import feishu_notify


WORKSPACE = 'https://8.133.225.219/workspace'
CONFIG = {'webhook_url': 'https://open.feishu.cn/open-apis/bot/v2/hook/test-token',
          'sign_secret': '', 'message_format': 'card'}


class Response:
    def __init__(self, body=b'{"code":0}'):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


SCENARIOS = {
    '盘前': (
        '【盘前】2026-11-21 交易计划\n'
        '账户净值：1,286,430.55 元；可用资金：153,200.00 元\n'
        '标的：sh513310 中韩半导体ETF；参考价：1.842 元；计划买入：3000 份\n'
        '时间：09:30 开盘；单笔上限：5.00%\n'
        '工作台：' + WORKSPACE,
        '## 【盘前】2026-11-21 交易计划\n'
        '- 账户净值：1,286,430.55 元；可用资金：153,200.00 元\n'
        '- **标的**：sh513310 中韩半导体ETF；参考价：1.842 元；计划买入：3000 份\n'
        '- 时间：09:30 开盘；单笔上限：5.00%\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 盘前',
        ('2026-11-21', '1,286,430.55', '153,200.00', 'sh513310', '1.842', '3000 份',
         '09:30', '5.00%', WORKSPACE),
    ),
    '盘中': (
        '【盘中】成交回报 2026-11-21 10:15\n'
        '买入 sh513310 2000 份 @ 1.838 元，金额 3,676.00 元\n'
        '卖出 sh510300 1000 份 @ 4.021 元，金额 4,021.00 元\n'
        '剩余额度：18,000.00 元；距收盘 04:45\n'
        '工作台：' + WORKSPACE,
        '## 【盘中】成交回报 2026-11-21 10:15\n'
        '- **买入** sh513310 2000 份 @ 1.838 元，金额 3,676.00 元\n'
        '- **卖出** sh510300 1000 份 @ 4.021 元，金额 4,021.00 元\n'
        '- 剩余额度：18,000.00 元；距收盘 04:45\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 盘中交易',
        ('10:15', 'sh513310', '2000 份', '1.838', '3,676.00', 'sh510300', '1000 份',
         '4.021', '4,021.00', '18,000.00', '04:45', WORKSPACE),
    ),
    '风控': (
        '【风控】账户回撤提示 2026-11-21 14:05\n'
        '账户当日收益 -2.39%；持仓 sh513310 占比 28.50%\n'
        '限制：单标的上限 30.00%；仅提示，不自动减仓\n'
        '工作台：' + WORKSPACE,
        '## 【风控】账户回撤提示 2026-11-21 14:05\n'
        '- 账户当日收益 **-2.39%**；持仓 sh513310 占比 28.50%\n'
        '- 限制：单标的上限 30.00%；仅提示，不自动减仓\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 风控',
        ('14:05', '-2.39%', 'sh513310', '28.50%', '30.00%', WORKSPACE),
    ),
    '重规划': (
        '【重规划】盘中计划调整 2026-11-21 13:40\n'
        '原计划买入 3000 份，调整为 1500 份；剩余可用 12,000.00 元\n'
        '原因：量能不足；保留原止损 1.796 元\n'
        '工作台：' + WORKSPACE,
        '## 【重规划】盘中计划调整 2026-11-21 13:40\n'
        '- 原计划买入 3000 份，调整为 **1500 份**；剩余可用 12,000.00 元\n'
        '- 原因：量能不足；保留原止损 1.796 元\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 重规划',
        ('13:40', '3000 份', '1500 份', '12,000.00', '1.796', WORKSPACE),
    ),
    '收盘': (
        '【收盘】2026-11-21 收盘复盘\n'
        '账户收益 -0.86%；当日成交 3 笔；买入 2 笔，卖出 1 笔\n'
        'sh513310 收盘 1.851 元；sh510300 收盘 4.036 元\n'
        'T 完整回转 1 组；净额 +120.50 元\n'
        '工作台：' + WORKSPACE,
        '## 【收盘】2026-11-21 收盘复盘\n'
        '- 账户收益 **-0.86%**；当日成交 3 笔；买入 2 笔，卖出 1 笔\n'
        '- sh513310 收盘 1.851 元；sh510300 收盘 4.036 元\n'
        '- T 完整回转 1 组；净额 +120.50 元\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 收盘复盘',
        ('-0.86%', '3 笔', '1.851', 'sh510300', '4.036', '+120.50', WORKSPACE),
    ),
    '隔夜': (
        '【隔夜】2026-11-21 隔夜更新\n'
        '美股收盘：纳指 +1.24%，费城半导体 +2.11%\n'
        '明日关注：sh513310 开盘参考 1.86 元；仓位上限 30.00%\n'
        '工作台：' + WORKSPACE,
        '## 【隔夜】2026-11-21 隔夜更新\n'
        '- 美股收盘：纳指 **+1.24%**，费城半导体 **+2.11%**\n'
        '- 明日关注：sh513310 开盘参考 1.86 元；仓位上限 30.00%\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 隔夜',
        ('+1.24%', '+2.11%', '1.86', '30.00%', WORKSPACE),
    ),
    '运维': (
        '【运维】服务状态告警 2026-11-21 03:12\n'
        '生产日志检测到 1 个异常：web 服务 500 错误 3 次\n'
        '当前状态：自动重试中；下次检查 03:17\n'
        '工作台：' + WORKSPACE,
        '## 【运维】服务状态告警 2026-11-21 03:12\n'
        '- 生产日志检测到 **1 个异常**：web 服务 500 错误 3 次\n'
        '- 当前状态：自动重试中；下次检查 03:17\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 运维',
        ('03:12', '500', '3 次', '03:17', WORKSPACE),
    ),
    '动量': (
        '【动量】ETF 轮动信号扫描 2026-11-21\n'
        '候选：sh513310 动量 8.42%；sh588000 动量 6.15%；sh510300 动量 3.08%\n'
        '限制：最多持有 2 只；调仓日 2026-11-24\n'
        '工作台：' + WORKSPACE,
        '## 【动量】ETF 轮动信号扫描 2026-11-21\n'
        '- 候选：sh513310 动量 **8.42%**；sh588000 动量 6.15%；sh510300 动量 3.08%\n'
        '- 限制：最多持有 2 只；调仓日 2026-11-24\n'
        '[工作台](' + WORKSPACE + ')',
        'AI Invest · 动量',
        ('8.42%', 'sh588000', '6.15%', 'sh510300', '3.08%', '2 只', '2026-11-24', WORKSPACE),
    ),
}


def card_body(payload):
    document = json.loads(payload.decode('utf-8'))
    return document['card']['elements'][0]['content']


class FeishuNotificationFormatTests(unittest.TestCase):
    def test_all_scenarios_send_text_and_markdown_use_default_card(self):
        for label, (plain, markdown, title, tokens) in SCENARIOS.items():
            for sender, sample in ((feishu_notify.send_text, plain),
                                   (feishu_notify.send_markdown, markdown)):
                with patch.object(feishu_notify, '_load_config', return_value=dict(CONFIG)), \
                        patch.object(feishu_notify.urllib.request, 'urlopen',
                                     return_value=Response()) as opened:
                    self.assertEqual(sender(sample)['errcode'], 0)
                document = json.loads(opened.call_args.args[0].data.decode('utf-8'))
                self.assertEqual(document['msg_type'], 'interactive', label)
                self.assertTrue(document['card']['config']['wide_screen_mode'])
                self.assertEqual(document['card']['header']['title']['tag'], 'plain_text')
                self.assertIn(title, document['card']['header']['title']['content'])
                element = document['card']['elements'][0]
                self.assertEqual(element['tag'], 'markdown')
                for token in tokens:
                    self.assertIn(token, element['content'], (label, token))

    def test_three_argument_payload_keeps_working_and_defaults_to_card(self):
        document = json.loads(feishu_notify._payload('markdown', '## 收盘复盘\n- 内容', ''))
        self.assertEqual(document['msg_type'], 'interactive')

    def test_explicit_text_message_format_is_faithful_plain_text(self):
        plain = '【盘前】原始文本 *ST 与 > 5%'
        document = json.loads(feishu_notify._payload('text', plain, '', message_format='text'))
        self.assertEqual(document, {'msg_type': 'text', 'content': {'text': plain}})
        markdown = '## 原文\n- **加粗** *ST'
        document = json.loads(feishu_notify._payload('markdown', markdown, '', message_format='text'))
        self.assertEqual(document['content']['text'], markdown)
        with patch.object(feishu_notify, 'load_environment',
                          return_value={'FEISHU_MESSAGE_FORMAT': 'text'}):
            self.assertEqual(feishu_notify._load_config()['message_format'], 'text')

    def test_signature_and_timestamp_strategy_is_unchanged(self):
        for message_format in ('card', 'text'):
            with patch.object(feishu_notify.time, 'time', return_value=1700000000):
                document = json.loads(feishu_notify._payload(
                    'text', '【盘前】签名验证', 'secret', message_format=message_format))
            expected = base64.b64encode(hmac.new(
                b'1700000000\nsecret', digestmod=hashlib.sha256).digest()).decode()
            self.assertEqual(document['timestamp'], '1700000000')
            self.assertEqual(document['sign'], expected)
            self.assertNotIn('secret', json.dumps(document))

    def test_utf8_overlong_payload_stays_within_budget_with_link(self):
        content = ('【收盘】' + '账户收益 -0.86%；买入 1200 份；sh513310；时间 09:30。\n' * 2000
                   + '工作台：' + WORKSPACE)
        for msgtype, message_format in (('text', None), ('text', 'text'), ('markdown', None)):
            payload = feishu_notify._payload(msgtype, content, '',
                                             message_format=message_format)
            self.assertLessEqual(len(payload), 19000)
            document = json.loads(payload.decode('utf-8'))
            body = (document['content']['text'] if document['msg_type'] == 'text'
                    else document['card']['elements'][0]['content'])
            self.assertIn('截断', body)
            self.assertIn(WORKSPACE, body)

    def test_markdown_font_tags_removed_and_structure_preserved(self):
        content = ('<font color="red">## 收盘复盘</font>\n'
                   '- **收益**：-0.86%\n'
                   '[工作台](' + WORKSPACE + ')')
        body = card_body(feishu_notify._payload('markdown', content, ''))
        self.assertNotIn('<font', body)
        self.assertNotIn('</font>', body)
        self.assertIn('## 收盘复盘', body)
        self.assertIn('- **收益**', body)
        self.assertIn('[工作台](' + WORKSPACE + ')', body)

    def test_plaintext_metacharacters_escaped_and_star_st_not_distorted(self):
        content = ('【风控】*ST海航 回撤>5% <script>alert(1)</script> '
                   '[点击](http://evil.test) `code` C#')
        body = card_body(feishu_notify._payload('text', content, ''))
        self.assertIn(r'\*ST', body)
        self.assertIn('*ST', body)
        self.assertIn(r'\>5%', body)
        self.assertIn(r'\<script\>', body)
        self.assertNotIn('<script>', body)
        self.assertIn(r'\[点击\]', body)
        self.assertIn(r'\(http://evil.test\)', body)
        self.assertNotIn('[点击](http://evil.test)', body)
        self.assertIn(r'\`code\`', body)

    def test_business_numbers_are_not_reinterpreted_as_ratios(self):
        body = card_body(feishu_notify._payload(
            'text',
            '【盘中】sh513310 买入 1200 份 @ 1.842 元，时间 09:30，收益率 -2.38709677419%，限额 5%',
            ''))
        for token in ('sh513310', '1200 份', '1.842 元', '09:30', '-2.39%', '5%'):
            self.assertIn(token, body)
        self.assertNotIn('-2.38709677419%', body)
        body = card_body(feishu_notify._payload(
            'text', '【隔夜】daily_return=-0.023870962639263149 账户净值 1286430.55', ''))
        self.assertIn('-0.023870962639263149', body)
        self.assertIn('1286430.55', body)
        self.assertNotIn('-2.39%', body)

    def test_return_rounding_does_not_change_risk_thresholds(self):
        for kind in ('text', 'markdown'):
            content = '收益率：-2.387096%；止损阈值 0.005%；限额 5%；价格 1.003 元'
            body = card_body(feishu_notify._payload(kind, content, ''))
            for token in ('-2.39%', '止损阈值 0.005%', '限额 5%', '价格 1.003 元'):
                self.assertIn(token, body)
        body = card_body(feishu_notify._payload('markdown', '**收益率**：**-2.387096%**', ''))
        self.assertIn('**收益率**：**-2.39%**', body)

    def test_plain_review_sections_become_readable_card_sections(self):
        content = '2026-11-20 收盘复盘\n\n【账户表现】\n日收益率：-2.39%\n\n' + WORKSPACE
        body = card_body(feishu_notify._payload('text', content, ''))
        self.assertIn('**【账户表现】**', body)
        self.assertIn('[查看工作台](' + WORKSPACE + ')', body)

    def test_invalid_message_format_raises_clear_error(self):
        with self.assertRaises(ValueError) as caught:
            feishu_notify._payload('text', '内容', '', message_format='html')
        self.assertIn('FEISHU_MESSAGE_FORMAT', str(caught.exception))
        with patch.object(feishu_notify, 'load_environment',
                          return_value={'FEISHU_MESSAGE_FORMAT': 'xml'}):
            with self.assertRaises(ValueError) as caught:
                feishu_notify._load_config()
        self.assertIn('FEISHU_MESSAGE_FORMAT', str(caught.exception))

    def test_send_uses_configured_format_without_network(self):
        text_cfg = {**CONFIG, 'message_format': 'text'}
        with patch.object(feishu_notify.urllib.request, 'urlopen',
                          return_value=Response()) as opened:
            self.assertEqual(feishu_notify._send(text_cfg, 'markdown', '## 原文 *ST')['errcode'], 0)
        document = json.loads(opened.call_args.args[0].data.decode('utf-8'))
        self.assertEqual(document['msg_type'], 'text')
        self.assertEqual(document['content']['text'], '## 原文 *ST')

        card_cfg = {key: value for key, value in CONFIG.items() if key != 'message_format'}
        with patch.object(feishu_notify.urllib.request, 'urlopen',
                          return_value=Response()) as opened:
            self.assertEqual(feishu_notify._send(card_cfg, 'text', '【盘前】默认卡片')['errcode'], 0)
        document = json.loads(opened.call_args.args[0].data.decode('utf-8'))
        self.assertEqual(document['msg_type'], 'interactive')


if __name__ == '__main__':
    unittest.main()
