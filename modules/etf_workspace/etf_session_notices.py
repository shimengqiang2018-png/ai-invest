"""Bounded fund-announcement evidence for explicit same-date opening halts.

Vendor text and ingestion timestamps remain source claims. This collector never
infers a future trading calendar from old fund halts or from missing candles.
"""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

from datetime import date,datetime
import hashlib
import html
import json
import re
from urllib.request import Request,urlopen
from zoneinfo import ZoneInfo

CN=ZoneInfo('Asia/Shanghai')
SYMBOLS={'sz159941','sh513290','sh513310','sh512880'}
SYMBOLS.update({'sz159915','sh513030','sh513520','sz159985','sh518880','sh513100','sh513500','sh511010'})
VERSION='explicit-session-notices-v1'
LIST_URL='https://api.fund.eastmoney.com/f10/JJGG?fundcode={code}&pageIndex=1&pageSize=10&type=0'
TEXT_URL='https://np-cnotice-stock.eastmoney.com/api/content/ann?art_code={identifier}&client_source=web&page_index=1'
FUND_TEXT_URL=TEXT_URL.replace('np-cnotice-stock.', 'np-cnotice-fund.')
DAY=r'(\d{4})年(\d{1,2})月(\d{1,2})日'
ASSERTION=re.compile(
    rf'本基金将于{DAY}开市起(?:至当日10[:：]30停牌|'
    rf'停牌[,，、]自(?:{DAY}|当日)10[:：]30(?:起)?复牌)'
)
CONDITIONAL=re.compile(r'若|如果|倘|假如|假设|可能|有权|视情况|例如|拟于')


