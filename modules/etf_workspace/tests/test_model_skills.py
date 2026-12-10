"""Skill snapshots are real request inputs, immutable and traceable."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import modules.etf_workspace.daily_plan_generator as gen
import modules.etf_workspace.daily_trade_review as review
skills=gen.model_skills
import modules.etf_workspace.tests.test_daily_trading as fixtures
from datetime import date

class SkillTests(unittest.TestCase):
    def test_real_bundle_records_loaded_vs_available_and_no_tools(self):
        b=skills.load_bundle('plan')
        self.assertEqual({s['name'] for s in b['audit']['skills']},set(skills.NAMES))
        for s in b['audit']['skills']:
            self.assertEqual(s['loaded_resources'],['SKILL.md'])
            self.assertEqual(s['tools_executed_by_adapter'],[])
            source=(skills.ROOT/s['name']/'SKILL.md').read_text()
            self.assertIn(source,b['instruction'])
        self.assertNotEqual(b['audit']['fingerprint'],skills.load_bundle('review')['audit']['fingerprint'])
        self.assertIn('佣金',b['instruction'])

    def test_tampering_missing_and_symlink_resources_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'skills';shutil.copytree(skills.ROOT,root)
            resource=root/'financial-data/SKILL.md';original=resource.read_bytes()
            resource.write_bytes(original+b'changed')
            with self.assertRaises(ValueError):skills.load_bundle('plan',root)
            resource.unlink()
            with self.assertRaises(FileNotFoundError):skills.load_bundle('plan',root)
            resource.symlink_to(skills.ROOT/'financial-data/SKILL.md')
            with self.assertRaises(ValueError):skills.load_bundle('plan',root)

    def test_manifest_path_escape_rejected_even_with_valid_hash(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'skills';shutil.copytree(skills.ROOT,root)
            path=root/'manifest.json';m=json.loads(path.read_text());e=m['skills'][0]
            e['files']['../escape.md']='abc'
            e['version']='sha256:'+hashlib.sha256(json.dumps(e['files'],sort_keys=True).encode()).hexdigest()
            path.write_text(json.dumps(m))
            with self.assertRaises(ValueError):skills.load_bundle('plan',root)

    def test_model_requests_load_actual_rules_and_return_audit_both_phases(self):
        response=MagicMock();response.__enter__.return_value.read.return_value=json.dumps({'model':'test','choices':[{'finish_reason':'stop','message':{'content':'{"summary":"ok"}'}}]}).encode()
        env={'PLAN_MODEL_API_KEY':'fake-test-key','PLAN_MODEL_BASE_URL':'https://api.deepseek.com'}
        for phase in ('plan','review'):
            with self.subTest(phase=phase),patch.dict(os.environ,env,clear=True),patch.object(gen.urllib.request,'urlopen',return_value=response) as fetch:
                _,meta=gen.model_json({'only_symbol':'sh513310'},purpose=phase)
                body=json.loads(fetch.call_args.args[0].data)
                for name in skills.NAMES:self.assertIn((skills.ROOT/name/'SKILL.md').read_text(),body['messages'][0]['content'])
                self.assertEqual(meta['skill_usage']['purpose'],phase)
                self.assertEqual(len(meta['skill_usage']['skills']),3)

    def test_invalid_bundle_prevents_any_model_network_call(self):
        with patch.object(skills,'load_bundle',side_effect=ValueError('checksum')),patch.object(gen.urllib.request,'urlopen') as fetch:
            with self.assertRaises(ValueError):gen.model_json({})
            fetch.assert_not_called()

    def test_plan_skill_audit_persisted_and_formal_plans_unchanged_by_preview(self):
        f=fixtures.DailyTests();f.setUp()
        try:
            research=f.research()
            for group in research['news'].values():
                for item in group['items']:item.update(url='https://example.com/'+item['id'],at='2026-11-11T16:00:00+08:00')
            audit=skills.load_bundle('plan')['audit'];before=copy.deepcopy(f.store._read())
            with patch.object(gen,'collect_inputs',return_value={'cutoff':'2026-11-11','errors':{},'news':{},'overnight':{}}),patch.object(gen,'build_research',return_value=research),patch.object(gen,'model_json',return_value=(f.decisions(research),{'model':'test','skill_usage':audit})):
                r=gen.generate(f.store,date(2026,11,12),preview=True)
            self.assertEqual(r['status'],'preview');self.assertEqual(f.store._read(),before)
            self.assertEqual(r['plans'][0]['analysis']['skill_usage'],audit)
            saved=gen.monitor.storage.read_document(f.store.runtime/'analysis/2026-11-12/preview.json')
            self.assertEqual(saved['model']['skill_usage'],audit)
        finally:f.tearDown()

    def test_review_cache_invalidated_by_skill_version_and_audit_saved(self):
        f=fixtures.DailyTests();f.setUp()
        try:
            day=date(2026,11,10);f.review_rows(day)
            audit=skills.load_bundle('review')['audit']
            opinion={'assets':[{'symbol':f.cfg['symbol'],'summary':'依据本标的记录复核','findings':[],'improvements':[]}]}
            changed=copy.deepcopy(audit);changed['fingerprint']='new-version'
            with patch.object(review,'model_json',return_value=(opinion,{'model':'test','skill_usage':audit})) as model:
                first=review.review(f.store,day,use_model=True)
                review.review(f.store,day,use_model=True)
                self.assertEqual(model.call_count,1)
                with patch.object(skills,'load_bundle',return_value={'audit':changed}):review.review(f.store,day,use_model=True)
                self.assertEqual(model.call_count,2)
            self.assertEqual(first['review_model_audit'][0]['skill_usage'],audit)
            self.assertEqual(first['review_model_audit'][0]['status'],'adopted')
            saved=gen.monitor.storage.read_document(f.store.runtime/'reviews'/f'{day}.json')
            self.assertEqual(saved['model']['per_asset'][0]['skill_usage'],audit)
        finally:f.tearDown()

    def test_corrupt_bundle_keeps_deterministic_review_and_no_model(self):
        f=fixtures.DailyTests();f.setUp()
        try:
            day=date(2026,11,10);f.review_rows(day)
            with patch.object(skills,'load_bundle',side_effect=ValueError('checksum')),patch.object(review,'model_json') as model:
                r=review.review(f.store,day,use_model=True)
            model.assert_not_called();self.assertTrue(r['assets']);self.assertIn('skill_bundle_unavailable',r['model_error'])
        finally:f.tearDown()

if __name__=='__main__':unittest.main()
