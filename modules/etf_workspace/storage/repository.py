"""The only SQL implementation: transactions, migration, repositories and online backup."""
from contextlib import contextmanager
from datetime import datetime,timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Protocol
from .schema import TABLES,SCHEMA_VERSION,schema_sql

DB_NAME='trading.sqlite3'
DB_MARKER='.trading-db-required'

def require_database(runtime):
    runtime=Path(runtime)
    if ((runtime/DB_MARKER).exists() or os.environ.get('TRADING_DB_REQUIRE_EXISTING')=='1') and not (runtime/DB_NAME).is_file():
        raise StorageError('权威数据库缺失，禁止创建空库或回退旧JSON；请恢复数据库备份')

def mark_database(runtime):
    marker=Path(runtime)/DB_MARKER
    try:
        fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:return
    with os.fdopen(fd,'w') as handle:
        handle.write('sqlite:trading.sqlite3\n');handle.flush();os.fsync(handle.fileno())

def encode(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
def digest(value):return hashlib.sha256(encode(value).encode()).hexdigest()
def utcnow():return datetime.now(timezone.utc).isoformat()

class StorageBackend(Protocol):
    """Replace this adapter for PostgreSQL/MySQL; callers use repository methods only."""
    def transaction(self,write=False):...
    def backup(self,destination):...

class StorageError(OSError):
    """Storage failures stop mutation; never silently fall back to an empty JSON ledger."""

class SQLiteBackend:
    def __init__(self,path):self.path=Path(path)
    def connect_existing(self):
        try:return sqlite3.connect(self.path.resolve().as_uri()+'?mode=rw',uri=True,timeout=20,isolation_level=None)
        except sqlite3.Error as exc:raise StorageError('权威数据库不可打开，禁止自动创建或回退旧JSON') from exc
    @contextmanager
    def transaction(self,write=False):
        conn=self.connect_existing()
        os.chmod(self.path,0o600);conn.row_factory=sqlite3.Row
        try:
            conn.execute('PRAGMA foreign_keys=ON');conn.execute('PRAGMA busy_timeout=20000')
            conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield conn
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback();raise StorageError("数据库事务失败，已回滚") from exc
        except Exception:
            conn.rollback();raise
        finally:conn.close()
    def setup(self,allow_create=False):
        conn=sqlite3.connect(self.path,timeout=20) if allow_create else self.connect_existing()
        try:
            conn.execute('PRAGMA journal_mode=WAL');conn.execute('PRAGMA synchronous=FULL');conn.executescript(schema_sql());conn.commit()
        finally:conn.close()
        os.chmod(self.path,0o600)
    def backup(self,destination):
        from .backup import create_backup
        return create_backup(self.path,destination)

class TradingRepository:
    def __init__(self,runtime,backend=None):
        self.runtime=Path(runtime).resolve();self.path=self.runtime/DB_NAME;self.backend=backend or SQLiteBackend(self.path)
    def key(self,path):return Path(path).resolve().relative_to(self.runtime).as_posix()
    def context(self,path):
        value=Path(path).resolve().relative_to(self.runtime).as_posix()
        return 'legacy' if value=='.' else value
    def _archive_catalog(self,c):
        from .archive import read_catalog
        return read_catalog(c)
    def _open_archive(self,entry,refresh=False):
        from .archive import open_archive
        return open_archive(self,entry,refresh=refresh)
    def _upsert(self,c,table,values,conflict):
        # All identifiers come from internal schema definitions; data uses placeholders.
        if table not in TABLES or not set(values)<=set(x[0] for x in TABLES[table][1]):raise ValueError('invalid repository schema field')
        names=list(values);updates=[k for k in names if k not in conflict]
        sql=f'INSERT INTO {table} ({",".join(names)}) VALUES ({",".join("?" for _ in names)}) ON CONFLICT({",".join(conflict)}) DO UPDATE SET '+','.join(k+'=excluded.'+k for k in updates)
        c.execute(sql,list(values.values()))
    def initialize(self,seed):
        require_database(self.runtime)
        established=(self.runtime/DB_MARKER).exists() or os.environ.get('TRADING_DB_REQUIRE_EXISTING')=='1'
        self.runtime.mkdir(parents=True,exist_ok=True);self.backend.setup(allow_create=not self.path.exists() and not established)
        with self.backend.transaction(write=True) as c:
            version=c.execute("SELECT value FROM db_metadata WHERE key='schema_version'").fetchone()
            if version and int(version[0])!=SCHEMA_VERSION:raise ValueError('数据库版本不受当前程序支持，拒绝覆盖')
            if c.execute("SELECT 1 FROM db_metadata WHERE key='legacy_import_complete'").fetchone():
                mark_database(self.runtime)
                return
            if established:raise StorageError('已启用数据库的运行目录缺少迁移完成标记，禁止重新导入旧账本')
            # The whole migration commits once. Any bad input rolls back every imported row.
            for table,(comment,columns) in TABLES.items():
                self._upsert(c,'schema_comments',{'table_name':table,'column_name':'','comment':comment},['table_name','column_name'])
                for name,_,note in columns:self._upsert(c,'schema_comments',{'table_name':table,'column_name':name,'comment':note},['table_name','column_name'])
            legacy=self.runtime/'plans.json';workspace=json.loads(legacy.read_text()) if legacy.exists() else seed
            if workspace.get('version')!=1 or not isinstance(workspace.get('plans'),list):raise ValueError('原计划文件损坏，不能迁移')
            self._workspace(c,workspace)
            for path in sorted(self.runtime.rglob('*.json')):
                key=self.key(path)
                if key=='plans.json' or key.startswith('backups/'):continue
                value=json.loads(path.read_text())
                if path.name=='state.json':self._state(c,path.parent,value)
                else:self._document(c,key,value)
            for path in sorted(self.runtime.rglob('*.jsonl')):
                if 'backups' in path.parts:continue
                for line in path.read_text().splitlines():
                    if not line.strip():continue
                    row=json.loads(line)
                    if path.parent.name=='evaluations':self._evaluation(c,path.parent.parent,row)
                    elif path.name=='signals.jsonl':self._signal(c,path.parent,row)
                    else:self._event(c,path.parent,row)
            c.execute("INSERT OR REPLACE INTO db_metadata VALUES ('schema_version',?)",(str(SCHEMA_VERSION),))
            c.execute("INSERT OR REPLACE INTO db_metadata VALUES ('legacy_import_complete',?)",(utcnow(),))
        mark_database(self.runtime)
    def _workspace(self,c,value):
        self._document(c,'plans.json',value)
        for p in value['plans']:
            self._upsert(c,'plans',{'plan_id':p['id'],'plan_date':p['config']['plan_date'],'symbol':p['config']['symbol'],'status':p['status'],'revision':p['revision'],
                                  'context_key':'legacy' if p.get('legacy_runtime') else 'plan-runs/'+p['id'],'analysis_id':p.get('analysis_id'),
                                  'updated_at':p['updated_at'],'payload_json':encode(p)},['plan_id'])
        a=value.get('account')
        if a:
            self._upsert(c,'account_snapshots',{'revision':a['revision'],'confirmed_at':a['confirmed_at'],'cash':str(a['cash']),'other_assets':str(a['other_assets']),
                                             'initial_capital':str(a['initial_capital']),'max_loss_fraction':str(a['max_loss_fraction']),'payload_json':encode(a)},['revision'])
            c.execute('DELETE FROM holdings WHERE account_revision=?',(a['revision'],))
            for h in a['holdings']:c.execute('INSERT INTO holdings VALUES (?,?,?,?,?,?)',(a['revision'],h['symbol'],h['name'],h['quantity'],str(h['cost']),str(h['last_price'])))
    def workspace(self):
        value=self.read_document(self.runtime/'plans.json')
        if not value or value.get('version')!=1 or not isinstance(value.get('plans'),list):raise ValueError('数据库计划索引损坏，拒绝自动重建')
        return value
    def save_workspace(self,value,documents=None):
        with self.backend.transaction(write=True) as c:
            self._workspace(c,value)
            for path,payload in (documents or {}).items():
                key=self.key(path)
                if key=='plans.json':raise ValueError('Workspace must use its dedicated argument')
                self._document(c,key,payload)
    def _document(self,c,key,value):
        self._upsert(c,'documents',{'document_key':key,'kind':key.split('/')[0],'updated_at':utcnow(),'payload_json':encode(value)},['document_key'])
        if key.endswith('/market.json') or key=='market.json':
            context=key[:-len('/market.json')] if '/' in key else 'legacy'
            self._upsert(c,'market_snapshots',{'snapshot_id':digest([context,value]),'context_key':context,'collected_at':value.get('at'),'payload_json':encode(value)},['snapshot_id'])
        if key.startswith('analysis/') and isinstance(value,dict):
            if value.get('analysis_id') and value.get('status'):
                model=value.get('model',{})
                self._upsert(c,'analysis_runs',{'run_id':value['analysis_id'],'plan_date':value.get('plan_date',key.split('/')[1]),'status':value['status'],'started_at':value.get('started_at'),
                                             'finished_at':value.get('finished_at'),'model':model.get('model'),'fallback_used':int(model.get('fallback_used',False)),'payload_json':encode(value)},['run_id'])
            for group in value.get('news',{}).values():
                for n in group.get('items',[]):
                    self._upsert(c,'news_items',{'news_id':digest([n['url'],n['at'],n['title']]),'published_at':n['at'],'publisher':n.get('publisher',''),
                                                'title':n['title'],'url':n['url'],'payload_json':encode(n)},['news_id'])
        if key.startswith('reviews/') and len(key.split('/'))==2 and value.get('date'):
            a,s=value.get('actual',{}),value.get('simulated',{})
            self._upsert(c,'daily_reviews',{'trade_date':value['date'],'generated_at':value.get('generated_at',utcnow()),'status':value['status'],
                                          'actual_rounds':a.get('completed_rounds',0),'actual_win_rate':a.get('win_rate'),'actual_net':a.get('net','0'),
                                          'simulated_rounds':s.get('completed_rounds',0),'simulated_win_rate':s.get('win_rate'),'payload_json':encode(value)},['trade_date'])
    def write_document(self,path,value):
        with self.backend.transaction(write=True) as c:self._document(c,self.key(path),value)
    def read_document(self,path,default=None):
        with self.backend.transaction() as c:
            if not c.execute("SELECT 1 FROM db_metadata WHERE key='legacy_import_complete'").fetchone():raise StorageError('数据库迁移未完成，拒绝读取空状态')
            r=c.execute('SELECT payload_json FROM documents WHERE document_key=?',(self.key(path),)).fetchone()
        return json.loads(r[0]) if r else default
    def read_state(self,context):
        key=self.context(context)
        with self.backend.transaction() as c:
            if not c.execute("SELECT 1 FROM db_metadata WHERE key='legacy_import_complete'").fetchone():raise StorageError('数据库迁移未完成，拒绝视为空仓')
            row=c.execute('SELECT payload_json FROM documents WHERE document_key=?',(self.key(Path(context)/'state.json'),)).fetchone()
            pos=c.execute('SELECT payload_json FROM positions WHERE context_key=?',(key,)).fetchone()
            fills={r[0] for r in c.execute('SELECT fill_id FROM trade_fills WHERE context_key=?',(key,))}
        if row is None:
            if pos or fills:raise StorageError('状态文档缺失但存在持仓/成交，拒绝视为空仓')
            return None
        state=json.loads(row[0])
        if encode(state.get('position'))!=encode(json.loads(pos[0]) if pos else None):raise StorageError('持仓索引与账本不一致，拒绝继续')
        if {r['id'] for r in state.get('history',[])}!=fills:raise StorageError('成交索引与账本不一致，拒绝继续')
        return state
    def _state(self,c,context,state):
        if not isinstance(state,dict) or not isinstance(state.get('completed'),dict) or not isinstance(state.get('notified'),dict):raise ValueError('成交状态损坏，拒绝迁移或重置')
        key=self.context(context);self._document(c,self.key(Path(context)/'state.json'),state)
        pos=state.get('position')
        if pos:self._upsert(c,'positions',{'context_key':key,'side':pos['side'],'quantity':pos['quantity'],'entry_price':str(pos['entry']),
                                         'entry_fee':str(pos['entry_fee']),'opened_date':pos['day'],'payload_json':encode(pos)},['context_key'])
        else:c.execute('DELETE FROM positions WHERE context_key=?',(key,))
        for row in state.get('history',[]):
            quantity=row.get('quantity',row.get('kept_reduction',0))
            if type(quantity) is not int or quantity<=0 or quantity%100 or not row.get('id') or not row.get('at'):
                raise ValueError('实际成交字段缺失或份额无效，拒绝写入')
            if row.get('action') in ('buy','sell'):
                price,fee=Decimal(str(row.get('price'))),Decimal(str(row.get('fee')))
                if not price.is_finite() or price<=0 or not fee.is_finite() or fee<0:raise ValueError('实际成交价或佣金无效')
            elif not row.get('kept_reduction'):raise ValueError('未知成交操作')
            self._upsert(c,'trade_fills',{'fill_id':row['id'],'context_key':key,'recorded_at':row['at'],'action':row.get('action','keep_reduction'),
                                         'quantity':row.get('quantity',row.get('kept_reduction',0)),'price':str(row['price']) if 'price' in row else None,
                                         'fee':row.get('fee'),'round_net':row.get('round_net'),'payload_json':encode(row)},['fill_id'])
    def save_state(self,context,state):
        with self.backend.transaction(write=True) as c:self._state(c,context,state)
    def _event(self,c,context,value):
        self._upsert(c,'event_journal',{'event_id':digest([self.context(context),value]),'context_key':self.context(context),'recorded_at':value.get('at'),'payload_json':encode(value)},['event_id'])
    def append_event(self,context,value):
        with self.backend.transaction(write=True) as c:self._event(c,context,value)
    def _signal(self,c,context,value,evaluation_id=None):
        self._upsert(c,'signals',{'signal_id':digest([self.context(context),value,evaluation_id]),'context_key':self.context(context),'evaluation_id':evaluation_id,
                                'emitted_at':value['at'],'kind':value['kind'],'stage':'evaluation' if evaluation_id else 'notification','quantity':value.get('quantity',0),
                                'price':str(value['price']) if value.get('price') is not None else None,'message':value.get('message',''),'payload_json':encode(value)},['signal_id'])
    def append_signal(self,context,value):
        with self.backend.transaction(write=True) as c:self._signal(c,context,value)
    def _evaluation(self,c,context,value):
        report=value['report'];key=digest([self.context(context),value]);cfg=value['config']
        self._upsert(c,'evaluations',{'evaluation_id':key,'context_key':self.context(context),'trade_date':value['at'][:10],'evaluated_at':value['at'],'symbol':value['symbol'],
                                    'rule_version':cfg.get('rule_version','legacy-v1'),'status':report['status'],'price':str(report['price']) if report.get('price') is not None else None,
                                    'score':report.get('score'),'reasons_json':encode(report.get('reasons',[])),'payload_json':encode(value)},['evaluation_id'])
        for role,f in value.get('feeds',{}).items():
            self._upsert(c,'market_quotes',{'quote_id':key+':'+role,'evaluation_id':key,'feed_role':role,'instrument_key':value['symbol'] if role=='etf' else cfg.get('reference_ids',{}).get(role,role),
                                          'provider':f['source'],'quoted_at':f['quote_at'],'price':str(f['price']),'delay_seconds':f.get('delay_seconds',0),'payload_json':encode(f)},['quote_id'])
        for e in report.get('events',[]):self._signal(c,context,{**e,'at':value['at'],'price':report.get('price'),'score':report.get('score'),'rule_version':cfg.get('rule_version','legacy-v1')},key)
        for candidate in report.get('wyckoff',{}).get('candidates',[]):
            self._signal(c,context,{'kind':'SHADOW_'+candidate['kind'],'at':value['at'],
                                   'quantity':0,'price':report.get('price'),'message':'量价结构观察，非交易通知',
                                   'shadow':True,'candidate':candidate,'rule_version':cfg.get('rule_version','legacy-v1')},key)
    def append_evaluation(self,context,value,documents=None):
        with self.backend.transaction(write=True) as c:
            self._evaluation(c,context,value)
            for path,payload in (documents or {}).items():self._document(c,self.key(path),payload)
    def journal(self,path,limit=None):
        """在线记录 + 同一主库读事务中的归档清单，按全字段去重并按稳定时间/ID 排序。

        limit 是合并后的最新 N 条：每个数据源各取 N 后合并、逐源裁剪，
        并在返回前按最终主键回查所有源以检出被 LIMIT 截断的全字段冲突。
        通知 signals 仍只在主库。
        """
        if limit is not None and (type(limit) is not int or limit<1):
            raise ValueError("journal limit must be a positive integer")
        path=Path(path)
        from contextlib import ExitStack
        from .archive import (read_catalog, open_archive, table_columns,
                              JournalMerger, journal_sources_query)
        with self.backend.transaction() as c:
            catalog=read_catalog(c)
            with ExitStack() as stack:
                if path.parent.name=='evaluations':
                    day=path.stem;month=day[:7]
                    cols=table_columns('evaluations')
                    merger=JournalMerger(cols,'evaluation_id','evaluated_at',limit=limit)
                    where='context_key=? AND trade_date=?'
                    args=[self.context(path.parent.parent),day]
                    sources=[c]
                    entry=catalog.get(month)
                    if entry:
                        sources.append(stack.enter_context(open_archive(self,entry)))
                    for source in sources:
                        q,a=journal_sources_query('evaluations',cols,where,args,
                                                  'evaluation_id','evaluated_at',limit)
                        merger.add(source.execute(q,a))
                    merger.check_conflicts(sources,'evaluations',where,args)
                    return merger.result()
                if path.name=='signals.jsonl':
                    query="SELECT payload_json FROM signals WHERE context_key=? AND stage='notification' ORDER BY emitted_at"
                    args=[self.context(path.parent)]
                    if limit:
                        query+=" DESC LIMIT ?";args.append(limit)
                    rows=c.execute(query,args).fetchall()
                    if limit:rows.reverse()
                    return [json.loads(r[0]) for r in rows]
                cols=table_columns('event_journal')
                merger=JournalMerger(cols,'event_id','recorded_at',limit=limit)
                where='context_key=?'
                args=[self.context(path.parent)]
                sources=[c]
                for month in sorted(catalog):
                    sources.append(stack.enter_context(open_archive(self,catalog[month])))
                for source in sources:
                    q,a=journal_sources_query('event_journal',cols,where,args,
                                              'event_id','recorded_at',limit)
                    merger.add(source.execute(q,a))
                merger.check_conflicts(sources,'event_journal',where,args)
                return merger.result()
    def reviews(self,before=None,limit=30):
        with self.backend.transaction() as c:
            rows=c.execute('SELECT payload_json FROM daily_reviews WHERE trade_date<=? ORDER BY trade_date DESC LIMIT ?',(before or '9999-12-31',limit)).fetchall()
        return [json.loads(r[0]) for r in rows]
    def backup(self,destination):
        return self.backend.backup(destination)
    def daily_backup(self,day,keep=None):
        from datetime import date
        from .backup import (apply_rotation,backup_inventory,maintenance_lock,
                             validate_keep,DEFAULT_KEEP_DAILY,DEFAULT_KEEP_RELEASE)
        keep=DEFAULT_KEEP_DAILY if keep is None else keep
        validate_keep(keep)
        name=str(day)
        if date.fromisoformat(name).isoformat()!=name:
            raise ValueError('每日备份日期必须是 YYYY-MM-DD')
        with maintenance_lock(self.runtime):
            result=self.backup(self.runtime/'backups'/(name+'.sqlite3'))
            plan=backup_inventory(self.runtime,keep_daily=keep,keep_release=DEFAULT_KEEP_RELEASE)
            apply_rotation(self.runtime,keep_daily=keep,keep_release=DEFAULT_KEEP_RELEASE,expected_plan=plan)
            return result
    def status(self):
        with self.backend.transaction() as c:
            integrity=c.execute('PRAGMA integrity_check').fetchone()[0];foreign=[tuple(r) for r in c.execute('PRAGMA foreign_key_check')]
            counts={t:c.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in TABLES}
            mode=c.execute('PRAGMA journal_mode').fetchone()[0]
        return {'path':str(self.path),'schema_version':SCHEMA_VERSION,'journal_mode':mode,'integrity':integrity,'foreign_key_errors':foreign,'counts':counts}
    def comments(self):
        with self.backend.transaction() as c:return [dict(r) for r in c.execute('SELECT * FROM schema_comments ORDER BY table_name,column_name')]
    def export_legacy(self):
        """Explicit rollback/export only. Normal operation never dual-writes JSON files."""
        with self.backend.transaction() as c:docs=c.execute('SELECT document_key,payload_json FROM documents').fetchall()
        for row in docs:
            path=self.runtime/row[0];path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(json.loads(row[1]),ensure_ascii=False,indent=2));os.chmod(path,0o600)
        for p in self.workspace()['plans']:
            context=self.runtime if p.get('legacy_runtime') else self.runtime/'plan-runs'/p['id'];context.mkdir(parents=True,exist_ok=True)
            for name in ('events.jsonl','signals.jsonl'):
                rows=self.journal(context/name);(context/name).write_text(''.join(encode(r)+'\n' for r in rows))
        with self.backend.transaction() as c:
            groups={tuple(r) for r in c.execute('SELECT DISTINCT context_key,trade_date FROM evaluations')}
            catalog=self._archive_catalog(c)
        for month in sorted(catalog):
            with self._open_archive(catalog[month]) as ac:
                groups.update(tuple(r) for r in ac.execute('SELECT DISTINCT context_key,trade_date FROM evaluations'))
        for context,day in sorted(groups):
            folder=self.runtime if context=='legacy' else self.runtime/context;path=folder/'evaluations'/f'{day}.jsonl';path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text(''.join(encode(r)+'\n' for r in self.journal(path)))
