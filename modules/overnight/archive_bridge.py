"""Copy only missing daily sessions from the validated archive into the local market database.

Never creates minute coverage, universe metadata or synthetic price records.
Call under the overnight worker lock, outside HTTP handlers.
"""
from datetime import date
import csv
import gzip
import math
import sqlite3

from . import latest_universe


def daily_window(root, code, wanted):
    """Read unadjusted daily bars for the requested sessions only."""
    rows = {}
    for year in sorted({day[:4] for day in wanted}):
        path = root / 'd' / code / (year + '.csv.gz')
        if not path.is_file():
            continue
        with gzip.open(path, 'rt', encoding='utf-8', newline='') as handle:
            reader = csv.reader(handle)
            fields = next(reader)
            date_index = fields.index('date')
            for values in reader:
                if len(values) <= date_index or values[date_index] not in wanted:
                    continue
                row = dict(zip(fields, values))
                if row.get('code') != code or row.get('adjustflag') != '3':
                    raise ValueError('wrong symbol or adjustment')
                if row['date'] in rows:
                    raise ValueError('duplicate bars')
                rows[row['date']] = row
    return rows


def sync_daily_history(conn, day, root=None, now=None):
    day = date.fromisoformat(day).isoformat()
    root = latest_universe.root_path(root)
    pool, stocks = latest_universe.load(root, now)
    result = {'status':'data_unavailable', 'source':'market_history_archive',
              'synced_days':[], 'daily_rows':0}
    if not pool['available']:
        return {**result, 'reason':pool['reason']}
    try:
        with sqlite3.connect((root/'manifest.sqlite').resolve().as_uri()+'?mode=ro', uri=True) as manifest:
            days = [r[0] for r in manifest.execute('SELECT date FROM calendar WHERE date<=? AND is_trading_day=1 ORDER BY date DESC LIMIT 21', (day,))]
    except (OSError, sqlite3.Error):
        return {**result, 'reason':'历史归档日历暂不可读'}
    existing = {r[0] for r in conn.execute('SELECT day FROM sessions WHERE daily_complete=1')}
    wanted = set(days) - existing
    if not wanted:
        return {**result, 'status':'up_to_date'}
    rows = {d:[] for d in wanted}
    invalid = set()
    for stock in stocks:
        dates = {d for d in wanted if not stock['ipo_date'] or stock['ipo_date'] <= d}
        if not dates:
            continue
        try:
            found = daily_window(root, stock['code'], dates)
        except (OSError, ValueError, KeyError):
            invalid.update(dates)
            continue
        for d in dates:
            try:
                row = found[d]
                values = tuple(float(row[k]) for k in ('close','volume','amount'))
                if row.get('tradestatus') not in {'0','1'} or not all(math.isfinite(v) and v>=0 for v in values):
                    raise ValueError('invalid daily record')
                rows[d].append((d,stock['code'][3:],*values))
            except (KeyError, ValueError, TypeError, OverflowError):
                invalid.add(d)
    with conn:
        for d in sorted(wanted-invalid):
            if not rows[d]:
                continue
            conn.executemany('INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?)',rows[d])
            conn.execute('INSERT INTO sessions(day,daily_complete) VALUES (?,1) ON CONFLICT(day) DO UPDATE SET daily_complete=1',(d,))
            result['synced_days'].append(d)
            result['daily_rows'] += len(rows[d])
    return {**result, 'status':'partial' if invalid else 'ok', 'incomplete_days':sorted(invalid)}


def daily_coverage(day, root, stocks):
    """Fast read-only coverage diagnostics from validated partition metadata."""
    root=latest_universe.root_path(root)
    try:
        with sqlite3.connect((root/'manifest.sqlite').resolve().as_uri()+'?mode=ro',uri=True) as manifest:
            days=[r[0] for r in manifest.execute('SELECT date FROM calendar WHERE date<? AND is_trading_day=1 ORDER BY date DESC LIMIT 20',(day,))]
            if len(days)!=20:return None
            years={int(d[:4]) for d in days};valid={}
            for code,year,start,end in manifest.execute("SELECT code,year,min_key,max_key FROM partitions WHERE frequency='d' AND status='complete'"):
                if year in years:valid[code,year]=(start,end)
        covered=0
        for d in days:
            eligible=[s for s in stocks if not s['ipo_date'] or s['ipo_date']<=d]
            if eligible and all((s['code'],int(d[:4])) in valid and
                    valid[s['code'],int(d[:4])][0]<=d<=valid[s['code'],int(d[:4])][1] for s in eligible):covered+=1
        return {'covered':covered,'days':days,'source':'market_history_archive'}
    except (OSError,sqlite3.Error,TypeError):return None
