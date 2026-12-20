from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import socket
import sys
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from scripts import codex_runner
from scripts.runner_dispatch import runner_cli
from tests.test_learning_capture import CAPTURE, capture


class ForegroundTimingTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.rollout = self.root / 'rollout.jsonl'
        stack.enter_context(mock.patch.dict(os.environ, {
            'HOME': str(self.root), 'PLUGIN_ROOT': str(CAPTURE.parents[1]),
            'PLUGIN_DATA': str(self.root / 'plugin-data'),
        }, clear=True))
        stack.enter_context(mock.patch.object(capture, 'enabled', return_value=True))
        stack.enter_context(mock.patch.object(capture, 'inventory', return_value=[]))
        self.observe = stack.enter_context(mock.patch.object(capture, 'observe', return_value=True))
        self.append({'type': 'session_meta', 'payload': {'id': 'session', 'originator': 'skillcraft_ingress'}})

    def append(self, row):
        with self.rollout.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row) + '\n')

    def event(self, kind, millis=0, **extra):
        self.append({'type': 'event_msg', 'timestamp': f'2026-01-02T03:04:05.{millis:03d}Z',
                     'payload': {'type': kind, 'thread_id': 'session', 'turn_id': 'turn', **extra}})

    def hook(self, name, **extra):
        capture.capture({'hook_event_name': name, 'cwd': str(self.root), 'session_id': 'session',
                         'turn_id': 'turn', 'transcript_path': str(self.rollout), **extra})

    def journal(self):
        return self.observe.call_args.args[2]['capture_facts']['journal']

    def test_prompt_provider_must_belong_to_this_session(self):
        self.rollout.write_text('')
        self.append({'type': 'session_meta', 'payload': {
            'id': 'session', 'originator': 'codex_cli_rs', 'model_provider': 'local'}})
        path = str(self.rollout)
        self.assertEqual({'live': True, 'provider': 'local'},
                         capture.prompt_journal(path, 'session', live=True)['timing'])
        self.assertNotIn('timing', capture.prompt_journal(path, 'other', live=True))
        self.assertNotIn('timing', capture.prompt_journal(path, 'session', live=False))

    def test_direct_hooks_keep_foreground_window_without_fabricating_native_end(self):
        self.hook('UserPromptSubmit', prompt='private')
        self.assertEqual({'live': True}, self.journal()['timing'])
        self.assertEqual('codex', self.journal()['client'])
        self.event('task_started', 0, started_at=1767323045)
        self.event('token_count', 10, time_to_first_token_ms=10)
        self.event('agent_reasoning_delta', 20, delta='private reasoning')
        self.event('agent_message', 30, message='complete message item')
        self.hook('Stop', last_assistant_message='private final')
        self.assertEqual({'live': True, 'clock': 'wall', 'start_ms': 1767323045000}, self.journal()['timing'])
        self.hook('Stop', last_assistant_message='private final')
        self.assertEqual(2, self.observe.call_count)

    def test_wall_fragments_only_and_duplicate_terminal(self):
        self.event('task_started', 0, started_at=1767323045)
        self.event('agent_message_content_delta', 10, delta=' ', item_id='private item')
        self.event('agent_message_content_delta', 20, delta='first', item_id='private item')
        self.event('agent_message_content_delta', 20, delta='first', item_id='private item')
        self.event('agent_message_content_delta', 30, delta='other root', root_turn_id='child')
        self.event('agent_message_content_delta', 40, delta='last', item_id='private item')
        self.event('task_complete', 50, usage={'input_tokens': 10, 'output_tokens': 12})
        self.event('task_complete', 50, usage={'input_tokens': 10, 'output_tokens': 12})
        journal = capture.turn_journal(str(self.rollout), 'session', 'turn')
        self.assertEqual({'clock': 'wall', 'start_ms': 1767323045000, 'first_text_ms': 1767323045020,
                          'last_text_ms': 1767323045040, 'fragments_ms': [1767323045020, 1767323045040],
                          'outcome': 'completed', 'end_ms': 1767323045050}, journal['timing'])
        self.assertEqual({'input_tokens': 10, 'output_tokens': 12}, journal['usage'])

    def test_delayed_vs_direct_abort_and_duplicate_stop(self):
        self.hook('UserPromptSubmit', prompt='private')
        self.event('turn_aborted', 40, reason='interrupted')
        self.hook('UserPromptSubmit', turn_id='next', prompt='again')
        recovered, prompt = [call.args[2] for call in self.observe.call_args_list[1:]]
        self.assertEqual('abandoned', recovered['role'])
        terminal = recovered['capture_facts']['journal']['timing']
        self.assertEqual('cancelled', terminal['outcome'])
        self.assertNotIn('live', terminal)
        self.assertTrue(prompt['capture_facts']['journal']['timing']['live'])
        self.hook('Stop', last_assistant_message='late')
        self.assertEqual(3, self.observe.call_count)
        self.event('turn_failed', 50, turn_id='next')
        self.hook('Stop', turn_id='next')
        self.assertEqual({'live': True, 'clock': 'wall', 'outcome': 'error', 'end_ms': 1767323045050},
                         self.journal()['timing'])

    def test_contradictory_native_terminals_drop_outcome_and_endpoint(self):
        self.event('task_started', 0, started_at=1767323045)
        self.event('task_complete', 25, usage={'input_tokens': 10, 'output_tokens': 12})
        self.event('turn_failed', 40, usage={'input_tokens': 4, 'output_tokens': 8})
        journal = capture.turn_journal(str(self.rollout), 'session', 'turn', abandoned=True)
        self.assertEqual({'clock': 'wall', 'start_ms': 1767323045000}, journal['timing'])
        self.assertNotIn('usage', journal)

    def test_native_boundaries_keep_precision_when_seconds_match(self):
        self.event('task_started', 100, started_at=1767323045)
        self.event('task_complete', 319, completed_at=1767323045)
        journal = capture.turn_journal(str(self.rollout), 'session', 'turn')
        self.assertEqual(journal['started_at_ms'], journal['finished_at_ms'])
        self.assertEqual(219, journal['timing']['end_ms'] - journal['timing']['start_ms'])

    def test_native_session_provider_requires_matching_identity_and_no_conflict(self):
        fixtures = [
            ('session', 'fixture', None, 'fixture'),
            ('session', 'fixture', 'fixture', 'fixture'),
            ('session', None, 'fixture', 'fixture'),
            ('session', 'fixture', 'different', None),
            ('session', 'fixture', ['invalid'], None),
            ('session', 'https://fixture.invalid', None, None),
            ('different', 'fixture', 'fixture', None),
        ]
        for session, provider, override, expected in fixtures:
            with self.subTest(session=session, provider=provider, override=override):
                self.rollout.write_text('', encoding='utf-8')
                self.append({'type': 'session_meta', 'payload': {'id': session, 'model_provider': provider}})
                self.append({'type': 'turn_context', 'payload': {
                    'turn_id': 'turn', 'model': 'fixture-model', 'model_provider': override}})
                self.event('task_complete', 20)
                observed = capture.turn_journal(str(self.rollout), 'session', 'turn')
                self.assertEqual(expected, observed.get('timing', {}).get('provider'))
                unmatched = capture.turn_journal(str(self.rollout), 'session', 'different-turn')
                self.assertNotIn('provider', unmatched.get('timing', {}))

    def test_provider_change_in_matching_session_metadata_is_ambiguous(self):
        self.append({'type': 'session_meta', 'payload': {'id': 'session', 'model_provider': 'fixture'}})
        self.append({'type': 'session_meta', 'payload': {'id': 'other', 'model_provider': 'different'}})
        self.event('task_complete', 20)
        journal = capture.turn_journal(str(self.rollout), 'session', 'turn')
        self.assertEqual('fixture', journal['timing']['provider'])
        self.append({'type': 'session_meta', 'payload': {'id': 'session', 'model_provider': 'different'}})
        self.assertNotIn('provider', capture.turn_journal(str(self.rollout), 'session', 'turn')['timing'])


