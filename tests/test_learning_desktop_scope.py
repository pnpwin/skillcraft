"""Synthetic Codex Desktop rollouts with independent project enrollment."""
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stdout
import io
import json
import os
from unittest import TestCase, mock
from uuid import UUID

from scripts import learning, learning_desktop as desktop, learning_priority as priority
from scripts import learning_codex_terminal as terminal, learning_scheduler_registry as registry
from scripts import learning_timing_store as timing
from scripts.learning_recover_codex import recover
from tests import isolated_home
from tests.test_learning_capture import capture


class DesktopScopeTests(TestCase):
    def setUp(self):
        self.home = self.enterContext(isolated_home())
        self.profile = self.home / '.codex'
        self.data = self.home / 'plugin-data'
        self.enterContext(mock.patch.dict(os.environ, {'CODEX_HOME': str(self.profile), 'PLUGIN_DATA': str(self.data)}))
        self.enterContext(mock.patch.object(learning, 'wake', side_effect=AssertionError('unexpected worker')))
        self.enterContext(mock.patch.object(capture, 'installed_user_plugin', return_value=True))
        self.enterContext(mock.patch.object(capture, 'python_executable', return_value='python'))
        self.projects = self.home / 'project-a', self.home / 'project-b'
        self.configs = [self.enroll(project) for project in self.projects]
        self.session = str(UUID(int=100))
        self.turns = [str(UUID(int=turn)) for turn in (101, 102, 103)]
        self.path = self.profile / 'sessions/2026/12/27' / f'rollout-2026-12-27T09-00-00-{self.session}.jsonl'
        self.path.parent.mkdir(parents=True)
        self.state = self.data / 'learning-capture' / (capture.hashlib.sha256(self.session.encode()).hexdigest() + '.json')
        self.stamp = (datetime.now(timezone.utc) + timedelta(seconds=5)).replace(microsecond=0)
        self.add_header()

    def add_header(self, source='user'):
        self.path.unlink(missing_ok=True)
        self.add('session_meta', id=self.session, cwd=str(self.projects[0]), source='vscode',
                 originator='Codex Desktop', thread_source=source, model_provider='fixture')

    def enroll(self, project):
        (project / '.skillcraft').mkdir(parents=True)
        (project / learning.CONFIG).write_text(json.dumps({
            'schema_version': 1, 'enabled': True, 'sources': ['sessions'], 'selection': 'all',
            'automation': {'reflect': True, 'create': True, 'auto_apply': False, 'ab_before_apply': False,
                           'harnesses': {'codex': {'model': 'offline'}}},
        }))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(project)]), 0)
        return learning.config_for(project)

    def add(self, kind, **payload):
        with self.path.open('a') as stream:
            stream.write(json.dumps({'timestamp': self.stamp.isoformat(), 'type': kind, 'payload': payload}) + '\n')

    def add_turn(self, project, turn, *, trigger='composer', metadata=True, root=None, submit=False, text='Check the plan.'):
        self.add('event_msg', type='task_started', turn_id=turn, root_turn_id=root or turn,
                 started_at=int(self.stamp.timestamp()), turn_attribution={
                     'turn_id': turn, 'turn_trigger': trigger, 'root_turn_id': root or turn,
                     'parent_turn_id': None, 'initiating_agent_path': None})
        self.add('response_item', type='message', role='user', content=[{'type': 'input_text', 'text': 'Local setup.'}],
                 internal_chat_message_metadata_passthrough={'content_item_kinds': ['host_skills.instructions',
                                                                               'permissions.instructions']})
        self.add('turn_context', turn_id=turn, cwd=str(project))
        if submit:
            self.hook({**self.event(project, turn=turn, name='UserPromptSubmit'), 'prompt': 'Raw hook text.'})
        provenance = {'internal_chat_message_metadata_passthrough': {'turn_id': turn, 'content_item_kinds': ['user.text']}}
        self.add('response_item', type='message', role='user', content=[{'type': 'input_text', 'text': text}],
                 **(provenance if metadata else {}))
        self.add('response_item', type='message', role='assistant', phase='final_answer',
                 content=[{'type': 'output_text', 'text': 'Plan checked.'}])

    def finish(self, turn):
        self.add('event_msg', type='task_complete', turn_id=turn, root_turn_id=turn)

    def event(self, project, *, turn=None, name='SessionStart'):
        return {'hook_event_name': name, 'source': 'resume', 'cwd': str(project), 'session_id': self.session,
                'turn_id': turn, 'transcript_path': str(self.path), 'stop_hook_active': False,
                'last_assistant_message': 'Plan checked.'}

    def hook(self, event):
        def run(python, script, project, args, stage, timeout, *, payload, receipt):
            with mock.patch.object(learning.sys, 'stdin', io.StringIO(json.dumps(payload))):
                with mock.patch.object(learning.sys, 'stdout', io.StringIO()) as output, \
                        mock.patch.dict(os.environ, {'SKILLCRAFT_CAPTURE_RECEIPT': '2'}):
                    self.assertEqual(learning.main(args), 0)
            return json.loads(output.getvalue())

        with mock.patch.object(capture, 'run_capture', side_effect=run):
            self.assertEqual(capture.capture(event), 0)

    def collected(self):
        collected = []
        for config in self.configs:
            with learning.connection(config) as db:
                collected.append([row[0] for row in db.execute('SELECT turn FROM observed_turns ORDER BY turn')])
        return collected

    def test_scoped_submit_protects_only_its_provider_without_recording_text(self):
        a, b = self.projects
        x, y = self.turns[:2]
        for i, (src, project, turn) in enumerate((('voice', a, x), ('user', b, y))):
            with self.subTest(source=src):
                self.add_header(src)
                self.add_turn(project, turn, submit=True)
                with learning.connection(self.configs[i]) as db:
                    self.assertEqual(priority.live(db), {timing._tag('provider', 'fixture')})
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
                self.hook(self.event(project, turn=turn, name='Stop'))
                with learning.connection(self.configs[i]) as db:
                    self.assertEqual(priority.live(db), set())
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM observed_turns').fetchone()[0], 1)

    def test_voice_trigger_reserves_provider_only_and_never_records_a_pair(self):
        project = self.projects[0]
        turn = self.turns[0]
        self.add_header('voice')
        self.add_turn(project, turn, trigger='voice', submit=True)
        with learning.connection(self.configs[0]) as db:
            self.assertEqual(priority.live(db), {timing._tag('provider', 'fixture')})
            if timing.clock.boot_id():
                self.assertEqual(timing.status(db)['pending_foreground'], 1)
        self.hook(self.event(project, turn=turn, name='Stop'))
        self.finish(turn)
        desktop.reconcile(str(project), self.event(project))
        with learning.connection(self.configs[0]) as db:
            self.assertFalse(priority.live(db))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertEqual(self.collected(), [[], []])

    def test_missed_scoped_stop_releases_only_the_finished_request(self):
        _, b = self.projects
        old, fresh = self.turns[:2]
        self.add_turn(b, old, submit=True)
        self.finish(old)
        config = self.configs[1]
        with learning.connection(config) as db:
            guarded = registry.Inspection(db, lambda: True)
            self.assertTrue(priority.live(db))
            self.assertFalse(priority.live(guarded, config=config))
            self.assertTrue(priority.live(db))  # A peer must not mutate the source.
            terminal.ended(guarded, config, retire=True)
            self.assertFalse(priority.live(db))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.add_turn(b, fresh, submit=True)
        self.hook(self.event(b, turn=old, name='Stop'))
        with learning.connection(config) as db:
            self.assertTrue(priority.live(db))
        self.finish(fresh)
        with learning.connection(config) as db:
            self.assertFalse(priority.live(registry.Inspection(db, lambda: True), config=config))

    def test_delayed_scan_uses_each_turns_workspace_after_a_move_and_return(self):
        a, b = self.projects
        first, moved, returned = self.turns
        for project, turn in ((a, first), (b, moved), (a, returned)):
            self.add_turn(project, turn)
            self.finish(turn)
        for project in (b, a, b, a):
            desktop.reconcile(str(project), self.event(project))
        self.assertEqual(self.collected(), [[first, returned], [moved]])

    def test_receipt_from_an_older_install_never_copies_captured_turns_into_a_second_workspace(self):
        a, b = self.projects
        old, fresh = self.turns[:2]
        # Older hooks could keep A's root when a thread moved to B.
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': [old]})
        for turn in (old, fresh):
            self.add_turn(b, turn)
            self.finish(turn)
        preview = recover(b, self.path, self.session, [old, fresh])
        self.assertEqual((preview['eligible'], preview['missing']), (1, 1))
        with self.assertRaisesRegex(ValueError, 'Not all selected'):
            recover(b, self.path, self.session, [old], save=True)
        report = desktop.reconcile(str(b), self.event(b))
        self.assertEqual(report['skip_reasons'], {'already_captured': 1})
        self.assertEqual(self.collected(), [[], [fresh]])

    def test_moving_back_to_opening_directory_does_not_inherit_the_wrong_root(self):
        a, b = self.projects
        prior, current = self.turns[:2]
        capture.write_state(self.state, {'learning_root': str(b), 'prompt_turns': [prior]})
        self.add_turn(a, current, submit=True)
        self.hook(self.event(a, turn=current, name='Stop'))
        self.finish(current)
        self.assertEqual(self.collected(), [[current], []])

    def test_live_stop_uses_native_workspace_after_a_move(self):
        a, b = self.projects
        first, moved, returned = self.turns
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
        for project, turn in ((a, first), (b, moved), (a, returned)):
            self.add_turn(project, turn, submit=project == b)
            self.hook(self.event(project, turn=turn, name='Stop'))
            self.finish(turn)
        self.assertEqual(self.collected(), [[first, returned], [moved]])
        with learning.connection(self.configs[1]) as db:
            self.assertEqual(tuple(db.execute('SELECT prompt,answer FROM observed_turns').fetchone()),
                             ('Check the plan.', 'Plan checked.'))
            start, end = db.execute('SELECT started_at_ms,finished_at_ms FROM outcome_attempts').fetchone()
            self.assertEqual((start, end), (int(self.stamp.timestamp()) * 1000, None))

    def test_voice_origin_recovers_only_a_verified_composer_turn(self):
        a, b = self.projects
        first, moved, returned = self.turns
        self.add_header('voice')
        self.add_turn(a, first, submit=True)
        self.hook(self.event(a, turn=first, name='Stop'))
        self.assertEqual(self.collected(), [[first], []])
        self.finish(first)
        for project, turn in ((b, moved), (a, returned)):
            self.add_turn(project, turn)
            self.finish(turn)
            desktop.reconcile(str(project), self.event(project))
        self.assertEqual(self.collected(), [[first, returned], [moved]])

    def test_scoped_live_and_delayed_reject_ambiguous_audio_generated_and_foreign_input(self):
        _, b = self.projects
        self.add_header('voice')
        cases = (
            ('non_composer_input', {'trigger': 'voice'}),
            ('prompt_provenance_unverified', {'metadata': False}),
            ('turn_identity_unverified', {'root': self.turns[0]}),
            ('generated_input', {'text': 'This is an app-generated request for a suggested next user message. '
                                         'The user did not write this message.\n\n'
                                         'Your suggestion will appear in the user’s empty message composer.\n\n'
                                         'Predict the single message this user is most likely to type next.'}),
        )
        for i, (reason, options) in enumerate(cases, start=201):
            with self.subTest(reason=reason):
                turn = str(UUID(int=i))
                self.add_turn(b, turn, **options)
                details = {}
                self.assertFalse(desktop.recover_stop(str(b), self.event(b, turn=turn, name='Stop'), details=details))
                self.assertEqual(details, {'reason': reason})
                self.finish(turn)
                result = desktop.reconcile(str(b), self.event(b))
                self.assertEqual(result['skip_reasons'], {reason: 1})
        self.assertEqual(self.collected(), [[], []])

    def test_delayed_recovery_preserves_native_times_and_current_approval(self):
        a, b = self.projects
        before, eligible, denied = self.turns
        stamp = self.stamp
        self.stamp -= timedelta(days=1)
        self.add_turn(b, before)
        self.finish(before)
        self.stamp = stamp
        self.add_turn(b, eligible)
        self.stamp += timedelta(seconds=3)
        self.finish(eligible)
        result = desktop.reconcile(str(b), self.event(b))
        self.assertEqual((result['recovered'], result['skip_reasons']), (1, {'before_approval': 1}))
        with learning.connection(self.configs[1]) as db:
            start, end = db.execute('SELECT started_at_ms,finished_at_ms FROM outcome_attempts').fetchone()
            self.assertEqual((start, end), (int(stamp.timestamp()) * 1000, int(self.stamp.timestamp()) * 1000))
        self.add_turn(b, denied)
        settings = b / learning.CONFIG
        settings.write_text(json.dumps({**json.loads(settings.read_text()), 'enabled': False}))
        self.hook(self.event(b, turn=denied, name='Stop'))
        self.finish(denied)
        self.assertEqual(desktop.reconcile(str(b), self.event(b)), {'status': 'policy_inactive'})
        self.assertEqual(desktop.reconcile(str(a), self.event(a))['recovered'], 0)
        self.assertEqual(self.collected(), [[], [eligible]])

    def test_incomplete_native_source_cannot_route_a_move_to_the_previous_workspace(self):
        a, b = self.projects
        first, moved, returned = self.turns
        state = {'learning_root': str(a), 'prompt_turns': [first]}
        capture.write_state(self.state, state)
        self.path.write_text('{"type":"session_meta"')
        with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            for path in (None, str(self.path)):
                for name in ('UserPromptSubmit', 'Stop'):
                    event = self.event(b, turn=moved, name=name)
                    self.hook({**event, 'transcript_path': path, 'prompt': 'Unverified hook text.'})
        self.assertEqual(capture.read_state(self.state), state)
        self.assertEqual(self.collected(), [[], []])
        nested = a / 'nested'
        nested.mkdir()
        event = self.event(nested, turn=returned, name='UserPromptSubmit')
        with mock.patch.object(capture, 'inventory', return_value={'root': str(a), 'versions': [], 'automation': True}):
            self.hook({**event, 'transcript_path': None, 'prompt': 'There is a nested workspace.'})
        with learning.connection(self.configs[0]) as db:
            self.assertEqual(list(map(tuple, db.execute('SELECT turn,role FROM messages'))), [(returned, 'user')])
