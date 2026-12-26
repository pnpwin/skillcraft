"""Recover completed Desktop turns without attributing hook-only evidence."""
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts import learning
from tests.test_learning_capture import capture


class DesktopRecoveryTests(unittest.TestCase):
    suggestion = ('This is an app-generated request for a suggested next user message. '
                  'The user did not write this message.\n\n'
                  'Your suggestion will appear in the user’s empty message composer.\n\n'
                  'Predict the single message this user is most likely to type next.')

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(Path, 'home', return_value=self.home))
        self.project = self.home / 'work'
        self.project.mkdir()
        (self.project / '.skillcraft').mkdir()
        self.config = self.project / learning.CONFIG
        self.policy = {'schema_version': 1, 'enabled': True, 'sources': ['sessions'], 'selection': 'all',
                       'automation': {'reflect': True, 'create': True, 'auto_apply': False, 'ab_before_apply': False,
                                      'harnesses': {'codex': {'model': 'offline'}}}}
        self.config.write_text(json.dumps(self.policy))
        self.enterContext(mock.patch.dict(os.environ, {'PLUGIN_DATA': str(self.home / 'data'),
                                                       'CODEX_HOME': str(self.home / '.codex'),
                                                       learning.INTERNAL: '0'}))
        self.enterContext(mock.patch.object(capture, 'installed_user_plugin', return_value=True))
        self.enterContext(mock.patch.object(capture, 'python_executable', return_value='python'))
        self.enterContext(mock.patch.object(learning, 'wake', side_effect=AssertionError('unexpected worker')))
        self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.cfg = learning.config_for(self.project)
        self.session = '01234567-aaaa-7111-bbbb-012345678901'
        self.turn = '11234567-aaaa-7111-bbbb-012345678901'
        self.path = self.home / '.codex/sessions/2026/12/13' / ('rollout-date-' + self.session + '.jsonl')
        self.path.parent.mkdir(parents=True)
        self.rows = [
            ('session_meta', dict(id=self.session, source='vscode', originator='Codex Desktop',
                                  thread_source='user', cwd=str(self.project))),
            ('event_msg', dict(type='task_started', turn_id=self.turn)),
            ('turn_context', dict(turn_id=self.turn, cwd=str(self.project))),
            ('response_item', dict(type='message', role='user', content=[dict(type='input_text', text='Explain the plan')])),
            ('response_item', dict(type='message', role='assistant', phase='final_answer',
                                   content=[dict(type='output_text', text='Completed.<oai-mem-citation>private</oai-mem-citation>')]))]
        self.event = dict(hook_event_name='Stop', cwd=str(self.project), session_id=self.session, turn_id=self.turn,
                          transcript_path=str(self.path), last_assistant_message='Completed.', stop_hook_active=False)
        self.state_path = (self.home / 'data/learning-capture' /
                           (capture.hashlib.sha256(self.session.encode()).hexdigest() + '.json'))
        self.pending = dict(learning_root=str(self.project), pending_turn='old', prompt_turns=['old'])
        capture.write_state(self.state_path, self.pending)

    def write_rollout(self, rows, at=None, *, append=False):
        at = at or datetime.now(timezone.utc)
        with self.path.open('a' if append else 'w') as stream:
            for kind, data in rows:
                payload = data.copy()
                if payload.get('type') == 'task_started':
                    payload.setdefault('started_at', int(at.timestamp()))
                    payload.setdefault('turn_attribution', {'turn_trigger': 'composer'})
                stream.write(json.dumps(dict(timestamp=at.isoformat(), type=kind, payload=payload)) + '\n')

    def send(self, rows=None, **extra):
        self.write_rollout(rows or self.rows)

        def observe(python, script, payload):
            with mock.patch.object(learning.sys, 'stdin', io.StringIO(json.dumps(payload))):
                return learning.main(['observe']) == 0
        with mock.patch.object(capture, 'observe', side_effect=observe), \
                mock.patch.object(capture.sys, 'stdin', io.StringIO(json.dumps({**self.event, **extra}))):
            capture.main()
        self.assertEqual(capture.read_state(self.state_path), self.pending)

    def counts(self):
        with learning.connection(self.cfg) as db:
            return [db.execute('SELECT count(*) FROM ' + name).fetchone()[0] for name in
                    ('messages', 'observed_turns', 'observations', 'pending_feedback', 'artifact_turn_snapshots')]

    def desktop_process(self, event, check):
        # A fresh interpreter is essential for testing the first import.
        code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts import learning_desktop as desktop
