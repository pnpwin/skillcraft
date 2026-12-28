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

    def add_header(self, source='user', **fields):
        self.path.unlink(missing_ok=True)
        self.add('session_meta', id=self.session, cwd=str(fields.pop('cwd', self.projects[0])), source='vscode',
                 originator='Codex Desktop', thread_source=source, model_provider='fixture', **fields)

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

    def add_turn(self, project, turn, *, trigger='composer', metadata=True, root=None, submit=False,
                 text='Check the plan.', source='user.text'):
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
        provenance = {'internal_chat_message_metadata_passthrough': {'turn_id': turn, 'content_item_kinds': [source]}}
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

    def hook(self, event, *, missing_receipt=False):
        def run(python, script, project, args, stage, timeout, *, payload, receipt):
            nonlocal missing_receipt
            if missing_receipt:
                self.assertEqual(stage, 'reconcile')
                missing_receipt = False
                return None
            with mock.patch.object(learning.sys, 'stdin', io.StringIO(json.dumps(payload))):
                with mock.patch.object(learning.sys, 'stdout', io.StringIO()) as output, \
                        mock.patch.dict(os.environ, {'SKILLCRAFT_CAPTURE_RECEIPT': '2'}):
                    self.assertEqual(learning.main(args), 0)
            return json.loads(output.getvalue())

        with mock.patch.object(capture, 'run_capture', side_effect=run):
            self.assertEqual(capture.capture(event), 0)
        self.assertFalse(missing_receipt)

    def collected(self):
        collected = []
        for config in self.configs:
            with learning.connection(config) as db:
                collected.append([row[0] for row in db.execute('SELECT turn FROM observed_turns ORDER BY turn')])
        return collected

    def test_missing_submit_receipt_holds_the_matching_provider_until_stop(self):
        from scripts import learning_dispatch, learning_scheduler

        a, b = self.projects
        x, y = self.turns[:2]
        for config in self.configs:
            learning_scheduler.register(config)
        self.add_header('voice')
        self.add_turn(b, y)
        event = {**self.event(b, turn=y, name='UserPromptSubmit'), 'prompt': 'Private hook text.'}
        provider = timing._tag('provider', 'fixture')
        with learning.connection(self.configs[0]) as worker_db, learning.connection(self.configs[1]) as busy:
            worker = learning_dispatch.Worker(self.configs[0], worker_db)
            busy.execute('BEGIN IMMEDIATE')
            self.hook(event, missing_receipt=True)
            # Background Learning sets INTERNAL after opening the worker.
            with mock.patch.dict(os.environ, {learning.INTERNAL: '1'}):
                self.assertEqual(worker.demand(provider), 'foreground_active')
                self.assertIsNone(worker.demand(timing._tag('provider', 'independent')))
                send = mock.Mock()
                with self.assertRaises(BrokenPipeError):
                    worker.grant(send, route=provider, alive=lambda: False)
                send.assert_not_called()
            self.assertFalse(priority.live(worker_db))
            self.assertFalse(priority.live(busy))
            busy.rollback()
            self.assertEqual(worker.demand(provider), 'foreground_active')
        self.assertEqual(self.collected(), [[], []])
        self.assertNotIn('Private hook text.', json.dumps(registry.read()))
        self.hook(self.event(b, turn=x, name='Stop'))
        self.assertEqual(priority.foreground(dry_run=True), {provider})
        self.hook(self.event(b, turn=y, name='Stop'))
        self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], [y]])

    def test_missing_submit_receipt_expires_on_terminal_without_stop(self):
        from scripts import learning_scheduler

        a, b = self.projects
        x, y = self.turns[:2]
        learning_scheduler.register(self.configs[1])
        self.add_turn(b, x)
        event = self.event(b, turn=x, name='UserPromptSubmit')
        self.hook(event, missing_receipt=True)
        self.hook(event, missing_receipt=True)
        self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
        self.finish(x)
        before = registry.read()
        self.assertFalse(priority.foreground(dry_run=True))
        self.assertEqual(registry.read(), before)
        self.hook(event, missing_receipt=True)
        self.assertFalse(priority.foreground())
        self.add_turn(a, y)
        self.hook(self.event(b, turn=y, name='UserPromptSubmit'), missing_receipt=True)
        self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], []])

    def test_pending_voice_signal_obeys_scope_expiry_and_approval(self):
        from scripts import learning_scheduler

        _, b = self.projects
        turn = self.turns[0]
        self.add_header('voice')
        self.add_turn(b, turn, trigger='voice')
        event = self.event(b, turn=turn, name='UserPromptSubmit')
        config = self.configs[1]
        learning_scheduler.register(config)
        with mock.patch.object(learning, 'selected_skills', side_effect=AssertionError('unexpected inventory')):
            self.hook(event, missing_receipt=True)
        self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
        self.assertEqual(self.collected(), [[], []])
        record = registry.read()[registry.key(registry.scope(config))]
        self.assertNotIn(turn, json.dumps(learning_scheduler._public(record)))
        self.assertNotIn('fixture', json.dumps(record['codex_pending']))
        with mock.patch.object(terminal.clock, 'boot_id', return_value=None), \
                mock.patch.object(terminal.time, 'time', return_value=terminal.time.time() + priority.MAX_OPEN_SECONDS), \
                mock.patch.object(terminal, '_probe', side_effect=AssertionError('expired hint')):
            self.assertFalse(priority.foreground())
        marker = config['state'] / 'enabled'
        renewed = marker.stat().st_mtime + 10
        os.utime(marker, (renewed, renewed))
        with mock.patch.object(terminal, '_probe', side_effect=AssertionError('old grant')):
            self.assertFalse(priority.foreground())
        self.hook(event, missing_receipt=True)
        self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], []])

    def test_missing_receipt_on_desktop_return_cannot_record_the_hook_prompt(self):
        from scripts import learning_scheduler

        a, b = self.projects
        x, y = self.turns[:2]
        learning_scheduler.register(self.configs[0])
        self.add_turn(b, x)
        self.finish(x)
        self.add_turn(a, y, metadata=False)
        event = self.event(a, turn=y, name='UserPromptSubmit')
        with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            self.hook({**event, 'prompt': 'Unverified hook.'}, missing_receipt=True)
        self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
        self.hook(self.event(a, turn=y, name='Stop'))
        self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], []])

    def test_busy_submit_reserves_without_waiting_for_the_sqlite_writer(self):
        from scripts import learning_scheduler

        _, b = self.projects
        turn = self.turns[1]
        config = self.configs[1]
        learning_scheduler.register(config)
        # An initialized cursor allows reads while a writer holds the journal.
        desktop.reconcile(str(b), self.event(b))
        self.add_turn(b, turn)
        with learning.connection(config) as busy:
            busy.execute('BEGIN IMMEDIATE')
            # Bound a regression without relying on process startup timings.
            original = learning.sqlite3.connect

            def connect(path, **kwargs):
                self.assertEqual(kwargs.get('timeout'), 0)
                return original(path, **kwargs)

            with mock.patch.object(learning.sqlite3, 'connect', side_effect=connect), \
                    mock.patch.object(desktop, '_scan', side_effect=AssertionError('busy writer before scan')):
                self.hook(self.event(b, turn=turn, name='UserPromptSubmit'))
            self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
        self.assertEqual(self.collected(), [[], []])
        self.hook(self.event(b, turn=turn, name='Stop'))
        self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], [turn]])

    def _scoped_retirement(self, reason):
        from scripts import learning_scheduler

        _, b = self.projects
        x, y = self.turns[:2]
        for config in self.configs:
            learning_scheduler.register(config)
        path = registry.directory() / 'registry.json'
        with (mock.patch.object(terminal.clock, 'boot_id', return_value='1' * 64) as boot,
              mock.patch.object(terminal.clock, 'now_ms', return_value=1000) as tick,
              mock.patch.object(terminal.time, 'time', return_value=int(self.stamp.timestamp()))):
            self.add_turn(b, x, submit=True)
            self.assertTrue(priority.foreground())
            before = path.read_bytes()
            if reason == 'reboot':
                boot.return_value = '2' * 64
            else:
                tick.return_value += priority.MAX_OPEN_SECONDS * 1000
            self.assertFalse(priority.foreground(dry_run=True))
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(priority.foreground())
            records = registry.read()
            self.assertEqual(len(records), 2)
            self.assertTrue(all(k.isdecimal() for row in records.values() for k in row.get('legacy_prompts', {})))
            boot.return_value = None
            self.assertFalse(priority.foreground())
            self.add_turn(b, y, submit=True)
            self.assertTrue(priority.foreground())
            self.hook(self.event(b, turn=y, name='Stop'))
            self.assertFalse(priority.foreground())
            self.hook(self.event(b, turn=x, name='Stop'))
            self.assertFalse(priority.foreground())
            self.assertFalse(any(row.get('codex_retired') for row in registry.read().values()))

    def test_scoped_reboot_keeps_the_registry_readable(self):
        self._scoped_retirement('reboot')

    def test_scoped_expiry_keeps_the_registry_readable(self):
        self._scoped_retirement('expiry')

    def test_previous_scoped_digest_is_recovered_only_on_a_real_check(self):
        from scripts import learning_scheduler

        _, b = self.projects
        x = self.turns[0]
        learning_scheduler.register(self.configs[1])
        self.add_turn(b, x, submit=True)
        self.assertTrue(priority.foreground())
        digest = capture.hashlib.sha256(str((self.session, x)).encode()).hexdigest()
        key = registry.key(registry.scope(self.configs[1]))
        with registry.edit() as records:
            records[key]['legacy_prompts'] = {digest: 0}
        path = registry.directory() / 'registry.json'
        before = path.read_bytes()
        with mock.patch.object(terminal.clock, 'boot_id', return_value=None):
            self.assertFalse(priority.foreground(dry_run=True))
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(priority.foreground())
        restored = registry.read()[key]
        self.assertEqual(restored.get('legacy_prompts', {}), {})
        self.assertEqual(restored['codex_retired'], [digest])

    def test_scoped_reboot_marker_outlives_a_peers_terminal_observation(self):
        _, b = self.projects
        x = self.turns[0]
        with mock.patch.object(terminal.clock, 'boot_id', return_value='1' * 64) as boot:
            self.add_turn(b, x, submit=True)
            self.assertTrue(priority.foreground())
            boot.return_value = '2' * 64
            self.assertFalse(priority.foreground())
            boot.return_value = None
            self.finish(x)
            self.assertFalse(priority.foreground())
            # A peer saw the end but did not delete the owner's SQLite row.
            self.path.rename(self.path.with_suffix('.archived'))
            self.assertFalse(priority.foreground())

    def test_scoped_expiry_with_an_already_visible_terminal_stays_retired(self):
        _, b = self.projects
        x = self.turns[0]
        with (mock.patch.object(terminal.clock, 'boot_id', return_value='1' * 64) as boot,
              mock.patch.object(terminal.clock, 'now_ms', return_value=1000) as tick,
              mock.patch.object(terminal.time, 'time', return_value=int(self.stamp.timestamp()))):
            self.add_turn(b, x, submit=True)
            self.assertTrue(priority.foreground())
            self.finish(x)
            tick.return_value += priority.MAX_OPEN_SECONDS * 1000
            self.assertFalse(priority.foreground())
            self.path.rename(self.path.with_suffix('.archived'))
            boot.return_value = None
            self.assertFalse(priority.foreground())

    def test_scoped_marker_write_failure_does_not_change_observed_demand(self):
        _, b = self.projects
        x = self.turns[0]
        self.add_turn(b, x, submit=True)
        self.assertTrue(priority.foreground())
        self.finish(x)
        with mock.patch.object(registry, 'edit', side_effect=PermissionError('read only')):
            self.assertFalse(priority.foreground())
        self.assertFalse(priority.foreground())
        self.path.rename(self.path.with_suffix('.archived'))
        self.assertFalse(priority.foreground())

    def test_concurrent_numeric_retirement_does_not_change_a_scoped_write_into_a_clock_update(self):
        key = registry.key(registry.scope(self.configs[1]))
        with registry.edit() as records:
            records[key]['legacy_prompts'] = {'9': 0}
        row = registry.read()[key]
        # This reader observed the numeric start before another writer retired it.
        previous = {'9': 1}
        with mock.patch.object(registry.tempfile, 'mkstemp', side_effect=PermissionError('read only')):
            self.assertFalse(priority._fallback_open(row, previous, {'9': 1, 'a' * 64: 0}, 2, False))
            with self.assertRaises(PermissionError):
                priority._fallback_open(row, previous, {'9': 1, '10': 2}, 2, False)
        self.assertEqual(registry.read()[key]['legacy_prompts'], {'9': 0})

    def test_inactive_project_cannot_keep_the_shared_registry_unreadable_for_older_clients(self):
        _, b = self.projects
        (b / learning.CONFIG).write_text('{"schema_version":1,"enabled":false}')
        key = registry.key(registry.scope(self.configs[1]))
        with registry.edit() as records:
            records[key]['legacy_prompts'] = {'a' * 64: 0, '9': 0}
        path = registry.directory() / 'registry.json'
        before = path.read_bytes()
        self.assertFalse(priority.foreground(dry_run=True))
        self.assertEqual(path.read_bytes(), before)
        with mock.patch.object(registry, 'edit', side_effect=PermissionError('read only')):
            self.assertFalse(priority.foreground())
            self.assertEqual(path.read_bytes(), before)
        self.assertFalse(priority.foreground())
        restored = registry.read()[key]
        self.assertEqual(restored['legacy_prompts'], {'9': 0})
        self.assertEqual(restored['codex_retired'], ['a' * 64])

    def test_scoped_retirement_does_not_allow_arbitrary_legacy_keys_or_values(self):
        from scripts import learning_scheduler

        learning_scheduler.register(self.configs[1])
        key = registry.key(registry.scope(self.configs[1]))
        row = registry.read()[key]
        for entry in ({'legacy_prompts': {'a' * 64: 1}}, {'legacy_prompts': {'a' * 64: False}},
                      {'legacy_prompts': {'g' * 64: 0}}, {'legacy_prompts': {'a' * 63: 0}},
                      {'codex_retired': 'a' * 64}, {'codex_retired': [None]}, {'codex_retired': ['g' * 64]}):
            with self.subTest(entry=entry):
                self.assertFalse(registry._valid_record(key, {**row, **entry}))

    def test_pending_signal_cannot_return_after_a_verified_end_or_reboot(self):
        from scripts import learning_scheduler

        _, b = self.projects
        x, y = self.turns[:2]
        learning_scheduler.register(self.configs[1])
        with mock.patch.object(terminal.clock, 'boot_id', return_value='1' * 64) as boot:
            self.add_turn(b, x)
            self.hook(self.event(b, turn=x, name='UserPromptSubmit'), missing_receipt=True)
            self.finish(x)
            self.assertFalse(priority.foreground())
            self.add('response_item', text='.' * 4096)
            with mock.patch.object(terminal, '_TAIL', 2048):
                self.assertFalse(priority.foreground())
            self.add_turn(b, y)
            self.hook(self.event(b, turn=y, name='UserPromptSubmit'), missing_receipt=True)
            self.assertTrue(priority.foreground())
            boot.return_value = '2' * 64
            self.assertFalse(priority.foreground())
            # The old callback arrives 30 minutes after its start, one
            # minute into this boot. It cannot become a wall-only hold.
            with (mock.patch.object(terminal.clock, 'now_ms', return_value=60_000),
                  mock.patch.object(terminal.time, 'time', return_value=self.stamp.timestamp() + 1800)):
                for missing in (True, False):
                    self.hook(self.event(b, turn=y, name='UserPromptSubmit'), missing_receipt=missing)
                    self.assertFalse(priority.foreground())
            boot.return_value = None
            self.assertFalse(priority.foreground())
            self.assertFalse(any(row.get('codex_pending') for row in registry.read().values()))

    def test_expired_signal_is_not_renewed_by_a_late_submit_or_used_after_a_wait(self):
        from scripts import learning_scheduler

        _, b = self.projects
        turn = self.turns[1]
        learning_scheduler.register(self.configs[1])
        self.add_turn(b, turn)
        entry = self.event(b, turn=turn, name='UserPromptSubmit')
        now = int(self.stamp.timestamp())
        with (mock.patch.object(terminal.clock, 'boot_id', return_value='1' * 64),
              mock.patch.object(terminal.clock, 'now_ms', return_value=1000) as tick,
              mock.patch.object(terminal.time, 'time', return_value=now) as wall):
            self.hook(entry, missing_receipt=True)
            self.assertTrue(priority.foreground())
            execute = registry.Inspection.execute

            def expire_during_receipt(db, sql, *args):
                cursor = execute(db, sql, *args)
                if "SELECT 1 FROM messages WHERE harness='codex'" in sql:
                    tick.return_value += priority.MAX_OPEN_SECONDS * 1000
                    wall.return_value += priority.MAX_OPEN_SECONDS
                return cursor

            with (self.subTest(stage='wait'), mock.patch.object(registry.Inspection, 'execute', expire_during_receipt),
                  mock.patch.object(terminal, '_probe', side_effect=AssertionError('expired during receipt lookup'))):
                self.assertFalse(priority.foreground())
            self.assertFalse(priority.foreground())
            with self.subTest(stage='redelivery'):
                self.hook(entry, missing_receipt=True)
                self.assertFalse(priority.foreground())
                self.assertFalse(any(row.get('codex_pending') for row in registry.read().values()))
                self.hook(entry)
                self.assertFalse(priority.foreground())

    def test_duplicate_waiting_for_registry_cannot_restart_the_lifetime(self):
        from scripts import learning_scheduler

        _, b = self.projects
        turn = self.turns[1]
        learning_scheduler.register(self.configs[1])
        self.add_turn(b, turn)
        entry = self.event(b, turn=turn, name='UserPromptSubmit')
        edit = registry.edit
        with (mock.patch.object(terminal.clock, 'boot_id', return_value='1' * 64),
              mock.patch.object(terminal.clock, 'now_ms', return_value=2000) as tick,
              mock.patch.object(terminal.time, 'time', return_value=int(self.stamp.timestamp())) as wall):
            self.hook(entry, missing_receipt=True)
            wall.return_value += priority.MAX_OPEN_SECONDS - 1
            tick.return_value += (priority.MAX_OPEN_SECONDS - 1) * 1000
            self.assertTrue(priority.foreground())

            def wait_for_registry(*args, **kwargs):
                wall.return_value += 1
                tick.return_value += 1000
                return edit(*args, **kwargs)

            with mock.patch.object(registry, 'edit', side_effect=wait_for_registry):
                self.hook(entry, missing_receipt=True)
            self.assertFalse(priority.foreground())
            self.assertFalse(any(row.get('codex_pending') for row in registry.read().values()))

    def _nested_start(self):
        nested = self.projects[1] / 'nested'
        nested.mkdir()
        turn = self.turns[0]
        self.add_turn(nested, turn, submit=True)
        self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
        return nested, turn

    def _retire_scoped(self):
        from scripts import learning_scheduler

        config = self.configs[1]
        with learning.connection(config) as db:
            guarded = learning_scheduler._inspection(db, config, registry.scope(config))
            return terminal.ended(guarded, config, retire=True)

    def test_scoped_workspace_withdrawal_closes_only_its_hold_without_a_terminal_read(self):
        nested, turn = self._nested_start()
        (nested / '.skillcraft').mkdir()
        (nested / learning.CONFIG).write_text('{"schema_version":1,"enabled":false}')
        before = registry.read()
        with (mock.patch.dict(os.environ, {learning.INTERNAL: '1'}),
              mock.patch.object(terminal, '_probe', side_effect=AssertionError('workspace opted out'))):
            self.assertFalse(priority.foreground(dry_run=True))
            self.assertEqual(registry.read(), before)
            self.assertFalse(priority.foreground())
            with learning.connection(self.configs[1]) as db:
                self.assertTrue(terminal.scoped_starts(db))  # A peer never edits the journal.
            self.assertEqual(self._retire_scoped(), {(self.session, turn)})
        with learning.connection(self.configs[1]) as db:
            self.assertFalse(terminal.scoped_starts(db))
        self.assertEqual(self.collected(), [[], []])

    def test_scoped_workspace_with_a_new_owner_does_not_authorize_the_old_reader(self):
        nested, turn = self._nested_start()
        self.enroll(nested)
        other = self.turns[1]
        self.add_turn(self.projects[1], other, submit=True)
        probe = terminal._probe

        def check(config, grant, session, candidate, *args, **kwargs):
            self.assertEqual(candidate, other)
            return probe(config, grant, session, candidate, *args, **kwargs)

        with mock.patch.object(terminal, '_probe', side_effect=check):
            self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
            self.assertEqual(self._retire_scoped(), {(self.session, turn)})
        self.finish(other)
        self.assertFalse(priority.foreground())
        self.assertEqual(self._retire_scoped(), {(self.session, other)})

    def test_temporary_scoped_policy_failure_defers_without_discarding_the_start(self):
        nested, turn = self._nested_start()
        original = learning.read_learning_config

        def temporary(path):
            if path == nested:
                raise PermissionError('workspace temporarily unavailable')
            return original(path)

        with (mock.patch.object(learning, 'read_learning_config', side_effect=temporary),
              mock.patch.object(terminal, '_probe', side_effect=AssertionError('workspace unavailable'))):
            self.assertIn(priority.UNAVAILABLE, priority.foreground())
            with self.assertRaises(registry.EnrollmentUnavailable):
                self._retire_scoped()
        with mock.patch.dict(os.environ, {learning.INTERNAL: '1'}):
            self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
            self.finish(turn)
            self.assertFalse(priority.foreground())
            self.assertEqual(self._retire_scoped(), {(self.session, turn)})

    def test_scoped_start_without_workspace_keeps_its_bounded_hold_but_cannot_read_the_rollout(self):
        nested, turn = self._nested_start()
        config = self.configs[1]
        self.finish(turn)
        for previous in (terminal._approval(config), 'invalid'):
            with self.subTest(previous=previous), learning.connection(config) as db:
                db.execute('UPDATE codex_scoped_starts SET approval=?', (previous,))
                db.commit()
                with mock.patch.object(terminal, '_probe', side_effect=AssertionError('unbound workspace')):
                    self.assertTrue(priority.foreground())
                    self.assertFalse(self._retire_scoped())
        self.hook(self.event(nested, turn=turn, name='Stop'))
        self.assertFalse(priority.foreground())

    def test_scoped_policy_is_checked_after_the_journal_lookup(self):
        nested, turn = self._nested_start()
        (nested / '.skillcraft').mkdir()
        policy = nested / learning.CONFIG
        execute = registry.Inspection.execute

        def withdraw(db, sql, *args):
            cursor = execute(db, sql, *args)
            if 'approval FROM codex_scoped_starts' in sql:
                policy.write_text('{"schema_version":1,"enabled":false}')
            return cursor

        with (mock.patch.object(registry.Inspection, 'execute', withdraw),
              mock.patch.object(terminal, '_probe', side_effect=AssertionError('stale grant'))):
            self.assertFalse(priority.foreground())
            self.assertTrue(policy.exists())
            policy.unlink()
            self.assertEqual(self._retire_scoped(), {(self.session, turn)})
            self.assertTrue(policy.exists())

    def test_scoped_cursor_cannot_advance_after_withdrawal_while_waiting_for_the_owner_lock(self):
        from scripts import learning_scheduler

        nested, _ = self._nested_start()
        (nested / '.skillcraft').mkdir()
        policy = nested / learning.CONFIG
        for _ in range(6):
            self.add('response_item', type='other', text='.' * 240)

        def withdraw(sql):
            if sql.startswith('BEGIN EXCLUSIVE'):
                policy.write_text('{"schema_version":1,"enabled":false}')

        config = self.configs[1]
        with learning.connection(config) as db, mock.patch.object(terminal, '_TAIL', 256):
            cursor = 'SELECT position,token FROM codex_scoped_starts'
            before = tuple(db.execute(cursor).fetchone())
            db.set_trace_callback(withdraw)
            guarded = learning_scheduler._inspection(db, config, registry.scope(config))
            terminal.ended(guarded, config, retire=True)
            self.assertTrue(policy.exists())
            self.assertEqual(tuple(db.execute(cursor).fetchone()), before)

    def test_unavailable_scoped_directory_never_falls_back_to_parent_approval(self):
        nested, _ = self._nested_start()
        nested.rename(nested.with_name('offline'))
        with mock.patch.object(terminal, '_probe', side_effect=AssertionError('missing workspace')):
            self.assertFalse(priority.foreground(dry_run=True))
            self.assertFalse(priority.foreground())
            self._retire_scoped()

    def test_incomplete_nested_policy_cannot_revoke_an_active_hold(self):
        nested, _ = self._nested_start()
        (nested / '.skillcraft').mkdir()
        policy = nested / learning.CONFIG
        before = registry.read()
        for contents in (b'{"schema_version":', b'\xf0\x9f'):
            policy.write_bytes(contents)
            with self.subTest(contents=contents), mock.patch.object(
                    terminal, '_probe', side_effect=AssertionError('policy update incomplete')):
                self.assertIn(priority.UNAVAILABLE, priority.foreground())
                self.assertEqual(registry.read(), before)
                with self.assertRaises(registry.EnrollmentUnavailable):
                    self._retire_scoped()
            policy.unlink()
            self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})

    def test_nested_policy_is_checked_after_the_parent_approval_wait(self):
        nested, turn = self._nested_start()
        (nested / '.skillcraft').mkdir()
        policy = nested / learning.CONFIG
        config = self.configs[1]
        approval = terminal._approval
        parents = []

        def withdraw(current):
            if current is config:
                parents.append(True)
                if len(parents) == 2:
                    policy.write_text('{"schema_version":1,"enabled":false}')
            return approval(current)

        with (learning.connection(config) as db, mock.patch.object(terminal, '_approval', side_effect=withdraw),
              mock.patch.object(terminal, '_probe', side_effect=AssertionError('stale after parent lookup'))):
            self.assertEqual(terminal.ended(registry.Inspection(db, lambda: True), config), {(self.session, turn)})
            self.assertTrue(policy.exists())

    def test_pending_signal_checks_the_inherited_workspace_before_reading_the_terminal(self):
        from scripts import learning_scheduler

        nested = self.projects[1] / 'nested'
        nested.mkdir()
        turn = self.turns[0]
        learning_scheduler.register(self.configs[1])
        self.add_turn(nested, turn)
        self.hook(self.event(nested, turn=turn, name='UserPromptSubmit'), missing_receipt=True)
        self.assertTrue(priority.foreground())
        original = learning.read_learning_config

        def temporary(path):
            if path == nested:
                raise PermissionError('workspace temporarily unavailable')
            return original(path)

        with mock.patch.object(learning, 'read_learning_config', side_effect=temporary):
            self.assertIn(priority.UNAVAILABLE, priority.foreground())
        self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
        (nested / '.skillcraft').mkdir()
        (nested / learning.CONFIG).write_text(json.dumps({'schema_version': 1, 'enabled': False}))
        with mock.patch.object(terminal, '_probe', side_effect=AssertionError('workspace opted out')):
            self.assertFalse(priority.foreground(dry_run=True))
            self.assertFalse(priority.foreground())

    def test_pending_signal_rechecks_after_waits_and_never_grants_new_capture(self):
        from scripts import learning_scheduler

        nested = self.projects[1] / 'nested'
        nested.mkdir()
        turn = self.turns[0]
        learning_scheduler.register(self.configs[1])
        self.add_turn(nested, turn)
        entry = self.event(nested, turn=turn, name='UserPromptSubmit')
        config = desktop._policy(str(nested), self.profile, live=True)
        (nested / '.skillcraft').mkdir()
        policy = nested / learning.CONFIG
        opt_out = json.dumps({'schema_version': 1, 'enabled': False})
        policy.write_text(opt_out)
        with mock.patch.object(terminal, 'reference', side_effect=AssertionError('stale callback')):
            terminal.pending_activity(config, entry, 'fixture')
            with learning.connection(config) as db:
                terminal.scoped_activity(db, config, entry, 'fixture')
        policy.unlink()
        self.hook(entry, missing_receipt=True)
        self.assertTrue(priority.foreground())

        execute = registry.Inspection.execute

        def finish_receipt_check(db, sql, *args):
            cursor = execute(db, sql, *args)
            if "SELECT 1 FROM messages WHERE harness='codex'" in sql:
                policy.write_text(opt_out)
            return cursor

        with (mock.patch.object(registry.Inspection, 'execute', finish_receipt_check),
              mock.patch.object(terminal, '_probe', side_effect=AssertionError('withdrawn during receipt lookup'))):
            self.assertFalse(priority.foreground(dry_run=True))
            self.assertTrue(policy.exists())
        policy.unlink()

        def change_during_probe(*args, **kwargs):
            policy.write_text(opt_out)
            return None

        with mock.patch.object(terminal, '_probe', side_effect=change_during_probe):
            self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], []])

    def test_tick_reads_pending_holds_at_admission_and_cleanup_is_optional(self):
        from scripts import learning_scheduler as scheduler

        _, b = self.projects
        turn = self.turns[1]
        for config in self.configs:
            scheduler.register(config)
        earlier = registry.read()
        self.add_turn(b, turn)
        self.hook(self.event(b, turn=turn, name='UserPromptSubmit'), missing_receipt=True)
        demands = []

        def inspect(*args, active, **kwargs):
            demands.append(active()[0])
            return {'reason': 'idle'}

        with mock.patch.object(scheduler, '_tick_scope', side_effect=inspect):
            scheduler._tick(earlier, dry_run=True)
        self.assertIn({timing._tag('provider', 'fixture')}, demands)
        self.finish(turn)
        with mock.patch.object(registry, 'edit', side_effect=PermissionError('read only')):
            self.assertEqual(priority.foreground(), set())
        self.assertFalse(priority.foreground())
        self.assertFalse(any(row.get('codex_pending') for row in registry.read().values()))

    def test_scoped_turn_is_visible_to_a_peer_during_the_scan(self):
        from scripts import learning_scheduler

        _, b = self.projects
        turn = self.turns[1]
        config = self.configs[1]
        learning_scheduler.register(config)
        self.add_turn(b, turn)
        scan = desktop._scan
        with learning.connection(config) as writer:
            def capture_while_busy(*args, **kwargs):
                writer.execute('BEGIN IMMEDIATE')
                self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
                return scan(*args, **kwargs)

            with mock.patch.object(desktop, '_scan', side_effect=capture_while_busy):
                self.hook(self.event(b, turn=turn, name='UserPromptSubmit'))
            writer.rollback()
        self.hook(self.event(b, turn=turn, name='Stop'))
        self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], [turn]])

    def test_tick_notices_a_submit_and_terminal_between_ready_scopes(self):
        from scripts import learning_scheduler as scheduler

        _, b = self.projects
        for config in [*self.configs, self.enroll(self.home / 'project-c')]:
            scheduler.register(config)

        def inspect(*args, active, **kwargs):
            demands.append(active()[0])
            if len(demands) == 1:
                self.hook(self.event(b, turn=turn, name='UserPromptSubmit'), missing_receipt=missing)
            elif len(demands) == 2:
                self.finish(turn)
            return {'reason': 'idle'}

        for turn, missing in zip(self.turns[:2], (False, True)):
            self.add_turn(b, turn)
            demands = []
            with (self.subTest(missing=missing), mock.patch.object(scheduler, '_tick_scope', side_effect=inspect),
                  mock.patch.object(priority, 'live', wraps=priority.live) as live,
                  mock.patch.object(scheduler, '_demand', wraps=scheduler._demand) as readings):
                scheduler._tick(registry.read(), dry_run=True)
                self.assertEqual(demands, [set(), {timing._tag('provider', 'fixture')}, set()])
                self.assertEqual(readings.call_count, 1)
                states = [call.kwargs['record']['state'] for call in live.call_args_list]
                self.assertEqual(states.count(str(self.configs[0]['state'])), 1)
                self.assertEqual(states.count(str(self.configs[1]['state'])), 3)

    def test_direct_stop_releases_a_duplicate_busy_submit_in_either_order(self):
        from scripts import learning_scheduler as scheduler

        a, _ = self.projects
        config = self.configs[0]
        scheduler.register(config)
        inventory = {'root': str(a), 'versions': [], 'automation': True}
        for turn, busy_first in zip(self.turns[:2], (False, True)):
            self.add_turn(a, turn)
            event = {**self.event(a, turn=turn, name='UserPromptSubmit'), 'prompt': 'Check the plan.'}
            with (self.subTest(busy_first=busy_first), mock.patch.object(capture, 'inventory', return_value=inventory),
                  mock.patch.object(learning, 'wake'), mock.patch.object(scheduler, 'arm')):
                if not busy_first:
                    self.hook(event)
                with learning.connection(config) as db:
                    db.execute('BEGIN IMMEDIATE')
                    self.hook(event)
                    db.rollback()
                if busy_first:
                    self.hook(event)
                self.assertTrue(any(row.get('codex_pending') for row in registry.read().values()))
                self.assertTrue(priority.foreground())
                self.hook(self.event(a, turn=turn, name='Stop'))
                self.assertFalse(priority.foreground())
                self.assertFalse(any(row.get('codex_pending') for row in registry.read().values()))
        self.assertEqual(self.collected(), [self.turns[:2], []])

    def test_lost_stop_receipt_retires_the_hold_without_a_terminal(self):
        from scripts import learning_scheduler as scheduler

        _, b = self.projects
        turn = self.turns[1]
        scheduler.register(self.configs[1])
        self.add_turn(b, turn)
        self.hook(self.event(b, turn=turn, name='UserPromptSubmit'), missing_receipt=True)
        self.assertEqual(priority.foreground(), {timing._tag('provider', 'fixture')})
        self.hook(self.event(b, turn=turn, name='Stop'), missing_receipt=True)
        self.assertFalse(priority.foreground())
        self.assertEqual(self.collected(), [[], [turn]])

    def test_stop_waits_for_a_transient_registry_write_without_needing_a_terminal(self):
        from contextlib import contextmanager
        from scripts import learning_scheduler as scheduler

        _, b = self.projects
        turn = self.turns[1]
        scheduler.register(self.configs[1])
        self.add_turn(b, turn)
        self.hook(self.event(b, turn=turn, name='UserPromptSubmit'), missing_receipt=True)
        original = registry.lock

        @contextmanager
        def contended(name, *, create=False, blocking=False):
            if name == 'registry.lock' and not blocking:
                yield False
                return
            with original(name, create=create, blocking=blocking) as acquired:
                yield acquired

        with mock.patch.object(registry, 'lock', contended):
            self.hook(self.event(b, turn=turn, name='Stop'))
        self.assertFalse(priority.foreground())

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

    def test_higher_precision_start_preceding_approval_cannot_be_rounded_up(self):
        turn = self.turns[0]
        data = dict(started_at=100.25, turn_id=turn, root_turn_id=turn, turn_attribution={
            'turn_id': turn, 'turn_trigger': 'composer', 'root_turn_id': turn})
        row = dict(timestamp='1970-01-01T00:01:40.750Z')
        for started, reason in ((100, 'timestamps_unverified'), (100.25, 'before_approval')):
            with self.subTest(started=started):
                result = desktop._start_details(row, dict(data, started_at=started), 100.5, self.session, turn, strict=True)
                self.assertEqual(result, (None, reason))
        self.assertEqual(desktop._start_details(row, data, 100.2, self.session, turn, strict=True), (100250, None))

    def test_large_valid_voice_header_uses_verified_text_even_without_previous_state(self):
        a = self.projects[0]
        self.add_header('voice', padding='x' * 70000)
        with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            self.add_turn(a, self.turns[0], submit=True, trigger='voice')
        self.assertEqual(self.collected(), [[], []])

    def test_no_text_scope_still_reserves_foreground_without_recording_the_request(self):
        _, b = self.projects
        turn = self.turns[0]
        path = b / learning.CONFIG
        path.write_text(json.dumps({**json.loads(path.read_text()), 'exclude': ['private']}))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(b)]), 0)
        config = learning.config_for(str(b))
        self.assertTrue(config['excluded_skills'])
        self.add_turn(b, turn, submit=True)
        with learning.connection(config) as db:
            self.assertTrue(priority.live(db))
        self.hook(self.event(b, turn=turn, name='Stop'))
        self.finish(turn)
        self.assertEqual(desktop.reconcile(str(b), self.event(b))['status'], 'policy_inactive')
        with learning.connection(config) as db:
            self.assertFalse(priority.live(db))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    def test_voice_metadata_after_return_is_never_an_explicit_typed_prompt(self):
        a, b = self.projects
        moved, returned = self.turns[:2]
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
        self.add_turn(b, moved)
        self.finish(moved)
        self.add_turn(a, returned, source='user.audio')
        self.finish(returned)
        report = desktop.reconcile(str(a), self.event(a))
        self.assertEqual(report['recovered'], 0)
        self.assertEqual(report['skip_reasons']['prompt_provenance_unverified'], 1)
        self.assertEqual(self.collected(), [[], []])

    def test_return_after_foreign_turn_uses_strict_recovery_across_callbacks(self):
        a, b = self.projects
        moved, ambiguous, valid = self.turns
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
        self.add_turn(b, moved)
        self.finish(moved)
        desktop.reconcile(str(a), self.event(a))
        with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            self.add_turn(a, ambiguous, metadata=False, submit=True)
            self.hook(self.event(a, turn=ambiguous, name='Stop'))
            self.finish(ambiguous)
            self.add_turn(a, valid, submit=True)
            with learning.connection(self.configs[0]) as db:
                self.assertTrue(priority.live(db))
                self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
            self.hook(self.event(a, turn=valid, name='Stop'))
            self.finish(valid)
            desktop.reconcile(str(a), self.event(a))
        self.assertEqual(self.collected(), [[valid], []])
        self.assertEqual(recover(a, self.path, self.session, [valid, ambiguous])['eligible'], 1)

    def test_live_return_is_immediate_when_first_callbacks_were_missing(self):
        a, b = self.projects
        moved, returned = self.turns[:2]
        self.add_turn(b, moved)
        self.finish(moved)
        self.assertFalse(self.state.exists())
        self.add_turn(a, returned, submit=True)
        self.hook(self.event(a, turn=returned, name='Stop'))
        self.assertEqual(self.collected(), [[returned], []])

    def test_pre_upgrade_checkpoint_cannot_hide_a_workspace_change(self):
        a, b = self.projects
        moved, returned = self.turns[:2]
        self.add_turn(b, moved)
        self.finish(moved)
        cfg = self.configs[0]
        with desktop._native_rollout(self.event(a), self.session, str(a), self.profile) as (_, position, source):
            old = capture.hashlib.sha256(
                f'{source}:{cfg["fingerprint"]}:{desktop._approval_stamp(cfg)}'.encode()).hexdigest()
        with learning.connection(cfg) as db:
            db.execute(desktop.CURSOR)
            db.execute('INSERT INTO codex_recovery_cursor VALUES(?,?,?,?)', (old, position, moved, '{}'))
        self.add_turn(a, returned, metadata=False)
        self.finish(returned)
        report = desktop.reconcile(str(a), self.event(a))
        self.assertEqual(report['recovered'], 0)
        self.assertEqual(report['skip_reasons']['prompt_provenance_unverified'], 1)

    def test_unfinished_scan_cannot_authorize_raw_submit_or_untyped_stop(self):
        a, b = self.projects
        moved, returned = self.turns[:2]
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
        self.add_turn(b, moved)
        self.finish(moved)
        with mock.patch.object(desktop, 'SCAN_SLICE_SECONDS', 0), \
                mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            self.add_turn(a, returned, submit=True, metadata=False)
            with learning.connection(self.configs[0]) as db:
                self.assertTrue(priority.live(db))
            self.hook(self.event(a, turn=returned, name='Stop'))
        self.finish(returned)
        desktop.reconcile(str(a), self.event(a))
        self.assertEqual(self.collected(), [[], []])
        with learning.connection(self.configs[0]) as db:
            self.assertFalse(priority.live(db))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    def test_return_under_exclusions_never_converts_recovery_to_direct_capture(self):
        a, b = self.projects
        path = a / learning.CONFIG
        path.write_text(json.dumps({**json.loads(path.read_text()), 'exclude': ['private']}))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(a)]), 0)
        config = learning.config_for(a)
        moved, returned = self.turns[:2]
        self.add_turn(b, moved)
        self.finish(moved)
        with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            self.add_turn(a, returned, submit=True, metadata=False)
            with learning.connection(config) as db:
                self.assertTrue(priority.live(db))
            self.hook(self.event(a, turn=returned, name='Stop'))
        with learning.connection(config) as db:
            self.assertFalse(priority.live(db))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    def test_legacy_pending_turn_cannot_override_a_move_without_a_readable_source(self):
        a, b = self.projects
        pending = self.turns[0]
        state = {'learning_root': str(a), 'pending_turn': pending, 'prompt_turns': [pending]}
        capture.write_state(self.state, state)
        with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            self.hook({**self.event(b, turn=pending, name='Stop'), 'transcript_path': None})
        self.assertEqual(capture.read_state(self.state), state)
        self.assertEqual(self.collected(), [[], []])

    def test_scan_timeout_cannot_enable_direct_capture_on_a_desktop_return(self):
        a, b = self.projects
        turn = self.turns[1]
        self.add_turn(b, self.turns[0])
        self.finish(self.turns[0])
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
        with mock.patch.object(capture, 'reconcile', return_value={'status': 'scan_pending'}), \
                mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            self.add_turn(a, turn, submit=True, metadata=False)
            self.hook(self.event(a, turn=turn, name='Stop'))
        self.assertEqual(self.collected(), [[], []])

    def test_bad_receipt_or_wrong_profile_cannot_authorize_raw_submit_after_return(self):
        a, b = self.projects
        moved, returned = self.turns[:2]
        self.add_turn(b, moved)
        self.finish(moved)
        event = self.event(a, turn=returned, name='UserPromptSubmit')
        with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
            with self.subTest(case='invalid receipt'):
                capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': 'invalid'})
                self.hook({**event, 'prompt': 'Invalid receipt.'})
            with self.subTest(case='different profile'):
                capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
                other = self.home / 'different-profile'
                other.mkdir()
                path = a / learning.CONFIG
                policy = json.loads(path.read_text())
                policy['automation']['harnesses']['codex']['codex_home'] = str(other)
                path.write_text(json.dumps(policy))
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(learning.main(['enable', str(a)]), 0)
                self.assertIsNone(desktop._policy(str(a), self.profile))
                self.hook({**event, 'prompt': 'Different profile.'})
        self.assertEqual(self.collected(), [[], []])

    def test_capture_only_session_keeps_direct_capture_only_before_move(self):
        self.check_live_session_without_codex_runner(automation=False)

    def test_other_runner_keeps_direct_capture_only_before_move(self):
        self.check_live_session_without_codex_runner(automation=True)

    def check_live_session_without_codex_runner(self, *, automation):
        a, b = self.projects
        initial, moved, returned = self.turns
        path = a / learning.CONFIG
        policy = json.loads(path.read_text())
        if automation:
            policy['automation']['harnesses'] = {'opencode': {'model': 'fixture/offline'}}
        else:
            del policy['automation']
        path.write_text(json.dumps(policy))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(a)]), 0)
        config = learning.config_for(a)
        self.assertIsNone(desktop._policy(str(a), self.profile))
        live = {'root': str(a), 'versions': [], 'automation': automation}
        with mock.patch.object(capture, 'inventory', return_value=live), mock.patch.object(learning, 'wake'), \
                mock.patch('scripts.learning_scheduler.arm'):
            self.add_turn(a, initial, submit=True)
            self.hook(self.event(a, turn=initial, name='Stop'))
            self.finish(initial)
            with learning.connection(config) as db:
                self.assertEqual([row[0] for row in db.execute('SELECT turn FROM messages')], [initial, initial])
            self.add_turn(b, moved)
            self.finish(moved)
            self.add_turn(a, returned, submit=True, metadata=False)
            self.hook(self.event(a, turn=returned, name='Stop'))
            self.finish(returned)
            self.assertEqual(desktop.reconcile(str(a), self.event(a)), {'status': 'policy_inactive'})
        with learning.connection(config) as db:
            self.assertEqual([row[0] for row in db.execute('SELECT turn FROM messages')], [initial, initial])

    def test_ordinary_composer_under_exclusions_can_still_use_direct_capture(self):
        a = self.projects[0]
        path = a / learning.CONFIG
        path.write_text(json.dumps({**json.loads(path.read_text()), 'exclude': ['private']}))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(a)]), 0)
        config = learning.config_for(a)
        event = self.event(a, turn=self.turns[0], name='UserPromptSubmit')
        with mock.patch.object(capture, 'inventory', return_value={'root': str(a), 'versions': [], 'automation': True}):
            self.hook({**event, 'prompt': 'Allowed live request.'})
        with learning.connection(config) as db:
            self.assertTrue(priority.live(db))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 1)

    def test_nested_directory_uses_its_own_policy_before_inheriting_a_project(self):
        a = self.projects[0]
        nested = a / 'nested'
        nested.mkdir()
        self.add_header(cwd=nested)
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
        event = self.event(nested, turn=self.turns[0], name='UserPromptSubmit')
        with mock.patch.object(capture, 'inventory', return_value={'root': str(a), 'versions': [], 'automation': True}):
            self.hook({**event, 'prompt': 'Allowed in a subdirectory.'})
        with learning.connection(self.configs[0]) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 1)
        (nested / '.skillcraft').mkdir()
        (nested / learning.CONFIG).write_text(json.dumps({'schema_version': 1, 'enabled': False}))
        for turn, path in zip(self.turns[1:], (str(self.path), None)):
            with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
                self.hook({**event, 'transcript_path': path, 'turn_id': turn, 'prompt': 'Child opted out.'})
        with learning.connection(self.configs[0]) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 1)

    def test_return_to_an_ordinary_subdirectory_still_requires_typed_provenance(self):
        a, b = self.projects
        nested = a / 'nested'
        nested.mkdir()
        moved, returned = self.turns[:2]
        for opening in (a, nested):
            with self.subTest(opening=opening):
                self.add_header(cwd=opening)
                capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
                self.add_turn(b, moved)
                self.finish(moved)
                with mock.patch.object(capture, 'inventory', side_effect=AssertionError('unexpected direct capture')):
                    self.add_turn(nested, returned, submit=True, metadata=False)
                    self.hook(self.event(nested, turn=returned, name='Stop'))
        self.assertEqual(self.collected(), [[], []])

    def test_live_subdirectory_keeps_foreground_and_verified_pairs_with_its_owner(self):
        a, b = self.projects
        nested = a / 'nested'
        nested.mkdir()
        first, moved, returned = self.turns
        capture.write_state(self.state, {'learning_root': str(a), 'prompt_turns': []})
        for turn in (first, returned):
            if turn == returned:
                self.add_turn(b, moved)
                self.finish(moved)
            self.add_turn(nested, turn, submit=True)
            with self.subTest(stage='foreground', turn=turn), learning.connection(self.configs[0]) as db:
                self.assertEqual(priority.live(db), {timing._tag('provider', 'fixture')})
            self.hook(self.event(nested, turn=turn, name='Stop'))
            self.finish(turn)
            with learning.connection(self.configs[0]) as db:
                self.assertFalse(priority.live(db))
        self.assertEqual(self.collected(), [[first, returned], []])
        self.assertEqual(desktop.reconcile(str(nested), self.event(nested)), {'status': 'policy_inactive'})

    def test_managed_nested_repository_is_a_separate_live_workspace(self):
        outer = self.home / 'managed'
        inner = outer / 'child'
        for project in (outer, inner):
            (project / '.git').mkdir(parents=True)
            learning.native_inventory(project, 'codex', 'offline', codex_home=self.profile)
        self.add_header(cwd=outer)
        capture.write_state(self.state, {'learning_root': str(outer), 'prompt_turns': []})
        turn = self.turns[0]

        def inventory(python, script, project, **kwargs):
            return learning.native_inventory(project, 'codex', 'offline', codex_home=self.profile)

        with mock.patch.object(capture, 'inventory', side_effect=inventory), mock.patch.object(learning, 'wake'), \
                mock.patch('scripts.learning_scheduler.arm'):
            self.add_turn(inner, turn, submit=True)
            self.hook(self.event(inner, turn=turn, name='Stop'))
        self.finish(turn)
        for project, expected in ((outer, 0), (inner, 2)):
            config = learning.config_for(project)
            self.assertTrue(config['managed_defaults'])
            with learning.connection(config) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], expected)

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
