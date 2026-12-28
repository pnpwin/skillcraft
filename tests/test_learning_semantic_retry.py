"""Procedure comparison resumes the same authorized request across workers."""
from contextlib import nullcontext
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import learning_after_turn as after, learning_dispatch as dispatch
from scripts import learning_history_repeated as repeated, learning_retries as retries, runtime
from scripts.learning_batch import _scope_hash
from scripts.learning_semantics import comparisons
from scripts.utils import write_json
from tests import isolated_home


class ProcedureComparisonRetryTests(TestCase):
    def setUp(self):
        self.enterContext(isolated_home())
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.config = {
            'root': root, 'state': root / 'state', 'scope': 'project',
            'activity_v1': True, 'continuous_v1': True, 'skills': {},
            'automation': {
                'reflect': True, 'continuous_learning': {'semantic_grouping': True},
                'scheduler': {'retry_transient_errors': True},
                'harnesses': {'opencode': {'model': 'fixture/demo'}},
            },
        }
        self.attempt = self.config['state'] / 'batches' / '1' / 'procedure-comparison'
        self.archive = self.attempt.with_name('procedure-comparison.retry-1')
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE learning_batches (id INTEGER PRIMARY KEY AUTOINCREMENT)')
        self.rows = [
            dict(skill='fixture', version='v', harness='opencode', session=str(idx), turn='t',
                 independent=str(idx), id=idx, topic=str(idx), witness=str(idx), multiple=False,
                 details=json.dumps({'prompt': request, 'answer': 'verified result'}))
            for idx, request in enumerate(('Check sample Alpha', 'Check sample Beta'), 1)
        ]
        self.eligible = list(self.rows)
        self.enterContext(patch('scripts.learning_tasks._entries', return_value=self.eligible))
        self.current = self.config
        self.prompts = []
        self.enterContext(patch('scripts.learning_scheduler.policy', return_value=True))
        self.enterContext(patch.object(dispatch.Worker, 'demand', return_value=None))
        self.enterContext(patch('scripts.learning_dispatch.before_attempt'))
        self.enterContext(patch('scripts.learning_turn_facts.turn_facts', return_value={}))
        self.enterContext(patch('scripts.learning_tasks._details', side_effect=lambda db, row: json.loads(row['details'])))
        self.enterContext(patch('scripts.learning_timing_background.job', side_effect=lambda *a, **k: nullcontext()))
        self.enterContext(patch.object(repeated, 'approved_runner', side_effect=lambda *a, **k: nullcontext()))
        self.enterContext(patch.object(runtime, '_run_once', side_effect=self.send))

    def group(self, *, background=True):
        with dispatch.automatic(self.config, self.db, background=background):
            return comparisons(self.config, self.db, lambda: self.current, _scope_hash(self.config),
                               early_witness='fixture-turn')(self.rows, set())

    def send(self, prompt, output, model, **kwargs):
        self.assertEqual(self.attempt, output)
        dispatch.current().grant(lambda: self.prompts.append((prompt, model, kwargs['harness'])))
        output.mkdir(parents=True)
        result = {'status': 'rate_limited' if len(self.prompts) == 1 else 'completed'}
        write_json(output / 'run.json', result)
        if result['status'] == 'completed':
            write_json(output / 'response.txt', {'lessons': [{
                'rule': 'Check the sample', 'applies_when': 'Sample verification',
                'reason': 'Both owner requests ask to check the sample.',
                'evidence': [{'source_id': idx, 'request_quote': request, 'outcome_quote': 'verified result'}
                             for idx, request in enumerate(('Alpha', 'Beta'), 1)],
            }]})
        return result

    def attempts(self):
        return [r[0] for r in self.db.execute('SELECT witness FROM after_turn_attempts ORDER BY witness')]

    def assert_resumed_once(self):
        base = 'fixture-turn:procedure-comparison'
        self.assertEqual([base], self.attempts())
        with patch.object(retries.time, 'sleep'):
            self.assertEqual({frozenset({'1', '2'})}, self.group())
        self.assertEqual([base, base + ':retry:procedure-comparison:0'], self.attempts())
        self.assertEqual(2, len(self.prompts))
        self.assertEqual(self.prompts[0], self.prompts[1])

    def exhaust_budget(self):
        with (patch.object(after, 'MAX_ATTEMPTS_PER_WINDOW', 1), patch.object(retries.time, 'sleep'),
              self.assertRaisesRegex(dispatch.Deferred, 'deferred_budget')):
            self.group()
        self.assertTrue((self.attempt / 'retry-pending.json').is_file())

    def test_budget_deferred_with_failure_at_stable_path(self):
        self.exhaust_budget()
        self.assert_resumed_once()

    def test_unrelated_batch_does_not_steal_the_original_retry(self):
        self.exhaust_budget()
        self.db.execute('INSERT INTO learning_batches DEFAULT VALUES')
        self.assert_resumed_once()
        self.assertEqual([(1,), (1,)], self.db.execute('SELECT batch_id FROM after_turn_attempts').fetchall())

    def test_worker_stops_after_archiving_failure(self):
        send = self.send

        def stop_before_sending_retry(prompt, output, model, **kwargs):
            if self.prompts:
                self.assertTrue((self.archive / 'retry-pending.json').is_file())
                dispatch.start_preparation(output, 'a' * 32)
                raise KeyboardInterrupt
            return send(prompt, output, model, **kwargs)

        with (patch.object(runtime, '_run_once', side_effect=stop_before_sending_retry),
              patch.object(retries.time, 'sleep'), self.assertRaises(KeyboardInterrupt)):
            self.group()
        self.assert_resumed_once()

    def test_changed_request_cannot_use_an_old_retry_receipt(self):
        self.exhaust_budget()
        self.rows[0]['details'] = json.dumps({'prompt': 'Check sample Gamma', 'answer': 'verified result'})
        self.assertEqual(set(), self.group())
        self.assertEqual(1, len(self.prompts))
        self.assertEqual(['fixture-turn:procedure-comparison'], self.attempts())
        self.assertTrue((self.attempt / 'retry-pending.json').is_file())

    def test_comparison_rechecks_selected_sources_on_retry_and_keeps_the_issued_attempt(self):
        def withdraw(_):
            self.eligible.pop()

        with patch.object(retries.time, 'sleep', side_effect=withdraw) as pause:
            self.assertIsNone(self.group())
        pause.assert_called_once()
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.attempts(), ['fixture-turn:procedure-comparison'])
        self.assertTrue((self.attempt / 'retry-pending.json').is_file())
        self.eligible[:] = self.rows
        self.assert_resumed_once()

    def test_profile_exit_recheck_keeps_a_completed_comparison_charge(self):
        self.check_profile_exit(background=True)

    def test_explicit_profile_exit_keeps_a_completed_comparison_charge(self):
        self.check_profile_exit(background=False)

    def check_profile_exit(self, *, background):
        from contextlib import contextmanager

        @contextmanager
        def profile(*args, **kwargs):
            yield
            self.eligible.pop()
            runtime.require_model_consent()

        def run(*args, **kwargs):
            if background:
                dispatch.current().grant(lambda: self.prompts.append('comparison'))
            else:
                self.prompts.append('comparison')
            return {'status': 'completed'}

        with (patch.object(repeated, 'approved_runner', profile),
              patch.object(runtime, '_run_once', run)):
            self.assertFalse(self.group(background=background))
        self.assertEqual(self.prompts, ['comparison'])
        self.assertEqual(self.attempts(), ['fixture-turn:procedure-comparison'])

    def test_explicit_worker_keeps_only_issued_attempt_after_reserved_retry_is_declined(self):
        from scripts.learning_scheduler_registry import InspectionStopped

        original = after.reserve_attempt
        reserved = []

        def reserve(db, witness, *args, **kwargs):
            result = original(db, witness, *args, **kwargs)
            if result == 'reserved':
                reserved.append(witness)
                if ':retry:' in witness:
                    self.current = {**self.config, 'automation_needs_approval': True}
            return result

        def run(*args, **kwargs):
            self.prompts.append('comparison')
            return {'status': 'rate_limited'}

        with (patch.object(after, 'reserve_attempt', side_effect=reserve),
              patch.object(runtime, '_run_once', run), patch.object(retries.time, 'sleep'),
              self.assertRaises(InspectionStopped), self.db):
            self.group(background=False)
        base = 'fixture-turn:procedure-comparison'
        self.assertEqual(reserved, [base, base + ':retry:procedure-comparison:0'])
        self.assertEqual(self.prompts, ['comparison'])
        self.assertEqual(self.attempts(), [base])

    def test_approval_is_rechecked_before_retry(self):
        from scripts.learning_scheduler_registry import InspectionStopped

        self.exhaust_budget()

        def revoke(_):
            self.current = {**self.config, 'automation_needs_approval': True}

        with patch.object(retries.time, 'sleep', side_effect=revoke) as pause, self.assertRaises(InspectionStopped):
            self.group()
        pause.assert_called_once()
        self.assertEqual(1, len(self.prompts))
        self.assertEqual(['fixture-turn:procedure-comparison'], self.attempts())
        self.assertTrue((self.attempt / 'retry-pending.json').is_file())

    def test_invalid_citation_in_retry_response_cannot_group_tasks(self):
        self.exhaust_budget()

        def complete_with_invalid_citation(prompt, output, model, **kwargs):
            run = self.send(prompt, output, model, **kwargs)
            response = json.loads((output / 'response.txt').read_text())
            response['lessons'][0]['evidence'][0]['request_quote'] = 'Beta'
            write_json(output / 'response.txt', response)
            return run

        with (patch.object(runtime, '_run_once', side_effect=complete_with_invalid_citation),
              patch.object(retries.time, 'sleep')):
            self.assertEqual(set(), self.group())
        self.assertEqual(2, len(self.prompts))
        self.assertEqual(2, len(self.attempts()))
