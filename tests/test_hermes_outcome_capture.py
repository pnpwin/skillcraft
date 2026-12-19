import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from plugins.skillcraft.src.hermes import hermes_learning as adapter


class HermesOutcomeCaptureTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = root / 'profile'
        self.home.mkdir()
        self.project = root / 'project'
        self.skill = self.project / 'demo'
        self.skill.mkdir(parents=True)
        self.content = 'Skill instructions.'
        (self.skill / 'SKILL.md').write_text(self.content)
        self.version = {
            'path': str(self.skill / 'SKILL.md'),
            'hash': adapter.sha256(self.content.encode()).hexdigest(),
            'content_hash': adapter.sha256(self.content.encode()).hexdigest(),
            'snapshot_hash': adapter.sha256(b'SKILL.md\0Skill instructions.\0').hexdigest(),
        }
        self.context = Mock()
        self.context.session_surface.return_value = 'cli'
        self.context.session_cwd.return_value = str(self.project)
        self.calls = []
        self.pending = set()
        self.auto_import = True
        self.fail_sync = False
        self.learner = adapter.Learning(self.context, lambda: self.home)
        self.enterContext(patch.object(adapter, 'run_learning', side_effect=self.run_learning))

    def run_learning(self, home, command, *args, payload=None, **kwargs):
        self.calls.append((command, args, payload))
        if command in {'inventory', 'native-inventory'}:
            pending = any(f'--hermes-session={session}' in args for session in self.pending)
            return {
                'root': str(self.project), 'versions': [self.version], 'auto_import': self.auto_import,
                'sync_pending': pending, 'sync_pending_turn': 'older-turn' if pending else None,
            }
        if command == 'observe':
            return {'inserted': True, 'status': 'inserted'}
        if command == 'sync-hermes':
            if self.fail_sync:
                raise RuntimeError('Test delivery failure')
            self.pending.discard(args[1])
        return {}

    def emit(self, hook, *, turn='turn', session='session', **kwargs):
        getattr(self.learner, hook)(session_id=session, turn_id=turn, **kwargs)

    def finish(self, *, turn='turn', history=()):
        reply = {'role': 'assistant', 'content': 'Done.'}
        self.emit('finish', turn=turn, assistant_response='Done.',
                  conversation_history=[{'role': 'user', 'content': 'Prompt.'}, *history, reply])

    def test_receipt_retry_uses_the_durable_backlog_of_only_the_opened_session(self):
        self.pending.add('session')
        self.emit('start', session='other', user_message='Prompt.')
        self.assertFalse(any(command == 'sync-hermes' for command, _, _ in self.calls))
        self.learner = adapter.Learning(self.context, lambda: self.home)
        self.emit('start', user_message='Prompt.')
        self.assertEqual([(str(self.project), 'session')],
                         [args for command, args, _ in self.calls if command == 'sync-hermes'])
        self.assertEqual(self.pending, set())
        self.assertIn(('periodic-turn', (str(self.project), 'session', 'older-turn'), None), self.calls)

    def test_resume_retries_only_pending_session_and_leaves_existing_scheduler_check(self):
        self.pending.add('session')
        (self.home / 'skillcraft' / 'learning').mkdir(parents=True)
        with patch.object(adapter.sys, 'platform', 'darwin'), \
                patch.object(adapter, '_trusted_owner_plugin', return_value=True), \
                patch.object(adapter.subprocess, 'Popen') as scheduler:
            for session in ('other', 'session', 'session'):
                self.learner.session_opened(session_id=session, platform='cli', reason='resume')
        self.assertEqual(scheduler.call_count, 3)
        self.assertEqual([args[1] for command, args, _ in self.calls if command == 'sync-hermes'], ['session'])
        self.assertEqual([args[1] for command, args, _ in self.calls if command == 'periodic-turn'], ['session'])

    def test_pending_delivery_failure_does_not_block_the_new_prompt(self):
        self.pending.add('session')
        self.fail_sync = True
        with self.assertLogs(adapter.LOG, level='WARNING'):
            self.emit('start', user_message='Prompt.')
        self.assertEqual([command for command, _, _ in self.calls], ['inventory', 'observe', 'sync-hermes'])
        self.assertEqual(self.pending, {'session'})

    def test_read_receipt_and_usage_survive_later_version_change_and_replays(self):
        self.emit('start', user_message='Prompt.', task_id='native-task')
        self.emit('tool', tool_name='skill_view', tool_call_id='read-1', status='ok', args={'name': 'demo'},
                  result=json.dumps({'name': 'demo', 'success': True, 'skill_dir': str(self.skill),
                                     'content': self.content}))
        (self.skill / 'SKILL.md').write_text('Later version.')
        self.emit('tool', tool_name='skill_view', tool_call_id='read-1', status='ok', args={'name': 'demo'},
                  result=json.dumps({'name': 'demo', 'success': True, 'skill_dir': str(self.skill),
                                     'content': self.content}))
        for _ in range(2):
            self.emit('model_finished', api_call_count=1, api_request_id='request-1',
                      usage={'input_tokens': 10, 'output_tokens': 2, 'cache_read_tokens': 3,
                             'private': 'discard'})
        self.finish()
        self.finish()
        captures = [payload for command, _, payload in self.calls
                    if command == 'observe' and payload['role'] == 'assistant']
        self.assertEqual(len(captures), 1)
        journal = captures[0]['capture_facts']['journal']
        self.assertEqual(journal['client'], 'hermes')
        self.assertEqual(journal['task_id'], 'native-task')
        self.assertLessEqual(journal['started_at_ms'], journal['finished_at_ms'])
        self.assertEqual(journal['usage'], {'input_tokens': 10, 'output_tokens': 2, 'cache_read_tokens': 3})
        self.assertEqual(journal['reads'], [{
            'path': self.version['path'], 'hash': self.version['hash'],
            'snapshot_hash': self.version['snapshot_hash'], 'id': 'read-1',
        }])

    def test_unconfirmed_skill_view_does_not_acquire_a_later_snapshot(self):
        self.emit('start', user_message='Prompt.')
        self.emit('tool', tool_name='skill_view', tool_call_id='unproven', status='ok', args={'name': 'demo'},
                  result=json.dumps({'name': 'demo', 'success': True, 'skill_dir': str(self.skill),
                                     'content': 'This version is absent from the inventory.'}))
        before_finish = len(self.calls)
        self.finish()
        self.assertNotIn('inventory', [command for command, _, _ in self.calls[before_finish:]])
        capture = next(payload for command, _, payload in self.calls
                       if command == 'observe' and payload['role'] == 'assistant')
        self.assertEqual(capture['loaded'], [])
        self.assertNotIn('reads', capture['capture_facts']['journal'])

    def test_history_status_disputes_only_the_matching_live_skill_read(self):
        other_skill = self.project / 'other'
        other_skill.mkdir()
        other_path = other_skill / 'SKILL.md'
        other_path.write_text(self.content)
        other = self.version | {'path': str(other_path)}
        inventory = self.run_learning

        def both_skills(*args, **kwargs):
            receipt = inventory(*args, **kwargs)
            if 'versions' in receipt:
                receipt['versions'].append(other)
            return receipt

        self.enterContext(patch.object(adapter, 'run_learning', side_effect=both_skills))
        for status in ('ok', 'error', 'denied', 'unknown'):
            with self.subTest(status=status):
                turn = f'turn-{status}'
                self.emit('start', turn=turn, user_message='Prompt.')
                for event_id, skill in (('read-1', self.skill), ('read-2', other_skill)):
                    result = json.dumps({'name': skill.name, 'success': True, 'skill_dir': str(skill),
                                         'content': self.content})
                    for _ in range(2):
                        self.emit('tool', turn=turn, tool_name='skill_view', tool_call_id=event_id,
                                  status='ok', args={'name': skill.name}, result=result)
                history = [
                    {'role': 'assistant', 'tool_calls': [
                        {'id': event_id, 'function': {'name': 'skill_view'}} for event_id in ('read-1', 'read-2')
                    ]},
                    {'role': 'tool', 'tool_call_id': 'read-1', 'name': 'skill_view', 'status': status},
                    {'role': 'tool', 'tool_call_id': 'read-2', 'name': 'skill_view', 'status': 'ok'},
                ]
                before_finish = len(self.calls)
                self.finish(turn=turn, history=history)
                self.finish(turn=turn, history=history)
                captures = [payload for command, _, payload in self.calls[before_finish:]
                            if command == 'observe' and payload['role'] == 'assistant']
                self.assertEqual(len(captures), 1)
                capture = captures[0]
                events = {event['id']: event for event in capture['tool_events']}
                self.assertEqual(list(events), ['read-1', 'read-2'])
                self.assertEqual(events['read-1']['origin'], 'both')
                self.assertEqual(events['read-2']['status'], 'ok')
                disputed = status in ('error', 'denied')
                journal = capture['capture_facts']['journal']
                self.assertEqual([read['id'] for read in journal['reads']],
                                 ['read-2'] if disputed else ['read-1', 'read-2'])
                self.assertEqual([entry['path'] for entry in capture['loaded']],
                                 [str(other_path)] if disputed else [self.version['path'], str(other_path)])
                self.assertEqual(journal.get('exclude_candidates', []),
                                 [{'path': self.version['path']}] if disputed else [])
                self.assertEqual(events['read-1']['status'], status if disputed else 'ok')
                if disputed:
                    self.assertNotIn('skill_view_receipt', events['read-1'])
                self.assertIn('skill_view_receipt', events['read-2'])

    def test_disputed_history_cannot_restore_a_live_read(self):
        for kind in ('results', 'name', 'duplicate-call'):
            with self.subTest(kind=kind):
                call = {'role': 'assistant', 'tool_calls': [
                    {'id': 'read', 'function': {'name': 'other' if kind == 'name' else 'skill_view'}}]}
                result = {'role': 'tool', 'tool_call_id': 'read', 'name': 'skill_view', 'status': 'ok'}
                self.emit('start', turn=kind, user_message='Prompt.')
                self.emit('tool', turn=kind, tool_name='skill_view', tool_call_id='read',
                          status='ok', args={'name': 'demo'},
                          result=json.dumps({'name': 'demo', 'success': True, 'skill_dir': str(self.skill),
                                             'content': self.content}))
                before = len(self.calls)
                history = [call, result]
                if kind == 'results':
                    history.append({**result, 'status': 'error'})
                if kind == 'duplicate-call':
                    history.insert(1, {**call, 'tool_calls': [{'id': 'read', 'function': {'name': 'terminal'}}]})
                self.finish(turn=kind, history=history)
                [capture] = [payload for command, _, payload in self.calls[before:] if command == 'observe']
                facts = capture['capture_facts']['journal']
                self.assertNotIn('reads', facts)
                self.assertFalse(capture['loaded'])
                self.assertNotIn('skill_view_receipt', capture['tool_events'][0])
                self.assertEqual(facts.get('exclude_candidates'), [{'path': self.version['path']}])

    def test_conflicting_live_views_enforce_exclusions_in_both_delivery_orders(self):
        for index, statuses in enumerate((('ok', 'error'), ('denied', 'ok'), ('ok', 'error', 'ok'))):
            with self.subTest(statuses=statuses):
                turn = f'conflict-{index}'
                self.emit('start', turn=turn, user_message='Prompt.')
                for status in statuses:
                    self.emit('tool', turn=turn, tool_name='skill_view', tool_call_id='read',
                              status=status, args={'name': 'demo'},
                              result=json.dumps({'name': 'demo', 'success': True, 'skill_dir': str(self.skill),
                                                 'content': self.content}))
                before = len(self.calls)
                if index == 2:
                    self.emit('end', turn=turn, interrupted=True)
                else:
                    self.finish(turn=turn)
                [capture] = [payload for command, _, payload in self.calls[before:] if command == 'observe']
                facts = capture['capture_facts']['journal']
                self.assertNotIn('reads', facts)
                self.assertFalse(capture['loaded'])
                self.assertEqual(facts.get('exclude_candidates'), [{'path': self.version['path']}])

    def test_usage_replays_and_conflicts_do_not_inflate_step_totals(self):
        for index, samples in enumerate((
            [('req', 7), (None, 7), ('req', 7)],
            [('req', 7), ('req', 19)],
        )):
            with self.subTest(index=index):
                turn = f'usage-{index}'
                self.emit('start', turn=turn, user_message='Prompt.')
                for request, count in samples:
                    self.emit('model_finished', turn=turn, api_call_count=1, api_request_id=request,
                              usage={'input_tokens': count, 'output_tokens': 2})
                before = len(self.calls)
                self.finish(turn=turn)
                [capture] = [payload for command, _, payload in self.calls[before:] if command == 'observe']
                self.assertEqual(capture['model_steps'], 1)
                fields = capture['capture_facts']['journal']['usage']
                self.assertEqual(fields, {'input_tokens': 7, 'output_tokens': 2} if index == 0 else {'output_tokens': 2})

    def test_step_number_and_request_id_can_arrive_in_either_order(self):
        for index, sequence in enumerate((
            [('r', None), ('r', 1), (None, 1)],
            [('r', None), (None, 1), ('r', 1)],
            [(None, 1), ('r', 1), ('r', None)],
        )):
            with self.subTest(sequence=sequence):
                turn = f'aliases-{index}'
                self.emit('start', turn=turn, user_message='Prompt.')
                for request, number in sequence:
                    self.emit('model_finished', turn=turn, api_call_count=number, api_request_id=request,
                              usage={'input_tokens': 7, 'output_tokens': 2})
                self.emit('model_finished', turn=turn, api_call_count=2, api_request_id='other',
                          usage={'input_tokens': 5, 'output_tokens': 1})
                before = len(self.calls)
                self.finish(turn=turn)
                [capture] = [payload for command, _, payload in self.calls[before:] if command == 'observe']
                self.assertEqual(capture['model_steps'], 2)
                self.assertEqual(capture['capture_facts']['journal']['usage'],
                                 {'input_tokens': 12, 'output_tokens': 3})

    def test_interrupted_turn_captures_metadata_once_and_drops_raw_tool_output(self):
        self.emit('start', user_message='Prompt.', task_id='turn')
        self.emit('tool', tool_name='mcp__service__tool', tool_call_id='cancelled', args={},
                  result='private-result', status='cancelled')
        self.emit('model_finished', api_call_count=1, usage={'input_tokens': 4})
        self.emit('end', interrupted=True)
        self.emit('end', interrupted=True)
        self.finish()
        captures = [payload for command, _, payload in self.calls if command == 'observe']
        self.assertEqual([payload['role'] for payload in captures], ['user', 'abandoned'])
        self.assertNotIn('private-result', json.dumps(captures[-1]))
        journal = captures[-1]['capture_facts']['journal']
        self.assertEqual(journal['usage'], {'input_tokens': 4})
        self.assertNotIn('task_id', journal)
        self.assertEqual(captures[-1]['tool_events'][0]['origin'], 'native')
        self.assertFalse(any(command in {'sync-hermes', 'periodic-turn'} for command, _, _ in self.calls))

    def test_long_turn_preserves_final_error_and_distinguishes_event_sources(self):
        self.emit('start', user_message='Prompt.')
        history = []
        for index in range(129):
            event_id = f'call-{index}'
            history.extend([
                {'role': 'assistant', 'tool_calls': [{'id': event_id, 'function': {'name': 'example'}}]},
                {'role': 'tool', 'tool_call_id': event_id, 'name': 'example', 'content': 'private-result'},
            ])
            if index != 1:
                self.emit('tool', tool_name='example', tool_call_id=event_id, result='private-result',
                          status='error' if index == 128 else 'ok')
        self.emit('tool', tool_name='example', tool_call_id='native-only', status='ok')
        self.finish(history=history)
        capture = next(payload for command, _, payload in self.calls
                       if command == 'observe' and payload['role'] == 'assistant')
        events = {event['id']: event for event in capture['tool_events']}
        self.assertEqual(len(events), 130)
        self.assertEqual(events['call-128']['status'], 'error')
        self.assertEqual([events[event_id]['origin'] for event_id in ('call-128', 'call-1', 'native-only')],
                         ['both', 'history', 'native'])
        self.assertNotIn('private-result', json.dumps(events))
