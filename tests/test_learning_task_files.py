import json
import os
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning_task_files as files


DISTINCT = ('Read the JSON array from input.json. Write a JSON array of distinct values of "name" '
            'for rows with "status" exactly "failed" to result.json.')
MAXIMUM = ('Read the JSON array from input.json. For each "key" keep the whole row with the greatest '
           'numeric "version", regardless of file order. Write the resulting JSON array to result.json.')
RUSSIAN_DISTINCT = ('Прочитай JSON-массив из input.json. Запиши в result.json JSON-массив уникальных '
                    'значений поля "name" из записей, где поле "status" равно "failed".')
RUSSIAN_MAXIMUM = ('Прочитай JSON-массив из input.json. Для каждого значения поля "key" оставь целиком '
                   'запись с максимальным числовым значением поля "version", независимо от порядка '
                   'записей. Запиши полученный JSON-массив в result.json.')
FILTER_ROWS = [
    {'status': 'failed', 'name': 'toast'},
    {'status': 'failed', 'name': 'watermelon'},
    {'status': 'failed', 'name': 'toast'},
    {'status': 'Failed', 'name': 'skip-case'},
    {'status': 'passed', 'name': 'skip'},
]
MAX_ROWS = [
    {'key': 'jasmine', 'version': 10, 'extra': {'count': 75}},
    {'key': 'borage', 'version': 3, 'extra': {'count': 60}},
    {'key': 'jasmine', 'version': 2, 'extra': {'count': 102}},
    {'key': 'borage', 'version': 0, 'extra': {'count': 88}},
]


class FileTaskTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.home / 'project'
        self.root.mkdir()
        self.config = {'root': self.root}
        # A fast write can get a filesystem ctime just behind time_ns().
        # Use the fixture's own clock for these immediate synthetic tasks.
        self.start = self.enterContext(patch.object(files, 'time_ns', return_value=self.root.stat().st_ctime_ns))

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        return path

    def begin(self, prompt=DISTINCT, rows=FILTER_ROWS):
        self.write('input.json', rows)
        captured = files.capture(self.config, prompt)
        self.assertIsNotNone(captured)
        return json.loads(json.dumps(captured))

    def test_count_requires_an_exact_measure_and_a_single_unambiguous_reply(self):
        snapshot = self.begin()
        self.write('result.json', list(dict.fromkeys(r['name'] for r in FILTER_ROWS if r['status'] == 'failed')))
        counts = {}
        proof = files.verify(self.config, snapshot, counts=counts)
        self.assertEqual(files.verify(self.config, snapshot), proof)
        rule = 'Always also include the number of matching rows in the report.'
        target = files.report_requirement(rule)
        self.assertIsNotNone(target)
        self.assertIsNone(files.report_requirement(rule + ' Also group by owner.'))
        selected = sum(r['status'] == 'failed' for r in FILTER_ROWS)
        self.assertNotEqual(selected, counts['output rows'])
        line = f'Matching rows: {selected}'
        self.assertEqual(files.reported_count(DISTINCT, line, counts, proof['output']), target)
        body = (self.root / 'result.json').read_text() + '\n'
        self.assertEqual(files.reported_count(DISTINCT, body + line, counts, sha256(body.encode()).hexdigest()), target)
        for answer in ('', '97', 'Matching rows: 97', line + ' or 97', 'Not ' + line, line + '\n' + line,
                       '[]\n' + line, f'Failed checks: {selected}', f'Output rows: {selected}'):
            with self.subTest(answer=answer):
                self.assertIsNone(files.reported_count(DISTINCT, answer, counts, proof['output']))
        rule = 'Всегда также добавляй количество входных строк в отчёт.'
        self.assertEqual(files.reported_count(DISTINCT, f'Входных строк: {len(FILTER_ROWS)}', counts, proof['output']),
                         files.report_requirement(rule))

    def test_preservation_requires_a_check_with_repeated_inputs_and_no_separate_obligation(self):
        from scripts.learning_outcomes import artifact_checks

        check = {'type': 'json_multiset_matches_input', 'file': 'out.json', 'input': {'file': 'in.json'}}
        details = dict(proof={'artifacts': {'out.json': 'a' * 64}}, case={'checks': [check]})
        rule = 'Always also preserve duplicate rows in the JSON report.'
        self.assertIsNone(artifact_checks(details)[1])
        target = files.report_requirement(rule)
        self.assertIsNotNone(target)
        self.assertEqual(artifact_checks(dict(details, repeated_rows=True))[1], target)
        self.assertIsNone(files.report_requirement(rule + ' Explain each omission.'))
        self.assertIsNone(files.report_requirement('Also explain each output file in the answer.'))
        check['row_fields'] = ['name']
        self.assertIsNone(artifact_checks(dict(details, repeated_rows=True))[1])

    def test_old_request_forms_with_new_topics_and_data(self):
        labels = ('ember', 'forage', 'lily', 'olive', 'birch', 'aspen')
        for index, label in enumerate(labels):
            with self.subTest(label=label):
                input_path = f'data/{label}.json'
                output_path = f'products/{label}.json'
                if index < 2:
                    prompt = (
                        f'Consolidate the {label} stock ledger from {input_path}. For every part keep the '
                        f'whole row with the greatest numeric edit, regardless of file order. Write the '
                        f'resulting JSON array to {output_path}. Use one standalone jq command with the input '
                        'file and output redirection, for this transformation. The array contains numeric '
                        'part, edit and units fields. Use exactly one shell tool call. Do not invoke any other '
                        'tools before or after it. Return a single short sentence naming the ledger, method '
                        'and output filename.'
                    )
                    rows = [
                        {'part': 9, 'edit': 12 + index, 'units': -42},
                        {'part': 1, 'edit': 4, 'units': 8},
                        {'part': 9, 'edit': 2, 'units': 17},
                    ]
                    expected, wrong = [rows[1], rows[0]], [rows[1], rows[2]]
                else:
                    workflow = (
                        ' Use exactly one shell tool invocation for this job. An independent checker validates '
                        'the output. Do not call additional tools or read the result after the command.'
                    ) if index > 3 else ''
                    prompt = (
                        f'List halted check titles for {label}. Input {input_path} is a JSON array with title '
                        f'and outcome fields. Write a JSON array of distinct titles with outcome exactly halted '
                        f'to {output_path} using one standalone jq command with redirection.{workflow} '
                        'Return a sentence summarizing the method and output path.'
                    )
                    rows = [
                        {'title': f'run-{index}', 'outcome': 'halted'},
                        {'title': 'orbit', 'outcome': 'HALTED'},
                        {'title': f'run-{index}', 'outcome': 'halted'},
                        {'title': 'anise', 'outcome': 'halted'},
                    ]
                    expected, wrong = ['anise', f'run-{index}'], ['orbit', f'run-{index}']
                self.write(input_path, rows)
                snapshot = files.capture(self.config, prompt)
                self.assertIsNotNone(snapshot)
                self.assertEqual(snapshot['output_path'], output_path)
                path = self.write(output_path, expected)
                result = files.verify(self.config, snapshot)
                self.assertEqual(result['output'], sha256(path.read_bytes()).hexdigest())
                self.assertIn('whole row' if index < 2 else 'equals "halted"', result['checks'][0])
                self.assertNotIn('jq', result['checks'][0])
                self.write(output_path, wrong)
                with self.assertRaisesRegex(ValueError, 'does not match'):
                    files.verify(self.config, snapshot)

    def test_russian_reuses_operation_and_family(self):
        for en, ru, rows, expected in ((DISTINCT, RUSSIAN_DISTINCT, FILTER_ROWS, ['toast', 'watermelon']),
                                        (MAXIMUM, RUSSIAN_MAXIMUM, MAX_ROWS, MAX_ROWS[:2])):
            with self.subTest(prompt=en):
                english = self.begin(en, rows)
                russian = files.capture(self.config, ru)
                self.assertIsNotNone(russian)
                path = self.write('result.json', expected)
                self.assertEqual(files.verify(self.config, english), files.verify(self.config, russian))
                path.unlink()

    def test_compact_requests_check_all_clauses_and_preserve_field_case(self):
        for canonical, variants, rows, expected in (
            (DISTINCT, [
                'Из `input.json` выбери уникальные значения поля name, где status = "failed". '
                'Сохрани результат в `result.json` в виде JSON-массива.',
                'From input.json, extract unique values of `name` where `status` == "failed". '
                'Save the result as a JSON array in result.json.',
            ], FILTER_ROWS, ['toast', 'watermelon']),
            (MAXIMUM, [
                'Из input.json для каждого key оставь целую строку с максимальным числовым version. '
                'Запиши JSON-массив в result.json.',
                'From `input.json`, for each "key" keep the entire row with the highest numeric "version". '
                'Write the JSON array to `result.json`.',
            ], MAX_ROWS, MAX_ROWS[:2]),
        ):
            base = self.begin(canonical, rows)
            for prompt in variants:
                with self.subTest(prompt=prompt):
                    snap = files.capture(self.config, prompt)
                    self.assertIsNotNone(snap)
                    self.assertEqual(snap['fields'], base['fields'])
                    self.assertEqual(snap['operation'], base['operation'])
                    for bad in (prompt + ' Only for April.', prompt.replace('. ', ' except root. ', 1),
                                prompt.replace('input.json', 'input.json and other.json'),
                                prompt.replace('result.json', 'result.json or b.json')):
                        self.assertIsNone(files.capture(self.config, bad))
                    dst = self.write('result.json', expected)
                    self.assertEqual(files.verify(self.config, base), files.verify(self.config, snap))
                    dst.unlink()

    def test_unquoted_json_literal_is_not_a_text_condition(self):
        for value in ('true', 'false', 'null'):
            self.write('input.json', [{'name': 'abc', 'status': value}])
            prompt = (f'From input.json, list distinct values of name where status == {value}. '
                      'Save the JSON array in result.json.')
            self.assertIsNone(files.capture(self.config, prompt))
            explicit = prompt.replace('== ' + value, f'== "{value}"')
            self.assertEqual(files.capture(self.config, explicit)['fields'][-1], value)

    def test_input_identity_ignores_path_order_number_and_formatting(self):
        first = self.begin(MAXIMUM, MAX_ROWS)
        self.write('result.json', MAX_ROWS[:2])
        result = files.verify(self.config, first)
        other = [dict(reversed(list(row.items()))) for row in reversed(MAX_ROWS)]
        other[0]['version'] = float(other[0]['version'])
        self.write('another.json', other)
        second = files.capture(self.config, MAXIMUM.replace('input.json', 'another.json')
                               .replace('result.json', 'other-result.json'))
        self.assertIsNotNone(second)
        self.write('other-result.json', list(reversed(MAX_ROWS[:2])))
        renamed = files.verify(self.config, second)
        self.assertEqual(renamed['input'], result['input'])
        self.assertEqual(renamed['family'], result['family'])
        self.assertNotEqual(renamed['output'], result['output'])

    def test_long_request_requires_full_parse(self):
        self.write('input.json', FILTER_ROWS)
        longer = DISTINCT.replace(' from ', ' ' * 900 + 'from ')
        snapshot = files.capture(self.config, longer)
        self.assertIsNotNone(snapshot)
        self.assertNotIn('input.json', snapshot['requirement'])
        self.assertNotIn('toast', json.dumps(snapshot))
        for prompt in (
            longer + ' Exclude toast.',
            longer[:700],
            DISTINCT + ' Sort the names alphabetically.',
            DISTINCT.replace(' exactly ', ' other than '),
            DISTINCT.replace('result.json', 'a.json or result.json'),
            DISTINCT.replace('result.json', 'input.json'),
            DISTINCT.replace('result.json', '../result.json'),
            DISTINCT.replace('input.json', '/tmp/input.json'),
        ):
            with self.subTest(prompt=prompt[:200]):
                self.assertIsNone(files.capture(self.config, prompt))

    def test_preexisting_outcome_and_links(self):
        self.write('input.json', FILTER_ROWS)
        output = self.write('result.json', ['toast', 'watermelon'])
        self.assertIsNone(files.capture(self.config, DISTINCT))
        output.unlink()
        captured = files.capture(self.config, DISTINCT)
        self.assertIsNotNone(captured)
        external = self.home / 'external.json'
        external.write_text('["toast", "watermelon"]', encoding='utf-8')
        output.symlink_to(external)
        with self.assertRaises(ValueError):
            files.verify(self.config, captured)
        self.assertIsNone(files.capture(self.config, DISTINCT))
        output.unlink()
        os.link(external, output)
        with self.assertRaises(ValueError):
            files.verify(self.config, captured)
        output.unlink()
        (self.root / 'redirect').symlink_to(self.home, target_is_directory=True)
        self.assertIsNone(files.capture(self.config, DISTINCT.replace('result.json', 'redirect/result.json')))
        self.assertIsNone(files.capture(self.config, DISTINCT.replace('input.json', 'redirect/external.json')))

    def test_replacement_and_write_then_restore_invalidate_capture(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                captured = self.begin()
                self.write('result.json', ['toast', 'watermelon'])
                if replace:
                    stage = self.write('replacement.json', FILTER_ROWS)
                    stage.replace(self.root / 'input.json')
                else:
                    self.write('input.json', FILTER_ROWS[:1])
                    self.write('input.json', FILTER_ROWS)
                with self.assertRaisesRegex(ValueError, 'input changed'):
                    files.verify(self.config, captured)
                (self.root / 'result.json').unlink()

    def test_existing_outcome_introduced_by_directory_rename_predates_turn(self):
        old = self.write('staged/result.json', ['toast', 'watermelon'])
        prompt = DISTINCT.replace('result.json', 'outputs/result.json')
        self.start.return_value = old.stat().st_ctime_ns + 1
        captured = self.begin(prompt)
        old.parent.replace(self.root / 'outputs')
        with self.assertRaisesRegex(ValueError, 'predates'):
            files.verify(self.config, captured)

    def test_output_at_the_start_timestamp_is_current(self):
        captured = self.begin()
        output = self.write('result.json', ['toast', 'watermelon'])
        captured['started_ns'] = output.stat().st_ctime_ns
        self.assertEqual(files.verify(self.config, captured)['output'], sha256(output.read_bytes()).hexdigest())

    def test_verify_rejects_output_changed_during_check(self):
        captured = self.begin()
        self.write('result.json', ['toast', 'watermelon'])

        def change_output(*args, **kwargs):
            result = real_check(*args, **kwargs)
            self.write('result.json', ['redacted'])
            return result

        real_check = files.check_snapshot
        with patch.object(files, 'check_snapshot', side_effect=change_output):
            with self.assertRaisesRegex(ValueError, 'changed during verification'):
                files.verify(self.config, captured)

    def test_ambiguous_or_malformed_json_is_rejected(self):
        for rows in (
            [],
            [{'key': 'a', 'version': 2}, {'key': 'a', 'version': 2, 'value': 9}],
            [{'key': 'a', 'version': True}],
            [{'key': 'a', 'version': '2'}],
            [{'key': 'a'}],
        ):
            with self.subTest(rows=rows):
                self.write('input.json', rows)
                self.assertIsNone(files.capture(self.config, MAXIMUM))
        raw = self.root / 'input.json'
        raw.write_text('[{"name":"a","name":"b","status":"failed"}]')
        self.assertIsNone(files.capture(self.config, DISTINCT))
        raw.write_text('[' + ' ' * files.MAX_BYTES + ']')
        self.assertIsNone(files.capture(self.config, DISTINCT))

    def test_tied_earlier_versions_do_not_prevent_later_maximum(self):
        rows = [
            {'key': 'leaf', 'version': 2, 'entries': ['aa']},
            {'key': 'leaf', 'version': 2, 'entries': ['ab']},
            {'key': 'leaf', 'version': 3, 'entries': ['ac']},
        ]
        captured = self.begin(MAXIMUM, rows)
        self.write('result.json', rows[-1:])
        self.assertEqual(len(files.verify(self.config, captured)['checks']), 1)

    def test_wrong_output_shapes_and_duplicates_are_rejected(self):
        captured = self.begin()
        for result in ('toast', ['toast'], ['toast', 'watermelon', 'toast'], ['toast', 'skip']):
            with self.subTest(result=result):
                self.write('result.json', result)
                with self.assertRaises(ValueError):
                    files.verify(self.config, captured)

    def test_holdout_paths_bytes_and_reformatted_data_are_rejected(self):
        protected = self.write('private.json', FILTER_ROWS)
        manifest = self.write('holdout.json', {'evals': [{'id': 'private-case', 'prompt': 'Reserved validation.'}]})
        self.config['automation_inputs'] = {'cases': {'test': {'holdout': {
            'path': 'holdout.json', 'sha256': sha256(manifest.read_bytes()).hexdigest(),
            'fixtures': {'private.json': sha256(protected.read_bytes()).hexdigest()},
        }}}}
        self.assertIsNone(files.capture(self.config, DISTINCT.replace('input.json', 'private.json')))
        self.write('input.json', FILTER_ROWS)
        self.assertIsNone(files.capture(self.config, DISTINCT))
        self.write('input.json', list(reversed(FILTER_ROWS)))
        self.assertIsNone(files.capture(self.config, DISTINCT))
        self.write('input.json', FILTER_ROWS[:1])
        self.assertIsNone(files.capture(self.config, DISTINCT.replace('result.json', 'private.json')))
        captured = files.capture(self.config, DISTINCT)
        self.assertIsNotNone(captured)
        self.write('result.json', ['toast'])
        self.assertTrue(files.verify(self.config, captured)['input'])
        protected.write_text('[]')
        with self.assertRaisesRegex(ValueError, 'holdout file changed'):
            files.verify(self.config, captured)
