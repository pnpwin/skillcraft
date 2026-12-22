"""Recheck the original Hermes enrollment when handing a lock to a child."""
from contextlib import ExitStack, contextmanager, redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_automation, learning_profile, learning_scheduler as scheduler
from scripts.utils import write_json


class HermesWakeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), learning.INTERNAL: '0'}))
        self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=True))
        self.enterContext(patch.object(scheduler, 'ensure_fallback', return_value=False))
        self.project = self.home / 'project'
        self.profile = self.home / 'profile'
        self.profile.mkdir(mode=0o700)
        self.spawn = self.enterContext(patch.object(learning.subprocess, 'Popen'))
        self.enroll(timer=True)

    def enroll(self, *, timer):
        policy = learning_automation.automatic_policy('project', 'codex', 'offline')
        policy['automation'].update(auto_apply=False, ab_before_apply=False, scheduler={'enabled': timer})
        write_json(self.project / learning.CONFIG, policy)
        with redirect_stdout(StringIO()):
            self.assertEqual(0, learning.main(['enable', str(self.project)]))
            self.assertEqual(0, learning.main(['--hermes-home', str(self.profile), 'enable',
                                               str(self.project), '--auto-import']))
        self.scope = learning_profile.profile_context(self.project, self.profile)
        self.config = learning_profile.profile_policy(self.scope)
        self.state = self.config['state']
        self.markers = (self.state / 'enabled', learning.learning_state(self.project) / 'enabled')
        self.spawn.assert_not_called()

    @contextmanager
    def moved(self, path, *, link=True):
        other = self.home / ('moved-' + path.name)
        path.rename(other)
        try:
            if link:
                path.symlink_to(other, target_is_directory=True)
            yield other
        finally:
            if link:
                path.unlink()
            other.rename(path)

    def start(self, mode):
        self.spawn.reset_mock()
        if mode == 'idle':
            return scheduler._start_idle_timer(self.config)
        return learning.wake(self.scope if mode == 'recovery' else self.config, scheduler=mode == 'scheduled')

    def assert_deferred(self, mode):
        with patch.object(learning, 'private_worker_file', wraps=learning.private_worker_file) as opening:
            self.start(mode)
        self.spawn.assert_not_called()
        opening.assert_not_called()

    def test_exact_profile_and_project_required_before_any_worker_file(self):
        for path in (self.profile, self.project, self.state):
            for mode in ('native', 'scheduled', 'idle'):
                with self.subTest(path=path.name, mode=mode), self.moved(path):
                    self.assert_deferred(mode)
        for path in (self.profile, self.project):
            with self.subTest(missing=path.name), self.moved(path, link=False):
                self.assert_deferred('native')
        self.start('native')
        self.spawn.assert_called_once()

    def test_timerless_wake_uses_its_saved_profile_and_coalesces(self):
        self.enroll(timer=False)
        with self.moved(self.profile):
            self.assert_deferred('native')
        self.assert_deferred('scheduled')
        with learning.private_worker_file(self.state / 'worker.lock') as prior:
            fcntl.flock(prior, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.start('native')
            self.spawn.assert_not_called()
            self.assertFalse((self.state / 'worker.log').exists())
        self.start('native')
        self.spawn.assert_called_once()
        self.assertNotIn('--scheduler', self.spawn.call_args.args[0])

    def test_registered_tick_checks_the_original_profile_before_creating_timer_lock(self):
        with learning.connection(self.config):
            pass
        record = scheduler.registry.scope(self.config)
        path = self.state / 'journal.sqlite'
        with self.moved(self.profile), patch.object(scheduler, '_held', wraps=scheduler._held) as held:
            for dry in (False, True):
                with self.subTest(dry=dry):
                    report = scheduler._tick_scope(record, self.config, path, dry_run=dry, occupied=[], now=1)
                    self.assertEqual('policy_unavailable_or_disabled', report['reason'])
                    self.assertFalse((self.state / 'timer.lock').exists())
                    held.assert_not_called()
        self.assertTrue(scheduler.launch_approved(self.config, scheduled=True))
        self.spawn.assert_not_called()

    @contextmanager
    def copied(self, path):
        with TemporaryDirectory(dir=self.home) as temp, self.moved(path, link=False) as original:
            shutil.copytree(original, path)
            try:
                self.assertFalse(path.samefile(original))
                yield
            finally:
                path.rename(Path(temp) / 'copy')

    def test_a_copy_at_the_same_path_cannot_inherit_an_inflight_wake(self):
        for path in (self.project, self.profile, self.state):
            with self.subTest(path=path.name), self.copied(path):
                self.assert_deferred('native')
                self.assert_deferred('idle')
            self.start('native')
            self.spawn.assert_called_once()

    def test_tick_keeps_the_selected_directories_through_local_recovery(self):
        with learning.connection(self.config):
            pass
        (self.state / 'candidates').mkdir(exist_ok=True)
        self.markers[0].unlink()
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        record = scheduler.registry.read()[key]
        select = scheduler._recovery_scope
        opening = learning.private_worker_file

        for dry, moment in ((True, 'select'), (False, 'select'), (True, 'scan'), (False, 'scan'), (False, 'lock')):
            with (self.subTest(dry=dry, moment=moment), ExitStack() as cleanup,
                  patch('scripts.learning_scheduler_creation.pending_creations', return_value=True),
                  patch('scripts.learning_scheduler_creation.recover_creations') as recover):
                observed = []
                changed = []
                scans = []

                def change():
                    if not changed:
                        cleanup.enter_context(self.copied(self.project))
                        changed.append(True)

                def selected(*args, **kwargs):
                    scope = select(*args, **kwargs)
                    if scope:
                        scans.append(True)
                        if moment == 'select' or (moment == 'scan' and len(scans) == 2):
                            change()
                    return scope

                def opened(path):
                    observed.append(path.name)
                    stream = opening(path)
                    if moment == 'lock':
                        change()
                    return stream

                with (patch.object(scheduler, '_recovery_scope', selected),
                      patch.object(learning, 'private_worker_file', opened),
                      patch.object(scheduler, '_held', wraps=scheduler._held) as held):
                    report, = scheduler._tick({key: record}, dry_run=dry)
                self.assertTrue(changed)
                self.assertEqual('scope_or_journal_invalid', report['reason'])
                self.assertEqual(['timer.lock'] if moment == 'lock' else [], observed)
                held.assert_not_called()
                recover.assert_not_called()
        self.assertNotIn('_profile_directories', scheduler.registry.read()[key])

    def test_idle_timer_retains_location_after_an_individual_recovery(self):
        with learning.connection(self.config):
            pass
        with (ExitStack() as cleanup, learning.private_worker_file(self.state / 'timer.lock') as lock,
              patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, False]),
              patch.object(scheduler, '_wait_for_idle', return_value=True),
              patch.object(scheduler, '_inspect', return_value={'reason': 'not_due'}) as inspect,
              patch.object(scheduler, '_admit', return_value=False)):
            def finish(*args, **kwargs):
                cleanup.enter_context(self.copied(self.project))
                return {'reason': 'needs_review', 'individual_review': True}

            with patch.object(scheduler, '_recover_revoked_publication', side_effect=finish) as recover:
                scheduler.serve(self.project, self.profile, os.dup(lock.fileno()))
            recover.assert_called_once()
            inspect.assert_not_called()
            self.spawn.assert_not_called()

    def test_tick_does_not_run_on_a_replaced_lock(self):
        with learning.connection(self.config):
            pass
        record = scheduler.registry.scope(self.config)
        path = self.state / 'journal.sqlite'
        opening = learning.private_worker_file

        def replaced(target):
            stream = opening(target)
            target.unlink()
            target.touch(mode=0o600)
            return stream

        with (patch.object(learning, 'private_worker_file', replaced),
              patch.object(scheduler, '_run_scope') as run):
            scheduler._tick_scope(record, self.config, path, dry_run=False, occupied=[], now=1)
            run.assert_not_called()

    def test_either_grant_and_auto_import_required_before_lock(self):
        for marker in self.markers:
            with self.subTest(profile=marker == self.markers[0]), self.moved(marker, link=False):
                self.assert_deferred('scheduled')
        local = self.markers[0]
        original = local.read_bytes()
        write_json(local, {**json.loads(original), 'auto_import': False})
        self.assert_deferred('native')
        local.write_bytes(original)
        self.start('scheduled')
        self.spawn.assert_called_once()

    def test_recheck_after_lock_and_log_for_every_profile_handoff(self):
        opening = learning.private_worker_file
        for mode in ('native', 'scheduled', 'idle', 'recovery'):
            if mode == 'recovery':
                self.markers[0].unlink()
            lock_name = 'timer.lock' if mode == 'idle' else 'worker.lock'
            for boundary in (lock_name, 'worker.log'):
                opened = []

                @contextmanager
                def move_after_open(path):
                    opened.append(path.name)
                    with opening(path) as stream:
                        if path.name == boundary:
                            with self.moved(self.profile):
                                yield stream
                        else:
                            yield stream

                with (self.subTest(mode=mode, boundary=boundary),
                      patch.object(learning, 'private_worker_file', move_after_open)):
                    self.start(mode)
                    self.assertEqual([lock_name] if boundary == lock_name else [lock_name, 'worker.log'], opened)
                    self.spawn.assert_not_called()
            self.start(mode)
            self.spawn.assert_called_once()

    def test_handoff_still_owns_both_files(self):
        opening = learning.private_worker_file
        for mode, name in (('native', 'worker.lock'), ('idle', 'timer.lock'), ('scheduled', 'worker.log')):
            def replace_after_open(path):
                stream = opening(path)
                if path.name == 'worker.log':
                    target = self.state / name
                    target.unlink()
                    target.touch(mode=0o600)
                return stream

            with self.subTest(name=name), patch.object(learning, 'private_worker_file', replace_after_open):
                self.start(mode)
                self.spawn.assert_not_called()
            self.start(mode)
            self.spawn.assert_called_once()

    def test_recovery_requires_original_scope_and_distinguishes_unavailable_from_revoked(self):
        marker = self.markers[0]
        with self.moved(marker, link=False):
            for path in (self.profile, self.project):
                with self.subTest(path=path.name), self.moved(path):
                    self.assert_deferred('recovery')
            self.start('recovery')
            self.spawn.assert_called_once()
        read = learning.read_regular

        def unavailable(path, *args, **kwargs):
            if path == marker:
                raise PermissionError
            return read(path, *args, **kwargs)

        with patch.object(learning, 'read_regular', side_effect=unavailable):
            self.assert_deferred('recovery')
        self.assert_deferred('recovery')

    def test_profile_link_loop_does_not_break_next_wake(self):
        with self.moved(self.profile, link=False):
            self.profile.symlink_to(self.profile)
            try:
                self.assert_deferred('native')
            finally:
                self.profile.unlink()
        self.start('native')
        self.spawn.assert_called_once()
