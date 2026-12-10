import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.overnight.industry_history import (
    IndustryHistory, IndustryHistoryError, SOURCE_URL, convert_xls, load,
    normalize_code, normalize_records,
)


def provenance(raw=b'fixture'):
    return {'url': SOURCE_URL, 'sha256': hashlib.sha256(raw).hexdigest(),
            'downloaded_at': '2026-12-10T09:51:00+08:00'}


def row(since='2021-07-30', industry='480301', updated='2022-12-08T15:30:00'):
    return {'code': '000001', 'since': since, 'industry_code': industry,
            'source_update': updated}


class IndustryHistoryTests(unittest.TestCase):
    def history(self, rows=None):
        return IndustryHistory(normalize_records(rows or [row()], provenance()))

    def test_as_of_inclusive_boundary_and_no_future_assignment(self):
        history = self.history([row('1991-04-03', '440101'), row()])
        self.assertIsNone(history.as_of('000001', '1991-04-02'))
        self.assertEqual(history.as_of('000001', '2021-07-29')['l1_code'], '440000')
        value = history.as_of('sz.000001', '2021-07-30')
        self.assertEqual(value['industry_code'], '480301')
        self.assertEqual(value['l1_code'], '480000')
        self.assertEqual(value['since'], '2021-07-30')
        self.assertFalse(value['publication_timing_verified'])
        self.assertTrue(value['retrospective'])
        self.assertIn('非严格', value['availability_note'])
        self.assertNotIn('name', value)
        self.assertIsNone(history.as_of('600519', '2026-12-09'))
        self.assertIsNone(history.as_of('000001', '2026-12-09', strict_publication=True))

    def test_intraday_effective_time_is_not_truncated_or_used_early(self):
        history = self.history([row('2021-07-30', '440101'),
                                row('2026-12-09T16:10:00', '480301')])
        self.assertEqual(history.as_of('000001', '2026-12-09')['l1_code'], '440000')
        value = history.as_of('000001', '2026-12-09', cutoff_time='16:10:00')
        self.assertEqual(value['l1_code'], '480000')
        self.assertEqual(value['effective_at'], '2026-12-09T16:10:00')
        self.assertEqual(history.as_of('000001', '2026-12-10')['l1_code'], '480000')
        self.assertIsNone(history.as_of('000001', '2026-12-10',
                                       cutoff_time='09:50:00', strict_publication=True))
        with self.assertRaises(IndustryHistoryError):
            history.as_of('000001', '2026-12-10', cutoff_time='not-time')
        with self.assertRaises(IndustryHistoryError):
            normalize_records([{**row(), 'effective_at': '2026-12-09T16:10:00'}], provenance())

    def test_code_aliases_and_exchange_mismatch(self):
        for code in ('000001', 'sz.000001', '000001.SZ', '000001.XSHE', 1):
            self.assertEqual(normalize_code(code), '000001')
        for code in ('sh.000001', '000001.SH', 'abc', True):
            with self.assertRaises(IndustryHistoryError):
                normalize_code(code)

    def test_duplicates_conflicts_and_source_update_disclosure(self):
        document = normalize_records([row(), row()], provenance())
        self.assertEqual(len(document['rows']), 1)
        self.assertIn('identical_duplicates_removed', [x['kind'] for x in document['warnings']])
        for changed in (row(industry='490101'), row(updated='2023-01-01')):
            with self.assertRaises(IndustryHistoryError):
                normalize_records([row(), changed], provenance())
        future = normalize_records([row('2026-12-20', updated='2026-12-09')], provenance())
        self.assertIn('source_update_before_effective_date', [x['kind'] for x in future['warnings']])
        self.assertIsNone(IndustryHistory(future).as_of('000001', '2026-12-19'))

    def test_invalid_inputs_fail_closed(self):
        for changed in ({'since': '2021-02-30'}, {'industry_code': '000000'},
                        {'source_update': 'bad'}):
            with self.assertRaises(IndustryHistoryError):
                normalize_records([{**row(), **changed}], provenance())
        for changed in ({'sha256': 'bad'}, {'downloaded_at': '2026-12-10T09:00:00'},
                        {'url': 'http://example.com/source.xls'}):
            with self.assertRaises(IndustryHistoryError):
                normalize_records([row()], {**provenance(), **changed})
        with self.assertRaises(IndustryHistoryError):
            normalize_records([], provenance())
        document = normalize_records([row()], provenance())
        with self.assertRaises(IndustryHistoryError):
            IndustryHistory({**document, 'schema_version': 99})
        with self.assertRaises(IndustryHistoryError):
            IndustryHistory({**document, 'publication_timing_verified': True})

    def test_json_reader_needs_no_xlrd_and_does_not_expose_mutable_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.json'
            path.write_text(json.dumps(normalize_records([row()], provenance())))
            with patch.dict(sys.modules, {'xlrd': None, 'truststore': None}):
                history = load(path)
            history['000001'][0]['industry_code'] = '990101'
            self.assertEqual(history.as_of('000001', '2026-12-09')['l1_code'], '480000')
            path.write_text('<html>error</html>')
            with self.assertRaises(IndustryHistoryError):
                load(path)
            with self.assertRaises(IndustryHistoryError):
                load(Path(directory) / 'missing.json')

    def test_converter_archives_revisions_and_preserves_source_hash(self):
        class Sheet:
            def __init__(self, industry):
                self.data = [['股票代码', '计入日期', '行业代码', '更新日期'],
                             ['000001', '2021-07-30', industry, '2022-12-08T15:30:00']]
                self.nrows = len(self.data)
            def row_values(self, index):
                return self.data[index]
            def cell(self, row_index, column):
                return SimpleNamespace(ctype=1, value=self.data[row_index][column])
        fake_xlrd = SimpleNamespace(XL_CELL_DATE=3)
        with tempfile.TemporaryDirectory() as directory:
            raw_path = Path(directory) / 'raw.xls'
            output = Path(directory) / 'history.json'
            raw_path.write_bytes(b'first snapshot')
            fake_xlrd.open_workbook = lambda **kw: SimpleNamespace(sheet_by_index=lambda index: Sheet('480301'))
            with patch.dict(sys.modules, {'xlrd': fake_xlrd}):
                convert_xls(raw_path, output, provenance=provenance(raw_path.read_bytes()))
                before = output.read_bytes()
                raw_path.write_bytes(b'revised snapshot')
                fake_xlrd.open_workbook = lambda **kw: SimpleNamespace(sheet_by_index=lambda index: Sheet('490101'))
                converted = convert_xls(raw_path, output, provenance=provenance(raw_path.read_bytes()))
            revision = converted['snapshot_changes']
            self.assertEqual(len(revision['changed']), 1)
            self.assertEqual((Path(directory) / revision['archived_previous']).read_bytes(), before)
            self.assertEqual(load(output).as_of('000001', '2026-12-09')['l1_code'], '490000')
            self.assertIn('snapshot_changes', load(output).metadata)
            with patch.dict(sys.modules, {'xlrd': fake_xlrd}):
                converted = convert_xls(raw_path, output, provenance=provenance(raw_path.read_bytes()))
            self.assertEqual(converted['snapshot_changes'], revision)
            with self.assertRaises(IndustryHistoryError):
                convert_xls(raw_path, output, provenance=provenance(b'wrong'))
            self.assertEqual(output.read_text(), json.dumps(converted, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    unittest.main()
