from copy import deepcopy
from datetime import datetime,date
import unittest
from modules.etf_workspace import etf_session_notices as notices


class SessionNoticesTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime.fromisoformat('2026-11-08T20:00:00+08:00')
        self.target=date(2026,11,9);self.identifier='AN202611081831534208'
        self.payload={'data':{'art_code':self.identifier,'eitime':'2026-11-08 19:06:00','notice_date':'2026-11-09 00:00:00',
                             'security':[{'stock':'513310'}],
                             'notice_content':'交易代码：513310。为保护投资者的利益，本基金将于 2026 年11月9日开市起至当日10:30停牌。'}}
        self.listing={'Data':[{'FUNDCODE':'513310','TITLE':'临时停牌公告','ID':self.identifier}]}

    def extract(self,payload=None):
        return notices.extract_evidence('sh513310',self.target,self.now,payload or self.payload,self.identifier)

    def test_exact_available_assertion_accepts_nominal_next_day_date(self):
        proof,reason=self.extract()
        self.assertIsNone(reason);self.assertEqual(proof['verified_session_start'],'10:30')
        self.assertLessEqual(proof['published_at'],proof['collected_at'])
        self.assertEqual(proof['verified_session_date'],'2026-11-09')

    def test_split_halt_and_resume_requires_same_day_and_unconditional_clause(self):
        for resume in ('2026年11月9日', '当日', '2026年11月10日'):
            for prefix in ('为保护投资者利益，', '如果溢价未回落，'):
                with self.subTest(resume=resume,prefix=prefix):
                    payload=deepcopy(self.payload)
                    payload['data']['notice_content']=(
                        f'基金代码：513310。{prefix}本基金将于2026年11月9日开市起停牌，'
                        f'自{resume}10:30起复牌。若溢价未回落，有权申请延长停牌。')
                    proof,_=self.extract(payload)
                    self.assertEqual(bool(proof),resume!='2026年11月10日' and prefix.startswith('为'))

    def test_conditional_and_wrong_effective_day_do_not_verify(self):
        for text in ['交易代码：513310。如果溢价未回落，本基金将于2026年11月9日开市起至当日10:30停牌。',
                     '交易代码：513310。本基金将于2026年11月10日开市起至当日10:30停牌。',
                     '交易代码：513310。本基金有权申请2026年11月9日盘中停牌。']:
            payload=deepcopy(self.payload);payload['data']['notice_content']=text
            self.assertIsNone(self.extract(payload)[0])

    def test_future_missing_timestamp_wrong_symbol_or_identifier_rejected(self):
        for key,value in [('eitime','2026-11-08 21:00:00'),('eitime',None),('security',[{'stock':'159941'}]),('art_code','AN202611081111111111')]:
            payload=deepcopy(self.payload);payload['data'][key]=value
            self.assertIsNone(self.extract(payload)[0])

    def test_bounded_list_and_network_failure_are_explicit(self):
        calls=[]
        def fetch(url):
            calls.append(url)
            return self.listing if 'JJGG' in url else self.payload
        result=notices.fetch_session_notice('sh513310',self.target,self.now,fetch)
        self.assertEqual(result['status'],'verified');self.assertEqual(len(calls),2)
        def fail(url):raise TimeoutError()
        result=notices.fetch_session_notice('sh513310',self.target,self.now,fail)
        self.assertEqual(result['status'],'unavailable');self.assertIsNone(result['evidence'])

    def test_disconnect_uses_fund_text_but_never_bypasses_mismatched_code(self):
        urls = []
        def fetch(url):
            urls.append(url)
            if 'JJGG' in url:
                return self.listing
            if 'cnotice-stock' in url:
                raise ConnectionResetError()
            return self.payload
        result = notices.fetch_session_notice('sh513310', self.target, self.now, fetch)
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['attempts'][0]['primary_error'], 'ConnectionResetError')
        self.assertIn('np-cnotice-fund.', result['evidence']['text_source_url'])
        self.assertEqual(len(urls), 3)
        self.payload['data']['security'][0]['stock'] = '159941'
        self.assertIsNone(notices.fetch_session_notice('sh513310', self.target, self.now, fetch)['evidence'])
        def mismatch(url):
            if 'JJGG' in url:
                return self.listing
            if 'cnotice-fund' in url:
                raise AssertionError('must not override conflicting metadata')
            return self.payload
        self.assertEqual(notices.fetch_session_notice('sh513310', self.target, self.now, mismatch)['status'],
                         'no_matching_evidence')

    def test_future_collection_and_timezone_contract(self):
        with self.assertRaises(ValueError):notices.fetch_session_notice('sh513310','2026-11-07',self.now)
        with self.assertRaises(ValueError):notices.fetch_session_notice('sh513310',self.target,self.now.replace(tzinfo=None))

    def test_correction_does_not_fall_back_to_original_assertion(self):
        corrected=deepcopy(self.payload)
        identifier='AN202611081831534209'
        corrected['data'].update(art_code=identifier,notice_title='临时停牌更正公告')
        listing=deepcopy(self.listing)
        listing['Data'].insert(0,{'FUNDCODE':'513310','TITLE':'临时停牌更正公告','ID':identifier})
        def fetch(url):
            if 'JJGG' in url:return listing
            return corrected if identifier in url else self.payload
        result=notices.fetch_session_notice('sh513310',self.target,self.now,fetch)
        self.assertEqual(result['status'],'conflicting_evidence')
        self.assertIsNone(result['evidence'])


if __name__=='__main__':unittest.main()
