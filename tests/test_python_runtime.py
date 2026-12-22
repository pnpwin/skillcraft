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
