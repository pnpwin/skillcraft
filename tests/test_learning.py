import json
import importlib.util
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
import sqlite3
import shutil
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_worker
from scripts.utils import digest, tree_hash, write_json
from tests import REPO
from tests.revision_review_fixtures import dispatch_learning_model


capture_spec = importlib.util.spec_from_file_location(
    'codex_learning_capture', REPO / 'plugins/skillcraft/src/codex/learning_capture.py')
codex_capture = importlib.util.module_from_spec(capture_spec)
capture_spec.loader.exec_module(codex_capture)


class LearningTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        directory = Path(self.temp.name).resolve()
        self.project = directory / 'project'
        self.home = directory / 'home'
        self.source = self.project / '.agents/skills/demo'
        self.source.mkdir(parents=True)
        self.markdown = self.source / 'SKILL.md'
        self.markdown.write_text('---\nname: demo\ndescription: A demo skill.\n---\n\nOld behavior.\n')
        self.configuration = {
            'schema_version': 1, 'enabled': True, 'skills': {'demo': {
                'source': '.agents/skills/demo', 'train': 'train.json', 'holdout': 'holdout.json',
                'harnesses': {'codex': {'model': 'gpt-test'}}, 'repeats': 2, 'auto_apply': True,
            }},
        }
        self.write_cases()
        write_json(self.project / learning.CONFIG, self.configuration)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {learning.INTERNAL: '0'}))
        self.real_wake = learning.wake
        self.wake = self.enterContext(patch.object(learning, 'wake'))
        self.config = learning.config_for(self.project, enrolling=True)

    def enable(self):
        self.config['state'].mkdir(parents=True, exist_ok=True)
        write_json(self.config['state'] / 'enabled', learning.approval_record(self.config))
        self.config = learning.config_for(self.project)

    def test_legacy_wake_rechecks_enrollment_after_opening_the_log(self):
        self.enable()
        self.assertIsNone(self.config['automation'])
        opening = learning.private_worker_file

        def withdraw(path):
            stream = opening(path)
            if path.name == 'worker.log':
                (self.config['state'] / 'enabled').unlink()
            return stream

        with patch.object(learning.subprocess, 'Popen') as spawn:
            with patch.object(learning, 'private_worker_file', side_effect=withdraw):
                self.real_wake(self.config)
            self.assertIsNone(learning.config_for(self.project))
            spawn.assert_not_called()
            self.enable()
            self.real_wake(self.config)
            spawn.assert_called_once()

    def pending_model_evidence(self):
        with learning.connection(self.config) as db:
            learning.queue(db, 'security-review')
            learning.record(db, 'repair-a', 'demo', tree_hash(self.source), 'feedback', 'codex', 's', '1',
                            'case:a', 'a', 'correction', 'Keep the supplied date.', True)

    def message(self, session, turn, role, text='', *, binds=False, harness='codex', target=None,
                tool_events=None, model_steps=0):
        loaded = learning.source_inventory(self.config) if binds else []
        return learning.observe(self.project, harness, session, turn, role, text, loaded, target_turn=target,
                                tool_events=tool_events, model_steps=model_steps)

    def enable_reflect(self):
        self.configuration.update(selection='all', automation={
            'reflect': True, 'create': True, 'harnesses': {'codex': {'model': 'gpt-test'}},
        })
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.enable()

    def test_message_threshold_dedup_and_opt_in(self):
        self.assertFalse(self.message('s', 'pre', 'user'))
        self.enable()
        for index in range(7):
            self.assertTrue(self.message('s', str(index), 'user'))
            self.assertFalse(self.message('s', str(index), 'user'))
            self.assertTrue(self.message('s', str(index), 'assistant'))
        self.wake.assert_not_called()
        self.assertTrue(self.message('s', '15', 'user'))
        self.wake.assert_called_once()
        worker = patch.object(learning_worker, 'run_model', side_effect=AssertionError('No optimizer call expected'))
        with worker:
            learning_worker.work(self.config)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 15)
            self.assertEqual(db.execute('SELECT status FROM checkpoints').fetchone()[0], 'done')
        self.configuration['skills']['demo']['auto_apply'] = False
        write_json(self.project / learning.CONFIG, self.configuration)
        self.assertFalse(self.message('s', 'changed', 'user'))

    def test_reflect_activity_counts_completed_pairs_and_coalesces_local_checkpoints(self):
        self.enable_reflect()
        self.enterContext(patch('scripts.learning_batch.due', return_value=False))
        for index in range(4):
            self.message('activity', str(index), 'user', f'prompt {index}')
            self.message('activity', str(index), 'assistant', f'answer {index}')
        self.message('activity', '4', 'user', 'fifth prompt')
        with learning.connection(self.config) as db:
            self.assertEqual({'messages': 9, 'completed_turns': 4, 'tool_calls': 0},
                             learning.activity_status(db)['counts'])
            self.assertEqual(0, learning.activity_status(db)['checkpoint_count'])
        events = [
            {'id': 'tool-ok', 'tool': 'read', 'status': 'ok'},
            {'id': 'tool-error', 'tool': 'run', 'status': 'error'},
            {'id': 'tool-completed', 'tool': 'run', 'status': 'unknown', 'completed': True},
            {'id': 'tool-unknown', 'tool': 'edit', 'status': 'unknown'},
        ]
        self.message('activity', '4', 'assistant', 'fifth answer', tool_events=events, model_steps=3)
        with learning.connection(self.config) as db:
            status = learning.activity_status(db)
            self.assertEqual({'messages': 10, 'completed_turns': 5, 'tool_calls': 3}, status['counts'])
            self.assertEqual(1, status['checkpoint_count'])
            self.assertEqual([1], status['checkpoint_ids'])
            self.assertEqual(3, db.execute('SELECT SUM(steps) FROM model_steps').fetchone()[0])
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0])
        self.message('activity', '5', 'user', 'sixth prompt')
        with learning.connection(self.config) as db:
            self.assertEqual({'messages': 11, 'completed_turns': 5, 'tool_calls': 3},
                             learning.activity_status(db)['counts'])
        stream = StringIO()
        with redirect_stdout(stream):
            self.assertEqual(0, learning.main(['status', str(self.project)]))
        self.assertEqual(11, json.loads(stream.getvalue())['activity']['counts']['messages'])
        self.wake.assert_not_called()

    def test_reflect_activity_completed_turn_threshold_9_10_11_and_reenable(self):
        self.enable_reflect()
        self.enterContext(patch('scripts.learning_batch.due', return_value=False))
        for index in range(9):
            self.message('turns', str(index), 'user', f'prompt {index}')
            self.message('turns', str(index), 'assistant', f'answer {index}')
        with learning.connection(self.config) as db:
            status = learning.activity_status(db)
            self.assertEqual(9, status['counts']['completed_turns'])
            self.assertEqual(1, status['checkpoint_count'])

        # A second explicit enable keeps the activity epoch and its checkpoint cursor.
        write_json(self.config['state'] / 'enabled', learning.approval_record(self.config))
        self.config = learning.config_for(self.project)
        for index in (9, 10):
            self.message('turns', str(index), 'user', f'prompt {index}')
            self.message('turns', str(index), 'assistant', f'answer {index}')
            with learning.connection(self.config) as db:
                status = learning.activity_status(db)
                self.assertEqual(index + 1, status['counts']['completed_turns'])
                self.assertEqual(2 if index >= 9 else 1, status['checkpoint_count'])
        self.wake.assert_not_called()

    def test_reflect_activity_tool_calls_are_unique_and_unknown_is_not_complete(self):
        self.enable_reflect()
        self.enterContext(patch('scripts.learning_batch.due', return_value=False))
        for index in range(8):
            self.message('tools', str(index), 'user', f'prompt {index}')
            self.message('tools', str(index), 'assistant', f'answer {index}', tool_events=[
                {'id': f'call-{index}', 'tool': 'read', 'status': 'ok'}])
        self.message('tools', '8', 'user', 'ninth prompt')
        self.message('tools', '8', 'assistant', 'ninth answer', tool_events=[
            {'id': 'call-8', 'tool': 'read', 'status': 'ok'},
            {'id': 'call-8', 'tool': 'read', 'status': 'ok'},
            {'id': 'unknown', 'tool': 'read', 'status': 'unknown'},
        ])
        with learning.connection(self.config) as db:
            status = learning.activity_status(db)
            self.assertEqual(9, status['counts']['tool_calls'])
            self.assertEqual(1, status['checkpoint_count'])  # message threshold only
        self.message('tools', '9', 'user', 'tenth prompt')
        self.message('tools', '9', 'assistant', 'tenth answer', tool_events=[
            {'id': 'call-9', 'tool': 'run', 'status': 'timeout'}])
        with learning.connection(self.config) as db:
            status = learning.activity_status(db)
            self.assertEqual(10, status['counts']['tool_calls'])
            self.assertEqual(2, status['checkpoint_count'])
        self.message('tools', '10', 'user', 'eleventh prompt')
        self.message('tools', '10', 'assistant', 'eleventh answer', tool_events=[
            {'id': 'call-10', 'tool': 'run', 'status': 'denied'}])
        with learning.connection(self.config) as db:
            status = learning.activity_status(db)
            self.assertEqual(10, status['counts']['tool_calls'])  # A denied call did not execute.
            self.assertEqual(2, status['checkpoint_count'])
        self.wake.assert_not_called()

    def test_reflect_activity_counter_update_rolls_back_with_schema_check_failure(self):
        self.enable_reflect()
        with self.assertRaises(sqlite3.IntegrityError):
            with learning.connection(self.config) as db:
                learning.activity_checkpoint(db, 'codex', 'rollback', 'turn', message_added=True,
                                             turn_added=True, tool_calls_added=1)
                db.execute('INSERT INTO activity_state(id) VALUES (2)')
        with learning.connection(self.config) as db:
            self.assertEqual({'messages': 0, 'completed_turns': 0, 'tool_calls': 0},
                             learning.activity_status(db)['counts'])
            self.assertEqual(0, learning.activity_status(db)['checkpoint_count'])

    def test_due_batch_wakes_only_on_the_new_completed_pair(self):
        from scripts.learning_batch import run_batch

        self.enable_reflect()
        last_week = datetime.now(timezone.utc) - timedelta(days=8)
        with learning.connection(self.config) as db:
            self.assertEqual([], run_batch(self.config, db, now=last_week)['items'])
        self.message('native', 'orphan', 'assistant', 'A final without a paired request')
        self.message('native', 'completed', 'user', 'Start the next ordinary turn')
        self.wake.assert_not_called()
        self.assertTrue(self.message('native', 'completed', 'assistant', 'A complete answer'))
        self.assertFalse(self.message('native', 'completed', 'assistant', 'A complete answer'))
        self.wake.assert_called_once()

    def test_legacy_enrollment_cannot_activate_dormant_automation(self):
        self.configuration['selection'] = 'all'
        self.configuration['automation'] = {'create': True, 'harnesses': {'codex': {'model': 'test'}}}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        legacy = learning.approval_record(self.config)
        legacy.pop('automation')
        write_json(self.config['state'] / 'enabled', legacy)
        self.config = learning.config_for(self.project)
        self.assertTrue(self.message('s', 't', 'user', 'Synthetic evidence'))

        with (patch('scripts.learning_batch.run_batch', return_value={'status': 'started'}) as batch,
              patch.object(learning_worker, 'run_model') as model):
            report = learning_worker.work(self.config)
        batch.assert_not_called()
        model.assert_not_called()
        self.assertEqual('approval_required', report['status'])

        stream = StringIO()
        with redirect_stdout(stream):
            self.assertEqual(0, learning.main(['status', str(self.project)]))
        self.assertEqual('approval_required', json.loads(stream.getvalue())['automation']['status'])

        with redirect_stdout(StringIO()):
            self.assertEqual(0, learning.main(['enable', str(self.project)]))
        self.config = learning.config_for(self.project)
        with patch('scripts.learning_batch.run_batch', return_value={'status': 'started'}) as batch:
            self.assertEqual('started', learning_worker.work(self.config)['status'])
        batch.assert_called_once()

    def test_scheduled_retry_reports_unsupported_without_queuing(self):
        self.configuration['automation'] = {'improve': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.enable()
        error = StringIO()
        with (redirect_stderr(error), redirect_stdout(StringIO()),
              patch.object(learning_worker, 'work', return_value=None) as worker):
            result = learning.main(['work', str(self.project), '--retry-blocked'])

        self.assertEqual(1, result)
        self.assertIn('checkpoint-based Learning', error.getvalue())
        worker.assert_not_called()
        with learning.connection(self.config) as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0])

    def test_checkpoint_retry_queues_validation(self):
        self.enable()
        with patch.object(learning_worker, 'work', return_value=None) as worker:
            self.assertEqual(0, learning.main(['work', str(self.project), '--retry-blocked']))

        worker.assert_called_once()
        with learning.connection(self.config) as db:
            self.assertEqual(1, db.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE witness LIKE 'manual-retry:%' AND status='pending'"
            ).fetchone()[0])

    def test_both_harnesses_attribute_corrections_to_loaded_revision(self):
        self.enable()
        for session, harness, text in [('a', 'codex', 'Проверил, всё работает'),
                                       ('b', 'opencode', 'Это не работает'),
                                       ('c', 'opencode', 'Исправь: неверный срок')]:
            self.message(session, 'old', 'assistant', binds=True, harness=harness)
            self.message(session, 'next', 'user', text, harness=harness, target='old')
        self.message('no_skill', '1', 'assistant')
        self.message('no_skill', '2', 'user', 'Всё работает')
        with learning.connection(self.config) as db:
            rows = db.execute('SELECT * FROM evidence ORDER BY id').fetchall()
        self.assertEqual([row['kind'] for row in rows], ['success', 'failure', 'correction'])
        self.assertEqual([row['harness'] for row in rows], ['codex', 'opencode', 'opencode'])
        self.assertTrue(all(row['turn'] == 'old' and row['version'] == tree_hash(self.source) for row in rows))
        self.assertFalse(learning_worker.unique_batch(rows))

    def test_redacts_credentials_and_ignores_questions(self):
        self.assertIsNone(learning.classify('Всё работает?'))
        self.assertEqual(learning.classify('Подтверждаю, что не работает'), 'failure')
        self.assertNotIn('sk-abcdefghijk', learning.sanitize('token: sk-abcdefghijk'))
        self.assertNotIn('github_pat_', learning.sanitize('github_pat_abcdefghijk1234567890'))
        self.assertNotIn('synthetic-password', learning.sanitize(
            'postgresql://alice:synthetic-password@localhost/db'))
        self.assertNotIn('secret', learning.sanitize('https://user:secret@example.test/path'))

    def test_explicit_correct_result_confirmation(self):
        self.assertEqual(learning.classify('I verified this result is correct. Reply ACK only.'), 'success')
        self.assertEqual(learning.classify('I confirmed that the output is correct!'), 'success')
        for text in (
            'I verified this result is correct?',
            'I verified this result is not correct.',
            'I verified this result is correct only if the date is updated.',
        ):
            with self.subTest(text=text):
                self.assertIsNone(learning.classify(text))

    def test_preview_groups_evidence_by_version_and_independent_case_without_notes(self):
        self.enable()
        version = tree_hash(self.source)
        with learning.connection(self.config) as db:
            learning.record(db, 'one', 'demo', version, 'feedback', 'codex', 'session-a', 'turn-a',
                            'case-a', 'train-1', 'failure', 'Private transcript excerpt')
            learning.record(db, 'two', 'demo', version, 'feedback', 'codex', 'session-b', 'turn-b',
                            'case-a', 'train-1', 'correction', 'Another private transcript excerpt')
            learning.record(db, 'old', 'demo', 'old-version', 'feedback', 'codex', 'session-c', 'turn-c',
                            'case-b', 'train-2', 'success', 'Old version evidence')
        view = learning.learning_view(self.config)
        current = [item for item in view['groups'] if item['version'] == version]
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]['independent_case'], 'case-a')
        self.assertEqual(current[0]['evidence_count'], 2)
        self.assertEqual(current[0]['verdicts'], {'failure': 1, 'correction': 1})
        self.assertEqual(len(view['groups']), 2)
        self.assertEqual(view['preview'][0]['state'], 'insufficient_evidence')
        self.assertEqual(view['preview'][0]['next_action'], 'collect_independent_evidence')
        self.assertNotIn('Private transcript', json.dumps(view))
        with learning.connection(self.config) as db:
            learning.record(db, 'verified-defect', 'demo', version, 'tool_check', 'codex', 's',
                            't', 'case-new', 'train-2', 'failure', 'Reproduced defect', True)
        self.assertEqual(learning.learning_view(self.config)['preview'][0]['state'], 'waiting_for_checkpoint')

    def test_status_history_reports_only_redacted_metadata(self):
        self.enable()
        attempt = self.config['state'] / 'revisions' / '1' / 'demo'
        attempt.mkdir(parents=True)
        write_json(attempt / 'report.json', {
            'status': 'blocked', 'reason': f'Fixture changed at {self.project}/secret.txt',
            'evidence': [1, 2], 'optimizer': {'reused_from': str(self.project / 'prior-proposal')},
            'transcript': 'must not appear',
        })
        with learning.connection(self.config) as db:
            db.execute('INSERT INTO revisions(checkpoint,skill,version,status,path) VALUES (1,?,?,?,?)',
                       ('demo', tree_hash(self.source), 'blocked', str(attempt)))
        view = learning.learning_view(self.config)
        history = view['history'][0]
        self.assertEqual(history['reason'], 'Evaluation fixture changed')
        self.assertEqual(history['evidence_count'], 2)
        self.assertEqual(history['retry'], 'reused_verified_proposal')
        self.assertNotIn(str(self.project), json.dumps(view))
        self.assertNotIn('prior-proposal', json.dumps(view))
        self.assertNotIn('transcript', json.dumps(view))
        write_json(attempt / 'report.json', ['Invalid report shape'])
        self.assertNotIn('reason', learning.learning_view(self.config)['history'][0])

    def test_learning_view_never_calls_model_for_insufficient_evidence(self):
        self.enable()
        with patch.object(learning_worker, 'run_model', side_effect=AssertionError('status must stay local')) as model:
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(learning.main(['status', str(self.project)]), 0)
            summary = json.loads(output.getvalue())
            self.assertEqual(summary['next_actions'][0]['state'], 'insufficient_evidence')
            self.assertIn('evidence_groups', summary)
        model.assert_not_called()

    def test_preview_reports_missing_prerequisites_for_explicit_skills(self):
        options = self.configuration['skills']['demo']
        for removed, reason in (
            (('train', 'holdout'), 'Capture only until train and holdout data are configured'),
            (('harnesses',), 'Required harness model settings are incomplete'),
        ):
            with self.subTest(removed=removed):
                self.configuration['skills']['demo'] = {k: v for k, v in options.items() if k not in removed}
                write_json(self.project / learning.CONFIG, self.configuration)
                self.config = learning.config_for(self.project, enrolling=True)
                self.enable()
                if removed == ('train', 'holdout'):
                    with learning.connection(self.config) as db:
                        for i in range(3):
                            learning.record(db, f'capture-{i}', 'demo', tree_hash(self.source), 'session',
                                            'codex', 's', str(i), f'case-{i}', None, 'success', 'Verified')
                preview = learning.learning_view(self.config)['preview'][0]
                self.assertEqual(preview['evidence_count'], 3)
                self.assertEqual(preview['state'], 'blocked')
                self.assertEqual(preview['reason'], reason)
                self.assertEqual(preview['next_action'], 'review_learning_configuration')

    def test_preview_reports_stale_approval_for_explicit_skills(self):
        self.enable()
        self.pending_model_evidence()
        self.assertEqual(learning.learning_view(self.config)['preview'][0]['state'], 'queued')
        write_json(self.project / 'train.json', {'evals': [{
            'id': 'changed', 'prompt': 'Changed training data', 'expectations': ['Stable date'],
        }]})
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(learning.main(['status', str(self.project)]), 0)
        preview = json.loads(output.getvalue())['next_actions'][0]
        self.assertEqual(preview['state'], 'blocked')
        self.assertIn('re-enable learning', preview['reason'])
        self.assertEqual(preview['next_action'], 'review_learning_configuration')

    def test_changed_dataset_blocks_model_until_owner_reenables(self):
        self.enable()
        self.pending_model_evidence()
        write_json(self.project / 'train.json', {'evals': [{
            'id': 'changed', 'prompt': 'New unauthorized training case', 'expectations': ['Stable date'],
        }]})
        with patch.object(learning_worker, 'run_model') as model:
            learning_worker.work(self.config)
        model.assert_not_called()
        self.enable()
        self.assertIsInstance(learning.require_model_approval(self.config), dict)

    def check_checkpoint_after_wait(self, scenario):
        from scripts import learning_dispatch, learning_priority, runtime

        self.configuration['skills']['demo']['auto_apply'] = False
        policy = self.project / learning.CONFIG
        write_json(policy, self.configuration)
        original = policy.read_bytes()
        self.config = learning.config_for(self.project, enrolling=True)
        self.enable()
        with learning.connection(self.config) as db:
            learning.queue(db, 'legacy-wake')
            learning.record(db, 'legacy', 'demo', tree_hash(self.source), 'feedback', 'codex', 's', '1',
                            'case:fail', 'fail', 'correction', 'Keep the supplied date.', True)
        self.assertIsNone(self.config['automation'])
        busy = {None}
        grants = []

        def finish(_):
            launch.assert_not_called()
            if scenario == 'malformed':
                policy.write_text('{')
            elif scenario == 'revoked':
                (self.config['state'] / 'enabled').unlink()
            busy.clear()

        def execute(*args, **kwargs):
            if scenario == 'unavailable' and launch.call_count == 1:
                raise learning_dispatch.Deferred('service_unavailable')
            learning_dispatch._ticket.get().granted = True
            grants.append(launch.call_count)
            if scenario == 'reconnect':
                # Hermes may seek a second admission on the same ticket.
                (self.config['state'] / 'enabled').unlink()
                runtime.require_model_consent()
                self.fail('Reconnect continued after revocation')
            return {'status': 'failed'}

        with (learning.private_worker_file(self.config['state'] / 'worker.lock') as lock,
              patch.object(learning_priority, 'foreground', return_value=busy),
              patch.object(learning_dispatch, 'sleep', side_effect=finish) as wait,
              patch.object(runtime, '_run_once', side_effect=execute) as launch):
            first = learning_worker.work(self.config, lock_fd=os.dup(lock.fileno()))
            wait.assert_called_once()
            admitted = scenario in {'failed', 'reconnect'}
            self.assertEqual(int(admitted), len(grants))
            if scenario == 'unavailable':
                self.assertEqual('service_unavailable', first['status'])
            if scenario == 'malformed':
                policy.write_bytes(original)
            elif scenario in {'revoked', 'reconnect'}:
                self.enable()
            with learning.connection(self.config) as db:
                learning.queue(db, 'second-wake')
            learning_worker.work(self.config, lock_fd=os.dup(lock.fileno()))
            self.assertEqual(1, len(grants))
            with learning.connection(self.config) as db:
                states = [row[0] for row in db.execute('SELECT status FROM revisions ORDER BY id')]
            self.assertEqual(['interrupted' if scenario == 'unavailable' else 'blocked',
                              'retry_suppressed' if admitted else 'blocked'], states)

    def test_automatic_checkpoint_rechecks_enrollment_after_foreground_wait(self):
        self.check_checkpoint_after_wait('revoked')

    def test_checkpoint_can_resume_after_unreadable_consent_is_restored(self):
        self.check_checkpoint_after_wait('malformed')

    def test_automatic_checkpoint_resumes_once_after_foreground_wait(self):
        self.check_checkpoint_after_wait('failed')

    def test_denial_after_first_checkpoint_grant_does_not_authorize_replay(self):
        self.check_checkpoint_after_wait('reconnect')

    def test_checkpoint_can_recover_when_the_native_client_exits_before_grant(self):
        self.check_checkpoint_after_wait('unavailable')

    def test_changed_fixture_blocks_model_until_owner_reenables(self):
        fixture = self.project / 'fixture.txt'
        fixture.write_text('Owner approved fixture')
        write_json(self.project / 'train.json', {'evals': [{
            'id': 'fail', 'prompt': 'Training owner', 'expectations': ['Stable date'],
            'files': [str(fixture)],
        }]})
        self.enable()
        self.pending_model_evidence()
        fixture.write_text('Changed fixture')
        with patch.object(learning_worker, 'run_model') as model:
            learning_worker.work(self.config)
        model.assert_not_called()

    def test_changed_frozen_fixture_is_rejected_before_optimizer(self):
        fixture = self.project / 'fixture.txt'
        fixture.write_text('Owner approved fixture')
        write_json(self.project / 'train.json', {'evals': [{
            'id': 'fail', 'prompt': 'Training owner', 'expectations': ['Stable date'],
            'files': [str(fixture)],
        }]})
        self.enable()
        self.pending_model_evidence()
        snapshot = learning_worker.snapshot_fixtures

        def mutate_frozen(rows, skill, workspace):
            frozen, hashes = snapshot(rows, skill, workspace)
            copied = Path(frozen['fail'][0])
            copied.write_text('Changed after snapshot hash')
            return frozen, hashes

        with (patch.object(learning_worker, 'snapshot_fixtures', side_effect=mutate_frozen),
              patch.object(learning_worker, 'run_model') as model):
            learning_worker.work(self.config)
        model.assert_not_called()

    def test_enable_rejects_out_of_project_fixture(self):
        outside = Path(self.temp.name) / 'outside.txt'
        outside.write_text('Harmless external fixture')
        write_json(self.project / 'train.json', {'evals': [{
            'id': 'fail', 'prompt': 'Training owner', 'expectations': ['Stable date'],
            'files': [str(outside)],
        }]})
        with self.assertRaisesRegex(ValueError, 'inside the approved project'):
            self.enable()

    def test_legacy_marker_allows_evidence_but_requires_reenable_for_models(self):
        from scripts.learning_scheduler_registry import ProjectChanged, confirm_project

        marker = self.config['state'] / 'enabled'
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(self.config['fingerprint'] + '\n')
        with self.assertRaises(ProjectChanged):
            learning.config_for(self.project)
        confirm_project(self.project)
        legacy = learning.config_for(self.project)
        self.assertIsNone(legacy['approval'])
        with self.assertRaisesRegex(ValueError, 're-enable'):
            learning.require_model_approval(legacy)
        self.enable()
        self.assertIsInstance(learning.require_model_approval(self.config), dict)

    def test_observe_only_configuration_without_datasets_stays_usable(self):
        settings = self.configuration['skills']['demo']
        settings.pop('train')
        settings.pop('holdout')
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.enable()
        self.assertTrue(self.message('observe-only', 'one', 'user', 'A harmless observation'))
        with learning.connection(self.config) as db:
            learning.queue(db, 'observe-only')
        with patch.object(learning_worker, 'run_model') as model:
            learning_worker.work(self.config)
        model.assert_not_called()

    def test_config_parse_and_fingerprint_use_the_same_open_buffer(self):
        original = (self.project / learning.CONFIG).read_bytes()
        replacement = original.replace(b'"enabled": true', b'"enabled": false')
        original_fdopen = learning.os.fdopen
        changed = False

        def replace_after_open(fd, *args, **kwargs):
            nonlocal changed
            if not changed:
                staged = self.project / 'replacement.json'
                staged.write_bytes(replacement)
                staged.replace(self.project / learning.CONFIG)
                changed = True
            return original_fdopen(fd, *args, **kwargs)

        with patch.object(learning.os, 'fdopen', side_effect=replace_after_open):
            config = learning.config_for(self.project, enrolling=True)
        self.assertTrue(config['fingerprint'] == __import__('hashlib').sha256(original).hexdigest())
        self.assertIsNotNone(config)

    def test_symlink_learning_config_is_refused(self):
        file = self.project / learning.CONFIG
        target = self.project / 'config-target.json'
        file.unlink()
        target.write_bytes(json.dumps(self.configuration).encode())
        file.symlink_to(target)
        with self.assertRaises(OSError):
            learning.config_for(self.project, enrolling=True)

    def test_same_request_across_sessions_is_one_case(self):
        self.enable()
        for session in ('a', 'b', 'c'):
            self.message(session, 'old', 'user', 'Verify the empty result.')
            self.message(session, 'old', 'assistant', binds=True)
            self.message(session, 'next', 'user', 'Всё работает', target='old')
        with learning.connection(self.config) as db:
            rows = db.execute('SELECT * FROM evidence').fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({row['independent'] for row in rows}), 1)
        self.assertFalse(learning_worker.unique_batch(rows))

    def test_feedback_without_a_proven_target_does_not_use_an_older_answer(self):
        self.enable()
        self.message('s', 'earlier', 'assistant', binds=True)
        self.message('s', 'next', 'user', 'Всё работает')
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 2)
            self.assertIsNone(db.execute("SELECT id FROM evidence").fetchone())

    def test_codex_rollout_proves_only_complete_read_in_requested_turn(self):
        path = self.project / 'rollout.jsonl'
        record = {'type': 'event_msg', 'payload': {
            'type': 'item_completed', 'thread_id': 'native-session', 'turn_id': 'native-turn',
            'item': {'type': 'CommandExecution', 'status': 'completed', 'exit_code': 0,
                     'cwd': self.project.as_uri(), 'aggregated_output': self.markdown.read_text(),
                     'parsed_cmd': [{'type': 'read', 'path': str(self.markdown.relative_to(self.project))}]},
        }}
        versions = learning.source_inventory(self.config)
        path.write_text(json.dumps(record) + '\n')
        self.assertEqual(codex_capture.confirmed_reads(str(path), 'native-session', 'native-turn', versions), versions)
        self.assertEqual(codex_capture.confirmed_reads(str(path), 'native-session', 'another-turn', versions), [])
        record['payload']['item']['aggregated_output'] = 'description: A demo skill.'
        path.write_text(json.dumps(record) + '\n')
        self.assertEqual(codex_capture.confirmed_reads(str(path), 'native-session', 'native-turn', versions), [])

    def test_codex_rollout_binds_wrapped_output_by_exact_path_and_bytes(self):
        rollout = self.project / 'rollout.jsonl'
        versions = learning.source_inventory(self.config)
        contents = self.markdown.read_text()
        relative = self.markdown.relative_to(self.project)
        for parsed, args, output, expected in (
            ([{'type': 'unknown', 'cmd': f"rtk read '{relative}'"}], [], contents, versions),
            ([{'type': 'unknown', 'cmd': f"custom-wrapper show './{relative}'"}], [], contents, versions),
            ([], ['wrapper', 'show', str(self.markdown)], contents, versions),
            ([{'type': 'unknown', 'cmd': f"wrapper show '{relative}'"}], [], contents.rstrip(), []),
            ([{'type': 'unknown', 'cmd': f"wrapper other/SKILL.md # {relative}"}], [], contents, []),
            ([{'type': 'read', 'path': 'other/SKILL.md'}], ['wrapper', str(relative)], contents, []),
        ):
            with self.subTest(parsed=parsed, args=args, output_length=len(output)):
                record = {'type': 'event_msg', 'payload': {
                    'type': 'item_completed', 'thread_id': 'native-session', 'turn_id': 'native-turn',
                    'item': {'type': 'CommandExecution', 'status': 'completed', 'exit_code': 0,
                             'cwd': self.project.as_uri(), 'aggregated_output': output,
                             'command': args, 'parsed_cmd': parsed},
                }}
                rollout.write_text(json.dumps(record) + '\n')
                self.assertEqual(
                    codex_capture.confirmed_reads(str(rollout), 'native-session', 'native-turn', versions), expected,
                )

    def fake_eval(self, harness='codex'):
        workspace = self.project / 'iteration'
        snapshot = learning.snapshot_hash(self.source)
        write_json(workspace / 'manifest.json', {
            'kind': 'quality', 'skill_id': 'demo', 'harness': harness, 'controlled': True,
            'environment_consistent': True, 'configurations': {'with_skill': {'snapshot_hash': snapshot}},
        })
        write_json(workspace / 'benchmark.json', {'errors': 0, 'validation_errors': []})
        run = workspace / 'eval-fail/with_skill/run-001'
        write_json(run / 'run.json', {'run_id': 'r1', 'attached': True, 'status': 'completed', 'installed_hash': snapshot})
        write_json(run / 'eval_metadata.json', {'eval_id': 'fail', 'snapshot_hash': snapshot})
        write_json(run / 'grading.json', {
            'status': 'completed', 'evaluation_complete': True,
            'expectations': [{'text': 'Stable date', 'source': 'deterministic', 'passed': False}],
        })
        return workspace, snapshot

    def test_hermes_quality_supplies_a_reproducible_failure(self):
        self.enable()
        workspace, _ = self.fake_eval('hermes')
        self.assertTrue(learning.notify_eval(workspace))
        self.assertFalse(learning.notify_eval(workspace))
        with learning.connection(self.config) as db:
            signal = db.execute('SELECT harness,origin,case_id,kind,reproducible FROM evidence').fetchone()
        self.assertEqual(tuple(signal), ('hermes', 'ab', 'fail', 'failure', 1))

    def test_import_idempotence_and_reproducible_reviewer_correction(self):
        self.enable()
        workspace, snapshot = self.fake_eval()
        self.assertTrue(learning.notify_eval(workspace))
        self.assertFalse(learning.notify_eval(workspace))
        feedback = workspace / 'feedback.json'
        row = {'run_id': 'r1', 'snapshot_hash': snapshot, 'reviewed': True, 'feedback': 'Preserve the due date.'}
        body = {'schema_version': 1, 'status': 'complete', 'reviews': [row]}
        write_json(feedback, body)
        self.assertFalse(learning.notify_feedback(workspace, feedback))
        row['verdict'] = 'correction'
        write_json(feedback, body)
        self.assertTrue(learning.notify_feedback(workspace, feedback))
        self.assertFalse(learning.notify_feedback(workspace, feedback))
        self.assertEqual(self.wake.call_count, 2)
        with learning.connection(self.config) as db:
            rows = db.execute('SELECT * FROM evidence ORDER BY id').fetchall()
        self.assertEqual([item['kind'] for item in rows], ['failure', 'correction'])
        self.assertTrue(all(item['reproducible'] for item in rows))
        self.assertEqual(len({item['independent'] for item in rows}), 1)
        self.assertTrue(learning_worker.unique_batch(rows))
        manifest = workspace / 'manifest.json'
        data = json.loads(manifest.read_text())
        data['learning_internal'] = True
        write_json(manifest, data)
        self.assertFalse(learning.notify_feedback(workspace, feedback))

    def test_selected_review_import_uses_the_sealed_selected_grade(self):
        from scripts.generate_review import find_runs, save_feedback
        from scripts.grading_store import reserve_attempt, seal_attempt

        self.enable()
        workspace, snapshot = self.fake_eval()
        relative = 'eval-fail/with_skill/run-001'
        run = workspace / relative
        (run / 'outputs').mkdir()
        (workspace / 'pilot' / relative / 'outputs').mkdir(parents=True)
        write_json(run / 'messages.json', [])
        chosen, attempt = reserve_attempt(run, {}, self.project / 'regrade', None, None)
        grade = json.loads((run / 'grading.json').read_text())
        grade['expectations'][0]['passed'] = True
        write_json(run / 'grading.json', grade)
        grade['expectations'][0]['passed'] = False
        write_json(chosen / 'grading.json', grade)
        seal_attempt(chosen, attempt, grade)
        selection = {'schema_version': 1, 'source_workspace': str(workspace), 'rule': 'Verify regrade',
                     'runs': {relative: {'selected': str(chosen)}}}
        write_json(self.project / 'selection.json', selection)
        views = find_runs(workspace, selection)
        self.assertEqual([view['id'] for view in views], [f'r1@{attempt["attempt_id"]}'])
        feedback = self.project / 'feedback.json'
        save_feedback(feedback, {'schema_version': 1, 'status': 'complete', 'reviews': [{
            'run_id': views[0]['id'], 'snapshot_hash': snapshot, 'reviewed': True,
            'feedback': 'Preserve the due date.', 'verdict': 'correction',
        }]}, views)
        self.assertTrue(learning.notify_feedback(workspace, feedback, selection=selection))
        self.assertFalse(learning.notify_feedback(workspace, feedback, selection=selection))
        with learning.connection(self.config) as db:
            signal = db.execute('SELECT kind,reproducible FROM evidence').fetchone()
        self.assertEqual(tuple(signal), ('correction', 1))

    def test_ab_import_rejects_a_modified_sealed_grade(self):
        from scripts.grading_store import reserve_attempt, seal_attempt

        self.enable()
        workspace, _ = self.fake_eval()
        run = workspace / 'eval-fail/with_skill/run-001'
        grade_file = run / 'grading.json'
        grade = json.loads(grade_file.read_text())
        grade_file.unlink()
        destination, attempt = reserve_attempt(run, {}, None, None, None)
        write_json(grade_file, grade)
        seal_attempt(destination, attempt, grade)
        grade['expectations'][0]['passed'] = True
        write_json(grade_file, grade)
        with self.assertRaisesRegex(ValueError, 'grading result was modified'):
            learning.notify_eval(workspace)
        with learning.connection(self.config) as db:
            self.assertIsNone(db.execute('SELECT id FROM evidence').fetchone())

    def test_direct_import_rejects_a_truthy_string_reviewed_flag(self):
        self.enable()
        workspace, snapshot = self.fake_eval()
        feedback = workspace / 'feedback.json'
        write_json(feedback, {'schema_version': 1, 'status': 'complete', 'reviews': [{
            'run_id': 'r1', 'snapshot_hash': snapshot, 'reviewed': 'false',
            'feedback': 'Preserve the due date.', 'verdict': 'correction',
        }]})
        with self.assertRaisesRegex(ValueError, 'reviewed flag'):
            learning.notify_feedback(workspace, feedback)
        self.wake.assert_not_called()

    def test_baseline_feedback_is_neutral_deduplicated_and_keeps_review_identity(self):
        self.enable()
        workspace, _ = self.fake_eval()
        manifest_path = workspace / 'manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['configurations']['without_skill'] = {'snapshot_hash': None}
        write_json(manifest_path, manifest)
        baseline = workspace / 'eval-fail/without_skill/run-001'
        write_json(baseline / 'run.json', {'run_id': 'baseline-r1', 'status': 'completed'})
        write_json(baseline / 'eval_metadata.json', {'eval_id': 'fail', 'snapshot_hash': None})
        self.markdown.write_text('---\nname: demo\ndescription: A demo skill.\n---\n\nNew behavior.\n')
        feedback = workspace / 'feedback.json'
        write_json(feedback, {'schema_version': 1, 'status': 'complete', 'reviews': [{
            'run_id': 'baseline-r1', 'snapshot_hash': None,
            'reviewed': True, 'feedback': 'Keep the requested date in the answer.', 'verdict': 'failure',
        }]})

        imported = learning.ingest_feedback(workspace, feedback, project=self.project)

        self.assertEqual(imported, {'new_evidence': False, 'new_baseline_feedback': True})
        self.assertEqual(learning.ingest_feedback(workspace, feedback, project=self.project),
                         {'new_evidence': False, 'new_baseline_feedback': False})
        self.assertFalse(learning.notify_feedback(workspace, feedback))
        self.wake.assert_not_called()
        with learning.connection(self.config) as db:
            rows = db.execute('SELECT * FROM baseline_feedback').fetchall()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0], 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['run_id'], rows[0]['review_id'], rows[0]['harness'],
                          rows[0]['skill'], rows[0]['case_id'], rows[0]['note']),
                         ('baseline-r1', 'baseline-r1', 'codex', 'demo', 'fail',
                          'Keep the requested date in the answer.'))
        self.assertNotIn('verdict', rows[0].keys())
        self.assertNotIn('version', rows[0].keys())

    def test_baseline_feedback_requires_a_finished_review_and_exact_original_run(self):
        self.enable()
        workspace, _ = self.fake_eval()
        manifest_path = workspace / 'manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['configurations']['without_skill'] = {'snapshot_hash': None}
        write_json(manifest_path, manifest)
        baseline = workspace / 'eval-fail/without_skill/run-001'
        write_json(baseline / 'run.json', {'run_id': 'baseline-r1', 'status': 'completed'})
        write_json(baseline / 'eval_metadata.json', {'eval_id': 'fail', 'snapshot_hash': None})
        feedback = workspace / 'feedback.json'

        def import_review(review, *, status='complete'):
            write_json(feedback, {'schema_version': 1, 'status': status, 'reviews': [review]})
            return learning.ingest_feedback(workspace, feedback, project=self.project)

        self.assertEqual(import_review({'run_id': 'baseline-r1', 'snapshot_hash': None,
                                        'reviewed': False, 'feedback': 'Draft note'}, status='in_progress'),
                         {'new_evidence': False, 'new_baseline_feedback': False})
        for review in (
            {'run_id': 'another-run', 'snapshot_hash': None,
             'reviewed': True, 'feedback': 'Note for another execution'},
            {'run_id': 'baseline-r1', 'snapshot_hash': 'different',
             'reviewed': True, 'feedback': 'Note with stale binding'},
            {'run_id': 'baseline-r1', 'snapshot_hash': None,
             'reviewed': True, 'feedback': '   '},
        ):
            with self.subTest(review=review):
                self.assertEqual(import_review(review),
                                 {'new_evidence': False, 'new_baseline_feedback': False})
        self.wake.assert_not_called()
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM baseline_feedback').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0], 0)

    def test_selected_baseline_review_keeps_original_run_and_selected_view_id(self):
        from scripts.generate_review import find_runs
        from scripts.grading_store import reserve_attempt, seal_attempt

        self.enable()
        workspace, _ = self.fake_eval()
        manifest_path = workspace / 'manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['configurations'] = {
            'with_skill': {'snapshot_hash': 'another-snapshot'},
            'without_skill': {'snapshot_hash': None},
        }
        write_json(manifest_path, manifest)
        shutil.rmtree(workspace / 'eval-fail/with_skill/run-001')
        relative = 'eval-fail/without_skill/run-001'
        baseline = workspace / relative
        (baseline / 'outputs').mkdir(parents=True)
        write_json(baseline / 'run.json', {'run_id': 'baseline-r1', 'status': 'completed'})
        write_json(baseline / 'eval_metadata.json', {'eval_id': 'fail', 'snapshot_hash': None})
        write_json(baseline / 'messages.json', [])
        grade = {'status': 'completed', 'evaluation_complete': True,
                 'expectations': [{'text': 'Stable date', 'source': 'deterministic', 'passed': True}]}
        write_json(baseline / 'grading.json', grade)
        selected_path, attempt = reserve_attempt(baseline, {}, self.project / 'regrade', None, None)
        write_json(selected_path / 'grading.json', grade)
        seal_attempt(selected_path, attempt, grade)
        selection = {'schema_version': 1, 'source_workspace': str(workspace), 'rule': 'Verify selected review',
                     'runs': {relative: {'selected': str(selected_path)}}}
        write_json(self.project / 'selection.json', selection)
        view_id = find_runs(workspace, selection)[0]['id']
        self.assertEqual(view_id, f'baseline-r1@{attempt["attempt_id"]}')
        feedback = self.project / 'feedback.json'
        write_json(feedback, {'schema_version': 1, 'status': 'complete', 'reviews': [{
            'run_id': view_id, 'snapshot_hash': None, 'reviewed': True,
            'feedback': 'Keep the requested date in the answer.',
        }]})

        result = learning.ingest_feedback(workspace, feedback, project=self.project, selection=selection)

        self.assertEqual(result, {'new_evidence': False, 'new_baseline_feedback': True})
        with learning.connection(self.config) as db:
            row = db.execute('SELECT run_id,review_id FROM baseline_feedback').fetchone()
        self.assertEqual(tuple(row), ('baseline-r1', view_id))

    def test_new_ab_runs_can_queue_after_the_first_import_checkpoint(self):
        self.enable()
        workspace, _ = self.fake_eval()
        self.assertTrue(learning.notify_eval(workspace))
        with learning.connection(self.config) as db:
            db.execute("UPDATE checkpoints SET status='done'")
        run = workspace / 'eval-fail/with_skill/run-002'
        shutil.copytree(run.with_name('run-001'), run)
        data = json.loads((run / 'run.json').read_text())
        write_json(run / 'run.json', {**data, 'run_id': 'r2'})
        self.assertTrue(learning.notify_eval(workspace))
        self.assertFalse(learning.notify_eval(workspace))
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM evidence').fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM checkpoints WHERE status='pending'").fetchone()[0], 1)

    def test_new_accepted_eval_wakes_a_due_batch_not_a_future_batch(self):
        from scripts.learning_batch import run_batch, _stamp

        self.enable_reflect()
        now = datetime.now(timezone.utc)
        with learning.connection(self.config) as db:
            self.assertEqual([], run_batch(self.config, db, now=now)['items'])
        workspace, _ = self.fake_eval()
        self.assertTrue(learning.notify_eval(workspace))
        self.wake.assert_not_called()

        with learning.connection(self.config) as db:
            db.execute('UPDATE learning_automation_schedule SET last_started_at=? WHERE id=1',
                       (_stamp(now - timedelta(days=8)),))
        self.assertFalse(learning.notify_eval(workspace))
        self.wake.assert_not_called()
        run = workspace / 'eval-fail/with_skill/run-002'
        shutil.copytree(run.with_name('run-001'), run)
        data = json.loads((run / 'run.json').read_text())
        write_json(run / 'run.json', {**data, 'run_id': 'r2'})
        self.assertTrue(learning.notify_eval(workspace))
        self.assertFalse(learning.notify_eval(workspace))
        self.wake.assert_called_once()
        with learning.connection(self.config) as db:
            self.assertEqual(2, db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0])
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0])

    def test_strict_batch_uses_approved_revision_before_a_topic_without_holdout(self):
        from scripts import learning_batch
        from scripts.learning_observations import write_observation

        self.configuration.update(selection='all', automation={
            'reflect': True, 'create': True, 'improve': True,
            'ab_before_apply': True, 'max_candidates_per_batch': 1,
            'harnesses': {'codex': {'model': 'gpt-test'}},
        })
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.enable()

        with learning.connection(self.config) as db:
            learning_batch._ensure_schema(db)
            write_observation(db, 'codex', 's', 'older', 'review', 'success', 'unconfigured-new-skill',
                              'unrelated', excerpt='Confirmed that the output is correct. The labels were preserved.',
                              details={'prompt': 'Build labels for the daily summary.', 'answer': 'Prepared labels.',
                                       'review_turn': 'review', 'check': {'type': 'contains', 'file': 'labels.txt',
                                                                          'value': 'STABLE', 'text': 'Stable labels'}})
            version = tree_hash(self.source)
            learning.record(db, 'old', 'demo', version, 'session', 'codex', 's', 'turn-old', 'family-old',
                            None, 'success', 'Works', False)
            learning.record(db, 'repro', 'demo', version, 'ab', 'codex', 'workspace', 'run-verified',
                            'fixture-family', 'fail', 'failure', 'The exact date was missing.', True)
            scope_hash = learning_batch._scope_hash(self.config)
            items = learning_batch._plan(self.config, db, self.config['automation'], scope_hash)
            self.assertEqual([('improve', 'demo')], [(item['operation'], item['name']) for item in items])
            all_items = learning_batch._plan(self.config, db, self.config['automation'], scope_hash, limit=2)
            self.assertEqual([('improve', 'demo'), ('create', 'unconfigured-new-skill')],
                             [(item['operation'], item['name']) for item in all_items])

    def write_cases(self):
        for name, case, hidden in [('train', 'fail', 'Training owner'), ('holdout', 'secret-case', 'Protected unseen portion')]:
            write_json(self.project / f'{name}.json', {'evals': [{
                'id': case, 'prompt': hidden, 'expectations': ['Stable date'],
                'checks': [{'text': 'Stable date', 'type': 'contains', 'file': '_response.txt', 'value': 'DATE'}],
            }]})

    def seed_worker(self):
        self.write_cases()
        self.enable()
        with learning.connection(self.config) as db:
            learning.queue(db, 'restore')
            learning.record(db, 'correction', 'demo', tree_hash(self.source), 'feedback', 'codex', 's', 't',
                            'case:fail', 'fail', 'correction', 'Retain the date.', True)
            learning.record(db, 'heldout', 'demo', tree_hash(self.source), 'feedback', 'codex', 's', 't2',
                            'case:secret-case', 'secret-case', 'success', 'DO NOT SEND TO OPTIMIZER', False)

    def fake_proposal(self, prompt, out, model, **kwargs):
        self.assertIn('Retain the date', prompt)
        self.assertNotIn('Protected unseen portion', prompt)
        self.assertNotIn('DO NOT SEND TO OPTIMIZER', prompt)
        body = self.markdown.read_text().replace('Old behavior.', 'Preserve the supplied date.')
        write_json(out / 'response.txt', {'rationale': 'Preserve dates based on observed failure',
                                         'changes': [{'path': 'SKILL.md', 'content': body}]})
        return {'status': 'completed'}

    def fake_quality(self, candidate, evals, workspace, model, *, repeats, previous,
                     case_ids=('fail', 'secret-case'), **kwargs):
        from scripts.learning_candidates import _evaluation_hash

        write_json(workspace / 'manifest.json', {
            'controlled': True, 'environment_consistent': True,
            'configurations': {
                'previous_skill': {'snapshot_hash': _evaluation_hash(previous)},
                'with_skill': {'snapshot_hash': _evaluation_hash(candidate)},
            },
        })
        for case in case_ids:
            for arm in ('previous_skill', 'with_skill'):
                for repeat in range(1, repeats + 1):
                    write_json(workspace / f'eval-{case}' / arm / f'run-{repeat:03d}' / 'grading.json', {
                        'evaluation_complete': True,
                        'expectations': [{'text': 'Stable date', 'source': 'deterministic',
                                          'passed': arm == 'with_skill' or case == case_ids[1]}],
                    })
        return {'errors': 0, 'validation_errors': [], 'deltas': {
            arm: {'excluded_pairs': [], 'paired_pass_rate': {'n': 2 * repeats}}
            for arm in ('previous_skill', 'without_skill')
        }}

    def test_incompatible_quality_pairs_cannot_activate_a_candidate(self):
        self.seed_worker()
        version = tree_hash(self.source)

        def incompatible(*args, **kwargs):
            result = self.fake_quality(*args, **kwargs)
            result['deltas']['previous_skill']['excluded_pairs'] = ['fixture mismatch']
            return result

        with (patch.object(learning_worker, 'run_model', side_effect=self.fake_proposal),
              patch.object(learning_worker, 'run_quality', side_effect=incompatible)):
            learning_worker.work(self.config)
        with learning.connection(self.config) as db:
            revision = db.execute('SELECT * FROM revisions').fetchone()
        report = json.loads((Path(revision['path']) / 'report.json').read_text())
        self.assertEqual(report['status'], 'blocked')
        self.assertIn('incompatible pairs', report['reason'])
        self.assertEqual(tree_hash(self.source), version)

    def test_qualified_text_change_applies_and_rolls_back_after_worker_restart(self):
        original = self.markdown.read_text()
        self.markdown.write_text(original.replace('\n---\n', '\nmetadata: {provenance: skillcraft}\n---\n', 1))
        self.seed_worker()
        before = self.markdown.read_text()
        def stop_after_swap(path, value):
            if path.name == 'report.json' and value.get('status') == 'applied':
                raise OSError('Test interruption before recording promotion')
            return write_json(path, value)

        with (patch.object(learning_worker, 'run_model', side_effect=lambda *args, **kwargs:
                           dispatch_learning_model(self.fake_proposal, *args, **kwargs)) as model,
              patch.object(learning_worker, 'run_quality', side_effect=self.fake_quality)):
            with patch.object(learning_worker, 'write_recovery_record', side_effect=stop_after_swap):
                with self.assertRaisesRegex(OSError, 'interruption'):
                    learning_worker.work(self.config)
            learning_worker.work(self.config)
        self.assertEqual(model.call_count, 2)
        with learning.connection(self.config) as db:
            row = db.execute("SELECT * FROM revisions WHERE status='applied'").fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(json.loads((Path(row['path']) / 'report.json').read_text())['recovered'])
        self.assertIn('Preserve the supplied date', self.markdown.read_text())
        self.assertIn('updated_at: "', self.markdown.read_text())
        learning_worker.rollback_revision(self.config, row['id'])
        self.assertEqual(self.markdown.read_text(), before)

    def test_revision_review_never_sends_files_omitted_from_optimizer_inputs(self):
        original, candidate = self.project / 'original', self.project / 'candidate'
        for root, contents in ((original, 'private holdout fixture'), (candidate, 'rewritten fixture')):
            path = root / 'references' / 'holdout.txt'
            path.parent.mkdir(parents=True)
            path.write_text(contents, encoding='utf-8')
        with patch.object(learning_worker, 'run_model') as model:
            with self.assertRaisesRegex(ValueError, 'outside the approved optimizer inputs'):
                learning_worker.judge_revision(
                    {'fingerprint': 'test-policy'}, 'demo', {'editable': ['references/*']},
                    {'codex': {'model': 'unused'}}, original, candidate, self.project / 'review',
                    scheduled=False, supplied_paths=set(),
                )
        model.assert_not_called()

    def test_scheduled_revision_keeps_selection_example_out_of_author_input(self):
        from scripts.learning_observations import write_observation

        settings = self.configuration['skills']['demo']
        for field in ('train', 'holdout'):
            settings.pop(field)
        settings['auto_apply'] = False
        self.configuration['automation'] = {'improve': True, 'ab_before_apply': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        version = tree_hash(self.source)
        with learning.connection(self.config) as db:
            for i, (kind, group, title) in enumerate((
                    ('correction', 'case:fail', 'Training owner'), ('success', 'case:secret-case', 'PrivateReport'))):
                write_observation(db, 'codex', 's', str(i), 'review', kind, 'demo', group,
                                  bindings={'demo': version}, details={
                                      'prompt': f'Sort by date and save {title}.csv',
                                      'check': {'text': 'Stable date', 'type': 'contains',
                                                'file': f'{title.replace(" ", "")}.csv', 'value': 'DATE'}})

        def author(prompt, *args, **kwargs):
            self.assertNotIn('PrivateReport', prompt)
            self.assertNotIn('original order', prompt)
            return dispatch_learning_model(self.fake_proposal, prompt, *args, **kwargs)

        def quality(candidate, evals, *args, **kwargs):
            cases = json.loads(evals.read_text())['evals']
            self.assertEqual(2, len(cases))
            self.assertIn('PrivateReport', cases[1]['prompt'])
            return self.fake_quality(candidate, evals, *args, case_ids=[row['id'] for row in cases], **kwargs)

        def trigger(_skill, evals, workspace, _model, **kwargs):
            content = evals.read_text()
            self.assertIn('by date', content)
            self.assertIn('original order', content)
            probes = json.loads(content)['evals']
            self.assertIn('PrivateReport', probes[0]['prompt'])
            self.assertNotIn('PrivateReport', json.dumps(probes[1:]))
            self.assertEqual([True, True, False], [row['should_trigger'] for row in probes])
            workspace.mkdir()
            (workspace / 'report.html').write_text('checked')
            return {'summary': dict(controlled=True, errors=0, tp=1, tn=1, fp=0, fn=1, valid=3)}

        with (patch.object(learning_worker, 'run_model', side_effect=author),
              patch.object(learning_worker, 'run_quality', side_effect=quality),
              patch('scripts.learning_candidates.render_quality_review', side_effect=lambda path: path / 'review.html'),
              patch('scripts.run_eval.run_eval', side_effect=trigger) as evaluate):
            report = learning_worker.work(self.config)
        self.assertEqual('rejected', report['items'][0]['result']['status'], report['items'])
        evaluate.assert_called_once()
        self.assertEqual(version, tree_hash(self.source))

    def test_scheduled_revision_checks_catalog_before_finalizing_and_can_rollback(self):
        original = self.markdown.read_text()
        self.markdown.write_text(original.replace('\n---\n', '\nmetadata: {provenance: skillcraft}\n---\n', 1))
        self.configuration['automation'] = {'improve': True, 'auto_apply': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        before = tree_hash(self.source)

        def runtime_probe(_root, harness, _models):
            return lambda path, **kwargs: {'harness': harness, 'path': str(path), 'hash': tree_hash(path)}

        with (patch.object(learning_worker, 'run_model', side_effect=lambda *args, **kwargs:
                           dispatch_learning_model(self.fake_proposal, *args, **kwargs)) as model,
              patch.object(learning_worker, 'run_quality', side_effect=self.fake_quality),
              patch('scripts.learning_triggers.qualify',
                    return_value={'trigger_validation': 'passed', 'trigger_reports': {}}),
              patch('scripts.learning_candidates.native_catalog_probe', side_effect=runtime_probe),
              patch('scripts.learning_candidates.render_quality_review', side_effect=lambda path: path / 'review.html')):
            report = learning_worker.work(self.config)
            self.assertEqual(report['candidate_count'], 1)
            self.assertEqual(report['items'][0]['result']['status'], 'applied')
            self.assertEqual(learning_worker.work(self.config)['status'], 'not_due')
        self.assertEqual(model.call_count, 2)
        with learning.connection(self.config) as db:
            revision = db.execute("SELECT * FROM revisions WHERE status='applied'").fetchone()
        report = json.loads((Path(revision['path']) / 'report.json').read_text())
        self.assertEqual(report['revision_review']['verdict'], 'approve')
        self.assertTrue(report['catalogs']['codex']['verified'])
        self.assertEqual(report['validations']['codex']['snapshots']['candidate_hash'], tree_hash(self.source))
        self.assertIn('updated_at: "', self.markdown.read_text())
        self.assertNotEqual(tree_hash(self.source), before)
        learning_worker.rollback_revision(self.config, revision['id'])
        self.assertEqual(tree_hash(self.source), before)

    def test_scheduled_activation_rechecks_a_pin_and_keeps_unconsumed_evidence(self):
        self.check_scheduled_pin(self.project)

    def test_explicit_parent_source_respects_a_pin_in_the_child_project(self):
        child = self.project / 'child'
        target = child / '.agents/skills/demo'
        target.parent.mkdir(parents=True)
        self.source.rename(target)
        self.source = target
        self.markdown = target / 'SKILL.md'
        write_json(child / learning.CONFIG, {
            'schema_version': 1, 'enabled': True,
            'skills': {'demo': {'source': '.agents/skills/demo', 'harnesses': {'codex': {'model': 'gpt-test'}}}},
        })
        self.configuration['skills']['demo']['source'] = 'child/.agents/skills/demo'
        self.check_scheduled_pin(child)

    def check_scheduled_pin(self, owner):
        from scripts.learning_curator import dispatch

        original = self.markdown.read_text()
        self.markdown.write_text(original.replace('\n---\n', '\nmetadata: {provenance: skillcraft}\n---\n', 1))
        self.configuration['automation'] = {'improve': True, 'auto_apply': True, 'ab_before_apply': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        before = tree_hash(self.source)

        def model(*args, **kwargs):
            decision = dispatch_learning_model(self.fake_proposal, *args, **kwargs)
            if kwargs['mode'] != 'optimizer':
                dispatch('pin', root=owner, skill='demo', source='.agents/skills/demo')
            return decision

        def probe(_root, harness, _models):
            return lambda path, **kwargs: {'harness': harness, 'path': str(path), 'hash': tree_hash(path)}

        with (patch.object(learning_worker, 'run_model', side_effect=model),
              patch.object(learning_worker, 'run_quality', side_effect=self.fake_quality),
              patch('scripts.learning_triggers.qualify', return_value={'trigger_validation': 'passed'}),
              patch('scripts.learning_candidates.native_catalog_probe', side_effect=probe),
              patch('scripts.learning_candidates.render_quality_review', side_effect=lambda path: path / 'review.html')):
            result = learning_worker.work(self.config)['items'][0]['result']
        self.assertEqual(tree_hash(self.source), before)
        self.assertEqual(result['status'], 'blocked')
        attempt = Path(result['candidate']['report']).parent
        report = json.loads((attempt / 'report.json').read_text())
        self.assertIn('pinned', report['reason'])
        with learning.connection(self.config) as db:
            consumed, = db.execute("SELECT consumed FROM evidence WHERE witness='correction'").fetchone()
            self.assertFalse(consumed)
            settings = self.config['skills']['demo']
            for expected in ('blocked', 'applied'):
                with patch('scripts.learning_candidates.native_catalog_probe', side_effect=probe):
                    recovered = learning_worker.recover_attempt(
                        attempt, self.source, self.config['state'], config=self.config,
                        settings=settings, db=db, name='demo')
                self.assertEqual(recovered, expected)
                if expected == 'blocked':
                    self.assertEqual(tree_hash(self.source), before)
                    dispatch('unpin', root=owner, skill='demo')
        self.assertNotEqual(tree_hash(self.source), before)

    def test_scheduled_revision_drafts_without_ab_when_disabled(self):
        self.configuration['automation'] = {'improve': True, 'auto_apply': True, 'ab_before_apply': False}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        before = tree_hash(self.source)

        with (patch.object(learning_worker, 'run_model', side_effect=self.fake_proposal) as model,
              patch.object(learning_worker, 'run_quality') as quality,
              patch('scripts.learning_triggers.qualify') as trigger):
            batch = learning_worker.work(self.config)

        model.assert_called_once()
        quality.assert_not_called()
        trigger.assert_not_called()
        result = batch['items'][0]['result']['candidate']
        self.assertEqual(('awaiting_checks', 'skipped'), (result['status'], result['ab']))
        report = json.loads(Path(result['report']).read_text())
        self.assertNotEqual(before, tree_hash(Path(report['candidate'])))
        self.assertEqual(before, tree_hash(self.source))

    def test_scheduled_revision_stages_script_changes_without_execution(self):
        from scripts.learning_candidates import apply_candidate, load_candidate, verify_candidate
        from scripts.learning_script_apply import publish_script_draft

        legacy = self.project / 'skills' / 'demo'
        legacy.parent.mkdir()
        self.source.rename(legacy)
        self.source = legacy
        skill = self.source / 'SKILL.md'
        skill.write_text(skill.read_text().replace('\n---\n', '\nmetadata:\n  provenance: skillcraft\n---\n'))
        self.configuration['automation'] = {'improve': True, 'auto_apply': True, 'ab_before_apply': True}
        self.configuration['skills']['demo'].update(source='skills/demo', editable=['scripts/*.sh'])
        script = self.source / 'scripts' / 'existing.sh'
        script.parent.mkdir()
        script.write_text('# Keep the comment.\nprintf old\n', encoding='utf-8')
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        before = tree_hash(self.source)

        def propose(prompt, out, *_args, **_kwargs):
            self.assertIn('Keep the comment.', prompt)
            write_json(out / 'response.txt', {'rationale': 'Restore the expected output', 'changes': [
                {'path': 'scripts/existing.sh', 'content': '# Keep the comment.\nprintf fixed\n'},
                {'path': 'scripts/new.sh', 'content': 'printf extra\n'},
            ]})
            return {'status': 'completed'}

        with (patch.object(learning_worker, 'run_model', side_effect=propose) as optimizer,
              patch.object(learning_worker, 'run_quality') as quality,
              patch('scripts.learning_script_apply.publish_script_draft', wraps=publish_script_draft) as publish,
              patch('scripts.learning_promotion._run_isolated_tests') as execute):
            batch = learning_worker.work(self.config)
            optimizer.assert_called_once()
            result = batch['items'][0]['result']['candidate']
            self.assertEqual('awaiting_checks', result['status'], result)
            report = json.loads(Path(result['report']).read_text())
            cid = report['candidate_id']
            record, snapshot = load_candidate(candidate_id=cid, state_dir=self.config['state'])
            self.assertEqual(Path(report['candidate']), snapshot)
            self.assertEqual(report['candidate_hash'], tree_hash(snapshot))
            self.assertEqual(publish.call_args.args[1]['candidate_hash'], report['candidate_hash'])
            self.assertTrue(publish.call_args.kwargs['ab_inputs']['holdout'])
            self.assertIn('updated_at:', (snapshot / 'SKILL.md').read_text())
            self.assertTrue(record['requires_manual_apply'])
            self.assertTrue(learning.staged_candidates(self.config['state'])[0]['requires_manual_apply'])
            self.assertEqual('# Keep the comment.\nprintf fixed\n', (snapshot / 'scripts/existing.sh').read_text())
            self.assertEqual('printf extra\n', (snapshot / 'scripts/new.sh').read_text())
            with self.assertRaisesRegex(ValueError, 'manual_apply_required'):
                verify_candidate(candidate_id=cid, state_dir=self.config['state'], evals=self.project / 'train.json',
                                 model='gpt-test', run_quality=quality)
            with self.assertRaisesRegex(ValueError, 'manual_apply_required'):
                apply_candidate(candidate_id=cid, state_dir=self.config['state'], project_root=self.project)
            with self.assertRaisesRegex(ValueError, 'verification_required'):
                apply_candidate(candidate_id=cid, state_dir=self.config['state'], project_root=self.project,
                                manual=True, enrolled_source=self.source)
        quality.assert_not_called()
        execute.assert_not_called()
        self.assertEqual(before, tree_hash(self.source))

    def test_scheduled_script_resumes_same_draft_before_first_ab_request(self):
        from scripts import learning_dispatch

        self.configuration['automation'] = {'improve': True, 'auto_apply': True, 'ab_before_apply': True}
        self.configuration['skills']['demo']['editable'] = ['scripts/*.sh']
        script = self.source / 'scripts/existing.sh'
        script.parent.mkdir()
        script.write_text('printf old\n')
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()

        def propose(prompt, out, *_args, **_kwargs):
            write_json(out / 'response.txt', {'rationale': 'Fix the date', 'changes': [
                {'path': 'scripts/existing.sh', 'content': 'printf fixed\n'}]})
            return {'status': 'completed'}

        with (learning.connection(self.config) as db, learning_dispatch.automatic(self.config, db, background=True),
              patch.object(learning_worker, 'run_model', side_effect=propose) as optimizer,
              patch('scripts.learning_script_apply._qualify_ab', side_effect=[
                  learning_dispatch.Deferred('opencode_unavailable'), ValueError('comparison completed without gain')
              ]) as compare):
            args = (self.config, db, 'demo', self.config['skills']['demo'],
                    db.execute('SELECT * FROM evidence ORDER BY id').fetchall(), 1)
            with self.assertRaises(learning_dispatch.Deferred):
                learning_worker.scheduled_revision(*args)
            result = learning_worker.scheduled_revision(*args)
            self.assertEqual(2, compare.call_count, result)
            self.assertEqual([result['candidate_id']] * 2, [c.args[4]['id'] for c in compare.call_args_list])
            optimizer.assert_called_once()
            self.assertEqual('printf old\n', script.read_text())

    def test_scheduled_script_revision_uses_static_review_on_existing_no_ab_policy(self):
        from scripts.learning_candidates import load_candidate

        legacy = self.project / 'skills' / 'demo'
        legacy.parent.mkdir()
        self.source.rename(legacy)
        self.source = legacy
        skill = self.source / 'SKILL.md'
        skill.write_text(skill.read_text().replace('\n---\n', '\nmetadata:\n  provenance: skillcraft\n---\n'))
        self.configuration['automation'] = {'improve': True, 'auto_apply': True, 'ab_before_apply': False}
        self.configuration['skills']['demo'].update(source='skills/demo', editable=['scripts/*.sh'])
        script = self.source / 'scripts' / 'existing.sh'
        script.parent.mkdir()
        script.write_text('printf old\n', encoding='utf-8')
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        marker = self.config['state'] / 'enabled'
        before_marker = marker.read_bytes()

        def propose(_prompt, out, *_args, **_kwargs):
            write_json(out / 'response.txt', {'rationale': 'Restore the expected output', 'changes': [
                {'path': 'scripts/existing.sh', 'content': 'printf fixed\n'},
            ]})
            return {'status': 'completed'}

        def finish(config, candidate, _settings, **_kwargs):
            report_path, = (config['state'] / 'revisions').glob('*/*/report.json')
            report = json.loads(report_path.read_text())
            record, snapshot = load_candidate(candidate_id=report['candidate_id'], state_dir=config['state'])
            self.assertEqual(report['status'], 'publishing_script')
            self.assertEqual(report['candidate'], str(snapshot))
            self.assertEqual(report['candidate_hash'], tree_hash(snapshot))
            self.assertEqual(report['candidate_hash'], candidate['candidate_hash'])
            self.assertEqual(candidate['metadata_stamp'], record['metadata_stamp'])
            self.assertIn('updated_at:', (snapshot / 'SKILL.md').read_text())
            return {'status': 'applied_checked', 'code_verification': 'static_review',
                    'candidate_hash': record['candidate_hash']}

        with (patch.object(learning_worker, 'run_model', side_effect=propose) as optimizer,
              patch('scripts.learning_script_apply.publish_script_draft', side_effect=finish) as publish,
              patch.object(learning_worker, 'run_quality') as quality,
              patch('scripts.learning_triggers.qualify') as trigger,
              patch('scripts.learning_promotion.verify_code') as execute,
              patch.object(learning_worker, 'judge_revision') as review):
            result = learning_worker.work(self.config)['items'][0]['result']

        self.assertEqual('applied', result['status'], result)
        published_report = json.loads(Path(result['candidate']['report']).read_text())
        self.assertEqual('static_review', published_report['code_verification'])
        self.assertEqual(published_report['candidate_hash'], published_report['script_publication']['candidate_hash'])
        self.assertIs(optimizer.call_args.kwargs['text_only'], True)
        self.assertEqual('scheduled', publish.call_args.kwargs['origin'])
        self.assertIsNone(publish.call_args.kwargs['ab_inputs'])
        self.assertTrue(publish.call_args.args[1]['requires_manual_apply'])
        quality.assert_not_called()
        trigger.assert_not_called()
        execute.assert_not_called()
        review.assert_not_called()
        self.assertEqual(before_marker, marker.read_bytes(), 'Scheduled publication must not re-enable Learning')

    def test_scheduled_creation_stages_without_ab_when_disabled(self):
        from scripts.learning_candidates import load_candidate
        from scripts.learning_observations import write_observation

        self.configuration.update(selection='all', automation={
            'create': True, 'auto_apply': True, 'ab_before_apply': False,
            'harnesses': {'codex': {'model': 'gpt-test'}},
        })
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.enable()
        with learning.connection(self.config) as db:
            for case, prompt in [('initial', 'Build metrics labels for June.'),
                                 ('holdout', 'Export a labeled metric sheet for July.')]:
                write_observation(db, 'codex', 's', case, 'review', 'success', 'metrics-labels', f'group:{case}',
                                  excerpt='Confirmed that the sheet includes its stable label.', details={
                                      'prompt': prompt,
                                      'check': {'type': 'contains', 'file': 'metrics.txt', 'value': 'STABLE',
                                                'text': 'Includes the stable label'},
                                  })

        def optimizer(prompt, output, model, **kwargs):
            write_json(output / 'response.txt', {'skill_md': '---\nname: metrics-labels\n'
                       'description: Label metric sheets.\n---\n\nUse the label `STABLE`.\n'})
            return {'status': 'completed'}

        with (patch('scripts.runtime.run_model', side_effect=optimizer) as draft,
              patch('scripts.learning_candidates.verify_candidate') as quality):
            batch = learning_worker.work(self.config)

        draft.assert_called_once()
        quality.assert_not_called()
        result = batch['items'][0]['result']['candidate']
        self.assertEqual(('awaiting_checks', 'skipped'), (result['status'], result['ab']))
        record, snapshot = load_candidate(candidate_id=result['candidate']['id'], state_dir=self.config['state'])
        self.assertEqual('staged', record['status'])
        self.assertTrue((snapshot / 'SKILL.md').is_file())
        self.assertFalse((self.project / '.agents/skills/metrics-labels').exists())
        with (patch('scripts.learning_candidates.verify_candidate', return_value={
                    'candidate': record, 'trusted_pass': False, 'reason': 'test result'}) as manual,
              redirect_stdout(StringIO())):
            self.assertEqual(0, learning.main(['verify-now', str(self.project), record['id'], '--evals',
                                              str(self.project / 'train.json'), '--harness', 'codex',
                                              '--model', 'gpt-test']))
        manual.assert_called_once()
        self.assertFalse((self.project / '.agents/skills/metrics-labels').exists())

    def test_mixed_revision_waits_before_starting_validation_but_allows_a_codex_only_draft(self):
        from scripts.learning_dispatch import Deferred, automatic

        self.configuration['automation'] = {'improve': True, 'reflect': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        settings = {**self.config['skills']['demo'], 'auto_apply': False,
                    'harnesses': {'codex': {'model': 'gpt-test'}, 'opencode': {'model': 'fixture/offline'}}}
        with (learning.connection(self.config) as db, automatic(self.config, db, background=True),
              patch('scripts.scheduler_opencode.snapshot_command', side_effect=RuntimeError),
              patch.object(learning_worker, 'revise', return_value={'status': 'awaiting_checks'}) as revise):
            rows = db.execute('SELECT * FROM evidence ORDER BY id').fetchall()
            with self.assertRaises(Deferred) as pause:
                learning_worker.scheduled_revision(self.config, db, 'demo', settings, rows, 1)
            self.assertEqual('opencode_unavailable', pause.exception.reason)
            revise.assert_not_called()
            self.config['automation']['ab_before_apply'] = False
            learning_worker.scheduled_revision(self.config, db, 'demo', settings, rows, 1)
            revise.assert_called_once()

    def test_scheduled_revision_withholds_notes_from_another_skills_holdout(self):
        self.configuration['automation'] = {'improve': True, 'reflect': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        hidden = self.project / 'other-holdout.json'
        write_json(hidden, {'evals': [{'id': 'private-other', 'prompt': 'Other protected request.'}]})
        self.config['automation_inputs'] = {'cases': {'other': {
            'holdout': {'path': hidden.name, 'sha256': digest(hidden)},
        }}}
        version = tree_hash(self.source)
        settings = self.config['skills']['demo']
        with learning.connection(self.config) as db:
            learning.record(db, 'cross-holdout', 'demo', version, 'session', 'codex', 's', 'hidden',
                            'cross-family', None, 'correction', 'Protected correction note.', True)
            db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,independent,case_id,excerpt,details) "
                "VALUES('observed','codex','s','hidden','correction','summary','cross-family','private-other','', '{}')"
            )
            rows = db.execute('SELECT * FROM evidence ORDER BY id').fetchall()
            with patch.object(learning_worker, 'revise', return_value={'status': 'qualified'}) as revise:
                result = learning_worker.scheduled_revision(self.config, db, 'demo', settings, rows, 1)
            self.assertEqual('qualified', result['status'])
            self.assertEqual(['Retain the date.'], [row['note'] for row in revise.call_args.args[5]])

            saved = db.execute('SELECT * FROM revisions WHERE id=?', (result['revision'],)).fetchone()
            write_json(Path(saved['path']) / 'report.json', {'status': 'qualified'})
            db.execute("UPDATE revisions SET status='running' WHERE id=?", (saved['id'],))
            with patch.object(learning_worker, 'recover_attempt') as recover:
                resumed = learning_worker.scheduled_revision(self.config, db, 'demo', settings, rows, 1)
            self.assertEqual('blocked', resumed['status'])
            recover.assert_not_called()
            self.assertEqual(version, tree_hash(self.source))

    def test_scheduled_revision_uses_automation_binary_with_explicit_datasets(self):
        binary = self.home / 'bin' / 'codex'
        binary.parent.mkdir(parents=True)
        approved_bytes = b'\x7fELF synthetic codex bytes'
        binary.write_bytes(approved_bytes)
        binary.chmod(0o700)
        self.configuration['skills']['demo'].pop('harnesses')
        self.configuration['automation'] = {
            'improve': True, 'harnesses': {'codex': {'model': 'gpt-test', 'binary': str(binary)}},
        }
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        self.assertNotIn('binary', self.config['approval']['demo'])
        self.assertEqual(str(binary), self.config['automation_inputs']['binary']['configured_path'])

        def optimizer(_prompt, output, _model, **_kwargs):
            staged = Path(os.environ['SKILLCRAFT_CODEX'])
            self.assertNotEqual(binary, staged)
            self.assertEqual(approved_bytes, staged.read_bytes())
            write_json(output / 'response.txt', {'rationale': 'No further change', 'changes': []})
            return {'status': 'completed'}

        with patch.object(learning_worker, 'run_model', side_effect=optimizer) as run_model:
            report = learning_worker.work(self.config)
        self.assertEqual('no_change', report['items'][0]['result']['status'], report['items'])
        run_model.assert_called_once()

    def test_scheduled_revision_preserves_owner_editable_patterns(self):
        private = self.source / 'references' / 'policy.txt'
        private.parent.mkdir()
        private.write_text('Excluded local policy text')
        self.configuration['skills']['demo']['editable'] = ['SKILL.md']
        self.configuration['automation'] = {'improve': True, 'auto_apply': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        original = tree_hash(self.source)
        prompts = []

        def optimizer(prompt, output, _model, **_kwargs):
            prompts.append(prompt)
            write_json(output / 'response.txt', {'rationale': 'Try to replace the excluded resource',
                                                 'changes': [{'path': 'references/policy.txt', 'content': 'Replacement'}]})
            return {'status': 'completed'}

        with (patch.object(learning_worker, 'run_model', side_effect=optimizer) as model,
              patch.object(learning_worker, 'run_quality') as quality):
            report = learning_worker.work(self.config)
        model.assert_called_once()
        self.assertNotIn('Excluded local policy text', prompts[0])
        quality.assert_not_called()
        item = report['items'][0]['result']['candidate']
        self.assertEqual('blocked', item['status'])
        self.assertIn('unapproved path', json.loads(Path(item['report']).read_text())['reason'])
        self.assertEqual(original, tree_hash(self.source))

    def test_scheduled_optimizer_omits_holdout_files_and_rejects_hidden_replacement(self):
        references = self.source / 'references'
        references.mkdir()
        heldout = 'SC_SCHEDULED_PRIVATE_ROW\n'
        for path in ('case.md', 'copy.md'):
            (references / path).write_text(heldout)
        fixture = self.project / 'heldout-fixture.md'
        fixture.write_text(heldout)
        (references / 'ordinary.md').write_text('Read the ordinary reference.\n')
        self.configuration['automation'] = {'improve': True, 'auto_apply': False, 'ab_before_apply': False}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        evals = json.loads((self.project / 'holdout.json').read_bytes())
        evals['evals'][0]['files'] = [str(fixture)]
        write_json(self.project / 'holdout.json', evals)
        self.enable()

        def optimizer(prompt, output, _model, **_kwargs):
            self.assertIn('Read the ordinary reference.', prompt)
            self.assertNotIn('SC_SCHEDULED_PRIVATE_ROW', prompt)
            self.assertNotIn('references/case.md', prompt)
            self.assertNotIn('references/copy.md', prompt)
            write_json(output / 'response.txt', {'rationale': 'Attempt to replace hidden bytes.',
                                                 'changes': [{'path': 'references/copy.md', 'content': 'Replace.'}]})
            return {'status': 'completed'}

        with (patch.object(learning_worker, 'run_model', side_effect=optimizer) as model,
              patch.object(learning_worker, 'run_quality') as quality):
            report = learning_worker.work(self.config)
        model.assert_called_once()
        quality.assert_not_called()
        item = report['items'][0]['result']['candidate']
        self.assertEqual('blocked', item['status'])
        self.assertIn('protected holdout', json.loads(Path(item['report']).read_text())['reason'])
        self.assertEqual(heldout, (references / 'copy.md').read_text())

        from shutil import copytree

        proposed = copytree(self.source, self.home / 'independent-proposal')
        (proposed / 'references/added.md').write_text(heldout)
        settings = self.config['skills']['demo']
        with patch.object(learning_worker, 'run_model') as judge:
            with self.assertRaisesRegex(ValueError, 'protected holdout'):
                learning_worker.judge_revision(self.config, 'demo', settings, settings['harnesses'],
                                               self.source, proposed, self.home / 'independent-review',
                                               scheduled=True, supplied_paths={'SKILL.md'})
        judge.assert_not_called()

    def test_interrupted_scheduled_revision_does_not_block_future_batches(self):
        from scripts.learning_batch import due, run_batch

        self.configuration['automation'] = {'improve': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.seed_worker()
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        next_window = now + timedelta(days=7)
        original = tree_hash(self.source)

        with learning.connection(self.config) as db:
            def update(name, settings, rows, batch_id):
                return learning_worker.scheduled_candidate(self.config, db, name, settings, rows, batch_id)

            with patch.object(learning_worker, 'revise', side_effect=KeyboardInterrupt) as revise:
                with self.assertRaises(KeyboardInterrupt):
                    run_batch(self.config, db, update=update, now=now)
                self.assertTrue(due(db, self.config['automation'], now=now))
                recovered = run_batch(self.config, db, update=update, now=now)
                self.assertEqual('interrupted', recovered['status'])
                result = recovered['items'][0]['result']
                self.assertEqual('interrupted', result['status'])
                self.assertTrue(result['candidate']['reason'])
                self.assertEqual('interrupted', db.execute('SELECT status FROM revisions').fetchone()[0])
                self.assertFalse(due(db, self.config['automation'], now=now))
                revise.assert_called_once()

            learning.record(db, 'new-evidence', 'demo', original, 'feedback', 'codex', 's', 't3',
                            'case:fail-new', 'fail', 'correction', 'Retain the date again.', True)
            db.commit()
            with patch.object(learning_worker, 'revise', return_value={'status': 'no_change'}) as revise:
                report = run_batch(self.config, db, update=update, now=next_window)
            self.assertNotEqual(recovered['batch_id'], report['batch_id'])
            self.assertEqual('done', report['status'])
            self.assertEqual('no_change', report['items'][0]['result']['status'])
            revise.assert_called_once()
        self.assertEqual(original, tree_hash(self.source))

    def test_worker_reloads_enrollment_before_the_next_batch_item(self):
        self.configuration['selection'] = 'all'
        self.configuration['automation'] = {'create': True, 'improve': True}
        write_json(self.project / learning.CONFIG, self.configuration)
        self.config = learning.config_for(self.project, enrolling=True)
        self.enable()
        with learning.connection(self.config) as db:
            db.executemany(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,independent,excerpt,details) "
                "VALUES(?,'codex','session',?,'success',?,?,?,?)",
                [(topic, topic, topic, topic, 'Confirmed output', '{"check":{"file":"result.txt"}}')
                 for topic in ('new-topic', 'other-topic')],
            )
            db.commit()

        def withdraw_after_first(_config, _db, name, _settings, _rows, _batch_id):
            self.assertEqual('new-topic', name)
            self.configuration['automation']['create'] = False
            write_json(self.project / learning.CONFIG, self.configuration)
            write_json(self.config['state'] / 'enabled', learning.approval_record(
                learning.config_for(self.project, enrolling=True, trusted_internal=True)))
            return {'status': 'staged'}

        with patch.object(learning_worker, 'scheduled_candidate', side_effect=withdraw_after_first) as callback:
            report = learning_worker.work(self.config)
        callback.assert_called_once()
        self.assertEqual(['staged', 'approval_changed'], [item['result']['status'] for item in report['items']])

    def test_session_holdout_fixture_cannot_be_an_optimizer_resource(self):
        settings = self.config['skills']['demo']
        train = {'id': 'train', 'prompt': 'Training prompt'}
        for directory in ('references', 'evals'):
            with self.subTest(directory=directory):
                relative = f'{directory}/heldout.txt'
                fixture = self.source / relative
                fixture.parent.mkdir()
                fixture.write_text('Private holdout fixture')
                holdout = {'id': 'holdout', 'prompt': 'Unseen prompt', 'files': [str(fixture)],
                           'session_fixture_hashes': {fixture.name: digest(fixture)}}
                args = (self.config, 'demo', settings, self.source, self.home / directory, {}, None)
                if directory == 'references':
                    with self.assertRaisesRegex(ValueError, 'Place holdout material outside'):
                        learning_worker.configured_runs(*args, session_inputs=([train], [holdout]))
                else:
                    _, (_, frozen), _, _, _, _, excluded, _ = learning_worker.configured_runs(
                        *args, session_inputs=([train], [holdout]))
                    self.assertEqual({relative}, excluded)
                    self.assertEqual(fixture.read_text(), Path(frozen[0]['files'][0]).read_text())
                    files = learning_worker.selected_files(self.source, ['SKILL.md', 'evals/*'], excluded)
                    self.assertEqual({'SKILL.md'}, files.keys())

    def test_changed_approval_blocks_activation(self):
        self.seed_worker()
        before = self.markdown.read_text()

        def change_approval(*args, **kwargs):
            result = self.fake_quality(*args, **kwargs)
            write_json(self.config['state'] / 'enabled', {
                'config_sha256': self.config['fingerprint'], 'validation': {},
            })
            return result

        with (patch.object(learning_worker, 'run_model', side_effect=self.fake_proposal),
              patch.object(learning_worker, 'run_quality', side_effect=change_approval)):
            learning_worker.work(self.config)
        self.assertEqual(self.markdown.read_text(), before)
        with learning.connection(self.config) as db:
            row = db.execute('SELECT * FROM revisions').fetchone()
        report = json.loads((Path(row['path']) / 'report.json').read_text())
        self.assertEqual(report['status'], 'blocked')
        self.assertIn('Owner configuration changed', report['reason'])

    def test_regression_and_improvement_are_independent(self):
        matrix = {
            ('repair', 'one'): defaultdict(list, previous_skill=[False, False], with_skill=[True, True],
                                            deterministic=[True] * 4),
            ('protected', 'other'): defaultdict(list, previous_skill=[True, True], with_skill=[True, False],
                                                 deterministic=[True] * 4),
        }
        gain, loss = learning_worker.compare(matrix, 2)
        self.assertEqual(gain[0]['case_id'], 'repair')
        self.assertEqual(loss[0]['case_id'], 'protected')

    def test_regression_keeps_source_and_records_candidate(self):
        self.seed_worker()
        version = tree_hash(self.source)

        def regress(candidate, evals, workspace, *args, **kwargs):
            quality = self.fake_quality(candidate, evals, workspace, *args, **kwargs)
            grade = workspace / 'eval-secret-case/with_skill/run-001/grading.json'
            value = json.loads(grade.read_text())
            value['expectations'][0]['passed'] = False
            write_json(grade, value)
            return quality

        with (patch.object(learning_worker, 'run_model', side_effect=self.fake_proposal),
              patch.object(learning_worker, 'run_quality', side_effect=regress)):
            learning_worker.work(self.config)
        with learning.connection(self.config) as db:
            revision = db.execute('SELECT * FROM revisions').fetchone()
        report = json.loads((Path(revision['path']) / 'report.json').read_text())
        self.assertEqual(report['status'], 'rejected')
        self.assertEqual(report['validations']['codex']['regressed'][0]['case_id'], 'secret-case')
        self.assertTrue(Path(report['candidate']).is_dir())
        self.assertEqual(tree_hash(self.source), version)


if __name__ == '__main__':
    unittest.main()
