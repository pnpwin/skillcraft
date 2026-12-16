"""Exercise diagnostic evidence on an actual one-test failure and repair."""

from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time_ns
import unittest
from unittest.mock import patch

from scripts import learning, learning_batch, learning_task_receipts, learning_tasks
from scripts import learning_task_tests as native
from scripts.utils import write_json


TEST_ID = 'test_calculator.CalculatorTests.test_total'
REQUEST = f'Fix calculator.py so that {TEST_ID} in test_calculator.py passes.'
TEST = """\
import unittest
from calculator import total

class CalculatorTests(unittest.TestCase):
    def test_total(self):
        self.assertEqual(total(), 7)
"""


class NativeTestObservationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.config = {'root': self.root}
        self.test = self.root / 'test_calculator.py'
        self.test.write_text(TEST, encoding='utf-8')
        self.source = self.root / 'calculator.py'
        self.source.write_text('def total():\n    return 3\n', encoding='utf-8')

    def native_run(self, event_id, outcome, test_id=TEST_ID):
        args = [sys.executable, '-B', '-m', 'unittest', '-v', test_id]
        start = time_ns()
        result = subprocess.run(args, cwd=self.root, capture_output=True, text=True, timeout=5)
        end = time_ns()
        self.assertEqual(result.returncode, outcome, result.stderr)
        return {'tool': 'command', 'id': event_id, 'status': 'error' if outcome else 'unknown', 'completed': True,
                'native_command': {'command': args, 'cwd': str(self.root), 'cwd_explicit': True, 'start': start,
                                   'end': end, 'exit_code': result.returncode, 'output': result.stderr[:512]}}

    def repair_after(self, failure):
        # The filesystem clock can lag time_ns() by a tick on Linux. Keep
        # the real edit strictly between the two native command receipts.
        end = failure['native_command']['end']
        deadline = monotonic() + 2
        while True:
            self.source.write_text('def total():\n    return 7\n', encoding='utf-8')
            changed = self.source.stat().st_ctime_ns
            if end < changed < time_ns():
                return
            if monotonic() >= deadline:
                self.fail(f'No distinct edit timestamp after {end}, last ctime {changed}')
            sleep(0.01)

    def sequence(self):
        snapshot = native.capture(self.config, REQUEST)
        self.assertIsNotNone(snapshot)
        failure = self.native_run('failed-1', 1)
        self.repair_after(failure)
        passed = self.native_run('passed-1', 0)
        return json.loads(json.dumps(snapshot)), [failure, passed]

    def test_real_named_fail_edit_pass_is_diagnostic(self):
        snapshot, events = self.sequence()
        facts = native.verify(self.config, snapshot)
        self.assertTrue(facts['draft_only'])
        self.assertEqual(facts['output'], sha256(self.source.read_bytes()).hexdigest())
        failure = events[0]['native_command']['output']
        self.assertIn('FAIL: test_total (test_calculator.CalculatorTests.test_total)', failure)
        expected = sha256(b'passed-1').hexdigest()
        self.assertEqual(native.outcome_events(events, snapshot, self.root), expected)
        # An edit timestamp equal to the failure boundary is ambiguous.
        boundary = events[0]['native_command']['end']
        self.assertIsNone(native._outcome_events(events, snapshot, self.root, boundary))
        result, event = native.diagnostic(self.config, snapshot, events)
        self.assertEqual(event, expected)
        self.assertEqual(result['output'], facts['output'])
        self.assertTrue(result['draft_only'])
        self.assertIn(f'then a pass for {TEST_ID}', result['checks'][-1])

    def test_incomplete_ambiguous_and_contradictory_outcomes(self):
        snapshot, events = self.sequence()
        incomplete = [{**events[0], 'completed': False}, events[1]]
        contradictory = [events[0], {**events[1], 'status': 'error'}]
        duplicate = [events[0], events[1], events[1]]
        override_raw = {**events[0], 'native_command': {**events[0]['native_command'], 'exit_code': 0}}
        another_test = {**events[1], 'native_command': {
            **events[1]['native_command'], 'command': [sys.executable, '-B', '-m', 'unittest', '-v',
                                                      'other.OtherTests.test_total']}}
        wrapper = {**events[1], 'native_command': {
            **events[1]['native_command'], 'command': [sys.executable, '-c', 'print("unittest")']}}
        wrong_clock = [{**event, 'native_command': {**event['native_command'], 'start': index * 2 + 1,
                                                    'end': index * 2 + 2}}
                       for index, event in enumerate(events)]
        for observed in (events[:1], events[1:], incomplete, contradictory, duplicate,
                         [override_raw, events[1]], [events[0], another_test], [events[0], wrapper],
                         wrong_clock):
            with self.subTest(observed=observed):
                self.assertIsNone(native.diagnostic(self.config, snapshot, observed))

    def test_test_edits_and_later_source_edits_invalidate_relation(self):
        for changed in (self.test, self.source):
            with self.subTest(changed=changed.name):
                self.test.write_text(TEST, encoding='utf-8')
                self.source.write_text('def total():\n    return 3\n', encoding='utf-8')
                snapshot, events = self.sequence()
                changed.write_bytes(changed.read_bytes() + b'\n# after pass\n')
                self.assertIsNone(native.diagnostic(self.config, snapshot, events))

    def test_unchanged_source_and_ambiguous_requests_are_ignored(self):
        for prompt in (
            'Fix calculator.py so that tests pass',
            REQUEST + ' Update helper.py too.',
            REQUEST.replace('calculator.py so', '../calculator.py so'),
            REQUEST.replace('test_total', 'test_missing'),
        ):
            with self.subTest(prompt=prompt):
                self.assertIsNone(native.capture(self.config, prompt))
        snapshot = native.capture(self.config, REQUEST)
        self.assertIsNotNone(snapshot)
        with self.assertRaises(ValueError):
            native.verify(self.config, snapshot)


    def test_completed_turn_reaches_only_private_reflect_draft(self):
        home = self.root / 'home'
        home.mkdir()
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.enterContext(patch.object(learning, 'wake'))
        write_json(self.root / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'sources': ['sessions'], 'selection': 'all',
            'automation': {'reflect': True, 'improve': True, 'create': True, 'auto_apply': True,
                           'ab_before_apply': False, 'harnesses': {'codex': {'model': 'offline-test-model'}}},
        })
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.root)]), 0)
        config = learning.config_for(self.root)
        db = self.enterContext(learning.connection(config))
        turn = ('codex', 'native-unittest-session', 'native-unittest-turn')
        learning.observe(self.root, *turn, 'user', REQUEST, [])
        self.assertEqual(db.execute('SELECT status FROM task_checks').fetchone()[0], 'pending')
        failure = self.native_run('in-turn-failure', 1)
        self.repair_after(failure)
        passed = self.native_run('in-turn-pass', 0)
        learning.observe(self.root, *turn, 'assistant', 'UNSUBSTANTIATED REPAIR METHOD', [],
                         tool_events=[failure, passed])
        self.assertEqual(db.execute('SELECT status FROM task_checks').fetchone()[0], 'diagnostic')
        self.assertEqual(learning_task_receipts.checked_tasks(db, config), {})
        self.assertEqual(db.execute('SELECT COUNT(*) FROM task_wakes').fetchone()[0], 0)
        entry, = learning_tasks._entries(db, config)
        details = json.loads(entry['details'])
        self.assertNotIn('native_result', details)
        self.assertTrue(details['test_diagnostic']['draft_only'])
        self.assertIn('then a pass', details['test_diagnostic']['checks'][-1])
        self.assertEqual(details['answer'], '')
        self.assertNotIn(failure['native_command']['output'],
                         db.execute('SELECT receipt FROM task_checks').fetchone()[0])

        def propose(prompt, output, model, **kwargs):
            self.assertTrue(kwargs['text_only'])
            self.assertNotIn('examples', kwargs['output_schema']['required'])
            self.assertNotIn('UNSUBSTANTIATED REPAIR METHOD', prompt)
            data, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
            item, = data['turns']
            self.assertEqual(item['kind'], 'unittest_diagnostic')
            self.assertEqual(item['verified_expectations'], [])
            self.assertIn(TEST_ID, item['test_observations'][-1])
            output.mkdir(parents=True)
            write_json(output / 'response.txt', {
                'decision': 'draft', 'reason': 'Repeat the named assertion when checking the same small change.',
                'source_ids': [item['id']], 'name': 'check-named-assertion',
                'matches': [], 'rule': 'Record the named assertion before and after the edit.',
                'applies_when': 'When repairing a named unittest failure.',
                'skill_md': '', 'old_text': '', 'new_text': '',
            })
            return {'status': 'completed'}

        with (patch('scripts.runtime.run_model', side_effect=propose) as optimizer,
              patch('scripts.learning_reflection._draft') as stage,
              patch('scripts.learning_reflection.evaluate') as evaluate):
            report = learning_batch.run_batch(config, db, update=self.fail)
        self.assertEqual(report['status'], 'done')
        self.assertEqual(optimizer.call_count, 1)
        stage.assert_not_called()
        evaluate.assert_not_called()
        stored = db.execute('SELECT lesson, candidate_id FROM learning_lessons').fetchone()
        lesson = json.loads(stored['lesson'])
        self.assertIsNone(stored['candidate_id'])
        self.assertEqual(lesson['status'], 'needs_review')
        self.assertTrue(lesson['draft_only'])
        self.assertTrue(lesson['test_observations'])
        self.assertEqual(learning_tasks.plan(db, config), [])
        self.source.write_text('def total():\n    return 11\n', encoding='utf-8')
        self.assertEqual(learning_task_receipts.checked_diagnostics(db, config), {})
        self.source.write_text('def total():\n    return 3\n', encoding='utf-8')
        self.assertEqual(learning_task_receipts.checked_diagnostics(db, config), {})
        self.assertEqual(learning_tasks.plan(db, config), [])
        self.assertFalse(any(json.loads(r['details']).get('native_result')
                             for r in learning_tasks._entries(db, config)))
