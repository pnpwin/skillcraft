from contextlib import closing
import fcntl
import importlib.util
import io
import json
import os
import shutil
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import isolated_home


CAPTURE = Path(__file__).parents[1] / 'plugins/skillcraft/hooks/learning_capture.py'
IMPLEMENTATION = CAPTURE.parents[1] / 'src/codex/learning_capture.py'
SPEC = importlib.util.spec_from_file_location('skillcraft_learning_capture', IMPLEMENTATION)
capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture)


class LearningCaptureTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_home())

    def test_repeated_disposable_learning_keeps_the_callers_journal_and_registration(self):
        from scripts import learning, learning_scheduler_registry

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = root / 'project'
        project.mkdir()
        owner = root / 'caller'
        owner.mkdir()
        self.enterContext(mock.patch.dict(os.environ, HOME=str(owner), CODEX_HOME=str(owner / '.codex')))

        def capture(turn):
            learning.native_inventory(project, 'codex', 'test-model')
            self.assertTrue(learning.observe(project, 'codex', 'session', turn, 'user', 'Fixture', []))
            self.assertTrue((learning_scheduler_registry.directory() / 'registry.json').is_file())
            return learning.learning_state(project) / 'journal.sqlite'

        def snapshot():
            return {p: p.read_bytes() for p in owner.rglob('*') if p.is_file()}

        self.assertTrue(capture('original').is_file())
        original = snapshot()
        self.enterContext(mock.patch.dict(os.environ, SKILLCRAFT_LEARNING_INTERNAL='1'))
        for _ in range(2):
            with isolated_home() as home:
                self.assertNotIn('CODEX_HOME', os.environ)
                journal = capture('disposable')
                self.assertTrue(journal.is_relative_to(home))
                with closing(sqlite3.connect(journal)) as db:
                    self.assertEqual(db.execute('SELECT turn FROM messages').fetchall(), [('disposable',)])
            self.assertFalse(home.exists())
            self.assertEqual(Path.home(), owner)
            self.assertEqual(os.environ['CODEX_HOME'], str(owner / '.codex'))
            self.assertEqual(os.environ['SKILLCRAFT_LEARNING_INTERNAL'], '1')
            self.assertEqual(snapshot(), original)

    def test_only_installed_root_session_start_dispatches_scheduler_check(self):
        root = CAPTURE.parents[1].resolve()
        event = {'cwd': '/fixture/project', 'session_id': 's', 'hook_event_name': 'SessionStart'}
        with mock.patch.dict(os.environ, {'HOME': str(Path.home()), 'PLUGIN_ROOT': str(root)}, clear=True), \
                mock.patch.object(capture, 'installed_user_plugin', return_value=True) as installed, \
                mock.patch.object(capture, 'start_scheduler_lifecycle') as start:
            for source in ('startup', 'resume'):
                self.assertEqual(self.invoke({**event, 'source': source, 'prompt': 'private'}), 0)
            expected = root / 'skills/skillcraft/scripts/learning_agent_lifecycle.py'
            self.assertEqual(start.call_args_list, [mock.call(expected), mock.call(expected)])
            start.reset_mock()
            for extra in ({}, {'source': 'clear'}, {'source': 'compact'},
                          {'source': 'startup', 'agent_id': 'child'}):
                self.assertEqual(self.invoke({**event, **extra}), 0)
            with mock.patch.dict(os.environ, {'SKILLCRAFT_LEARNING_INTERNAL': '1'}):
                self.assertEqual(self.invoke({**event, 'source': 'startup'}), 0)
            installed.return_value = False
            self.assertEqual(self.invoke({**event, 'source': 'startup'}), 0)
            start.assert_not_called()

    def test_scheduler_dispatch_has_no_terminal_or_project_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'learning_agent_lifecycle.py'
            script.touch()
            python = root / '.local/share/skillcraft/venv/bin/python'
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            clean_env = {'HOME': directory, 'CODEX_HOME': str(root / '.codex')}
            with mock.patch.dict(os.environ, {**clean_env, 'PYTHONPATH': '/fixture/project',
                                              'PRIVATE_TEST_TOKEN': 'fixture'}, clear=True), \
                    mock.patch.object(capture.sys, 'platform', 'darwin'), \
                    mock.patch('pwd.getpwuid', return_value=mock.Mock(pw_dir=directory)), \
                    mock.patch.object(capture.subprocess, 'Popen', side_effect=OSError) as launch:
                capture.start_scheduler_lifecycle(script)
            launch.assert_called_once_with(
                [str(python), '-I', '-S', '-B', str(script), 'codex'], cwd='/',
                env={**clean_env, 'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin'},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

    def test_hook_preserves_setup_diagnostics_without_launching_an_unsupported_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            event = {'cwd': str(root), 'session_id': 's', 'turn_id': 't',
                     'hook_event_name': 'UserPromptSubmit', 'prompt': 'private input'}
            base = {'HOME': str(root), 'PLUGIN_ROOT': str(CAPTURE.parents[1]),
                    'PLUGIN_DATA': str(root / 'data')}
            for name, request, extra, reason in (
                ('invalid event', {}, {}, 'invalid_payload'),
                ('missing environment', event, {'SKILLCRAFT_VENV': str(root / 'missing')}, 'python_unavailable'),
                ('old launcher', event, {}, 'python_3_14_required'),
            ):
                with self.subTest(name=name), \
                        mock.patch.dict(os.environ, {**base, **extra}, clear=True), \
                        mock.patch.object(capture.sys, 'version_info', (3, 9, 6)), \
                        mock.patch.object(capture.sys, 'stdout', io.StringIO()), \
                        mock.patch.object(capture, 'installed_user_plugin', return_value=True), \
                        mock.patch.object(capture, 'diagnostic') as diagnostic, \
                        mock.patch.object(capture.subprocess, 'run') as run:
                    self.assertEqual(self.invoke(request), 0)
                    self.assertEqual([call.args[2] for call in diagnostic.call_args_list], [reason])
                    run.assert_not_called()

    def test_old_hook_launcher_uses_installed_user_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            python = root / '.local/share/skillcraft/venv/bin/python'
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            with mock.patch.dict(os.environ, {'HOME': str(root)}, clear=True), \
                    mock.patch.object(capture.sys, 'version_info', (3, 9, 6)):
                self.assertEqual(capture.python_executable(root / 'plugin'), str(python))

    def test_old_python_diagnostic_reaches_only_the_affected_project(self):
        from scripts.learning_desktop import diagnostics

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            env = {'HOME': str(root), 'PLUGIN_ROOT': str(CAPTURE.parents[1]),
                   'PLUGIN_DATA': str(root / 'data')}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(capture.sys, 'version_info', (3, 9, 6)), \
                    mock.patch.object(capture, 'installed_user_plugin', return_value=True):
                self.invoke({'cwd': str(root), 'session_id': 's', 'hook_event_name': 'SessionStart'})
                self.assertEqual([row['reason'] for row in diagnostics(root)], ['python_3_14_required'])
                capture.diagnostic(root, 'prompt', 'python_3_11_required')
                self.assertIn('python_3_11_required', [row['reason'] for row in diagnostics(root)])
                self.assertEqual(diagnostics(root / 'another-project'), [])

    def test_native_inventory_passes_the_active_codex_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for variables, profile in (({}, root / '.codex'),
                                       ({'CODEX_HOME': str(root / 'custom')}, root / 'custom')):
                with mock.patch.dict(capture.os.environ, variables, clear=True), \
                        mock.patch.object(capture.Path, 'home', return_value=root), \
                        mock.patch.object(capture.subprocess, 'run', return_value=mock.Mock(stdout='{}')) as run:
                    capture.inventory('python', 'learning.py', str(root), activate=True, model='test-model')
                self.assertEqual(run.call_args.args[0][-4:], ['--codex-home', str(profile), '--model', 'test-model'])

    def test_hook_command_loads_relocated_implementation(self):
        hooks = json.loads((CAPTURE.parent / 'hooks.json').read_text())['hooks']
        command = hooks['UserPromptSubmit'][0]['hooks'][0]['command']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'plugin with spaces'
            project = Path(directory) / 'project'
            project.mkdir()
            (project / '.skillcraft').mkdir()
            (project / '.skillcraft/learning.json').write_text(json.dumps({
                'schema_version': 1, 'enabled': True, 'sources': ['sessions'],
            }))
            scripts = CAPTURE.parents[1] / 'skills/skillcraft/scripts'
            for source in (CAPTURE, IMPLEMENTATION, CAPTURE.parents[1] / '.env',
                           scripts / '__init__.py', scripts / 'python_runtime.py'):
                target = root / source.relative_to(CAPTURE.parents[1])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            script = root / 'skills/skillcraft/scripts/learning.py'
            script.write_text("import json, sys\n"
                              "if sys.argv[1] == 'inventory': print('[]')\n"
                              "else: json.load(sys.stdin)\n")
            event = {'cwd': str(project), 'session_id': 's', 'turn_id': 't',
                     'hook_event_name': 'UserPromptSubmit', 'prompt': 'hello'}
            for configured_root in (False, True):
                data = Path(directory) / f'data-{configured_root}'
                env = os.environ.copy()
                env.pop('SKILLCRAFT_VENV', None)
                env.pop('SKILLCRAFT_LEARNING_INTERNAL', None)
                env['PLUGIN_DATA'] = str(data)
                # The loader expands PLUGIN_ROOT in the command. To exercise
                # fallback root discovery, invoke the same entrypoint directly.
                if configured_root:
                    env['PLUGIN_ROOT'] = str(root)
                    args = command
                else:
                    env.pop('PLUGIN_ROOT', None)
                    args = ['python3', str(root / 'hooks/learning_capture.py')]
                result = subprocess.run(args, shell=configured_root, cwd=project, env=env,
                                        input=json.dumps(event), text=True, capture_output=True,
                                        timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                state_files = list((data / 'learning-capture').glob('*.json'))
                self.assertEqual(len(state_files), 1, result.stderr)
                self.assertEqual(json.loads(state_files[0].read_text())['pending_turn'], 't')

    def invoke(self, event):
        with mock.patch.object(capture.sys, 'stdin', io.StringIO(json.dumps(event))):
            return capture.main()

    def test_installed_hooks_collect_a_turn_without_python_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory).resolve()
            home = fixture / 'home'
            profile = home / '.codex'
            project = home / 'project'
            project.mkdir(parents=True)
            (project / 'AGENTS.md').touch()
            plugin = profile / 'plugins/cache/pnpwin/skillcraft/0.1.0'
            shutil.copytree(CAPTURE.parents[1], plugin, ignore=shutil.ignore_patterns(
                '.venv', 'node_modules', '__pycache__',
            ))
            python_env = fixture / 'python'
            subprocess.run([sys.executable, '-I', '-m', 'venv', '--without-pip', str(python_env)],
                           check=True, timeout=30)
            python = python_env / 'bin/python'
            subprocess.run([str(python), '-I', '-c', 'import importlib.util; assert importlib.util.find_spec("yaml") is None'],
                           check=True, timeout=10)
            env = {
                'HOME': str(home), 'PATH': os.defpath, 'CODEX_HOME': str(profile),
                'PLUGIN_DATA': str(profile / 'plugins/data/skillcraft'),
            }
            event = {'cwd': str(project), 'session_id': 'session', 'turn_id': 'turn'}
            def invoke_installed(callback):
                subprocess.run([str(python), str(plugin / 'hooks/learning_capture.py')],
                               cwd=project, env=env, input=json.dumps(callback), text=True,
                               check=True, capture_output=True, timeout=10)

            invoke_installed({**event, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'Fixture question'})
            state = home / '.local/share/skillcraft/learning'
            enrolled = [json.loads(marker.read_text())['root'] for marker in state.glob('*/defaults-v1.json')]
            self.assertCountEqual(enrolled, [str(project), str(home)])
            journal, = state.glob('*/journal.sqlite')
            # This test checks capture. Keep a scheduled worker out of the
            # disposable journal so cleanup cannot race a detached process.
            with (journal.parent / 'worker.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                invoke_installed({**event, 'hook_event_name': 'Stop', 'last_assistant_message': 'Fixture answer'})
            with closing(sqlite3.connect(journal)) as database:
                rows = database.execute('SELECT turn, role FROM messages ORDER BY seq').fetchall()
            self.assertEqual(rows, [('turn', 'user'), ('turn', 'assistant')])
            self.assertFalse((project / '.skillcraft/learning.json').exists())

    def test_installed_default_capture_keeps_the_native_scope_across_the_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / 'project'
            alternate = root / 'alternate'
            project.mkdir()
            alternate.mkdir()
            rollout = root / 'rollout.jsonl'
            events = [
                {'type': 'session_meta', 'payload': {'id': 'session'}},
                {'type': 'turn_context', 'payload': {'turn_id': 'older', 'model': 'older-model'}},
                {'type': 'turn_context', 'payload': {'turn_id': 't', 'model': 'native-model'}},
            ]
            rollout.write_text(''.join(json.dumps(event) + '\n' for event in events))
            base = {'cwd': str(project), 'session_id': 'session', 'turn_id': 't', 'transcript_path': str(rollout)}
            with mock.patch.dict(capture.os.environ, {'PLUGIN_DATA': str(root / 'state')}), \
                    mock.patch.object(capture, 'installed_user_plugin', return_value=True), \
                    mock.patch.object(capture, 'inventory', return_value={
                        'root': str(project), 'versions': [], 'automation': True}) as inventory, \
                    mock.patch.object(capture, 'observe', return_value=True) as observe:
                self.invoke({**base, 'hook_event_name': 'Stop', 'last_assistant_message': 'old'})
                inventory.assert_not_called()
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'test'})
                self.invoke({**base, 'cwd': str(alternate), 'hook_event_name': 'Stop', 'last_assistant_message': 'ok'})
            self.assertEqual([call.args[2] for call in inventory.call_args_list], [str(project)] * 2)
            self.assertEqual([call.kwargs['model'] for call in inventory.call_args_list], ['native-model'] * 2)
            self.assertEqual([call.args[2]['scope_root'] for call in observe.call_args_list], [str(project)] * 2)

    def test_pending_turn_suppresses_old_confirmation_target_and_late_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'project'
            project.mkdir()
            data = Path(directory) / 'data'
            env = {
                'PLUGIN_ROOT': str(CAPTURE.parents[1]),
                'PLUGIN_DATA': str(data),
            }
            base = {'cwd': str(project), 'session_id': 'session', 'prompt': 'hello'}
            rollout = project / 'rollout.jsonl'
            rollout.write_text('')
            with mock.patch.dict(capture.os.environ, env, clear=False), \
                    mock.patch.object(capture, 'enabled', return_value=True), \
                    mock.patch.object(capture, 'inventory', return_value=[]), \
                    mock.patch.object(capture, 'observe', return_value=True) as observe, \
                    mock.patch.object(capture, 'confirmed_reads', return_value=[]):
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'A'})
                self.invoke({**base, 'hook_event_name': 'PostModelRequest', 'turn_id': 'A',
                             'kind': 'sampling', 'request_id': 'req-1', 'attempt_number': 1,
                             'status': 'failed'})
                self.invoke({**base, 'hook_event_name': 'PostModelRequest', 'turn_id': 'A',
                             'kind': 'sampling', 'request_id': 'req-1', 'attempt_number': 2,
                             'status': 'completed'})
                self.invoke({**base, 'hook_event_name': 'PostModelRequest', 'turn_id': 'A',
                             'kind': 'sampling', 'request_id': 'req-2', 'attempt_number': 1,
                             'status': 'completed'})
                self.invoke({**base, 'hook_event_name': 'PostModelRequest', 'turn_id': 'A',
                             'kind': 'sampling', 'request_id': 'subagent', 'status': 'completed',
                             'agent_id': 'child', 'agent_type': 'worker'})
                self.invoke({**base, 'hook_event_name': 'Stop', 'turn_id': 'A', 'transcript_path': str(rollout), 'last_assistant_message': 'answer A'})
                assistant_a = next(call.args[2] for call in observe.call_args_list if call.args[2]['role'] == 'assistant')
                self.assertEqual(assistant_a['model_steps'], 2)
                user_a = next(call.args[2] for call in observe.call_args_list if call.args[2]['role'] == 'user')
                self.assertTrue(user_a['defer_feedback'])
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'B'})
                state_path = next((data / 'learning-capture').glob('*.json'))
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'C'})
                prompt_c = next(call.args[2] for call in observe.call_args_list if call.args[2]['turn'] == 'C')
                self.assertIsNone(prompt_c['target_turn'])
                # A duplicated delayed prompt must not replace B as pending.
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'A'})
                self.invoke({**base, 'hook_event_name': 'Stop', 'turn_id': 'A', 'last_assistant_message': 'late A'})
                self.invoke({**base, 'hook_event_name': 'Stop', 'turn_id': 'B', 'last_assistant_message': 'late B'})
                state = json.loads(state_path.read_text())
                self.assertEqual(state['pending_turn'], 'C')
                self.assertEqual(state['versions'], [])

                self.invoke({**base, 'hook_event_name': 'Stop', 'turn_id': 'C', 'last_assistant_message': 'answer C'})
                self.assertEqual(json.loads(state_path.read_text()), {
                    'last_assistant_turn': 'C', 'prompt_turns': ['A', 'B', 'C'],
                })
                self.invoke({**base, 'hook_event_name': 'Stop', 'turn_id': 'A', 'last_assistant_message': 'duplicate A'})
                self.assertEqual(json.loads(state_path.read_text()), {
                    'last_assistant_turn': 'C', 'prompt_turns': ['A', 'B', 'C'],
                })

    def test_prompt_deduplication_does_not_expire_after_one_hundred_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'project'
            project.mkdir()
            data = Path(directory) / 'data'
            env = {'PLUGIN_ROOT': str(CAPTURE.parents[1]), 'PLUGIN_DATA': str(data)}
            base = {'cwd': str(project), 'session_id': 'session', 'prompt': 'hello'}
            with mock.patch.dict(capture.os.environ, env, clear=False), \
                    mock.patch.object(capture, 'enabled', return_value=True), \
                    mock.patch.object(capture, 'inventory', return_value=[]), \
                    mock.patch.object(capture, 'observe', return_value=True) as observe:
                for index in range(101):
                    self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': f't{index}'})
                calls_before_duplicate = observe.call_count
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 't0'})
                state_path = next((data / 'learning-capture').glob('*.json'))
                state = json.loads(state_path.read_text())
                self.assertEqual(observe.call_count, calls_before_duplicate)
                self.assertEqual(state['pending_turn'], 't100')

    def test_inventory_and_observe_use_a_bounded_subprocess_timeout(self):
        with mock.patch.object(capture.subprocess, 'run', side_effect=subprocess.TimeoutExpired('python', 4)) as run:
            self.assertIsNone(capture.inventory('project', 'learning.py', 'project'))
            self.assertFalse(capture.observe('python', 'learning.py', {'project': 'project'}))
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.kwargs['timeout'] == capture.SUBPROCESS_TIMEOUT_SECONDS for call in run.call_args_list))

    def test_counts_completed_codex_model_items_only_for_the_requested_non_aborted_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'rollout.jsonl'
            def row(payload):
                return {'type': 'event_msg', 'payload': payload}
            rows = [
                row({'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                     'item': {'type': 'AgentMessage', 'id': 'a1', 'content': 'not retained'}}),
                row({'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                     'item': {'type': 'CommandExecution', 'id': 'cmd'}}),
                row({'type': 'item_completed', 'thread_id': 'other', 'turn_id': 't',
                     'item': {'type': 'AgentMessage', 'id': 'other'}}),
                row({'type': 'item_completed', 'thread_id': 's', 'turn_id': 'other',
                     'item': {'type': 'AgentMessage', 'id': 'other-turn'}}),
                row({'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                     'item': {'type': 'AgentMessage', 'id': 'a1', 'content': 'duplicate'}}),
                row({'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                     'item': {'type': 'AgentMessage', 'id': 'a2'}}),
            ]
            transcript.write_text(''.join(json.dumps(item) + '\n' for item in rows))
            self.assertEqual(capture.completed_model_steps(str(transcript), 's', 't'), 1)
            rows.append(row({'type': 'turn_aborted', 'thread_id': 's', 'turn_id': 't'}))
            transcript.write_text(''.join(json.dumps(item) + '\n' for item in rows))
            self.assertIsNone(capture.completed_model_steps(str(transcript), 's', 't'))
            self.assertTrue(capture.aborted_turn(str(transcript), 's', 't'))

    def test_codex_abort_without_thread_id_requires_matching_rollout_and_root_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'rollout.jsonl'
            header = {'type': 'session_meta', 'payload': {'id': 'session'}}
            event = {'type': 'turn_aborted', 'root_turn_id': 'turn', 'turn_id': 'turn', 'reason': 'interrupted'}

            def write(first, payload, *, pad=False):
                with transcript.open('w') as stream:
                    stream.write(json.dumps(first) + '\n')
                    if pad:
                        for _ in range(9):
                            stream.write(json.dumps({'type': 'padding', 'data': 'x' * 1024**2}) + '\n')
                    stream.write(json.dumps({'type': 'event_msg', 'payload': payload}) + '\n')

            write(header, event, pad=True)
            self.assertTrue(capture.aborted_turn(str(transcript), 'session', 'turn'))
            for first, override in (
                ({'type': 'session_meta', 'payload': {'id': 'other'}}, {}),
                ({'type': 'event_msg', 'payload': {'id': 'session'}}, {}),
                (header, {'root_turn_id': 'other'}),
                (header, {'thread_id': 'other'}),
                (header, {'turn_id': 'other'}),
            ):
                with self.subTest(first=first, override=override):
                    write(first, {**event, **override})
                    self.assertFalse(capture.aborted_turn(str(transcript), 'session', 'turn'))

    def test_codex_tool_events_are_turn_scoped_minimal_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'rollout.jsonl'
            rows = [
                {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                 'item': {'type': 'CommandExecution', 'id': 'cmd-1', 'status': 'completed', 'exit_code': 0,
                          'command': ['secret command']}}},
                {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                 'item': {'type': 'CommandExecution', 'id': 'cmd-1', 'status': 'completed', 'exit_code': 0}}},
                {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                 'item': {'type': 'McpToolCall', 'id': 'mcp-1', 'status': 'failed', 'name': 'private/tool'}}},
                {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                 'item': {'type': 'McpToolCall', 'status': 'failed'}}},
                {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 's', 'turn_id': 'other',
                 'item': {'type': 'CommandExecution', 'id': 'other', 'status': 'failed'}}},
            ]
            transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            self.assertEqual(capture.completed_tool_events(str(transcript), 's', 't'), [
                {'id': 'cmd-1', 'tool': 'tool', 'status': 'unknown', 'completed': True, 'countable': False,
                 'native_conflict': True},
                {'id': 'mcp-1', 'tool': 'mcp', 'status': 'error', 'completed': True},
            ])

    def test_codex_projects_explicit_mcp_completion_without_guessing_from_shell_exit(self):
        def item(identity, status, **fields):
            return {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 's',
                    'turn_id': 't', 'item': {'type': 'McpToolCall', 'id': identity,
                                             'status': status, **fields}}}

        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'rollout.jsonl'
            rows = [
                item('ok', 'completed', result={'content': []}),
                item('tool-error', 'completed', result={'content': [], 'isError': True}),
                item('incomplete', 'completed'),
                item('empty', 'completed', result={}),
                item('wrong-error-type', 'completed', result={'content': [], 'isError': 'true'}),
                item('contradictory', 'completed', result={'content': []}, error={'message': 'failed'}),
            ]
            transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            observed = capture.completed_tool_events(str(transcript), 's', 't')
            self.assertEqual(['ok', 'error', 'unknown', 'unknown', 'unknown', 'unknown'],
                             [event['status'] for event in observed])

    def test_codex_native_command_requires_trustworthy_non_overlapping_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'rollout.jsonl'
            def command(identity, start, duration, output='x'):
                end = start + duration
                timestamp = __import__('datetime').datetime.fromtimestamp(end / 1_000_000_000,
                                                                          tz=__import__('datetime').timezone.utc)
                return {'type': 'event_msg', 'timestamp': timestamp.isoformat().replace('+00:00', 'Z'),
                        'payload': {'type': 'item_completed', 'thread_id': 's', 'turn_id': 't',
                         'started_at_ms': start // 1_000_000,
                         'item': {'type': 'CommandExecution', 'id': identity, 'status': 'completed',
                          'command': ['/bin/zsh', '-lc', 'echo secret'], 'aggregated_output': output,
                          'exit_code': 0, 'cwd': 'file:///tmp/project',
                          'duration': {'secs': duration // 1_000_000_000,
                                       'nanos': duration % 1_000_000_000}}}}
            rows = [command('first', 1_797_000_000_000_000_000, 1_000_000_000, 'a' * 600),
                    command('second', 1_797_000_001_000_000_000, 1_000_000_000, 'done')]
            transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            events = capture.completed_tool_events(str(transcript), 's', 't')
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]['native_command'], {
                'command': ['/bin/zsh', '-lc', 'echo secret'], 'output': 'a' * 512,
                'exit_code': 0, 'start': 1_797_000_000_000_000_000,
                'end': 1_797_000_001_000_000_000, 'cwd': '/tmp/project',
                'cwd_explicit': True,
            })
            self.assertLessEqual(events[0]['native_command']['end'], events[1]['native_command']['start'])

            for size, truncated in [(554, False), (8192, False), (8193, True)]:
                probe = command('probe', 1_797_000_000_000_000_000, 1_000_000_000, 'a' * size)
                item = probe['payload']['item']
                item['command'][2] = 'python3 -I -B learning.py verify-artifact'
                evidence = capture.native_command_evidence(probe, probe['payload'], item)
                self.assertEqual(evidence['output'], 'a' * min(size, 8192))
                self.assertIs(evidence['output_truncated'], truncated)

            def other(kind):
                return {'type': 'event_msg', 'payload': {'type': 'item_completed',
                        'thread_id': 's', 'turn_id': 't', 'item': {'type': kind, 'id': 'other'}}}

            transcript.write_text(''.join(json.dumps(row) + '\n' for row in [*rows, other('AgentMessage')]))
            self.assertEqual(capture.completed_tool_events(str(transcript), 's', 't'), events)
            for unsafe in (
                [command('first', 1_797_000_000_000_000_000, 2_000_000_000),
                 command('second', 1_797_000_001_000_000_000, 1_000_000_000)],
                [{**command('first', 1_797_000_000_000_000_000, 1_000_000_000), 'timestamp': None},
                 command('second', 1_797_000_001_000_000_000, 1_000_000_000)],
                [command('same', 1_797_000_000_000_000_000, 1_000_000_000),
                 command('same', 1_797_000_001_000_000_000, 1_000_000_000)],
                [*rows, other('FileChange')],
                [*rows, other('FutureWriter')],
            ):
                transcript.write_text(''.join(json.dumps(row) + '\n' for row in unsafe))
                self.assertTrue(all('native_command' not in event
                                    for event in capture.completed_tool_events(str(transcript), 's', 't')))

    def test_hook_merge_retains_native_command_only_for_compatible_identity(self):
        native = {'command': ['echo safe'], 'output': 'ok', 'exit_code': 0,
                  'start': 1, 'end': 2, 'cwd': '/tmp'}
        previous = {'id': 'exec-1', 'tool': 'command', 'status': 'unknown',
                    'completed': True, 'native_command': native}
        compatible = {'id': 'exec-1', 'tool': 'Bash', 'status': 'ok', 'completed': True}
        self.assertEqual(capture.merge_tool_event(previous, compatible)['native_command'], native)
        conflict = {'id': 'other', 'tool': 'Bash', 'status': 'ok', 'completed': True}
        self.assertNotIn('native_command', capture.merge_tool_event(previous, conflict))
        conflicting_payload = {**compatible, 'native_command': {**native, 'exit_code': 1}}
        self.assertNotIn('native_command', capture.merge_tool_event(previous, conflicting_payload))

    def test_codex_stop_observation_includes_tool_events(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'project'
            project.mkdir()
            rollout = project / 'rollout.jsonl'
            rollout.write_text(json.dumps({'type': 'event_msg', 'timestamp': '2026-12-09T14:00:01Z',
             'payload': {'type': 'item_completed', 'thread_id': 'session', 'turn_id': 'turn',
                'started_at_ms': 1796824800000,
                'item': {'type': 'CommandExecution', 'id': 'command-1', 'status': 'completed',
                         'command': ['echo transient'], 'aggregated_output': 'bounded result',
                         'exit_code': 0, 'cwd': 'file:///tmp/project',
                         'duration': {'secs': 1, 'nanos': 0}},
            }}) + '\n')
            env = {'PLUGIN_ROOT': str(CAPTURE.parents[1]), 'PLUGIN_DATA': str(Path(directory) / 'data')}
            with mock.patch.dict(capture.os.environ, env, clear=False), \
                    mock.patch.object(capture, 'enabled', return_value=True), \
                    mock.patch.object(capture, 'inventory', return_value=[]), \
                    mock.patch.object(capture, 'observe', return_value=True) as observe:
                base = {'cwd': str(project), 'session_id': 'session'}
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'turn', 'prompt': 'prompt'})
                self.invoke({**base, 'hook_event_name': 'Stop', 'turn_id': 'turn',
                             'transcript_path': str(rollout), 'last_assistant_message': 'answer'})
            assistant = next(call.args[2] for call in observe.call_args_list if call.args[2]['role'] == 'assistant')
            self.assertEqual(assistant['tool_events'], [
            {'id': 'command-1', 'tool': 'command', 'status': 'unknown', 'completed': True, 'origin': 'transcript',
                 'native_command': {'command': ['echo transient'], 'output': 'bounded result',
                                    'exit_code': 0, 'start': 1796824800000000000,
                            'end': 1796824801000000000, 'cwd': '/tmp/project', 'cwd_explicit': True}},
            ])
            state_files = list((Path(directory) / 'data/learning-capture').glob('*.json'))
            self.assertTrue(state_files)
            self.assertTrue(all('echo transient' not in path.read_text()
                                and 'bounded result' not in path.read_text() for path in state_files))

    def test_native_first_turn_reports_creation_on_direct_stop_only(self):
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        profile = Path.home() / '.codex'
        session = '01234567-aaaa-7111-bbbb-012345678901'
        turn = '11234567-aaaa-7111-bbbb-012345678901'
        rollout = profile / 'sessions' / f'rollout-fixture-{session}.jsonl'
        rollout.parent.mkdir(parents=True)
        stamp = '2026-12-09T14:00:01.100Z'
        base = {'cwd': str(project), 'session_id': session, 'turn_id': turn, 'transcript_path': str(rollout)}
        header = {'id': session, 'session_id': session, 'thread_source': 'user', 'cwd': str(project),
                  'timestamp': '2026-12-09T14:00:00.250Z'}
        root = {'turn_id': turn, 'root_turn_id': turn, 'thread_id': session}
        request = {'turn_id': turn, 'content_item_kinds': ['user.text']}
        final = {'turn_id': turn, 'content_item_kinds': ['unknown']}
        entry = 'internal_chat_message_metadata_passthrough'
        rows = [
            ('event_msg', {'type': 'task_started', **root, 'started_at': 1796824801,
                           'turn_attribution': {**root, 'turn_trigger': 'exec'}}),
            ('response_item', {'type': 'message', 'role': 'user',
                               entry: {**request, 'content_item_kinds': ['environments.environment_context']}}),
            ('turn_context', root),
            ('response_item', {'type': 'message', 'role': 'user', entry: request,
                               'content': [{'type': 'input_text', 'text': 'Fixture'}]}),
            ('response_item', {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', entry: final,
                               'content': [{'type': 'output_text', 'text': 'Answer'}]}),
        ]
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(profile)}), \
                mock.patch.object(capture, 'installed_user_plugin', return_value=True), \
                mock.patch.object(capture, 'python_executable', return_value='python'), \
                mock.patch.object(capture, 'inventory', return_value={
                    'root': str(project), 'versions': [], 'automation': True}), \
                mock.patch.object(capture, 'reconcile', return_value={'status': 'reconciled'}), \
                mock.patch.object(capture, 'observe', return_value=True) as observe:
            for name in ('cli', 'desktop', 'fork', 'ongoing', 'earlier', 'bad-date', 'gap', 'wrong-answer',
                         'image', 'file', 'unknown-origin', 'resumed', 'bounded-tail'):
                with self.subTest(name=name), mock.patch.dict(os.environ, {'PLUGIN_DATA': str(project / name)}):
                    meta = {**header, 'source': 'exec', 'originator': 'codex_exec'}
                    native = rows.copy()
                    if name == 'desktop':
                        meta.update(source='vscode', originator='Codex Desktop')
                        native[0] = ('event_msg', {**native[0][1], 'turn_attribution': {
                            **root, 'turn_trigger': 'composer'}})
                    if name == 'fork':
                        meta['forked_from_id'] = 'another-session'
                    if name == 'ongoing':
                        native[0] = ('event_msg', {**native[0][1], 'turn_attribution': {
                            **root, 'turn_trigger': 'goal'}})
                    if name == 'earlier':
                        native.insert(0, ('event_msg', {'type': 'task_started', 'turn_id': 'earlier'}))
                    if name == 'bad-date':
                        meta['timestamp'] = '2026-12-09T14:00:00'
                    if name in ('image', 'file'):
                        native[3] = ('response_item', {**native[3][1], entry: {
                            **request, 'content_item_kinds': ['user.text', f'user.{name}']}})
                    if name == 'unknown-origin':
                        meta.update(source='cli', originator={'opaque': True})
                    if name == 'resumed':
                        native += [('event_msg', {'type': 'task_complete', **root}), ('session_meta', meta)]
                    rollout.write_text(''.join(json.dumps({
                        'ordinal': index + int(name == 'gap' and index > 1),
                        'timestamp': stamp, 'type': kind, 'payload': data,
                    }) + '\n' for index, (kind, data) in enumerate([('session_meta', meta), *native])))
                    self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'Fixture'})
                    limit = 1024 if name == 'bounded-tail' else capture.TRANSCRIPT_BYTES
                    with mock.patch.object(capture, 'TRANSCRIPT_BYTES', limit):
                        self.invoke({**base, 'hook_event_name': 'Stop',
                                     'last_assistant_message': 'Different' if name == 'wrong-answer' else 'Answer'})
                    user, assistant = [call.args[2] for call in observe.call_args_list[-2:]]
                    self.assertEqual((user['role'], assistant['role']), ('user', 'assistant'))
                    self.assertNotIn('fresh_session_ms', user['capture_facts']['journal'])
                    facts = assistant['capture_facts']['journal']
                    if name in ('cli', 'desktop'):
                        self.assertEqual(facts.get('fresh_session_ms'), 1796824800250)
                    else:
                        self.assertNotIn('fresh_session_ms', facts)

    def test_codex_hook_only_or_conflicting_completion_disables_native_evidence(self):
        cases = (
            [{'tool_name': 'apply_patch', 'tool_use_id': 'late', 'tool_response': {}}],
            [{'tool_name': 'Bash', 'tool_use_id': 'command', 'tool_response': {'exit_code': 0}},
             {'tool_name': 'Bash', 'tool_use_id': 'command', 'tool_response': {'exit_code': 1}}],
        )
        for hooks in cases:
            with self.subTest(hooks=hooks), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                tool = {'id': 'command', 'tool': 'command', 'status': 'unknown', 'completed': True,
                        'native_command': {'exit_code': 0}}
                env = {'PLUGIN_ROOT': str(CAPTURE.parents[1]), 'PLUGIN_DATA': str(project / 'data')}
                with mock.patch.dict(capture.os.environ, env, clear=False), \
                        mock.patch.object(capture, 'enabled', return_value=True), \
                        mock.patch.object(capture, 'inventory', return_value=[]), \
                        mock.patch.object(capture, 'completed_tool_events', return_value=[tool]), \
                        mock.patch.object(capture, 'observe', return_value=True) as observe:
                    base = {'cwd': str(project), 'session_id': 's', 'turn_id': 't'}
                    self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'prompt'})
                    for hook in hooks:
                        self.invoke({**base, **hook, 'hook_event_name': 'PostToolUse'})
                    self.invoke({**base, 'hook_event_name': 'Stop', 'last_assistant_message': 'answer'})
                events = observe.call_args.args[2]['tool_events']
                self.assertIn('command', {event['id'] for event in events})
                self.assertTrue(all('native_command' not in event for event in events))

    def test_aborted_codex_stop_does_not_send_an_assistant_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'project'
            project.mkdir()
            rollout = project / 'rollout.jsonl'
            rollout.write_text(''.join(json.dumps({'type': 'event_msg', 'payload': payload}) + '\n' for payload in (
                {'type': 'item_completed', 'thread_id': 'session', 'turn_id': 'turn',
                 'item': {'type': 'AgentMessage', 'id': 'partial'}},
                {'type': 'turn_aborted', 'thread_id': 'session', 'turn_id': 'turn', 'reason': 'interrupted'},
            )))
            env = {'PLUGIN_ROOT': str(CAPTURE.parents[1]), 'PLUGIN_DATA': str(Path(directory) / 'data')}
            base = {'cwd': str(project), 'session_id': 'session'}
            with mock.patch.dict(capture.os.environ, env, clear=False), \
                    mock.patch.object(capture, 'enabled', return_value=True), \
                    mock.patch.object(capture, 'inventory', return_value=[]), \
                    mock.patch.object(capture, 'observe', return_value=True) as observe:
                self.invoke({**base, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 'turn', 'prompt': 'prompt'})
                self.invoke({**base, 'hook_event_name': 'Stop', 'turn_id': 'turn',
                             'transcript_path': str(rollout), 'last_assistant_message': 'partial'})
            payloads = [call.args[2] for call in observe.call_args_list]
            self.assertEqual([payload['role'] for payload in payloads], ['user', 'abandoned'])
            self.assertEqual((payloads[1]['session'], payloads[1]['turn'], payloads[1]['text']),
                             ('session', 'turn', ''))

    def test_next_prompt_retries_a_confirmed_abandonment_before_recording_a_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            rollout = project / 'rollout.jsonl'
            rollout.write_text(json.dumps({'type': 'event_msg', 'payload': {
                'type': 'turn_aborted', 'thread_id': 'session', 'turn_id': 'old',
            }}) + '\n')
            env = {'PLUGIN_ROOT': str(CAPTURE.parents[1]), 'PLUGIN_DATA': str(project / 'data')}
            base = {'cwd': str(project), 'session_id': 'session', 'transcript_path': str(rollout),
                    'hook_event_name': 'UserPromptSubmit', 'prompt': 'Build a report.'}
            with mock.patch.dict(capture.os.environ, env, clear=False), \
                    mock.patch.object(capture, 'enabled', return_value=True), \
                    mock.patch.object(capture, 'inventory', return_value=[]), \
                    mock.patch.object(capture, 'observe', side_effect=[True, False, True, True]) as observe:
                self.invoke({**base, 'turn_id': 'old'})
                self.invoke({**base, 'turn_id': 'next'})
                self.invoke({**base, 'turn_id': 'next'})
            self.assertEqual([(call.args[2]['turn'], call.args[2]['role']) for call in observe.call_args_list],
                             [('old', 'user'), ('old', 'abandoned'), ('old', 'abandoned'), ('next', 'user')])


if __name__ == '__main__':
    unittest.main()
