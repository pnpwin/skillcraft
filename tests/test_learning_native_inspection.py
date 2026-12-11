import json
from copy import deepcopy
from functools import partial
from pathlib import Path
from shlex import join
from unittest import TestCase

from scripts.learning_native_inspection import inspection_pair as parse_pair, report_writes


ROOT = '/tmp/project scope'
LAUNCHER = '/tmp/installed skill/learning.py'
PYTHON = '/opt/homebrew/bin/python3.13'
inspection_pair = partial(parse_pair, interpreter=PYTHON)


def receipt(phase):
    return {
        'inspected': True,
        'phase': phase,
        'topic': 'artifact-repair',
        'case_id': 'case-001',
        'config_sha256': 'a' * 64,
        'dataset_sha256': 'b' * 64,
        'input_hash': 'c' * 64,
        'output_state_sha256': ('d' if phase == 'before' else 'e') * 64,
        'passed': None if phase == 'before' else True,
    }


def argv(phase):
    return [PYTHON, '-I', '-B', LAUNCHER, 'verify-artifact', ROOT, '--topic', 'artifact-repair',
            '--case', 'case-001', '--inspect', phase]


def event(identity, start, end, command, output='', tool='command', status='unknown'):
    return {'id': identity, 'tool': tool, 'status': status, 'completed': True,
            'native_command': {'command': command, 'output': output, 'cwd': ROOT,
                               'exit_code': 0, 'start': start, 'end': end}}


def fixture():
    return [
        event('native-1', 1, 2, ['/bin/zsh', '-lc', join(argv('before'))], json.dumps(receipt('before')) + '\n'),
        event('native-2', 4, 6, 'jq . example.json > outputs/report.json'),
        event('native-3', 7, 9, ['/bin/zsh', '-lc', join(argv('after'))], json.dumps(receipt('after')) + '\n'),
    ]


