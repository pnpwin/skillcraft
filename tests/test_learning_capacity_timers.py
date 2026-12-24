"""Deferred work gets another chance between periodic bursts, subject to all normal checks."""
import fcntl
import os
from unittest import TestCase
from unittest.mock import patch

from scripts import learning, learning_agent_lifecycle as lifecycle, learning_launchagent as agent
from scripts import learning_scheduler as scheduler, learning_timing_store as timing
from tests import test_learning_foreground as fixture


class AdaptiveRecheckTests(TestCase):
    def setUp(self):
        self.f = fixture.ForegroundTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.wake = self.f.f.wake
        self.config = self.f.target
        self.registry = scheduler.registry
        self.key = self.registry.key(self.registry.scope(self.config))
        self.mode = self.enterContext(patch.object(lifecycle, 'scheduler_mode', return_value='autonomous'))

    def stop(self):
        with learning.connection(self.f.source) as db:
            timing.discard(db, ('opencode', 'session', 'active'))

    def test_idle_timer_rechecks_between_bursts_without_advancing_a_new_idle_deadline(self):
        self.mode.return_value = 'standard'
        self.f.f.agent.return_value = False
        delays = []

        def advance(seconds):
            delays.append(seconds)
            if len(delays) == 1:
                self.f.advance(seconds)
                self.f.start(self.f.source)
            elif len(delays) == 2:
                self.wake.assert_not_called()
                self.assertEqual('foreground_active', scheduler.status(self.config)['reason'])
                self.stop()
                self.f.advance(seconds)
            else:
                return False
            return True

        with (learning.private_worker_file(self.config['state'] / 'timer.lock') as lock,
              patch.object(scheduler, '_wait_for_idle', side_effect=advance)):
            scheduler.serve(self.config['root'], None, os.dup(lock.fileno()))
        self.assertEqual(delays[::2], [60, 60])
        self.assertTrue(0 < delays[1] < scheduler.WATCH_INTERVAL_SECONDS)
        self.wake.assert_called_once_with(self.config, scheduler=True)

    def check_idle_gap(self, busy):
        self.mode.return_value = 'standard'
        self.f.f.agent.return_value = False
        self.f.start(self.f.source)
        first_check = self.f.f.now + 60

        def advance(delay):
            if self.wake.called or self.f.f.now >= first_check + 600:
                return False
            self.assertGreater(delay, 0)
            self.f.advance(delay)
            elapsed = self.f.f.now - first_check
            if not busy(elapsed):
                self.stop()
            return True

        with (learning.private_worker_file(self.config['state'] / 'timer.lock') as lock,
              patch.object(scheduler, '_wait_for_idle', side_effect=advance)):
            scheduler.serve(self.config['root'], None, os.dup(lock.fileno()))
        self.wake.assert_called_once_with(self.config, scheduler=True)
        self.assertFalse(busy(self.f.f.now - first_check))

    def test_idle_timer_finds_recurring_gaps_after_a_long_hold(self):
        self.check_idle_gap(lambda t: t < 240 or 5 <= t % 10 < 7)

    def test_idle_timer_does_not_repeat_the_longest_delay(self):
        # A retry based only on the second modulo 59 can stay on +59 forever.
        self.f.advance(15)  # First check at 1800000136.
        self.check_idle_gap(lambda t: t % 59 < 2)

    def test_login_recheck_can_reach_the_second_half_of_a_minute(self):
        self.f.start(self.f.source)
        for _ in range(10):
            report = scheduler.tick()
            self.wake.assert_not_called()
            delay = scheduler.recheck_delay(report)
            self.assertTrue(0 < delay < agent.INTERVAL_SECONDS)
            self.f.advance(delay)
            if delay >= 33:
                self.stop()
            scheduler.tick(_retry_only=True)
            if self.wake.called:
                self.assertGreaterEqual(delay, 33)
                break
            self.f.advance(agent.INTERVAL_SECONDS - delay)
        self.wake.assert_called_once_with(self.config, scheduler=True)

    def test_login_pass_reaches_both_waiting_projects_despite_an_earlier_capacity_check(self):
        other = self.f.scope('peer', queued=True)
        slot = self.f.scope('slot', queued=True)
        holder = self.f.scope('holder')
        for scope in (slot, holder):
            scope['automation']['harnesses']['opencode']['model'] = 'another/demo'
        self.f.start(self.f.source)
        scheduler.tick()
        self.f.advance(61)
        with self.registry.edit() as records:
            for scope, minutes in ((self.config, 4), (other, 24), (slot, 5)):
                key = self.registry.key(self.registry.scope(scope))
                records[key]['capacity_wait_at'] = self.f.f.now - minutes * 60

        with learning.private_worker_file(holder['state'] / 'worker.lock') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for _ in range(10):
                report = scheduler.tick()
                reasons = [row['reason'] for row in report['scopes']]
                self.assertEqual(reasons.count('foreground_active'), 2)
                self.assertIn('tick_capacity', reasons)
                delay = scheduler.recheck_delay(report)
                self.f.advance(delay)
                if delay >= 33:
                    break
                scheduler.tick(_retry_only=True)
                self.wake.assert_not_called()
                self.f.advance(agent.INTERVAL_SECONDS - delay)
        self.assertGreaterEqual(delay, 33)
        self.stop()
        retry = scheduler.tick(_retry_only=True)
        self.assertCountEqual([row['reason'] for row in retry['scopes']], ['started', 'started', 'tick_capacity'])
        self.wake.assert_any_call(slot, scheduler=True)

    def test_a_manual_tick_does_not_sleep_and_only_the_previous_hold_can_be_rechecked(self):
        self.f.start(self.f.source)
        with patch.object(scheduler.time, 'sleep', side_effect=AssertionError('manual tick slept')):
            report = scheduler.tick()
        delay = scheduler.recheck_delay(report)
        self.assertTrue(0 < delay < scheduler.WATCH_INTERVAL_SECONDS)
        self.stop()
        self.assertFalse(scheduler.tick(_retry_only=True)['scopes'])
        self.f.advance(delay)
        second = scheduler.tick(_retry_only=True)
        self.assertEqual([row['reason'] for row in second['scopes']], ['started'])
        self.assertFalse(scheduler.tick(_retry_only=True)['scopes'])
        self.wake.assert_called_once_with(self.config, scheduler=True)

    def test_same_project_activity_always_restarts_the_approved_quiet_period(self):
        self.f.start(self.f.source)
        report = scheduler.tick()
        self.stop()
        self.f.start(self.config, turn='new')
        self.f.advance(scheduler.recheck_delay(report))
        self.assertEqual(scheduler.tick(_retry_only=True)['scopes'][0]['reason'], 'idle_wait')
        self.wake.assert_not_called()

    def test_older_deferral_beats_newer_work_but_not_revocation(self):
        self.f.start(self.f.source)
        self.f.tick('foreground_active')
        first = self.registry.read()[self.key]['capacity_wait_at']
        self.f.advance(61)
        self.f.tick('foreground_active')
        self.assertEqual(first, self.registry.read()[self.key]['capacity_wait_at'])
        self.stop()
        other = self.f.scope('a', queued=True)
        with learning.connection(other) as db:
            scheduler.record_live_stop(db)
        self.f.advance(61)
        self.f.tick('started')
        self.wake.assert_called_once_with(self.config, scheduler=True)
        self.assertIsNone(self.registry.read()[self.key]['capacity_wait_at'])
        other['learning_permissions'] = {'background': False}
        self.f.advance(61)
        self.assertEqual(scheduler.tick(_retry_only=True)['scopes'][0]['reason'], 'policy_unavailable_or_disabled')
        self.wake.assert_called_once()

    def test_busy_timer_keeps_the_older_deferral_first_on_retry(self):
        self.f.start(self.f.source)
        self.f.tick('foreground_active')
        self.f.advance(138)
        other = self.f.scope('peer', queued=True)
        scheduler.tick()
        self.f.advance(61)
        scheduler.tick()
        self.f.advance(61)
        before = self.registry.read()[self.key]
        self.assertEqual(self.f.f.now - before['capacity_wait_at'], 260)
        status = scheduler.status(self.config)
        self.assertEqual(status['resume_when'], 'foreground_clear')
        with learning.private_worker_file(self.config['state'] / 'timer.lock') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for dry in (True, False):
                self.f.tick('timer_busy', dry=dry)
                self.assertEqual(self.registry.read()[self.key], before)
                self.assertEqual(scheduler.status(self.config), status)
        self.wake.assert_not_called()
        self.stop()
        self.f.advance(61)
        retry = scheduler.tick(_retry_only=True)
        self.assertEqual([(r['root'], r['reason']) for r in retry['scopes']],
                         [(str(self.config['root']), 'started'), (str(other['root']), 'tick_capacity')])
        self.assertIsNone(self.registry.read()[self.key]['capacity_wait_at'])
        self.assertNotIn('resume_when', scheduler.status(self.config))
        self.assertFalse(scheduler.tick(_retry_only=True)['scopes'])
        self.wake.assert_called_once_with(self.config, scheduler=True)

    def test_busy_timer_cannot_replace_the_owners_decision_at_the_same_time(self):
        self.f.start(self.f.source)
        self.f.tick('foreground_active')
        stale = self.registry.read()[self.key]
        self.f.advance(61)
        self.f.start(self.config, turn='new')
        self.f.tick('idle_wait')
        owner = self.registry.read()[self.key]
        self.assertIsNone(owner['capacity_wait_at'])
        with learning.private_worker_file(self.config['state'] / 'timer.lock') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            row, = scheduler._tick({self.key: stale}, dry_run=False)
            self.assertEqual(row['reason'], 'timer_busy')
        self.assertEqual(self.registry.read()[self.key], owner)
        self.wake.assert_not_called()

    def launch(self, change=None):
        self.f.start(self.f.source)
        report = scheduler.tick()
        home = self.f.f.home
        source = home / lifecycle.STATE / ('runtime-' + 'f' * 64)
        args = [str(source / 'scripts/learning.py'), 'scheduler-tick']

        def next_pass(seconds):
            self.assertTrue(0 < seconds < scheduler.WATCH_INTERVAL_SECONDS)
            with self.registry.lock('tick.lock') as acquired:
                self.assertTrue(acquired)
            self.f.advance(seconds)
            self.stop()
            if change == 'disabled':
                self.mode.return_value = 'standard'
            elif change == 'reinstalled':
                installed.return_value = (None, ['replacement', 'scheduler-tick'])

        with (patch.object(agent, '_home', return_value=home), patch.object(agent, 'SOURCE', source),
              patch.object(lifecycle, '_personal', return_value=True),
              patch.object(agent, '_installed', return_value=(None, args)) as installed,
              patch.object(agent, '_validate_job') as validate, patch.object(lifecycle, '_maintenance'),
              patch.object(lifecycle, '_timers'), patch.object(lifecycle, '_atomic') as receipt,
              patch.object(scheduler.time, 'sleep', side_effect=next_pass) as delay):
            lifecycle.after_tick(report)
        receipt.assert_called_once()
        delay.assert_called_once()
        return validate

    def test_verified_job_has_one_extra_pass_after_reporting_success(self):
        self.launch().assert_called_once()
        self.wake.assert_called_once_with(self.config, scheduler=True)

    def test_switching_off_the_installed_job_cancels_the_recheck(self):
        self.launch('disabled').assert_not_called()
        self.wake.assert_not_called()

    def test_replacement_job_cancels_the_recheck(self):
        self.launch('reinstalled').assert_not_called()
        self.wake.assert_not_called()
