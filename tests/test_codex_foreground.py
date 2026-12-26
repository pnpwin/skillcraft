"""Only exact, delivered native terminals may retire an outstanding Codex start."""
import json
from unittest import TestCase
from unittest.mock import patch

from scripts import learning, learning_codex_terminal as terminal, learning_desktop as desktop
from scripts import learning_priority as priority, learning_scheduler as scheduler, learning_timing_store as timing
from tests import test_learning_foreground as fixture
from tests.test_learning_capture import capture


class CodexForegroundTests(TestCase):
    def setUp(self):
        self.f = fixture.ForegroundTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.home = self.f.f.home
        self.enterContext(patch.dict('os.environ', {'CODEX_HOME': str(self.home / '.codex')}))
        self.sessions = self.home / '.codex/sessions/2026/12/18'
        self.sessions.mkdir(parents=True)
        self.scope = self.f.source
        self.number = 0

    @staticmethod
    def write(path, kind, **payload):
        with path.open('a') as stream:
            stream.write(json.dumps({'type': kind, 'payload': payload}) + '\n')
        path.chmod(0o600)

    def start(self, scope=None, *, source='user', trigger='composer', path=None, cli=False, attribution=None,
              accepted=True):
        scope = scope or self.scope
        scope.update(fingerprint='approved', managed_defaults=False, skills={}, excluded_skills=[],
                     selection='all', excluded_sources={})
        scope['automation']['harnesses']['codex'] = {'model': 'offline'}
        marker = scope['state'] / 'enabled'
        if not marker.exists():
            marker.touch()
        self.number += 1
        turn = f'01234567-aaaa-7111-bbbb-{self.number:012d}'
        if path is None:
            session = f'01234567-cccc-7111-bbbb-{self.number:012d}'
            path = self.sessions / f'rollout-2026-12-18T12-30-10-{session}.jsonl'
            self.write(path, 'session_meta', id=session, cwd=str(scope['root']), thread_source=source,
                       originator='codex_exec' if cli else 'Codex Desktop', source='exec' if cli else 'vscode',
                       model_provider='shared')
        else:
            session = path.stem[-36:]
        self.write(path, 'event_msg', type='task_started', turn_id=turn, root_turn_id=turn,
                   started_at=self.f.f.now, turn_attribution=attribution or {'turn_trigger': trigger})
        self.write(path, 'turn_context', turn_id=turn, root_turn_id=turn, cwd=str(scope['root']))
        with patch.object(learning, 'config_for', return_value=scope):
            self.assertEqual(accepted, learning.observe(
                str(scope['root']), 'codex', session, turn, 'user', 'Pending request', [],
                scope_root=str(scope['root']), defer_feedback=True, artifact_snapshot=False,
                capture_facts={'journal': capture.prompt_journal(str(path), session, live=True)}))
        return path, turn

    def finish(self, pair, event='task_complete', **extra):
        path, turn = pair
        self.write(path, 'event_msg', type=event, turn_id=turn, **{'root_turn_id': turn, **extra})

    def pending(self, scope=None):
        with learning.connection(scope or self.scope) as db:
            return {row[0] for row in db.execute('SELECT m.turn FROM messages m JOIN request_starts s ON s.seq=m.seq')}

    def test_only_last_provider_terminal_releases_home(self):
        with scheduler.registry.edit() as records:
            del records[scheduler.registry.key(scheduler.registry.scope(self.f.target))]
        self.f.target = home = self.f.scope('', queued=True, register=False)
        home['scope'] = 'home'
        scheduler.register(home)
        self.f.tick('idle_wait')
        self.f.advance(61)
        other = self.f.scope('other')
        a = self.start()
        self.finish(a)
        b = self.start(other, trigger='resume_interrupted_task')
        self.f.tick('foreground_active')
        self.assertEqual(self.pending(), set())
        self.assertEqual(self.pending(other), {b[1]})
        live = self.start()
        self.finish(b)
        self.finish(a)  # Delayed duplicate cannot release a newer request.
        self.f.tick('foreground_active')
        self.assertEqual(self.pending(other), set())
        self.assertEqual(self.pending(), {live[1]})
        self.f.f.wake.assert_not_called()
        self.finish(live)
        self.f.tick('started')
        self.f.f.wake.assert_called_once_with(home, scheduler=True)
        self.assertEqual(self.pending(), set())

    def test_direct_and_interrupted_terminals_are_not_task_or_timing_evidence(self):
        for event, source, trigger in (
            ('task_complete', 'user', 'composer'), ('turn_aborted', 'voice', 'voice'),
            ('turn_interrupted', 'user', 'resume_interrupted_task'), ('turn_failed', 'user', 'exec'),
        ):
            pair = self.start(source=source, trigger=trigger, cli=trigger == 'exec')
            self.finish(pair, event)
        self.finish(self.start(), error={'message': 'failed request'}, last_agent_message=None)
        self.assertEqual(len(self.pending()), 5)
        self.f.tick('started')
        self.assertFalse(self.pending())
        with learning.connection(self.scope) as db:
            for table in ('observed_turns', 'outcome_attempts', 'request_routes', 'request_timings', 'codex_open_rollouts'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0, table)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE harness='codex'").fetchone()[0], 5)

    def test_conflicting_native_start_cannot_authorize_retirement(self):
        for field in ('parent_turn_id', 'root_turn_id', 'turn_id'):
            self.finish(self.start(attribution={field: 'other'}))
        self.f.tick('foreground_active')
        self.assertEqual(len(self.pending()), 3)

    def test_partial_last_line_and_unrelated_ends_do_not_clear_the_request(self):
        pair = path, turn = self.start()
        self.finish(pair, root_turn_id='different')
        self.finish(pair, thread_id='different')
        self.finish(pair, session_id='different')
        self.finish(pair, parent_turn_id='different')
        self.finish(pair, 'error')
        self.finish((path, 'different'))
        self.write(path, 'response_item', type='message', role='assistant', phase='final_answer')
        self.finish(pair)
        raw = path.read_bytes()
        path.write_bytes(raw[:-1])
        self.f.tick('foreground_active')
        self.assertEqual(self.pending(), {turn})
        with path.open('ab') as stream:
            stream.write(b'\n')
        self.f.tick('started')
        self.assertFalse(self.pending())

    def test_peer_and_preview_observe_completion_without_changing_the_journal(self):
        pair = path, turn = self.start()
        self.finish(pair)
        before = (self.scope['state'] / 'journal.sqlite').read_bytes()
        self.f.tick('would_start', dry=True)
        self.assertFalse(priority.foreground())
        self.assertEqual((self.scope['state'] / 'journal.sqlite').read_bytes(), before)
        self.assertEqual(self.pending(), {turn})
        path.rename(path.with_suffix('.old'))
        self.f.tick('foreground_active')  # No longer verifiable.
        self.assertEqual(self.pending(), {turn})

    def test_different_file_or_renewed_enrollment_keeps_the_hold(self):
        one = self.start()
        self.finish(one)
        old = one[0].rename(one[0].with_suffix('.saved'))
        one[0].write_bytes(old.read_bytes())
        one[0].chmod(0o600)
        self.f.tick('foreground_active')
        self.assertEqual(self.pending(), {one[1]})
        two = self.start()
        self.finish(two)
        self.scope['fingerprint'] = 'renewed'
        with patch.object(desktop, '_native_rollout', side_effect=AssertionError('read after renewal')):
            self.f.tick('foreground_active')
        self.assertEqual(self.pending(), {one[1], two[1]})

    def test_owner_checks_older_records_outside_the_peer_tail_and_preserves_a_resumed_turn(self):
        old = path, turn = self.start()
        self.finish(old)
        self.write(path, 'response_item', text='x' * 2048)
        newer = self.start(path=path)
        with patch.object(terminal, '_TAIL', 768):
            self.assertTrue(priority.foreground())  # The latest tail cannot prove the first end.
            self.f.tick('foreground_active')
        self.assertEqual(self.pending(), {newer[1]})
        self.finish(old)
        self.f.tick('foreground_active')
        self.assertNotIn(turn, self.pending())
        self.finish(newer)
        self.f.tick('started')

    def test_long_active_turn_checkpoints_without_skipping_incomplete_terminal(self):
        pair = path, turn = self.start()
        start = path.stat().st_size
        for _ in range(10):
            self.write(path, 'response_item', text='x' * 480)
        end = path.stat().st_size
        self.finish(pair)
        raw = path.read_bytes()
        path.write_bytes(raw[:-1])
        with patch.object(terminal, '_TAIL', 512), patch.object(desktop, 'MAX_RECORD_BYTES', 1536):
            positions = [start]
            for _ in range(4):
                self.f.tick('foreground_active')
                with learning.connection(self.scope) as db:
                    positions.append(db.execute('SELECT position FROM codex_open_rollouts').fetchone()[0])
            self.assertLess(start, positions[1])
            self.assertLess(positions[1], end)
            self.assertEqual(positions[-1], end)
            self.assertEqual(self.pending(), {turn})
            with path.open('ab') as stream:
                stream.write(b'\n')
            self.f.tick('started')

    def test_recheck_enrollment_after_obtaining_the_write_lock(self):
        pair = self.start()
        self.finish(pair)
        key = self.scope['root'], None
        record = scheduler.registry.scope(self.scope)
        with learning.connection(self.scope) as db:
            def withdraw(sql):
                if sql.startswith('BEGIN EXCLUSIVE'):
                    self.f.f.configs.pop(key)
            db.set_trace_callback(withdraw)
            with self.assertRaises(scheduler.registry.InspectionStopped):
                terminal.ended(scheduler._inspection(db, self.scope, record), self.scope, retire=True)
        self.assertEqual(self.pending(), {pair[1]})

    def test_new_boot_and_unsupported_schema_leave_the_old_reference_untouched(self):
        pair = self.start()
        self.finish(pair)
        self.f.boot.return_value = '2' * 64
        self.f.tick('started')
        self.assertEqual(self.pending(), {pair[1]})
        self.f.boot.return_value = '1' * 64
        with learning.connection(self.scope) as db:
            db.execute('UPDATE request_schema SET version=999')
        with patch.object(terminal, '_probe', side_effect=AssertionError('unexpected rollout read')):
            self.f.tick('started')
        self.assertEqual(self.pending(), {pair[1]})

    def test_independent_provider_can_run_and_normal_stop_drops_the_reference(self):
        pair = path, turn = self.start()
        self.f.target['automation']['harnesses']['opencode']['model'] = 'independent/demo'
        self.f.tick('started')
        self.assertEqual(self.pending(), {turn})
        with learning.connection(self.scope) as db:
            timing.discard(db, ('codex', path.stem[-36:], turn))
            self.assertFalse(db.execute('SELECT 1 FROM codex_open_rollouts').fetchone())
        self.finish(pair)
        self.assertFalse(priority.foreground())

    def test_rollback_reader_wait_precedes_recording_and_retirement(self):
        from contextlib import closing
        import sqlite3

        pair = self.start()
        self.finish(pair)
        path = self.scope['state'] / 'journal.sqlite'
        connect = sqlite3.connect
        changes = []

        def observe(sql):
            if sql.startswith(('INSERT OR REPLACE INTO codex_open_rollouts', 'DELETE FROM request_starts')):
                changes.append(sql.split()[0])

        def watch(*args, **kwargs):
            db = connect(*args, **{**kwargs, 'timeout': 0})
            db.set_trace_callback(observe)
            return db

        with closing(connect(path)) as reader, patch.object(sqlite3, 'connect', side_effect=watch):
            reader.execute('PRAGMA journal_mode=DELETE')
            reader.execute('BEGIN')
            reader.execute('SELECT COUNT(*) FROM request_starts').fetchone()
            with self.assertRaises(sqlite3.OperationalError):
                self.start()
            with self.assertRaises(sqlite3.OperationalError), closing(watch(path)) as db, db:
                record = scheduler.registry.scope(self.scope)
                terminal.ended(scheduler._inspection(db, self.scope, record), self.scope, retire=True)
        self.assertEqual(changes, [])
        self.assertEqual(self.pending(), {pair[1]})
        self.f.tick('started')
        self.assertFalse(self.pending())

    def test_submit_rechecks_consent_after_the_writer_wait(self):
        import sqlite3

        marker = self.scope['state'] / 'enabled'
        connect = sqlite3.connect
        waiting = []

        def withdraw(sql):
            if sql.startswith('BEGIN EXCLUSIVE') and not waiting:
                marker.unlink()
                waiting.append(True)

        def watch(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(withdraw)
            return db

        with patch.object(sqlite3, 'connect', side_effect=watch):
            self.start(accepted=False)
        self.assertTrue(waiting)
        self.assertFalse(self.pending())

    def test_changed_peer_profile_stops_before_reading_the_former_rollout(self):
        from copy import deepcopy

        pair = self.start()
        self.finish(pair)
        fresh = deepcopy(self.scope)
        fresh['automation']['harnesses']['codex']['codex_home'] = str(self.home / 'elsewhere')
        key = self.scope['root'], None
        original = priority.live

        def switch(db, **kwargs):
            if kwargs['record']['state'] == str(self.scope['state']):
                self.f.f.configs[key] = fresh
            return original(db, **kwargs)

        with (patch.object(priority, 'live', side_effect=switch),
              patch.object(desktop, '_native_rollout', side_effect=AssertionError('stale rollout read'))):
            self.assertTrue(priority.foreground())
        self.assertEqual(self.pending(), {pair[1]})

    def test_incompatible_optional_storage_keeps_normal_prompt_and_hold(self):
        with learning.connection(self.scope) as db:
            db.execute('CREATE TABLE codex_open_rollouts (seq INTEGER PRIMARY KEY, unknown TEXT)')
            db.execute("INSERT INTO codex_open_rollouts VALUES(1,'future layout')")
        pair = self.start()
        self.finish(pair)
        self.f.tick('foreground_active')
        self.assertEqual(self.pending(), {pair[1]})
        with learning.connection(self.scope) as db:
            self.assertEqual(db.execute('SELECT unknown FROM codex_open_rollouts').fetchone()[0], 'future layout')
