"""Official SW effective-date industry history, with explicit publication limits.

The production reader uses only stdlib. Optional XLS conversion uses xlrd; an
optional system-CA downloader uses truststore without disabling TLS validation.
An effective date is not evidence that this downloaded snapshot was published
on that historical date. Sector names are never guessed from another taxonomy.
"""
from bisect import bisect_right
from collections.abc import Mapping
from datetime import date, datetime, timezone, timedelta
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

SOURCE_URL = 'https://www.swsresearch.com/swindex/pdf/SwClass2021/StockClassifyUse_stock.xls'
SCHEMA_VERSION = 1
AVAILABILITY_NOTE = ('按官方计入日期回溯分类；更新日期的发布/修订语义未经核验。'
                     '该快照不证明历史交易日当时已可获取这些分类，非严格时点发布快照。')
MAX_BYTES = 10_000_000


class IndustryHistoryError(ValueError):
    pass


def _six(value, label):
    if isinstance(value, bool):
        raise IndustryHistoryError(label + ' cannot be boolean')
    if isinstance(value, (int, float)):
        if not 0 <= value <= 999999 or int(value) != value:
            raise IndustryHistoryError('invalid ' + label)
        value = str(int(value))
    value = str(value).strip()
    if not re.fullmatch(r'[0-9]{1,6}', value):
        raise IndustryHistoryError('invalid ' + label)
    return value.zfill(6)


def normalize_code(value):
    text = str(value).strip()
    match = re.fullmatch(r'(sh|sz|bj)\.([0-9]{6})', text, re.I)
    if match:
        market, text = match.group(1).lower(), match.group(2)
    else:
        match = re.fullmatch(r'([0-9]{6})\.(SH|SZ|BJ|XSHG|XSHE)', text, re.I)
        if match:
            text, market = match.group(1), match.group(2).lower()
            market = {'xshg':'sh', 'xshe':'sz'}.get(market, market)
        else:
            return _six(value, 'stock code')
    prefixes = {'sh':('6','9'), 'sz':('0','2','3'), 'bj':('4','8','9')}
    if not text.startswith(prefixes[market]):
        raise IndustryHistoryError('stock code/exchange mismatch')
    return text


def _date(value):
    if isinstance(value, datetime):
        if value.time().isoformat() != '00:00:00':
            raise IndustryHistoryError('effective date contains intraday time')
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    value = str(value).strip()
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise IndustryHistoryError('invalid effective date: ' + value) from exc
    if parsed.isoformat() != value:
        raise IndustryHistoryError('effective date must be YYYY-MM-DD')
    return value


def _timestamp(value):
    if isinstance(value, datetime):
        return value.isoformat()
    try:
        return datetime.fromisoformat(str(value)).isoformat()
    except (TypeError, ValueError) as exc:
        raise IndustryHistoryError('invalid source update timestamp') from exc


def normalize_records(records, provenance):
    """Create a canonical JSON document; conflicting same-date assignments fail."""
    source_url = provenance.get('source_url', provenance.get('url'))
    parsed = urlsplit(str(source_url))
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise IndustryHistoryError('source must be a credential-free HTTPS URL')
    sha = str(provenance.get('source_sha256', provenance.get('sha256', ''))).lower()
    if not re.fullmatch(r'[0-9a-f]{64}', sha):
        raise IndustryHistoryError('source SHA-256 missing or invalid')
    try:
        downloaded = datetime.fromisoformat(str(provenance['downloaded_at']))
    except (KeyError, ValueError) as exc:
        raise IndustryHistoryError('download timestamp missing or invalid') from exc
    if downloaded.utcoffset() is None:
        raise IndustryHistoryError('download timestamp must include timezone')
    grouped = {}
    warnings = []
    duplicates = 0
    update_after = update_before = future_effective = 0
    for item in records:
        code = normalize_code(item['code'])
        effective = item.get('effective_at', item['since'])
        if isinstance(effective, datetime) or 'T' in str(effective) or ' ' in str(effective):
            effective_at = _timestamp(effective)
            parsed_effective = datetime.fromisoformat(effective_at)
            if parsed_effective.utcoffset() is not None:
                raise IndustryHistoryError('source effective timestamp must retain its naive local-clock form')
            since = parsed_effective.date().isoformat()
            if 'effective_at' in item and _date(item['since']) != since:
                raise IndustryHistoryError('effective_at date disagrees with since')
        else:
            since = _date(effective)
            effective_at = since + 'T00:00:00'
        industry = _six(item['industry_code'], 'industry code')
        if industry.startswith('00'):
            raise IndustryHistoryError('empty industry code')
        updated = _timestamp(item['source_update'])
        row = {'code':code, 'since':since, 'industry_code':industry,
               'source_update':updated, 'effective_at':effective_at}
        key = (code,since)
        if key in grouped:
            if grouped[key] != row:
                raise IndustryHistoryError(f'conflicting effective-date records: {code}/{since}')
            duplicates += 1
            continue
        grouped[key] = row
        update_day = datetime.fromisoformat(updated).date().isoformat()
        update_after += update_day > since
        update_before += update_day < since
        future_effective += since > downloaded.date().isoformat()
    if not grouped:
        raise IndustryHistoryError('industry history is empty')
    if duplicates:
        warnings.append({'kind':'identical_duplicates_removed','count':duplicates})
    if update_after:
        warnings.append({'kind':'source_update_after_effective_date','count':update_after,
                         'note':'不能据此确定是修订、补录还是发布日期；不得将计入日当作已知日。'})
    if update_before:
        warnings.append({'kind':'source_update_before_effective_date','count':update_before,
                         'note':'可能是预告的生效日，不自动丢弃；只有since<=查询日才应用。'})
    if future_effective:
        warnings.append({'kind':'future_effective_records','count':future_effective})
    rows = sorted(grouped.values(), key=lambda r:(r['code'],r['since']))
    return {'schema_version':SCHEMA_VERSION, 'classification':'申万官方行业代码历史',
            'source_url':source_url, 'source_sha256':sha,
            'downloaded_at':downloaded.isoformat(),
            'publication_timing_verified':False, 'availability_note':AVAILABILITY_NOTE,
            'warnings':warnings + ([{'kind':'intraday_effective_timestamps',
                'count':sum(r['effective_at'][11:]!='00:00:00' for r in rows),
                'note':'保留源计入时分，按本地时钟与查询cutoff_time比较；其时区/业务语义未经另行核验。'}]
                if any(r['effective_at'][11:]!='00:00:00' for r in rows) else []), 'rows':rows,
            'stats':{'rows':len(rows),'stocks':len({r['code'] for r in rows}),
                     'l1_codes':len({r['industry_code'][:2] for r in rows}),
                     'first_effective':min(r['since'] for r in rows),
                     'last_effective':max(r['since'] for r in rows)}}


