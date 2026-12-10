"""Business-facing storage facade. No caller needs SQL, connection or driver details."""
from pathlib import Path
import json
import os
from .contracts import TradingStore
from .repository import DB_NAME,DB_MARKER,require_database,TradingRepository,StorageBackend,SQLiteBackend,StorageError

def open_repository(runtime) -> TradingStore:
    driver=os.environ.get('TRADING_DB_DRIVER','sqlite')
    if driver!='sqlite':raise ValueError('未实现的数据库驱动：'+driver+'；禁止静默切回SQLite')
    return TradingRepository(runtime)

def database_for(path):
    path=Path(path).resolve()
    start=path if path.is_dir() else path.parent
    for root in (start,*start.parents):
        if (root/DB_MARKER).exists():
            require_database(root)
            return open_repository(root)
        if (root/DB_NAME).exists():return open_repository(root)
    return None

def read_document(path,default=None):
    path=Path(path);db=database_for(path)
    if db:return db.read_document(path,default)
    try:return json.loads(path.read_text())
    except FileNotFoundError:return default

def write_document(path,value):
    path=Path(path);db=database_for(path)
    if db:db.write_document(path,value);return
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+f'.{os.getpid()}.tmp');temp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False));os.replace(temp,path)

def read_journal(path,limit=None):
    path=Path(path);db=database_for(path)
    if db:return db.journal(path,limit)
    try:rows=[json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except FileNotFoundError:return []
    return rows[-limit:] if limit else rows

def append_evaluation(context,value,documents=None):
    db=database_for(context)
    if db:db.append_evaluation(context,value,documents=documents);return
    if documents:raise ValueError('联合观察状态需要数据库原子归档')
    path=Path(context)/'evaluations'/f"{value['at'][:10]}.jsonl";path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a') as h:h.write(json.dumps(value,ensure_ascii=False,allow_nan=False)+'\n')

def append_signal(context,value):
    db=database_for(context)
    if db:db.append_signal(context,value);return
    with (Path(context)/'signals.jsonl').open('a') as h:h.write(json.dumps(value,ensure_ascii=False,allow_nan=False)+'\n')
