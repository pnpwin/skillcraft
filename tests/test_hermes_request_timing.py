import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from plugins.skillcraft.src.hermes import hermes_learning as adapter
from scripts import hermes_runner
from tests import test_hermes_outcome_capture as fixture


class HermesTimingTest(unittest.TestCase):
    def setUp(self):
        self.f = fixture.HermesOutcomeCaptureTest()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def receipts(self):
        return [v for k, _, v in self.f.calls if k == 'observe']

    def test_turn_start_uses_only_a_native_provider_and_model_pair(self):
        self.f.emit('start', user_message='Prompt.', provider='local', model='fixture')
        user, = self.receipts()
        self.assertEqual({'live': True, 'provider': 'local'}, user['capture_facts']['journal']['timing'])

    def test_no_extra_subprocess_when_the_journal_did_not_open_a_timing_window(self):
        self.f.emit('start', user_message='Prompt.', model='fixture', task_id='owner')
        with patch.object(adapter, 'run_learning') as run:
            self.f.emit('model_started', task_id='owner', provider='local', model='fixture')
            run.assert_not_called()

    def test_pre_api_route_uses_the_open_turn_and_never_forwards_request_content(self):
        def captured(*args, **kwargs):
            return {**self.f.run_learning(*args, **kwargs), 'request_open': True}

        with patch.object(adapter, 'run_learning', side_effect=captured):
            self.f.emit('start', user_message='Prompt.', model='fixture', task_id='owner')
        data = dict(provider='local', model='fixture', request_messages=['private request'],
                    base_url='private endpoint', system_prompt='private instructions')
        with patch.object(adapter, 'run_learning', return_value={'updated': True}) as run:
            self.f.emit('model_started', task_id='other', **data)
            self.f.emit('model_started', parent_session_id='parent', task_id='owner', **data)
            run.assert_not_called()
            self.f.emit('model_started', task_id='owner', **data)
            self.f.emit('model_started', task_id='owner', **data)
            run.assert_called_once()
            body = run.call_args.kwargs['payload']
            self.assertEqual(set(body), {'event', 'harness', 'project', 'session', 'turn', 'provider'})
            self.assertEqual((body['event'], body['provider']), ('request_route', 'local'))
            self.assertNotIn('private', json.dumps({k: v for k, v in body.items() if k != 'project'}))
            self.f.emit('model_started', task_id='owner', provider='other', model='another')
            self.assertEqual(run.call_args.kwargs['payload']['provider'], 'other')
            self.assertEqual(run.call_count, 2)
        self.f.emit('end', interrupted=True)
        with patch.object(adapter, 'run_learning') as run:
            self.f.emit('model_started', task_id='owner', **data)
            run.assert_not_called()

    def test_usage_includes_failed_requests_once_without_spending_an_extra_step(self):
        self.f.emit('start', user_message='Prompt.')
        for _ in range(3):
            self.f.emit('model_finished', api_call_count=1, api_request_id='1', provider='local',
                        model='fixture', usage={'input_tokens': 8, 'output_tokens': 3})
        self.f.emit('model_finished', api_call_count=2, api_request_id='2', provider='local',
                    model='fixture', finish_reason='error', usage={'input_tokens': 7, 'output_tokens': 6})
        self.f.finish()
        user, reply = self.receipts()
        meta = reply['capture_facts']['journal']
        self.assertEqual(meta['usage'], {'input_tokens': 15, 'output_tokens': 9})
        self.assertEqual(reply['model_steps'], 1)
        self.assertTrue(user['capture_facts']['journal']['timing']['live'])
        timeline = meta['timing']
        self.assertTrue(timeline['live'])
        self.assertEqual(timeline['outcome'], 'completed')
        self.assertEqual((timeline['provider'], timeline['model']), ('local', 'fixture'))
        self.assertEqual(timeline['clock'], 'monotonic')
        self.assertLessEqual(timeline['start_ms'], timeline['end_ms'])
        self.assertNotIn('fragments_ms', timeline)
        self.assertNotIn('first_text_ms', timeline)

    def test_failed_call_cannot_merge_completed_scheduler_steps_before_or_after_their_receipts(self):
        for index, reason in enumerate(('interrupted', 'error', 'cancelled', 'content_filter')):
            turn = f'case-{index}'
            self.f.emit('start', turn=turn, user_message='Prompt.')
            failed = dict(api_call_count=1, api_request_id='req2', finish_reason=reason,
                          usage={'input_tokens': 7})
            records = [{'api_call_count': 1, 'usage': {'input_tokens': 5}},
                       {'api_request_id': 'req2', 'usage': {'input_tokens': 8}}]
            records.insert(index % 3, failed)
            for record in records:
                self.f.emit('model_finished', turn=turn, **record)
            self.f.finish(turn=turn)
            reply = self.receipts()[-1]
            self.assertEqual(reply['model_steps'], 2, reason)
            self.assertNotIn('usage', reply['capture_facts']['journal'])

    def test_incomplete_cost_and_conflicting_models_remain_unknown(self):
        self.f.emit('start', user_message='Prompt.')
        self.f.emit('model_finished', api_call_count=1, provider='a', model='one',
                    usage={'input_tokens': 8, 'output_tokens': 3})
        self.f.emit('model_finished', api_call_count=2, provider='b', model='two',
                    finish_reason='error', usage={'output_tokens': 1})
        self.f.emit('end', failed=True)
        meta = self.receipts()[-1]['capture_facts']['journal']
        self.assertEqual(meta.get('usage'), {'output_tokens': 4})
        self.assertNotIn('model', meta['timing'])
        self.assertNotIn('provider', meta['timing'])
        self.assertEqual(meta['timing']['outcome'], 'error')

    def test_cancellation_and_supersession_are_distinct(self):
        self.f.emit('start', user_message='Prompt.')
        self.f.emit('end', interrupted=True)
        self.f.emit('start', turn='next', user_message='Prompt.')
        self.f.emit('start', turn='third', user_message='Prompt.')
        first, second = [v['capture_facts']['journal']['timing'] for v in self.receipts()
                         if v['role'] == 'abandoned']
        self.assertEqual(first['outcome'], 'cancelled')
        self.assertEqual(second['outcome'], 'unknown')
        self.assertNotIn('end_ms', second)

    def test_observed_timeout_and_cancellation_close_only_the_local_runner_interval(self):
        import subprocess
        root = Path(self.enterContext(TemporaryDirectory()))
        for error in (subprocess.TimeoutExpired('hermes', 1), KeyboardInterrupt()):
            timing = {}
            with (self.subTest(error=type(error).__name__),
                  patch.object(hermes_runner, 'invoke', side_effect=error),
                  patch.object(hermes_runner.time, 'monotonic_ns', side_effect=[21000000, 64000000])):
                with self.assertRaises(type(error)):
                    hermes_runner.invoke_chat(['hermes', 'chat'], root, {}, 1, root, root, timing=timing)
            self.assertEqual(timing, {'clock': 'monotonic', 'start_ms': 21, 'end_ms': 64})

    def test_no_dispatch_requires_an_explicit_failure_on_the_last_gateway_attempt(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        init = {'type': 'system', 'subtype': 'init', 'session_id': ''}
        failure = {'type': 'result', 'session_id': '', 'exit_code': 1, 'tokens': {'total': 0},
                   'error': 'Gateway connection failed; no local fallback'}
        transcript = '\n'.join(map(json.dumps, (init, failure))) + '\n'
        for stdout, expected in ((transcript, True), ('', False), (transcript.replace('failed', 'lost'), False)):
            timing = {}
            with patch.object(hermes_runner, 'invoke', side_effect=[(1, transcript, ''), (1, stdout, '')]):
                hermes_runner.invoke_chat(['hermes', 'chat'], root, {}, 90, root, root, timing=timing)
            self.assertEqual(timing.get('no_dispatch', False), expected)

    def test_runner_observes_only_session_dispatch_after_gateway_handshake_failure(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        init = {'type': 'system', 'subtype': 'init', 'session_id': ''}
        failure = {'type': 'result', 'session_id': '', 'exit_code': 1, 'tokens': {'total': 0},
                   'error': 'Gateway connection failed; no local fallback'}
        transcript = '\n'.join(map(json.dumps, (init, failure))) + '\n'
        request = {}
        with patch.object(hermes_runner, 'invoke', side_effect=[(1, transcript, ''), (0, 'done', '')]), \
                patch.object(hermes_runner.time, 'monotonic_ns', side_effect=[11000000, 23000000, 54000000]):
            result = hermes_runner.invoke_chat(['hermes', 'chat'], root, {}, 90, root, root, timing=request)
        self.assertEqual(result[0], 0)
        self.assertEqual(request, {'clock': 'monotonic', 'start_ms': 23, 'end_ms': 54})
