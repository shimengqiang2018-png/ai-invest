"""Import real recent minute observations without claiming full-market coverage.

Whole stock-days retain a single provider. Missing amounts remain NULL and no
session completeness/universe flags are promoted by this observation bridge.
"""
from datetime import datetime
import hashlib,json,sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo
from . import latest_universe

CN=ZoneInfo('Asia/Shanghai')
SOURCES=('tencent','eastmoney','sina')


def initialize(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS minute_archive_import (
      day TEXT,code TEXT,source TEXT,content_hash TEXT,rows INT,amount_rows INT,
      cutoff_complete INT,full_complete INT,path TEXT,updated_at TEXT,
      PRIMARY KEY(day,code)) WITHOUT ROWID''')


def _assess(document, source, code, day, *, current_member=False):
    from .collect_one import validate_bar, marks
    verified = document.get('eligibility_verified') is True
    if (current_member and source=='tencent' and 'eligibility_verified' not in document
            and document.get('historical_tradability_verified') is False
            and document.get('complete_for_original_strategy') is False):
        # Legacy primary archives predate the explicit current-name flag.
        # Current membership was checked by the caller; no PIT claim is made.
        quoted=datetime.fromisoformat(document['quote_at'])
        fetched=datetime.fromisoformat(document['fetched_at'])
        verified=quoted.utcoffset() is not None and fetched.utcoffset() is not None and fetched>=quoted and quoted.date().isoformat()>=day
    if (document.get('source')!=source or document.get('code')!=code
            or document.get('day')!=day or document.get('period')!=1
            or document.get('adjustment')!='raw' or document.get('volume_unit')!='share'
            or document.get('amount_unit')!='CNY' or not verified):
        raise ValueError('unverified minute archive identity/units')
    rows=[];labels=[]
    for bar in document['bars']:
        validate_bar(bar,source)
        if bar['day']!=day:raise ValueError('wrong minute date')
        if bar.get('amount') is not None and ((bar['volume']>0 and bar['amount']<=0) or (bar['volume']==0 and bar['amount']!=0)):
            raise ValueError('minute volume/amount conflict')
        labels.append(bar['time'])
        rows.append(data_row(day,code[3:],bar))
    if not rows or labels!=sorted(set(labels)):raise ValueError('duplicate or unsorted minute records')
    expected=set(marks());actual=set(labels)
    cutoff={t for t in expected if t<='14:50'}
    known={bar['time'] for bar in document['bars'] if bar.get('amount') is not None}
    continuous=actual-{'09:30'}
    full=int(continuous==expected and actual<=known)
    complete=int(cutoff<=actual and {t for t in actual if t<='14:50'}<=known)
    count=sum(bar.get('amount') is not None for bar in document['bars'])
    digest=hashlib.sha256(json.dumps(rows,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    return rows,digest,count,complete,full


def data_row(day,code,bar):
    from .data import _validated_minute
    return _validated_minute(day,[code,bar['time'],*(bar[k] for k in ('open','high','low','close','volume')),bar.get('amount')])


def sync_recent(conn, directory=None, root=None, now=None):
    now=now or datetime.now(CN);directory=Path(directory or '/var/lib/ai-invest-intraday/recent-one')
    root=latest_universe.root_path(root);pool,stocks=latest_universe.load(root,now)
    result={'status':'data_unavailable','imported_rows':0,'imported_stock_days':0,'unchanged_stock_days':0,'rejected_files':0,'skipped_unverified':0}
    if not pool['available']:return {**result,'reason':pool['reason']}
    try:
        with sqlite3.connect((root/'manifest.sqlite').resolve().as_uri()+'?mode=ro',uri=True) as manifest:
            wanted={r[0] for r in manifest.execute('SELECT date FROM calendar WHERE date<=? AND is_trading_day=1 ORDER BY date DESC LIMIT 21',(now.date().isoformat(),))}
    except (OSError,sqlite3.Error):return {**result,'reason':'分钟导入缺少归档交易日历'}
    initialize(conn);conn.commit()
    allowed={s['code']:s for s in stocks};completed={r[0] for r in conn.execute('SELECT day FROM sessions WHERE minute_complete=1')}
    # At most three provider files for one stock-day are held at a time.
    bases={s:directory if s=='tencent' else directory/'providers'/s for s in SOURCES}
    for day in sorted(wanted):
        if day in completed:continue
        codes={f.stem for base in bases.values() for f in (base/'bars'/day).glob('*.json')}
        for code in sorted(codes):
            if code not in allowed or (allowed[code]['ipo_date'] and allowed[code]['ipo_date']>day):continue
            choices=[]
            for source,base in bases.items():
                path=base/'bars'/day/(code+'.json')
                if not path.exists():continue
                try:
                    document=json.loads(path.read_text());rows,digest,count,cutoff,full=_assess(document,source,code,day,current_member=True)
                    choices.append(((full,cutoff,len(rows),count),source,rows,digest,count,cutoff,full,str(path)))
                except (OSError,ValueError,KeyError,TypeError,ArithmeticError):result['rejected_files']+=1
            if not choices:continue
            _,source,rows,digest,count,cutoff,full,path=max(choices,key=lambda r:r[0])
            old=conn.execute('SELECT source,content_hash,rows,amount_rows,cutoff_complete,full_complete FROM minute_archive_import WHERE day=? AND code=?',(day,code[3:])).fetchone()
            if old and old[1]==digest:
                result['unchanged_stock_days']+=1;continue
            if old and (full,cutoff,len(rows),count)<(old[5],old[4],old[2],old[3]):continue
            if old and source!=old[0] and (full,cutoff,len(rows),count)==(old[5],old[4],old[2],old[3]):continue
            if old and source!=old[0]:
                existing={r[0] for r in conn.execute('SELECT time FROM minute WHERE day=? AND code=?',(day,code[3:]))}
                if not existing<={r[2] for r in rows} and not full:continue
            # An authoritative importer may own this partition; never overwrite it.
            if not old and conn.execute('SELECT 1 FROM minute WHERE day=? AND code=? LIMIT 1',(day,code[3:])).fetchone():
                result['skipped_unverified']+=1;continue
            with conn:
                conn.execute('INSERT OR IGNORE INTO sessions(day) VALUES (?)',(day,))
                conn.execute('DELETE FROM minute WHERE day=? AND code=?',(day,code[3:]))
                conn.executemany('INSERT INTO minute VALUES (?,?,?,?,?,?,?,?,?)',rows)
                conn.execute('INSERT OR REPLACE INTO minute_source VALUES (?,?,?)',(day,code[3:],source))
                conn.execute('DELETE FROM cutoff_totals WHERE day=? AND code=?',(day,code[3:]))
                conn.execute('INSERT OR REPLACE INTO minute_archive_import VALUES (?,?,?,?,?,?,?,?,?,?)',(day,code[3:],source,digest,len(rows),count,cutoff,full,path,now.isoformat()))
            result['imported_stock_days']+=1;result['imported_rows']+=len(rows)
    return {**result,'status':'partial' if result['rejected_files'] else 'ok'}


def coverage(conn, day):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='minute_archive_import'").fetchone():
        return {'stock_days':0,'rows':0,'amount_rows':0,'stocks':0,'cutoff_complete_stock_days':0,'full_complete_stock_days':0}
    row=conn.execute('''SELECT COUNT(*),COALESCE(SUM(rows),0),COALESCE(SUM(amount_rows),0),COUNT(DISTINCT code),
        COALESCE(SUM(cutoff_complete),0),COALESCE(SUM(full_complete),0),MIN(day),MAX(day)
        FROM minute_archive_import WHERE day<=?''',(day,)).fetchone()
    return dict(zip(('stock_days','rows','amount_rows','stocks','cutoff_complete_stock_days','full_complete_stock_days','first_day','last_day'),row))
