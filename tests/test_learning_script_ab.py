"""Text-only script A/B never attaches or executes either skill snapshot."""
import json
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import learning_script_ab as ab
from scripts import learning_worker
from scripts.utils import tree_hash


class StaticScriptABTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture_base = self.root / 'fixtures'
        self.fixture_base.mkdir()
        (self.fixture_base / 'input.txt').write_text('marker: approved\n', encoding='utf-8')
        self.previous = self.skill('previous', 'Keep the original instruction.\n')
        self.active = self.skill('active', 'Use the revised instruction.\n')
        self.runner = self.enterContext(patch.object(learning_worker, 'approved_runner',
                                                     side_effect=lambda *args, **kwargs: nullcontext()))
        self.case = {
            'id': 'case-one', 'prompt': 'Respond with the marker from the input file.',
            'files': [{'source': str((self.fixture_base / 'input.txt').resolve()), 'destination': 'input.txt'}],
            'expectations': ['response contains marker'],
            'checks': [{'text': 'response contains marker', 'type': 'contains', 'file': '_response.txt',
                        'value': 'marker: approved'}],
        }

    def skill(self, name, body):
        root = self.root / name
        root.mkdir()
        (root / 'SKILL.md').write_text(body, encoding='utf-8')
        return root

    def fake_run(self, prompt, output, model, **kwargs):
        output = Path(output)
        output.mkdir(parents=True)
        request = {
            'mode': kwargs['mode'], 'operation': kwargs['operation'], 'text_only': kwargs['text_only'],
            'attach_skill': kwargs['attach'], 'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'}],
            'preparation': kwargs['preparation'],
        }
        (output / 'request.json').write_text(json.dumps(request), encoding='utf-8')
        (output / 'messages.json').write_text('[]', encoding='utf-8')
        response = json.dumps({'answer': 'marker: approved\n', 'artifacts': []})
        (output / 'response.txt').write_text(f'```json\n{response}\n```\n', encoding='utf-8')
        return {'status': 'completed', 'attached': False, 'environment': {
            'server_version': 'test-runtime', 'background': False, 'plugins': [],
            'configuration_fingerprint': 'same-environment', 'controlled': True}}

    def evaluate(self, *, before_model=None, cases=None, fixture_base=None, expected_fixture_hashes=None):
        return ab.evaluate_static_pair(
            {}, 'fixture', {'with_skill': self.active, 'previous_skill': self.previous},
            [self.case] if cases is None else cases, self.root / 'result', 'codex', {'model': 'test-model'},
            repeats=2, timeout=1, fixture_base=fixture_base or self.fixture_base, before_model=before_model,
            expected_fixture_hashes=expected_fixture_hashes,
        )

    def test_workspace_relative_outputs_path_matches_existing_grade_check(self):
        fixture_root = (Path(__file__).resolve().parent / 'fixtures' / 'hermes-file-ab' /
                        'meeting-actions')
        case = json.loads((fixture_root / 'evals' / 'evals.json').read_text(encoding='utf-8'))['evals'][0]
        expected = 'owner,action,due\nIra,Review release notes,Friday\nSam,Schedule handoff,Monday'

        def artifact_run(prompt, output, model, **kwargs):
            result = self.fake_run(prompt, output, model, **kwargs)
            response = json.dumps({'answer': 'Saved outputs/actions.csv.', 'artifacts': [
                {'path': 'outputs/actions.csv', 'text': expected},
            ]})
            (Path(output) / 'response.txt').write_text(response, encoding='utf-8')
            return result

        with patch.object(ab, 'run_model', side_effect=artifact_run):
            result = self.evaluate(cases=[case], fixture_base=fixture_root)
        self.assertTrue(result['complete'])
        self.assertEqual([True] * 4, [row['checks'][case['checks'][0]['text']] for row in result['runs']])

    def test_fixture_relation_grades_static_arms_without_showing_the_check(self):
        from hashlib import sha256

        source = self.fixture_base / 'source.json'
        source.write_text('{"items":["one","two","two"]}', encoding='utf-8')
        case = {'id': 'relation', 'prompt': 'Copy every source record to report.json.',
                'files': [{'source': str(source.resolve()), 'destination': 'source.json'}],
                'expectations': ['Complete report'],
                'checks': [{'text': 'Complete report', 'type': 'json_multiset_matches_input',
                            'file': 'report.json', 'path': ['rows'],
                            'input': {'file': 'source.json', 'path': ['items']}}]}

        def artifact_run(prompt, output, model, **kwargs):
            self.assertNotIn('json_multiset_matches_input', prompt)
            result = self.fake_run(prompt, output, model, **kwargs)
            (Path(output) / 'response.txt').write_text(json.dumps({'answer': '', 'artifacts': [
                {'path': 'report.json', 'text': '{"rows":["two","one","two"]}'},
            ]}), encoding='utf-8')
            return result

        expected = {'relation': {'source.json': sha256(source.read_bytes()).hexdigest()}}
        with patch.object(ab, 'run_model', side_effect=artifact_run):
            result = self.evaluate(cases=[case], expected_fixture_hashes=expected)
        self.assertTrue(result['complete'])
        self.assertEqual([True] * 4, [row['checks']['Complete report'] for row in result['runs']])
        source.write_text('{"items":["other"]}', encoding='utf-8')
        with patch.object(ab, 'run_model', side_effect=artifact_run) as model:
            with self.assertRaisesRegex(ValueError, 'Approved fixture changed'):
                self.evaluate(cases=[case], expected_fixture_hashes=expected)
        model.assert_not_called()

    def test_outputs_root_alias_collisions_are_rejected(self):
        response = json.dumps({'answer': '', 'artifacts': [
            {'path': 'actions.csv', 'text': 'one'},
            {'path': 'outputs/actions.csv', 'text': 'two'},
        ]})
        with self.assertRaisesRegex(ValueError, 'colliding artifact paths'):
            ab._parse_artifacts(response, self.root / 'artifacts')

    def test_nested_outputs_directory_keeps_its_relative_path(self):
        root = self.root / 'artifacts'
        root.mkdir()
        response = json.dumps({'answer': '', 'artifacts': [
            {'path': 'outputs/outputs/actions.csv', 'text': 'nested'},
        ]})
        ab._parse_artifacts(response, root)
        self.assertEqual('nested', (root / 'outputs' / 'actions.csv').read_text(encoding='utf-8'))

    def test_runs_independent_tool_free_arms_and_scores_only_approved_checks(self):
        (self.active / 'empty.txt').touch()
        callback = []
        with patch.object(ab, 'run_model', side_effect=self.fake_run) as model:
            result = self.evaluate(before_model=lambda: callback.append('called'))
        self.assertTrue(result['complete'])
        self.assertEqual({'with_skill': tree_hash(self.active), 'previous_skill': tree_hash(self.previous)},
                         result['snapshot_hashes'])
        self.assertEqual(4, len(callback))
        self.assertEqual(4, model.call_count)
        self.assertEqual(1, self.runner.call_count)
        self.assertEqual(({}, 'codex', {'model': 'test-model'}), self.runner.call_args.args)
        self.assertEqual({'skill_name': 'fixture'}, self.runner.call_args.kwargs)
        self.assertIn('"empty.txt":""', model.call_args_list[0].args[0])
        for call in model.call_args_list:
            prompt = call.args[0]
            self.assertIn('marker: approved', prompt)
            self.assertIn('"artifacts":[]', prompt)
            self.assertNotIn('response contains marker', prompt)
            self.assertIsNone(call.kwargs['skill'])
            self.assertFalse(call.kwargs['attach'])
            self.assertEqual((), call.kwargs['files'])
            self.assertIsNone(call.kwargs['preparation'])
            self.assertTrue(call.kwargs['text_only'])
            self.assertEqual('optimizer', call.kwargs['mode'])
        comparison = result['comparisons']['previous_skill']
        self.assertEqual((2, 2), (comparison['paired'], comparison['expected']))
        self.assertEqual([2], [row['active_passes'] for row in comparison['checks']])
        saved = json.loads((self.root / 'result' / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(result['snapshot_hashes'], saved['snapshot_hashes'])

    def test_rejects_unscored_expectations_before_model_call(self):
        bad = {**self.case, 'expectations': ['response exists', 'unscored']}
        with patch.object(ab, 'run_model', side_effect=self.fake_run) as model:
            with self.assertRaisesRegex(ValueError, 'unscored or mismatched'):
                self.evaluate(cases=[bad])
        model.assert_not_called()

    def test_refuses_sensitive_projection_before_model_call(self):
        marked = self.active / 'api-notes.txt'
        marked.write_text('token = "synthetic-only"\n', encoding='utf-8')
        with patch.object(ab, 'run_model', side_effect=self.fake_run) as model:
            with self.assertRaisesRegex(ValueError, 'cannot be sent for script A/B'):
                self.evaluate()
        model.assert_not_called()

    def test_rejects_preparation_and_binary_fixtures_before_model_call(self):
        with patch.object(ab, 'run_model', side_effect=self.fake_run) as model:
            with self.assertRaisesRegex(ValueError, 'Unsupported preparation'):
                self.evaluate(cases=[{**self.case, 'preparation': [{'command': 'unsafe'}]}])
            (self.fixture_base / 'input.txt').write_bytes(b'\x00binary')
            with self.assertRaisesRegex(ValueError, 'binary'):
                self.evaluate()
        model.assert_not_called()

    def test_missing_frozen_input_after_path_check_pauses_before_static_comparison(self):
        from scripts import learning
        from scripts.inputs import checking_inputs
        from scripts.learning_scheduler_registry import InspectionStopped

        fixture = (self.fixture_base / 'input.txt').resolve()
        original = learning.read_regular

        def missing(path, **kwargs):
            if path == fixture:
                path.unlink()
            return original(path, **kwargs)

        with checking_inputs(lambda: None), patch.object(ab, 'run_model') as model:
            with patch.object(learning, 'read_regular', side_effect=missing), self.assertRaises(InspectionStopped):
                self.evaluate()
            fixture.write_bytes(b'\x00binary')
            with self.assertRaisesRegex(ValueError, 'binary'):
                self.evaluate()
        model.assert_not_called()

    def test_incomplete_or_tool_using_receipt_fails_closed(self):
        def tool_run(prompt, output, model, **kwargs):
            result = self.fake_run(prompt, output, model, **kwargs)
            (Path(output) / 'messages.json').write_text('[{"type":"tool"}]', encoding='utf-8')
            return result

        with patch.object(ab, 'run_model', side_effect=tool_run):
            result = self.evaluate()
        self.assertFalse(result['complete'])
        self.assertEqual(0, result['comparisons']['previous_skill']['paired'])
        self.assertTrue(all(not row['deterministic'] for row in result['comparisons']['previous_skill']['checks']))

    def test_rejects_unsafe_model_artifact_paths(self):
        def unsafe_run(prompt, output, model, **kwargs):
            result = self.fake_run(prompt, output, model, **kwargs)
            (Path(output) / 'response.txt').write_text(json.dumps({'answer': 'no', 'artifacts': [
                {'path': '../escape.txt', 'text': 'no'}]}), encoding='utf-8')
            return result

        with patch.object(ab, 'run_model', side_effect=unsafe_run):
            result = self.evaluate()
        self.assertFalse(result['complete'])
        self.assertTrue(any(row['status'] == 'error' for row in result['runs']))


if __name__ == '__main__':
    unittest.main()
