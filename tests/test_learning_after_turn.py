import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import isolated_home
from scripts.learning_after_turn import (
    budget_available, enqueue_observations, ensure_schema, reserve_attempt, status, witness_key,
)
from scripts.learning_batch import _ensure_schema, run_batch
from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA
from scripts.learning_reflection import SCHEMA as REFLECTION_SCHEMA


def save_run(output, run):
    from scripts.learning_dispatch import start_preparation

    if run['status'] == 'preflight_error':
        run = {**run, 'run_id': os.urandom(16).hex()}
        start_preparation(output, run['run_id'])
    else:
        output.mkdir(parents=True)
    (output / 'run.json').write_text(json.dumps(run))


class LearningAfterTurnTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_home())
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.state = Path(self.temp.name).resolve() / "state"
        self.root.mkdir()
        self.state.mkdir()
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript(OBSERVATION_SCHEMA)
        self.db.executescript(REFLECTION_SCHEMA)
        _ensure_schema(self.db)
        ensure_schema(self.db)
        self.config = {
            "root": self.root, "state": self.state, "scope": "project",
            "skills": {}, "approval": {}, "automation_inputs": {},
            "automation": {"create": True, "improve": True, "reflect": True,
                           "auto_apply": False, "ab_before_apply": True,
                           "interval_days": 7, "max_candidates_per_batch": 3,
                           "harnesses": {"codex": {"model": "offline-test-model"}}},
        }
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def add_observation(self, *, harness="codex", session="s", turn="final",
                        topic="meeting-actions", excerpt="Correction: Always preserve the unresolved owner in the checklist.",
                        prompt="Prepare the meeting action list.", review_turn="feedback-final",
                        kind="correction", proof=None):
        details = {"prompt": prompt, "answer": "The list preserves every unresolved owner."}
        if review_turn:
            details["review_turn"] = review_turn
        if proof:
            details["proof"] = proof
        cursor = self.db.execute(
            "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
            "VALUES(?,?,?,?,?,?,NULL,NULL,?,?,?)",
            (f"{harness}:{session}:{turn}:{self.db.total_changes}", harness, session, turn, kind, topic,
             f"family-{session}", excerpt, json.dumps(details)),
        )
        return self.db.execute("SELECT * FROM observations WHERE id=?", (cursor.lastrowid,)).fetchone()

    def test_semantic_queue_is_idempotent_but_distinct_rules_survive(self):
        first = self.add_observation()
        created = enqueue_observations(self.db, [first], now=self.now)
        self.assertEqual(1, len(created))
        self.assertEqual("feedback-final", created[0]["source_turn"])

        duplicate = self.add_observation(
            session="other", turn="other-final",
            excerpt="correction: ALWAYS preserve the unresolved owner in the checklist!",
            prompt="Different one-off wording should not affect the durable rule.",
        )
        # A rule is keyed by its text and target, independent of the triggering prompt.
        self.assertEqual(witness_key(first), witness_key(duplicate))
        self.assertEqual([], enqueue_observations(self.db, [duplicate], now=self.now))
        distinct = self.add_observation(
            session="third", turn="third-final",
            excerpt="Correction: Always retain the unresolved owner in the checklist.",
            prompt="Prepare the meeting action list.",
        )
        self.assertNotEqual(witness_key(first), witness_key(distinct))
        self.assertEqual(1, len(enqueue_observations(self.db, [distinct], now=self.now)))
        self.assertEqual(2, self.db.execute("SELECT COUNT(*) FROM after_turn_queue").fetchone()[0])

    def test_hermes_requires_the_exact_native_completed_trigger_turn(self):
        row = self.add_observation(harness="hermes", session="hs", turn="feedback",
                                   review_turn="native-feedback")
        self.assertEqual([], enqueue_observations(self.db, [row], allowed_hermes_turns={"feedback"}))
        queued = enqueue_observations(self.db, [row], allowed_hermes_turns={"native-feedback"})
        self.assertEqual(1, len(queued))
        self.assertEqual("native-feedback", queued[0]["source_turn"])

    def test_after_turn_uses_exact_rows_without_advancing_schedule(self):
        empty = run_batch(self.config, self.db, update=lambda *args: {"status": "unused"},
                          now=self.now)
        self.assertEqual("done", empty["status"])
        self.assertEqual(0, empty["candidate_count"])
        self.assertEqual(
            "2026-01-08T00:00:00Z",
            self.db.execute("SELECT next_due_at FROM learning_automation_schedule WHERE id=1").fetchone()[0],
        )
        row = self.add_observation()
        queued = enqueue_observations(self.db, [row], now=self.now)[0]
        seen = []
        focused = []

        def fake_reflect(config, db, topic, rows, batch_id, slot, **kwargs):
            seen.append(([item["id"] for item in rows], topic, kwargs.get("early_witness")))
            return {"status": "drafted", "candidate_id": "candidate-1", "lesson_id": "lesson-1"}

        def fake_evaluate(config, db, lesson_id, settings, rows, batch_id, *, focused_review=False):
            focused.append(focused_review)
            return {"status": "awaiting_review", "candidate_id": "candidate-1"}

        with (patch("scripts.learning_reflection.reflect", side_effect=fake_reflect),
              patch("scripts.learning_reflection.evaluate", side_effect=fake_evaluate)):
            report = run_batch(self.config, self.db, after_turn_id=queued["id"],
                               update=lambda *args: {"status": "unused"}, now=self.now)

        schedule = self.db.execute("SELECT next_due_at FROM learning_automation_schedule WHERE id=1").fetchone()[0]
        batch = self.db.execute("SELECT id,manual_topic,after_turn_id FROM learning_batches ORDER BY id DESC").fetchone()
        saved = self.db.execute("SELECT status,batch_id FROM after_turn_queue WHERE id=?",
                                (queued["id"],)).fetchone()
        self.assertEqual("done", report["status"])
        self.assertEqual([row["id"]], seen[0][0])
        self.assertEqual("meeting-actions", seen[0][1])
        self.assertTrue(seen[0][2])
        self.assertEqual([True], focused)
        self.assertEqual("awaiting_review", report["items"][0]["result"]["status"])
        self.assertEqual("2026-01-08T00:00:00Z", schedule)
        self.assertEqual(("meeting-actions", queued["id"]), tuple(batch[1:]))
        self.assertEqual("done", saved["status"])
        self.assertEqual(batch["id"], saved["batch_id"])

    def test_empty_early_entry_releases_the_next_entry_without_an_attempt(self):
        queued = enqueue_observations(self.db, [
            self.add_observation(), self.add_observation(topic='other', session='other')], now=self.now)
        first, second = [row['id'] for row in queued]
        self.db.execute("UPDATE after_turn_queue SET row_ids='[]' WHERE id=?", (first,))
        self.db.execute(
            "INSERT INTO learning_automation_schedule(id,next_due_at,last_started_at,updated_at) VALUES(1,?,?,?)",
            ("2026-01-08T00:00:00Z", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        self.db.commit()
        result = run_batch(self.config, self.db, after_turn_id=first, now=self.now)
        self.assertEqual('no_evidence', result['status'])
        self.assertEqual([second], status(self.db, now=self.now)['queue_ids'])
        self.assertEqual(0, status(self.db, now=self.now)['attempts_24h'])
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM learning_batches").fetchone()[0])

    def test_missing_model_closes_only_the_trigger_and_rechecks_approved_work(self):
        from scripts.learning_batch import batch_status
        from scripts.learning_reflection import FIELDS

        approved = self.config['automation'].pop('harnesses')
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)
        with patch('scripts.runtime.run_model') as model:
            first = run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now, update=self.fail)
            self.assertEqual('blocked', first['status'])
            self.assertEqual({'kind': 'after_turn', 'queue_id': queued['id'], 'queue_status': 'done',
                              'after_turn_attempts': 0}, first['trigger'])
            self.assertEqual(first, batch_status(self.config, self.db, now=self.now)['report'])
            outcome = first['items'][0]['result']['candidate']
            self.assertEqual({'category': 'no_approved_model', 'dispatch': 'not_sent', 'provider_charge': 'none',
                              'retry': 'after_approval'}, outcome['model_failure'])
            self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
            self.assertEqual('no_evidence', run_batch(self.config, self.db, after_turn_id=queued['id'],
                                                     now=self.now, update=self.fail)['status'])
            self.config['automation']['harnesses'] = approved
            later = self.now + timedelta(days=8)
            # Merely finding a model cannot authorize a launch after withdrawal.
            revoked = {**self.config, 'automation': {**self.config['automation'], 'reflect': False}}
            result = run_batch(self.config, self.db, now=later, update=self.fail, reload_config=lambda: revoked)
            self.assertEqual('approval_changed', result['items'][0]['result']['status'])
            model.assert_not_called()

        def completed(prompt, output, model, **kwargs):
            self.assertEqual('offline-test-model', model)
            proposal = dict.fromkeys(FIELDS, '')
            proposal.update(decision='skip', reason='No reusable change', matches=[], source_ids=[])
            save_run(output, {'status': 'completed'})
            (output / 'response.txt').write_text(json.dumps(proposal))
            return {'status': 'completed'}

        with patch('scripts.runtime.run_model', side_effect=completed) as model:
            recovered = run_batch(self.config, self.db, now=later + timedelta(days=8), update=self.fail)
            self.assertEqual('scheduled', recovered['trigger']['kind'])
            self.assertNotIn('queue_id', recovered['trigger'])
            self.assertEqual('nothing_to_save', recovered['items'][0]['result']['status'])
            self.assertEqual(outcome['lesson_id'], self.db.execute('SELECT id FROM learning_lessons').fetchone()[0])
            self.assertEqual([], run_batch(self.config, self.db, now=later + timedelta(days=16), update=self.fail)['items'])
            model.assert_called_once()

    def test_old_missing_model_diagnostic_cannot_override_a_prior_admission(self):
        self.check_saved_blocker('Configure an approved model for reflection')

    def test_old_failed_retry_cannot_be_reissued_after_a_model_change(self):
        self.check_saved_blocker('A reflection call failed and its retry could not start. Check the approved model profile.')

    def check_saved_blocker(self, reason):
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)
        with patch('scripts.runtime.run_model', side_effect=SystemExit(73)), self.assertRaises(SystemExit):
            run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now, update=self.fail)
        self.db.execute("UPDATE learning_batch_items SET status='done',result=?", (json.dumps({
            'status': 'blocked', 'candidate': {'status': 'blocked', 'reason': reason}}),))
        self.db.execute("UPDATE learning_batches SET status='blocked' WHERE status='running'")
        self.db.execute("UPDATE after_turn_queue SET status='done'")
        self.db.commit()
        self.assertEqual(1, status(self.db, now=self.now)['attempts_24h'])
        self.config['automation']['harnesses']['codex']['model'] = 'another-approved-model'
        with patch('scripts.runtime.run_model') as model:
            run_batch(self.config, self.db, now=self.now + timedelta(days=8), update=self.fail)
            model.assert_not_called()

    def test_old_scheduled_retry_preflight_cannot_hide_a_started_call(self):
        self.check_saved_scheduled_attempt('reflection_preflight_error')

    def test_old_unmatched_retry_error_still_holds_the_input(self):
        self.check_saved_scheduled_attempt('blocked')

    def test_old_scheduled_login_without_a_started_retry_remains_eligible(self):
        self.check_saved_scheduled_attempt('authorization_required')

    def check_saved_scheduled_attempt(self, status):
        self.add_observation()
        with patch('scripts.runtime.run_model', side_effect=SystemExit(73)) as call, self.assertRaises(SystemExit):
            run_batch(self.config, self.db, now=self.now, update=self.fail)
        slot = call.call_args.args[1]
        failed = {'status': 'failed', 'error_code': 'transient_transport'}
        # The previous worker either stopped while validating the retry,
        # or retained the first failure and started only the next preflight.
        if status == 'blocked':
            save_run(slot, failed)
            (slot / 'retry-pending.json').write_text('{}')
            self.db.execute("UPDATE learning_batch_items SET status='blocked',error=?",
                            ('Interrupted Learning retry no longer matches its input or previous result',))
        else:
            if status != 'authorization_required':
                save_run(slot.with_name('reflector.retry-1'), failed)
            save_run(slot, {'status': 'preflight_error'})
            self.db.execute("UPDATE learning_batch_items SET status='done',result=?", (json.dumps({
                'status': status, 'candidate': {'status': status,
                                                'reason': 'Reflection did not start; check the approved model profile'}}),))
        self.db.execute("UPDATE learning_batches SET status='blocked'")
        self.db.commit()
        self.add_observation(topic='independent', session='other', excerpt='Correction: Always list new files.')
        with patch('scripts.runtime.run_model', return_value={'status': 'preflight_error'}) as model:
            report = run_batch(self.config, self.db, now=self.now + timedelta(days=8), update=self.fail)
            expected = ['meeting-actions', 'independent'] if status == 'authorization_required' else ['independent']
            self.assertEqual(expected, [item['topic'] for item in report['items']])
            self.assertEqual(len(expected), model.call_count)

    def test_issued_interruption_survives_reapproval_and_keeps_unrelated_feedback(self):
        from scripts.learning_reflection import FIELDS

        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)
        calls = []

        def interrupt(prompt, output, model, **kwargs):
            calls.append(model)
            output.mkdir(parents=True)
            (output / 'request.json').write_text('{}')
            raise SystemExit(73)

        def resume():
            return run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now, update=self.fail)

        with patch('scripts.runtime.run_model', side_effect=interrupt), self.assertRaises(SystemExit):
            resume()
        first = resume()
        self.assertEqual('blocked', first['status'])
        self.assertEqual('no_evidence', resume()['status'])
        self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
        self.assertEqual(1, status(self.db, now=self.now)['attempts_24h'])
        self.config['automation']['harnesses']['codex']['model'] = 'another-approved-model'
        other = self.add_observation(topic='other', session='unrelated', excerpt='Correction: Always list new files.')

        def completed(prompt, output, model, **kwargs):
            calls.append(model)
            self.assertNotIn('Always preserve the unresolved owner', prompt)
            proposal = dict.fromkeys(FIELDS, '')
            proposal.update(decision='skip', reason='No reusable change', matches=[], source_ids=[])
            save_run(output, {'status': 'completed'})
            (output / 'response.txt').write_text(json.dumps(proposal))
            return {'status': 'completed'}

        with patch('scripts.runtime.run_model', side_effect=completed):
            for day in (8, 16):
                run_batch(self.config, self.db, now=self.now + timedelta(days=day), update=self.fail)
        self.assertEqual(['offline-test-model', 'another-approved-model'], calls)
        self.assertEqual([[other['id']]], [json.loads(row[0]) for row in self.db.execute(
            'SELECT source_rows FROM learning_lessons')])
        self.assertEqual(1, first['trigger']['after_turn_attempts'])
        self.assertEqual({'category': 'interrupted', 'dispatch': 'unknown', 'provider_charge': 'unknown',
                          'retry': 'review_required'}, first['items'][0]['result']['candidate']['model_failure'])

    def test_blank_codex_reflect_keeps_one_attempt_and_no_accepted_lesson(self):
        self.config['automation']['scheduler'] = {'enabled': True, 'retry_transient_errors': True}
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)

        def stop(prompt, output, model, **kwargs):
            self.assertTrue(kwargs['lesson_id'])
            self.assertTrue(kwargs['output_schema'])
            run = {'harness': 'codex', 'status': 'interrupted', 'error_code': 'blank_output',
                   'turn_id': 'turn', 'error': 'private response'}
            save_run(output, run)
            (output / 'response.txt').write_text('private response')
            return run

        with (patch('scripts.runtime.require_model_consent'),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext()),
              patch('scripts.runtime._run_once', side_effect=stop) as model):
            first = run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now, update=self.fail)
            self.config['automation']['harnesses']['codex']['model'] = 'another-approved-model'
            for day in (8, 16):
                run_batch(self.config, self.db, now=self.now + timedelta(days=day), update=self.fail)

        self.assertEqual(1, model.call_count)
        self.assertEqual(('done', 1), (first['trigger']['queue_status'], first['trigger']['after_turn_attempts']))
        self.assertEqual('blocked', first['status'])
        candidate = first['items'][0]['result']['candidate']
        self.assertEqual({'category': 'interrupted', 'dispatch': 'sent', 'provider_charge': 'unknown',
                          'retry': 'review_required'}, candidate['model_failure'])
        self.assertIn('blank output', candidate['reason'])
        self.assertNotIn('private response', json.dumps(first))
        for lesson, draft in self.db.execute('SELECT lesson, candidate_id FROM learning_lessons'):
            self.assertEqual('blocked', json.loads(lesson)['status'])
            self.assertIsNone(draft)
            self.assertNotIn('private response', lesson)

    def test_missing_node_keeps_the_same_early_lesson_without_spending_an_attempt(self):
        from scripts import learning_dispatch, learning_scheduler, runtime
        from scripts.learning_reflection import FIELDS

        self.config['automation']['harnesses'] = {'opencode': {'model': 'fixture/offline'}}
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation(harness='opencode')], now=self.now)

        def process():
            with learning_dispatch.automatic(self.config, self.db, background=True):
                return run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now, update=lambda *_: None)

        def completed(prompt, output, model, **kwargs):
            proposal = dict.fromkeys(FIELDS, '')
            proposal.update(decision='skip', reason='No reusable change', matches=[], source_ids=[])
            save_run(output, {'status': 'completed'})
            (output / 'response.txt').write_text(json.dumps(proposal))
            return {'status': 'completed'}

        with (patch.object(runtime, 'require_model_consent'),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext())):
            with (patch('scripts.scheduler_opencode.snapshot_command', side_effect=RuntimeError),
                  patch.object(learning_dispatch, 'run', side_effect=AssertionError('unexpected model launch'))):
                first = process()
                self.assertEqual('opencode_unavailable', first['status'], first)
                self.assertEqual('pending', first['items'][0]['status'])
                self.assertEqual(first['batch_id'], process()['batch_id'])
                self.assertEqual(0, status(self.db, now=self.now)['attempts_24h'])
                self.assertFalse(list(self.state.rglob('request.pending.json')))
                active = {**self.config, 'activity_v1': True, 'continuous_v1': True}
                self.assertFalse(learning_scheduler.ready(self.db, active, now=self.now))
                later, = enqueue_observations(self.db, [self.add_observation(
                    topic='other', session='later')], now=self.now)
                self.assertTrue(learning_scheduler.ready(self.db, active, now=self.now))
                self.assertEqual(later['id'], learning_scheduler.next_queued(self.db, active, now=self.now)['id'])
            self.assertEqual(queued['id'], learning_scheduler.next_queued(self.db, active, now=self.now)['id'])
            with patch.object(runtime, 'run_model', side_effect=completed) as model:
                second = process()
                self.assertEqual(('done', first['batch_id']), (second['status'], second['batch_id']))
                self.assertEqual('nothing_to_save', second['items'][0]['result']['status'])
                self.assertEqual('no_evidence', process()['status'])
                model.assert_called_once()

    def test_authorization_preflight_leaves_early_work_for_the_next_worker(self):
        run_batch(self.config, self.db, now=self.now)
        row = self.add_observation()
        queued, = enqueue_observations(self.db, [row], now=self.now)
        queue_id = queued['id']

        def state():
            return tuple(self.db.execute("SELECT status,attempt_batch_id FROM after_turn_queue WHERE id=?",
                                         (queue_id,)).fetchone())

        def save_run(prompt, output, model, **kwargs):
            run = outcomes.pop(0)
            output.mkdir(parents=True)
            (output / 'run.json').write_text(json.dumps(run))
            return run

        def unexpected_update(*args):
            self.fail('The early batch must use Reflect')

        outcomes = [
            {'status': 'preflight_error', 'error_code': 'authorization_required', 'error': 'private fixture'},
            {'status': 'transport_error', 'error': 'request started and then failed'},
        ]
        with (patch('scripts.runtime.require_model_consent'),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext()),
              patch('scripts.runtime.run_model', side_effect=save_run) as model):
            first = run_batch(self.config, self.db, after_turn_id=queue_id, now=self.now, update=unexpected_update)
            self.assertEqual('authorization_required', first['status'], first)
            self.assertEqual('authorization_required', first['items'][0]['result']['status'])
            self.assertNotIn('private fixture', json.dumps(first))
            self.assertEqual(('pending', None), state())
            self.assertEqual('pending', first['trigger']['queue_status'])
            self.assertEqual('when_available', first['items'][0]['result']['candidate']['model_failure']['retry'])
            self.assertEqual(0, status(self.db, now=self.now)['attempts_24h'])

            second = run_batch(self.config, self.db, after_turn_id=queue_id, now=self.now, update=unexpected_update)
            self.assertEqual('blocked', second['status'])
            self.assertNotEqual(first['batch_id'], second['batch_id'])
            self.assertEqual(('done', second['batch_id']), state())
            self.assertEqual(1, status(self.db, now=self.now)['attempts_24h'])
            self.assertEqual(2, model.call_count)

    def test_login_lost_on_retry_keeps_charge_for_the_started_call(self):
        self.config['continuous_v1'] = True
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)
        outcomes = iter([
            {'harness': 'codex', 'status': 'failed', 'error_code': 'transient_transport'},
            {'status': 'preflight_error', 'error_code': 'authorization_required'},
        ])

        def execute(prompt, output, model, **kwargs):
            output.mkdir(parents=True)
            run = next(outcomes)
            (output / 'run.json').write_text(json.dumps(run))
            return run

        with (patch('scripts.runtime.require_model_consent'), patch('time.sleep'),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext()),
              patch('scripts.runtime._run_once', side_effect=execute) as model):
            report = run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now, update=lambda *_: None)
        self.assertEqual(2, model.call_count)
        self.assertEqual('blocked', report['status'], report)
        self.assertEqual([queued['witness']], [r[0] for r in self.db.execute('SELECT witness FROM after_turn_attempts')])
        self.assertEqual('done', self.db.execute('SELECT status FROM after_turn_queue').fetchone()[0])

    @unittest.skipUnless(os.name == 'posix', 'POSIX process exit status')
    def test_interrupted_codex_version_check_preserves_the_original_task_and_budget(self):
        from scripts import codex_runner
        from scripts.learning_reflection import FIELDS

        self.config.update(activity_v1=True, continuous_v1=True)
        self.config['automation']['scheduler'] = {'enabled': True, 'retry_transient_errors': True}
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)
        key = queued['id']

        def execute(prompt, output, model, **kwargs):
            if not interrupted.called:
                return codex_runner.run_request({'schema_version': 1, 'mode': 'optimizer',
                                                 'model': {'id': 'offline-test-model'},
                                                 'directory': str(self.root), 'output': str(output)})
            output.mkdir(parents=True)
            proposal = dict.fromkeys(FIELDS, '')
            proposal.update(decision='skip', reason='No reusable change', matches=[], source_ids=[])
            (output / 'response.txt').write_text(json.dumps(proposal))
            (output / 'run.json').write_text(json.dumps({'status': 'completed'}))
            return {'status': 'completed'}

        def process(now):
            return run_batch(self.config, self.db, after_turn_id=key, now=now, update=lambda *_: None)

        with (patch('scripts.runtime.require_model_consent'),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext()),
              patch.dict(os.environ, {'HOME': str(Path.home()), 'CODEX_API_KEY': 'fixture'}, clear=True),
              patch.object(codex_runner.shutil, 'which', return_value='/test/codex'),
              patch.object(codex_runner, '_OtelCollector', **{'return_value.server_port': 9000}),
              patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                  [], -signal.SIGTERM, '', '')) as interrupted,
              patch('scripts.runtime.run_model', side_effect=execute) as model):
            first = process(self.now)
            self.assertEqual('service_unavailable', first['status'])
            self.assertEqual([key], status(self.db, now=self.now)['queue_ids'])
            self.assertEqual(0, status(self.db, now=self.now)['attempts_24h'])
            later = self.now + timedelta(minutes=1)
            second = process(later)
            self.assertEqual('done', second['status'], second)
            self.assertEqual('nothing_to_save', second['items'][0]['result']['status'])
            self.assertEqual(1, status(self.db, now=later)['attempts_24h'])
            self.assertEqual([(key, 'done')], [tuple(row) for row in self.db.execute(
                'SELECT id,status FROM after_turn_queue')])
            self.assertEqual(2, model.call_count)

    def test_service_preflight_recovery_leaves_an_uncharged_early_attempt_pending(self):
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)

        def execute(prompt, output, model, **kwargs):
            save_run(output, {
                'status': 'preflight_error', 'error_code': 'service_unavailable', 'error': 'private fixture',
            })
            raise SystemExit(73)

        def reenter():
            return run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now,
                             update=lambda *_: None)

        with (patch('scripts.runtime.require_model_consent'),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext()),
              patch('scripts.runtime.run_model', side_effect=execute) as model):
            with self.assertRaises(SystemExit):
                reenter()
            self.assertEqual(1, status(self.db, now=self.now)['attempts_24h'])
            report = reenter()
        model.assert_called_once()
        self.assertEqual('service_unavailable', report['status'], report)
        self.assertNotIn('private fixture', json.dumps(report))
        self.assertEqual(0, status(self.db, now=self.now)['attempts_24h'])
        row = self.db.execute('SELECT status,attempt_batch_id FROM after_turn_queue').fetchone()
        self.assertEqual(('pending', None), tuple(row))

    def test_recovered_service_preflight_refunds_only_the_retry(self):
        self.assert_service_preflight_refunds_only_the_retry(interrupt=True)

    def test_service_preflight_refunds_only_the_retry(self):
        self.assert_service_preflight_refunds_only_the_retry(interrupt=False)

    def assert_service_preflight_refunds_only_the_retry(self, *, interrupt):
        self.config['continuous_v1'] = True
        run_batch(self.config, self.db, now=self.now)
        queued, = enqueue_observations(self.db, [self.add_observation()], now=self.now)
        outcomes = iter([
            {'status': 'provider_error', 'error': 'HTTP 503', 'session_id': 'synthetic'},
            {'status': 'preflight_error', 'error_code': 'service_unavailable'},
        ])

        def execute(prompt, output, model, **kwargs):
            run = next(outcomes)
            save_run(output, run)
            if interrupt and run['status'] == 'preflight_error':
                raise SystemExit(73)
            return run

        def reenter():
            return run_batch(self.config, self.db, after_turn_id=queued['id'], now=self.now,
                             update=lambda *_: None)

        with (patch('scripts.runtime.require_model_consent'), patch('time.sleep'),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext()),
              patch('scripts.runtime._run_once', side_effect=execute) as model):
            if interrupt:
                with self.assertRaises(SystemExit):
                    reenter()
                self.assertEqual(2, status(self.db, now=self.now)['attempts_24h'])
            report = reenter()
        self.assertEqual(2, model.call_count)
        self.assertEqual('service_unavailable', report['status'], report)
        self.assertEqual([queued['witness']], [row[0] for row in self.db.execute('SELECT witness FROM after_turn_attempts')])
        self.assertEqual('done', self.db.execute('SELECT status FROM after_turn_queue').fetchone()[0])
        failure = report['items'][0]['result']['candidate']['model_failure']
        self.assertEqual(('unknown', 'review_required'), (failure['provider_charge'], failure['retry']))
        with patch('scripts.runtime.run_model') as later:
            run_batch(self.config, self.db, now=self.now + timedelta(days=8), update=self.fail)
            later.assert_not_called()

    def test_scheduled_reflect_resumes_only_the_waiting_item_and_bounds_artifacts(self):
        self.check_scheduled_preflight('service_unavailable')

    def test_scheduled_reflect_resumes_after_login_without_early_queue(self):
        self.check_scheduled_preflight('authorization_required')

    def check_scheduled_preflight(self, reason):
        from scripts.learning_scheduler import ready

        self.config.update(activity_v1=True, continuous_v1=True)
        self.config['automation']['scheduler'] = {'enabled': True, 'retry_transient_errors': True}
        rows = [self.add_observation(topic=topic) for topic in ('first', 'second')]
        plan = [{'operation': 'reflect', 'name': row['topic'], 'topic': row['topic'],
                 'source_table': 'observations', 'rows': [row]} for row in rows]
        outcomes = iter([
            {'status': 'nothing_to_save'},
            *[{'status': reason} for _ in range(3)],
            {'status': 'nothing_to_save'},
        ])
        calls = []

        def reflect(config, db, topic, rows, batch_id, slot, **kwargs):
            calls.append((batch_id, topic))
            result = next(outcomes)
            output = self.state / 'batches' / str(batch_id) / slot / 'reflector'
            run = ({'status': 'preflight_error', 'error_code': reason}
                   if result['status'] == reason else {'status': 'completed'})
            save_run(output, run)
            return result

        with (patch('scripts.learning_batch._plan', return_value=plan) as planner,
              patch('scripts.learning_reflection.reflect', side_effect=reflect)):
            reports = []
            for attempt in range(4):
                now = self.now + timedelta(minutes=15 * attempt)
                self.assertTrue(ready(self.db, self.config, now=now))
                reports.append(run_batch(self.config, self.db, now=now, update=lambda *_: None))
                if attempt < 3:
                    self.assertEqual('running', self.db.execute('SELECT status FROM learning_batches').fetchone()[0])
                    self.assertIsNone(self.db.execute('SELECT last_completed_at FROM learning_automation_schedule').fetchone()[0])
            self.assertFalse(ready(self.db, self.config, now=now))
            self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0])
        planner.assert_called_once()
        batch_id = reports[0]['batch_id']
        self.assertEqual([(batch_id, 'first'), *[(batch_id, 'second')] * 4], calls)
        self.assertEqual([reason] * 3 + ['done'], [report['status'] for report in reports])
        artifact = self.state / 'batches' / str(batch_id) / 'second'
        self.assertEqual({'reflector', 'reflector.' + reason.replace('_', '-')}, {path.name for path in artifact.iterdir()})
        self.assertEqual(0, status(self.db, now=self.now)['attempts_24h'])

    def test_missing_node_does_not_suspend_a_service_retry_in_the_same_batch(self):
        from scripts.learning_dispatch import Deferred
        from scripts.learning_scheduler import ready

        self.config.update(activity_v1=True, continuous_v1=True)
        self.config['automation']['scheduler'] = {'enabled': True, 'retry_transient_errors': True}
        plan = [{'operation': 'reflect', 'name': name, 'topic': name, 'source_table': 'observations',
                 'rows': [self.add_observation(topic=name)]} for name in ('opencode', 'codex', 'hermes')]
        completed = []

        def reflect(config, db, topic, rows, batch_id, slot, **kwargs):
            if topic == 'opencode':
                raise Deferred('opencode_unavailable')
            output = self.state / 'batches' / str(batch_id) / slot
            if topic == 'codex' and not output.exists():
                save_run(output / 'reflector', {'status': 'preflight_error', 'error_code': 'service_unavailable'})
                return {'status': 'service_unavailable'}
            completed.append(topic)
            return {'status': 'nothing_to_save'}

        with (patch('scripts.learning_batch._plan', return_value=plan),
              patch('scripts.scheduler_opencode.snapshot_command', side_effect=RuntimeError),
              patch('scripts.learning_reflection.reflect', side_effect=reflect)):
            first = run_batch(self.config, self.db, now=self.now, update=lambda *_: None)
            self.assertEqual('service_unavailable', first['status'])
            self.assertTrue(ready(self.db, self.config, now=self.now))
            second = run_batch(self.config, self.db, now=self.now, update=lambda *_: None)
            self.assertEqual('opencode_unavailable', second['status'])
            self.assertEqual(['codex', 'hermes'], completed)
            self.assertFalse(ready(self.db, self.config, now=self.now))

    def test_scheduled_login_resume_rechecks_approval(self):
        self.config.update(activity_v1=True, continuous_v1=True)
        self.config['automation']['scheduler'] = {'enabled': True}
        row = self.add_observation()
        plan = [{'operation': 'reflect', 'name': 'demo', 'topic': row['topic'],
                 'source_table': 'observations', 'rows': [row]}]
        with (patch('scripts.learning_batch._plan', return_value=plan),
              patch('scripts.learning_reflection.reflect', return_value={'status': 'authorization_required'}) as call):
            first = run_batch(self.config, self.db, now=self.now, update=lambda *_: None)
            second = run_batch(self.config, self.db, now=self.now + timedelta(minutes=15),
                               update=lambda *_: None, reload_config=lambda: None)
        call.assert_called_once()
        self.assertEqual(first['batch_id'], second.get('batch_id'))
        self.assertEqual('approval_changed', second['items'][0]['result']['status'])
        self.assertEqual(0, status(self.db, now=self.now)['attempts_24h'])

    def test_scheduled_auth_wait_preserves_terminal_siblings(self):
        self.config.update(activity_v1=True, continuous_v1=True)
        self.config['automation']['scheduler'] = {'enabled': True}
        rows = [self.add_observation(topic=t) for t in ('broken', 'login', 'other')]
        plan = [{'operation': 'reflect', 'name': r['topic'], 'topic': r['topic'],
                 'source_table': 'observations', 'rows': [r]} for r in rows]
        outcomes = [ValueError('bad input'), {'status': 'authorization_required'},
                    {'status': 'nothing_to_save'}, {'status': 'nothing_to_save'}]
        with (patch('scripts.learning_batch._plan', return_value=plan),
              patch('scripts.learning_reflection.reflect', side_effect=outcomes) as call):
            first = run_batch(self.config, self.db, now=self.now, update=lambda *_: None)
            self.assertEqual('authorization_required', first['status'])
            self.assertEqual(['blocked', 'pending', 'done'], [r['status'] for r in first['items']])
            second = run_batch(self.config, self.db, now=self.now + timedelta(minutes=15), update=lambda *_: None)
        self.assertEqual(first['batch_id'], second['batch_id'])
        self.assertEqual('blocked', second['status'])
        self.assertEqual(['broken', 'login', 'other', 'login'], [c.args[2] for c in call.call_args_list])

    def test_scheduled_auth_wait_respects_disabled_retries(self):
        self.check_terminal_auth_wait(retry=False, started=False)

    def test_scheduled_auth_wait_after_a_started_attempt_is_terminal(self):
        self.check_terminal_auth_wait(retry=True, started=True)

    def check_terminal_auth_wait(self, *, retry, started):
        self.config.update(activity_v1=True, continuous_v1=True)
        self.config['automation']['scheduler'] = {'enabled': True, 'retry_transient_errors': retry}
        row = self.add_observation()
        plan = [{'operation': 'reflect', 'name': 'demo', 'topic': row['topic'],
                 'source_table': 'observations', 'rows': [row]}]
        result = {'status': 'authorization_required', 'started_attempt': started}
        with (patch('scripts.learning_batch._plan', return_value=plan),
              patch('scripts.learning_reflection.reflect', return_value=result) as call):
            first = run_batch(self.config, self.db, now=self.now, update=lambda *_: None)
            second = run_batch(self.config, self.db, now=self.now + timedelta(minutes=15), update=lambda *_: None)
        self.assertEqual('authorization_required', first['status'])
        self.assertEqual('not_due', second['status'])
        call.assert_called_once()

    def test_service_preflight_uses_only_the_canonical_batch_slot(self):
        from scripts.learning_batch import _resume_preflight

        batch = self.state / 'batches/1'
        batch.mkdir(parents=True)
        (batch / 'linked').symlink_to(self.root, target_is_directory=True)
        for slot in ('linked', '.', '..', str(self.root), 'nested/item'):
            with self.subTest(slot=slot), self.assertRaises(ValueError):
                _resume_preflight(self.state, 1, slot, 'service_unavailable')
        folder = batch / 'local/reflector'
        folder.mkdir(parents=True)
        (folder / 'run.json').symlink_to(self.root / 'missing')
        with self.assertRaises(ValueError):
            _resume_preflight(self.state, 1, 'local', 'service_unavailable')
        self.assertTrue(folder.is_dir())

    def test_scheduled_service_preflight_with_retries_disabled_preserves_cadence(self):
        self.config.update(activity_v1=True, continuous_v1=True)
        self.config['automation']['scheduler'] = {'enabled': True, 'retry_transient_errors': False}
        row = self.add_observation()
        planned = [{'operation': 'reflect', 'name': 'demo', 'topic': row['topic'],
                    'source_table': 'observations', 'rows': [row]}]
        with (patch('scripts.learning_batch._plan', return_value=planned),
              patch('scripts.learning_reflection.reflect', return_value={'status': 'service_unavailable'}) as reflect):
            first = run_batch(self.config, self.db, now=self.now, update=lambda *_: None)
            second = run_batch(self.config, self.db, now=self.now + timedelta(minutes=1), update=lambda *_: None)
        self.assertEqual('service_unavailable', first['status'])
        self.assertEqual('not_due', second['status'])
        reflect.assert_called_once()

    def test_empty_hermes_scan_moves_the_deadline_without_a_synthetic_batch(self):
        from scripts.learning_scheduler import ready

        self.config.update(task_profile=self.root, continuous_v1=True, activity_v1=True)
        with patch("scripts.learning_batch._plan", return_value=[]):
            self.assertTrue(ready(self.db, self.config, now=self.now))
            report = run_batch(self.config, self.db, now=self.now)
        self.assertEqual('no_evidence', report['status'])
        self.assertFalse(ready(self.db, self.config, now=self.now + timedelta(minutes=1)))
        self.assertTrue(ready(self.db, self.config, now=self.now + timedelta(days=7)))
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM learning_batches").fetchone()[0])

    def test_scheduled_due_takes_precedence_over_early_queue(self):
        row = self.add_observation()
        queued = enqueue_observations(self.db, [row], now=self.now)[0]
        self.db.execute(
            "INSERT INTO learning_automation_schedule(id,next_due_at,last_started_at,updated_at) VALUES(1,?,?,?)",
            ("2025-12-31T00:00:00Z", "2025-12-24T00:00:00Z", "2025-12-24T00:00:00Z"),
        )
        result = run_batch(self.config, self.db, after_turn_id=queued["id"], now=self.now)
        self.assertEqual("scheduled_due", result["status"])
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM learning_batches").fetchone()[0])

    def test_due_batch_processes_overflow_without_consuming_early_budget(self):
        row = self.add_observation()
        queued = enqueue_observations(self.db, [row], now=self.now)[0]
        for index in range(100):
            self.assertEqual("reserved", reserve_attempt(self.db, f"earlier-{index}", 1, now=self.now))
        self.db.execute(
            "INSERT INTO learning_automation_schedule(id,next_due_at,last_started_at,updated_at) VALUES(1,?,?,?)",
            ("2025-12-31T00:00:00Z", "2025-12-24T00:00:00Z", "2025-12-24T00:00:00Z"),
        )
        self.db.commit()
        reflection_calls = []

        def fake_reflect(config, db, topic, rows, batch_id, slot, **kwargs):
            reflection_calls.append(kwargs.get("early_witness"))
            return {"status": "nothing_to_save"}

        planned = [{"operation": "reflect", "name": "meeting-actions", "topic": row["topic"],
                    "source_table": "observations", "rows": [row]}]
        with (patch("scripts.learning_batch._plan", return_value=planned),
              patch("scripts.learning_reflection.reflect", side_effect=fake_reflect)):
            report = run_batch(self.config, self.db,
                               update=lambda *args: {"status": "unused"}, now=self.now)

        self.assertEqual("done", report["status"])
        self.assertEqual([None], reflection_calls)
        self.assertEqual(100, status(self.db, now=self.now)["attempts_24h"])
        self.assertEqual("pending", self.db.execute(
            "SELECT status FROM after_turn_queue WHERE id=?", (queued["id"],)).fetchone()[0])

    def test_budget_counts_started_attempts_and_expires_at_24_hours(self):
        ensure_schema(self.db)
        for index in range(100):
            self.assertEqual("reserved", reserve_attempt(self.db, f"witness-{index}", 1, now=self.now))
        self.assertEqual("limit", reserve_attempt(self.db, "overflow", 2, now=self.now))
        self.assertFalse(budget_available(self.db, now=self.now))
        self.assertEqual(100, status(self.db, now=self.now)["attempts_24h"])
        self.assertEqual(100, status(self.db, now=self.now)["attempt_limit_24h"])
        later = self.now + timedelta(hours=24)
        self.assertFalse(budget_available(self.db, now=later - timedelta(seconds=1)))
        self.assertEqual("reserved", reserve_attempt(self.db, "overflow", 2, now=later))
        self.assertEqual(1, status(self.db, now=later)["attempts_24h"])

    def test_duplicate_concurrent_reservations_consume_one_attempt(self):
        path = self.state / "shared.sqlite"
        errors, results = [], []
        barrier = threading.Barrier(2)

        def reserve():
            try:
                db = sqlite3.connect(path, timeout=10)
                db.row_factory = sqlite3.Row
                ensure_schema(db)
                barrier.wait()
                results.append(reserve_attempt(db, "same-witness", 1, now=self.now))
                db.close()
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=reserve) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([], errors)
        self.assertCountEqual(["reserved", "already_reserved"], results)
        db = sqlite3.connect(path)
        self.assertEqual(1, db.execute("SELECT COUNT(*) FROM after_turn_attempts").fetchone()[0])
        db.close()


if __name__ == "__main__":
    unittest.main()
