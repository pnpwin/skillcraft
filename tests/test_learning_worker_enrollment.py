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
from scripts import learning_periodic, learning_promotion
from scripts import learning_scheduler as scheduler
from scripts.utils import read_json, tree_hash, write_json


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

    def enroll(self, scope='project', *, timer=True, periodic=False, automation=None):
        root = self.home if scope == 'home' else self.base / ('project-' + str(timer))
        root.mkdir(exist_ok=True)
        policy = learning_automation.automatic_policy(scope, 'codex', 'offline')
        policy['automation'].update(scheduler={'enabled': timer}, periodic_review={'enabled': periodic},
                                    auto_apply=False, ab_before_apply=False)
        policy['automation'].update(automation or {})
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
            journal = config['state'] / 'journal.sqlite'
            if path == journal or path == journal.as_uri() + '?mode=rw':
                calls += 1
                if calls == opening:
                    marker.rename(saved)
                if calls >= opening:
                    number = calls
                    db.set_trace_callback(lambda sql: reads.append((number, sql)))
            return db

        try:
            with patch.object(sqlite3, 'connect', side_effect=withdraw):
                yield
            self.assertTrue(saved.exists())
            # The normal connection cannot run any SQL. A separate recovery
            # connection can check for interrupted tasks after withdrawal.
            expected = [(opening + 1, "SELECT name FROM sqlite_master WHERE type='table'")]
            self.assertEqual(expected if config.get('task_profile') else [], reads)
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

    def periodic_worker(self, *, timer=True, **automation):
        config = self.enroll('project' if timer else 'home', timer=timer, periodic=True, automation=automation)
        self.batch.return_value = {'status': 'done', 'items': [], 'receipt': 42}
        with learning.connection(config) as db:
            db.execute("UPDATE periodic_review_schedule SET next_due_at='2024-01-01T00:00:00Z'")
        return config, config['state'] / 'enabled', config['state'] / 'periodic-reviews' / '1'

    def assert_review_pending(self, config):
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertEqual([(1, 'running', None)], db.execute(
                'SELECT id,status,report FROM periodic_review_batches').fetchall())
            self.assertEqual([('2024-01-01T00:00:00Z', None)], db.execute(
                'SELECT next_due_at,last_review_id FROM periodic_review_schedule').fetchall())

    def resume_review(self, config):
        resumed = self.invoke(config)
        self.assertEqual(1, resumed['periodic_review']['review_id'])
        self.assertEqual(self.batch.return_value, resumed['learning'])
        self.assertEqual(self.batch.return_value, self.invoke(config))
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertEqual([(1, 'handled')], db.execute('SELECT id,status FROM periodic_review_batches').fetchall())
            self.assertEqual((1, 1), db.execute(
                "SELECT next_due_at>'2024-01-01T00:00:00Z',last_review_id FROM periodic_review_schedule").fetchone())
        return resumed['periodic_review']

    def test_periodic_withdrawal_during_discovery_prevents_the_next_read(self):
        for timer in (True, False):
            with self.subTest(timer=timer):
                config, marker, directory = self.periodic_worker(timer=timer)
                held = marker.with_name('withheld')
                reads = []

                def trace(config, db, **kwargs):
                    db.set_trace_callback(lambda sql: reads.append(sql) if held.exists()
                                          and sql.lstrip().startswith('SELECT') else None)
                    return self.batch.return_value

                def withdraw(config, *, recheck=None):
                    self.assert_review_pending(config)
                    marker.rename(held)
                    return []

                self.batch.side_effect = trace
                with (patch.object(learning_periodic, '_active_sources', withdraw),
                      patch.object(learning_periodic, 'list_pending_publications', return_value=[]) as publications):
                    result = self.invoke(config)
                self.assertTrue(held.exists())
                held.rename(marker)
                self.assertEqual([], reads)
                publications.assert_not_called()
                self.assertEqual(self.batch.return_value, result)
                self.assert_review_pending(config)
                self.assertFalse((directory / 'cohort.json').exists())
                self.assertFalse((directory / 'report.json').exists())
                self.batch.side_effect = None
                self.assertEqual('empty', self.resume_review(config)['status'])

    def test_periodic_marker_replacement_is_detected_before_evidence_queries(self):
        config, marker, directory = self.periodic_worker()
        original = marker.read_bytes()
        reads = []

        def replace(config, *, recheck=None):
            changed = read_json(marker)
            changed['validation'] = {'replacement': {}}
            write_json(marker, changed)
            return []

        def trace(config, db, **kwargs):
            db.set_trace_callback(lambda sql: reads.append(sql) if 'FROM learning_periodic_' in sql else None)
            return self.batch.return_value

        self.batch.side_effect = trace
        with patch.object(learning_periodic, '_active_sources', replace):
            result = self.invoke(config)
        self.assertNotEqual(original, marker.read_bytes())
        marker.write_bytes(original)
        self.assertEqual([], reads)
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        self.assertFalse((directory / 'cohort.json').exists())
        self.batch.side_effect = None
        self.resume_review(config)

    def test_periodic_planning_stops_between_publication_files(self):
        config, marker, directory = self.periodic_worker()
        held = marker.with_name('withheld')
        candidates = config['state'] / 'candidates'
        for name in ('one', 'two'):
            (candidates / name).mkdir(parents=True)
            write_json(candidates / name / 'candidate.json', {'status': 'draft'})
        read = Path.read_text
        reads = []

        def watch(path, *args, **kwargs):
            payload = read(path, *args, **kwargs)
            if path.name == 'candidate.json' and path.parent.parent == candidates:
                reads.append(path.parent.name)
                if marker.exists():
                    marker.rename(held)
            return payload

        publications = learning_periodic.list_pending_publications
        read_regular = learning.read_regular

        def watch_recovery(path, *args, **kwargs):
            if held.exists() and isinstance(path, Path) and path.name == 'candidate.json' and path.parent.parent == candidates:
                reads.append(path.parent.name)
            return read_regular(path, *args, **kwargs)

        def pause(*args, **kwargs):
            with patch.object(Path, 'read_text', watch):
                return publications(*args, **kwargs)

        with (patch.object(learning_periodic, 'list_pending_publications', pause),
              patch.object(learning, 'read_regular', watch_recovery)):
            result = self.invoke(config)
        self.assertEqual(['one'], reads)
        held.rename(marker)
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        self.assertFalse((directory / 'cohort.json').exists())
        self.resume_review(config)

    def test_periodic_planning_stops_between_legacy_report_and_snapshot(self):
        config, marker, directory = self.periodic_worker()
        held = marker.with_name('withheld')
        state = config['state']
        target = self.base / 'published'
        snapshot = state / 'revisions' / 'first' / 'active'
        for root in (target, snapshot):
            root.mkdir(parents=True)
            (root / 'SKILL.md').write_text('published')
        report = snapshot.parent / 'report.json'
        write_json(report, {'status': 'applied', 'promotion': {
            'source': str(target), 'candidate_snapshot': str(snapshot),
            'after_hash': tree_hash(snapshot)}})
        read = Path.read_text

        def withdraw(path, *args, **kwargs):
            result = read(path, *args, **kwargs)
            if path == report:
                marker.rename(held)
            return result

        with (patch.object(Path, 'read_text', withdraw),
              patch('scripts.learning_promotion._matches_tree', wraps=learning_promotion._matches_tree) as matches):
            result = self.invoke(config)
        self.assertTrue(held.exists())
        matches.assert_not_called()
        self.assertFalse((state / 'publications' / 'snapshots').exists())
        self.assertFalse((directory / 'cohort.json').exists())
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        held.rename(marker)
        self.resume_review(config)
        self.assertTrue((state / 'publications' / 'snapshots').exists())

    def test_periodic_planning_stops_between_published_trees(self):
        config, marker, directory = self.periodic_worker(timer=False)
        held = marker.with_name('withheld')
        state = config['state']
        before, after = state / 'before', state / 'after'
        target = self.base / 'live'
        for path, body in ((before, 'original'), (after, 'published'), (target, 'published')):
            path.mkdir()
            (path / 'SKILL.md').write_text(body)
        record = state / 'candidates' / 'one' / 'candidate.json'
        write_json(record, {'status': 'applied_checked', 'target_path': str(target), 'publication': {
            'event_id': 'one', 'name': 'demo', 'before_hash': tree_hash(before), 'before_path': str(before),
            'after_hash': tree_hash(after), 'after_path': str(after)}})
        reads = []
        read = Path.read_bytes

        def withdraw(path):
            result = read(path)
            if path.parent in (before, after, target):
                reads.append(path.parent)
                if marker.exists():
                    marker.rename(held)
            return result

        with patch.object(Path, 'read_bytes', withdraw):
            result = self.invoke(config)
        self.assertEqual([after], reads)
        self.assertFalse((directory / 'cohort.json').exists())
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        held.rename(marker)
        self.resume_review(config)

    def test_periodic_worker_does_not_schedule_a_sibling_on_manifest_read_failure(self):
        config, _, directory = self.periodic_worker()
        root = config['root']
        for location in ('.agents/skills/same', '.hermes/skills/same', '.codex/skills/independent'):
            package = root / location
            package.mkdir(parents=True)
            (package / 'SKILL.md').write_text(f'---\nname: {package.name}\ndescription: Fixture.\n---\n')
        hidden = root / '.hermes/skills/same/SKILL.md'
        original = Path.open
        denied = []

        def interrupt(path, *args, **kwargs):
            if path == hidden:
                denied.append(path)
                raise PermissionError('Temporarily unreadable')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'open', interrupt):
            self.invoke(learning.config_for(root))
        self.assertTrue(denied)
        plans = read_json(directory / 'cohort.json')['plans']
        self.assertEqual([entry['name'] for entry in plans], ['independent'])
        self.assertEqual(set(learning.config_for(root)['skills']), {'independent'})
        hidden.parent.rename(root / 'retired')
        self.assertEqual(set(learning.config_for(root)['skills']), {'independent', 'same'})

    def test_periodic_reloading_selection_stops_between_manifests(self):
        from scripts import learning_selection

        config, marker, directory = self.periodic_worker()
        held = marker.with_name('withheld')
        for name in ('first', 'second'):
            skill = config['root'] / '.agents' / 'skills' / name
            skill.mkdir(parents=True)
            (skill / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: A local test.\n---\n')
        config = learning.config_for(config['root'])
        self.assertEqual({'first', 'second'}, set(config['skills']))
        reads = []
        identity = learning_selection._skill_id
        setup = learning_periodic._ensure_review_state

        def withdraw(path):
            result = identity(path)
            reads.append(result)
            if len(reads) == 1:
                marker.rename(held)
            return result

        def after_claim(reader):
            setup(reader)
            self.enterContext(patch.object(learning_selection, '_skill_id', withdraw))

        with patch.object(learning_periodic, '_ensure_review_state', after_claim):
            result = self.invoke(config)
        self.assertEqual(['first'], reads)
        self.assertEqual(self.batch.return_value, result)
        self.assertFalse((directory / 'cohort.json').exists())
        self.assert_review_pending(config)
        held.rename(marker)
        self.resume_review(config)

    def test_periodic_planning_stops_within_a_skill(self):
        config, marker, directory = self.periodic_worker()
        held = marker.with_name('withheld')
        skill = config['root'] / '.agents' / 'skills' / 'example'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('---\nname: example\ndescription: An offline fixture.\n---\n')
        (skill / 'extra.md').write_text('offline fixture')
        config = learning.config_for(config['root'])
        self.assertIn('example', config['skills'])
        reads = []
        read = Path.read_bytes
        sources = learning_periodic._active_sources

        def withdraw(path):
            result = read(path)
            if path.parent == skill:
                reads.append(path.name)
                if marker.exists():
                    marker.rename(held)
            return result

        def watch(*args, **kwargs):
            with patch.object(Path, 'read_bytes', withdraw):
                yield from sources(*args, **kwargs)

        with patch.object(learning_periodic, '_active_sources', watch):
            result = self.invoke(config)
        self.assertEqual(['SKILL.md'], reads)
        self.assertFalse((directory / 'cohort.json').exists())
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        held.rename(marker)
        self.resume_review(config)

    def test_periodic_reopening_description_rechecks_publication_files(self):
        config, marker, directory = self.periodic_worker(
            ab_before_apply=True, periodic_review={'mode': 'audit', 'include_existing': False})
        held = marker.with_name('withheld')
        candidates = config['state'] / 'candidates'
        for name in ('one', 'two'):
            write_json(candidates / name / 'candidate.json', {'status': 'draft'})
        event = {'after_hash': 'hash', 'before_hash': None, 'event_id': 'probe'}
        plan = dict(name='demo', target='demo', latest=event, start=event,
                    events=['probe'], evidence_hash='probe', description={'name': 'demo'})
        save = learning_periodic.write_json

        def freeze(path, payload):
            save(path, payload)
            if path.name == 'cohort.json':
                marker.rename(held)

        with (patch.object(learning_periodic, '_plans', return_value=[plan]),
              patch.object(learning_periodic, 'write_json', freeze)):
            self.assertEqual(self.batch.return_value, self.invoke(config))
        held.rename(marker)
        saved = (directory / 'cohort.json').read_bytes()
        reads = []
        read = Path.read_text

        def withdraw(path, *args, **kwargs):
            result = read(path, *args, **kwargs)
            if path.name == 'candidate.json' and path.parent.parent == candidates:
                reads.append(path.parent.name)
                if marker.exists():
                    marker.rename(held)
            return result

        with (patch.object(Path, 'read_text', withdraw),
              patch('scripts.learning_description.review') as compare):
            result = self.invoke(config)
        self.assertEqual(['one'], reads)
        compare.assert_not_called()
        self.assertEqual(saved, (directory / 'cohort.json').read_bytes())
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        held.rename(marker)
        self.assertEqual('blocked', self.resume_review(config)['items'][0]['status'])

    def check_periodic_datasets(self, *, claimed):
        root = self.base / 'project-True'
        cases = {}
        for split in ('train', 'holdout'):
            cases[split] = split + '.json'
            write_json(root / cases[split], {'evals': [{'id': split, 'prompt': 'Complete ' + split}]})
        config, marker, directory = self.periodic_worker(cases={'example': cases})
        held = marker.with_name('withheld')
        reads = []
        snapshot = learning_automation.dataset_snapshot
        approve = learning_periodic.automation_approval

        def withdraw(path):
            result = snapshot(path)
            reads.append(path.name)
            if marker.exists():
                marker.rename(held)
            return result

        def watch(*args, **kwargs):
            with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
                running = db.execute("SELECT id FROM periodic_review_batches WHERE status='running'").fetchall()
            if bool(running) != claimed:
                return approve(*args, **kwargs)
            with patch.object(learning_automation, 'dataset_snapshot', withdraw):
                return approve(*args, **kwargs)

        with patch.object(learning_periodic, 'automation_approval', watch):
            result = self.invoke(config)
        self.assertEqual(['train.json'], reads)
        self.assertFalse((directory / 'cohort.json').exists())
        self.assertEqual(self.batch.return_value, result)
        if claimed:
            self.assert_review_pending(config)
        else:
            with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
                self.assertIsNone(db.execute('SELECT id FROM periodic_review_batches').fetchone())
        held.rename(marker)
        self.resume_review(config)

    def test_periodic_plan_rechecks_between_approved_datasets(self):
        self.check_periodic_datasets(claimed=True)

    def test_periodic_handoff_rechecks_between_approved_datasets(self):
        self.check_periodic_datasets(claimed=False)

    def test_periodic_native_holdout_rechecks_each_manifest(self):
        import json
        from scripts import learning_experience_evidence, learning_observations, learning_reflection
        from scripts.learning_scheduler_registry import InspectionStopped, WorkerInspection
        from scripts.utils import digest

        config, marker, _ = self.periodic_worker()
        cases = {}
        for name in ('first', 'second'):
            path = config['root'] / (name + '.json')
            write_json(path, {'evals': [{'id': name, 'prompt': 'Inspect ' + name}]})
            cases[name] = {'train': {'sha256': 'train'}, 'holdout': {'path': path.name, 'sha256': digest(path)}}
        config['automation_inputs'] = {'cases': cases}
        reads = []
        read = learning_observations._read_inspection_input

        def withdraw(root, path, *args, **kwargs):
            result = read(root, path, *args, **kwargs)
            reads.append(path.name)
            if marker.exists():
                marker.rename(marker.with_name('withheld'))
            return result

        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TABLE observations(harness,session,turn,details,id,kind,skill,topic)')
            proof = {'provenance': 'native', 'config_sha256': config['fingerprint'], 'input_rows_sha256': ['x'],
                     'dataset_sha256': 'train', 'session_fixture_hashes': {}, 'artifacts': {}}
            db.execute("INSERT INTO observations VALUES('codex','a','1',?,1,'success','first','first')",
                       (json.dumps({'proof': proof}),))
            reader = WorkerInspection(db, marker.exists)
            for inspect in (learning_reflection._holdout_relation_turns, learning_experience_evidence._native_items):
                reads.clear()
                with (self.subTest(inspection=inspect.__name__),
                      patch.object(learning_experience_evidence, '_identity_for', return_value=(proof, {}, [], '', '')),
                      patch.object(learning_experience_evidence, '_linked_tool_events', return_value=None)):
                    with (patch.object(learning_observations, '_read_inspection_input', withdraw),
                          self.assertRaises(InspectionStopped)):
                        inspect(reader, config)
                    self.assertEqual(['first.json'], reads)
                    marker.with_name('withheld').rename(marker)
                    self.assertFalse(inspect(reader, config))

    def test_periodic_transient_grant_failure_after_planning_cannot_freeze_empty_work(self):
        config, marker, directory = self.periodic_worker(timer=False)
        read = learning.read_regular
        failures = []

        def unavailable(path, **options):
            if path == marker and not failures:
                failures.append(path)
                raise OSError('temporary read error')
            return read(path, **options)

        def plan(*args):
            self.enterContext(patch.object(learning, 'read_regular', unavailable))
            return []

        with patch.object(learning_periodic, '_plans', plan):
            result = self.invoke(config)
        self.assertEqual([marker], failures)
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        self.assertFalse((directory / 'cohort.json').exists())
        self.resume_review(config)

    def test_periodic_discovery_rechecks_before_hermes_metadata(self):
        config, marker, directory = self.periodic_worker()
        held = marker.with_name('withheld')
        skill = config['root'] / '.agents' / 'skills' / 'example'
        skill.mkdir(parents=True)
        manifest = skill / 'SKILL.md'
        manifest.write_text('---\nname: example\ndescription: A local test.\n---\n')
        hermes = config['root'] / '.hermes' / 'skills'
        write_json(hermes / '.hub' / 'lock.json', {'installed': {}})
        (hermes / '.bundled_manifest').write_text('')
        config = learning.config_for(config['root'])
        reads = []
        open_file = Path.open
        setup = learning_periodic._ensure_review_state

        def watch(path, *args, **kwargs):
            result = open_file(path, *args, **kwargs)
            if path == manifest and not reads:
                reads.append(path.name)
                marker.rename(held)
            elif held.exists() and path.is_relative_to(hermes):
                reads.append(path.name)
            return result

        def after_claim(reader):
            setup(reader)
            self.enterContext(patch.object(Path, 'open', watch))

        with patch.object(learning_periodic, '_ensure_review_state', after_claim):
            result = self.invoke(config)
        self.assertEqual(['SKILL.md'], reads)
        self.assertEqual(self.batch.return_value, result)
        self.assertFalse((directory / 'cohort.json').exists())
        self.assert_review_pending(config)
        held.rename(marker)
        self.resume_review(config)

    def test_periodic_schema_timeout_does_not_repeat_candidate_discovery(self):
        config, marker, directory = self.periodic_worker()
        held = marker.with_name('withheld')
        draft = config['state'] / 'candidates' / 'draft' / 'candidate.json'
        write_json(draft, {'id': 'draft', 'status': 'draft'})
        reads = []
        read = learning.read_regular

        def watch(path, *args, **kwargs):
            if path == draft and held.exists():
                reads.append(path)
            return read(path, *args, **kwargs)

        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as other:
            def block(sql):
                if sql.startswith('CREATE TABLE IF NOT EXISTS learning_periodic_targets') and marker.exists():
                    other.execute('BEGIN EXCLUSIVE')
                    marker.rename(held)

            def observe(config, db, **kwargs):
                db.execute('PRAGMA busy_timeout=1')
                db.set_trace_callback(block)
                return self.batch.return_value

            self.batch.side_effect = observe
            with patch.object(learning, 'read_regular', watch):
                result = self.invoke(config)
            self.assertTrue(other.in_transaction)
        self.assertEqual([], reads)
        self.assertEqual(self.batch.return_value, result)
        self.assertFalse((directory / 'cohort.json').exists())
        self.assert_review_pending(config)
        self.batch.side_effect = None
        held.rename(marker)
        self.resume_review(config)

    def test_periodic_timing_does_not_rescan_skills_after_replacement(self):
        from scripts import learning_selection, learning_timing_background

        config, marker, _ = self.periodic_worker()
        skill = config['root'] / '.agents' / 'skills' / 'example'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('---\nname: example\ndescription: A local test.\n---\n')
        config = learning.config_for(config['root'])
        plan = dict(name='example', target='example', latest=None, active_hash='hash',
                    events=[], evidence_review=True, evidence_hash='signal')
        original = marker.read_bytes()
        reads = []
        identity = learning_selection._skill_id

        def watch(path):
            reads.append(path.name)
            return identity(path)

        def replace(config, db, plan, entry, *args, reader, **kwargs):
            self.assertIsNotNone(learning_timing_background._JOB.get())
            write_json(marker, {**read_json(marker), 'validation': {'replacement': {}}})
            self.enterContext(patch.object(learning_selection, '_skill_id', watch))
            reader.check()
            self.fail('expected a changed grant to pause the review')

        with (patch.object(learning_periodic, '_plans', return_value=[plan]),
              patch.object(learning_periodic, '_review_evidence', replace)):
            result = self.invoke(config)
        self.assertEqual([], reads)
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        marker.write_bytes(original)
        self.resume_review(config)

    def test_periodic_busy_target_read_rechecks_approval_before_retry(self):
        config, marker, directory = self.periodic_worker()
        held = marker.with_name('withheld')
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as other:
            def block(config, *, recheck=None):
                other.execute('BEGIN EXCLUSIVE')
                return []

            def release(_delay):
                marker.rename(held)
                other.rollback()

            def trace(config, db, **kwargs):
                db.execute('PRAGMA busy_timeout=250')
                return self.batch.return_value

            self.batch.side_effect = trace
            with (patch.object(learning_periodic, '_active_sources', block),
                  patch('scripts.learning_scheduler_registry.time.sleep', release)):
                result = self.invoke(config)
            self.assertTrue(held.exists())
            held.rename(marker)
        self.assertEqual(self.batch.return_value, result)
        self.assert_review_pending(config)
        self.assertFalse((directory / 'cohort.json').exists())
        self.batch.side_effect = None
        self.resume_review(config)

    def test_periodic_reopening_keeps_finished_item_and_waits_for_approval(self):
        config, marker, directory = self.periodic_worker(timer=False)
        held = marker.with_name('withheld')
        plans = [dict(name=name, target=name, latest=None, active_hash='hash', events=[],
                      evidence_review=True, evidence_hash=name) for name in ('one', 'two')]
        reviewed = []
        save = learning_periodic._write_report

        def review(config, db, plan, entry, *args, **kwargs):
            reviewed.append(plan['name'])
            entry['status'] = 'reviewed_evidence'
            return False

        def pause(directory, report):
            save(directory, report)
            if marker.exists():
                marker.rename(held)

        with (patch.object(learning_periodic, '_plans', return_value=plans) as select,
              patch.object(learning_periodic, '_review_evidence', review)):
            with patch.object(learning_periodic, '_write_report', pause):
                self.assertEqual(self.batch.return_value, self.invoke(config))
            self.assertEqual(['one'], reviewed)
            self.assert_review_pending(config)
            held.rename(marker)
            first = (directory / 'report.json').read_bytes()
            saved = (directory / 'cohort.json').read_bytes()
            reads = []

            def withdraw(path):
                reads.append(path.name)
                result = read_json(path)
                if path.name == 'cohort.json':
                    marker.rename(held)
                return result

            with patch.object(learning_periodic, 'read_json', withdraw):
                self.assertEqual(self.batch.return_value, self.invoke(config))
            self.assertEqual(['cohort.json'], reads)
            self.assertEqual(first, (directory / 'report.json').read_bytes())
            self.assertEqual(saved, (directory / 'cohort.json').read_bytes())
            self.assert_review_pending(config)
            held.rename(marker)
            result = self.resume_review(config)
            self.assertEqual(['one', 'two'], reviewed)
            self.assertEqual(reviewed, [entry['name'] for entry in result['items'] if entry['finished']])
            select.assert_called_once()

    def test_periodic_reopening_records_a_completed_rollback_without_repeating_it(self):
        self.reopen_after_rollback(legacy=False)

    def test_legacy_selection_finishes_rollback_accounting(self):
        self.reopen_after_rollback(legacy=True)

    def reopen_after_rollback(self, *, legacy):
        config, marker, directory = self.periodic_worker(
            ab_before_apply=True, periodic_review={'mode': 'improve'})
        held = marker.with_name('withheld')
        event = {'event_id': 'example:new', 'after_hash': 'new', 'before_hash': 'old'}
        plan = dict(name='example', target='example', latest=event, start=event,
                    events=['example:new'], evidence_hash='signal')
        record = learning_periodic._record_target

        def rollback(config, db, plan, entry, folder, policy, save, reload_config):
            entry.update(status='audited', regressions=[{'protected': True}])
            save()
            entry.update(status='rolled_back', regression_action='rolled_back', restored_hash='old')
            return False

        def withdraw(*args):
            marker.rename(held)
            return record(*args)

        with (patch.object(learning_periodic, '_plans', return_value=[plan]) as select,
              patch.object(learning_periodic, '_review_item', side_effect=rollback) as review):
            with patch.object(learning_periodic, '_record_target', withdraw):
                self.assertEqual(self.batch.return_value, self.invoke(config))
            self.assert_review_pending(config)
            held.rename(marker)
            if legacy:
                cohort = directory / 'cohort.json'
                frozen = read_json(cohort)
                del frozen['approval_hash']
                write_json(cohort, frozen)
            result = self.resume_review(config)
            self.assertEqual('stale_inputs' if legacy else 'done', result['status'])
            select.assert_called_once()
            review.assert_called_once()
        item, = result['items']
        self.assertTrue(item['finished'])
        self.assertEqual(('rolled_back', 'old'), (item['status'], item['restored_hash']))
        self.assertEqual(result['items'], read_json(directory / 'report.json')['items'])
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertEqual([('example:new', 1, 1, 1)], db.execute(
                'SELECT event_id,regressed,completed,considered_improvement FROM learning_periodic_seen').fetchall())

    def test_periodic_withdrawal_before_handling_preserves_due_date(self):
        config, marker, _ = self.periodic_worker()
        held = marker.with_name('withheld')
        save = learning_periodic._write_report

        def pause(directory, report):
            save(directory, report)
            marker.rename(held)

        with (patch.object(learning_periodic, '_plans', return_value=[]) as plans,
              patch.object(learning_periodic, '_write_report', pause)):
            self.assertEqual(self.batch.return_value, self.invoke(config))
        self.assert_review_pending(config)
        held.rename(marker)
        with patch.object(learning_periodic, '_plans', side_effect=AssertionError('already frozen')):
            self.assertEqual('empty', self.resume_review(config)['status'])
        plans.assert_called_once()

    def test_manual_periodic_planning_reports_approval_loss_and_keeps_forced_deadline(self):
        config, marker, directory = self.periodic_worker(timer=False)
        held = marker.with_name('withheld')

        def withdraw(*args):
            marker.rename(held)
            return []

        with (patch.object(learning_periodic, '_plans', withdraw),
              self.assertRaisesRegex(ValueError, 'approval changed')):
            learning_worker.work(config, periodic_review_now=True)
        self.assert_review_pending(config)
        self.assertFalse((directory / 'cohort.json').exists())
        held.rename(marker)
        with patch.object(scheduler, 'launch_approved', side_effect=AssertionError('automatic admission')):
            result = learning_worker.work(config, periodic_review_now=True)
        self.assertEqual(1, result['periodic_review']['review_id'])
        self.batch.assert_not_called()
        with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as db:
            self.assertEqual([('2024-01-01T00:00:00Z', 1)], db.execute(
                'SELECT next_due_at,last_review_id FROM periodic_review_schedule').fetchall())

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
                    journal = config['state'] / 'journal.sqlite'
                    if path == journal or path == journal.as_uri() + '?mode=rw':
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

    def connected_profile(self):
        project = self.enroll()
        profile = self.base / 'hermes'
        profile.mkdir(mode=0o700)
        with redirect_stdout(StringIO()):
            self.assertEqual(0, learning.main(['--hermes-home', str(profile), 'enable',
                                                str(project['root']), '--auto-import']))
        config = learning_profile.profile_policy(learning_profile.profile_context(project['root'], profile))
        with learning.connection(config):
            pass
        return project, config

    def test_state_loop_during_policy_lookup_is_not_a_revocation(self):
        project, profile = self.connected_profile()
        for config in (project, profile):
            state = config['state']
            key = scheduler.registry.key(scheduler.registry.scope(config))
            with self.subTest(kind=config.get('hermes')):
                saved = state.with_name('offline')
                state.rename(saved)
                try:
                    state.symlink_to(state.name, target_is_directory=True)
                    for dry in (True, False):
                        before = scheduler.registry.read()
                        row, = scheduler._tick({key: before[key]}, dry_run=dry)
                        self.assertEqual('scope_or_journal_invalid', row['reason'])
                        self.assertIsNone(row['retry_at'])
                        if dry:
                            self.assertEqual(scheduler.registry.read(), before)
                finally:
                    state.unlink(missing_ok=True)
                    saved.rename(state)
                self.assertTrue(scheduler.launch_approved(config, scheduled=True))
        self.wake.assert_not_called()

    def test_missing_state_parent_directory_keeps_existing_retry(self):
        project, profile = self.connected_profile()
        for config in (project, profile):
            parent = config['state'].parent
            key = scheduler.registry.key(scheduler.registry.scope(config))
            with self.subTest(kind=config.get('hermes')):
                with scheduler.registry.edit() as entries:
                    entries[key].update(retry_at=1800000017, consecutive_failures=2)
                saved = parent.with_name('offline')
                parent.rename(saved)
                try:
                    parent.touch()
                    row, = scheduler._tick({key: scheduler.registry.read()[key]}, dry_run=False)
                    self.assertEqual('policy_unavailable_or_disabled', row['reason'])
                    record = scheduler.registry.read()[key]
                    self.assertEqual((1800000017, 2), (record['retry_at'], record['consecutive_failures']))
                finally:
                    parent.unlink(missing_ok=True)
                    saved.rename(parent)
        self.wake.assert_not_called()

    def test_timer_releases_lock_if_project_loops_before_policy_reload(self):
        config = self.enroll()
        root = config['root']
        saved = self.base / 'offline'

        def move(*_):
            root.rename(saved)
            root.symlink_to(root.name, target_is_directory=True)
            return True

        before = scheduler.registry.read()
        for at_start in (False, True):
            with (self.subTest(at_start=at_start),
                  learning.private_worker_file(config['state'] / 'timer.lock') as lock,
                  patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, False]),
                  patch.object(scheduler, '_wait_for_idle', side_effect=move)):
                fd = os.dup(lock.fileno())
                try:
                    if at_start:
                        move()
                    scheduler.serve(root, None, fd)
                    with self.assertRaises(OSError):
                        os.fstat(fd)
                finally:
                    if saved.exists():
                        root.unlink(missing_ok=True)
                        saved.rename(root)
                self.assertEqual(before, scheduler.registry.read())
                self.assertTrue(scheduler.launch_approved(config, scheduled=True))
        self.wake.assert_not_called()

    def test_project_worker_continues_while_a_registered_profile_loops(self):
        project, config = self.connected_profile()
        with learning.connection(project) as db:
            learning_batch.due(db, project['automation'])
            db.execute("UPDATE learning_automation_schedule SET next_due_at='2999-01-01T00:00:00+00:00'")
        self.batch.side_effect = self.real_batch
        profile = config['task_profile']
        key = scheduler.registry.key(scheduler.registry.scope(config))
        self.assertIn(key, scheduler.registry.read())
        saved = profile.with_name('offline')
        profile.rename(saved)
        profile.symlink_to(profile.name, target_is_directory=True)
        with patch.object(scheduler, '_journal', wraps=scheduler._journal) as journal:
            for _ in range(2):
                self.invoke(project)
            self.assertNotIn(config['state'], [call.args[0] for call in journal.call_args_list])
        self.assertEqual(self.batch.call_count, 2)
        profile.unlink()
        saved.rename(profile)
        with patch.object(scheduler, '_journal', wraps=scheduler._journal) as journal:
            for _ in range(2):
                self.invoke(project)
            self.assertIn(config['state'], [call.args[0] for call in journal.call_args_list])
        self.assertEqual(self.batch.call_count, 4)
        self.wake.assert_not_called()

    def test_connected_profile_needs_both_markers_before_schema_setup(self):
        project, config = self.connected_profile()
        for scope in (project, config):
            self.batch.reset_mock()
            with self.subTest(marker=scope['state'].name):
                with self.withdraw_on_open(config, scope['state'] / 'enabled'):
                    self.invoke(config)
                self.batch.assert_not_called()
                self.invoke(config)
                self.batch.assert_called_once()
