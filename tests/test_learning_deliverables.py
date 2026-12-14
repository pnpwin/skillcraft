"""Exercise ordinary work through the actual Reflect, staging and publication path."""
import json
import unittest

from scripts import learning, learning_deliverables
from scripts.utils import write_json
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
    stale = False
    previous = ''

    def capture(self, harness='codex'):
        learning.observe(self.project, harness, 'session', 'delivery', 'user', self.request, [])
        learning.observe(self.project, harness, 'session', 'delivery', 'assistant', self.answer, [])

    def propose(self, prompt, output, model, **kwargs):
        self.calls.append('reflect')
        self.assertIn('directly inspectable', prompt)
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
        check = {'id': self.task_id, 'verdict': 'supported' if self.supported else 'insufficient',
                 'request': self.request, 'previous': self.previous,
                 'result': 'invented text' if self.broken_quote else self.answer,
                 'check': '9 divided by 12 is 0.75; both counts are visible.'}
        output.mkdir(parents=True)
        write_json(output / 'response.txt', {'checks': [check]})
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

    def test_unrelated_or_uninspectable_result_never_reaches_diff_review(self):
        self.enable(native=False)
        self.supported = False
        self.answer = 'I made the requested presentation and checked it.'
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

    def test_other_runtimes_personal_names_are_reserved_without_claiming_codex_coverage(self):
        from pathlib import Path
        from scripts.learning_reflection import _catalog
        self.enable(native=False)
        personal = Path.home() / '.hermes/skills/writing/report-owners'
        personal.mkdir(parents=True)
        (personal / 'SKILL.md').write_text(self.document('Personal guidance.'))
        reserved = set()
        catalog, _, _ = _catalog(self.config, {}, [], tasks=True, codex_reserved=reserved)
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
        self.assertIn('report-owners', _catalog(self.config, {}, [], tasks=True, codex_reserved=set())[0])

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
