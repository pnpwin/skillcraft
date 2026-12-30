"""Synthetic, disposable acceptance checks for the continuous Learning path."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import (learning, learning_after_turn, learning_automation, learning_batch,
                     learning_replay, learning_resources, learning_retries, learning_scheduler,
                     learning_tasks, learning_worker, runtime)
from scripts.utils import write_json
from tests import test_learning_task_review as fixtures


class ContinuousTests(unittest.TestCase):
    def fixture(self, *, existing=False, native=False, policy=None):
        case = fixtures.TaskReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.enterContext(patch.object(learning_worker, 'wake'))
        case.policy['automation'].update(policy or {})
        case.enable(existing=existing, native=native)
        return case

    def send(self, case, turn, count, *, prompt='Summarize yesterday’s service incidents', previous=None,
             harness='codex', session='chat', statuses=None):
        project = case.project
        learning.observe(project, harness, session, turn, 'user', prompt, [], target_turn=previous)
        events = [{'id': str(n), 'tool': 'terminal', 'completed': True, 'status': (statuses or {}).get(n, 'ok')}
                  for n in range(count)]
        return learning.observe(project, harness, session, turn, 'assistant', 'A checked summary.', [],
                                tool_events=events)

    def test_activity_runs_on_completed_turn_once_without_moving_daily_deadline(self):
        for harness in ('codex', 'opencode'):
            with self.subTest(harness=harness):
                case = self.fixture()
                self.assertEqual('done', case.batch()['status'])
                deadline = case.db.execute('SELECT next_due_at FROM learning_automation_schedule').fetchone()[0]
                self.send(case, 'quiet', 9, prompt='Explain the difference between monthly and annual billing',
                          harness=harness)
                self.assertEqual(0, learning_after_turn.status(case.db)['pending'])
                self.send(case, 'complex', 10, harness=harness)
                self.assertFalse(self.send(case, 'complex', 10, harness=harness))
                self.assertEqual(1, learning_after_turn.status(case.db)['pending'])
                case.decision = 'skip'
                report = learning_worker.work(case.config)
                self.assertEqual(1, report['candidate_count'], report)
                self.assertEqual('nothing_to_save', report['items'][0]['result']['status'])
                self.assertEqual(1, learning_after_turn.status(case.db)['attempts_24h'])
                self.assertEqual(0, learning_after_turn.status(case.db)['pending'])
                self.assertEqual(deadline, case.db.execute(
                    'SELECT next_due_at FROM learning_automation_schedule').fetchone()[0])
                self.assertEqual('not_due', learning_worker.work(case.config)['status'])

    def test_correction_repair_and_acknowledgement_are_separate(self):
        case = self.fixture()
        self.send(case, 'first', 0)
        self.send(case, 'follow', 0, prompt='В таблице, пожалуйста', previous='first')
        self.send(case, 'thanks', 0, prompt='Спасибо!', previous='follow')
        self.send(case, 'repair', 2, prompt='Collect a new sample', statuses={0: 'error'})
        self.send(case, 'explicit', 0, prompt='Исправь формат', previous='repair')
        turns = {row[0] for row in case.db.execute(
            "SELECT source_turn FROM after_turn_queue WHERE status='pending'")}
        self.assertEqual({'follow', 'repair', 'explicit'}, turns)

    def test_codex_completed_check_can_prompt_review_without_asserting_success(self):
        def observe(case, turn, *, second='test_period', output=True, first='error', cwd='/project'):
            learning.observe(case.project, 'codex', 's', turn, 'user', 'Check the period label.', [])
            events = []
            for index, name in enumerate(('test_period', second)):
                sample = {'command': ['/bin/zsh', '-lc', './bin/python3 -m unittest ' + name],
                          'cwd': cwd if index else '/project', 'exit_code': 0 if index else 1}
                if output:
                    sample['output'] = 'Ran 2 tests in 0.001s\n\n' + ('OK' if index else 'FAILED (failures=1)')
                events.append({'id': str(index), 'tool': 'command', 'completed': True,
                               'status': 'unknown' if index else first, 'command_sample': sample})
            learning.observe(case.project, 'codex', 's', turn, 'assistant', 'Done.', [], tool_events=events)

        case = self.fixture()
        observe(case, 'changed-test', second='test_other')
        observe(case, 'changed-directory', cwd='/other')
        observe(case, 'exit-only', output=False)
        observe(case, 'denied', first='denied')
        observe(case, 'real-rerun')
        queued = case.db.execute('SELECT source_turn,topic FROM after_turn_queue').fetchall()
        self.assertEqual([tuple(row) for row in queued], [('real-rerun', 'possible_repair')])
        self.assertNotIn('test_period', str([dict(row) for row in case.db.execute('SELECT * FROM observations')]))
        other = self.fixture(policy={'after_turn': {'on_verified_repair': False}})
        observe(other, 'disabled')
        self.assertFalse(learning_after_turn.status(other.db)['pending'])

    def test_no_model_call_for_an_acknowledgement_without_work(self):
        case = self.fixture()
        self.send(case, 'ack', 0, prompt='Спасибо!')
        self.assertEqual(0, case.batch()['candidate_count'])
        self.assertEqual([], case.calls)

    def test_queued_comparison_stops_before_reading_details_after_withdrawal(self):
        from scripts import learning_semantics

        case = self.fixture(policy={'auto_apply': False})
        case.batch()
        self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
        self.send(case, 'two', 10, session='b', prompt='Собери аварии с вечера')
        marker = case.config['state'] / 'enabled'
        held = marker.with_name('withheld')
        factory = learning_semantics.comparisons
        reads = []

        def watch(config, db, *args, **kwargs):
            compare = factory(config, db, *args, **kwargs)
            if not kwargs.get('early_witness'):
                return compare

            def withdraw(available, reviewed):
                marker.rename(held)
                db.set_trace_callback(lambda sql: reads.append(sql) if 'SELECT details FROM observations' in sql else None)
                return compare(available, reviewed)

            return withdraw

        with (learning.private_worker_file(case.config['state'] / 'worker.lock') as lock,
              patch.object(learning_semantics, 'comparisons', watch),
              patch.object(learning_scheduler, 'preflight_deferred', return_value=False),
              patch('scripts.learning_history_repeated.review_repeated', return_value=[]) as review):
            report = learning_worker.work(case.config, lock_fd=os.dup(lock.fileno()))
        self.assertTrue(held.exists())
        held.rename(marker)
        self.assertEqual('not_due', report['status'])
        self.assertEqual([], reads)
        review.assert_not_called()
        self.assertEqual(0, learning_after_turn.status(case.db)['attempts_24h'])
        self.assertEqual(1, learning_after_turn.status(case.db)['pending'])
        case.decision = 'skip'
        with (learning.private_worker_file(case.config['state'] / 'worker.lock') as lock,
              patch.object(learning_scheduler, 'preflight_deferred', return_value=False),
              patch('scripts.learning_history_repeated.review_repeated', return_value=[]) as review):
            learning_worker.work(case.config, lock_fd=os.dup(lock.fileno()))
            learning_worker.work(case.config, lock_fd=os.dup(lock.fileno()))
        review.assert_called_once()
        self.assertEqual(0, learning_after_turn.status(case.db)['pending'])

    def test_queued_comparison_keeps_a_denial_through_reservation_cleanup(self):
        from scripts import learning_timing_background as timing

        for moment in ('reservation', 'timeout', 'timing', 'consent'):
            with self.subTest(moment=moment):
                case = self.fixture(policy={'auto_apply': False})
                case.batch()
                self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
                self.send(case, 'two', 10, session='b', prompt='Собери аварии с вечера')
                marker = case.config['state'] / 'enabled'
                held = marker.with_name('withheld')
                observed = []
                original = learning_after_turn.reserve_attempt
                job = timing.job

                def consent():
                    if moment != 'consent':
                        return runtime.require_model_consent()
                    marker.rename(held)
                    observed.append('consent')
                    try:
                        runtime.require_model_consent()
                    finally:
                        held.rename(marker)

                def reserve(db, witness, *args, **kwargs):
                    if not witness.endswith(':procedure-comparison') or moment == 'timing':
                        return original(db, witness, *args, **kwargs)
                    if moment == 'timeout':
                        case.db.execute('BEGIN IMMEDIATE')
                        db.execute('PRAGMA busy_timeout=1')

                    def trace(sql):
                        if sql == 'BEGIN IMMEDIATE':
                            marker.rename(held)
                            observed.append('waiting')

                    db.set_trace_callback(trace)
                    try:
                        return original(db, witness, *args, **kwargs)
                    finally:
                        db.set_trace_callback(None)
                        case.db.rollback()
                        if held.exists():
                            held.rename(marker)

                def measure(db, config, operation, *args, **kwargs):
                    if operation == 'comparison' and moment == 'timing':
                        observed.append('timing')
                        marker.rename(held)
                        db.set_trace_callback(lambda sql: observed.append('read') if 'FROM after_turn_queue' in sql else None)
                    return job(db, config, operation, *args, **kwargs)

                with (learning.private_worker_file(case.config['state'] / 'worker.lock') as lock,
                      patch.object(learning_after_turn, 'reserve_attempt', reserve),
                      patch.object(timing, 'job', measure),
                      patch('scripts.learning_history_repeated.require_model_consent', consent),
                      patch.object(learning_scheduler, 'preflight_deferred', return_value=False),
                      patch('scripts.learning_history_repeated.run_model') as model):
                    report = learning_worker.work(case.config, lock_fd=os.dup(lock.fileno()))
                if held.exists():
                    held.rename(marker)
                self.assertEqual([moment if moment in ('timing', 'consent') else 'waiting'], observed)
                self.assertEqual({'status': 'not_due', 'items': []}, report)
                self.assertEqual(0, learning_after_turn.status(case.db)['attempts_24h'])
                self.assertEqual(1, learning_after_turn.status(case.db)['pending'])
                model.assert_not_called()

    def test_early_grouping_uses_an_attempt_and_respects_the_cap(self):
        case = self.fixture()
        case.batch()
        self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
        self.send(case, 'two', 10, session='b', prompt='Собери аварии с вечера')
        for index in range(99):
            learning_after_turn.reserve_attempt(case.db, 'used-' + str(index), 1)
        with patch('scripts.learning_history_repeated.run_model', side_effect=ValueError('comparison stopped')):
            report = learning_worker.work(case.config)
        self.assertEqual(100, learning_after_turn.status(case.db)['attempts_24h'])
        self.assertEqual('deferred_budget', report['items'][0]['result']['status'])
        self.assertEqual(1, learning_after_turn.status(case.db)['pending'])
        self.assertEqual([], case.calls)

    def test_owner_opt_out_stops_queued_work_without_revoking_ordinary_reflect(self):
        from scripts.learning_defaults import PREFERENCES
        from scripts.learning_outcomes import continuous_controls

        case = self.fixture()
        case.batch()
        self.assertTrue(case.config['continuous_v1'])
        self.send(case, 'complex', 10)
        queued = case.db.execute("SELECT id FROM after_turn_queue WHERE status='pending'").fetchone()[0]
        settings = Path.home() / PREFERENCES
        write_json(settings, {'continuous_learning': False})
        current = learning.config_for(case.project)
        self.assertFalse(current['continuous_v1'])
        self.assertFalse(continuous_controls(current))
        self.assertFalse(learning_scheduler.policy(current))
        self.assertTrue(current['activity_v1'])
        self.assertTrue(current['automation']['reflect'])
        self.assertEqual(case.config['fingerprint'], current['fingerprint'])
        report = learning_batch.run_batch(current, case.db, after_turn_id=queued)
        self.assertEqual('approval_changed', report['status'])
        self.send(case, 'opted-out', 10)
        self.assertEqual(0, learning_after_turn.status(case.db)['pending'])
        self.assertEqual([], case.calls)
        write_json(settings, {})
        self.send(case, 'restored', 10)
        self.assertEqual(1, learning_after_turn.status(case.db)['pending'])

    def test_existing_enrollment_keeps_its_original_background_permissions(self):
        case = self.fixture()
        marker = case.config['state'] / 'enabled'
        approval = json.loads(marker.read_text())
        self.assertTrue(approval.pop('continuous_v1'))
        write_json(marker, approval)
        config = learning.config_for(case.project)
        self.assertTrue(config['activity_v1'])
        self.assertFalse(config['continuous_v1'])
        self.assertFalse(learning_scheduler.policy(config))
        self.send(case, 'old', 10)
        self.assertEqual(0, learning_after_turn.status(case.db)['pending'])

    def test_pending_activity_and_in_flight_call_stop_after_continuous_opt_out(self):
        for fresh in (True, False):
            with self.subTest(fresh=fresh):
                case = self.fixture()
                case.batch()
                self.send(case, 'complex', 10)
                queued = case.db.execute("SELECT id FROM after_turn_queue WHERE status='pending'").fetchone()[0]
                marker = case.config['state'] / 'enabled'
                approval = json.loads(marker.read_text())
                self.assertTrue(approval.pop('continuous_v1'))
                write_json(marker, approval)
                current = learning.config_for(case.project)
                self.assertTrue(current['automation']['reflect'])
                report = learning_batch.run_batch(
                    current if fresh else case.config, case.db, after_turn_id=queued,
                    reload_config=lambda: learning.config_for(case.project))
                self.assertIn('approval_changed', json.dumps(report))
                self.assertEqual([], case.calls)
                self.assertEqual(0, learning_after_turn.status(case.db)['pending'])

    def test_instruction_use_requires_matching_version_and_both_verbatim_excerpts(self):
        from scripts.learning_task_review import instruction_use

        outcome = 'Region columns in order A, B'
        evidence = [{'id': 7, 'skill': 'report', 'version': 'v2', 'answer': outcome}]
        catalog = {'report': {'skills': [{'complete': True, 'excerpt': 'Sort the columns alphabetically.'}]}}
        item = {'source_id': 7, 'instruction': 'Sort the columns alphabetically', 'outcome': 'in order A, B'}
        receipts = {'report': (None, 'v2')}
        receipt, = instruction_use(evidence, catalog, [item], receipts)
        self.assertEqual('model_inference', receipt['basis'])
        self.assertNotIn('columns', json.dumps(receipt))
        for update in ({'instruction': 'Invented'}, {'outcome': 'Success'}, {'source_id': 8}):
            self.assertEqual([], instruction_use(evidence, catalog, [{**item, **update}], receipts))
        self.assertEqual([], instruction_use(evidence, catalog, [item], {'report': (None, 'v1')}))
        catalog['report']['skills'][0]['complete'] = False
        self.assertEqual([], instruction_use(evidence, catalog, [item], receipts))
        catalog['report']['skills'][0]['complete'] = True
        evidence[0]['answer'] = (outcome + '\n') * 15
        self.assertGreater(len(evidence[0]['answer']), 350)
        self.assertEqual([], instruction_use(evidence, catalog, [{**item, 'outcome': evidence[0]['answer']}],
                                             receipts))

    def test_multiple_skill_loads_receive_review_without_presuming_use(self):
        case = self.fixture(existing=True)
        other = case.skill.parent / 'other-report'
        other.mkdir()
        (other / 'SKILL.md').write_text(case.document('Summarize other items.').replace(
            'name: report-owners', 'name: other-report'))
        case.config = learning.config_for(case.project)
        case.batch()
        case.decision = 'skip'
        case.capture('west')
        self.assertEqual(1, learning_after_turn.status(case.db)['pending'])
        report = learning_worker.work(case.config)
        self.assertEqual(['reflect'], case.calls, report)
        self.assertEqual('nothing_to_save', case.lesson()['status'])
        self.assertNotIn(case.step, (case.skill / 'SKILL.md').read_text())

    def test_unbound_follow_up_does_not_inherit_a_multi_skill_exchange(self):
        case = self.fixture(existing=True)
        other = case.skill.parent / 'other-report'
        other.mkdir()
        (other / 'SKILL.md').write_text(case.document('Summarize other items.').replace(
            'name: report-owners', 'name: other-report'))
        case.config = learning.config_for(case.project)
        case.capture('west')
        self.send(case, 'follow', 0, previous='west', session='session', prompt='Use a summary table instead please')
        entries = {item['turn']: item for item in learning_tasks._entries(case.db, case.config)}
        self.assertEqual(2, len(entries['west']['multiple']))
        self.assertIsNone(entries['follow']['multiple'])
        self.assertNotIn('previous_dialogue', json.loads(entries['follow']['details']))

    def test_newer_local_skill_is_reread_before_retry(self):
        case = self.fixture(existing=True)
        case.capture('west')
        case.capture('east')
        doc = case.skill / 'SKILL.md'
        def revise_during_inference(*args, **kwargs):
            result = case.propose(*args, **kwargs)
            doc.write_text(doc.read_text() + 'Keep this later instruction.\n')
            return result
        with patch('scripts.runtime.run_model', side_effect=revise_during_inference):
            case.batch()
        original = case.lesson()
        self.assertEqual('rebase', original.get('recovery'), original)
        self.assertEqual(original['lesson_id'], learning_replay.automatic_lesson(case.config, case.db))
        report = learning_worker.work(case.config)
        self.assertEqual(2, case.calls.count('reflect'), report)
        self.assertIn('Keep this later instruction.', doc.read_text())
        self.assertIsNone(learning_replay.automatic_lesson(case.config, case.db))

    def test_disabled_and_denied_calls_do_not_trigger(self):
        case = self.fixture(policy={'after_turn': {'tool_iterations': 2}})
        self.send(case, 'denied', 2, statuses={0: 'denied'})
        self.assertEqual(0, learning_after_turn.status(case.db)['pending'])
        self.send(case, 'enabled', 2)
        self.assertEqual(1, learning_after_turn.status(case.db)['pending'])
        other = self.fixture(policy={'after_turn': {'enabled': False}})
        self.send(other, 'disabled', 11)
        self.assertFalse(learning_after_turn.status(other.db)['pending'])

    def test_scheduler_restarts_a_full_catchup_without_new_events(self):
        case = self.fixture(policy={'max_candidates_per_batch': 1})
        for i, prompt in enumerate(('Collect unresolved service outages', 'Inspect bicycle brakes',
                                     'Calculate projected rates')):
            self.send(case, str(i), 0, prompt=prompt)
        case.decision = 'skip'
        case.batch()
        self.assertTrue(learning_scheduler.ready(case.db, case.config))
        for _ in range(2):
            self.assertEqual(1, learning_worker.work(case.config)['candidate_count'])
        self.assertFalse(learning_scheduler.ready(case.db, case.config))
        self.assertTrue(learning_scheduler.ready(case.db, case.config,
                                                now=datetime.now(timezone.utc) + timedelta(days=1)))
        self.assertFalse(learning_scheduler.policy({**case.config, 'automation_needs_approval': True}))

    def test_opt_out_does_not_resume_an_interrupted_automatic_retry(self):
        for kind in ('automatic', 'legacy', 'manual'):
            with self.subTest(kind=kind):
                self.check_interrupted_retry(kind)

    def check_interrupted_retry(self, kind):
        from scripts.learning_defaults import PREFERENCES

        case = self.fixture(existing=True, native=True)
        case.capture('west')
        case.capture('east')
        with patch('scripts.learning_reflection._draft', side_effect=ValueError(
                'The complete current instructions of the covering skill were unavailable to compare')):
            case.batch()
        lesson = learning_replay.automatic_lesson(case.config, case.db)
        self.assertTrue(lesson)
        with (patch('scripts.learning_reflection.reflect', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            learning_batch.run_batch(case.config, case.db, retry_lesson=lesson, automatic_retry=kind != 'manual',
                                     update=lambda *_: None)
        if kind == 'legacy':
            case.db.execute("UPDATE learning_batches SET schedule_kind=NULL WHERE status='running'")
            case.db.commit()
        write_json(Path.home() / PREFERENCES, {'continuous_learning': False})
        current = learning.config_for(case.project)
        with patch('scripts.learning_reflection.reflect', return_value={}) as reflect:
            report = learning_batch.run_batch(current, case.db, update=lambda *_: None)
            if kind == 'manual':
                reflect.assert_called_once()
                return
            reflect.assert_not_called()
        self.assertIn('approval_changed', json.dumps(report))

    def test_automatic_replay_selects_original_targets_and_retains_history(self):
        case = self.fixture(existing=True, native=True)
        case.capture('west')
        case.capture('east')
        with patch('scripts.learning_reflection._draft', side_effect=ValueError(
                'The complete current instructions of the covering skill were unavailable to compare')):
            case.batch()
        original = case.lesson()
        self.assertEqual('needs_review', original['status'])
        self.assertEqual(original['lesson_id'], learning_replay.automatic_lesson(case.config, case.db))
        report = learning_worker.work(case.config)
        self.assertEqual('applied_checked', report['items'][0]['result']['status'], report)
        self.assertIsNone(learning_replay.automatic_lesson(case.config, case.db))
        saved = [json.loads(r[0]) for r in case.db.execute('SELECT lesson FROM learning_lessons ORDER BY rowid')]
        self.assertEqual(original, saved[0])
        self.assertEqual(saved[0]['lesson_id'], saved[1]['retry_of'])
        self.assertEqual('unmeasured', saved[1]['benefit'])

    def test_interrupted_retry_reservation_does_not_commit_the_claim(self):
        case = self.fixture(existing=True, native=True, policy={'auto_apply': False})
        case.capture('west')
        case.capture('east')
        with patch('scripts.learning_reflection._draft', side_effect=ValueError(
                'The complete current instructions of the covering skill were unavailable to compare')):
            case.batch()
        lesson = learning_replay.automatic_lesson(case.config, case.db)
        self.assertTrue(lesson)
        marker = case.config['state'] / 'enabled'
        held = marker.with_name('withheld')
        original = learning_after_turn.reserve_attempt

        def reserve(*args, **kw):
            result = original(*args, **kw)
            self.assertEqual('reserved', result)
            marker.rename(held)
            return result

        def receipts():
            return {table: [tuple(row) for row in case.db.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('learning_batches', 'learning_batch_items', 'learning_lessons', 'after_turn_attempts')}

        before = receipts()
        with (learning.private_worker_file(case.config['state'] / 'worker.lock') as lock,
              patch.object(learning_after_turn, 'reserve_attempt', reserve),
              patch.object(learning_scheduler, 'preflight_deferred', return_value=False),
              patch('scripts.runtime.run_model') as model):
            report = learning_worker.work(case.config, lock_fd=os.dup(lock.fileno()))
        self.assertTrue(held.exists())
        held.rename(marker)
        self.assertEqual('not_due', report['status'])
        self.assertEqual(before, receipts())
        model.assert_not_called()
        self.assertEqual(lesson, learning_replay.automatic_lesson(case.config, case.db))

    def test_automatic_replay_charges_transport_retries_and_stops_at_budget(self):
        case = self.fixture(existing=True, native=True)
        case.capture('west')
        case.capture('east')
        with patch('scripts.learning_reflection._draft', side_effect=ValueError(
                'The complete current instructions of the covering skill were unavailable to compare')):
            case.batch()
        self.assertIsNotNone(learning_replay.automatic_lesson(case.config, case.db))

        def failed(prompt, output, model, **kwargs):
            output.mkdir(parents=True)
            result = {'harness': 'codex', 'status': 'failed', 'error_code': 'transient_transport'}
            write_json(output / 'run.json', result)
            return result

        def retry(*args, **kwargs):
            return learning_retries.run(failed, *args, **kwargs)

        with (patch('scripts.runtime.run_model', side_effect=retry), patch('time.sleep'),
              patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', 2)):
            report = learning_worker.work(case.config)
        self.assertEqual('blocked', report['status'], report)
        self.assertEqual(2, report['resources']['summary']['model_runs'])
        self.assertEqual(2, learning_after_turn.status(case.db)['attempts_24h'])

    def test_automatic_replay_waiting_preflight_preserves_only_unused_attempt(self):
        cases = [(status, started) for status in ('authorization_required', 'service_unavailable')
                 for started in (False, True)]
        for waiting, started in cases:
            with self.subTest(waiting=waiting, started=started):
                case = self.fixture(existing=True, native=True)
                case.capture('west')
                case.capture('east')
                with patch('scripts.learning_reflection._draft', side_effect=ValueError(
                        'The complete current instructions of the covering skill were unavailable to compare')):
                    case.batch()
                lesson = learning_replay.automatic_lesson(case.config, case.db)
                self.assertIsNotNone(lesson)

                def unavailable(prompt, output, model, **kwargs):
                    if started:
                        prior = output.with_name(output.name + '.retry-1')
                        prior.mkdir(parents=True)
                        write_json(prior / 'run.json', {'status': 'provider_error', 'error': '503'})
                    output.mkdir(parents=True)
                    result = {'status': 'preflight_error', 'error_code': waiting}
                    write_json(output / 'run.json', result)
                    return result

                learning_worker.wake.reset_mock()
                with patch('scripts.runtime.run_model', side_effect=unavailable) as model:
                    report = learning_worker.work(case.config)
                model.assert_called_once()
                learning_worker.wake.assert_not_called()
                self.assertEqual(waiting, report['status'], report)
                self.assertEqual(int(started), learning_after_turn.status(case.db)['attempts_24h'])
                self.assertEqual(None if started else lesson, learning_replay.automatic_lesson(case.config, case.db))
                if not started:
                    restored = learning_worker.work(case.config)
                    self.assertEqual('applied_checked', restored['items'][0]['result']['status'], restored)
                    self.assertEqual(1, learning_after_turn.status(case.db)['attempts_24h'])
                    self.assertIsNone(learning_replay.automatic_lesson(case.config, case.db))

    def test_bad_quote_reextracted_once_for_existing_or_new_skill(self):
        for existing in (True, False):
            with self.subTest(existing=existing):
                case = self.fixture(existing=existing, native=True)
                case.capture('west')
                case.capture('east')
                with patch('scripts.learning_task_review.check_examples', side_effect=ValueError(
                        'Example quotes do not match the cited request and outcome')):
                    case.batch()
                original = case.lesson()
                self.assertEqual('quote', original['recovery'])
                self.assertEqual(original['lesson_id'], learning_replay.automatic_lesson(case.config, case.db))
                report = learning_worker.work(case.config)
                self.assertEqual('applied_checked', report['items'][0]['result']['status'], report)
                self.assertIsNone(learning_replay.automatic_lesson(case.config, case.db))

    def test_interrupted_task_group_observes_owner_opt_out(self):
        from scripts.learning_defaults import PREFERENCES

        for grouped in (True, False):
            with self.subTest(grouped=grouped):
                case = self.fixture()
                self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
                if grouped:
                    self.send(case, 'two', 0, session='b', prompt='Собери аварии с вечера')

                def pair(entries, reviewed):
                    return {frozenset(entry['witness'] for entry in entries)} if grouped else set()

                with (patch('scripts.learning_semantics.comparisons', return_value=pair),
                      patch('scripts.learning_reflection.reflect', side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    case.batch()
                write_json(Path.home() / PREFERENCES, {'continuous_learning': False})
                with patch('scripts.learning_reflection.reflect', return_value={}) as reflect:
                    report = case.batch()
                    if grouped:
                        reflect.assert_not_called()
                        self.assertIn('approval_changed', json.dumps(report))
                    else:
                        reflect.assert_called_once()

    def test_semantic_pair_uses_grounded_model_citations_across_sessions(self):
        case = self.fixture()
        self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
        self.send(case, 'two', 0, session='b', prompt='Собери аварии с вечера')
        def compare(prompt, attempt, model, **kwargs):
            self.assertTrue(kwargs['text_only'])
            self.assertIn('аварии', prompt)
            self.assertIn('overnight', prompt)
            attempt.mkdir(parents=True)
            write_json(attempt / 'response.txt', {'lessons': [{
                'rule': 'Review the overnight service window.', 'applies_when': 'Incident summaries',
                'reason': 'Both requests ask about incidents since evening.',
                'evidence': [{'source_id': i, 'request_quote': term, 'outcome_quote': 'checked summary'}
                             for i, term in enumerate(('overnight', 'аварии'), 1)]}]})
            write_json(attempt / 'run.json', {'status': 'completed'})
            return {'status': 'completed'}
        case.decision = 'skip'
        with patch('scripts.learning_history_repeated.run_model', side_effect=compare):
            report = learning_worker.work(case.config)
        self.assertEqual(1, report['candidate_count'])
        self.assertEqual(2, len(case.lesson()['considered_task_ids']))
        self.assertEqual(1, report['resources']['phases']['procedure-comparison']['model_runs'])

    def test_comparison_never_includes_unrelated_skill_or_provider(self):
        from scripts.learning_semantics import comparisons
        from scripts.learning_batch import _scope_hash
        case = self.fixture()
        config = case.config
        config['skills']['topic'] = {'harnesses': {'codex': {'model': 'dedicated'}}}
        rows = [dict(skill=name, version='v', harness='codex', session=str(idx), turn='t', independent=str(idx),
                     id=idx, topic=str(idx), details=json.dumps({'prompt': name, 'answer': 'result'}))
                for idx, name in enumerate(('topic', 'topic', 'elsewhere'), 1)]
        with patch('scripts.learning_history_repeated.review_repeated', return_value=[]) as compare:
            group = comparisons(config, case.db, lambda: config, _scope_hash(config))
            group(rows, set())
        args, kwargs = compare.call_args
        self.assertEqual('topic', kwargs['skill_name'])
        self.assertEqual('dedicated', args[0]['automation']['harnesses']['codex']['model'])
        self.assertEqual(['topic', 'topic'], [row['request'] for row in args[1]])

    def test_retries_charge_failed_attempts_and_stop_on_denial(self):
        case = self.fixture()
        attempt = case.config['state'] / 'batches/42/test/reflector'
        def execute(prompt, output, model, **kwargs):
            output.mkdir(parents=True)
            result = {'status': 'timeout'}
            write_json(output / 'run.json', result)
            write_json(output / 'usage.json', {'executor': {'total_tokens': 13}})
            return result
        with learning_retries.retry_policy(case.config, case.db, 42), patch('time.sleep') as sleep:
            result = learning_retries.run(execute, 'test', attempt, 'demo', mode='optimizer')
        self.assertEqual('timeout', result['status'])
        self.assertEqual([2, 8], [item.args[0] for item in sleep.call_args_list])
        self.assertFalse(learning_retries.transient({'status': 'failed', 'error': '403 Forbidden'}))
        report = learning_resources.aggregate_batch_resources(
            case.config, 42, [{'name': 'test', 'operation': 'reflect'}])
        self.assertEqual(3, report['summary']['model_runs'])
        self.assertEqual(39, report['summary']['tokens']['total'])

    def test_codex_transport_failure_retries_under_existing_attempt_budget(self):
        case = self.fixture()
        attempt = case.config['state'] / 'batches/42/test/reflector'
        failure = {'harness': 'codex', 'status': 'failed', 'error_code': 'transient_transport',
                   'error': 'Codex turn did not complete successfully'}
        for change in ({'status': 'artifact_error'}, {'status': 'snapshot_error'}, {'harness': 'hermes'},
                       {'error_code': None}, {'status': 'preflight_error'}):
            self.assertFalse(learning_retries.transient({**failure, **change}))
        answers = iter([failure, {'status': 'completed'}])

        def execute(prompt, output, model, **kwargs):
            output.mkdir(parents=True)
            answer = next(answers)
            write_json(output / 'run.json', answer)
            return answer

        with learning_retries.retry_policy(case.config, case.db, 42, 'test-turn'), patch('time.sleep') as sleep:
            result = learning_retries.run(execute, 'test', attempt, 'demo', mode='optimizer')
        self.assertEqual('completed', result['status'])
        sleep.assert_called_once_with(2)
        self.assertEqual(failure, json.loads((attempt.with_name('reflector.retry-1') / 'run.json').read_text()))
        self.assertEqual(1, case.db.execute(
            "SELECT count(*) FROM after_turn_attempts WHERE batch_id=42 AND witness LIKE 'test-turn:retry:%'"
        ).fetchone()[0])

    def test_reviewer_costs_and_target_selection_are_counted_once(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        review = state / 'candidates/name/task-review-1'
        for folder in (review / 'outcome', review / 'review', state / 'batches/1/test/reflector-target'):
            folder.mkdir(parents=True)
            write_json(folder / 'run.json', {'status': 'completed'})
            write_json(folder / 'usage.json', {'executor': {'total_tokens': 12}})
        write_json(review / 'batch.json', {'batch_id': 1})
        item = {'operation': 'reflect', 'name': 'test', 'result': {'candidate_id': 'name'}}
        report = learning_resources.aggregate_batch_resources({'state': state}, 1, [item, item])
        self.assertEqual(3, report['summary']['model_runs'])
        self.assertEqual(36, report['summary']['tokens']['total'])
        other = learning_resources.aggregate_batch_resources({'state': state}, 2, [item])
        self.assertEqual(0, other['summary']['model_runs'])

    def test_idle_timer_handoff_rechecks_policy_and_never_holds_worker_lock(self):
        import fcntl
        import os

        case = self.fixture(policy={'scheduler': {'idle_minutes': 1}})
        timer_lock = case.config['state'] / 'timer.lock'
        now = learning_scheduler.time.time()
        disabled_at = now + 120

        def policy_at_check(root, home, *, clock_only=False, for_recovery=False):
            # The worker and the timing reader may both recheck enrollment
            # in one pass. Withdraw it at the second wake, independent of reads.
            return case.config if now < disabled_at else None

        def advance(seconds):
            nonlocal now
            now += seconds

        with (learning.private_worker_file(timer_lock) as lock,
              patch.object(learning_scheduler.time, 'time', side_effect=lambda: now),
              patch.object(learning_scheduler, '_launchagent_active', return_value=False)):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch('subprocess.Popen') as spawn:
                learning_scheduler.start(case.config)
                spawn.assert_not_called()
            with (patch.object(learning_scheduler, '_load', side_effect=policy_at_check),
                  patch.object(learning_scheduler.time, 'sleep', side_effect=advance) as sleep,
                  patch.object(learning, 'wake') as wake):
                learning_scheduler.serve(case.project, None, os.dup(lock.fileno()))
                wake.assert_called_once_with(case.config, scheduler=True)
                self.assertEqual([60, 60], [call.args[0] for call in sleep.call_args_list])

    def test_comparison_rechecks_selected_request_before_charging(self):
        self.check_comparison_inputs('protected')

    def test_comparison_returns_an_unissued_attempt_after_project_withdrawal(self):
        self.check_comparison_inputs('approval')

    def test_comparison_rechecks_approved_fixtures_for_short_requests(self):
        self.check_comparison_inputs('fixture')

    def test_comparison_rechecks_the_prepared_outcome(self):
        self.check_comparison_inputs('outcome')

    def test_comparison_preserves_unrelated_changes_and_more_than_six_fresh_sources(self):
        self.check_comparison_inputs('unrelated')

    def check_comparison_inputs(self, change):
        from scripts import learning_observations, learning_semantics

        case = self.fixture(native=True, policy={'auto_apply': False})
        case.batch()
        first = 'Summarize overnight incidents'
        self.send(case, 'one', 0, session='a', prompt=first)
        self.send(case, 'two', 0, session='b', prompt='List the monthly totals')
        if change == 'unrelated':
            for n in range(6):
                self.send(case, 'more', 0, session=str(n), prompt=f'Count entries for group {n}')
        entries = [dict(row, id=None) for row in learning_tasks._entries(case.db, case.config)]
        self.assertEqual(len(entries), 8 if change == 'unrelated' else 2)
        reached, sent = [], []

        def policy():
            if change == 'approval' and reached:
                return {**case.config, 'automation_needs_approval': True}
            return case.config

        compare = learning_semantics.comparisons(case.config, case.db, policy, learning_batch._scope_hash(case.config),
                                                  early_witness='sample')

        def send(prompt, *args, **kwargs):
            if change == 'fixture':
                (case.project / 'evals/held.json').write_text(first)
            elif change == 'outcome':
                action = {'area': 'table', 'operation': 'read', 'status': 'ok'}
                learning_observations.write_observation(case.db, 'codex', 'a', 'one', 'field-check', 'turn_facts',
                                                       'summary', 'sample', details={'actions': [action]})
                case.db.commit()
            elif change in {'protected', 'unrelated'}:
                # The JSON field name is not part of the task evidence.
                text = first if change == 'protected' else 'actions'
                holdout = dict(id='sample-compare', group='held', prompt=text, protect=True)
                with learning.connection(case.config) as writer:
                    learning_observations.save_protected_cases(writer, 'example', 'v1', [holdout])
            reached.append(change)
            runtime.require_model_consent()
            sent.append('comparison')
            return {'status': 'failed'}

        with patch('scripts.learning_history_repeated.run_model', side_effect=send) as prepared:
            if change == 'approval':
                from scripts.learning_scheduler_registry import InspectionStopped

                with self.assertRaises(InspectionStopped):
                    compare(entries, set())
            else:
                self.assertFalse(compare(entries, set()))
        prepared.assert_called_once()
        self.assertEqual(reached, [change])
        self.assertIn(first, prepared.call_args.args[0])
        self.assertIn('group 5' if change == 'unrelated' else 'monthly totals', prepared.call_args.args[0])
        self.assertEqual(sent, ['comparison'] if change == 'unrelated' else [])
        self.assertEqual(learning_after_turn.status(case.db)['attempts_24h'], len(sent))
        self.assertFalse(case.db.execute("SELECT 1 FROM observations WHERE kind='task'").fetchone())

    def test_denied_procedure_comparison_drops_protected_task_from_local_plan(self):
        from scripts import learning_observations, learning_semantics

        case = self.fixture(policy={'auto_apply': False})
        case.batch()
        first = 'Summarize overnight incidents'
        self.send(case, 'one', 0, session='a', prompt=first)
        self.send(case, 'two', 0, session='b', prompt='List the monthly totals')
        scope = learning_batch._scope_hash(case.config)
        compare = learning_semantics.comparisons(case.config, case.db, lambda: case.config, scope)
        sent = []

        def protect(*args, **kwargs):
            holdout = dict(id='sample-compare', group='held', prompt=first, protect=True)
            with learning.connection(case.config) as writer:
                learning_observations.save_protected_cases(writer, 'example', 'v1', [holdout])
            runtime.require_model_consent()
            sent.append(True)
            return {'status': 'failed'}

        with patch('scripts.learning_history_repeated.run_model', side_effect=protect) as prepared:
            items = learning_tasks.plan(case.db, case.config, scope_hash=scope, semantic=compare)
        prepared.assert_called_once()
        self.assertEqual(sent, [])
        self.assertEqual([r['session'] for item in items for r in item['rows']], ['b'])
        tasks = case.db.execute("SELECT session FROM observations WHERE kind='task'")
        self.assertEqual([row[0] for row in tasks], ['b'])

    def test_procedure_admission_rechecks_the_project_after_reading_protected_examples(self):
        from scripts import learning_reflection, learning_semantics

        case = self.fixture(policy={'auto_apply': False})
        case.batch()
        self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
        self.send(case, 'two', 0, session='b', prompt='List the monthly totals')
        order = []
        holdouts = learning_reflection._holdout_cases

        def policy():
            order.append('approval')
            return case.config

        def read(*args):
            order.append('holdout')
            return holdouts(*args)

        def send(*args, **kwargs):
            order.clear()
            runtime.require_model_consent()
            order.append('send')
            return {'status': 'failed'}

        scope = learning_batch._scope_hash(case.config)
        compare = learning_semantics.comparisons(case.config, case.db, policy, scope)
        with (patch.object(learning_reflection, '_holdout_cases', side_effect=read),
              patch('scripts.learning_history_repeated.run_model', side_effect=send)):
            learning_tasks.plan(case.db, case.config, scope_hash=scope, semantic=compare)
        self.assertIn('holdout', order)
        self.assertEqual(order[-2:], ['approval', 'send'])

    def test_explicit_worker_stops_planning_after_project_withdrawal(self):
        for early in (False, True):
            with self.subTest(early=early):
                case = self.fixture(policy={'auto_apply': False})
                if early:
                    case.batch()
                self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
                self.send(case, 'two', 10 if early else 0, session='b', prompt='List the monthly totals')
                marker = case.config['state'] / 'enabled'
                held = marker.with_name('withheld')
                sent = []

                def withdraw(*args, **kwargs):
                    marker.rename(held)
                    runtime.require_model_consent()
                    sent.append(True)
                    return {'status': 'failed'}

                with patch('scripts.learning_history_repeated.run_model', side_effect=withdraw) as prepared:
                    report = learning_worker.work(case.config)
                prepared.assert_called_once()
                self.assertTrue(held.exists())
                self.assertFalse(sent)
                self.assertFalse(case.db.execute("SELECT 1 FROM observations WHERE kind='task'").fetchone())
                self.assertEqual(learning_after_turn.status(case.db)['attempts_24h'], 0)
                self.assertEqual(report['status'], 'not_due')
                if early:
                    # Preserve the preceding scheduled receipt and the pending turn.
                    self.assertEqual(learning_after_turn.status(case.db)['pending'], 1)
                else:
                    self.assertEqual(report['reason'], 'policy_unavailable_or_disabled')

    def test_explicit_worker_keeps_a_denied_retry_out_of_the_plan_while_the_journal_is_busy(self):
        from scripts import learning_history_repeated as repeated

        self.assertIs(repeated.run_model, runtime.run_model)
        for transaction in ('BEGIN', 'BEGIN IMMEDIATE'):
            with self.subTest(transaction=transaction):
                case = self.fixture(policy={'auto_apply': False})
                case.batch()
                self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
                self.send(case, 'two', 10, session='b', prompt='List the monthly totals')
                marker = case.config['state'] / 'enabled'
                reserve = learning_after_turn.reserve_attempt
                run = repeated.run_model

                def withdraw(db, witness, *args, **kwargs):
                    result = reserve(db, witness, *args, **kwargs)
                    if ':retry:' in witness and result == 'reserved':
                        marker.rename(marker.with_name('withheld'))
                        db.execute('PRAGMA busy_timeout=1')
                        case.db.execute(transaction)
                        case.db.execute('SELECT COUNT(*) FROM after_turn_attempts').fetchone()
                    return result

                def compare(*args, **kwargs):
                    try:
                        return run(*args, **kwargs)
                    finally:
                        case.db.rollback()  # The other connection is busy only during the call.

                with (patch.object(learning_after_turn, 'reserve_attempt', side_effect=withdraw),
                      patch.object(repeated, 'run_model', side_effect=compare),
                      patch.object(runtime, '_run_once', return_value={'status': 'rate_limited'}) as send,
                      patch.object(learning_retries.time, 'sleep')):
                    report = learning_worker.work(case.config)
                send.assert_called_once()
                self.assertFalse(marker.exists())
                self.assertFalse(case.db.execute("SELECT 1 FROM observations WHERE kind='task'").fetchone())
                self.assertEqual(report['status'], 'not_due')
                status = learning_after_turn.status(case.db)
                self.assertEqual((status['pending'], status['attempts_24h']), (1, 1))

    def test_semantic_pair_does_not_consume_a_holdout(self):
        case = self.fixture(native=True)
        self.send(case, 'one', 0, session='a', prompt='Summarize overnight incidents')
        self.send(case, 'two', 0, session='b', prompt='Write a report of account owners from the supplied ledger: held.')
        case.decision = 'skip'
        with patch('scripts.learning_history_repeated.run_model') as comparison:
            report = learning_worker.work(case.config)
            self.assertEqual(1, report['candidate_count'])
            comparison.assert_not_called()

    def test_retry_rechecks_consent_before_any_second_call(self):
        case = self.fixture()
        called = []
        def execute(prompt, output, model, **kwargs):
            called.append(True)
            return {'status': 'runner_error', 'error': '503 temporarily unavailable'}
        def consent():
            if called:
                raise PermissionError('revoked')
        with (learning_retries.retry_policy(case.config, case.db, 1),
              runtime.model_consent(consent), patch('time.sleep'), self.assertRaises(PermissionError)):
            learning_retries.run(execute, 'test', case.config['state'] / 'attempt', 'demo', mode='judge')
        self.assertEqual(1, len(called))

    def test_periodic_retry_observes_continuous_opt_out_during_backoff(self):
        case = self.fixture(policy={'periodic_review': {'mode': 'improve'}})
        called = []

        def once(*args, **kwargs):
            called.append(True)
            return {'status': 'timeout'}

        def revoke(_delay):
            marker = case.config['state'] / 'enabled'
            approval = json.loads(marker.read_text())
            self.assertTrue(approval.pop('continuous_v1'))
            write_json(marker, approval)

        def periodic(*args, **kwargs):
            return learning_retries.run(once, 'test', case.config['state'] / 'attempt', 'demo', mode='judge')

        with (patch('scripts.learning_periodic.run_review', side_effect=periodic),
              patch('scripts.learning_retries.time.sleep', side_effect=revoke),
              self.assertRaisesRegex(ValueError, 'Periodic review approval changed')):
            learning_worker.work(case.config, periodic_review_now=True)
        self.assertEqual([True], called)

    def test_no_retry_of_conflict_or_owner_only_target(self):
        for key, value in (('contradiction', True), ('recovery', 'owner'), ('candidate_id', 'staged')):
            self.assertFalse(learning_replay.reconsiderable({
                'status': 'needs_review', 'targets': ['one', 'two'], 'considered_task_ids': [1], key: value}))

    def test_short_follow_up_is_off_when_corrections_disabled(self):
        case = self.fixture(policy={'after_turn': {'on_correction': False}})
        self.send(case, 'a', 0)
        self.send(case, 'b', 0, previous='a', prompt='Use a table this time')
        self.assertFalse(learning_after_turn.pending(case.db))

    def test_automation_defaults_and_bad_types(self):
        policy = learning_automation.default_automation({'codex': {'model': 'offline-test-model'}})
        parsed = learning_automation.parse_automation({'selection': 'all', 'automation': policy})
        self.assertEqual(10, parsed['after_turn']['tool_iterations'])
        self.assertEqual(15, parsed['scheduler']['idle_minutes'])
        self.assertEqual('improve', parsed['periodic_review']['mode'])
        self.assertFalse(parsed['ab_before_apply'])
        for key, invalid in [('after_turn', {'tool_iterations': True}), ('scheduler', {'idle_minutes': 0}),
                             ('continuous_learning', {'rollback_on_regression': 'yes'})]:
            with self.assertRaises(ValueError):
                learning_automation.parse_automation({'automation': {key: invalid}})
