from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning
from scripts.learning_automation import automatic_policy
from scripts.learning_candidates import apply_candidate, stage_candidate, verify_candidate
from scripts.learning_controlled import publication_comparison
from scripts.learning_journal import _digest
from scripts.runtime import profile_settings
from scripts.utils import write_json
from tests import isolated_home


class PublicationComparisonTests(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(TemporaryDirectory())
        self.state = Path(state).resolve()
        self.workspace = self.state / 'verified'
        self.workspace.mkdir()
        self.benchmark = self.workspace / 'benchmark.json'
        self.arms = {'without_skill': None, 'with_skill': 'a' * 64, 'previous_skill': 'b' * 64}
        before, after = 'c' * 64, 'd' * 64
        self.record = {
            'schema_version': 1, 'id': 'demo-revision', 'name': 'demo', 'kind': 'revision',
            'status': 'applied_verified', 'candidate_hash': after, 'source_hash': before,
            'candidate_eval_hash': self.arms['with_skill'], 'source_eval_hash': self.arms['previous_skill'],
            'publication': {'active': True, 'event_id': f'demo-revision:{after}', 'name': 'demo',
                            'before_hash': before, 'after_hash': after},
            'promotion': {'pending': False, 'before_hash': before, 'after_hash': after},
            'verification': {'trusted_pass': True, 'reason': 'passed', 'candidate_hash': after,
                             'source_hash': before, 'workspace': str(self.workspace), 'report': str(self.benchmark)},
        }
        fixture_hashes = {'check': {'fixture.txt': 'e' * 64}}
        self.report = {
            'schema_version': 1, 'errors': 0, 'validation_errors': [], 'missing_runs': [], 'grading_selection': None,
            'metadata': {
                'schema_version': 1, 'kind': 'quality', 'skill_id': 'demo', 'harness': 'codex',
                'controlled_requested': True, 'controlled': True, 'environment_consistent': True,
                'candidate_hash': self.arms['with_skill'], 'model': 'test-model', 'profile_hash': None,
                'runtime': {'codex': '1.0'}, 'runtime_versions': ['1.0'], 'fixture_hashes': fixture_hashes,
                'configurations': {arm: {'role': arm, 'snapshot_hash': digest}
                                   for arm, digest in self.arms.items()},
                'evals': [{'id': 'check', 'prompt': 'fixture only'}], 'repeats': 2,
            },
            'provenance': {'source_workspace': str(self.workspace), 'composition': 'all planned runs',
                           'candidate_hash': self.arms['with_skill'], 'fixture_hashes': fixture_hashes,
                           'profile_hash': None, 'judge_profile_hash': None},
            'runs': [{
                'run': f'eval-check/{arm}/run-{repeat:03d}', 'run_id': f'{arm}-{repeat}', 'configuration': arm,
                'included': True, 'status': 'completed', 'grading_status': 'completed', 'quality_complete': True,
                'grading_attempt_id': 'legacy', 'grading_signature': 'f' * 64, 'rubric_hash': '1' * 64,
                'harness': 'codex', 'model': {'id': 'test-model'}, 'runner_hash': '2' * 64,
                'profile': {'controlled': True}, 'agent': 'skillcraft-eval', 'fixtures': fixture_hashes['check'],
                'pass_rate': quality, 'tokens': tokens,
            } for arm, quality, tokens in [('without_skill', 0.25, 50), ('with_skill', 0.75, 80),
                                           ('previous_skill', 0.5, None)] for repeat in (1, 2)],
            'deltas': {
                'without_skill': {'paired_pass_rate': {'n': 2, 'mean': 0.5},
                                  'paired_tokens': {'n': 2, 'mean': 30}, 'excluded_pairs': []},
                'previous_skill': {'paired_pass_rate': {'n': 2, 'mean': 0.25},
                                   'paired_tokens': {'n': 0, 'mean': None}, 'excluded_pairs': []},
            },
        }

    def seal(self):
        data = json.dumps(self.report).encode()
        self.benchmark.write_bytes(data)
        self.record['verification']['report_hash'] = hashlib.sha256(data).hexdigest()

    def test_revision_reads_only_sealed_paired_metrics(self):
        self.seal()
        result = publication_comparison(self.state, self.record)
        self.assertEqual(result['basis'], 'publication_verification')
        self.assertEqual(result['dataset_scope'], 'verification_cases')
        self.assertEqual(result['comparisons'], {
            'without_skill': {
                'pairs': 2, 'pass_rate': {'with_skill': 0.75, 'baseline': 0.25, 'delta': 0.5},
                'tokens': {'with_skill': 80, 'baseline': 50, 'delta': 30},
                'tool_calls': {'with_skill': None, 'baseline': None, 'delta': None},
            },
            'previous_skill': {
                'pairs': 2, 'pass_rate': {'with_skill': 0.75, 'baseline': 0.5, 'delta': 0.25},
                'tokens': {'with_skill': 80, 'baseline': None, 'delta': None},
                'tool_calls': {'with_skill': None, 'baseline': None, 'delta': None},
            },
        })

    def test_controlled_opencode_allows_only_the_expected_skill_permissions(self):
        metadata = self.report['metadata']
        metadata.update(harness='opencode', model='provider/test-model', runtime={'opencode': '1.0'})
        for row in self.report['runs']:
            skill_id = 'demo' if row['configuration'] != 'without_skill' else None
            row.update(harness='opencode', model={'providerID': 'provider', 'id': 'test-model'},
                       profile=profile_settings(None, skill_id, harness='opencode'))
        self.seal()
        self.assertIsNotNone(publication_comparison(self.state, self.record))
        self.report['runs'][2]['profile']['permissions'].append(
            {'action': 'bash', 'resource': '*', 'effect': 'allow'})
        self.seal()
        self.assertIsNone(publication_comparison(self.state, self.record))

    def test_codex_desktop_and_hermes_use_the_recorded_harness_identity(self):
        metadata = self.report['metadata']
        metadata['requested_harness'] = 'chatgpt'
        self.seal()
        self.assertIsNotNone(publication_comparison(self.state, self.record))
        del metadata['requested_harness']
        metadata.update(harness='hermes', model='provider:test-model', runtime={'hermes': '1.0'})
        for row in self.report['runs']:
            row.update(harness='hermes', model={'provider': 'provider', 'id': 'test-model'},
                       response_models=['served-model'])
        self.seal()
        self.assertIsNotNone(publication_comparison(self.state, self.record))
        self.report['runs'][-1]['response_models'] = ['fallback-model']
        self.seal()
        self.assertIsNone(publication_comparison(self.state, self.record))

    def test_partial_token_observations_do_not_claim_a_cohort_mean(self):
        self.report['runs'][0]['tokens'] = None
        self.report['deltas']['without_skill']['paired_tokens']['n'] = 1
        self.seal()
        result = publication_comparison(self.state, self.record)
        comparison = result['comparisons']['without_skill']
        self.assertEqual(comparison['pairs'], 2)
        self.assertEqual(comparison['tokens'], {'with_skill': 80, 'baseline': None, 'delta': None})

    def test_verified_periodic_publication_labels_combined_cases_as_mixed(self):
        self.record['verification']['reason'] = 'periodic_independent_gain'
        self.seal()
        result = publication_comparison(self.state, self.record)
        self.assertEqual(result['dataset_scope'], 'mixed_training_holdout')
        self.assertIsNone(result.get('independent_gain'))
        self.record['verification']['trusted_pass'] = False
        self.assertIsNone(publication_comparison(self.state, self.record))

    def test_rejects_changed_report_and_publication_bindings(self):
        self.seal()
        self.benchmark.write_bytes(self.benchmark.read_bytes() + b' ')
        self.assertIsNone(publication_comparison(self.state, self.record))
        self.seal()
        for section, key, value in [
                (None, 'status', 'verified'),
                ('publication', 'active', False),
                ('publication', 'after_hash', '0' * 64),
                ('promotion', 'before_hash', '0' * 64),
                ('promotion', 'pending', True),
                ('verification', 'candidate_hash', '0' * 64),
                ('verification', 'source_hash', '0' * 64),
                ('verification', 'trusted_pass', 1)]:
            with self.subTest(section=section, key=key):
                record = deepcopy(self.record)
                target = record[section] if section else record
                target[key] = value
                self.assertIsNone(publication_comparison(self.state, record))

    def test_rejects_escape_and_symlinked_workspace_or_report(self):
        self.seal()
        with TemporaryDirectory() as external:
            external = Path(external).resolve()
            outside = external / 'benchmark.json'
            outside.write_bytes(self.benchmark.read_bytes())
            verification = self.record['verification']
            verification.update(workspace=str(external), report=str(outside))
            self.assertIsNone(publication_comparison(self.state, self.record))
            alias = self.state / 'alias'
            alias.symlink_to(external, target_is_directory=True)
            verification.update(workspace=str(alias), report=str(alias / 'benchmark.json'))
            self.assertIsNone(publication_comparison(self.state, self.record))
            verification.update(workspace=str(self.workspace), report=str(self.benchmark))
            self.benchmark.unlink()
            self.benchmark.symlink_to(outside)
            self.assertIsNone(publication_comparison(self.state, self.record))

    def test_rejects_incomplete_or_incomparable_benchmark_even_with_matching_hash(self):
        untouched = self.report
        cases = [
            ('missing arm run', lambda report: report['runs'].pop()),
            ('duplicate coordinate', lambda report: report['runs'].append(report['runs'].pop(0) | {
                'run': report['runs'][0]['run']})),
            ('plan rows', lambda report: report['metadata']['evals'].append({'id': 'other'})),
            ('excluded run', lambda report: report['runs'][0].update(included=False)),
            ('unfinished grading', lambda report: report['runs'][0].update(quality_complete=False)),
            ('grader mismatch', lambda report: report['runs'][0].update(grading_signature='0' * 64)),
            ('model mismatch', lambda report: report['runs'][0].update(model={'id': 'other'})),
            ('runner mismatch', lambda report: report['runs'][0].update(runner_hash='0' * 64)),
            ('profile mismatch', lambda report: report['runs'][0]['profile'].update(other=True)),
            ('fixture mismatch', lambda report: report['runs'][0].update(fixtures={'fixture.txt': '0' * 64})),
            ('invalid quality', lambda report: report['runs'][0].update(pass_rate=1.5)),
            ('invalid usage', lambda report: report['runs'][0].update(tokens=True)),
            ('version drift', lambda report: report['metadata']['runtime_versions'].append('2.0')),
            ('missing control proof', lambda report: report['metadata'].update(controlled=False)),
            ('selected subset', lambda report: report.update(grading_selection={})),
            ('candidate mismatch', lambda report: report['metadata'].update(candidate_hash='0' * 64)),
            ('source mismatch', lambda report: report['metadata']['configurations']['previous_skill'].update(
                snapshot_hash='0' * 64)),
            ('no-skill contaminated', lambda report: report['metadata']['configurations']['without_skill'].update(
                snapshot_hash='0' * 64)),
            ('wrong workspace', lambda report: report['provenance'].update(source_workspace='/elsewhere')),
            ('benchmark pair count', lambda report: report['deltas']['without_skill']['paired_pass_rate'].update(
                n=1)),
            ('benchmark token delta', lambda report: report['deltas']['without_skill']['paired_tokens'].update(
                mean=31)),
            ('benchmark exclusion', lambda report: report['deltas']['previous_skill']['excluded_pairs'].append(
                'incomplete pair')),
        ]
        for label, change in cases:
            with self.subTest(label=label):
                self.report = deepcopy(untouched)
                change(self.report)
                self.seal()
                self.assertIsNone(publication_comparison(self.state, self.record))

class PublicationStatusTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(isolated_home())
        self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch('scripts.runtime.run_model', side_effect=self.fail))
        self.project = self.home / 'work'
        self.project.mkdir()
        self.policy = automatic_policy('project', 'codex', 'test-model')
        self.policy['automation'].update(auto_apply=False, periodic_review={'enabled': False})
        self.enable()
        self.state = learning.config_for(self.project)['state']
        self.evals = self.home / 'evals.json'
        write_json(self.evals, [{'id': 'check', 'prompt': 'Write the result file.',
                                'expectations': ['correct result'],
                                'checks': [{'text': 'correct result', 'type': 'equals',
                                            'file': 'result.txt', 'value': 'yes'}]}])

    def cli(self, command):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(learning.main([command, str(self.project)]), 0)
        return json.loads(output.getvalue())

    def enable(self):
        write_json(self.project / learning.CONFIG, self.policy)
        self.cli('enable')

    def status(self):
        result = self.cli('status')
        self.assertTrue(all('publication_comparison' not in row for row in result['candidates']))
        return result['current_assessment']

    def stage(self, instruction, source=None):
        draft = self.home / 'draft'
        draft.mkdir(exist_ok=True)
        (draft / 'SKILL.md').write_text(
            '---\nname: demo\ndescription: Check a supplied result.\n---\n' + instruction + '\n')
        return stage_candidate(content_path=draft, name='demo', state_dir=self.state,
                               project_root=self.project, kind='revision' if source else 'new',
                               source_path=source)

    def verify(self, candidate, *, all_attached_pass=False):
        def executor(prompt, target, model, *, skill, **options):
            arm = target.parent.name
            run = {'run_id': str(target.relative_to(self.state)), 'status': 'completed', 'harness': 'codex',
                   'runner_hash': '2' * 64, 'model': {'id': model}, 'agent': 'skillcraft-eval', 'fixtures': {},
                   'profile': profile_settings(None, harness='codex'),
                   'environment': {'server_version': '1.0', 'background': [], 'plugins': [],
                                   'configuration_fingerprint': 'fixture', 'controlled': True}}
            passed = (skill is not None and
                      ('Write yes.' in (skill / 'SKILL.md').read_text() or all_attached_pass))
            write_json(target / 'run.json', run)
            (target / 'outputs').mkdir()
            (target / 'outputs/result.txt').write_text('yes' if passed else 'no')
            tokens = {'without_skill': 45, 'previous_skill': 60, 'with_skill': 90}
            write_json(target / 'usage.json', {'executor': {'total_tokens': tokens[arm]}})
            return run

        with (patch('scripts.run_quality_eval.run_model', side_effect=executor),
              patch.dict('os.environ', SKILLCRAFT_LEARNING_INTERNAL='1')):
            return verify_candidate(candidate_id=candidate['id'], state_dir=self.state, evals=self.evals,
                                    model='test-model', harness='codex', repeats=2)

    def publish(self, candidate):
        record = apply_candidate(candidate_id=candidate['id'], state_dir=self.state,
                                 project_root=self.project, manual=True)
        self.assertEqual(record['status'], 'applied_verified')
        self.assertTrue(record['publication']['active'])
        self.assertTrue(Path(record['publication']['after_path']).is_dir())
        return record

    def observe(self, turn, tokens):
        key = self.project, 'codex', f'session-{turn}', turn
        learning.observe(*key, 'user', 'What is the result for this fixture?', [], defer_feedback=True)
        inventory = learning.source_inventory(learning.config_for(self.project))
        learning.observe(*key, 'assistant', 'Result recorded.', inventory,
                         capture_facts={'journal': {'client': 'codex_cli',
                                                    'usage': {'input_tokens': tokens, 'output_tokens': 0}}})
        learning.observe(*key[:-1], f'{turn}-feedback', 'user',
                         'I verified it works.', [], target_turn=turn, defer_feedback=True)
        learning.observe(*key[:-1], f'{turn}-feedback', 'assistant', 'Acknowledged.', [])

    def test_status_separates_published_pairs_from_live_observations(self):
        candidate = self.stage('Check the file.')
        # The first publication needs an improvement against the no-skill arm.
        verified = self.verify(candidate, all_attached_pass=True)
        self.assertTrue(verified['trusted_pass'], verified['reason'])
        self.assertEqual(self.status()['publication_comparisons'], [])
        initial = self.publish(candidate)
        target = Path(initial['target_path'])
        source_id = _digest(str(target))
        assessment = self.status()
        self.assertEqual((assessment['versions'], assessment['comparisons']), ([], []))
        comparison, = assessment['publication_comparisons']
        self.assertEqual((comparison['source_id'], comparison['version']), (source_id, initial['candidate_hash']))
        self.assertEqual(set(comparison['comparisons']), {'without_skill'})
        self.assertEqual(comparison['comparisons']['without_skill']['tokens']['delta'], 45)

        self.observe('before', 17)
        previous, = self.status()['versions']
        revision = self.stage('Write yes.', source=target)
        refused = self.verify(revision, all_attached_pass=True)
        self.assertFalse(refused['trusted_pass'])
        self.assertEqual(refused['reason'], 'candidate_has_no_reproducible_deterministic_gain')
        self.assertEqual(self.status()['publication_comparisons'], [comparison])
        verified = self.verify(revision)
        self.assertTrue(verified['trusted_pass'], verified['reason'])
        self.assertEqual(verified['candidate']['verification']['quality_evidence']['baseline'], 'previous_skill')
        revision = self.publish(revision)
        self.observe('after', 21)

        benchmark = Path(revision['verification']['report'])
        record_path = self.state / 'candidates' / revision['id'] / 'candidate.json'
        saved_files = [benchmark, record_path, target / 'SKILL.md',
                       Path(revision['publication']['before_path']) / 'SKILL.md']
        saved = [path.read_bytes() for path in saved_files]
        assessment = self.status()
        reports = {row['candidate_id']: row for row in assessment['publication_comparisons']}
        published = reports[revision['id']]
        self.assertEqual(reports[initial['id']], comparison)
        self.assertEqual((published['basis'], published['dataset_scope'], published['harness']),
                         ('publication_verification', 'verification_cases', 'codex'))
        self.assertEqual((published['source_id'], published['version'], published['previous_version']),
                         (source_id, revision['candidate_hash'], initial['candidate_hash']))
        self.assertEqual({name: (row['pairs'], row['pass_rate']['delta'], row['tokens']['delta'])
                          for name, row in published['comparisons'].items()},
                         {'without_skill': (2, 1, 45), 'previous_skill': (2, 1, 30)})
        observed, = assessment['comparisons']
        self.assertEqual(observed['kind'], 'observational')
        self.assertEqual(observed['observed_change_per_loaded_task']['tokens'], 4)
        self.assertIsNone(observed['controlled_delta'])
        self.assertEqual({row['version']: (row['loaded_tasks'], row['resources']['tokens']['total'],
                                          row['task_outcomes']['success'], row['controlled_delta'])
                          for row in assessment['versions']},
                         {initial['candidate_hash']: (1, 17, 1, None), revision['candidate_hash']: (1, 21, 1, None)})
        old, = [row for row in assessment['versions'] if row['version'] == previous['version']]
        self.assertEqual(old['data_version'], previous['data_version'])

        original = saved[0]
        benchmark.write_bytes(original + b' ')
        after = self.status()
        self.assertEqual(after['publication_comparisons'], [comparison])
        self.assertEqual(after['comparisons'], assessment['comparisons'])
        self.assertEqual([row['data_version'] for row in after['versions']],
                         [row['data_version'] for row in assessment['versions']])
        self.assertEqual(benchmark.read_bytes(), original + b' ')
        benchmark.write_bytes(original)

        other = self.project / '.codex/skills/demo'
        other.mkdir(parents=True)
        (other / 'SKILL.md').write_bytes((target / 'SKILL.md').read_bytes())
        self.policy['skills'] = {'demo': {'source': '.codex/skills/demo'}}
        self.enable()
        self.assertEqual(self.status()['publication_comparisons'], [])
        self.policy['skills']['demo']['source'] = '.agents/skills/demo'

        self.policy['automation']['permissions'] = {'capture': False}
        self.enable()
        self.assertFalse(learning.observe(self.project, 'codex', 'opted-out', 'ignored', 'user',
                                          'An unrecorded task.', []))
        disabled = self.status()
        self.assertEqual(disabled['status'], 'disabled')
        self.assertEqual((disabled['versions'], disabled['publication_comparisons']), ([], []))
        del self.policy['automation']['permissions']

        self.policy['exclude'] = ['demo']
        self.enable()
        self.assertEqual(self.status()['publication_comparisons'], [])
        del self.policy['exclude']
        self.enable()
        restored = self.status()
        self.assertEqual({row['candidate_id']: row for row in restored['publication_comparisons']}, reports)
        self.assertEqual(restored['comparisons'], assessment['comparisons'])
        self.assertEqual([row['data_version'] for row in restored['versions']],
                         [row['data_version'] for row in assessment['versions']])
        self.assertEqual([path.read_bytes() for path in saved_files], saved)
