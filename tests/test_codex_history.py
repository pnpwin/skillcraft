"""Read-only boundary tests for the native Codex history adapter."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/skillcraft/skills/skillcraft"))

from scripts import codex_history


class _Process:
    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0


def _thread(project, **values):
    return {"id": "thread-1", "cwd": str(project), "source": "appServer",
            "originator": "codex", "threadSource": None, "parentThreadId": None,
            "attachedToThreadId": None, "status": {"type": "idle"}, **values}


def _turn(turn_id="turn-1", *, status="completed", user="original prompt", answer="original final"):
    return {"id": turn_id, "status": status, "items": [
        {"id": f"{turn_id}-u", "type": "userMessage",
         "content": [{"type": "text", "text": user}]},
        {"id": f"{turn_id}-a", "type": "agentMessage", "phase": "final_answer", "text": answer},
    ]}


class _Rpc:
    def __init__(self, thread, turns):
        self.thread = {**thread, "turns": turns}
        self.methods = []

    def request(self, method, params=None, *, timeout=None):
        self.methods.append((method, params['includeTurns']))
        if method == "thread/read":
            return {"thread": self.thread}
        raise AssertionError(f"Unexpected historical-session method: {method}")


class CodexHistoryTest(unittest.TestCase):
    def setUp(self):
        self.project = Path(__file__).resolve().parent
        self.thread = _thread(self.project)

    def read_with(self, thread=None, turns=None, **kwargs):
        rpc = _Rpc(thread or self.thread, turns or [])
        with patch.object(codex_history, "_open_server", return_value=(_Process(), rpc)):
            value = codex_history.read_codex_history(
                self.project, ["thread-1"], {}, **kwargs)
        return value, rpc.methods

    def test_explicit_binary_must_be_absolute_before_launch(self):
        with patch.object(codex_history.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(ValueError, 'absolute configured executable path'):
                codex_history._open_server(self.project, {'binary': 'bin/codex'})
        launch.assert_not_called()

    def test_path_discovery_uses_absolute_binary_and_filters_project_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'home'
            project = root / 'project'
            home.mkdir()
            project.mkdir()
            project_bin = project / "bin"
            project_bin.mkdir()
            supplied_path = os.pathsep.join((str(project_bin), ".", "/usr/bin"))
            (home / ".codex").mkdir()
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.dict(os.environ, {"PATH": supplied_path, "CODEX_HOME": str(project_bin),
                                          "CODEX_API_KEY": "secret", "OPENAI_API_KEY": "secret"}, clear=True),
                  patch.object(codex_history.shutil, 'which', return_value=sys.executable) as which,
                  patch.object(codex_history.subprocess, 'Popen') as launch,
                  patch.object(codex_history, '_Rpc')):
                codex_history._open_server(project, {})
            self.assertEqual(launch.call_args.args[0][0], str(Path(sys.executable).resolve()))
            self.assertEqual(launch.call_args.kwargs['cwd'], project)
            child_env = launch.call_args.kwargs['env']
            self.assertEqual(child_env['HOME'], str(home.resolve()))
            self.assertEqual(child_env['CODEX_HOME'], str((home / '.codex').resolve()))
            self.assertEqual(child_env['PATH'], str(Path('/usr/bin').resolve()))
            self.assertNotIn('CODEX_API_KEY', child_env)
            self.assertNotIn('OPENAI_API_KEY', child_env)
            self.assertEqual(which.call_args.kwargs['path'], child_env['PATH'])

    def test_rejects_noncanonical_or_symlinked_custom_profile_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'home'
            home.mkdir()
            profile = root / 'profile'
            profile.mkdir()
            alias = root / 'alias'
            alias.symlink_to(profile, target_is_directory=True)
            with patch.object(codex_history.Path, 'home', return_value=home):
                for configured in ('relative-profile', str(alias)):
                    with self.subTest(configured=configured), patch.object(codex_history.subprocess, 'Popen') as launch:
                        with self.assertRaisesRegex(ValueError, 'canonical.*profile directory'):
                            codex_history._open_server(self.project, {
                                'codex_home': configured, 'binary': sys.executable,
                            })
                        launch.assert_not_called()

    def test_accepts_canonical_managed_profile_and_explicit_staged_binary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'home'
            home.mkdir()
            profile = (root / 'managed-profile').resolve()
            profile.mkdir()
            staged_binary = root / 'staged-codex'
            staged_binary.write_text('staged')
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.dict(os.environ, {'PATH': '/usr/bin'}, clear=True),
                  patch.object(codex_history.subprocess, 'Popen') as launch,
                  patch.object(codex_history, '_Rpc')):
                codex_history._open_server(self.project, {
                    'codex_home': str(profile), 'binary': str(staged_binary),
                })
            self.assertEqual(launch.call_args.args[0][0], str(staged_binary.resolve()))
            self.assertEqual(launch.call_args.kwargs['env']['CODEX_HOME'], str(profile))

    def test_rejects_profile_inside_non_home_project_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / 'home'
            project = root / 'project'
            profile = project / '.codex'
            home.mkdir()
            project.mkdir()
            profile.mkdir()
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.object(codex_history.subprocess, 'Popen') as launch):
                with self.assertRaisesRegex(ValueError, 'outside the selected project'):
                    codex_history._open_server(project, {
                        'codex_home': str(profile), 'binary': sys.executable,
                    })
            launch.assert_not_called()

    def test_rejects_relative_implicit_binary_selection_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / '.codex').mkdir()
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.object(codex_history.shutil, 'which', return_value='bin/codex'),
                  patch.object(codex_history.subprocess, 'Popen') as launch):
                with self.assertRaisesRegex(RuntimeError, 'non-absolute executable path'):
                    codex_history._open_server(self.project, {})
            launch.assert_not_called()

    def test_rejects_project_local_implicit_binary_selection_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / '.codex').mkdir()
            project_bin = self.project / 'codex-history-test-bin'
            project_bin.mkdir()
            binary = project_bin / 'codex'
            binary.write_text('not executed')
            try:
                with (patch.object(codex_history.Path, 'home', return_value=home),
                      patch.object(codex_history.shutil, 'which', return_value=str(binary)),
                      patch.object(codex_history.subprocess, 'Popen') as launch):
                    with self.assertRaisesRegex(RuntimeError, 'inside the project'):
                        codex_history._open_server(self.project, {})
                launch.assert_not_called()
            finally:
                binary.unlink()
                project_bin.rmdir()

    def test_reads_only_completed_original_native_turns(self):
        result, methods = self.read_with(turns=[
            _turn("turn-done"), _turn("turn-open", status="inProgress")])
        self.assertEqual(result, [{"session": "thread-1", "turns": [
            {"id": "turn-done", "user": "original prompt", "assistant": "original final"}]}])
        self.assertEqual(methods, [("thread/read", True)])

    def test_targeted_read_keeps_target_and_prior_completed_context(self):
        result, methods = self.read_with(turns=[
            _turn("turn-context"), _turn("turn-selected"), _turn("turn-unselected")],
            turn_ids=["turn-selected"])
        self.assertEqual([turn["id"] for turn in result[0]["turns"]],
                         ["turn-context", "turn-selected"])
        self.assertEqual(methods, [("thread/read", True)])

    def test_denied_learning_scope_never_reads_transcript(self):
        rpc = _Rpc(self.thread, [_turn()])
        with patch.object(codex_history, "_open_server", return_value=(_Process(), rpc)):
            with self.assertRaisesRegex(ValueError, "different Learning scope"):
                codex_history.read_codex_history(
                    self.project, ["thread-1"], {},
                    scope_check=Mock(side_effect=ValueError("different Learning scope")))
        self.assertEqual(rpc.methods, [("thread/read", False)])

    def test_ignores_targeted_uncompleted_turn(self):
        result, _ = self.read_with(turns=[_turn("turn-open", status="inProgress")],
                                   turn_ids=["turn-open"])
        self.assertEqual(result[0]["turns"], [])

    def test_rejects_cross_project_native_cwd(self):
        outside = self.project.parent
        with self.assertRaisesRegex(ValueError, "outside the selected project"):
            self.read_with(thread=_thread(outside))

    def test_rejects_subagent_thread(self):
        with self.assertRaisesRegex(ValueError, "subagent"):
            self.read_with(thread=_thread(self.project, parentThreadId="parent"))

    def test_rejects_automated_and_non_normal_sources(self):
        with self.assertRaisesRegex(ValueError, "automated"):
            self.read_with(thread=_thread(self.project, originator="scheduled automation"))
        with self.assertRaisesRegex(ValueError, "unsupported source"):
            self.read_with(thread=_thread(self.project, source="exec"))

    def test_requires_exact_thread_identity(self):
        with self.assertRaisesRegex(ValueError, "different thread identity"):
            self.read_with(thread=_thread(self.project, id="other-thread"))


if __name__ == "__main__":
    unittest.main()
