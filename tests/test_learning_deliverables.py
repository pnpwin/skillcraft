"""Exercise ordinary work through the actual Reflect, staging and publication path."""
from contextlib import redirect_stdout
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import learning, learning_deliverables, learning_reflection, learning_replay, learning_worker
from scripts.utils import tree_hash, write_json
from tests import test_learning_task_review as fixtures


class DeliverableTests(unittest.TestCase):
    # Reuse the temporary profile, native catalog double and diff-review fixture.
    setUp = fixtures.TaskReviewTests.setUp
    enable = fixtures.TaskReviewTests.enable
    document = fixtures.TaskReviewTests.document
    catalog = fixtures.TaskReviewTests.catalog
    batch = fixtures.TaskReviewTests.batch
    lesson = fixtures.TaskReviewTests.lesson
    request = 'Summarize the result of 9 accepted items out of 12 with the denominator.'
    answer = 'Accepted: 9/12 (75%).'
    basis = 'delivered'
    supported = True
    broken_quote = False
    split_requests = 0
    stale = False
    previous = ''
    rotate_source = False
    mutate_rebase = None
    current_instruction = 'Report each owner with the account identifier.'

    def capture(self, harness='codex'):
        learning.observe(self.project, harness, 'session', 'delivery', 'user', self.request, [])
        inventory = learning.source_inventory(self.config) if self.skill.is_dir() else []
        learning.observe(self.project, harness, 'session', 'delivery', 'assistant', self.answer, inventory)

    def propose(self, prompt, output, model, **kwargs):
        self.calls.append('reflect')
        self.assertIn('directly inspectable', prompt)
        self.assertIn('may change only SKILL.md', prompt)
        self.assertIn('limit of 350 characters', prompt)
        properties = kwargs['output_schema']['properties']
        self.assertNotIn('reference_changes', properties)
        self.assertNotIn('script_changes', properties)
        self.assertIn('keep its original requirement intact', prompt)
        self.assertIn('single short span for each example field', prompt)
        evidence, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
        task = next(item for item in evidence['turns'] if self.request == item['request'])
        self.task_id = task['id']
        proposal = {'decision': 'draft', 'reason': 'The numerator and denominator make the percentage auditable.',
                    'rule': 'Show both counts alongside the percentage.',
                    'applies_when': 'When reporting the fraction of accepted items.',
                    'source_ids': [task['id']], 'name': 'report-owners',
                    'skill_md': self.document('Show both counts alongside the percentage.'),
                    'old_text': '', 'new_text': '',
                    'examples': [{'id': task['id'], 'input': self.request, 'result': self.answer,
                                  'failure': self.previous, 'basis': self.basis}]}
        if self.skill.is_dir():
            old = self.old if self.rotate_source else self.current_instruction
            self.assertIn(old, prompt)
            proposal.update(matches=['report-owners'], name='', skill_md='', old_text=old,
                            new_text=old + ' Show both counts alongside the percentage.')
            if self.rotate_source:
                self.rotate_source = False
                path = self.skill / 'SKILL.md'
                path.write_text(path.read_text().replace(self.old, self.current_instruction))
        elif 'matches' in properties:
            proposal['matches'] = []
        output.mkdir(parents=True)
        write_json(output / 'response.txt', proposal)
        return {'status': 'completed'}

    def judge(self, prompt, output, model, **kwargs):
        if 'checks' not in kwargs['output_schema']['properties']:
            self.assertIn('Independently verify the proposed text', prompt)
            return fixtures.TaskReviewTests.judge(self, prompt, output, model, **kwargs)
        self.calls.append('outcome')
        self.assertTrue(kwargs['text_only'])
        self.assertNotIn('Show both counts alongside', prompt)
        if self.stale:
            self.db.execute("UPDATE observed_turns SET answer='no longer available' WHERE turn='delivery'")
            self.db.commit()
        if self.mutate_rebase == 'source':
            path = self.skill / 'SKILL.md'
            path.write_text(path.read_text() + 'A later manual edit.\n')
        elif self.mutate_rebase == 'dialogue':
            self.db.execute("UPDATE learning_lessons SET lesson=json_set(lesson, '$.dialogue_digest', 'damaged') "
                            "WHERE json_extract(lesson, '$.recovery')='rebase'")
            self.db.commit()
        check = {'id': self.task_id, 'verdict': 'supported' if self.supported else 'insufficient',
                 'request': self.request, 'previous': self.previous,
                 'result': 'invented text' if self.broken_quote else self.answer,
                 'check': '9 divided by 12 is 0.75; both counts are visible.'}
        if self.split_requests:
            self.split_requests -= 1
            check['request'] = 'Summarize the result\nwith the denominator.'
        output.mkdir(parents=True)
        write_json(output / 'response.txt', {'checks': [check]})
        write_json(output / 'run.json', {'status': 'completed', 'harness': 'codex'})
        write_json(output / 'usage.json', {'executor': {'total_tokens': 17}})
        return {'status': 'completed'}

    def test_one_delivered_result_publishes_only_after_two_reviews(self):
        self.enable(native=False)
        self.capture()
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome', 'review', 'catalog'], report['items'])
        self.assertEqual(self.lesson()['verification_status'], 'applied_checked')
        candidate, = learning.staged_candidates(self.config['state'])
        self.assertEqual(candidate['basic_checks']['binding'], learning_deliverables.BINDING)
        self.assertIn('both counts', (self.skill / 'SKILL.md').read_text())
        self.assertEqual(self.batch(3)['items'], [])

        # A later comparison must not inherit this fixture's proposal responder.
        from scripts import learning_history_repeated, runtime
        self.assertIsNot(learning_history_repeated.run_model, runtime.run_model)

    def test_only_the_delivered_independent_review_applies_to_the_read_version(self):
        from scripts.learning_outcomes import current_assessment

        self.current_instruction = self.old
        self.enable(existing=True, native=False)
        original = tree_hash(self.skill)
        self.capture()
        self.batch()
        candidate, = learning.staged_candidates(self.config['state'])
        self.assertNotEqual(candidate['candidate_hash'], original)

        def result():
            row, = current_assessment(self.db, self.config, candidates=[candidate])['versions']
            self.assertEqual(row['version'], original)
            self.assertEqual(row['instruction_effects']['unknown'], 1)
            return row['task_outcomes']['success']

        self.assertEqual(result(), 1)
        checks = candidate['basic_checks']
        saved = checks.pop('dialogue_review')
        self.assertEqual(result(), 0)  # A passed patch review alone proves nothing about the answer.
        checks['dialogue_review'] = saved
        self.db.execute("UPDATE messages SET excerpt='Another answer' WHERE role='assistant'")
        self.assertEqual(result(), 0)

    def _checked_delivery(self, verdict):
        from scripts import learning_benefit_judge as judge, learning_outcomes

        self.old = self.current_instruction = 'Show accepted and total as a fraction.'
        self.policy['automation']['benefit_judge'] = {
            'enabled': True, 'max_calls_24h': 2, 'max_input_bytes_24h': 64000}
        self.enable(existing=True, native=False)
        key = self.project, 'codex', 'session', 'delivery'
        learning.observe(*key, 'user', self.request, [])
        learning.observe(*key, 'assistant', self.answer, learning.source_inventory(self.config),
                         capture_facts={'journal': {'client': 'codex_cli'}})

        def evaluate(prompt, output, model, **kwargs):
            output.mkdir()
            write_json(output / 'response.txt', {
                'applied': True, 'task_outcome': verdict,
                'instruction_effect': 'harmed' if verdict == 'failure' else 'helped',
                'instruction': self.old, 'requirement': self.request, 'result': self.answer,
                'check': 'Compare the labelled fraction with the input.',
                'alternative': 'The task also asked for a denominator.', 'avoidable_work': 'unknown',
                'possible_error': 'unknown', 'improvement': 'none',
                'references': ['request', 'answer', 'instructions']})
            return {'status': 'completed'}

        def assess():
            judge.run_pending(self.config, self.db, reload_config=lambda: learning.config_for(self.project))
            candidates = learning.staged_candidates(self.config['state'])
            row, = learning_outcomes.current_assessment(self.db, self.config, candidates=candidates)['versions']
            return row

        with patch.object(judge, 'run_model', side_effect=evaluate) as model:
            if verdict:
                before = assess()
                self.assertEqual(before['task_outcomes'][verdict], 1)
            self.batch()
            after = assess()
            self.assertEqual(after['data_version'], assess()['data_version'])
            self.assertEqual(model.call_count, int(bool(verdict)))
        if verdict:
            self.assertEqual(after['methods'], {'judge': 1, 'reflect_review': 1})
            self.assertEqual((after['loaded_tasks'], after['applied_tasks']), (1, 1))
            self.assertLess(set(before['recent'][0]['event_ids']), set(after['recent'][0]['event_ids']))
        return after

    def test_reflect_after_conflicting_judge_preserves_both_checks_without_success(self):
        row = self._checked_delivery('failure')
        self.assertEqual((row['conflicts'], row['measured_tasks'], row['first_pass']), (1, 0, 0))
        self.assertEqual(row['task_outcomes']['unknown'], 1)
        self.assertEqual(row['instruction_effects']['unknown'], 1)
        checks = row['recent'][0]['independent_checks']
        self.assertEqual({c['method']: c['task_outcome'] for c in checks},
                         {'judge': 'failure', 'reflect_review': 'success'})

    def test_reflect_after_agreeing_judge_retains_attribution_without_double_counting(self):
        row = self._checked_delivery('success')
        self.assertEqual((row['conflicts'], row['measured_tasks'], row['first_pass']), (0, 1, 1))
        self.assertEqual(row['instruction_effects']['helped'], 1)

    def test_existing_reflect_verdict_needs_no_additional_judgment(self):
        self.assertEqual(self._checked_delivery(None)['methods'], {'reflect_review': 1})

    def incomplete(self, *, existing=True, twice=False, duplicate=False, **fields):
        self.current_instruction = self.old
        self.enable(existing=existing, native=False)
        self.capture()

        def propose(prompt, output, model, **kwargs):
            run = self.propose(prompt, output, model, **kwargs)
            path = output / 'response.txt'
            data = json.loads(path.read_text())
            if duplicate:
                data['source_ids'] *= 2
                write_json(path, data)
            elif twice or self.calls.count('reflect') == 1:
                data.update(fields or {'examples': []})
                write_json(path, data)
            return run

        self.enterContext(patch('scripts.runtime.run_model', side_effect=propose))
        self.enterContext(patch.object(learning_worker, 'wake'))
        self.batch()
        self.assertEqual(self.calls, ['reflect'])
        self.assertFalse(learning.staged_candidates(self.config['state']))
        return self.lesson()

    def test_empty_examples_get_one_fresh_decision_and_both_reviews(self):
        first = self.incomplete()
        self.assertEqual(first['status'], 'needs_review')
        self.assertIn('examples', first['reason'])
        self.assertNotIn('task_evidence', first)
        self.assertEqual(first['lesson_id'], learning_replay.automatic_lesson(self.config, self.db))
        learning_worker.work(self.config)
        latest, original = learning_reflection.lesson_view(self.config, self.db)
        self.assertEqual(original, first)
        self.assertEqual(latest['retry_of'], first['lesson_id'])
        self.assertEqual(latest['source_ids'], first['source_ids'])
        self.assertEqual(latest['task_evidence'][0]['result'], self.answer)
        self.assertEqual(latest['candidate_status'], 'applied_checked')
        self.assertEqual(self.calls, ['reflect', 'reflect', 'outcome', 'review', 'catalog'])
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def check_recovered_draft_stays_private(self, expected_calls):
        first = self.incomplete()
        before = tree_hash(self.skill)
        learning_worker.work(self.config)
        self.assertEqual(self.calls, expected_calls)
        latest, original = learning_reflection.lesson_view(self.config, self.db)
        self.assertEqual(original, first)
        self.assertEqual(latest['retry_of'], first['lesson_id'])
        self.assertEqual(latest['candidate_status'], 'staged')
        self.assertEqual(latest['verification_status'], 'needs_review')
        self.assertNotIn('applied_version', latest)
        self.assertEqual(tree_hash(self.skill), before)
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_recovered_examples_still_require_a_supported_outcome(self):
        self.supported = False
        self.check_recovered_draft_stays_private(['reflect', 'reflect', 'outcome'])

    def test_recovered_examples_still_require_an_approved_edit(self):
        self.verdict = 'reject'
        self.check_recovered_draft_stays_private(['reflect', 'reflect', 'outcome', 'review'])

    def test_empty_examples_twice_leave_no_candidate_or_third_attempt(self):
        self.incomplete(existing=False, twice=True)
        learning_worker.work(self.config)
        self.assertEqual(self.calls, ['reflect', 'reflect'])
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))
        self.assertFalse(learning.staged_candidates(self.config['state']))
        self.assertFalse(self.skill.exists())

    def test_ambiguous_quote_retry_cannot_start_another_comparison(self):
        related = self.project.parent / '.agents/skills/search-ledger'
        related.mkdir(parents=True)
        (related / 'SKILL.md').write_text(
            '---\nname: search-ledger\ndescription: Search account ledgers.\n---\nFind matching rows.\n')
        self.incomplete()

        def ambiguous(prompt, output, model, **kwargs):
            if output.name == 'reflector-target':
                self.calls.append('focus')
                return {'status': 'failed'}
            self.assertIn('search-ledger', prompt)
            run = self.propose(prompt, output, model, **kwargs)
            path = output / 'response.txt'
            data = json.loads(path.read_text())
            data['matches'].append('search-ledger')
            write_json(path, data)
            return run

        with patch('scripts.runtime.run_model', side_effect=ambiguous):
            learning_worker.work(self.config)
        self.assertEqual(self.calls, ['reflect', 'reflect'])
        self.assertFalse(learning.staged_candidates(self.config['state']))
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_empty_examples_do_not_override_opt_out(self):
        self.policy['automation']['continuous_learning'] = {'reconsider_on_new_evidence': False}
        self.incomplete()
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_empty_examples_do_not_retry_an_instruction_outside_editable_scope(self):
        self.policy.update(selection='explicit', skills={self.skill.name: {
            'source': str(self.skill.relative_to(self.project)), 'editable': ['references/*.md']}})
        self.policy['automation']['create'] = False
        self.incomplete()
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_missing_condition_is_not_a_quote_repair(self):
        first = self.incomplete(applies_when='')
        self.assertIn('applies_when', first['reason'])
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_duplicate_source_ids_do_not_collapse_to_a_valid_example(self):
        lesson = self.incomplete(duplicate=True)
        self.assertIn('source_ids', lesson['reason'])
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_insufficient_verdict_keeps_draft_private_without_quote_retry(self):
        self.enable(native=False)
        self.supported = False
        self.capture()
        self.batch()
        lesson, = learning_reflection.lesson_view(self.config, self.db)
        self.assertEqual(lesson['candidate_status'], 'staged')
        self.assertEqual(lesson['verification_status'], 'needs_review')
        self.assertIn('insufficient', lesson['verification_reason'])
        self.assertIn('staged', lesson['verification_reason'])
        self.assertNotIn(self.answer, lesson['verification_reason'])
        self.assertNotIn('applied_version', lesson)
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))
        self.assertEqual(self.calls, ['reflect', 'outcome'])
        self.assertFalse(self.skill.exists())

    def test_explicit_skip_does_not_need_examples_or_trigger_recovery(self):
        lesson = self.incomplete(decision='skip', source_ids=[], examples=[], reason=self.answer)
        self.assertEqual(lesson['status'], 'nothing_to_save')
        self.assertNotIn(self.answer, lesson['reason'])
        self.assertIn('verifiable', lesson['reason'])
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_covered_procedure_skip_is_not_reported_as_missing_proof(self):
        lesson = self.incomplete(decision='skip', source_ids=[], examples=[], reason='already_covered')
        self.assertEqual(lesson['status'], 'nothing_to_save')
        self.assertIn('already covered', lesson['reason'])
        self.assertNotIn('independent success', lesson['reason'])
        self.assertIsNone(learning_replay.automatic_lesson(self.config, self.db))

    def test_existing_skip_responses_keep_their_distinct_reasons(self):
        for reason, expected in (('Already covered.', 'already covered'),
                                 ('No reusable change', 'No reusable step'),
                                 ('Already covered. ' + self.answer, 'without a recognized reason')):
            with self.subTest(reason=reason):
                case = DeliverableTests()
                case.setUp()
                try:
                    lesson = case.incomplete(decision='skip', source_ids=[], examples=[], reason=reason)
                finally:
                    case.doCleanups()
                self.assertIn(expected, lesson['reason'])
                self.assertNotIn(self.answer, lesson['reason'])

    def stage_original_rebase(self):
        self.enable(existing=True, native=False)
        self.rotate_source = True
        historical_hash = tree_hash(self.skill)
        self.capture()
        self.batch()
        original = self.lesson()
        self.assertEqual(original['recovery'], 'rebase')
        fresh_hash = tree_hash(self.skill)
        self.assertNotEqual(historical_hash, fresh_hash)

        self.retry_args = ['work', str(self.project), '--retry-lesson', original['lesson_id']]
        return original, historical_hash, fresh_hash

    def retry(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(learning.main(self.retry_args), 0)
        return json.loads(output.getvalue())

    def test_rebase_preserves_original_dialogue_and_reviews_the_new_diff(self):
        original, historical_hash, fresh_hash = self.stage_original_rebase()
        self.retry()
        self.assertEqual(self.calls, ['reflect', 'reflect', 'outcome', 'review', 'catalog'])
        lessons = {row['id']: json.loads(row['lesson']) for row in self.db.execute('SELECT id,lesson FROM learning_lessons')}
        self.assertEqual(lessons[original['lesson_id']], original)
        retry = lessons[learning_replay.identity(original['lesson_id'])]
        self.assertEqual(retry['retry_of'], original['lesson_id'])
        self.assertEqual(retry['before_version'], fresh_hash)
        self.assertEqual(retry['verification_status'], 'applied_checked')
        observation, = self.db.execute("SELECT version FROM observations WHERE kind='task'").fetchall()
        self.assertEqual(observation['version'], historical_hash)
        candidate, = learning.staged_candidates(self.config['state'])
        self.assertEqual(candidate['source_hash'], fresh_hash)
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.skill))
        self.assertEqual(candidate['basic_checks']['rebase_source'], {
            'path': str(self.skill), 'dialogue_version': historical_hash, 'current_version': fresh_hash,
            'original_dialogue': original['dialogue_digest'],
        })
        self.assertIn(self.current_instruction + ' Show both counts', (self.skill / 'SKILL.md').read_text())
        self.assertEqual(self.retry()['status'], 'already_reflected')
        self.assertEqual(self.calls, ['reflect', 'reflect', 'outcome', 'review', 'catalog'])

    def test_rebase_refuses_later_manual_edit(self):
        self.stage_original_rebase()
        self.mutate_rebase = 'source'
        self.retry()
        self.assertEqual(self.calls, ['reflect', 'reflect', 'outcome'])
        current = (self.skill / 'SKILL.md').read_text()
        self.assertIn('A later manual edit.', current)
        self.assertNotIn('Show both counts', current)

    def test_rebase_rechecks_historical_dialogue_after_independent_outcome_review(self):
        _, _, fresh_hash = self.stage_original_rebase()
        self.mutate_rebase = 'dialogue'
        self.retry()
        self.assertEqual(self.calls, ['reflect', 'reflect', 'outcome'])
        self.assertEqual(tree_hash(self.skill), fresh_hash)

    def test_rebased_candidate_still_requires_approval_of_the_diff(self):
        _, _, fresh_hash = self.stage_original_rebase()
        self.verdict = 'reject'
        self.retry()
        self.assertEqual(self.calls, ['reflect', 'reflect', 'outcome', 'review'])
        self.assertEqual(tree_hash(self.skill), fresh_hash)

    def test_unrelated_or_uninspectable_result_never_reaches_diff_review(self):
        self.enable(native=False)
        self.supported = False
        self.answer = 'I made the requested presentation and checked it.'
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome'])
        self.assertFalse(self.skill.exists())

    def test_spliced_request_is_examined_again_and_both_calls_are_counted(self):
        self.enable(native=False)
        self.split_requests = 1
        self.capture()
        report = self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome', 'outcome', 'review', 'catalog'])
        self.assertEqual(self.lesson()['verification_status'], 'applied_checked')
        self.assertEqual(report['resources']['summary']['tokens']['known_sum'], 34)
        candidate, = learning.staged_candidates(self.config['state'])
        self.assertEqual(candidate['basic_checks']['dialogue_review']['checks'][0]['request'], self.request)

    def test_bad_request_quote_is_never_accepted_or_retried_twice(self):
        self.enable(native=False)
        self.split_requests = 2
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome', 'outcome'])
        self.assertFalse(self.skill.exists())

    def test_bad_request_quote_cannot_retry_after_source_changed(self):
        self.enable(native=False)
        self.split_requests = 1
        self.stale = True
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome'])
        self.assertFalse(self.skill.exists())

    def test_request_quote_retry_is_optional(self):
        self.policy['automation']['continuous_learning'] = {'reconsider_on_new_evidence': False}
        self.enable(native=False)
        self.split_requests = 1
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome'])
        self.assertFalse(self.skill.exists())

    def test_invented_review_quote_is_rejected(self):
        self.enable(native=False)
        self.broken_quote = True
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome'])
        self.assertFalse(self.skill.exists())

    def test_mismatched_correction_cannot_authorize_publication(self):
        self.enable(native=False)
        self.basis = 'correction'
        self.previous = 'A different answer.'
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect'])
        self.assertFalse(self.skill.exists())

    def test_mutated_source_after_outcome_review(self):
        self.enable(native=False)
        self.stale = True
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome'])
        self.assertFalse(self.skill.exists())

    def test_reject_diff_after_supported_result(self):
        self.enable(native=False)
        self.verdict = 'reject'
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect', 'outcome', 'review'])
        self.assertFalse(self.skill.exists())

    def test_unknown_home_names_cannot_authorize_creation(self):
        self.enable(native=False)
        personal = Path.home() / '.hermes/skills/report-owners'
        personal.mkdir(parents=True)
        (personal / 'SKILL.md').write_text(self.document('Personal guidance.'))
        self.capture()
        iterdir = Path.iterdir

        def unavailable(path):
            if path == personal.parent:
                raise OSError('temporary catalog error')
            return iterdir(path)

        with patch.object(Path, 'iterdir', unavailable):
            self.batch()
        self.assertFalse(self.skill.exists())
        self.assertFalse(learning.staged_candidates(self.config['state']))
        self.assertEqual(self.lesson()['status'], 'needs_review')
        self.assertNotIn('catalog', self.calls)

    def test_other_runtimes_personal_names_are_reserved_without_claiming_codex_coverage(self):
        from scripts.learning_reflection import _catalog
        self.enable(native=False)
        personal = Path.home() / '.hermes/skills/writing/report-owners'
        personal.mkdir(parents=True)
        (personal / 'SKILL.md').write_text(self.document('Personal guidance.'))
        reserved = set()
        catalog, _, _ = _catalog(self.config, {}, [], tasks=True, codex_only=True, reserved_names=reserved)
        self.assertNotIn('report-owners', catalog)
        self.assertIn('report-owners', reserved)
        self.assertIn('report-owners', _catalog(self.config, {}, [], tasks=True)[0])
        self.capture()
        self.batch()
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.lesson()['status'], 'needs_review')
        alias = Path.home() / '.agents/skills/report-owners'
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(personal)
        self.assertIn('report-owners', _catalog(self.config, {}, [], tasks=True, codex_only=True)[0])

    def test_no_publication_without_auto_apply(self):
        self.policy['automation']['auto_apply'] = False
        self.enable(native=False)
        self.capture()
        self.batch()
        self.assertEqual(self.calls, ['reflect'])
        self.assertFalse(self.skill.exists())

    def test_only_corrections_can_quote_the_preceding_request(self):
        previous = {'request': 'What percentage is 9 accepted out of 12?', 'answer': 'Accepted: 75%.'}
        source = {'id': 42, 'basis': 'correction', 'request': 'Include the denominator too.',
                  'previous_dialogue': previous, 'answer': self.answer, 'excerpt': '9/12 (75%)'}
        check = {'id': 42, 'verdict': 'supported', 'request': '9 accepted out of 12',
                 'result': self.answer, 'previous': previous['answer'], 'check': '9/12 is 75%.'}
        for quote in (check['request'], source['request']):
            assessment = {'checks': [dict(check, request=quote)]}
            self.assertEqual(learning_deliverables.verify([source], assessment), assessment)
        for material, invalid in (
                (dict(source, basis='delivered'), dict(check, previous='')),
                (source, dict(check, request='unrelated request')),
                (source, dict(check, request=previous['answer'])),
                (source, dict(check, previous='')),
                (source, dict(check, result=previous['answer']))):
            with self.subTest(material=material, invalid=invalid), self.assertRaises(ValueError):
                learning_deliverables.verify([material], {'checks': [invalid]})

    def test_review_schema_rejects_bad_types_and_duplicate_ids(self):
        material = [{'id': 42, 'basis': 'delivered', 'request': 'alpha', 'answer': 'beta', 'excerpt': 'beta'}]
        valid = {'id': 42, 'verdict': 'supported', 'request': 'alpha', 'result': 'beta', 'previous': '',
                 'check': 'Compare the two strings.'}
        for checks in ([valid, valid], [], [dict(valid, id=True)], [dict(valid, previous='oops')],
                       [dict(valid, check='')], [dict(valid, result='')], [dict(valid, request='unrelated')]):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                learning_deliverables.verify(material, {'checks': checks})
