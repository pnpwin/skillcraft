"""Disposable tests for durable Learning scheduling."""
from contextlib import closing
import errno
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import learning, learning_after_turn, learning_desktop, learning_scheduler as scheduler
from scripts.learning_scheduler import registry


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict('os.environ', {'HOME': str(self.home)}))
        self.configs = {}
        self.now = 1800000000
        self.enterContext(patch.object(scheduler.time, 'time', side_effect=lambda: self.now))
        self.agent = self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=True))
        self.wake = self.enterContext(patch.object(learning, 'wake', return_value=object()))
        self.enterContext(patch.object(scheduler, '_load', side_effect=self.load))

    def load(self, root, profile, *, clock_only=False, for_recovery=False):
        return self.configs.get((root, profile))

    def config(self, name='project', *, profile=False, periodic=False, profile_name='hermes-profile'):
        root = self.home / name
        root.mkdir(exist_ok=True)
        hermes = self.home / profile_name if profile else None
        if hermes:
            hermes.mkdir(exist_ok=True)
        automation = {'reflect': True, 'create': False, 'improve': False,
                      'scheduler': {'enabled': True, 'idle_minutes': 1, 'drain_queue': True}}
        if periodic:
            automation['periodic_review'] = {'mode': 'audit', 'enabled': True, 'interval_days': 1}
        config = {'root': root, 'state': learning.learning_state(root, hermes), 'scope': 'project',
                  'activity_v1': True, 'continuous_v1': True, 'automation': automation,
                  'task_profile': hermes, 'hermes': profile}
        self.configs[root, hermes] = config
        return config

    def journal(self, config, *, queued=True):
        with learning.connection(config) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES('test','a','1','assistant','{}')")
            if queued:
                learning_after_turn.ensure_schema(db)
                stamp = scheduler._timestamp(self.now).isoformat()
                db.execute(
                    "INSERT INTO after_turn_queue(witness,topic,row_ids,source_harness,source_session,"
                    "source_turn,created_at,updated_at) VALUES('completed-activity:sample','sample','[]','test','a','1',?,?)",
                    (stamp, stamp),
                )
        return config['state'] / 'journal.sqlite'

    def check(self, reason, *, dry_run=False):
        report = scheduler.tick(dry_run=dry_run)
        self.assertEqual(len(report['scopes']), 1, report)
        self.assertEqual(report['scopes'][0]['reason'], reason, report)
        return report['scopes'][0]

    def test_malformed_registration_rejects_live_and_dry_run_without_writes(self):
        config = self.config()
        scheduler.register(config)
        path = registry.directory() / 'registry.json'
        original = json.loads(path.read_text())
        record, = original['scopes'].values()
        for change in ({'root': None}, {'registered_at': 'invalid'}, {'last_started_at': float('inf')},
                       {'profile': 'relative'}, {'last_message_seq': []}, {'state': '/'}, {'root': '/other'}):
            with self.subTest(change=change):
                edited = {**original, 'scopes': {registry.key(record): {**record, **change}}}
                path.write_text(json.dumps(edited))
                for dry_run in (True, False):
                    self.assertEqual('registry_unavailable_or_invalid', scheduler.tick(dry_run=dry_run).get('reason'))
                self.assertEqual(edited, json.loads(path.read_text()))
        self.wake.assert_not_called()

    def test_registration_is_private_and_never_creates_a_journal(self):
        config = self.config()
        scheduler.register(config)
        self.assertFalse(config['state'].exists())
        self.assertEqual(registry.directory().stat().st_mode & 0o777, 0o700)
        self.assertEqual((registry.directory() / 'registry.json').stat().st_mode & 0o777, 0o600)
        self.journal(self.config('unregistered'))
        self.check('scope_or_journal_unavailable')
        self.assertFalse(config['state'].exists())
        self.wake.assert_not_called()

    def test_activity_breaks_a_first_start_tie_and_the_deferred_project_is_next(self):
        self.check_first_start(queued=False)

    def test_a_known_pending_task_breaks_the_tie_even_without_messages(self):
        self.check_first_start(queued=True)

    def check_first_start(self, *, queued):
        empty = self.config('a')
        active = self.config('z')
        for config in (empty, active):
            config['automation'].update(create=True, harnesses={'codex': {'model': 'offline'}})
            config['sources'] = ['sessions']
            scheduler.register(config)
            self.now += 1
        with learning.connection(empty):
            pass
        self.journal(active, queued=queued)
        if queued:
            with learning.connection(active) as db:
                db.execute('DELETE FROM messages')
        scheduler.tick()
        self.wake.assert_not_called()
        self.now += 61

        def reasons(**kwargs):
            return {row['root']: row['reason'] for row in scheduler.tick(**kwargs)['scopes']}

        waiting, work = str(empty['root']), str(active['root'])
        self.assertEqual(reasons(dry_run=True), {waiting: 'tick_capacity', work: 'would_start'})
        self.wake.assert_not_called()
        self.assertEqual(reasons(), {waiting: 'tick_capacity', work: 'started'})
        self.wake.assert_called_once_with(active, scheduler=True)
        self.now += 61
        self.assertEqual(reasons(), {waiting: 'started', work: 'tick_capacity'})
        self.wake.assert_called_with(empty, scheduler=True)

    def test_first_observation_of_a_legacy_message_starts_the_idle_interval(self):
        config = self.config()
        path = self.journal(config)
        scheduler.register(config)
        before = path.read_bytes()
        self.assertIsNone(self.check('idle_wait', dry_run=True)['last_started_at'])
        self.assertIsNone(scheduler.status(config)['last_activity_at'])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((registry.directory() / 'tick.lock').exists())
        observed = self.check('idle_wait')['last_activity_at']

        self.now += 59
        self.check('idle_wait')
        self.wake.assert_not_called()
        self.now += 1
        report = self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)
        self.assertEqual(report['last_activity_at'], observed)
        self.assertEqual(report['last_message_seq'], 1)
        self.assertEqual(report['oldest_task_age_seconds'], 60)
        self.assertIsNone(report['last_completed_at'])

    def test_recorded_activity_survives_a_lost_timer(self):
        config = self.config()
        path = self.journal(config)
        scheduler.arm(config['root'], None)
        self.assertFalse((path.parent / 'timer.lock').exists())

        self.now += 59
        self.check('idle_wait')
        self.now += 1
        self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)
        scheduler.record_worker(config, {'status': 'done'})
        self.assertEqual(scheduler.status(config)['last_worker_result'], 'completed')

    def test_queued_deadlines_crossed_between_scheduler_passes(self):
        projects = [self.config(name, profile=name == 'profile')
                    for name in ('first', 'second', 'third', 'profile')]
        for config in projects:
            self.journal(config)
            scheduler.start(config)

        self.now += 30
        scheduler.record_worker(projects[-1], {'status': 'service_unavailable'})
        before = scheduler.tick()['scopes']
        self.assertCountEqual([row['reason'] for row in before], ['idle_wait'] * 3 + ['retry_wait'])
        idle = scheduler._timestamp(self.now + 30).isoformat()
        retry = scheduler._timestamp(self.now + 60).isoformat()
        self.assertCountEqual([row['next_due_at'] for row in before], [idle] * 3 + [retry])
        self.wake.assert_not_called()

        # Miss both deadlines. Unknown providers share a single slot per pass.
        self.now += 150
        for remaining in range(3, -1, -1):
            rows = scheduler.tick()['scopes']
            self.assertCountEqual([row['reason'] for row in rows],
                                  ['started'] + ['tick_capacity'] * remaining + ['not_due'] * (3 - remaining))
            started, = [row for row in rows if row['reason'] == 'started']
            config = self.wake.call_args.args[0]
            self.assertEqual(str(config['root']), started['root'])
            self.assertFalse(scheduler.defer_worker(config))
            # Only stand in for the worker after it has passed the second check.
            with learning.connection(config) as db:
                cursor = db.execute("UPDATE after_turn_queue SET status='done' WHERE status='pending'")
                self.assertEqual(1, cursor.rowcount)
            scheduler.record_worker(config, {'status': 'done'})
            self.now += 60

        for _ in range(2):
            self.assertEqual(['not_due'] * 4, [row['reason'] for row in scheduler.tick()['scopes']])
            self.now += 60
        self.assertEqual(4, self.wake.call_count)

    def test_new_messages_reset_idle_without_a_native_timer(self):
        config = self.config()
        path = self.journal(config)
        scheduler.arm(config['root'], None)
        self.now += 100
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES('test','a','2','user','{}')")
        self.assertEqual(self.check('idle_wait')['last_message_seq'], 2)
        self.now += 60
        self.check('started')

    def test_recovery_keeps_live_deadline_across_reopens_and_partial_pairs(self):
        config = self.config()
        config['automation']['scheduler']['idle_minutes'] = 3
        with learning.connection(config) as db:
            for role in ('user', 'assistant'):
                db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                           "VALUES('codex','a','first',?,'{}')", (role,))
        record = {'last_message_seq': 2, 'last_activity_at': 500}

        def check(now, seq, deadline, count):
            with learning.connection(config) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], count)
                current, activity, due = scheduler._idle_activity(db, config, record, now)
                self.assertEqual((current, due), (seq, deadline))
                record.update(last_message_seq=current, last_activity_at=activity)

        check(1000, 2, 680, 2)
        for now, turn, inserted, count in ((1000, 'old', True, 4), (1050, 'old', False, 4),
                                           (1060, 'older', True, 6)):
            with learning.connection(config) as db:
                self.assertIs(learning_desktop._insert_pair(
                    db, config, 'a', turn, 'question', 'answer', allow_partial=True), inserted)
            check(now, 2, 680, count)
        with learning.connection(config) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings,excerpt) "
                       "VALUES('codex','a','new','user','{}','question')")
        check(1070, 7, 1250, 7)
        with learning.connection(config) as db:
            self.assertTrue(learning_desktop._insert_pair(
                db, config, 'a', 'new', 'question', 'answer', allow_partial=True))
        check(1080, 7, 1250, 8)

    def test_backfill_and_timer_redelivery_after_first_tick_do_not_delay_worker(self):
        config = self.config()
        self.journal(config)
        scheduler.register(config)
        first = self.check('idle_wait')
        self.now += 60
        with learning.connection(config) as db:
            self.assertTrue(learning_desktop._insert_pair(
                db, config, 'a', 'old', 'question', 'answer', allow_partial=True))
        scheduler.arm(config['root'], None)
        self.assertEqual(self.check('started')['last_activity_at'], first['last_activity_at'])
        with learning.connection(config) as db:
            self.assertTrue(learning_desktop._insert_pair(
                db, config, 'a', 'older', 'question', 'answer', allow_partial=True))
        self.assertFalse(scheduler.defer_worker(config))
        self.wake.assert_called_once_with(config, scheduler=True)

    def test_live_prompt_amid_backfill_still_defers_scheduled_child(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        self.check('started')
        with learning.connection(config) as db:
            self.assertTrue(learning_desktop._insert_pair(
                db, config, 'a', 'old', 'question', 'answer', allow_partial=True))
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                       "VALUES('codex','a','new','user','{}')")
            self.assertTrue(learning_desktop._insert_pair(
                db, config, 'a', 'older', 'question', 'answer', allow_partial=True))
        self.assertTrue(scheduler.defer_worker(config))
        status = scheduler.status(config)
        self.assertEqual(status['last_message_seq'], 4)
        self.assertEqual(status['next_due_at'], scheduler._timestamp(self.now + 60).isoformat())
        self.now += 60
        self.assertFalse(scheduler.defer_worker(config))

    def test_timer_serves_due_work_once_after_history_and_observes_next_live_stop(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        with learning.connection(config) as db:
            self.assertTrue(learning_desktop._insert_pair(
                db, config, 'a', 'history', 'question', 'answer', allow_partial=True))
        with (learning.private_worker_file(config['state'] / 'timer.lock') as lock,
              patch.object(scheduler, '_standard_timer_allowed', return_value=True),
              patch.object(scheduler, '_wait_for_idle', side_effect=[True, False])):
            scheduler.serve(config['root'], None, os.dup(lock.fileno()))
        self.wake.assert_called_once_with(config, scheduler=True)
        self.assertFalse(scheduler.defer_worker(config))
        with learning.connection(config) as db:
            self.assertTrue(learning_desktop._insert_pair(
                db, config, 'a', 'live', 'question', 'answer', allow_partial=False, live_stop=True))
        self.assertTrue(scheduler.defer_worker(config))
        self.assertEqual(scheduler.status(config)['last_message_seq'], 5)

    def test_busy_shared_journal_does_not_lose_native_profile_activity(self):
        config = self.config()
        path = self.journal(config)
        scheduler.start(config)
        # A previous process committed a new live row and clock but exited
        # before it could advance the registry's sequence.
        with learning.connection(config) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                       "VALUES('codex','a','second','assistant','{}')")
            db.execute('UPDATE scheduler_activity SET message_seq=2 WHERE id=1')
        self.now += 65
        with closing(sqlite3.connect(path)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            scheduler._note_activity(config, profile_approved=lambda: True)
        self.assertTrue(scheduler.defer_worker(config))
        with learning.connection(config) as db, scheduler.preserve_live_activity(db):
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                       "VALUES('hermes','s','current','assistant','{}')")
        self.now += 59
        self.assertTrue(scheduler.defer_worker(config))
        self.now += 1
        self.assertFalse(scheduler.defer_worker(config))

    def test_shared_clock_rechecks_profile_approval_after_waiting_for_a_writer(self):
        config = self.config()
        path = self.journal(config)
        scheduler.start(config)
        self.now += 65
        before = path.read_bytes()
        for busy in (False, True):
            with self.subTest(busy=busy), closing(sqlite3.connect(path)) as writer:
                if busy:
                    writer.execute('BEGIN IMMEDIATE')
                self.assertIs(scheduler._note_activity(config, profile_approved=lambda: False), False)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(scheduler.defer_worker(config))

    def test_revocation_after_sqlite_commit_blocks_registry_update_and_timer(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 65
        allowed = iter((True, False))
        with patch.object(scheduler, 'ensure_fallback') as fallback:
            scheduler.start(config, profile_approved=lambda: next(allowed))
        fallback.assert_not_called()
        self.assertEqual(scheduler._registered_scope(config)['last_activity_at'], self.now - 65)
        with learning.connection(config) as db:
            self.assertEqual(db.execute('SELECT observed_at FROM scheduler_activity').fetchone()[0], self.now)

    def test_revoked_project_cannot_record_a_delayed_completion(self):
        config = self.config()
        path = self.journal(config)
        scheduler.register(config)
        before = path.read_bytes()
        del self.configs[config['root'], None]
        scheduler.start(config)
        self.assertEqual(path.read_bytes(), before)
        self.agent.assert_not_called()
        self.assertNotIn('last_activity_at', scheduler._registered_scope(config))

    def test_clock_write_waits_for_rollback_journal_readers_before_approval(self):
        config = self.config()
        path = self.journal(config)
        scheduler.register(config)
        connect = sqlite3.connect
        with closing(connect(path)) as reader:
            reader.execute('PRAGMA journal_mode=DELETE')
            reader.execute('BEGIN')
            reader.execute('SELECT COUNT(*) FROM messages').fetchone()
            with (patch.object(sqlite3, 'connect', side_effect=lambda *a, **kw: connect(*a, **{**kw, 'timeout': 0})),
                  patch.object(scheduler, '_save_clock', wraps=scheduler._save_clock) as save):
                scheduler._note_activity(config)
            save.assert_not_called()
        self.assertNotIn('last_activity_at', scheduler._registered_scope(config))

    def test_journal_disappearing_during_arm_does_not_start_a_timer(self):
        config = self.config()
        path = self.journal(config)
        validate = scheduler._journal

        def drop_enrollment(state):
            del self.configs[config['root'], None]
            path.unlink()
            return validate(state)

        with patch.object(scheduler, '_journal', side_effect=drop_enrollment):
            scheduler.start(config)
        self.assertFalse(path.exists())
        self.agent.assert_not_called()
        self.assertNotIn('last_activity_at', scheduler._registered_scope(config))

    def test_project_revoked_before_registry_update_cannot_start_a_timer(self):
        config = self.config()
        self.journal(config)
        scheduler.register(config)
        with patch.object(scheduler, '_load', side_effect=[config, None]):
            scheduler.start(config)
        self.agent.assert_not_called()
        self.assertNotIn('last_activity_at', scheduler._registered_scope(config))

    def test_revoked_profile_cannot_record_a_delayed_completion(self):
        config = self.config(profile=True)
        path = self.journal(config)
        scheduler.register(config)
        before = path.read_bytes()
        del self.configs[config['root'], config['task_profile']]
        self.assertIs(scheduler._note_activity(config), False)
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(scheduler.status(config)['last_activity_at'])

    def test_direct_clock_update_rejects_a_redirected_state_directory(self):
        config = self.config()
        scheduler.register(config)
        other = self.config('other')
        journal = self.journal(other)
        config['state'].symlink_to(other['state'], target_is_directory=True)
        before = journal.read_bytes()
        scheduler._note_activity(config)
        scheduler._note_activity(config, profile_approved=lambda: True)
        self.assertEqual(journal.read_bytes(), before)
        self.assertIsNone(scheduler.status(other).get('last_activity_at'))

    def test_history_append_rolls_back_with_the_pair_and_legacy_journals_stay_read_only(self):
        config = self.config()
        path = self.journal(config)
        with self.assertRaisesRegex(ValueError, 'interrupted'):
            with learning.connection(config) as db:
                db.execute('BEGIN IMMEDIATE')
                self.assertTrue(learning_desktop._insert_pair(
                    db, config, 'a', 'history', 'question', 'answer', allow_partial=True))
                raise ValueError('interrupted')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            self.assertEqual(scheduler._message_seq(db), 1)
            self.assertFalse(scheduler._table(db, 'scheduler_backfill'))
            self.assertEqual(scheduler._idle_activity(db, config, {}, self.now)[2], self.now + 60)

    def test_first_backfill_commits_during_a_legacy_idle_read(self):
        config = self.config()
        path = self.journal(config)
        record = {'last_message_seq': 1, 'last_activity_at': self.now - 80}
        original_table = scheduler._table
        with learning.connection(config) as writer, closing(sqlite3.connect(path)) as reader:
            writer.execute('PRAGMA journal_mode=WAL')

            def commit_between_reads(db, table):
                result = original_table(db, table)
                if table == 'scheduler_backfill' and db is reader and not result:
                    with writer:
                        self.assertTrue(learning_desktop._insert_pair(
                            writer, config, 'a', 'history', 'question', 'answer', allow_partial=True))
                return result

            with patch.object(scheduler, '_table', side_effect=commit_between_reads):
                self.assertEqual(scheduler._idle_activity(reader, config, record, self.now)[2], self.now - 20)
            self.assertFalse(reader.in_transaction)
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 3)
            self.assertEqual(scheduler._idle_activity(reader, config, record, self.now)[2], self.now - 20)

    def test_new_prompt_between_tick_and_worker_restarts_idle(self):
        self.check_worker_start(profile=False)

    def test_profile_completion_between_tick_and_worker_restarts_idle(self):
        self.check_worker_start(profile=True)

    def check_worker_start(self, *, profile):
        config = self.config(profile=profile)
        path = self.journal(config)
        scheduler.start(config)
        scheduler.record_worker(config, {'status': 'service_unavailable'})
        self.now += 60
        dispatched = self.check('started')
        # A committed prompt can precede arm(). A completed turn can also
        # update both activity timestamps before the child reads the journal.
        with learning.connection(config) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES('test','a','2',?,'{}')",
                       ('assistant' if profile else 'user',))
        if profile:
            scheduler.start(config)
        self.wake.reset_mock()
        with learning.private_worker_file(path.with_name('worker.lock')) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            args = SimpleNamespace(scheduler=True, project=config['root'], lock_fd=os.dup(lock.fileno()))
            try:
                learning._run_worker(args, config['task_profile'], lambda: self.fail('ran during new activity'))
                with self.assertRaises(OSError):
                    os.fstat(args.lock_fd)
            finally:
                try:
                    os.close(args.lock_fd)
                except OSError:
                    pass
        status = scheduler.status(config)
        self.assertEqual(status['reason'], 'idle_wait')
        self.assertEqual(status['last_message_seq'], 2)
        self.assertEqual(status['next_due_at'], scheduler._timestamp(self.now + 60).isoformat())
        self.assertEqual(status['last_worker_result'], 'service_unavailable')
        self.assertEqual(status['retry_at'], dispatched['retry_at'])
        self.assertIsNone(status['last_completed_at'])
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('SELECT status FROM after_turn_queue').fetchall(), [('pending',)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_attempts').fetchone()[0], 0)
        self.now += 59
        self.check('idle_wait')
        self.wake.assert_not_called()
        self.now += 1
        self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)

    def test_late_parent_report_preserves_worker_retry_deferral(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        previous, = registry.read().values()
        launched = self.now
        scheduler.record_worker(config, {'status': 'authorization_required'})
        blocked = scheduler.status(config)
        self.now += 1
        self.assertTrue(scheduler.defer_worker(config))
        scheduler._update(registry.scope(config), {
            'last_started_at': launched, 'last_check_at': launched,
            'reason': 'started', 'next_due_at': launched,
        }, snapshot=previous)
        deferred = scheduler.status(config)
        self.assertEqual(deferred['last_started_at'], scheduler._timestamp(launched).isoformat())
        self.assertEqual(deferred['reason'], 'retry_wait')
        self.assertEqual(deferred['next_due_at'], blocked['retry_at'])
        self.assertEqual(deferred['last_worker_result'], 'authorization_required')
        self.assertIsNone(deferred['last_completed_at'])
        self.now = launched + scheduler.RETRY_DELAYS[-1]
        self.assertFalse(scheduler.defer_worker(config))

    def test_clock_correction_does_not_freeze_last_check(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.check('idle_wait')
        self.now -= 30
        self.check('idle_wait')
        self.assertEqual(scheduler.status(config)['last_check_at'], scheduler._timestamp(self.now).isoformat())

    def test_live_wal_is_diagnosed_without_stale_results_or_writes(self):
        config = self.config()
        path = self.journal(config)
        scheduler.arm(config['root'], None)
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            with db:
                db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES('test','a','2','user','{}')")
            self.assertTrue(path.with_name('journal.sqlite-wal').exists())
            self.now += 60

            def files():
                return {p.relative_to(self.home): (p.read_bytes(), p.stat().st_mtime_ns)
                        for p in self.home.rglob('*') if p.is_file()}

            before = files()
            self.check('live_wal_read_only_snapshot_unavailable', dry_run=True)
            self.assertEqual(files(), before)
            self.assertEqual(self.check('idle_wait')['last_message_seq'], 2)
            self.wake.assert_not_called()

    def test_fairness_and_active_worker_cap(self):
        first, second = self.config('one'), self.config('two')
        for config in (first, second):
            self.journal(config)
            scheduler.arm(config['root'], None)
        self.now += 60
        with learning.private_worker_file(first['state'] / 'worker.lock') as worker_lock:
            start = scheduler.tick()
            self.assertEqual([scope['reason'] for scope in start['scopes']], ['started', 'tick_capacity'])
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.wake.return_value = None
            self.assertEqual({scope['reason'] for scope in scheduler.tick()['scopes']}, {'tick_capacity'})
        self.wake.return_value = object()
        scheduler.record_worker(first)
        self.now += 1
        follow = scheduler.tick()
        self.assertEqual([scope['root'] for scope in follow['scopes']], [str(second['root']), str(first['root'])])
        self.assertEqual([scope['reason'] for scope in follow['scopes']], ['started', 'tick_capacity'])

    def test_worker_survives_tick_exit_before_start_was_recorded(self):
        first, second = self.config('one'), self.config('two')
        for config in (first, second):
            self.journal(config)
            scheduler.start(config)
        self.now += 60
        # A child inherits worker.lock before the parent updates the registry.
        with learning.private_worker_file(first['state'] / 'worker.lock') as worker_lock:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIsNone(scheduler.status(first)['last_started_at'])
            for diagnostic in (True, False):
                report = scheduler.tick(dry_run=diagnostic)
                self.assertEqual(report['scopes'][1]['reason'], 'tick_capacity')
                self.wake.assert_not_called()
        self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'started')

    def test_revoked_profile_recovery_requires_private_profile_context(self):
        config = self.config(profile=True)
        self.journal(config)
        scheduler.start(config)
        self.configs.clear()
        config['state'].chmod(0o755)
        with patch('scripts.learning.staged_candidates') as candidates:
            (config['state'] / 'candidates').mkdir()
            self.check('scope_or_journal_invalid')
            candidates.assert_not_called()
            self.wake.assert_not_called()

    def test_timer_lock_coalesces_fallback_and_durable_tick(self):
        config = self.config()
        self.journal(config)
        scheduler.arm(config['root'], None)
        self.now += 60
        with learning.private_worker_file(config['state'] / 'timer.lock') as timer:
            fcntl.flock(timer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.check('timer_busy')
            self.check('timer_busy', dry_run=True)
            self.wake.assert_not_called()
        self.check('started')

    def test_existing_worker_lock_mode_is_accepted_without_changing_permissions(self):
        config = self.config()
        path = self.journal(config)
        scheduler.start(config)
        worker_path = path.with_name('worker.lock')
        self.now += 60
        with worker_path.open('a') as worker_lock:
            worker_path.chmod(0o644)
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.check('worker_busy', dry_run=True)
            self.wake.assert_not_called()
        self.check('would_start', dry_run=True)
        self.assertEqual(worker_path.stat().st_mode & 0o777, 0o644)

    def test_periodic_needs_no_queue_and_runs_only_on_shared_journal(self):
        for config in (self.config(periodic=True), self.config(periodic=True, profile=True)):
            self.journal(config, queued=False)
            scheduler.start(config)
        self.now += 60
        result = scheduler.tick(dry_run=True)
        self.assertEqual({row['journal_kind']: row['reason'] for row in result['scopes']},
                         {'project': 'would_start', 'hermes': 'not_due'})
        self.wake.assert_not_called()

    def test_revocation_and_symlinked_paths_stop_scheduler(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        config['learning_permissions'] = {'background': False}
        self.check('policy_unavailable_or_disabled')
        del config['learning_permissions']
        state = config['state']
        target = state.with_name('replacement')
        state.rename(target)
        state.symlink_to(target, target_is_directory=True)
        self.check('scope_or_journal_invalid')
        self.wake.assert_not_called()

    def test_directory_loops_skip_only_the_invalid_scope_without_arming_retries(self):
        config = self.config(profile=True)
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        key = registry.key(registry.scope(config))
        for field in ('task_profile', 'root', 'state'):
            with self.subTest(field=field):
                path = config[field]
                moved = path.with_name(path.name + '-offline')
                path.rename(moved)
                try:
                    path.symlink_to(path.name, target_is_directory=True)
                    with patch.object(sqlite3, 'connect', side_effect=AssertionError('invalid journal opened')):
                        for _ in range(2):
                            before = registry.read()
                            self.check('scope_or_journal_invalid', dry_run=True)
                            self.assertEqual(registry.read(), before)
                            self.assertIsNone(self.check('scope_or_journal_invalid')['retry_at'])
                            self.assertEqual(registry.read()[key].get('consecutive_failures', 0), 0)
                finally:
                    path.unlink(missing_ok=True)
                    moved.rename(path)
                self.check('would_start', dry_run=True)
                self.wake.assert_not_called()
        self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)

    def test_parent_file_keeps_the_original_retry_and_registration(self):
        projects = self.home / 'projects'
        profiles = self.home / 'profiles'
        projects.mkdir()
        profiles.mkdir()
        config = self.config('projects/work', profile=True, profile_name='profiles/hermes')
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        scope = registry.scope(config)
        for parent in (projects, profiles):
            for delay, failures in ((0, 0), (60, 1), (900, 0)):
                with self.subTest(parent=parent.name, delay=delay):
                    due = self.now + delay if delay else None
                    scheduler._update(scope, {'retry_at': due, 'consecutive_failures': failures})
                    saved = parent.rename(self.home / 'saved')
                    try:
                        parent.touch()
                        before = registry.read()
                        self.check('scope_or_journal_invalid', dry_run=True)
                        self.assertEqual(before, registry.read())
                        for _ in range(2):
                            self.check('scope_or_journal_invalid')
                            record = registry.read()[registry.key(scope)]
                            self.assertEqual((due, failures), (record.get('retry_at'), record['consecutive_failures']))
                            self.now += 1
                    finally:
                        parent.unlink()
                        saved.rename(parent)
                    if due:
                        self.check('retry_wait', dry_run=True)
                        self.now = due
                    self.check('would_start', dry_run=True)
        self.wake.assert_not_called()
        self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)

    def test_enotdir_from_worker_launch_still_schedules_a_retry(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        self.wake.side_effect = NotADirectoryError(errno.ENOTDIR, 'worker executable')
        self.check('temporarily_unavailable')
        self.check('retry_wait')
        self.wake.assert_called_once()

    def test_profile_parent_becomes_a_file_at_journal_lookup(self):
        parent = self.home / 'profiles'
        parent.mkdir()
        config = self.config(profile=True, profile_name='profiles/hermes')
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        journal_stat = registry.journal_stat

        def lookup(path):
            saved = parent.rename(self.home / 'saved')
            try:
                parent.touch()
                return journal_stat(path)
            finally:
                parent.unlink()
                saved.rename(parent)

        with patch.object(registry, 'journal_stat', side_effect=lookup):
            self.check('scope_or_journal_invalid')
        self.wake.assert_not_called()
        self.check('started')

    def test_loop_appearing_at_journal_lookup_does_not_break_the_timer(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        journal = scheduler._journal

        def loop(state):
            moved = state.with_name('offline')
            state.rename(moved)
            try:
                state.symlink_to(state.name, target_is_directory=True)
                return journal(state)
            finally:
                state.unlink(missing_ok=True)
                moved.rename(state)

        with patch.object(scheduler, '_journal', side_effect=loop):
            with (learning.private_worker_file(config['state'] / 'timer.lock') as lock,
                  patch.object(scheduler, '_standard_timer_allowed', return_value=True),
                  patch.object(scheduler, '_wait_for_idle', side_effect=[True, False])):
                scheduler.serve(config['root'], None, os.dup(lock.fileno()))
            self.assertFalse(scheduler._note_activity(config))
        self.wake.assert_not_called()
        self.assertEqual(scheduler.status(config)['reason'], 'scope_or_journal_invalid')
        self.assertIsNone(scheduler.status(config)['retry_at'])
        self.check('started')

    def test_launch_error_does_not_invalidate_registered_directories(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        self.wake.side_effect = OSError(errno.ELOOP, 'worker executable')
        row = self.check('temporarily_unavailable')
        self.assertEqual(row['retry_at'], scheduler._timestamp(self.now + scheduler.RETRY_DELAYS[0]).isoformat())
        self.check('retry_wait')
        self.wake.assert_called_once()

    def test_link_loop_keeps_an_existing_worker_retry_deadline(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        scheduler._update(registry.scope(config), {'retry_at': self.now + 90, 'consecutive_failures': 2})
        path = config['root']
        saved = self.home / 'saved'
        path.rename(saved)
        path.symlink_to(path.name, target_is_directory=True)
        row = self.check('scope_or_journal_invalid')
        self.assertEqual(row['retry_at'], scheduler._timestamp(self.now + 90).isoformat())
        path.unlink()
        saved.rename(path)
        self.now += 89
        self.check('retry_wait')
        self.wake.assert_not_called()
        self.now += 1
        self.check('started')

    def test_missing_project_backs_off_without_touching_experience_then_returns(self):
        config = self.config()
        journal = self.journal(config)
        scheduler.start(config)
        root = config['root']
        parked = root.rename(self.home / 'away')
        before = registry.read()
        original = journal.read_bytes()
        self.check('project_missing', dry_run=True)
        self.assertEqual(before, registry.read())
        for i, delay in enumerate((*scheduler.RETRY_DELAYS, scheduler.RETRY_DELAYS[-1])):
            reason = 'project_suspended' if i else 'project_missing'
            row = self.check(reason)
            self.assertEqual(row['next_due_at'], scheduler._timestamp(self.now + delay).isoformat())
            snapshot = registry.read()
            self.now += delay - 1
            with patch.object(scheduler, '_current', side_effect=AssertionError('premature project scan')):
                self.check(reason)
                self.assertTrue(any(scheduler._live_scopes(recover=True)))
                self.assertEqual(set(), scheduler.priority.foreground())
            self.assertEqual(snapshot, registry.read())
            self.now += 1
        self.assertEqual(original, journal.read_bytes())
        self.wake.assert_not_called()
        parked.rename(root)
        self.check('would_start', dry_run=True)
        self.assertEqual(snapshot, registry.read())
        self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)
        with closing(sqlite3.connect(journal)) as db:
            self.assertEqual(db.execute('SELECT turn FROM messages').fetchall(), [('1',)])
            self.assertEqual(db.execute('SELECT topic FROM after_turn_queue').fetchall(), [('sample',)])

    def test_replacement_does_not_run_or_rebind_a_registered_project(self):
        config = self.config()
        journal = self.journal(config)
        scheduler.start(config)
        root = config['root']
        original = journal.read_bytes()
        parked = root.rename(self.home / 'away')
        self.check('project_missing')
        root.mkdir()
        before = registry.read()
        with self.assertRaisesRegex(ValueError, 'confirm-project'):
            scheduler.register(config)
        self.now += 60
        self.check('project_confirmation_required', dry_run=True)
        self.assertEqual(before, registry.read())
        with patch.object(scheduler, '_recovery_scope', side_effect=AssertionError('unexpected recovery')):
            self.check('project_confirmation_required')
        self.wake.assert_not_called()
        self.assertEqual(original, journal.read_bytes())
        root.rmdir()
        parked.rename(root)
        self.now += scheduler.RETRY_DELAYS[-1]
        self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)

    def test_recovery_rechecks_a_replacement_after_waiting_for_the_lock(self):
        from scripts.learning_experience_publish import recover_interrupted, recovery_scopes

        config = self.config()
        self.journal(config)
        scheduler.register(config)
        (config['state'] / 'linked-pending.json').write_text('{}')
        scope, = recovery_scopes(config['root'])
        record, = registry.read().values()
        config['root'].rename(self.home / 'away')
        config['root'].mkdir()
        with patch('scripts.learning_linked_publication.recover_pending', return_value=[]) as rollback:
            with self.assertRaises(registry.ProjectChanged):
                recover_interrupted(scope)
            rollback.assert_not_called()
        with patch.object(scheduler, '_journal') as opened:
            with self.assertRaises(registry.ProjectChanged):
                scheduler._recovery_scope(record)
            opened.assert_not_called()

    def test_legacy_registration_cannot_guess_continuity_between_ticks(self):
        replacement = self.home / 'other'
        replacement.mkdir()
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        path = registry.directory() / 'registry.json'
        data = json.loads(path.read_text())
        data.pop('projects')
        path.write_text(json.dumps(data))
        config['root'].rename(self.home / 'away')
        replacement.rename(config['root'])
        self.now += 60
        self.check('project_confirmation_required')
        self.wake.assert_not_called()

    def test_legacy_registration_cannot_guess_the_identity_after_an_absence(self):
        config = self.config()
        journal = self.journal(config)
        scheduler.start(config)
        with registry._edit_registry(create=False) as data:
            data.pop('projects')
        parked = config['root'].rename(self.home / 'away')
        self.check('project_missing')
        parked.rename(config['root'])
        self.now += 60
        self.check('project_confirmation_required')
        self.now += scheduler.RETRY_DELAYS[-1]
        self.check('project_confirmation_required')
        self.wake.assert_not_called()
        original = journal.read_bytes()
        self.configs.clear()
        registry.confirm_project(config['root'])
        self.check('policy_unavailable_or_disabled')
        self.assertEqual(original, journal.read_bytes())
        self.wake.assert_not_called()

    def test_missing_project_resumes_on_registration_and_preserves_worker_backoff(self):
        config = self.config()
        config['sources'] = ['sessions']
        config['automation']['continuous_learning'] = {'track_reuse_after_patch': True}
        self.journal(config)
        scheduler.start(config)
        scheduler._update(registry.scope(config), {'retry_at': self.now + 600, 'consecutive_failures': 2})
        parked = config['root'].rename(self.home / 'away')
        self.check('project_missing')
        self.now += 60
        self.check('project_suspended')
        parked.rename(config['root'])
        # A foreground prompt can arrive before completion re-arms the timer.
        with patch.object(scheduler.priority, 'live', return_value={'interactive'}):
            self.assertEqual({'interactive'}, scheduler.priority.foreground())
        scheduler.register(config)
        row = self.check('retry_wait')
        self.assertEqual(scheduler._timestamp(self.now + 540).isoformat(), row['retry_at'])
        self.wake.assert_not_called()

    def test_standard_timer_handoff_rechecks_a_return_before_the_probe(self):
        project = self.config()
        self.journal(project)
        scheduler.start(project)
        parked = project['root'].rename(self.home / 'away')
        self.assertTrue(any(scheduler._live_scopes(recover=True)))
        self.check('project_missing')
        with (patch.object(scheduler, '_standard_timer_allowed', return_value=True),
              patch.object(scheduler, '_start_idle_timer') as start):
            scheduler.rearm_idle_timers()
            start.assert_not_called()
            parked.rename(project['root'])
            scheduler.rearm_idle_timers()
            self.assertEqual(start.call_count, 1)

    def test_returning_worker_still_occupies_capacity_before_the_probe(self):
        project = self.config('one')
        self.journal(project)
        scheduler.start(project)
        with learning.private_worker_file(project['state'] / 'worker.lock') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            parked = project['root'].rename(self.home / 'away')
            self.check('project_missing')
            self.now += 60
            self.check('project_suspended')
            other = self.config('two')
            self.journal(other)
            scheduler.start(other)
            self.now += 60
            parked.rename(project['root'])
            for preview in (True, False):
                rows = scheduler.tick(dry_run=preview)['scopes']
                self.assertIn('tick_capacity', [row['reason'] for row in rows])
                self.wake.assert_not_called()
        self.now += 1
        scheduler.tick()
        self.wake.assert_called_once_with(other, scheduler=True)

    def test_missing_project_does_not_hide_other_work_or_overwrite_a_return(self):
        config = self.config()
        other = self.config('other')
        for scope in (config, other):
            self.journal(scope)
            scheduler.start(scope)
        parked = config['root'].rename(self.home / 'away')
        self.now += 60
        update = scheduler._update

        def resume(identity, fields, **options):
            if fields.get('reason') == 'project_missing':
                parked.rename(config['root'])
                scheduler.register(config)
            return update(identity, fields, **options)

        with patch.object(scheduler, '_update', side_effect=resume):
            scheduler.tick()
        self.wake.assert_called_once_with(other, scheduler=True)
        self.assertTrue(config['root'].is_dir())
        self.assertNotEqual('project_missing', scheduler.status(config)['reason'])

    def test_temporarily_unavailable_journal_is_retried_without_recreating_it(self):
        config = self.config()
        journal = self.journal(config)
        scheduler.start(config)
        self.now += 60
        moved = journal.with_suffix('.offline')
        journal.rename(moved)
        self.check('scope_or_journal_unavailable')
        self.assertFalse(journal.exists())
        self.assertTrue(scheduler.status(config)['registered'])
        moved.rename(journal)
        self.now += 30
        self.check('retry_wait')
        self.now += 30
        self.check('started')

    def test_after_turn_deadline_tracks_the_existing_attempt_window(self):
        config = self.config()
        path = self.journal(config)
        scheduler.start(config)
        queue = learning_after_turn
        stamp = queue._stamp(scheduler._timestamp(self.now))
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany("INSERT INTO after_turn_attempts VALUES(?,?,?)",
                           [(f'attempt-{i}', stamp, i) for i in range(queue.MAX_ATTEMPTS_PER_WINDOW)])
        self.now += queue.WINDOW_SECONDS - 1
        deadline = scheduler._timestamp(self.now + 1).isoformat()
        self.assertEqual(self.check('budget_wait', dry_run=True)['next_due_at'], deadline)
        self.assertEqual(self.check('budget_wait')['next_due_at'], deadline)
        self.wake.assert_not_called()
        self.now += 1
        self.check('started')
        self.wake.assert_called_once_with(config, scheduler=True)

    def test_worker_outcome_classifies_retry_and_authorization_without_details(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        self.check('started')
        scheduler.record_worker(config, {'status': 'provider_error', 'error': '503 private fixture'})
        self.check('retry_wait')
        self.now += 60
        self.check('started')
        self.now += 1
        scheduler.record_worker(config, {'periodic_review': {'items': [
            {'result': {'status': 'provider_error', 'error': 'HTTP 401 private fixture'}},
        ]}})
        report = self.check('retry_wait')
        self.assertEqual(report['last_worker_result'], 'authorization_required')
        self.assertNotIn('private fixture', json.dumps(registry.read()))

    def test_background_worker_reports_authorization_and_clears_it_after_reflect(self):
        # Exercise outcome reporting independently of dispatch timing.
        self.enterContext(patch.object(scheduler, 'defer_worker', return_value=False))
        config = self.config()
        self.journal(config)
        scheduler.register(config)
        result = {'status': 'authorization_required', 'items': [{
            'operation': 'reflect', 'result': {'status': 'authorization_required'},
        }]}
        done = {'status': 'awaiting_checks', 'resources': {
            'phases': {'reflection': {'runner_attempts': 1, 'failed_runs': 0, 'unknown_outcomes': 0}},
        }}
        ordinary = SimpleNamespace(scheduler=False, lock_fd=3, project=config['root'])
        scheduled = SimpleNamespace(scheduler=True, lock_fd=3, project=config['root'])

        self.assertEqual(result, learning._run_worker(ordinary, None, lambda: result, worker_config=config))
        first = scheduler.status(config)
        self.assertEqual('authorization_required', first['last_worker_result'])
        self.assertIsNotNone(first['retry_at'])
        with learning.connection(config) as db:
            self.assertFalse(scheduler.preflight_deferred(db, config))
        self.now += 60
        learning._run_worker(ordinary, None, lambda: result, worker_config=config)
        learning._run_worker(ordinary, None, lambda: {'status': 'not_due', 'items': []}, worker_config=config)
        self.assertEqual(first, scheduler.status(config))
        learning._run_worker(ordinary, None, lambda: done, worker_config=config)
        recovered = scheduler.status(config)
        self.assertEqual('completed', recovered['last_worker_result'])
        self.assertIsNone(recovered['retry_at'])

        learning._run_worker(scheduled, None, lambda: result)
        self.assertEqual('authorization_required', scheduler.status(config)['last_worker_result'])
        waiting = scheduler.status(config)
        for empty in ({'status': 'not_due', 'items': []}, {'status': 'no_evidence'},
                      {'status': 'done', 'items': []}, {'learning': {'status': 'not_due'}}):
            learning._run_worker(scheduled, None, lambda: empty)
            self.assertEqual(waiting, scheduler.status(config))
        learning._run_worker(scheduled, None, lambda: done)
        self.assertEqual('completed', scheduler.status(config)['last_worker_result'])
        self.assertIsNone(scheduler.status(config)['retry_at'])

        # A distinct failure must still be reported as such, never as success.
        learning._run_worker(scheduled, None, lambda: result)
        other_preflight = {'status': 'blocked', 'items': [{
            'operation': 'reflect', 'result': {'status': 'reflection_preflight_error', 'reason': 'Fixture 401 missing'},
        }]}
        learning._run_worker(scheduled, None, lambda: other_preflight)
        self.assertEqual('blocked', scheduler.status(config)['last_worker_result'])

    def test_native_worker_respects_scheduled_login_retry_and_new_activity(self):
        self.check_scheduled_login_retry(interrupted=False)

    def test_scheduled_login_deadline_survives_loss_of_worker_report(self):
        self.check_scheduled_login_retry(interrupted=True)

    def check_scheduled_login_retry(self, *, interrupted):
        from scripts import learning_worker
        from scripts.learning_observations import SCHEMA

        config = self.config()
        config.update(skills={}, approval={}, automation_inputs={})
        config['automation'].update(create=True, improve=True, interval_days=7,
                                    max_candidates_per_batch=3, auto_apply=False, ab_before_apply=False,
                                    harnesses={'codex': {'model': 'offline-test-model'}})
        path = self.journal(config, queued=False)
        scheduler.start(config)
        self.now += 60
        with learning.connection(config) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO observations(witness,harness,session,turn,kind,topic,independent,excerpt,details) "
                       "VALUES('demo','codex','a','1','correction','demo','one','fixture','{}')")
            row = db.execute('SELECT * FROM observations').fetchone()
        plan = [{'operation': 'reflect', 'name': 'demo', 'topic': 'demo',
                 'source_table': 'observations', 'rows': [row]}]

        def run(*, scheduled=False):
            with learning.private_worker_file(path.with_name('worker.lock')) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                args = SimpleNamespace(scheduler=scheduled, project=config['root'], lock_fd=os.dup(lock.fileno()))
                return learning._run_worker(args, None, learning_worker.work, config,
                                            lock_fd=args.lock_fd, worker_config=config)

        with (patch.object(learning, 'config_for', return_value=config),
              patch('scripts.learning_home.dispatch'),
              patch('scripts.learning_batch._plan', return_value=plan),
              patch('scripts.learning_reflection.reflect', side_effect=[
                  {'status': 'authorization_required'}, {'status': 'authorization_required'},
                  {'status': 'nothing_to_save'}]) as reflect):
            if interrupted:
                # The journal committed but the worker exited before reporting to the registry.
                with patch.object(scheduler, 'record_worker'):
                    first = run(scheduled=True)
            else:
                first = run(scheduled=True)
            self.assertEqual('authorization_required', first['status'])
            deadline = self.now + 900
            self.assertEqual(None if interrupted else scheduler._timestamp(deadline).isoformat(),
                             scheduler.status(config)['retry_at'])
            self.now = deadline - 1
            self.check('retry_wait')
            self.assertEqual(learning._SCHEDULED_DEFERRED, run(scheduled=True))
            self.assertEqual('not_due', run()['status'])
            with learning.connection(config) as db:
                db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                           "VALUES('test','a','2','assistant','{}')")
            scheduler._note_activity(config)
            self.now += 1
            self.check('idle_wait')
            self.assertEqual('not_due', run()['status'])
            reflect.assert_called_once()
            self.now += 59
            self.check('started')
            # A native worker wins the lock after idle. If login is still missing,
            # the already dispatched scheduler child must see the new deadline.
            retry = run()
            self.assertEqual('authorization_required', retry['status'])
            self.assertEqual(first['batch_id'], retry['batch_id'])
            self.assertEqual(scheduler._timestamp(self.now + 900).isoformat(), scheduler.status(config)['retry_at'])
            self.assertEqual(learning._SCHEDULED_DEFERRED, run(scheduled=True))
            self.assertEqual(2, reflect.call_count)
            self.now += 900
            resumed = run(scheduled=True)
            self.assertEqual(first['batch_id'], resumed['batch_id'])
            self.assertEqual('done', resumed['status'])
            self.assertEqual(3, reflect.call_count)

    def test_service_wait_uses_backoff_and_idle_without_forgetting_pending_work(self):
        config = self.config()
        self.journal(config)
        scheduler.start(config)
        self.now += 60
        self.check('started')
        self.wake.reset_mock()
        waiting = {'status': 'service_unavailable', 'reason': 'private fixture'}
        scheduler.record_worker(config, waiting)
        wait_until = self.now + 60
        first = self.check('retry_wait')
        self.assertEqual('service_unavailable', first['last_worker_result'])
        self.assertEqual(scheduler._timestamp(wait_until).isoformat(), first['retry_at'])
        self.assertNotIn('private fixture', json.dumps(registry.read()))
        self.now += 59
        scheduler.record_worker(config, waiting, scheduled=False)
        scheduler.record_worker(config, {'status': 'not_due', 'items': []})
        self.check('retry_wait')
        with learning.connection(config) as db:
            self.assertTrue(scheduler.preflight_deferred(db, config))
        self.wake.assert_not_called()
        self.now += 1
        with learning.connection(config) as db:
            self.assertFalse(scheduler.preflight_deferred(db, config))
        self.check('started')

        scheduler.record_worker(config, {'learning': waiting, 'periodic_review': {'status': 'opencode_unavailable'}})
        self.assertEqual(scheduler._timestamp(self.now + 120).isoformat(), scheduler.status(config)['retry_at'])
        self.now += 110
        with learning.connection(config) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES('test','a','2','assistant','{}')")
        scheduler._note_activity(config)
        self.now += 10
        self.check('idle_wait')
        self.now += 50
        self.check('started')
        scheduler.record_worker(config, {'status': 'done', 'resources': {
            'phases': {'reflection': {'runner_attempts': 1}},
        }})
        self.assertIsNone(scheduler.status(config)['retry_at'])

    def test_service_wait_does_not_drain_the_early_queue_with_retries_disabled(self):
        config = self.config()
        config['automation']['scheduler']['retry_transient_errors'] = False
        self.journal(config)
        scheduler.start(config)
        scheduler.record_worker(config, {'status': 'service_unavailable'})
        self.now += scheduler.RETRY_DELAYS[-1] + 1
        self.check('not_due')
        self.assertFalse(scheduler.service_queue_allowed(config))
        with learning.connection(config) as db:
            self.assertEqual(1, learning_after_turn.status(db)['pending'])
        self.assertIsNone(scheduler.status(config)['retry_at'])
        self.wake.assert_not_called()

    def test_suspended_early_batch_does_not_wake_workers_when_retries_are_disabled(self):
        from scripts import learning_batch

        config = self.config()
        config['automation']['scheduler']['retry_transient_errors'] = False
        self.journal(config)
        scheduler.start(config)
        scheduler.record_worker(config, {'status': 'service_unavailable'})
        with learning.connection(config) as db:
            learning_batch._ensure_schema(db)
            stamp = scheduler._timestamp(self.now).isoformat()
            db.execute("INSERT INTO learning_batches(status,created_at,updated_at,manual_topic,after_turn_id) "
                       "VALUES('running',?,?,'sample',1)", (stamp, stamp))
            db.execute("UPDATE after_turn_queue SET status='running',batch_id=1 WHERE id=1")
        for _ in range(4):
            self.now += scheduler.WATCH_INTERVAL_SECONDS + 1
            self.check('not_due')
        self.wake.assert_not_called()
        with learning.connection(config) as db:
            self.assertTrue(scheduler.ready(db, config, include_queue=True))
            db.execute("INSERT INTO learning_batches(status,created_at,updated_at) VALUES('running',?,?)",
                       (stamp, stamp))
            self.assertTrue(scheduler.ready(db, config, include_queue=False))
        self.check('started')

    def test_manual_work_clears_previous_authorization_after_reflect(self):
        config = self.config()
        self.journal(config)
        scheduler.register(config)
        manual = SimpleNamespace(scheduler=False, lock_fd=None, project=config['root'])
        blocked = {'status': 'authorization_required', 'items': []}
        done = {'status': 'awaiting_checks', 'resources': {
            'phases': {'reflection': {'runner_attempts': 1, 'failed_runs': 0, 'unknown_outcomes': 0}},
        }}

        learning._run_worker(manual, None, lambda: blocked, worker_config=config)
        learning._run_worker(manual, None, lambda: done, worker_config=config)
        self.assertIsNone(scheduler.status(config).get('last_worker_result'))

        scheduler.record_worker(config, blocked)
        first = scheduler.status(config)
        self.assertEqual('authorization_required', first['last_worker_result'])
        self.assertGreater(scheduler.registry.read()[registry.key(registry.scope(config))]['retry_at'], self.now)
        self.now += 60
        learning._run_worker(manual, None, lambda: blocked, worker_config=config)
        learning._run_worker(manual, None, lambda: {'status': 'not_due', 'items': []}, worker_config=config)
        learning._run_worker(manual, None, lambda: {
            'status': 'done', 'items': [{'operation': 'reflect', 'result': {'status': 'no_evidence'}}],
        }, worker_config=config)
        self.assertEqual(first, scheduler.status(config))
        learning._run_worker(manual, None, lambda: done, worker_config=config)
        recovered = scheduler.status(config)
        self.assertEqual('completed', recovered['last_worker_result'])
        self.assertIsNone(recovered['retry_at'])


if __name__ == '__main__':
    unittest.main()
