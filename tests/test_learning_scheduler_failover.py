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
        self.mode = self.enterContext(patch.object(learning_agent_lifecycle, 'scheduler_mode', return_value='autonomous'))
        self.failure = self.enterContext(patch.object(learning_agent_lifecycle, 'report_failure'))
        self.entry = self.enterContext(patch.object(learning_launchagent, 'watch_entry', create=True, return_value=None))
        self.python = self.home / 'verified-python'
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
        self.entry.return_value = learning_launchagent.WatchEntry(self.python, Path(scheduler.__file__).with_name('learning.py'))
        with ExitStack() as stack:
            def detach(command, **kwargs):
                descriptor, = kwargs['pass_fds']
                stack.enter_context(os.fdopen(os.dup(descriptor), 'wb'))

            spawn = stack.enter_context(patch.object(scheduler.subprocess, 'Popen', side_effect=detach))
            scheduler.start(self.config)
            self.assertTrue(scheduler.ensure_fallback())
            spawn.assert_called_once()
            command, = spawn.call_args.args
            self.assertEqual(command[0], str(self.python))
            self.assertEqual('scheduler-watch', command[-2])
            self.assertTrue(spawn.call_args.kwargs['start_new_session'])
            self.assertFalse((self.config['state'] / 'timer.lock').exists())
            self.assertEqual(0o600, (registry.directory() / 'fallback.lock').stat().st_mode & 0o777)

    def test_shared_watcher_and_rearmed_timers_use_only_login_job_environment(self):
        self.entry.return_value = learning_launchagent.WatchEntry(self.python, Path(scheduler.__file__).with_name('learning.py'))
        expected = learning_launchagent._job(self.home, self.home, Path(sys.executable),
                                             self.entry.return_value.script)['ProgramArguments']
        clean = dict(item.split('=', 1) for item in expected[2:4])
        with (patch.dict(os.environ, {'SKILLCRAFT_CODEX_HOME': '/synthetic/other-profile',
                                     'PYTHONPATH': '/synthetic/other-python'}),
              patch.object(scheduler.subprocess, 'Popen') as spawn):
            scheduler.start(self.config)
            self.mode.return_value = 'standard'
            self.agent.return_value = False
            scheduler.rearm_idle_timers()
            self.assertEqual(spawn.call_count, 2)
            for call in spawn.call_args_list:
                with self.subTest(command=call.args[0][-3:]):
                    self.assertEqual(call.kwargs.get('env'), clean)
                    self.assertEqual(call.args[0][1:4], ['-I', '-S', '-B'])

    def test_unverified_autonomous_runtime_never_starts_timer_from_plugin_cache(self):
        self.agent.return_value = False
        with (patch.object(learning_agent_lifecycle, 'fallback_entry', return_value=None),
              patch.object(scheduler.subprocess, 'Popen') as spawn):
            scheduler.start(self.config)
            spawn.assert_not_called()
            self.failure.assert_called_once_with(unavailable=True)
            self.mode.return_value = 'standard'
            scheduler.start(self.config)
            spawn.assert_called_once()
            self.assertIn('idle-timer', spawn.call_args.args[0])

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
                self.mode.return_value = 'standard'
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
        self.failure.side_effect = lambda: setattr(self.mode, 'return_value', 'standard')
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
        self.entry.return_value = learning_launchagent.WatchEntry(self.python, entry)

        def handover(executable, command, environment):
            self.assertEqual(str(self.python), executable)
            self.assertEqual(executable, command[0])
            self.assertEqual(environment, learning_launchagent.login_environment(self.home))
            self.assertEqual(str(learning_launchagent._verifier(entry)), command[-4])
            self.assertEqual([str(entry), 'scheduler-watch'], command[-3:-1])
            self.assertTrue(os.get_inheritable(int(command[-1])))
            raise OSError('synthetic exec failure')

        with patch.object(scheduler.os, 'execve', side_effect=handover) as launch:
            self.run_watch(lambda _: setattr(self.mode, 'return_value', 'standard'))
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
        fallback = learning_launchagent.WatchEntry(self.python, self.home / 'plugin/scripts/learning.py')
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
        self.mode.return_value = 'standard'
        with patch.object(scheduler.subprocess, 'Popen') as spawn:
            scheduler.rearm_idle_timers()
            spawn.assert_called_once()
            self.assertIn('idle-timer', spawn.call_args.args[0])
        self.assertEqual(before, registry.read())

    def test_existing_timer_releases_journal_for_healthy_launchagent_before_full_idle(self):
        self.mode.return_value = 'standard'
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

    def test_existing_timer_stops_on_opt_in_even_if_first_bootstrap_failed(self):
        self.agent.return_value = False
        self.mode.return_value = 'standard'
        scheduler.register(self.config)

        def transition(_seconds):
            self.mode.return_value = 'autonomous'
            self.now += 60

        with (learning.private_worker_file(self.config['state'] / 'timer.lock') as lock,
              patch.object(scheduler.time, 'sleep', side_effect=transition) as sleep,
              patch.object(scheduler, '_run_scope', side_effect=AssertionError('timer dispatched after opt-in'))):
            scheduler.serve(self.config['root'], None, os.dup(lock.fileno()))
        sleep.assert_called_once_with(60)
        with patch.object(scheduler.subprocess, 'Popen') as spawn:
            scheduler.rearm_idle_timers()
            spawn.assert_not_called()


class StandardTimerModeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.home / learning_agent_lifecycle.STATE
        self.config = {'root': self.home, 'state': self.home}
        (self.home / 'journal.sqlite').touch()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch.object(sys, 'platform', 'darwin'))
        self.enterContext(patch.object(learning_launchagent, '_home', return_value=self.home))
        self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=False))
        self.enterContext(patch.object(scheduler, 'register', return_value=True))
        self.enterContext(patch.object(scheduler, '_note_activity'))
        self.enterContext(patch.object(scheduler, '_live_scopes', return_value=[({}, self.config)]))
        self.timer = self.enterContext(patch.object(scheduler, '_start_idle_timer'))

    def save_mode(self, mode):
        self.state.mkdir(mode=0o700, parents=True)
        learning_agent_lifecycle._save(self.state, {'schema': 1, 'mode': mode, 'installs': {}})

    def assert_timer_allowed(self, expected):
        scheduler.start(self.config)
        scheduler.rearm_idle_timers()
        self.assertEqual(self.timer.call_count, 2 if expected else 0)

    def test_nonprivate_state_blocks_both_standard_timer_entry_points(self):
        self.save_mode('autonomous')
        self.state.chmod(0o755)
        self.assert_timer_allowed(False)

    def test_corrupt_receipt_blocks_both_standard_timer_entry_points(self):
        self.save_mode('autonomous')
        (self.state / learning_agent_lifecycle.RECEIPT).write_text('{')
        self.assert_timer_allowed(False)

    def test_standard_receipt_allows_both_standard_timer_entry_points(self):
        self.save_mode('standard')
        self.assert_timer_allowed(True)

    def test_missing_state_allows_both_standard_timer_entry_points(self):
        self.assert_timer_allowed(True)

    def test_isolated_home_ignores_personal_scheduler_record(self):
        self.save_mode('autonomous')
        with patch.object(learning_launchagent, '_home', return_value=self.home / 'real-home'):
            self.assert_timer_allowed(True)

    def test_linux_ignores_macos_scheduler_record(self):
        self.save_mode('autonomous')
        with patch.object(sys, 'platform', 'linux'):
            self.assert_timer_allowed(True)


if __name__ == '__main__':
    unittest.main()
