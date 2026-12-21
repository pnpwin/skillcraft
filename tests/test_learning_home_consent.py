"""Exercise Home handoff with disposable enrollments and an offline runner."""
from contextlib import contextmanager, redirect_stdout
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

    def test_owner_write_transaction_rechecks_consent_at_the_first_write(self):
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
        self.assertEqual(self.routes()[0]['status'], 'needs_review')
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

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

    def test_profile_revocation_while_opening_destination_prevents_intake(self):
        self.send()
        original = learning_home._forward

        def revoke(*args, **kwargs):
            (self.local['state'] / 'enabled').unlink()
            return original(*args, **kwargs)

        with patch.object(learning_home, '_forward', revoke):
            self.sync()
        self.assertEqual(self.routes()[0]['status'], 'needs_review')
        self.assertIn('profile', self.routes()[0]['reason'])
        self.assertEqual(self.home_counts(), (0, 0, 0, 0, 0))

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
