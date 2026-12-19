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
        if "id" in thread:
            self.threads = {thread["id"]: {**thread, "turns": turns},
                            "thread-1": {**thread, "turns": turns}}
        else:
            self.threads = thread
        self.methods = []

    def request(self, method, params=None, *, timeout=None):
        self.methods.append((method, params['includeTurns']))
        if method == "thread/read":
            return {"thread": self.threads[params["threadId"]]}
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
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / 'home'
            profile = root / 'managed-profile'
            home.mkdir()
            profile.mkdir()
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.object(codex_history.subprocess, 'Popen') as launch):
                with self.assertRaisesRegex(ValueError, 'absolute configured executable path'):
                    codex_history._open_server(self.project, {
                        'binary': 'bin/codex', 'codex_home': str(profile),
                    })
        launch.assert_not_called()

    def test_known_install_symlink_wins_over_ambient_path_and_child_path_is_fixed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / 'home'
            project = root / 'project'
            home.mkdir()
            project.mkdir()
            (home / ".codex").mkdir()
            install_bin = root / 'trusted' / 'bin'
            cask_root = root / 'trusted' / 'Caskroom' / 'codex'
            version_bin = cask_root / '0.1' / 'bin'
            version_bin.mkdir(parents=True)
            install_bin.mkdir(parents=True)
            installed = version_bin / 'codex'
            installed.write_text('trusted install fixture')
            installed.chmod(0o755)
            entrypoint = install_bin / 'codex'
            entrypoint.symlink_to(installed)
            ambient_bin = root / 'ambient' / 'bin'
            ambient_bin.mkdir(parents=True)
            ambient = ambient_bin / 'codex'
            ambient.write_text('ambient PATH fixture')
            ambient.chmod(0o755)
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.dict(os.environ, {"PATH": str(ambient_bin), "CODEX_HOME": str(project),
                                          "CODEX_API_KEY": "secret", "OPENAI_API_KEY": "secret"}, clear=True),
                  patch.object(codex_history, '_known_codex_locations',
                               return_value=((entrypoint, (install_bin, cask_root)),)),
                  patch.object(codex_history, '_safe_install_root', return_value=True),
                  patch.object(codex_history.subprocess, 'Popen') as launch,
                  patch.object(codex_history, '_Rpc')):
                codex_history._open_server(project, {})
            self.assertEqual(launch.call_args.args[0][0], str(installed))
            self.assertEqual(launch.call_args.kwargs['cwd'], project)
            child_env = launch.call_args.kwargs['env']
            self.assertEqual(child_env['HOME'], str(home.resolve()))
            self.assertEqual(child_env['CODEX_HOME'], str((home / '.codex').resolve()))
            self.assertEqual(child_env['PATH'], os.defpath)
            self.assertNotIn('CODEX_API_KEY', child_env)
            self.assertNotIn('OPENAI_API_KEY', child_env)

    def test_rejects_canonical_install_alias_to_foreign_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / 'home'
            home.mkdir()
            (home / '.codex').mkdir()
            install_bin = root / 'trusted' / 'bin'
            install_bin.mkdir(parents=True)
            foreign = root / 'foreign' / 'codex'
            foreign.parent.mkdir()
            foreign.write_text('foreign install fixture')
            foreign.chmod(0o755)
            entrypoint = install_bin / 'codex'
            entrypoint.symlink_to(foreign)
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.dict(os.environ, {'PATH': str(foreign.parent)}, clear=True),
                  patch.object(codex_history, '_known_codex_locations',
                               return_value=((entrypoint, (install_bin,)),)),
                  patch.object(codex_history, '_safe_install_root', return_value=True),
                  patch.object(codex_history.subprocess, 'Popen') as launch):
                with self.assertRaisesRegex(RuntimeError, 'Codex CLI was not found'):
                    codex_history._open_server(self.project, {})
            launch.assert_not_called()

    def test_rejects_world_and_unapproved_group_writable_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            world_writable = root / 'world-writable'
            group_writable = root / 'group-writable'
            world_writable.mkdir()
            group_writable.mkdir()
            world_writable.chmod(0o777)
            group_writable.chmod(0o770)
            self.assertFalse(codex_history._safe_path_permissions(world_writable))
            self.assertFalse(codex_history._safe_path_permissions(group_writable))

    def test_rejects_known_install_binary_inside_non_home_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / 'home'
            project = root / 'project'
            home.mkdir()
            (home / '.codex').mkdir()
            project_bin = project / 'install' / 'bin'
            project_bin.mkdir(parents=True)
            binary = project_bin / 'codex'
            binary.write_text('project install fixture')
            binary.chmod(0o755)
            with (patch.object(codex_history.Path, 'home', return_value=home),
                  patch.dict(os.environ, {'PATH': '/tmp/ambient'}, clear=True),
                  patch.object(codex_history, '_known_codex_locations',
                               return_value=((binary, (project_bin,)),)),
                  patch.object(codex_history, '_safe_install_root', return_value=True),
                  patch.object(codex_history.subprocess, 'Popen') as launch):
                with self.assertRaisesRegex(RuntimeError, 'inside the project'):
                    codex_history._open_server(project, {})
            launch.assert_not_called()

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

    def test_app_suggestion_is_not_imported_as_owner_text(self):
        prompt = ("This is an app-generated request for a suggested next user message. "
                  "The user did not write this message.\n\n"
                  "Your suggestion will appear in the user's empty message composer.\n\n"
                  "Predict the single message this user is most likely to type next.")
        result, _ = self.read_with(turns=[_turn('quoted', user='Explain:\n' + prompt),
                                          _turn('generated', user=prompt)], include_owner_input=True)
        self.assertEqual([turn['id'] for turn in result[0]['turns']], ['quoted'])
        self.assertIsNone(result[0]['owner_inputs'][-1]['text'])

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

    def test_owner_inputs_include_raw_text_even_when_normalization_skips_turn(self):
        skipped = {"id": "turn-skipped", "status": "completed", "items": [
            {"id": "turn-skipped-u", "type": "userMessage",
             "content": [{"type": "text", "text": "  keep raw owner text  "}]},
            {"id": "turn-skipped-a", "type": "agentMessage", "phase": "analysis", "text": "hidden"},
        ]}
        no_owner = {"id": "turn-no-owner", "status": "completed", "items": [
            {"id": "turn-no-owner-a", "type": "agentMessage", "phase": "final_answer", "text": "answer"},
        ]}
        opaque_empty = {"id": "turn-empty", "status": "completed", "items": []}
        result, _ = self.read_with(turns=[skipped, no_owner, opaque_empty], include_owner_input=True)
        self.assertEqual(result[0]["turns"], [])
        self.assertEqual(result[0]["owner_inputs"], [
            {"turn": "turn-skipped", "text": "  keep raw owner text  "},
            {"turn": "turn-empty", "text": None},
        ])

    def test_targeted_owner_input_tail_includes_later_turns_outside_selection(self):
        later = _turn("turn-later")
        incomplete = _turn("turn-incomplete", status="inProgress")
        incomplete["items"].insert(1, {
            "id": "turn-incomplete-u2", "type": "userMessage",
            "content": [{"type": "text", "text": "uncommitted steering"}],
        })
        result, _ = self.read_with(turns=[
            _turn("turn-before"), _turn("turn-selected"), later, incomplete],
            turn_ids=["turn-selected"], include_owner_input=True)
        self.assertEqual([turn["id"] for turn in result[0]["turns"]],
                         ["turn-before", "turn-selected"])
        self.assertEqual(result[0]["owner_inputs"], [
            {"turn": "turn-selected", "text": "original prompt"},
            {"turn": "turn-later", "text": "original prompt"},
            {"turn": "turn-incomplete", "text": None},
        ])

    def test_owner_input_nontext_parts_produce_unverifiable_sentinel(self):
        turn = _turn("turn-mixed")
        turn["items"][0]["content"].append({"type": "image", "data": "opaque"})
        result, _ = self.read_with(turns=[turn], include_owner_input=True)
        self.assertEqual(result[0]["turns"], [
            {"id": "turn-mixed", "user": "original prompt", "assistant": "original final"},
        ])
        self.assertEqual(result[0]["owner_inputs"], [{"turn": "turn-mixed", "text": None}])

    def test_owner_inputs_preserve_multiple_messages_in_native_item_order(self):
        turn = _turn("turn-steered")
        turn["items"].insert(1, {
            "id": "turn-steered-u2", "type": "userMessage",
            "content": [{"type": "text", "text": "later steering"}],
        })
        result, _ = self.read_with(turns=[turn], include_owner_input=True)
        self.assertEqual(result[0]["owner_inputs"], [
            {"turn": "turn-steered", "text": "original prompt"},
            {"turn": "turn-steered", "text": "later steering"},
        ])

    def test_owner_input_tail_rejects_opaque_item_lists_and_invalid_ids(self):
        for opaque in (
            {"id": "turn-opaque", "status": "completed"},
            {"id": "turn-opaque", "status": "completed", "items": None},
            {"id": "", "status": "completed", "items": []},
            {"id": "turn-opaque", "status": "completed", "items": [None]},
            {"id": "turn-opaque", "status": "completed", "items": [{}]},
        ):
            with self.subTest(opaque=opaque):
                with self.assertRaisesRegex(ValueError, "Codex"):
                    self.read_with(turns=[_turn("turn-start"), opaque],
                                   turn_ids=["turn-start"], include_owner_input=True)

    def test_owner_input_targets_may_belong_to_only_one_of_multiple_threads(self):
        first = {**self.thread, "turns": [_turn("turn-selected")]}
        second = {**_thread(self.project), "id": "thread-2", "turns": [_turn("turn-other")]}
        rpc = _Rpc({"thread-1": first, "thread-2": second}, None)
        with patch.object(codex_history, "_open_server", return_value=(_Process(), rpc)):
            result = codex_history.read_codex_history(
                self.project, ["thread-1", "thread-2"], {}, turn_ids=["turn-selected"],
                include_owner_input=True)
        self.assertEqual(result[0]["owner_inputs"], [
            {"turn": "turn-selected", "text": "original prompt"},
        ])
        self.assertEqual(result[1]["owner_inputs"], [])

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
