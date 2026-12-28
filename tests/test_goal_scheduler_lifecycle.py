"""Run Learning's real scheduler and Reflect with a disposable Goal rollout."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
import time
import unittest
from unittest.mock import patch

from scripts import learning, learning_batch, learning_dispatch, learning_scheduler, learning_worker, runtime
from tests import test_learning_codex_continuity as goal


PAUSE = 'The first group has 5 entries. The second group still needs checking.'


class GoalSchedulerLifecycleTests(unittest.TestCase):
    def setUp(self):
        wake = learning.wake
        self.probe = goal.CodexGoalFixture()
        self.addCleanup(self.probe.doCleanups)
        self.probe.setUp()
        self.enterContext(patch.object(learning, 'wake', wake))
        # Keep follow-up work for the next observed scheduler tick.
        self.enterContext(patch.object(learning_worker, 'wake', return_value=None))
        self.enterContext(patch.object(learning_scheduler, '_launchagent_active', return_value=False))
        self.enterContext(patch.object(learning.subprocess, 'Popen', side_effect=self.run_scheduled_worker))
        self.enterContext(patch.object(runtime, 'run_model', side_effect=self.model))
        self.enterContext(patch.object(learning_worker, 'run_model', side_effect=AssertionError('unexpected reviewer')))
        self.enterContext(patch('scripts.learning_candidates.apply_candidate',
                                side_effect=AssertionError('unexpected publication')))
        self.now = time.time()
        self.enterContext(patch.object(time, 'time', side_effect=lambda: self.now))
        settings_path = self.probe.project / learning.CONFIG
        settings = json.loads(settings_path.read_text())
        settings['automation']['scheduler'] = {'enabled': True, 'idle_minutes': 1, 'drain_queue': True}
        settings_path.write_text(json.dumps(settings))
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.probe.project)]), 0)
        self.probe.config = learning.config_for(self.probe.project)
        self.probe.now = datetime.now(timezone.utc)
        self.calls = []
        self.expect_early = True
        self.after_first_send = None

    def run_scheduled_worker(self, command, **options):
        start = command.index('work')
        self.assertEqual(command[start:start+3], ['work', str(self.probe.project), '--scheduler'])
        fd, = options['pass_fds']
        self.assertEqual(command[-2:], ['--lock-fd', str(fd)])
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(command[start:-1] + [str(os.dup(fd))]), 0)
        return object()

    def model(self, prompt, output, model, **options):
        self.assertEqual(model, 'offline')
        self.assertTrue(options['text_only'])
        runtime.require_model_consent()
        reservation = learning_dispatch._reservation.get()
        if self.expect_early:
            self.assertIsNotNone(reservation)
            sent = []
            self.assertTrue(reservation.send(learning_dispatch.current().db, lambda: sent.append(True),
                                             lambda: True, None))
            self.assertEqual(sent, [True])
        else:
            self.assertIsNone(reservation)
        evidence, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
        self.calls.append([item['answer'] for item in evidence['turns']])
        if len(self.calls) == 1 and self.after_first_send:
            self.after_first_send()
        output.mkdir(parents=True)
        answer = {k: [] if v['type'] == 'array' else ''
                  for k, v in options['output_schema']['properties'].items()}
        answer.update(decision='skip', reason='No durable change warranted in this synthetic checkpoint.')
        (output / 'response.txt').write_text(json.dumps(answer))
        return {'status': 'completed'}

    def tick(self, name):
        self.now += 61
        report = learning_scheduler.tick()
        self.assertEqual(len(report['scopes']), 1, name)

    def pause(self):
        probe = self.probe
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE)[:1])
        self.assertEqual(probe.reconcile()['recovered'], 1)
        self.tick('missing-terminal')
        self.assertEqual(self.calls, [])
        probe.write(probe.end(goal.GOAL, PAUSE)[1:])
        self.tick('paused')
        self.assertEqual(self.calls, [[PAUSE]])

    def test_completed_goal_is_reviewed_after_the_pause_was_consumed(self):
        self.pause()
        probe = self.probe
        self.tick('replay-pause')
        self.assertEqual(self.calls, [[PAUSE]])
        probe.write([probe.status('active')] + probe.goal(goal.FINAL))
        self.tick('active-again')
        self.assertEqual(self.calls, [[PAUSE]])
        probe.write([probe.status('complete')] + probe.end(goal.FINAL))
        self.tick('completed')
        self.assertEqual(self.calls, [[PAUSE], [goal.ANSWER]])
        self.tick('replay-complete')
        self.assertEqual(self.calls, [[PAUSE], [goal.ANSWER]])
        with learning.connection(probe.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT count(DISTINCT independent) FROM observations '
                                        "WHERE kind='task'").fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_attempts').fetchone()[0], 2)

    def test_identical_final_answer_is_not_reviewed_or_charged_twice(self):
        self.pause()
        probe = self.probe
        probe.write([probe.status('active')] + probe.goal(goal.FINAL) + [probe.status('complete')] +
                    probe.end(goal.FINAL, PAUSE))
        self.tick('same-answer-completed')
        self.tick('same-answer-replay')
        self.assertEqual(self.calls, [[PAUSE]])
        with learning.connection(probe.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_attempts').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_queue').fetchone()[0], 1)

    def regular_review_due(self):
        self.expect_early = False
        with learning.connection(self.probe.config) as db:
            learning_batch.due(db, self.probe.config['automation'])
            past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            db.execute('UPDATE learning_automation_schedule SET next_due_at=?,last_started_at=NULL WHERE id=1', (past,))

    def test_same_checkpoint_from_scheduled_and_early_paths_is_reviewed_once(self):
        probe = self.probe
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE))
        self.assertEqual(probe.reconcile()['recovered'], 1)
        self.regular_review_due()
        self.tick('scheduled-before-early')
        self.tick('scheduled-consumed-pause')
        # The scheduled batch runs first and takes the exact same checkpoint.
        self.assertEqual(self.calls, [[PAUSE]])
        with learning.connection(probe.config) as db:
            scheduled, = db.execute("SELECT schedule_kind FROM learning_batches WHERE status='done'").fetchall()
            self.assertEqual(scheduled[0], 'scheduled')
        probe.write([probe.status('active')] + probe.goal(goal.FINAL) + [probe.status('complete')] +
                    probe.end(goal.FINAL, PAUSE))
        self.tick('same-result-after-scheduled')
        self.assertEqual(self.calls, [[PAUSE]])
        with learning.connection(probe.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_queue').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 1)

    def test_scheduled_admission_finishes_with_a_read_only_check_of_the_selected_goal(self):
        from scripts import learning_codex_continuity as continuity, learning_reflection

        probe = self.probe
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE))
        self.assertEqual(probe.reconcile()['recovered'], 1)
        self.regular_review_due()
        events = []
        sources, holdout = continuity._sources, learning_reflection._holdout_cases

        def read_sources(db, *args, **kwargs):
            owners = kwargs.get('owners')
            events.append(('selected' if owners else 'journal', db.in_transaction))
            return sources(db, *args, **kwargs)

        def read_holdout(*args, **kwargs):
            events.append(('holdout', None))
            return holdout(*args, **kwargs)

        def run(*args, **kwargs):
            events.clear()
            result = self.model(*args, **kwargs)
            self.assertIn(('holdout', None), events)
            self.assertEqual(events[-1], ('selected', False))
            return result

        with (patch.object(runtime, 'run_model', side_effect=run),
              patch.object(continuity, '_sources', side_effect=read_sources),
              patch.object(learning_reflection, '_holdout_cases', side_effect=read_holdout)):
            self.tick('select-goal')
            self.tick('admit')
        self.assertEqual(self.calls, [[PAUSE]])

    def test_scheduled_procedure_comparison_rechecks_home_before_admission(self):
        self.check_procedure_admission(scheduled=True)

    def test_queued_procedure_comparison_rechecks_the_selected_goal_before_admission(self):
        self.check_procedure_admission(scheduled=False)

    def check_procedure_admission(self, *, scheduled):
        from scripts import learning_home

        probe = self.probe
        other = 'The sample contains three distinct labels.'
        with patch.object(learning, 'wake'):
            learning.observe(probe.project, 'codex', 'other', 'first', 'user', 'List the unique labels.', [])
            learning.observe(probe.project, 'codex', 'other', 'first', 'assistant', other, [])
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE))
        self.assertEqual(probe.reconcile()['recovered'], 1)
        if scheduled:
            self.regular_review_due()
        else:
            with learning.connection(probe.config) as db:
                learning_batch.due(db, probe.config['automation'])
                future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
                db.execute('UPDATE learning_automation_schedule SET next_due_at=?,last_started_at=NULL WHERE id=1',
                           (future,))
        sent = []

        def compare(prompt, *args, **kwargs):
            if scheduled:
                home = {'selection': 'all', 'excluded_skills': ['local-only']}
                self.enterContext(patch.object(learning_home, 'home_configuration', return_value=home))
            else:
                probe.write([goal.event('thread_goal_cleared', threadId=goal.SESSION)])
            worker = learning_dispatch.current()
            with patch.object(worker, 'demand', return_value=None):
                worker.grant(lambda: sent.append('comparison'))
            return {'status': 'failed'}

        with patch('scripts.learning_history_repeated.run_model', side_effect=compare) as prepared:
            self.tick('select-goal')
            self.tick('compare')
        prepared.assert_called_once()
        self.assertIn(PAUSE, prepared.call_args.args[0])
        self.assertIn(other, prepared.call_args.args[0])
        self.assertEqual(sent, [])
        self.assertEqual(self.calls, [[other]] if scheduled else [])
        with learning.connection(probe.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_attempts').fetchone()[0], 0)

    def test_first_queued_review_rechecks_a_goal_cleared_while_waiting(self):
        self.check_first_admission(scheduled=False)

    def test_first_scheduled_review_rechecks_home_after_waiting(self):
        self.check_first_admission(scheduled=True)

    def check_first_admission(self, *, scheduled):
        from scripts import learning_home

        probe = self.probe
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE))
        self.assertEqual(probe.reconcile()['recovered'], 1)
        if scheduled:
            self.regular_review_due()

        def before_admission(*args, **kwargs):
            self.assertIn(PAUSE, args[0])
            if scheduled:
                home = {'selection': 'all', 'excluded_skills': ['local-only']}
                with patch.object(learning_home, 'home_configuration', return_value=home):
                    return self.model(*args, **kwargs)
            probe.write([goal.event('thread_goal_cleared', threadId=goal.SESSION)])
            return self.model(*args, **kwargs)

        with patch.object(runtime, 'run_model', side_effect=before_admission) as prepared:
            self.tick('select-goal')
            self.tick('admit-goal')
        prepared.assert_called_once()
        self.assertEqual(self.calls, [])
        with learning.connection(probe.config) as db:
            result, = db.execute("SELECT result FROM learning_batch_items WHERE operation='reflect'").fetchall()
            failure = json.loads(result[0])['candidate']['model_failure']
            self.assertEqual(failure['dispatch'], 'not_sent')
            self.assertEqual(failure['provider_charge'], 'none')
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_attempts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 0)

    def test_cancelled_checkpoint_is_retired_without_review(self):
        probe = self.probe
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE))
        self.assertEqual(probe.reconcile()['recovered'], 1)
        probe.write([goal.user_item('auto-compact-1', 'user.goal', 'harness',
                                    '<codex_internal_context source="user_goal">\nUser cleared the goal.\n</codex_internal_context>')])
        self.tick('cancel-before-review')
        self.tick('cancel-replay')
        self.assertEqual(self.calls, [])
        self.assertEqual(probe.entries(), [])
        with learning.connection(probe.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_attempts').fetchone()[0], 0)

    def test_owner_edit_retracts_a_queued_result_before_review(self):
        probe = self.probe
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE))
        self.assertEqual(probe.reconcile()['recovered'], 1)
        probe.write(probe.begin(goal.FINAL, 'composer') +
                    [goal.user_item(goal.FINAL, 'user.text', 'user', 'Correction. Count the raw rows instead.')])
        self.tick('owner-edit-before-review')
        self.tick('unresolved-owner-edit')
        self.assertEqual(self.calls, [])
        self.assertEqual(probe.entries(), [])
        with learning.connection(probe.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM after_turn_attempts').fetchone()[0], 0)

    def test_scheduled_pause_review_does_not_settle_new_final_checkpoint(self):
        probe = self.probe
        probe.write(probe.root() + probe.goal() + [probe.status('paused')] + probe.end(goal.GOAL, PAUSE))
        self.assertEqual(probe.reconcile()['recovered'], 1)
        self.regular_review_due()

        def complete_during_review():
            probe.write([probe.status('active')] + probe.goal(goal.FINAL) + [probe.status('complete')] +
                        probe.end(goal.FINAL))
            # Simulate the independent Codex hook process while the worker
            # owns the lock and the prior model request has already started.
            with patch.dict('os.environ', {learning.INTERNAL: '0'}):
                self.assertEqual(probe.reconcile()['status'], 'reconciled')

        self.after_first_send = complete_during_review
        self.tick('scheduled-before-completion')
        self.tick('completion-during-scheduled-review')
        self.assertEqual(self.calls, [[PAUSE]])
        self.expect_early = True
        self.tick('review-new-final')
        self.assertEqual(self.calls, [[PAUSE], [goal.ANSWER]])
        self.tick('review-new-final-replay')
        self.assertEqual(self.calls, [[PAUSE], [goal.ANSWER]])
