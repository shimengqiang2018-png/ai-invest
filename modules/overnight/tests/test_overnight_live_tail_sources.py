from datetime import datetime, timedelta
from decimal import Decimal
import json
import unittest

from modules.overnight import live_tail_sources as source

NOW=datetime(2026,12,10,14,50,25,tzinfo=source.CN)


def tencent(code='sh.600000',**updates):
    q=['']*60
    q[1]='浦发银行';q[2]=code[3:];q[3]='10.40';q[4]='10.00';q[6]='123.45'
    q[30]='20261210145020';q[37]='300.125';q[47]='11.00';q[48]='9.00'
    for key,value in updates.items():q[int(key)]=value
    return 'v_'+code.replace('.','')+'="'+'~'.join(q)+'";'


def sina_quote(code='sh.600000'):
    q=['0']*33
    q[0]='浦发银行';q[2]='10.00';q[3]='10.40';q[8]='12345';q[9]='3001250'
    q[30]='2026-12-10';q[31]='14:50:20'
    return 'var hq_str_'+code.replace('.','')+'="'+','.join(q)+'";'


def row(t='14:50',**updates):
    value=dict(day='2026-12-10 '+t+':00',open='10.30',high='10.50',low='10.20',close='10.40',volume='12345',amount='128000.50')
    value.update(updates);return value


def sina_rows(rows):return ('var _data=('+json.dumps(rows)+');').encode()


def eastmoney(rows=None):
    return {'rc':0,'data':{'code':'600000','market':1,'klines':rows or ['2026-12-10 14:50,10.30,10.40,10.50,10.20,123.45,128000.50']}}


class NoDelay:
    def run(self,action):return action()


class QuoteTests(unittest.TestCase):
    def test_tencent_units_and_real_exchange_limits(self):
        q=source.parse_tencent_quotes(tencent(),['sh.600000'],NOW)['sh.600000']
        self.assertEqual(Decimal(q['volume']),Decimal('12345'))
        self.assertEqual(Decimal(q['amount']),Decimal('3001250'))
        self.assertEqual(q['upper_limit'],'11.00')
        self.assertEqual(q['quote_at'],'2026-12-10T14:50:20+08:00')

    def test_sina_units_and_unknown_price_limits_not_fabricated(self):
        q=source.parse_sina_quotes(sina_quote(),['sh.600000'],NOW)['sh.600000']
        self.assertEqual(q['volume'],'12345');self.assertEqual(q['amount'],'3001250')
        self.assertIsNone(q['upper_limit']);self.assertIsNone(q['lower_limit'])

    def test_wrong_code_duplicate_and_pool_injection_are_errors(self):
        with self.assertRaises(ValueError):source.parse_tencent_quotes(tencent(**{'2':'600001'}),['sh.600000'],NOW)
        with self.assertRaises(ValueError):source.parse_tencent_quotes(tencent()+tencent(),['sh.600000'],NOW)
        with self.assertRaises(ValueError):source.parse_tencent_quotes(tencent('sz.000001'),['sh.600000'],NOW)

    def test_future_previous_day_and_nonfinite_prices_rejected(self):
        for values in ({'30':'20261210145100'},{'30':'20261209145020'},{'3':'NaN'}):
            with self.assertRaises(ValueError):source.parse_tencent_quotes(tencent(**values),['sh.600000'],NOW)

    def test_partial_batch_falls_back_only_for_missing_symbol(self):
        urls=[]
        def transport(url,**kw):
            urls.append(url)
            return tencent().encode() if 'gtimg' in url else sina_quote('sz.000001').encode()
        result=source.fetch_quotes(['sh.600000','sz.000001'],NOW,transport=transport,clock=lambda:NOW,
                                   gates={'tencent':NoDelay(),'sina':NoDelay()})
        self.assertEqual(len(result),2);self.assertNotIn('sh600000',urls[1])
        self.assertEqual(result['sz.000001']['source'],'sina')

    def test_zero_success_raises_and_mainboard_scope_enforced(self):
        with self.assertRaises(source.SourceUnavailable):
            source.fetch_quotes(['sh.600000'],NOW,transport=lambda *a,**k:b'null',clock=lambda:NOW,
                                gates={'tencent':NoDelay(),'sina':NoDelay()})
        with self.assertRaises(ValueError):source.fetch_quotes(['sz.300001'],NOW)

    def test_expired_snapshot_deadline_makes_no_http_request(self):
        calls=[]
        with self.assertRaises(source.SourceUnavailable):
            source.fetch_quotes(['sh.600000'],NOW,transport=lambda *a,**k:calls.append(a),
                                clock=lambda:NOW.replace(minute=52),gates={'tencent':NoDelay(),'sina':NoDelay()})
        self.assertEqual(calls,[])

    def test_quote_batches_are_bounded(self):
        codes=['sh.'+str(600000+i) for i in range(81)];calls=[]
        def transport(url,**kw):
            calls.append(url)
            symbols=url.split('q=')[1].split(',')
            return ''.join(tencent(s[:2]+'.'+s[2:]) for s in symbols).encode()
        result=source.fetch_quotes(codes,NOW,transport=transport,clock=lambda:NOW,gates={'tencent':NoDelay(),'sina':NoDelay()})
        self.assertEqual(len(result),81);self.assertEqual(len(calls),2)
        self.assertEqual(len(calls[0].split('q=')[1].split(',')),80)


