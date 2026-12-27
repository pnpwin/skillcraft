"""Exercise ordinary work through the actual capture, planner and promotion checks."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import learning, learning_batch, learning_tasks, learning_task_review
from scripts.utils import write_json


class TaskOutcomeTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.wake = self.enterContext(patch.object(learning, 'wake'))
        self.root = home / 'project'
        self.root.mkdir()
        (self.root / 'evals').mkdir()
        (self.root / 'outputs').mkdir()
        policy = {'schema_version': 1, 'enabled': True, 'sources': ['sessions'], 'selection': 'all',
                  'automation': {'create': True, 'improve': True, 'reflect': True, 'auto_apply': True,
                                 'ab_before_apply': False, 'harnesses': {'codex': {'model': 'offline'}}}}
        write_json(self.root / learning.CONFIG, policy)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.root)]), 0)
        self.config = learning.config_for(self.root)
        self.db = self.enterContext(learning.connection(self.config))

    def start(self, label, name, *, session='a', source=None):
        src = f'evals/{label}.json'
        if source is None:
            source = [{'name': name, 'status': 'failed'}, {'name': 'ok', 'status': 'passed'},
                      {'name': name, 'status': 'failed'}]
        write_json(self.root / src, source)
        prompt = (f'List failed check names for {label}. Input {src} is a JSON array with name and status fields. '
                  f'Write a JSON array of distinct names with status exactly failed to outputs/{label}.json '
                  'using one standalone jq command with redirection. Return a sentence summarizing the method and output path.')
        learning.observe(self.root, 'codex', session, label, 'user', prompt, [])
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM task_checks WHERE turn=?", (label,)).fetchone())

    def command(self, label, idx, text, *, exit_code=0):
        return {'tool': 'command', 'status': 'error' if exit_code else 'unknown', 'completed': True,
                'id': f'{label}-{idx}', 'native_command': {'command': text, 'output': '', 'cwd': str(self.root),
                    'exit_code': exit_code, 'start': 2 * idx, 'end': 2 * idx + 1}}

    def finish(self, label, name, *, session='a', before=(), after=(), long=False, fail=False):
        write_json(self.root / f'outputs/{label}.json', [name])
        cmd = f"jq '[.[] | select(.status == \"failed\") | .name] | unique' evals/{label}.json > outputs/{label}.json"
        events = [*before, self.command(label, 2, cmd, exit_code=int(fail)), *after]
        answer = 'UNSUPPORTED_METHOD ' + 'x' * (1000 if long else 10)
        return learning.observe(self.root, 'codex', session, label, 'assistant', answer, [], tool_events=events)

    def validate_skill(self, label, name, body, *, structured=False, mutate=None):
        import subprocess
        import sys
        from time import time_ns
        from scripts import quick_validate

        directory = self.root / 'checkout' / 'skills' / name
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'SKILL.md'
        path.write_text(f'---\nname: {name}\ndescription: Check {name} rows.\n---\n{body}\n', encoding='utf-8')
        learning.observe(self.root, 'codex', 'work', label, 'user', f'Проверь формат навыка {name}. Private-context.', [])
        cmd = [sys.executable, '-B', quick_validate.__file__, 'skills/' + name, '--lint']
        if structured:
            cmd.append('--json')
        started = time_ns()
        result = subprocess.run(cmd, cwd=directory.parent.parent, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        event = self.command(label, 1, cmd)
        event['native_command'].update(cwd=str(directory.parent.parent), output=result.stdout,
                                       start=started, end=time_ns())
        if mutate:
            mutate(event['native_command'], path)
        learning.observe(self.root, 'codex', 'work', label, 'assistant', 'irrelevant' * 95, [], tool_events=[event])
        return path

    def test_native_skill_format_keeps_only_the_checked_condition(self):
        self.validate_skill('first', 'pear', 'Sort rows by date.')
        self.validate_skill('repeat', 'other', 'Sort   rows by date.')
        self.assertEqual(learning_tasks.plan(self.db, self.config), [])
        self.db.commit()
        path = self.validate_skill('second', 'plum', 'Compare revisions.', structured=True)
        task, = learning_tasks.plan(self.db, self.config)
        self.assertEqual([r['turn'] for r in task['rows']], ['first', 'second'])
        for row in task['rows']:
            details = json.loads(row['details'])
            self.assertTrue(details['result_only'])
            self.assertEqual(details['native_result']['source'], 'skill_metadata')
            self.assertNotIn('irrelevant', row['details'])
            self.assertNotIn('Private-context', row['details'])
            self.assertNotIn('Compare revisions', row['details'])
            self.assertNotIn('quick_validate.py', row['details'])
        learning_tasks.validate(self.db, self.config, task['rows'])
        path.write_text(path.read_text() + 'Changed after validation.\n')
        with self.assertRaises(ValueError):
            learning_tasks.validate(self.db, self.config, task['rows'])

    def test_comparison_local_sessions_do_not_identify_independent_tasks(self):
        for label, session in [('pear', 'private-a'), ('plum', 'private-a'), ('kiwi', 'private-b')]:
            self.start(label, label, session=session)
            self.finish(label, label, session=session)
        task, = learning_tasks.plan(self.db, self.config)
        rows = task['rows']
        before = [dict(row) for row in rows]
        turns = learning_task_review.task_evidence(rows)
        self.assertEqual([turn['session_number'] for turn in turns], [1, 1, 2])
        self.assertEqual([turn['checked_input_number'] for turn in turns], [1, 2, 3])
        lesson = dict(rule='Check failures.', applies_when='Checking rows.', reason='Avoid duplicates.',
                      task_evidence=[])
        notes = '\n'.join(learning_task_review.review_evidence(rows, lesson))
        for row, number in zip(rows, (1, 1, 2), strict=True):
            self.assertIn(f"Task {row['id']} comes from session {number}", notes)
            self.assertNotIn(row['session'], json.dumps(turns) + notes)
        self.assertEqual(before, [dict(row) for row in rows])
        # Numbering restarts in a new comparison and never substitutes for an input number.
        alias = dict(rows[0], harness='opencode')
        again = learning_task_review.task_evidence([rows[2], alias, rows[0], rows[2]])
        self.assertEqual([turn['session_number'] for turn in again], [1, 2, 3, 1])
        self.assertEqual([turn['checked_input_number'] for turn in again], [1, 2, 2, 1])

    def test_inferred_tasks_get_session_context_without_becoming_checked(self):
        for n in ('alpha', 'beta'):
            learning.observe(self.root, 'codex', 'source-' + n, n, 'user', 'Update the current report for ' + n, [])
            learning.observe(self.root, 'codex', 'source-' + n, n, 'assistant', 'Report checked for ' + n, [])
        rows = [dict(row, id=i) for i, row in enumerate(learning_tasks._entries(self.db, self.config))]
        turns = learning_task_review.task_evidence(rows)
        self.assertEqual([turn['session_number'] for turn in turns], [1, 2])
        self.assertTrue(all(turn['kind'] == 'model_inference' for turn in turns))
        self.assertTrue(all('checked_input_number' not in turn for turn in turns))
        self.assertNotIn('source-', json.dumps(turns))

    def test_reflect_distinguishes_checked_inputs_without_disclosing_their_identity(self):
        self.validate_skill('first', 'pear', 'Sort rows by date.')
        self.validate_skill('copy', 'other', 'Sort rows by date.')
        self.validate_skill('second', 'plum', 'Compare revisions.', structured=True)
        task, = learning_tasks.plan(self.db, self.config)
        rows = task['rows']
        self.assertEqual(len(rows), 2)
        turns = learning_task_review.task_evidence(rows)
        self.assertEqual([item['checked_input_number'] for item in turns], [1, 2])
        self.assertEqual(len({item['request'] for item in turns}), 1)
        self.assertTrue(all(item['request_origin'] == 'checked_condition' for item in turns))
        self.assertEqual([item['checked_input_number'] for item in learning_task_review.task_evidence(
            [rows[1], rows[1], rows[0]])], [1, 1, 2])
        lesson = dict(source_ids=[t['id'] for t in turns], reason='Check skill descriptions',
                      applies_when='Checking format', rule='Require a description', task_evidence=[
                          {'id': t['id'], 'input': t['request'], 'result': t['verified_expectations'][0],
                           'failure': ''} for t in turns])
        learning_task_review.check_examples(rows, lesson, lesson['task_evidence'])
        notes = '\n'.join(learning_task_review.review_evidence(rows, lesson))
        for number in (1, 2):
            self.assertIn(f'checked input {number}', notes)
        self.assertIn('generated condition', notes)
        for hidden in ('pear', 'plum', 'Private-context', 'Compare revisions', 'quick_validate.py',
                       *(json.loads(r['details'])['native_result']['input'] for r in rows)):
            self.assertNotIn(hidden, json.dumps(turns) + notes)
        self.assertNotIn('checked_input_number', rows[0]['details'])

    def test_skill_validation_deduplicates_names_and_literal_copies(self):
        self.validate_skill('literal', 'apple', 'Sort pear by date.')
        self.validate_skill('renamed', 'plum', 'Sort plum by date.')
        # This final observation connects the two preceding copies.
        self.validate_skill('bridge', 'pear', 'Sort pear by date.')
        self.assertEqual(len(learning_tasks._entries(self.db, self.config)), 1)
        self.assertEqual(learning_tasks.plan(self.db, self.config), [])

    def test_renamed_metadata_check_does_not_wake_worker(self):
        self.validate_skill('first', 'pear', 'Sort pear by date.')
        self.validate_skill('second', 'plum', 'Sort plum by date.')
        self.assertEqual(list(map(tuple, self.db.execute('SELECT ready FROM task_wakes'))), [(0,)])
        self.validate_skill('third', 'other', 'Compare revisions.')
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM task_wakes WHERE ready=1").fetchone()[0], 1)

    def test_skill_validation_rejects_mismatches_and_ambiguous_events(self):
        def bad_digest(cmd, _):
            obj = json.loads(cmd['output'])
            obj['skill_md_sha256'] = '0' * 64
            cmd['output'] = json.dumps(obj)

        def alias(_, path):
            other = path.with_suffix('.copy')
            path.rename(other)
            path.symlink_to(other)

        other = self.root / 'quick_validate.py'
        other.write_text('# different validator\n')
        cases = [
            bad_digest, alias,
            lambda cmd, _: cmd['command'].__setitem__(2, str(other)),
            lambda cmd, _: cmd.update(output_truncated=True),
            lambda cmd, _: cmd.update(output='SkillCraft lint: PASS\n'),
            lambda cmd, _: cmd.update(cwd=str(self.root.parent)),
            lambda cmd, _: cmd.update(command='echo ok && python quick_validate.py skills/pear --json'),
            lambda cmd, _: cmd.update(exit_code=1),
            lambda cmd, _: cmd.update(start=1),
            lambda cmd, path: path.write_text(path.read_text() + 'different\n'),
        ]
        for idx, mutate in enumerate(cases):
            with self.subTest(case=idx):
                self.validate_skill(str(idx), f'item-{idx}', 'Sort rows.', structured=True, mutate=mutate)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM task_checks").fetchone()[0], 0)
        self.assertFalse(self.db.execute("SELECT 1 FROM task_wakes").fetchone())

    def test_early_checked_pair_gets_the_slot_before_unrelated_feedback(self):
        from datetime import datetime, timedelta, timezone
        from scripts.learning_observations import write_observation

        now = datetime.now(timezone.utc)
        policy = self.config['automation']
        policy['max_candidates_per_batch'] = 1

        def run(at):
            return learning_batch.run_batch(self.config, self.db, update=self.fail, now=at)

        def schedule():
            return self.db.execute('SELECT next_due_at FROM learning_automation_schedule').fetchone()[0]

        self.assertEqual(run(now)['items'], [])
        deadline = schedule()
        for label in ('plum', 'pear'):
            self.start(label, label)
            self.finish(label, label)
        write_observation(self.db, 'codex', 'notes', 'report', 'review', 'correction', 'meeting-actions',
                          'other', excerpt='Always preserve the owner label in meeting notes.',
                          details={'prompt': 'Create an action list.', 'answer': 'Done.', 'review_turn': 'feedback'})
        self.db.commit()
        self.assertTrue(learning_batch.due(self.db, policy, now=now))
        with patch('scripts.learning_reflection.reflect', return_value={'status': 'nothing_to_save'}) as reflect:
            self.assertEqual(run(now)['status'], 'done')
            reflect.assert_called_once()
            self.assertEqual([row['turn'] for row in reflect.call_args.args[3]], ['plum', 'pear'])
            self.assertEqual(schedule(), deadline)
            self.assertFalse(learning_batch.due(self.db, policy, now=now))
            reflect.reset_mock()
            self.assertEqual(run(now + timedelta(days=8))['status'], 'done')
            reflect.assert_called_once()
            self.assertEqual([row['turn'] for row in reflect.call_args.args[3]], ['report'])

    def test_batch_limit_preserves_the_next_checked_pair_wake(self):
        self.config['automation']['max_candidates_per_batch'] = 1

        def run():
            return learning_batch.run_batch(self.config, self.db, update=self.fail)

        def skip(prompt, output, model, **kwargs):
            output.mkdir(parents=True)
            write_json(output / 'response.txt', {'decision': 'skip', 'reason': 'Already covered.',
                       'rule': '', 'applies_when': '', 'source_ids': [], 'examples': [],
                       'name': '', 'skill_md': '', 'old_text': '', 'new_text': ''})
            return {'status': 'completed'}

        self.assertEqual(run()['items'], [])
        for label in ('plum', 'pear'):
            self.start(label, label)
            self.finish(label, label)
        self.validate_skill('first', 'apple', 'Sort rows by date.')
        self.validate_skill('second', 'cherry', 'Compare revisions.')
        with patch('scripts.runtime.run_model', side_effect=skip) as model:
            self.assertEqual(run()['status'], 'done')
            self.assertEqual(run()['status'], 'done')
            self.assertEqual(run()['status'], 'not_due')
            self.assertEqual(model.call_count, 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM learning_lessons").fetchone()[0], 2)

    def test_long_answer_independent_inputs_and_replay(self):
        self.start('plum', 'lint')
        self.finish('plum', 'lint', long=True, after=[self.command('plum', 3, 'rtk read outputs/plum.json')])
        self.assertEqual(learning_tasks.plan(self.db, self.config, pair_only=True), [])
        solo, = learning_tasks.plan(self.db, self.config)
        self.assertTrue(learning_task_review.single_transform(solo['rows']))
        self.db.commit()
        self.start('pear', 'test', session='b')
        self.finish('pear', 'test', session='b',
                    before=[{'id': 'aux', 'tool': 'mcp', 'completed': True, 'status': 'error'}],
                    after=[self.command('pear', 3, "python3 -c 'print(1)'")])
        self.assertFalse(self.finish('pear', 'test', session='b'))
        task, = learning_tasks.plan(self.db, self.config)
        rows = task['rows']
        self.assertEqual(len(rows), 2)
        examples = []
        for row in rows:
            evidence = json.loads(row['details'])
            self.assertNotIn('UNSUPPORTED_METHOD', row['details'])
            self.assertTrue(evidence['result_only'])
            examples.append({'id': row['id'], 'input': row['turn'], 'failure': '',
                             'result': evidence['native_result']['checks'][0]})
        lesson = dict(source_ids=[r['id'] for r in rows], reason='Distinct reports', applies_when='Filtering',
                      rule='Check the status and deduplicate names')
        learning_task_review.check_examples(rows, lesson, examples)
        lesson['task_evidence'] = examples
        review = '\n'.join(learning_task_review.review_evidence(rows, lesson))
        self.assertIn('result-only', review)
        self.assertIn('checked result', review)
        self.assertNotIn('UNSUPPORTED_METHOD', review)
        learning_tasks.validate(self.db, self.config, rows)
        write_json(self.root / 'outputs/pear.json', ['wrong'])
        with self.assertRaises(ValueError):
            learning_tasks.validate(self.db, self.config, rows)

    def test_renamed_input_is_not_an_independent_example(self):
        for label in ('plum', 'pear'):
            self.start(label, 'same')
            self.finish(label, 'same')
        self.assertEqual(learning_tasks.plan(self.db, self.config, pair_only=True), [])
        item, = learning_tasks.plan(self.db, self.config)
        self.assertEqual([row['turn'] for row in item['rows']], ['plum'])
        self.assertTrue(learning_task_review.single_transform(item['rows']))

    def test_one_transformation_is_bound_to_the_actual_checked_result(self):
        self.start('plum', 'lint')
        self.finish('plum', 'lint')
        item, = learning_tasks.plan(self.db, self.config)
        rows = item['rows']
        row, = rows
        outcome = json.loads(row['details'])['native_result']
        lesson = dict(source_ids=[row['id']], reason='Ignore repeated failures', rule='Report each name once.',
                      applies_when='Listing distinct failed names.',
                      task_results={str(row['id']): outcome['proof_hash']})
        example = dict(id=row['id'], input='plum', result=outcome['checks'][0], failure='', basis='native')
        learning_task_review.check_examples(rows, lesson, [example])
        candidate = dict(kind='new', name='failed-names', source_hash=None)
        learning_task_review.validate_native(rows, lesson, candidate)
        with self.assertRaises(learning_task_review.AwaitingRepeat):
            learning_task_review.check_examples(rows, lesson, [dict(example, basis='reported')])
        with self.assertRaises(ValueError):
            learning_task_review.validate_native(rows, lesson, dict(candidate, requires_manual_apply=True))
        with self.assertRaises(ValueError):
            learning_task_review.validate_native(rows, dict(lesson, task_results={}), candidate)
        write_json(self.root / 'outputs/plum.json', ['wrong'])
        with self.assertRaises(ValueError):
            learning_tasks.validate(self.db, self.config, rows)
        self.assertEqual(learning_tasks.plan(self.db, self.config), [])

    def test_compact_json_writer_still_needs_one_input_and_correct_output(self):
        for label, option in [('iris', '-c'), ('elm', '--compact-output'), ('fern', '-c'),
                              ('pine', '-s'), ('lime', '-c -s')]:
            self.start(label, label)
            output = self.root / 'outputs' / f'{label}.json'
            output.write_text(json.dumps(['wrong' if label == 'fern' else label]) + '\n')
            raw = (f"mkdir -p outputs && jq {option} '[.[] | select(.status == \"failed\") | .name] | unique' "
                   f"evals/{label}.json > outputs/{label}.json")
            event = self.command(label, 1, raw)
            event.update(tool='shell', status='ok')
            event['native_command']['cwd_explicit'] = True
            learning.observe(self.root, 'codex', 'a', label, 'assistant', 'Done', [], tool_events=[event])
        self.assertEqual(dict(self.db.execute("SELECT turn,status FROM task_checks")),
                         {'iris': 'verified', 'elm': 'verified', 'fern': 'result_mismatch',
                          'pine': 'missing_evidence', 'lime': 'missing_evidence'})
        task, = [item for item in learning_tasks.plan(self.db, self.config)
                 if any(row['turn'] == 'iris' for row in item['rows'])]
        self.assertEqual({r['turn'] for r in task['rows']}, {'iris', 'elm'})

    def test_jq_stdin_requires_one_native_writer_and_verified_result(self):
        for label, option in [('iris', ''), ('elm', '-e'), ('pear', '--compact-output'),
                              ('fern', '-c'), ('pine', '--exit-status')]:
            self.start(label, label)
            write_json(self.root / f'outputs/{label}.json', ['wrong' if label == 'fern' else label])
            raw = (f"jq {option} '[.[] | select(.status == \"failed\") | .name] | unique' "
                   f"< 'evals/{label}.json' > outputs/{label}.json")
            event = self.command(label, 1, ['/bin/zsh', '-lc', raw], exit_code=int(label == 'pine'))
            learning.observe(self.root, 'codex', 'a', label, 'assistant', 'Done', [], tool_events=[event])
        self.assertEqual(dict(self.db.execute("SELECT turn,status FROM task_checks")),
                         {'iris': 'verified', 'elm': 'verified', 'pear': 'verified',
                          'fern': 'result_mismatch', 'pine': 'missing_evidence'})

    def test_stdin_does_not_infer_a_writer_from_ambiguous_commands(self):
        from scripts.learning_task_receipts import _writer

        snapshot = {'input_path': 'evals/pear.json', 'output_path': 'outputs/pear.json'}
        raw = "jq '.' < evals/pear.json > outputs/pear.json"
        for command in [raw.replace('< ', op) for op in (
                "'<' ", '<< ', '<<< ', '0< ', 'evals/other.json < ', '< evals/other.json < ')] + [
                raw.replace('>', "'>'"), raw.replace('>', '>>'), raw.replace('>', '2>'),
                raw.replace('jq', 'other/jq'), raw.replace('jq', 'jq -s'), raw.replace('jq', 'jq -n'),
                raw.replace('evals/', '../evals/'), raw.replace('evals/', '$DIR/'),
                raw.replace('pear.json', 'plum.json', 1), 'cat file | ' + raw,
                raw + '\npython3 -c "print(1)"', raw + ' && true', raw + '; true', raw.split()]:
            with self.subTest(command=command):
                self.assertIsNone(_writer([self.command('pear', 1, command)], snapshot, self.root, 'codex'))

    def test_missing_writer_or_wrong_output_cannot_confirm_a_task(self):
        for label in ('plum', 'pear'):
            self.start(label, 'lint')
            self.finish(label, 'incorrect' if label == 'pear' else 'lint', fail=label == 'plum')
        self.assertEqual(dict(self.db.execute("SELECT turn,status FROM task_checks")),
                         {'plum': 'missing_evidence', 'pear': 'result_mismatch'})
        self.assertFalse(any('native_result' in json.loads(r['details'])
                             for r in learning_tasks._entries(self.db, self.config)))

    def test_adapter_directory_and_exact_parent_creation(self):
        for redirect in ('', '< '):
            with self.subTest(redirect=redirect):
                self.check_adapter_directory(redirect)

    def check_adapter_directory(self, redirect):
        from scripts.learning_task_receipts import _writer

        snapshot = {'input_path': 'evals/pear.json', 'output_path': 'outputs/pear.json'}
        command = f"jq '[.[] | .name]' {redirect}evals/pear.json > outputs/pear.json"
        event = self.command('pear', 1, 'mkdir -p outputs && ' + command)
        event.update(tool='shell', status='ok')
        cmd = event['native_command']
        cmd['cwd_explicit'] = False
        self.assertTrue(_writer([event], snapshot, self.root, 'opencode'))
        self.assertIsNone(_writer([event], snapshot, self.root, 'hermes'))
        self.assertIsNone(_writer([event], snapshot, self.root.parent, 'opencode'))
        cmd['command'] = 'mkdir -p unrelated && ' + command
        self.assertIsNone(_writer([event], snapshot, self.root, 'opencode'))
        cmd['command'] = command
        event['tool'] = 'terminal'
        event['task_command'] = event.pop('native_command')
        self.assertIsNone(_writer([event], snapshot, self.root, 'hermes'))
        cmd['session_cwd'] = True
        self.assertTrue(_writer([event], snapshot, self.root, 'hermes'))

    def test_later_unknown_or_failed_command_invalidates_proof(self):
        for label in ('unknown', 'failed'):
            self.start(label, label)
            after = self.command(label, 3, 'check', exit_code=1)
            if label == 'unknown':
                after.pop('native_command')
            self.finish(label, label, after=[after])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM task_checks WHERE status='missing_evidence'").fetchone()[0], 2)

    def test_long_request_uses_only_complete_extracted_condition(self):
        src = 'evals/pear.json'
        write_json(self.root / src, [{'name': 'lint', 'status': 'failed'}, {'name': 'other', 'status': 'passed'}])
        prompt = (f'Read the JSON array from {src}.' + ' ' * 720 +
                  'Write a JSON array of distinct values of "name" for rows with "status" exactly "failed" to outputs/pear.json.')
        learning.observe(self.root, 'codex', 'a', 'pear', 'user', prompt, [])
        self.finish('pear', 'lint', long=True)
        entry, = learning_tasks._entries(self.db, self.config)
        info = json.loads(entry['details'])
        self.assertTrue(info['result_only'])
        self.assertIn('status equals "failed"', info['native_result']['checks'][0])
        evidence, = learning_task_review.task_evidence([dict(entry, id=1)])
        self.assertEqual(evidence['request_origin'], 'checked_condition')
        self.assertEqual(info['answer'], '')

    def test_new_confirmation_reopens_only_its_turn_once(self):
        for label in ('apple', 'berry', 'cherry'):
            self.start(label, label)
            self.finish(label, label)
        # Model a late result. These are real captured receipts, hidden for the
        # first review, then made available without altering the conversations.
        self.db.execute("UPDATE task_checks SET status='pending'")
        initial = learning_tasks.plan(self.db, self.config)
        original = {row['turn']: dict(row) for item in initial for row in item['rows']}
        self.assertEqual(set(original), {'apple', 'berry', 'cherry'})

        def remember(rows, status):
            ids = [row['id'] for row in rows]
            self.db.execute("INSERT INTO learning_lessons VALUES(?,1,'topic','[]',?,?,NULL)",
                            (json.dumps(ids), json.dumps(ids), json.dumps({'status': status})))

        remember(original.values(), 'nothing_to_save')
        self.assertEqual(learning_tasks.plan(self.db, self.config), [])
        self.db.execute("UPDATE task_checks SET status='verified' WHERE turn='apple'")
        self.assertEqual(learning_tasks.plan(self.db, self.config, pair_only=True), [])
        reopened, = learning_tasks.plan(self.db, self.config)
        self.assertEqual([r['turn'] for r in reopened['rows']], ['apple'])
        self.assertNotEqual(reopened['rows'][0]['id'], original['apple']['id'])
        self.db.execute("UPDATE task_checks SET status='verified' WHERE turn='berry'")
        task, = learning_tasks.plan(self.db, self.config)
        self.assertEqual({r['turn'] for r in task['rows']}, {'apple', 'berry'})
        self.assertTrue(all('native_result' in json.loads(r['details']) for r in task['rows']))
        learning_tasks.validate(self.db, self.config, task['rows'])
        for old in original.values():
            self.assertEqual(dict(self.db.execute('SELECT * FROM observations WHERE id=?',
                                                  (old['id'],)).fetchone()), old)
        remember(task['rows'], 'needs_review')
        self.assertEqual(learning_tasks.plan(self.db, self.config), [])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM observations WHERE kind='task'").fetchone()[0], 5)
        write_json(self.root / 'outputs/apple.json', ['wrong'])
        with self.assertRaises(ValueError):
            learning_tasks.validate(self.db, self.config, task['rows'])
        self.assertEqual(learning_tasks.plan(self.db, self.config), [])

    def test_corrected_transformation_counts_once_without_teaching_the_failed_method(self):
        self.start('plum', 'lint')
        failed = self.command('plum', 1, "jq '[.[] | .bad[]]' evals/plum.json > outputs/plum.json", exit_code=5)
        self.finish('plum', 'lint', before=[failed])
        self.assertEqual(learning_tasks.plan(self.db, self.config, pair_only=True), [])
        solo, = learning_tasks.plan(self.db, self.config)
        item, = learning_task_review.task_evidence(solo['rows'])
        self.assertTrue(item['result_only'])
        self.assertEqual(item['answer'], '')
        self.assertNotIn('.bad[]', json.dumps(item))
        self.db.commit()
        self.start('pear', 'test')
        self.finish('pear', 'test')
        item, = learning_tasks.plan(self.db, self.config)
        self.assertEqual(len(item['rows']), 2)
        learning_tasks.validate(self.db, self.config, item['rows'])
        receipt, = self.db.execute("SELECT receipt FROM task_checks WHERE turn='plum'").fetchone()
        self.assertTrue(json.loads(receipt)['corrected'])
        self.assertNotIn('.bad', receipt)
        for row in item['rows']:
            self.assertTrue(json.loads(row['details'])['result_only'])
            self.assertNotIn('.bad', row['details'])

    def test_ambiguous_retry_or_a_failure_after_the_write_still_blocks_confirmation(self):
        for label in ('mismatch', 'later', 'foreign', 'double'):
            self.start(label, label)
            src = 'unknown' if label == 'mismatch' else label
            cmd = f"jq '[.[].name]' evals/{src}.json > outputs/{label}.json"
            attempt = self.command(label, 3 if label == 'later' else 1, cmd, exit_code=0 if label == 'double' else 5)
            if label == 'foreign':
                attempt['native_command']['cwd'] = str(self.root.parent)
            self.finish(label, label, **{'after' if label == 'later' else 'before': [attempt]})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM task_checks WHERE status='missing_evidence'").fetchone()[0], 4)

    def test_revoked_result_cannot_return_as_a_self_report_before_first_review(self):
        self.start('plum', 'lint')
        self.finish('plum', 'lint')
        write_json(self.root / 'outputs/plum.json', ['wrong'])
        self.assertEqual(learning_tasks._entries(self.db, self.config), [])
        self.assertEqual(learning_tasks.plan(self.db, self.config), [])

    def test_checked_task_supersedes_one_existing_diagnostic_without_editing_it(self):
        from scripts.learning_observations import write_observation

        for name in ('one', 'two'):
            self.start(name, name)
            self.finish(name, name)
        write_observation(self.db, 'codex', 'a', 'one', learning_tasks.EVENT, 'task',
                          'previous-diagnostic', 'diagnostic:original', details={'test_diagnostic': {}})
        old = dict(self.db.execute("SELECT * FROM observations WHERE kind='task'").fetchone())
        task, = learning_tasks.plan(self.db, self.config)
        self.assertEqual([r['turn'] for r in task['rows']], ['one', 'two'])
        self.assertNotIn(old['id'], [r['id'] for r in task['rows']])
        again, = learning_tasks.plan(self.db, self.config)
        self.assertEqual(again['name'], task['name'])
        self.assertEqual(old, dict(self.db.execute('SELECT * FROM observations WHERE id=?', (old['id'],)).fetchone()))

    def test_corrected_opencode_uses_the_same_session_directory_for_both_calls(self):
        from scripts.learning_task_receipts import _writer

        snapshot = {'input_path': 'evals/pear.json', 'output_path': 'outputs/pear.json'}
        command = "jq '[.[] | .name]' evals/pear.json > outputs/pear.json"
        failed = self.command('pear', 1, command, exit_code=5)
        ok = self.command('pear', 2, command)
        ok['status'] = 'ok'
        for event in (failed, ok):
            event['tool'] = 'shell'
            event['native_command']['cwd_explicit'] = False
        self.assertTrue(_writer([failed, ok], snapshot, self.root, 'opencode')[1])
        failed['native_command']['cwd'] = str(self.root.parent)
        self.assertIsNone(_writer([failed, ok], snapshot, self.root, 'opencode'))

    def test_conflicting_turns_do_not_share_write(self):
        self.start('plum', 'lint')
        prompt = self.db.execute("SELECT excerpt FROM messages WHERE turn='plum' AND role='user'").fetchone()[0]
        learning.observe(self.root, 'codex', 'b', 'plum', 'user', prompt, [])
        self.finish('plum', 'lint')
        self.finish('plum', 'lint', session='b')
        self.assertEqual([r[0] for r in self.db.execute('SELECT status FROM task_checks')], ['uncertain_window'] * 2)
