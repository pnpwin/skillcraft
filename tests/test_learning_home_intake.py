"""A withdrawn route is not a decision on the contents of a Home lesson."""
from contextlib import closing, contextmanager, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

from scripts import learning, learning_automation, learning_batch, learning_dispatch, learning_home as transfer
from scripts import learning_reflection, learning_scheduler as scheduler, learning_worker, runtime
from scripts.learning_scheduler_registry import Inspection, InspectionStopped
from tests import test_learning_home_task_route as fixtures


@contextmanager
def staged(*, timer=True, drain=None, datasets=None):
    case = fixtures.HomeTaskRouteTest()
    try:
        case.setUp()
        if not timer or drain is not None:
            case.configure_scheduler(enabled=timer, drain_queue=bool(drain))
        if datasets:
            for name in ('one', 'two'):
                (case.project / name).write_text(json.dumps([{'id': name, 'prompt': 'Separate ' + name}]))
            if datasets == 'policy':
                path = case.project / learning.CONFIG
                settings = json.loads(path.read_text())
                settings['automation']['cases'] = {'test': {'train': 'one', 'holdout': 'two'}}
                path.write_text(json.dumps(settings))
                with redirect_stdout(StringIO()):
                    case.assertEqual(learning.main(['enable', str(case.project)]), 0)
            else:
                # The older per-skill validation records are distinct from automation.cases.
                marker = case.config['state'] / 'enabled'
                saved = json.loads(marker.read_text())
                snapshot = {'path': 'two', 'sha256': sha256((case.project / 'two').read_bytes()).hexdigest()}
                saved['validation'] = {'test': {'datasets': {'holdout': snapshot}}}
                marker.write_text(json.dumps(saved))
            case.config = learning.config_for(case.project)
        yield case, case.stage()
    finally:
        case.doCleanups()


def rows(home):
    with learning.connection(home) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def count(table):
            return db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] if table in tables else 0

        statuses = (list(db.execute('SELECT status FROM received_home_task_status'))
                    if 'received_home_task_status' in tables else [])
        return ([r[0] for r in statuses], count('received_home_lessons'), count('observations'),
                count('after_turn_queue'), count('after_turn_attempts'))


