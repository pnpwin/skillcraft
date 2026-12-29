import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, call, patch

from scripts import codex_runner


class CodexRunnerTests(unittest.TestCase):
    def test_text_only_is_a_structured_baseline_not_a_catalog_or_file_run(self):
        request = {"schema_version": 1, "mode": "judge", "text_only": True, "model": {"id": "test"},
                   "directory": "/tmp/work", "output": "/tmp/result", "output_schema": {"type": "object"}}
        codex_runner._validate_request(request)
        for change in ({"mode": "trigger"}, {"mode": "quality"}, {"operation": "probe"},
                       {"text_only": "false"}, {"skill_path": "/tmp/skill/SKILL.md"}, {"output_schema": None}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "text-only"):
                codex_runner._validate_request({**request, **change})

    def test_isolated_judge_needs_positive_confirmation_before_any_turn(self):
        params = {"ephemeral": True, "developerInstructions": "Judge only this answer."}
        thread = {"id": "test", "environments": [], "ephemeral": True, "turns": []}
        confirmed = {"isolatedDynamicTools": True, "instructionSources": [], "thread": thread}
        rpc = Mock()
        rpc.request.return_value = confirmed
        self.assertEqual(codex_runner._start_thread(rpc, params, isolated_judge=True), confirmed)
        sent = rpc.request.call_args.args[1]
        self.assertTrue(sent["baseInstructions"])
        self.assertIs(sent["isolatedDynamicTools"], True)
        self.assertEqual((sent["dynamicTools"], sent["environments"]), ([], []))
        for reply in ({"thread": thread}, {**confirmed, "isolatedDynamicTools": 1},
                      {**confirmed, "instructionSources": ["project"]},
                      *({**confirmed, "thread": {**thread, **change}} for change in
                        ({"turns": [{}]}, {"ephemeral": False}, {"environments": [{}]}))):
            with self.subTest(reply=reply):
                rpc = Mock()
                rpc.request.return_value = reply
                with self.assertRaisesRegex(RuntimeError, "isolated judge"):
                    codex_runner._start_thread(rpc, params, isolated_judge=True)
                self.assertEqual(rpc.request.call_args_list, [call("thread/start", sent)])
        rpc = Mock()
        rpc.request.return_value = {"thread": {"id": "legacy"}}
        self.assertEqual(codex_runner._start_thread(rpc, params), rpc.request.return_value)
        rpc.request.assert_called_once_with("thread/start", params)
        self.assertNotIn("isolatedDynamicTools", params)

    def test_broken_dispatch_cli_fails_before_loading_the_request(self):
        from scripts import hermes_runner

        lists = [
            ['--learning-dispach-fd=3'],
            ['--learning-dispatch-fd=2'],
            ['--learning-dispatch-fd=3', '--learning-dispatch-fd=3'],
            ['--learning-dispatch-fd=2147483647'],
        ]
        with tempfile.TemporaryFile() as non_socket:
            lists.append([f'--learning-dispatch-fd={non_socket.fileno()}'])
            for main in (codex_runner.main, hermes_runner.main):
                for flags in lists:
                    with (self.subTest(main=main, flags=flags), patch('sys.stderr'),
                          self.assertRaises(SystemExit) as failure):
                        main(['unread-request.json', *flags])
                    self.assertEqual(2, failure.exception.code)

    def test_runner_termination_during_version_check_records_preflight_and_still_exits(self):
        with (tempfile.TemporaryDirectory() as root,
              patch.object(codex_runner.shutil, "which", return_value="/test/codex"),
              patch.object(subprocess, "run", side_effect=SystemExit(128 + signal.SIGTERM)),
              patch.object(subprocess, "Popen") as start):
            output = Path(root) / "result"
            with self.assertRaises(SystemExit) as stopped:
                codex_runner.run_request({"schema_version": 1, "operation": "probe", "mode": "quality",
                                          "directory": root, "output": str(output)})
            self.assertEqual(128 + signal.SIGTERM, stopped.exception.code)
            start.assert_not_called()
            result = json.loads((output / "run.json").read_text())
            self.assertEqual("preflight_error", result["status"])
            self.assertEqual("service_unavailable", result["error_code"])

    def test_interrupted_version_probe_is_distinct_from_a_broken_installation(self):
        cases = [
            (subprocess.TimeoutExpired(["codex", "--version"], 15), "service_unavailable"),
            (subprocess.CompletedProcess([], 0, "other-cli 1.0", ""), None),
            (subprocess.CompletedProcess([], 1, "", "private fixture"), None),
            (PermissionError("permission denied"), None),
            (FileNotFoundError("binary missing"), None),
        ]
        if os.name == "posix":
            for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
                for code in (-sig, 128 + sig):
                    cases.append((subprocess.CompletedProcess([], code, "", "private fixture"), "service_unavailable"))
            cases.append((subprocess.CompletedProcess([], -signal.SIGSEGV, "", ""), None))
        for outcome, expected in cases:
            with (self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as root,
                  patch.object(codex_runner.shutil, "which", return_value="/test/codex"),
                  patch.object(subprocess, "run", side_effect=[outcome]),
                  patch.object(subprocess, "Popen") as start):
                output = Path(root) / "result"
                result = codex_runner.run_request({"schema_version": 1, "operation": "probe", "mode": "quality",
                                                   "directory": root, "output": str(output)})
                start.assert_not_called()
                self.assertEqual("preflight_error", result["status"])
                self.assertIsNone(result["thread_id"])
                self.assertIsNone(result["turn_id"])
                saved = (output / "run.json").read_text()
                self.assertNotIn("private fixture", saved)
                self.assertEqual(expected, json.loads(saved).get("error_code"))

    def test_only_confirmed_failed_turn_transport_errors_are_retryable(self):
        for kind in ("httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected"):
            for code in (None, 429, 502, 503, 504, 401, 403, 400, 200, "503"):
                with self.subTest(kind=kind, code=code):
                    error = {"codexErrorInfo": {kind: {"httpStatusCode": code}}, "message": "private"}
                    self.assertEqual(codex_runner._transient_transport(error), code in (None, 429, 502, 503, 504))
        for info in (None, "other", "unauthorized", {"httpConnectionFailed": {}},
                     {"httpConnectionFailed": None}, {"responseTooManyFailedAttempts": {"httpStatusCode": None}},
                     {"httpConnectionFailed": {"httpStatusCode": 503}, "other": {}}):
            self.assertFalse(codex_runner._transient_transport({"codexErrorInfo": info, "message": "503 timeout"}))

    def test_failed_turn_uses_only_matching_final_error_without_saving_provider_text(self):
        failure = {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}}, "message": "private"}
        params = {"threadId": "thread", "turnId": "turn", "willRetry": False, "error": failure}
        event = {"method": "error", "params": params}
        done = {"id": "turn", "status": "failed", "error": None}
        for change in ({"turnId": "other"}, {"threadId": "other"}, {"willRetry": True}, {"willRetry": None}):
            self.assertFalse(codex_runner._retryable_turn(done, "thread", [{**event, "params": {**params, **change}}]))
        self.assertTrue(codex_runner._retryable_turn(done, "thread", [event]))
        self.assertTrue(codex_runner._retryable_turn({**done, "error": failure}, "thread", []))
        self.assertFalse(codex_runner._retryable_turn({**done, "status": "completed"}, "thread", [event]))
        self.assertFalse(codex_runner._retryable_turn({**done, "error": {"codexErrorInfo": "unauthorized"}},
                                                      "thread", [event]))
        self.assertNotIn("private", json.dumps(codex_runner._safe_event(event)))

    def test_disconnect_fallback_requires_the_same_turn_and_exact_terminal_error(self):
        error = {"codexErrorInfo": "other", "message": "stream disconnected before completion: error sending request"}
        turn = {"id": "turn", "status": "failed", "error": error}
        reconnect = {"method": "error", "params": {"willRetry": True, "threadId": "thread", "turnId": "turn",
                     "error": {"codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}}}}}
        self.assertTrue(codex_runner._retryable_turn(turn, "thread", [reconnect]))
        self.assertFalse(codex_runner._retryable_turn(turn, "other", [reconnect]))
        self.assertFalse(codex_runner._retryable_turn(turn, "thread", []))
        turn["error"] = {**error, "message": "some 503 text"}
        self.assertFalse(codex_runner._retryable_turn(turn, "thread", [reconnect]))

    def test_request_requires_object_model_and_absolute_paths(self):
        request = {"schema_version": 1, "harness": "codex", "operation": "run", "mode": "quality",
                   "directory": "/tmp/eval", "output": "/tmp/out", "model": {"id": "gpt-6-codex"},
                   "timeout_seconds": 1}
        codex_runner._validate_request(request)
        with self.assertRaisesRegex(ValueError, "model must be an object"):
            codex_runner._validate_request({**request, "model": "gpt-6-codex"})
        with self.assertRaisesRegex(ValueError, "absolute"):
            codex_runner._validate_request({**request, "directory": "relative"})
        self.assertIsNone(codex_runner._validate_request({**request, "mode": "optimizer"}))

    def test_followup_requires_controlled_implicit_trigger(self):
        request = {"schema_version": 1, "harness": "codex", "operation": "run", "mode": "trigger",
                   "directory": "/tmp/eval", "output": "/tmp/out", "model": {"id": "test-model"},
                   "skill_path": "/tmp/fixture", "controlled": True, "trigger_context": "Earlier result"}
        codex_runner._validate_request(request)
        for override in ({"mode": "optimizer"}, {"controlled": False}, {"operation": "probe"},
                         {"skill_path": None}, {"attach_skill": True}, {"trigger_context": " "},
                         {"trigger_context": ["wrong role"]}, {"trigger_context": "a" * 1601}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "trigger context"):
                codex_runner._validate_request({**request, **override})

    def test_native_attachment_input_is_structured_and_bound_to_candidate(self):
        request = {"prompt": "Do the evaluation", "attach_skill": True, "skill_id": "demo",
                   "skill_path": "/tmp/skills/demo/SKILL.md", "directory": "/tmp/skills"}
        candidate = {"name": "demo"}
        turn_input = [{"type": "text", "text": request["prompt"]},
                      {"type": "skill", "name": candidate["name"], "path": request["skill_path"]}]
        self.assertEqual(turn_input[1], {"type": "skill", "name": "demo", "path": "/tmp/skills/demo/SKILL.md"})
        messages = codex_runner._messages(request, [{"type": "agentMessage", "text": "Done"}], "thread", "turn")
        self.assertEqual(messages[0]["content"][1], {"type": "skill", "name": "demo", "path": request["skill_path"]})
        self.assertEqual(messages[1]["content"], [{"type": "text", "text": "Done"}])

    def test_otlp_parser_extracts_only_sanitized_skill_invocation_fields(self):
        body = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
            "body": {"stringValue": "private response must not be retained"},
            "attributes": [
                {"key": "event.name", "value": {"stringValue": "codex.skill_invocation"}},
                {"key": "turn.id", "value": {"stringValue": "turn-1"}},
                {"key": "skill.name", "value": {"stringValue": "demo"}},
                {"key": "skill.invocation_type", "value": {"stringValue": "implicit"}},
                {"key": "account_id", "value": {"stringValue": "must-not-leak"}},
            ]}]}]}]}
        self.assertEqual(codex_runner._find_skill_events(body), [{
            "kind": "skill_invocation", "event_name": "codex.skill_invocation", "turn_id": "turn-1",
            "skill_name": "demo", "implicit": True}])
        safe = codex_runner._safe_event({"method": "item/completed", "params": {
            "threadId": "t", "turnId": "u", "item": {"id": "i", "type": "userMessage",
            "content": [{"type": "text", "text": "secret prompt"},
                       {"type": "skill", "name": "demo", "path": "/skills/demo"}]}}})
        serialized = json.dumps(safe)
        self.assertNotIn("secret prompt", serialized)
        self.assertNotIn("account_id", serialized)
        self.assertIn("/skills/demo", serialized)

    def test_otlp_parser_uses_sse_event_kind_for_healthy_turn(self):
        event = {"attributes": [
            {"key": "event.name", "value": {"stringValue": "codex.sse_event"}},
            {"key": "event.kind", "value": {"stringValue": "response.completed"}},
            {"key": "turn.id", "value": {"stringValue": "turn-2"}},
            {"key": "error.message", "value": {"stringValue": "must not be retained"}},
        ]}
        self.assertEqual(codex_runner._find_skill_events(event), [{
            "kind": "transport_health", "event_name": "codex.sse_event", "event_kind": "response.completed",
            "turn_id": "turn-2", "conversation_scoped": False}])

    def test_response_uses_final_answer_and_keeps_commentary_in_messages(self):
        items = [{"id": "c", "type": "agentMessage", "phase": "commentary", "text": "Thinking"},
                 {"id": "f", "type": "agentMessage", "phase": "final_answer", "text": "{\"score\":1}"}]
        self.assertEqual(codex_runner._final_response(items), '{"score":1}')
        messages = codex_runner._messages({"prompt": "Review", "directory": "/tmp/work"}, items, "thread", "turn")
        self.assertEqual([m["content"][0]["text"] for m in messages[1:]], ["Thinking", '{"score":1}'])

    def test_tool_evidence_keeps_sanitized_output_and_workspace_relative_paths(self):
        output = ('\x1b[32mSubtotal: 42\x1b[0m\r\nAuthorization: Bearer fake-access-token\r\n'
                  '{"refresh_token": "dummy refresh value"}\r\nOPENAI_API_KEY=fake-api-key\x00')
        messages = codex_runner._messages({"prompt": "Run it", "directory": "/tmp/work"}, [
            {"id": "cmd-1", "type": "commandExecution", "command": "curl --api-key=secret123 https://example.test",
             "cwd": "/tmp/work/inputs", "status": "completed", "exitCode": 0,
             "aggregatedOutput": output},
            {"id": "change-1", "type": "fileChange", "status": "completed",
             "changes": [{"path": "/tmp/work/outputs/report.json", "kind": "add", "diff": "secret diff"}]},
        ], "thread", "turn")
        command = messages[1]["content"][0]
        self.assertEqual(command["state"]["input"]["cwd"], "inputs")
        self.assertEqual(command["state"]["exitCode"], 0)
        self.assertNotIn("secret123", json.dumps(messages))
        saved = command["state"]["content"][0]["text"]
        self.assertIn("Subtotal: 42\n", saved)
        self.assertEqual(json.loads(saved.splitlines()[2]), {"refresh_token": "[redacted]"})
        self.assertNotIn("\x1b", saved)
        self.assertNotIn("\x00", saved)
        for secret in ("fake-access-token", "dummy refresh value", "fake-api-key"):
            self.assertNotIn(secret, saved)
        self.assertFalse(command["state"]["output_truncated"])
        self.assertEqual(messages[2]["content"][0]["state"]["input"]["changes"],
                         [{"path": "outputs/report.json", "kind": "add"}])

    def test_large_command_output_keeps_head_and_tail_and_marks_truncation(self):
        output = "First line\n" + "a" * 100_000 + "\nFinal result: 42"
        messages = codex_runner._messages({"directory": "/tmp/work"}, [
            {"id": "cmd-1", "type": "commandExecution", "status": "failed", "exitCode": 2,
             "aggregatedOutput": output},
        ], "thread", "turn")
        state = messages[1]["content"][0]["state"]
        saved = state["content"][0]["text"]
        self.assertTrue(state["output_truncated"])
        self.assertLessEqual(len(saved), codex_runner.MAX_COMMAND_OUTPUT_CHARS)
        self.assertTrue(saved.startswith("First line\n"))
        self.assertIn("output truncated", saved)
        self.assertTrue(saved.endswith("Final result: 42"))
        self.assertEqual(state["exitCode"], 2)

    def test_trigger_outcome_distinguishes_healthy_negative_from_missing_telemetry(self):
        self.assertTrue(codex_runner._trigger_result({
            "skill_invocations": [{"skill_name": "demo", "implicit": True}], "transport_health": []}, "demo"))
        self.assertFalse(codex_runner._trigger_result({"skill_invocations": [], "transport_health": [
            {"event_name": "response.completed", "turn_id": "turn"}]}, "demo"))
        self.assertIsNone(codex_runner._trigger_result({"skill_invocations": [], "transport_health": []}, "demo"))

    def test_permission_profile_denies_codex_home_and_scopes_writes(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            home = root / "codex"
            workspace = root / "workspace"
            (workspace / "outputs").mkdir(parents=True)
            home.mkdir()
            binary = Path("/opt/homebrew/bin/codex")
            config_path = codex_runner._configure_home(home, workspace, 43121, "quality", binary)
            config = config_path.read_text()
            self.assertIn('default_permissions = "skillcraft"', config)
            self.assertIn('":workspace_roots" = "read"', config)
            self.assertIn(f'"{binary}" = "read"', config)
            self.assertIn(f'"{workspace / "outputs"}" = "write"', config)
            self.assertIn(f'"{home}" = "deny"', config)
            self.assertIn('enabled = false', config)
            self.assertIn('protocol = "json"', config)
            self.assertIn('inherit = "none"', config)
            self.assertIn(f'[shell_environment_policy.set]\nPATH = {json.dumps(os.defpath)}', config)
            catalog_only = codex_runner._configure_home(home, workspace, None, "quality", binary).read_text()
            self.assertNotIn("[otel]", catalog_only)
            self.assertIn("[permissions.skillcraft.network]", catalog_only)
            self.assertIn("enabled = false", catalog_only)

    def test_background_identity_and_configuration_fingerprint_ignore_temp_paths(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            skill_a, skill_b = root / "a/SKILL.md", root / "b/SKILL.md"
            skill_a.parent.mkdir()
            skill_b.parent.mkdir()
            skill_a.write_text("---\nname: bg\ndescription: Same\n---\n")
            skill_b.write_text(skill_a.read_text())
            one = codex_runner._environment(None, [{"name": "bg", "description": "Same", "enabled": True,
                                                   "path": str(skill_a)}], True, "0.171.0")
            two = codex_runner._environment(None, [{"name": "bg", "description": "Same", "enabled": True,
                                                   "path": str(skill_b)}], True, "0.171.0")
        self.assertEqual(one["background"], two["background"])
        self.assertEqual(one["configuration_fingerprint"], two["configuration_fingerprint"])

    def test_text_only_profile_disables_web_search_at_startup(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            binary = Path("/opt/homebrew/bin/codex")
            text = codex_runner._configure_home(root, root, None, "optimizer", binary, text_only=True).read_text()
            self.assertEqual(tomllib.loads(text)["web_search"], "disabled")
            self.assertEqual(tomllib.loads(text)["features"], {"apps": False, "plugins": False})
            normal = codex_runner._configure_home(root, root, None, "optimizer", binary).read_text()
            self.assertNotIn("web_search", tomllib.loads(normal))

    def test_text_profile_requires_empty_mcp_and_disabled_external_tools(self):
        flags = {"apps": False, "plugins": False, "omit_skill_descriptions": True}
        config = {"web_search": "disabled", "features": flags, "mcp_servers": {}}
        rpc = Mock()
        rpc.request.side_effect = [
            {"config": config},
            {"data": [{"name": name, "enabled": value} for name, value in flags.items()]},
            {"data": []},
        ]
        codex_runner._verify_controlled_profile(rpc, "/tmp/disposable", codex_runner._TEXT_FEATURES)
        self.assertEqual(rpc.request.call_args_list, [
            call("config/read", {"cwd": "/tmp/disposable"}),
            call("experimentalFeature/list", {"limit": 200}),
            call("mcpServerStatus/list", {}),
        ])
        for change in ({"web_search": "live"}, {"features": {**flags, "plugins": True}},
                       {"features": {**flags, "apps": True}}, {"mcp_servers": {"other": {}}}):
            with self.subTest(change=change):
                rpc = Mock()
                rpc.request.return_value = {"config": {**config, **change}}
                with self.assertRaises(RuntimeError):
                    codex_runner._verify_controlled_profile(rpc, "/tmp/disposable", codex_runner._TEXT_FEATURES)
                rpc.request.assert_called_once_with("config/read", {"cwd": "/tmp/disposable"})

    def test_controlled_profile_disables_apps_plugins_and_web_search(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            config = codex_runner._configure_home(root, root, None, "trigger", Path("/opt/homebrew/bin/codex"),
                                                   controlled_catalog=True)
            data = tomllib.loads(config.read_text())
        self.assertEqual(data["web_search"], "disabled")
        self.assertEqual(data["features"], {"apps": False, "plugins": False, "omit_skill_descriptions": False})

        ordinary = codex_runner._environment(None, [], True, "0.177.4", "trigger")
        visible = codex_runner._environment(None, [], True, "0.177.4", "trigger", descriptions_visible=True)
        self.assertNotIn("skill_descriptions", ordinary)
        self.assertEqual(visible["skill_descriptions"], "visible")
        self.assertNotEqual(ordinary["configuration_fingerprint"], visible["configuration_fingerprint"])

    def test_controlled_profile_rejects_workspace_overrides_before_live_discovery(self):
        config = {"web_search": "disabled", "features": dict.fromkeys(codex_runner._CONTROLLED_FEATURES, False),
                  "mcp_servers": {}}
        for change, error in (
                ({"web_search": "live"}, "web_search=disabled"),
                ({"features": {**config["features"], "apps": True}}, "must disable apps"),
                ({"mcp_servers": {"unexpected": {"command": "ignored"}}}, "empty MCP configuration"),
                ({"mcp_servers": None}, "empty MCP configuration")):
            with self.subTest(change=change):
                rpc = Mock()
                rpc.request.return_value = {"config": {**config, **change}}
                with self.assertRaisesRegex(RuntimeError, error):
                    codex_runner._verify_controlled_profile(rpc, "/tmp/disposable")
                rpc.request.assert_called_once_with("config/read", {"cwd": "/tmp/disposable"})

    def test_controlled_feature_catalog_confirms_fallback_on_paginated_versions(self):
        rpc = Mock()
        rpc.request.side_effect = [
            {"data": [{"name": "apps", "enabled": False}], "nextCursor": "next"},
            {"data": [{"name": "plugins", "enabled": False},
                      {"name": "omit_skill_descriptions", "enabled": False}], "nextCursor": None},
        ]
        codex_runner._verify_controlled_features(rpc, thread_id="thread")
        self.assertEqual(rpc.request.call_args_list, [
            call("experimentalFeature/list", {"limit": 200, "threadId": "thread"}),
            call("experimentalFeature/list", {"limit": 200, "threadId": "thread", "cursor": "next"}),
        ])

    def test_controlled_feature_catalog_fails_closed_for_unknown_versions_and_values(self):
        features = [{"name": name, "enabled": False} for name in codex_runner._CONTROLLED_FEATURES]
        for reply, error in (
                ({}, "unsupported feature catalog"),
                ({"data": [feature for feature in features if feature["name"] != "omit_skill_descriptions"]},
                 "required feature settings: omit_skill_descriptions"),
                ({"data": features[:-1] + [{"name": "plugins", "enabled": 0}]}, "features.plugins=false"),
                ({"data": features[:-1] + [{"name": "plugins", "enabled": False, "stage": "removed"}]},
                 "features.plugins=false")):
            with self.subTest(reply=reply):
                rpc = Mock()
                rpc.request.return_value = reply
                with self.assertRaisesRegex(RuntimeError, error):
                    codex_runner._verify_controlled_features(rpc)
        rpc = Mock()
        rpc.request.side_effect = RuntimeError("Codex app-server rejected experimentalFeature/list")
        with self.assertRaisesRegex(RuntimeError, "rejected experimentalFeature/list"):
            codex_runner._verify_controlled_features(rpc)

    def test_controlled_mcp_catalog_requires_an_empty_complete_page(self):
        rpc = Mock()
        rpc.request.return_value = {"data": [], "nextCursor": None}
        codex_runner._verify_empty_mcp(rpc, thread_id="thread")
        rpc.request.assert_called_once_with("mcpServerStatus/list", {"threadId": "thread"})
        for reply in ({"data": [{"name": "unknown"}]}, {"data": [], "nextCursor": "next"}, {"data": {}}):
            with self.subTest(reply=reply):
                rpc.request.return_value = reply
                with self.assertRaisesRegex(RuntimeError, "MCP catalog"):
                    codex_runner._verify_empty_mcp(rpc)

    def test_candidate_uses_the_staged_name_full_description_and_legacy_short_description(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "SKILL.md"
            path.write_text("---\nname: demo\ndescription: |\n  Long candidate\n  description.\n"
                            "metadata:\n  short-description: 'Short variant.'\n---\n", encoding="utf-8")
            candidate = {"description": "Long candidate description.", "shortDescription": "Short variant."}
            codex_runner._verify_candidate_description(path, "demo", candidate)
            with self.assertRaisesRegex(RuntimeError, "name"):
                codex_runner._verify_candidate_description(path, "other", candidate)
            with self.assertRaisesRegex(RuntimeError, "catalog description"):
                codex_runner._verify_candidate_description(path, "demo", {**candidate, "description": "Long candidate"})
            with self.assertRaisesRegex(RuntimeError, "short description"):
                codex_runner._verify_candidate_description(path, "demo", {"description": candidate["description"]})

    def test_probe_environment_contract_is_codex_scoped(self):
        with patch.object(codex_runner.subprocess, "run") as command:
            command.return_value.returncode = 0
            command.return_value.stdout = "codex-cli 0.171.0-beta.1\n"
            version = codex_runner._read_cli_version("/tmp/codex", "/tmp", {})
        env = codex_runner._environment(None, [{"name": "background", "enabled": True}], True, version)
        self.assertEqual(env["server_version"], "0.171.0-beta.1")
        self.assertTrue(env["controlled"])
        self.assertIsNone(env["candidate"])
        self.assertEqual(env["background"][0]["id"], "background")
        self.assertIn("plugins", env)
        self.assertIn("configuration_fingerprint", env)


if __name__ == "__main__":
    unittest.main()
