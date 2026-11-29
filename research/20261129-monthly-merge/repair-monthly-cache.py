"""One-off offline repair; archive originals before replacing duplicate months."""
import argparse,hashlib,json,os,shutil,sqlite3,stat,sys
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, '/opt/ai-invest-market-history')
from tools import ashare_history as h
from tools.baostock_access import collector_lease
from tools.market_history_sources import merge_rows
from tools.stock_universe import is_current_mainboard


def repair(root, backup, apply=False):
    root=Path(root).resolve();backup=Path(backup).resolve()
    with collector_lease(root),h.file_lock(root):
        dl=h.Downloader(root,api=None,start='2020-01-01',end=date.today().isoformat(),log=lambda *a:None)
        try:
            db=dl.manifest.conn
            end=db.execute('SELECT max(date) FROM calendar WHERE is_trading_day=1 AND date<=?',(date.today().isoformat(),)).fetchone()[0]
            assert end,'cached trading calendar required'
            dl.end=date.fromisoformat(end)
            securities=dl.manifest.load_securities();snapshot=dl.manifest.get_meta('stock_snapshot_at')
            latest=max((str(s['updated_at'] or '')[:10] for s in securities),default='')
            active={s['code']:s for s in securities
                    if (s['updated_at']==snapshot if snapshot else str(s['updated_at'] or '')[:10]==latest)
                    and is_current_mainboard(s['code'],s['name'],s['type'],s['status'],s['ipo_date'],s['out_date'],date.today().isoformat())}
            records=list(db.execute("SELECT * FROM partitions WHERE frequency='m' AND year>=2020"))
            def unaffected_digest():
                return hashlib.sha256(json.dumps([tuple(r) for r in db.execute("SELECT * FROM partitions WHERE frequency!='m' ORDER BY frequency,code,year")],default=str).encode()).hexdigest()
            before=unaffected_digest();counts=Counter();details=[]
            if apply:
                backup.mkdir(parents=True,exist_ok=False)
                with sqlite3.connect(str(backup/'manifest-before.sqlite')) as out:db.backup(out)
            for record in records:
                code,year=record['code'],int(record['year'])
                if code not in active:continue
                path=h.partition_path(root,'m',code,year)
                if not path.exists():continue
                rows=h.read_partition_rows(path);counts['scanned']+=1
                h.verify_raw_adjustflag(rows,str(path))
                old={(r['date'],):r for r in rows};new=merge_rows(old,{},'m')
                if len(new)==len(rows):continue
                assert all(new[(r['date'],)]==r for r in new.values())
                assert all(r['code']==code and date.fromisoformat(r['date']).year==year for r in rows)
                task=dl._task_for(active[code],'m',year)
                assert task and not task['expected_empty_reason']
                counts['affected']+=1;counts['removed_rows']+=len(rows)-len(new)
                expected,observed,gaps,note=dl._coverage(task,new)
                if apply:
                    target=backup/path.relative_to(root);target.parent.mkdir(parents=True,exist_ok=True)
                    original=path.stat()
                    shutil.copy2(path,target)
                    status=dl._store(task,new)
                    os.chmod(path,stat.S_IMODE(original.st_mode))
                    if os.geteuid()==0:os.chown(path,original.st_uid,original.st_gid)
                    saved=h.read_partition_rows(path)
                    assert saved==[new[k] for k in sorted(new)]
                    counts['after_'+status]+=1
                details.append(dict(code=code,year=year,old_rows=len(rows),new_rows=len(new),expected=expected,gaps=gaps))
            assert before==unaffected_digest(),'non-monthly manifest unexpectedly changed'
            return dict(apply=apply,latest_trading_day=end,counts=dict(counts),non_monthly_manifest_unchanged=True,details=details)
        finally:dl.close()


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',required=True);p.add_argument('--backup',required=True);p.add_argument('--apply',action='store_true');a=p.parse_args()
    print(json.dumps(repair(a.root,a.backup,a.apply),ensure_ascii=False,indent=2))
