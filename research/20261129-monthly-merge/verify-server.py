from pathlib import Path
from decimal import Decimal
from collections import Counter
import hashlib,json,sqlite3,sys
sys.path.insert(0,'/opt/ai-invest-market-history')
from tools import ashare_history as h
from tools.stock_universe import is_current_mainboard
from datetime import date,datetime
root=Path('/var/lib/ai-invest-market-history');backup=Path('/opt/ai-invest-market-history/backups/20261129-monthly-merge/data')
db=sqlite3.connect('file:'+str(root/'manifest.sqlite')+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
stocks=list(db.execute('select * from securities'));meta=dict(db.execute('select key,value from meta'));stamp=meta.get('stock_snapshot_at');latest=max(str(s['updated_at'])[:10] for s in stocks)
codes={s['code'] for s in stocks if (s['updated_at']==stamp if stamp else str(s['updated_at'])[:10]==latest) and is_current_mainboard(s['code'],s['name'],s['type'],s['status'],s['ipo_date'],s['out_date'],date.today().isoformat())}
counts=Counter();duplicates=[]
for record in db.execute("select * from partitions where frequency='m' and year>=2020"):
 if record['code'] not in codes:continue
 counts[record['status']]+=1
 p=h.partition_path(root,'m',record['code'],record['year'])
 if p.exists():
  rows=h.read_partition_rows(p)
  if len({r['date'][:7] for r in rows})!=len(rows):duplicates.append([record['code'],record['year']])
prices=[];passed=0;changed=0
for old_path in backup.rglob('*.csv.gz'):
 relative=old_path.relative_to(backup);saved=h.read_partition_rows(root/relative);old=h.read_partition_rows(old_path);changed+=1
 expected={}
 for r in old:
  month=r['date'][:7]
  if month not in expected or r['date']>expected[month]['date']:expected[month]=r
 assert saved==sorted(expected.values(),key=lambda r:r['date']),'saved bar differs from latest original snapshot'
 final=saved[-1];code=final['code'];year=int(final['date'][:4]);daily=h.read_partition_rows(h.partition_path(root,'d',code,year));part=[r for r in daily if r['date'][:7]==final['date'][:7] and r['date']<=final['date']];valid=[r for r in part if r.get('tradestatus','1')=='1' and Decimal(r.get('close') or '0')>0]
 if not valid:continue
 expected_fields={'open':Decimal(valid[0]['open']),'high':max(Decimal(r['high']) for r in valid),'low':min(Decimal(r['low']) for r in valid),'close':Decimal(valid[-1]['close']),'volume':sum(Decimal(r['volume']) for r in part),'amount':sum(Decimal(r['amount']) for r in part)}
 bad=[k for k,v in expected_fields.items() if Decimal(final[k]).quantize(Decimal('.0001'))!=v.quantize(Decimal('.0001'))]
 if bad:prices.append({'code':code,'date':final['date'],'fields':bad})
 else:passed+=1
print(json.dumps({'verified_at':datetime.now().isoformat(),'monthly_active_status_counts':dict(counts),'duplicate_month_partitions':duplicates,'backed_up_partitions_verified_unchanged_latest_bars':changed,'last_month_ohlcva_daily_checks_passed':passed,'last_month_ohlcva_daily_mismatches':prices,'request_budget':json.loads((root/'baostock-request-budget.json').read_text())},ensure_ascii=False,indent=2))
assert not duplicates and not prices
