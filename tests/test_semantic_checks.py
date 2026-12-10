from pathlib import Path
import tempfile
import unittest

from scripts.grade import check_one, check_snapshot
from scripts.utils import write_json


class SemanticChecks(unittest.TestCase):
    def test_byte_snapshots_share_the_existing_grader_semantics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'report.json'
            contents = b'{"rows": ["Beta", "Alpha", "Alpha"]}\r\n'
            path.write_bytes(contents)
            cases = [
                {'type': 'exists'},
                {'type': 'contains', 'value': '}\n'},
                {'type': 'equals', 'value': contents.decode().strip()},
                {'type': 'json_equals', 'path': ['rows', 0], 'value': 'Beta'},
                {'type': 'json_multiset_equals', 'path': ['rows'], 'value': ['Alpha', 'Beta', 'Alpha']},
                {'type': 'json_multiset_equals', 'path': ['rows'], 'value': ['Alpha', 'Beta']},
            ]
            for fields in cases:
                with self.subTest(fields=fields):
                    check = {'text': 'Check captured output', 'file': path.name, **fields}
                    self.assertEqual(check_snapshot(check, contents), check_one(root, check))

    def test_fixture_relation_uses_exact_rows_without_emitting_their_values(self):
        check = {'text': 'Complete report', 'type': 'json_multiset_matches_input', 'file': 'report.json',
                 'path': ['rows'], 'input': {'file': 'source.json', 'path': ['items']}}
        inputs = {'source.json': b'{"items":["source-canary","source-canary","other"]}'}
        good = check_snapshot(check, b'{"rows":["other","source-canary","source-canary"]}', inputs=inputs)
        wrong = check_snapshot(check, b'{"rows":["other","other","source-canary"]}', inputs=inputs)
        self.assertTrue(good['passed'])
        self.assertFalse(wrong['passed'])
        self.assertIn('1 missing, 1 extra', wrong['evidence'])
        self.assertNotIn('source-canary', good['evidence'] + wrong['evidence'])
        with self.assertRaises(ValueError):
            check_snapshot(check, b'{}', inputs={'source.json': b'{"items":{}}'})
        with self.assertRaises(ValueError):
            check_snapshot(check, b'{}', inputs={})

    def test_fixture_schedule_compares_selected_report_fields_with_multiplicity(self):
        check = {'text': 'Complete report', 'type': 'json_multiset_matches_input', 'file': 'report.json',
                 'row_fields': ['case', 'repeat', 'arm'], 'input': {'file': 'manifest.json', 'path': ['schedule']}}
        inputs = {'manifest.json': b'{"schedule":[["one",1,"A"],["one",1,"A"],["two",1,"B"]]}'}
        first = b'{"case":"one","repeat":1,"arm":"A","status":"completed"}'
        second = b'{"arm":"B","repeat":1,"case":"two","status":"timeout"}'
        good = check_snapshot(check, b'[' + b','.join([second, first, first]) + b']', inputs=inputs,
                              include_input_identity=True)
        wrong = check_snapshot(check, b'[' + b','.join([second, first, second]) + b']', inputs=inputs,
                               include_input_identity=True)
        self.assertTrue(good['passed'])
        self.assertFalse(wrong['passed'])
        self.assertIn('1 missing, 1 extra', wrong['evidence'])
        self.assertEqual(good['input_rows_sha256'], wrong['input_rows_sha256'])
        for invalid in (b'{"case":"two","arm":"B"}', b'{"case":"two","repeat":true,"arm":"B"}',
                        b'{"case":"wrong","case":"two","repeat":1,"arm":"B"}', b'["two",1,"B"]',
                        b'{"case":"two","repeat":1,"arm":"B","status":NaN}'):
            with self.subTest(invalid=invalid):
                self.assertFalse(check_snapshot(check, b'[' + b','.join([invalid, first, first]) + b']',
                                                inputs=inputs)['passed'])
        with self.assertRaises(ValueError):
            check_snapshot(check, b'[]', inputs={'manifest.json': b'{"schedule":[["one",1]]}'})
        with self.assertRaises(ValueError):
            check_snapshot(check, b'[]', inputs={'manifest.json': b'{"schedule":[["one",1.0,"A"]]}'})
        with self.assertRaises(ValueError):
            check_snapshot(check, b'[]', inputs={'manifest.json': b'{"schedule":[["\\ud800",1,"A"]]}'})
        with self.assertRaisesRegex(ValueError, 'row_fields'):
            check_snapshot({**check, 'row_fields': ['case', 'case']}, b'[]', inputs=inputs)

    def test_multiset_order_duplicates_extras_types_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            check = {'text':'complete names','type':'json_multiset_equals','file':'result.json','path':['names'],'value':['Alpha','Beta']}
            for names, expected in [(['Beta','Alpha'],True),(['Alpha','Alpha'],False),(['Alpha'],False),
                                    (['Alpha','Beta','Gamma'],False),('Alpha',False)]:
                write_json(root/'result.json',{'names':names})
                self.assertEqual(check_one(root,check)['passed'],expected)
            check['value']=[True]
            write_json(root/'result.json',{'names':[1]})
            self.assertFalse(check_one(root,check)['passed'])
            (root/'result.json').unlink()
            self.assertFalse(check_one(root,check)['passed'])
            check['value']='invalid'
            with self.assertRaises(ValueError):check_one(root,check)