class HomeIntakeTests(unittest.TestCase):
    def check_withdrawal(self, side, moment):
        with staged() as (case, witness):
            marker = getattr(case, side)['state'] / 'enabled'
            held = marker.with_name('withheld')
            connect = sqlite3.connect
            origin = (case.config['state'] / 'journal.sqlite').as_uri()
            transfers = []
            touched = []

            def withdraw(boundary):
                if moment == boundary and not touched:
                    marker.rename(held)
                    touched.append(boundary)

            def trace(statement):
                if 'FROM home_task_lessons' in statement:
                    transfers.append(statement)
                if 'sqlite_master' in statement and "name='home_task_lessons'" in statement:
                    withdraw('catalog')
                if 'SELECT witness,route FROM home_task_lessons' in statement:
                    withdraw('outbox')
                if 'INSERT OR IGNORE INTO after_turn_queue' in statement:
                    withdraw('queue')
                if 'INSERT OR REPLACE INTO received_home_task_status' in statement:
                    withdraw('receipt')

            def watch(path, *args, **kwargs):
                db = connect(path, *args, **kwargs)
                if str(path).startswith(origin) or path == case.owner['state'] / 'journal.sqlite':
                    db.set_trace_callback(trace)
                return db

            def receive():
                return transfer.receive_task_lessons(case.owner, case.project, witness=witness, automatic=True)

            withdraw('entry')
            with (patch.object(sqlite3, 'connect', side_effect=watch),
                  patch.object(transfer, 'verify_task_review', side_effect=lambda *a, **kw: withdraw('proof'))):
                result = receive()
            self.assertEqual(touched, [moment])
            self.assertEqual(result, [])
            if moment in ('entry', 'catalog'):
                self.assertEqual(transfers, [])
            held.rename(marker)
            self.assertEqual(rows(case.owner), ([], 0, 0, 0, 0))
            case.wake.reset_mock()
            transfer.wake_task_destination(case.config, witness=witness)
            case.wake.assert_called_once()
            with patch.object(transfer, 'verify_task_review') as review:
                first, = receive()
                retry, = receive()
            self.assertEqual(first['status'], 'received')
            self.assertEqual(first['queue_id'], retry['queue_id'])
            self.assertEqual(review.call_count, 2)
            self.assertEqual(rows(case.owner), (['awaiting_timer'], 1, 1, 1, 0))

    def test_interrupted_transfer_retries_from_current_authority(self):
        for side in ('owner', 'config'):
            for moment in ('entry', 'catalog', 'outbox', 'proof', 'queue', 'receipt'):
                with self.subTest(side=side, moment=moment):
                    self.check_withdrawal(side, moment)

    def test_project_timer_retries_only_an_unacknowledged_handoff(self):
        with staged() as (case, witness), patch.object(transfer, 'verify_task_review'):
            def pending():
                with learning.connection(case.config) as origin:
                    return transfer.pending_home_delivery(origin, case.config, dry_run=True)

            self.assertTrue(pending())
            with patch.object(scheduler, 'start', return_value=False):
                case.run_routed_worker(witness)
            self.assertEqual(rows(case.owner), (['awaiting_timer'], 1, 1, 1, 0))
            self.assertTrue(pending())
            with patch.object(scheduler, 'service_queue_allowed', return_value=False):
                case.run_routed_worker(witness)
            self.assertFalse(pending())
            self.assertEqual(rows(case.owner), (['received_automatic'], 1, 1, 1, 0))

    def test_project_timer_preview_does_not_ignore_live_home_receipts(self):
        with staged() as (case, witness), learning.connection(case.config) as origin:
            path = case.owner['state'] / 'journal.sqlite'
            with closing(sqlite3.connect(path)) as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute(transfer.TASK_INTAKE)
                db.execute("INSERT INTO received_home_task_status VALUES(?,'received',NULL)", (witness,))
                db.commit()
                with self.assertRaises(scheduler.WalSnapshotUnavailable):
                    transfer.pending_home_delivery(origin, case.config, dry_run=True)
                self.assertFalse(transfer.pending_home_delivery(origin, case.config))

    def test_project_timer_leaves_manual_and_rejected_receipts_alone(self):
        for changed in (False, True):
            with self.subTest(changed=changed), staged() as (case, _):
                if changed:
                    (case.source / 'SKILL.md').write_text('Changed owner version')
                self.assertEqual(case.receive()[0]['status'], 'needs_review' if changed else 'received')
                with learning.connection(case.config) as origin:
                    self.assertFalse(transfer.pending_home_delivery(origin, case.config))
                count = int(not changed)
                self.assertEqual(rows(case.owner)[1:], (count, count, count, 0))

    def test_a_withdrawn_origin_cannot_wake_home(self):
        with staged() as (case, witness):
            marker = case.config['state'] / 'enabled'
            marker.rename(marker.with_name('withheld'))
            with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as origin:
                transfer.wake_task_destination(case.config, witness=witness)
                origin.assert_not_called()
            case.wake.assert_not_called()

    def test_project_must_still_be_enrolled_after_the_home_lock_wait(self):
        with staged() as (case, witness):
            marker = case.config['state'] / 'enabled'

            def at_launch(*args, **kwargs):
                marker.rename(marker.with_name('held'))
                return True

            with (patch.object(scheduler, 'launch_approved', side_effect=at_launch),
                  patch.object(learning.subprocess, 'Popen') as launch):
                case.real_wake(case.owner, home_lesson_origin=case.project, home_lesson_witness=witness)
                launch.assert_not_called()

    def test_legacy_received_and_pending_requires_an_explicit_retry(self):
        with staged(timer=False) as (case, witness):
            with (patch.object(transfer, 'verify_task_review'),
                  patch('scripts.learning_batch.due', return_value=False),
                  patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as run):
                transfer.receive_task_lessons(case.owner, case.project)
                with learning.private_worker_file(case.owner['state'] / 'worker.lock') as lock:
                    learning_worker.work(case.owner, lock_fd=os.dup(lock.fileno()))
                case.run_routed_worker(witness)
                run.assert_not_called()
                case.run_routed_worker(witness, background=False)
                run.assert_called_once()

    def test_revoke_before_first_submission_preserves_the_direct_transfer(self):
        for side in ('config', 'owner'):
            for module, name in ((learning_batch, 'run_batch'), (learning_reflection, 'reflect'),
                                 (learning_worker, 'approved_runner'), (runtime, 'run_model')):
                with self.subTest(side=side, name=name):
                    self.check_unissued(side, module, name)

    def check_unissued(self, side, module, name):
        with staged(timer=False) as (case, witness):
            marker = getattr(case, side)['state'] / 'enabled'
            held = marker.with_name('held')
            original = getattr(module, name)

            def withdraw(*args, **kwargs):
                if marker.exists():
                    marker.rename(held)
                return original(*args, **kwargs)

            with (patch.object(transfer, 'verify_task_review'),
                  patch('scripts.learning_batch.due', return_value=False),
                  patch.object(runtime, '_run_once', side_effect=AssertionError('unexpected submission')) as model):
                with patch.object(module, name, side_effect=withdraw):
                    case.run_routed_worker(witness)
                self.assertTrue(held.exists())
                model.assert_not_called()
                held.rename(marker)
                with learning.connection(case.owner) as db:
                    self.assertNotEqual(db.execute('SELECT status FROM after_turn_queue').fetchone()[0], 'done')
                self.assertEqual(rows(case.owner), (['awaiting_timer'], 1, 1, 1, 0))
                with patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as run:
                    case.run_routed_worker(witness)
                    case.run_routed_worker(witness)
                    run.assert_called_once()
                self.assertEqual(rows(case.owner)[:4], (['received'], 1, 1, 1))

    def test_withdrawal_after_origin_check_stops_before_rebuilding_the_proof(self):
        for side in ('owner', 'config'):
            with self.subTest(side=side), staged() as (case, witness):
                marker = getattr(case, side)['state'] / 'enabled'
                held = marker.with_name('withheld')
                original = transfer._check_task_origin

                def withdraw(*args):
                    original(*args)
                    marker.rename(held)

                with (patch.object(transfer, '_check_task_origin', side_effect=withdraw),
                      patch('scripts.learning_route_proof.verify') as proof):
                    transfer.receive_task_lessons(case.owner, case.project, witness=witness, automatic=True)
                    proof.assert_not_called()
                held.rename(marker)
                self.assertEqual(rows(case.owner), ([], 0, 0, 0, 0))

    def test_denial_at_the_last_grant_survives_immediate_restoration(self):
        for reason in ('config', 'owner', 'holdout', 'journal', 'late_holdout', 'source'):
            with self.subTest(reason=reason), staged(timer=False, datasets='legacy') as (case, witness):
                sent, events = [], []
                dataset = (case.source / 'SKILL.md') if reason == 'source' else (case.project / 'two')
                saved = dataset.read_bytes()

                def issue(*args, **kwargs):
                    worker = learning_dispatch.current()
                    marker = getattr(case, reason if reason in ('config', 'owner') else 'config')['state'] / 'enabled'
                    held = marker.with_name('held')
                    vocabulary = transfer._owner_vocabulary

                    def check_vocabulary(*args):
                        if reason == 'late_holdout' and events:
                            dataset.write_text('[{"prompt":"Changed during validation"}]')
                        return vocabulary(*args)

                    def interrupt(*args, **kwargs):
                        if reason == 'holdout':
                            dataset.write_text('[{"prompt":"Changed input"}]')
                        elif reason == 'source':
                            dataset.write_bytes(saved + b'Changed source.\n')
                        elif reason == 'journal':
                            with learning.connection(case.config) as origin:
                                origin.execute('CREATE TABLE changed_evidence(id TEXT)')
                        elif reason in ('config', 'owner'):
                            marker.rename(held)
                        events.append(reason)
                        return None

                    try:
                        with (patch.object(worker, 'demand', side_effect=interrupt),
                              patch.object(transfer, '_owner_vocabulary', side_effect=check_vocabulary)):
                            worker.grant(lambda: sent.append(reason))
                    finally:
                        if held.exists():
                            held.rename(marker)
                        if reason in ('holdout', 'late_holdout', 'source'):
                            dataset.write_bytes(saved)
                    return {'status': 'preflight_error'}

                with (patch.object(transfer, 'verify_task_review'),
                      patch.object(learning_batch, 'due', return_value=False),
                      patch.object(runtime, 'run_model', side_effect=issue)):
                    case.run_routed_worker(witness)
                    self.assertEqual(events, [reason])
                    self.assertEqual(sent, [])
                    if reason == 'source':
                        # A stale version is a real rejection. Restoring bytes
                        # does not authorize the worker to retry automatically.
                        self.assertEqual(rows(case.owner)[-1], 0)
                        self.assertEqual(case.run_routed_worker(witness)['intake'], [])
                        continue
                    self.assertEqual(rows(case.owner), (['awaiting_timer'], 1, 1, 1, 0))
                    with patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as run:
                        case.run_routed_worker(witness)
                        case.run_routed_worker(witness)
                        run.assert_called_once()

    def test_timerless_worker_respects_manual_receipts_and_denials(self):
        for rejected in (False, True):
            with self.subTest(rejected=rejected), staged(timer=False) as (case, witness):
                error = ValueError('review rejected') if rejected else None
                with patch.object(transfer, 'verify_task_review', side_effect=error):
                    item, = transfer.receive_task_lessons(case.owner, case.project, witness=witness)
                self.assertEqual(item['status'], 'needs_review' if rejected else 'received')
                before = rows(case.owner)
                with (patch.object(transfer, 'verify_task_review') as review,
                      patch('scripts.learning_worker.work_imported_history', return_value=[]) as work):
                    self.assertEqual(case.run_routed_worker(None)['intake'], [])
                review.assert_not_called()
                work.assert_not_called()
                self.assertEqual(rows(case.owner), before)

    def test_pending_transfer_survives_an_ordinary_home_worker_while_origin_is_withdrawn(self):
        for drain in (False, True):
            with self.subTest(drain=drain), staged(drain=drain) as (case, witness):
                marker = case.config['state'] / 'enabled'
                held = marker.with_name('withheld')
                with (patch.object(transfer, 'verify_task_review'),
                      patch.object(scheduler, 'start', return_value=False),
                      patch('scripts.learning_batch.due', return_value=False),
                      patch('scripts.runtime.run_model') as model):
                    case.run_routed_worker(witness)
                    marker.rename(held)
                    with learning.private_worker_file(case.owner['state'] / 'worker.lock') as lock:
                        learning_worker.work(case.owner, lock_fd=os.dup(lock.fileno()))
                    model.assert_not_called()
                    with learning.connection(case.owner) as db:
                        self.assertEqual(db.execute('SELECT status FROM after_turn_queue').fetchone()[0], 'pending')
                        self.assertFalse(scheduler.ready(db, case.owner))
                    held.rename(marker)
                    with (patch.object(scheduler, 'start', return_value=True),
                          patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as run):
                        case.run_routed_worker(witness)
                        case.run_routed_worker(witness)
                        run.assert_called_once()
                    with learning.connection(case.owner) as db:
                        self.assertEqual(db.execute('SELECT status FROM after_turn_queue').fetchone()[0], 'done')

    def test_recheck_after_dispatch_recovery_before_arming_timer(self):
        with staged() as (case, witness):
            marker = case.config['state'] / 'enabled'
            with (patch.object(transfer, 'verify_task_review'),
                  patch.object(learning_dispatch, 'recover_claims', side_effect=lambda _: marker.rename(marker.with_name('held'))),
                  patch.object(scheduler, 'start') as start):
                case.run_routed_worker(witness)
                start.assert_not_called()
            self.assertEqual(rows(case.owner), (['awaiting_timer'], 1, 1, 1, 0))

    def test_timerless_worker_acknowledges_only_completed_entries(self):
        with staged(timer=False) as (case, first):
            second = case.stage('second', rule='Describe which findings remain uncertain after a timeout.')
            with (patch.object(transfer, 'verify_task_review'),
                  patch('scripts.learning_batch.due', return_value=False),
                  patch('scripts.runtime.run_model', side_effect=learning_dispatch.Deferred('service_unavailable')) as send):
                report = case.run_routed_worker(None)
                self.assertEqual(len(report['intake']), 2)
                self.assertEqual(len(report['review']), 1)
                send.assert_called_once()
                self.assertEqual(rows(case.owner), (['awaiting_timer'] * 2, 2, 2, 2, 0))
                for witness in (first, second):
                    case.wake.reset_mock()
                    transfer.wake_task_destination(case.config, witness=witness)
                    case.wake.assert_called_once()
                with patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as run:
                    case.run_routed_worker(None)
                    self.assertEqual(run.call_count, 2)
                    case.run_routed_worker(None)
                    self.assertEqual(run.call_count, 2)
            self.assertEqual(rows(case.owner)[:4], (['received'] * 2, 2, 2, 2))
            case.wake.reset_mock()
            transfer.wake_task_destination(case.config)
            case.wake.assert_not_called()

    def test_timerless_due_schedule_respects_suspended_budget(self):
        with staged(timer=False) as (case, witness):
            with (patch.object(transfer, 'verify_task_review'),
                  patch.object(scheduler, '_dispatch_budget_at', return_value=123),
                  patch('scripts.runtime.run_model') as model):
                result = case.run_routed_worker(witness)
                self.assertEqual(result['review'][0]['status'], 'not_due')
                model.assert_not_called()
                with learning.connection(case.owner) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM learning_batches').fetchone()[0], 0)
                self.assertEqual(rows(case.owner), (['awaiting_timer'], 1, 1, 1, 0))
                case.wake.reset_mock()
                transfer.wake_task_destination(case.config)
                case.wake.assert_called_once()

    def test_timerless_first_due_schedule_cannot_consume_the_wake_without_a_worker(self):
        with staged(timer=False) as (case, witness):
            case.wake.return_value = None
            with (patch.object(transfer, 'verify_task_review'),
                  patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as run,
                  patch('scripts.runtime.run_model') as model):
                case.run_routed_worker(witness)
                case.wake.reset_mock()
                transfer.wake_task_destination(case.config)
                case.wake.assert_not_called()
                run.assert_called_once()
                self.assertEqual(run.call_args.args[2], transfer.TASK_PREFIX + witness)
                model.assert_not_called()
                with learning.connection(case.owner) as db:
                    self.assertEqual(db.execute('SELECT status FROM after_turn_queue').fetchone()[0], 'done')
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM learning_batches "
                                                "WHERE schedule_kind='scheduled' AND status='done'").fetchone()[0], 1)

    def test_unrelated_origin_write_during_review_allows_a_fresh_retry(self):
        with staged() as (case, _):
            def write(*args, **kwargs):
                with learning.connection(case.config) as db:
                    db.execute('CREATE TABLE other_work(id TEXT)')

            with patch.object(transfer, 'verify_task_review', side_effect=write):
                self.assertEqual(transfer.receive_task_lessons(case.owner, case.project, automatic=True), [])
            self.assertEqual(rows(case.owner), ([], 0, 0, 0, 0))
            with patch.object(transfer, 'verify_task_review'):
                item, = transfer.receive_task_lessons(case.owner, case.project, automatic=True)
            self.assertEqual(item['status'], 'received')

    def test_a_change_after_enqueue_invalidates_the_uncommitted_group(self):
        from scripts import learning_after_turn

        for kind in ('proof', 'source'):
            with self.subTest(kind=kind), staged() as (case, first):
                case.stage('second', rule='Describe which findings remain uncertain after a timeout.')
                enqueue = learning_after_turn.enqueue_observations
                changed = []

                def change(*args, **kwargs):
                    result = enqueue(*args, **kwargs)
                    if not changed:
                        if kind == 'source':
                            with (case.source / 'SKILL.md').open('a') as f:
                                f.write('Changed source.\n')
                        else:
                            with learning.connection(case.config) as origin:
                                origin.execute("UPDATE learning_lessons SET lesson=json_remove(lesson,'$.transfer_review') "
                                               "WHERE json_extract(lesson,'$.home_witness')=?", (first,))
                        changed.append(kind)
                    return result

                with (patch.object(transfer, 'verify_task_review'),
                      patch.object(learning_after_turn, 'enqueue_observations', side_effect=change)):
                    result = transfer.receive_task_lessons(case.owner, case.project, automatic=True)
                self.assertEqual(changed, [kind])
                self.assertEqual(result, [])
                self.assertEqual(rows(case.owner), ([], 0, 0, 0, 0))

    def test_project_policy_files_are_guarded_individually(self):
        with staged(datasets='policy') as (case, _):
            marker = case.config['state'] / 'enabled'
            calls = []

            def read(path):
                if marker.exists():
                    marker.rename(marker.with_name('held'))
                calls.append(path.name)
                return learning.dataset_snapshot(path)

            with patch.object(learning_automation, 'dataset_snapshot', side_effect=read):
                result = transfer.receive_task_lessons(case.owner, case.project, automatic=True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(result, [])

    def test_new_owner_opt_out_during_proof_pauses_intake_until_a_fresh_retry(self):
        from scripts.learning_defaults import PREFERENCES

        for timer in (True, False):
            with self.subTest(timer=timer), staged(timer=timer) as (case, witness):
                settings = case.home / PREFERENCES
                self.assertFalse(settings.exists())

                def withdraw(*args, **kwargs):
                    settings.parent.mkdir(parents=True, exist_ok=True)
                    settings.write_text('{"enabled":false}')

                def receive():
                    return transfer.receive_task_lessons(case.owner, case.project, witness=witness, automatic=True)

                with patch.object(transfer, 'verify_task_review', side_effect=withdraw) as review:
                    self.assertEqual(receive(), [])
                    review.assert_called_once()
                self.assertEqual(rows(case.owner), ([], 0, 0, 0, 0))
                settings.unlink()
                with patch.object(transfer, 'verify_task_review'):
                    first, = receive()
                    retry, = receive()
                self.assertEqual(first['queue_id'], retry['queue_id'])
                self.assertEqual(rows(case.owner)[1:], (1, 1, 1, 0))

    def test_project_holdout_changes_between_review_and_commit(self):
        with staged(datasets='legacy') as (case, _):
            def change(*args, **kwargs):
                (case.project / 'two').write_text('[{"prompt":"Changed input"}]')

            with patch.object(transfer, 'verify_task_review', side_effect=change):
                self.assertEqual(transfer.receive_task_lessons(case.owner, case.project, automatic=True), [])
            self.assertEqual(rows(case.owner), ([], 0, 0, 0, 0))

    def test_a_retracted_review_cannot_authorize_fresh_intake(self):
        with staged() as (case, witness):
            def retract(*args, **kwargs):
                with learning.connection(case.config) as db:
                    db.execute("UPDATE learning_lessons SET lesson=json_remove(lesson,'$.transfer_review')")

            with patch.object(transfer, 'verify_task_review', side_effect=retract):
                self.assertEqual(transfer.receive_task_lessons(case.owner, case.project, automatic=True), [])
            self.assertEqual(rows(case.owner), ([], 0, 0, 0, 0))
            # A stable rejection on a new snapshot remains terminal.
            item, = transfer.receive_task_lessons(case.owner, case.project, automatic=True)
            self.assertEqual(item['status'], 'needs_review')
            self.assertEqual(rows(case.owner), (['needs_review'], 0, 0, 0, 0))

    def test_do_not_read_another_project_holdout_after_withdrawal(self):
        with staged() as (case, witness):
            snapshots = [{'path': name, 'sha256': sha256(b'[]').hexdigest()} for name in ('one', 'two')]
            config = {**case.config, 'approval': {s['path']: {'datasets': {'holdout': s}} for s in snapshots}}
            marker = case.config['state'] / 'enabled'

            def read(path):
                if marker.exists():
                    marker.rename(marker.with_name('held'))
                return b'[]', []

            with (learning.connection(case.config) as db, patch.object(learning, 'dataset_snapshot', side_effect=read) as dataset,
                  patch.object(learning, 'local_path', side_effect=lambda root, name: root / name)):
                with self.assertRaises(InspectionStopped):
                    learning_reflection._holdout_cases(config, Inspection(db, marker.exists))
                dataset.assert_called_once_with(case.project / 'one')

    def test_timer_acknowledgement_stops_on_withdrawal_but_can_resume(self):
        for side in ('owner', 'config'):
            with self.subTest(side=side), staged() as (case, witness):
                marker = getattr(case, side)['state'] / 'enabled'
                held = marker.with_name('withheld')

                def interrupt(_):
                    marker.rename(held)
                    return True

                with (patch.object(transfer, 'verify_task_review'),
                      patch.object(scheduler, 'start', side_effect=interrupt),
                      patch('scripts.learning_worker.work_imported_history', return_value=[]) as work):
                    case.run_routed_worker(witness)
                    work.assert_not_called()
                held.rename(marker)
                self.assertEqual(rows(case.owner), (['awaiting_timer'], 1, 1, 1, 0))
                with (patch.object(transfer, 'verify_task_review'),
                      patch.object(scheduler, 'start', return_value=True),
                      patch.object(scheduler, 'service_queue_allowed', return_value=False)):
                    case.run_routed_worker(witness)
                self.assertEqual(rows(case.owner), (['received_automatic'], 1, 1, 1, 0))

    def test_committed_intake_can_resume_if_the_worker_loses_approval_before_handoff(self):
        for timer in (True, False):
            with self.subTest(timer=timer), staged(timer=timer) as (case, witness):
                marker = case.config['state'] / 'enabled'
                held = marker.with_name('withheld')
                connect = sqlite3.connect
                written = []

                def trace(statement):
                    if 'INSERT OR REPLACE INTO received_home_task_status' in statement:
                        written.append(True)
                    if statement == 'COMMIT' and written and marker.exists():
                        marker.rename(held)

                def watch(path, *args, **kwargs):
                    db = connect(path, *args, **kwargs)
                    if path == case.owner['state'] / 'journal.sqlite':
                        db.set_trace_callback(trace)
                    return db

                with (patch.object(sqlite3, 'connect', side_effect=watch),
                      patch.object(transfer, 'verify_task_review'),
                      patch.object(scheduler, 'start') as start,
                      patch('scripts.learning_worker.work_imported_history', return_value=[]) as work):
                    case.run_routed_worker(witness)
                    self.assertTrue(held.exists())
                    work.assert_not_called()
                    start.assert_not_called()
                held.rename(marker)
                case.wake.reset_mock()
                transfer.wake_task_destination(case.config)
                case.wake.assert_called_once()
                with (patch.object(transfer, 'verify_task_review'),
                      patch.object(scheduler, 'start', return_value=True) as start,
                      patch.object(scheduler, 'service_queue_allowed', return_value=False),
                      patch('scripts.learning_batch.due', return_value=False),
                      patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as work):
                    case.run_routed_worker(witness)
                    self.assertEqual(start.call_count, int(timer))
                    self.assertEqual(work.call_count, int(not timer))
                self.assertEqual(rows(case.owner), (['received_automatic' if timer else 'received'], 1, 1, 1, 0))
                case.wake.reset_mock()
                transfer.wake_task_destination(case.config)
                case.wake.assert_not_called()

    def test_target_changed_during_review_stays_manual_after_restore(self):
        with staged() as (case, witness):
            path = case.source / 'SKILL.md'
            original = path.read_bytes()
            with patch.object(transfer, 'verify_task_review', side_effect=lambda *a, **kw: path.write_bytes(
                    original + b'Changed during intake.\n')):
                item, = transfer.receive_task_lessons(case.owner, case.project, automatic=True)
            self.assertEqual(item['status'], 'needs_review')
            path.write_bytes(original)
            self.assertEqual(transfer.receive_task_lessons(case.owner, case.project, automatic=True), [])
            self.assertEqual(rows(case.owner), (['needs_review'], 0, 0, 0, 0))
