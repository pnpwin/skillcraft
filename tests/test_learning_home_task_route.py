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

    def stage(self, identity='first', *, rule=RULE, verified=True):
        target = learning_home.task_target(self.config, self.name, self.receipt)
        with learning.connection(self.config) as db:
            db.execute(learning_reflection.SCHEMA)
            task_ids, results = [], {}
            for idx in range(2 if verified else 1):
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
        with self.assertRaisesRegex(ValueError, 'portable rule and condition'):
            self.stage(rule='Capture stderr for the internal endpoint 192.0.2.1.')
        with self.assertRaisesRegex(ValueError, 'portable rule and condition'):
            self.stage(rule='Capture stderr for the internalexample cluster.')
        elsewhere = self.project / 'external' / self.name
        with self.assertRaisesRegex(ValueError, 'not the current enrolled Home skill'):
            learning_home.task_target(self.config, self.name, (elsewhere, self.receipt[1]))
        self.assertEqual(self.receive(), [])

    def test_unverified_inference_stages_for_review_without_automatic_authority(self):
        with self.assertRaisesRegex(ValueError, 'Keep this suggestion in the project'):
            self.stage(verified=False)
        self.assertEqual(self.receive(), [])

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

    def check_publication(self, *, interrupt, scheduled=False):
        self.stage_delivery()
        before = tree_hash(self.source)
        calls = []

        def propose(prompt, output, model, **kwargs):
            calls.append('reflect')
            self.assertTrue(kwargs['text_only'])
            self.assertIn('Check output.', prompt)
            self.assertNotIn('Private project', prompt)
            source, = self.owner_rows()
            response = {'decision': 'draft', 'reason': 'The current text omits these diagnostic outputs.',
                        'applies_when': self.CONDITION, 'rule': self.RULE, 'matches': [self.name],
                        'source_ids': [source['id']], 'name': self.name, 'skill_md': '', 'old_text': '', 'new_text': ''}
            write_json(output / 'response.txt', response)
            return {'status': 'completed'}

        def judge(prompt, output, model, **kwargs):
            calls.append('review')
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
            return save(state_dir, candidate_id, record, revision)

        def catalog(path, *, harness):
            self.assertEqual(locked, [])
            calls.append('catalog')
            if interrupt == 'probe':
                (self.project / learning.CONFIG).rename(self.project / 'inactive')
            return {'path': str(path), 'harness': harness, 'hash': tree_hash(path)}

        from contextlib import nullcontext

        with (nullcontext() if scheduled else patch('scripts.learning_batch.due', return_value=False),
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
            report = learning_home.process_task_lessons(self.owner, self.project)
            result, = report['review'][0]['items']
            self.assertEqual(result['status'], 'applied_checked', result)
            self.assertEqual(learning_home.process_task_lessons(self.owner, self.project)['review'], [])
        self.assertEqual(calls, ['reflect', 'review', 'catalog', 'confirmed'])
        self.assertIn(self.RULE, (self.source / 'SKILL.md').read_text())
        self.assertEqual(len(self.owner_rows()), 1)


if __name__ == '__main__':
    unittest.main()
