"""Exercise the existing runner and retry boundaries without dispatching a real model."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from itertools import count
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from scripts import learning, learning_after_turn, learning_retries, runtime
from scripts import learning_timing as clock, learning_timing_store as store, learning_timing_background as background
from scripts.utils import digest, write_json
from tests import test_learning_outcome_journal as fixture


class BackgroundTimingTest(unittest.TestCase):
    def setUp(self):
        self.f = fixture.JournalTest()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.config = {**self.f.config, 'continuous_v1': True,
                       'learning_permissions': {'capture': True, 'background': True}}
        self.boot = self.enterContext(patch.object(clock, 'boot_id', return_value='1' * 64))
        self.now = self.enterContext(patch.object(clock, 'now_ms', return_value=100))
        self.db = self.enterContext(learning.connection(self.config))
        learning_after_turn.ensure_schema(self.db)
        self.db.execute("""INSERT INTO after_turn_queue
                         (witness,topic,row_ids,source_harness,source_session,source_turn,created_at,updated_at)
                         VALUES ('secret-queue','private','[]','codex','a','b','never','never')""")
        store.queued(self.db, 'after', 1)
        self.db.commit()
        self.output = self.f.home / 'fake-result'
        self.index = count(1)
        self.calls = []
        self.runner = self.enterContext(patch.object(runtime, '_run_once', side_effect=self.run_once))
        self.sleep = self.enterContext(patch('scripts.learning_retries.time.sleep'))
        self.now.return_value = 140
        self.responses = ['completed']

    def work(self, **kw):
        return background.job(self.db, self.config, 'reflect', 'after', 1, **kw)

    def invoke(self, path=None):
        return runtime.run_model('private-prompt', path or self.output, 'local/test', mode='optimizer',
                                 harness='opencode')

    def run_once(self, prompt, output, model, **kwargs):
        n = next(self.index)
        out = Path(output)
        out.mkdir()
        state = self.responses[min(n, len(self.responses)) - 1]
        run_id = f'{n:032x}'
        background.launched({'run_id': run_id, 'harness': 'opencode', 'operation': 'run',
                             'mode': 'optimizer', 'model': {'provider': 'local', 'id': 'test'}})
        self.calls.append((n, state))
        if state == 'interrupted':
            raise KeyboardInterrupt
        start = 200 + (n - 1) * 200
        req = {'clock': 'monotonic', 'start_ms': start, 'end_ms': start+100, 'fragments_ms': [start+5, start+75],
               'prompt': prompt, 'provider': 'untrusted'}
        if state == 'preflight_error':
            req = None
        write_json(out/'timing.json', {'request': req})
        write_json(out/'usage.json', {'executor': {'tokens': {'input': 6, 'output': 3, 'cache': {'read': 0}}}})
        result = {'status': state, 'run_id': run_id, 'harness': 'opencode', 'prompt_id': f'private-prompt-{n}',
                  'evidence_hashes': {k: digest(out/k) for k in ('timing.json', 'usage.json')}}
        if state == 'preflight_error':
            result['error_code'] = 'service_unavailable'
        if state == 'bad_receipt':
            (out/'timing.json').write_text('{"request":{"clock":"monotonic","start_ms":1}}')
        if state == 'rate_limited':
            result['error'] = '429 private-error'
        return result

    def status(self):
        return store.status(self.db)

    def test_real_worker_uses_first_enqueue_and_releases_samples_with_evidence(self):
        from tests.test_learning_continuous import ContinuousTests
        from scripts import learning_worker

        actual = runtime.run_model
        suite = ContinuousTests()
        self.addCleanup(suite.doCleanups)
        case = suite.fixture(policy={'auto_apply': False})
        case.decision = 'skip'
        case.batch()
        deadline = case.db.execute('SELECT next_due_at FROM learning_automation_schedule').fetchone()[0]
        self.now.return_value = 75
        suite.send(case, 'complex', 10)
        self.now.return_value = 130
        self.assertFalse(suite.send(case, 'complex', 10))
        self.assertEqual(learning_after_turn.status(case.db)['pending'], 1)
        self.assertEqual(case.db.execute("SELECT queued_ms FROM request_queue WHERE source='after'").fetchone()[0], 75)

        def reply(prompt, output, model, **kwargs):
            result = case.propose(prompt, output, model, **kwargs)
            background.launched({'operation': 'run', 'run_id': 'a' * 32, 'harness': 'codex',
                                 'model': {'id': 'offline-test-model'}})
            path = output / 'timing.json'
            write_json(path, {'request': {'clock': 'monotonic', 'start_ms': 200, 'end_ms': 350}})
            return {**result, 'run_id': 'a' * 32, 'harness': 'codex', 'evidence_hashes': {'timing.json': digest(path)}}

        with patch.object(runtime, 'run_model', actual), patch.object(runtime, '_run_once', side_effect=reply):
            self.assertEqual(learning_worker.work(case.config)['status'], 'done')
            self.assertEqual(learning_worker.work(case.config)['status'], 'not_due')
        self.assertEqual(case.calls, ['reflect'])
        self.assertEqual(learning_after_turn.status(case.db)['attempts_24h'], 1)
        self.assertEqual(deadline, case.db.execute('SELECT next_due_at FROM learning_automation_schedule').fetchone()[0])
        report = store.status(case.db)
        self.assertEqual(report['background']['count'], 1)
        self.assertEqual(report['groups'][0]['operation'], 'reflect')
        self.assertEqual(report['background']['metrics']['queue_wait_ms']['p50'], 125)
        self.assertEqual(report['background']['metrics']['dispatch_wait_ms']['p50'], 70)
        self.assertEqual(report['background']['metrics']['duration_ms']['p50'], 150)
        case.db.execute("DELETE FROM messages WHERE turn='complex'")
        self.assertEqual(store.status(case.db)['background']['count'], 0)
        self.assertFalse(case.db.execute('SELECT 1 FROM request_inputs').fetchone())

    def test_forced_periodic_review_expires_with_its_selected_training_record(self):
        from scripts import learning_periodic as periodic, learning_worker
        from tests.test_learning_periodic import PeriodicReviewTest

        audit = PeriodicReviewTest()
        self.addCleanup(audit.doCleanups)
        audit.setUp()
        audit.policy['automation'].update(continuous_learning={'curator': False}, auto_apply=False)
        audit.enroll()
        version = audit.publish('Use the word correct.')['candidate_hash']
        config = learning.config_for(audit.project)
        with learning.connection(config) as db:
            learning.record(db, 'training', 'fixture-skill', version, 'session', 'codex', 's', 'task',
                            'task', 'train', 'correction', 'Preserve the expected rule.', reproducible=True)
            selected = db.execute("SELECT id FROM evidence WHERE witness='training'").fetchone()[0]
            db.commit()

        def run_item(config, db, plan, entry, *args):
            self.assertEqual([item['id'] for item in plan['evidence']], [f'evidence:{selected}'])
            self.invoke()
            entry['status'] = 'audited'
            return False

        persisted = []
        persist = background._persist

        def observe(*args, **kwargs):
            with closing(sqlite3.connect(config['state'] / 'journal.sqlite')) as other:
                persisted.append(other.execute('SELECT status FROM periodic_review_batches').fetchone()[0])
            return persist(*args, **kwargs)

        with (patch.object(periodic, '_review_item', side_effect=run_item), patch.object(learning_worker, 'wake'),
              patch.object(background, '_persist', side_effect=observe)):
            report = learning_worker.work(config, periodic_review_now=True)
        self.assertEqual(report['periodic_review']['items'][0]['status'], 'audited')
        self.assertTrue(persisted)
        self.assertEqual({'handled'}, set(persisted))
        with learning.connection(config) as db:
            self.assertEqual(store.status(db)['background']['count'], 1)
            db.execute("DELETE FROM evidence WHERE id=?", (selected,))
            self.assertEqual(store.status(db)['background']['count'], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM periodic_review_batches').fetchone()[0], 1)
            self.assertFalse(db.execute('SELECT 1 FROM request_inputs').fetchone())

    def test_existing_retry_and_budget_are_unchanged_and_every_dispatch_has_an_identity(self):
        self.responses = ['rate_limited', 'completed']
        with self.work(), learning_retries.retry_policy(self.config, self.db, 1):
            self.assertEqual(self.invoke()['status'], 'completed')
        self.assertEqual(self.calls, [(1, 'rate_limited'), (2, 'completed')])
        self.sleep.assert_called_once_with(2)
        r = self.status()['background']
        self.assertEqual(r['count'], 2)
        self.assertEqual(r['sent'], 2)
        self.assertEqual(r['admitted'], 2)
        self.assertEqual(r['admission_unknown'], 0)
        self.assertEqual(r['runner_retries'], 1)
        self.assertEqual(r['throttled']['sum'], 1)
        self.assertEqual(r['usage']['input_tokens']['sum'], 12)
        self.assertEqual(r['metrics']['duration_ms']['p50'], 100)
        self.assertEqual(r['metrics']['queue_wait_ms']['p50'], 200)
        self.assertIsNone(self.db.execute('SELECT * FROM after_turn_attempts').fetchone())
        data = str([tuple(row) for row in self.db.execute('SELECT * FROM request_timings')])
        for raw in ('private-', 'local', 'untrusted', 'secret-queue', str(self.output)):
            self.assertNotIn(raw, data)
        self.db.execute('DELETE FROM after_turn_queue')
        self.assertEqual(self.status()['background']['count'], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM request_queue').fetchone()[0], 0)

    def test_no_active_job_or_no_consent_creates_no_sample(self):
        self.invoke()
        with self.work(), patch.object(runtime, '_run_once', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.invoke()
        revoked = {**self.config, 'learning_permissions': {'capture': False}}
        with self.work(reload_config=lambda: revoked):
            self.invoke(self.output.with_name('revoked'))
        self.assertEqual(self.status()['background']['count'], 0)

    def _persisted(self):
        with closing(sqlite3.connect(self.f.path)) as db:
            return tuple(db.execute('SELECT (SELECT count(*) FROM request_timings), '
                                    '(SELECT count(*) FROM request_inputs), '
                                    '(SELECT topic FROM after_turn_queue WHERE id=1)').fetchone())

    def _messages(self):
        self.f.turn('inputs')
        return [dict(harness='codex', session='s', turn='inputs')]

    def test_withdrawal_at_owner_stops_before_inputs_and_does_not_repeat_the_call(self):
        sources = self._messages()
        statements = []

        def observe(sql):
            if statements or sql.startswith('SELECT 1 FROM after_turn_queue'):
                statements.append(sql)

        self.db.set_trace_callback(observe)
        with self.work(rows=sources, reload_config=lambda: None if statements else self.config):
            result = self.invoke()
        self.db.set_trace_callback(None)
        self.assertEqual('completed', result['status'])
        self.assertEqual([(1, 'completed')], self.calls)
        self.assertTrue(statements)
        self.assertFalse(any('messages' in sql or sql.startswith('INSERT') for sql in statements))
        self.assertEqual((0, 0, 'private'), self._persisted())
        self.assertFalse(self.db.in_transaction)

    def test_unavailable_grant_after_input_write_rolls_back_all_samples(self):
        from scripts.learning_scheduler_registry import EnrollmentUnavailable

        sources = self._messages()
        writes = []

        def recheck():
            if writes:
                raise EnrollmentUnavailable
            return self.config

        self.db.set_trace_callback(lambda sql: writes.append(sql) if 'INTO request_inputs' in sql else None)
        with self.work(rows=sources, reload_config=recheck):
            self.invoke()
            self.invoke(self.output.with_name('second'))
        self.db.set_trace_callback(None)
        self.assertEqual(1, len(writes))
        self.assertFalse(self.db.in_transaction)
        self.assertEqual((0, 0, 'private'), self._persisted())
        self.assertEqual([(1, 'completed'), (2, 'completed')], self.calls)

    def test_pending_result_is_committed_before_measurement_and_rechecked_after_wait(self):
        sources = self._messages()
        for finish in ('rollback', 'withdrawn', 'approved'):
            with self.subTest(finish=finish):
                pending = []
                policy = self.config
                with self.work(rows=sources, reload_config=lambda: policy, after_commit=pending):
                    self.invoke(self.output.with_name(finish))
                    self.db.execute('UPDATE after_turn_queue SET topic=?', (finish,))
                self.assertTrue(self.db.in_transaction)
                self.assertFalse(self.db.execute('SELECT 1 FROM request_timings').fetchone())
                self.assertNotEqual(finish, self._persisted()[2])
                if finish == 'rollback':
                    self.db.rollback()
                    self.assertEqual((0, 0, 'private'), self._persisted())
                    continue
                if finish == 'withdrawn':
                    policy = None
                self.db.commit()
                flush, = pending
                flush()
                counts = (0, 0) if policy is None else (1, 2)
                self.assertEqual((*counts, finish), self._persisted())
        self.db.execute("DELETE FROM messages WHERE turn='inputs'")
        self.db.commit()
        self.assertEqual((0, 0, 'approved'), self._persisted())

    def test_an_unrelated_transaction_cannot_commit_optional_samples(self):
        self.db.execute("UPDATE after_turn_queue SET topic='caller'")
        with self.work(reload_config=lambda: self.config):
            self.invoke()
        self.assertTrue(self.db.in_transaction)
        self.assertEqual((0, 0, 'private'), self._persisted())
        self.db.commit()
        self.assertEqual((0, 0, 'caller'), self._persisted())

    def test_journal_route_must_still_approve_even_if_local_policy_is_unchanged(self):
        from scripts.learning_scheduler_registry import InspectionStopped

        owners = []

        def check_route():
            if owners:
                raise InspectionStopped

        def withdraw(sql):
            if sql.startswith('SELECT 1 FROM after_turn_queue'):
                owners.append(sql)

        with store.recording(self.db, self.config, check=check_route):
            self.db.set_trace_callback(withdraw)
            with self.work(reload_config=lambda: self.config):
                result = self.invoke()
            self.db.set_trace_callback(None)
        self.assertEqual('completed', result['status'])
        self.assertEqual(1, len(owners))
        self.assertEqual((0, 0, 'private'), self._persisted())
        self.assertFalse(self.db.in_transaction)
        with self.work(reload_config=lambda: self.config):
            self.invoke(self.output.with_name('local'))
        self.assertEqual((1, 0, 'private'), self._persisted())
        self.assertEqual([(1, 'completed'), (2, 'completed')], self.calls)

    def test_later_home_wake_still_needs_the_originating_project(self):
        from scripts import learning_home
        from tests import test_learning_home_task_route as routes
        from tests.test_learning_home_intake import staged

        def configure(path, value):
            if Path(path).name == learning.CONFIG.name:
                value['automation']['auto_apply'] = False
            write_json(path, value)

        with patch.object(routes, 'write_json', side_effect=configure), staged() as (case, _):
            receipt, = case.receive()
            rows = case.owner_rows()
            marker = case.config['state'] / 'enabled'
            original = marker.read_bytes()
            # A later wake opens only the Home journal, without the intake connection.
            with learning.connection(case.owner, worker=True) as db:
                for revoke in (True, False):
                    with (runtime.model_inputs(),
                          background.job(db, case.owner, 'reflect', 'after', receipt['queue_id'],
                                         rows=rows, origin='observations')):
                        self.assertTrue(learning_home.guard_routes(case.owner, rows))
                        self.invoke(self.output.with_name(f'route-{revoke}'))
                        if revoke:
                            marker.unlink()
                    self.assertTrue((case.owner['state'] / 'enabled').is_file())
                    self.assertEqual(int(not revoke), store.status(db)['background']['count'])
                    if revoke:
                        marker.write_bytes(original)
        self.assertEqual([(1, 'completed'), (2, 'completed')], self.calls)

    def test_policy_replacement_stops_the_current_and_remaining_periodic_items(self):
        from scripts import learning_periodic_schedule as schedule

        self.f.turn('trigger')
        self.assertTrue(schedule.enqueue_completed_turn(self.db, self.config, 'codex', 's', 'trigger'))
        task = schedule.active_batch(self.db)
        self.db.commit()
        new = {**self.config, 'approval': {'replacement': {}}}
        writes = []

        def observe(sql):
            if 'INTO request_timings' in sql:
                writes.append(sql)

        self.db.set_trace_callback(observe)
        with background.job(self.db, self.config, 'periodic', 'periodic', task['id'], rows=[task],
                            origin='periodic', reload_config=lambda: new if writes else self.config):
            for i in range(2):
                with background.periodic_plan(self.db, {}):
                    self.invoke(self.output.with_name(f'plan-{i}'))
        self.db.set_trace_callback(None)
        self.assertEqual(1, len(writes))
        self.assertEqual((0, 0, 'private'), self._persisted())
        self.assertEqual([(1, 'completed'), (2, 'completed')], self.calls)

    def test_sqlite_waits_recheck_approval_and_leave_no_pending_commit(self):
        sources = self._messages()
        self.db.execute('PRAGMA busy_timeout=500')
        for lock in ('writer', 'reader'):
            for revoke in (True, False):
                with self.subTest(lock=lock, revoke=revoke), closing(sqlite3.connect(self.f.path)) as other:
                    self.db.execute('DELETE FROM request_timings')
                    self.db.commit()
                    other.execute('BEGIN IMMEDIATE' if lock == 'writer' else 'BEGIN')
                    other.execute('SELECT * FROM request_timings').fetchall()
                    self.sleep.reset_mock()
                    self.sleep.side_effect = lambda _: other.rollback()

                    def reload_config():
                        return None if revoke and not other.in_transaction else self.config

                    with self.work(rows=sources, reload_config=reload_config):
                        self.invoke(self.output.with_name(f'{lock}-{revoke}'))
                    self.sleep.assert_called_once()
                    self.assertFalse(self.db.in_transaction)
                    self.assertEqual(500, self.db.execute('PRAGMA busy_timeout').fetchone()[0])
                    expected = (0, 0, 'private') if revoke else (1, 2, 'private')
                    self.assertEqual(expected, self._persisted())
        self.assertEqual(4, len(self.calls))

    def test_expired_commit_wait_cannot_publish_timing_on_a_later_commit(self):
        self.db.execute('PRAGMA busy_timeout=0')
        with closing(sqlite3.connect(self.f.path)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM request_timings').fetchall()
            with self.work(reload_config=lambda: self.config):
                result = self.invoke()
            reader.rollback()
        self.assertEqual('completed', result['status'])
        self.assertFalse(self.db.in_transaction)
        self.db.execute("UPDATE after_turn_queue SET topic='later'")
        self.db.commit()
        self.assertEqual((0, 0, 'later'), self._persisted())
        self.assertEqual([(1, 'completed')], self.calls)

    def test_lost_message_rejects_the_whole_input_set(self):
        sources = self._messages()
        with self.work(rows=sources, reload_config=lambda: self.config):
            self.invoke()
            self.db.execute("DELETE FROM messages WHERE turn='inputs' AND role='user'")
            self.db.commit()
        self.assertEqual((0, 0, 'private'), self._persisted())

    def test_unavailable_initial_timing_policy_preserves_the_completed_result(self):
        from scripts.learning_scheduler_registry import EnrollmentUnavailable

        def unavailable():
            raise EnrollmentUnavailable

        with self.work(reload_config=unavailable):
            result = self.invoke()
        self.assertEqual('completed', result['status'])
        self.assertEqual([(1, 'completed')], self.calls)
        self.assertEqual((0, 0, 'private'), self._persisted())

    def test_runner_preflight_label_cannot_override_the_actual_dispatch_boundary(self):
        for index, (client, session, dispatched, outcome) in enumerate((
            ('codex', None, True, 'error'), ('opencode', 'session', True, 'error'),
            ('opencode', 'session', False, 'not_sent'), ('codex', None, False, 'not_sent'),
            ('codex', None, True, 'timeout'), ('opencode', 'session', True, 'cancelled'),
            ('hermes', None, False, 'not_sent'), ('hermes', None, True, 'error'),
        )):
            with self.subTest(client=client, outcome=outcome):
                self.db.execute('DELETE FROM request_timings')
                self.db.commit()
                run_id = f'{index:032x}'
                dest = self.output.with_name(f'case-{index}')
                dest.mkdir()
                request = {'clock': 'monotonic', 'start_ms': 180, 'outcome': outcome} if dispatched else None
                write_json(dest / 'timing.json', {'request': request, 'no_dispatch': client == 'hermes' and not dispatched})

                state = 'runner_error' if client == 'hermes' else 'preflight_error'

                def rejected(*args, **kwargs):
                    background.launched({'operation': 'run', 'run_id': run_id, 'harness': client,
                                         'model': {'id': 'test'}})
                    return {'status': state, 'session_id': session, 'run_id': run_id,
                            'harness': client, 'evidence_hashes': {'timing.json': digest(dest / 'timing.json')}}

                with self.work(), patch.object(runtime, '_run_once', side_effect=rejected):
                    result = self.invoke(dest)
                self.assertEqual(result['status'], state)
                r = self.status()['background']
                self.assertEqual(r['sent'], int(dispatched))
                self.assertEqual(r['admitted'], 0)
                self.assertEqual(r['admission_unknown'], int(dispatched))
                self.assertEqual(r['outcomes'], {outcome: 1})
                self.assertEqual(r['metrics']['queue_wait_ms']['p50'], 80 if dispatched else None)
                self.assertIsNone(r['metrics']['duration_ms']['p50'])

    def _missing_receipts(self, states, *, rejected):
        for role in ('user', 'assistant'):
            self.now.return_value = 100 if role == 'user' else 150
            self.assertTrue(learning.observe(self.f.project, 'codex', 's', 'startup', role, 'test', [],
                                             capture_facts={'journal': {'timing': {'live': True}}}))
        for index, state in enumerate(states):
            dest = self.output.with_name(f'missing-{index}')
            dest.mkdir()
            write_json(dest / 'timing.json', {'request': None, 'no_dispatch': True} if rejected else {'request': None})

            def failed(*args, **kwargs):
                rid = f'{index:032x}'
                background.launched({'operation': 'run', 'run_id': rid, 'harness': 'hermes', 'model': {}})
                return {'status': state, 'run_id': rid, 'harness': 'hermes',
                        'evidence_hashes': {'timing.json': digest(dest / 'timing.json')}}

            with self.work(), patch.object(runtime, '_run_once', side_effect=failed):
                self.invoke(dest)
        return self.status()

    def test_missing_hermes_receipts_are_inconclusive_without_a_gateway_rejection(self):
        data = self._missing_receipts(('runner_error', 'timeout', 'cancelled'), rejected=False)
        self.assertEqual(data['background']['outcomes'], {'error': 1, 'timeout': 1, 'cancelled': 1})
        self.assertEqual(data['background']['sent'], 0)
        self.assertEqual(data['background']['dispatch_unknown'], 3)
        for key in ('capture_overlap', 'delivery_overlap', 'native_overlap'):
            self.assertEqual(data[key]['unknown_pairs'], 3)

    def test_verified_startup_timeout_preserves_the_failure_and_does_not_invent_a_request(self):
        data = self._missing_receipts(('timeout', 'cancelled'), rejected=True)
        self.assertEqual(data['background']['outcomes'], {'timeout': 1, 'cancelled': 1})
        self.assertEqual(data['background']['sent'], 0)
        self.assertEqual(data['background']['dispatch_unknown'], 0)
        self.assertEqual(data['capture_overlap']['unknown_pairs'], 0)

    def test_confirmed_preflight_never_creates_a_pair_but_unknown_dispatch_does(self):
        for role in ('user', 'assistant'):
            self.now.return_value = 100 if role == 'user' else 150
            self.assertTrue(learning.observe(self.f.project, 'codex', 's', 'foreground', role, 'test', [],
                                             capture_facts={'journal': {'timing': {'live': True}}}))
        self.responses = ['preflight_error', 'interrupted']
        with self.work():
            self.invoke()
        self.assertEqual(self.status()['background']['outcomes'], {'not_sent': 1})
        for key in ('capture_overlap', 'delivery_overlap', 'native_overlap'):
            self.assertEqual(self.status()[key]['unknown_pairs'], 0)
            self.assertEqual(self.status()[key]['comparable_pairs'], 0)
        with self.assertRaises(KeyboardInterrupt), self.work():
            self.invoke(self.output.with_name('unknown-dispatch'))
        self.assertEqual(self.status()['background']['count'], 2)
        for key in ('capture_overlap', 'delivery_overlap', 'native_overlap'):
            self.assertEqual(self.status()[key]['unknown_pairs'], 1)

    def test_preflight_has_no_dispatch_usage_or_spent_attempt(self):
        self.responses = ['preflight_error']
        with self.work(), learning_retries.retry_policy(self.config, self.db, 1):
            self.assertEqual(self.invoke()['status'], 'preflight_error')
        data = self.status()['background']
        self.assertEqual(data['sent'], 0)
        self.assertEqual(data['admitted'], 0)
        self.assertEqual(data['admission_unknown'], 0)
        self.assertEqual(data['outcomes'], {'not_sent': 1})
        self.assertIsNone(data['usage']['input_tokens']['sum'])
        self.assertIsNone(data['metrics']['queue_wait_ms']['p50'])

    def test_service_wait_keeps_the_unsent_sample_after_releasing_the_attempt(self):
        self._service_wait(early=True)

    def test_scheduled_service_wait_keeps_the_unsent_sample_before_leaving_the_batch(self):
        self._service_wait(early=False)

    def _service_wait(self, *, early):
        from scripts import learning_worker
        from tests.test_learning_continuous import ContinuousTests

        run_model = runtime.run_model
        suite = ContinuousTests()
        self.addCleanup(suite.doCleanups)
        case = suite.fixture(policy={'auto_apply': False,
                                     'scheduler': {'enabled': True, 'retry_transient_errors': True}})
        if early:
            case.batch()
        suite.send(case, 'complex', 10)

        def unavailable(prompt, output, model, **kwargs):
            output.mkdir(parents=True, exist_ok=True)
            background.launched({'operation': 'run', 'run_id': 'a' * 32, 'harness': 'codex', 'model': {}})
            result = {'status': 'preflight_error', 'error_code': 'service_unavailable',
                      'run_id': 'a' * 32, 'harness': 'codex'}
            write_json(output / 'run.json', result)
            return result

        with (patch.object(runtime, 'run_model', run_model),
              patch.object(runtime, '_run_once', side_effect=unavailable) as runner):
            report = learning_worker.work(case.config)
        runner.assert_called_once()
        self.assertEqual('service_unavailable', report['status'])
        queue = learning_after_turn.status(case.db)
        self.assertEqual(0, queue['attempts_24h'])
        if early:
            self.assertEqual(1, queue['pending'])
        else:
            item, = case.db.execute("SELECT status FROM learning_batch_items WHERE operation='reflect'")
            self.assertEqual('pending', item[0])
        self.assertEqual({'not_sent': 1}, store.status(case.db)['background']['outcomes'])

    def test_changed_boot_and_tampered_receipt_do_not_invent_durations(self):
        self.boot.return_value = '2' * 64
        self.responses = ['completed', 'bad_receipt']
        with self.work():
            self.invoke()
            self.invoke(self.output.with_name('tampered'))
        group = self.status()['background']
        self.assertIsNone(group['metrics']['queue_wait_ms']['p50'])
        self.assertEqual(group['metrics']['duration_ms']['known'], 1)

    def test_threaded_job_uses_parent_journal_and_separates_live_overlap_from_streaming(self):
        self.f.turn('outside')
        with self.work(), ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(copy_context().run, self.invoke, self.output.with_name(f'job-{i}')) for i in range(2)]
            for job in jobs:
                self.assertEqual(job.result()['status'], 'completed')
        self.assertEqual(self.status()['background']['count'], 2)
        self.assertEqual(self.status()['foreground']['count'], 0)
        self.assertEqual(self.status()['native_overlap']['comparable_pairs'], 0)

    def test_foreground_and_codex_runner_share_only_verified_resource_and_boot(self):
        meta = {'client': 'codex_cli', 'timing': {'live': True}}
        for role in ('user', 'assistant'):
            if role == 'assistant':
                self.now.return_value = 420
                meta['timing'].update(clock='monotonic', start_ms=120, end_ms=400,
                                      fragments_ms=[165, 230, 349], provider='local')
            self.assertTrue(learning.observe(self.f.project, 'codex', 's', 'joint', role, 'test', [],
                                             capture_facts={'journal': meta}))
        reading = {'clock': 'monotonic', 'start_ms': 180, 'end_ms': 275,
                   'provider_digest': store._tag('provider', 'local'), 'fragments_ms': [201, 248]}
        self.output.mkdir()
        write_json(self.output/'timing.json', {'request': reading})
        receipt = {'harness': 'codex', 'run_id': 'a' * 32, 'status': 'completed',
                   'evidence_hashes': {'timing.json': digest(self.output/'timing.json')}}

        def reply(*args, **kwargs):
            background.launched({**receipt, 'operation': 'run', 'model': {'id': 'test'}})
            return receipt

        self.now.return_value = 150
        with self.work(), patch.object(runtime, '_run_once', side_effect=reply):
            self.invoke()
            self.invoke()
        r = self.status()
        self.assertEqual(r['background']['count'], 1)
        self.assertEqual(r['native_overlap']['streams_when_overlapping']['interleaved'], 1)
        self.assertEqual(r['native_overlap']['overlap_ms_when_positive']['p50'], 95)
        self.assertEqual(r['native_overlap']['resource_pairs'], {'same': 1})
        self.assertEqual(r['capture_overlap']['overlapping_pairs'], 1)
        self.assertNotIn('streams_when_overlapping', r['capture_overlap'])

    def test_scheduled_review_items_expire_independently_on_source_changes(self):
        from scripts import learning_periodic_schedule as schedule

        self.f.turn('trigger')
        self.f.turn('reviewed')
        self.f.turn('unrelated')
        batch = schedule.enqueue_completed_turn(self.db, self.config, 'codex', 's', 'trigger')
        self.assertTrue(batch)
        task = schedule.active_batch(self.db)
        selected = {}
        for turn in ('reviewed', 'unrelated'):
            selected[turn] = self.db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,"
                "independent,excerpt,details) VALUES(?, 'codex','s',?,'correction','t','one','v',?, 'note','{}')",
                (turn, turn, turn)).lastrowid
        reviewed, other = selected.values()
        self.db.commit()
        with background.job(self.db, self.config, 'periodic', 'periodic', task['id'], rows=[task], origin='periodic'):
            for index, plan in enumerate((
                {'evidence': [{'id': f'observation:{reviewed}'}]},
                {'experience_sources': [other]},
                {'evidence': [{'id': 'evidence:999999'}]},
            )):
                with background.periodic_plan(self.db, plan):
                    self.invoke(self.output.with_name(f'plan-{index}'))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.status()['background']['count'], 2)
        self.db.execute("DELETE FROM messages WHERE turn='reviewed'")
        self.assertEqual(self.status()['background']['count'], 1)
        self.db.execute("DELETE FROM observations WHERE id=?", (other,))
        self.assertEqual(self.status()['background']['count'], 0)
        self.assertFalse(self.db.execute("SELECT 1 FROM request_inputs").fetchone())

    def test_delivery_on_direct_and_relative_clocks_preserves_the_native_report(self):
        def open_turn(turn, anchor, *, boot='1'):
            self.boot.return_value = boot * 64
            self.now.return_value = 140
            meta = {'client': 'opencode', 'timing': {'live': True}}
            for role in ('user', 'assistant'):
                if role == 'assistant':
                    self.now.return_value = 510
                    meta['timing'].update(clock='wall', start_ms=9000, end_ms=9300,
                                          fragments_ms=[9020, 9280], delivery=anchor)
                self.assertTrue(learning.observe(self.f.project, 'opencode', 's', turn, role, 'test', [],
                                                 capture_facts={'journal': meta}))

        with self.work():
            self.invoke()  # monotonic 200–300 ms, fragments at 205 and 275
        open_turn('absolute', {'start_ms': 100, 'end_ms': 400, 'fragments_ms': [160, 260]})
        open_turn('bounded', {'start_ms': 10, 'end_ms': 260, 'fragments_ms': [80, 200],
                              'anchor_before_ms': 30, 'anchor_after_ms': 50})
        open_turn('ambiguous', {'start_ms': 10, 'end_ms': 300, 'fragments_ms': [125, 126],
                                'anchor_before_ms': 20, 'anchor_after_ms': 120})
        open_turn('invalid', {'start_ms': 10, 'end_ms': 100, 'fragments_ms': [80, 99],
                              'anchor_before_ms': 20})
        open_turn('another-boot', {'start_ms': 100, 'end_ms': 400, 'fragments_ms': [160, 260]}, boot='2')
        result = self.status()
        self.assertEqual(result['foreground']['metrics']['first_text_latency_ms']['p50'], 20)
        self.assertEqual(result['native_overlap']['comparable_pairs'], 0)
        self.assertEqual(result['capture_overlap']['overlapping_pairs'], 4)
        delivery = result['delivery_overlap']
        self.assertEqual(delivery['overlapping_pairs'], 3)
        self.assertEqual(delivery['unknown_pairs'], 2)
        self.assertEqual(delivery['streams_when_overlapping'], {'interleaved': 2, 'separate': 0, 'unknown': 1})
        self.assertNotIn('anchor_before_ms', str([row[0] for row in self.db.execute("SELECT sample FROM request_timings")]))
        self.db.execute("DELETE FROM messages WHERE turn='bounded'")
        self.assertEqual(self.status()['delivery_overlap']['streams_when_overlapping']['interleaved'], 1)

    def test_cancellation_keeps_launch_unknown_without_a_confirmed_terminal(self):
        self.responses = ['interrupted']
        with self.assertRaises(KeyboardInterrupt), self.work():
            self.invoke()
        r = self.status()['background']
        self.assertEqual(r['outcomes'], {'cancelled': 1})
        self.assertEqual(r['sent'], 0)
        self.assertIsNone(r['metrics']['duration_ms']['p50'])