class IndustryHistory(Mapping):
    def __init__(self, document):
        if not isinstance(document, Mapping):
            raise IndustryHistoryError('industry history must be a JSON object')
        if document.get('schema_version') != SCHEMA_VERSION:
            raise IndustryHistoryError('unsupported industry history schema')
        if document.get('publication_timing_verified') is not False:
            raise IndustryHistoryError('publication verification cannot be inferred from this format')
        normalized = normalize_records(document['rows'], document)
        self.metadata = {k:v for k,v in normalized.items() if k!='rows'}
        # Preserve revision disclosures added by the offline converter.
        if document.get('snapshot_changes'):
            self.metadata['snapshot_changes'] = document['snapshot_changes']
        self._rows = {}
        for row in normalized['rows']:
            self._rows.setdefault(row['code'],[]).append(row)
        self._dates = {code:[r['since'] for r in rows] for code,rows in self._rows.items()}

    def __len__(self):
        return len(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __getitem__(self, code):
        return tuple(dict(r) for r in self._rows[normalize_code(code)])

    def as_of(self, code, day, *, strict_publication=False, cutoff_time='14:50:00'):
        code = normalize_code(code)
        day = _date(day)
        rows = self._rows.get(code)
        if not rows:
            return None
        try:
            cutoff = datetime.fromisoformat(day+'T'+cutoff_time)
            if cutoff.tzinfo is not None:
                raise ValueError('timezone is not supported')
        except (ValueError, TypeError) as exc:
            raise IndustryHistoryError('invalid local cutoff_time') from exc
        index = bisect_right(self._dates[code],day)-1
        while index >= 0 and datetime.fromisoformat(rows[index]['effective_at']) > cutoff:
            index -= 1
        if index<0:
            return None
        observed = datetime.fromisoformat(self.metadata['downloaded_at'])
        retrospective = cutoff.replace(tzinfo=timezone(timedelta(hours=8))) < observed
        if strict_publication and retrospective:
            return None
        row = rows[index]
        industry = row['industry_code']
        return {**row, 'as_of':day, 'l1_code':industry[:2]+'0000',
                'l2_code':industry[:4]+'00', 'source':self.metadata['source_url'],
                'source_sha256':self.metadata['source_sha256'],
                'snapshot_downloaded_at':self.metadata['downloaded_at'],
                'publication_timing_verified':False, 'retrospective':retrospective,
                'availability_note':AVAILABILITY_NOTE}


def load(path):
    """Load validated JSON with stdlib only. Missing/invalid inputs fail closed."""
    try:
        document = json.loads(Path(path).read_text(encoding='utf-8'))
        return IndustryHistory(document)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise IndustryHistoryError('industry history unavailable: '+str(exc)) from exc


def as_of(history, code, day, *, strict_publication=False, cutoff_time='14:50:00'):
    return history.as_of(code,day,strict_publication=strict_publication,cutoff_time=cutoff_time)


def convert_xls(path, output, *, provenance):
    """Offline XLS -> JSON; xlrd is needed only while converting this source."""
    raw = Path(path).read_bytes()
    expected = provenance.get('sha256',provenance.get('source_sha256'))
    if hashlib.sha256(raw).hexdigest() != expected:
        raise IndustryHistoryError('XLS hash does not match download provenance')
    try:
        import xlrd
    except ImportError as exc:
        raise IndustryHistoryError('offline XLS conversion requires xlrd; production JSON reads do not') from exc
    book = xlrd.open_workbook(file_contents=raw)
    sheet = book.sheet_by_index(0)
    fields = [str(v).strip() for v in sheet.row_values(0)]
    required = ('股票代码','计入日期','行业代码','更新日期')
    if any(field not in fields for field in required):
        raise IndustryHistoryError('official XLS columns changed: '+repr(fields))
    positions = {field:fields.index(field) for field in required}
    records=[]
    for index in range(1,sheet.nrows):
        values=sheet.row_values(index)
        if not any(str(v).strip() for v in values):
            continue
        def at(field):
            column=positions[field];cell=sheet.cell(index,column)
            if cell.ctype==xlrd.XL_CELL_DATE:
                return xlrd.xldate_as_datetime(cell.value,book.datemode)
            return cell.value
        records.append({'code':at('股票代码'),'since':at('计入日期'),
                        'industry_code':at('行业代码'),'source_update':at('更新日期')})
    document=normalize_records(records,provenance)
    output=Path(output);output.parent.mkdir(parents=True,exist_ok=True)
    if output.exists():
        previous=json.loads(output.read_text(encoding='utf-8'))
        IndustryHistory(previous)
        old={(r['code'],r['since']):r for r in previous['rows']}
        new={(r['code'],r['since']):r for r in document['rows']}
        changed=[{'code':k[0],'since':k[1],'before':old[k],'after':new[k]}
                 for k in sorted(old.keys()&new.keys()) if old[k]!=new[k]]
        removed=[old[k] for k in sorted(old.keys()-new.keys())]
        if changed or removed:
            before_bytes=output.read_bytes()
            archived=output.with_name(output.stem+'.previous-'+hashlib.sha256(before_bytes).hexdigest()[:12]+'.json')
            if not archived.exists():archived.write_bytes(before_bytes)
            document['snapshot_changes']={'previous_source_sha256':previous['source_sha256'],
                'archived_previous':archived.name,'changed':changed,'removed':removed,
                'note':'上游快照发生变更；这些历史修订不证明当时已知。'}
            if previous.get('snapshot_changes'):
                document['snapshot_changes']['previous_change_disclosure'] = previous['snapshot_changes']
        elif previous.get('snapshot_changes'):
            document['snapshot_changes'] = previous['snapshot_changes']
    temp=output.with_suffix(output.suffix+'.tmp')
    temp.write_text(json.dumps(document,ensure_ascii=False,indent=2),encoding='utf-8')
    temp.replace(output)
    return document


def download(directory, *, system_ca=False, timeout=30):
    """Fetch the official XLS with verified TLS and retain raw SHA + timestamp."""
    context=ssl.create_default_context(cafile=os.getenv('AI_INVEST_INDUSTRY_CA_FILE'))
    if system_ca:
        try:
            import truststore
        except ImportError as exc:
            raise IndustryHistoryError('system CA mode needs optional truststore') from exc
        context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        with urlopen(Request(SOURCE_URL,headers={'User-Agent':'Mozilla/5.0'}),
                     timeout=timeout,context=context) as response:
            raw=response.read(MAX_BYTES+1)
    except OSError as exc:
        raise IndustryHistoryError('official download failed with certificate validation enabled: '+str(exc)) from exc
    if len(raw)>MAX_BYTES or not raw.startswith(bytes.fromhex('D0CF11E0A1B11AE1')):
        raise IndustryHistoryError('official response is not a bounded XLS workbook')
    sha=hashlib.sha256(raw).hexdigest();directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    path=directory/('StockClassifyUse_stock.'+sha[:12]+'.xls')
    if not path.exists():path.write_bytes(raw)
    metadata={'url':SOURCE_URL,'downloaded_at':datetime.now(timezone.utc).isoformat(),
              'sha256':sha,'bytes':len(raw),'tls':'system_ca_verified' if system_ca else 'default_ca_verified'}
    sidecar=path.with_suffix('.download.json');sidecar.write_text(json.dumps(metadata,indent=2),encoding='utf-8')
    return path,sidecar


def main():
    parser=argparse.ArgumentParser(description=__doc__);commands=parser.add_subparsers(dest='command',required=True)
    fetch=commands.add_parser('download');fetch.add_argument('--directory',type=Path,required=True);fetch.add_argument('--system-ca',action='store_true')
    convert=commands.add_parser('convert');convert.add_argument('xls',type=Path);convert.add_argument('--output',type=Path,required=True);convert.add_argument('--provenance',type=Path,required=True)
    query=commands.add_parser('as-of');query.add_argument('json',type=Path);query.add_argument('--code',required=True);query.add_argument('--day',required=True);query.add_argument('--strict-publication',action='store_true')
    args=parser.parse_args()
    if args.command=='download':
        raw,meta=download(args.directory,system_ca=args.system_ca);result={'xls':str(raw),'provenance':str(meta)}
    elif args.command=='convert':
        document=convert_xls(args.xls,args.output,provenance=json.loads(args.provenance.read_text()));result={'output':str(args.output),**document['stats'],'warnings':document['warnings']}
    else:
        result=load(args.json).as_of(args.code,args.day,strict_publication=args.strict_publication)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
