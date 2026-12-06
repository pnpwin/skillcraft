"""Read-only boundary tests for the native Codex history adapter."""
from pathlib import Path
import os
import sys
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

    def test_path_discovery_resolves_executable_before_setting_child_cwd(self):
        relative = os.path.relpath(sys.executable)
        with (patch.object(codex_history.shutil, 'which', return_value=relative),
              patch.object(codex_history.subprocess, 'Popen') as launch,
              patch.object(codex_history, '_Rpc')):
            codex_history._open_server(self.project, {})
        self.assertEqual(launch.call_args.args[0][0], str(Path(sys.executable).resolve()))
        self.assertEqual(launch.call_args.kwargs['cwd'], self.project)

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
