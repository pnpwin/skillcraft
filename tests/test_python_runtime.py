"""Version selection and model-facing errors at the native entry points."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tests.test_learning_capture import CAPTURE, capture


class PythonRuntimeTests(unittest.TestCase):
    def test_evaluation_commands_stop_before_accepting_arguments(self):
        from scripts.harness import add_harness_arg

        with patch.object(sys, 'version_info', (3, 13, 1)), \
                self.assertRaisesRegex(SystemExit, '3.14.0.*3.13.1'):
            add_harness_arg(None)

    def test_packaged_requirement_is_exact_and_never_loaded_as_code(self):
        from scripts import python_runtime as runtime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / '.env'
            self.assertFalse(runtime.valid_package(root))
            for content in ('3.14.0', '3.11.0', '3.14.0\nEXTRA=private', '3.14.0\r'):
                with self.subTest(content=content):
                    path.write_bytes(f'SKILLCRAFT_MIN_PYTHON={content}\n'.encode())
                    self.assertEqual(runtime.valid_package(root), content == '3.14.0')
            path.rename(root / 'other')
            path.symlink_to(root / 'other')
            self.assertFalse(runtime.valid_package(root))

    def test_release_boundary_and_prerelease_diagnostic(self):
        from scripts import python_runtime as runtime

        for version, accepted in (
            ((3, 11, 18, 'final', 0), False), ((3, 13, 18, 'final', 0), False),
            ((3, 14, 0, 'candidate', 2), False), ((3, 14, 0, 'final', 0), True),
            ((3, 14, 1, 'final', 0), True), ((3, 15, 0, 'final', 0), True),
        ):
            with self.subTest(version=version), patch.object(sys, 'version_info', version):
                if accepted:
                    runtime.require_supported()
                else:
                    with self.assertRaisesRegex(SystemExit, 'Python 3.14.0 or newer'):
                        runtime.require_supported()
        self.assertIn('3.14.0rc2', runtime.requirement((3, 14, 0, 'candidate', 2)))

    def test_scheduler_rejects_an_old_host_before_installation(self):
        from scripts import learning_launchagent as agent

        with patch.object(sys, 'version_info', (3, 13, 1)), patch.object(agent, '_checked_python') as check:
            with self.assertRaisesRegex(ValueError, '3.14.0.*3.13.1'):
                agent._python()
            check.assert_not_called()


class PythonHookTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.home / 'private-project'
        self.project.mkdir()
        self.data = self.home / 'data'
        self.venv = self.home / 'explicit environment'
        self.exe = self.venv / 'bin/python'
        self.exe.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.home), 'PLUGIN_DATA': str(self.data), 'PLUGIN_ROOT': str(CAPTURE.parents[1]),
            'SKILLCRAFT_VENV': str(self.venv), 'SKILLCRAFT_MIN_PYTHON': '3.0.0',
        }, clear=True))
        self.automatic = self.enterContext(patch.object(capture, 'installed_user_plugin', return_value=True))
        self.inventory = self.enterContext(patch.object(capture, 'inventory', return_value=None))
        self.observe = self.enterContext(patch.object(capture, 'observe'))
        self.reconcile = self.enterContext(patch.object(capture, 'reconcile'))
        self.scheduler = self.enterContext(patch.object(capture, 'start_scheduler_lifecycle'))
        self.tools = self.enterContext(patch.object(capture, 'post_tool_use'))
        self.requests = self.enterContext(patch.object(capture, 'completed_model_request'))

    def version(self, reply):
        self.exe.write_text("#!/bin/sh\n[ \"$1 $2 $3 $4\" = '-I -S -B -c' ] || exit 1\n"
                            "if read -r line; then exit 2; fi\n"
                            f"printf '%s\\n' '{reply}'\n")
        self.exe.chmod(0o700)

    def invoke(self, name='UserPromptSubmit', **overrides):
        payload = {'cwd': str(self.project), 'hook_event_name': name, 'session_id': 'private-session',
                   'turn_id': 'turn', 'prompt': 'private prompt', **overrides}
        with redirect_stdout(StringIO()) as output, patch.object(sys, 'stdin', StringIO(json.dumps(payload))):
            self.assertEqual(capture.main(), 0)
        if not output.getvalue():
            return None
        response = json.loads(output.getvalue())
        self.assertEqual(set(response), {'hookSpecificOutput'})
        specific = response['hookSpecificOutput']
        self.assertEqual(set(specific), {'hookEventName', 'additionalContext'})
        self.assertEqual(specific['hookEventName'], 'UserPromptSubmit')
        self.assertNotIn('private', specific['additionalContext'])
        return specific['additionalContext']

    def assert_no_learning(self):
        for action in (self.inventory, self.observe, self.reconcile, self.scheduler, self.tools, self.requests):
            action.assert_not_called()

    def _approve_prompt(self):
        self.inventory.return_value = {'root': str(self.project), 'versions': [], 'automation': True}
        self.observe.return_value = True
        self.assertIsNone(self.invoke())
        state = self.data / 'learning-capture' / (hashlib.sha256(b'private-session').hexdigest() + '.json')
        self.assertEqual(json.loads(state.read_bytes())['pending_turn'], 'turn')
        self.assertNotIn(b'private prompt', state.read_bytes())
        self.assertNotIn(os.fsencode(self.venv), state.read_bytes())
        return state

    def _request(self, **overrides):
        return self.invoke('PostModelRequest', status='completed', kind='sampling', request_id='request',
                           **overrides)

    def _runtime(self, *, shared=True):
        """A consistent layout and isolated probe response on any test host."""
        root = self.home / 'runtime'
        binary = root / 'bin/python3.14'
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o700)
        encodings = root / 'lib/python3.14/encodings'
        encodings.mkdir(parents=True)
        for module in ('__init__', 'aliases', 'utf_8'):
            (encodings / f'{module}.py').touch()
        if shared:
            (root / 'lib/libpython3.14.dylib').touch()

        def direct(args, **kwargs):
            self.assertEqual(args[1:5], ['-I', '-S', '-B', '-c'])
            self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(Path(args[0]).resolve(), binary)
            output = b'3 14 0 final 0\n'
            if len(args) > 6:
                self.assertEqual(args[6:8], [args[0], str(root)])
                output += args[8].encode('ascii') + b'\n'
            return subprocess.CompletedProcess(args, 0, stdout=output)

        self.enterContext(patch.object(subprocess, 'run', side_effect=direct))
        return binary

    def test_local_callbacks_reuse_only_the_accepted_turn_check(self):
        self.exe.symlink_to(self._runtime())
        with patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
            self._approve_prompt()
            self.assertEqual(probe.call_count, 1)
            self._request()
            self.invoke('PostToolUse', tool_name='update_plan', tool_use_id='p')
            self.invoke('PostToolUse', tool_name='Bash', tool_use_id='b', tool_input={'command': 'pwd'})
            self.assertEqual(self.requests.call_count, 1)
            self.assertEqual(self.tools.call_count, 2)
            self.assertEqual(probe.call_count, 1)
            # Older commands can omit the tool input. A checkpoint may still launch inventory.
            self.invoke('PostToolUse', tool_name='exec_command', tool_use_id='read',
                        tool_input={'command': 'cat .agents/skills/report/SKILL.md'})
            self.invoke('PostToolUse', tool_name='exec_command', tool_use_id='unknown')
            self.invoke('Stop', last_assistant_message='ok')
            self.invoke('SessionStart', source='resume')
            self.invoke(turn_id='new')
            self.assertEqual(probe.call_count, 6)

    def test_automatic_selection_checks_a_new_higher_priority_environment(self):
        del os.environ['SKILLCRAFT_VENV']
        preferred = self.home / 'xdg/skillcraft/venv/bin/python'
        preferred.parent.mkdir(parents=True)
        other = self.home / '.local/share/skillcraft/venv/bin/python'
        other.parent.mkdir(parents=True)
        runtime = self._runtime()
        other.symlink_to(runtime)
        with patch.dict(os.environ, XDG_DATA_HOME=str(self.home / 'xdg')), \
                patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
            self._approve_prompt()
            self._request()
            self.assertEqual(probe.call_count, 1)
            preferred.symlink_to(runtime)
            self._request()
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(probe.call_args.args[0][0], str(preferred))
            self.assertEqual(self.requests.call_count, 2)

    def test_missing_or_changed_explicit_python_never_inherits_a_turn_check(self):
        self.exe.symlink_to(sys.executable)
        state = self._approve_prompt()
        before = state.read_bytes()
        self.exe.unlink()
        self._request()
        self.version('3 13 1 final 0')
        self.invoke('PostToolUse', tool_name='update_plan', tool_use_id='p')
        self._request()
        self.invoke('Stop', last_assistant_message='end')
        self.assertEqual(state.read_bytes(), before)
        self.requests.assert_not_called()
        self.tools.assert_not_called()
        self.assertEqual(self.observe.call_count, 1)
        self.assertIn('3.13.1', self.invoke(turn_id='next'))
        self.assertIsNone(self.invoke(turn_id='retry'))
        self.exe.unlink()
        self.exe.symlink_to(sys.executable)
        self._request()
        self.requests.assert_called_once()

    def test_callback_checks_do_not_cross_sessions_turns_or_python_settings(self):
        self.exe.symlink_to(self._runtime())
        path = self._approve_prompt()
        saved = json.loads(path.read_bytes())
        new = path.with_name(hashlib.sha256(b'other').hexdigest() + '.json')
        new.write_bytes(path.read_bytes())
        with patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
            self._request(session_id='other')
            path.write_text(json.dumps({**saved, 'pending_turn': 'different'}))
            self._request(turn_id='different')
            path.write_text(json.dumps({'pending_turn': 'turn'}))
            self._request()
            path.write_text(json.dumps(saved))
            alias = self.home / 'other environment'
            alias.symlink_to(self.venv, target_is_directory=True)
            with patch.dict(os.environ, SKILLCRAFT_VENV=str(alias)):
                self._request()
            self.assertEqual(probe.call_count, 4)
            self.assertEqual(self.requests.call_count, 4)
            with patch.object(capture.python_runtime, 'valid_package', return_value=False):
                self._request()
            self.assertEqual(self.requests.call_count, 4)

    def test_delegate_can_switch_interpreters_without_changing_the_launcher(self):
        delegated = self.home / 'selected'
        delegated.symlink_to(sys.executable)
        self.exe.write_text('#!/bin/sh\nexec "' + str(delegated) + '" "$@"\n')
        self.exe.chmod(0o700)
        self._approve_prompt()
        delegated.unlink()
        with patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
            self._request()
            probe.assert_called_once()
            self.requests.assert_not_called()

    def test_modified_environment_and_invalid_turn_state_require_a_probe(self):
        self.exe.symlink_to(self._runtime())
        path = self._approve_prompt()
        original = json.loads(path.read_bytes())
        with patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
            path.write_text(json.dumps({**original, 'turn_python': {'invalid': True}}))
            self._request()
            path.write_text(json.dumps(original))
            (self.venv / 'pyvenv.cfg').write_text('include-system-site-packages = false\n')
            self._request()
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(self.requests.call_count, 2)

    def test_replacement_during_prompt_probe_cannot_launch_learning(self):
        self.exe.symlink_to(sys.executable)
        run = subprocess.run

        def replace_python(*args, **kwargs):
            result = run(*args, **kwargs)
            self.exe.unlink()
            self.version('3 13 1 final 0')
            return result

        with patch.object(subprocess, 'run', side_effect=replace_python):
            self.assertIn('Could not verify', self.invoke() or '')
        self.assert_no_learning()
        self.assertIn('3.13.1', self.invoke(turn_id='later'))

    def test_additional_version_output_cannot_confirm_a_direct_interpreter(self):
        self.version('3 14 0 final 0\ndirect')
        self.assertIn('Could not verify', self.invoke())
        self.assert_no_learning()

    def test_external_or_unknown_libraries_keep_the_version_but_prevent_reuse(self):
        run = subprocess.run
        path = Path(sys.executable)
        prefix = str(Path(sys.base_prefix).resolve())
        binary = str(path.resolve())
        framework_app = prefix + '/Resources/Python.app/Contents/MacOS/Python'
        for images, expected in (([binary], True), ([], False), ([binary, '/other/libextra.dylib'], False),
                                 ([framework_app, prefix + '/Python'], True),
                                 (['/other/Resources/Python.app/Contents/MacOS/Python'], False)):
            def images_probe(args, **kwargs):
                args = list(args)
                args[5] = ("import sys, types\nsys.modules['ctypes.util'] = "
                           f"types.SimpleNamespace(dllist=lambda: {images!r})\n" + args[5])
                return run(args, **kwargs)

            with self.subTest(images=images), patch.object(subprocess, 'run', side_effect=images_probe):
                version, direct = capture._interpreter_version(path, prefix=prefix)
                self.assertEqual(version, tuple(sys.version_info))
                self.assertEqual(direct, expected)

    def test_unreadable_environment_metadata_is_not_a_stable_identity(self):
        self.exe.symlink_to(sys.executable)
        original = Path.stat

        def unavailable(path, **kwargs):
            if path == self.venv / 'pyvenv.cfg':
                raise PermissionError
            return original(path, **kwargs)

        with patch.object(Path, 'stat', unavailable):
            self.assertIn('Could not verify', self.invoke() or '')
        self.assert_no_learning()
        self._approve_prompt()

    def test_linked_bin_tracks_the_physical_virtual_environment(self):
        self.exe.symlink_to(self._runtime())
        alias = self.home / 'linked environment'
        alias.mkdir()
        (alias / 'bin').symlink_to(self.exe.parent, target_is_directory=True)
        with patch.dict(os.environ, SKILLCRAFT_VENV=str(alias)):
            self._approve_prompt()
            with patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
                self._request()
                probe.assert_not_called()
                (self.venv / 'pyvenv.cfg').write_text('include-system-site-packages = false\n')
                self._request()
                probe.assert_called_once()

    def test_direct_check_accepts_a_resolved_directory_but_not_a_delegated_binary(self):
        run = subprocess.run
        path = Path(sys.executable)
        prefix = str(Path(sys.base_prefix).resolve())
        alias = self.home / 'linked bin'
        alias.symlink_to(path.parent, target_is_directory=True)
        other = self.home / 'other bin'
        other.mkdir()
        (other / path.name).symlink_to(path)
        for directory, expected in ((alias, True), (other, False)):
            def reported_name(args, **kwargs):
                args = list(args)
                args[6] = str(directory / path.name)
                args[5] = ("import sys, types\nsys.modules['ctypes.util'] = "
                           f"types.SimpleNamespace(dllist=lambda: {[str(path.resolve())]!r})\n" + args[5])
                return run(args, **kwargs)

            with self.subTest(directory=directory.name), patch.object(subprocess, 'run', side_effect=reported_name):
                version, direct = capture._interpreter_version(path, prefix=prefix)
                self.assertEqual(version, tuple(sys.version_info))
                self.assertEqual(direct, expected)

    def test_replaced_python_library_requires_a_fresh_check(self):
        runtime = self._runtime()
        self.exe.symlink_to(runtime)
        self._approve_prompt()
        (runtime.parent.parent / 'lib/libpython3.14.dylib').write_bytes(b'changed')
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('fixture', 1)) as probe:
            self._request()
            probe.assert_called_once()
            self.requests.assert_not_called()
        self._request()
        self.requests.assert_called_once()

    def test_framework_application_is_part_of_the_turn_check(self):
        runtime = self._runtime()
        root = runtime.parent.parent
        (root / 'lib/libpython3.14.dylib').unlink()
        (root / 'Python').touch()
        app = root / 'Resources/Python.app/Contents/MacOS/Python'
        app.parent.mkdir(parents=True)
        app.touch(mode=0o700)
        self.exe.symlink_to(runtime)
        self._approve_prompt()
        with patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
            self._request()
            probe.assert_not_called()
            app.write_bytes(b'changed')
            self._request()
            app.unlink()
            self._request()
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(self.requests.call_count, 3)

    def test_unknown_installation_layout_keeps_full_probes(self):
        self.exe.symlink_to(self._runtime(shared=False))
        with patch.object(subprocess, 'run', wraps=subprocess.run) as probe:
            self.assertNotIn('turn_python', json.loads(self._approve_prompt().read_bytes()))
            self._request()
            self.invoke('PostToolUse', tool_name='update_plan', tool_use_id='p')
            self.assertEqual(probe.call_count, 3)
            self.requests.assert_called_once()
            self.tools.assert_called_once()

    def test_removed_startup_module_invalidates_the_prompt_check(self):
        runtime = self._runtime()
        self.exe.symlink_to(runtime)
        self._approve_prompt()
        (runtime.parent.parent / 'lib/python3.14/encodings/aliases.py').unlink()
        with patch.object(subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'fixture')) as probe:
            self._request()
            probe.assert_called_once()
            self.requests.assert_not_called()

    def test_optional_probe_timeout_retries_the_same_executable_without_reuse(self):
        self.exe.symlink_to(self._runtime())
        normal = subprocess.run

        def delayed(args, **kwargs):
            if len(args) > 6:
                raise subprocess.TimeoutExpired('fixture', 1)
            return normal(args, **kwargs)

        with patch.object(subprocess, 'run', side_effect=delayed) as probe:
            self.assertNotIn('turn_python', json.loads(self._approve_prompt().read_bytes()))
            self._request()
            self.requests.assert_called_once()
            self.assertEqual([call.args[0][0] for call in probe.call_args_list], [str(self.exe)] * 3)

    def test_unavailable_optional_library_metadata_preserves_selection(self):
        runtime = self._runtime()
        self.exe.symlink_to(runtime)
        original = Path.stat

        def unavailable(path, **kwargs):
            if path == runtime.parent.parent / 'Python':
                raise OSError
            return original(path, **kwargs)

        with patch.object(Path, 'stat', unavailable):
            self.assertNotIn('turn_python', json.loads(self._approve_prompt().read_bytes()))
            self.assertEqual(self.inventory.call_args.args[0], str(self.exe))
            self._request()
            self.requests.assert_called_once()

    def test_mismatched_packaged_requirement_cannot_use_project_env(self):
        self.exe.symlink_to(sys.executable)
        (self.project / '.env').write_text('SKILLCRAFT_MIN_PYTHON=3.14.0\n')
        with patch.object(capture, '__file__', str(self.home / 'plugin/src/codex/learning_capture.py')):
            self.assertIn('Reinstall the SkillCraft plugin', self.invoke())
        self.assert_no_learning()

    def test_private_notice_reset_leaves_unrelated_files_alone(self):
        before = b'unchanged' * 4
        unrelated = self.home / 'unrelated'
        unrelated.write_bytes(before)
        state = self.home / 'session.json'
        marker = state.with_suffix('.python-notice')
        marker.symlink_to(unrelated)
        self.assertTrue(capture._new_python_notice(state, 'notice'))
        capture._new_python_notice(state, None)
        self.assertTrue(marker.is_symlink())
        self.assertEqual(unrelated.read_bytes(), before)

    def test_old_explicit_runtime_sends_one_context_per_session_and_failure(self):
        self.version('3 11 18 final 0')
        session = hashlib.sha256(b'private-session').hexdigest()
        state = self.data / 'learning-capture' / (session + '.json')
        state.parent.mkdir(parents=True)
        pending = json.dumps({'pending_turn': 'turn'})
        state.write_text(pending)
        self.assertIsNone(self.invoke('SessionStart', source='startup'))
        message = self.invoke()
        for detail in ('SkillCraft Learning', '3.14.0', '3.11.18', 'SKILLCRAFT_VENV', 'tell the user'):
            self.assertIn(detail, message)
        for name in ('PostModelRequest', 'PostToolUse', 'Stop'):
            self.assertIsNone(self.invoke(name))
        self.assertIsNone(self.invoke(turn_id='later'))
        self.assertEqual(self.invoke(session_id='other'), message)
        self.version('3 13 2 final 0')
        self.assertIn('3.13.2', self.invoke())
        self.assert_no_learning()
        self.assertEqual(state.read_text(), pending)
        for item in state.parent.iterdir():
            self.assertNotIn(b'private', item.read_bytes())

    def test_prompt_after_recovery_can_report_the_same_problem_again(self):
        self.version('3 13 1 final 0')
        message = self.invoke()
        self.assertIsNotNone(message)
        self.exe.unlink()
        self.exe.symlink_to(sys.executable)
        self.assertIsNone(self.invoke(turn_id='valid'))
        self.assertEqual(self.inventory.call_args.args[0], str(self.exe))
        self.exe.unlink()
        self.version('3 13 1 final 0')
        self.assertEqual(self.invoke(turn_id='again'), message)

    def test_rejects_explicit_failures_without_raw_output_or_fallback(self):
        fallback = self.home / '.local/share/skillcraft/venv/bin/python'
        fallback.parent.mkdir(parents=True)
        fallback.symlink_to(sys.executable)
        for i, bad in enumerate(('relative', '', str(self.venv))):
            with self.subTest(bad=bad), patch.dict(os.environ, SKILLCRAFT_VENV=bad):
                self.assertIn('3.14.0', self.invoke(session_id=str(i)))
        self.version('3 14 0 final 0\nprivate diagnostic')
        self.assertIn('Could not verify', self.invoke())
        self.exe.chmod(0o600)
        self.assertIn('Could not verify', self.invoke(session_id='not-executable'))
        self.exe.chmod(0o700)
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('fixture', 1)) as probe:
            self.assertIn('Could not verify', self.invoke(session_id='timeout'))
            self.assertEqual(probe.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotIn('SKILLCRAFT_VENV', probe.call_args.kwargs['env'])
        self.assert_no_learning()

    def test_implicit_search_skips_a_stale_environment_for_a_compatible_one(self):
        del os.environ['SKILLCRAFT_VENV']
        self.exe = self.home / 'custom/skillcraft/venv/bin/python'
        self.exe.parent.mkdir(parents=True)
        self.version('3 13 1 final 0')
        fallback = self.home / '.local/share/skillcraft/venv/bin/python'
        fallback.parent.mkdir(parents=True)
        fallback.symlink_to(sys.executable)
        with patch.dict(os.environ, XDG_DATA_HOME=str(self.home / 'custom')), \
                patch.object(sys, 'version_info', (3, 9, 6)):
            self.assertEqual(capture.python_executable(self.home / 'plugin'), str(fallback))

    def test_internal_disabled_and_child_prompts_never_consume_parent_notice(self):
        self.version('3 11 18 final 0')
        with patch.dict(os.environ, SKILLCRAFT_LEARNING_INTERNAL='1'):
            self.assertIsNone(self.invoke())
        self.automatic.return_value = False
        self.assertIsNone(self.invoke())
        with patch.object(capture, 'enabled', return_value=True):
            self.assertIsNone(self.invoke(agent_id='child'))
            self.assertIsNone(self.invoke(agent_type='subagent'))
            self.assertIn('3.11.18', self.invoke())
        self.assert_no_learning()
