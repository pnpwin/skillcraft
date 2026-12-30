import argparse
from contextlib import redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from venv import EnvBuilder

import yaml

from plugins import skillcraft
from plugins.skillcraft.src.hermes import hermes_learning
from plugins.skillcraft.src.hermes.hermes_learning import Learning, Turn
from scripts import learning
from scripts.learning_automation import automatic_policy
from scripts.utils import tree_hash, write_json
from tests import isolated_home


class HermesLearningTest(unittest.TestCase):
    def setUp(self):
        # Clear inherited profile paths before choosing a separate owner and Hermes profile.
        base = self.enterContext(isolated_home())
        self.home = base / 'profile'
        self.owner = base / 'owner'
        self.owner.mkdir()
        self.project = base / 'project'
        self.source = self.project / '.agents/skills/demo'
        self.source.mkdir(parents=True)
        self.markdown = self.source / 'SKILL.md'
        self.content = '---\nname: demo\ndescription: A demo skill.\n---\n\nRead the notes.\n'
        self.markdown.write_text(self.content)
        write_json(self.project / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'sources': ['sessions'],
            'skills': {'demo': {'source': '.agents/skills/demo'}},
        })
        self.enterContext(patch.dict(os.environ, {learning.INTERNAL: '0'}))
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.owner)}))
        self.enterContext(patch(
            'plugins.skillcraft.src.hermes.hermes_learning._trusted_owner_plugin',
            side_effect=lambda home: Path(home).resolve() == self.home.resolve(),
        ))
        self.native_terminal_gate = hermes_learning._native_terminal_is_local
        self.enterContext(patch(
            'plugins.skillcraft.src.hermes.hermes_learning._native_terminal_is_local',
            return_value=True,
        ))
        self.context = Mock()
        self.context.session_surface.return_value = 'cli'
        self.context.session_cwd.return_value = str(self.project)
        constants = SimpleNamespace(get_hermes_home=lambda: self.home)
        with patch.dict('sys.modules', hermes_constants=constants):
            skillcraft.register(self.context)
        self.hooks = dict(call.args for call in self.context.register_hook.call_args_list)
        self.constants = constants

    def command(self, name, *options):
        _, _, setup, run = self.context.register_cli_command.call_args.args
        parser = argparse.ArgumentParser()
        setup(parser)
        output = StringIO()
        with redirect_stdout(output), patch.dict('sys.modules', hermes_constants=self.constants):
            run(parser.parse_args([name, str(self.project), *options]))
        return json.loads(output.getvalue())

    def emit(self, name, turn, **extra):
        self.hooks[name](session_id='same-session', turn_id=turn, **extra)

    def start(self, turn, text='Apply demo to these notes.', **extra):
        self.emit('pre_llm_call', turn, user_message=text, **extra)

    def test_incompatible_host_notifies_the_model_once_before_learning(self):
        self.home.mkdir(exist_ok=True)
        self.context.fork_origin.return_value = None
        self.context.turn_origin.return_value = None
        args = {'session_id': 's', 'turn_id': 't', 'user_message': 'private prompt'}
        first = Learning(self.context, self.constants.get_hermes_home)
        with patch.object(hermes_learning.sys, 'version_info', (3, 13, 5)), \
                patch.object(hermes_learning, 'run_learning') as run:
            response = first.start(**args)
            self.assertEqual(set(response), {'context'})
            for detail in ('3.14.0', '3.13.5', 'restart Hermes', 'tell the user'):
                self.assertIn(detail, response['context'])
            for private in ('private prompt', str(self.project), 'SKILLCRAFT_VENV'):
                self.assertNotIn(private, response['context'])
            reloaded = Learning(self.context, self.constants.get_hermes_home)
            self.assertIsNone(reloaded.start(**{**args, 'turn_id': 'second'}))
            self.assertEqual(reloaded.start(**{**args, 'session_id': 'other'}), response)
            run.assert_not_called()
        with patch.object(hermes_learning, 'run_learning', return_value=None) as run:
            self.assertIsNone(reloaded.start(**args))
            run.assert_called_once()
        with patch.object(hermes_learning.sys, 'version_info', (3, 13, 5)):
            self.assertEqual(reloaded.start(**args), response)

    def test_incompatible_hermes_avoids_background_and_child_notices(self):
        self.context.fork_origin.return_value = None
        self.context.turn_origin.return_value = None
        start = self.hooks['pre_llm_call']
        args = {'session_id': 's', 'turn_id': 't', 'user_message': 'private'}
        with patch.object(hermes_learning.sys, 'version_info', (3, 13, 5)), \
                patch.object(subprocess, 'Popen') as launch:
            self.assertIsNone(start(**args, parent_session_id='p'))
            with patch.dict(os.environ, SKILLCRAFT_LEARNING_INTERNAL='1'):
                self.assertIsNone(start(**args))
            self.context.session_surface.return_value = 'gateway'
            self.assertIsNone(start(**args))
            self.context.session_surface.return_value = 'desktop'
            for method in (self.context.fork_origin, self.context.turn_origin):
                method.return_value = 'background'
                self.assertIsNone(start(**args))
                method.return_value = None
            self.assertIn('3.13.5', start(**args)['context'])
            with self.assertRaisesRegex(RuntimeError, '3.14.0.*3.13.5'):
                hermes_learning.run_learning(self.home, 'inventory', str(self.project))
            with patch('plugins.skillcraft.src.hermes.hermes_history.recover') as recover:
                with self.assertRaisesRegex(SystemExit, '3.14.0.*3.13.5'):
                    self.command('recover', '--session', 'fixture')
                recover.assert_not_called()
            launch.assert_not_called()

    def test_incomplete_hermes_package_requires_reinstallation(self):
        self.context.fork_origin.return_value = None
        self.context.turn_origin.return_value = None
        with patch.object(hermes_learning, 'PACKAGE_VALID', False), patch.object(subprocess, 'Popen') as launch:
            context = self.hooks['pre_llm_call'](session_id='s', turn_id='t', user_message='private')
            self.assertIn('Reinstall the SkillCraft plugin', context['context'])
            with self.assertRaisesRegex(SystemExit, 'Reinstall'):
                self.command('status')
            launch.assert_not_called()

    def view(self, turn, *, source=None, content=None, file_path=None):
        self.emit('post_tool_call', turn, tool_name='skill_view', status='ok',
                  args={'name': 'demo', 'file_path': file_path},
                  result=json.dumps({'success': True, 'skill_dir': str(source or self.source),
                                     'content': self.content if content is None else content}))

    def finish(self, turn):
        text = 'Minutes recorded.'
        reply = {'role': 'assistant', 'content': text, 'message_uid': f'reply-{turn}'}
        self.emit('post_llm_call', turn, assistant_response=text,
                  conversation_history=[reply])
        return reply

    def feedback(self, turn, prior):
        text = 'I verified it works.'
        self.start(turn, text, conversation_history=[prior, {'role': 'user', 'content': text}])

    def test_local_open_dispatches_before_first_turn_and_without_enrollment(self):
        self.home.mkdir()
        lifecycle = self.owner / 'learning_agent_lifecycle.py'
        lifecycle.touch()
        with patch.object(hermes_learning, 'SCRIPT', self.owner / 'learning.py'), \
                patch.object(hermes_learning.sys, 'platform', 'darwin'), \
                patch.dict(os.environ, {'HOME': str(self.owner), 'PRIVATE_TEST_TOKEN': 'fixture'}, clear=True), \
                patch.object(hermes_learning.subprocess, 'Popen', side_effect=OSError) as launch:
            for platform in ('cli', 'tui', 'desktop'):
                self.hooks['on_session_open'](platform=platform, reason='resume', session_id='private-id')
            self.hooks['on_session_open'](platform='telegram', reason='create')
            self.hooks['on_session_open'](platform='cli', reason='reconnect')
            with patch.dict(os.environ, {'SKILLCRAFT_LEARNING_INTERNAL': '1'}):
                self.hooks['on_session_open'](platform='cli', reason='create')
        self.assertEqual(launch.call_count, 3)
        self.assertEqual(launch.call_args.args[0], [
            hermes_learning.sys.executable, '-I', '-S', '-B', str(lifecycle), 'hermes',
        ])
        self.assertEqual(launch.call_args.kwargs, {
            'cwd': '/', 'start_new_session': True, 'stdin': subprocess.DEVNULL,
            'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL,
            'env': {'HOME': str(self.owner), 'HERMES_HOME': str(self.home),
                    'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin'},
        })

    def test_creation_metadata_requires_the_first_live_root_reply(self):
        self.home.mkdir()
        created = 1796824800.25
        self.context.fork_origin.return_value = ''
        self.context.turn_origin.return_value = None
        self.context.in_delegated_child.return_value = False
        cases = ('new', 'no-open', 'resume', 'old-history', 'rewound', 'reset', 'branch', 'system', 'prior',
                 'different-uid', 'origin-unavailable', 'disabled')
        with sqlite3.connect(self.home / 'state.db') as native:
            native.execute('''CREATE TABLE sessions(
                id TEXT PRIMARY KEY, source TEXT, created_source TEXT, parent_session_id TEXT,
                started_at REAL, ended_at REAL, message_count INTEGER, rewind_count INTEGER, archived INTEGER
            )''')
            native.executemany('INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', [
                (case, 'local', 'cli', 'parent' if case == 'branch' else None, created,
                 created + 0.1 if case == 'reset' else None, 2 if case == 'old-history' else 1,
                 int(case == 'rewound'), 0)
                for case in cases
            ])
        observations = []

        def capture(_, action, *args, payload=None):
            if action == 'observe':
                observations.append(payload)
                return {'status': 'inserted'}
            return {'root': str(self.project), 'versions': [], 'followup_comparisons': case != 'disabled'}

        with patch.object(hermes_learning, 'run_learning', side_effect=capture), \
                patch.object(hermes_learning.subprocess, 'Popen'), \
                patch.object(hermes_learning, 'session_created_ms', wraps=hermes_learning.session_created_ms) as opened, \
                patch.object(hermes_learning, 'time_ns', return_value=1796824801950000000):
            for case in cases:
                with self.subTest(case=case):
                    if case != 'no-open':
                        self.hooks['on_session_open'](platform='cli', session_id=case, reason='create')
                    if case == 'resume':
                        self.hooks['on_session_open'](platform='cli', session_id=case, reason='resume')
                    user = {'role': 'user', 'content': 'Fixture', 'message_uid': 'user'}
                    if case == 'system':
                        user['display_kind'] = 'goal'
                    history = [user]
                    if case == 'prior':
                        history.insert(0, {'role': 'user', 'message_uid': 'prior', 'content': 'Old'})
                    origin_error = RuntimeError('unavailable') if case == 'origin-unavailable' else None
                    opened.reset_mock()
                    with patch.object(self.context, 'fork_origin', Mock(return_value='', side_effect=origin_error)):
                        self.hooks['pre_llm_call'](session_id=case, turn_id='turn', user_message='Fixture',
                                                   is_first_turn=case != 'prior', conversation_history=history)
                    reply = {'role': 'assistant', 'content': 'Answer', 'message_uid': 'reply'}
                    if case == 'different-uid':
                        history = [{**user, 'message_uid': 'different'}]
                    self.hooks['post_llm_call'](session_id=case, turn_id='turn', assistant_response='Answer',
                                                conversation_history=[*history, reply])
                    user_observation, assistant = observations[-2:]
                    self.assertEqual((user_observation['role'], assistant['role']), ('user', 'assistant'))
                    self.assertNotIn('fresh_session_ms', user_observation['capture_facts']['journal'])
                    facts = assistant['capture_facts']['journal']
                    if case == 'disabled':
                        opened.assert_not_called()
                    if case == 'new':
                        self.assertEqual(facts.get('fresh_session_ms'), 1796824800250)
                    else:
                        self.assertNotIn('fresh_session_ms', facts)

    def test_registered_skill_and_confirmed_success_are_deduplicated(self):
        name, path = self.context.register_skill.call_args.args
        self.assertEqual(name, 'skillcraft')
        self.assertTrue(path.is_file())
        self.assertTrue((path.parent / 'references/learning.md').is_file())
        self.assertEqual(set(self.hooks), {
            'on_session_open', 'pre_llm_call', 'post_tool_call', 'post_api_request', 'post_llm_call', 'on_session_end',
            'on_skill_lifecycle', 'pre_api_request',
        })
        manifest = yaml.safe_load(Path(skillcraft.__file__).with_name('plugin.yaml').read_text())
        self.assertCountEqual(manifest['provides_hooks'], self.hooks)
        self.command('enable')
        self.start('one')
        self.view('one')
        self.finish('one')
        self.finish('one')
        self.start('two', 'Подтверждаю: всё правильно. [skillcraft-case:minutes]')
        self.start('two', 'Подтверждаю: всё правильно. [skillcraft-case:minutes]')
        self.finish('two')
        self.assertEqual(self.command('status')['messages'], 4)
        cfg = learning.config_for(self.project, hermes_home=self.home)
        with learning.connection(cfg) as db:
            rows = db.execute('SELECT skill,version,kind,harness,origin,case_id FROM evidence').fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ('demo', tree_hash(self.source), 'success', 'hermes', 'session', 'minutes'),
        ])

    def test_terminal_history_summarizes_matching_live_events_not_history_content(self):
        self.command('enable')
        prompt = 'Run the command and report the result.'
        self.start('terminal-evidence', prompt)
        history = [
            {'role': 'user', 'content': prompt},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'terminal-1', 'function': {'name': 'terminal', 'arguments': '{}'}},
                {'id': 'terminal-2', 'function': {'name': 'terminal', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'terminal-2', 'content': 'transformed'},
            {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'terminal-1', 'content': 'transformed'},
            {'role': 'assistant', 'content': 'Done.'},
        ]
        observed = []

        def capture(home, verb, *args, payload=None, **kwargs):
            if verb == 'observe':
                observed.append(payload)
            return {'inserted': True} if verb == 'observe' else {'scheduled': True}

        self.emit('post_tool_call', 'terminal-evidence', tool_name='terminal',
                  args={'command': 'printf evidence', 'workdir': str(self.project)},
                  result=json.dumps({'output': 'x' * 700, 'exit_code': 0, 'error': None}),
                  status='ok', tool_call_id='terminal-1')
        self.emit('post_tool_call', 'terminal-evidence', tool_name='terminal',
                  args={'command': 'exit 1', 'workdir': str(self.project)},
                  result=json.dumps({'output': 'failed', 'exit_code': 1, 'error': None}),
                  status='error', tool_call_id='terminal-2')
        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.emit('post_llm_call', 'terminal-evidence', assistant_response='Done.',
                      conversation_history=history)

        events = {event['id']: event for event in observed[0]['tool_events']}
        first = events['terminal-1']['native_command']
        second = events['terminal-2']['native_command']
        self.assertEqual(first, {
            'command': 'printf evidence', 'output': 'x' * 512, 'exit_code': 0,
            'start': 1, 'end': 3, 'cwd': str(self.project),
        })
        self.assertEqual(second, {
            'command': 'exit 1', 'output': 'failed', 'exit_code': 1,
            'start': 1, 'end': 2, 'cwd': str(self.project),
        })
        self.assertEqual(first['start'], second['start'], 'same assistant batch has no inferred order')
        turn = self.hooks['post_llm_call'].__self__.sessions[(self.home.resolve(), 'same-session')]
        self.assertTrue(all('native_command' not in event for event in turn.tool_events.values()))

    def test_interrupted_turn_retires_its_window_before_the_next_prompt(self):
        self.command('enable')
        self.start('cancelled')
        learner = self.hooks['on_session_end'].__self__
        observations = []

        def capture(home, verb, *args, payload=None, **kwargs):
            if verb == 'observe':
                observations.append((payload['turn'], payload['role']))
                if payload['role'] == 'abandoned':
                    if observations.count(('cancelled', 'abandoned')) == 1:
                        raise RuntimeError('busy ledger')
                    return {'inserted': False}
            return original(home, verb, *args, payload=payload, **kwargs)

        original = hermes_learning.run_learning
        with patch.object(hermes_learning, 'run_learning', side_effect=capture):
            self.emit('on_session_end', 'cancelled', interrupted=True)
            self.assertEqual(learner.sessions[(self.home, 'same-session')].id, 'cancelled')
            self.start('next')
            self.emit('on_session_end', 'cancelled', interrupted=True)
            self.assertEqual(learner.sessions[(self.home, 'same-session')].id, 'next')
        self.assertEqual(observations, [('cancelled', 'abandoned'), ('cancelled', 'abandoned'), ('next', 'user')])

    def test_failed_end_retires_only_the_matching_unfinished_turn(self):
        self.command('enable')
        self.start('active')
        with patch.object(hermes_learning, 'run_learning', return_value={'inserted': False}) as observe:
            self.emit('on_session_end', 'old', failed=True)
            self.emit('on_session_end', 'active', completed=True)
            observe.assert_not_called()
            self.emit('on_session_end', 'active', failed=True)
            self.emit('on_session_end', 'active', failed=True)
        observe.assert_called_once()
        self.assertEqual(observe.call_args.kwargs['payload']['role'], 'abandoned')

    def test_native_terminal_keeps_complete_bounded_inspection_output(self):
        args = {'command': 'python3 -I -B learning.py verify-artifact', 'workdir': str(self.project)}
        for size, truncated in [(554, False), (8192, False), (8193, True)]:
            result = json.dumps({'output': 'a' * size, 'exit_code': 0})
            evidence = hermes_learning._native_terminal_command(args, result, 'ok')
            self.assertEqual(evidence['output'], 'a' * min(size, 8192))
            self.assertIs(evidence['output_truncated'], truncated)

    def test_terminal_hook_requires_explicit_workdir_and_trustworthy_result(self):
        output = json.dumps({'output': 'ok', 'exit_code': 0, 'error': None})
        valid = {'command': 'echo ok', 'workdir': str(self.project)}
        cases = {
            'missing-workdir': ({'command': 'echo ok'}, output, 'ok'),
            'fake-cwd': ({'command': 'echo ok', 'cwd': str(self.project)}, output, 'ok'),
            'relative-workdir': ({'command': 'echo ok', 'workdir': 'elsewhere'}, output, 'ok'),
            'nonstring-command': ({'command': ['echo', 'ok'], 'workdir': str(self.project)}, output, 'ok'),
            'missing-exit': (valid, json.dumps({'output': 'ok', 'error': None}), 'ok'),
            'boolean-exit': (valid, json.dumps({'output': 'ok', 'exit_code': True, 'error': None}), 'ok'),
            'transport-error': (valid, json.dumps({'output': '', 'exit_code': 124,
                                                   'error': 'timed out'}), 'error'),
            'status-contradiction': (valid, output, 'error'),
            'unknown-status': (valid, output, 'unknown'),
            'nonzero-marked-ok': (valid, json.dumps({'output': 'failed', 'exit_code': 1,
                                                      'error': None}), 'ok'),
        }
        for case, values in cases.items():
            with self.subTest(case=case):
                self.assertIsNone(hermes_learning._native_terminal_command(*values))
        evidence = hermes_learning._native_terminal_command(
            valid, json.dumps({'output': 'failed', 'exit_code': 1, 'error': None}), 'error')
        self.assertEqual(evidence, {
            'command': 'echo ok', 'output': 'failed', 'exit_code': 1, 'cwd': str(self.project),
        })

    def test_native_terminal_gate_resolves_effective_backend_with_task_override(self):
        terminal_tool = SimpleNamespace(
            _get_env_config=lambda: {'env_type': 'local'},
            resolve_task_overrides=lambda task_id: {'task_id': task_id},
        )
        backend_module = SimpleNamespace(task_env_type=lambda config, overrides:
                                         'local' if overrides['task_id'] is None else 'ssh')
        with patch.dict('sys.modules', {
                'tools.terminal_tool': terminal_tool,
                'terminal_backends.backends': backend_module,
        }):
            self.assertTrue(self.native_terminal_gate(None))
            self.assertFalse(self.native_terminal_gate('remote-task'))

    def test_terminal_history_only_validates_live_ids_and_order(self):
        prompt = 'Run one command.'
        call = {'role': 'assistant', 'tool_calls': [
            {'id': 'stable', 'function': {'name': 'terminal', 'arguments': '{}'}},
        ]}
        good = {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'stable', 'content': 'changed result'}
        duplicate_call = {'role': 'assistant', 'tool_calls': call['tool_calls']}
        wrong_name = {**good, 'tool_name': 'read_file'}
        final = {'role': 'assistant', 'content': 'Done.'}
        self.assertEqual(hermes_learning._terminal_history_positions(
            [{'role': 'user', 'content': prompt}, call, good, final], prompt),
            ({'stable': (1, 2)}, {'stable'}, False, {'stable': 'terminal'}, {
                'stable': {'id': 'stable', 'tool': 'terminal', 'completed': True, 'status': 'unknown',
                           'origin': 'history', 'countable': False},
            }))
        for history in (
                [{'role': 'user', 'content': prompt}, call, duplicate_call, good, final],
                [{'role': 'user', 'content': prompt}, good, call, final],
                [{'role': 'user', 'content': prompt}, call, wrong_name, final],
                [{'role': 'user', 'content': 'different prompt'}, call, good, final]):
            with self.subTest(history=history[1:3]):
                positions, *_ = hermes_learning._terminal_history_positions(history, prompt)
                self.assertEqual(positions, {})

    def test_unmatched_nonterminal_result_suppresses_terminal_recovery(self):
        self.command('enable')
        prompt = 'Write this file and report the result.'
        self.start('unmatched-write', prompt)
        history = [
            {'role': 'user', 'content': prompt},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'terminal-write', 'function': {'name': 'terminal', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'terminal-write', 'content': 'changed'},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'later-write', 'function': {'name': 'write_file', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_name': 'write_file', 'tool_call_id': 'later-write', 'content': 'ok'},
            {'role': 'assistant', 'content': 'Done.'},
        ]
        observed = []

        def capture(home, verb, *args, payload=None, **kwargs):
            if verb == 'observe':
                observed.append(payload)
            return {'inserted': True} if verb == 'observe' else {'scheduled': True}

        self.emit('post_tool_call', 'unmatched-write', tool_name='terminal',
                  args={'command': 'echo ok', 'workdir': str(self.project)},
                  result=json.dumps({'output': 'ok', 'exit_code': 0, 'error': None}),
                  status='ok', tool_call_id='terminal-write')
        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.emit('post_llm_call', 'unmatched-write', assistant_response='Done.',
                      conversation_history=history)
        event = next(event for event in observed[0]['tool_events'] if event['id'] == 'terminal-write')
        self.assertNotIn('native_command', event)
        turn = self.hooks['post_llm_call'].__self__.sessions[(self.home.resolve(), 'same-session')]
        self.assertNotIn('native_command', turn.tool_events['terminal-write'])

    def test_terminal_history_cannot_backfill_missing_or_reused_live_event(self):
        self.command('enable')
        prompt = 'Run one command.'
        observed = []

        def capture(home, verb, *args, payload=None, **kwargs):
            if verb == 'observe':
                observed.append(payload)
            return {'inserted': True} if verb == 'observe' else {'scheduled': True}

        history = [
            {'role': 'user', 'content': prompt},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'history-only', 'function': {'name': 'terminal', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'history-only',
             'content': json.dumps({'output': 'history is untrusted', 'exit_code': 0})},
            {'role': 'assistant', 'content': 'Done.'},
        ]
        self.start('history-only', prompt)
        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.emit('post_llm_call', 'history-only', assistant_response='Done.', conversation_history=history)
        self.assertEqual(observed[0]['tool_events'], [{
            'id': 'history-only', 'tool': 'terminal', 'origin': 'history', 'status': 'unknown',
            'completed': True, 'countable': False,
        }])

        prior = [
            {'role': 'user', 'content': 'Earlier request.'},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'reused', 'function': {'name': 'read_file', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_name': 'read_file', 'tool_call_id': 'reused', 'content': 'old'},
        ]
        self.start('reused-id', prompt, conversation_history=prior)
        current = [
            *prior,
            {'role': 'user', 'content': prompt},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'reused', 'function': {'name': 'terminal', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'reused', 'content': 'result'},
            {'role': 'assistant', 'content': 'Done.'},
        ]
        self.emit('post_tool_call', 'reused-id', tool_name='terminal',
                  args={'command': 'echo ok', 'workdir': str(self.project)},
                  result=json.dumps({'output': 'ok', 'exit_code': 0, 'error': None}),
                  status='ok', tool_call_id='reused')
        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.emit('post_llm_call', 'reused-id', assistant_response='Done.', conversation_history=current)
        reused = next(event for event in observed[1]['tool_events'] if event['id'] == 'reused')
        self.assertNotIn('native_command', reused)

        self.start('partial-hook', prompt)
        partial_history = [
            {'role': 'user', 'content': prompt},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'seen', 'function': {'name': 'terminal', 'arguments': '{}'}},
                {'id': 'missing', 'function': {'name': 'terminal', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'seen', 'content': 'a'},
            {'role': 'tool', 'tool_name': 'terminal', 'tool_call_id': 'missing', 'content': 'b'},
            {'role': 'assistant', 'content': 'Done.'},
        ]
        self.emit('post_tool_call', 'partial-hook', tool_name='terminal',
                  args={'command': 'echo ok', 'workdir': str(self.project)},
                  result=json.dumps({'output': 'ok', 'exit_code': 0, 'error': None}),
                  status='ok', tool_call_id='seen')
        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.emit('post_llm_call', 'partial-hook', assistant_response='Done.',
                      conversation_history=partial_history)
        seen = next(event for event in observed[2]['tool_events'] if event['id'] == 'seen')
        self.assertNotIn('native_command', seen)

    def test_unchanged_skill_view_after_resume_requires_matching_completed_full_view(self):
        self.command('enable')
        name = 'category/demo'
        previous_call = {'role': 'assistant', 'tool_calls': [
            {'id': 'full-view', 'function': {'name': 'skill_view', 'arguments': json.dumps({'name': name})}}
        ]}
        full = {'success': True, 'name': 'demo', 'skill_dir': str(self.source), 'content': self.content}
        previous_result = {'role': 'tool', 'tool_name': 'skill_view', 'tool_call_id': 'full-view',
                           'content': json.dumps(full)}
        context = [previous_call, previous_result]
        dedup = {'success': True, 'name': 'demo', 'file': 'SKILL.md', 'status': 'unchanged',
                 'dedup': True, 'content_returned': False}
        other_alias_call = {'role': 'assistant', 'tool_calls': [
            {'id': 'alias-stub', 'function': {'name': 'skill_view', 'arguments': '{"name":"demo"}'}}
        ]}
        other_alias_result = {**previous_result, 'tool_call_id': 'alias-stub', 'content': json.dumps(dedup)}
        alternate_history = context + [other_alias_call, other_alias_result]
        version = tree_hash(self.source)
        for session, history, payload in (
                ('resumed', context, dedup),
                ('alternating-aliases', alternate_history, dedup),
                ('without-result', [previous_call], dedup),
                ('without-invocation', [previous_result], dedup),
                ('user-content', [previous_call, {**previous_result, 'role': 'user'}], dedup),
                ('duplicate-id', [previous_call, previous_call, previous_result], dedup),
                ('duplicate-result', [previous_result, previous_call, previous_result], dedup),
                ('reused-past-id', context, dedup),
                ('reused-compacted-id', context, dedup),
                ('past-id-conflict-first', context, dedup),
                ('past-id-conflict-last', context, dedup),
                ('conflicting-live-full', context, full),
                ('not-deduplicated', context, {**dedup, 'dedup': False}),
                ('different-name', context, {**dedup, 'name': 'other'}),
                ('forged-history', context, dedup),
                ('conflicting-live-id', context, dedup),
                ('resumed-automation', context, dedup),
                ('changed-tree', context, dedup)):
            with self.subTest(session=session):
                if session == 'resumed-automation':
                    policy = json.loads((self.project / learning.CONFIG).read_text())
                    policy['automation'] = {'reflect': False, 'create': False, 'improve': False,
                                            'auto_apply': False, 'ab_before_apply': False}
                    write_json(self.project / learning.CONFIG, policy)
                    self.command('enable')
                if session != 'forged-history':
                    adapter = hermes_learning.Learning(self.context, lambda: self.home)
                    adapter.start(session_id=session, turn_id='original-turn', user_message='Make a report.')
                    adapter.tool(session_id=session, turn_id='original-turn', tool_name='skill_view',
                                 args={'name': name}, result=json.dumps(full), status='ok', tool_call_id='full-view')
                    if session == 'reused-compacted-id':
                        adapter.tool(session_id=session, turn_id='original-turn', tool_name='skill_view',
                                     args={'name': name}, result=json.dumps(full), status='ok', tool_call_id='hidden-view')
                    text = 'Report written.'
                    adapter.finish(session_id=session, turn_id='original-turn', assistant_response=text,
                                   conversation_history=[{'role': 'assistant', 'content': text}])
                if session == 'changed-tree':
                    (self.source / 'notes.md').write_text('New notes, same main VIEW.')
                adapter = hermes_learning.Learning(self.context, lambda: self.home)
                adapter.start(session_id=session, turn_id='resumed-turn', user_message='Repair the report.',
                              conversation_history=history)
                if session == 'past-id-conflict-first':
                    adapter.tool(session_id=session, turn_id='resumed-turn', tool_name='read_file',
                                 args={}, result='data', status='ok', tool_call_id='full-view')
                reused_ids = {'reused-past-id': 'full-view', 'reused-compacted-id': 'hidden-view'}
                call_id = reused_ids.get(session, 'deduplicated-view')
                adapter.tool(session_id=session, turn_id='resumed-turn', tool_name='skill_view',
                             args={'name': name}, result=json.dumps(payload), status='ok', tool_call_id=call_id)
                if session == 'past-id-conflict-last':
                    adapter.tool(session_id=session, turn_id='resumed-turn', tool_name='read_file',
                                 args={}, result='data', status='ok', tool_call_id='full-view')
                if session in {'conflicting-live-id', 'conflicting-live-full'}:
                    adapter.tool(session_id=session, turn_id='resumed-turn', tool_name='skill_view',
                                 args={'name': name}, result='denied', status='denied', tool_call_id='deduplicated-view')
                text = 'Report repaired.'
                adapter.finish(session_id=session, turn_id='resumed-turn', assistant_response=text,
                               conversation_history=[{'role': 'assistant', 'content': text}])
                with learning.connection(learning.config_for(self.project, hermes_home=self.home)) as db:
                    row = db.execute("SELECT bindings FROM messages WHERE session=? AND turn='resumed-turn' "
                                     "AND role='assistant'", (session,)).fetchone()
                    if session == 'reused-past-id':
                        cleared = db.execute('SELECT receipt FROM hermes_skill_views WHERE session=?', (session,))
                        self.assertEqual([tuple(item) for item in cleared], [(None,)])
                bound = session in {'resumed', 'alternating-aliases', 'resumed-automation'}
                self.assertEqual(json.loads(row[0]), {'demo': version} if bound else {})

    def test_first_turn_enrolls_new_local_scope_before_inventory_without_unverified_model(self):
        (self.project / learning.CONFIG).unlink()
        self.home.mkdir(parents=True)
        owner = self.project.parent / 'owner'
        owner.mkdir(exist_ok=True)
        calls = []
        observations = []
        original = hermes_learning.run_learning

        def capture(home, verb, *args, **kwargs):
            if verb == 'observe':
                observations.append(kwargs.get('payload'))
            calls.append((verb, args))
            try:
                result = original(home, verb, *args, **kwargs)
            except Exception as error:
                calls[-1] = (verb, args, repr(error))
                raise
            calls[-1] = (verb, args, result)
            return result

        with patch.dict(os.environ, HOME=str(owner)), patch(
                'plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.start('first', 'Please use provider:model for this task.')
            state = learning.learning_state(self.project)
            self.assertTrue((state / 'defaults-v1.json').is_file(),
                            f'missing {state / "defaults-v1.json"}; calls={calls}; owner={list(owner.rglob("*"))}')
            self.assertTrue((learning.learning_state(owner) / 'defaults-v1.json').is_file())
            inventory_call = next(args for verb, args, _ in calls if verb == 'native-inventory')
            self.assertEqual(inventory_call, (str(self.project), 'hermes', '--include-home',
                                              '--hermes-session=same-session'))
            self.assertTrue(any(verb == 'observe' for verb, _, _ in calls))
            self.assertEqual(observations[0]['scope_root'], str(self.project))
            result = original(self.home, 'native-inventory', str(self.project), 'hermes')
            self.assertEqual(result['root'], str(self.project))
            self.assertTrue(result['managed_defaults'])
            self.assertTrue(result['auto_import'])
            self.assertEqual(result['models'], [])
            status = self.command('status')
            self.assertEqual(status['managed_defaults']['status'], 'waiting_for_native_model')

    def test_native_model_ref_uses_only_valid_provider_and_model(self):
        self.assertEqual(hermes_learning._runtime_model_ref('openai-codex', 'gpt-6.2-sol'),
                         'openai-codex:gpt-6.2-sol')
        self.assertIsNone(hermes_learning._runtime_model_ref('openai-codex', None))
        self.assertIsNone(hermes_learning._runtime_model_ref('openai-codex', 'bad model'))

    def test_matching_runtime_model_is_enrolled_before_observe_and_late_event_is_ignored(self):
        learner = Learning(self.context, lambda: self.home)
        key = (self.home.resolve(), 'session')
        turn = Turn('pending', self.project, {}, False, managed_defaults=True, model_missing=True)
        learner.sessions[key] = turn
        learner.model_finished(
            session_id='session', turn_id='other', api_call_count=1,
            provider='ignored-provider', model='ignored-model', finish_reason='stop',
        )
        self.assertIsNone(turn.runtime_model)
        learner.model_finished(
            session_id='session', turn_id='pending', api_call_count=1,
            provider='openai-codex', model='gpt-6-luna', base_url='ignored-url',
            response_model='ignored-response-model', finish_reason='stop',
        )
        self.assertEqual(turn.runtime_model, 'openai-codex:gpt-6-luna')

        calls = []

        def fake_run(home, verb, *args, payload=None, **kwargs):
            calls.append((verb, args, payload))
            return {'inserted': True} if verb == 'observe' else {'scheduled': True}

        reply = {'role': 'assistant', 'content': 'Finished.'}
        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=fake_run):
            learner.finish(session_id='session', turn_id='pending', assistant_response='Finished.',
                           conversation_history=[reply])
            learner.model_finished(
                session_id='session', turn_id='pending', api_call_count=2,
                provider='other-provider', model='late-model', finish_reason='stop',
            )

        self.assertEqual(calls[0], ('native-inventory',
                         (str(self.project), 'hermes', '--model', 'openai-codex:gpt-6-luna',
                          '--include-home'), None))
        self.assertEqual(calls[1][0], 'observe')
        self.assertEqual(calls[1][2]['scope_root'], str(self.project))
        self.assertEqual(turn.runtime_model, 'openai-codex:gpt-6-luna')
        self.assertFalse(turn.model_missing)

    def test_explicit_old_policy_remains_idempotent_on_native_first_turns(self):
        self.command('enable')
        state = learning.config_for(self.project, hermes_home=self.home)['state']
        enabled_before = (state / 'enabled').read_bytes()
        calls = []
        original = hermes_learning.run_learning

        def capture(home, verb, *args, **kwargs):
            result = original(home, verb, *args, **kwargs)
            calls.append((verb, result))
            return result

        with patch('plugins.skillcraft.src.hermes.hermes_learning._trusted_owner_plugin', return_value=False), \
                patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.start('one')
            self.start('two')
        self.assertEqual([verb for verb, _ in calls if verb == 'inventory'], ['inventory', 'inventory'])
        self.assertTrue(all(result['root'] == str(self.project)
                            for verb, result in calls if verb == 'inventory'))
        self.assertEqual((state / 'enabled').read_bytes(), enabled_before)
        self.assertFalse((state / 'defaults-v1.json').exists())

    def test_repository_copy_is_not_a_trusted_owner_plugin(self):
        profile = self.home.with_name('profile-with-project-copy')
        (profile / 'plugins/skillcraft').mkdir(parents=True)
        (profile / 'plugins/skillcraft/plugin.yaml').write_text('name: skillcraft\n')
        (profile / 'plugins/skillcraft/__init__.py').write_text('')
        self.assertFalse(hermes_learning._trusted_owner_plugin(profile))

    def test_periodic_dispatch_follows_hermes_auto_import(self):
        for auto_import, expected in (
            (True, ['observe', 'sync-hermes', 'periodic-turn']),
            (False, ['observe', 'periodic-turn']),
        ):
            with self.subTest(auto_import=auto_import):
                learner = Learning(self.context, lambda: self.home)
                learner.sessions[(self.home.resolve(), 'session')] = Turn(
                    'turn', self.project, {}, auto_import=auto_import,
                )
                calls = []
                def fake_run_learning(home, verb, *args, payload=None, interactive=False):
                    calls.append(verb)
                    if verb == 'observe':
                        return {'inserted': True}
                    return {'scheduled': True}
                with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning',
                           side_effect=fake_run_learning):
                    learner.finish(
                        session_id='session', turn_id='turn', assistant_response='Finished.',
                        conversation_history=[{'role': 'assistant', 'content': 'Finished.'}],
                    )
                self.assertEqual(expected, calls)

        learner = Learning(self.context, lambda: self.home)
        learner.sessions[(self.home.resolve(), 'session')] = Turn(
            'turn', self.project, {}, auto_import=True,
        )
        calls = []
        def failed_import(home, verb, *args, payload=None, interactive=False):
            calls.append(verb)
            if verb == 'sync-hermes':
                raise RuntimeError('sync failed')
            return {'inserted': True}
        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=failed_import):
            with self.assertLogs(hermes_learning.LOG, level='WARNING'):
                learner.finish(
                    session_id='session', turn_id='turn', assistant_response='Finished.',
                    conversation_history=[{'role': 'assistant', 'content': 'Finished.'}],
                )
        self.assertEqual(['observe', 'sync-hermes'], calls)

    def test_missing_consent_and_other_profile_leave_no_journal(self):
        self.start('without-consent')
        self.assertFalse(self.home.exists())
        self.command('enable')
        other = self.home.with_name('other-profile')
        saved_home = self.home
        self.home = other
        self.start('wrong-profile')
        self.assertFalse(other.exists())
        self.home = saved_home
        self.context.session_surface.return_value = 'telegram'
        self.start('remote')
        self.context.session_surface.return_value = 'cli'
        self.start('subagent', parent_session_id='parent')
        self.assertEqual(self.command('status')['messages'], 0)

    def test_explicit_profile_refresh_reapproves_both_existing_markers_atomically(self):
        owner = self.project.parent / 'owner'
        owner.mkdir(exist_ok=True)
        with patch('scripts.learning.Path.home', return_value=owner):
            output = StringIO()
            with redirect_stdout(output):
                learning.main(['enable', str(self.project)])
            self.command('enable', '--auto-import')
            root = self.project.resolve()
            shared_marker = learning.learning_state(root) / 'enabled'
            profile_marker = learning.learning_state(root, self.home) / 'enabled'
            shared_before = shared_marker.read_bytes()
            profile_before = json.loads(profile_marker.read_text())
            changed = json.loads((self.project / learning.CONFIG).read_text())
            changed['sources'] = ['sessions', 'evals']
            write_json(self.project / learning.CONFIG, changed)

            both_stale = self.command('status')['approvals']
            self.assertEqual(both_stale['shared_approval']['status'], 'stale')
            self.assertEqual(both_stale['profile_approval']['status'], 'stale')
            self.assertIn('--refresh-profile', both_stale['remedial_command'])
            self.command('enable', '--refresh-profile')
            self.assertEqual(self.command('status')['approvals']['profile_approval']['status'], 'current')
            self.assertEqual(json.loads(shared_marker.read_text())['config_sha256'],
                             both_stale['policy_sha256'])
            self.assertNotEqual(shared_marker.read_bytes(), shared_before)

            changed['sources'] = ['sessions']
            write_json(self.project / learning.CONFIG, changed)
            shared_output = StringIO()
            with redirect_stdout(shared_output):
                learning.main(['enable', str(self.project)])

            before = self.command('status')['approvals']
            self.assertEqual(before['shared_approval']['status'], 'current')
            self.assertEqual(before['profile_approval']['status'], 'stale')
            self.assertIn('--auto-import', before['remedial_command'])

            refreshed = self.command('enable', '--auto-import')
            self.assertEqual(refreshed['enabled'], str(root))
            current_hash = before['policy_sha256']
            shared_after = json.loads(shared_marker.read_text())
            profile_after = json.loads(profile_marker.read_text())
            self.assertEqual(shared_after['config_sha256'], current_hash)
            self.assertEqual(profile_after['config_sha256'], current_hash)
            self.assertEqual(profile_after['auto_import'], profile_before['auto_import'])
            self.assertEqual(json.loads((self.project / learning.CONFIG).read_text()), changed)
            self.assertEqual(self.command('status')['approvals']['profile_approval']['status'], 'current')

    def test_shared_recovery_keeps_current_profile_approval(self):
        root = str(self.project)
        with redirect_stdout(StringIO()):
            learning.main(['enable', root])
        self.command('enable', '--auto-import')
        shared = learning.learning_state(self.project) / 'enabled'
        profile = learning.learning_state(self.project, self.home) / 'enabled'
        before = profile.read_bytes()
        for problem in ('missing', 'invalid', 'stale'):
            with self.subTest(problem=problem):
                if problem == 'missing':
                    shared.unlink()
                else:
                    write_json(shared, {'config_sha256': '0' * 64 if problem == 'stale' else 'invalid'})
                approvals = self.command('status')['approvals']
                self.assertEqual(problem, approvals['shared_approval']['status'])
                command = shlex.split(approvals['remedial_command'])
                self.assertEqual(command, ['$SKILLCRAFT_VENV/bin/python', '$SKILLCRAFT/scripts/learning.py',
                                           'enable', root])
                with redirect_stdout(StringIO()):
                    learning.main(command[2:])
                self.assertEqual(before, profile.read_bytes())
                current = self.command('status')['approvals']
                self.assertIsNone(current['remedial_command'])
                self.assertTrue(current['profile_approval']['auto_import'])

    def test_missing_shared_approval_respects_existing_profile_import_choice(self):
        with redirect_stdout(StringIO()):
            learning.main(['enable', str(self.project)])
        self.command('enable', '--auto-import')
        (learning.learning_state(self.project) / 'enabled').unlink()
        profile = learning.learning_state(self.project, self.home) / 'enabled'
        for choice in (True, False, None):
            with self.subTest(previous_import=choice):
                if choice is None:
                    profile.unlink()
                else:
                    write_json(profile, {'config_sha256': '0' * 64, 'auto_import': choice})
                command = self.command('status')['approvals']['remedial_command']
                self.assertIn('&&', command)
                self.assertEqual('--auto-import' in shlex.split(command), choice is True)

    def test_profile_refresh_fails_closed_when_profile_approval_was_revoked(self):
        owner = self.project.parent / 'owner'
        owner.mkdir(exist_ok=True)
        with patch('scripts.learning.Path.home', return_value=owner):
            output = StringIO()
            with redirect_stdout(output):
                learning.main(['enable', str(self.project)])
            self.command('enable')
            root = self.project.resolve()
            shared_marker = learning.learning_state(root) / 'enabled'
            profile_marker = learning.learning_state(root, self.home) / 'enabled'
            shared_before = shared_marker.read_bytes()
            profile_marker.unlink()
            with self.assertRaisesRegex(SystemExit, 'requires existing shared and Hermes approvals'):
                self.command('enable', '--refresh-profile')
            self.assertEqual(shared_marker.read_bytes(), shared_before)
            self.assertFalse(profile_marker.exists())

    def test_profile_refresh_detects_concurrent_approval_change(self):
        owner = self.project.parent / 'owner'
        owner.mkdir(exist_ok=True)
        with patch('scripts.learning.Path.home', return_value=owner):
            output = StringIO()
            with redirect_stdout(output):
                learning.main(['enable', str(self.project)])
            self.command('enable')
            root = self.project.resolve()
            shared_marker = learning.learning_state(root) / 'enabled'
            profile_marker = learning.learning_state(root, self.home) / 'enabled'
            shared_before = shared_marker.read_bytes()
            profile_before = profile_marker.read_bytes()
            original = learning.write_enrollment

            def race(changes, verify):
                profile_marker.write_text('{"config_sha256":"' + 'a' * 64 + '","auto_import":false}')
                return original(changes, verify)

            with patch('scripts.learning.write_enrollment', side_effect=race):
                errors = StringIO()
                with redirect_stdout(StringIO()), patch('sys.stderr', errors):
                    result = learning.main(['--hermes-home', str(self.home), 'enable', str(root),
                                            '--refresh-profile'])
                self.assertEqual(result, 1)
                self.assertIn('approval changed during Hermes profile refresh', errors.getvalue())
            self.assertEqual(shared_marker.read_bytes(), shared_before)
            self.assertNotEqual(profile_marker.read_bytes(), profile_before)

    def test_profile_refresh_rolls_back_shared_approval_when_profile_write_fails(self):
        owner = self.project.parent / 'owner'
        with patch('scripts.learning.Path.home', return_value=owner):
            output = StringIO()
            with redirect_stdout(output):
                learning.main(['enable', str(self.project)])
            self.command('enable')
            root = self.project.resolve()
            shared_marker = learning.learning_state(root) / 'enabled'
            profile_marker = learning.learning_state(root, self.home) / 'enabled'
            shared_before = shared_marker.read_bytes()
            profile_before = profile_marker.read_bytes()
            changed = json.loads((self.project / learning.CONFIG).read_text())
            changed['sources'] = ['sessions', 'evals']
            write_json(self.project / learning.CONFIG, changed)
            original_replace = Path.replace
            replace_count = 0

            def fail_profile_write(path, target):
                nonlocal replace_count
                replace_count += 1
                if replace_count == 2:
                    raise OSError('simulated profile-marker write failure')
                return original_replace(path, target)

            errors = StringIO()
            with patch.object(Path, 'replace', fail_profile_write), redirect_stdout(StringIO()), \
                    patch('sys.stderr', errors):
                result = learning.main(['--hermes-home', str(self.home), 'enable', str(root),
                                        '--refresh-profile'])
            self.assertEqual(result, 1)
            self.assertIn('simulated profile-marker write failure', errors.getvalue())
            self.assertEqual(shared_marker.read_bytes(), shared_before)
            self.assertEqual(profile_marker.read_bytes(), profile_before)

    def test_completed_native_tool_ids_export_completion_separately_from_outcome(self):
        self.command('enable')
        original = hermes_learning.run_learning
        payloads = []

        def capture(home, verb, *args, payload=None, **kwargs):
            if verb == 'observe':
                payloads.append(payload)
                return {'inserted': True}
            return original(home, verb, *args, payload=payload, **kwargs)

        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture):
            self.start('native-tools')
            self.emit('post_tool_call', 'native-tools', tool_name='future_tool', status='future-outcome',
                      tool_call_id='stable-native-id')
            self.emit('post_tool_call', 'native-tools', tool_name='missing_id', status='ok')
            self.finish('native-tools')

        assistant = next(payload for payload in payloads if payload['role'] == 'assistant')
        by_tool = {event['tool']: event for event in assistant['tool_events']}
        self.assertEqual(('unknown', True), (by_tool['future_tool']['status'], by_tool['future_tool']['completed']))
        self.assertEqual(('unknown', False), (by_tool['missing_id']['status'], by_tool['missing_id']['completed']))

    def test_journal_child_can_use_bundled_yaml_without_managed_dependencies(self):
        bare = self.home.with_name('bare-python')
        # Match python -m venv on POSIX. A copied macOS executable may look
        # for libpython beside the copy instead of the original interpreter.
        EnvBuilder(with_pip=False, symlinks=True).create(bare)
        subprocess.run([str(bare / 'bin/python'), '-I', '-c',
                        'import importlib.util; assert importlib.util.find_spec("yaml") is None'],
                       check=True, timeout=10)
        inherited = os.pathsep.join((str(self.project / 'extra-packages'), ''))
        with (patch('plugins.skillcraft.src.hermes.hermes_learning.sys.executable', str(bare / 'bin/python')),
              patch.dict(os.environ, {'PYTHONPATH': inherited, 'PYTHONHOME': str(self.project)}),
              patch.object(hermes_learning.subprocess, 'run', wraps=subprocess.run) as launch):
            self.command('enable')
            self.assertEqual(self.command('status')['messages'], 0)
        self.assertEqual(2, launch.call_count)
        for call in launch.call_args_list:
            environment = call.kwargs['env']
            self.assertEqual(environment['PYTHONPATH'], str(hermes_learning.SCRIPT.parent.parent))
            self.assertEqual(environment['PYTHONSAFEPATH'], '1')
            self.assertNotIn('PYTHONHOME', call.kwargs['env'])
        # Exercise the profile parsing used by a real runner subprocess.
        (self.home / 'config.yaml').write_text('agent:\n  reasoning_effort: low\n')
        result = subprocess.run([str(bare / 'bin/python'), '-B', '-c',
                                 'import json; import scripts.hermes_runner as runner; '
                                 'print(json.dumps([runner.__file__, runner.trigger_profile_settings()]))'],
                                cwd=self.project, env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        source, settings = json.loads(result.stdout)
        self.assertEqual(Path(source), hermes_learning.SCRIPT.parent / 'hermes_runner.py')
        self.assertEqual(settings, {'catalog': {}, 'model': {'reasoning_effort': 'low'}})

    def test_hermes_normalized_skill_read_preserves_raw_version(self):
        self.markdown.write_bytes(b'\xef\xbb\xbf' + self.content.replace('\n', '\r\n').encode())
        self.command('enable')
        self.start('one')
        self.view('one')
        self.finish('one')
        self.start('two', 'Подтверждаю: всё правильно.')
        self.assertEqual(self.command('status')['evidence'], {})
        self.finish('two')
        cfg = learning.config_for(self.project, hermes_home=self.home)
        with learning.connection(cfg) as db:
            row = db.execute('SELECT kind,version FROM evidence').fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(tuple(row), ('success', tree_hash(self.source)))

    def test_wrong_path_reference_partial_or_changed_version_is_unbound(self):
        self.command('enable')
        other = self.project / 'other/demo'
        other.mkdir(parents=True)
        (other / 'SKILL.md').write_text(self.content)
        for turn, options in {
            'other': {'source': other},
            'reference': {'file_path': 'references/note.md'},
            'partial': {'content': self.content[:25]},
            'changed': {},
        }.items():
            self.start(turn)
            self.view(turn, **options)
            if turn == 'changed':
                (self.source / 'instructions.txt').write_text('New version.')
            self.finish(turn)
            self.start(turn + '-feedback', 'Подтверждаю: всё правильно.')
            self.finish(turn + '-feedback')
        self.assertEqual(self.command('status')['evidence'], {})

    def test_interruption_and_delayed_events_do_not_reuse_an_older_answer(self):
        self.command('enable')
        self.start('finished')
        self.view('finished')
        self.finish('finished')
        self.start('interrupted')
        self.view('interrupted')
        self.start('next', 'Подтверждаю: всё правильно.')
        self.start('finished')
        self.finish('interrupted')
        self.finish('next')
        status = self.command('status')
        self.assertEqual(status['messages'], 5)
        self.assertEqual(status['evidence'], {})

    def test_many_hermes_observations_only_use_the_profile_journal(self):
        self.command('enable')
        cfg = learning.config_for(self.project, hermes_home=self.home)
        self.start('0')
        self.view('0')
        reply = self.finish('0')
        for i in range(1, 10):
            self.feedback(str(i), reply)
            self.view(str(i))
            reply = self.finish(str(i))
        status = self.command('status')
        self.assertEqual(status['messages'], 20)
        self.assertEqual(status['evidence'], {'success': 9})
        self.assertEqual(status['checkpoints'], {})
        self.assertEqual(status['revisions'], [])
        self.assertFalse((cfg['state'] / 'worker.lock').exists())
        other = learning.config_for(self.project, enrolling=True)
        self.assertFalse(other['state'].exists())

    def test_restart_recovers_verified_reply_across_project_subdirectories(self):
        self.command('enable')
        self.start('one')
        self.view('one')
        reply = self.finish('one')
        self.hooks['pre_llm_call'].__self__.sessions.clear()
        self.context.session_cwd.return_value = str(self.source.parent)
        self.feedback('two', reply)
        self.feedback('two', reply)
        self.assertEqual(self.command('status')['evidence'], {})
        self.finish('two')
        self.assertEqual(self.command('status')['evidence'], {'success': 1})

    def test_restart_cannot_skip_interrupted_turn_or_guess_missing_native_id(self):
        self.command('enable')
        self.start('one')
        self.view('one')
        reply = self.finish('one')
        self.hooks['pre_llm_call'].__self__.sessions.clear()
        self.feedback('two', {'role': 'assistant', 'content': reply['content']})
        self.hooks['pre_llm_call'].__self__.sessions.clear()
        self.feedback('three', reply)
        self.assertEqual(self.command('status')['evidence'], {})

    def test_hooks_sync_only_completed_turns_and_count_each_model_step_once(self):
        owner = self.home.with_name('skillcraft-owner')
        with patch.dict(os.environ, HOME=str(owner)), redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
            self.command('enable', '--auto-import')
            # Inspect the queued checkpoint before a detached worker can consume
            # it or reopen the temporary journal during fixture teardown.
            target = learning.config_for(self.project)
            lock = self.enterContext(learning.private_worker_file(target['state'] / 'worker.lock'))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.start('first')
            self.view('first')
            for step in range(1, 15):
                self.emit('post_api_request', 'first', api_call_count=step)
                self.emit('post_api_request', 'first', api_call_count=step)
            reply = self.finish('first')

            self.feedback('interrupted', reply)
            self.emit('post_api_request', 'interrupted', api_call_count=1)
            with learning.connection(target) as db:
                self.assertEqual(db.execute('SELECT SUM(steps) FROM model_steps').fetchone()[0], 14)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0], 0)

            self.start('new-task')
            self.finish('interrupted')
            self.view('new-task')
            reply = self.finish('new-task')
            self.feedback('review', reply)
            self.emit('post_api_request', 'review', api_call_count=1)
            self.finish('review')
            self.finish('review')
            with learning.connection(target) as db:
                self.assertEqual(db.execute('SELECT SUM(steps) FROM model_steps').fetchone()[0], 15)
                self.assertEqual([r[0] for r in db.execute('SELECT kind FROM evidence')], ['success'])
                self.assertIn('model-steps:15', [r[0] for r in db.execute('SELECT witness FROM checkpoints')])

    def test_outcome_delivery_recovers_from_profile_journal_after_adapter_restart(self):
        policy = automatic_policy('project', 'hermes', 'openai-codex:gpt-6-luna')
        policy['automation'].update(auto_apply=False, ab_before_apply=False,
                                    permissions={'capture': True, 'background': False})
        write_json(self.project / learning.CONFIG, policy)
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.command('enable', '--auto-import')
        profile = learning.config_for(self.project, hermes_home=self.home)
        target = learning.config_for(self.project)
        original = hermes_learning.run_learning
        deliveries = []
        fail_delivery = True

        def capture(home, verb, *args, **kwargs):
            if verb == 'sync-hermes':
                deliveries.append(args[1])
                if fail_delivery:
                    raise OSError('Synthetic delivery failure')
            return original(home, verb, *args, **kwargs)

        with patch.object(hermes_learning, 'run_learning', side_effect=capture):
            self.start('outcome')
            (self.source / 'notes.md').write_text('Version at read time.')
            version = tree_hash(self.source)
            self.emit('post_tool_call', 'outcome', tool_name='skill_view', tool_call_id='read-version',
                      status='ok', args={'name': 'demo'},
                      result=json.dumps({'name': 'demo', 'success': True, 'skill_dir': str(self.source),
                                         'content': self.content}))
            (self.source / 'notes.md').write_text('Version at completion time.')
            for index in range(129):
                self.emit('post_tool_call', 'outcome', tool_name='read', tool_call_id=f'read-{index}',
                          status='error' if index == 128 else 'ok', result='private-result')
            self.emit('post_api_request', 'outcome', api_call_count=1, api_request_id='native-request',
                      usage={'input_tokens': 11, 'output_tokens': 3})
            with self.assertLogs(hermes_learning.LOG, level='WARNING'):
                self.finish('outcome')
            fail_delivery = False
            with patch.object(hermes_learning, '_trusted_owner_plugin', return_value=False):
                restarted = Learning(self.context, lambda: self.home)
            self.assertFalse(restarted.sessions)
            restarted.start(session_id='other', turn_id='other-turn', user_message='Other.')
            self.assertEqual(deliveries, ['same-session'])
            restarted.start(session_id='same-session', turn_id='next-turn', user_message='Next.')
            restarted.start(session_id='same-session', turn_id='another-turn', user_message='Again.')
        self.assertEqual(deliveries, ['same-session', 'same-session'])
        for config in (profile, target):
            with learning.connection(config) as db:
                reads = db.execute('SELECT version FROM outcome_reads').fetchall()
                actions = db.execute("SELECT status FROM outcome_events WHERE kind='action'").fetchall()
                attempt = db.execute('SELECT input_tokens,output_tokens,state FROM outcome_attempts').fetchall()
                self.assertEqual([row[0] for row in reads], [version])
                self.assertEqual(len(actions), 130)
                self.assertEqual([row[0] for row in actions].count('error'), 1)
                self.assertEqual([tuple(row) for row in attempt], [(11, 3, 'completed'), (None, None, 'abandoned')]
                                 if config == profile else [(11, 3, 'completed')])

    def test_tool_outcomes_are_minimal_deduplicated_and_attached_to_completed_turn(self):
        self.command('enable')
        self.start('tools')
        hook = self.hooks['post_tool_call']
        hook(session_id='same-session', turn_id='tools', tool_name='shell', status='ok',
             tool_call_id='call-1', args={'command': 'private command'}, result='private output')
        hook(session_id='same-session', turn_id='tools', tool_name='shell', status='ok',
             tool_call_id='call-1', args={'command': 'private command'}, result='private output')
        hook(session_id='same-session', turn_id='tools', tool_name='read', status='error',
             tool_call_id='call-2', args={'path': '/private/path'}, result='private error')
        hook(session_id='same-session', turn_id='tools', tool_name='shell', status='ok',
             args={'command': 'no native id'}, result='private output')
        captured = []
        original = hermes_learning.run_learning

        def capture_payload(home, verb, *args, **kwargs):
            if verb == 'observe':
                captured.append(kwargs['payload'])
                return {'inserted': True}
            return original(home, verb, *args, **kwargs)

        with patch('plugins.skillcraft.src.hermes.hermes_learning.run_learning', side_effect=capture_payload):
            self.finish('tools')
        self.assertEqual(captured[-1]['tool_events'], [
            {'id': 'call-1', 'tool': 'shell', 'status': 'ok', 'completed': True, 'origin': 'native'},
            {'id': 'call-2', 'tool': 'read', 'status': 'error', 'completed': True, 'origin': 'native'},
            {'id': 'unknown:shell', 'tool': 'shell', 'status': 'unknown', 'completed': False, 'origin': 'native'},
        ])
        self.assertTrue(all(set(event) == {'id', 'tool', 'status', 'completed', 'origin'}
                            for event in captured[-1]['tool_events']))
