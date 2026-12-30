import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

from scripts import learning, learning_batch, learning_reflection, learning_task_review
from scripts.utils import tree_hash, write_json


class TaskReviewTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.enterContext(patch.object(learning, 'wake'))
        self.project = home / 'project'
        self.project.mkdir()
        self.skill = self.project / '.agents/skills/report-owners'
        self.old = 'Write a report of all owners from the supplied ledger.'
        self.step = 'Keep the most recent owner for each account.'
        self.policy = {'schema_version': 1, 'enabled': True, 'selection': 'all',
                       'automation': {'create': True, 'improve': True, 'reflect': True, 'auto_apply': True,
                                      'ab_before_apply': False, 'harnesses': {'codex': {'model': 'offline-test-model'}}}}
        self.calls = []
        self.decision = 'draft'
        self.last_two = False
        self.script_path = None
        self.reference_path = None
        self.single_file = False
        self.verdict = 'approve'
        # Comparisons bind run_model on first import. Load them before the
        # proposal patch so its responder cannot survive fixture cleanup.
        import_module('scripts.learning_history_repeated')
        self.enterContext(patch('scripts.runtime.run_model', side_effect=self.propose))
        self.enterContext(patch('scripts.learning_worker.run_model', side_effect=self.judge))
        self.enterContext(patch('scripts.learning_candidates.native_catalog_probe', return_value=self.catalog))

    def enable(self, *, existing=False, native=True, case_name='report-owners'):
        self.native = native
        if native:
            (self.project / 'outputs').mkdir()
            (self.project / 'evals').mkdir()
            self.policy['automation']['cases'] = {
                case_name: {'train': 'evals/train.json', 'holdout': 'evals/holdout.json'}}
            cases = []
            for label in ('west', 'east', 'north', 'south', 'central', 'held'):
                data = [label, label + '-last']
                write_json(self.project / 'evals' / f'{label}.json', data)
                cases.append({'id': label, 'native_artifact': True,
                              'prompt': f'Write a report of account owners from the supplied ledger: {label}.',
                              'files': [{'source': f'evals/{label}.json', 'destination': f'{label}.json'}],
                              'expectations': ['Include the latest owners.'],
                              'checks': [{'type': 'json_multiset_equals', 'file': f'{label}.json',
                                          'text': 'Include the latest owners.', 'value': data}]})
            write_json(self.project / 'evals/train.json', {'evals': cases[:-1]})
            write_json(self.project / 'evals/holdout.json', {'evals': cases[-1:]})
        if existing:
            self.skill.mkdir(parents=True)
            (self.skill / 'SKILL.md').write_text(self.document(self.old) + '<!-- keep -->\n')
        write_json(self.project / learning.CONFIG, self.policy)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        self.db = self.enterContext(learning.connection(self.config))

    def document(self, body):
        return ('---\nname: report-owners\ndescription: Report owners from the supplied account ledger.\n---\n'
                + body + '\n')

    def capture(self, label, *, repair=False, padding='', session='session'):
        prompt = f'Write a report of account owners from the supplied ledger: {label}.'
        answer = ('The first report missed a transfer. I corrected it. ' if repair else '')
        answer += padding + f'I kept the most recent owner for each account in {label}. The report matched the ledger.'
        learning.observe(self.project, 'codex', session, label, 'user', prompt, [])
        event = {'tool': 'terminal', 'status': 'ok', 'completed': True, 'id': f'{session}-{label}'}
        if self.native:
            write_json(self.project / 'outputs' / f'{label}.json', [label, label + '-last'])
            event['native_command'] = {'command': f"jq '.' evals/{label}.json > outputs/{label}.json",
                                       'output': '', 'cwd': str(self.project), 'exit_code': 0, 'start': 1, 'end': 2}
        bound = self.script_path or self.reference_path or not self.native
        learning.observe(self.project, 'codex', session, label, 'assistant', answer,
                         learning.source_inventory(self.config) if bound else [], tool_events=[event])

    def propose(self, prompt, output, model, **kwargs):
        self.calls.append('reflect')
        self.assertTrue(kwargs['text_only'])
        self.assertIn('examples', kwargs['output_schema']['required'])
        evidence, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
        examples = []
        turns = evidence['turns']
        if all(turn.get('result_only') for turn in turns):
            self.assertEqual([t['checked_input_number'] for t in turns], [1] if self.single_file else [1, 2])
            if self.single_file:
                self.assertIn('recomputed transformation', prompt)
            self.assertTrue(all('request_origin' not in t for t in turns))
        else:
            self.assertTrue(all('checked_input_number' not in t for t in turns))
        for task in (turns[-2:] if self.last_two else turns):
            if task.get('result_only') and task.get('verified_expectations'):
                examples.append({'id': task['id'], 'input': task['request'].split(' from ')[1].split('. ')[0],
                                 'result': task['verified_expectations'][0], 'failure': ''})
                continue
            label = task['request'].split(': ')[-1].rstrip('.')
            examples.append({'id': task['id'], 'input': label, 'result': 'The report matched the ledger.',
                             'failure': 'missed a transfer' if 'missed' in task['answer'] else ''})
        existing = self.skill.is_dir()
        proposal = {'decision': self.decision, 'reason': 'Selecting the last transfer resolves owner conflicts.',
                    'rule': self.step, 'applies_when': 'When reporting owners from a ledger.',
                    'source_ids': [item['id'] for item in examples], 'examples': examples,
                    'name': '' if existing else 'report-owners',
                    'skill_md': '' if existing else self.document(self.step),
                    'old_text': self.old if existing else '', 'new_text': self.old + ' ' + self.step if existing else ''}
        if existing:
            proposal['matches'] = ['report-owners']
            self.assertIn(self.old, prompt)
            if self.script_path:
                proposal.update(old_text='', new_text='', script_changes=[
                    {'path': self.script_path, 'content': 'VALUE = "latest"\n'}])
            if self.reference_path:
                proposal.update(old_text='', new_text='', reference_changes=[
                    {'path': self.reference_path, 'content': self.step + '\n'}])
        output.mkdir(parents=True)
        write_json(output / 'response.txt', proposal)
        return {'status': 'completed'}

    def judge(self, prompt, output, model, **kwargs):
        self.calls.append('review')
        self.assertTrue(kwargs['text_only'])
        payload = json.loads(prompt.split('\n', 1)[1])
        notes = payload['task_evidence']
        if any('is result-only.' in note for note in notes):
            self.assertEqual(sum('checked result:' in note for note in notes), 1 if self.single_file else 2)
            if self.single_file:
                self.assertIn('recomputed transformation', prompt)
                self.assertNotIn('Require two independent successful applications', prompt)
        else:
            self.assertTrue(any(note.startswith('Task ') and 'answer: ' in note for note in notes))
        if 'west' in str(notes):
            self.assertIn('account in west.', str(notes))
            self.assertIn('account in east.', str(notes))
        coverage = [{**{key: change[key] for key in ('change_id', 'source_anchor', 'candidate_anchor')},
                     'verdict': self.verdict, 'rationale': 'The cited report supports the edit.'}
                    for change in payload['changes']]
        output.mkdir(parents=True)
        write_json(output / 'response.txt', {'verdict': self.verdict, 'summary': 'Checked.', 'coverage': coverage})
        return {'status': 'completed'}

    def catalog(self, path, *, harness):
        self.calls.append('catalog')
        return {'path': str(path), 'harness': harness, 'hash': tree_hash(path)}

    def batch(self, days=0):
        config = learning.config_for(self.project)
        return learning_batch.run_batch(config, self.db, update=self.fail,
                                        now=datetime.now(timezone.utc) + timedelta(days=days))

    def lesson(self):
        row, = self.db.execute('SELECT lesson FROM learning_lessons').fetchall()
        return json.loads(row[0])

    def check_later_checked_proposal(self, *, existing):
        self.enable(existing=existing)
        self.native = False
        self.capture('red')
        self.capture('blue')
        self.batch()
        draft, = learning.staged_candidates(self.config['state'])
        self.assertEqual(draft['status'], 'staged')
        self.assertEqual(draft['lesson']['task_results'], {})
        private = self.config['state'] / 'candidates' / draft['id']
        original = tree_hash(private)
        self.native = True
        self.capture('west')
        self.capture('east')
        report = self.batch(10)
        self.assertEqual(self.calls, ['reflect', 'reflect', 'review', 'catalog'], report['items'])
        self.assertEqual(tree_hash(private), original)
        published, = [r for r in learning.staged_candidates(self.config['state']) if r['id'] != draft['id']]
        self.assertEqual(published['status'], 'applied_checked')
        self.assertEqual(len(published['lesson']['task_results']), 2)
        self.assertEqual(tree_hash(self.skill), published['candidate_hash'])
        self.assertEqual(self.batch(20)['items'], [])

    def test_private_draft_does_not_block_checked_creation(self):
        self.check_later_checked_proposal(existing=False)

    def test_private_draft_does_not_block_checked_revision(self):
        self.check_later_checked_proposal(existing=True)

    def test_private_draft_still_blocks_a_second_unverified_proposal(self):
        self.enable(native=False)
        self.capture('red')
        self.capture('blue')
        self.batch()
        self.capture('west')
        self.capture('east')
        self.batch(10)
        self.assertEqual(self.calls, ['reflect', 'reflect'])
        self.assertEqual(len(learning.staged_candidates(self.config['state'])), 1)
        self.assertFalse(self.skill.exists())

    def test_two_self_reports_without_native_checks_stay_private(self):
        self.enable(native=False)
        self.capture('west')
        self.capture('east')
        self.batch()
        self.assertEqual(self.calls, ['reflect'])
        self.assertIn('verified native results', self.lesson()['verification_reason'])
        self.assertEqual(learning.staged_candidates(self.config['state'])[0]['status'], 'staged')
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.batch(10)['items'], [])

    def test_losing_native_result_during_review_stops_the_write(self):
        self.enable(existing=True)
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')

        def revoke(*args, **kwargs):
            result = self.judge(*args, **kwargs)
            self.db.execute("DELETE FROM observations WHERE kind='success' AND turn='west'")
            self.db.commit()
            return result

        with patch('scripts.learning_worker.run_model', side_effect=revoke):
            self.batch()
        self.assertEqual(self.calls, ['reflect', 'review'])
        self.assertEqual(tree_hash(self.skill), before)
        self.assertEqual('needs_review', self.lesson()['verification_status'])

    def test_task_text_holds_enrollment_lock_through_the_catalog_swap(self):
        import fcntl
        import os
        from scripts import learning_candidates

        self.enable()
        self.capture('west')
        self.capture('east')
        rename = learning_candidates._rename_noreplace
        checked = []

        def observe_swap(staged, target):
            fd = os.open(self.project / learning.CONFIG.parent, os.O_RDONLY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                checked.append(target)
            finally:
                os.close(fd)
            rename(staged, target)

        with patch.object(learning_candidates, '_rename_noreplace', side_effect=observe_swap):
            self.batch()
        self.assertEqual(checked, [self.skill])
        self.assertEqual(tree_hash(self.skill), self.lesson()['applied_version'])

    def test_revocation_during_catalog_probe_rolls_back_before_confirmation(self):
        self.enable(existing=True)
        self.capture('north', repair=True)
        self.capture('south')
        before = tree_hash(self.skill)

        def revoke(path, *, harness):
            proof = self.catalog(path, harness=harness)
            self.assertNotEqual(proof['hash'], before)
            self.policy['automation']['permissions'] = {'publication': False}
            write_json(self.project / learning.CONFIG, self.policy)
            return proof

        with patch('scripts.learning_candidates.native_catalog_probe', return_value=revoke):
            self.batch()
        self.assertIn('catalog', self.calls)
        self.assertEqual(tree_hash(self.skill), before)
        record, = learning.staged_candidates(self.config['state'])
        self.assertEqual('rolled_back', record['status'])

    def test_single_native_result_waits_for_an_independent_input(self):
        self.enable()
        self.capture('west')
        self.assertEqual(self.batch()['items'], [])
        self.assertEqual(self.calls, [])
        self.capture('east')
        self.batch(10)
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])
        self.assertEqual(self.lesson()['applied_version'], tree_hash(self.skill))

    def test_focused_review_before_any_batch_also_reserves_a_single_result(self):
        self.enable()
        self.capture('west')
        report = learning_batch.run_batch(self.config, self.db, update=self.fail, reflect_topic='report-owners')
        self.assertEqual(report['items'], [])
        self.assertEqual(self.calls, [])
        self.capture('east')
        self.batch(10)
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def test_rerun_does_not_send_a_native_result_to_the_legacy_queue(self):
        self.enable()
        self.capture('west')
        (self.project / 'outputs/west.json').unlink()
        self.capture('west', session='repeat')
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM observations WHERE kind='success'").fetchone()[0], 2)
        self.assertEqual(self.batch()['items'], [])
        self.assertEqual(self.calls, [])
        self.capture('east')
        self.batch(10)
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])
        self.assertEqual(len(self.lesson()['sources']), 2)

    def check_files(self, path=None, *, single=False, reject=False):
        existing = path is not None
        self.single_file = single
        if path and path.startswith('scripts/'):
            self.script_path = path
        elif path and path.startswith('references/'):
            self.reference_path = path
            self.old += ' Read [owner rules](references/owners.md) before selecting an owner.'
        self.enable(existing=existing, native=False)
        self.assertFalse(self.config['automation'].get('cases'))
        for folder in ('evals', 'outputs'):
            (self.project / folder).mkdir()
        if self.reference_path or self.script_path:
            (self.skill / path).parent.mkdir()
            (self.skill / path).write_text('Inspect transfers.\n' if self.reference_path else 'VALUE = "initial"\n')
        before = tree_hash(self.skill) if existing else None
        for label in (('red',) if single else ('red', 'blue')):
            source = f'evals/{label}.json'
            target = f'outputs/{label}.json'
            rows = [{'account': label, 'version': 2, 'owner': 'latest'},
                    {'account': label, 'version': 1, 'owner': 'prior'},
                    {'account': 'other', 'version': 1, 'owner': 'stable'}]
            write_json(self.project / source, rows)
            prompt = (f'Read the JSON array from {source}. For each "account" keep the whole row with the greatest '
                      f'numeric "version", regardless of file order. Write the resulting JSON array to {target}.')
            learning.observe(self.project, 'codex', label, label, 'user', prompt, [])
            write_json(self.project / target, [rows[0], rows[2]])
            event = {'tool': 'command', 'status': 'unknown', 'completed': True, 'id': label,
                     'native_command': {'command': f"jq 'group_by(.account) | map(max_by(.version))' {source} > {target}",
                                        'output': '', 'cwd': str(self.project), 'exit_code': 0, 'start': 1, 'end': 2}}
            learning.observe(self.project, 'codex', label, label, 'assistant', 'A' * 900,
                             learning.source_inventory(self.config) if existing else [], tool_events=[event])
        if reject:
            self.verdict = 'reject'
        report = self.batch()
        if single and (self.reference_path or self.script_path or reject):
            self.assertEqual(self.calls, ['reflect', 'review'] if reject else ['reflect'], report['items'])
            self.assertEqual(before, tree_hash(self.skill))
            if not reject:
                self.assertEqual(self.lesson()['status'], 'needs_review')
                self.assertEqual(learning.staged_candidates(self.config['state']), [])
            return
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)
        lesson = self.lesson()
        self.assertEqual(lesson['verification_status'], 'applied_checked', lesson.get('verification_reason'))
        self.assertEqual(lesson['before_version'], before)
        self.assertEqual(lesson['applied_version'], tree_hash(self.skill))
        self.assertEqual(lesson['benefit'], 'unmeasured')
        if existing:
            self.assertIn('<!-- keep -->', (self.skill / 'SKILL.md').read_text())
        self.assertIn('latest' if self.script_path else self.step, (self.skill / (path or 'SKILL.md')).read_text())
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def test_file_pair_without_cases_creates_skill(self):
        self.check_files()

    def test_file_pair_without_cases_revises_text(self):
        self.check_files('SKILL.md')

    def test_file_pair_without_cases_revises_reference(self):
        self.check_files('references/owners.md')

    def test_file_pair_without_cases_revises_script(self):
        self.check_files('scripts/owners.py')

    def test_one_recomputed_transformation_can_support_a_narrow_text_revision(self):
        self.check_files('SKILL.md', single=True)

    def test_one_recomputed_transformation_requires_independent_review_for_creation(self):
        self.check_files(single=True)

    def test_one_recomputed_transformation_cannot_bypass_review(self):
        self.check_files('SKILL.md', single=True, reject=True)

    def test_one_recomputed_transformation_cannot_change_code(self):
        self.check_files('scripts/owners.py', single=True)

    def test_one_recomputed_transformation_cannot_change_references(self):
        self.check_files('references/owners.md', single=True)

    def test_two_native_successes_in_one_session_publish_once(self):
        self.enable()
        self.capture('west', padding='Checked row. ' * 45)
        self.capture('east', padding='Checked row. ' * 45)
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)
        lesson = self.lesson()
        self.assertEqual(lesson['kind'], ['verified_result'])
        self.assertEqual(len(lesson['task_results']), 2)
        self.assertEqual(len(lesson['sources']), 2)
        self.assertIsNone(lesson['before_version'])
        self.assertEqual(lesson['benefit'], 'unmeasured')
        self.assertEqual(tree_hash(self.skill), lesson['applied_version'])
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(len(self.calls), 3)

    def test_reported_repair_waits_for_an_independent_success(self):
        self.enable(existing=True, native=False)
        before = tree_hash(self.skill)
        self.capture('north', repair=True)
        self.batch()
        self.assertEqual(self.calls, ['reflect'])
        self.assertEqual(self.lesson()['status'], 'nothing_to_save')
        self.assertIn('second independent success', self.lesson()['reason'])
        self.assertEqual(tree_hash(self.skill), before)
        self.assertEqual(self.batch(10)['items'], [])
        self.capture('south')
        self.batch(20)
        self.assertEqual(self.calls, ['reflect', 'reflect'])
        self.assertEqual(tree_hash(self.skill), before)

    def test_failure_quote_alone_cannot_bypass_the_second_input(self):
        row = {'kind': 'task', 'id': 5, 'skill': None, 'version': None, 'independent': 'input',
               'details': json.dumps({'prompt': 'Read the wrong report', 'answer': 'I summarized it.'})}
        lesson = {'reason': 'Report defect', 'rule': 'Sum all rows', 'applies_when': 'Totals', 'source_ids': [5]}
        with self.assertRaises(learning_task_review.AwaitingRepeat):
            learning_task_review.check_examples([row], lesson, [
                {'id': 5, 'input': 'report', 'failure': 'wrong report', 'result': 'summarized'}])

    def test_corroborated_repair_revises_exact_skill_and_keeps_comment(self):
        self.enable(existing=True)
        before = tree_hash(self.skill)
        self.capture('north', repair=True)
        self.capture('south')
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)
        self.assertEqual(self.lesson()['before_version'], before)
        self.assertEqual((self.skill / 'SKILL.md').read_text(),
                         self.document(self.old + ' ' + self.step) + '<!-- keep -->\n')

    def check_script_draft(self, relative):
        self.script_path = relative
        self.enable(existing=True, native=False)
        (self.skill / 'scripts').mkdir()
        (self.skill / 'scripts/owners.py').write_text('VALUE = "initial"\n')
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')
        self.batch()
        lesson = self.lesson()
        self.assertEqual(lesson['verification_status'], 'needs_review', lesson.get('verification_reason'))
        self.assertIn('verified native results', lesson['verification_reason'])
        self.assertEqual(lesson['script_changes'], [relative])
        self.assertEqual(learning.staged_candidates(self.config['state'])[0]['status'], 'staged')
        self.assertEqual(self.calls, ['reflect'])
        self.assertEqual(tree_hash(self.skill), before)
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(tree_hash(self.skill), before)

    def prepare_native_resource(self, path):
        if path.startswith('scripts/'):
            self.script_path = path
        else:
            self.reference_path = path
            self.old += ' Read [owner rules](references/owners.md) before selecting an owner.'
        self.enable(existing=True)
        helper = self.skill / 'scripts/owners.py'
        helper.parent.mkdir()
        helper.write_text('VALUE = "initial"\n')
        if self.reference_path:
            reference = self.skill / self.reference_path
            reference.parent.mkdir()
            reference.write_text('Inspect transfers.\n')
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')
        return before

    def check_native_resource(self, path):
        before = self.prepare_native_resource(path)
        report = self.batch()
        lesson = self.lesson()
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)
        self.assertEqual(lesson['verification_status'], 'applied_checked', lesson.get('verification_reason'))
        self.assertEqual(lesson['before_version'], before)
        self.assertEqual(lesson['applied_version'], tree_hash(self.skill))
        self.assertIn(self.step if self.reference_path else 'latest', (self.skill / path).read_text())
        self.assertEqual(self.batch(10)['items'], [])

    def interrupt_checked_resource(self, path, *, existing=True):
        from scripts import learning_script_apply, learning_task_review

        if path == 'SKILL.md':
            self.enable(existing=existing)
            before = tree_hash(self.skill) if existing else None
            self.capture('west')
            self.capture('east')
            module, function = learning_task_review, 'publish_text'
        else:
            before = self.prepare_native_resource(path)
            module, function = learning_script_apply, 'publish_script_draft'
        publish = getattr(module, function)

        def stop_after_catalog(*args, **kwargs):
            result = publish(*args, **kwargs)
            self.assertEqual(result['status'], 'applied_checked')
            raise KeyboardInterrupt

        with patch.object(module, function, side_effect=stop_after_catalog):
            with self.assertRaises(KeyboardInterrupt):
                self.batch()
        self.assertNotIn('applied_version', self.lesson())
        self.assertNotEqual(tree_hash(self.skill), before)
        return before

    def check_completed_recovery(self, path):
        before = self.interrupt_checked_resource(path)
        published = tree_hash(self.skill)
        report = self.batch()
        lesson = self.lesson()
        self.assertEqual(lesson['verification_status'], 'applied_checked', lesson.get('verification_reason'))
        self.assertEqual(lesson['before_version'], before)
        self.assertEqual(lesson['applied_version'], published)
        self.assertEqual(tree_hash(self.skill), published)
        self.assertEqual(lesson['benefit'], 'unmeasured')
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)

    def test_reconcile_checked_text_before_lesson_commit(self):
        self.check_completed_recovery('SKILL.md')

    def test_reconcile_checked_script_before_lesson_commit(self):
        self.check_completed_recovery('scripts/owners.py')

    def test_reconcile_checked_reference_before_lesson_commit(self):
        self.check_completed_recovery('references/owners.md')

    def test_reconcile_checked_text_keeps_file_mode_change(self):
        self.check_mode_change('SKILL.md')

    def test_reconcile_checked_resource_preserves_a_later_mode_change(self):
        self.check_mode_change('scripts/owners.py')

    def test_reconcile_checked_resource_requires_original_snapshot_modes(self):
        self.check_mode_change('scripts/owners.py', backup=True)

    def check_mode_change(self, relative, *, backup=False):
        self.interrupt_checked_resource(relative)
        path = self.skill / relative
        if backup:
            path, = (self.config['state'] / 'promotion').glob('*/snapshots/before-*/' + relative)
        path.chmod((path.stat().st_mode & 0o777) ^ 0o100)
        changed = path.stat().st_mode
        self.batch()
        self.assertEqual(path.stat().st_mode, changed)
        self.assertEqual(self.lesson()['verification_status'], 'needs_review')
        self.assertNotIn('applied_version', self.lesson())
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def test_resume_does_not_recreate_skill_during_an_interrupted_rollback(self):
        from scripts import learning_candidates

        self.interrupt_checked_resource('SKILL.md', existing=False)
        candidate_id, = self.db.execute('SELECT candidate_id FROM learning_lessons').fetchone()
        rename = learning_candidates._rename_noreplace

        def stop_after_removal(*args):
            rename(*args)
            raise KeyboardInterrupt

        with patch.object(learning_candidates, '_rename_noreplace', side_effect=stop_after_removal):
            with self.assertRaises(KeyboardInterrupt):
                learning_candidates.rollback_candidate(candidate_id=candidate_id, state_dir=self.config['state'])
        self.assertFalse(self.skill.exists())
        self.batch()
        self.assertFalse(self.skill.exists())
        self.assertIn('rolled back', self.lesson()['verification_reason'])
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def test_resume_respects_rollback_between_catalog_check_and_lesson_commit(self):
        from scripts.learning_candidates import rollback_candidate

        before = self.interrupt_checked_resource('scripts/owners.py')
        candidate_id, = self.db.execute('SELECT candidate_id FROM learning_lessons').fetchone()
        rollback_candidate(candidate_id=candidate_id, state_dir=self.config['state'], enrolled_source=self.skill)
        self.assertEqual(tree_hash(self.skill), before)
        self.batch()
        self.assertEqual(tree_hash(self.skill), before)
        self.assertIn('rolled back', self.lesson()['verification_reason'])
        self.assertNotIn('applied_version', self.lesson())
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def test_reconcile_checked_resource_preserves_a_later_user_change(self):
        self.interrupt_checked_resource('scripts/owners.py')
        (self.skill / 'scripts/owners.py').write_text('# subsequent owner change\n')
        updated = tree_hash(self.skill)
        self.batch()
        self.assertEqual(tree_hash(self.skill), updated)
        self.assertEqual(self.lesson()['verification_status'], 'needs_review')
        self.assertNotIn('applied_version', self.lesson())
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def test_script_swap_holds_the_same_enrollment_lock_as_text(self):
        import fcntl
        import os
        from scripts import learning_promotion

        promote = learning_promotion.promote
        calls = []

        def observe_swap(*args, **kwargs):
            fd = os.open(self.project / learning.CONFIG.parent, os.O_RDONLY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                calls.append(args[0])
            finally:
                os.close(fd)
            return promote(*args, **kwargs)

        with patch.object(learning_promotion, 'promote', side_effect=observe_swap):
            self.check_native_resource('scripts/owners.py')
        self.assertEqual(calls, [self.skill])

    def test_checked_script_revision_publishes(self):
        self.check_native_resource('scripts/owners.py')

    def test_checked_new_script_publishes(self):
        self.check_native_resource('scripts/account.py')

    def test_checked_reference_revision_publishes(self):
        self.check_native_resource('references/owners.md')

    def test_inferred_script_revision_stays_private(self):
        self.check_script_draft('scripts/owners.py')

    def test_inferred_new_script_stays_private(self):
        self.check_script_draft('scripts/account.py')

    def test_inferred_reference_revision_stays_private(self):
        self.reference_path = 'references/owners.md'
        self.old += ' Read [owner rules](references/owners.md) before selecting an owner.'
        self.enable(existing=True, native=False)
        reference = self.skill / self.reference_path
        reference.parent.mkdir()
        reference.write_text('Inspect transfers.\n')
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')
        self.batch()
        lesson = self.lesson()
        self.assertEqual(lesson['verification_status'], 'needs_review', lesson.get('verification_reason'))
        self.assertIn('verified native results', lesson['verification_reason'])
        self.assertEqual(lesson['reference_changes'], [self.reference_path])
        self.assertEqual(learning.staged_candidates(self.config['state'])[0]['status'], 'staged')
        self.assertEqual(self.calls, ['reflect'])
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(tree_hash(self.skill), before)

    def test_text_only_revision_of_skill_with_scripts_is_still_eligible(self):
        self.enable(existing=True)
        helper = self.skill / 'scripts/owners.py'
        helper.parent.mkdir()
        helper.write_text('VALUE = "initial"\n')
        self.capture('north', repair=True)
        self.capture('south')
        self.batch()
        self.assertEqual(self.lesson()['verification_status'], 'applied_checked',
                         self.lesson().get('verification_reason'))
        self.assertEqual(helper.read_text(), 'VALUE = "initial"\n')

    def test_partial_citation_does_not_schedule_a_second_pass_without_fresh_evidence(self):
        self.enable()
        self.capture('north')
        self.capture('south', repair=True)
        self.capture('central')
        self.last_two = True
        self.batch()
        self.assertEqual(len(self.lesson()['sources']), 2)
        self.assertEqual(len(self.lesson()['considered_task_ids']), 3)
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def interrupt_revision(self):
        self.enable(existing=True)
        self.capture('north', repair=True)
        self.capture('south')
        with patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.batch()
        self.assertIn(self.step, (self.skill / 'SKILL.md').read_text())

    def test_recovery_verifies_receipt_against_backup_without_another_model_call(self):
        self.interrupt_revision()
        saved = tree_hash(self.skill)
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)
        self.assertEqual(saved, self.lesson()['applied_version'])

    def test_interrupted_swap_is_reconciled_even_if_auto_apply_is_revoked(self):
        self.interrupt_revision()
        self.policy['automation']['auto_apply'] = False
        write_json(self.project / learning.CONFIG, self.policy)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        config = learning.config_for(self.project)
        pending, = learning_reflection.plan(self.db, config, [])
        self.assertEqual(pending['operation'], 'reflect-verify')
        result = learning_reflection.evaluate(config, self.db, pending['topic'], {}, pending['rows'], 'next')
        self.assertEqual(result['status'], 'needs_review', result)
        self.assertEqual(self.calls, ['reflect', 'review'])
        self.assertEqual((self.skill / 'SKILL.md').read_text(), self.document(self.old) + '<!-- keep -->\n')

    def interrupt_reference(self):
        self.skill = self.project / 'enrolled/report-owners'
        del self.policy['selection']
        self.policy['automation']['create'] = False
        self.policy['skills'] = {'report-owners': {'source': 'enrolled/report-owners',
                                                   'editable': ['SKILL.md', 'references/*.md']}}
        self.reference_path = 'references/owners.md'
        self.old += ' Read [owner rules](references/owners.md) before selecting an owner.'
        self.enable(existing=True)
        reference = self.skill / self.reference_path
        reference.parent.mkdir()
        reference.write_text('Inspect transfers.\n')
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')
        # Interrupt after the verified reference swap and before the catalog probe.
        with patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.batch()
        self.assertIn(self.step, reference.read_text())
        return before

    def test_resume_respects_a_rollback_just_before_resource_apply(self):
        from scripts import learning_candidates

        before = self.interrupt_reference()
        apply = learning_candidates.apply_candidate

        def rollback_first(**kwargs):
            learning_candidates.rollback_candidate(candidate_id=kwargs['candidate_id'],
                                                   state_dir=kwargs['state_dir'], enrolled_source=self.skill)
            return apply(**kwargs)

        with patch.object(learning_candidates, 'apply_candidate', side_effect=rollback_first) as publication:
            self.batch()
        publication.assert_called_once()
        self.assertEqual(tree_hash(self.skill), before)
        self.assertNotIn('applied_version', self.lesson())

    def test_interrupted_reference_finishes_verification_on_the_next_batch(self):
        self.interrupt_reference()
        published = tree_hash(self.skill)
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)
        self.assertEqual(self.lesson()['applied_version'], published)
        self.assertEqual(self.lesson()['verification_status'], 'applied_checked')

    def test_interrupted_reference_rolls_back_if_evidence_disappears_during_recovery(self):
        from scripts import learning_script_apply

        before = self.interrupt_reference()
        publish = learning_script_apply.publish_script_draft

        def revoke(*args, **kwargs):
            self.db.execute("DELETE FROM observations WHERE kind='success' AND turn='west'")
            self.db.commit()
            return publish(*args, **kwargs)

        with patch.object(learning_script_apply, 'publish_script_draft', side_effect=revoke) as publication:
            self.batch()
        publication.assert_called_once()
        self.assertEqual(self.lesson()['verification_status'], 'needs_review')
        self.assertEqual(tree_hash(self.skill), before)

    def resume_revoked_batch(self):
        self.policy['automation']['auto_apply'] = False
        write_json(self.project / learning.CONFIG, self.policy)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        with patch('scripts.learning_candidates.apply_candidate', side_effect=AssertionError('unexpected apply')):
            report = self.batch()
        self.assertEqual(self.batch()['status'], 'not_due')
        self.assertEqual(report['items'][0]['result']['status'], 'approval_changed')
        return report['items'][0]['result']

    def test_batch_revocation_restores_pending_reference_before_next_interval(self):
        before = self.interrupt_reference()
        result = self.resume_revoked_batch()
        self.assertEqual(tree_hash(self.skill), before)
        self.assertEqual(result['recovery'], 'rolled_back')
        self.assertEqual(self.lesson()['verification_status'], 'rolled_back')
        self.assertEqual(self.calls, ['reflect', 'review'])

    def test_batch_revocation_recovers_separate_verification_item(self):
        before = self.prepare_native_resource('scripts/owners.py')
        with patch.object(learning_reflection, 'evaluate', return_value={'status': 'awaiting_review'}):
            self.batch()
        with patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.batch(10)
        pending, = self.db.execute("SELECT operation FROM learning_batch_items WHERE status='running'").fetchone()
        self.assertEqual(pending, 'reflect-verify')
        self.assertNotEqual(tree_hash(self.skill), before)
        result = self.resume_revoked_batch()
        self.assertEqual(tree_hash(self.skill), before)
        self.assertEqual(result['recovery'], 'rolled_back')
        self.assertEqual(self.calls, ['reflect', 'review'])

    def test_batch_revocation_removes_unverified_new_skill(self):
        self.enable()
        self.capture('west')
        self.capture('east')
        with patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.batch()
        self.assertTrue(self.skill.is_dir())
        self.resume_revoked_batch()
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.calls, ['reflect', 'review'])

    def test_batch_revocation_leaves_completed_publication_alone(self):
        self.interrupt_checked_resource('scripts/owners.py')
        published = tree_hash(self.skill)
        self.resume_revoked_batch()
        self.assertEqual(tree_hash(self.skill), published)
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'])

    def test_batch_revocation_keeps_later_owner_changes(self):
        self.interrupt_reference()
        (self.skill / self.reference_path).write_text('Later user edit.\n')
        updated = tree_hash(self.skill)
        result = self.resume_revoked_batch()
        self.assertEqual(tree_hash(self.skill), updated)
        self.assertEqual(result['recovery'], 'needs_review')
        self.assertEqual(self.calls, ['reflect', 'review'])

    def test_interrupted_reference_outside_default_roots_rolls_back_after_revocation(self):
        before = self.interrupt_reference()
        self.policy['automation']['auto_apply'] = False
        write_json(self.project / learning.CONFIG, self.policy)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        config = learning.config_for(self.project)
        pending, = learning_reflection.plan(self.db, config, [])
        result = learning_reflection.evaluate(config, self.db, pending['topic'], {}, pending['rows'], 'next')
        self.assertEqual(result['status'], 'needs_review', result)
        self.assertEqual(tree_hash(self.skill), before)

    def test_recovery_rejects_modified_receipt_and_restores_original(self):
        self.interrupt_revision()
        path, = (self.config['state'] / 'candidates').glob('*/candidate.json')
        record = json.loads(path.read_text())
        record['basic_checks']['review']['receipt_hash'] = '0' * 64
        write_json(path, record)
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'review'], report)
        self.assertEqual(self.lesson()['verification_status'], 'needs_review')
        self.assertEqual((self.skill / 'SKILL.md').read_text(), self.document(self.old) + '<!-- keep -->\n')

    def test_skip_and_review_refusal_leave_catalog_untouched(self):
        self.enable()
        self.decision = 'skip'
        self.capture('north')
        self.capture('central')
        self.batch()
        self.assertEqual(self.lesson()['status'], 'nothing_to_save')
        self.assertTrue(self.lesson()['reason'])
        self.assertFalse(self.skill.exists())
        self.decision = 'draft'
        self.verdict = 'reject'
        self.capture('south')
        report = self.batch(10)
        self.assertEqual(self.calls, ['reflect', 'reflect', 'review'], report)
        self.assertFalse(self.skill.exists())

    def test_single_success_does_not_authorize_publication(self):
        self.enable(native=False)
        self.capture('north')
        report = self.batch()
        self.assertEqual(self.calls, ['reflect'], report)
        self.assertFalse(self.skill.exists())
        self.assertIn('second independent success', self.lesson()['reason'])
        self.assertEqual(self.batch(10)['items'], [])
        self.capture('south')
        self.batch(20)
        self.assertFalse(self.skill.is_dir())
        self.assertEqual(self.calls, ['reflect', 'reflect'])

    def test_made_up_result_cannot_support_a_decision(self):
        row = {'kind': 'task', 'id': 5, 'skill': None, 'version': None, 'independent': 'input',
               'details': json.dumps({'prompt': 'Fix the wrong total', 'answer': 'I tried again.'})}
        lesson = {'reason': 'Report defect', 'rule': 'Sum all rows', 'applies_when': 'Totals', 'source_ids': [5]}
        with self.assertRaisesRegex(ValueError, 'quotes'):
            learning_task_review.check_examples([row], lesson, [
                {'id': 5, 'input': 'total', 'failure': 'wrong total', 'result': 'It worked.'}])
