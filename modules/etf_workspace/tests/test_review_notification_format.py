import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.daily_trade_review as review


def core_asset(name,signals=0):
    return {'name':name,'portfolio_rebalance':{'buy_quantity':0,'sell_quantity':0,'fees':'0',
             'policy_violations':[]},'signal_alignment':{'summary':{'signal_count':signals}}}


def message(pnl='0',rate='0',assets=None,rounds=0,net='0'):
    return review.notification_message({'date':'2026-11-20','assets':assets or [core_asset('宽基ETF')],
                                        'actual':{'completed_rounds':rounds,'net':net},
                                        'portfolio':{'daily_pnl':pnl,'daily_return':rate}})


class ReviewNotificationFormatTests(unittest.TestCase):
    def test_user_case_amount_rate_sections_and_no_raw_numbers(self):
        names=['中韩半导体','纳斯达克ETF','证券ETF','红利ETF']
        result={'date':'2026-11-20','assets':[core_asset(name) for name in names],
                'actual':{'completed_rounds':0,'net':'0'},
                'portfolio':{'daily_pnl':'-1629.800',
                             'daily_return':'-0.0238709626392631491684708787'}}
        text=review.notification_message(result)
        self.assertTrue(text.startswith('2026-11-20 收盘复盘'))
        self.assertIn('日盈亏：-1,629.80元',text)
        self.assertIn('日收益率：-2.39%',text)
        self.assertNotIn('-1629.800',text)
        self.assertNotIn('-0.0238709626392631491684708787',text)
        self.assertNotIn('-2.38709626392631491684708787',text)
        self.assertIn('\n\n【账户表现】',text)
        self.assertIn('\n\n【逐标的调仓/复盘】',text)
        self.assertIn('\n\n【T交易】',text)
        self.assertLess(text.index('【账户表现】'),text.index('【逐标的调仓/复盘】'))
        self.assertLess(text.index('【逐标的调仓/复盘】'),text.index('【T交易】'))
        for name in names:
            self.assertIn(name,text)
        self.assertIn('完整回转 0 笔，净额 0.00元',text)
        self.assertIn('事后转折不是胜率',text)
        self.assertIn('账户净值口径，不等于T独立收益，也不是组合成交毛额',text)
        self.assertIn('https://8.133.225.219/workspace',text)

    def test_zero_positive_and_rounding_boundaries_use_half_up(self):
        text=message('0','0')
        self.assertIn('日盈亏：0.00元',text)
        self.assertIn('日收益率：0.00%',text)
        text=message('1234.5','0.01234')
        self.assertIn('日盈亏：1,234.50元',text)
        self.assertIn('日收益率：1.23%',text)
        text=message('0.005','0.00005')
        self.assertIn('日盈亏：0.01元',text)
        self.assertIn('日收益率：0.01%',text)
        text=message('-0.005','-0.00005')
        self.assertIn('日盈亏：-0.01元',text)
        self.assertIn('日收益率：-0.01%',text)
        text=message('999.999','0.000125')
        self.assertIn('日盈亏：1,000.00元',text)
        self.assertIn('日收益率：0.01%',text)

    def test_tiny_negative_values_never_render_negative_zero(self):
        text=message('-0.001','-0.000001')
        self.assertIn('日盈亏：0.00元',text)
        self.assertIn('日收益率：0.00%',text)
        self.assertNotIn('-0.00',text)

    def test_long_decimal_boundary_is_not_rounded_twice(self):
        self.assertIn('日收益率：0.00%',message('0','0.000049999999999999999999999999999999999'))
        self.assertIn('日收益率：0.01%',message('0','0.000050000000000000000000000000000000001'))
        self.assertIn('日盈亏：待确认',message('1e9999','0'))

    def test_missing_invalid_and_nonfinite_values_stay_unconfirmed(self):
        for value in (None,'nan','NaN','Infinity','-Infinity','abc',''):
            with self.subTest(value=repr(value)):
                text=message(value,value)
                self.assertIn('日盈亏：待确认',text)
                self.assertIn('日收益率：待确认',text)
                self.assertIn('缺少完整收盘估值、账户或盘前净值基准',text)
                self.assertNotIn('日收益率：0.00%',text)

    def test_missing_net_is_unconfirmed_but_trade_count_is_kept(self):
        text=message('100','0.001',rounds=3,net=None)
        self.assertIn('完整回转 3 笔，净额 待确认',text)

    def test_core_and_non_core_assets_keep_quantities_fees_violations_and_signals(self):
        assets=[{'name':'证券ETF','portfolio_rebalance':{'buy_quantity':100,'sell_quantity':200,'fees':'0.6',
                 'policy_violations':[{'fill_id':'x','reasons':['a']}]},
                 'signal_alignment':{'summary':{'signal_count':4}}},
                {'name':'中韩半导体','signal_alignment':{'summary':{'signal_count':3,'unmatched_turn_count':2}}}]
        text=message('10','0.001',assets=assets)
        self.assertIn('证券ETF（核心组合）：买入100份，卖出200份，费用0.60元，违规1条；通知信号4',text)
        self.assertIn('中韩半导体：通知信号3，事后转折未对应2；已列明原因与待验证改进',text)

    def test_invalid_fees_are_unconfirmed_without_faking_zero(self):
        assets=[{'name':'证券ETF','portfolio_rebalance':{'buy_quantity':0,'sell_quantity':0,'fees':'bad',
                 'policy_violations':[]},'signal_alignment':{'summary':{'signal_count':0}}}]
        text=message('10','0.001',assets=assets)
        self.assertIn('费用待确认',text)
        self.assertNotIn('费用0.00元',text)


if __name__=='__main__':
    unittest.main()