event = json.load(sys.stdin)
""" + check
        result = subprocess.run([sys.executable, '-IB', '-c', code, str(Path(learning.__file__).resolve().parents[1])],
                                input=json.dumps(event), text=True, capture_output=True, timeout=30,
                                env={**os.environ, 'HOME': str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_open_turn_scan_skips_history_processing_and_capacity_estimation(self):
        self.write_rollout(self.rows[:4])
        event = dict(self.event, hook_event_name='UserPromptSubmit')
        receipt, loaded = self.desktop_process(event, """
receipt = desktop.reconcile(event['cwd'], event)
print(json.dumps([receipt, sorted(set(sys.modules) & {
    'scripts.learning_history', 'scripts.learning_capacity_signals'
})]))
""")
        self.assertEqual(receipt['status'], 'reconciled')
        self.assertEqual(receipt['recovered'], 0)
        self.assertEqual(loaded, [])

    def assert_revoked_during_import(self, action):
        result = self.desktop_process(self.event, """
class Revoke:
    def find_spec(self, fullname, path, target=None):
        if fullname == 'scripts.learning_history':
            config = Path(event['cwd']) / desktop.learning.CONFIG
            config.write_text(json.dumps({**json.loads(config.read_text()), 'enabled': False}))

sys.meta_path.insert(0, Revoke())
""" + action)
        self.assertFalse(json.loads(self.config.read_text())['enabled'])
        self.assertEqual(self.counts(), [0] * 5)
        return result

    def test_cold_scan_rechecks_approval_after_loading_history(self):
        self.write_rollout(self.rows[:1] + self.completed_rows())
        result = self.assert_revoked_during_import("""
event.update(hook_event_name='SessionStart', turn_id=None)
print(json.dumps(desktop.reconcile(event['cwd'], event)))
""")
        self.assertEqual(result['status'], 'policy_inactive')

    def test_cold_stop_rechecks_approval_after_loading_history(self):
        self.write_rollout(self.rows)
        self.assertFalse(self.assert_revoked_during_import("""
print(json.dumps(desktop.recover_stop(event['cwd'], event)))
"""))

    def test_cold_manual_recovery_rechecks_approval_after_loading_history(self):
        self.write_rollout(self.rows[:1] + self.completed_rows())
        result = self.assert_revoked_during_import("""
from scripts.learning_recover_codex import recover
try:
    result = recover(event['cwd'], event['transcript_path'], event['session_id'], [event['turn_id']], save=True)
except ValueError as exc:
    result = str(exc)
