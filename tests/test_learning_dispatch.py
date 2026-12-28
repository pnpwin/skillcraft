"""Automatic dispatch, including the last boundary inside a prepared native client."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
import sqlite3
import sys
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from scripts import learning, learning_after_turn as after, learning_dispatch as dispatch
from scripts import learning_priority as priority, learning_retries as retries
from scripts import learning_scheduler as scheduler, learning_timing_store as timing, runtime
from tests import test_learning_foreground as foreground


# Exercise a real inherited fd. Only the local client's final turn submission
# is simulated. The fixture never contacts a server.
CLIENT = """
import json, os, sys
from pathlib import Path
n, question, arg = sys.argv[1:]
assert arg.startswith('--learning-dispatch-fd=')
fd = int(arg.split('=')[1])
assert fd >= 3
for i in range(int(n)):
    os.write(fd, bytes.fromhex(question))
    if os.read(fd, 1) != b'+':
        sys.exit(71)
    assert Path('request.json').is_file()
    Path('sent-' + str(i)).write_text('ok')
os.close(fd)
"""


class DispatchTests(TestCase):
    def setUp(self):
        self.fixture = foreground.ForegroundTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.config = self.fixture.target
        self.db = self.enterContext(learning.connection(self.config))
        self.output = self.config['state'] / 'test-call'
        self.output.mkdir()
        (self.output / 'request.pending.json').write_text('{}')
        self.enterContext(dispatch.automatic(self.config, self.db, background=True))

    def stop(self, turn='active'):
        with learning.connection(self.fixture.source) as db:
            timing.discard(db, ('opencode', 'session', turn))

    def run_child(self, *, harness='opencode', provider='shared', count=1, request=b'?\n'):
        cmd = [sys.executable, '-I', '-B', '-c', CLIENT, str(count), request.hex()]
        model = {'opencode': provider + '/demo', 'hermes': provider + ':demo', 'codex': 'demo'}[harness]
        result = dispatch.run(cmd, {'operation': 'run', 'harness': harness, 'model': {}, 'run_id': 'example'},
                              self.output, model, cwd=self.output, env=None, timeout=8)
        return result[0].returncode, result[2]

    def count(self):
        return after.status(self.db)['attempts_24h']

    def test_client_ready_during_another_prompt_resumes_with_one_attempt(self):
        dispatch.before_attempt('shared/demo', {})
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))
        self.fixture.start(self.fixture.source)

        def resume(_):
            self.assertFalse((self.output / 'sent-0').exists())
            self.assertFalse((self.output / 'request.json').exists())
            self.assertEqual(self.count(), 0)
            self.assertFalse(self.db.in_transaction)
            state = scheduler.status(self.config)
            self.assertEqual('foreground_active', state['dispatch_state'])
            self.assertEqual('foreground_clear', state['dispatch_resume_when'])
            self.stop()

        with patch.object(dispatch, 'sleep', side_effect=resume) as pause:
            self.assertEqual((0, 1), self.run_child())
        pause.assert_called_once()
        self.assertEqual(1, self.count())
        self.assertTrue((self.output / 'sent-0').exists())
        self.assertEqual('resumed', scheduler.status(self.config)['dispatch_state'])

    def test_native_worker_without_timer_rechecks_before_grant_and_charges_once(self):
        self.config['automation']['scheduler']['enabled'] = False
        with scheduler.registry.edit() as records:
            del records[scheduler.registry.key(scheduler.registry.scope(self.config))]
        self.assertIsNone(scheduler.policy(self.config))
        with dispatch.automatic(self.config, self.db, background=True):
            dispatch.before_attempt('shared/demo', {})
            self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))
            self.assertEqual(0, self.count())
            self.fixture.start(self.fixture.source)

            def finish(_):
                self.assertFalse((self.output / 'sent-0').exists())
                self.assertEqual(0, self.count())
                self.assertFalse(self.db.in_transaction)
                self.stop()

            with patch.object(dispatch, 'sleep', side_effect=finish) as wait:
                self.assertEqual((0, 1), self.run_child())
            wait.assert_called_once()
            self.assertEqual(1, self.count())
        self.assertNotIn(scheduler.registry.key(scheduler.registry.scope(self.config)), scheduler.registry.read())

    def test_timerless_worker_bounds_legacy_starts_without_writing_the_registry(self):
        config = self.fixture.scope('unscheduled', register=False)
        config['automation']['scheduler']['enabled'] = False
        self.fixture.boot.return_value = None
        seq = self.fixture.start(config)
        with learning.connection(config) as db:
            db.execute('DELETE FROM request_routes WHERE seq=?', (seq,))
            db.commit()
            with (patch.object(learning, 'config_for', return_value=config),
                  patch.object(scheduler.registry, 'read', return_value={}),
                  patch.object(scheduler.registry, 'edit', side_effect=AssertionError('unexpected registration')),
                  dispatch.automatic(config, db, background=True)):
                worker = dispatch.current()
                self.assertEqual('foreground_active', worker.demand(None))
                self.fixture.advance(priority.MAX_OPEN_SECONDS + 1)
                self.assertIsNone(worker.demand(None))
                self.assertIsNone(worker.demand(None))

    def test_timerless_worker_reloads_its_own_permissions_and_ignores_disabled_peers(self):
        config = self.fixture.scope('unscheduled', register=False)
        config['automation']['scheduler']['enabled'] = False
        self.fixture.start(config)
        self.fixture.source['automation']['scheduler']['enabled'] = False
        self.fixture.start(self.fixture.source, provider='other')
        route = priority.resource('opencode', 'shared/demo')
        with scheduler.registry.edit() as records:
            del records[scheduler.registry.key(scheduler.registry.scope(self.config))]
        with (learning.connection(config) as db,
              dispatch.automatic(config, db, background=True),
              patch.object(learning, 'config_for', return_value=config) as lookup):
            worker = dispatch.current()
            self.assertEqual('foreground_active', worker.demand(route))
            self.assertIsNone(worker.demand(priority.resource('opencode', 'other/demo')))
            for flag in ('capture', 'background'):
                lookup.return_value = {**config, 'learning_permissions': {flag: False}}
                with patch.object(priority, 'live', side_effect=AssertionError('read after revocation')):
                    self.assertIsNone(worker.demand(route))

    def test_timerless_worker_does_not_assume_an_unreadable_live_journal_is_idle(self):
        config = self.fixture.scope('unscheduled', register=False)
        config['automation']['scheduler']['enabled'] = False
        self.fixture.start(config)
        route = priority.resource('opencode', 'shared/demo')
        with (learning.connection(config) as db,
              patch.object(learning, 'config_for', return_value=config),
              patch.object(scheduler.registry, 'read', return_value={}),
              dispatch.automatic(config, db, background=True)):
            worker = dispatch.current()
            self.assertEqual('foreground_active', worker.demand(route))
            for error in (PermissionError(), ValueError(), sqlite3.OperationalError('I/O error')):
                with self.subTest(error=type(error)), patch.object(scheduler, '_journal', side_effect=error):
                    self.assertEqual('foreground_unavailable', worker.demand(route))
            self.assertEqual('foreground_active', worker.demand(route))
            timing.discard(db, ('opencode', 'session', 'active'))
            db.commit()
            self.assertIsNone(worker.demand(route))

    def test_registered_journal_read_failure_cannot_grant_or_charge_early(self):
        journal = scheduler._journal
        route = priority.resource('opencode', 'shared/demo')

        def read(state):
            if not waits and state == self.config['state']:
                raise PermissionError('read failed')
            return journal(state)

        self.fixture.start(self.config)
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))
        waits = []

        def resume(_):
            self.assertFalse((self.output / 'sent-0').exists())
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(0, self.count())
            waits.append(scheduler.status(self.config)['dispatch_state'])
            if len(waits) == 1:
                self.assertEqual('foreground_unavailable', waits[-1])
            else:
                self.assertEqual(2, len(waits))
                timing.discard(self.db, ('opencode', 'session', 'active'))
                self.db.commit()

        with patch.object(scheduler, '_journal', side_effect=read), patch.object(dispatch, 'sleep', side_effect=resume):
            self.assertEqual('foreground_unavailable', dispatch.current().demand(route))
            self.assertEqual((0, 1), self.run_child())
        self.assertEqual(['foreground_unavailable', 'foreground_active'], waits)
        self.assertEqual(1, self.count())
        self.assertEqual('resumed', scheduler.status(self.config)['dispatch_state'])

    def test_timerless_worker_defers_on_io_error_only_for_an_approved_peer(self):
        self.config['automation']['scheduler']['enabled'] = False
        self.fixture.start(self.fixture.source)
        journal = scheduler._journal

        def unavailable(state):
            if state == self.fixture.source['state']:
                raise OSError('temporary read failure')
            return journal(state)

        with (dispatch.automatic(self.config, self.db, background=True),
              patch.object(learning, 'config_for', return_value=self.config),
              patch.object(scheduler, '_journal', side_effect=unavailable) as read):
            self.assertEqual('foreground_unavailable', dispatch.current().demand(None))
            read.reset_mock()
            self.fixture.source['learning_permissions'] = {'background': False}
            self.assertIsNone(dispatch.current().demand(None))
            read.assert_called_once_with(self.config['state'])

    def test_legacy_auto_wake_still_checks_registered_peers(self):
        self.config['continuous_v1'] = False
        self.fixture.start(self.fixture.source)
        with (dispatch.automatic(self.config, self.db, background=True),
              patch.object(dispatch, 'sleep', side_effect=lambda _: self.stop()) as wait):
            dispatch.before_attempt('other/demo', {})
            wait.assert_not_called()
            dispatch.before_attempt('shared/demo', {})
            wait.assert_called_once()

    def test_independent_worker_and_replayed_receipts(self):
        self.fixture.start(self.fixture.source, provider='other')
        self.fixture.start(self.fixture.source, provider='shared', turn='history', live=False)
        with patch.object(dispatch, 'sleep', side_effect=AssertionError('unexpected hold')):
            self.assertEqual((0, 1), self.run_child())

    def test_provider_discovered_by_codex_is_used_only_for_that_turn(self):
        self.fixture.start(self.fixture.source, provider='other')
        route = priority.resource('opencode', 'shared/demo')
        with patch.object(dispatch, 'sleep', side_effect=AssertionError('unexpected hold')):
            for harness in ('codex', 'chatgpt'):
                dispatch.before_attempt('demo', {'harness': harness})
            self.assertEqual((0, 1), self.run_child(harness='codex', request=b'?' + route.encode() + b'\n'))

    def test_codex_preparation_cannot_override_an_unknown_final_route(self):
        self.fixture.start(self.fixture.source, provider='shared')
        with patch.object(dispatch, 'sleep', side_effect=lambda _: self.stop()) as hold:
            dispatch.before_attempt('demo', {'harness': 'codex'})
            hold.assert_not_called()
            self.assertEqual((0, 1), self.run_child(harness='codex'))
        hold.assert_called_once()

    def test_private_gateway_reconnect_rechecks_priority_and_shares_initial_budget(self):
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'hermes', 1))
        send = dispatch.Channel.send

        def between_connections(channel):
            send(channel)
            if channel.grants == 0:
                self.fixture.start(self.fixture.source)

        def resume(_):
            self.assertTrue((self.output / 'sent-0').exists())
            self.assertFalse((self.output / 'sent-1').exists())
            self.assertEqual(1, self.count())
            self.stop()

        with (patch.object(dispatch.Channel, 'send', between_connections),
              patch.object(dispatch, 'sleep', side_effect=resume) as hold):
            self.assertEqual((0, 2), self.run_child(harness='hermes', count=2))
        hold.assert_called_once()
        self.assertTrue((self.output / 'sent-1').exists())
        self.assertEqual(1, self.count())

    def test_denial_on_reconnect_preserves_the_first_admission_through_retries(self):
        def check():
            if (self.output / 'sent-0').is_file():
                raise runtime.ModelLaunchDenied('Task no longer eligible')

        def once(*args, **kwargs):
            self.run_child(harness='hermes', count=2)
            self.fail('Second admission should be denied')

        with (retries.retry_policy(self.config, self.db, 1, 'task'), runtime.model_consent(check),
              patch.object(runtime, '_run_once', side_effect=once)):
            self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))
            with self.assertRaises(runtime.ModelLaunchDenied) as stopped:
                runtime.run_model('test', self.output, 'shared:demo', mode='optimizer', harness='hermes')
        self.assertTrue((self.output / 'sent-0').exists())
        self.assertFalse((self.output / 'sent-1').exists())
        self.assertEqual(self.count(), 1)
        self.assertEqual(stopped.exception.previous_attempts, 1)

    def test_malformed_signal_cannot_claim_any_budget(self):
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))
        with self.assertRaisesRegex(ValueError, 'Malformed'):
            self.run_child(request=b'?private\n')
        self.assertFalse((self.output / 'sent-0').exists())
        self.assertEqual(0, self.count())

    def test_consent_revoked_during_startup_fails_closed(self):
        after.reserve_attempt(self.db, 'task', 1)
        self.fixture.start(self.fixture.source)
        revoked = []

        def check():
            if revoked:
                raise runtime.ModelLaunchDenied('Withdrawn')

        def revoke(_):
            revoked.append(True)
            self.stop()

        with runtime.model_consent(check), patch.object(dispatch, 'sleep', side_effect=revoke):
            with self.assertRaisesRegex(runtime.ModelLaunchDenied, 'Withdrawn'):
                self.run_child()
        self.assertFalse((self.output / 'sent-0').exists())
        self.assertEqual(0, self.count())

    def test_scheduled_consent_is_checked_after_reporting_resume(self):
        worker = dispatch.current()
        self.fixture.start(self.fixture.source)
        revoked = Event()

        def consent():
            if revoked.is_set():
                raise runtime.ModelLaunchDenied('Withdrawn while reporting')

        def report(reason, elapsed=None):
            if reason == 'resumed':
                revoked.set()

        with (runtime.model_consent(consent), patch.object(worker, 'report', side_effect=report),
              patch.object(dispatch, 'sleep', side_effect=lambda _: self.stop()),
              self.assertRaisesRegex(runtime.ModelLaunchDenied, 'Withdrawn while reporting')):
            self.run_child()
        self.assertFalse((self.output / 'sent-0').exists())
        self.assertEqual(0, self.count())

    def test_scheduled_dispatch_rechecks_a_new_prompt_during_resume(self):
        worker = dispatch.current()
        self.fixture.start(self.fixture.source)
        holds = []

        def hold(_):
            self.assertFalse((self.output / 'sent-0').exists())
            holds.append(True)
            self.stop('active' if len(holds) == 1 else 'next')

        def report(reason, elapsed=None):
            if reason == 'resumed' and len(holds) == 1:
                self.fixture.start(self.fixture.source, turn='next')

        with patch.object(worker, 'report', side_effect=report), patch.object(dispatch, 'sleep', side_effect=hold):
            self.assertEqual((0, 1), self.run_child())
        self.assertEqual(2, len(holds))
        self.assertEqual(0, self.count())

    def test_attempt_rechecks_consent_after_last_foreground_read(self):
        worker = dispatch.current()
        revoked = Event()
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))

        def demand(*args, **kwargs):
            if self.count():
                revoked.set()

        def consent():
            if revoked.is_set():
                raise runtime.ModelLaunchDenied('Withdrawn during last read')

        with (runtime.model_consent(consent), patch.object(worker, 'demand', side_effect=demand),
              self.assertRaisesRegex(runtime.ModelLaunchDenied, 'Withdrawn during last read')):
            self.run_child()
        self.assertFalse((self.output / 'sent-0').exists())
        self.assertEqual(0, self.count())

    def test_journal_busy_is_recoverable_before_issuing_the_grant(self):
        after.reserve_attempt(self.db, 'task', 1)
        self.db.execute('PRAGMA busy_timeout=1')
        with learning.connection(self.config) as other:
            other.execute('BEGIN IMMEDIATE')
            with self.assertRaisesRegex(dispatch.Deferred, 'journal_busy'):
                self.run_child()
        self.assertEqual(0, self.count())
        self.assertFalse((self.output / 'request.json').exists())
        self.assertTrue((self.output / 'request.pending.json').is_file())
        self.assertEqual((0, 1), self.run_child())
        self.assertEqual(1, self.count())

    def test_failed_grant_restores_the_pending_input_and_budget(self):
        from socket import socket

        after.reserve_attempt(self.db, 'task', 1)
        with (patch.object(socket, 'sendall', side_effect=BrokenPipeError),
              self.assertRaisesRegex(dispatch.Deferred, 'service_unavailable')):
            self.run_child()
        self.assertFalse((self.output / 'request.json').exists())
        self.assertTrue((self.output / 'request.pending.json').is_file())
        self.assertEqual(0, self.count())
        self.assertFalse((self.output / 'sent-0').exists())

    def test_output_is_published_with_a_preparation_marker(self):
        folder = self.output.with_name('before-fixtures')
        dispatch.start_preparation(folder, 'd' * 32)
        self.assertTrue(dispatch.prepared(folder))
        with self.assertRaises(FileExistsError):
            dispatch.start_preparation(folder, 'e' * 32)
        (folder / 'run.json').write_text('{"status":"completed"}')
        self.assertFalse(dispatch.prepared(folder))

    def test_another_claim_can_exhaust_budget_while_the_client_starts(self):
        with patch.object(after, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            after.reserve_attempt(self.db, 'task', 1)
            with learning.connection(self.config) as other, dispatch.automatic(self.config, other, background=False):
                self.assertEqual('reserved', after.reserve_attempt(other, 'second', 2))
            with self.assertRaisesRegex(dispatch.Deferred, 'deferred_budget'):
                self.run_child()
        self.assertFalse((self.output / 'sent-0').exists())
        self.assertEqual([('second', 2)], [tuple(row) for row in self.db.execute(
            'SELECT witness,batch_id FROM after_turn_attempts')])

    def test_budget_clock_is_sampled_after_acquiring_the_writer(self):
        stamp = after._stamp
        entered = Event()
        self.db.set_trace_callback(lambda sql: entered.set() if sql == 'BEGIN IMMEDIATE' else None)

        def clock(now):
            if now is not None:
                return stamp(now)
            return '2026-01-01T00:00:05Z' if entered.is_set() else '2026-01-01T00:00:00Z'

        with patch.object(after, '_stamp', side_effect=clock):
            self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1, dispatch=True))
        self.assertEqual('2026-01-01T00:00:05Z', self.db.execute(
            'SELECT reserved_at FROM after_turn_attempts WHERE witness=?', ('task',)).fetchone()[0])

    def test_writer_commits_after_initial_check_before_budget_lock(self):
        self.admission_race(revoke=False)

    def test_consent_can_be_revoked_while_waiting_for_budget_lock(self):
        self.admission_race(revoke=True)

    def admission_race(self, *, revoke):
        held, taking_lock, revoked = Event(), Event(), Event()
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))

        def capture():
            with learning.connection(self.config) as writer:
                writer.execute('BEGIN IMMEDIATE')
                if not revoke:
                    seq = writer.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                                         "VALUES('opencode','live','1','user','{}')").lastrowid
                    timing.begin(writer, seq, {'live': True, 'provider': 'shared'})
                held.set()
                self.assertTrue(taking_lock.wait(5))
                if revoke:
                    revoked.set()

        def consent():
            if revoked.is_set():
                raise runtime.ModelLaunchDenied('Revoked during SQLite wait')

        def pause(_):
            self.assertFalse((self.output / 'sent-0').exists())
            self.assertEqual(0, self.count())
            self.assertFalse(self.db.in_transaction)
            with learning.connection(self.config) as writer:
                timing.discard(writer, ('opencode', 'live', '1'))

        self.db.set_trace_callback(lambda sql: taking_lock.set() if sql == 'BEGIN IMMEDIATE' else None)
        with (ThreadPoolExecutor(max_workers=1) as pool, runtime.model_consent(consent),
              patch.object(dispatch, 'sleep', side_effect=pause) as sleep):
            incoming = pool.submit(capture)
            self.assertTrue(held.wait(5))
            if revoke:
                with self.assertRaisesRegex(runtime.ModelLaunchDenied, 'Revoked during SQLite wait'):
                    self.run_child()
                self.assertFalse((self.output / 'sent-0').exists())
                self.assertEqual(0, self.count())
            else:
                self.assertEqual((0, 1), self.run_child())
                sleep.assert_called_once()
                self.assertEqual(1, self.count())
            incoming.result(timeout=5)

    def test_turn_arriving_while_promoting_the_marker_yields_before_send(self):
        self.marker_race(revoke=False)

    def test_consent_withdrawn_while_promoting_the_marker_prevents_send(self):
        self.marker_race(revoke=True)

    def marker_race(self, *, revoke):
        from pathlib import Path

        self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))
        original = Path.replace
        changed = Event()

        def promote(source, target):
            result = original(source, target)
            if target == self.output / 'request.json' and not changed.is_set():
                changed.set()
                if not revoke:
                    self.fixture.start(self.fixture.source)
            return result

        def check():
            if revoke and changed.is_set():
                raise runtime.ModelLaunchDenied('Withdrawn at handoff')

        def hold(_):
            self.assertFalse((self.output / 'sent-0').exists())
            self.assertFalse((self.output / 'request.json').exists())
            self.assertEqual(0, self.count())
            self.stop()

        with (patch.object(Path, 'replace', promote), runtime.model_consent(check),
              patch.object(dispatch, 'sleep', side_effect=hold) as sleep):
            if revoke:
                with self.assertRaisesRegex(runtime.ModelLaunchDenied, 'Withdrawn at handoff'):
                    self.run_child()
                self.assertEqual(0, self.count())
                self.assertTrue((self.output / 'request.pending.json').exists())
                self.assertFalse((self.output / 'sent-0').exists())
            else:
                self.assertEqual((0, 1), self.run_child())
                sleep.assert_called_once()
                self.assertEqual(1, self.count())

    def test_unreachable_runner_releases_only_this_reservation(self):
        with dispatch.automatic(self.config, self.db, background=False):
            after.reserve_attempt(self.db, 'other', 1)
        after.reserve_attempt(self.db, 'task', 1)
        def disconnected():
            raise BrokenPipeError
        with self.assertRaises(BrokenPipeError):
            dispatch.current().grant(disconnected)
        self.assertEqual(['other'], [r[0] for r in self.db.execute('SELECT witness FROM after_turn_attempts')])

    def test_a_parallel_replay_can_reserve_its_first_attempt_only_once(self):
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'lesson', 1))
        sends = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(copy_context().run, dispatch.current().grant, lambda: sends.append(True))
                     for _ in range(2)]
            for call in calls:
                call.result(timeout=12)
        self.assertEqual([True, True], sends)
        self.assertEqual(1, self.count())

    def test_foreground_during_retry_delay_preserves_first_response(self):
        self.assertEqual('reserved', after.reserve_attempt(self.db, 'task', 1))
        self.output.joinpath('request.pending.json').unlink()
        self.output.rmdir()
        actual, waits = [], []

        def once(prompt, output, model, **kwargs):
            output.mkdir()
            dispatch.current().grant(lambda: actual.append(self.count()))
            result = {'status': 'rate_limited' if len(actual) == 1 else 'completed'}
            (output / 'run.json').write_text(json.dumps(result))
            return result

        def hold(_):
            waits.append(self.count())
            self.assertEqual('rate_limited', json.loads((self.output / 'run.json').read_text())['status'])
            self.stop()

        with (retries.retry_policy(self.config, self.db, 1, 'task'),
              patch.object(runtime, '_run_once', side_effect=once),
              patch.object(retries.time, 'sleep', side_effect=lambda _: self.fixture.start(self.fixture.source)),
              patch.object(dispatch, 'sleep', side_effect=hold)):
            result = runtime.run_model('test', self.output, 'shared/demo', mode='optimizer')
        self.assertEqual('completed', result['status'])
        self.assertEqual([1, 2], actual)
        self.assertEqual([1], waits)
        self.assertTrue((self.output.with_name('test-call.retry-1') / 'run.json').exists())

    def prepare_client(self, folder):
        folder.mkdir(exist_ok=True)
        (folder / 'request.pending.json').write_text(json.dumps({
            'operation': 'run', 'output': str(folder), 'run_id': 'a' * 32,
        }))

    def test_an_active_preparation_cannot_be_replaced_under_the_client(self):
        self.prepare_client(self.output)
        worker = dispatch.current()

        def while_waiting(*args, **kwargs):
            with self.assertRaisesRegex(dispatch.Deferred, 'service_unavailable'):
                dispatch.retire_prepared(self.output)
            self.assertTrue((self.output / 'request.pending.json').exists())

        with patch.object(worker, 'wait', side_effect=while_waiting) as waiting:
            self.assertEqual((0, 1), self.run_child())
        waiting.assert_called_once()
        self.assertTrue((self.output / 'request.json').exists())

    def test_unissued_runner_does_not_create_an_issued_request(self):
        from types import SimpleNamespace

        for status, code in [('preflight_error', 'authorization_required'), ('preflight_error', 'dispatch_denied'),
                             ('runner_error', 'dispatch_denied'), ('runner_lost', None)]:
            with self.subTest(status=status, code=code):
                folder = self.output / (status + '-' + str(code))

                def unissued(command, request, output, *args, **kwargs):
                    self.assertEqual(['test-runner', str(output / 'request.pending.json')], command)
                    (output / 'run.json').write_text(json.dumps({
                        'run_id': request['run_id'], 'status': status, 'error_code': code,
                    }))
                    return SimpleNamespace(returncode=1), '', 0

                with (patch.object(runtime, 'opencode_runner_command', return_value=['test-runner']) as launch,
                      patch.object(dispatch, 'run', side_effect=unissued)):
                    def client():
                        return runtime.run_model('test', folder, 'shared/demo', mode='optimizer')

                    if code == 'authorization_required':
                        self.assertEqual(code, retries.preflight_wait(client()))
                    else:
                        with self.assertRaisesRegex(dispatch.Deferred, 'service_unavailable'):
                            client()
                launch.assert_called_once_with(runtime.ROOT / 'scripts/opencode-runner', direct=True)
                self.assertTrue(dispatch.prepared(folder))
                self.assertFalse((folder / 'request.json').exists())
                self.assertEqual(0, self.count())

    def test_dead_client_can_confirm_no_grant_after_file_promotion(self):
        for harness in ('codex', 'opencode', 'hermes'):
            with self.subTest(harness=harness):
                self.closed_handoff(harness)

    def test_uncertain_or_inconsistent_handoffs_remain_charged(self):
        for issue in ('no_lock', 'changed_id', 'unknown_error', 'issued', 'timing', 'response',
                      'gateway_reconnect', 'unrelated_client', 'linked_receipt', 'missing_timing'):
            with self.subTest(issue=issue):
                self.closed_handoff('hermes' if issue == 'gateway_reconnect' else 'codex', issue=issue)

    def closed_handoff(self, harness, *, issue=None):
        folder = self.output / (issue or harness)
        run_id = f'{len(list(self.output.iterdir())):032x}'
        folder.mkdir()
        request = {'run_id': run_id, 'output': str(folder), 'operation': 'run', 'harness': harness}
        (folder / 'request.json').write_text(json.dumps(request))
        if issue != 'no_lock':
            (folder / '.preparation.lock').touch()
        outcome = {'run_id': 'a' * 32 if issue == 'changed_id' else run_id,
                   'status': 'runner_error' if harness == 'hermes' else 'preflight_error',
                   'error_code': 'other' if issue == 'unknown_error' else 'dispatch_denied',
                   'harness': 'opencode' if issue == 'unrelated_client' else harness}
        if issue == 'issued':
            outcome['turn_id'] = 'started'
        if issue == 'response':
            (folder / 'response.txt').touch()
        if issue == 'gateway_reconnect':
            (folder / 'gateway-startup-failure.jsonl').touch()
        receipt = folder / 'run.json'
        if issue == 'linked_receipt':
            receipt.symlink_to(folder / 'other')
        receipt.write_text(json.dumps(outcome))
        if issue != 'missing_timing':
            (folder / 'timing.json').write_text(json.dumps({
                'request': {'start_ms': 1} if issue == 'timing' else None, 'no_dispatch': True}))
        before = self.count()
        self.assertEqual('reserved', after.reserve_attempt(
            self.db, folder.name, 1, dispatch=True, admission=(str(folder.relative_to(self.config['state'])), run_id)))
        with (learning.connection(self.config) as resumed,
              dispatch.automatic(self.config, resumed, background=True)):
            self.assertEqual(before + int(bool(issue)), after.status(resumed)['attempts_24h'])
            dispatch.retire_prepared(folder)
            self.assertEqual(bool(issue), folder.exists())

    def test_interruption_after_sql_commit_before_grant_does_not_spend_an_attempt(self):
        self.check_admission_recovery('pending')

    def test_recovery_keeps_confirmed_or_ambiguous_charges(self):
        self.check_admission_recovery('admitted')

    def test_recovery_keeps_a_charge_for_an_unrelated_input(self):
        self.check_admission_recovery('mismatch')

    def check_admission_recovery(self, phase):
        # The previous worker has committed its claim. The child may observe
        # a grant only after the parent has promoted the pending request.
        self.prepare_client(self.output)
        run_id = ('a' if phase != 'mismatch' else 'b') * 32
        self.assertEqual('reserved', after.reserve_attempt(
            self.db, 'task', 1, dispatch=True, admission=(self.output.name, run_id)))
        if phase == 'admitted':
            (self.output / 'request.pending.json').replace(self.output / 'request.json')
        self.assertEqual(1, self.count())
        with (learning.connection(self.config) as resumed,
              dispatch.automatic(self.config, resumed, background=True)):
            self.assertEqual(0, resumed.execute('SELECT COUNT(*) FROM after_turn_admissions').fetchone()[0])
            self.assertEqual(0 if phase == 'pending' else 1, after.status(resumed)['attempts_24h'])
            if phase == 'pending':
                self.assertEqual('reserved', after.reserve_attempt(resumed, 'task', 1))
                self.assertEqual((0, 1), self.run_child())
            else:
                self.assertEqual('already_reserved', after.reserve_attempt(resumed, 'task', 1))
        self.assertEqual(1, self.count())

    def test_interrupted_setup_is_replaceable_only_before_admission(self):
        self.assertFalse(dispatch.prepared(self.output))
        self.prepare_client(self.output)
        admitted = self.output / 'request.json'
        admitted.write_text('{}')
        self.assertFalse(dispatch.prepared(self.output))
        admitted.unlink()
        self.assertTrue(dispatch.prepared(self.output))
        alias = self.output.with_name('alias')
        alias.symlink_to(self.output)
        self.assertFalse(dispatch.prepared(alias))
        # A dropped client did not send any request. This is safe even if
        # retrying actual transient provider errors is disabled.
        self.assertIsNone(retries.retry_point(self.output, 'test', 'shared/demo', 'opencode'))
        self.assertFalse(self.output.exists())
        self.assertEqual(0, self.count())

    def test_interrupted_retry_with_archived_failure(self):
        self.check_interrupted_retry(archived=True)

    def test_interrupted_retry_during_backoff(self):
        self.check_interrupted_retry(archived=False)

    def check_interrupted_retry(self, *, archived):
        self.output.joinpath('request.pending.json').unlink()
        self.output.rmdir()
        actual = []

        def once(prompt, output, model, **kwargs):
            output.mkdir()
            dispatch.current().grant(lambda: actual.append(self.count()))
            result = {'status': 'rate_limited'}
            (output / 'run.json').write_text(json.dumps(result))
            return result

        def run():
            return runtime.run_model('test', self.output, 'shared/demo', mode='optimizer')

        with (retries.retry_policy(self.config, self.db, 1, 'task'),
              patch.object(runtime, '_run_once', side_effect=once),
              patch.object(retries.time, 'sleep', side_effect=InterruptedError)):
            after.reserve_attempt(self.db, 'task', 1)
            with self.assertRaises(InterruptedError):
                run()
        self.assertEqual([1], actual)
        if archived:
            self.output.rename(self.output.with_name('test-call.retry-1'))
            self.prepare_client(self.output)
        with (dispatch.automatic(self.config, self.db, background=True),
              retries.retry_policy(self.config, self.db, 1, 'task'),
              patch.object(runtime, '_run_once', side_effect=once),
              patch.object(retries.time, 'sleep')):
            with self.assertRaisesRegex(ValueError, 'no longer matches'):
                retries.retry_point(self.output, 'changed', 'shared/demo', 'opencode')
            self.assertEqual('rate_limited', run()['status'])
        self.assertEqual([1, 2, 3], actual)
        self.assertEqual(3, self.count())
        self.assertTrue((self.output.with_name('test-call.retry-2') / 'run.json').is_file())
        self.assertFalse((self.output / 'retry-pending.json').exists())

    def test_incomplete_or_linked_retry_archive_never_starts_over(self):
        for issue in ('no_receipt', 'no_run', 'linked_receipt', 'linked_run', 'linked_directory'):
            with self.subTest(issue=issue):
                folder = self.output / issue
                archive = folder.with_name(issue + '.retry-1')
                if issue == 'linked_directory':
                    archive.symlink_to(folder)
                else:
                    archive.mkdir()
                    for kind, name in [('receipt', 'retry-pending.json'), ('run', 'run.json')]:
                        if issue == 'linked_' + kind:
                            (archive / name).symlink_to(self.output / 'request.pending.json')
                        elif issue != 'no_' + kind:
                            (archive / name).write_text('{}')
                with (retries.retry_policy(self.config, self.db, 1, 'task'),
                      patch.object(runtime, '_run_once', return_value={'status': 'completed'}) as once,
                      self.assertRaisesRegex(ValueError, 'retry')):
                    runtime.run_model('test', folder, 'shared/demo', mode='optimizer')
                once.assert_not_called()
        self.assertEqual(0, self.count())

    def test_disabling_retries_does_not_convert_an_archive_to_a_first_call(self):
        folder = self.output / 'saved'
        folder.with_name('saved.retry-1').mkdir()
        with (patch.object(runtime, '_run_once', return_value={'status': 'completed'}) as once,
              self.assertRaisesRegex(ValueError, 'retry')):
            runtime.run_model('test', folder, 'shared/demo', mode='optimizer')
        once.assert_not_called()

    def test_explicit_run_and_catalog_lookup_are_outside_the_worker(self):
        with patch.object(priority, 'foreground', side_effect=AssertionError('unexpected background check')):
            dispatch.before_attempt('shared/demo', {'operation': 'catalog_probe'})
            with dispatch.automatic(self.config, self.db, background=False):
                self.assertIsNone(dispatch.current())
                dispatch.before_attempt('shared/demo', {})
                self.assertEqual('reserved', after.reserve_attempt(self.db, 'manual', 4))
        self.assertEqual(1, self.count())

    def test_ambiguous_sqlite_read_holds_then_rechecks_without_touching_attempts(self):
        with patch.object(priority, 'foreground', side_effect=[{priority.UNAVAILABLE}, set()]), \
                patch.object(dispatch, 'sleep') as wait:
            dispatch.before_attempt('shared/demo', {})
        wait.assert_called_once()
        self.assertEqual(0, self.count())


class ReflectDispatchTests(TestCase):
    def test_shared_provider_resumes_after_the_turn(self):
        self.check_batch('shared', wait=True)

    def test_independent_provider_finishes_during_the_turn(self):
        self.check_batch('other', wait=False)

    def check_batch(self, provider, *, wait):
        from tests.test_learning_continuous import ContinuousTests

        run_model = runtime.run_model
        fixture = ContinuousTests()
        self.addCleanup(fixture.doCleanups)
        case = fixture.fixture(policy={'auto_apply': False, 'periodic_review': {'enabled': False},
                                       'harnesses': {'opencode': {'model': provider + '/demo'}}})
        case.decision = 'skip'
        fixture.send(case, 'stock', 0, prompt='Convert quarterly inventory to a table', harness='opencode')
        fixture.send(case, 'poem', 0, prompt='Write a rhyming poem about elephants', harness='opencode')
        active = (case.project, 'opencode', 'live', 'turn')
        grants = []

        def open_turns():
            return case.db.execute('SELECT COUNT(*) FROM request_starts').fetchone()[0]

        def respond(prompt, output, model, **options):
            route = priority.resource(options['harness'], model)
            dispatch.current().grant(lambda: grants.append(open_turns()), route=route)
            if len(grants) == 1:
                # The foreground turn starts after admission, before the first reply.
                facts = {'journal': {'timing': {'live': True, 'provider': 'shared'}}}
                learning.observe(*active, 'user', 'Count the trains', [], capture_facts=facts)
                self.assertEqual(1, open_turns())
            return case.propose(prompt, output, model, **options)

        def finish():
            self.assertEqual(1, open_turns())
            learning.observe(*active, 'assistant', 'Three trains.', [])
            self.assertEqual(0, open_turns())

        def resume(_):
            self.assertTrue(wait)
            self.assertEqual([0], grants)
            self.assertEqual(1, case.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
            finish()

        with (dispatch.automatic(case.config, case.db, background=True),
              patch.object(runtime, 'run_model', run_model),
              patch.object(runtime, '_run_once', side_effect=respond),
              patch.object(dispatch, 'sleep', side_effect=resume) as pause):
            report = case.batch()
        self.assertEqual([0, 0 if wait else 1], grants, report)
        self.assertEqual(int(wait), pause.call_count)
        if not wait:
            finish()
        self.assertEqual(['nothing_to_save'] * 2, [item['result']['status'] for item in report['items']])
        self.assertEqual(2, case.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
        self.assertEqual(0, after.status(case.db)['attempts_24h'])


class DurableDispatchTests(TestCase):
    def setUp(self):
        from tests.test_learning_continuous import ContinuousTests

        fixture = ContinuousTests()
        self.addCleanup(fixture.doCleanups)
        self.case = fixture.fixture(policy={'auto_apply': False, 'periodic_review': {'enabled': False}})
        self.case.decision = 'skip'
        self.case.batch()
        fixture.send(self.case, 'complex', 10)
        self.db = self.case.db
        self.queue = self.db.execute('SELECT id FROM after_turn_queue').fetchone()[0]
        self.enterContext(patch.object(priority, 'foreground', return_value=set()))

    def batch(self, start=None, *, scheduled=False):
        from scripts.learning_batch import run_batch

        def send(prompt, output, model, **kwargs):
            if start:
                start(output)
            dispatch.current().grant(lambda: None)
            result = self.case.propose(prompt, output, model, **kwargs)
            (output / 'run.json').write_text(json.dumps(result))
            (output / 'request.json').write_text(json.dumps({'prompt': prompt, 'harness': kwargs['harness']}))
            return result

        with (dispatch.automatic(self.case.config, self.db, background=True),
              patch.object(runtime, 'run_model', side_effect=send)):
            return run_batch(self.case.config, self.db, update=self.fail,
                             after_turn_id=None if scheduled else self.queue)

    def test_disconnect_before_admission_resumes_same_item(self):
        def dropped(folder):
            dispatch.start_preparation(folder, 'a' * 32)
            raise dispatch.Deferred('service_unavailable')

        with self.assertRaises(dispatch.Deferred):
            self.batch(dropped)
        self.assertEqual(0, after.status(self.db)['attempts_24h'])
        before = self.db.execute('SELECT id,batch_id FROM learning_batch_items').fetchone()
        result = self.batch()
        self.assertEqual('nothing_to_save', result['items'][0]['result']['status'])
        self.assertEqual([tuple(before) + ('done',)], [tuple(row) for row in self.db.execute(
            'SELECT id,batch_id,status FROM learning_batch_items')])
        self.assertEqual(1, after.status(self.db)['attempts_24h'])
        self.assertEqual(['reflect'], self.case.calls)

    def test_budget_race_does_not_spin_an_overdue_scheduler(self):
        from datetime import datetime, timedelta, timezone

        def competing_writer(folder):
            dispatch.start_preparation(folder, 'b' * 32)
            with learning.connection(self.case.config) as other, dispatch.automatic(
                    self.case.config, other, background=False):
                self.assertEqual('reserved', after.reserve_attempt(other, 'competing', 17))

        with patch.object(after, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            with self.assertRaisesRegex(dispatch.Deferred, 'deferred_budget'):
                self.batch(competing_writer)
            self.db.execute('UPDATE learning_automation_schedule SET last_started_at=NULL,next_due_at=NULL')
            self.db.commit()
            now = datetime.now(timezone.utc) + timedelta(hours=1)
            self.assertFalse(scheduler.ready(self.db, self.case.config, now=now))
            state = scheduler._inspect(self.db, self.case.config, {}, now.timestamp())
            self.assertEqual(after.budget_resume_at(self.db, now=now).timestamp(), state['next_due_at'])
            self.assertEqual([], self.case.calls)
            after.release_attempt(self.db, 'competing', 17)
            self.db.commit()
            self.assertTrue(scheduler.ready(self.db, self.case.config))
            self.assertEqual('done', self.batch(scheduled=True)['status'])
            self.assertEqual(1, self.db.execute('SELECT COUNT(*) FROM learning_batch_items').fetchone()[0])
            self.assertEqual(1, after.status(self.db)['attempts_24h'])
            self.assertEqual(['reflect'], self.case.calls)

    def run_reflect_until(self, stop):
        from scripts.learning_batch import run_batch
        from scripts.utils import digest, write_json

        def client(command, request, output, model, **kwargs):
            self.output = output
            if stop == 'mismatched-pending':
                dispatch.current().grant(lambda: None)
                write_json(output / 'run.json', {'status': 'preflight_error', 'error_code': 'service_unavailable',
                                                 'run_id': 'a' * 32})
                raise KeyboardInterrupt
            dispatch.current().grant(lambda: (output / 'request.pending.json').replace(output / 'request.json'))
            if stop == 'admitted':
                raise KeyboardInterrupt
            if stop == 'preflight-after-admission':
                write_json(output / 'run.json', {'status': 'preflight_error', 'error_code': 'service_unavailable',
                                                 'run_id': request['run_id']})
                return None, '', 1
            proposal = output / 'fixture'
            self.case.propose(request['prompt'], proposal, model,
                              output_schema=request['output_schema'], text_only=request['text_only'])
            (proposal / 'response.txt').replace(output / 'response.txt')
            if stop == 'response':
                raise KeyboardInterrupt
            receipt = {key: request[key] for key in ('run_id', 'harness', 'model', 'mode')}
            receipt.update(status='completed', evidence_hashes={'response.txt': digest(output / 'response.txt')})
            write_json(output / 'run.json', receipt)
            if stop == 'native':
                raise KeyboardInterrupt
            return None, '', 1

        def finish(*args, **kwargs):
            result = runtime._run_once(*args, **kwargs)
            if stop == 'preflight-after-admission':
                return result
            self.assertEqual('completed', result['status'])
            raise KeyboardInterrupt

        with (dispatch.automatic(self.case.config, self.db, background=True),
              patch.dict('os.environ', SKILLCRAFT_TEMP=str(self.case.project.parent)),
              patch.object(dispatch, 'run', side_effect=client),
              patch.object(runtime, 'run_model', side_effect=finish)):
            return run_batch(self.case.config, self.db, update=self.fail, after_turn_id=self.queue)

    def interrupt_reflect(self, stop='final'):
        with self.assertRaises(KeyboardInterrupt):
            self.run_reflect_until(stop)
        return self.output

    def test_scheduled_deadline_cannot_discard_a_finished_reflection(self):
        self.interrupt_reflect()
        self.db.execute('UPDATE learning_automation_schedule SET last_started_at=NULL,next_due_at=NULL')
        self.db.commit()
        self.assertEqual('done', self.batch(scheduled=True)['status'])
        self.assertEqual(1, self.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
        self.assertEqual(1, after.status(self.db)['attempts_24h'])
        self.assertEqual(['reflect'], self.case.calls)

    def assert_interrupted_reflection_blocked(self):
        from scripts import learning_worker

        first = self.batch()
        self.assertEqual('blocked', first['status'])
        self.assertIn('inspect', first['items'][0]['result']['candidate']['reason'].lower())
        self.assertEqual('not_due', learning_worker.work(self.case.config)['status'])
        self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
        self.assertFalse(learning.staged_candidates(self.case.config['state']))
        self.assertEqual(1, after.status(self.db)['attempts_24h'])
        self.assertEqual(['reflect'], self.case.calls)

    def test_reapproved_task_cannot_repeat_an_interrupted_model_call(self):
        self.check_reapproved_task(restore_first=True)

    def test_reapproval_before_recovery_cannot_repeat_an_interrupted_model_call(self):
        self.check_reapproved_task(restore_first=False)

    def check_reapproved_task(self, *, restore_first):
        self.interrupt_reflect('admitted')
        if restore_first:
            self.assertEqual('blocked', self.batch()['status'])
        self.case.config['automation']['harnesses']['codex']['model'] = 'another-approved-model'
        if not restore_first:
            batch = self.batch()
            self.assertEqual('blocked', batch['status'])
            result = batch['items'][0]['result']
            self.assertEqual('approval_changed', result['status'])
            self.assertEqual('interrupted', result['candidate']['model_failure']['category'])
        self.db.execute('UPDATE learning_automation_schedule SET last_started_at=NULL,next_due_at=NULL')
        self.db.commit()
        self.batch(scheduled=True)
        self.assertEqual([], self.case.calls)
        self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
        self.assertEqual(1, after.status(self.db)['attempts_24h'])

    def test_new_denial_before_a_saved_retry_cannot_release_the_admitted_attempt(self):
        from scripts.utils import digest, write_json

        output = self.interrupt_reflect('admitted')
        request = json.loads((output / 'request.json').read_text())
        batch, witness = self.db.execute('SELECT batch_id,witness FROM after_turn_attempts').fetchone()
        model = self.case.config['automation']['harnesses']['codex']['model']
        binding = retries._binding((self.db, batch, witness), request['prompt'], model, 'codex')
        write_json(output / 'run.json', {'status': 'timeout'})
        write_json(output / 'retry-pending.json', {'index': 0, 'binding': binding,
                                                 'response': digest(output / 'run.json')})

        changed = []

        def change_before_retry(folder):
            changed.append(folder)
            self.db.execute("UPDATE observations SET excerpt='Superseded outcome' WHERE kind='task'")

        result = self.batch(change_before_retry)
        self.assertEqual(changed, [output])
        failure = result['items'][0]['result']['candidate']['model_failure']
        self.assertEqual((failure['category'], failure['dispatch']), ('interrupted', 'unknown'))
        self.assertEqual(after.status(self.db)['attempts_24h'], 1)
        self.assertEqual(self.case.calls, [])

    def test_unmatched_interrupted_retry_cannot_start_a_new_batch_attempt(self):
        from scripts.utils import write_json

        output = self.interrupt_reflect('admitted')
        write_json(output / 'run.json', {'status': 'timeout'})
        write_json(output / 'retry-pending.json', {'index': 0, 'binding': 'different', 'response': 'different'})
        first = self.batch()
        self.assertEqual('blocked', first['status'])
        self.db.execute('UPDATE learning_automation_schedule SET last_started_at=NULL,next_due_at=NULL')
        self.db.commit()
        self.batch(scheduled=True)
        self.assertEqual([], self.case.calls)
        failure = first['items'][0]['result']['candidate']['model_failure']
        self.assertEqual(('interrupted', 'review_required'), (failure['category'], failure['retry']))
        self.assertEqual(1, after.status(self.db)['attempts_24h'])

    def test_response_without_receipt_is_not_a_lesson(self):
        self.interrupt_reflect('response')
        self.assert_interrupted_reflection_blocked()

    def test_native_receipt_is_not_a_finalized_reflection(self):
        self.interrupt_reflect('native')
        self.assert_interrupted_reflection_blocked()

    def test_malformed_reflection_receipt_is_not_a_retry(self):
        (self.interrupt_reflect() / 'run.json').write_text('[]')
        self.assert_interrupted_reflection_blocked()

    def test_reflection_requires_the_finalized_response(self):
        path = self.interrupt_reflect() / 'response.txt'
        path.write_text(path.read_text() + ' ')
        self.assert_interrupted_reflection_blocked()

    def test_reflection_requires_the_same_run(self):
        path = self.interrupt_reflect() / 'run.json'
        path.write_text(json.dumps({**json.loads(path.read_text()), 'run_id': 'a' * 32}))
        self.assert_interrupted_reflection_blocked()

    def test_reflection_requires_the_same_lesson_even_if_prompt_matches(self):
        from scripts.utils import digest, read_json, write_json

        output = self.interrupt_reflect()
        request, receipt = output / 'request.json', output / 'run.json'
        write_json(request, {**read_json(request), 'lesson_id': 'a' * 64})
        run = read_json(receipt)
        run['evidence_hashes']['request.json'] = digest(request)
        write_json(receipt, run)
        self.assert_interrupted_reflection_blocked()

    def test_preflight_with_a_saved_answer_cannot_refund_the_submission(self):
        path = self.interrupt_reflect() / 'run.json'
        path.write_text(json.dumps({'status': 'preflight_error', 'error_code': 'service_unavailable'}))
        self.assert_interrupted_reflection_blocked()

    def test_preflight_cannot_refund_an_admitted_request_without_an_answer(self):
        from scripts.utils import read_json, write_json

        output = self.interrupt_reflect('admitted')
        request = read_json(output / 'request.json')
        write_json(output / 'run.json', {'status': 'preflight_error', 'error_code': 'service_unavailable',
                                        'run_id': request['run_id']})
        first = self.batch()
        self.assertEqual('blocked', first['status'])
        self.assertEqual(1, first['resources']['summary']['unknown_outcomes'])
        self.assertEqual(1, after.status(self.db)['attempts_24h'])
        self.assertEqual([], self.case.calls)

    def test_conflicting_pending_request_does_not_authorize_retry(self):
        self.interrupt_reflect('mismatched-pending')
        self.assertEqual('blocked', self.batch()['status'])
        self.assertEqual(1, after.status(self.db)['attempts_24h'])
        self.assertEqual([], self.case.calls)

    def test_current_client_cannot_undo_its_grant_with_a_preflight_error(self):
        report = self.run_reflect_until('preflight-after-admission')
        self.assertEqual('blocked', report['status'])
        self.assertEqual(1, after.status(self.db)['attempts_24h'])
        self.assertEqual(1, report['resources']['summary']['unknown_outcomes'])


class InterruptedRevisionTests(TestCase):
    def setUp(self):
        from tests.test_learning_retry import LearningRetryTest

        f = self.fixture = LearningRetryTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.configuration['skills']['demo']['auto_apply'] = False
        f.configuration['automation'] = {
            'improve': True, 'reflect': True, 'auto_apply': False, 'ab_before_apply': True,
            'harnesses': {'codex': {'model': 'gpt-test'}}, 'periodic_review': {'enabled': False},
        }
        f.seed()
        self.db = self.enterContext(learning.connection(f.config))
        self.db.execute("DELETE FROM evidence WHERE kind='success'")
        self.db.commit()
        self.original = f.markdown.read_bytes()
        self.enterContext(patch.object(priority, 'foreground', return_value=set()))

    def batch(self, optimizer, quality):
        from scripts import learning_batch, learning_worker

        config = self.fixture.config
        with (dispatch.automatic(config, self.db, background=True),
              patch.object(learning_worker, 'run_model', side_effect=optimizer),
              patch.object(learning_worker, 'run_quality', side_effect=quality)):
            return learning_batch.run_batch(
                config, self.db, update=lambda *args: learning_worker.scheduled_candidate(config, self.db, *args))

    def test_resume_before_optimizer(self):
        def disconnect(prompt, output, model, **kwargs):
            dispatch.start_preparation(output, 'c' * 32)
            raise dispatch.Deferred('service_unavailable')

        with self.assertRaises(dispatch.Deferred):
            self.batch(disconnect, self.fail)
        self.assertEqual('done', self.batch(self.fixture.no_change, self.fail)['status'])
        self.assertEqual(['no_change'], [r[0] for r in self.db.execute('SELECT status FROM revisions')])
        self.assertEqual(self.original, self.fixture.markdown.read_bytes())

    def test_parent_finalized_result_replaces_a_second_optimizer_call(self):
        self.optimizer_recovery(corrupt=False)

    def test_partial_child_result_cannot_authorize_validation(self):
        self.optimizer_recovery(corrupt=True)

    def optimizer_recovery(self, *, corrupt):
        from scripts.compliance import runner_hash
        from scripts.utils import digest, write_json

        def finish(prompt, output, model, **kwargs):
            self.fixture.no_change(prompt, output, model)
            write_json(output / 'request.json', {
                'prompt': prompt, 'mode': 'optimizer', 'harness': 'codex', 'run_id': 'a' * 32,
                'model': runtime.model_ref(model, 'codex'), 'output': str(output),
            })
            run = {'harness': 'codex', 'run_id': 'a' * 32, 'status': 'completed'}
            if not corrupt:
                run['runner_hash'] = runner_hash('codex')
                run['evidence_hashes'] = {p: digest(output / p) for p in ('request.json', 'response.txt')}
            write_json(output / 'run.json', run)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.batch(finish, self.fail)
        self.batch(self.fail, self.fail)
        self.assertEqual(['blocked' if corrupt else 'no_change'], [
            r[0] for r in self.db.execute('SELECT status FROM revisions')])
        self.assertEqual(self.original, self.fixture.markdown.read_bytes())

    def test_prepared_proposal_survives_wait_before_first_validation(self):
        self.resume_validation(change=False)

    def test_saved_proposal_is_rechecked_before_validation(self):
        self.resume_validation(change=True)

    def test_denied_first_validation_can_restart_from_the_saved_proposal(self):
        self.resume_validation(change=False, client='denied')

    def test_an_issued_first_validation_is_not_replayed(self):
        self.resume_validation(change=False, client='issued')

    def test_loss_of_node_during_an_issued_validation_keeps_the_draft_for_review(self):
        def disconnected(*args, **kwargs):
            folder = args[2] / 'pilot' / 'case' / 'with_skill'
            dispatch.start_preparation(folder, 'c' * 32)
            (folder / 'request.pending.json').replace(folder / 'request.json')
            raise dispatch.Deferred('opencode_unavailable')

        report = self.batch(self.fixture.proposal, disconnected)
        self.assertEqual('awaiting_checks', report['status'])
        self.assertIn('OpenCode', report['items'][0]['result']['candidate']['reason'])
        self.assertEqual('not_due', self.batch(self.fail, self.fail)['status'])
        self.assertEqual(self.original, self.fixture.markdown.read_bytes())
        self.assertEqual(0, self.db.execute('SELECT SUM(consumed) FROM evidence').fetchone()[0])

    def test_an_unrelated_validation_diagnostic_blocks_replay(self):
        self.resume_validation(change=False, client='mismatch')

    def resume_validation(self, *, change, client=None):
        from pathlib import Path
        from scripts.learning_worker import proposal_record

        def stop(*args, **kwargs):
            if client:
                work = args[2] / 'pilot' / 'case' / 'with_skill'
                dispatch.start_preparation(work, 'c' * 32)
                (work / 'run.json').write_text(json.dumps({
                    'status': 'preflight_error', 'run_id': ('d' if client == 'mismatch' else 'c') * 32}))
                if client == 'issued':
                    (work / 'request.pending.json').replace(work / 'request.json')
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.batch(self.fixture.proposal, stop)
        path, = self.db.execute('SELECT path FROM revisions').fetchone()
        if change:
            proposal_record(Path(path)).write_text('{}')
        checked = []

        def validate(*args, **kwargs):
            self.assertFalse(args[2].exists())
            checked.append(True)
            raise ValueError('end at the independent check')

        result = self.batch(self.fail, validate)
        blocked = change or client in ('mismatch', 'issued')
        self.assertEqual([] if blocked else [True], checked)
        self.assertEqual('interrupted' if change else 'blocked', result['status'])
        self.assertEqual(1, self.db.execute('SELECT COUNT(*) FROM revisions').fetchone()[0])
        self.assertEqual(0, self.db.execute('SELECT SUM(consumed) FROM evidence').fetchone()[0])
        self.assertEqual(self.original, self.fixture.markdown.read_bytes())
