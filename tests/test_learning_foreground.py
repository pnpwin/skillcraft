"""Only genuine pending prompts in an approved scope may delay scheduled work."""
import json
from unittest import TestCase
from unittest.mock import patch

from scripts import learning, learning_scheduler as scheduler, learning_timing as clock
from scripts import learning_timing_store as timing
from tests import test_learning_scheduler as fixture


class ForegroundTests(TestCase):
    def setUp(self):
        self.real_wake = learning.wake
        self.f = fixture.SchedulerTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.boot = self.enterContext(patch.object(clock, 'boot_id', return_value='1' * 64))
        self.ms = self.enterContext(patch.object(clock, 'now_ms', return_value=1000))
        self.target = self.scope('queue', queued=True)
        self.source = self.scope('interactive')
        scheduler.tick()
        self.advance(61)

    def advance(self, seconds):
        self.f.now += seconds
        self.ms.return_value += 1000 * seconds

    def scope(self, name, *, queued=False, profile=False, register=True):
        config = self.f.config(name, profile=profile)
        config['sources'] = ['sessions']
        config['automation']['harnesses'] = {'opencode': {'model': 'shared/demo'}}
        self.f.journal(config, queued=queued)
        if register:
            scheduler.register(config)
        return config

    def start(self, scope, harness='opencode', provider='shared', turn='active', *, live=True):
        with learning.connection(scope) as db:
            seq = db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                             "VALUES(?,'session',?,'user','{}')", (harness, turn)).lastrowid
            timing.begin(db, seq, {'live': live, 'provider': provider})
            self.assertEqual(bool(db.execute('SELECT 1 FROM request_starts WHERE seq=?', (seq,)).fetchone()), live)
        return seq

    def tick(self, expected, *, dry=False):
        result = scheduler.tick(dry_run=dry)
        row, = [r for r in result['scopes'] if r['root'] == str(self.target['root'])]
        self.assertEqual(row['reason'], expected, row)
        return row

    def test_long_turn_in_same_project_outlasts_idle(self):
        self.start(self.target, 'codex')
        self.tick('idle_wait')
        self.advance(62)
        self.tick('foreground_active')
        self.assertTrue(scheduler.defer_worker(self.target))
        self.f.wake.assert_not_called()

    def test_other_project_and_profile_pause_then_resume_without_another_prompt(self):
        profile = self.scope('profile', profile=True)
        for cfg, client in [(self.source, 'codex'), (self.source, 'opencode'), (profile, 'hermes')]:
            with self.subTest(client=client):
                self.start(cfg, client)
                self.tick('foreground_active', dry=True)
                row = self.tick('foreground_active')
                self.assertEqual(row['resume_when'], 'foreground_clear')
                self.assertTrue(row['next_due_at'])
                self.assertIsNone(row['retry_at'])
                self.assertEqual(scheduler.status(self.target)['reason'], 'foreground_active')
                self.assertNotIn('shared', json.dumps(row))
                self.f.wake.assert_not_called()
                with learning.connection(cfg) as db:
                    timing.discard(db, (client, 'session', 'active'))
                self.tick('started')
                self.f.wake.assert_called_once_with(self.target, scheduler=True)
                self.f.wake.reset_mock()

    def test_known_independent_provider_and_replay_do_not_block(self):
        self.start(self.source, provider='different')
        self.start(self.source, turn='history', live=False)
        self.tick('started')
        self.assertFalse(scheduler.defer_worker(self.target))

    def test_preflight_hold_is_not_a_completed_worker_or_a_successful_retry(self):
        self.start(self.source)
        with scheduler.registry.edit() as records:
            row = records[scheduler.registry.key(scheduler.registry.scope(self.target))]
            row.update(last_worker_result='retryable_error', consecutive_failures=2)
        import os
        from scripts import learning_worker

        with learning.private_worker_file(self.target['state'] / 'worker.lock') as lock, \
                patch('scripts.learning_home.dispatch'), patch('scripts.learning_experience_publish.recover_interrupted'):
            result = learning_worker.work(self.target, lock_fd=os.dup(lock.fileno()))
        self.assertEqual(result['status'], 'not_due')
        self.assertEqual(scheduler.status(self.target)['reason'], 'foreground_active')
        # A concurrent pass can publish its own reason before the child reports.
        with scheduler.registry.edit() as records:
            records[scheduler.registry.key(scheduler.registry.scope(self.target))]['reason'] = 'idle_wait'
        scheduler.record_worker(self.target, result)
        row = scheduler.registry.read()[scheduler.registry.key(scheduler.registry.scope(self.target))]
        self.assertEqual(row.get('reason'), 'idle_wait')
        self.assertEqual(row.get('last_worker_result'), 'retryable_error')
        self.assertEqual(row.get('consecutive_failures'), 2)
        self.assertIsNone(row.get('last_completed_at'))

    def test_child_rechecks_on_native_or_timer_wake(self):
        self.tick('started')
        self.start(self.source)
        self.assertTrue(scheduler.defer_worker(self.target))
        with learning.connection(self.target) as db:
            self.assertTrue(scheduler.preflight_deferred(db, self.target))
            self.assertEqual(tuple(db.execute('SELECT id,status FROM after_turn_queue').fetchone()), (1, 'pending'))
        self.assertEqual(scheduler.status(self.target)['reason'], 'foreground_active')

    def test_withdrawn_worker_stops_before_reading_idle_or_retry_state(self):
        key = self.target['root'], None
        self.f.configs.pop(key)
        before = scheduler.registry.read()
        with (learning.connection(self.target) as db,
              patch.object(scheduler, '_idle_activity', side_effect=AssertionError('idle read')),
              patch.object(scheduler, '_login_retry_at', side_effect=AssertionError('retry read'))):
            self.assertTrue(scheduler.defer_worker(self.target))
            self.assertTrue(scheduler.preflight_deferred(db, self.target))
            self.assertTrue(scheduler.preflight_deferred(db, self.target, routed=True))
            self.assertEqual(tuple(db.execute('SELECT id,status FROM after_turn_queue').fetchone()), (1, 'pending'))
        self.assertEqual(scheduler.registry.read(), before)
        self.f.configs[key] = self.target
        self.assertFalse(scheduler.defer_worker(self.target))
        with learning.connection(self.target) as db:
            self.assertFalse(scheduler.preflight_deferred(db, self.target))

    def test_scheduled_child_stops_if_approval_changes_during_preflight(self):
        key = self.target['root'], None
        read_idle = scheduler._idle_activity

        def withdraw(*args):
            activity = read_idle(*args)
            self.f.configs.pop(key)
            return activity

        with (patch.object(scheduler, '_idle_activity', side_effect=withdraw),
              patch.object(scheduler, '_login_retry_at', side_effect=AssertionError('retry after withdrawal'))):
            self.assertTrue(scheduler.defer_worker(self.target))
        self.assertNotEqual(scheduler.status(self.target)['reason'], 'foreground_active')

    def test_withdrawal_during_retry_scan_cannot_start_a_native_wake(self):
        def withdraw(*args):
            self.f.configs.pop((self.target['root'], None))
            return 0

        with (learning.connection(self.target) as db,
              patch.object(scheduler, '_login_retry_at', side_effect=withdraw)):
            self.assertTrue(scheduler.preflight_deferred(db, self.target))

    def test_tick_stops_between_retry_and_queue_inspection(self):
        import sqlite3

        key = self.target['root'], None
        read_retry = scheduler._login_retry_at
        connect = sqlite3.connect

        def watch(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if str(path).startswith((self.target['state'] / 'journal.sqlite').as_uri()) or path == ':memory:':
                db.set_trace_callback(lambda sql: reads.append(sql) if key not in self.f.configs else None)
            return db

        def withdraw(db, config):
            retry = read_retry(db, config)
            if config is self.target:
                self.f.configs.pop(key)
            return retry

        for dry in (False, True):
            self.f.configs[key] = self.target
            reads = []
            with (self.subTest(dry=dry), patch.object(scheduler, '_login_retry_at', side_effect=withdraw),
                  patch.object(sqlite3, 'connect', side_effect=watch)):
                self.tick('policy_unavailable_or_disabled', dry=dry)
                self.assertNotIn(key, self.f.configs)
                self.assertEqual([], [sql for sql in reads if 'SELECT' in sql.upper()])
                self.f.wake.assert_not_called()

    def test_tick_rechecks_after_capacity_decision(self):
        key = self.target['root'], None

        def withdraw(*args):
            self.f.configs.pop(key)
            return True

        for dry in (False, True):
            self.f.configs[key] = self.target
            with self.subTest(dry=dry), patch.object(scheduler.learning_capacity, 'available', side_effect=withdraw):
                self.tick('policy_unavailable_or_disabled', dry=dry)
                self.assertNotIn(key, self.f.configs)
                self.f.wake.assert_not_called()

    def test_tick_stops_if_enrollment_changes_while_checking_due_work(self):
        import sqlite3

        key = self.target['root'], None
        record = scheduler.registry.scope(self.target)
        uri = (self.target['state'] / 'journal.sqlite').as_uri()
        connect = sqlite3.connect

        def watch(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if str(path).startswith(uri):
                db.set_trace_callback(trace)
            return db

        def trace(sql):
            if key not in self.f.configs:
                reads.append(sql.split()[0])
            elif "name='after_turn_queue'" in sql:
                self.f.configs.pop(key)

        with patch.object(sqlite3, 'connect', side_effect=watch):
            reads = []
            self.tick('policy_unavailable_or_disabled')
        self.assertNotIn(key, self.f.configs)
        self.assertNotIn('SELECT', reads)
        self.f.wake.assert_not_called()

        def withdraw(*args):
            self.f.configs.pop(key)
            return None

        for dry in (False, True):
            self.f.configs[key] = self.target
            with (self.subTest(dry=dry),
                  patch.object(scheduler, '_dispatch_budget_at', side_effect=withdraw),
                  patch.object(scheduler, 'ready', wraps=scheduler.ready) as ready):
                report = scheduler._tick({scheduler.registry.key(record): record}, dry_run=dry)
                self.assertEqual('policy_unavailable_or_disabled', report[0]['reason'])
                self.assertNotIn(key, self.f.configs)
                ready.assert_not_called()
                self.f.wake.assert_not_called()

    def test_withdrawal_after_live_read_skips_history_and_scheduled_wake(self):
        key = self.target['root'], None
        own = scheduler.registry.scope(self.target)
        records = {scheduler.registry.key(own): own}
        signals = scheduler.learning_capacity_signals.Signals()
        original = scheduler.priority.live

        def withdraw(*args, **kwargs):
            hints = original(*args, **kwargs)
            if kwargs['record']['state'] == own['state']:
                self.f.configs.pop(key)
            return hints

        with (patch.object(scheduler.priority, 'live', side_effect=withdraw),
              patch.object(signals, 'observe', side_effect=AssertionError('history after withdrawal'))):
            scheduler.priority.foreground(records=records, current=self.target, signals=signals)
            self.assertNotIn(key, self.f.configs)
            self.f.configs[key] = self.target
            self.assertTrue(scheduler.defer_worker(self.target))
            self.assertNotIn(key, self.f.configs)

    def test_withdrawal_while_opening_journal_stops_live_and_idle_reads(self):
        import sqlite3

        self.start(self.target)
        key = self.target['root'], None
        own = scheduler.registry.scope(self.target)
        records = {scheduler.registry.key(own): own}
        connect = sqlite3.connect

        def withdraw(*args, **kwargs):
            db = connect(*args, **kwargs)
            self.f.configs.pop(key)
            return db

        for dry in (False, True):
            self.f.configs[key] = self.target
            with (self.subTest(dry=dry), patch.object(sqlite3, 'connect', side_effect=withdraw),
                  patch.object(scheduler.priority, 'live', side_effect=AssertionError('live read'))):
                self.assertEqual(set(), scheduler.priority.foreground(
                    records=records, current=self.target, dry_run=dry))
        self.f.configs[key] = self.target
        with (patch.object(sqlite3, 'connect', side_effect=withdraw),
              patch.object(scheduler, '_idle_activity', side_effect=AssertionError('idle read'))):
            self.assertTrue(scheduler.defer_worker(self.target))

    def test_worker_and_tick_recheck_each_scope_at_live_and_history_reads(self):
        import sqlite3
        from scripts import learning_dispatch

        key = self.target['root'], None
        uri = (self.target['state'] / 'journal.sqlite').as_uri()
        connect = sqlite3.connect
        original = scheduler.priority.live
        signals = scheduler.learning_capacity_signals.Signals
        reads = []

        def withdraw_on_open(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if str(path).startswith(uri):
                self.f.configs.pop(key, None)
            return db

        def withdraw_on_read(db, **kwargs):
            hints = original(db, **kwargs)
            if kwargs['record']['state'] == str(self.target['state']):
                reads.append('live')
                self.f.configs.pop(key, None)
            return hints

        def history(db):
            if db.execute('PRAGMA database_list').fetchone()[2] == str(self.target['state'] / 'journal.sqlite'):
                reads.append('history')

        with learning.connection(self.target) as db:
            worker = learning_dispatch.Worker(self.target, db)
            for path in ('worker', 'tick', 'preview'):
                for when in ('opening', 'reading'):
                    self.f.configs[key] = self.target
                    reads.clear()
                    opening = withdraw_on_open if when == 'opening' else connect
                    with (self.subTest(path=path, when=when),
                          patch.object(sqlite3, 'connect', side_effect=opening),
                          patch.object(scheduler.priority, 'live', side_effect=withdraw_on_read),
                          patch.object(signals, 'observe', side_effect=history)):
                        if path == 'worker':
                            worker.demand(None)
                        else:
                            scheduler._demand(records=scheduler.registry.read(), dry_run=path == 'preview')
                        self.assertNotIn(key, self.f.configs)
                        self.assertEqual([] if when == 'opening' else ['live'], reads)

    def test_withdrawn_peer_does_not_block_after_open_or_live(self):
        import sqlite3

        key = self.source['root'], None
        self.start(self.source)
        uri = (self.source['state'] / 'journal.sqlite').as_uri()
        connect = sqlite3.connect
        live = scheduler.priority.live

        def blocked(path, *args, **kwargs):
            if str(path).startswith(uri):
                self.f.configs.pop(key)
                raise sqlite3.OperationalError('database is locked')
            return connect(path, *args, **kwargs)

        def withdraw(db, **kwargs):
            hints = live(db, **kwargs)
            if kwargs['record']['state'] == str(self.source['state']):
                self.assertTrue(hints)
                self.f.configs.pop(key)
            return hints

        for when in ('blocked', 'live'):
            self.f.configs[key] = self.source
            with (self.subTest(when=when),
                  patch.object(sqlite3, 'connect', side_effect=blocked if when == 'blocked' else connect),
                  patch.object(scheduler.priority, 'live', side_effect=withdraw)):
                self.assertFalse(scheduler.defer_worker(self.target))
                self.assertNotIn(key, self.f.configs)

    def test_preview_does_not_copy_withdrawn_journal(self):
        import sqlite3

        key = self.target['root'], None
        uri = (self.target['state'] / 'journal.sqlite').as_uri()
        connect = sqlite3.connect
        backups = []

        class Preview(sqlite3.Connection):
            def backup(self, *args, **kwargs):
                backups.append(True)
                return super().backup(*args, **kwargs)

        def withdraw(path, *args, **kwargs):
            if str(path).startswith(uri):
                db = connect(path, *args, factory=Preview, **kwargs)
                self.f.configs.pop(key)
                return db
            return connect(path, *args, **kwargs)

        with patch.object(sqlite3, 'connect', side_effect=withdraw):
            self.tick('policy_unavailable_or_disabled', dry=True)
        self.assertNotIn(key, self.f.configs)
        self.assertEqual([], backups)

    def test_recheck_after_obtaining_the_worker_lock(self):
        key = self.target['root'], None
        opening = learning.private_worker_file

        def withdraw(path):
            stream = opening(path)
            if path.name == 'worker.log':
                self.f.configs.pop(key)
            return stream

        for launch in ('scheduled', 'native', 'idle'):
            self.f.configs[key] = self.target

            def start():
                if launch == 'idle':
                    return scheduler._start_idle_timer(self.target)
                return self.real_wake(self.target, scheduler=launch == 'scheduled')

            with (self.subTest(launch=launch),
                  patch.object(learning, 'private_worker_file', side_effect=withdraw),
                  patch.object(learning.subprocess, 'Popen') as spawn):
                start()
                self.assertNotIn(key, self.f.configs)
                spawn.assert_not_called()
                self.f.configs[key] = self.target
                with patch.object(learning, 'private_worker_file', side_effect=opening):
                    start()
                spawn.assert_called_once()

    def test_idle_timer_handles_withdrawal_during_queue_scan(self):
        import os

        def withdraw(*args):
            self.f.configs.pop((self.target['root'], None), None)
            return None

        with (learning.private_worker_file(self.target['state'] / 'timer.lock') as lock,
              patch.object(scheduler, '_dispatch_budget_at', side_effect=withdraw),
              patch.object(scheduler, '_standard_timer_allowed', side_effect=[True, False]),
              patch.object(scheduler, '_wait_for_idle', return_value=True)):
            scheduler.serve(self.target['root'], None, os.dup(lock.fileno()))
        self.assertNotIn((self.target['root'], None), self.f.configs)
        self.f.wake.assert_not_called()

    def test_preview_rechecks_after_inspecting_worker_lock(self):
        def withdraw(path):
            if path == self.target['state'] / 'worker.lock':
                self.f.configs.pop((self.target['root'], None))
            return False

        with patch.object(scheduler, '_held', side_effect=withdraw):
            self.tick('policy_unavailable_or_disabled', dry=True)
        self.assertNotIn((self.target['root'], None), self.f.configs)
        self.f.wake.assert_not_called()

    def test_withdrawal_before_idle_or_retry_data_stops_inspection(self):
        import sqlite3
        from scripts import learning_batch

        key = self.target['root'], None
        self.target['automation']['scheduler']['retry_transient_errors'] = True
        with learning.connection(self.target) as db:
            learning_batch._ensure_schema(db)

        def trace(sql):
            if key not in self.f.configs and sql.startswith('SELECT'):
                reads.append(sql)
            elif "name='" + table + "'" in sql:
                self.f.configs.pop(key)

        connect = sqlite3.connect

        def watch(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            db.set_trace_callback(trace)
            return db

        for table, native in [('messages', False), ('learning_batches', False), ('learning_batches', True)]:
            self.f.configs[key] = self.target
            reads = []
            with self.subTest(table=table, native=native):
                if native:
                    with learning.connection(self.target) as db:
                        db.set_trace_callback(trace)
                        self.assertTrue(scheduler.preflight_deferred(db, self.target))
                else:
                    with patch.object(sqlite3, 'connect', side_effect=watch):
                        self.assertTrue(scheduler.defer_worker(self.target))
                self.assertNotIn(key, self.f.configs)
                self.assertEqual([], reads)

    def test_withdrawal_between_timing_schema_and_receipts(self):
        import sqlite3

        self.start(self.target)
        key = self.target['root'], None
        record = scheduler.registry.scope(self.target)
        records = {scheduler.registry.key(record): record}
        connect = sqlite3.connect

        def watch(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            db.set_trace_callback(trace)
            return db

        def trace(sql):
            if key not in self.f.configs:
                if sql.startswith('SELECT') and 'LIMIT 0' not in sql:
                    reads.append(sql)
            elif boundary in sql:
                self.f.configs.pop(key)

        for boundary in ('FROM request_schema', 'FROM request_starts s,request_queue'):
            self.f.configs[key] = self.target
            reads = []
            with self.subTest(boundary=boundary), patch.object(sqlite3, 'connect', side_effect=watch):
                active, _ = scheduler._demand(records=records)
                self.assertNotIn(key, self.f.configs)
                self.assertEqual([], reads)
                self.assertFalse(active)

    def test_tick_does_not_inspect_or_start_a_withdrawn_worker(self):
        import sqlite3

        key = self.target['root'], None
        uri = (self.target['state'] / 'journal.sqlite').as_uri()
        connect = sqlite3.connect
        original = scheduler._demand

        def withdraw_on_open(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if str(path).startswith(uri):
                self.f.configs.pop(key, None)
            return db

        def withdraw_after_demand(**kwargs):
            result = original(**kwargs)
            self.f.configs.pop(key, None)
            return result

        for dry in (False, True):
            for when in ('opening', 'after_demand'):
                self.f.configs[key] = self.target
                opening = withdraw_on_open if when == 'opening' else connect
                with (self.subTest(dry=dry, when=when),
                      patch.object(sqlite3, 'connect', side_effect=opening),
                      patch.object(scheduler, '_demand', side_effect=withdraw_after_demand),
                      patch.object(scheduler, '_idle_activity', wraps=scheduler._idle_activity) as idle):
                    self.tick('policy_unavailable_or_disabled', dry=dry)
                    self.assertNotIn(key, self.f.configs)
                    if when == 'opening':
                        self.assertFalse(any(c.args[1] is self.target for c in idle.call_args_list))
                    self.f.wake.assert_not_called()

    def test_live_only_checks_revalidate_capture_and_keep_approved_peers(self):
        priority = scheduler.priority
        self.start(self.target)
        self.start(self.source, provider='other')
        self.f.configs[self.target['root'], None] = {**self.target, 'learning_permissions': {'capture': False}}
        before = scheduler.registry.read()
        for dry in (False, True):
            with self.subTest(dry=dry), patch.object(priority, 'live', wraps=priority.live) as live:
                active = priority.foreground(current=self.target, dry_run=dry)
                self.assertEqual({priority.resource('opencode', 'other/demo')}, active)
                live.assert_called_once()
                self.assertEqual(str(self.source['state']), live.call_args.kwargs['record']['state'])
        self.assertEqual(scheduler.registry.read(), before)

    def test_withdrawal_stops_native_wake_before_scheduler_registration(self):
        self.f.configs.pop((self.target['root'], None))
        with scheduler.registry.edit() as records:
            del records[scheduler.registry.key(scheduler.registry.scope(self.target))]
        with learning.connection(self.target) as db:
            self.assertTrue(scheduler.preflight_deferred(db, self.target))
            self.assertTrue(scheduler.preflight_deferred(db, self.target, routed=True))
        self.assertFalse(scheduler.status(self.target)['registered'])

    def test_explicit_skill_and_periodic_routes_cannot_bypass_a_shared_provider(self):
        self.start(self.source, provider='dedicated')
        self.tick('started')
        self.f.wake.reset_mock()
        for section in (
                {'harnesses': {'opencode': {'model': 'dedicated/small'}}},
                {'harnesses': {'opencode': {'model': 'shared/demo', 'judge_model': 'dedicated/judge'}}},
                {'harnesses': {'hermes': {'model': 'shared:demo', 'optimizer_model': 'dedicated:review'}}},
                {'optimizer': {'harness': 'hermes', 'model': 'dedicated:other'}}):
            with self.subTest(settings=section):
                self.target['skills'] = {'formatter': section}
                self.tick('foreground_active')
                self.target['skills'] = {}
                self.target['automation']['periodic_review'] = section
                self.tick('foreground_active')
                self.target['automation'].pop('periodic_review')
        self.f.wake.assert_not_called()

    def test_expired_lost_stop_previous_boot_and_deleted_messages(self):
        seq = self.start(self.source, provider=None)
        self.tick('foreground_active')
        self.advance(86400)
        self.tick('started')
        self.start(self.source, turn='other')
        self.boot.return_value = '2' * 64
        self.tick('started')
        self.boot.return_value = None
        self.tick('started')
        self.boot.return_value = '2' * 64
        self.start(self.source, turn='fresh')
        self.tick('foreground_active')
        with learning.connection(self.source) as db:
            db.execute("DELETE FROM messages WHERE seq>=?", (seq,))
            self.assertFalse(db.execute('SELECT 1 FROM request_starts').fetchone())
        self.tick('started')

    def test_unknown_clock_and_route_are_bounded(self):
        self.boot.return_value = None
        self.start(self.source, provider='not a provider')
        self.tick('foreground_active')
        self.advance(86400)
        self.tick('started')

    def test_opt_out_and_unregistered_scopes_do_not_supply_signals(self):
        other = self.scope('private', register=False)
        self.start(other)
        self.start(self.source)
        self.source['learning_permissions'] = {'capture': False}
        self.tick('started')
        self.source['learning_permissions'] = {'background': False}
        self.tick('started')
        self.source.pop('learning_permissions')
        self.tick('foreground_active')

    def test_one_terminal_cannot_clear_a_different_live_prompt(self):
        self.start(self.source, turn='one')
        self.start(self.source, turn='two')
        for turn, reason in [('two', 'foreground_active'), ('one', 'started')]:
            with learning.connection(self.source) as db:
                timing.discard(db, ('opencode', 'session', turn))
            self.tick(reason)

    def test_worker_limit_is_shared_only_by_potentially_competing_routes(self):
        separate = self.scope('idle', queued=True)
        separate['automation']['harnesses'] = {'hermes': {'model': 'different:other'}}
        same = self.scope('same', queued=True)
        same['automation']['harnesses'] = {'hermes': {'model': 'shared:other'}}
        for cfg in (separate, same):
            scheduler.start(cfg)
        self.advance(61)
        reports = scheduler.tick()['scopes']
        by_root = {r['root']: r['reason'] for r in reports}
        self.assertEqual(by_root[str(separate['root'])], 'started')
        self.assertEqual(by_root[str(self.target['root'])], 'started')
        self.assertEqual(by_root[str(same['root'])], 'tick_capacity')

    def test_route_lifetime_and_upgrade_old_writer(self):
        from scripts import learning_priority as priority

        self.start(self.source, provider='shared')
        with learning.connection(self.source) as db:
            line, = db.execute('SELECT resource FROM request_routes').fetchone()
            self.assertEqual(line, timing._tag('provider', 'shared'))
            self.assertNotIn('shared', line)
            db.execute('DROP TRIGGER timing_route_removed')
            db.execute('DROP TABLE request_routes')
            self.assertEqual(priority.live(db), {None})
        self.tick('foreground_active')
        with learning.connection(self.source) as db:
            self.assertTrue(timing.active(db))
            self.assertEqual(priority.live(db), {None})
            timing.discard(db, ('opencode', 'session', 'active'))
        self.start(self.source, turn='new')
        with learning.connection(self.source) as db:
            self.assertEqual(priority.live(db), {line})
            db.execute('DELETE FROM messages')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM request_routes').fetchone()[0], 0)
        self.tick('started')

    def test_no_replay_extends_a_live_hint(self):
        seq = self.start(self.source)
        with learning.connection(self.source) as db:
            original = tuple(db.execute('SELECT * FROM request_routes').fetchone())
            self.advance(61)
            timing.begin(db, seq, {'live': True, 'provider': 'other'})
            self.assertEqual(tuple(db.execute('SELECT * FROM request_routes').fetchone()), original)
        self.tick('foreground_active')

    def test_late_hermes_route_is_bound_to_an_existing_authorized_prompt(self):
        from scripts import learning_priority as priority

        cfg = self.scope('hermes-project', profile=True)
        self.start(cfg, 'hermes', None)
        self.tick('foreground_active')
        event = dict(event='request_route', harness='hermes', project=str(cfg['root']),
                     session='session', turn='active', provider='independent')
        with patch.object(learning, 'config_for', return_value=cfg):
            def route(**changes):
                return priority.observe_route({**event, **changes}, cfg['task_profile'])

            self.assertFalse(route(turn='stale'))
            self.assertFalse(route(session='other'))
            self.assertFalse(route(harness='opencode'))
            self.assertFalse(route(extra='unexpected'))
            self.assertFalse(route(project=str(self.target['root'])))
            with patch('scripts.learning_profile.profile_context', return_value=None):
                self.assertFalse(route())
            cfg['learning_permissions'] = {'capture': False}
            self.assertFalse(route())
            cfg.pop('learning_permissions')
            self.assertTrue(route())
            self.tick('started')
            with learning.connection(cfg) as db:
                self.assertEqual(db.execute('SELECT resource FROM request_routes').fetchone()[0],
                                 timing._tag('provider', 'independent'))
                timing.discard(db, ('hermes', 'session', 'active'))
            self.assertFalse(route(provider='shared'))
            with learning.connection(cfg) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM request_starts').fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE harness='hermes'").fetchone()[0], 1)

    def test_pre_upgrade_prompt_without_a_boot_has_a_bounded_first_observation(self):
        self.boot.return_value = None
        self.start(self.source)
        with learning.connection(self.source) as db:
            db.execute('DROP TRIGGER timing_route_removed')
            db.execute('DROP TABLE request_routes')
        before = scheduler.registry.read()
        self.tick('foreground_active', dry=True)
        self.assertEqual(scheduler.registry.read(), before)
        self.tick('foreground_active')
        self.advance(600)
        self.tick('foreground_active')
        # A normal capture in the same journal must not extend the old start.
        self.start(self.source, turn='separate', live=False)
        self.advance(86400)
        self.tick('started')

    def test_expired_v1_prompt_cannot_regain_time_if_boot_visibility_changes(self):
        self.start(self.source)
        with learning.connection(self.source) as db:
            db.execute('DELETE FROM request_routes')
        self.boot.return_value = None
        self.tick('foreground_active')
        self.advance(6 * 3600 + 1)
        self.tick('started')
        self.boot.return_value = '1' * 64
        self.tick('started')
        self.boot.return_value = None
        self.tick('started')

    def test_dry_read_cannot_write_shm_if_rollback_changes_to_wal_during_open(self):
        import sqlite3
        from contextlib import closing

        self.start(self.source)
        path = self.source['state'] / 'journal.sqlite'
        shm = path.with_name(path.name + '-shm')
        connect = sqlite3.connect
        observed = []
        with closing(connect(path)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=DELETE').fetchone()[0], 'delete')

            def switch(database, **kwargs):
                if str(database).startswith(path.as_uri()) and not observed:
                    self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
                    writer.execute('UPDATE request_routes SET resource=NULL')
                    writer.commit()
                    observed.append(shm.read_bytes())
                return connect(database, **kwargs)

            with patch.object(sqlite3, 'connect', switch):
                with self.assertRaises(scheduler.WalSnapshotUnavailable):
                    with scheduler._snapshot(path, read_only=True) as db:
                        db.execute('SELECT resource FROM request_routes').fetchall()
            self.assertEqual(observed, [shm.read_bytes()])

    def test_an_overlapping_legacy_prompt_never_extends_an_older_lost_stop(self):
        self.boot.return_value = None

        def old(turn):
            seq = self.start(self.source, turn=turn)
            with learning.connection(self.source) as db:
                db.execute("DELETE FROM request_routes WHERE seq=?", (seq,))
            self.tick('foreground_active')

        old('lost')
        self.advance(5 * 3600)
        old('recent')
        self.advance(3601)
        self.tick('foreground_active')
        with learning.connection(self.source) as db:
            timing.discard(db, ('opencode', 'session', 'recent'))
        self.tick('started')

    def test_unlinked_rollback_sidecar_is_rechecked_and_replacements_stay_protected(self):
        from pathlib import Path
        from types import SimpleNamespace
        from scripts.learning_profile import profile_context

        cfg = self.scope('profile-race', profile=True)
        sidecar = cfg['state'] / 'journal.sqlite-journal'
        original = Path.lstat

        def verify(reader):
            stale = True

            def unlinked(path):
                nonlocal stale
                if path == sidecar and stale:
                    stale = False
                    return SimpleNamespace(st_nlink=0, st_mode=0o100600, st_uid=cfg['state'].stat().st_uid)
                return original(path)

            with patch.object(Path, 'lstat', unlinked):
                return reader()

        def project():
            return scheduler._journal(cfg['state'])

        def profile():
            return profile_context(cfg['root'], cfg['task_profile'])

        self.assertEqual(verify(project), cfg['state'] / 'journal.sqlite')
        self.assertEqual(verify(profile)['state'], cfg['state'])
        sidecar.symlink_to(cfg['state'] / 'journal.sqlite')
        with self.assertRaises(ValueError):
            verify(project)
        self.assertIsNone(verify(profile))

    def test_partial_completed_metrics_do_not_hide_an_open_v1_start(self):
        self.start(self.source)
        path = self.source['state'] / 'journal.sqlite'
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(path)) as db:
            db.execute('DROP TABLE request_inputs')
            self.tick('foreground_active')
            db.execute('UPDATE request_schema SET version=999')
            db.commit()
            self.tick('started')

    def test_automatic_wake_still_checks_peers_while_registration_is_pending(self):
        self.start(self.source)
        with scheduler.registry.edit() as records:
            del records[scheduler.registry.key(scheduler.registry.scope(self.target))]
        with learning.connection(self.target) as db:
            self.assertTrue(scheduler.preflight_deferred(db, self.target))
            self.assertEqual(tuple(db.execute('SELECT id,status FROM after_turn_queue').fetchone()), (1, 'pending'))
        with learning.connection(self.source) as db:
            timing.discard(db, ('opencode', 'session', 'active'))
        with learning.connection(self.target) as db:
            self.assertFalse(scheduler.preflight_deferred(db, self.target))
            with patch.object(scheduler.registry, 'read', side_effect=ValueError('bad registry')):
                self.assertTrue(scheduler.preflight_deferred(db, self.target))

    def test_unavailable_peer_holds_preview_timer_and_worker_until_readable_and_clear(self):
        self.start(self.source)
        journal = scheduler._journal

        def unavailable(state):
            if state == self.source['state']:
                raise PermissionError('temporary read failure')
            return journal(state)

        with patch.object(scheduler, '_journal', side_effect=unavailable):
            self.tick('foreground_unavailable', dry=True)
            row = self.tick('foreground_unavailable')
            self.assertEqual('foreground_check_available', row['resume_when'])
            self.assertTrue(row['next_due_at'])
            self.assertIsNone(row['retry_at'])
            with learning.connection(self.target) as db:
                self.assertTrue(scheduler.preflight_deferred(db, self.target))
            self.assertTrue(scheduler.defer_worker(self.target))
            self.assertEqual('foreground_unavailable', scheduler.status(self.target)['reason'])
        self.tick('foreground_active')
        self.f.wake.assert_not_called()
        with learning.connection(self.source) as db:
            timing.discard(db, ('opencode', 'session', 'active'))
        self.tick('started')
        self.f.wake.assert_called_once_with(self.target, scheduler=True)

    def test_registered_peer_temporarily_unreachable_during_path_validation(self):
        import errno
        import os

        self.start(self.source)
        realpath = os.path.realpath

        def fail(path, *args, **kwargs):
            if kwargs.get('strict') and os.fspath(path) == str(self.source['root']):
                raise OSError(code, 'path lookup', str(path))
            return realpath(path, *args, **kwargs)

        for code in (errno.EIO, errno.EACCES, errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            with self.subTest(code=code), patch.object(os.path, 'realpath', fail):
                reason = 'foreground_unavailable' if code in (errno.EIO, errno.EACCES) else 'would_start'
                self.tick(reason, dry=True)
        self.tick('foreground_active')
        self.f.wake.assert_not_called()

    def test_stale_peer_cannot_hold_an_unrelated_worker(self):
        self.start(self.source)
        journal = self.source['state'] / 'journal.sqlite'
        original = journal.with_suffix('.offline')
        journal.rename(original)
        self.tick('would_start', dry=True)
        self.assertFalse(journal.exists())
        journal.symlink_to(original)
        self.tick('would_start', dry=True)
        journal.unlink()
        journal.write_bytes(b'not a SQLite journal')
        self.tick('would_start', dry=True)
        original.replace(journal)
        self.tick('foreground_active', dry=True)
        self.source['learning_permissions'] = {'capture': False}
        self.tick('would_start', dry=True)

    def test_transient_error_during_schema_check_is_not_the_absence_of_competing_work(self):
        import sqlite3

        self.start(self.source)
        connect = sqlite3.connect
        route = (self.source['state'] / 'journal.sqlite').as_uri() + '?mode=ro'

        class Unavailable(sqlite3.Connection):
            def execute(self, query, *args, **kwargs):
                if 'FROM request_schema' in query:
                    if code == sqlite3.SQLITE_IOERR_READ:
                        # SQLite can abort the transaction and discard its savepoints.
                        self.rollback()
                    error = sqlite3.OperationalError('read failed')
                    error.sqlite_errorcode = code
                    raise error
                return super().execute(query, *args, **kwargs)

        def concurrent(path, *args, **kwargs):
            if str(path).startswith(route):
                kwargs['factory'] = Unavailable
            return connect(path, *args, **kwargs)

        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR_READ,
                     sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_AUTH):
            self.f.wake.reset_mock()
            with self.subTest(code=code), patch.object(sqlite3, 'connect', concurrent):
                self.tick('foreground_unavailable')
                self.f.wake.assert_not_called()
        self.tick('foreground_active')

    def test_dry_run_does_not_change_live_wal_or_touch_user_content(self):
        import sqlite3
        from contextlib import closing

        path = self.source['state'] / 'journal.sqlite'
        with closing(sqlite3.connect(path)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            # Keep the older snapshot open so SQLite cannot checkpoint the new
            # start on the last writer close. A connection alone is insufficient.
            writer.execute('BEGIN')
            writer.execute('SELECT seq FROM messages LIMIT 1').fetchone()
            self.start(self.source)
            self.assertGreater(path.with_name(path.name + '-wal').stat().st_size, 32)

            def files():
                return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.f.home.rglob('*') if p.is_file()}

            before = files()
            row = self.tick('foreground_unavailable', dry=True)
            self.assertEqual(row['resume_when'], 'foreground_check_available')
            self.assertEqual(files(), before)
            self.tick('foreground_active')
            self.f.wake.assert_not_called()
