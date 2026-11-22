"""Preview or apply year-boundary retention for canonical market-history partitions.

Only d/w/m/15/5 yearly gzip files and matching partition/source-attempt metadata
are affected. Stock listing dates, calendars, trading accounts and reports stay intact.
"""
from datetime import date
import argparse,json,re,shutil,sqlite3,tempfile
from pathlib import Path

try:
    from . import ashare_history as history
except ImportError:
    import ashare_history as history


def inventory(root,before='2020-01-01'):
    """只读盘点：列出 before 年（不含）之前的 d/w/m/15/5 年度文件与 manifest 分区数。

    只接受 1 月 1 日作为截止点，避免出现「半年度」这种无法解释的保留边界；
    同时校验每个文件解析后仍位于 root 之内，防止符号链接逃逸。
    """
    root=Path(root).resolve();cutoff=date.fromisoformat(before)
    if (cutoff.month,cutoff.day)!=(1,1):raise ValueError('retention cutoff must be a year boundary')
    files=[]
    for frequency in history.FREQ_ORDER:
        for path in (root/frequency).glob('*/*.csv.gz'):
            if not re.fullmatch(r'\d{4}\.csv\.gz',path.name) or int(path.name[:4])>=cutoff.year:continue
            if root not in path.resolve().parents:raise ValueError('partition resolves outside history root')
            files.append({'path':str(path.relative_to(root)),'bytes':path.stat().st_size})
    count=0
    if (root/'manifest.sqlite').is_file():
        with sqlite3.connect((root/'manifest.sqlite').as_uri()+'?mode=ro',uri=True) as conn:
            count=conn.execute('SELECT count(*) FROM partitions WHERE year<?',(cutoff.year,)).fetchone()[0]
    return {'root':str(root),'before':before,'files':sorted(files,key=lambda r:r['path']),
            'file_count':len(files),'bytes':sum(r['bytes'] for r in files),'manifest_partitions':count}


def metadata_cleanup(conn,cutoff):
    """删除已退役年份的分区/源尝试元数据，并把 default_start 推到截止年。"""
    conn.execute('DELETE FROM partitions WHERE year<?',(cutoff.year,))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='source_attempts'").fetchone():
        conn.execute('DELETE FROM source_attempts WHERE year<?',(cutoff.year,))
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('default_start',?)",(cutoff.isoformat(),))


def apply(root,before='2020-01-01'):
    """执行保留策略：先把目标文件移入临时目录，再清理元数据，最后删除临时目录。

    这样在「文件移动」与「元数据提交」之间任一步失败，都能把文件还原；
    只有元数据清理成功后才真正删除 staging。整个操作持有历史库文件锁。
    """
    root=Path(root).resolve();cutoff=date.fromisoformat(before)
    with history.file_lock(root):
        plan=inventory(root,before);moved=[]
        # staging 与数据同盘，保证 os.replace/rename 是原子的。
        staging=Path(tempfile.mkdtemp(prefix='.retention-',dir=root))
        try:
            with sqlite3.connect(root/'manifest.sqlite') as conn:
                for entry in plan['files']:
                    source=root/entry['path'];target=staging/entry['path'];target.parent.mkdir(parents=True,exist_ok=True)
                    source.replace(target);moved.append((source,target))
                metadata_cleanup(conn,cutoff)
        except BaseException:
            # 反向还原已移动的文件；这是保留策略唯一的回滚路径。
            for source,target in reversed(moved):
                if target.exists():source.parent.mkdir(parents=True,exist_ok=True);target.replace(source)
            shutil.rmtree(staging);raise
        shutil.rmtree(staging)
        plan['applied']=True
        return plan


def main():
    """CLI：默认只打印盘点结果，显式 --apply 才执行删除。"""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',required=True);parser.add_argument('--before',default='2020-01-01')
    parser.add_argument('--apply',action='store_true',help='apply the reviewed retention inventory')
    args=parser.parse_args();print(json.dumps((apply if args.apply else inventory)(args.root,args.before),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
