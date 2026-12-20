"""Exercise bounded native facts from hook payloads to the Reflect inputs."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from plugins.skillcraft.src.hermes import hermes_learning
from scripts import learning, learning_tasks
from scripts.learning_reflection import _evidence
from scripts.learning_task_receipts import turn_verified_facts
from scripts.learning_turn_facts import capture_summary, turn_facts
from scripts.utils import write_json
from tests.test_learning_capture import capture


class TurnFactsTest(unittest.TestCase):
    def test_codex_work_reaches_reflect_even_with_a_short_reply(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch('scripts.learning_experience_publish.wake_recovery'))
        project = home / 'project'
        project.mkdir()
        write_json(project / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'sources': ['sessions'], 'selection': 'all',
            'automation': {'reflect': True, 'create': True, 'auto_apply': False,
                           'ab_before_apply': False, 'scheduler': {'enabled': False},
                           'after_turn': {'enabled': False}, 'harnesses': {'codex': {'model': 'offline'}}},
        })
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(project)]), 0)

        def observe(role, text, **fields):
            payload = {'project': str(project), 'role': role, 'text': text, 'harness': 'codex',
                       'session': 'session', 'turn': 'turn', 'loaded': [], **fields}
            with patch('sys.stdin', io.StringIO(json.dumps(payload))), redirect_stdout(io.StringIO()):
                self.assertEqual(learning.main(['observe']), 0)

        transcript = home / 'rollout.jsonl'
        path = str(project / 'private-project-fragment.txt')
        tool_items = [
            {'id': 'write', 'type': 'FileChange', 'status': 'completed', 'changes': {path: {'diff': 'private-diff'}}},
            {'id': 'read', 'type': 'CommandExecution', 'status': 'completed',
             'command': ['cat', path], 'cwd': str(project), 'exit_code': 0, 'aggregated_output': 'private-document'},
            {'id': 'fail', 'type': 'CommandExecution', 'status': 'failed', 'command': ['pytest'],
             'exit_code': 1, 'aggregated_output': 'private-test-error\n= 2 failed, 1 passed in 0.1s ='},
            {'id': 'pass', 'type': 'CommandExecution', 'status': 'completed',
             'command': ['pytest'], 'exit_code': 0, 'aggregated_output': 'private-test-output\n= 3 passed in 0.1s ='},
            {'id': 'absent', 'type': 'McpToolCall', 'status': 'denied'},
            {'id': 'write-page', 'type': 'McpToolCall', 'status': 'completed', 'tool': 'update_page',
             'server': 'wiki', 'arguments': {'page_id': 'secret-page-id', 'content': 'private-content'},
             'result': {'content': [{'type': 'text', 'text': 'private-page-response'}],
                        'structuredContent': {'title': 'private-new-title'}}},
            {'id': 'read-page', 'type': 'McpToolCall', 'status': 'completed', 'tool': 'get_page',
             'server': 'wiki', 'arguments': {'page_id': 'secret-page-id'},
             'result': {'content': [{'type': 'text', 'text': 'private-page-body'}],
                        'structuredContent': {'title': 'private-new-title'}}},
        ]
        lines = [{'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 'session',
                                                    'turn_id': 'turn', 'item': item}}
                 for item in tool_items]
        transcript.write_text('\n'.join(map(json.dumps, lines)))
        events = capture.completed_tool_events(str(transcript), 'session', 'turn')
        observe('user', 'Update the generated fragment and confirm both checks.')
        observe('assistant', 'Done.', tool_events=events)
        config = learning.config_for(project)
        with learning.connection(config) as db:
            facts = turn_facts(db, 'codex', 'session', 'turn')
            self.assertEqual(facts['tool_calls'], 6)
            observed = facts['actions']
            self.assertEqual([x.get('exit_code') for x in observed if x['area'] == 'tests'], [1, 0])
            self.assertEqual([x['area'] for x in observed if x.get('read_after_change')], ['file', 'wiki'])
            self.assertEqual([x['reported']['tests'] for x in observed if x['area'] == 'tests'],
                             [{'failed': 2, 'passed': 1}, {'passed': 3}])
            self.assertEqual(observed[-1]['matching_returned_fields'], ['title'])
            result = turn_verified_facts(db, config, 'codex', 'session', 'turn')
            self.assertIsNone(result['result'])
            self.assertIsNone(result['repair_diagnostic'])
            item, = learning_tasks.plan(db, config)
            row, = item['rows']
            evidence = _evidence(row)
            self.assertEqual(evidence['kind'], 'model_inference')
            self.assertEqual(evidence['verified_expectations'], [])
            self.assertEqual(evidence['observed_work']['tool_calls'], 6)
            self.assertNotIn('private-', json.dumps([dict(x) for x in db.execute('SELECT * FROM observations')]))
            self.assertNotIn('secret-page-id', json.dumps(evidence))

    def test_ordered_native_check_keeps_test_totals_after_long_diagnostics(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        transcript = home / 'rollout.jsonl'
        rows = []
        for i in range(2):
            output = 'private-test-log' * 75 + '\nRan 2 tests in 0.001s\n\n'
            output += 'OK\n' if i else 'FAILED (failures=1)\n'
            item = {'id': str(i), 'type': 'CommandExecution', 'status': 'completed' if i else 'failed',
                    'command': ['/bin/zsh', '-lc', './bin/python3 -m unittest test_period'],
                    'cwd': str(home), 'duration': {'secs': 1, 'nanos': 0}, 'exit_code': 0 if i else 1,
                    'aggregated_output': output}
            rows.append({'type': 'event_msg', 'timestamp': f'2026-01-01T00:00:0{i+1}Z',
                         'payload': {'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                                     'started_at_ms': 1767225600000 + 1000*i, 'item': item}})
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        events = capture.completed_tool_events(str(transcript), 's', 't')
        self.assertTrue(all('native_command' in event for event in events))
        self.assertEqual(events[1]['status'], 'unknown')
        summary = capture_summary(events, {}, {}, 'codex')
        self.assertEqual([x.get('reported', {}).get('tests') for x in summary['actions']],
                         [{'ran': 2, 'failures': 1}, {'ran': 2}])
        self.assertNotIn('private-test-log', json.dumps(summary))

    def test_failed_unittest_summary_is_not_a_passing_exit_receipt(self):
        events = [{'id': str(i), 'tool': 'command', 'status': 'unknown', 'completed': True,
                   'command_sample': {'command': 'python3 -m unittest', 'exit_code': 0, 'cwd': '/project',
                                      'output': 'Ran 2 tests in 0.001s\n\n' + result}}
                  for i, result in enumerate(('FAILED (failures=1)', 'OK'))]
        first, last = capture_summary(events, {}, {}, 'codex')['actions']
        self.assertEqual(first['status'], 'error')
        self.assertTrue(last.get('reran_failed_check'))

    def test_reported_ci_slide_and_measurement_shapes_are_bounded(self):
        def event(identity, operation, result):
            return {'id': identity, 'tool': 'mcp', 'native_operation': operation,
                    'status': 'ok', 'completed': True, 'result_sample': json.dumps(result)}

        summary = capture_summary([
            event('1', 'get_check_runs', {'check_runs': [{'conclusion': 'success', 'name': 'private-name'},
                                                         {'conclusion': 'failure'}]}),
            event('2', 'get_slide', {'pageElements': [{'text': 'private-slide'}]}),
            event('3', 'render_slide', {'width': 960, 'height': 540, 'url': 'private-url'}),
            event('4', 'query', {'value': 35.5, 'unit': 'percent', 'period': 'hour'}),
            event('5', 'query', {'value': 100, 'unit': 'private-unit', 'period': 'month'}),
        ], {}, None, 'opencode')
        self.assertEqual([action.get('reported') for action in summary['actions']], [
            {'ci_conclusions': {'failure': 1, 'success': 1}},
            {'slide_elements': 1}, {'render_dimensions_px': [960, 540]},
            {'measurement': {'value': 35.5, 'unit': 'percent', 'period': 'hour'}}, None,
        ])
        self.assertNotIn('private-', json.dumps(summary))

    def test_hermes_scopes_lifecycle_and_does_not_count_review_iterations_as_tools(self):
        context = Mock()
        context.session_surface.return_value = 'cli'
        with TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            project = home / 'project'
            markdown = project / 'demo/SKILL.md'
            context.session_cwd.return_value = str(project)
            enrollment = {'root': str(project), 'versions': [{'path': str(markdown)}]}
            payloads = []

            def command(home, verb, *args, payload=None):
                if payload is not None:
                    payloads.append(payload)
                return enrollment if verb == 'inventory' else {'inserted': True}

            with patch.object(hermes_learning, 'run_learning', side_effect=command):
                adapter = hermes_learning.Learning(context, lambda: home)
                adapter.start(session_id='s', turn_id='turn', task_id='task', user_message='Use demo.')
                adapter.skill_lifecycle(session_id='s', task_id='foreign', action='loaded', skill_name='other')
                adapter.skill_lifecycle(session_id='s', task_id='task', action='loaded', skill_name='demo',
                                        reuse_after_patch=True)
                adapter.finish(session_id='s', turn_id='turn', assistant_response='Done.',
                               conversation_history=[{'role': 'assistant', 'content': 'Done.'}],
                               review_signals={'tool_iterations_since_skill_review': 15, 'skill_review_due': True,
                                               'user_turns_since_memory_review': 120})
            assistant = payloads[-1]
            self.assertEqual(assistant['tool_events'], [])
            journal = assistant['capture_facts'].pop('journal')
            self.assertEqual(journal.pop('client'), 'hermes')
            self.assertEqual(journal.pop('task_id'), 'task')
            self.assertGreaterEqual(journal.pop('finished_at_ms'), journal.pop('started_at_ms'))
            timing = journal.pop('timing')
            self.assertGreaterEqual(timing.pop('end_ms'), timing.pop('start_ms'))
            self.assertEqual(timing, {'live': True, 'clock': 'monotonic', 'outcome': 'completed'})
            self.assertEqual(journal, {})
            self.assertEqual(assistant['capture_facts'], {
                'available': ['demo'], 'native_loaded': ['demo'], 'reused_after_patch': ['demo'],
                'review_signals': {'skill_review_due': True, 'tool_iterations_since_skill_review': 15},
            })
