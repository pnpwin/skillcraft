import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import test_learning_task_review
from scripts import learning, learning_task_target
from scripts.utils import tree_hash, write_json


class TaskTargetTests(unittest.TestCase):
    def run_ambiguous(self, *, update_focused=None, first_decision='draft', fail_focused=False):
        fixture = test_learning_task_review.TaskReviewTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.decision = first_decision
        related = fixture.project.parent / '.agents/skills/search-ledger'
        related.mkdir(parents=True)
        (related / 'SKILL.md').write_text(
            '---\nname: search-ledger\ndescription: Search account ledgers.\n---\nFind matching rows.\n',
            encoding='utf-8',
        )
        fixture.enable(existing=True)
        before = tree_hash(fixture.skill)
        unrelated_before = tree_hash(related)
        fixture.capture('west')
        fixture.capture('east')
        phases = []
        lesson_ids = []

        def propose(prompt, output, model, **kwargs):
            phases.append(output.name)
            lesson_ids.append(kwargs.get('lesson_id'))
            if output.name == 'reflector-target':
                self.assertTrue(lesson_ids[0])
                self.assertEqual(lesson_ids[0], lesson_ids[1])
                payload, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns"'):])
                self.assertEqual(payload['eligible_targets'], ['report-owners'])
                self.assertIn('search-ledger', [entry['name'] for entry in payload['catalog']])
                self.assertLessEqual(kwargs['timeout'], 180)
                if fail_focused:
                    return {'status': 'failed'}
            run = fixture.propose(prompt, output, model, **kwargs)
            response = output / 'response.txt'
            result = json.loads(response.read_text(encoding='utf-8'))
            if output.name == 'reflector':
                result['matches'] = ['search-ledger', 'report-owners']
            elif update_focused is not None:
                update_focused(result)
            write_json(response, result)
            return run

        with patch('scripts.runtime.run_model', side_effect=propose):
            fixture.batch()
        self.assertEqual(tree_hash(related), unrelated_before)
        return fixture, before, phases

    def test_selects_responsible_skill_and_runs_normal_independent_checks(self):
        fixture, before, phases = self.run_ambiguous()
        self.assertEqual(phases, ['reflector', 'reflector-target'])
        self.assertEqual(fixture.calls, ['reflect', 'reflect', 'review', 'catalog'])
        lesson = fixture.lesson()
        self.assertEqual(lesson['targets'], ['report-owners'])
        self.assertEqual(len(lesson['task_results']), 2)
        published, = learning.staged_candidates(fixture.config['state'])
        self.assertEqual(published['status'], 'applied_checked')
        self.assertNotEqual(tree_hash(fixture.skill), before)

    def test_wrong_skill_and_unmatched_anchor_keep_the_original_review(self):
        for update in (lambda result: result.update(matches=['search-ledger']),
                       lambda result: result.update(old_text='Text from a different skill.')):
            with self.subTest(update=update):
                fixture, before, phases = self.run_ambiguous(update_focused=update)
                lesson = fixture.lesson()
                self.assertEqual(phases, ['reflector', 'reflector-target'])
                self.assertEqual(lesson['status'], 'needs_review')
                self.assertEqual(lesson['targets'], ['report-owners', 'search-ledger'])
                self.assertEqual(len(lesson['task_results']), 2)
                self.assertIsNone(lesson['candidate_id'])
                self.assertEqual(tree_hash(fixture.skill), before)

    def test_failed_focus_preserves_checked_inputs(self):
        fixture, before, phases = self.run_ambiguous(fail_focused=True)
        self.assertEqual(phases, ['reflector', 'reflector-target'])
        self.assertEqual(len(fixture.lesson()['task_results']), 2)
        self.assertEqual(fixture.lesson()['status'], 'needs_review')
        self.assertEqual(tree_hash(fixture.skill), before)

    def test_target_selection_does_not_reuse_an_unfinished_response(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / 'reflector-target'

        def interrupted(prompt, output, model, **kwargs):
            write_json(output / 'request.json', {'prompt': prompt, 'harness': 'codex'})
            write_json(output / 'response.txt', {'decision': 'skip'})
            write_json(output / 'run.json', {'status': 'completed'})
            raise KeyboardInterrupt

        def select():
            return learning_task_target.focused_proposal(
                {}, {'turns': [], 'catalog': []}, {}, folder, 'codex', {}, 'offline', timeout=1, skill_name=None)

        with (patch('scripts.learning_worker.approved_runner'),
              patch('scripts.runtime.run_model', side_effect=interrupted) as model):
            with self.assertRaises(KeyboardInterrupt):
                select()
            self.assertIsNone(select())
            model.assert_called_once()

    def test_prompt_limits_stop_model_invocation(self):
        with patch.object(learning_task_target, 'MAX_PROMPT_BYTES', 1):
            fixture, before, phases = self.run_ambiguous()
        self.assertEqual(phases, [])
        self.assertIn('input limit', fixture.lesson()['reason'])
        self.assertEqual(tree_hash(fixture.skill), before)

        focused_proposal = learning_task_target.focused_proposal

        def capped_focused(*args, **kwargs):
            with patch.object(learning_task_target, 'MAX_PROMPT_BYTES', 1):
                return focused_proposal(*args, **kwargs)

        with patch.object(learning_task_target, 'focused_proposal', side_effect=capped_focused):
            fixture, before, phases = self.run_ambiguous()
        self.assertEqual(phases, ['reflector'])
        self.assertEqual(fixture.lesson()['status'], 'needs_review')
        self.assertEqual(len(fixture.lesson()['task_results']), 2)
        self.assertEqual(tree_hash(fixture.skill), before)

    def test_conflict_and_skip_in_either_phase_do_not_publish(self):
        for decision, status in (('conflict', 'needs_review'), ('skip', 'nothing_to_save')):
            for first in (True, False):
                with self.subTest(decision=decision, first=first):
                    fixture, before, phases = self.run_ambiguous(
                        first_decision=decision if first else 'draft',
                        update_focused=lambda result: result.update(decision=decision, matches=[]),
                    )
                    self.assertEqual(phases, ['reflector'] if first else ['reflector', 'reflector-target'])
                    self.assertEqual(fixture.lesson()['status'], status)
                    self.assertEqual(fixture.lesson().get('contradiction', False), decision == 'conflict')
                    self.assertEqual(tree_hash(fixture.skill), before)

    def test_home_destination_requires_eligibility_and_no_project_patch(self):
        catalog = {'home-report': {'skills': [{'description': 'Report account owners.', 'excerpt': ''}],
                                   'ambiguous': False}}
        proposal = {'matches': ['home-report'], 'old_text': '', 'new_text': '', 'name': '', 'skill_md': ''}
        self.assertEqual(learning_task_target.instruction_destinations({}, catalog, {}, {}, {}), {})
        destinations = learning_task_target.instruction_destinations({}, catalog, {}, {'home-report': {}}, {})
        self.assertTrue(learning_task_target.has_targeted_edit(proposal, destinations))
        self.assertFalse(learning_task_target.has_targeted_edit({**proposal, 'new_text': 'Change.'}, destinations))
