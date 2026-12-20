from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.test_learning_capture import CAPTURE, capture


class CodexOutcomeCaptureTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / 'plugin-data'
        self.rollout = self.root / 'rollout.jsonl'
        stack.enter_context(mock.patch.dict(os.environ, {
            'HOME': str(self.root),
            'PLUGIN_ROOT': str(CAPTURE.parents[1]),
            'PLUGIN_DATA': str(self.data),
        }, clear=True))
        stack.enter_context(mock.patch.object(capture, 'enabled', return_value=True))
        self.inventory = stack.enter_context(mock.patch.object(capture, 'inventory', return_value=[]))
        self.observe = stack.enter_context(mock.patch.object(capture, 'observe', return_value=True))
        self.append({'type': 'session_meta', 'payload': {
            'id': 'session', 'source': 'cli', 'originator': 'codex_cli_rs',
        }})

    def append(self, row):
        with self.rollout.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row) + '\n')

    def native(self, kind, **fields):
        self.append({'type': 'event_msg', 'timestamp': '2026-01-02T03:04:05.321Z',
                     'payload': {'type': kind, 'thread_id': 'session', 'turn_id': 'turn', **fields}})

    def hook(self, name, **fields):
        return capture.capture({'hook_event_name': name, 'cwd': str(self.root),
                                'session_id': 'session', 'turn_id': 'turn',
                                'transcript_path': str(self.rollout), **fields})

    def outcomes(self):
        return [call.args[2] for call in self.observe.call_args_list if call.args[2]['role'] != 'user']

    def post(self, identity, result=None, name='exec'):
        self.hook('PostToolUse', tool_name=name, tool_use_id=identity, tool_response=result)

    def token_sample(self, count, **changes):
        def usage(n):
            return {'input_tokens': n * 12, 'output_tokens': n * 4,
                    'cached_input_tokens': n * 2, 'cache_write_input_tokens': 0}
        self.append({'type': 'event_msg', 'payload': {'type': 'token_count', **changes, 'info': {
            'total_token_usage': usage(count), 'last_token_usage': usage(1)}}})

    def test_untagged_usage_requires_unambiguous_totals_and_exact_request_count(self):
        self.native('task_started', turn_id='previous')
        self.token_sample(1)
        self.native('task_complete', turn_id='previous')
        self.hook('UserPromptSubmit', prompt='Go')
        self.native('task_started', started_at=1767323044)
        for i in (2, 3):
            self.token_sample(i)
            self.token_sample(i)  # A repeated cumulative sample is not another request.
            self.hook('PostModelRequest', status='completed', kind='sampling', request_id=f'r{i}')
        self.hook('Stop', last_assistant_message='Done')
        [outcome] = self.outcomes()
        self.assertEqual(outcome['capture_facts']['journal']['usage'], {
            'input_tokens': 24, 'output_tokens': 8, 'cache_read_tokens': 4, 'cache_write_tokens': 0,
        })
        self.assertNotIn('finished_at_ms', outcome['capture_facts']['journal'])

    def test_partial_or_mixed_usage_keeps_unknown_costs(self):
        before = self.rollout.read_bytes()
        for case in ('unseen', 'overlap', 'missing', 'counter_reset', 'other_root', 'no_requests'):
            with self.subTest(case=case):
                self.rollout.write_bytes(before)
                self.native('task_started', started_at=1767323044)
                if case == 'overlap':
                    self.native('task_started', turn_id='concurrent')
                self.token_sample(3 if case == 'unseen' else 1)
                if case == 'counter_reset':
                    self.token_sample(0)
                if case == 'other_root':
                    self.token_sample(2, root_turn_id='different')
                count = 2 if case in ('missing', 'other_root') else (0 if case == 'no_requests' else 1)
                report = capture.turn_journal(str(self.rollout), 'session', 'turn', model_steps=count)
                self.assertNotIn('usage', report)

    def test_short_completion_carries_native_metadata_once(self):
        self.native('task_started', started_at=1767323044)
        self.hook('UserPromptSubmit', prompt='Go?')
        self.native('task_complete', completed_at=1767323045)
        for _ in range(2):
            self.hook('Stop', last_assistant_message='OK')
        [outcome] = self.outcomes()
        self.assertEqual((outcome['role'], outcome['text']), ('assistant', 'OK'))
        self.assertEqual(outcome['capture_facts']['journal'], {
            'client': 'codex_cli', 'started_at_ms': 1767323044000, 'finished_at_ms': 1767323045000,
            'timing': {'live': True, 'clock': 'wall', 'start_ms': 1767323044000,
                       'end_ms': 1767323045321, 'outcome': 'completed'},
        })

    def test_abandoned_turn_retains_tool_facts_and_deduplicates(self):
        self.hook('UserPromptSubmit', prompt='Go')
        self.post('pending')
        self.native('item_completed', item={'type': 'CommandExecution', 'id': 'pending',
                                            'status': 'completed', 'exit_code': 0,
                                            'command': ['echo', 'private'], 'aggregated_output': 'private'})
        self.native('turn_aborted')
        for _ in range(2):
            self.hook('Stop', last_assistant_message='Partial output')
        [outcome] = self.outcomes()
        self.assertEqual((outcome['role'], outcome['text']), ('abandoned', ''))
        self.assertEqual(outcome['tool_events'], [
            {'id': 'pending', 'tool': 'command', 'status': 'unknown', 'origin': 'both', 'completed': True},
        ])
        self.hook('UserPromptSubmit', turn_id='next', prompt='Try again')
        self.assertIsNone(self.observe.call_args.args[2]['target_turn'])

    def test_preserves_129_hook_completions_including_final_error(self):
        self.hook('UserPromptSubmit', prompt='Go')
        for number in range(129):
            self.post(str(number), {'isError': number == 128, 'private': 'do not keep'})
        self.hook('Stop', last_assistant_message='OK')
        [outcome] = self.outcomes()
        self.assertEqual(len(outcome['tool_events']), 129)
        self.assertEqual((outcome['tool_events'][-1]['id'], outcome['tool_events'][-1]['status']), ('128', 'error'))
        self.assertNotIn('do not keep', json.dumps(outcome))

    def test_merges_matching_ids_without_losing_status_or_inventing_success(self):
        self.hook('UserPromptSubmit', prompt='Go')
        self.post('same')
        self.post('same')
        self.post('hook')
        self.native('item_completed', item={'type': 'CommandExecution', 'id': 'same',
                                            'status': 'failed', 'exit_code': 1})
        self.native('item_completed', item={'type': 'CommandExecution', 'id': 'transcript',
                                            'status': 'completed', 'exit_code': 0})
        self.hook('Stop', last_assistant_message='OK')
        [outcome] = self.outcomes()
        self.assertEqual({event['id']: (event['origin'], event['status']) for event in outcome['tool_events']},
                         {'same': ('both', 'error'), 'transcript': ('transcript', 'unknown'),
                          'hook': ('hook', 'unknown')})
        self.assertEqual(len(outcome['tool_events']), 3)

    def test_conflicting_status_cannot_turn_a_result_sample_into_proof(self):
        self.hook('UserPromptSubmit', prompt='Go')
        self.post('conflict', {'isError': True}, name='mcp')
        self.native('item_completed', item={'type': 'McpToolCall', 'id': 'conflict', 'status': 'completed',
                                            'result': {'content': [{'text': 'untrusted sample'}]}})
        self.hook('Stop', last_assistant_message='OK')
        [outcome] = self.outcomes()
        self.assertEqual(outcome['tool_events'], [{
            'id': 'conflict', 'tool': 'mcp', 'status': 'unknown', 'completed': True,
            'countable': False, 'origin': 'both', 'native_conflict': True,
        }])

    def test_failed_or_contradictory_reads_cannot_reenter_through_unchanged_files(self):
        versions = []
        items = []
        for identity in ('failed', 'conflicting-hooks', 'conflicting-items', 'valid'):
            content = f'synthetic {identity}'
            skill = self.root / identity / 'SKILL.md'
            skill.parent.mkdir()
            skill.write_text(content, encoding='utf-8')
            versions.append({'path': str(skill), 'hash': hashlib.sha256(content.encode()).hexdigest(),
                             'snapshot_hash': 'a' * 64})
            items.append({'type': 'CommandExecution', 'id': identity, 'command': ['cat', str(skill)],
                          'cwd': self.root.as_uri(), 'status': 'completed', 'exit_code': 0,
                          'aggregated_output': content, 'parsed_cmd': [{'type': 'read', 'path': str(skill)}]})
        self.inventory.return_value = versions
        self.hook('UserPromptSubmit', prompt='Go')
        for item in items:
            self.native('item_completed', item=item)
        self.post('failed', {'exit_code': 1}, name='Bash')
        self.post('conflicting-hooks', {'exit_code': 0}, name='Bash')
        self.post('conflicting-hooks', {'exit_code': 1}, name='Bash')
        self.native('item_completed', item={**items[2], 'exit_code': 1, 'status': 'failed'})
        self.post('valid', {'exit_code': 0}, name='Bash')
        self.hook('Stop', last_assistant_message='OK')
        [outcome] = self.outcomes()
        self.assertEqual(len(outcome['tool_events']), 4)
        self.assertEqual(outcome['capture_facts']['journal']['reads'], [{**versions[-1], 'id': 'valid'}])
        self.assertEqual([row['path'] for row in outcome['loaded']], [versions[-1]['path']])
        self.assertCountEqual(outcome['capture_facts']['journal']['exclude_candidates'],
                              [{'path': row['path']} for row in versions[:-1]])

    def test_receipt_pins_tree_at_completed_read_even_if_tree_changes_before_stop(self):
        content = 'synthetic read content'
        skill = self.root / 'skill' / 'SKILL.md'
        skill.parent.mkdir()
        skill.write_text(content, encoding='utf-8')
        version = {'path': str(skill), 'hash': hashlib.sha256(content.encode()).hexdigest(),
                   'snapshot_hash': 'a' * 64}
        self.inventory.return_value = [version]
        self.hook('UserPromptSubmit', prompt='Go')
        self.native('item_completed', item={'type': 'CommandExecution', 'id': 'read-1',
                                            'command': ['cat', str(skill)], 'cwd': self.root.as_uri(),
                                            'status': 'completed', 'exit_code': 0, 'aggregated_output': content,
                                            'parsed_cmd': [{'type': 'read', 'path': str(skill)}]})
        self.post('read-1')
        state_files = [path for path in self.data.rglob('*.json')]
        self.assertTrue(state_files)
        self.assertTrue(all(content not in path.read_text() for path in state_files))
        self.inventory.return_value = [{**version, 'snapshot_hash': 'b' * 64}]
        self.hook('Stop', last_assistant_message='OK')
        [outcome] = self.outcomes()
        self.assertEqual(outcome['loaded'], [])
        self.assertEqual(outcome['capture_facts']['journal']['reads'], [{**version, 'id': 'read-1'}])

    def test_buffered_native_read_is_bound_only_if_snapshot_existed_at_the_hook(self):
        content = 'synthetic read content'
        skill = self.root / 'skill' / 'SKILL.md'
        skill.parent.mkdir()
        skill.write_text(content, encoding='utf-8')
        version = {'path': str(skill), 'hash': hashlib.sha256(content.encode()).hexdigest()}
        self.inventory.return_value = [version]
        self.hook('UserPromptSubmit', prompt='Go')
        self.hook('PostToolUse', tool_name='exec', tool_use_id='read-1',
                  tool_input={'command': 'cat skill/SKILL.md'})
        self.native('item_completed', item={'type': 'CommandExecution', 'id': 'read-1',
                                            'command': ['cat', 'skill/SKILL.md'], 'cwd': self.root.as_uri(),
                                            'status': 'completed', 'exit_code': 0, 'aggregated_output': content,
                                            'parsed_cmd': [{'type': 'read', 'path': 'skill/SKILL.md'}]})
        self.inventory.return_value = [{**version, 'snapshot_hash': 'b' * 64}]
        self.hook('Stop', last_assistant_message='OK')
        [outcome] = self.outcomes()
        self.assertNotIn('reads', outcome['capture_facts']['journal'])
