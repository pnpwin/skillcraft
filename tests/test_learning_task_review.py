import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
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
        self.verdict = 'approve'
        self.enterContext(patch('scripts.runtime.run_model', side_effect=self.propose))
        self.enterContext(patch('scripts.learning_worker.run_model', side_effect=self.judge))
        self.enterContext(patch('scripts.learning_candidates.native_catalog_probe', return_value=self.catalog))

    def enable(self, *, existing=False, allow=True):
        if existing:
            self.skill.mkdir(parents=True)
            (self.skill / 'SKILL.md').write_text(self.document(self.old) + '<!-- keep -->\n')
        write_json(self.project / learning.CONFIG, self.policy)
        with redirect_stdout(io.StringIO()):
            args = ['enable', str(self.project)] + (['--allow-task-text'] if allow else [])
            self.assertEqual(learning.main(args), 0)
        self.config = learning.config_for(self.project)
        self.db = self.enterContext(learning.connection(self.config))

    def document(self, body):
        return ('---\nname: report-owners\ndescription: Report owners from the supplied account ledger.\n---\n'
                + body + '\n')

    def capture(self, label, *, repair=False, padding=''):
        prompt = f'Write a report of account owners from the supplied ledger: {label}.'
        answer = ('The first report missed a transfer. I corrected it. ' if repair else '')
        answer += padding + f'I kept the most recent owner for each account in {label}. The report matched the ledger.'
        learning.observe(self.project, 'codex', 'session', label, 'user', prompt, [])
        learning.observe(self.project, 'codex', 'session', label, 'assistant', answer,
                         learning.source_inventory(self.config),
                         tool_events=[{'tool': 'terminal', 'status': 'ok', 'completed': True, 'id': label}])

    def propose(self, prompt, output, model, **kwargs):
        self.calls.append('reflect')
        self.assertTrue(kwargs['text_only'])
        self.assertIn('examples', kwargs['output_schema']['required'])
        evidence, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
        examples = []
        turns = evidence['turns']
        for task in (turns[-2:] if self.last_two else turns):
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

    def test_ordinary_enrollment_keeps_inferred_text_private_even_after_two_successes(self):
        self.enable(allow=False)
        self.capture('west')
        self.capture('east')
        self.batch()
        self.assertEqual(self.calls, ['reflect'])
        self.assertIn('--allow-task-text', self.lesson()['verification_reason'])
        self.assertEqual(learning.staged_candidates(self.config['state'])[0]['status'], 'staged')
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.batch(10)['items'], [])

    def test_revoking_task_permission_during_review_stops_the_write(self):
        self.enable(existing=True)
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')

        def revoke(*args, **kwargs):
            result = self.judge(*args, **kwargs)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(learning.main(['enable', str(self.project)]), 0)
            return result

        with patch('scripts.learning_worker.run_model', side_effect=revoke):
            self.batch()
        self.assertEqual(self.calls, ['reflect', 'review'])
        self.assertEqual(tree_hash(self.skill), before)
        self.assertIn('--allow-task-text', self.lesson()['verification_reason'])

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

    def test_two_successes_in_one_session_publish_once_without_cases(self):
        self.enable()
        self.capture('west', padding='Checked row. ' * 45)
        self.capture('east', padding='Checked row. ' * 45)
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'review', 'catalog'], report)
        lesson = self.lesson()
        self.assertEqual(lesson['kind'], ['model_inference'])
        self.assertEqual(len(lesson['sources']), 2)
        self.assertIsNone(lesson['before_version'])
        self.assertEqual(lesson['benefit'], 'unmeasured')
        self.assertEqual(tree_hash(self.skill), lesson['applied_version'])
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(len(self.calls), 3)

    def test_reported_repair_waits_for_an_independent_success(self):
        self.enable(existing=True)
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
        self.assertEqual(self.calls, ['reflect', 'reflect', 'review', 'catalog'])
        self.assertNotEqual(tree_hash(self.skill), before)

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
        self.enable(existing=True)
        (self.skill / 'scripts').mkdir()
        (self.skill / 'scripts/owners.py').write_text('VALUE = "initial"\n')
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')
        self.batch()
        lesson = self.lesson()
        self.assertEqual(lesson['verification_status'], 'needs_review', lesson.get('verification_reason'))
        self.assertIn('explicit', lesson['verification_reason'])
        self.assertEqual(lesson['script_changes'], [relative])
        self.assertEqual(learning.staged_candidates(self.config['state'])[0]['status'], 'staged')
        self.assertEqual(self.calls, ['reflect'])
        self.assertEqual(tree_hash(self.skill), before)
        self.assertEqual(self.batch(10)['items'], [])
        self.assertEqual(tree_hash(self.skill), before)

    def test_inferred_script_revision_stays_private(self):
        self.check_script_draft('scripts/owners.py')

    def test_inferred_new_script_stays_private(self):
        self.check_script_draft('scripts/account.py')

    def test_inferred_reference_revision_stays_private(self):
        self.reference_path = 'references/owners.md'
        self.old += ' Read [owner rules](references/owners.md) before selecting an owner.'
        self.enable(existing=True)
        reference = self.skill / self.reference_path
        reference.parent.mkdir()
        reference.write_text('Inspect transfers.\n')
        before = tree_hash(self.skill)
        self.capture('west')
        self.capture('east')
        self.batch()
        lesson = self.lesson()
        self.assertEqual(lesson['verification_status'], 'needs_review', lesson.get('verification_reason'))
        self.assertIn('explicit owner apply', lesson['verification_reason'])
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

    def test_interrupted_reference_outside_default_roots_rolls_back_after_revocation(self):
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
        # Simulate an interrupted publication from before the resource restriction.
        with (patch('scripts.learning_script_apply.require_resource_authority'),
              patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                self.batch()
        self.assertIn(self.step, reference.read_text())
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
        self.enable()
        self.capture('north')
        report = self.batch()
        self.assertEqual(self.calls, ['reflect'], report)
        self.assertFalse(self.skill.exists())
        self.assertIn('second independent success', self.lesson()['reason'])
        self.assertEqual(self.batch(10)['items'], [])
        self.capture('south')
        self.batch(20)
        self.assertTrue(self.skill.is_dir())
        self.assertEqual(self.calls, ['reflect', 'reflect', 'review', 'catalog'])

    def test_made_up_result_cannot_support_a_decision(self):
        row = {'kind': 'task', 'id': 5, 'skill': None, 'version': None, 'independent': 'input',
               'details': json.dumps({'prompt': 'Fix the wrong total', 'answer': 'I tried again.'})}
        lesson = {'reason': 'Report defect', 'rule': 'Sum all rows', 'applies_when': 'Totals', 'source_ids': [5]}
        with self.assertRaisesRegex(ValueError, 'quotes'):
            learning_task_review.check_examples([row], lesson, [
                {'id': 5, 'input': 'total', 'failure': 'wrong total', 'result': 'It worked.'}])
