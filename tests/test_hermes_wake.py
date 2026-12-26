"""Recheck the original Hermes enrollment during handoff and local recovery."""
from contextlib import ExitStack, contextmanager, redirect_stdout
import errno
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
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

    def enroll(self, *, timer, auto_apply=False):
        policy = learning_automation.automatic_policy('project', 'codex', 'offline')
        policy['automation'].update(auto_apply=auto_apply, ab_before_apply=False, scheduler={'enabled': timer})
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

    def test_replacement_without_policy_cannot_trigger_hermes_recovery(self):
        with learning.connection(self.config):
            pass
        self.project.rename(self.home / 'away')
        self.project.mkdir()
        (self.project / '.git').mkdir()
        with patch.object(learning_profile, 'recover_revoked_tasks') as recovery:
            learning_profile.wake_profile(self.project, self.profile, recovery_only=True)
            recovery.assert_not_called()
        with self.assertRaises(scheduler.registry.ProjectChanged):
            learning.hermes_approval_status(self.project, self.profile)
        self.spawn.assert_not_called()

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

    @contextmanager
    def displaced_journal(self, *, replace=False):
        journal = self.state / 'journal.sqlite'
        with self.moved(journal, link=False) as saved:
            if replace:
                shutil.copy2(saved, journal)
                self.assertFalse(saved.samefile(journal))
            yield
            self.assertEqual(journal.exists(), replace)
            if replace:
                self.assertTrue(saved.read_bytes() == journal.read_bytes())

    def test_only_first_capture_initializes_an_empty_profile(self):
        journal = self.state / 'journal.sqlite'
        self.assertFalse(journal.exists())
        learning_profile.wake_profile(self.project, self.profile, recovery_only=True)
        learning_profile.wake_profile(self.project, self.profile)
        self.assertFalse(journal.exists())
        self.spawn.assert_not_called()
        local = learning.config_for(self.project, hermes_home=self.profile)
        with learning.connection(local) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES('hermes','s','t','user','{}')")
        self.assertTrue(journal.is_file())
        with learning.connection(self.config) as db:
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM messages').fetchone()[0])
        self.start('native')
        self.spawn.assert_called_once()

    def test_selected_journal_required_at_each_handoff_check(self):
        with learning.connection(self.config):
            pass
        self.scope = learning_profile.profile_context(self.project, self.profile)
        opening = learning.private_worker_file
        read_policy = scheduler.policy
        for mode in ('native', 'scheduled', 'idle', 'recovery'):
            if mode == 'recovery':
                self.markers[0].unlink()
            lock_name = 'timer.lock' if mode == 'idle' else 'worker.lock'
            for replace in (False, True):
                boundaries = (None, lock_name, 'worker.log')
                for boundary in (boundaries if mode == 'recovery' else (*boundaries, 'final_policy')):
                    with (self.subTest(mode=mode, replace=replace, boundary=boundary), ExitStack() as cleanup):
                        opened = []
                        changed = []

                        def change():
                            cleanup.enter_context(self.displaced_journal(replace=replace))
                            changed.append(True)

                        def intercept(path):
                            opened.append(path.name)
                            stream = opening(path)
                            if path.name == boundary:
                                change()
                            return stream

                        def decide(config):
                            result = read_policy(config)
                            if boundary == 'final_policy' and 'worker.log' in opened and not changed:
                                change()
                            return result

                        if boundary is None:
                            change()
                        with (patch.object(learning, 'private_worker_file', intercept),
                              patch.object(scheduler, 'policy', decide)):
                            self.start(mode)
                        self.assertEqual([True], changed)
                        self.spawn.assert_not_called()
                        expected = [lock_name] if boundary == lock_name else [lock_name, 'worker.log']
                        self.assertEqual(expected if boundary else [], opened)
            self.start(mode)
            self.spawn.assert_called_once()

    def test_child_rejects_a_missing_or_replaced_journal_before_preflight(self):
        with learning.connection(self.config):
            pass
        self.scope = learning_profile.profile_context(self.project, self.profile)
        for mode in ('native', 'scheduled', 'idle', 'recovery'):
            if mode == 'recovery':
                self.markers[0].unlink()
            for replace in (False, True):
                def handoff(command, *, pass_fds, **kwargs):
                    lock, = pass_fds
                    args = command[command.index('--hermes-home'):]
                    fd = os.dup(lock)
                    args[args.index('--lock-fd') + 1 if mode != 'idle' else -1] = str(fd)
                    with self.displaced_journal(replace=replace):
                        self.assertEqual(0, learning.main(args))
                    with self.assertRaises(OSError):
                        os.fstat(fd)

                self.spawn.side_effect = handoff
                with (self.subTest(mode=mode, replace=replace),
                      patch.object(scheduler, 'defer_worker', return_value=True) as preflight,
                      patch.object(scheduler, '_standard_timer_allowed', return_value=False),
                      patch.object(scheduler, '_run_scope') as timer,
                      patch('scripts.learning_batch.run_batch', return_value={'status': 'not_due'}) as run,
                      patch.object(learning_profile, 'recover_revoked_tasks') as recover):
                    self.start(mode)
                    self.spawn.assert_called_once()
                    preflight.assert_not_called()
                    timer.assert_not_called()
                    run.assert_not_called()
                    recover.assert_not_called()

    @contextmanager
    def replaced_directory(self, path):
        # Keep every child, including the original journal and held lock.
        with self.moved(path, link=False) as saved:
            path.mkdir(mode=0o700)
            for item in list(saved.iterdir()):
                item.rename(path / item.name)
            try:
                yield
            finally:
                for item in list(path.iterdir()):
                    item.rename(saved / item.name)
                path.rmdir()

    def replay_child(self, mode, check):
        def inherit(command, *, pass_fds, **kwargs):
            lock, = pass_fds
            args = command[command.index('--hermes-home'):]
            self.assertEqual(str(lock), args[-1])
            fd = os.dup(lock)
            args[-1] = str(fd)
            before = scheduler.registry.read()
            with (patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, False]),
                  patch.object(scheduler, '_wait_for_idle', return_value=True),
                  patch('scripts.learning_batch.run_batch', return_value={'status': 'not_due'}) as run):
                check(args)
                run.assert_not_called()
            self.assertEqual(before, scheduler.registry.read())
            with self.assertRaises(OSError):
                os.fstat(fd)

        self.spawn.side_effect = inherit
        self.start(mode)
        self.spawn.assert_called_once()

    def interrupt_task(self, *, count=1):
        from scripts import learning_batch, learning_reflection

        with learning.connection(self.config) as db:
            db.executescript(learning_reflection.SCHEMA)
            learning_batch.due(db, self.config['automation'])
            db.execute("UPDATE learning_automation_schedule SET next_due_at='2999-01-01T00:00:00+00:00'")
            batch = db.execute("INSERT INTO learning_batches(status,created_at,updated_at,report) "
                               "VALUES('running','2026','2026','{}')").lastrowid
            for ordinal in range(count):
                db.execute("INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,"
                           "row_ids,scope_hash,status,updated_at) VALUES(?,?,'reflect','example',?,"
                           "'observations','[]',?,'running','2026')",
                           (batch, ordinal, f'topic-{ordinal}', learning_batch._scope_hash(self.config)))
            return batch

    def task_states(self):
        with learning.connection(self.config) as db:
            return [(batch, item, result and json.loads(result)['status']) for batch, item, result in db.execute(
                "SELECT b.status,i.status,i.result FROM learning_batches b "
                "JOIN learning_batch_items i ON i.batch_id=b.id ORDER BY i.id")]

    @contextmanager
    def retain_wake(self, *, inventory=True):
        with ExitStack() as cleanup:
            saved = []

            def inherit(command, *, pass_fds, **kwargs):
                lock, = pass_fds
                fd = os.dup(lock)
                cleanup.callback(os.close, fd)
                saved.extend([*command[command.index('--hermes-home'):-1], str(fd)])

            with patch.object(learning.subprocess, 'Popen', side_effect=inherit) as spawn:
                learning_profile.wake_profile(self.project, self.profile, recovery_only=inventory)
                spawn.assert_called_once()
            yield saved

    def deliver(self, args):
        fd = os.dup(int(args[-1]))
        self.assertEqual(0, learning.main([*args[:-1], str(fd)]))
        with self.assertRaises(OSError):
            os.fstat(fd)

    def trace_delivery(self, args, trace):
        connect = sqlite3.connect
        errors = []

        def checked(sql):
            try:
                trace(sql)
            except Exception as error:
                errors.append(error)  # SQLite suppresses exceptions in trace callbacks.

        def opened(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(checked)
            return db

        with patch.object(sqlite3, 'connect', opened):
            self.deliver(args)
        if errors:
            raise errors[0]

    def test_restored_approval_requires_a_new_wake_even_for_an_interrupted_batch(self):
        completed = []
        for timer in (True, False):
            self.enroll(timer=timer)
            self.interrupt_task()
            for marker in self.markers:
                for inventory in (True, False):
                    with (self.subTest(timer=timer, marker=marker.parent, inventory=inventory),
                          ExitStack() as cleanup):
                        with self.moved(marker, link=False):
                            args = cleanup.enter_context(self.retain_wake(inventory=inventory))
                        before = scheduler.registry.read()
                        with (patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening,
                              patch('scripts.learning_batch.run_batch', return_value={'status': 'not_due'}) as run):
                            self.deliver(args)
                            self.deliver(args)
                        run.assert_not_called()
                        opening.assert_not_called()
                        self.assertEqual(before, scheduler.registry.read())
                        self.assertEqual([*completed, ('running', 'running', None)], self.task_states())
            with self.retain_wake() as fresh:
                self.deliver(fresh)
            completed.append(('done', 'done', 'no_evidence'))
            self.assertEqual(completed, self.task_states())

    def test_unreadable_grant_cannot_authorize_local_recovery_or_scheduled_work(self):
        self.interrupt_task()
        read = learning.read_regular
        denied = []

        def unavailable(path, *args, **kwargs):
            if path == self.markers[0]:
                denied.append(path)
                raise PermissionError
            return read(path, *args, **kwargs)

        with ExitStack() as cleanup:
            with self.moved(self.markers[0], link=False):
                args = cleanup.enter_context(self.retain_wake())
            with (patch.object(learning, 'read_regular', side_effect=unavailable),
                  patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening):
                self.deliver(args)
                self.assertTrue(denied)
                opening.assert_not_called()
            with patch.object(scheduler, 'defer_worker', return_value=True) as preflight:
                self.deliver([*args[:-2], '--scheduler', *args[-2:]])
                preflight.assert_not_called()
        self.assertEqual([('running', 'running', None)], self.task_states())

    def test_withdrawal_cannot_hide_a_temporary_failure_reading_the_other_grant(self):
        read = learning.read_regular

        def unavailable(path, *args, **kwargs):
            if path == peer:
                raise PermissionError
            return read(path, *args, **kwargs)

        for marker, peer in (self.markers, self.markers[::-1]):
            self.interrupt_task()
            with self.subTest(marker=marker.parent), self.moved(marker, link=False), self.retain_wake() as args:
                with patch.object(learning, 'read_regular', side_effect=unavailable):
                    self.deliver(args)
                self.assertEqual(('running', 'running', None), self.task_states()[-1])
                self.deliver(args)
                self.assertEqual(('interrupted', 'done', 'approval_changed'), self.task_states()[-1])

    def test_revoked_recovery_finishes_once_and_cannot_take_a_later_task(self):
        self.interrupt_task()
        with ExitStack() as cleanup:
            with self.moved(self.markers[0], link=False):
                args = cleanup.enter_context(self.retain_wake())
                self.deliver(args)
                self.deliver(args)
            local = ('interrupted', 'done', 'approval_changed')
            self.assertEqual([local], self.task_states())
            self.interrupt_task()
            self.deliver(args)
            self.assertEqual([local, ('running', 'running', None)], self.task_states())
        with self.retain_wake() as fresh:
            self.deliver(fresh)
        self.assertEqual([local, ('done', 'done', 'no_evidence')], self.task_states())

    def test_approval_returning_during_the_local_scan_preserves_the_task(self):
        self.interrupt_task()
        find = learning_profile._unfinished_task_items
        with ExitStack() as cleanup, ExitStack() as withdrawal:
            withdrawal.enter_context(self.moved(self.markers[1], link=False))
            args = cleanup.enter_context(self.retain_wake())

            def restored(db):
                items = find(db)
                withdrawal.close()
                return items

            with patch.object(learning_profile, '_unfinished_task_items', side_effect=restored) as scan:
                self.deliver(args)
            scan.assert_called_once()
        self.assertEqual([('running', 'running', None)], self.task_states())

    def test_recovery_rechecks_after_the_writer_and_between_items_of_one_batch(self):
        self.interrupt_task(count=2)
        pending = ('running', 'running', None)
        for boundary in ('BEGIN', 'UPDATE learning_batch_items', 'COMMIT'):
            with ExitStack() as withdrawal, ExitStack() as cleanup:
                withdrawal.enter_context(self.moved(self.markers[0], link=False))
                args = cleanup.enter_context(self.retain_wake())
                seen = []

                def trace(sql):
                    if not seen and sql.startswith(boundary):
                        withdrawal.close()
                        seen.append(sql)

                self.trace_delivery(args, trace)
                self.assertTrue(seen)
                states = self.task_states()
                self.assertIn(pending, states)
                self.assertEqual(1 if boundary == 'COMMIT' else 2, states.count(pending))
        with self.retain_wake() as fresh:
            self.deliver(fresh)
        self.assertCountEqual([('done', 'done', status) for status in ('approval_changed', 'no_evidence')],
                              self.task_states())

    def test_existing_enrollment_lock_covers_recovery_through_commit(self):
        from scripts import learning_defaults

        for managed in (False, True):
            marker = self.markers[0]
            lock = self.project / learning.CONFIG.parent
            if managed:
                self.project = self.home / 'managed'
                self.project.mkdir()
                learning.native_inventory(self.project, 'hermes', 'test:model', hermes_home=self.profile)
                self.assertTrue(learning.observe(self.project, 'hermes', 'session', 'turn', 'user', 'test', [],
                                                 hermes_home=self.profile, artifact_snapshot=False))
                self.config = scheduler._load(self.project, self.profile)
                self.assertTrue(self.config['managed_defaults'])
                marker = learning.learning_state(self.project) / learning_defaults.RECORD
                lock = marker.parent / 'defaults.lock'
            self.interrupt_task()
            with (self.subTest(managed=managed), self.moved(marker, link=False),
                  self.retain_wake() as args, ExitStack() as cleanup):
                fd = os.open(lock, os.O_RDONLY)
                cleanup.callback(os.close, fd)
                held = []

                def trace(sql):
                    if sql.startswith(('UPDATE learning_batch_items', 'COMMIT')):
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            held.append(True)
                        else:
                            held.append(False)
                            fcntl.flock(fd, fcntl.LOCK_UN)

                self.trace_delivery(args, trace)
                self.assertEqual([True, True], held)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_partial_settings_cannot_turn_a_pending_recovery_into_a_write(self):
        from scripts.learning_defaults import PREFERENCES

        self.interrupt_task()
        options = self.home / PREFERENCES
        write_json(options, {'enabled': False})
        with self.retain_wake() as args:
            options.write_text('{')
            self.deliver(args)
            self.assertEqual([('running', 'running', None)], self.task_states())
            options.unlink()
            for marker in self.markers:
                with self.moved(marker, link=False):
                    try:
                        marker.write_bytes(b'{"config_sha256":')
                        self.deliver(args)
                        self.assertEqual([('running', 'running', None)], self.task_states())
                    finally:
                        marker.unlink()

    def test_first_enrollment_waits_when_recovery_found_no_enrollment_files(self):
        from scripts import learning_defaults

        self.interrupt_task()
        (self.project / learning.CONFIG.parent).rename(self.home / 'old-config')
        learning.learning_state(self.project).rename(self.home / 'old-shared')
        self.markers[0].unlink()
        flock = fcntl.flock
        blocked = []

        def nonblocking(fd, flags):
            return flock(fd, flags | fcntl.LOCK_NB)

        def trace(sql):
            if not sql.startswith('UPDATE learning_batch_items'):
                return
            with patch.object(fcntl, 'flock', nonblocking), patch.dict(os.environ, {learning.INTERNAL: '0'}):
                for enroll in (learning_defaults.enroll_native_scope, learning.enroll_automatic_policy):
                    try:
                        enroll(self.project, 'hermes', 'test:model', hermes_home=self.profile)
                    except BlockingIOError:
                        blocked.append(enroll)

        with self.retain_wake() as args:
            self.trace_delivery(args, trace)
        self.assertEqual([learning_defaults.enroll_native_scope, learning.enroll_automatic_policy], blocked)
        self.assertEqual([('interrupted', 'done', 'approval_changed')], self.task_states())
        learning.enroll_automatic_policy(self.project, 'hermes', 'test:model', hermes_home=self.profile)
        self.assertIsNotNone(learning_profile.profile_policy(learning_profile.profile_context(self.project, self.profile)))

    def interrupt_publication(self):
        from scripts import learning_candidates

        batch = self.interrupt_task()
        draft = self.home / 'draft'
        draft.mkdir()
        (draft / 'SKILL.md').write_text('---\nname: example\ndescription: Check synthetic records.\n---\nCheck rows.\n')
        candidate = learning_candidates.stage_candidate(
            project_root=self.project, state_dir=self.state, content_path=draft, name='example',
            candidate_id='example', lesson={'lesson_id': 'lesson', 'task_evidence': True})
        with learning.connection(self.config) as db:
            source = db.execute("INSERT INTO observations(witness,harness,session,turn,kind,topic,independent,excerpt) "
                                "VALUES('example','hermes','s','t','success','topic-0','example','Checked')").lastrowid
            lesson = dict(task_evidence=True, reflection_batch=batch, considered_task_ids=[source],
                          candidate_version=candidate['candidate_hash'], before_version=candidate['source_hash'])
            db.execute("UPDATE learning_batch_items SET row_ids=? WHERE batch_id=?", (json.dumps([source]), batch))
            db.execute("INSERT INTO learning_lessons VALUES('lesson',1,'topic-0','[]',?,?,'example')",
                       (json.dumps([source]), json.dumps(lesson)))
        with (patch.object(learning_candidates, 'verify_catalog', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            learning_candidates.apply_candidate(
                project_root=self.project, state_dir=self.state, candidate_id='example',
                publication_state=learning.learning_state(self.project), harness='codex', catalog_probe=self.fail,
                basic_review=lambda record, snapshot: {'status': 'passed'})
        return Path(candidate['target_path'])

    def scheduled_publication(self, *, shared=False):
        self.enroll(timer=True, auto_apply=True)
        if shared:
            self.config = learning.config_for(self.project, trusted_internal=True)
            self.state = self.config['state']
        target = self.interrupt_publication()
        self.assertTrue(scheduler._publication_enabled(self.config))
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        with scheduler.registry.edit() as records:
            record = records[key]
            records.clear()
            records[key] = dict(record, last_activity_at=scheduler.time.time(), last_message_seq=0)
        self.skill = target / 'SKILL.md'
        self.original = self.skill.read_bytes()

    def assert_pending(self):
        from scripts.learning_candidates import load_candidate

        self.assertEqual('applying', load_candidate(candidate_id='example', state_dir=self.state)[0]['status'])
        self.assertEqual(self.original, self.skill.read_bytes())
        self.assertEqual([('running', 'running', None)], self.task_states())
        self.spawn.assert_not_called()

    def publication_tick(self, *, dry=False):
        before = scheduler.registry.read()
        report, = scheduler.tick(dry_run=dry)['scopes']
        if dry:
            self.assertEqual(before, scheduler.registry.read())
        return report['reason']

    @contextmanager
    def unreadable(self, marker):
        read = learning.read_regular

        def fail(path, *args, **kwargs):
            if path == marker:
                raise OSError(errno.EIO, 'transient read error')
            return read(path, *args, **kwargs)

        with patch.object(learning, 'read_regular', fail):
            yield

    def test_tick_defers_both_unreadable_grants_even_when_the_other_is_missing(self):
        self.scheduled_publication()
        for marker, other in (self.markers, self.markers[::-1]):
            for missing in (False, True):
                with self.subTest(marker=marker, missing=missing), self.unreadable(marker), ExitStack() as stack:
                    if missing:
                        stack.enter_context(self.moved(other, link=False))
                    with (patch.object(scheduler, '_recovery_scope', wraps=scheduler._recovery_scope) as recovery,
                          patch.object(learning, 'wake') as wake):
                        for dry in (True, False):
                            self.assertEqual('policy_unavailable_or_disabled', self.publication_tick(dry=dry))
                        recovery.assert_not_called()
                        wake.assert_not_called()
                    self.assertFalse((self.state / 'worker.lock').exists())
                    self.assert_pending()
        self.assertEqual('idle_wait', self.publication_tick())
        self.assert_pending()
        with self.moved(self.markers[0], link=False):
            self.assertEqual('would_check_publication_recovery', self.publication_tick(dry=True))
            self.assert_pending()
            self.assertEqual('publication_rolled_back', self.publication_tick())
            self.assertFalse(self.skill.exists())
            self.assertEqual('policy_unavailable_or_disabled', self.publication_tick())
        self.spawn.assert_not_called()

    def test_first_read_error_defers_this_tick_without_disarming_the_fallback(self):
        self.scheduled_publication()
        with learning.private_worker_file(self.state / 'worker.lock'):
            pass
        read = learning.read_regular
        for dry in (True, False):
            errors = []

            def once(path, *args, **kwargs):
                if path == self.markers[1] and not errors:
                    errors.append(True)
                    raise PermissionError(errno.EACCES, 'one failed grant read')
                return read(path, *args, **kwargs)

            with self.moved(self.markers[0], link=False), patch.object(learning, 'read_regular', once):
                self.assertEqual('policy_unavailable_or_disabled', self.publication_tick(dry=dry))
                self.assertEqual([True], errors)
            self.assert_pending()
        with self.unreadable(self.markers[0]), patch.object(scheduler, '_recovery_scope') as recovery:
            self.assertEqual([], list(scheduler._live_scopes()))
            (_, policy), = scheduler._live_scopes(recover=True)
            self.assertIsNone(policy)
            recovery.assert_not_called()
        self.assertEqual('idle_wait', self.publication_tick())
        self.assert_pending()

    def test_tick_rechecks_readability_at_timer_and_worker_locks_including_preview(self):
        self.scheduled_publication()
        real = fcntl.flock
        for name in ('timer.lock', 'worker.lock'):
            path = self.state / name
            with learning.private_worker_file(path):
                pass
            for dry in (True, False):
                with self.subTest(name=name, dry=dry), ExitStack() as stack:
                    if name == 'worker.lock':
                        stack.enter_context(self.moved(self.markers[0], link=False))
                    changed = []

                    def acquire(fd, operation):
                        result = real(fd, operation)
                        if operation & fcntl.LOCK_EX and os.path.samestat(path.stat(), os.fstat(
                                fd if isinstance(fd, int) else fd.fileno())):
                            changed.append(True)
                            stack.enter_context(self.unreadable(self.markers[1]))
                        return result

                    with patch.object(fcntl, 'flock', acquire):
                        self.assertEqual('policy_unavailable_or_disabled', self.publication_tick(dry=dry))
                    self.assertEqual([True], changed)
                    self.assert_pending()

    def test_preview_discovers_a_withdrawal_while_checking_the_timer(self):
        self.scheduled_publication()
        held = scheduler._held

        def withdraw(path):
            busy = held(path)
            if path.name == 'timer.lock':
                stack.enter_context(self.moved(self.markers[1], link=False))
            return busy

        with ExitStack() as stack, patch.object(scheduler, '_held', withdraw):
            self.assertEqual('would_check_publication_recovery', self.publication_tick(dry=True))
            self.assert_pending()
        self.assertFalse((self.state / 'worker.lock').exists())

    def test_journal_open_cannot_turn_a_read_error_into_a_rollback(self):
        self.scheduled_publication()
        connect = sqlite3.connect
        journal = (self.state / 'journal.sqlite').as_uri()
        opened = []

        def lose_access(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if str(path).startswith(journal + '?mode=rw'):
                opened.append(True)
                stack.enter_context(self.unreadable(self.markers[1]))
            return db

        with (self.moved(self.markers[0], link=False), ExitStack() as stack,
              patch.object(sqlite3, 'connect', lose_access),
              patch('scripts.learning_task_review.recover_revoked_item') as recover):
            self.assertEqual('policy_unavailable_or_disabled', self.publication_tick())
            self.assertEqual([True], opened)
            recover.assert_not_called()
        self.assert_pending()

    def test_tick_requires_confirmed_withdrawal_inside_the_task_publication_slot(self):
        self.scheduled_publication()
        slot = learning_profile.publication_slot
        for restored in (False, True):
            with self.subTest(restored=restored), ExitStack() as withdrawal:
                withdrawal.enter_context(self.moved(self.markers[1], link=False))
                entered = []

                @contextmanager
                def change(*args):
                    with slot(*args) as held, ExitStack() as guard:
                        entered.append(True)
                        withdrawal.close()
                        if not restored:
                            guard.enter_context(self.unreadable(self.markers[1]))
                        yield held

                with patch.object(learning_profile, 'publication_slot', change):
                    self.assertIn(self.publication_tick(), ('policy_unavailable_or_disabled', 'policy_restored'))
                self.assertEqual([True], entered)
                self.assert_pending()
        with self.moved(self.markers[1], link=False):
            self.assertEqual('publication_rolled_back', self.publication_tick())
        self.assertFalse(self.skill.exists())

    def test_recheck_after_the_candidate_lock_can_still_cancel_a_task_rollback(self):
        from scripts import learning_candidates

        self.scheduled_publication()
        lock = learning_candidates._candidate_lock
        entered = []

        @contextmanager
        def delayed(*args):
            with lock(*args), self.unreadable(self.markers[1]):
                entered.append(True)
                yield

        with self.moved(self.markers[0], link=False), patch.object(learning_candidates, '_candidate_lock', delayed):
            self.assertEqual('policy_unavailable_or_disabled', self.publication_tick())
        self.assertEqual([True], entered)
        self.assert_pending()

    def test_last_grant_read_cannot_move_a_receipt_to_another_journal(self):
        self.scheduled_publication()
        slot = learning_profile.publication_slot
        read = learning.read_regular
        journal = self.state / 'journal.sqlite'
        moved = []

        def move(path, *args, **kwargs):
            result = read(path, *args, **kwargs)
            if path == self.markers[1] and not moved:
                moved.append(stack.enter_context(self.moved(journal, link=False)))
            return result

        @contextmanager
        def delayed(*args):
            with slot(*args) as held, patch.object(learning, 'read_regular', move):
                yield held

        with (self.moved(self.markers[0], link=False), ExitStack() as stack,
              patch.object(learning_profile, 'publication_slot', delayed)):
            self.assertNotEqual('publication_rolled_back', self.publication_tick())
            self.assertEqual(1, len(moved))
            self.assertFalse(journal.exists())
        self.assert_pending()
        with self.moved(self.markers[0], link=False):
            self.assertEqual('publication_rolled_back', self.publication_tick())

    def assert_timer_resumes(self, interrupt, restore):
        waits = []
        now = scheduler.time.time()

        def advance(delay):
            nonlocal now
            now += delay + 1
            waits.append(delay)
            if len(waits) == 1:
                interrupt()
            if len(waits) == 2:
                self.assert_pending()
                wake.assert_not_called()
                restore()
            return len(waits) <= 2

        with (learning.private_worker_file(self.state / 'timer.lock') as lock,
              patch.object(scheduler.time, 'time', side_effect=lambda: now),
              patch.object(scheduler, '_standard_timer_allowed', return_value=True),
              patch.object(scheduler, '_wait_for_idle', side_effect=advance),
              patch.object(learning, 'wake', return_value=object()) as wake):
            scheduler.serve(self.project, self.config.get('task_profile'), os.dup(lock.fileno()))
            self.assertEqual([60 * scheduler.policy(self.config)['idle_minutes']] * 3, waits)
            wake.assert_called_once()
            self.assertTrue(wake.call_args.kwargs['scheduler'])
            self.assertEqual(self.state, wake.call_args.args[0]['state'])
        self.assert_pending()

    def test_active_timer_retries_a_partial_marker_and_resumes_due_work_once(self):
        self.scheduled_publication()
        marker = self.markers[0]
        original = marker.read_bytes()
        self.assert_timer_resumes(lambda: marker.write_bytes(b'{"config_sha256":'), lambda: marker.write_bytes(original))

    def test_project_timer_retries_a_policy_read_error(self):
        self.scheduled_publication(shared=True)
        with ExitStack() as error:
            def unavailable():
                error.enter_context(patch.object(learning, 'read_learning_config', side_effect=OSError(errno.EIO, 'I/O')))

            self.assert_timer_resumes(unavailable, error.close)

    def test_managed_project_does_not_retry_a_failed_grant_read_in_the_same_tick(self):
        from scripts import learning_defaults

        project = self.home / 'managed'
        project.mkdir()
        learning_defaults.enroll_native_scope(project, 'codex', 'offline')
        config = learning.config_for(project)
        with learning.connection(config), learning.private_worker_file(config['state'] / 'worker.lock'):
            pass
        self.assertTrue(scheduler.register(config))
        key = scheduler.registry.key(scheduler.registry.scope(config))
        record = scheduler.registry.read()[key]
        read = learning_defaults._owner_file
        errors = []

        def once(path, **kwargs):
            if path == config['state'] / learning_defaults.RECORD and not errors:
                errors.append(True)
                raise OSError(errno.EIO, 'transient grant read failure')
            return read(path, **kwargs)

        with (patch.object(learning_defaults, '_owner_file', once),
              patch.object(scheduler, '_inspect', return_value={'reason': 'not_due'}) as inspect):
            self.assertEqual('policy_unavailable_or_disabled', scheduler._tick({key: record}, dry_run=False)[0]['reason'])
            self.assertEqual([True], errors)
            inspect.assert_not_called()
            self.assertEqual('not_due', scheduler._tick({key: record}, dry_run=False)[0]['reason'])
            inspect.assert_called_once()
        self.spawn.assert_not_called()

    def test_project_timer_retries_an_unreadable_enrollment_lock(self):
        self.scheduled_publication(shared=True)
        slot = learning_profile.publication_slot
        entered = []

        @contextmanager
        def delayed(*args):
            with (slot(*args) as held,
                  patch.object(learning, 'read_learning_config', side_effect=OSError(errno.EIO, 'I/O'))):
                entered.append(True)
                yield held

        with ExitStack() as withdrawal, patch.object(learning_profile, 'publication_slot', delayed):
            self.assert_timer_resumes(lambda: withdrawal.enter_context(self.moved(self.markers[1], link=False)),
                                      withdrawal.close)
        self.assertEqual([True], entered)

    def test_read_failure_while_saving_rollback_intent_keeps_the_candidate_resumable(self):
        from scripts import learning_candidates

        self.scheduled_publication()
        save = learning_candidates._save_candidate_unlocked
        interrupted = []

        def after_save(*args):
            saved = save(*args)
            if saved['status'] == 'rolling_back':
                interrupted.append(True)
                stack.enter_context(self.unreadable(self.markers[1]))
            return saved

        with (self.moved(self.markers[0], link=False), ExitStack() as stack,
              patch.object(learning_candidates, '_save_candidate_unlocked', after_save)):
            self.assertEqual('policy_unavailable_or_disabled', self.publication_tick())
        self.assertEqual([True], interrupted)
        self.assert_pending()
        self.assertEqual('idle_wait', self.publication_tick())
        with self.moved(self.markers[0], link=False):
            self.assertEqual('publication_rolled_back', self.publication_tick())
        self.assertFalse(self.skill.exists())

    def test_project_timer_survives_reapproval_at_the_publication_slot(self):
        self.scheduled_publication(shared=True)
        slot = learning_profile.publication_slot
        entered = []

        @contextmanager
        def restore(*args):
            with slot(*args) as held:
                withdrawal.close()
                entered.append(True)
                yield held

        with ExitStack() as withdrawal, patch.object(learning_profile, 'publication_slot', restore):
            self.assert_timer_resumes(lambda: withdrawal.enter_context(self.moved(self.markers[1], link=False)),
                                      lambda: self.assertEqual([True], entered))

    def test_active_timer_retries_when_the_recovery_worker_lock_is_busy(self):
        self.scheduled_publication()

        def busy():
            held.enter_context(self.moved(self.markers[0], link=False))
            worker = held.enter_context(learning.private_worker_file(self.state / 'worker.lock'))
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with ExitStack() as held:
            self.assert_timer_resumes(busy, held.close)

    def test_completed_rollback_is_reported_even_if_the_next_policy_read_fails(self):
        self.scheduled_publication()
        recover = scheduler._recover_revoked_publication
        waits = []

        def wait(delay):
            waits.append(delay)
            if len(waits) == 1:
                stack.enter_context(self.moved(self.markers[0], link=False))
            return len(waits) == 1

        def after(*args, **kwargs):
            result = recover(*args, **kwargs)
            self.assertEqual('publication_rolled_back', result['reason'])
            stack.enter_context(self.unreadable(self.markers[1]))
            return result

        with (ExitStack() as stack, learning.private_worker_file(self.state / 'timer.lock') as lock,
              patch.object(scheduler, '_standard_timer_allowed', return_value=True),
              patch.object(scheduler, '_wait_for_idle', wait),
              patch.object(scheduler, '_recover_revoked_publication', after)):
            scheduler.serve(self.project, self.profile, os.dup(lock.fileno()))
        self.assertFalse(self.skill.exists())
        record, = scheduler.registry.read().values()
        self.assertEqual('publication_rolled_back', record.get('reason'))
        self.spawn.assert_not_called()

    def test_approval_returning_at_the_publication_slot_cancels_the_rollback(self):
        from scripts import learning_candidates

        target = self.interrupt_publication()
        before = (target / 'SKILL.md').read_bytes()
        slot = learning_profile.publication_slot

        @contextmanager
        def restored(*args):
            with slot(*args) as held:
                withdrawal.close()
                yield held

        def candidate_status():
            return learning_candidates.load_candidate(candidate_id='example', state_dir=self.state)[0]['status']

        with ExitStack() as withdrawal, ExitStack() as cleanup:
            withdrawal.enter_context(self.moved(self.markers[0], link=False))
            args = cleanup.enter_context(self.retain_wake())
            with patch.object(learning_profile, 'publication_slot', restored):
                self.deliver(args)
            self.assertTrue(self.markers[0].is_file())
            self.assertEqual('applying', candidate_status())
            self.assertEqual(before, (target / 'SKILL.md').read_bytes())
            self.assertEqual([('running', 'running', None)], self.task_states())
            with self.moved(self.markers[0], link=False):
                self.deliver(args)
                self.deliver(args)
            self.assertEqual('rolled_back', candidate_status())
            self.assertFalse(target.exists())
            self.assertEqual([('interrupted', 'done', 'approval_changed')], self.task_states())

    def test_return_during_update_keeps_only_the_receipt_of_a_completed_rollback(self):
        from scripts.learning_defaults import PREFERENCES

        target = self.interrupt_publication() / 'SKILL.md'
        original = target.read_bytes()
        options = self.home / PREFERENCES

        def resume(sql):
            if sql.startswith('UPDATE learning_batch_items'):
                options.unlink()

        for edited in (True, False):
            target.write_bytes(original + b'Owner note.\n' if edited else original)
            write_json(options, {'enabled': False})
            with self.retain_wake() as args:
                self.trace_delivery(args, resume)
            self.assertFalse(options.exists())
            if edited:
                self.assertEqual(original + b'Owner note.\n', target.read_bytes())
                self.assertEqual([('running', 'running', None)], self.task_states())
            else:
                self.assertFalse(target.exists())
                self.assertEqual([('interrupted', 'done', 'approval_changed')], self.task_states())

    def test_older_profile_command_without_a_purpose_defers_before_preflight(self):
        with learning.connection(self.config):
            pass

        def without_purpose(args):
            if '--hermes-wake' in args:
                index = args.index('--hermes-wake')
                del args[index:index + 2]
            with (patch.object(scheduler, 'defer_worker', return_value=True) as preflight,
                  patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening):
                self.assertEqual(0, learning.main(args))
                preflight.assert_not_called()
                opening.assert_not_called()

        for mode in ('scheduled', 'native'):
            with self.subTest(mode=mode):
                self.replay_child(mode, without_purpose)

    def test_child_requires_original_directories_even_with_the_same_files(self):
        with learning.connection(self.config):
            pass
        self.scope = learning_profile.profile_context(self.project, self.profile)
        for mode in ('scheduled', 'native', 'idle', 'recovery'):
            if mode == 'recovery':
                self.markers[0].unlink()
            for path in (self.project, self.profile, self.profile / 'skillcraft', self.state.parent, self.state):
                def change(args):
                    with (self.replaced_directory(path),
                          patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening):
                        self.assertEqual(0, learning.main(args))
                        opening.assert_not_called()

                with self.subTest(mode=mode, path=path.name):
                    self.replay_child(mode, change)

    def test_scheduled_child_does_not_select_another_enrolled_project(self):
        with learning.connection(self.config):
            pass
        first = self.project
        self.project = self.home / 'second'
        self.enroll(timer=True)
        with learning.connection(self.config):
            pass
        second = self.project
        self.project = first
        self.enroll(timer=True)

        def redirect(args):
            with self.moved(first, link=False), ExitStack() as cleanup:
                first.symlink_to(second, target_is_directory=True)
                cleanup.callback(first.unlink)
                with (patch.object(scheduler, '_load', wraps=scheduler._load) as load,
                      patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening):
                    self.assertEqual(0, learning.main(args))
                    opening.assert_not_called()
                    load.assert_not_called()

        self.replay_child('scheduled', redirect)

    def test_child_requires_the_original_lock_before_any_scan(self):
        with learning.connection(self.config):
            pass
        path = self.state / 'worker.lock'
        for mode in ('scheduled', 'native'):
            for replacement in ('missing', 'new', 'link'):
                def change(args):
                    with self.moved(path, link=replacement == 'link'), ExitStack() as cleanup:
                        if replacement == 'new':
                            path.touch(mode=0o600)
                            cleanup.callback(path.unlink)
                        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening:
                            self.assertEqual(0, learning.main(args))
                            opening.assert_not_called()

                with self.subTest(mode=mode, replacement=replacement):
                    self.replay_child(mode, change)

    def check_idle_boundary(self, args, stage, path):
        with ExitStack() as cleanup:
            opening = None
            preflight = scheduler.defer_worker
            scan = scheduler._wake_times

            def displace():
                nonlocal opening
                self.assertIsNone(opening)
                change = self.replaced_directory(path) if path == self.project else self.moved(path, link=False)
                cleanup.enter_context(change)
                opening = cleanup.enter_context(patch.object(sqlite3, 'connect', wraps=sqlite3.connect))

            def after_scan(reader, config, record, now):
                seq, last, idle, retry = scan(reader, config, record, now)
                displace()
                return seq, last, max(idle, now + 30), retry

            def defer(config):
                displace()
                return preflight(config) if stage == 'before_scan' else False

            def finish(project, profile, lock_fd, **kwargs):
                os.close(lock_fd)
                displace()
                return {'status': 'not_due'}

            if stage == 'after_scan':
                cleanup.enter_context(patch.object(scheduler, '_wake_times', after_scan))
            elif stage == 'before_record':
                cleanup.enter_context(patch.object(scheduler, 'defer_worker', return_value=False))
                cleanup.enter_context(patch('scripts.learning_worker.work_profile', finish))
            else:
                cleanup.enter_context(patch.object(scheduler, 'defer_worker', defer))
            self.assertEqual(0, learning.main(args))
            self.assertIsNotNone(opening)
            opening.assert_not_called()

    def test_scheduled_child_keeps_its_selection_across_idle_checks(self):
        with learning.connection(self.config):
            pass
        for stage in ('before_scan', 'after_scan', 'after_defer', 'before_record'):
            for path in (self.project, self.state / 'worker.lock'):
                with self.subTest(stage=stage, path=path.name):
                    self.replay_child('scheduled', lambda args: self.check_idle_boundary(args, stage, path))

    def test_stale_private_commands_need_a_fresh_handoff(self):
        with learning.connection(self.config):
            pass

        def without_origin(args):
            if '--hermes-origin' in args:
                index = args.index('--hermes-origin')
                del args[index:index + 2]
            with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening:
                self.assertEqual(0, learning.main(args))
                opening.assert_not_called()

        for mode in ('scheduled', 'native', 'idle'):
            with self.subTest(mode=mode):
                self.replay_child(mode, without_origin)

    def test_restored_selection_can_report_idle_time_under_the_original_lock(self):
        with learning.connection(self.config):
            pass
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        with scheduler.registry.edit() as records:
            records[key].update(last_message_seq=0, last_activity_at=1)

        def restored(command, *, pass_fds, **kwargs):
            lock, = pass_fds
            fd = os.dup(lock)
            args = [*command[command.index('--hermes-home'):-1], str(fd)]
            with self.replaced_directory(self.project):
                pass
            with learning.connection(self.config) as db:
                db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                           "VALUES('hermes','s','t','assistant','{}')")
            with patch('scripts.learning_batch.run_batch') as run:
                self.assertEqual(0, learning.main(args))
                run.assert_not_called()
            with self.assertRaises(OSError):
                os.fstat(fd)

        self.spawn.side_effect = restored
        self.start('scheduled')
        self.spawn.assert_called_once()
        row = scheduler.registry.read()[key]
        self.assertEqual(('idle_wait', 1), (row['reason'], row['last_message_seq']))
        self.assertNotIn('_profile_worker_lock', row)

    def test_one_scheduled_completion_after_a_stale_wake_and_two_fresh_ones(self):
        from scripts import learning_activity, learning_after_turn, learning_batch

        with learning.connection(self.config) as db:
            learning_after_turn.ensure_schema(db)
            db.execute("INSERT INTO after_turn_queue(witness,topic,row_ids,source_harness,source_session,"
                       "source_turn,created_at,updated_at) VALUES(?,'test','[1]','hermes','s','t','2026','2026')",
                       (learning_activity.PREFIX + 'restore',))
            db.execute("CREATE TABLE completions(task INTEGER)")
            db.execute("CREATE TRIGGER finished AFTER UPDATE OF status ON after_turn_queue "
                       "WHEN NEW.status='done' AND OLD.status!='done' "
                       "BEGIN INSERT INTO completions VALUES(NEW.id); END")
            learning_batch.due(db, self.config['automation'])
            db.execute("UPDATE learning_automation_schedule SET next_due_at='2999-01-01T00:00:00+00:00'")
        with scheduler.registry.edit() as records:
            key = scheduler.registry.key(scheduler.registry.scope(self.config))
            records[key].update(last_message_seq=0, last_activity_at=1)

        def execute(command, *, pass_fds, **kwargs):
            lock, = pass_fds
            args = [*command[command.index('--hermes-home'):-1], str(os.dup(lock))]
            with ExitStack() as cleanup:
                if stale:
                    cleanup.enter_context(self.replaced_directory(self.project))
                self.assertEqual(0, learning.main(args))

        self.spawn.side_effect = execute
        for stale in (True, False, False):
            self.start('scheduled')
            self.spawn.assert_called_once()
            with learning.connection(self.config) as db:
                row = db.execute("SELECT status,(SELECT COUNT(*) FROM completions) FROM after_turn_queue").fetchone()
                self.assertEqual(('pending', 0) if stale else ('done', 1), tuple(row))
                self.assertEqual(0, db.execute("SELECT COUNT(*) FROM after_turn_attempts").fetchone()[0])

    def test_follow_up_recovery_cannot_switch_locks_after_its_scan(self):
        with learning.connection(self.config):
            pass

        def execute(command, *, pass_fds, **kwargs):
            if self.spawn.call_count == 1:
                lock, = pass_fds
                args = [*command[command.index('--hermes-home'):-1], str(os.dup(lock))]
                self.assertEqual(0, learning.main(args))

        def finish(*args, **kwargs):
            self.markers[0].unlink()
            return {'status': 'done', 'items': []}

        def scan(scope, *, scan_only):
            self.assertTrue(scan_only)
            path = self.state / 'worker.lock'
            path.rename(self.home / 'old-lock')
            path.touch(mode=0o600)
            return True

        self.spawn.side_effect = execute
        with (patch('scripts.learning_batch.run_batch', finish),
              patch.object(learning_profile, 'recover_revoked_tasks', side_effect=scan) as recovery):
            self.start('native')
            recovery.assert_called_once()
            self.spawn.assert_called_once()

    def test_recheck_hermes_before_collecting_foreground_timing(self):
        with learning.connection(self.config):
            pass
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        before = scheduler.registry.read()
        for dry in (False, True):
            for target in ('project', 'journal'):
                with self.subTest(dry=dry, target=target), ExitStack() as cleanup:
                    def ready(*args, **kwargs):
                        cleanup.enter_context(self.copied(self.project) if target == 'project'
                                              else self.displaced_journal(replace=True))
                        return {'reason': 'ready'}

                    with (patch.object(scheduler, '_inspect', side_effect=ready) as inspect,
                          patch.object(scheduler.priority, 'foreground', wraps=scheduler.priority.foreground) as timing):
                        row, = scheduler._tick({key: before[key]}, dry_run=dry)
                    inspect.assert_called_once()
                    timing.assert_not_called()
                    self.assertEqual('scope_or_journal_invalid', row['reason'])
                    self.assertEqual(before, scheduler.registry.read())
                    self.spawn.assert_not_called()

    def test_foreground_scan_keeps_the_journal_selected_by_either_timer(self):
        with learning.connection(self.config):
            pass
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        before = scheduler.registry.read()
        foreground = scheduler.priority.foreground
        for idle in (False, True):
            with self.subTest(idle=idle), ExitStack() as cleanup:
                def scan(**kwargs):
                    cleanup.enter_context(self.displaced_journal(replace=True))
                    return foreground(**kwargs)

                with (patch.object(scheduler, '_inspect', return_value={'reason': 'ready'}),
                      patch.object(scheduler.priority, 'foreground', side_effect=scan) as demand,
                      patch.object(scheduler.priority, 'live', wraps=scheduler.priority.live) as live):
                    if idle:
                        with (learning.private_worker_file(self.state / 'timer.lock') as lock,
                              patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, False]),
                              patch.object(scheduler, '_wait_for_idle', return_value=True)):
                            scheduler.serve(self.project, self.profile, os.dup(lock.fileno()))
                    else:
                        scheduler._tick({key: before[key]}, dry_run=False)
                demand.assert_called_once()
                self.assertNotIn(key, [scheduler.registry.key(c.kwargs['record']) for c in live.call_args_list])
                self.assertEqual(before, scheduler.registry.read())
                self.spawn.assert_not_called()

    def test_preview_keeps_one_hermes_selection_in_either_scan_order(self):
        project = learning.config_for(self.project)
        with learning.connection(project), learning.connection(self.config):
            pass
        registry = scheduler.registry
        shared, local = (registry.key(registry.scope(c)) for c in (project, self.config))
        before = registry.read()
        foreground = scheduler.priority.foreground
        for first in (shared, local):
            with self.subTest(first=first), ExitStack() as cleanup:
                records = {key: dict(before[key], capacity_wait_at=1 if key == first else 2) for key in (shared, local)}

                def scan(**kwargs):
                    hints = foreground(**kwargs)
                    if hints:
                        cleanup.enter_context(self.displaced_journal(replace=True))
                    return hints

                def hint(db, *, record, dry_run, config):
                    self.assertEqual(str(config['state']), record['state'])
                    self.assertEqual(str(config['task_profile']) if config.get('task_profile') else None,
                                     record['profile'])
                    return {None} if record['profile'] else set()

                with (patch.object(scheduler.priority, 'foreground', scan),
                      patch.object(scheduler.priority, 'live', hint),
                      patch.object(scheduler, '_inspect', side_effect=lambda *a, **k: {'reason': 'ready'})):
                    reports = scheduler._tick(records, dry_run=True)
                reasons = {row['journal_kind']: row['reason'] for row in reports}
                self.assertEqual('scope_or_journal_invalid', reasons['hermes'])
                self.assertEqual('would_start' if first == local else 'foreground_active', reasons['project'])
                self.assertEqual(before, registry.read())
                self.spawn.assert_not_called()

    def test_foreground_requires_the_selected_journal_through_sqlite_open(self):
        with learning.connection(self.config):
            pass
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        record = scheduler.registry.read()[key]
        selected = scheduler._tick_record(record, learning_profile.profile_context(self.project, self.profile))
        connect = sqlite3.connect

        def reopen(path, **kwargs):
            with self.displaced_journal(replace=True):
                return connect(path, **kwargs)

        with (patch.object(sqlite3, 'connect', side_effect=reopen) as opened,
              patch.object(scheduler.priority, 'live') as live):
            demand = scheduler.priority.foreground(records={key: selected})
        opened.assert_called_once()
        live.assert_not_called()
        self.assertIn(scheduler.priority.UNAVAILABLE, demand)

    def test_registry_lock_cannot_commit_a_decision_for_a_replaced_journal(self):
        with learning.connection(self.config):
            pass
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        before = scheduler.registry.read()
        edit = scheduler.registry.edit

        @contextmanager
        def delayed(*args, **kwargs):
            with edit(*args, **kwargs) as records, self.displaced_journal(replace=True):
                yield records

        with (patch.object(scheduler.registry, 'edit', delayed),
              patch.object(scheduler, '_inspect', return_value={'reason': 'not_due'}) as inspect):
            row, = scheduler._tick({key: before[key]}, dry_run=False)
        inspect.assert_called_once()
        self.assertEqual('scope_or_journal_invalid', row['reason'])
        self.assertEqual(before, scheduler.registry.read())
        self.spawn.assert_not_called()

        # Older prompt clocks are saved during the scan under the same lock.
        with edit() as records:
            records[key]['legacy_prompts'] = {'1': 0}
        before = scheduler.registry.read()
        selected = scheduler._tick_record(before[key], learning_profile.profile_context(self.project, self.profile))
        with patch.object(scheduler.registry, 'edit', delayed):
            scheduler.priority.foreground(records={key: selected})
        self.assertEqual(before, scheduler.registry.read())

    def test_tick_does_not_switch_journals_while_selecting_resources(self):
        with learning.connection(self.config):
            pass
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        for dry in (False, True):
            with self.subTest(dry=dry), ExitStack() as cleanup:
                record = scheduler.registry.read()[key]

                def exchange(config):
                    cleanup.enter_context(self.displaced_journal(replace=True))
                    return {None}

                with (patch.object(scheduler.priority, 'resources', exchange),
                      patch.object(scheduler, '_inspect', return_value={'reason': 'not_due'}) as inspect):
                    report, = scheduler._tick({key: record}, dry_run=dry)
                self.assertIn(report['reason'], ('policy_unavailable_or_disabled', 'scope_or_journal_invalid'))
                self.assertFalse((self.state / 'timer.lock').exists())
                inspect.assert_not_called()
                self.spawn.assert_not_called()
                self.assertNotIn('_profile_journal', scheduler.registry.read()[key])

    def test_disappearance_at_sqlite_open_cannot_create_a_new_worker_journal(self):
        from scripts import learning_worker

        with learning.connection(self.config):
            pass
        journal = self.state / 'journal.sqlite'
        connect = sqlite3.connect
        for moment in ('before', 'after'):
            with (self.subTest(moment=moment), ExitStack() as cleanup,
                  learning.private_worker_file(self.state / 'worker.lock') as worker_lock,
                  patch('scripts.learning_batch.run_batch', return_value={'status': 'not_due'}) as run):
                observed = []
                statements = []

                def move(path, *args, **kwargs):
                    if observed or (path != journal and not str(path).startswith(journal.as_uri())):
                        return connect(path, *args, **kwargs)
                    observed.append(True)
                    if moment == 'before':
                        cleanup.enter_context(self.displaced_journal())
                    db = connect(path, *args, **kwargs)
                    if moment == 'after':
                        cleanup.enter_context(self.displaced_journal())
                    db.set_trace_callback(statements.append)
                    return db

                fd = os.dup(worker_lock.fileno())
                with patch.object(sqlite3, 'connect', move):
                    learning_worker.work_profile(self.project, self.profile, fd)
                with self.assertRaises(OSError):
                    os.fstat(fd)
                self.assertEqual([True], observed)
                self.assertEqual([], statements)
                run.assert_not_called()

    def test_returning_the_original_name_during_open_does_not_authorize_the_copy(self):
        with learning.connection(self.config):
            pass
        journal = self.state / 'journal.sqlite'
        connect = sqlite3.connect
        for action in ('work', 'recovery', 'scheduled', 'activity'):
            with self.subTest(action=action):
                opened = []
                statements = []

                def exchange(path, *args, **kwargs):
                    if path != journal and not str(path).startswith(journal.as_uri()):
                        return connect(path, *args, **kwargs)
                    with self.displaced_journal(replace=True):
                        db = connect(path, *args, **kwargs)
                        opened.append(True)
                    db.set_trace_callback(statements.append)
                    return db

                with patch.object(sqlite3, 'connect', exchange):
                    if action == 'work':
                        with self.assertRaises(scheduler.registry.InspectionStopped):
                            with learning.connection(self.config, worker=True):
                                self.fail('worker entered the other journal')
                    elif action == 'recovery':
                        scope = learning_profile.profile_context(self.project, self.profile)
                        self.assertFalse(learning_profile.recover_revoked_tasks(scope))
                    elif action == 'scheduled':
                        self.assertTrue(scheduler.defer_worker(self.config))
                    else:
                        self.assertFalse(scheduler._note_activity(self.config))
                self.assertEqual([True], opened)
                self.assertEqual([], statements)

    def test_arm_preserves_journal_selection_across_shared_writer(self):
        with learning.connection(self.config):
            pass
        with ExitStack() as cleanup:
            starts = []

            def start(config, **kwargs):
                starts.append(config['state'])
                if not config.get('task_profile'):
                    cleanup.enter_context(self.displaced_journal(replace=True))

            with patch.object(scheduler, 'start', start):
                scheduler.arm(self.project, self.profile)
            self.assertEqual([learning.learning_state(self.project)], starts)
        with patch.object(scheduler, 'start') as start_again:
            scheduler.arm(self.project, self.profile)
        self.assertEqual([learning.learning_state(self.project), self.state],
                         [call.args[0]['state'] for call in start_again.call_args_list])

    def test_clock_update_rejects_replacement_before_write(self):
        with learning.connection(self.config):
            pass
        before = scheduler.registry.read()
        with self.displaced_journal(replace=True), patch.object(scheduler, '_save_clock') as save:
            self.assertFalse(scheduler._note_activity(self.config))
            save.assert_not_called()
        self.assertEqual(before, scheduler.registry.read())

    def test_running_timer_retries_the_original_when_just_the_database_returns(self):
        with learning.connection(self.config):
            pass
        for moment in ('startup', 'startup_policy', 'waiting', 'next_policy', 'recovery'):
            for replace in (False, True, 'link'):
                with self.subTest(moment=moment, replace=replace):
                    self.check_timer_restore(moment, replace)

    def check_timer_restore(self, moment, replace):
        journal = self.state / 'journal.sqlite'
        original = journal.stat()
        run = scheduler._run_scope
        read_policy = learning_profile.profile_policy
        with (ExitStack() as cleanup,
              patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, True, False]),
              patch.object(scheduler, '_inspect', return_value={'reason': 'not_due'}) as inspect,
              patch.object(scheduler, '_admit', return_value=False)):
            calls = []

            def change():
                if replace == 'link':
                    cleanup.enter_context(self.moved(journal))
                else:
                    cleanup.enter_context(self.displaced_journal(replace=replace))

            def handoff(command, *, pass_fds, **kwargs):
                lock, = pass_fds
                args = command[command.index('--hermes-home'):]
                args[-1] = str(os.dup(lock))
                if moment == 'startup':
                    change()
                with patch.object(learning_profile, 'profile_policy', select):
                    self.assertEqual(0, learning.main(args))

            def select(*args, **kwargs):
                if (moment == 'startup_policy' and not calls) or (moment == 'next_policy' and len(calls) == 1):
                    change()
                return read_policy(*args, **kwargs)

            def enter_recovery(*args, **kwargs):
                if moment == 'recovery' and len(calls) == 1:
                    change()
                return run(*args, **kwargs)

            def wait(seconds):
                calls.append(seconds)
                if len(calls) == 1:
                    if moment == 'waiting':
                        change()
                else:
                    inspect.assert_not_called()
                    cleanup.close()
                return True

            self.spawn.side_effect = handoff
            with patch.object(scheduler, '_wait_for_idle', wait), patch.object(scheduler, '_run_scope', enter_recovery):
                self.start('idle')
            self.spawn.assert_called_once()
            inspect.assert_called_once()
            self.assertTrue(os.path.samestat(original, journal.stat()))
            self.assertEqual(2, len(calls))
            self.assertTrue(all(delay > 0 for delay in calls))

    def test_withdrawn_timer_waits_only_for_local_restoration(self):
        with learning.connection(self.config):
            pass
        # An empty staging directory is not a pending restoration.
        (self.state / 'candidates').mkdir(exist_ok=True)
        for pending in (False, True):
            if pending:
                self.stage_interrupted_creation()
            for replace in (False, True):
                with (self.subTest(pending=pending, replace=replace), ExitStack() as cleanup,
                      learning.private_worker_file(self.state / 'timer.lock') as lock,
                      patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, True, False]),
                      patch.object(scheduler, '_inspect') as inspect,
                      patch('scripts.learning_scheduler_creation.recover_creations', return_value=set()) as restore,
                      ExitStack() as displaced):
                    delays = []

                    def wait(seconds):
                        delays.append(seconds)
                        if len(delays) == 1:
                            cleanup.enter_context(self.moved(self.markers[0], link=False))
                            displaced.enter_context(self.displaced_journal(replace=replace))
                        else:
                            restore.assert_not_called()
                            displaced.close()
                        return True

                    with patch.object(scheduler, '_wait_for_idle', wait):
                        scheduler.serve(self.project, self.profile, os.dup(lock.fileno()))
                    inspect.assert_not_called()
                    self.spawn.assert_not_called()
                    self.assertEqual(int(pending), restore.call_count)
                    self.assertEqual(2 if pending else 1, len(delays))

    def stage_interrupted_creation(self):
        name = 'auto-1-1234567890abcdef'
        write_json(self.state / 'candidates' / name / 'candidate.json',
                   {'id': name, 'kind': 'new', 'status': 'applying', 'name': 'synthetic'})

    def test_timer_retries_missing_database_during_local_restoration(self):
        with learning.connection(self.config):
            pass
        self.stage_interrupted_creation()
        original = scheduler._journal
        for boundary in (1, 2, 3):
            with (self.subTest(boundary=boundary), ExitStack() as cleanup, ExitStack() as displaced,
                  learning.private_worker_file(self.state / 'timer.lock') as lock,
                  patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, True, False]),
                  patch.object(scheduler, '_inspect') as inspect,
                  patch('scripts.learning_scheduler_creation.recover_creations', return_value=set()) as restore):
                delays = []
                checks = []

                def wait(seconds):
                    delays.append(seconds)
                    if len(delays) == 1:
                        cleanup.enter_context(self.moved(self.markers[0], link=False))
                    else:
                        restore.assert_not_called()
                        displaced.close()
                    return True

                def open_journal(state):
                    if state == self.state and len(delays) == 1:
                        checks.append(True)
                        if len(checks) == boundary:
                            displaced.enter_context(self.displaced_journal())
                    return original(state)

                with (patch.object(scheduler, '_wait_for_idle', wait),
                      patch.object(scheduler, '_journal', open_journal)):
                    scheduler.serve(self.project, self.profile, os.dup(lock.fileno()))
                self.assertEqual(boundary, len(checks))
                inspect.assert_not_called()
                self.spawn.assert_not_called()
                restore.assert_called_once()
                self.assertEqual(2, len(delays))

    def test_creation_recovery_rechecks_journal_after_batch_lock(self):
        from scripts import learning_scheduler_creation as creation

        with learning.connection(self.config):
            pass
        self.stage_interrupted_creation()
        self.markers[0].unlink()
        (self.state / 'batch.lock').touch(mode=0o600)
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        existing = creation._existing_lock
        for replace in (False, True):
            with self.subTest(replace=replace), ExitStack() as cleanup:
                entered = []

                @contextmanager
                def exchange(path):
                    with existing(path):
                        entered.append(path.name)
                        cleanup.enter_context(self.displaced_journal(replace=replace))
                        yield

                with (patch.object(creation, '_existing_lock', exchange),
                      patch.object(creation, '_recover_one', return_value='needs_review') as one):
                    scheduler._tick({key: scheduler.registry.read()[key]}, dry_run=False)
                self.assertEqual(['batch.lock'], entered)
                one.assert_not_called()
                self.spawn.assert_not_called()
        with patch.object(creation, '_recover_one', return_value='needs_review') as one:
            scheduler._tick({key: scheduler.registry.read()[key]}, dry_run=False)
        one.assert_called_once()

    def test_interrupted_recovery_check_does_not_hide_another_live_scope(self):
        with learning.connection(self.config):
            pass
        shared = learning.config_for(self.project)
        with learning.connection(shared):
            pass
        self.markers[0].unlink()
        (self.state / 'revisions').mkdir(exist_ok=True)
        records = [scheduler.registry.scope(config) for config in (self.config, shared)]
        ordered = {scheduler.registry.key(row): row for row in records}
        connect = sqlite3.connect
        journal = self.state / 'journal.sqlite'

        def exchange(path, *args, **kwargs):
            if str(path).startswith(journal.as_uri()):
                with self.displaced_journal(replace=True):
                    return connect(path, *args, **kwargs)
            return connect(path, *args, **kwargs)

        with (patch.object(scheduler.registry, 'read', return_value=ordered),
              patch.object(sqlite3, 'connect', exchange)):
            self.assertEqual([records[1]], [row for row, _ in scheduler._live_scopes(recover=True)])

    def test_native_managed_profile_arms_both_timers_without_authored_markers(self):
        project = self.home / 'managed'
        project.mkdir()
        profile = self.home / 'managed-hermes'
        profile.mkdir(mode=0o700)
        inventory = learning.native_inventory(project, 'hermes', 'test:model', hermes_home=profile)
        self.assertTrue(inventory['auto_import'])
        shared = learning.config_for(project)
        self.assertTrue(shared['managed_defaults'])
        with learning.connection(shared):
            pass
        for role in ('user', 'assistant'):
            self.assertTrue(learning.observe(project, 'hermes', 'session', 'turn', role, 'test', [],
                                             hermes_home=profile, arm_on_completion=True, artifact_snapshot=False))
        local = scheduler._load(project, profile)
        self.assertIsNotNone(local)
        records = scheduler.registry.read()
        for config in (shared, local):
            self.assertFalse((config['state'] / 'enabled').exists())
            key = scheduler.registry.key(scheduler.registry.scope(config))
            self.assertGreater(records[key].get('last_activity_at', 0), 0)
            self.assertNotIn('profile_timer', records[key])

        # A first authored policy can replace defaults under a live timer.
        with (learning.private_worker_file(local['state'] / 'timer.lock') as lock,
              self.moved_copy(local['state'] / 'journal.sqlite')):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with redirect_stdout(StringIO()):
                self.assertEqual(0, learning.main(['--hermes-home', str(profile), 'enable', str(project),
                                                   '--harness', 'hermes', '--model', 'test:model']))
            for role in ('user', 'assistant'):
                self.assertTrue(learning.observe(project, 'hermes', 'session', 'next', role, 'test', [],
                                                 hermes_home=profile, arm_on_completion=True, artifact_snapshot=False))
            fresh = scheduler._load(project, profile)
            self.assertIsNotNone(fresh)
            self.assertFalse(fresh['managed_defaults'])
            self.assertTrue(scheduler._timer_requested(fresh, scheduler._registered_scope(fresh)))

    def test_completion_must_match_the_journal_and_enrollment_that_armed_it(self):
        journal = self.state / 'journal.sqlite'
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        arm = scheduler.arm

        def observe(turn, role):
            self.assertTrue(learning.observe(self.project, 'hermes', 'session', turn, role,
                                             'sample', [], hermes_home=self.profile,
                                             arm_on_completion=True, artifact_snapshot=False))

        def enable():
            with redirect_stdout(StringIO()):
                self.assertEqual(0, learning.main(['--hermes-home', str(self.profile), 'enable',
                                                   str(self.project), '--auto-import']))

        for case in ('other_file', 'new_approval', 'same_sequence', 'busy'):
            with (self.subTest(case=case), ExitStack() as cleanup,
                  learning.private_worker_file(self.state / 'timer.lock') as lock):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                observe(case, 'user')
                if case in ('same_sequence', 'busy'):
                    enable()
                    with learning.connection(self.config) as db:
                        seq = scheduler._message_seq(db) + 1
                    with scheduler.registry.edit() as records:
                        records[key].update(last_message_seq=0 if case == 'busy' else seq, last_activity_at=1)

                def after_commit(*args, **kwargs):
                    if case == 'other_file':
                        cleanup.enter_context(self.moved_copy(journal))
                    if case in ('other_file', 'new_approval'):
                        enable()
                    if case == 'busy':
                        error = sqlite3.OperationalError('database is locked')
                        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                        with patch.object(scheduler, '_existing_journal', side_effect=error):
                            return arm(*args, **kwargs)
                    arm(*args, **kwargs)

                with patch.object(scheduler, 'arm', side_effect=after_commit) as invoked:
                    observe(case, 'assistant')
                invoked.assert_called_once()
                row = scheduler.registry.read()[key]
                self.assertEqual(case in ('same_sequence', 'busy'), row['profile_timer']['armed'])
                if case in ('same_sequence', 'busy'):
                    self.assertEqual(seq, row['last_message_seq'])
                    self.assertGreater(row['last_activity_at'], 1)

    def test_idle_timer_handoff_needs_explicit_renewal_and_new_activity_for_that_file(self):
        with learning.connection(self.config):
            pass
        for case in ('arm_only', 'renew_only', 'before_register', 'third_file', 'after_activity', 'shared', 'shared_turn',
                     'revoked', 'renew', 'retry', 'busy', 'startup', 'rebuild', 'new_grant', 'new_turn'):
            with self.subTest(case=case):
                self.check_timer_handoff(case)

    def check_timer_handoff(self, case):
        journal = self.state / 'journal.sqlite'
        original = journal.stat()
        key = scheduler.registry.key(scheduler.registry.scope(self.config))
        transfers = []
        attempts = []
        delays = []
        inspected = []
        register = learning.register_enrollment

        def finish(*args, **kwargs):
            if case == 'before_register':
                cleanup.enter_context(self.moved_copy(journal))
            return register(*args, **kwargs)

        def renew():
            saved = cleanup.enter_context(self.moved(journal, link=False))
            shutil.copy2(saved, journal)
            if case == 'rebuild':
                (scheduler.registry.directory() / 'registry.json').rename(self.home / 'old-registry')
                with self.assertRaises(scheduler.registry.ProjectChanged):
                    learning.config_for(self.project, hermes_home=self.profile)
                scheduler.registry.confirm_project(self.project)
                scheduler.registry.confirm_project(self.project, self.profile)
            if case != 'arm_only':
                with redirect_stdout(StringIO()):
                    self.assertEqual(0, learning.main(['--hermes-home', str(self.profile), 'enable',
                                                      str(self.project), '--auto-import']))
            if case == 'third_file':
                cleanup.enter_context(self.moved_copy(journal))
            if case != 'renew_only':
                with ExitStack() as during_arm:
                    if case == 'busy':
                        error = sqlite3.OperationalError('database is locked')
                        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                        during_arm.enter_context(patch.object(scheduler, '_existing_journal', side_effect=error))
                    for _ in range(2):
                        current = scheduler._load(self.project, self.profile)
                        self.assertTrue(scheduler.start(current))
            if case == 'after_activity':
                cleanup.enter_context(self.moved_copy(journal))
            if case == 'revoked':
                cleanup.enter_context(self.moved(self.markers[0], link=False))
            if case in ('shared', 'shared_turn'):
                with redirect_stdout(StringIO()):
                    self.assertEqual(0, learning.main(['enable', str(self.project)]))
                if case == 'shared_turn':
                    self.assertTrue(scheduler.start(scheduler._load(self.project, self.profile)))

        def receive(command, *, pass_fds, **kwargs):
            self.assertIn('idle-timer', command)
            self.assertTrue(scheduler._held(self.state / 'timer.lock'))
            attempts.append(True)
            if case == 'retry' and len(attempts) == 1:
                raise OSError('synthetic spawn error')
            args = command[command.index('--hermes-home'):]
            args[-1] = str(os.dup(pass_fds[0]))
            transfers.append(args)

        def wait(seconds):
            delays.append(seconds)
            if len(delays) == 1:
                renew()
            return len(delays) <= 2

        def inspect(db, config, record, now, **kwargs):
            inspected.append(config['_profile_journal'])
            if case == 'renew':
                return {'reason': 'idle_wait', 'next_due_at': now + 8}
            return {'reason': 'not_due'}

        with (ExitStack() as cleanup, patch.object(scheduler, '_standard_timer_allowed', return_value=True),
              patch.object(scheduler, '_launchagent_active', return_value=False),
              patch('scripts.learning_agent_lifecycle.scheduler_mode', return_value='standard'),
              patch.object(learning, 'register_enrollment', finish),
              patch.object(scheduler, '_inspect', inspect),
              patch.object(scheduler, '_admit', return_value=False)):
            self.spawn.side_effect = receive
            with (learning.private_worker_file(self.state / 'timer.lock') as lock,
                  patch.object(scheduler, '_wait_for_idle', wait)):
                scheduler.serve(self.project, self.profile, os.dup(lock.fileno()))
            self.assertEqual([], inspected)
            renewed = case in ('renew', 'retry', 'busy', 'startup', 'rebuild', 'new_grant', 'new_turn', 'shared_turn')
            self.assertEqual(2 if case == 'retry' else int(renewed), len(attempts))
            self.assertEqual(int(renewed), len(transfers))
            if renewed:
                self.assertTrue(scheduler._held(self.state / 'timer.lock'))
                fresh = journal.stat()
                self.assertFalse(os.path.samestat(original, fresh))
                if case == 'startup':
                    cleanup.enter_context(self.moved_copy(journal))
                if case in ('new_grant', 'new_turn'):
                    with redirect_stdout(StringIO()):
                        self.assertEqual(0, learning.main(['--hermes-home', str(self.profile), 'enable',
                                                          str(self.project), '--auto-import']))
                    if case == 'new_turn':
                        self.assertTrue(scheduler.start(scheduler._load(self.project, self.profile)))
                with patch.object(scheduler, '_wait_for_idle', side_effect=[True, False]) as idle:
                    self.assertEqual(0, learning.main(transfers[0]))
                if case in ('startup', 'new_grant'):
                    self.assertEqual([], inspected)
                    self.assertEqual(case == 'startup', scheduler.registry.read()[key]['profile_timer']['armed'])
                else:
                    self.assertEqual(0, idle.call_args_list[0].args[0])
                    if case == 'renew':
                        self.assertEqual(8, idle.call_args_list[1].args[0])
                    self.assertEqual([(fresh.st_dev, fresh.st_ino)], inspected)
                    self.assertNotIn('profile_timer', scheduler.registry.read()[key])
            self.assertFalse(scheduler._held(self.state / 'timer.lock'))
        self.assertTrue(os.path.samestat(original, journal.stat()))

    @contextmanager
    def moved_copy(self, path):
        other = self.home / 'reapproved-copy'
        path.rename(other)
        try:
            shutil.copy2(other, path)
            yield
        finally:
            other.rename(path)
