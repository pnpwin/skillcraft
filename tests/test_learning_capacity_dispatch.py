"""Real local runner handoffs, including a parent that exits before its client."""
from contextlib import closing
import os
import subprocess
import sys
import tempfile
from unittest import TestCase
from unittest.mock import patch

from scripts import learning_after_turn as after, learning_capacity as capacity, learning_dispatch as dispatch
from scripts import learning_scheduler as scheduler, learning_timing_store as store, runtime
from scripts.learning_capacity_signals import Advice
from tests import test_learning_dispatch as fixture


SHARED = store._tag('provider', 'shared')
OTHER = store._tag('provider', 'independent')
TWO = Advice(2, 'healthy_overlap')


class SlotTests(TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))

    def ticket(self):
        return self.enterContext(closing(capacity.Ticket()))

    def test_cooldown_covers_an_unknown_provider_on_either_side(self):
        for basis, duration in (('provider_throttled', scheduler.RETRY_DELAYS[0]),
                                ('provider_failure', scheduler.WATCH_INTERVAL_SECONDS)):
            for failed, route in ((SHARED, None), (None, SHARED), (None, None)):
                with self.subTest(basis=basis, failed=failed, route=route), \
                        closing(capacity.Ticket()) as first, closing(capacity.Ticket()) as second, \
                        patch.object(capacity.time, 'monotonic_ns', return_value=1_000_000_000) as now:
                    self.assertIsNone(first.check(failed, Advice()))
                    first.backoff(basis)
                    now.return_value += duration * 1_000_000_000 - 1
                    self.assertEqual(second.check(route, TWO), basis)
                    self.assertFalse(second.running)
                    now.return_value += 1
                    self.assertIsNone(second.check(route, TWO))

    def test_fifo_coalesces_rechecks_and_skips_an_independent_provider(self):
        first, second, third, other = (self.ticket() for _ in range(4))
        self.assertIsNone(first.check(SHARED, Advice()))
        self.assertIsNone(first.check(SHARED, Advice()))
        self.assertEqual(second.check(SHARED, Advice()), 'provider_capacity')
        self.assertIsNone(other.check(OTHER, Advice()))
        self.assertEqual(third.check(SHARED, Advice()), 'provider_capacity')
        first.close()
        self.assertEqual(third.check(SHARED, Advice()), 'provider_capacity')
        self.assertIsNone(second.check(SHARED, Advice()))
        second.yield_slot()
        self.assertIsNone(third.check(SHARED, Advice()))

    def test_shrink_counts_either_surviving_slot_and_unknown_route(self):
        first, second, third = (self.ticket() for _ in range(3))
        self.assertIsNone(first.check(SHARED, TWO))
        self.assertIsNone(second.check(SHARED, TWO))
        self.assertEqual(third.check(SHARED, TWO), 'provider_capacity')
        first.close()
        self.assertEqual(third.check(SHARED, Advice()), 'provider_capacity')
        self.assertEqual(third.check(None, TWO), 'provider_capacity')
        second.close()
        self.assertIsNone(third.check(None, Advice()))
        self.assertEqual(self.ticket().check(OTHER, TWO), 'provider_capacity')

    def test_client_descriptor_guards_slot_after_parent_close_then_is_reclaimed(self):
        first, next_call = self.ticket(), self.ticket()
        self.assertIsNone(first.check(SHARED, Advice()))
        with subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import sys; sys.stdin.buffer.read(1)'],
                              stdin=subprocess.PIPE, pass_fds=(first.fd,)) as client:
            try:
                first.close()
                self.assertEqual(next_call.check(SHARED, Advice()), 'provider_capacity')
                self.assertTrue(first.path.exists())
            finally:
                client.communicate(b'+', timeout=10)
        self.assertEqual(client.returncode, 0)
        self.assertIsNone(next_call.check(SHARED, Advice()))
        self.assertFalse(first.path.exists())

    def test_failed_transition_keeps_the_last_slot_and_client_cannot_rewrite_it(self):
        first, other, same = (self.ticket() for _ in range(3))
        first.check(SHARED, Advice())
        before = first.path.read_bytes()
        with self.assertRaises(OSError):
            os.pwrite(first.fd, b'idle', 0)
        with patch.object(os, 'pwrite', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            first.yield_slot()
        self.assertEqual(before, first.path.read_bytes())
        self.assertEqual(same.check(SHARED, Advice()), 'provider_capacity')
        self.assertIsNone(other.check(OTHER, Advice()))

    def test_short_write_and_interrupted_selector_preserve_previous_admission(self):
        first, other, same = (self.ticket() for _ in range(3))
        first.check(SHARED, Advice())
        original = os.pwrite

        for fail_at in ('payload', 'selector'):
            def partial(fd, data, offset):
                if offset == 0:
                    return 0
                return original(fd, data[:7] if fail_at == 'payload' else data, offset)

            with self.subTest(fail_at=fail_at):
                with patch.object(os, 'pwrite', side_effect=partial), self.assertRaises(OSError):
                    first.yield_slot()
                self.assertEqual(same.check(SHARED, Advice()), 'provider_capacity')
                self.assertIsNone(other.check(OTHER, Advice()))
        first.yield_slot()
        self.assertIsNone(same.check(SHARED, Advice()))

    def test_oversized_file_with_a_valid_prefix_is_preserved(self):
        first, other = self.ticket(), self.ticket()
        path = first.path.with_name('capacity.' + 'f' * 32)
        content = first.path.read_bytes() + b'  trailing'
        path.write_bytes(content)
        path.chmod(0o600)
        self.assertIsNone(other.check(OTHER, Advice()))
        self.assertEqual(path.read_bytes(), content)

    def test_dead_waiter_does_not_take_a_turn_and_unrelated_files_survive(self):
        first, abandoned, next_call = (self.ticket() for _ in range(3))
        other = first.path.with_name('capacity.other')
        other.write_text('leave me alone')
        first.check(SHARED, Advice())
        self.assertEqual(abandoned.check(SHARED, Advice()), 'provider_capacity')
        abandoned.file.close()  # No normal cleanup.
        first.close()
        self.assertIsNone(next_call.check(SHARED, Advice()))
        self.assertFalse(abandoned.path.exists())
        self.assertEqual(other.read_text(), 'leave me alone')

    def test_foreign_file_or_replacement_cannot_be_a_ticket(self):
        first, other = self.ticket(), self.ticket()
        first.path.chmod(0o644)
        with self.assertRaises(ValueError):
            other.check(SHARED, Advice())
        first.path.chmod(0o600)
        target = first.path.with_name('existing')
        target.write_text('untouched')
        first.path.rename(first.path.with_suffix('.moved'))
        first.path.symlink_to(target)
        with self.assertRaises(ValueError):
            first.check(SHARED, Advice())
        with self.assertRaises(OSError):
            other.check(SHARED, Advice())
        self.assertEqual(target.read_text(), 'untouched')


class ChannelCapacityTests(TestCase):
    def setUp(self):
        self.f = fixture.DispatchTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.blocker = self.enterContext(closing(capacity.Ticket()))
        self.assertIsNone(self.blocker.check(SHARED, Advice()))
        self.assertEqual('reserved', after.reserve_attempt(self.f.db, 'task', 1))

    def test_codex_without_provider_waits_for_a_known_throttle_before_spending_an_attempt(self):
        self.blocker.backoff('provider_throttled')

        def release(_):
            self.assertEqual(self.f.count(), 0)
            self.assertFalse(self.f.db.in_transaction)
            self.assertFalse((self.f.output / 'sent-0').exists())
            self.assertEqual(scheduler.status(self.f.config)['dispatch_state'], 'provider_throttled')
            self.blocker.close()

        with patch.object(dispatch, 'sleep', side_effect=release) as slept:
            self.assertEqual((0, 1), self.f.run_child(harness='codex'))
        slept.assert_called_once()
        self.assertEqual(self.f.count(), 1)
        self.assertEqual(scheduler.status(self.f.config)['dispatch_state'], 'resumed')

    def test_resolved_route_waits_without_a_charge_or_a_journal_lock(self):
        def release(_):
            self.assertEqual(self.f.count(), 0)
            self.assertFalse(self.f.db.in_transaction)
            self.assertFalse((self.f.output / 'request.json').exists())
            status = scheduler.status(self.f.config)
            self.assertEqual(status['dispatch_state'], 'provider_capacity')
            self.assertEqual(status['dispatch_resume_when'], 'provider_capacity')
            self.blocker.close()

        with patch.object(dispatch, 'sleep', side_effect=release) as slept:
            self.assertEqual((0, 1), self.f.run_child(harness='codex', request=f'?{SHARED}\n'.encode()))
        slept.assert_called_once()
        self.assertEqual(self.f.count(), 1)
        self.assertEqual(scheduler.status(self.f.config)['dispatch_state'], 'resumed')

    def test_status_tracks_a_live_prompt_arriving_during_a_capacity_hold(self):
        seen = []

        def resume(_):
            seen.append(scheduler.status(self.f.config)['dispatch_state'])
            if len(seen) == 1:
                self.f.fixture.start(self.f.fixture.source)
                self.blocker.close()
            elif len(seen) == 2:
                self.f.stop()
            else:
                self.fail('unexpected extra hold')

        with patch.object(dispatch, 'sleep', side_effect=resume):
            self.assertEqual((0, 1), self.f.run_child())
        self.assertEqual(seen, ['provider_capacity', 'foreground_active'])
        self.assertEqual(self.f.count(), 1)

    def test_permission_lost_during_capacity_hold_does_not_spend_an_attempt(self):
        withdrawn = False

        def consent():
            if withdrawn:
                raise runtime.ModelLaunchDenied('Withdrawn while queued')

        def withdraw(_):
            nonlocal withdrawn
            self.blocker.close()
            withdrawn = True

        with (runtime.model_consent(consent), patch.object(dispatch, 'sleep', side_effect=withdraw),
              self.assertRaisesRegex(runtime.ModelLaunchDenied, 'Withdrawn while queued')):
            self.f.run_child()
        self.assertEqual(self.f.count(), 0)
        self.assertFalse((self.f.output / 'sent-0').exists())
        self.assertEqual(scheduler.status(self.f.config)['dispatch_state'], 'stopped')

    def test_live_turn_still_wins_with_two_slots_available(self):
        self.f.fixture.start(self.f.fixture.source)
        with (patch('scripts.learning_capacity_signals.Signals.advice', return_value=TWO),
              patch.object(dispatch, 'sleep', side_effect=lambda _: self.f.stop()) as slept):
            self.assertEqual((0, 1), self.f.run_child())
        slept.assert_called_once()
        self.assertEqual(1, self.f.count())

    def test_user_arrival_during_final_measurements_preempts_the_prepared_call(self):
        self.arrival_race(dispatch.signals.Signals, 'observe')

    def test_user_arrival_during_final_slot_check_preempts_the_prepared_call(self):
        self.arrival_race(capacity.Ticket, 'check')

    def arrival_race(self, owner, name):
        self.blocker.close()
        original = getattr(owner, name)
        arrivals = []

        def observed(instance, *args, **kwargs):
            result = original(instance, *args, **kwargs)
            if not arrivals and (self.f.output / 'request.json').exists():
                self.f.fixture.start(self.f.fixture.source)
                arrivals.append(True)
            return result

        def held(_):
            self.assertFalse((self.f.output / 'sent-0').exists())
            self.assertFalse((self.f.output / 'request.json').exists())
            self.assertEqual(self.f.count(), 0)
            self.assertFalse(self.f.db.in_transaction)
            self.f.stop()

        with (patch.object(owner, name, observed), patch.object(dispatch, 'sleep', side_effect=held) as slept):
            self.assertEqual((0, 1), self.f.run_child())
        self.assertEqual(arrivals, [True])
        slept.assert_called_once()
        self.assertEqual(1, self.f.count())

    def test_new_pressure_after_reservation_refunds_then_rechecks(self):
        self.blocker.close()
        # A hold is discovered during the post-reservation check, then
        # confirmed on entering the wait loop after the refund.
        hold = Advice(basis='provider_failure', delay_ms=1000)
        advice = [Advice(), hold, hold, Advice(), Advice()]

        def held(_):
            self.assertFalse((self.f.output / 'request.json').exists())
            self.assertEqual(self.f.count(), 0)
            self.assertFalse(self.f.db.in_transaction)

        with (patch('scripts.learning_capacity_signals.Signals.advice', side_effect=advice),
              patch.object(dispatch, 'sleep', side_effect=held) as slept):
            self.assertEqual((0, 1), self.f.run_child())
        slept.assert_called_once()
        self.assertEqual(1, self.f.count())

    def test_rate_limit_precedes_flush_and_does_not_slide_or_block_other_providers(self):
        self.blocker.close()

        def run(*args, **kwargs):
            self.assertEqual((0, 1), self.f.run_child())
            return {'status': 'rate_limited'}

        with patch.object(capacity.time, 'monotonic_ns', return_value=1_000_000_000) as now:
            dispatch.run_attempt(run, 'private', self.f.output, 'shared/demo')
            with closing(capacity.Ticket()) as next_call, closing(capacity.Ticket()) as other:
                self.assertIsNone(other.check(OTHER, Advice()))
                self.assertEqual(next_call.check(SHARED, TWO), 'provider_throttled')
                now.return_value += (scheduler.RETRY_DELAYS[0] - 1) * 1_000_000_000
                self.assertEqual(next_call.check(SHARED, TWO), 'provider_throttled')
                now.return_value += 1_000_000_000
                self.assertIsNone(next_call.check(SHARED, Advice()))
        self.assertEqual(1, self.f.count())
