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
        self.batch = self.enterContext(patch.object(learning_batch, 'run_batch',
                                                    return_value={'status': 'not_due', 'items': []}))

    def enroll(self, scope='project', *, timer=True):
        root = self.home if scope == 'home' else self.base / ('project-' + str(timer))
        root.mkdir(exist_ok=True)
        policy = learning_automation.automatic_policy(scope, 'codex', 'offline')
        policy['automation'].update(scheduler={'enabled': timer}, periodic_review={'enabled': False},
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
