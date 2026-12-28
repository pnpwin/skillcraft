import json
import os
from contextlib import contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_home, learning_reflection, learning_tasks
from scripts.learning_observations import write_observation
from scripts.utils import tree_hash, write_json


def finalize_reflection(prompt, output, model, *, harness, mode, lesson_id, output_schema, text_only=False, **kwargs):
    """Save the parent receipt for a synthetic response that must survive a restart."""
    from scripts.compliance import runner_hash
    from scripts.runtime import model_ref
    from scripts.utils import digest

    identity = {'run_id': os.urandom(16).hex(), 'model': model_ref(model, harness), 'harness': harness, 'mode': mode}
    write_json(output / 'request.json', {
        **identity, 'operation': 'run', 'prompt': prompt, 'output': str(output), 'lesson_id': lesson_id,
        'output_schema': output_schema, 'text_only': text_only,
    })
    write_json(output / 'run.json', {
        **identity, 'status': 'completed', 'runner_hash': runner_hash(harness),
        'evidence_hashes': {name: digest(output / name) for name in ('request.json', 'response.txt')},
    })


class HomeTaskRouteTest(unittest.TestCase):
    RULE = 'Capture stdout, stderr, and exit status. Describe which findings remain uncertain after a timeout.'
    CONDITION = 'When running shell diagnostics with incomplete command output'

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = root / 'home'
        self.project = root / 'project'
        self.name = 'shell-probe'
        self.source = self.home / '.agents' / 'skills' / self.name
        self.source.mkdir(parents=True)
        (self.source / 'SKILL.md').write_text(
            '---\nname: shell-probe\ndescription: Diagnose shell commands and check results.\n---\n\nCheck output.\n')
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {learning.INTERNAL: '0'}))
        self.real_wake = learning.wake
        self.wake = self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch('scripts.learning_scheduler.ensure_fallback', return_value=False))
        self.enterContext(patch('scripts.learning_scheduler._launchagent_active', return_value=False))
        self.enterContext(patch('scripts.learning_agent_lifecycle.scheduler_mode', return_value='standard'))
        self.timer = self.enterContext(patch('scripts.learning_scheduler._start_idle_timer'))
        for directory, scope in ((self.home, 'home'), (self.project, 'project')):
            write_json(directory / learning.CONFIG, {
                'schema_version': 1, 'selection': 'all', 'enabled': True, 'scope': scope,
                'automation': {'reflect': True, 'improve': True, 'auto_apply': True,
                               'ab_before_apply': False, 'harnesses': {'codex': {'model': 'gpt-test'}}},
            })
            with redirect_stdout(StringIO()):
                self.assertEqual(learning.main(['enable', str(directory)]), 0)
        self.owner = learning.config_for(self.home)
        self.config = learning.config_for(self.project)
        self.receipt = self.source, tree_hash(self.source)

    def stage(self, identity='first', *, rule=RULE, verified=True, inputs=None):
        target = learning_home.task_target(self.config, self.name, self.receipt)
        with learning.connection(self.config) as db:
            db.execute(learning_reflection.SCHEMA)
            task_ids, results = [], {}
            for idx in range(inputs if inputs is not None else (2 if verified else 1)):
                proof = str(idx) * 64
                details = {'prompt': 'Private project request', 'answer': 'Private project answer'}
                if verified:
                    details['native_result'] = {'proof_hash': proof}
                write_observation(db, 'codex', identity, str(idx), 'observed', 'task', 'shell',
                                  f'separate-input-{idx}', details=details)
                task_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
                task_ids.append(task_id)
                if verified:
                    results[str(task_id)] = proof
            rows = db.execute('SELECT * FROM observations WHERE id IN (SELECT value FROM json_each(?))',
                              (json.dumps(task_ids),)).fetchall()
            lesson = {'lesson_id': identity.encode().hex().ljust(64, '0'), 'source_ids': task_ids,
                      'task_results': results, 'status': 'routed_to_home', 'name': self.name,
                      'rule': rule, 'applies_when': self.CONDITION}
            lesson['task_evidence'] = [{'id': idx} for idx in task_ids]
            with (patch.object(learning_tasks, 'validate'),
                  patch('scripts.learning_route_proof.assess', return_value={'fixture': True})):
                witness = learning_home.stage_task_lesson(db, self.config, target, lesson, rows, lesson)
            lesson['home_witness'] = witness
            learning_reflection._persist(db, lesson['lesson_id'], 'shell', rows, lesson)
        return witness

    def receive(self):
        with patch('scripts.learning_home.verify_task_review'):
            return learning_home.receive_task_lessons(self.owner, self.project)

    def owner_rows(self):
        with learning.connection(self.owner) as db:
            return db.execute('SELECT * FROM observations').fetchall()

    def test_owner_receives_only_minimized_inference_and_suppresses_duplicate_delivery(self):
        first = self.stage()
        second = self.stage('second')
        self.assertEqual(self.owner_rows(), [])
        learning_home.wake_task_destination(self.config)
        self.wake.assert_called_once_with(self.owner, home_lesson_origin=self.project)
        outcomes = self.receive()
        self.assertEqual([(item['witness'], item['status']) for item in outcomes],
                         [(first, 'received'), (second, 'duplicate')])
        rows = self.owner_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['kind'], learning_home.TASK_KIND)
        self.assertNotIn('Private project', rows[0]['details'])
        self.assertNotIn('task_results', rows[0]['details'])
        evidence = learning_reflection.early_evidence(rows[0])
        self.assertEqual(evidence['kind'], 'cross_scope_inference')
        self.assertEqual(evidence['request'], self.CONDITION)
        self.assertEqual(evidence['feedback'], self.RULE)
        learning_home.validate_routes(self.owner, rows)
        self.assertEqual(self.receive()[0]['queue_id'], outcomes[0]['queue_id'])
        learning_home.wake_task_destination(self.config)
        self.assertEqual(self.wake.call_count, 1)

    def test_busy_home_retries_one_witness_after_unlock(self):
        self.stage('unrelated')
        self.busy_delivery(self.stage('selected'))

    def test_busy_home_retries_normal_outbox_after_unlock(self):
        self.stage('ordinary')
        self.busy_delivery(None)

    def busy_delivery(self, witness):
        import fcntl
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from scripts.learning_worker import project_lock

        busy = Event()
        flock = fcntl.flock

        def observe_lock(fd, op):
            try:
                return flock(fd, op)
            except BlockingIOError:
                busy.set()
                raise

        def child(command, *, pass_fds, **kwargs):
            # Run the actual intake with a copy of the handed-off lock.
            args = command[command.index('work'):]
            self.assertEqual(args[-2:], ['--lock-fd', str(pass_fds[0])])
            args[-1] = str(os.dup(pass_fds[0]))
            with (patch('scripts.learning_home.verify_task_review'),
                  patch('scripts.learning_worker.work_imported_history', return_value=[]),
                  redirect_stdout(StringIO())):
                self.assertEqual(learning.main(args), 0)

        self.wake.side_effect = self.real_wake
        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(learning.subprocess, 'Popen', side_effect=child) as spawn):
            with project_lock(self.owner):
                # An ordinary capture hook must still coalesce without waiting.
                pool.submit(learning.wake, self.owner).result(timeout=5)
                with patch.object(fcntl, 'flock', side_effect=observe_lock):
                    route = pool.submit(learning_home.wake_task_destination, self.config, witness=witness)
                    self.assertTrue(busy.wait(timeout=5))
                spawn.assert_not_called()
            route.result(timeout=5)
            spawn.assert_called_once()
            learning_home.wake_task_destination(self.config, witness=witness)
            spawn.assert_called_once()
        row, = self.owner_rows()
        if witness:
            self.assertEqual(row['session'], witness)

    def test_rejects_changed_route_and_version(self):
        witness = self.stage()
        with learning.connection(self.config) as db:
            record = db.execute('SELECT route FROM home_task_lessons WHERE witness=?', (witness,)).fetchone()
            route = json.loads(record['route'])
            route['rule'] = 'Capture only stdout from the command.'
            db.execute('UPDATE home_task_lessons SET route=? WHERE witness=?', (json.dumps(route), witness))
        self.assertIn('did not authorize', self.receive()[0]['reason'])
        with learning.connection(self.config) as db:
            db.execute('UPDATE home_task_lessons SET route=? WHERE witness=?', (record['route'], witness))
        with (self.source / 'SKILL.md').open('a') as stream:
            stream.write('Keep a changed instruction.\n')
        self.assertIn('moved or changed', self.receive()[0]['reason'])
        self.assertEqual(self.owner_rows(), [])

    def test_prompted_action_starts_pass_the_portable_text_filter(self):
        for verb in ('Check', 'Keep', 'Compare', 'Capture', 'Record', 'Report', 'Use'):
            with self.subTest(verb=verb):
                rule = f'{verb} the command exit status before reporting success.'
                self.assertTrue(learning_home._task_text(rule, self.project, 700))
                self.assertTrue(learning_home._owner_vocabulary(self.source, rule, self.CONDITION))
        self.assertFalse(learning_home._task_text('Check the status for PrivateHost here.', self.project, 700))

    def test_generic_network_vocabulary_never_permits_a_literal_address(self):
        description = 'When the user supplies a destination IP and requests a silent TCP probe'
        rule = 'Report the exit status only when the probe exits unsuccessfully.'
        self.assertTrue(learning_home._task_text(description, self.project, 350))
        self.assertTrue(learning_home._owner_vocabulary(self.source, rule, description))
        self.assertFalse(learning_home._task_text(description + ' for 192.0.2.1', self.project, 350))
        self.assertFalse(learning_home._owner_vocabulary(self.source, rule, description + ' for internalexample'))

    def test_rejects_private_literals_and_external_links(self):
        with self.assertRaisesRegex(ValueError, 'portable rule and condition') as private:
            self.stage(rule='Capture stderr for the internal endpoint 192.0.2.1.')
        with self.assertRaisesRegex(ValueError, 'portable rule and condition') as vocabulary:
            self.stage(rule='Capture stderr for the internalexample cluster.')
        self.assertIn('vocabulary', str(vocabulary.exception))
        self.assertNotEqual(str(private.exception), str(vocabulary.exception))
        self.assertNotIn('192.0.2.1', str(private.exception))
        self.assertNotIn('internalexample', str(vocabulary.exception))
        elsewhere = self.project / 'external' / self.name
        with self.assertRaisesRegex(ValueError, 'not the current enrolled Home skill'):
            learning_home.task_target(self.config, self.name, (elsewhere, self.receipt[1]))
        self.assertEqual(self.receive(), [])

    def test_unverified_inference_stages_for_review_without_automatic_authority(self):
        with self.assertRaisesRegex(ValueError, 'Keep this suggestion in the project'):
            self.stage(verified=False)
        self.assertEqual(self.receive(), [])

    def test_one_local_native_result_cannot_authorize_a_home_transfer(self):
        with self.assertRaisesRegex(ValueError, 'Keep this suggestion in the project'):
            self.stage(verified=True, inputs=1)
        self.assertEqual(self.receive(), [])
        self.assertEqual(self.owner_rows(), [])

    def test_explicit_retry_wakes_and_delivers_only_the_new_witness(self):
        self.stage('unrelated')
        selected = self.stage('selected')
        prior = 'a' * 64
        report = {'items': [{'result': {'status': 'routed_to_home', 'candidate': {'home_witness': selected}}}]}
        with (patch('scripts.learning_worker.work', return_value=report) as work,
              redirect_stdout(StringIO())):
            self.assertEqual(learning.main(['work', str(self.project), '--retry-lesson', prior]), 0)
            self.assertEqual(work.call_args.kwargs['retry_lesson'], prior)
            work.return_value = {'status': 'already_reflected', 'items': []}
            self.assertEqual(learning.main(['work', str(self.project), '--retry-lesson', prior]), 0)
        self.wake.assert_called_once_with(self.owner, home_lesson_origin=self.project,
                                          home_lesson_witness=selected)
        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_worker.work_imported_history', return_value=[]) as focused,
              patch('scripts.learning_worker.work') as ordinary, redirect_stdout(StringIO())):
            self.assertEqual(learning.main(['work', str(self.home), '--home-lesson-origin', str(self.project),
                                            '--home-lesson-witness', selected]), 0)
        self.assertEqual(len(focused.call_args.args[2]), 1)
        ordinary.assert_not_called()
        row, = self.owner_rows()
        self.assertEqual(row['session'], selected)

    def stage_delivery(self, *, reject=False, vocabulary_recheck=False):
        from scripts import learning_batch
        question = 'Summarize the shell-probe diagnostic capture with the status for the private sample.'
        answer = 'Private project sample. Output empty. Diagnostic on stderr. Status unknown after timeout.'
        learning.observe(self.project, 'codex', 'local', 'work', 'user', question, [])
        learning.observe(self.project, 'codex', 'local', 'work', 'assistant', answer, [])
        seen = []

        def propose(prompt, output, model, **kwargs):
            payload, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
            task, = payload['turns']
            seen.append(task['id'])
            self.assertNotIn('Check output.', prompt)
            write_json(output / 'response.txt', {
                'decision': 'draft', 'reason': 'Preserve the visible evidence and uncertainty.',
                'rule': self.RULE, 'applies_when': self.CONDITION, 'matches': [self.name],
                'source_ids': seen, 'name': '', 'skill_md': '', 'old_text': '', 'new_text': '',
                'examples': [{'id': task['id'], 'input': question, 'result': answer, 'basis': 'delivered',
                              'failure': ''}]})
            return {'status': 'completed'}

        def assess(prompt, output, model, **kwargs):
            self.assertTrue(kwargs['text_only'])
            self.assertIn('Private project sample', prompt)
            if 'checks' in kwargs['output_schema']['properties']:
                response = {'checks': [{'id': seen[0], 'request': question, 'result': answer,
                                        'verdict': 'supported', 'previous': '', 'check': 'Recorded output.'}]}
            else:
                response = {'verdict': 'insufficient' if reject else 'supported',
                            'rule': self.RULE, 'condition': self.CONDITION}
            write_json(output / 'response.txt', response)
            return {'status': 'completed'}

        with (learning.connection(self.config) as db,
              patch('scripts.runtime.run_model', side_effect=propose),
              patch('scripts.learning_worker.run_model', side_effect=assess)):
            if vocabulary_recheck:
                from scripts import learning_replay

                def retry_lesson(prior):
                    report = learning_batch.run_batch(self.config, db, update=self.fail, retry_lesson=prior)
                    return report['items'][0]['result']

                with patch('scripts.learning_home._owner_vocabulary', return_value=False):
                    first = learning_batch.run_batch(self.config, db, update=self.fail)['items'][0]['result']
                    original = first['candidate']['lesson_id']
                    seen.clear()
                    second = retry_lesson(original)
                    self.assertEqual(second['status'], 'needs_review')
                    prior = second['candidate']['lesson_id']
                self.assertEqual(prior, learning_replay.identity(original))
                saved = second['candidate']
                receipt = (self.config['state'] / 'batches' / str(saved['reflection_batch'])
                           / (learning_replay.PREFIX + original) / 'reflector' / 'response.txt')
                raw = receipt.read_bytes()
                proposal = json.loads(raw)
                for key in ('rule', 'applies_when'):
                    write_json(receipt, {**proposal, key: proposal[key] + ' additional wording' * 50})
                    with self.assertRaises(ValueError):
                        learning_replay.plan(self.config, db, prior)
                receipt.unlink()
                with self.assertRaises(ValueError):
                    learning_replay.plan(self.config, db, prior)
                receipt.write_bytes(raw)
                with patch('scripts.runtime.run_model', side_effect=AssertionError('Do not reword the rule')):
                    last = retry_lesson(prior)
                self.assertEqual(last['status'], 'needs_review' if reject else 'routed_to_home', last)
                self.assertEqual(last['candidate']['rule'], self.RULE)
                self.assertEqual(learning_replay.plan(self.config, db, prior), [])
                with self.assertRaises(ValueError):
                    learning_replay.plan(self.config, db, last['candidate']['lesson_id'])
                return last['candidate'].get('home_witness')
            report = learning_batch.run_batch(self.config, db, update=self.fail)
            item, = report['items']
            expected = 'needs_review' if reject else 'routed_to_home'
            self.assertEqual(item['result']['status'], expected, item)
            lesson = json.loads(db.execute('SELECT lesson FROM learning_lessons').fetchone()[0])
            self.assertEqual('transfer_review' in lesson, not reject, lesson.get('reason'))
            return lesson.get('home_witness')

    def test_resume_exact_rule_after_a_local_vocabulary_failure_once(self):
        self.assertTrue(self.stage_delivery(vocabulary_recheck=True))
        self.assertEqual(self.receive()[0]['status'], 'received')

    def test_resumed_rule_requires_positive_project_support(self):
        self.assertIsNone(self.stage_delivery(vocabulary_recheck=True, reject=True))
        self.assertEqual(self.receive(), [])

    def test_project_timer_recovers_one_verified_home_lesson_after_return(self):
        from scripts import learning_scheduler as scheduler
        from tests.test_learning_home_intake import rows

        # Finish ordinary work so nothing else can drive the handoff.
        path = self.project / learning.CONFIG
        policy = json.loads(path.read_text())
        policy['automation']['periodic_review'] = {'enabled': False}
        write_json(path, policy)
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        witness = self.stage_delivery()
        self.wake.reset_mock()
        now = scheduler.time.time()

        def check(expected, *, preview=False):
            records = {k: v for k, v in scheduler.registry.read().items() if v['root'] == str(self.project)}
            report, = scheduler._tick(records, dry_run=preview)
            self.assertEqual(report['reason'], expected)

        with (patch.object(scheduler.time, 'time', side_effect=lambda: now),
              patch('scripts.runtime.run_model') as send):
            check('idle_wait')
            away = self.project.rename(self.project.with_name('offline'))
            now += 3600
            check('project_missing')
            now += 60
            check('project_suspended')
            self.project.mkdir()
            now += 120
            check('project_confirmation_required')
            self.project.rmdir()
            away.rename(self.project)
            now += scheduler.RETRY_DELAYS[-1]
            marker = self.owner['state'] / 'enabled'
            held = marker.rename(marker.with_name('withheld'))
            check('not_due')
            held.rename(marker)
            self.assertTrue(scheduler.start(self.owner))
            self.assertEqual(rows(self.owner), ([], 0, 0, 0, 0))
            owner_db = self.owner['state'] / 'journal.sqlite'
            before = owner_db.read_bytes()
            check('would_start', preview=True)
            self.assertEqual(before, owner_db.read_bytes())
            self.wake.assert_not_called()
            check('started')
            self.wake.assert_called_once_with(self.config, scheduler=True, home_delivery=True)
            self.wake.reset_mock()
            with learning.private_worker_file(self.config['state'] / 'worker.lock') as lock:
                self.assertEqual(learning.main(['work', str(self.project), '--scheduler', '--home-delivery',
                                                '--lock-fd', str(os.dup(lock.fileno()))]), 0)
            self.wake.assert_called_once_with(self.owner, home_lesson_origin=self.project, scheduler=True)
            self.wake.reset_mock()
            result = self.run_routed_worker(None, scheduled=True)
            self.assertEqual(result['review'], [])
            received, = result['intake']
            self.assertEqual(received['witness'], witness)
            self.assertEqual(rows(self.owner), (['received_automatic'], 1, 1, 1, 0))
            self.assertNotIn('Private project', self.owner_rows()[0]['details'])
            for _ in range(2):
                now += 1800
                check('not_due')
            self.wake.assert_not_called()
            send.assert_not_called()

    def test_owner_requires_current_sources_and_an_independent_project_review(self):
        self.stage_delivery()
        self.receive()
        route = json.loads(self.owner_rows()[0]['details'])['home_inference']
        self.assertNotIn('Private project', json.dumps(route))
        learning_home.verify_task_review(route)
        with learning.connection(self.config) as db:
            db.execute("UPDATE observed_turns SET answer='no longer available' WHERE turn='work'")
        with self.assertRaises(ValueError):
            learning_home.verify_task_review(route)

    def test_unsupported_inference_cannot_authorize_an_owner_write(self):
        self.assertIsNone(self.stage_delivery(reject=True))
        self.assertEqual(self.receive(), [])
        self.assertEqual(self.owner_rows(), [])

    def test_owner_worker_reviews_exact_bounded_change_in_disposable_home(self):
        self.check_publication(interrupt=False)

    def run_routed_worker(self, witness, *, background=True, scheduled=False):
        args = ['work', str(self.home), '--home-lesson-origin', str(self.project)]
        if scheduled:
            args.append('--scheduler')
        if witness:
            args.extend(['--home-lesson-witness', witness])
        with learning.private_worker_file(self.owner['state'] / 'worker.lock') as lock:
            if background:
                args.extend(['--lock-fd', str(os.dup(lock.fileno()))])
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(learning.main(args), 0)
        return json.loads(out.getvalue())

    def test_routed_home_waits_at_both_sends_then_publishes_once(self):
        self.check_publication(interrupt=False, routed=True)

    def test_explicit_home_intake_does_not_enroll_imported_history_in_dispatch(self):
        from scripts import learning_dispatch as dispatch

        witness = self.stage()
        observed = []

        def review(config, db, ids):
            observed.append((dispatch.current(), len(ids)))
            return []

        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_worker.work_imported_history', side_effect=review)):
            self.run_routed_worker(witness, background=False)
        self.assertEqual([(None, 1)], observed)

    def test_routed_unavailable_service_preserves_intake_and_honors_retry_time(self):
        from scripts import learning_dispatch as dispatch, learning_scheduler as scheduler

        witness = self.stage()
        self.stage('second', rule='Describe which findings remain uncertain after a timeout.')
        # A first routed completion can arrive before native registration.
        with scheduler.registry.edit(create=True) as scopes:
            scopes.pop(scheduler.registry.key(scheduler.registry.scope(self.owner)), None)
        self.timer.reset_mock()
        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_batch.due', return_value=False),
              patch('scripts.runtime.run_model', side_effect=dispatch.Deferred('service_unavailable')) as send):
            report = self.run_routed_worker(None)
            self.assertEqual(report['review'][0]['status'], 'service_unavailable')
            self.assertIsNone(dispatch.current())
            state = scheduler.status(self.owner)
            self.assertEqual(state['last_worker_result'], 'service_unavailable')
            self.assertIsNotNone(state['retry_at'])
            self.timer.assert_called_once_with(self.owner)
            self.run_routed_worker(witness)
            send.assert_called_once()
        with learning.connection(self.owner) as db:
            self.assertEqual(2, db.execute('SELECT COUNT(*) FROM received_home_lessons').fetchone()[0])
            self.assertEqual(2, db.execute("SELECT COUNT(*) FROM after_turn_queue WHERE status!='done'").fetchone()[0])
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM after_turn_attempts').fetchone()[0])

    def configure_scheduler(self, **settings):
        path = self.home / learning.CONFIG
        policy = json.loads(path.read_text())
        policy['automation']['scheduler'] = settings
        policy['automation']['periodic_review'] = {'enabled': False}
        write_json(path, policy)
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        self.owner = learning.config_for(self.home)

    def test_due_schedule_cannot_retry_a_suspended_home_task_when_retries_are_disabled(self):
        from scripts import learning_dispatch as dispatch, learning_scheduler as scheduler

        self.configure_scheduler(retry_transient_errors=False)
        self.assertTrue(scheduler.register(self.owner))
        witness = self.stage()
        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.runtime.run_model', side_effect=dispatch.Deferred('service_unavailable')) as send):
            with patch('scripts.learning_batch.due', return_value=False):
                report = self.run_routed_worker(witness)
                self.assertEqual(report['review'][0]['status'], 'service_unavailable')
            self.assertFalse(scheduler.service_queue_allowed(self.owner))
            from scripts import learning_worker
            with (patch.object(learning_worker, 'wake') as wake,
                  learning.private_worker_file(self.owner['state'] / 'worker.lock') as lock):
                learning_worker.work(self.owner, lock_fd=os.dup(lock.fileno()))
            wake.assert_not_called()
            send.assert_called_once()
        with learning.connection(self.owner) as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM learning_batches "
                                           "WHERE after_turn_id IS NOT NULL AND status='running'").fetchone()[0])
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM learning_batches "
                                           "WHERE schedule_kind='scheduled' AND status='done'").fetchone()[0])

    def test_backoff_preserves_exact_routed_wake_with_queue_drain_disabled(self):
        from scripts import learning_scheduler as scheduler, learning_worker

        self.configure_scheduler(drain_queue=False)
        self.assertTrue(scheduler.register(self.owner))
        scheduler.record_worker(self.owner, {'status': 'service_unavailable'}, scheduled=False)
        manual = self.stage('manual')
        witness = self.stage('automatic', rule='Describe which findings remain uncertain after a timeout.')
        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_batch.due', return_value=False),
              patch('scripts.runtime.run_model') as send):
            older, = learning_home.receive_task_lessons(self.owner, self.project, witness=manual)
            learning_home.wake_task_destination(self.config)
            self.assertEqual(self.wake.call_args.kwargs, {'home_lesson_origin': self.project})
            report = self.run_routed_worker(None)
            self.assertTrue(report['preflight_deferred'])
            send.assert_not_called()
            self.assertEqual([witness], [r['witness'] for r in report['intake']])
            selected = report['intake'][0]['queue_id']
            self.assertNotEqual(selected, older['queue_id'])
            with learning.connection(self.owner) as db:
                self.assertTrue(scheduler.ready(db, self.owner))
            import time
            with (patch.object(scheduler.time, 'time', return_value=time.time() + 1800),
                  patch('scripts.learning_reflection.reflect', return_value={'status': 'nothing_to_save'}),
                  patch.object(learning_worker, 'wake') as wake,
                  learning.private_worker_file(self.owner['state'] / 'worker.lock') as lock):
                learning_worker.work(self.owner, lock_fd=os.dup(lock.fileno()))
            wake.assert_not_called()
            with learning.connection(self.owner) as db:
                rows = dict(db.execute('SELECT id,status FROM after_turn_queue'))
                self.assertEqual({older['queue_id']: 'pending', selected: 'done'}, rows)
                self.assertFalse(scheduler.ready(db, self.owner))

    def test_due_schedule_after_backoff_does_not_take_over_a_manual_home_import(self):
        self.check_due_transfer(running=False)

    def test_unavailable_home_timer_keeps_the_project_wake_retryable(self):
        from scripts import learning_agent_lifecycle, learning_scheduler as scheduler

        self.configure_scheduler(drain_queue=False)
        self.assertTrue(scheduler.register(self.owner))
        witness = self.stage()
        self.timer.reset_mock()
        self.wake.reset_mock()
        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_batch.due', return_value=False),
              patch('scripts.runtime.run_model') as send,
              patch.object(learning_agent_lifecycle, 'report_failure') as report):
            scheduler.record_worker(self.owner, {'status': 'service_unavailable'}, scheduled=False)
            for mode in ('autonomous', None):
                with self.subTest(mode=mode), patch.object(learning_agent_lifecycle, 'scheduler_mode', return_value=mode):
                    result = self.run_routed_worker(None)
                    self.assertTrue(result['preflight_deferred'])
                    self.timer.assert_not_called()
                    learning_home.wake_task_destination(self.config)
                    self.wake.assert_called_once_with(self.owner, home_lesson_origin=self.project)
                    self.wake.reset_mock()
            report.assert_called_once_with(unavailable=True)
            self.wake.reset_mock()
            accepted = self.run_routed_worker(None)
            self.timer.assert_called_once_with(self.owner)
            self.assertEqual([witness], [r['witness'] for r in accepted['intake']])
            learning_home.wake_task_destination(self.config)
            self.wake.assert_not_called()
            send.assert_not_called()
        with learning.connection(self.owner) as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM after_turn_queue WHERE status='pending'").fetchone()[0])
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM after_turn_attempts').fetchone()[0])

    def test_saved_schedule_cannot_start_an_unissued_manual_home_transfer(self):
        self.check_saved_transfer(completed=False)

    def test_saved_schedule_consumes_a_completed_home_response_without_resubmitting(self):
        self.check_saved_transfer(completed=True)

    def check_saved_transfer(self, *, completed):
        import time
        from scripts import learning_batch, learning_scheduler as scheduler, learning_worker

        self.configure_scheduler(drain_queue=False)
        self.assertTrue(scheduler.register(self.owner))
        manual = self.stage('manual')
        witness = self.stage('automatic', rule='Describe which findings remain uncertain after a timeout.')

        def finish(prompt, output, model, **kwargs):
            source = next(r for r in self.owner_rows() if r['session'] == (manual if self.RULE in prompt else witness))
            write_json(output / 'response.txt', {'decision': 'skip', 'reason': 'No revision needed.',
                       'applies_when': '', 'rule': '', 'matches': [], 'source_ids': [source['id']],
                       'name': '', 'skill_md': '', 'old_text': '', 'new_text': ''})
            finalize_reflection(prompt, output, model, **kwargs)
            return {'status': 'completed'}

        def interrupt(*args, **kwargs):
            if completed:
                finish(*args, **kwargs)
            raise KeyboardInterrupt

        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.runtime.run_model', side_effect=finish) as model):
            older, = learning_home.receive_task_lessons(self.owner, self.project, witness=manual)
            with (learning.connection(self.owner) as db,
                  patch('scripts.runtime.run_model', side_effect=interrupt),
                  self.assertRaises(KeyboardInterrupt)):
                # The older schedule predates the automatic transfer.
                learning_batch.run_batch(self.owner, db, update=self.fail)
            scheduler.record_worker(self.owner, {'status': 'service_unavailable'}, scheduled=False)
            routed = self.run_routed_worker(witness)
            selected = routed['intake'][0]['queue_id']
            with (patch.object(scheduler.time, 'time', return_value=time.time() + 1800),
                  patch.object(learning_worker, 'wake')):
                for _ in range(2):
                    with learning.private_worker_file(self.owner['state'] / 'worker.lock') as lock:
                        learning_worker.work(self.owner, lock_fd=os.dup(lock.fileno()))
            model.assert_called_once()
            self.assertNotIn(self.RULE, model.call_args.args[0])
        with learning.connection(self.owner) as db:
            self.assertEqual({older['queue_id']: 'done' if completed else 'pending', selected: 'done'},
                             dict(db.execute('SELECT id,status FROM after_turn_queue')))
            self.assertEqual(1 + int(completed), db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])
            self.assertFalse(scheduler.ready(db, self.owner))

    def test_interrupted_automatic_transfer_resumes_before_other_running_home_imports(self):
        self.check_due_transfer(running=True)

    def check_due_transfer(self, *, running):
        import time
        from scripts import learning_dispatch as dispatch, learning_scheduler as scheduler, learning_worker

        self.configure_scheduler(drain_queue=False)
        self.assertTrue(scheduler.register(self.owner))
        manual = self.stage('manual')
        automatic = self.stage('automatic', rule='Describe which findings remain uncertain after a timeout.')
        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_batch.due', return_value=False),
              patch('scripts.runtime.run_model', side_effect=dispatch.Deferred('service_unavailable'))):
            older, = learning_home.receive_task_lessons(self.owner, self.project, witness=manual)
            with self.assertRaises(dispatch.Deferred):
                self.run_routed_worker(manual, background=False)
            if not running:
                scheduler.record_worker(self.owner, {'status': 'service_unavailable'}, scheduled=False)
            report = self.run_routed_worker(automatic)
            selected = report['intake'][0]['queue_id']
        scheduler._note_activity(self.owner)
        with (patch.object(scheduler.time, 'time', return_value=time.time() + 1800),
              patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_reflection.reflect', return_value={'status': 'nothing_to_save'}) as model,
              patch.object(learning_worker, 'wake')):
            # The normal interval is due too. Let the following tick finish
            # either the normal pass or the exact transfer.
            for _ in range(3):
                with learning.connection(self.owner) as db:
                    if not scheduler.ready(db, self.owner):
                        break
                with learning.private_worker_file(self.owner['state'] / 'worker.lock') as lock:
                    learning_worker.work(self.owner, lock_fd=os.dup(lock.fileno()))
            with learning.connection(self.owner) as db:
                self.assertEqual({older['queue_id']: 'running', selected: 'done'},
                                 dict(db.execute('SELECT id,status FROM after_turn_queue')))
                self.assertFalse(scheduler.ready(db, self.owner))
                self.assertEqual(1, db.execute("SELECT COUNT(*) FROM learning_batches "
                                               "WHERE schedule_kind='scheduled' AND status='done'").fetchone()[0])
            model.assert_called_once()
            self.assertEqual(model.call_args.args[2], learning_home.TASK_PREFIX + automatic)

    def test_routed_worker_waits_in_place_if_timer_cannot_drain_its_queue(self):
        self.check_routed_wait(timer=True)

    def test_routed_worker_checks_own_foreground_in_place_without_a_timer(self):
        self.check_routed_wait(timer=False)

    def check_routed_wait(self, *, timer):
        from scripts import learning_dispatch as dispatch, learning_scheduler as scheduler, learning_timing_store as timing

        self.configure_scheduler(enabled=timer, drain_queue=False)
        if timer:
            self.assertTrue(scheduler.register(self.owner))
        else:
            self.timer.reset_mock()
            with scheduler.registry.edit() as records:
                records.pop(scheduler.registry.key(scheduler.registry.scope(self.owner)), None)
        witness = self.stage()
        with learning.connection(self.owner) as db:
            seq = db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                             "VALUES('codex','interactive','before','user','{}')").lastrowid
            self.assertTrue(timing.begin(db, seq, {'live': True}))

        def finish(_):
            send.assert_not_called()
            with learning.connection(self.owner) as db:
                self.assertEqual(1, db.execute('SELECT COUNT(*) FROM received_home_lessons').fetchone()[0])
                self.assertEqual(0, db.execute('SELECT COUNT(*) FROM after_turn_attempts').fetchone()[0])
                timing.discard(db, ('codex', 'interactive', 'before'))

        with (patch('scripts.learning_home.verify_task_review'),
              patch('scripts.learning_batch.due', return_value=False),
              patch('scripts.runtime._run_once', side_effect=dispatch.Deferred('service_unavailable')) as send,
              patch.object(dispatch, 'sleep', side_effect=finish) as wait):
            self.run_routed_worker(witness)
            wait.assert_called_once()
            send.assert_called_once()
        if not timer:
            self.timer.assert_not_called()
            self.assertNotIn(scheduler.registry.key(scheduler.registry.scope(self.owner)), scheduler.registry.read())

    def test_first_home_schedule_hands_pending_inference_to_unlocked_worker(self):
        self.check_publication(interrupt=False, scheduled=True)

    def test_due_home_schedule_resumes_inference_without_an_unrelated_turn(self):
        from scripts.learning_worker import work

        work(self.owner)
        with learning.connection(self.owner) as db:
            db.execute("UPDATE learning_automation_schedule SET last_started_at='2020-01-01T00:00:00Z' WHERE id=1")
        self.check_publication(interrupt=False, scheduled=True)

    def test_revocation_after_interruption_restores_home_file(self):
        self.check_publication(interrupt=True)

    def test_removed_home_marker_after_interruption(self):
        self.check_publication(interrupt='unenroll')

    def test_project_revocation_during_catalog_check_rolls_back(self):
        self.check_publication(interrupt='probe')

    def test_scheduled_saved_home_draft_waits_for_the_manual_owner(self):
        self.check_publication(interrupt=False, saved='draft')

    def test_saved_home_verification_waits_for_the_manual_owner(self):
        self.check_publication(interrupt=False, saved='verification')

    def test_interrupted_home_swap_is_rolled_back_without_a_second_publication(self):
        self.check_publication(interrupt=False, saved='swap')

    def test_confirmed_home_swap_is_not_repeated_by_a_saved_schedule(self):
        self.check_publication(interrupt=False, saved='confirmed')

    def test_confirmed_home_candidate_survives_before_its_lesson_commit(self):
        self.check_publication(interrupt=False, saved='receipt')

    def check_publication(self, *, interrupt, scheduled=False, routed=False, saved=None):
        if saved:
            self.configure_scheduler(drain_queue=False)
        witness = self.stage_delivery()
        before = tree_hash(self.source)
        calls = []

        def submit(name):
            if not routed:
                calls.append(name)
                return
            from scripts import learning_dispatch as dispatch, learning_timing_store as timing

            worker = dispatch.current()
            self.assertIsNotNone(worker)
            self.assertEqual(worker.config['state'], self.owner['state'])
            with learning.connection(self.owner) as db:
                seq = db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                                 "VALUES('codex','interactive',?,'user','{}')", (name,)).lastrowid
                timing.begin(db, seq, {'live': True})

            def finish(_):
                self.assertFalse(worker.db.in_transaction)
                self.assertNotIn(name, calls)
                with learning.connection(self.owner) as db:
                    self.assertEqual(int(name == 'review'),
                                     db.execute('SELECT COUNT(*) FROM after_turn_attempts').fetchone()[0])
                    timing.discard(db, ('codex', 'interactive', name))

            with patch.object(dispatch, 'sleep', side_effect=finish) as wait:
                worker.grant(lambda: calls.append(name))
            wait.assert_called_once()

        def propose(prompt, output, model, **kwargs):
            submit('reflect')
            self.assertTrue(kwargs['text_only'])
            self.assertIn('Check output.', prompt)
            self.assertNotIn('Private project', prompt)
            source, = self.owner_rows()
            response = {'decision': 'draft', 'reason': 'The current text omits these diagnostic outputs.',
                        'applies_when': self.CONDITION, 'rule': self.RULE, 'matches': [self.name],
                        'source_ids': [source['id']], 'name': self.name, 'skill_md': '', 'old_text': '', 'new_text': ''}
            write_json(output / 'response.txt', response)
            if saved:
                finalize_reflection(prompt, output, model, **kwargs)
                if saved == 'draft':
                    raise KeyboardInterrupt
            return {'status': 'completed'}

        def judge(prompt, output, model, **kwargs):
            submit('review')
            self.assertTrue(kwargs['text_only'])
            self.assertNotIn('Private project', prompt)
            payload = json.loads(prompt.split('\n', 1)[1])
            coverage = [{**{key: change[key] for key in ('change_id', 'source_anchor', 'candidate_anchor')},
                         'verdict': 'approve', 'rationale': 'The instruction stays within shell diagnostics.'}
                        for change in payload['changes']]
            write_json(output / 'response.txt', {'verdict': 'approve', 'summary': 'Checked.', 'coverage': coverage})
            return {'status': 'completed'}

        from scripts import learning_candidates

        locked = []
        enrollment = learning.enrollment_lock
        save = learning_candidates._save_candidate

        @contextmanager
        def track_lock(root):
            with enrollment(root):
                locked.append(root)
                try:
                    yield
                finally:
                    self.assertEqual(locked.pop(), root)

        def check_save(state_dir, candidate_id, record, revision):
            if record['status'] == 'applied_checked':
                self.assertEqual(locked, [self.project, self.home])
                calls.append('confirmed')
            receipt = save(state_dir, candidate_id, record, revision)
            if saved == 'receipt' and record['status'] == 'applied_checked':
                raise KeyboardInterrupt
            return receipt

        def catalog(path, *, harness):
            self.assertEqual(locked, [])
            calls.append('catalog')
            if interrupt == 'probe':
                (self.project / learning.CONFIG).rename(self.project / 'inactive')
            return {'path': str(path), 'harness': harness, 'hash': tree_hash(path)}

        from contextlib import nullcontext

        with (nullcontext() if scheduled or saved else patch('scripts.learning_batch.due', return_value=False),
              patch('scripts.runtime.run_model', side_effect=propose),
              patch('scripts.learning_worker.run_model', side_effect=judge),
              patch.object(learning, 'enrollment_lock', track_lock),
              patch.object(learning_candidates, '_save_candidate', check_save),
              patch('scripts.learning_candidates.native_catalog_probe', return_value=catalog)):
            if interrupt == 'probe':
                result = learning_home.process_task_lessons(self.owner, self.project)
                self.assertIn('catalog', calls)
                self.assertNotEqual(result['review'][0]['items'][0]['status'], 'applied_checked')
                self.assertEqual(before, tree_hash(self.source))
                return
            if interrupt:
                from scripts import learning_batch
                with (patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    learning_home.process_task_lessons(self.owner, self.project)
                self.assertNotEqual(before, tree_hash(self.source))
                if interrupt == 'unenroll':
                    (self.home / learning.CONFIG).rename(self.home / 'inactive')
                    with redirect_stdout(StringIO()):
                        self.assertEqual(learning.main(['work', str(self.home)]), 0)
                    self.assertEqual(before, tree_hash(self.source))
                    return
                with learning.connection(self.owner) as db:
                    queued = db.execute("SELECT id FROM after_turn_queue WHERE status='running'").fetchone()
                    result = learning_batch.run_batch(self.owner, db, after_turn_id=queued[0],
                                                      update=self.fail, reload_config=lambda: None)
                    self.assertEqual(result['items'][0]['result']['recovery'], 'rolled_back', result)
                self.assertEqual(before, tree_hash(self.source))
                return
            self.wake.reset_mock()
            if saved:
                from scripts import learning_batch, learning_worker

                manual, = learning_home.receive_task_lessons(self.owner, self.project, witness=witness)
                evaluate = learning_reflection.evaluate

                def stop_after_confirmation(*args, **kwargs):
                    self.assertEqual('applied_checked', evaluate(*args, **kwargs)['status'])
                    raise KeyboardInterrupt

                if saved == 'verification':
                    stop = patch.object(learning_reflection, 'evaluate', side_effect=KeyboardInterrupt)
                elif saved == 'swap':
                    stop = patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt)
                elif saved == 'confirmed':
                    stop = patch.object(learning_reflection, 'evaluate', side_effect=stop_after_confirmation)
                else:
                    stop = nullcontext()
                with stop, learning.connection(self.owner) as db, self.assertRaises(KeyboardInterrupt):
                    learning_batch.run_batch(self.owner, db, update=self.fail)
                if saved == 'receipt':
                    with learning.connection(self.owner) as db:
                        lesson = json.loads(db.execute('SELECT lesson FROM learning_lessons').fetchone()[0])
                        self.assertNotIn('verification_status', lesson)
                        self.assertIn(self.RULE, (self.source / 'SKILL.md').read_text())
                if saved == 'verification':
                    with learning.connection(self.owner) as db:
                        lesson = db.execute('SELECT id FROM learning_lessons').fetchone()[0]
                        db.execute("UPDATE learning_batch_items SET operation='reflect-verify',topic=?", (lesson,))
                with (patch.object(learning_worker, 'wake'),
                      learning.private_worker_file(self.owner['state'] / 'worker.lock') as lock):
                    learning_worker.work(self.owner, lock_fd=os.dup(lock.fileno()))
                # Another due batch, even an empty one, cannot settle a draft
                # simply because its lesson was already persisted.
                with (patch.object(learning_batch, 'due', return_value=True),
                      patch.object(learning_worker, 'wake'),
                      learning.private_worker_file(self.owner['state'] / 'worker.lock') as lock):
                    learning_worker.work(self.owner, lock_fd=os.dup(lock.fileno()))
                with learning.connection(self.owner) as db:
                    self.assertGreaterEqual(db.execute(
                        "SELECT COUNT(*) FROM learning_batches WHERE schedule_kind='scheduled'"
                    ).fetchone()[0], 2)
                    result = db.execute("SELECT result FROM learning_batch_items ORDER BY id LIMIT 1").fetchone()[0]
                    confirmed = saved in {'confirmed', 'receipt'}
                    expected = 'applied_checked' if confirmed else 'rolled_back' if saved == 'swap' else 'awaiting_review'
                    self.assertEqual(expected, json.loads(result)['status'])
                    self.assertEqual('done' if confirmed or saved == 'swap' else 'pending',
                                     db.execute('SELECT status FROM after_turn_queue WHERE id=?',
                                                (manual['queue_id'],)).fetchone()[0])
                    if confirmed:
                        lesson = json.loads(db.execute('SELECT lesson FROM learning_lessons').fetchone()[0])
                        self.assertEqual('applied_checked', lesson['verification_status'])
                        self.assertEqual(tree_hash(self.source), lesson['applied_version'])
                        self.assertEqual(before, lesson['before_version'])
                        self.assertEqual('unmeasured', lesson['benefit'])
                if saved == 'swap':
                    self.assertEqual(calls, ['reflect', 'review'])
                    self.assertEqual(before, tree_hash(self.source))
                    return
                if confirmed:
                    self.assertEqual(calls, ['reflect', 'review', 'catalog', 'confirmed'])
                    self.assertIn(self.RULE, (self.source / 'SKILL.md').read_text())
                    return
                self.assertEqual(calls, ['reflect'])
                self.assertEqual(tree_hash(self.source), before)
                with learning.connection(self.owner) as db:
                    self.assertTrue(db.execute('SELECT candidate_id FROM learning_lessons').fetchone()[0])
                # The explicit call below may now review and publish that exact
                # saved draft without paying for a second optimizer request.
            if scheduled:
                import fcntl
                from scripts.learning_worker import work

                def check_wake(owner):
                    self.assertEqual(owner, self.owner)
                    with (owner['state'] / 'worker.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

                self.wake.side_effect = check_wake
                deferred = learning_home.process_task_lessons(self.owner, self.project)
                self.assertEqual(deferred['review'][0]['status'], 'scheduled_due')
                self.wake.assert_called_once_with(self.owner)
                # Drive only the ordinary Home wakes requested by the worker.
                for _ in range(3):
                    if not self.wake.called:
                        break
                    self.wake.reset_mock()
                    work(self.owner)
                with learning.connection(self.owner) as db:
                    queued = db.execute('SELECT status FROM after_turn_queue').fetchall()
                    self.assertEqual([row['status'] for row in queued], ['done'])
                    lesson, = db.execute('SELECT lesson FROM learning_lessons').fetchall()
                    self.assertEqual(json.loads(lesson['lesson'])['verification_status'], 'applied_checked')
                self.assertEqual(calls, ['reflect', 'review', 'catalog', 'confirmed'])
                self.assertIn(self.RULE, (self.source / 'SKILL.md').read_text())
                return
            report = (self.run_routed_worker(witness) if routed else
                      learning_home.process_task_lessons(self.owner, self.project))
            result, = report['review'][0]['items']
            self.assertEqual(result['status'], 'applied_checked', result)
            self.assertEqual(learning_home.process_task_lessons(self.owner, self.project)['review'], [])
        self.assertEqual(calls, ['reflect', 'review', 'catalog', 'confirmed'])
        self.assertIn(self.RULE, (self.source / 'SKILL.md').read_text())
        self.assertEqual(len(self.owner_rows()), 1)


if __name__ == '__main__':
    unittest.main()
