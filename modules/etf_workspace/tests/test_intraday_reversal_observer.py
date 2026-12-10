from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from modules.etf_workspace import intraday_reversal_observer as observer
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import trading_audit
from modules.etf_workspace.storage import open_repository


class ReversalObservationTests(unittest.TestCase):
    day = '2026-11-16'

    def setUp(self):
        self.cfg = {
            'symbol': 'sh513310', 'portfolio_policy': 'portfolio-equal20-weekly-v1',
            'plan_date': self.day, 'quote_max_age_seconds': 120, 'bar_max_age_seconds': 390,
            'allocation': {},
            'reversal_observer': {'version': observer.VERSION, 'date': self.day,
                                  'cutoff': '2026-11-13',
                                  'buy_zone': [3.60, 3.62], 'sell_zone': [3.71, 3.74], 'sell_floor': 3.61},
        }

    def feeds(self, is_buy=True):
        if is_buy:
            rows = [(3.61, 3.60, 3.605, 1000), (3.65, 3.61, 3.64, 1500),
                    (3.64, 3.61, 3.63, 800), (3.67, 3.62, 3.66, 1700)]
        else:
            rows = [(3.62, 3.60, 3.61, 1000), (3.63, 3.61, 3.62, 1200),
                    (3.65, 3.62, 3.64, 1300), (3.72, 3.64, 3.71, 1600),
                    (3.66, 3.64, 3.65, 600), (3.65, 3.63, 3.64, 500),
                    (3.721, 3.65, 3.715, 400), (3.67, 3.63, 3.65, 600),
                    (3.65, 3.61, 3.62, 1300)]
        end = datetime.fromisoformat(self.day+'T10:25:00+08:00')
        now = end+timedelta(seconds=20)
        bars = [monitor.Bar(end-timedelta(minutes=5*(len(rows)-i-1)), h, l, c, v, c)
                for i, (h, l, c, v) in enumerate(rows)]
        price = bars[-1].close
        etf = monitor.Feed(bars, price, now, bid=price-.001, ask=price+.001)
        references = [monitor.Bar(b.end, x+.01, x-.01, x, 1000, x)
                      for b, x in zip(bars[-4:], ([9, 10, 11, 12] if is_buy else [12, 11, 10, 9]))]
        reference = monitor.Feed(references, references[-1].close, now)
        return {'etf': etf, **dict.fromkeys(observer.WEIGHTS, reference)}, now

    def test_matched_w_and_m_are_research_only(self):
        for is_buy, kind, score in ((True, 'BUY_T', 100), (False, 'SELL_T', -100)):
            feeds, now = self.feeds(is_buy)
            result = observer.assess(self.cfg, feeds, now)
            self.assertEqual(result['status'], 'matched', result)
            row, = result['candidates']
            self.assertEqual((row['kind'], row['score']), (kind, score))
            self.assertFalse(row['actionable'])
            self.assertEqual(row['execution_reference_price'], feeds['etf'].ask if is_buy else feeds['etf'].bid)

    def test_archival_keeps_first_observation_and_first_match_without_trade_events(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            open_repository(root).initialize({'version': 1, 'plans': []})
            feeds, now = self.feeds()
            report = {'status': 'portfolio_hold', 'events': []}
            documents = observer.attach(root, self.cfg, report, {'etf': feeds['etf']}, now)
            path, = documents
            trading_audit.archive_evaluation(root, self.cfg, report, {'etf': feeds['etf']}, {}, now, documents)
            self.assertEqual(report['events'], [])
            self.assertFalse(next(iter(documents[path]['candidates'].values()))['first_observation']['matched'])
            later = now+timedelta(seconds=30)
            documents = observer.attach(root, self.cfg, report, feeds, later)
            trading_audit.archive_evaluation(root, self.cfg, report, feeds, {}, later, documents)
            ledger = monitor.storage.read_document(path)
            row, = ledger['candidates'].values()
            self.assertEqual(row['first_observation']['observed_at'], now.isoformat())
            self.assertEqual(row['first_match']['observed_at'], later.isoformat())
            self.assertEqual(observer.attach(root, self.cfg, report, feeds, later), {})
            self.assertEqual(monitor.storage.read_journal(root/'signals.jsonl'), [])
            self.assertEqual(report['events'], [])

    def test_forming_bar_is_never_logged(self):
        feeds, now = self.feeds()
        now = now-timedelta(seconds=15)
        feeds['etf'].quote_at = now
        self.assertEqual(observer.assess(self.cfg, feeds, now)['candidates'], [])
