import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.codex_runner import _messages
from scripts.evidence import project_evidence
from scripts.grade import grade_run, validate_grading
from scripts.utils import write_json


class GraderContract(unittest.TestCase):
    def test_codex_judge_receives_result_printed_only_by_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = 'Verified subtotal: 42'
            row = {'prompt': 'Check the subtotal', 'expectations': ['The command confirms 42']}
            items = [
                {'id': 'cmd', 'type': 'commandExecution', 'command': 'python3 inputs/check.py',
                 'status': 'completed', 'exitCode': 0, 'aggregatedOutput': marker + '\npassword=fake-password'},
                {'id': 'final', 'type': 'agentMessage', 'phase': 'final_answer', 'text': 'Checked.'},
            ]
            write_json(root / 'messages.json', _messages({'directory': tmp, 'prompt': row['prompt']}, items, 'thread', 'turn'))
            write_json(root / 'run.json', {'status': 'completed'})
            (root / 'outputs').mkdir()
            (root / 'outputs' / '_response.txt').write_text('Checked.', encoding='utf-8')
            project_evidence(root)

            def judge(prompt, target, model, *, files, **kwargs):
                evidence = '\n'.join(Path(entry['source']).read_text() for entry in files if entry['role'] == 'evidence')
                self.assertIn(marker, evidence)
                self.assertNotIn('fake-password', evidence)
                self.assertNotIn(marker, prompt)
                target.mkdir()
                write_json(target / 'response.txt', {
                    'expectations': [{'text': row['expectations'][0], 'passed': True, 'evidence': marker}],
                    'eval_feedback': {'issues': []},
                })
                return {'status': 'completed'}

            with patch('scripts.grade.run_model', side_effect=judge) as run:
                grade = grade_run(root, row, judge_model='test-model', harness='codex')
            run.assert_called_once()
            self.assertEqual(grade['status'], 'completed')
            self.assertEqual(grade['summary']['passed'], 1)

    def test_mixed_payload_and_permission_status_cannot_be_masked_by_valid_json(self):
        for status in ['completed', 'permission_blocked']:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                write_json(root/'run.json', {'status': 'completed'})
                write_json(root/'outputs/root/package.json', {'name':'root'})
                write_json(root/'outputs/root/web/package.json', {'name':'web'})
                (root/'transcript.md').write_text('genuine evidence')
                row = {'prompt':'inspect files', 'expectations':['root', 'web'],
                       'checks':[{'text':'root','type':'json_equals','file':'root/package.json','path':['name'],'value':'root'}]}
                def judge(prompt, target, *args, **kwargs):
                    self.assertNotIn('outputs_dir', prompt)
                    self.assertIn('inputs/artifacts/root/web/package.json', prompt)
                    self.assertIn('inputs/evidence/transcript.md', prompt)
                    self.assertIn('"grade_expectations": ["web"]', prompt)
                    target.mkdir()
                    write_json(target/'response.txt', {'expectations':[{'text':'web','passed':True,'evidence':'nested file name is web'}],
                                                      'eval_feedback':{'issues':[]}})
                    return {'status':status}
                with patch('scripts.grade.run_model', side_effect=judge):
                    grade = grade_run(root, row, judge_model='test/model')
                self.assertEqual(grade['status'], 'completed' if status == 'completed' else 'error')
                self.assertEqual(grade['grader_contract']['version'], 2)

    def test_grading_checks_original_fixture_digest_before_comparing_rows(self):
        from hashlib import sha256

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            run, execution = base / 'evidence', base / 'workspace'
            source = execution / 'inputs/source.json'
            write_json(source, {'rows': ['source-canary', 'source-canary', 'other']})
            digest = sha256(source.read_bytes()).hexdigest()
            write_json(run / 'run.json', {'status': 'completed', 'execution_directory': str(execution),
                                          'fixtures': {'source.json': digest}})
            write_json(run / 'input-manifest.json', {'files': [{'destination': 'source.json', 'copied': str(source),
                                                               'sha256': digest, 'role': 'fixture'}]})
            write_json(run / 'outputs/report.json', {'rows': ['other', 'source-canary', 'source-canary']})
            row = {'prompt': 'Copy every row', 'expectations': ['Complete report'],
                   'checks': [{'text': 'Complete report', 'type': 'json_multiset_matches_input',
                               'file': 'report.json', 'path': ['rows'],
                               'input': {'file': 'source.json', 'path': ['rows']}}]}
            write_json(run / 'messages.json', [])
            grade = grade_run(run, row)
            self.assertEqual(grade['status'], 'completed')
            self.assertEqual(grade['summary']['passed'], 1)
            self.assertNotIn('source-canary', grade['expectations'][0]['evidence'])
            write_json(source, {'rows': ['other']})
            repeat = grade_run(run, row, grading_dir=base / 'repeat')
            self.assertEqual(repeat['status'], 'error')
            self.assertEqual(repeat['failure_stage'], 'checks')

    def test_missing_extra_and_nonboolean_verdicts_rejected(self):
        for rows in [[], [{'text':'extra','passed':True,'evidence':'x'}], [{'text':'a','passed':'true','evidence':'x'}]]:
            with self.assertRaises(ValueError):
                validate_grading({'expectations':rows}, ['a'])
