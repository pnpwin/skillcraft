"""Verify LaunchAgent failover against disposable registrations and journals."""
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import learning, learning_after_turn, learning_agent_lifecycle, learning_launchagent
from scripts import learning_scheduler as scheduler
from scripts.learning_scheduler import registry


class SchedulerFailoverTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}))
        self.now = 1800000000
        self.allowed = self.enterContext(patch.object(learning_agent_lifecycle, 'watch_allowed', return_value=True))
        self.failure = self.enterContext(patch.object(learning_agent_lifecycle, 'report_failure'))
        self.entry = self.enterContext(patch.object(learning_launchagent, 'watch_entry', create=True, return_value=None))
        runtime = self.home / learning_agent_lifecycle.STATE / ('runtime-' + 'f' * 64)
        self.enterContext(patch.object(scheduler, '__file__', str(runtime / 'scripts/learning_scheduler.py')))
        self.enterContext(patch.object(learning_launchagent, '_verify_runtime'))
        self.agent = self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=True))
        self.enterContext(patch.object(scheduler.time, 'time', side_effect=lambda: self.now))
        self.wake = self.enterContext(patch.object(learning, 'wake', return_value=object()))
        root = self.home / 'project'
        root.mkdir()
        self.config = {'root': root, 'state': learning.learning_state(root), 'scope': 'project',
                       'activity_v1': True, 'continuous_v1': True,
                       'automation': {'reflect': True, 'scheduler': {'enabled': True, 'idle_minutes': 1}}}
        self.load = self.enterContext(patch.object(scheduler, '_load', return_value=self.config))
        with learning.connection(self.config) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES('test','a','1','assistant','{}')")
            learning_after_turn.ensure_schema(db)
            stamp = scheduler._timestamp(self.now).isoformat()
            db.execute(
                "INSERT INTO after_turn_queue(witness,topic,row_ids,source_harness,source_session,"
                "source_turn,created_at,updated_at) VALUES('completed-activity:sample','sample','[]','test','a','1',?,?)",
                (stamp, stamp),
            )

    def run_watch(self, sleep):
        with (scheduler._watch_file(os.O_CREAT | os.O_WRONLY) as lock,
              patch.object(scheduler.time, 'sleep', side_effect=sleep)):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            scheduler.watch(os.dup(lock.fileno()))

    def test_native_activity_arms_one_detached_watcher(self):
        self.entry.return_value = Path(scheduler.__file__).with_name('learning.py')
        with ExitStack() as stack:
            def detach(command, **kwargs):
                descriptor, = kwargs['pass_fds']
                stack.enter_context(os.fdopen(os.dup(descriptor), 'wb'))

            spawn = stack.enter_context(patch.object(scheduler.subprocess, 'Popen', side_effect=detach))
            scheduler.start(self.config)
            self.assertTrue(scheduler.ensure_fallback())
            spawn.assert_called_once()
            command, = spawn.call_args.args
            self.assertEqual('scheduler-watch', command[-2])
            self.assertTrue(spawn.call_args.kwargs['start_new_session'])
            self.assertFalse((self.config['state'] / 'timer.lock').exists())
            self.assertEqual(0o600, (registry.directory() / 'fallback.lock').stat().st_mode & 0o777)

    def test_healthy_standby_wakes_due_work_after_failure_without_native_activity(self):
        scheduler.register(self.config)
        scheduler._note_activity(self.config)
        original_activity = self.now
        sleeps = []

        def advance(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 1:
                self.wake.assert_not_called()
                self.failure.assert_not_called()
                self.assertFalse((self.config['state'] / 'timer.lock').exists())
                with registry.lock('tick.lock') as acquired:
                    self.assertTrue(acquired)
                self.agent.return_value = False
            elif len(sleeps) == 2:
                self.wake.assert_called_once_with(self.config, scheduler=True)
                self.failure.assert_called_once_with()
                self.agent.return_value = True
            else:
                self.allowed.return_value = False
            self.now += seconds

        self.run_watch(advance)
        self.assertEqual([60, 60, 60], sleeps)
        self.wake.assert_called_once_with(self.config, scheduler=True)
        self.failure.assert_called_once_with()
        record, = registry.read().values()
        self.assertEqual(original_activity, record['last_activity_at'])
        self.assertEqual(original_activity + 60, record['last_started_at'])

    def test_intentional_switch_to_standard_during_notification_prevents_fallback_tick(self):
        scheduler.register(self.config)
        scheduler._note_activity(self.config)
        self.now += 60
        self.agent.return_value = False
        self.failure.side_effect = lambda: setattr(self.allowed, 'return_value', False)
        self.run_watch(Mock())
        self.failure.assert_called_once_with()
        self.wake.assert_not_called()
        record, = registry.read().values()
        self.assertNotIn('last_check_at', record)

    def test_revoked_scope_stops_watch(self):
        scheduler.register(self.config)
        self.load.return_value = None
        self.agent.return_value = False
        sleep = Mock()
        self.run_watch(sleep)
        sleep.assert_not_called()
        self.failure.assert_not_called()
        self.wake.assert_not_called()

    def test_verified_runtime_change_hands_over_inherited_lock(self):
        scheduler.register(self.config)
        runtime = self.home / learning_agent_lifecycle.STATE / ('runtime-' + 'e' * 64)
        entry = runtime / 'scripts/learning.py'
        self.entry.return_value = entry

        def handover(executable, command):
            self.assertEqual(sys.executable, executable)
            self.assertEqual(str(learning_launchagent._verifier(entry)), command[-4])
            self.assertEqual([str(entry), 'scheduler-watch'], command[-3:-1])
            self.assertTrue(os.get_inheritable(int(command[-1])))
            raise OSError('synthetic exec failure')

        with patch.object(scheduler.os, 'execv', side_effect=handover) as launch:
            self.run_watch(lambda _: setattr(self.allowed, 'return_value', False))
        launch.assert_called_once()
        self.wake.assert_not_called()

    def test_tampered_private_snapshot_warns_and_runs_no_scope_work(self):
        scheduler.register(self.config)
        runtime = self.home / learning_agent_lifecycle.STATE / ('runtime-' + 'e' * 64)
        self.agent.return_value = False
        with (patch.object(scheduler, '__file__', str(runtime / 'scripts/learning_scheduler.py')),
              patch.object(learning_launchagent, '_verify_runtime', side_effect=ValueError('snapshot changed'))):
            self.run_watch(Mock())
        self.failure.assert_called_once_with(unavailable=True)
        self.load.assert_not_called()
        self.wake.assert_not_called()

    def test_bad_snapshot_transfers_lock_to_matching_plugin_without_running_it_in_damaged_runtime(self):
        scheduler.register(self.config)
        runtime = self.home / learning_agent_lifecycle.STATE / ('runtime-' + 'e' * 64)
        fallback = self.home / 'plugin/scripts/learning.py'
        with (patch.object(scheduler, '__file__', str(runtime / 'scripts/learning_scheduler.py')),
              patch.object(learning_launchagent, '_verify_runtime', side_effect=ValueError('snapshot changed')),
              patch.object(learning_agent_lifecycle, 'fallback_entry', return_value=fallback),
              patch.object(scheduler, '_handover_watch', side_effect=SystemExit) as switch):
            with self.assertRaises(SystemExit):
                self.run_watch(Mock())
        self.assertEqual(switch.call_args.args[0], fallback)
        self.load.assert_not_called()
        self.wake.assert_not_called()

    def test_other_file_descriptor_cannot_run_watch(self):
        scheduler.register(self.config)
        self.agent.return_value = False
        with scheduler._watch_file(os.O_CREAT | os.O_WRONLY), tempfile.TemporaryFile() as other:
            scheduler.watch(os.dup(other.fileno()))
        self.failure.assert_not_called()
        self.wake.assert_not_called()

    def test_rearm_standard_timer_keeps_original_activity(self):
        scheduler.register(self.config)
        scheduler._note_activity(self.config)
        before = registry.read()
        self.now += 60
        self.agent.return_value = False
        self.allowed.return_value = False
        with patch.object(scheduler.subprocess, 'Popen') as spawn:
            scheduler.rearm_idle_timers()
            spawn.assert_called_once()
            self.assertIn('idle-timer', spawn.call_args.args[0])
        self.assertEqual(before, registry.read())

    def test_existing_timer_releases_journal_for_healthy_launchagent_before_full_idle(self):
        self.config['automation']['scheduler']['idle_minutes'] = 5
        scheduler.register(self.config)
        self.agent.return_value = False
        lock_path = self.config['state'] / 'timer.lock'

        def healthy(_seconds):
            self.agent.return_value = True

        with (learning.private_worker_file(lock_path) as lock,
              patch.object(scheduler.time, 'sleep', side_effect=healthy) as sleep):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            scheduler.serve(self.config['root'], None, os.dup(lock.fileno()))
        sleep.assert_called_once_with(60)
        self.wake.assert_not_called()


if __name__ == '__main__':
    unittest.main()