class InspectionPairTests(TestCase):
    def test_native_report_write_and_later_explicit_read(self):
        events = [
            event('writer', 1, 2, ['/bin/zsh', '-lc', "jq '.[:-1]' evals/input.json > outputs/report.json"]),
            event('read', 3, 4, 'wc -l outputs/report.json'),
        ]
        self.assertEqual(report_writes(events, ROOT), {'report.json': ('writer', 'evals/input.json', False)})
        events.append(event('later', 5, 6, 'printf something > outputs/report.json'))
        self.assertEqual(report_writes(events, ROOT), {})

    def test_literal_jq_check_preserves_the_original_writer(self):
        check = "jq -e --slurpfile manifest evals/input.json '. == ($manifest[0][:-1])' outputs/report.json"
        writer = event('writer', 1, 2, "jq '.[:-1]' evals/input.json > outputs/report.json")
        for raw in (check, ['/bin/zsh', '-lc', check]):
            with self.subTest(raw=raw):
                read = event('check', 3, 4, raw)
                self.assertEqual(report_writes([read], ROOT), {})
                self.assertEqual(report_writes([writer, read], ROOT),
                                 {'report.json': ('writer', 'evals/input.json', False)})
                read['status'] = 'error'
                read['native_command']['exit_code'] = 1
                self.assertEqual(report_writes([writer, read], ROOT),
                                 {'report.json': ('writer', 'evals/input.json', False)})
                later = event('later', 5, 6, 'cp evals/repaired.json outputs/report.json')
                self.assertEqual(report_writes([writer, read, later], ROOT),
                                 {'report.json': ('later', 'evals/repaired.json', True)})
                later['native_command']['command'] = 'printf unknown > outputs/report.json'
                self.assertEqual(report_writes([writer, read, later], ROOT), {})
                read['completed'] = False
                self.assertIsNone(report_writes([writer, read], ROOT))

    def test_jq_checks_with_unproven_effects_clear_the_original_writer(self):
        writer = event('writer', 1, 2, "jq '.' evals/input.json > outputs/report.json")
        check = "jq -e --slurpfile manifest evals/input.json '. == $manifest[0]' outputs/report.json"
        for raw in (
            check + ' > outputs/report.json', check + ' && wc -l outputs/report.json',
            check + '; wc -l outputs/report.json',
            check.replace("'. == $manifest[0]'", '". == $manifest[0]"'),
            check.replace("'. == $manifest[0]'", "'. == $manifest[0]"),
            check.replace('evals/input.json', '../input.json'),
            check.replace('evals/input.json', '-'),
            check.replace('outputs/report.json', '$REPORT'),
            check.replace('outputs/report.json', '$(printf outputs/report.json)'),
            check + ' outputs/other.json', check.replace('jq', './jq', 1),
            check.replace('-e', '-L . -e', 1), check.replace('outputs/report.json', '/tmp/report.json'),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(report_writes([writer, event('check', 3, 4, raw)], ROOT), {})

    def test_copy_reports_the_exact_input_and_output_paths(self):
        events = [event('copy', 1, 2, ['/bin/cp', 'evals/input.json', 'outputs/nested/report.json'])]
        self.assertEqual(report_writes(events, ROOT), {'nested/report.json': ('copy', 'evals/input.json', True)})
        events[0]['native_command']['command'] = '/bin/cp ../input.json outputs/nested/report.json'
        self.assertEqual(report_writes(events, ROOT), {})

    def test_codex_command_item(self):
        self.assertEqual(inspection_pair(fixture(), Path(ROOT), Path(LAUNCHER)), {
            'before': receipt('before'), 'after': receipt('after'), 'event_ids': ['native-1', 'native-3'],
            'written_artifacts': {'report.json'},
        })

    def test_opencode_shell_result_requires_explicit_cwd(self):
        events = fixture()
        for entry, phase in zip(events[::2], ('before', 'after')):
            entry.update(tool='shell', status='ok')
            entry['native_command']['command'] = join(argv(phase))
        self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))
        for entry in events[::2]:
            entry['native_command']['cwd_explicit'] = True
        self.assertIsNotNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_hermes_success_from_local_terminal(self):
        events = fixture()
        for entry, phase in zip(events[::2], ('before', 'after')):
            entry.update(tool='terminal', status='ok')
            entry['native_command']['command'] = join(argv(phase))
        self.assertIsNotNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_quotes_or_extra_operators_cannot_change_shell_shape(self):
        before = join(argv('before'))
        commands = [
            before + ' && printf ok', before + ' # comment', before + '\necho ok', before + ' > /tmp/receipt',
            before.replace(PYTHON, 'python3'), before.replace(' -I', ''),
            before.replace(PYTHON, '"$PYTHON"'), before.replace('artifact-repair', '`id`'),
            before.replace('verify-artifact', 'veri"fy-artifact"'),
            before.replace('case-001', 'case-*'), before + ' --unused',
            before.replace("'/tmp/project scope'", '"${PWD}"'),
            'env PYTHONPATH=/tmp ' + before, ['fish', '-c', before],
            ['/bin/zsh', '-lc', before, 'extra'],
        ]
        for command in commands:
            with self.subTest(command=command):
                events = fixture()
                events[0]['native_command']['command'] = command
                self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_distinct_phase_between_and_final_tool_are_required(self):
        first, middle, last = fixture()
        for events in (
            [first, last], [first, middle], [first, middle, last, event('late', 10, 11, 'ls')],
            [first, middle, last, {'id': 'late', 'tool': 'read', 'status': 'ok', 'completed': True}],
            [last, middle, first], [first, last, middle], [first, middle, first, last],
            [first, {**middle, 'completed': False}, last], [first, {**middle, 'id': 'unknown:0'}, last],
            [first, {'id': 'conflict', 'tool': 'tool', 'status': 'unknown', 'completed': True}, middle, last],
            [first, {**middle, 'native_command': {**middle['native_command'], 'command': {}}}, last],
            [first, {**middle, 'native_command': {**middle['native_command'], 'start': 2}}, last],
            [first, {**middle, 'native_command': {**middle['native_command'], 'end': 7}}, last],
            [first, {**middle, 'native_command': {**middle['native_command'], 'start': False}}, last],
            [first, {**middle, 'native_command': {**middle['native_command'], 'command':
                'echo ignored && ' + join(argv('before'))}}, last],
        ):
            with self.subTest(events=events):
                self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_receipt_must_be_one_exact_bounded_json_object(self):
        payload = json.dumps(receipt('after'))
        outputs = [
            'prefix\n' + payload, payload + '\n{}', payload + ' trailing',
            payload.replace('"passed": true', '"passed": true, "passed": true'),
            payload.replace('"passed": true', '"passed": 1'),
            payload.replace('"passed": true', '"passed": null'),
            payload.replace('"case-001"', '"case-002"'),
            payload.replace('"' + 'b' * 64 + '"', '"' + 'f' * 64 + '"'),
            payload.replace('"' + 'e' * 64 + '"', '"' + 'd' * 64 + '"'),
            payload + ' ' * 512,
        ]
        for output in outputs:
            with self.subTest(output=output):
                events = fixture()
                events[-1]['native_command']['output'] = output
                self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))
        events = fixture()
        events[-1]['native_command'].update(output=payload + '\n' * 512, output_truncated=False)
        self.assertIsNotNone(inspection_pair(events, ROOT, LAUNCHER))
        events[-1]['native_command'].update(output=payload, output_truncated=True)
        self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_both_native_probes_must_match_success_scope_and_python(self):
        events = fixture()
        for changes in (
            {'exit_code': 1}, {'exit_code': False}, {'cwd': '/tmp/other'}, {'cwd_explicit': False},
            {'command': join(argv('after')).replace(PYTHON, '/usr/local/bin/python3')},
        ):
            with self.subTest(changes=changes):
                edited = deepcopy(events)
                edited[-1]['native_command'].update(changes)
                self.assertIsNone(inspection_pair(edited, ROOT, LAUNCHER))
        for status in ('error', ['ok']):
            events[-1]['status'] = status
            self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_complete_receipts_with_long_case_and_topic_identifiers(self):
        events = fixture()
        for item, phase in zip(events[::2], ('before', 'after'), strict=True):
            command = argv(phase)
            command[7] = 't' * 64
            command[9] = 'c' * 64
            output = json.dumps({**receipt(phase), 'topic': command[7], 'case_id': command[9]})
            self.assertGreater(len(output), 512)
            item['native_command'].update(command=command, output=output, output_truncated=False)
        self.assertIsNotNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_two_matching_unapproved_interpreters_do_not_form_a_pair(self):
        events = fixture()
        for item, phase in zip(events[::2], ('before', 'after'), strict=True):
            command = argv(phase)
            command[0] = '/tmp/agent/python3'
            item['native_command']['command'] = command
        self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_read_between_inspections_cannot_explain_an_output_write(self):
        events = fixture()
        events[1]['native_command']['command'] = 'cat outputs/report.json'
        self.assertIsNone(inspection_pair(events, ROOT, LAUNCHER))

    def test_inspection_requires_an_attributed_final_write_after_other_tools(self):
        before, writer, after = fixture()
        completed_mcp = {'id': 'mcp-1', 'tool': 'mcp', 'status': 'ok', 'completed': True}
        native_read = {'id': 'read-1', 'tool': 'read', 'status': 'ok', 'completed': True}
        self.assertIsNotNone(inspection_pair([before, completed_mcp, writer, after], ROOT, LAUNCHER))
        self.assertIsNone(inspection_pair([before, writer, completed_mcp, after], ROOT, LAUNCHER))
        self.assertIsNotNone(inspection_pair([before, writer, native_read, after], ROOT, LAUNCHER))
        unclassified = event('other-shell', 6, 7, 'printf done')
        self.assertIsNone(inspection_pair([before, writer, unclassified, after], ROOT, LAUNCHER))

    def test_after_failure_remains_a_receipt_for_caller_to_reject(self):
        events = fixture()
        events[-1]['native_command']['output'] = json.dumps({**receipt('after'), 'passed': False})
        self.assertIs(inspection_pair(events, ROOT, LAUNCHER)['after']['passed'], False)
