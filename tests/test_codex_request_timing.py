from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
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

from scripts import codex_runner, learning, learning_capacity_signals as capacity
from scripts import learning_timing as clock, learning_timing_store as store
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


class LocalClockTests(unittest.TestCase):
    """Run live hooks through observe and SQLite. Only the clocks and subprocess transport are simulated."""
    epoch = 1767323045000

    def setUp(self):
        from tests.test_learning_outcome_journal import JournalTest

        self.f = JournalTest()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.rollout = self.f.home / 'rollout.jsonl'
        self.data = self.f.home / 'plugin-data'
        self.enterContext(mock.patch.dict(os.environ, {'PLUGIN_ROOT': str(CAPTURE.parents[1]),
                                                       'PLUGIN_DATA': str(self.data)}, clear=True))
        self.enterContext(mock.patch.object(capture, 'inventory', return_value=[]))
        self.enterContext(mock.patch.object(capture, 'enabled', return_value=True))
        self.enterContext(mock.patch.object(capture, 'run_capture',
                                            side_effect=lambda *a, **k: self.f.cli('observe', payload=k['payload'])))
        self.boot = self.enterContext(mock.patch.object(clock, 'boot_id', return_value='1' * 64))
        self.now = self.enterContext(mock.patch.object(clock, 'now_ms', return_value=0))
        # Lazy imports elsewhere must keep the process clock after this test.
        self.wall = self.enterContext(mock.patch.object(store, 'time', wraps=time)).time_ns

    def record(self, turn, start, duration=1000, *, client='codex_exec', terminal='task_complete',
               shifted=0, jump=0, new_boot=False, forget=False, other_provider=False, coarse=False, early=0,
               fail_cleanup=False):
        self.rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {
            'id': 'session', 'originator': client, 'source': 'exec' if client == 'codex_exec' else 'vscode',
            'model_provider': 'local'}}) + '\n')
        native = self.epoch + start + shifted

        def event(kind, at, **extra):
            stamp = datetime.fromtimestamp(at / 1000, timezone.utc).isoformat(timespec='milliseconds')
            with self.rollout.open('a') as stream:
                print(json.dumps({'type': 'event_msg', 'timestamp': stamp, 'payload': {
                    'turn_id': turn, 'thread_id': 'session', 'type': kind, **extra}}), file=stream)

        def hook(name, at, **extra):
            self.now.return_value = at
            self.wall.return_value = (self.epoch + at + (jump if name == 'Stop' else 0)) * 1000000
            capture.capture({'hook_event_name': name, 'cwd': str(self.f.project), 'session_id': 'session',
                             'turn_id': turn, 'transcript_path': str(self.rollout), **extra})

        event('task_started', native - early, started_at=(native - early) // 1000 - int(coarse))
        with self.rollout.open('a') as stream:
            print(json.dumps({'type': 'turn_context', 'payload': {'turn_id': turn, 'model': 'sample'}}), file=stream)
        hook('UserPromptSubmit', start + 10, prompt='Synthetic request.')
        if forget:
            path, = (self.data / 'learning-capture').glob('*.json')
            state = json.loads(path.read_text())
            state.pop('request_anchor', None)
            path.write_text(json.dumps(state))
        if other_provider:
            self.rollout.write_text(self.rollout.read_text().replace('"local"', '"other"'))
        end = native + duration
        event('agent_message_delta', native + 200, delta='text')
        usage = {'input_tokens': 100, 'output_tokens': 20}
        if terminal == 'task_complete':
            event(terminal, end, completed_at=end // 1000, usage=usage)
        else:
            event('item_completed', end, completed_at_ms=end, item={'type': 'AgentMessage', 'phase': terminal})
            event('token_count', end, info={'last_token_usage': usage, 'total_token_usage': usage})
            hook('PostModelRequest', start + duration + 2, request_id='sampling', kind='sampling', status='completed')
        if new_boot:
            self.boot.return_value = '2' * 64
        if fail_cleanup:
            write = capture.write_state

            def unavailable(path, state):
                if 'pending_turn' in state:
                    raise OSError('temporary write failure')
                return write(path, state)

            self.enterContext(mock.patch.object(capture, 'write_state', side_effect=unavailable))
        hook('Stop', start + duration + 10, last_assistant_message='Synthetic answer.')
        with learning.connection(self.f.config) as db:
            data, = db.execute('SELECT sample FROM request_timings ORDER BY rowid DESC LIMIT 1').fetchone()
        self.assertNotIn('request_anchor', data)
        self.assertNotIn('local', data)
        self.assertNotIn('fragments_ms', json.loads(data).get('delivery', {}))
        return store._decode(data)

    def series(self, *, duration=1000, control=None, **options):
        for i in (1, 3, 5):
            self.record(str(i), i * 1000, **(control or options))
        row = self.record('probe', 90000, duration, **options)
        signals = capacity.Signals()
        with learning.connection(self.f.config) as db:
            signals.observe(db)
        resource = store._tag('provider', 'local')
        signals.add(dict(kind='background', client='codex', resource=resource, clock='monotonic', boot='1' * 64,
                         start_ms=90500, end_ms=90900, outcome='completed'))
        return row, signals.advice({resource})

    def test_exec_with_complete_terminals_allows_measured_overlap(self):
        row, advice = self.series()
        self.assertEqual('codex_cli', row['client'])
        self.assertEqual(capacity.Advice(2, 'healthy_overlap'), advice)
        self.assertEqual('wall', row['clock'])
        self.assertEqual(self.epoch + 91000, row['end_ms'])
        self.assertEqual(190, row['delivery']['fragments_ms'][0] - row['delivery']['start_ms'])
        self.assertGreater(row['delivery']['uncertainty_ms'], 0)

    def test_desktop_final_answer_before_stop_detects_slowdown_without_native_end(self):
        row, advice = self.series(client='Codex Desktop', terminal='final_answer', duration=4000)
        self.assertEqual('codex_desktop', row['client'])
        self.assertEqual('foreground_slowdown', advice.basis)
        self.assertEqual(1, advice.limit)
        self.assertGreater(advice.delay_ms, 0)
        self.assertNotIn('end_ms', row)
        self.assertIsNone(clock.measure(row)['duration_ms'])

    def test_answer_and_terminal_are_independent_baselines(self):
        row, advice = self.series(client='codex_cli_rs', terminal='final_answer', control={'client': 'codex_cli_rs'})
        self.assertIn('delivery', row)
        self.assertEqual(capacity.Advice(), advice)

    def test_rounding_can_leave_overlap_unknown_and_inconsistent_rows_lose_alignment(self):
        row = self.record('probe', 90000, client='codex_cli_rs')
        self.assertIn('delivery', row)
        self.assertIsNone(clock._delivery_pair(row['delivery'], {'start_ms': 89900, 'end_ms': 90011})[0])
        for change in (dict(uncertainty_ms=0), dict(uncertainty_ms=6), dict(end_ms=90900)):
            altered = {**row, 'delivery': {**row['delivery'], 'prompt_lag_ms': 10, **change}}
            self.assertNotIn('delivery', store._decode(json.dumps(altered)))

    def test_jump_before_prompt_receipt_cannot_extend_the_measured_window(self):
        row = self.record('normal', 90000)
        self.assertIn('delivery', row)
        baseline = row['delivery']
        for jump in (500, 5000):
            row = self.record(str(jump), 90000, early=jump)
            self.assertEqual(baseline, row['delivery'])
            self.assertFalse(clock._delivery_pair(row['delivery'], {'start_ms': 89600, 'end_ms': 89900})[0])

    def test_declined_stop_and_resume_consume_the_live_anchor(self):
        self.rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {
            'id': 'session', 'originator': 'Codex Desktop', 'model_provider': 'local'}}) + '\n')
        event = dict(cwd=str(self.f.project), session_id='session', transcript_path=str(self.rollout))
        self.wall.return_value = self.epoch * 1000000
        for key in ('revoked', 'unavailable', 'resume'):
            with self.subTest(key=key):
                capture.capture(dict(event, turn_id=key, hook_event_name='UserPromptSubmit', prompt='Test request.'))
                path, = (self.data / 'learning-capture').glob('*.json')
                self.assertIn('request_anchor', json.loads(path.read_text()))
                if key == 'resume':
                    capture.capture(dict(event, hook_event_name='SessionStart', source='resume'))
                else:
                    root = self.f.home / 'missing' if key == 'unavailable' else CAPTURE.parents[1]
                    with mock.patch.dict(os.environ, {'PLUGIN_ROOT': str(root)}), \
                            mock.patch.object(capture, 'enabled', return_value=False):
                        capture.capture(dict(event, hook_event_name='Stop', turn_id=key, last_assistant_message='Done.'))
                self.assertNotIn('request_anchor', json.loads(path.read_text()))

    def test_unaligned_and_unidentified_turns_keep_only_original_evidence(self):
        for index, case in enumerate((dict(jump=250), dict(jump=-250), dict(shifted=-60000), dict(shifted=60000),
                                      dict(forget=True), dict(other_provider=True), dict(terminal='commentary'),
                                      dict(coarse=True), dict(client='unknown'), dict(new_boot=True))):
            with self.subTest(case=case):
                row = self.record(str(index), 90000, **case)
                self.assertEqual('wall', row['clock'])
                self.assertNotIn('delivery', row)

    def test_failed_anchor_cleanup_keeps_the_native_result(self):
        row = self.record('probe', 90000, fail_cleanup=True)
        self.assertEqual('completed', row['outcome'])
        self.assertEqual(self.epoch + 91000, row['end_ms'])
        self.assertNotIn('delivery', row)

    def test_no_anchor_for_paused_tracking_or_duplicate_prompts(self):
        payload = dict(project=str(self.f.project), harness='codex', session='session', turn='turn', role='user',
                       text='test', loaded=[], capture_facts={'journal': {'client': 'codex_cli',
                                              'timing': {'live': True, 'provider': 'local'}}})
        self.wall.return_value = self.epoch * 1000000
        self.assertIn('request_anchor', self.f.cli('observe', payload=payload))
        self.assertNotIn('request_anchor', self.f.cli('observe', payload=payload))
        self.f.policy['automation']['continuous_learning'] = {'track_reuse_after_patch': False}
        self.f.enable()
        self.assertNotIn('request_anchor', self.f.cli('observe', payload={**payload, 'turn': 'paused'}))


