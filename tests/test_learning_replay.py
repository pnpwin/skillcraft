"""An explicit retry must never broaden the original approval or replace a decision."""
from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

from tests import test_learning_task_review as fixtures
from scripts import learning, learning_reflection, learning_replay, learning_task_review


class RetryTaskLessonTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.TaskReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.enable(existing=True)
        case.capture('west')
        case.capture('east')
        with patch.object(learning_reflection, '_draft', side_effect=ValueError('Needs inspection')):
            case.batch()
        self.original = case.lesson()
        self.assertEqual(self.original['status'], 'needs_review')
        self.ident = self.original['lesson_id']
        self.deadline = self.clock()

    def clock(self):
        return tuple(self.case.db.execute('SELECT * FROM learning_automation_schedule').fetchone())

    def retry(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            self.assertEqual(learning.main(['work', str(self.case.project), '--retry-lesson', self.ident]), 0)
        return json.loads(stream.getvalue())

    def test_explicit_replay_authenticates_the_same_inputs_and_is_idempotent(self):
        case = self.case
        self.assertEqual(case.calls, ['reflect'])
        self.assertEqual(self.retry()['status'], 'done')
        self.assertEqual(case.calls, ['reflect', 'reflect', 'review', 'catalog'])
        self.assertIn(case.step, (case.skill / 'SKILL.md').read_text())
        lessons = {row['id']: json.loads(row['lesson']) for row in case.db.execute('SELECT * FROM learning_lessons')}
        self.assertEqual(self.original, lessons[self.ident])
        new = lessons[learning_replay.identity(self.ident)]
        self.assertEqual(new['verification_status'], 'applied_checked')
        self.assertEqual(new['retry_of'], self.ident)
        self.assertEqual(new['considered_task_ids'], self.original['considered_task_ids'])
        self.assertEqual(self.retry()['status'], 'already_reflected')
        self.assertEqual(case.calls, ['reflect', 'reflect', 'review', 'catalog'])
        self.assertEqual(self.clock(), self.deadline)

    def test_rejects_changes_in_policy_or_source_and_invalid_ids_before_running(self):
        case = self.case
        for ident in ('x', '1' * 64):
            with self.assertRaises(ValueError):
                learning_replay.plan(case.config, case.db, ident)
        for setting in ({'automation_needs_approval': True}, {'fingerprint': 'changed'},
                        {'automation': {**case.config['automation'], 'ab_before_apply': True}}):
            with self.assertRaises(ValueError):
                learning_replay.plan({**case.config, **setting}, case.db, self.ident)
        case.db.execute("DELETE FROM observations WHERE kind='task'")
        with self.assertRaises(ValueError):
            learning_replay.plan(case.config, case.db, self.ident)
        self.assertEqual(case.calls, ['reflect'])

    def test_rejects_existing_candidate_contradiction_or_final_decision(self):
        case = self.case
        for field in ({'candidate_id': 'draft'}, {'contradiction': True}, {'status': 'nothing_to_save'}):
            case.db.execute('UPDATE learning_lessons SET lesson=?',
                            (json.dumps({**self.original, **field}),))
            with self.assertRaises(ValueError):
                learning_replay.plan(case.config, case.db, self.ident)
        self.assertEqual(case.calls, ['reflect'])

    def test_native_result_cannot_use_an_old_source_hash(self):
        lesson = {'task_results': {'1': 'result-one', '2': 'result-two'},
                  'rebase_source': {'dialogue_version': 'existing-snapshot', 'current_version': 'new-snapshot'}}
        candidate = {'kind': 'revision', 'name': 'report-owners', 'source_hash': 'existing-snapshot'}
        rows = [{'id': idx, 'details': json.dumps({'native_result': {
            'input': idx, 'events': [idx], 'checks': ['Checked result'], 'topic': 'report-owners',
            'family': 'report', 'skill': 'report-owners', 'version': 'existing-snapshot',
            'proof_hash': outcome,
        }})} for idx, outcome in ((1, 'result-one'), (2, 'result-two'))]
        learning_task_review.validate_native(rows, lesson, candidate)
        with self.assertRaisesRegex(ValueError, 'native checks no longer support'):
            learning_task_review.validate_native(rows, lesson, {**candidate, 'source_hash': 'new-snapshot'})

    def test_no_new_skill_when_replay_tries_to_change_target(self):
        case = self.case
        with patch('scripts.runtime.run_model') as model:
            def different(prompt, output, *args, **kwargs):
                self.assertIn('previous_suggestion', prompt)
                receipt = case.propose(prompt, output, *args, **kwargs)
                target = output / 'response.txt'
                data = json.loads(target.read_text())
                data.update(matches=[], name='unrelated', old_text='', new_text='')
                target.write_text(json.dumps(data))
                return receipt
            model.side_effect = different
            result = self.retry()
        self.assertEqual(result['status'], 'done')
        self.assertEqual(learning.staged_candidates(case.config['state']), [])
        self.assertEqual(case.calls, ['reflect', 'reflect'])