class BackgroundTimingTests(unittest.TestCase):
    @staticmethod
    def notification(method, **params):
        return {'method': method, 'params': {'threadId': 'thread', 'turnId': 'turn', **params}}

    def test_monotonic_read_receipts_bind_only_nonblank_text_deltas_and_terminal(self):
        delta = self.notification('item/agentMessage/delta', delta='text')
        events = [self.notification('item/reasoning/textDelta', delta='reasoning'),
                  self.notification('item/agentMessage/delta', threadId='other', delta='foreign'),
                  self.notification('item/agentMessage/delta', delta='  '), delta, delta,
                  self.notification('item/agentMessage/delta', delta='last'),
                  self.notification('turn/completed', turn={'id': 'turn', 'status': 'completed'}),
                  self.notification('item/agentMessage/delta', delta='late')]
        rpc = codex_runner._Rpc.__new__(codex_runner._Rpc)
        rpc.process = SimpleNamespace(stdout=io.StringIO(''.join(json.dumps(obj) + '\n' for obj in events)))
        rpc.response_limit = None
        rpc.notifications = []
        rpc.notification_receipts = []
        rpc.pending = {}
        rpc.lock = threading.Lock()
        rpc.inbox = queue.Queue()
        with mock.patch.object(codex_runner.time, 'monotonic_ns', side_effect=[n * 1_000_000 for n in range(11, 19)]):
            rpc._read()
        report = codex_runner._request_timing(10, 'thread', 'turn', rpc.notification_receipts)
        self.assertEqual({'clock': 'monotonic', 'start_ms': 10, 'first_text_ms': 14, 'last_text_ms': 16,
                          'fragments_ms': [14, 15, 16], 'outcome': 'completed', 'end_ms': 17}, report)

    def test_fallback_and_contradiction_keep_evidence_bounded(self):
        completed = self.notification('turn/completed', turn={'id': 'turn', 'status': 'completed'})
        failed = self.notification('turn/completed', turn={'id': 'turn', 'status': 'failed'})
        self.assertEqual({'clock': 'monotonic', 'start_ms': 5},
                         codex_runner._request_timing(5, 'thread', 'turn', [(10, completed), (11, failed)]))
        self.assertEqual({'clock': 'monotonic', 'start_ms': 5, 'end_ms': 12, 'outcome': 'timeout'},
                         codex_runner._request_timing(5, 'thread', 'turn', [(13, completed)], (12, 'timeout')))
        self.assertIsNone(codex_runner._request_timing(None, None, None, []))

    def test_native_rate_limit_is_not_inferred_from_error_text(self):
        error = self.notification('error', error={'message': 'rate limit 429'}, willRetry=True)
        done = self.notification('turn/completed', turn={'id': 'turn', 'status': 'failed'})
        report = codex_runner._request_timing(5, 'thread', 'turn', [(7, error), (10, done)])
        self.assertEqual({'clock': 'monotonic', 'start_ms': 5, 'end_ms': 10, 'outcome': 'error'}, report)
        error['params']['error']['codexErrorInfo'] = 'usageLimitExceeded'
        self.assertTrue(codex_runner._request_timing(5, 'thread', 'turn', [(7, error), (10, done)])['throttled'])

    def test_usage_requires_current_thread_and_turn_and_keeps_unknown_cache(self):
        def usage(thread, count):
            return self.notification('thread/tokenUsage/updated', threadId=thread,
                                     tokenUsage={'total': {'inputTokens': count, 'outputTokens': count}})

        breakdown = codex_runner._turn_token_breakdown([usage('thread', 4), usage('thread', 8), usage('other', 99)],
                                                       'thread', 'turn')
        self.assertEqual({'inputTokens': 8, 'outputTokens': 8}, breakdown)
        self.assertIsNone(codex_runner._turn_token_breakdown([usage('other', 99)], 'thread', 'turn'))

    def test_provider_digest_uses_only_bound_consistent_native_fields(self):
        expected = hashlib.sha256(b'skillcraft:provider:fixture').hexdigest()
        for outer, nested, thread_id, digest in (
            ('fixture', None, 'thread', expected), (None, 'fixture', 'thread', expected),
            ('fixture', 'fixture', 'thread', expected), ('fixture', 'other', 'thread', None),
            ('fixture', None, 'other', None), (None, None, 'thread', None),
            ('https://provider.invalid', None, 'thread', None), ('/private/user', None, 'thread', None),
            ('fixture', ['invalid'], 'thread', None),
        ):
            with self.subTest(outer=outer, nested=nested, thread_id=thread_id):
                reply = {'thread': {'id': 'thread', 'modelProvider': nested}, 'modelProvider': outer}
                self.assertEqual(digest, codex_runner._thread_provider_digest(reply, thread_id))

    def test_runner_writes_cancelled_timing_and_partial_usage_from_app_server(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'fake-codex'
            output = Path(directory) / 'result'
            binary.write_text(f'#!{sys.executable}\n' + textwrap.dedent('''\
                import json
                from pathlib import Path
                import sys

                if '--version' in sys.argv:
                    print('codex-cli 0.178.0')
                    raise SystemExit(0)

                def send(event):
                    print(json.dumps(event), flush=True)

                def notify(method, **params):
                    send({'method': method, 'params': {'threadId': 'private-thread',
                                                       'turnId': 'private-turn', **params}})

                responses = {'initialize': {}, 'skills/list': {'skills': []},
                             'thread/start': {'thread': {'id': 'private-thread', 'modelProvider': 'private-provider'},
                                              'modelProvider': 'private-provider'},
                             'turn/start': {'turn': {'id': 'private-turn'}}}
                for line in sys.stdin:
                    event = json.loads(line)
                    if 'id' not in event:
                        continue
                    method = event['method']
                    send({'id': event['id'], 'result': responses[method]})
                    if method == 'turn/start':
                        with Path(__file__).with_name('turns').open('a') as calls:
                            calls.write('turn\\n')
                        notify('item/agentMessage/delta', delta='private-response')
                        notify('item/agentMessage/delta', delta='  ')
                        for _ in range(2):
                            notify('thread/tokenUsage/updated', tokenUsage={'total': {'inputTokens': 17}})
                        notify('turn/completed', turn={'id': 'private-turn', 'status': 'interrupted'})
                '''), encoding='utf-8')
            binary.chmod(0o700)
            collector = mock.Mock(server_port=0, records=[])
            with (mock.patch.dict(os.environ, {'SKILLCRAFT_CODEX': str(binary), 'CODEX_API_KEY': 'fixture'}, clear=True),
                  mock.patch.object(codex_runner, '_OtelCollector', return_value=collector)):
                result = codex_runner.run_request({'schema_version': 1, 'operation': 'run', 'mode': 'quality',
                                                   'directory': directory, 'output': str(output),
                                                   'model': {'id': 'fixture-model'}})
            self.assertEqual('interrupted', result['status'])
            saved = (output / 'timing.json').read_text(encoding='utf-8')
            report = json.loads(saved)['request']
            self.assertEqual('cancelled', report['outcome'])
            self.assertEqual('monotonic', report['clock'])
            self.assertLessEqual(report['start_ms'], report['first_text_ms'])
            self.assertEqual(report['first_text_ms'], report['last_text_ms'])
            self.assertLessEqual(report['last_text_ms'], report['end_ms'])
            self.assertEqual([report['first_text_ms']], report['fragments_ms'])
            self.assertNotIn('private-', saved)
            self.assertNotIn('fixture-model', saved)
            self.assertNotIn('live', report)
            self.assertEqual(hashlib.sha256(b'skillcraft:provider:private-provider').hexdigest(),
                             report['provider_digest'])
            usage = json.loads((output / 'usage.json').read_text(encoding='utf-8'))['executor']
            self.assertEqual({'input': 17, 'output': None, 'reasoning': None,
                              'cache': {'read': None, 'write': None}}, usage['tokens'])
            self.assertEqual(1, usage['records'])

            turns = binary.with_name('turns')
            self.assertEqual('turn\n', turns.read_text())
            request = {'schema_version': 1, 'operation': 'run', 'mode': 'quality',
                       'directory': directory, 'model': {'id': 'fixture-model'}, 'timeout_seconds': 2}
            provider_digest = hashlib.sha256(b'skillcraft:provider:private-provider').hexdigest()
            for case, response in enumerate((b'+', b'-', b'')):
                with self.subTest(response=response), ThreadPoolExecutor() as executor:
                    turns.unlink(missing_ok=True)
                    result_dir = output.with_name(f'gated-{case}')
                    parent, child = socket.socketpair()
                    with parent:
                        parent.settimeout(5)
                        descriptor = child.detach()
                        os.set_inheritable(descriptor, True)
                        with runner_cli('fixture', ['request.json', f'--learning-dispatch-fd={descriptor}']) as (_, dispatch):
                            self.assertFalse(os.get_inheritable(descriptor))
                            with (mock.patch.dict(os.environ, {'SKILLCRAFT_CODEX': str(binary),
                                                               'CODEX_API_KEY': 'fixture'}, clear=True),
                                  mock.patch.object(codex_runner, '_OtelCollector', return_value=collector)):
                                task = executor.submit(codex_runner.run_request,
                                                       {**request, 'output': str(result_dir)}, dispatch=dispatch)
                                with parent.makefile('rb') as wire:
                                    self.assertEqual(f'?{provider_digest}\n'.encode(), wire.readline(67))
                                if response == b'+':
                                    time.sleep(2.1)
                                self.assertFalse(turns.exists())
                                granted_at = time.monotonic_ns() // 1_000_000
                                if response:
                                    parent.sendall(response)
                                else:
                                    parent.shutdown(socket.SHUT_WR)
                                result = task.result(timeout=5)
                        self.assertEqual(b'', parent.recv(1))
                    report = json.loads((result_dir / 'timing.json').read_text())['request']
                    if response == b'+':
                        self.assertEqual('interrupted', result['status'])
                        self.assertEqual('turn\n', turns.read_text())
                        self.assertGreaterEqual(report['start_ms'], granted_at)
                    else:
                        self.assertEqual('preflight_error', result['status'])
                        self.assertFalse(turns.exists())
                        self.assertIsNone(report)
                        self.assertFalse((result_dir / 'response.txt').exists())
                        self.assertFalse((result_dir / 'usage.json').exists())