class BarTests(unittest.TestCase):
    def test_true_5m_amount_and_grace_no_1m_synthesis(self):
        feed=source.parse_sina_bars(sina_rows([row('14:45'),row('14:50'),row('14:55')]),'sh.600000',NOW)
        self.assertEqual(feed['period'],5);self.assertEqual(feed['adjustment'],'raw')
        self.assertEqual([r['time'] for r in feed['bars']],['14:45','14:50'])
        self.assertEqual(feed['bars'][-1]['amount'],'128000.50')
        self.assertFalse(feed['identity_verified'])
        self.assertEqual(source.parse_sina_bars(sina_rows([row('14:45'),row('14:50')]),'sh.600000',NOW-timedelta(seconds=10))['bars'][-1]['time'],'14:45')

    def test_missing_amount_and_impossible_ohlc_turnover_rejected(self):
        absent=row();del absent['amount']
        for value in (absent,row(high='10.0'),row(amount=None),row(amount='NaN'),row(amount='0'),row(volume=True)):
            with self.assertRaises(ValueError):source.parse_sina_bars(sina_rows([value]),'sh.600000',NOW)

    def test_duplicate_unsorted_offgrid_and_future_rejected(self):
        for rows in ([row(),row()],[row(),row('14:45')],[row('14:49')],[row('15:00')]):
            with self.assertRaises(ValueError):source.parse_sina_bars(sina_rows(rows),'sh.600000',NOW)

    def test_eastmoney_units_identity_and_missing_amount(self):
        feed=source.parse_eastmoney_bars(eastmoney(),'sh.600000',NOW)
        self.assertEqual(feed['bars'][0]['volume'],'12345.00')
        self.assertEqual(feed['bars'][0]['amount'],'128000.50')
        wrong=eastmoney();wrong['data']['market']=0
        with self.assertRaises(ValueError):source.parse_eastmoney_bars(wrong,'sh.600000',NOW)
        with self.assertRaises(ValueError):source.parse_eastmoney_bars(eastmoney(['2026-12-10 14:50,10.3,10.4,10.5,10.2,123.45']),'sh.600000',NOW)

    def test_prior_day_only_is_not_current_coverage(self):
        with self.assertRaises(ValueError):source.parse_sina_bars(sina_rows([row(day='2026-12-09 14:50:00')]),'sh.600000',NOW)

    def test_sina_failure_uses_independent_eastmoney_once(self):
        urls=[]
        def transport(url,**kw):
            urls.append(url)
            lines=[f'2026-12-10 {t},10.30,10.40,10.50,10.20,123.45,128000.50' for t in sorted(source.MARKS) if t<='14:50']
            return b'null' if 'sina' in url else json.dumps(eastmoney(lines)).encode()
        feed=source.fetch_bars('sh.600000',NOW,transport=transport,gates={'sina':NoDelay(),'eastmoney':NoDelay()})
        self.assertEqual(feed['source'],'eastmoney');self.assertEqual(len(urls),2)
        self.assertIn('scale=5',urls[0]);self.assertIn('klt=5',urls[1]);self.assertIn('fqt=0',urls[1])


    def test_incomplete_primary_46_bar_slice_automatically_uses_backup(self):
        calls=[]
        marks=sorted(t for t in source.MARKS if t<='14:50')
        def transport(url,**kw):
            calls.append(url)
            if 'sina' in url:return sina_rows([row(t) for t in marks[:-1]])
            return json.dumps(eastmoney([f'2026-12-10 {t},10.30,10.40,10.50,10.20,123.45,128000.50' for t in marks])).encode()
        feed=source.fetch_bars('sh.600000',NOW,transport=transport,gates={'sina':NoDelay(),'eastmoney':NoDelay()})
        self.assertEqual(feed['source'],'eastmoney');self.assertEqual(len(feed['bars']),46)
        self.assertEqual(len(calls),2)


class GateTests(unittest.TestCase):
    def test_limit_and_cooldown_without_retry_storm(self):
        clock=[1.];sleeps=[];calls=[]
        def sleep(n):sleeps.append(n);clock[0]+=n
        gate=source.ProviderGate(lambda:clock[0],sleep)
        def fail():calls.append(clock[0]);raise OSError('offline')
        for _ in range(2):
            with self.assertRaises(source.SourceUnavailable):gate.run(fail)
        with self.assertRaises(source.SourceUnavailable):gate.run(fail)
        self.assertEqual(calls,[1.,2.]);self.assertEqual(sleeps,[1.])
        clock[0]=62.;self.assertEqual(gate.run(lambda:'ok'),'ok');self.assertEqual(gate.failures,0)


if __name__=='__main__':unittest.main()
