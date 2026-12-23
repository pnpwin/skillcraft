"""Exercise Home handoff with disposable enrollments and an offline runner."""
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_after_turn, learning_home, learning_worker, runtime
from scripts.utils import write_json


class HomeConsentTest(unittest.TestCase):
    rule = 'Correction: Always also include the original label.'

    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.home / 'work' / 'workspace'
        self.profile = self.home / 'profile'
        self.profile.mkdir(mode=0o700)
        self.skill = self.home / '.agents/skills/report-labels/SKILL.md'
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text('---\nname: report-labels\ndescription: Report labels consistently.\n---\nReport labels.\n')
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {learning.INTERNAL: '0'}))
        self.wakes = self.enterContext(patch.object(learning, 'wake'))
        self.calls = []
        self.enterContext(patch.object(runtime, '_run_once', side_effect=self.provider))
        self.enterContext(patch('scripts.learning_retries.time.sleep'))
        self.enroll()
        # Run the initial empty scheduled batch so later work uses the
        # after-turn queue and its independent attempt ledger.
        learning_worker.work(self.owner)
        self.wakes.reset_mock()

    def cli(self, *args):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(learning.main(list(args)), 0)
        return json.loads(output.getvalue())

    def enroll(self, *, project=True, home=True, capture=True, home_capture=True):
        for root, scope, background, intake in ((self.home, 'home', home, home_capture),
                                                (self.project, 'project', project, capture)):
            write_json(root / learning.CONFIG, {
                'schema_version': 1, 'selection': 'all', 'enabled': True, 'scope': scope,
                'automation': {'reflect': True, 'improve': True, 'auto_apply': False,
                               'ab_before_apply': False, 'harnesses': {'codex': {'model': 'gpt-test'}},
                               'permissions': {'capture': intake, 'background': background,
                                               'comparison': False, 'publication': False}},
            })
            self.cli('enable', str(root))
        self.cli('--hermes-home', str(self.profile), 'enable', str(self.project), '--auto-import')
        self.shared = learning.config_for(self.project)
        self.owner = learning.config_for(self.home)
        self.local = learning.config_for(self.project, hermes_home=self.profile)
        self.wakes.reset_mock()

    def provider(self, prompt, output, model, **kwargs):
        runtime.require_model_consent()
        self.calls.append(prompt)
        self.assertNotIn('private conversation', prompt)
        self.assertNotIn('private reply', prompt)
        self.assertIn('original label', prompt)
        write_json(output / 'response.txt', {
            'decision': 'skip', 'reason': 'Offline fixture', 'applies_when': '', 'rule': '',
            'matches': [], 'source_ids': [], 'name': '', 'skill_md': '', 'old_text': '', 'new_text': '',
        })
        return {'status': 'completed'}

    def unavailable(self, prompt, output, model, **kwargs):
        runtime.require_model_consent()
        self.calls.append(prompt)
        write_json(output / 'run.json', {'status': 'rate_limited'})
        return {'status': 'rate_limited'}

    def send(self, harness='hermes', *, text=None, session='session'):
        profile = self.profile if harness == 'hermes' else None
        config = self.local if profile else self.shared
        loaded = learning.source_inventory(config, hermes=profile is not None)
        for turn, prompt, entries, previous in (('read', 'A private conversation.', loaded, None),
                                                ('teach', text or self.rule, [], 'read')):
            learning.observe(self.project, harness, session, turn, 'user', prompt, [],
                             hermes_home=profile, target_turn=previous, defer_feedback=True)
            learning.observe(self.project, harness, session, turn, 'assistant', 'A private reply.', entries,
                             hermes_home=profile)

    def sync(self):
        return learning.import_hermes(self.project, self.profile, completed_session='session', automatic=True)

    def routes(self, config=None):
        with learning.connection(config or self.shared) as db:
            return learning_home.route_status(db)

    def count(self, config, table):
        with learning.connection(config) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return 0
            return db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]

    def home_counts(self):
        return (self.count(self.owner, 'observations'), self.count(self.owner, 'after_turn_queue'),
                sum(call.args[0]['root'] == self.home for call in self.wakes.call_args_list),
                self.count(self.owner, 'after_turn_attempts'), len(self.calls))

    def test_allowed_hermes_replay_delivers_one_minimal_lesson_and_runs_one_attempt(self):
        self.send()
        self.assertEqual(self.count(self.local, 'messages'), 4)
        self.assertEqual(len(self.routes(self.local)), 1)
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))
        for _ in range(3):
            self.sync()
        self.assertEqual(self.routes()[0]['status'], 'forwarded')
        self.assertEqual(self.home_counts(), (1, 1, 1, 0, 0))
        with learning.connection(self.owner) as db:
            row, = db.execute('SELECT * FROM observations').fetchall()
            self.assertEqual(row['excerpt'], self.rule)
            self.assertNotIn('private conversation', row['details'])
            self.assertNotIn('private reply', row['details'])
        for _ in range(2):
            learning_worker.work(self.owner)
        self.assertEqual(self.home_counts()[3:], (1, 1))

    def test_project_capture_denial_does_not_make_a_route(self):
        self.enroll(capture=False)
        self.send()
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(self.count(self.local, 'messages'), 0)
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

    def test_one_time_feedback_never_leaves_the_project(self):
        self.send(text='Correction: Fix this project report.')
        self.sync()
        self.assertEqual(self.routes()[0]['status'], 'needs_review')
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

    def test_project_background_denial_covers_ordinary_turn_import_and_direct_dispatch(self):
        self.enroll(project=False)
        self.send('codex', session='ordinary')
        self.assertEqual(self.count(self.shared, 'messages'), 4)
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))
        self.send()
        for _ in range(3):
            self.sync()
        self.assertEqual(self.count(self.local, 'messages'), 4)
        self.assertEqual(len(self.routes()), 2)
        learning_home.dispatch(self.shared)
        learning_worker.work(self.owner)
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))
        self.assertTrue(all('background' in (r['reason'] or '').lower() for r in self.routes()))

    def test_owner_background_denial_covers_ordinary_and_hermes_handoffs(self):
        self.enroll(home=False)
        self.send('opencode', session='ordinary')
        self.send()
        self.sync()
        self.assertEqual(self.count(self.local, 'messages'), 4)
        self.assertEqual(len(self.routes()), 2)
        with self.assertRaisesRegex(ValueError, 'Background'):
            learning_worker.work(self.owner)
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))
        self.assertTrue(all('background' in (r['reason'] or '').lower() for r in self.routes()))

    def test_revoked_auto_import_after_capture_cannot_forward(self):
        self.send()
        self.cli('--hermes-home', str(self.profile), 'enable', str(self.project))
        with self.assertRaisesRegex(ValueError, 'explicit enrollment'):
            self.sync()
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

    def test_profile_revocation_after_queueing_cannot_spend_an_attempt(self):
        self.send()
        self.sync()
        self.assertEqual(self.home_counts(), (1, 1, 1, 0, 0))
        (self.local['state'] / 'enabled').unlink()
        learning_worker.work(self.owner)
        self.assertEqual(self.home_counts()[3:], (0, 0))

    def test_revocation_at_runner_setup_is_checked_before_reserving_the_call(self):
        self.send()
        self.sync()
        original = learning_worker.approved_runner

        @contextmanager
        def revoke(*args, **kwargs):
            with original(*args, **kwargs):
                (self.local['state'] / 'enabled').unlink()
                yield

        with patch.object(learning_worker, 'approved_runner', revoke):
            learning_worker.work(self.owner)
        self.assertFalse((self.local['state'] / 'enabled').exists())
        self.assertEqual(self.home_counts()[3:], (0, 0))

    def test_profile_outbox_cannot_dispatch_before_automatic_import(self):
        self.send()
        learning_home.dispatch(self.local)
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))
        self.sync()
        self.assertEqual(self.home_counts(), (1, 1, 1, 0, 0))

    def test_home_capture_denial_preserves_only_the_approved_local_messages(self):
        self.enroll(home_capture=False)
        self.send()
        self.sync()
        self.assertEqual(self.count(self.local, 'messages'), 4)
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

    def test_a_legacy_pending_route_cannot_be_flushed_by_an_unrelated_hermes_sync(self):
        self.enroll(project=False)
        self.send('opencode', session='ordinary')
        with learning.connection(self.shared) as db:
            db.execute("UPDATE home_lesson_routes SET status='pending',rule=?,reason=NULL",
                       (self.rule.removeprefix('Correction: '),))
        self.send(text='Correction: Fix this project report.')
        self.sync()
        learning_home.dispatch(self.shared)
        self.assertEqual(self.count(self.local, 'messages'), 4)
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

    def test_profile_route_missing_its_own_enrollment_cannot_be_imported(self):
        self.send()
        with learning.connection(self.local) as db:
            db.execute("UPDATE home_lesson_routes SET target=json_remove(target,'$.profile')")
        self.sync()
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

    def test_second_dispatch_after_a_committed_delivery_cannot_downgrade_the_receipt(self):
        self.send()
        original = learning_home._forward

        def concurrent(*args, **kwargs):
            result = original(*args, **kwargs)
            (self.local['state'] / 'enabled').unlink()
            # Simulate another completed turn before the first dispatcher wakes Home.
            learning_home.dispatch(self.shared)
            return result

        with patch.object(learning_home, '_forward', concurrent):
            self.sync()
        self.assertEqual(self.routes()[0]['status'], 'forwarded')
        self.assertEqual(self.home_counts(), (1, 1, 0, 0, 0))

    def test_interruption_after_delivery_leaves_a_durable_receipt(self):
        self.send()
        original = learning_home._forward

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise InterruptedError('Dispatcher interrupted after delivery')

        with patch.object(learning_home, '_forward', interrupt):
            self.sync()
        (self.local['state'] / 'enabled').unlink()
        learning_home.dispatch(self.shared)
        self.assertEqual(self.home_counts(), (1, 1, 0, 0, 0))
        self.assertEqual(self.routes()[0]['status'], 'forwarded')

    def test_profile_pause_during_owner_version_check_prevents_commit(self):
        from scripts import utils

        self.send()
        original = learning_home._forward
        tree_hash = utils.tree_hash
        paused = []

        def pause(source, *args, **kwargs):
            version = tree_hash(source, *args, **kwargs)
            if not paused and Path(source) == self.skill.parent:
                (self.local['state'] / 'enabled').unlink()
                paused.append(True)
            return version

        def forward(*args, **kwargs):
            with patch.object(utils, 'tree_hash', pause):
                return original(*args, **kwargs)

        with patch.object(learning_home, '_forward', forward):
            self.sync()
        self.assertTrue(paused)
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

    def assert_receipt_change_blocks_launch(self, change):
        self.send()
        self.sync()
        connect = learning_home.sqlite3.connect
        journal = (self.shared['state'] / 'journal.sqlite').as_uri() + '?mode=ro'
        changed = []

        def read(statement):
            if not changed and 'FROM home_lesson_routes' in statement:
                change()
                changed.append(True)

        def observe_read(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if path == journal:
                db.set_trace_callback(read)
            return db

        def launch(*args, **kwargs):
            with patch.object(learning_home.sqlite3, 'connect', observe_read):
                return self.provider(*args, **kwargs)

        with patch.object(runtime, '_run_once', launch):
            learning_worker.work(self.owner)
        self.assertTrue(changed)
        self.assertEqual(self.home_counts()[3:], (0, 0))

    def test_paused_profile_while_reading_the_source_receipt_prevents_launch(self):
        self.assert_receipt_change_blocks_launch((self.local['state'] / 'enabled').unlink)

    def test_changed_version_while_reading_the_source_receipt_prevents_launch(self):
        self.assert_receipt_change_blocks_launch(lambda: self.skill.write_text(self.skill.read_text() + 'Revised.\n'))

    def test_interrupted_enqueue_rolls_back_both_journals(self):
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        with patch.object(learning_after_turn, 'enqueue_observations', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                learning_home.dispatch(self.shared)
        self.assertEqual(self.routes()[0]['status'], 'pending')
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))
        learning_home.dispatch(self.shared)
        self.assertEqual(self.routes()[0]['status'], 'forwarded')
        self.assertEqual(self.home_counts(), (1, 1, 1, 0, 0))

    def assert_worker_handoff_interrupted(self, withdrawn):
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        marker = withdrawn['state'] / 'enabled'
        saved = marker.with_name('withheld')
        connect = sqlite3.connect
        statements = []

        def during_open(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if path == self.owner['state'] / 'journal.sqlite':
                if marker.exists():
                    marker.rename(saved)
                db.set_trace_callback(lambda sql: statements.append(sql.split()[0]))
            return db

        def invoke():
            with learning.private_worker_file(self.shared['state'] / 'worker.lock') as lock:
                return learning_worker.work(self.shared, lock_fd=os.dup(lock.fileno()))

        self.wakes.reset_mock()
        with patch('scripts.learning_batch.run_batch', return_value={'status': 'not_due', 'items': []}) as batch:
            with patch.object(sqlite3, 'connect', during_open):
                result = invoke()
            saved.rename(marker)
            self.assertEqual([], statements)
            self.assertEqual('pending', self.routes()[0]['status'])
            self.assertEqual((0, 0, 0, 0, 0), self.home_counts())
            if withdrawn is self.shared:
                self.assertTrue(result['preflight_deferred'])
                batch.assert_not_called()
            else:
                batch.assert_called_once()
            invoke()
            self.assertEqual('forwarded', self.routes()[0]['status'])
            self.assertEqual((1, 1, 1, 0, 0), self.home_counts())

    def test_worker_checks_source_during_destination_open(self):
        self.assert_worker_handoff_interrupted(self.shared)

    def test_worker_keeps_local_work_if_destination_changes_during_open(self):
        self.assert_worker_handoff_interrupted(self.owner)

    def test_worker_checks_origin_profile_during_destination_open(self):
        self.assert_worker_handoff_interrupted(self.local)

    @contextmanager
    def withdraw_during_transfer(self, config, statement):
        marker = config['state'] / 'enabled'
        held = marker.with_name('withheld')
        connect = sqlite3.connect

        def withdraw(sql):
            if sql.startswith(statement) and marker.exists():
                marker.rename(held)

        def trace_owner(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if path == self.owner['state'] / 'journal.sqlite':
                db.set_trace_callback(withdraw)
            return db

        try:
            with patch.object(sqlite3, 'connect', trace_owner):
                yield
            self.assertTrue(held.exists())
        finally:
            if held.exists():
                held.rename(marker)

    def assert_recoverable_transfer(self):
        self.assertEqual('pending', self.routes()[0]['status'])
        self.assertEqual(0, self.count(self.owner, 'received_home_lessons'))
        self.assertEqual((0, 0, 0, 0, 0), self.home_counts())
        for _ in range(2):
            learning_home.dispatch(self.shared)
        self.assertEqual('forwarded', self.routes()[0]['status'])
        self.assertEqual(1, self.count(self.owner, 'received_home_lessons'))
        self.assertEqual((1, 1, 1, 0, 0), self.home_counts())
        for _ in range(2):
            learning_worker.work(self.owner)
        self.assertEqual((1, 1), self.home_counts()[3:])

    def assert_worker_transfer_revoked(self, config):
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        with (self.withdraw_during_transfer(config, 'UPDATE project_outbox.home_lesson_routes'),
              patch('scripts.learning_batch.run_batch', return_value={'status': 'not_due', 'items': []}) as batch,
              learning.private_worker_file(self.shared['state'] / 'worker.lock') as lock):
            report = learning_worker.work(self.shared, lock_fd=os.dup(lock.fileno()))
        if config is self.shared:
            self.assertTrue(report['preflight_deferred'])
            batch.assert_not_called()
        else:
            batch.assert_called_once()
        self.assert_recoverable_transfer()

    def test_worker_rolls_back_correction_when_source_is_withdrawn(self):
        self.assert_worker_transfer_revoked(self.shared)

    def test_worker_keeps_local_work_when_owner_is_withdrawn_during_transfer(self):
        self.assert_worker_transfer_revoked(self.owner)

    def test_worker_keeps_local_work_when_profile_is_withdrawn_during_transfer(self):
        self.assert_worker_transfer_revoked(self.local)

    def test_completed_turn_survives_source_withdrawal_during_delivery(self):
        with self.withdraw_during_transfer(self.shared, 'INSERT OR IGNORE INTO received_home_lessons'):
            self.send('codex')
        self.assertEqual(4, self.count(self.shared, 'messages'))
        self.assert_recoverable_transfer()

    def test_import_rechecks_profile_after_queue_insert(self):
        self.send()
        enqueue = learning_after_turn.enqueue_observations
        marker = self.local['state'] / 'enabled'
        original = marker.read_bytes()
        self.assertTrue(json.loads(original)['auto_import'])

        def interrupt(db, rows, **kwargs):
            value = enqueue(db, rows, **kwargs)
            if any(row['independent'].startswith('home:') for row in rows):
                self.assertEqual(1, db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0])
                write_json(marker, {**json.loads(original), 'auto_import': False})
            return value

        with patch.object(learning_after_turn, 'enqueue_observations', interrupt):
            self.sync()
        self.assertFalse(json.loads(marker.read_bytes())['auto_import'])
        marker.write_bytes(original)
        self.assert_recoverable_transfer()

    def test_interrupted_duplicate_preserves_the_original_delivery(self):
        self.send('opencode', session='first')
        first, = self.routes()
        statement = "UPDATE project_outbox.home_lesson_routes SET status='duplicate'"
        with self.withdraw_during_transfer(self.owner, statement):
            self.send('opencode', session='second')
        pending, original = self.routes()
        self.assertEqual(first, original)
        self.assertEqual('pending', pending['status'])
        learning_home.dispatch(self.shared)
        duplicate, original = self.routes()
        self.assertEqual('duplicate', duplicate['status'])
        self.assertEqual(first, original)
        with learning.connection(self.owner) as db:
            receipt, = db.execute('SELECT witness FROM received_home_lessons')
            self.assertEqual(first['witness'], receipt[0])
        self.assertEqual((1, 1, 1, 0, 0), self.home_counts())

    def test_correction_commit_rechecks_consent_after_a_reader_blocks_it(self):
        self.send()
        connect = sqlite3.connect
        marker = self.local['state'] / 'enabled'
        held = marker.with_name('withheld')
        with closing(connect(self.shared['state'] / 'journal.sqlite')) as reader:
            class Writer(sqlite3.Connection):
                def commit(self):
                    try:
                        super().commit()
                    except sqlite3.OperationalError as error:
                        if error.sqlite_errorcode == sqlite3.SQLITE_BUSY and reader.in_transaction:
                            marker.rename(held)
                            reader.rollback()
                        raise

            def open_journal(path, *args, **kwargs):
                if path == self.owner['state'] / 'journal.sqlite':
                    kwargs.update(factory=Writer, timeout=0.2)
                return connect(path, *args, **kwargs)

            enqueue = learning_after_turn.enqueue_observations

            def block(db, rows, **kwargs):
                result = enqueue(db, rows, **kwargs)
                if any(row['independent'].startswith('home:') for row in rows):
                    reader.execute('BEGIN')
                    reader.execute('SELECT witness FROM home_lesson_routes').fetchall()
                return result

            with (patch.object(sqlite3, 'connect', open_journal),
                  patch.object(learning_after_turn, 'enqueue_observations', block)):
                self.sync()
        self.assertTrue(held.exists())
        held.rename(marker)
        self.assert_recoverable_transfer()

    def test_interrupted_owner_transaction_can_resume_after_the_writer_lock(self):
        self.send()
        original = learning.connection
        paused = []

        def begin(statement):
            if not paused and statement.strip().upper().startswith('BEGIN'):
                (self.local['state'] / 'enabled').unlink()
                paused.append(True)

        @contextmanager
        def at_write(config, **kwargs):
            with original(config, **kwargs) as db:
                if config.get('root') == self.home:
                    db.set_trace_callback(begin)
                yield db

        with patch.object(learning, 'connection', at_write):
            self.sync()
        self.assertTrue(paused)
        self.cli('--hermes-home', str(self.profile), 'enable', str(self.project), '--auto-import')
        self.assert_recoverable_transfer()

    def test_owner_receipt_survives_revocation_between_commit_and_wake(self):
        self.send()
        original = learning_home._forward

        def pause(*args, **kwargs):
            result = original(*args, **kwargs)
            (self.local['state'] / 'enabled').unlink()
            return result

        with patch.object(learning_home, '_forward', pause):
            self.sync()
        route, = self.routes()
        self.assertEqual(route['status'], 'forwarded')
        self.assertIn('wake', route['reason'] or '')
        self.assertEqual(self.home_counts(), (1, 1, 0, 0, 0))
        with learning.connection(self.owner) as db:
            rows = db.execute('SELECT * FROM observations').fetchall()
        with self.assertRaisesRegex(ValueError, 'profile'):
            learning_home.validate_routes(self.owner, rows)
        self.cli('--hermes-home', str(self.profile), 'enable', str(self.project), '--auto-import')
        learning_home.validate_routes(self.owner, rows)
        learning_worker.work(self.owner)
        self.assertEqual(self.home_counts(), (1, 1, 0, 1, 1))

    def test_interrupted_profile_delivery_can_resume_after_opening_destination(self):
        self.send()
        original = learning_home._forward

        def revoke(*args, **kwargs):
            (self.local['state'] / 'enabled').unlink()
            return original(*args, **kwargs)

        with patch.object(learning_home, '_forward', revoke):
            self.sync()
        self.cli('--hermes-home', str(self.profile), 'enable', str(self.project), '--auto-import')
        self.assert_recoverable_transfer()

    def test_owner_withdrawal_while_checking_the_last_grant_aborts_commit(self):
        self.send()
        owner = self.owner['state'] / 'enabled'
        held = owner.with_name('withheld')
        read = learning.read_regular
        enqueue = learning_after_turn.enqueue_observations
        staged = False

        def watch(db, rows, **kwargs):
            nonlocal staged
            result = enqueue(db, rows, **kwargs)
            if any(row['independent'].startswith('home:') for row in rows):
                staged = True
            return result

        def withdraw(path, **kwargs):
            result = read(path, **kwargs)
            if staged and path == self.local['state'] / 'enabled' and owner.exists():
                owner.rename(held)
            return result

        with (patch.object(learning_after_turn, 'enqueue_observations', watch),
              patch.object(learning, 'read_regular', withdraw)):
            self.sync()
        self.assertTrue(held.exists())
        held.rename(owner)
        self.assert_recoverable_transfer()

    def test_delivery_never_reopens_a_prior_review_decision(self):
        self.send(text='Correction: Fix this project report.', session='one-time', harness='opencode')
        decision, = self.routes()
        self.assertEqual('needs_review', decision['status'])
        self.send()
        with self.withdraw_during_transfer(self.owner, 'UPDATE project_outbox.home_lesson_routes'):
            self.sync()
        self.assertEqual(decision, self.routes()[1])
        self.assert_recoverable_transfer()
        self.assertEqual(decision, self.routes()[1])

    def test_retry_while_profile_is_still_paused_keeps_the_correction_pending(self):
        self.send()
        with self.withdraw_during_transfer(self.local, 'UPDATE project_outbox.home_lesson_routes'):
            self.sync()
            learning_home.dispatch(self.shared, worker=True)
            learning_home.dispatch(self.shared)
        self.assert_recoverable_transfer()

    def test_profile_move_after_staging_preserves_the_original_route(self):
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        moved = self.home / 'moved-profile'
        enqueue = learning_after_turn.enqueue_observations

        def relocate(*args, **kwargs):
            result = enqueue(*args, **kwargs)
            self.profile.rename(moved)
            self.profile.symlink_to(moved, target_is_directory=True)
            return result

        with patch.object(learning_after_turn, 'enqueue_observations', relocate):
            learning_home.dispatch(self.shared)
        self.assertTrue(self.profile.is_symlink())
        self.assertEqual('pending', self.routes()[0]['status'])
        learning_home.dispatch(self.shared)
        self.profile.unlink()
        moved.rename(self.profile)
        self.assert_recoverable_transfer()

    def test_unresolvable_profile_path_does_not_abort_project_work(self):
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        moved = self.home / 'moved-profile'
        self.profile.rename(moved)
        self.profile.symlink_to(self.profile.name, target_is_directory=True)
        learning_home.dispatch(self.shared, worker=True)
        self.profile.unlink()
        moved.rename(self.profile)
        self.assert_recoverable_transfer()

    def test_delivery_loads_one_owner_inventory_per_version_check(self):
        from scripts import utils

        with patch.object(learning_home, 'dispatch'):
            self.send('codex')
        with (patch.object(learning, 'config_for', wraps=learning.config_for) as read,
              patch.object(utils, 'tree_hash', wraps=utils.tree_hash) as version):
            learning_home.dispatch(self.shared)
        owner_reads = [call for call in read.call_args_list
                       if call.args[0] == self.home and not call.kwargs.get('_clock_only')]
        self.assertEqual(3, version.call_count)  # Initial, after BEGIN, before wake.
        self.assertEqual(version.call_count, len(owner_reads))
        self.assertEqual((1, 1, 1, 0, 0), self.home_counts())

    def test_each_destination_setup_check_reads_the_three_current_grants_once(self):
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        require = learning.require_worker_enrollment
        checks = []

        def observe(config, **kwargs):
            if kwargs.get('route_grants') is None:
                return require(config, **kwargs)
            with patch.object(learning, 'config_for', wraps=learning.config_for) as read:
                require(config, **kwargs)
            checks.append([(call.args[0], call.kwargs.get('hermes_home')) for call in read.call_args_list])

        with patch.object(learning, 'require_worker_enrollment', observe):
            learning_home.dispatch(self.shared)
        self.assertEqual((1, 1, 1, 0, 0), self.home_counts())
        self.assertGreaterEqual(len(checks), 7)  # Include both sides of opening the owner journal.
        for check in checks:
            self.assertCountEqual([(self.home, None), (self.project, None), (self.project, self.profile)], check)

    def test_reapproval_with_unchanged_policy_during_open_stops_before_owner_sql(self):
        self.owner_cases()
        marker = self.owner['state'] / 'enabled'
        original = marker.read_bytes()
        new = json.loads(original)
        new['automation']['cases']['report-labels']['train']['sha256'] = '0' * 64
        statements = []
        connect = sqlite3.connect

        def reopen(file, *args, **kwargs):
            db = connect(file, *args, **kwargs)
            if file == self.owner['state'] / 'journal.sqlite':
                write_json(marker, new)
                db.set_trace_callback(statements.append)
            return db

        with patch.object(sqlite3, 'connect', reopen):
            learning_home.dispatch(self.shared)
        self.assertNotEqual(original, marker.read_bytes())
        self.assertEqual(self.owner['fingerprint'], learning.config_for(self.home)['fingerprint'])
        self.assertEqual([], statements)
        marker.write_bytes(original)
        self.assert_recoverable_transfer()

    def test_stale_owner_inputs_stop_before_loading_the_origin_or_profile(self):
        path = self.owner_cases()
        path.write_bytes(path.read_bytes() + b' ')
        for alias in (False, True):
            with self.subTest(alias=alias):
                if alias:
                    relocated = self.home / 'relocated-profile'
                    self.profile.rename(relocated)
                    self.profile.symlink_to(relocated, target_is_directory=True)
                with (patch.object(learning_home, '_correction_config', wraps=learning_home._correction_config) as read,
                      patch.object(learning_home, '_require_profile_location',
                                   wraps=learning_home._require_profile_location) as resolve):
                    learning_home.dispatch(self.shared)
                self.assertEqual('pending', self.routes()[0]['status'])
                self.assertEqual((0, 0, 0, 0, 0), self.home_counts())
                self.assertTrue(read.called)
                self.assertEqual({self.home}, {call.args[0] for call in read.call_args_list})
                resolve.assert_not_called()

    def test_missing_profile_outside_home_does_not_trigger_directory_probe(self):
        from scripts import learning_observations

        self.owner_cases()
        with TemporaryDirectory() as external:
            with learning.connection(self.shared) as db:
                target = json.loads(db.execute('SELECT target FROM home_lesson_routes').fetchone()[0])
                target['profile'] = str(Path(external).resolve())
                db.execute('UPDATE home_lesson_routes SET target=?', (json.dumps(target),))
            with patch.object(learning_observations, '_open_artifact_directories',
                              wraps=learning_observations._open_artifact_directories) as probe:
                learning_home.dispatch(self.shared)
            probe.assert_not_called()
            self.assertEqual('pending', self.routes()[0]['status'])
            self.assertEqual((0, 0, 0, 0, 0), self.home_counts())

    def test_paused_profiles_do_not_scan_skills_or_owner_inputs(self):
        from scripts import learning_automation

        self.owner_cases()
        marker = self.local['state'] / 'enabled'
        saved = marker.with_name('withheld')
        marker.rename(saved)
        with learning.connection(self.shared) as db:
            target = json.loads(db.execute('SELECT target FROM home_lesson_routes').fetchone()[0])
            other = self.home / 'different-profile'
            other.mkdir(mode=0o700)
            target['profile'] = str(other)
            db.execute("""INSERT INTO home_lesson_routes
                          SELECT ?,harness,session,turn,source_turn,?,rule,status,reason
                          FROM home_lesson_routes LIMIT 1""", ('other', json.dumps(target)))
        with (patch.object(learning, 'selected_skills', wraps=learning.selected_skills) as inventory,
              patch.object(learning_automation, 'automation_approval',
                           wraps=learning_automation.automation_approval) as inputs):
            learning_home.dispatch(self.shared, worker=True)
        self.assertEqual(['pending', 'pending'], [r['status'] for r in self.routes()])
        self.assertEqual((0, 0, 0, 0, 0), self.home_counts())
        self.assertEqual((0, 0), (inventory.call_count, inputs.call_count))
        saved.rename(marker)
        learning_home.dispatch(self.shared)
        self.assertCountEqual(['pending', 'forwarded'], [r['status'] for r in self.routes()])
        self.assertEqual((1, 1, 1, 0, 0), self.home_counts())

    def test_paused_profile_cannot_hide_a_later_approved_correction(self):
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
            with learning.connection(self.shared) as db:
                # Put a full page of pending deliveries ahead of another client.
                target = json.loads(db.execute('SELECT target FROM home_lesson_routes').fetchone()[0])
                for index in range(20):
                    db.execute("""INSERT INTO home_lesson_routes
                                  SELECT ?,harness,session,turn,source_turn,?,rule,status,reason
                                  FROM home_lesson_routes ORDER BY rowid LIMIT 1""",
                               (f'paused-{index}', json.dumps(target) + ' ' * (index + 1)))
            self.send('codex', session='ordinary')
        marker = self.local['state'] / 'enabled'
        held = marker.with_name('withheld')
        marker.rename(held)
        with patch.object(learning_home, '_check_target', wraps=learning_home._check_target) as check:
            learning_home.dispatch(self.shared)
        self.assertEqual(1, sum(call.kwargs['harness'] == 'hermes' for call in check.call_args_list))
        self.assertEqual('forwarded', self.routes()[0]['status'])
        self.assertEqual((1, 1, 1, 0, 0), self.home_counts())

        def counts():
            with learning.connection(self.shared) as db:
                return dict(db.execute('SELECT status, COUNT(*) FROM home_lesson_routes GROUP BY status'))

        self.assertEqual({'forwarded': 1, 'pending': 21}, counts())
        held.rename(marker)
        learning_home.dispatch(self.shared)
        self.assertEqual({'forwarded': 1, 'duplicate': 20, 'pending': 1}, counts())
        learning_home.dispatch(self.shared)
        self.assertEqual({'forwarded': 1, 'duplicate': 21}, counts())
        self.assertEqual((1, 1, 1, 0, 0), self.home_counts())

    def test_loss_during_initial_version_check_keeps_the_correction_pending(self):
        from scripts import utils

        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        marker = self.local['state'] / 'enabled'
        held = marker.with_name('withheld')
        tree_hash = utils.tree_hash

        def pause(source, *args, **kwargs):
            version = tree_hash(source, *args, **kwargs)
            if Path(source) == self.skill.parent and marker.exists():
                marker.rename(held)
            return version

        with patch.object(utils, 'tree_hash', pause):
            learning_home.dispatch(self.shared)
        held.rename(marker)
        self.assert_recoverable_transfer()

    def test_owner_withdrawal_during_final_profile_read_skips_the_wake(self):
        self.send()
        deliver = learning_home._forward
        read = learning.read_regular
        owner = self.owner['state'] / 'enabled'
        held = owner.with_name('withheld')
        delivered = False
        profile_reads = 0

        def watch(*args, **kwargs):
            nonlocal delivered
            result = deliver(*args, **kwargs)
            delivered = True
            return result

        def withdraw(path, **kwargs):
            nonlocal profile_reads
            result = read(path, **kwargs)
            if delivered and path == self.local['state'] / 'enabled':
                profile_reads += 1
                if profile_reads == 2:
                    owner.rename(held)
            return result

        with (patch.object(learning_home, '_forward', watch),
              patch.object(learning, 'read_regular', withdraw)):
            self.sync()
        self.assertTrue(held.exists())
        held.rename(owner)
        route, = self.routes()
        self.assertEqual('forwarded', route['status'])
        self.assertIn('wake', route['reason'] or '')
        self.assertEqual((1, 1, 0, 0, 0), self.home_counts())

    def assert_managed_owner_interruption(self, pause):
        from scripts.learning_defaults import PREFERENCES, enroll_native_scope

        owner = self.home / 'team' / 'owner'
        target = owner / '.agents/skills/report-labels'
        target.parent.mkdir(parents=True)
        self.skill.parent.rename(target)
        (owner / '.git').mkdir()
        (owner.parent / '.git').mkdir()
        write_json(self.home / PREFERENCES, {'permissions': {'publication': False}})
        with patch.object(learning, 'register_enrollment'):
            self.assertEqual(owner, enroll_native_scope(owner, 'codex', 'gpt-test'))
        destination = learning.config_for(owner)
        self.assertTrue(destination['managed_defaults'])
        self.assertFalse(destination['automation']['auto_apply'])
        link = self.project / '.agents/skills/report-labels'
        link.parent.mkdir(parents=True)
        link.symlink_to(target, target_is_directory=True)
        policy = self.project / learning.CONFIG
        write_json(policy, {**json.loads(policy.read_bytes()), 'linked_skill_roots': [str(target.parent)]})
        self.cli('enable', str(self.project))
        self.shared = learning.config_for(self.project)
        read = learning.read_regular
        enqueue = learning_after_turn.enqueue_observations
        restore = None
        staged = False

        def watch(db, rows, **kwargs):
            nonlocal staged
            result = enqueue(db, rows, **kwargs)
            if any(row['independent'].startswith('home:') for row in rows):
                staged = True
            return result

        def disable_owner(path, **kwargs):
            nonlocal restore
            result = read(path, **kwargs)
            if staged and path == self.shared['state'] / 'enabled' and restore is None:
                restore = pause(owner, destination)
            return result

        with (patch.object(learning, 'read_regular', disable_owner),
              patch.object(learning_after_turn, 'enqueue_observations', watch)):
            self.send('codex')
        self.assertIsNotNone(restore)
        try:
            current = learning.config_for(owner)
        except ValueError:
            current = None
        self.assertIsNone(current)
        restore()
        self.assertEqual('pending', self.routes()[0]['status'])
        self.assertEqual(0, self.count(destination, 'observations'))
        learning_home.dispatch(self.shared)
        self.assertEqual('forwarded', self.routes()[0]['status'])
        self.assertEqual(1, self.count(destination, 'observations'))

    def test_new_parent_policy_can_pause_a_managed_linked_owner_during_commit(self):
        def pause(owner, destination):
            replacement = owner.parent / learning.CONFIG
            write_json(replacement, {'schema_version': 1, 'enabled': False})
            return replacement.unlink

        self.assert_managed_owner_interruption(pause)

    def test_moved_managed_root_interrupts_delivery_before_commit(self):
        def pause(owner, destination):
            marker = owner / '.git'
            marker.rmdir()
            return marker.mkdir

        self.assert_managed_owner_interruption(pause)

    def test_unavailable_managed_state_interrupts_delivery_before_commit(self):
        def pause(owner, destination):
            state = destination['state']
            mode = state.stat().st_mode & 0o777
            state.chmod(mode | 0o020)
            return lambda: state.chmod(mode)

        self.assert_managed_owner_interruption(pause)

    def owner_cases(self):
        policy = self.home / learning.CONFIG
        raw = json.loads(policy.read_bytes())
        cases = {'train': 'train.json', 'holdout': 'holdout.json'}
        for split, filename in cases.items():
            write_json(self.home / filename, {'evals': [{
                'id': split, 'prompt': f'Complete the {split} report.',
                'expectations': ['Include the original label.'],
            }]})
        raw['automation']['cases'] = {'report-labels': cases}
        write_json(policy, raw)
        self.cli('enable', str(self.home))
        self.owner = learning.config_for(self.home)
        self.wakes.reset_mock()
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        return self.home / 'train.json'

    def test_owner_case_change_while_waiting_does_not_cancel_approved_delivery(self):
        path = self.owner_cases()
        original = path.read_bytes()
        path.write_bytes(original + b' ')
        learning_home.dispatch(self.shared)
        path.write_bytes(original)
        self.assert_recoverable_transfer()

    def test_owner_case_change_before_commit_interrupts_delivery(self):
        path = self.owner_cases()
        original = path.read_bytes()
        enqueue = learning_after_turn.enqueue_observations

        def change(*args, **kwargs):
            result = enqueue(*args, **kwargs)
            path.write_bytes(original + b' ')
            return result

        with patch.object(learning_after_turn, 'enqueue_observations', change):
            learning_home.dispatch(self.shared)
        self.assertNotEqual(original, path.read_bytes())
        path.write_bytes(original)
        self.assert_recoverable_transfer()

    def test_owner_case_change_after_commit_preserves_receipt_without_wake(self):
        from scripts import utils

        path = self.owner_cases()
        tree_hash = utils.tree_hash
        deliver = learning_home._forward
        delivered = False

        def watch(*args, **kwargs):
            nonlocal delivered
            result = deliver(*args, **kwargs)
            delivered = True
            return result

        def change(source, *args, **kwargs):
            result = tree_hash(source, *args, **kwargs)
            if delivered and Path(source) == self.skill.parent:
                path.write_bytes(path.read_bytes() + b' ')
            return result

        with patch.object(learning_home, '_forward', watch), patch.object(utils, 'tree_hash', change):
            learning_home.dispatch(self.shared)
        route, = self.routes()
        self.assertEqual('forwarded', route['status'])
        self.assertIn('wake', route['reason'] or '')
        self.assertEqual((1, 1, 0, 0, 0), self.home_counts())

    def assert_runner_change(self, *, bundled):
        from scripts import learning_automation

        root = self.home / ('Example.app' if bundled else 'example')
        root.mkdir()
        runner = root / 'codex'
        runner.write_bytes(b'\x7fELF synthetic preview executable')
        runner.chmod(0o700)
        resource = root / 'resource'
        resource.write_bytes(b'original')
        changed = resource if bundled else runner
        original = changed.read_bytes()
        policy = self.home / learning.CONFIG
        raw = json.loads(policy.read_bytes())
        raw['automation']['harnesses']['codex']['binary'] = str(runner)
        write_json(policy, raw)
        self.cli('enable', str(self.home))
        self.owner = learning.config_for(self.home)
        self.wakes.reset_mock()
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        enqueue = learning_after_turn.enqueue_observations
        approval = learning_automation.automation_approval
        staged = False

        def watch(*args, **kwargs):
            nonlocal staged
            result = enqueue(*args, **kwargs)
            staged = True
            return result

        def update(config, **kwargs):
            if staged and config['root'] == self.project:
                changed.write_bytes(original + b' updated')
            return approval(config, **kwargs)

        with (patch.object(learning_after_turn, 'enqueue_observations', watch),
              patch.object(learning_automation, 'automation_approval', update)):
            learning_home.dispatch(self.shared)
        self.assertNotEqual(original, changed.read_bytes())
        changed.write_bytes(original)
        self.assert_recoverable_transfer()

    def test_runner_update_during_project_approval_interrupts_delivery(self):
        self.assert_runner_change(bundled=False)

    def test_app_resource_update_during_project_approval_interrupts_delivery(self):
        self.assert_runner_change(bundled=True)

    def test_managed_profile_directory_change_interrupts_delivery(self):
        from scripts import learning_automation
        from scripts.learning_defaults import PREFERENCES, enroll_native_scope

        self.project = self.home / 'managed'
        (self.project / '.git').mkdir(parents=True)
        write_json(self.home / PREFERENCES, {'permissions': {'publication': False}})
        with patch.object(learning, 'register_enrollment'):
            enroll_native_scope(self.project, 'hermes', 'offline:test-model', hermes_home=self.profile)
        self.shared = learning.config_for(self.project)
        self.local = learning.config_for(self.project, hermes_home=self.profile)
        self.assertTrue(self.local['managed_defaults'])
        self.assertFalse(self.shared['automation']['auto_apply'])
        self.send()
        with patch.object(learning_home, 'dispatch'):
            self.sync()
        state = self.local['state']
        mode = state.stat().st_mode & 0o777
        approval = learning_automation.automation_approval
        enqueue = learning_after_turn.enqueue_observations
        staged = False

        def watch(*args, **kwargs):
            nonlocal staged
            result = enqueue(*args, **kwargs)
            staged = True
            return result

        def update(config, **kwargs):
            if staged and config['root'] == self.home:
                state.chmod(mode | 0o020)
            return approval(config, **kwargs)

        with (patch.object(learning_after_turn, 'enqueue_observations', watch),
              patch.object(learning_automation, 'automation_approval', update)):
            learning_home.dispatch(self.shared)
        with self.assertRaisesRegex(ValueError, 'controlled by the local user'):
            learning.config_for(self.project, hermes_home=self.profile)
        state.chmod(mode)
        self.assert_recoverable_transfer()

    def test_destination_revoked_during_retry_delay_keeps_the_first_charge(self):
        self.send()
        self.sync()

        def pause_owner(_seconds):
            (self.owner['state'] / 'enabled').unlink()

        with (patch('scripts.learning_retries.time.sleep', side_effect=pause_owner),
              patch.object(runtime, '_run_once', side_effect=self.unavailable)):
            learning_worker.work(self.owner)
        self.assertFalse((self.owner['state'] / 'enabled').exists())
        self.assertEqual(self.home_counts()[3:], (1, 1))

    def test_retry_after_revocation_keeps_the_spent_attempt_only(self):
        self.send()
        self.sync()
        original = learning_after_turn.reserve_attempt
        reservations = []

        def revoke(db, witness, *args, **kwargs):
            result = original(db, witness, *args, **kwargs)
            self.assertEqual(result, 'reserved')
            reservations.append(witness)
            if ':retry:' in witness:
                (self.shared['state'] / 'enabled').unlink()
            return result

        with (patch.object(learning_after_turn, 'reserve_attempt', revoke),
              patch.object(runtime, '_run_once', side_effect=self.unavailable)):
            learning_worker.work(self.owner)
        self.assertEqual(len(reservations), 2)
        self.assertEqual(self.home_counts()[3:], (1, 1))
        with learning.connection(self.owner) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT witness FROM after_turn_attempts')], reservations[:1])

    def test_revocation_after_reservation_releases_only_the_unstarted_attempt(self):
        self.send()
        self.sync()
        original = learning_after_turn.reserve_attempt

        def revoke(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertEqual(result, 'reserved')
            (self.local['state'] / 'enabled').unlink()
            return result

        with patch.object(learning_after_turn, 'reserve_attempt', revoke):
            learning_worker.work(self.owner)
        self.assertFalse((self.local['state'] / 'enabled').exists())
        self.assertEqual(self.home_counts()[3:], (0, 0))