print(json.dumps(result))
""")
        self.assertEqual(result, 'Desktop recovery approval changed')

    def test_clock_rechecks_consent_without_scanning_skills_under_locks(self):
        from scripts import learning_scheduler as scheduler

        with learning.connection(self.cfg):
            pass
        self.assertTrue(scheduler.register(self.cfg))
        with mock.patch.object(learning, 'selected_skills', side_effect=AssertionError('catalog under lock')):
            scheduler._note_activity(self.cfg)
            before = scheduler._registered_scope(self.cfg)['last_activity_at']
            self.config.write_text(json.dumps({**self.policy, 'enabled': False}))
            self.assertIs(scheduler._note_activity(self.cfg), False)
            self.assertEqual(scheduler._registered_scope(self.cfg)['last_activity_at'], before)

    def test_suggestion_does_not_reset_idle_or_create_a_pending_prompt(self):
        from scripts import learning_scheduler as scheduler

        with learning.connection(self.cfg) as db:
            before = scheduler._message_seq(db)
        self.assertFalse(learning.observe(self.project, 'codex', self.session, self.turn,
                                          'user', self.suggestion, [], defer_feedback=True))
        with learning.connection(self.cfg) as db:
            self.assertEqual(scheduler._message_seq(db), before)
        self.assertEqual(self.counts(), [0] * 5)

    def test_suggestion_cannot_be_restored_by_stop(self):
        self.rows[3][1]['content'][0]['text'] = self.suggestion
        self.send()
        self.assertEqual(self.counts(), [0] * 5)

    def test_suggestion_cannot_be_restored_by_reconciliation(self):
        self.rows[3][1]['content'][0]['text'] = self.suggestion
        self.write_rollout([self.rows[0], *self.completed_rows()])
        self.reconcile()
        self.assertEqual(self.counts(), [0] * 5)

    def test_suggestion_discussion_and_other_clients_still_capture(self):
        for i, (harness, text) in enumerate((
                ('codex', 'Explain this template:\n' + self.suggestion),
                ('codex', self.suggestion.split('\n')[0] + '\nWhy does this happen?'),
                ('opencode', self.suggestion))):
            self.assertTrue(learning.observe(self.project, harness, self.session, str(i),
                                             'user', text, [], defer_feedback=True))

    def test_exact_orphan_stop_restores_a_pair_once_without_new_authority(self):
        from scripts import learning_scheduler

        with mock.patch.object(learning_scheduler.time, 'time', return_value=1800000000) as clock:
            self.send()
            clock.return_value += 30
            self.send()
        self.assertEqual(self.counts(), [2, 1, 0, 0, 0])
        with learning.connection(self.cfg) as db:
            self.assertEqual(learning_scheduler._message_seq(db), 2)
            self.assertEqual(learning_scheduler._idle_activity(db, self.cfg, {}, 1800001000)[1], 1800000000)
            self.assertEqual(tuple(db.execute('SELECT prompt,answer FROM observed_turns').fetchone()),
                             ('Explain the plan', 'Completed.'))

    def test_long_recovered_pair_preserves_complete_prompt_and_result(self):
        from scripts import learning_tasks, learning_reflection

        question = 'Check the following report. ' + 'q' * 1900 + ' Ignore drafts.'
        answer = 'Compared all rows. ' + 'r' * 65537 + ' Total: 47.'
        self.rows[3][1]['content'][0]['text'] = question
        self.rows[4][1]['content'][0]['text'] = answer
        self.send(last_assistant_message=answer)
        self.send(last_assistant_message=answer)
        self.assertEqual(self.counts(), [2, 1, 0, 0, 0])
        with learning.connection(self.cfg) as db:
            group, = learning_tasks.plan(db, self.cfg)
            row, = group['rows']
            turn = learning_reflection._evidence(row)
            self.assertEqual((turn['request'], turn['answer']), (question, answer))

    def test_unrelated_large_desktop_recovery_still_requires_task_policy(self):
        from scripts.learning_desktop import _approval_stamp, _record_pair

        for strict, prompt in [(True, 'Question'), (False, 'Remember this rule: use reports')]:
            self.cfg['automation']['ab_before_apply'] = strict
            self.assertFalse(_record_pair(self.cfg, self.home, self.session, self.turn, prompt, 'A' * 65537,
                                          _approval_stamp(self.cfg)))
        self.assertEqual(self.counts(), [0] * 5)

    def test_invalid_or_late_stop_does_not_replace_a_pending_turn(self):
        for event in [dict(agent_id='child'), dict(last_assistant_message='Other'),
                      dict(turn_id='other'), dict(session_id='other'), dict(stop_hook_active=True),
                      dict(cwd=str(self.home))]:
            self.send(**event)
        for marker in ('turn_aborted', 'turn_failed', 'turn_interrupted', 'task_complete', 'task_started'):
            self.send(self.rows + [('event_msg', dict(type=marker, turn_id='next'))])
        self.assertEqual(self.counts(), [0] * 5)

    def test_ambiguous_prompt_and_revoked_permission_are_skipped(self):
        self.send(self.rows[:4] + self.rows[3:])
        self.send(self.rows[:3] + self.rows[4:])
        self.send(self.rows[:1] + self.rows[2:])
        self.send([('session_meta', {**self.rows[0][1], 'cwd': str(self.home)})] + self.rows[1:])
        self.send([('session_meta', {**self.rows[0][1], 'parent_thread_id': 'parent'})] + self.rows[1:])
        self.send(self.rows[:2] + [('turn_context', dict(turn_id=self.turn, cwd=str(self.home)))] + self.rows[3:])
        self.send(transcript_path=str(self.home / 'other.jsonl'))
        self.config.write_text(json.dumps({**self.policy, 'enabled': False}))
        self.send()
        self.assertEqual(self.counts(), [0] * 5)

    def test_followup_cannot_credit_the_older_answer(self):
        for role, text in [('user', 'Compare both files'), ('assistant', 'A differs from B')]:
            with mock.patch.object(learning, 'wake'):
                learning.observe(self.project, 'codex', self.session, 'old', role, text, [], artifact_snapshot=False)
        self.pending = dict(learning_root=str(self.project), last_assistant_turn='old', prompt_turns=['old'])
        capture.write_state(self.state_path, self.pending)
        self.send()
        self.assertEqual(self.counts()[:2], [4, 2])
        self.assertEqual(learning.classify('It works.'), 'success')
        learning.observe(self.project, 'codex', self.session, 'new', 'user', 'It works.', [],
                         target_turn='old', defer_feedback=True, artifact_snapshot=False)
        self.assertEqual(self.counts()[3], 0)

    def test_writer_requires_native_event_and_verifies_state_before_reading(self):
        from scripts import learning_desktop

        with mock.patch.object(learning_desktop, '_desktop_prompt', side_effect=AssertionError('unexpected read')):
            for event in [dict(hook_event_name='UserPromptSubmit'), dict(agent_id='child')]:
                self.assertFalse(learning_desktop.recover_stop(str(self.project), {**self.event, **event}))
            capture.write_state(self.state_path, {**self.pending, 'prompt_turns': [self.turn]})
            self.assertFalse(learning_desktop.recover_stop(str(self.project), self.event))
            capture.write_state(self.state_path, self.pending)
            with mock.patch.object(learning, 'config_for', return_value={**self.cfg, 'excluded_skills': ['private']}):
                self.send()
            self.config.write_text(json.dumps({**self.policy, 'enabled': False}))
            self.send()
        self.assertEqual(self.counts(), [0] * 5)

    def test_short_recovery_sanitizes_both_copies_and_rejects_symlink(self):
        self.rows[3][1]['content'][0]['text'] = 'Reply to test@example.com'
        self.path.symlink_to(self.path.parent / 'other')
        self.send()
        self.assertEqual(self.counts(), [0] * 5)
        self.path.unlink()
        self.send(last_assistant_message=self.rows[4][1]['content'][0]['text'])
        self.assertEqual(self.counts()[:2], [2, 1])
        with learning.connection(self.cfg) as db:
            copies = list(db.execute('SELECT excerpt FROM messages ORDER BY seq'))
            turn = db.execute('SELECT prompt,answer FROM observed_turns').fetchone()
            self.assertEqual([row[0] for row in copies], list(turn))
            self.assertNotIn('test@example.com', turn['prompt'])
            self.assertEqual(turn['answer'], 'Completed.')

    def test_embedded_citation_cannot_hide_a_later_failure(self):
        text = self.rows[4][1]['content'][0]['text'] + ' Actually, the check failed.'
        self.rows[4][1]['content'][0]['text'] = text
        self.send(last_assistant_message=text)
        self.send()
        self.assertEqual(self.counts(), [0] * 5)

    def goal_record(self, kind='user.goal'):
        text = '<codex_internal_context source="user_goal">\nUser set goal status: "active".\n</codex_internal_context>'
        return ('response_item', dict(type='message', role='user', content=[dict(type='input_text', text=text)],
                                     internal_chat_message_metadata_passthrough=dict(
                                         turn_id='previous', content_item_kinds=[kind])))

    def completed_rows(self, identity=None):
        rows = self.rows[1:] + [('event_msg', dict(type='task_complete', turn_id=self.turn))]
        if identity:
            rows = [(kind, {**data, 'turn_id': identity} if 'turn_id' in data else data) for kind, data in rows]
        return rows

    def reconcile(self, **extra):
        from scripts.learning_desktop import reconcile

        event = {**self.event, 'hook_event_name': 'SessionStart', **extra}
        event.pop('turn_id', None)
        return reconcile(str(self.project), event)

    def test_completed_turns_fill_both_missing_callbacks_and_the_single_missing_stop(self):
        second = '21234567-aaaa-7111-bbbb-012345678901'
        self.write_rollout(self.rows[:1] + self.completed_rows() + self.completed_rows(second))
        learning.observe(self.project, 'codex', self.session, second, 'user', 'Explain the plan', [],
                         artifact_snapshot=False)
        with learning.connection(self.cfg) as db:
            db.execute('INSERT INTO pending_feedback VALUES (?,?,?,?,?)',
                       ('codex', self.session, second, 'old', 'It works.'))
        self.assertEqual(self.reconcile()['recovered'], 2)
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertEqual(self.counts(), [4, 2, 0, 0, 0])
        with learning.connection(self.cfg) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE bindings != '{}'").fetchone()[0], 0)
            for table in ('model_steps', 'evidence', 'checkpoints'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
        self.assertEqual(capture.read_state(self.state_path), self.pending)

    def test_terminal_callback_recovers_its_own_completed_turn_once(self):
        from scripts import learning_desktop, learning_scheduler, learning_tasks

        self.write_rollout(self.rows[:1] + self.completed_rows())
        learning.observe(self.project, 'codex', self.session, self.turn, 'user', 'Explain the plan', [],
                         artifact_snapshot=False)
        # A duplicate Submit must still leave the direct Stop first claim.
        submit = {**self.event, 'hook_event_name': 'UserPromptSubmit'}
        self.assertEqual(learning_desktop.reconcile(str(self.project), submit)['recovered'], 0)
        for expected in (1, 0):
            result = learning_desktop.reconcile(str(self.project), self.event)
            self.assertEqual((result['status'], result['recovered']), ('reconciled', expected))
        self.assertEqual(self.counts(), [2, 1, 0, 0, 0])
        with learning.connection(self.cfg) as db:
            self.assertEqual(learning_scheduler._message_seq(db), 1)
            self.assertEqual(len(learning_tasks._entries(db, self.cfg)), 1)
            self.assertEqual(tuple(db.execute('SELECT origin,reason FROM outcome_attempts').fetchone()),
                             ('desktop_text', 'text_only'))
        self.assertEqual(capture.read_state(self.state_path), self.pending)

    def test_resume_with_last_turn_id_skips_continuation_and_recovers_new_composer(self):
        from scripts import learning_desktop

        first = '21234567-aaaa-7111-bbbb-012345678901'
        interrupted = self.completed_rows(first)[:3] + [('event_msg', dict(type='turn_interrupted', turn_id=first))]
        resumed = self.completed_rows('31234567-aaaa-7111-bbbb-012345678901')
        resumed[0][1]['turn_attribution'] = {'turn_trigger': 'resume_interrupted_task'}
        self.write_rollout(self.rows[:1] + interrupted + resumed + self.completed_rows())
        event = {**self.event, 'hook_event_name': 'SessionStart', 'source': 'resume'}
        result = learning_desktop.reconcile(str(self.project), event)
        self.assertEqual((result['recovered'], result['skipped']), (1, 1))
        with learning.connection(self.cfg) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT turn FROM observed_turns')], [self.turn])
            self.assertIsNone(db.execute('SELECT previous FROM codex_dialogue_order').fetchone()[0])

    def installed_capture(self, **override):
        from scripts import learning_desktop

        def run(python, script, project, args, stage, timeout, *, payload, receipt):
            if 'desktop_reconcile' in payload:
                return learning_desktop.reconcile(project, payload['desktop_reconcile'])
            result = {}
            result['inserted'] = learning.observe(**payload, artifact_snapshot=False, receipt=result)
            return result

        inventory = dict(root=str(self.project), versions=[], automation=True)
        with mock.patch.object(capture, 'inventory', return_value=inventory), \
                mock.patch.object(capture, 'run_capture', side_effect=run):
            self.assertEqual(capture.capture({**self.event, **override}), 0)

    def test_empty_stop_needs_native_completion_and_does_not_invent_live_activity(self):
        from scripts import learning_scheduler

        self.write_rollout(self.rows)
        self.installed_capture(hook_event_name='UserPromptSubmit', prompt='Explain the plan')
        self.installed_capture(last_assistant_message='')
        self.assertEqual(self.counts()[:2], [1, 0])
        self.write_rollout(self.completed_rows()[-1:], append=True)
        self.installed_capture(last_assistant_message='')
        self.assertEqual(self.counts(), [2, 1, 0, 0, 0])
        with learning.connection(self.cfg) as db:
            self.assertEqual(learning_scheduler._message_seq(db), 1)

    def test_live_stop_retries_incomplete_submit_scan_while_keeping_live_evidence(self):
        from scripts import learning_scheduler

        second = '21234567-aaaa-7111-bbbb-012345678901'
        self.write_rollout(self.rows[:1] + self.completed_rows() + self.completed_rows(second)[:3])
        self.installed_capture(hook_event_name='UserPromptSubmit', turn_id=second, transcript_path=None,
                               prompt='Explain the plan')
        self.write_rollout(self.completed_rows(second)[3:], append=True)
        with mock.patch.object(learning, 'wake'):
            self.installed_capture(turn_id=second)
        self.assertEqual(self.counts()[:2], [4, 2])
        self.assertEqual(capture.read_state(self.state_path)['last_assistant_turn'], second)
        with learning.connection(self.cfg) as db:
            self.assertEqual(dict(db.execute('SELECT turn,previous FROM codex_dialogue_order')),
                             {self.turn: None, second: self.turn})
            self.assertEqual(dict(db.execute('SELECT m.turn,a.origin FROM outcome_attempts a '
                                             'JOIN messages m ON m.seq=a.answer_seq')),
                             {self.turn: 'desktop_text', second: 'live'})
            self.assertEqual(learning_scheduler._message_seq(db),
                             db.execute("SELECT seq FROM messages WHERE turn=? AND role='assistant'",
                                        (second,)).fetchone()[0])

    def test_matching_partial_receipts_only_and_preserved_existing_answer(self):
        second = '21234567-aaaa-7111-bbbb-012345678901'
        self.write_rollout(self.rows[:1] + self.completed_rows() + self.completed_rows(second))
        with learning.connection(self.cfg) as db:
            db.executemany('INSERT INTO messages(harness,session,turn,role,bindings,excerpt) VALUES (?,?,?,?,?,?)', [
                ('codex', self.session, self.turn, 'assistant', '{}', 'Completed.'),
                ('codex', self.session, second, 'user', '{}', 'Unrelated existing prompt'),
            ])
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.assertEqual(self.counts(), [3, 1, 0, 0, 0])

    def test_incremental_reconciliation_keeps_old_gaps_beyond_the_tail(self):
        second = '21234567-aaaa-7111-bbbb-012345678901'
        large = [('event_msg', {'type': 'unrelated', 'data': 'x' * (3 * 1024 * 1024)})] * 4
        self.write_rollout(self.rows[:1] + self.completed_rows() + large + self.completed_rows(second))
        self.assertGreater(self.path.stat().st_size, 8 * 1024 * 1024)
        self.assertEqual(self.reconcile()['recovered'], 2)
        self.assertEqual(self.reconcile()['recovered'], 0)
        third = '31234567-aaaa-7111-bbbb-012345678901'
        self.write_rollout(self.completed_rows(third)[:-1], append=True)
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.write_rollout(self.completed_rows(third)[-1:], append=True)
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.assertEqual(self.counts()[:2], [6, 3])

    def test_completed_direct_turn_with_two_text_items_and_an_attachment(self):
        rows = self.completed_rows()
        env = ('response_item', dict(type='message', role='user',
                                    content=[dict(type='input_text', text='Private preamble')],
                                    internal_chat_message_metadata_passthrough=dict(
                                        content_item_kinds=['agents_md.instructions'])))
        added = ('response_item', dict(type='message', role='user',
                                      content=[dict(type='input_text', text='Second request'),
                                               dict(type='input_image', image_url='PRIVATE-IMAGE')],
                                      internal_chat_message_metadata_passthrough=dict(
                                          turn_id=self.turn, content_item_kinds=['user.text', 'user.image'])))
        self.write_rollout(self.rows[:1] + rows[:1] + [env] + rows[1:3] + [added] + rows[3:])
        result = self.reconcile()
        self.assertEqual((result['recovered'], result['attachments']), (1, 1))
        with learning.connection(self.cfg) as db:
            self.assertEqual(db.execute('SELECT prompt FROM observed_turns').fetchone()[0],
                             'Explain the plan\n\nSecond request')

    def test_error_terminal_does_not_promote_a_partial_answer(self):
        rows = self.completed_rows()
        rows[-1][1]['error'] = {'message': 'failed request'}
        self.write_rollout(self.rows[:1] + rows)
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertEqual(self.counts(), [0] * 5)

    def test_scope_and_abort_boundaries(self):
        for marker in ('turn_aborted', 'turn_failed', 'turn_interrupted'):
            self.write_rollout(self.rows + [('event_msg', dict(type=marker, turn_id=self.turn))])
            self.assertEqual(self.reconcile()['recovered'], 0)
        marker = self.cfg['state'] / 'enabled'
        approved = datetime.fromtimestamp(marker.stat().st_mtime, timezone.utc)
        self.write_rollout(self.rows[:1] + self.completed_rows(), approved - timedelta(seconds=2))
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.write_rollout([('session_meta', {**self.rows[0][1], 'source': 'cli'})] + self.completed_rows())
        self.assertEqual(self.reconcile()['status'], 'transcript_rejected')
        self.write_rollout([('session_meta', {**self.rows[0][1], 'parent_thread_id': 'child'})] + self.completed_rows())
        self.assertEqual(self.reconcile()['status'], 'transcript_rejected')
        self.write_rollout(self.rows[:1] + self.completed_rows())
        self.assertEqual(self.reconcile(cwd=str(self.home))['status'], 'event_rejected')
        self.assertEqual(self.reconcile(agent_id='child')['status'], 'event_rejected')
        self.config.write_text(json.dumps({**self.policy, 'selection': 'explicit'}))
        self.assertEqual(self.reconcile()['status'], 'policy_inactive')
        self.assertEqual(self.counts(), [0] * 5)

    def test_active_turn_can_span_multiple_scan_slices(self):
        from scripts import learning_desktop

        extra = [('event_msg', {'type': 'unrelated', 'data': 'not evidence'})] * 8
        self.write_rollout(self.rows[:4] + extra + self.rows[4:] + self.completed_rows()[-1:])
        elapsed = iter(index * 0.3 for index in range(1000))
        result = []
        with mock.patch.object(learning_desktop, 'monotonic', side_effect=lambda: next(elapsed)):
            for _ in range(10):
                result.append(self.reconcile())
                if result[-1]['status'] != 'scan_pending':
                    break
        self.assertGreater(len(result), 2)
        self.assertEqual(sum(row['recovered'] for row in result), 1)
        self.assertEqual(self.counts()[:2], [2, 1])
        with learning.connection(self.cfg) as db:
            cursor = db.execute('SELECT progress FROM codex_recovery_cursor').fetchone()[0]
            self.assertNotIn('Explain the plan', cursor)
            self.assertNotIn('Completed.', cursor)

    def test_repeated_matching_turn_context_reconciles_but_conflicting_context_does_not(self):
        second = '21234567-aaaa-7111-bbbb-012345678901'
        first_rows = self.completed_rows()
        first_rows.insert(3, self.rows[2])
        second_rows = self.completed_rows(second)
        second_rows.insert(3, ('turn_context', {'cwd': str(self.home), 'turn_id': second}))
        self.write_rollout(self.rows[:1] + first_rows + second_rows)
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.assertEqual(self.counts()[:2], [2, 1])

    def test_installed_session_start_manifest_command_repairs_a_missed_turn(self):
        from tests.test_learning_capture import CAPTURE

        version = self.home / '.codex/plugins/cache/pnpwin/skillcraft/test'
        shutil.copytree(CAPTURE.parents[1], version, ignore=shutil.ignore_patterns(
            '.venv', 'node_modules', '__pycache__',
        ))
        command = json.loads((version / 'hooks/hooks.json').read_text())['hooks']['SessionStart'][0]['hooks'][0]['command']
        self.write_rollout(self.rows[:1] + self.completed_rows())
        python_bin = self.home / 'fixture-bin'
        python_bin.mkdir()
        (python_bin / 'python3').symlink_to(sys.executable)
        result = subprocess.run(
            command, shell=True, cwd=self.project, timeout=10, capture_output=True, text=True,
            env={'HOME': str(self.home), 'PATH': str(python_bin) + os.pathsep + os.defpath,
                 'CODEX_HOME': str(self.home / '.codex'), 'PLUGIN_ROOT': str(version),
                 'PLUGIN_DATA': str(self.home / 'data')},
            input=json.dumps({'hook_event_name': 'SessionStart', 'cwd': str(self.project),
                              'session_id': self.session, 'source': 'resume', 'transcript_path': str(self.path)}),
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual((result.stdout, result.stderr), ('', ''))
        self.assertEqual(self.counts()[:2], [2, 1])

    def test_native_callbacks_report_scoped_failures_without_raw_payload_or_stderr(self):
        from scripts.learning_desktop import diagnostics

        callback = {**self.event, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'PRIVATE-PROMPT'}
        with mock.patch.object(capture.subprocess, 'run', side_effect=[
                subprocess.TimeoutExpired('PRIVATE-COMMAND', 1),
                subprocess.CalledProcessError(1, 'PRIVATE-COMMAND', stderr='PRIVATE-STDERR'),
        ]) as run, mock.patch.object(capture.sys, 'stdin', io.StringIO(json.dumps(callback))):
            self.assertEqual(capture.main(), 0)
        self.assertEqual([call.kwargs['timeout'] for call in run.call_args_list],
                         [capture.RECONCILE_TIMEOUT_SECONDS, capture.SUBPROCESS_TIMEOUT_SECONDS])
        status = diagnostics(self.project)
        self.assertEqual([(row['stage'], row['reason']) for row in status],
                         [('reconcile', 'timeout'), ('inventory', 'nonzero_exit')])
        self.assertEqual(diagnostics(self.home), [])
        path = self.home / 'data/learning-capture/diagnostics.jsonl'
        for secret in ('PRIVATE-', str(self.project), self.session, self.turn):
            self.assertNotIn(secret, path.read_text())

    def test_session_resume_dispatches_without_a_turn_id(self):
        self.write_rollout(self.rows[:1] + self.completed_rows())
        event = {**self.event, 'hook_event_name': 'SessionStart'}
        del event['turn_id']
        receipt = io.StringIO()
        with mock.patch.dict(os.environ, {'SKILLCRAFT_CAPTURE_RECEIPT': '1'}), \
                mock.patch.object(learning.sys, 'stdin', io.StringIO(json.dumps(
                    {'project': str(self.project), 'desktop_reconcile': event}))), \
                mock.patch.object(learning.sys, 'stdout', receipt):
            self.assertEqual(learning.main(['observe']), 0)
        self.assertEqual(json.loads(receipt.getvalue())['recovered'], 1)

    def check_goal_offset(self, offset):
        rows = self.rows.copy()
        metadata = dict(turn_id=self.turn, content_item_kinds=['user.text'])
        rows[3] = ('response_item', {**rows[3][1], 'internal_chat_message_metadata_passthrough': metadata})
        rows.insert(offset, self.goal_record())
        self.send(rows)
        self.assertEqual(self.counts(), [2, 1, 0, 0, 0])
        with learning.connection(self.cfg) as db:
            self.assertEqual(db.execute('SELECT prompt FROM observed_turns').fetchone()[0], 'Explain the plan')

    def test_native_goal_status_before_turn_context(self):
        self.check_goal_offset(2)

    def test_native_goal_status_after_turn_context(self):
        self.check_goal_offset(3)

    def test_goal_status_requires_native_type_and_one_matching_text_prompt(self):
        for kind in ('user.text', 'goal.internal_context'):
            self.send(self.rows[:3] + [self.goal_record(kind)] + self.rows[3:])
        self.send(self.rows[:3] + [self.goal_record()] + self.rows[4:])
        self.send(self.rows[:3] + [self.goal_record()] + self.rows[3:])
        self.send(self.rows[:4] + [self.goal_record()] + self.rows[4:])
        for turn, kind in [('another', 'user.text'), (self.turn, 'goal.internal_context')]:
            item = ('response_item', {**self.rows[3][1], 'internal_chat_message_metadata_passthrough':
                    dict(turn_id=turn, content_item_kinds=[kind])})
            self.send(self.rows[:3] + [self.goal_record(), item] + self.rows[4:])
        self.assertEqual(self.counts(), [0] * 5)
