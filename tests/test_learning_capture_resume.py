"""An installed Desktop Stop may arrive without its prompt callback."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import learning
from tests.test_learning_capture import capture


class DesktopRecoveryTests(unittest.TestCase):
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

    def send(self, rows=None, **extra):
        self.path.write_text(''.join(json.dumps(dict(type=k, payload=p)) + '\n' for k, p in (rows or self.rows)))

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

    def test_exact_orphan_stop_restores_a_pair_once_without_new_authority(self):
        self.send()
        self.send()
        self.assertEqual(self.counts(), [2, 1, 0, 0, 0])
        with learning.connection(self.cfg) as db:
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
        from scripts.learning_desktop import _record_pair

        for strict, prompt in [(True, 'Question'), (False, 'Remember this rule: use reports')]:
            self.cfg['automation']['ab_before_apply'] = strict
            self.assertFalse(_record_pair(self.cfg, self.home, self.session, self.turn, prompt, 'A' * 65537))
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
