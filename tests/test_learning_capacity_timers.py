"""Deferred work gets another chance between periodic bursts, subject to all normal checks."""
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
