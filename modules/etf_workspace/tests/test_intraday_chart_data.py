from datetime import datetime,timedelta
from pathlib import Path
import sys,unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
import modules.etf_workspace.intraday_t_monitor as m

class ChartFeedTests(unittest.TestCase):
    def fixture(self):
        times=['20261111151500','20261111151600','20261111151700','20261111151800','20261111151900',
               '20261111153000','20261111154000','20261111154400','20261111155900','20261111160000']
        times += ['20261111170000','20261111170100','20261111170200','20261111170300','20261111170400']
        rows=[{'localDateTime':at,'currentPrice':100+i,'highPrice':101+i,'lowPrice':99+i,'accumulatedTradingVolume':100*(i+1)} for i,at in enumerate(times)]
        return {'code':'000660','priceInfos':rows,'openPrice':100,'lastClosePrice':99}
    def test_auction_and_sparse_after_hours_are_chart_points_not_signal_bars(self):
        with patch.object(m,'get_json',return_value=self.fixture()):f=m.fetch_naver_korea('000660.KS',datetime(2026,11,11,19,10,tzinfo=m.CN))
        self.assertEqual([b.end.strftime('%H:%M') for b in f.bars],['14:20'])
        points={p['at'][11:16]:p for p in f.chart_points}
        self.assertEqual(points['14:30']['session'],'closing_auction');self.assertEqual(points['15:00']['session'],'after_hours')
        self.assertEqual(points['15:00']['price'],109);self.assertNotIn('14:25',points)
    def test_chart_never_fabricates_missing_close_or_future_point(self):
        data=self.fixture();data['priceInfos']=[r for r in data['priceInfos'] if r['localDateTime']!='20261111153000']
        with patch.object(m,'get_json',return_value=data):f=m.fetch_naver_korea('000660.KS',datetime(2026,11,11,14,50,tzinfo=m.CN))
        times=[p['at'][11:16] for p in f.chart_points]
        self.assertNotIn('14:30',times);self.assertNotIn('15:00',times);self.assertIn('14:44',times)
    def test_prior_session_still_displays_after_midnight_but_cannot_signal(self):
        with patch.object(m,'get_json',return_value=self.fixture()):f=m.fetch_naver_korea('000660.KS',datetime(2026,11,12,0,10,tzinfo=m.CN))
        self.assertEqual(f.bars,[])
        self.assertEqual(f.chart_points[-1]['at'],'2026-11-11T15:00:00+08:00')
if __name__=='__main__':unittest.main()