def read_json(url, *, timeout=8):
    request=Request(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://fundf10.eastmoney.com/'})
    with urlopen(request,timeout=timeout) as response:raw=response.read(2_000_001)
    if len(raw)>2_000_000:raise ValueError('announcement_response_too_large')
    return json.loads(raw)


def content_hash(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def extract_evidence(symbol,target,now,payload,identifier,*,confirm_issuer=None):
    """Return explicit evidence and a machine-readable rejection reason."""
    body=payload.get('data',{})
    if body.get('art_code')!=identifier:return None,'announcement_identifier_mismatch'
    missing_identity = body.get('security') == [] and confirm_issuer is not None
    if not missing_identity and symbol[2:] not in {str(row.get('stock','')) for row in body.get('security',[])}:
        return None,'announcement_symbol_mismatch'
    published=body.get('eitime')
    if not published:return None,'publication_timestamp_unavailable'
    try:
        published=datetime.fromisoformat(published)
        if published.tzinfo is None:published=published.replace(tzinfo=CN)
    except (ValueError,TypeError):return None,'publication_timestamp_invalid'
    if published>now:return None,'publication_after_collection'
    text=body.get('notice_content')
    if not isinstance(text,str) or not text.strip():return None,'announcement_text_unavailable'
    text=re.sub(r'\s+','',html.unescape(re.sub(r'<[^>]*>','',text)))
    code=re.search(r'(?:交易所代码|交易代码|证券代码|基金代码)[:：]?'+re.escape(symbol[2:])+r'(?!\d)',text)
    if not code:return None,'body_trade_code_unverified'
    proofs=[]
    for match in ASSERTION.finditer(text):
        try:
            effective=date(*(int(value) for value in match.groups()[:3]))
            resume_date=date(*(int(value) for value in match.groups()[3:])) if match.group(4) else effective
        except ValueError:continue
        if effective!=target or resume_date!=target:continue
        if re.search(r'取消|撤销|更正|修订',str(body.get('notice_title',''))):
            return None,'session_notice_cancelled_or_corrected'
        prefix=re.split(r'[。；;！？!?]',text[:match.start()])[-1]
        if CONDITIONAL.search(prefix):continue
        proofs.append(match.group(0))
    if not proofs:return None,'no_unconditional_matching_session_clause'
    identity = {}
    if missing_identity:
        issuer = confirm_issuer(symbol, target, body, text)
        if not issuer:
            return None, 'issuer_identity_unverified'
        identity = {'identity_source': 'issuer_pdf', 'issuer': issuer}
    attachment=body.get('attach_url')
    if not isinstance(attachment,str) or not attachment.startswith(('https://pdf.dfcfw.com/','https://www.sse.com.cn/','https://disc.static.szse.cn/')):
        attachment=f'https://pdf.dfcfw.com/pdf/H2_{identifier}_1.pdf'
    return {**identity,'verified_session_start':'10:30','verified_session_date':str(target),
            'verified_session_source':attachment,'evidence_clause':proofs[0],
            'published_at':published.astimezone(CN).isoformat(),'publication_time_basis':'vendor_eitime_ingestion_timestamp',
            'collected_at':now.astimezone(CN).isoformat(),'content_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'announcement_id':identifier,'text_source_url':TEXT_URL.format(identifier=identifier),
            'nominal_notice_date':body.get('notice_date'),
            'source_limitation':'Vendor supplies issuer announcement text and ingestion time; exchange publication-time independence unverified.'},None


def verified_opening_resume(config, day, as_of):
    """Return the dated, available notice evidence, including for legacy plans."""
    notice=config.get('session_notice') or (config.get('intraday_observer') or {}).get('session_notice') or {}
    proof=notice.get('evidence') if notice.get('status')=='verified' else None
    if (not proof or notice.get('symbol')!=config.get('symbol')
            or proof.get('verified_session_date')!=str(day)
            or proof.get('verified_session_start')!='10:30' or not proof.get('verified_session_source')):
        return None
    try:
        published=datetime.fromisoformat(proof['published_at'])
        collected=datetime.fromisoformat(proof['collected_at'])
        return proof if published<=collected<=as_of else None
    except (KeyError,TypeError,ValueError):
        return None


def _notice_content(fetch, identifier, attempt, *, fund_only):
    # Both endpoints publish Eastmoney's text. A mismatch or a cancellation
    # is conclusive evidence, never a reason to try a second interpretation.
    templates = (FUND_TEXT_URL,) if fund_only else (TEXT_URL, FUND_TEXT_URL)
    for template in templates:
        url = template.format(identifier=identifier)
        attempt['text_source_url'] = url
        try:
            payload = fetch(url)
            if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
                raise ValueError('invalid_notice_response')
            return payload
        except Exception as exc:
            if template == FUND_TEXT_URL:
                raise
            attempt['primary_error'] = type(exc).__name__


def fetch_session_notice(symbol,target,now,fetch_json=None,*,confirm_issuer=None):
    if symbol not in SYMBOLS:raise ValueError('unsupported_fund_symbol')
    target=date.fromisoformat(target) if isinstance(target,str) else target
    if now.tzinfo is None:raise ValueError('collection_time_timezone_required')
    now=now.astimezone(CN)
    if target<now.date():raise ValueError('historical_publication_availability_cannot_be_reconstructed_live')
    fetch=fetch_json or read_json
    def finish(result):
        if fetch_json is None:
            collected=datetime.now(CN).isoformat()
            result['collection_started_at']=result['collected_at']
            result['collected_at']=collected
            if result.get('evidence'):
                result['evidence']['collection_started_at']=result['evidence']['collected_at']
                result['evidence']['collected_at']=collected
        return result
    url=LIST_URL.format(code=symbol[2:])
    result={'version':VERSION,'symbol':symbol,'target_date':str(target),'collected_at':now.isoformat(),
            'status':'unavailable','evidence':None,'attempts':[],'list_url':url,
            'coverage':'Latest ten fund notices, at most two requests per candidate. Absence is not regular-session confirmation.'}
    try:
        listing=fetch(url)
        rows=listing.get('Data')
        if not isinstance(rows,list):raise ValueError('invalid_notice_list')
        result['list_sha256']=content_hash(listing)
    except Exception as error:
        result['error']=type(error).__name__;return finish(result)
    proofs=[];conflicts=[]
    fund_only = False
    for row in rows[:10]:
        if row.get('FUNDCODE')!=symbol[2:]:continue
        if '停牌' not in str(row.get('TITLE','')) and '停复牌' not in str(row.get('TITLE','')):continue
        identifier=str(row.get('ID',''))
        if not re.fullmatch(r'AN\d{10,30}',identifier):continue
        attempt={'announcement_id':identifier}
        try:
            payload=_notice_content(fetch,identifier,attempt,fund_only=fund_only)
            # Avoid repeating a failed stock request for every older notice.
            fund_only = fund_only or 'primary_error' in attempt
            attempt['payload_sha256']=content_hash(payload)
            proof,reason=extract_evidence(symbol,target,now,payload,identifier,confirm_issuer=confirm_issuer)
            attempt['status']='verified' if proof else 'rejected'
            if reason:attempt['reason']=reason
            if reason=='session_notice_cancelled_or_corrected':conflicts.append(identifier)
            if proof:
                proof['text_source_url']=attempt['text_source_url']
                proofs.append(proof)
        except Exception as error:
            attempt.update(status='unavailable',error=type(error).__name__)
        result['attempts'].append(attempt)
        if attempt['status'] == 'unavailable' and ('primary_error' in attempt or fund_only):
            break
    if conflicts:
        result.update(status='conflicting_evidence',conflicting_announcement_ids=conflicts)
    elif proofs:
        proofs.sort(key=lambda item:item['published_at'],reverse=True)
        result.update(status='verified',evidence=proofs[0])
    elif any(row['status']=='unavailable' for row in result['attempts']):result['status']='unavailable'
    else:result['status']='no_matching_evidence'
    return finish(result)
