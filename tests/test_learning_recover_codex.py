import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr

from unittest.mock import patch

from scripts import learning, learning_desktop as desktop
from tests import test_learning_capture_resume as support


class RecoveryTests(unittest.TestCase):
    setUp = support.DesktopRecoveryTests.setUp
    counts = support.DesktopRecoveryTests.counts
    write_rollout = support.DesktopRecoveryTests.write_rollout

    def prepare(self):
        self.write_rollout(self.rows + [('event_msg', {'type': 'task_complete', 'turn_id': self.turn})])
        self.args = ['recover-codex', str(self.project), '--session', self.session, '--turn', self.turn,
                     '--transcript', str(self.path)]

    def invoke(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(learning.main([*self.args, *args]), 0)
        return json.loads(buf.getvalue())

    def test_selected_archive_is_previewed_and_recorded_once(self):
        self.prepare()
        archive = self.home / '.codex/archived_sessions'
        archive.mkdir()
        self.path = self.path.rename(archive / self.path.name)
        self.args[-1] = str(self.path)
        self.assertEqual(self.invoke()['eligible'], 1)
        self.assertEqual(self.counts(), [0] * 5)
        self.assertEqual(self.invoke('--save')['recovered'], 1)
        self.assertEqual(self.invoke('--save')['recovered'], 0)
        self.assertEqual(self.counts(), [2, 1, 0, 0, 0])

    def test_reply_links_come_from_rollout_order_even_when_selection_skips_a_turn(self):
        self.prepare()
        ids = [self.turn, '31234567-aaaa-7111-bbbb-012345678901', '41234567-aaaa-7111-bbbb-012345678901']
        lines = self.path.read_text().splitlines(keepends=True)
        self.path.write_text(lines[0] + ''.join(''.join(lines[1:]).replace(self.turn, t) for t in ids))
        self.assertEqual(self.invoke('--turn', ids[2], '--save')['recovered'], 2)
        with learning.connection(learning.config_for(self.project)) as db:
            targets = dict(db.execute('SELECT turn,target FROM dialogue_targets'))
        self.assertEqual(targets, {self.turn: None, ids[2]: ids[1]})

    def test_recovered_middle_turn_restores_both_neighbors_in_native_order(self):
        from scripts import learning_tasks
        self.prepare()
        ids = [self.turn, '31234567-aaaa-7111-bbbb-012345678901', '41234567-aaaa-7111-bbbb-012345678901']
        lines = self.path.read_text().splitlines(keepends=True)
        self.path.write_text(lines[0] + ''.join(''.join(lines[1:]).replace(self.turn, turn)
            .replace('Explain the plan', 'Explain plan ' + label)
            .replace('Completed.', 'Delivered ' + label) for turn, label in zip(ids, 'ABC')))
        self.assertEqual(self.invoke('--turn', ids[2], '--save')['recovered'], 2)
        self.args[self.args.index(self.turn)] = ids[1]
        self.assertEqual(self.invoke('--save')['recovered'], 1)
        with learning.connection(self.cfg) as db:
            details = {row['turn']: json.loads(row['details']) for row in learning_tasks._entries(db, self.cfg)}
        self.assertNotIn('previous_dialogue', details[ids[0]])
        self.assertEqual(details[ids[1]]['previous_dialogue']['answer'], 'Delivered A')
        self.assertEqual(details[ids[2]]['previous_dialogue']['answer'], 'Delivered B')

    def test_recovery_requires_codex_and_the_enrolled_profile(self):
        self.assertIsNone(desktop._policy(str(self.project), self.home / 'different-profile'))
        cfg = learning.config_for(self.project)
        cfg['automation']['harnesses'] = {'opencode': {'model': 'offline'}}
        with patch.object(learning, 'config_for', return_value=cfg):
            self.assertIsNone(desktop._policy(str(self.project), self.home / '.codex'))

    def test_late_stop_cannot_recover_before_enrollment_or_across_renewal(self):
        for updates in ({'started_at': 1}, {'root_turn_id': 'other'}, {'turn_attribution': {}}):
            rows = self.rows.copy()
            rows[1] = ('event_msg', {**rows[1][1], **updates})
            self.write_rollout(rows)
            self.assertFalse(desktop.recover_stop(str(self.project), self.event))
        self.write_rollout(self.rows)
        with patch.object(desktop, '_approval_stamp', side_effect=[1.0, 2.0]):
            self.assertFalse(desktop.recover_stop(str(self.project), self.event))
        self.assertEqual(self.counts(), [0] * 5)

    def test_native_confirmation_can_fill_a_missing_prompt_after_an_unbound_answer(self):
        from scripts import learning_tasks
        self.prepare()
        with learning.connection(self.cfg) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings,excerpt) "
                       "VALUES('codex',?,?,'assistant','{}','Completed.')", (self.session, self.turn))
        self.assertEqual(self.invoke('--save')['recovered'], 1)
        with learning.connection(self.cfg) as db:
            entry, = learning_tasks._entries(db, self.cfg)
            self.assertEqual(json.loads(entry['details'])['answer'], 'Completed.')
            db.execute('DELETE FROM codex_dialogue_order')
            self.assertFalse(learning_tasks._entries(db, self.cfg))

    def test_damaged_row_breaks_native_adjacency(self):
        self.prepare()
        lines = self.path.read_text().splitlines(keepends=True)
        other = '31234567-aaaa-7111-bbbb-012345678901'
        self.path.write_text(''.join(lines) + 'unreadable\n' + ''.join(lines[1:]).replace(self.turn, other))
        self.assertEqual(self.invoke('--turn', other, '--save')['recovered'], 2)
        with learning.connection(self.cfg) as db:
            self.assertEqual(dict(db.execute('SELECT turn,previous FROM codex_dialogue_order')),
                             {self.turn: None, other: None})

    def test_periodic_schedule_does_not_hold_a_write_transaction_during_recovery(self):
        self.policy['automation']['periodic_review'] = {'mode': 'improve'}
        self.config.write_text(json.dumps(self.policy))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.cfg = learning.config_for(self.project)
        self.prepare()
        self.assertEqual(self.invoke('--save')['recovered'], 1)
        with learning.connection(self.cfg) as db:
            self.assertFalse(db.in_transaction)
        event = dict(self.event, hook_event_name='SessionStart', turn_id=None)
        result = desktop.reconcile(str(self.project), event)
        self.assertEqual((result['status'], result['recovered']), ('reconciled', 0))

    def test_typed_desktop_startup_and_skill_instructions_are_not_part_of_the_request(self):
        def context(*kinds):
            return ('response_item', {'type': 'message', 'role': 'user',
                    'internal_chat_message_metadata_passthrough': {'content_item_kinds': list(kinds)},
                    'content': [{'type': 'input_text', 'text': 'Injected guidance'} for _ in kinds]})
        self.rows.insert(2, context('agents_md.instructions', 'environments.environment_context'))
        self.rows.insert(-1, context('skills.selected_skill_instructions'))
        self.prepare()
        self.assertEqual(self.invoke('--save')['recovered'], 1)
        with learning.connection(self.cfg) as db:
            self.assertEqual(db.execute('SELECT prompt FROM observed_turns').fetchone()[0], 'Explain the plan')
        self.rows.insert(2, context('user.text', 'agents_md.instructions'))
        self.prepare()
        self.assertEqual(self.invoke()['eligible'], 0)

    def test_orphan_stop_rejects_mixed_and_foreign_typed_prompts(self):
        for turn, kinds in [(self.turn, ['user.text', 'agents_md.instructions']),
                            (self.turn, ['other']), ('different', ['user.text'])]:
            rows = self.rows.copy()
            rows[3] = ('response_item', {**rows[3][1], 'internal_chat_message_metadata_passthrough':
                                        {'turn_id': turn, 'content_item_kinds': kinds}})
            self.write_rollout(rows)
            self.assertFalse(desktop.recover_stop(str(self.project), self.event))
        self.assertEqual(self.counts(), [0] * 5)

    def test_incomplete_selection_is_atomic(self):
        self.prepare()
        options = ['--turn', '31234567-aaaa-7111-bbbb-012345678901']
        self.assertEqual(self.invoke(*options)['missing'], 1)
        with redirect_stderr(io.StringIO()):
            self.assertNotEqual(learning.main([*self.args, *options, '--save']), 0)
        self.assertEqual(self.counts(), [0] * 5)

    def test_foreign_file_or_wrong_session_cannot_supply_a_turn(self):
        self.prepare()
        self.args[-1] = str(self.path.rename(self.project / self.path.name))
        with redirect_stderr(io.StringIO()):
            self.assertNotEqual(learning.main([*self.args, '--save']), 0)
        self.assertEqual(self.counts(), [0] * 5)
