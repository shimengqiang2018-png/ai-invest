import unittest
from datetime import datetime,timedelta
from copy import deepcopy
from tools.minute_gap_fill import aggregate_1m,validate_day

class MinuteGapFillTests(unittest.TestCase):
    def setUp(self):
        self.code='sh.600000';self.day='2024-06-06'
        self.rows=[]
        for hour in (9,13):
            start=datetime(2024,6,6,hour,30 if hour==9 else 0)
            for n in range(1,121):
                self.rows.append(dict(symbol='600000',exchange='SH',timestamp=start+timedelta(minutes=n),open=10,high=10,low=10,close=10,volume=100,turnover=1000))
        self.ref=dict(code=self.code,date=self.day,open='10',high='10',low='10',close='10',volume='24000',amount='240000')
    def aggregate(self,rows=None,f='5',ref=None):
        return aggregate_1m(self.rows if rows is None else rows,self.ref if ref is None else ref,self.code,self.day,f)
    def test_complete_both_frequencies(self):
        for f,count in [('5',48),('15',16)]:
            bars=self.aggregate(f=f)
            self.assertEqual(len(bars),count)
            self.assertEqual(sum(int(x['volume']) for x in bars),24000)
            self.assertIn('upstream_undisclosed',bars[0]['quality'])
    def test_auction_reference_does_not_set_open(self):
        auction=dict(self.rows[0],timestamp=datetime(2024,6,6,9,30),volume=0,turnover=0,open=9,high=9,low=9,close=9)
        self.assertEqual(self.aggregate([auction]+self.rows)[0]['open'],'10.0000')
    def test_auction_trades_count_once(self):
        auction=dict(self.rows[0],timestamp=datetime(2024,6,6,9,30))
        ref=dict(self.ref,volume='24100',amount='241000')
        for f in ('5','15'):
            bars=self.aggregate([auction]+self.rows,f,ref)
            self.assertEqual(sum(int(x['volume']) for x in bars),24100)
    def test_reject_missing_duplicate_and_bad_ohlc(self):
        bad=deepcopy(self.rows);bad[0]['high']=9
        for rows in (self.rows[1:],self.rows+[self.rows[0]],bad):
            with self.assertRaises(ValueError):self.aggregate(rows)
    def test_reject_adjustment_volume_amount_and_identity(self):
        for changes in ({'open':'9'},{'volume':'23999'},{'amount':'220000'},{'code':'sz.000001'}):
            with self.assertRaises(ValueError):self.aggregate(ref=dict(self.ref,**changes))
    def test_reject_incomplete_output_and_adjusted_flag(self):
        bars=self.aggregate()
        with self.assertRaises(ValueError):validate_day(bars[1:],self.ref,self.code,self.day,'5')
        bars[0]['adjustflag']='2'
        with self.assertRaises(ValueError):validate_day(bars,self.ref,self.code,self.day,'5')
    def test_allow_float_noise_but_reject_noncent_prices(self):
        rows=deepcopy(self.rows)
        for k in ('open','high','low','close'):rows[0][k]=10.0000001
        self.aggregate(rows)
        rows[0]['high']=10.005
        with self.assertRaises(ValueError):self.aggregate(rows)

if __name__=='__main__':unittest.main()