class BackgroundTimingTests(unittest.TestCase):
    @staticmethod
    def notification(method, **params):
        return {'method': method, 'params': {'threadId': 'thread', 'turnId': 'turn', **params}}

    def reflect_stream(self, chunks, *, late_events=(), start_thread=None, expect_turn=True,
                       at_eof=(), drained=True, **options):
        """Advance the receipt clock only when the runner polls the local server."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        output = root / 'result'
        rpc = mock.Mock(notifications=[], notification_receipts=[])

        def finish_reading(timeout):
            rpc.notifications.extend(at_eof)
            return drained

        rpc.stdout_drained.wait.side_effect = finish_reading
        clock = mock.Mock()
        clock.monotonic.return_value = clock.monotonic_ns.return_value = 0
        stream = iter(chunks)
        calls = []

        def deliver(ms, events):
            clock.monotonic.return_value = ms / 1000
            clock.monotonic_ns.return_value = ms * 1_000_000
            rpc.notifications.extend(events)
            rpc.notification_receipts.extend((ms, e) for e in events if e['method'] in codex_runner._TIMING_METHODS)

        def request(method, params, **kwargs):
            if method == 'config/read':
                return {'config': {'web_search': 'disabled', 'mcp_servers': {},
                                   'features': dict.fromkeys(codex_runner._TEXT_FEATURES, False)}}
            if method == 'experimentalFeature/list':
                return {'data': [{'name': k, 'enabled': False} for k in codex_runner._TEXT_FEATURES]}
            if method == 'mcpServerStatus/list':
                return {'data': []}
            if method == 'thread/start':
                if start_thread is not None:
                    return start_thread(params)
                return self.thread_started(params)
            if method == 'turn/start':
                calls.append(method)
                deliver(*next(stream))
                return {'turn': {'id': 'turn'}}
            if method == 'turn/interrupt':
                calls.append((method, params))
                deliver(clock.monotonic_ns.return_value // 1_000_000 + 1, [*late_events, *self.finished('late answer')])
            return {'skills': [], 'thread': {'id': 'thread'}}

        rpc.request.side_effect = request
        clock.sleep.side_effect = lambda _: deliver(*next(stream, (181_000, [])))
        with (mock.patch.dict(os.environ, {'CODEX_API_KEY': 'fixture'}, clear=True),
              mock.patch.object(codex_runner, 'time', clock),
              mock.patch.object(codex_runner, '_OtelCollector', return_value=mock.Mock(records=[], server_port=0)),
              mock.patch.object(codex_runner.shutil, 'which', return_value='/test/codex'),
              mock.patch.object(codex_runner, '_read_cli_version', return_value='fixture'),
              mock.patch.object(codex_runner.subprocess, 'Popen', return_value=mock.Mock(**{'poll.return_value': None})),
              mock.patch.object(codex_runner, '_Rpc', return_value=rpc)):
            run = codex_runner.run_request({'schema_version': 1, 'mode': 'optimizer', 'lesson_id': 'lesson',
                                            'output_schema': {'type': 'object'}, 'directory': str(root),
                                            'output': str(output), 'model': {'id': 'fixture'}, **options})
        self.assertEqual(['turn/start'] if expect_turn else [], [c for c in calls if c == 'turn/start'])
        timing = json.loads((output / 'timing.json').read_text())['request']
        return run, timing, calls[1:], output

    def finished(self, text):
        return [self.notification('item/completed', item={'type': 'agentMessage', 'id': 'final', 'text': text}),
                self.notification('turn/completed', turn={'id': 'turn', 'status': 'completed'})]

    @staticmethod
    def thread_started(params):
        if not params.get('isolatedDynamicTools'):
            return {'thread': {'id': 'thread'}}
        return {'isolatedDynamicTools': True, 'instructionSources': [],
                'thread': {'id': 'thread', 'ephemeral': True, 'environments': [], 'turns': []}}

    def test_only_text_requests_need_tool_isolation_before_the_first_turn(self):
        for mode in ('judge', 'optimizer'):
            fingerprints = set()
            for text_only in (True, False):
                with self.subTest(mode=mode, text_only=text_only):
                    start = mock.Mock(side_effect=self.thread_started)
                    run, _, _, output = self.reflect_stream(
                        [(0, self.finished('{}'))], mode=mode, text_only=text_only,
                        instructions='Check the fixture.', start_thread=start)
                    self.assertEqual('completed', run['status'])
                    self.assertEqual('{}', (output / 'response.txt').read_text())
                    params, = start.call_args.args
                    self.assertEqual('Check the fixture.', params['developerInstructions'])
                    env = run['environment']
                    fingerprints.add(env['configuration_fingerprint'])
                    if text_only:
                        self.assertIs(params.get('isolatedDynamicTools'), True)
                        self.assertEqual(([], []), (params['dynamicTools'], params['environments']))
                        self.assertNotIn('judge', params['baseInstructions'].lower())
                        self.assertIs(env['isolated_dynamic_tools'], True)
                    else:
                        self.assertNotIn('isolatedDynamicTools', params)
                        self.assertNotIn('baseInstructions', params)
                        self.assertNotIn('isolated_dynamic_tools', env)
            self.assertEqual(len(fingerprints), 2)

    def test_unsupported_text_isolation_stops_before_admission(self):
        for reply in ({'thread': {'id': 'legacy'}}, RuntimeError('Codex rejected thread/start')):
            start = mock.Mock(side_effect=[reply])
            with self.subTest(reply=reply), mock.patch.object(codex_runner, 'wait_for_dispatch', return_value=0) as admit:
                run, timing, _, output = self.reflect_stream(
                    [(0, self.finished('{}'))], text_only=True, start_thread=start, expect_turn=False)
                start.assert_called_once()
                admit.assert_not_called()
                self.assertEqual('preflight_error', run['status'])
                self.assertIn('isolatedDynamicTools', run['error'])
                self.assertIsNone(timing)
                self.assertIsNone(run['turn_id'])
                self.assertNotIn('isolated_dynamic_tools', json.loads((output / 'environment.json').read_text()))

    def test_completed_turn_with_tool_output_is_not_a_text_review(self):
        tool = self.notification('item/completed', item={'type': 'commandExecution', 'id': 'fixture',
                                                        'aggregatedOutput': 'fixture output'})
        for text_only in (True, False):
            run, _, _, output = self.reflect_stream(
                [(0, [tool, *self.finished('{}')])], mode='judge', text_only=text_only)
            if text_only:
                self.assertEqual('turn_error', run['status'])
                self.assertIn('tool call', run['error'])
                self.assertEqual('', (output / 'response.txt').read_text())
                self.assertNotIn('fixture output', (output / 'messages.json').read_text())
            else:
                self.assertEqual('completed', run['status'])
                self.assertEqual('{}', (output / 'response.txt').read_text())

    def test_text_only_checks_tool_activity_even_without_a_completed_item(self):
        tool = {'type': 'commandExecution', 'id': 'tool'}
        last = self.notification('turn/completed', turn={'id': 'turn', 'status': 'completed', 'items': [tool]})
        done = self.finished('{}')
        for label, events in {
            'start': [self.notification('item/started', item=tool), *done],
            'progress': [self.notification('item/mcpToolCall/progress'), *done],
            'terminal': [done[0], last],
            'generated image': [self.notification('item/completed', item={'type': 'imageGeneration'}), *done],
        }.items():
            with self.subTest(label=label):
                run, _, _, output = self.reflect_stream([(0, events)], text_only=True)
                self.assertEqual(run['status'], 'turn_error')
                self.assertEqual('', (output / 'response.txt').read_text())
        foreign = [self.notification('item/started', item=tool, turnId='other'),
                   self.notification('item/completed', item=tool, threadId='other')]
        run, _, _, output = self.reflect_stream([(0, [*foreign, *done])], text_only=True)
        self.assertEqual(run['status'], 'completed')
        self.assertEqual('{}', (output / 'response.txt').read_text())
        self.assertNotIn('commandExecution', (output / 'messages.json').read_text())

    def test_text_review_waits_for_the_reader_before_accepting_a_completed_turn(self):
        tool = self.notification('item/started', item={'type': 'commandExecution', 'id': 'tool'})
        for events, drained, status in (([tool], True, 'turn_error'), ([], False, 'transport_error')):
            with self.subTest(drained=drained):
                run, _, _, output = self.reflect_stream(
                    [(0, self.finished('{}'))], text_only=True, at_eof=events, drained=drained)
                self.assertEqual(status, run['status'])
                self.assertEqual('', (output / 'response.txt').read_text())

    def test_reflect_interrupts_only_sustained_blank_output_and_rejects_late_success(self):
        for blank in ('', ' \n\t'):
            with self.subTest(blank=blank):
                start = self.notification('item/agentMessage/delta', delta='private-partial')
                event = self.notification('item/agentMessage/delta', delta=blank)
                partial = self.finished('private-partial')[0]
                run, timing, calls, output = self.reflect_stream([
                    (100, [start, partial]), (200, [event] * 255), (20_199, [event]), (20_201, [event])])
                self.assertEqual('interrupted', run['status'])
                self.assertEqual('blank_output', run['error_code'])
                self.assertEqual([('turn/interrupt', {'threadId': 'thread', 'turnId': 'turn'})], calls)
                self.assertEqual(('cancelled', 100, 20_201),
                                 (timing['outcome'], timing['last_text_ms'], timing['end_ms']))
                self.assertEqual('', (output / 'response.txt').read_text())
                self.assertIsNone(json.loads((output / 'usage.json').read_text())['executor'])
                for path in output.iterdir():
                    self.assertNotIn('private-partial', path.read_text())
                    self.assertNotIn('late answer', path.read_text())

    def test_interrupted_reflect_omits_tool_output_and_keeps_usage_partial(self):
        from scripts import learning_resources

        start = self.notification('item/agentMessage/delta', delta='{')
        tool = self.notification('item/completed', item={'type': 'commandExecution', 'id': 'tool',
                                 'command': 'private command', 'aggregatedOutput': 'private output'})
        spaces = [self.notification('item/agentMessage/delta', delta=' ')] * 300
        usage = self.notification('thread/tokenUsage/updated', tokenUsage={'total': {'inputTokens': 17, 'totalTokens': 23}})
        for text_only in (False, True):
            with self.subTest(text_only=text_only):
                run, timing, calls, output = self.reflect_stream(
                    [(0, [start, tool] + spaces), (21_000, spaces)], late_events=[usage],
                    prompt='private prompt', text_only=text_only)
                self.assertEqual(('interrupted', 'cancelled', 1), (run['status'], timing['outcome'], len(calls)))
                self.assertEqual(text_only, 'tool call' in run['error'])
                for path in output.iterdir():
                    self.assertNotIn('private', path.read_text(), path.name)
                observed = json.loads((output / 'usage.json').read_text())
                attempts = list(learning_resources._attempts(output, output.parent.resolve(), 'reflection', 'codex'))
                summary = learning_resources._summary(attempts)
                self.assertEqual(1, summary['model_runs'])
                self.assertIsNone(summary['tokens']['total'])
                self.assertIsNone(observed['executor'])
                self.assertIsNone(observed['root_executor'])
                partial = observed['partial_executor']
                self.assertEqual(17, partial['tokens']['input'])
                self.assertEqual(23, partial['total_tokens'])
                self.assertIsNone(partial['tokens']['output'])
                self.assertIsNone(partial['cost'])

    def test_reflect_preserves_progress_formatted_json_and_matching_terminal(self):
        def delta(text, **ids):
            return self.notification('item/agentMessage/delta', delta=text, **ids)

        final = '{\n  "ok": true\n}'
        done = self.finished(final)
        spaces = [delta(' ')] * 300
        for name, chunks in {
            'before first text': [(0, spaces), (21_000, spaces), (30_000, [delta(final)] + done)],
            'silence after burst': [(0, [delta('{')] + spaces), (30_000, []), (50_000, done)],
            'sparse and foreign': [(0, [delta('{'), delta('\n')]),
                                   (30_000, [delta(' ')] * 254 + [delta(' ', threadId='x'), delta(' ', turnId='x')]),
                                   (40_000, done)],
            'progress resets': [(0, [delta('{')] + spaces), (10_000, [delta('"ok":')] + spaces),
                                (20_000, spaces), (25_000, [delta('true\n}')] + done)],
            'long indentation': [(0, [delta('{')] + spaces), (18_000, spaces), (18_500, done)],
            'snapshot before terminal': [(0, [delta(final), done[0]] + spaces), (19_000, spaces),
                                         (19_500, [done[1]])],
            'finished before poll': [(0, [delta(final)] + spaces), (21_000, spaces + done)],
        }.items():
            with self.subTest(name=name):
                run, timing, calls, output = self.reflect_stream(chunks)
                self.assertEqual(('completed', 'completed', []), (run['status'], timing['outcome'], calls))
                self.assertEqual(final, (output / 'response.txt').read_text())

    def test_blank_stream_guard_does_not_change_other_requests_or_the_normal_deadline(self):
        start = self.notification('item/agentMessage/delta', delta='{')
        spaces = [self.notification('item/agentMessage/delta', delta=' ')] * 300
        stream = [(0, [start] + spaces), (21_000, spaces), (23_000, self.finished('{}'))]
        for options in ({'lesson_id': None}, {'mode': 'judge'}, {'output_schema': None}):
            with self.subTest(options=options):
                run, timing, calls, _ = self.reflect_stream(stream, **options)
                self.assertEqual(('completed', 'completed', []), (run['status'], timing['outcome'], calls))
        run, timing, calls, _ = self.reflect_stream([(0, [start])])
        self.assertEqual(('timeout', 'timeout', 1), (run['status'], timing['outcome'], len(calls)))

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
        rpc.stdout_drained = threading.Event()
        with mock.patch.object(codex_runner.time, 'monotonic_ns', side_effect=[n * 1_000_000 for n in range(11, 19)]):
            rpc._read()
        self.assertTrue(rpc.stdout_drained.is_set())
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
