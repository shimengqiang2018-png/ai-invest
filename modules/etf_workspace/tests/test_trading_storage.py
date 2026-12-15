import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools'))
from modules.etf_workspace.storage import open_repository, read_document
from modules.etf_workspace.storage.repository import TradingRepository, StorageError
from modules.etf_workspace.storage.schema import TABLES, schema_sql
from modules.etf_workspace.trading_workspace import PlanStore
import modules.etf_workspace.intraday_t_monitor as m

class StorageTests(unittest.TestCase):
    def setUp(self):self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)/'runtime';self.root.mkdir()
    def tearDown(self):self.temp.cleanup()
    def seed(self):
        return {'version':1,'plans':[{'id':'2026-11-12_sh513310','config':m.load_config(m.DEFAULT_CONFIG),'status':'published','revision':1,'legacy_runtime':True,'created_at':'2026-11-11','updated_at':'2026-11-11'}]}
    def test_migrates_old_ledger_and_documents_once(self):
        (self.root/'plans.json').write_text(json.dumps(self.seed()))
        state={'position':None,'completed':{},'notified':{},'history':[{'id':'real-fill','at':'2026-11-11T10:00:00+08:00','action':'sell','quantity':500,'price':3.7,'fee':'0.2','opened':True}]}
        (self.root/'state.json').write_text(json.dumps(state));(self.root/'events.jsonl').write_text(json.dumps({'at':'2026-11-11','manual':'real'})+'\n')
        repo=open_repository(self.root);repo.initialize(self.seed());self.assertEqual(repo.read_state(self.root),state)
        repo.initialize(self.seed());s=repo.status();self.assertEqual(s['counts']['trade_fills'],1);self.assertEqual(s['counts']['event_journal'],1);self.assertEqual(s['journal_mode'],'wal');self.assertEqual(s['integrity'],'ok')
        self.assertEqual(json.loads((self.root/'state.json').read_text()),state)
    def test_bad_legacy_input_rolls_back_all_rows_without_deleting_source(self):
        (self.root/'plans.json').write_text(json.dumps(self.seed()));(self.root/'state.json').write_text('{bad')
        repo=open_repository(self.root)
        with self.assertRaises(ValueError):repo.initialize(self.seed())
        self.assertEqual(repo.status()['counts']['plans'],0);self.assertEqual((self.root/'state.json').read_text(),'{bad')
        (self.root/'state.json').write_text(json.dumps({'position':None,'completed':{},'notified':{}}));repo.initialize(self.seed());self.assertEqual(repo.status()['counts']['plans'],1)
    def test_incomplete_migration_never_assumes_flat_state(self):
        (self.root/'state.json').write_text('{bad')
        repo=open_repository(self.root)
        with self.assertRaises(ValueError):repo.initialize(self.seed())
        with self.assertRaises(StorageError):repo.read_state(self.root)

    def test_positions_and_fills_rollback_together(self):
        repo=open_repository(self.root);repo.initialize(self.seed())
        original={'position':None,'completed':{},'notified':{}};repo.save_state(self.root,original)
        new={'position':{'side':'long','quantity':500,'entry':3.67,'entry_fee':'0.2','day':'2026-11-12'},'completed':{},'notified':{},'history':[{'id':'bad','at':'2026-11-12','action':'buy'}]}
        with self.assertRaises(ValueError):repo.save_state(self.root,new)
        self.assertEqual(repo.read_state(self.root),original);self.assertEqual(repo.status()['counts']['positions'],0);self.assertEqual(repo.status()['counts']['trade_fills'],0)
    def test_concurrent_journal_and_idempotency(self):
        repo=open_repository(self.root);repo.initialize(self.seed())
        def write(i):repo.append_event(self.root,{'at':str(i),'value':i})
        with ThreadPoolExecutor(max_workers=8) as p:list(p.map(write,list(range(30))*2))
        self.assertEqual(repo.status()['counts']['event_journal'],30)
    def test_journal_limit_returns_latest_rows_in_original_order(self):
        repo=open_repository(self.root);repo.initialize(self.seed())
        for i in range(12):repo.append_event(self.root,{'at':f'2026-11-12T10:{i:02d}:00+08:00','value':i})
        self.assertEqual([r['value'] for r in repo.journal(self.root/'events.jsonl',3)],[9,10,11])
        self.assertEqual(len(repo.journal(self.root/'events.jsonl')),12)

    def test_event_journal_lookup_uses_index_on_existing_database(self):
        repo = open_repository(self.root)
        repo.initialize(self.seed())
        repo.append_event(self.root, {'at': '2026-11-12T10:00:00+08:00', 'value': 1})
        with sqlite3.connect(repo.path) as conn:
            conn.execute('DROP INDEX ix_event_context_time')
        repo.initialize(self.seed())
        with sqlite3.connect(repo.path) as conn:
            plan = conn.execute(
                'EXPLAIN QUERY PLAN SELECT payload_json FROM event_journal '
                'WHERE context_key=? ORDER BY recorded_at DESC LIMIT 250',
                ('legacy',)).fetchall()
        details = ' '.join(row[3] for row in plan)
        self.assertIn('ix_event_context_time', details)
        self.assertNotIn('TEMP B-TREE', details)
        self.assertEqual(repo.journal(self.root/'events.jsonl', 1)[0]['value'], 1)

    def test_quotes_evaluation_index_used_by_foreign_key_delete_plan(self):
        repo = open_repository(self.root)
        repo.initialize(self.seed())
        at = '2026-11-12T10:00:00+08:00'
        repo.append_evaluation(self.root, {
            'at': at, 'symbol': 'sh513310',
            'config': {'rule_version': 'test-v1'},
            'report': {'status': 'pass', 'price': '1.0', 'events': []},
            'feeds': {'etf': {'source': 'test', 'quote_at': at,
                              'price': '1.0', 'delay_seconds': 0}},
        })
        with sqlite3.connect(repo.path) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            evaluation_id = conn.execute(
                'SELECT evaluation_id FROM evaluations LIMIT 1').fetchone()[0]
            indexes = {row[1] for row in conn.execute(
                'PRAGMA index_list(market_quotes)')}
            self.assertIn('ix_quotes_evaluation', indexes)
            plan = conn.execute(
                'EXPLAIN QUERY PLAN DELETE FROM evaluations WHERE evaluation_id=?',
                (evaluation_id,)).fetchall()
        details = ' '.join(str(row[3]) for row in plan)
        self.assertIn('ix_quotes_evaluation', details)
        self.assertNotIn('SCAN TABLE market_quotes', details)
        self.assertNotIn('SCAN market_quotes', details)

        # Causality: without the index the FK action must scan the child table.
        with sqlite3.connect(repo.path) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('DROP INDEX ix_quotes_evaluation')
            plan = conn.execute(
                'EXPLAIN QUERY PLAN DELETE FROM evaluations WHERE evaluation_id=?',
                (evaluation_id,)).fetchall()
        details = ' '.join(str(row[3]) for row in plan)
        self.assertTrue('SCAN TABLE market_quotes' in details or 'SCAN market_quotes' in details)

        # An existing database gets the idempotent index on the next setup call.
        repo.initialize(self.seed())
        with sqlite3.connect(repo.path) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            plan = conn.execute(
                'EXPLAIN QUERY PLAN DELETE FROM evaluations WHERE evaluation_id=?',
                (evaluation_id,)).fetchall()
        details = ' '.join(str(row[3]) for row in plan)
        self.assertIn('ix_quotes_evaluation', details)
        self.assertNotIn('SCAN TABLE market_quotes', details)
        self.assertNotIn('SCAN market_quotes', details)

    def test_comments_cover_every_table_and_column(self):
        repo=open_repository(self.root);repo.initialize(self.seed());comments={(r['table_name'],r['column_name']) for r in repo.comments()}
        for t,(_,cols) in TABLES.items():
            self.assertIn((t,''),comments)
            for name,_,_ in cols:self.assertIn((t,name),comments)
        self.assertEqual((Path(__file__).resolve().parents[3]/'modules/etf_workspace/storage/schema.sql').read_text(),schema_sql())
    def test_backup_restores_integrity_and_decimal_amounts(self):
        repo=open_repository(self.root);repo.initialize(self.seed());repo.write_document(self.root/'proof.json',{'cash':'123.4567890123456789'})
        dest=Path(self.temp.name)/'backup.sqlite3';repo.backup(dest)
        with sqlite3.connect(dest) as c:
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok');self.assertIn('123.4567890123456789',c.execute("SELECT payload_json FROM documents WHERE document_key='proof.json'").fetchone()[0])
        self.assertEqual(dest.stat().st_mode&0o777,0o600)
    def test_database_canonical_sidecar_changes_cannot_erase_account(self):
        store=PlanStore(self.root,m.DEFAULT_CONFIG);before=store.all();(self.root/'plans.json').write_text('{}');self.assertEqual(store.all(),before)
        self.assertEqual(read_document(self.root/'plans.json')['version'],1)
    def test_database_corruption_never_falls_back_to_old_json(self):
        repo=open_repository(self.root);repo.initialize(self.seed());repo.write_document(self.root/'state.json',{'position':None,'completed':{},'notified':{}})
        # Simulate an index/ledger mismatch using the adapter, never exposed to business code.
        with repo.backend.transaction(write=True) as c:c.execute("INSERT INTO trade_fills VALUES ('orphan','legacy','now','buy',100,'1','0.2',NULL,'{}')")
        with self.assertRaises(StorageError):repo.read_state(self.root)
    def test_explicit_export_supports_rollback(self):
        store=PlanStore(self.root,m.DEFAULT_CONFIG);state={'position':None,'completed':{},'notified':{}}
        store.db.save_state(self.root,state);store.db.export_legacy();self.assertEqual(json.loads((self.root/'state.json').read_text()),state)
    def test_backup_rotation_keeps_canonical_and_migration_backup(self):
        repo=open_repository(self.root);repo.initialize(self.seed());repo.backup(self.root/'backups/post-migration.sqlite3')
        for day in ('2026-11-09','2026-11-10','2026-11-11','2026-11-12'):repo.daily_backup(day)
        self.assertEqual(len(list((self.root/'backups').glob('2026-*.sqlite3'))),1)
        self.assertTrue((self.root/'backups/post-migration.sqlite3').exists());self.assertEqual(repo.status()['integrity'],'ok')

    def test_daily_backup_default_shares_one_retention_with_release(self):
        repo=open_repository(self.root);repo.initialize(self.seed())
        repo.backup(self.root/'backups/release-20261201T120000.sqlite3')
        for day in ('2026-12-01','2026-12-02','2026-12-03'):repo.daily_backup(day)
        # 默认全局总量为 1：日备与发布备份一共只留最新一份。
        self.assertEqual(
            sorted(p.name for p in (self.root/'backups').glob('*.sqlite3')),
            ['2026-12-03.sqlite3'])

    def test_daily_backup_explicit_keep_uses_category_semantics(self):
        repo=open_repository(self.root);repo.initialize(self.seed())
        release=self.root/'backups/release-20261201T120000.sqlite3'
        repo.backup(release)
        for day in ('2026-12-01','2026-12-02','2026-12-03','2026-12-04'):repo.daily_backup(day,keep=2)
        # 显式 keep 仍表示“每日组保留 N 份”，发布组按分类默认保留 1 份。
        self.assertEqual(
            sorted(p.name for p in (self.root/'backups').glob('*.sqlite3')),
            ['2026-12-03.sqlite3','2026-12-04.sqlite3',release.name])

    def test_unknown_backend_does_not_silently_switch(self):
        import os
        with patch.dict(os.environ,{'TRADING_DB_DRIVER':'postgres-not-implemented'}):
            with self.assertRaises(ValueError):open_repository(self.root)

    def test_missing_database_never_reverts_old_ledger_or_recreates_database(self):
        (self.root/'state.json').write_text(json.dumps({'position':None,'completed':{},'notified':{}}))
        store=PlanStore(self.root,m.DEFAULT_CONFIG)
        from datetime import datetime
        state=m.load_state(self.root)
        m.record_fill(state,'buy',500,3.67,m.load_config(m.DEFAULT_CONFIG),datetime(2026,11,12,10,tzinfo=m.CN))
        m.save_state(self.root,state)
        self.assertEqual(m.load_state(self.root)['position']['quantity'],500)
        store.db.path.rename(Path(self.temp.name)/'lost.sqlite3')
        for call in (lambda:m.load_state(self.root),lambda:m.save_state(self.root,state),
                     lambda:PlanStore(self.root,m.DEFAULT_CONFIG),lambda:store.db.write_document(self.root/'proof.json',{}),
                     lambda:store.db.backup(Path(self.temp.name)/'backup.sqlite3')):
            with self.assertRaises(OSError):call()
        self.assertFalse(store.db.path.exists())
        self.assertIsNone(json.loads((self.root/'state.json').read_text())['position'])

    def test_production_requirement_prevents_initializing_empty_runtime(self):
        import os
        with patch.dict(os.environ,{'TRADING_DB_REQUIRE_EXISTING':'1'}):
            with self.assertRaises(OSError):PlanStore(self.root,m.DEFAULT_CONFIG)
        self.assertFalse((self.root/'trading.sqlite3').exists())

    def test_existing_marker_rejects_reimport_into_empty_database(self):
        store=PlanStore(self.root,m.DEFAULT_CONFIG)
        store.db.path.rename(Path(self.temp.name)/'lost.sqlite3')
        sqlite3.connect(store.db.path).close()
        with self.assertRaises(OSError):PlanStore(self.root,m.DEFAULT_CONFIG)
if __name__=='__main__':unittest.main()
