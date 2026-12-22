"""Withdrawal between a worker handoff and ordinary journal initialization."""
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_automation, learning_batch, learning_profile, learning_worker
from scripts import learning_scheduler as scheduler
from scripts.utils import write_json


class WorkerEnrollmentTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.base / 'home'
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), learning.INTERNAL: '0'}))
        self.enterContext(patch('scripts.learning_scheduler._launchagent_active', return_value=True))
        self.enterContext(patch('scripts.learning_scheduler.ensure_fallback', return_value=False))
        self.wake = self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch.object(learning_worker, 'wake', self.wake))
        self.real_batch = learning_batch.run_batch
        self.batch = self.enterContext(patch.object(learning_batch, 'run_batch',
                                                    return_value={'status': 'not_due', 'items': []}))

    def enroll(self, scope='project', *, timer=True, periodic=False):
        root = self.home if scope == 'home' else self.base / ('project-' + str(timer))
        root.mkdir(exist_ok=True)
        policy = learning_automation.automatic_policy(scope, 'codex', 'offline')
        policy['automation'].update(scheduler={'enabled': timer}, periodic_review={'enabled': periodic},
                                    auto_apply=False, ab_before_apply=False)
        write_json(root / learning.CONFIG, policy)
        with redirect_stdout(StringIO()):
            self.assertEqual(0, learning.main(['enable', str(root)]))
        config = learning.config_for(root)
        self.assertEqual(timer, bool(scheduler.policy(config)))
        with learning.connection(config):
            pass
        self.wake.reset_mock()
        self.batch.reset_mock()
        return config

    @contextmanager
    def withdraw_on_open(self, config, marker, *, opening=1):
        connect = sqlite3.connect
        calls = 0
        reads = []
        saved = marker.with_name('withheld')

        def withdraw(path, *args, **kwargs):
            nonlocal calls
            db = connect(path, *args, **kwargs)
            if path == config['state'] / 'journal.sqlite':
                calls += 1
                if calls == opening:
                    marker.rename(saved)
                if calls >= opening:
                    db.set_trace_callback(lambda sql: reads.append(sql.split()[0]))
            return db

        try:
            with patch.object(sqlite3, 'connect', side_effect=withdraw):
                yield
            self.assertTrue(saved.exists())
            self.assertEqual([], reads)
        finally:
            if saved.exists():
                saved.rename(marker)

    def invoke(self, config):
        with learning.private_worker_file(config['state'] / 'worker.lock') as lock:
            fd = os.dup(lock.fileno())
            if config.get('task_profile'):
                result = learning_worker.work_profile(config['root'], config['task_profile'], fd)
            else:
                result = learning_worker.work(config, lock_fd=fd)
            with self.assertRaises(OSError):
                os.fstat(fd)
        self.assertEqual('0', os.environ[learning.INTERNAL])
        return result

    def queued_worker(self, scope='project', *, timer=True):
        from scripts import learning_activity, learning_after_turn

        project = self.enroll('home' if scope == 'home' else 'project', timer=timer)
        config = project
        prefix = learning_after_turn.REPEATED_WITNESS_PREFIX
        if scope.startswith('hermes'):
            profile = self.base / f'{scope}-{timer}'
            profile.mkdir(mode=0o700)
            with redirect_stdout(StringIO()):
                self.assertEqual(0, learning.main(['--hermes-home', str(profile), 'enable',
                                                   str(project['root']), '--auto-import']))
            config = learning_profile.profile_policy(learning_profile.profile_context(project['root'], profile))
            prefix = learning_activity.PREFIX
        marker = (project if scope == 'hermes-project' else config)['state'] / 'enabled'
        with learning.connection(config) as db:
            learning_after_turn.ensure_schema(db)
            task = db.execute(
                "INSERT INTO after_turn_queue(witness,topic,row_ids,source_harness,source_session,source_turn,"
                "created_at,updated_at) VALUES(?,'test','[1]','hermes','s','t','2026-01-01','2026-01-01')",
                (prefix + f'{scope}-{timer}',)).lastrowid
            learning_batch.due(db, config['automation'])
            db.execute("UPDATE learning_automation_schedule SET next_due_at='2999-01-01T00:00:00+00:00'")
        self.batch.side_effect = self.real_batch
        self.wake.reset_mock()
        return config, marker, task

    def assert_queue(self, config, task, expected):
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            row = db.execute('SELECT status,batch_id,attempt_batch_id FROM after_turn_queue WHERE id=?',
                             (task,)).fetchone()
            self.assertEqual((expected, None, None), row)
            for table in ('learning_batches', 'after_turn_attempts', 'after_turn_admissions'):
                self.assertEqual(0, db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], table)

    def test_withdrawal_between_batches_preserves_result_without_scanning_queue(self):
        for timer in (False, True):
            for scope in ('project', 'home', 'hermes-profile', 'hermes-project'):
                with self.subTest(scope=scope, timer=timer):
                    config, marker, task = self.queued_worker(scope, timer=timer)
                    held = marker.with_name('withheld')
                    reads = []
                    first = []

                    def run(config, db, **kwargs):
                        result = self.real_batch(config, db, **kwargs)
                        if not first:
                            first.append(result)
                            marker.rename(held)
                            db.set_trace_callback(lambda sql: reads.append(sql) if 'after_turn_' in sql else None)
                        return result

                    self.batch.side_effect = run
                    with patch.object(learning_profile, 'wake_profile') as profile_wake:
                        report = self.invoke(config)
                    self.assertTrue(held.exists())
                    held.rename(marker)
                    self.assertEqual('not_due', first[0]['status'])
                    self.assertEqual(first[0], report)
                    self.assertEqual([], reads)
                    self.batch.assert_called_once()
                    self.wake.assert_not_called()
                    profile_wake.assert_not_called()
                    self.assert_queue(config, task, 'pending')
                    self.batch.side_effect = self.real_batch
                    self.invoke(config)
                    self.invoke(config)
                    self.assert_queue(config, task, 'done')
                    self.assertEqual([task], [c.kwargs['after_turn_id'] for c in self.batch.call_args_list
                                              if 'after_turn_id' in c.kwargs])

    def test_existing_queue_schemas_need_only_one_guarded_read_each(self):
        from scripts import learning_after_turn
        from scripts.learning_scheduler_registry import Inspection, InspectionStopped

        with closing(sqlite3.connect(':memory:')) as db:
            for ensure in (learning_after_turn.ensure_schema, learning_batch._ensure_schema):
                with self.subTest(schema=ensure.__module__):
                    ensure(db)
                    seen = []
                    db.set_trace_callback(seen.append)
                    reader = Inspection(db, lambda: not seen)
                    ensure(reader)
                    with self.assertRaises(InspectionStopped):
                        reader.execute('SELECT id FROM after_turn_queue')
                    self.assertEqual(1, len(seen))
                    self.assertTrue(seen[0].lstrip().startswith('SELECT'))
                    db.set_trace_callback(None)

    def test_partial_queue_schemas_still_recheck_and_migrate(self):
        from scripts import learning_after_turn
        from scripts.learning_scheduler_registry import Inspection, InspectionStopped

        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(learning_after_turn.SCHEMA.replace('    attempt_batch_id INTEGER,', ''))
            db.execute('DROP INDEX after_turn_attempts_reserved_at')
            db.executescript(learning_batch.SCHEMA.replace(',\n    schedule_kind TEXT', ''))
            for ensure, table, column in (
                    (learning_after_turn.ensure_schema, 'after_turn_queue', 'attempt_batch_id'),
                    (learning_batch._ensure_schema, 'learning_batches', 'schedule_kind')):
                with self.subTest(table=table):
                    seen = []
                    db.set_trace_callback(seen.append)
                    with self.assertRaises(InspectionStopped):
                        ensure(Inspection(db, lambda: not seen))
                    db.set_trace_callback(None)
                    self.assertEqual(1, len(seen))
                    self.assertNotIn(column, {row[1] for row in db.execute(f'PRAGMA table_info({table})')})
                    ensure(Inspection(db, lambda: True))
                    self.assertIn(column, {row[1] for row in db.execute(f'PRAGMA table_info({table})')})
            self.assertIn('after_turn_attempts_reserved_at',
                          {row[1] for row in db.execute('PRAGMA index_list(after_turn_attempts)')})

    def test_unreadable_enrollment_after_queue_selection_prevents_start(self):
        from scripts import learning_after_turn

        config, marker, task = self.queued_worker()
        selected = False
        read = learning.read_regular
        budget = learning_after_turn.budget_available

        def unavailable(path, *args, **kwargs):
            if selected and path == marker:
                raise PermissionError('Temporary read failure')
            return read(path, *args, **kwargs)

        def select(*args, **kwargs):
            nonlocal selected
            allowed = budget(*args, **kwargs)
            selected = True
            return allowed

        with (patch.object(learning_after_turn, 'budget_available', select),
              patch.object(learning, 'read_regular', unavailable)):
            report = self.invoke(config)
        self.assertTrue(selected)
        self.assertEqual('not_due', report['status'])
        self.batch.assert_called_once()
        self.assert_queue(config, task, 'pending')
        self.invoke(config)
        self.assert_queue(config, task, 'done')

    def test_withdrawal_after_batch_lock_or_during_settlement_keeps_the_row(self):
        real_lock = learning_batch._batch_lock
        for timer, point in ((False, 'lock'), (True, 'settle')):
            with self.subTest(point=point):
                config, marker, task = self.queued_worker(timer=timer)
                held = marker.with_name('withheld')
                writes = []

                @contextmanager
                def locked(config):
                    with real_lock(config):
                        if point == 'lock':
                            marker.rename(held)
                        yield

                def trace(sql):
                    if sql.startswith('UPDATE after_turn_queue'):
                        writes.append(sql)
                        if point == 'settle' and marker.exists():
                            marker.rename(held)

                def run(config, db, **kwargs):
                    if kwargs.get('after_turn_id') == task:
                        db.set_trace_callback(trace)
                    return self.real_batch(config, db, **kwargs)

                self.batch.side_effect = run
                with patch.object(learning_batch, '_batch_lock', locked):
                    report = self.invoke(config)
                self.assertTrue(held.exists())
                held.rename(marker)
                self.assertEqual('not_due', report['status'])
                self.assertEqual(point == 'settle', bool(writes))
                self.assert_queue(config, task, 'pending')
                self.batch.side_effect = self.real_batch
                self.invoke(config)
                self.assert_queue(config, task, 'done')

    def test_withdrawal_while_a_queue_update_times_out_preserves_the_first_result(self):
        config, marker, task = self.queued_worker()
        held = marker.with_name('withheld')
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as other:
            def trace(sql):
                if sql.startswith('UPDATE after_turn_queue') and marker.exists():
                    marker.rename(held)

            def run(config, db, **kwargs):
                if 'after_turn_id' in kwargs:
                    other.execute('BEGIN IMMEDIATE')
                    db.execute('PRAGMA busy_timeout=1')
                    db.set_trace_callback(trace)
                try:
                    return self.real_batch(config, db, **kwargs)
                finally:
                    other.rollback()

            self.batch.side_effect = run
            report = self.invoke(config)
        held.rename(marker)
        self.assertEqual({'status': 'not_due', 'items': []}, report)
        self.assert_queue(config, task, 'pending')

    def test_commit_blocked_by_a_reader_rechecks_before_retrying(self):
        connect = sqlite3.connect
        for withdraw in (True, False):
            with self.subTest(withdraw=withdraw):
                config, marker, task = self.queued_worker(timer=withdraw)
                held = marker.with_name('withheld')
                journal = config['state'] / 'journal.sqlite'
                busy = []
                with closing(connect(journal)) as blocker:
                    class Writer(sqlite3.Connection):
                        def commit(self):
                            try:
                                super().commit()
                            except sqlite3.OperationalError as error:
                                if error.sqlite_errorcode == sqlite3.SQLITE_BUSY and blocker.in_transaction:
                                    busy.append(True)
                                    if withdraw:
                                        marker.rename(held)
                                    blocker.rollback()
                                raise

                    def open_journal(path, *args, **kwargs):
                        if path == journal:
                            kwargs['factory'] = Writer
                        return connect(path, *args, **kwargs)

                    def run(config, db, **kwargs):
                        if 'after_turn_id' not in kwargs:
                            return self.real_batch(config, db, **kwargs)
                        db.execute('PRAGMA busy_timeout=100')
                        blocker.execute('BEGIN')
                        blocker.execute('SELECT id FROM after_turn_queue').fetchall()
                        try:
                            return self.real_batch(config, db, **kwargs)
                        finally:
                            self.assertEqual(100, db.execute('PRAGMA busy_timeout').fetchone()[0])

                    self.batch.side_effect = run
                    with patch.object(sqlite3, 'connect', open_journal):
                        report = self.invoke(config)
                self.assertEqual([True], busy)
                self.assertEqual('not_due' if withdraw else 'no_evidence', report['status'])
                if withdraw:
                    held.rename(marker)
                    self.assert_queue(config, task, 'pending')
                    self.batch.side_effect = self.real_batch
                    self.invoke(config)
                self.assert_queue(config, task, 'done')

    def test_checked_commit_honors_no_wait_and_propagates_other_errors(self):
        config = self.enroll()
        path = self.base / 'busy.sqlite'
        with closing(sqlite3.connect(path, timeout=0)) as db, closing(sqlite3.connect(path)) as other:
            db.execute('CREATE TABLE pending (id INTEGER PRIMARY KEY)')
            other.execute('BEGIN')
            other.execute('SELECT * FROM pending').fetchall()
            reader = scheduler.worker_reader(config, db, background=True)
            db.execute('INSERT INTO pending VALUES (1)')
            with self.assertRaises(sqlite3.OperationalError) as caught:
                reader.commit()
            self.assertEqual(sqlite3.SQLITE_BUSY, caught.exception.sqlite_errorcode)
            self.assertTrue(db.in_transaction)
            self.assertEqual(0, db.execute('PRAGMA busy_timeout').fetchone()[0])
            db.rollback()
            other.rollback()
            db.execute('PRAGMA busy_timeout=2000')
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('CREATE TABLE child (parent REFERENCES pending(id) DEFERRABLE INITIALLY DEFERRED)')
            db.execute('INSERT INTO child VALUES (1)')
            with self.assertRaises(sqlite3.IntegrityError):
                reader.commit()
            self.assertEqual(2000, db.execute('PRAGMA busy_timeout').fetchone()[0])
            db.rollback()
            self.assertEqual([], db.execute('SELECT * FROM pending').fetchall())

    def test_expired_commit_does_not_retry_after_rechecking(self):
        config = self.enroll()
        path = self.base / 'deadline.sqlite'
        with closing(sqlite3.connect(path, timeout=0.01)) as db, closing(sqlite3.connect(path)) as other:
            db.execute('CREATE TABLE pending (id INTEGER PRIMARY KEY)')
            other.execute('BEGIN')
            other.execute('SELECT * FROM pending').fetchall()
            db.execute('INSERT INTO pending VALUES (1)')
            reader = scheduler.worker_reader(config, db, background=True)
            clock = 0
            checks = 0

            def recheck(*args, **kwargs):
                nonlocal clock, checks
                checks += 1
                if checks == 2:
                    other.rollback()
                    clock += 0.02
                return True

            with (patch.object(scheduler, 'launch_approved', recheck),
                  patch('scripts.learning_scheduler_registry.time') as timer):
                timer.monotonic.side_effect = lambda: clock
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    reader.commit()
            self.assertEqual(sqlite3.SQLITE_BUSY, caught.exception.sqlite_errorcode)
            self.assertEqual(2, checks)
            self.assertTrue(db.in_transaction)
            self.assertEqual(10, db.execute('PRAGMA busy_timeout').fetchone()[0])
            db.rollback()

    def test_blocked_queue_read_needs_fresh_approval_before_fetching(self):
        from scripts.learning_scheduler_registry import InspectionStopped

        config, marker, _ = self.queued_worker()
        path = config['state'] / 'journal.sqlite'
        query = 'SELECT id FROM after_turn_queue'
        held = marker.with_name('withheld')
        with closing(sqlite3.connect(path)) as other:
            class Reader(sqlite3.Connection):
                def execute(self, sql, *args):
                    try:
                        return super().execute(sql, *args)
                    except sqlite3.OperationalError as error:
                        if sql == query and error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                            marker.rename(held)
                            other.rollback()
                        raise

            with closing(sqlite3.connect(path, timeout=0.1, factory=Reader)) as db:
                reader = scheduler.worker_reader(config, db, background=True)
                other.execute('BEGIN EXCLUSIVE')
                with self.assertRaises(InspectionStopped):
                    reader.execute(query)
                self.assertEqual(100, db.execute('PRAGMA busy_timeout').fetchone()[0])
                held.rename(marker)
                self.assertEqual(1, len(reader.execute(query).fetchall()))

    def test_saved_lesson_selection_is_not_authority_to_start_a_retry(self):
        config = self.enroll()
        marker = config['state'] / 'enabled'
        held = marker.with_name('withheld')
        first = {'status': 'not_due', 'items': [], 'receipt': 42}
        self.batch.return_value = first

        def selected(*args):
            marker.rename(held)
            return 'a' * 64

        with patch('scripts.learning_replay.automatic_lesson', selected):
            report = self.invoke(config)
        self.assertTrue(held.exists())
        held.rename(marker)
        self.assertEqual(first, report)
        self.batch.assert_called_once()
        self.wake.assert_not_called()

    def test_unavailable_policy_cannot_erase_the_result_before_periodic_work(self):
        config = self.enroll(timer=False, periodic=True)
        original = learning.read_learning_config
        result = {'status': 'done', 'items': [], 'receipt': 42}
        self.batch.return_value = result

        def unavailable(root):
            if self.batch.called:
                raise PermissionError('temporary policy error')
            return original(root)

        with patch.object(learning, 'read_learning_config', unavailable):
            self.assertEqual(result, self.invoke(config))
        self.wake.assert_not_called()

    def test_unreadable_profile_is_not_a_revocation_or_a_reason_to_discard_a_result(self):
        config, marker, _ = self.queued_worker('hermes-profile', timer=False)
        with learning.connection(config) as db:
            db.execute("INSERT INTO learning_batches(status,created_at,updated_at,report) "
                       "VALUES('running','2026-01-01','2026-01-01','{}')")
            db.execute("INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,"
                       "row_ids,status,updated_at) VALUES(1,0,'reflect','task-test','test','observations',"
                       "'[]','running','2026-01-01')")
        result = {'status': 'done', 'items': [], 'receipt': 42}
        self.batch.side_effect = None
        self.batch.return_value = result
        read = learning.read_regular
        journal_stat = learning_profile.journal_stat

        def unavailable(path, **kw):
            if path == marker and self.batch.called:
                raise PermissionError('temporary profile error')
            return read(path, **kw)

        def unavailable_journal(path):
            if self.batch.called:
                raise PermissionError('temporary journal error')
            return journal_stat(path)

        with self.subTest(moment='completion'), patch.object(learning_profile, 'journal_stat', unavailable_journal):
            self.assertEqual(result, self.invoke(config))
        self.batch.reset_mock()
        with patch.object(learning, 'read_regular', unavailable):
            with self.subTest(moment='wake'):
                self.assertEqual(result, self.invoke(config))
                self.wake.assert_not_called()
            with self.subTest(moment='start'):
                self.invoke(config)
                self.batch.assert_called_once()
                with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
                    self.assertEqual('running', db.execute('SELECT status FROM learning_batches').fetchone()[0])
        # An actual withdrawal must still allow recovery of interrupted items.
        marker.unlink()
        self.invoke(config)
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertEqual('interrupted', db.execute('SELECT status FROM learning_batches').fetchone()[0])

    def test_deadline_change_during_follow_up_rechecks_before_early_return(self):
        config, marker, task = self.queued_worker(timer=False)
        held = marker.with_name('withheld')

        def trace(sql):
            if sql.startswith('INSERT INTO learning_automation_schedule') and marker.exists():
                marker.rename(held)

        def run(config, db, **kw):
            report = self.real_batch(config, db, **kw)
            if 'after_turn_id' not in kw:
                self.assertEqual('not_due', report['status'])
                # A missing deadline makes the next due check seed the schedule.
                db.execute('DELETE FROM learning_automation_schedule')
                db.commit()
                db.set_trace_callback(trace)
            return report

        self.batch.side_effect = run
        report = self.invoke(config)
        self.assertTrue(held.exists())
        held.rename(marker)
        self.assertEqual('not_due', report['status'])
        self.assert_queue(config, task, 'pending')
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertIsNone(db.execute('SELECT id FROM learning_automation_schedule').fetchone())

    def test_periodic_follow_up_rechecks_after_waiting_for_its_writer(self):
        config = self.enroll(timer=False, periodic=True)
        marker = config['state'] / 'enabled'
        held = marker.with_name('withheld')
        reads = []

        def trace(sql):
            if sql.startswith('INSERT OR IGNORE INTO periodic_review_schedule') and marker.exists():
                marker.rename(held)
            if held.exists() and 'FROM periodic_review_' in sql:
                reads.append(sql)

        def run(config, db, **kw):
            db.execute("UPDATE periodic_review_schedule SET next_due_at='2999-01-01T00:00:00Z'")
            db.commit()
            db.set_trace_callback(trace)
            return {'status': 'done', 'items': [], 'receipt': 42}

        self.batch.side_effect = run
        report = self.invoke(config)
        self.assertTrue(held.exists())
        held.rename(marker)
        self.assertEqual(42, report['receipt'])
        self.assertEqual([], reads)
        self.wake.assert_not_called()

    def test_periodic_denial_before_planning_keeps_the_first_report_and_resumes(self):
        from scripts import learning_periodic

        config = self.enroll(timer=False, periodic=True)
        marker = config['state'] / 'enabled'
        held = marker.with_name('withheld')
        first = {'status': 'done', 'items': [], 'receipt': 42}
        self.batch.return_value = first
        setup = learning_periodic._ensure_review_state

        def withdraw(db):
            setup(db)
            marker.rename(held)

        with (patch.object(learning_periodic, '_ensure_review_state', withdraw),
              patch.object(learning_periodic, '_plans') as plans):
            self.assertEqual(first, self.invoke(config))
            plans.assert_not_called()
        held.rename(marker)
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertEqual([(1, 'running')], db.execute('SELECT id,status FROM periodic_review_batches').fetchall())
        with patch.object(learning_periodic, '_plans', return_value=[]) as plans:
            resumed = self.invoke(config)
            self.assertEqual(1, resumed['periodic_review']['review_id'])
            self.assertEqual(first, self.invoke(config))
            plans.assert_called_once()
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertEqual([(1, 'handled')], db.execute('SELECT id,status FROM periodic_review_batches').fetchall())

    def test_postflight_writer_timeout_after_withdrawal_preserves_result(self):
        config = self.enroll(timer=False, periodic=True)
        marker = config['state'] / 'enabled'
        held = marker.with_name('withheld')
        first = {'status': 'done', 'items': [], 'receipt': 42}
        self.batch.return_value = first
        with learning.connection(config) as db:
            db.execute("UPDATE periodic_review_schedule SET next_due_at='2999-01-01T00:00:00Z'")

        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as other:
            def trace(sql):
                if sql.startswith('INSERT OR IGNORE INTO periodic_review_schedule') and marker.exists():
                    marker.rename(held)

            @contextmanager
            def opening(*args, **kwargs):
                with learning.connection(*args, **kwargs) as db:
                    if self.batch.called:
                        other.execute('BEGIN IMMEDIATE')
                        db.execute('PRAGMA busy_timeout=1')
                        db.set_trace_callback(trace)
                    try:
                        yield db
                    finally:
                        # Release the competing handle before SQLite closes
                        # the journal that may reuse the worker's old fd.
                        other.rollback()

            with patch.object(learning_worker, 'connection', opening):
                self.assertEqual(first, self.invoke(config))
        held.rename(marker)
        self.wake.assert_not_called()

    def test_postflight_stops_before_reading_the_queue_after_withdrawal(self):
        connect = sqlite3.connect
        for scope in ('project', 'home', 'hermes-profile', 'hermes-project'):
            with self.subTest(scope=scope):
                config, marker, task = self.queued_worker(scope, timer=False)
                held = marker.with_name('withheld')
                self.batch.side_effect = None
                self.batch.return_value = {'status': 'done', 'items': []}
                boundary = ('SELECT COUNT(*), COALESCE(MAX(a.seq)' if scope.startswith('hermes')
                            else 'SELECT 1 FROM checkpoints WHERE status !=')
                reads = []

                def trace(sql):
                    if sql.startswith(boundary) and marker.exists():
                        marker.rename(held)
                    if held.exists() and 'FROM after_turn_queue' in sql:
                        reads.append(sql)

                def watching(path, *args, **kwargs):
                    db = connect(path, *args, **kwargs)
                    if path == config['state'] / 'journal.sqlite':
                        db.set_trace_callback(trace)
                    return db

                with patch.object(sqlite3, 'connect', watching):
                    report = self.invoke(config)
                self.assertTrue(held.exists())
                held.rename(marker)
                self.assertEqual('done', report['status'])
                self.assertEqual([], reads)
                self.wake.assert_not_called()
                self.assert_queue(config, task, 'pending')

    def test_experience_successor_checks_approval_after_collecting_evidence(self):
        from scripts import learning_after_turn, learning_experience, learning_observations

        config, marker, task = self.queued_worker(timer=False)
        held = marker.with_name('withheld')
        with learning.connection(config) as db:
            db.execute("UPDATE after_turn_queue SET witness=? WHERE id=?",
                       (learning_after_turn.EXPERIENCE_WITNESS_PREFIX + 'first', task))
            for n in ('one', 'two'):
                learning_observations.write_observation(
                    db, 'codex', 's', n, n, 'success', 'topic', n, details={'proof': {'provenance': 'native'}})
        reads = []

        def eligible(db, *_args, **_kw):
            marker.rename(held)
            yield 'family', 'topic', [{'source_id': 2, 'group': 'new'}]

        def run(config, db, **kw):
            if 'after_turn_id' not in kw:
                return {'status': 'not_due', 'items': []}
            db.execute("UPDATE after_turn_queue SET status='done' WHERE id=?", (task,))
            db.commit()
            db.set_trace_callback(lambda sql: reads.append(sql) if 'FROM after_turn_queue' in sql else None)
            return {'status': 'done', 'items': [], 'receipt': 42}

        self.batch.side_effect = run
        with patch.object(learning_experience, '_eligible', eligible):
            report = self.invoke(config)
        self.assertTrue(held.exists())
        held.rename(marker)
        self.assertEqual(42, report['receipt'])
        self.assertEqual([], reads)
        self.assert_queue(config, task, 'done')

    def test_manual_follow_up_does_not_depend_on_automatic_worker_admission(self):
        config, _, task = self.queued_worker()
        with patch.object(scheduler, 'launch_approved', side_effect=AssertionError('unexpected worker check')):
            report = learning_worker.work(config)
        self.assertEqual('no_evidence', report['status'])
        self.assert_queue(config, task, 'done')

    def test_denial_after_open_stops_setup_and_preserves_a_later_wake(self):
        for timer in (True, False):
            for scope in ('project', 'home'):
                with self.subTest(timer=timer, scope=scope):
                    config = self.enroll(scope, timer=timer)
                    witness = f'probe-{timer}'
                    with learning.connection(config) as db:
                        self.assertTrue(learning.queue(db, witness))
                    before = scheduler.registry.read()
                    with self.withdraw_on_open(config, config['state'] / 'enabled'):
                        result = self.invoke(config)
                    self.assertTrue(result['preflight_deferred'])
                    self.assertEqual(before, scheduler.registry.read())
                    self.batch.assert_not_called()
                    self.wake.assert_not_called()
                    with learning.connection(config) as db:
                        row = db.execute("SELECT status FROM checkpoints WHERE witness=?", (witness,)).fetchone()
                        self.assertEqual('pending', row[0])
                    self.invoke(config)
                    self.batch.assert_called_once()

    def test_ordinary_journal_and_postflight_both_recheck(self):
        config = self.enroll()
        for opening in (2, 3):
            with self.subTest(opening=opening):
                self.batch.reset_mock()
                with self.withdraw_on_open(config, config['state'] / 'enabled', opening=opening):
                    result = self.invoke(config)
                if opening == 2:
                    self.batch.assert_not_called()
                    self.assertTrue(result['preflight_deferred'])
                else:
                    self.batch.assert_called_once()
                    self.assertEqual('not_due', result['status'])
                    self.assertNotIn('preflight_deferred', result)
                self.wake.assert_not_called()

    def test_interrupted_schema_changes_do_not_survive_withdrawal(self):
        config = self.enroll()
        marker = config['state'] / 'enabled'
        saved = marker.with_name('withheld')
        journal = config['state'] / 'journal.sqlite'
        connect = sqlite3.connect
        for table in ('opencode_exclusions', 'outcome_schema', 'request_routes'):
            with self.subTest(table=table):
                if table == 'outcome_schema':
                    journal.rename(journal.with_name('previous.sqlite'))
                else:
                    with closing(connect(journal)) as db:
                        db.execute('DROP TABLE ' + table)

                def authorize(action, name, *_):
                    if action == sqlite3.SQLITE_CREATE_TABLE and name == table and marker.exists():
                        marker.rename(saved)
                    return sqlite3.SQLITE_OK

                def during_migration(path, *args, **kwargs):
                    db = connect(path, *args, **kwargs)
                    if path == journal:
                        db.set_authorizer(authorize)
                    return db

                self.batch.reset_mock()
                with patch.object(sqlite3, 'connect', during_migration):
                    result = self.invoke(config)
                saved.rename(marker)
                self.assertTrue(result['preflight_deferred'])
                self.batch.assert_not_called()
                query = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
                with closing(connect(journal)) as db:
                    self.assertIsNone(db.execute(query, (table,)).fetchone())
                self.invoke(config)
                self.batch.assert_called_once()
                with closing(connect(journal)) as db:
                    self.assertIsNotNone(db.execute(query, (table,)).fetchone())

    def test_withdrawal_during_checkpoint_write_rolls_back_before_batch(self):
        for timer in (False, True):
            with self.subTest(timer=timer):
                config = self.enroll(timer=timer)
                marker = config['state'] / 'enabled'
                saved = marker.with_name('withheld')
                with learning.connection(config) as db:
                    learning.queue(db, 'interrupted')

                def trace(sql):
                    if sql.startswith('UPDATE checkpoints') and marker.exists():
                        marker.rename(saved)

                def after_preflight(db, config):
                    db.set_trace_callback(trace)
                    return False

                with patch.object(scheduler, 'preflight_deferred', after_preflight):
                    result = self.invoke(config)
                saved.rename(marker)
                with learning.connection(config) as db:
                    row = db.execute("SELECT status FROM checkpoints WHERE witness='interrupted'").fetchone()
                    self.assertEqual('pending', row[0])
                self.assertTrue(result['preflight_deferred'])
                self.batch.assert_not_called()
                self.invoke(config)
                self.batch.assert_called_once()

    def test_withdrawn_before_lock_does_not_open_the_project_outbox(self):
        config = self.enroll()
        marker = config['state'] / 'enabled'
        marker.unlink()
        with (patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opening,
              patch('scripts.learning_experience_publish.recover_interrupted') as recover):
            self.invoke(config)
            self.assertFalse(any(c.args[0] == config['state'] / 'journal.sqlite'
                                 for c in opening.call_args_list))
            recover.assert_called_once()
        self.batch.assert_not_called()

    def test_connected_profile_needs_both_markers_before_schema_setup(self):
        project = self.enroll()
        profile = self.base / 'hermes'
        profile.mkdir(mode=0o700)
        with redirect_stdout(StringIO()):
            self.assertEqual(0, learning.main(['--hermes-home', str(profile), 'enable',
                                                str(project['root']), '--auto-import']))
        config = learning_profile.profile_policy(learning_profile.profile_context(project['root'], profile))
        with learning.connection(config):
            pass
        for scope in (project, config):
            self.batch.reset_mock()
            with self.subTest(marker=scope['state'].name):
                with self.withdraw_on_open(config, scope['state'] / 'enabled'):
                    self.invoke(config)
                self.batch.assert_not_called()
                self.invoke(config)
                self.batch.assert_called_once()
