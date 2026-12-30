"""Isolated Codex App Server adapter used by SkillCraft.

The runner deliberately has no dependency on the Codex Python SDK. It speaks
the newline-delimited JSON-RPC protocol exposed by `codex app-server` and keeps
the request/response transcript in the same root-level artifact contract as
the OpenCode runner.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

if __name__ == '__main__' and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.runner_dispatch import DispatchDenied, runner_cli, wait_for_dispatch


SERVER_TIMEOUT = 30
_TEXT_FEATURES = ("apps", "plugins")
_CONTROLLED_FEATURES = ("apps", "omit_skill_descriptions", "plugins")
MAX_COMMAND_OUTPUT_CHARS = 16_000
_OUTPUT_TRUNCATION = "\n[... command output truncated ...]\n"
_TIMING_METHODS = {"item/agentMessage/delta", "turn/completed", "error"}
_TOOL_ITEMS = {"commandExecution", "fileChange", "functionCallOutput", "mcpToolCall", "dynamicToolCall",
               "collabAgentToolCall", "subAgentActivity", "webSearch", "imageView", "imageGeneration", "sleep"}
_TURN_OUTCOMES = {"completed": "completed", "interrupted": "cancelled", "failed": "error"}
_MAX_TIMING_FRAGMENTS = 4096
_TERMINAL_CONTROLS = re.compile(
    r"\x1b\][^\x1b\x07]*(?:\x07|\x1b\\)|"
    r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)


def _json(path: Path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _safe_event(event: dict) -> dict:
    """Keep protocol shape and IDs, omit all free text and arbitrary payloads."""
    method = event.get("method", "")
    params = event.get("params") or {}
    result = {"method": method}
    for key in ("threadId", "turnId", "itemId"):
        value = params.get(key)
        if isinstance(value, str):
            result[key] = value
    item = params.get("item")
    if isinstance(item, dict):
        result["item"] = {k: item[k] for k in ("id", "type") if isinstance(item.get(k), (str, int))}
        # Skill item metadata is structured evidence, not prompt/response text.
        if item.get("type") == "userMessage":
            content = item.get("content") or []
            skills = [{k: el.get(k) for k in ("type", "name", "path")}
                      for el in content if isinstance(el, dict) and el.get("type") == "skill"]
            if skills:
                result["item"]["skills"] = skills
    turn = params.get("turn")
    if isinstance(turn, dict):
        result["turn"] = {k: turn[k] for k in ("id", "status") if isinstance(turn.get(k), str)}
    return result


def _transient_transport(error):
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if not isinstance(info, dict) or len(info) != 1:
        return False
    kind, details = next(iter(info.items()))
    if kind not in {"httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected"}:
        return False
    if not isinstance(details, dict) or "httpStatusCode" not in details:
        return False
    code = details["httpStatusCode"]
    return code is None or (type(code) is int and code in (429, 502, 503, 504))


def _retryable_turn(turn, thread_id, notifications):
    """Classify a failed turn in memory. Provider text must stay out of artifacts."""
    if turn.get("status") != "failed" or not thread_id or not turn.get("id"):
        return False
    terminal = turn.get("error")
    reconnect = False
    for event in notifications:
        params = event.get("params") or {}
        if (event.get("method") != "error" or params.get("threadId") != thread_id
                or params.get("turnId") != turn["id"]):
            continue
        if params.get("willRetry") is False and turn.get("error") is None:
            terminal = params.get("error")
        elif params.get("willRetry") is True and _transient_transport(params.get("error")):
            reconnect = True
    # Codex 0.178 can report a typed reconnect followed by this untyped terminal error.
    if reconnect and isinstance(terminal, dict) and terminal.get("codexErrorInfo") == "other":
        return terminal.get("message") == "stream disconnected before completion: error sending request"
    return _transient_transport(terminal)


def _rate_limited(error):
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if info == "usageLimitExceeded":
        return True
    if not isinstance(info, dict) or len(info) != 1:
        return False
    kind, details = next(iter(info.items()))
    code = details.get("httpStatusCode") if isinstance(details, dict) else None
    return (kind in {"httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected",
                     "responseTooManyFailedAttempts"} and type(code) is int and code == 429)


def _thread_provider_digest(reply, thread_id):
    if not isinstance(reply, dict) or not isinstance(thread_id, str) or not thread_id:
        return None
    thread = reply.get("thread", reply)
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        return None
    providers = set()
    for source in (reply, thread):
        provider = source.get("modelProvider")
        if provider is None:
            continue
        if not isinstance(provider, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", provider):
            return None
        providers.add(provider)
    if len(providers) == 1:
        provider = next(iter(providers))
        return hashlib.sha256(f"skillcraft:provider:{provider}".encode()).hexdigest()
    return None


class _ReflectProgress:
    """Track only newly received deltas for this structured Reflect turn."""

    def __init__(self, start_ms, thread_id, turn_id):
        self.start_ms = start_ms
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.seen = 0
        self.blanks = None  # Do not arm the guard until the first text.
        self.first_blank_ms = 0

    def stalled(self, receipts):
        stalled = False
        for received_ms, event in receipts[self.seen:]:
            self.seen += 1
            params = event.get("params") or {}
            if received_ms < self.start_ms or params.get("threadId") != self.thread_id:
                continue
            if event["method"] == "turn/completed" and (params.get("turn") or {}).get("id") == self.turn_id:
                return False
            if event["method"] != "item/agentMessage/delta" or params.get("turnId") != self.turn_id:
                continue
            delta = params.get("delta")
            if not isinstance(delta, str):
                continue
            if delta.strip():
                self.blanks = 0
                stalled = False
            elif self.blanks is not None:
                if not self.blanks:
                    self.first_blank_ms = received_ms
                self.blanks += 1
                # Require both volume and elapsed receipt time. Silence after
                # a burst of indentation cannot turn that burst into a stall.
                stalled = self.blanks >= 256 and received_ms - self.first_blank_ms >= 20_000
        return stalled


def _request_timing(start_ms, thread_id, turn_id, receipts, fallback=None):
    if start_ms is None:
        return None
    report = {"clock": "monotonic", "start_ms": start_ms}
    fallback_end, fallback_outcome = fallback or (None, None)
    terminals, fragments = {}, []
    throttled = False
    for received_ms, event in receipts:
        if received_ms < start_ms or (fallback_end is not None and received_ms > fallback_end):
            continue
        params = event.get("params")
        if not turn_id or not isinstance(params, dict) or params.get("threadId") != thread_id:
            continue
        method = event.get("method")
        if method == "turn/completed":
            turn = params.get("turn")
            if not isinstance(turn, dict) or turn.get("id") != turn_id or params.get("turnId", turn_id) != turn_id:
                continue
            native_status = turn.get("status")
            if isinstance(native_status, str):
                terminals.setdefault(native_status, received_ms)
                throttled |= _rate_limited(turn.get("error"))
        elif params.get("turnId") == turn_id and not terminals:
            if method == "item/agentMessage/delta":
                delta = params.get("delta")
                if isinstance(delta, str) and delta.strip():
                    fragments.append(received_ms)
            elif method == "error":
                throttled |= _rate_limited(params.get("error"))
    if len(terminals) == 1:
        native_status, end_ms = next(iter(terminals.items()))
        if outcome := _TURN_OUTCOMES.get(native_status):
            report.update(outcome=outcome, end_ms=end_ms)
    elif not terminals and fallback_outcome:
        report["outcome"] = fallback_outcome
        if fallback_end is not None:
            report["end_ms"] = fallback_end
    if fragments:
        report["first_text_ms"] = fragments[0]
        if "end_ms" in report:
            report["last_text_ms"] = fragments[-1]
        if len(fragments) <= _MAX_TIMING_FRAGMENTS:
            report["fragments_ms"] = fragments
    if throttled:
        report["throttled"] = True
    return report


def _turn_token_breakdown(notifications, thread_id, turn_id):
    if not thread_id or not turn_id:
        return None
    fields = ("inputTokens", "outputTokens", "reasoningOutputTokens", "cachedInputTokens",
              "cacheWriteInputTokens", "totalTokens")
    usage, observed, conflicts = {}, {}, set()
    for event in notifications:
        if event.get("method") != "thread/tokenUsage/updated":
            continue
        params = event.get("params")
        if not isinstance(params, dict) or params.get("threadId") != thread_id or params.get("turnId") != turn_id:
            continue
        native = params.get("tokenUsage")
        total = native.get("total") if isinstance(native, dict) else None
        if not isinstance(total, dict):
            continue
        usage = {field: value for field in fields if type(value := total.get(field)) is int and 0 <= value < 2**63}
        for field, value in usage.items():
            if value < observed.get(field, 0):
                conflicts.add(field)
        observed.update(usage)
    return {field: value for field, value in usage.items() if field not in conflicts} or None


def _usage_report(notifications, thread_id, turn_id, role, telemetry):
    report = {"schema_version": 1, "executor": None, "root_executor": None, "role": role,
              "telemetry_status": telemetry["status"], "skill_invocations": telemetry["skill_invocations"]}
    if breakdown := _turn_token_breakdown(notifications, thread_id, turn_id):
        report["executor"] = {
            "tokens": {"input": breakdown.get("inputTokens"), "output": breakdown.get("outputTokens"),
                       "reasoning": breakdown.get("reasoningOutputTokens"),
                       "cache": {"read": breakdown.get("cachedInputTokens"), "write": breakdown.get("cacheWriteInputTokens")}},
            "total_tokens": breakdown.get("totalTokens"), "records": 1, "cost": None}
        report["root_executor"] = report["executor"]
    return report


def _safe_start_error(message: str) -> str:
    """Bound thread-start diagnostics without exposing paths or account data."""
    value = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", message)
    value = re.sub(r"(?i)((?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|secret|credential)(?:=|\s*:\s*)\s*)[^\s,;]+",
                   r"\1[redacted]", value)
    value = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[account]", value)
    value = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "[id]", value)
    value = re.sub(r"(?:/Users/|/private/|/tmp/|/var/|/home/)[^\s,;]+", "[path]", value)
    return value[:320]


class _Rpc:
    def __init__(self, process, output: Path, *, response_limit=None):
        self.process = process
        self.output = output
        self.response_limit = response_limit
        self.inbox: queue.Queue = queue.Queue()
        self.pending: dict[str, queue.Queue] = {}
        self.lock = threading.Lock()
        self.stderr_chunks: list[str] = []
        self.notifications: list[dict] = []
        self.notification_receipts: list[tuple[int, dict]] = []
        self.stdout_drained = threading.Event()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self.stderr_reader.start()
        self.next_id = 1

    def _read_stderr(self):
        for line in iter(self.process.stderr.readline, ""):
            # stderr is intentionally not written to artifacts: diagnostics may
            # include account metadata or user-provided text.
            self.stderr_chunks.append(line[:2000])

    def _read(self):
        limit = self.response_limit
        for line in iter(lambda: self.process.stdout.readline(limit + 1 if limit else -1), ""):
            received_ms = time.monotonic_ns() // 1_000_000
            if limit and len(line.encode("utf-8")) > limit:
                with self.lock:
                    for target in self.pending.values():
                        target.put({"response_too_large": True})
                return
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if "id" in obj and ("result" in obj or "error" in obj):
                with self.lock:
                    target = self.pending.get(str(obj["id"]))
                if target:
                    target.put(obj)
            elif isinstance(obj.get("method"), str):
                if obj["method"] in _TIMING_METHODS:
                    self.notification_receipts.append((received_ms, obj))
                self.notifications.append(obj)
                with self.lock:
                    for target in self.pending.values():
                        target.put({"notification": obj})
            else:
                self.inbox.put(obj)
        self.stdout_drained.set()

    def request(self, method: str, params: dict | None = None, timeout=SERVER_TIMEOUT):
        reqid = str(self.next_id)
        self.next_id += 1
        response: queue.Queue = queue.Queue()
        with self.lock:
            self.pending[reqid] = response
        try:
            self.process.stdin.write(json.dumps({"id": reqid, "method": method, "params": params or {}}) + "\n")
            self.process.stdin.flush()
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"Codex app-server request timed out: {method}")
                try:
                    obj = response.get(timeout=left)
                except queue.Empty:
                    raise TimeoutError(f"Codex app-server request timed out: {method}")
                if "notification" in obj:
                    self._handle_server_request(obj["notification"])
                    continue
                if obj.get("response_too_large"):
                    raise ValueError("Codex app-server response exceeded the bounded read limit")
                if obj.get("error"):
                    code = obj["error"].get("code")
                    suffix = f" (code {code})" if isinstance(code, int) else ""
                    message = str(obj["error"].get("message", ""))
                    if "sandbox_apply" in message and ("Operation not permitted" in message or "status exit status: 71" in message):
                        raise RuntimeError("Codex App Server could not start its macOS sandbox because this runner is already sandboxed; rerun outside the nested sandbox so App Server can enforce its own profile")
                    if method == "thread/start" and message:
                        raise RuntimeError(f"Codex app-server thread/start failed: {_safe_start_error(message)}")
                    raise RuntimeError(f"Codex app-server rejected {method}{suffix}")
                return obj.get("result")
        finally:
            with self.lock:
                self.pending.pop(reqid, None)

    def _handle_server_request(self, event):
        # Never authorize commands, edits, or other privileged operations.
        method = event.get("method", "")
        if not method.endswith("/requestApproval") and method not in {
            "item/tool/requestUserInput", "item/tool/request_user_input"
        }:
            return
        reqid = event.get("id")
        if reqid is None:
            return
        if "commandExecution" in method:
            decision = {"decision": "decline"}
        elif "fileChange" in method:
            decision = {"decision": "decline"}
        else:
            decision = {"answers": {}}
        self.process.stdin.write(json.dumps({"id": reqid, "result": decision}) + "\n")
        self.process.stdin.flush()


class _OtelCollector(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.records: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(size, 2_000_000))
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = {}
                for event in _find_skill_events(payload):
                    outer.records.append(event)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args):
                return

        super().__init__(("127.0.0.1", 0), Handler)


def _find_skill_events(value):
    found = []
    if isinstance(value, dict):
        attrs = value.get("attributes")
        flat = {}
        if isinstance(attrs, list):
            for item in attrs:
                if isinstance(item, dict) and isinstance(item.get("key"), str):
                    val = item.get("value")
                    if isinstance(val, dict):
                        val = next((v for k, v in val.items() if k.endswith("Value")), None)
                    flat[item["key"]] = val
        elif isinstance(attrs, dict):
            flat = attrs
        event_name = flat.get("event.name") or value.get("eventName") or value.get("name")
        invocation_type = flat.get("skill.invocation_type") or flat.get("invocation_type")
        if event_name == "codex.skill_invocation" or invocation_type in {"implicit", "explicit"}:
            skill = flat.get("skill.name") or flat.get("skill_name") or flat.get("skillName") or flat.get("name")
            turn_id = flat.get("turn.id") or flat.get("turn_id") or flat.get("turnId")
            implicit = invocation_type == "implicit" if invocation_type in {"implicit", "explicit"} else flat.get("implicit")
            if isinstance(skill, str) and isinstance(turn_id, str):
                found.append({"kind": "skill_invocation", "event_name": event_name, "turn_id": turn_id,
                              "skill_name": skill, "implicit": implicit if isinstance(implicit, bool) else None})
        event_kind = flat.get("event.kind")
        event_label = str(event_kind or event_name or "").lower().replace("_", ".")
        if event_label in {"response.completed", "response.complete"} or event_label.startswith("api.response"):
            turn_id = flat.get("turn.id") or flat.get("turn_id") or flat.get("turnId")
            found.append({"kind": "transport_health", "event_name": str(event_name), "event_kind": str(event_kind or ""),
                          "turn_id": turn_id if isinstance(turn_id, str) else None,
                          "conversation_scoped": not isinstance(turn_id, str)})
        for child in value.values():
            found.extend(_find_skill_events(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_find_skill_events(child))
    return found


class VersionCheckInterrupted(RuntimeError):
    """The CLI version check was interrupted before App Server startup."""


def _read_cli_version(binary, cwd, env):
    try:
        result = subprocess.run([str(binary), "--version"], cwd=cwd, env=env,
                                text=True, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise VersionCheckInterrupted("Codex CLI version check timed out") from exc
    # A launcher can report 128 + signal instead of the direct child's negative status.
    if os.name == "posix" and any(result.returncode in (-sig, 128 + sig)
                                  for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGKILL)):
        raise VersionCheckInterrupted(f"Codex CLI version check interrupted (exit {result.returncode})")
    if result.returncode:
        raise RuntimeError(f"Codex CLI version check failed (exit {result.returncode})")
    fields = result.stdout.strip().split(maxsplit=2)
    if len(fields) < 2 or fields[0] != "codex-cli":
        raise RuntimeError("Could not read the Codex CLI version from codex --version")
    return fields[1]


def _verify_controlled_features(rpc, *, thread_id=None, required=_CONTROLLED_FEATURES):
    """Check that the server recognizes and disables each feature."""
    params = {"limit": 200}
    if thread_id:
        params["threadId"] = thread_id
    seen = set()
    disabled = set()
    for _ in range(10):
        reply = rpc.request("experimentalFeature/list", params)
        if not isinstance(reply, dict) or not isinstance(reply.get("data"), list):
            raise RuntimeError("Codex experimentalFeature/list returned an unsupported feature catalog")
        for feature in reply["data"]:
            if not isinstance(feature, dict):
                raise RuntimeError("Codex experimentalFeature/list returned an unsupported feature catalog")
            name = feature.get("name")
            if name in required:
                if name in disabled or feature.get("enabled") is not False or feature.get("stage") == "removed":
                    raise RuntimeError(f"Codex could not confirm features.{name}=false")
                disabled.add(name)
        if disabled == set(required):
            return
        cursor = reply.get("nextCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
        params = {**params, "cursor": cursor}
    missing = ", ".join(sorted(set(required) - disabled))
    raise RuntimeError(f"Codex did not report required feature settings: {missing}")


def _verify_empty_mcp(rpc, *, thread_id=None):
    params = {"threadId": thread_id} if thread_id else {}
    reply = rpc.request("mcpServerStatus/list", params)
    if not isinstance(reply, dict) or not isinstance(reply.get("data"), list):
        raise RuntimeError("Codex mcpServerStatus/list returned an unsupported MCP catalog")
    if reply["data"] or reply.get("nextCursor") is not None:
        raise RuntimeError("Controlled Codex run requires an empty MCP catalog")


def _verify_controlled_profile(rpc, cwd, required=_CONTROLLED_FEATURES):
    reply = rpc.request("config/read", {"cwd": cwd})
    config = reply.get("config") if isinstance(reply, dict) else None
    if not isinstance(config, dict):
        raise RuntimeError("Codex config/read returned an unsupported effective configuration")
    if config.get("web_search") != "disabled":
        raise RuntimeError("Controlled Codex run requires web_search=disabled")
    features = config.get("features")
    if not isinstance(features, dict) or any(features.get(name) is not False for name in required):
        raise RuntimeError("Controlled Codex workspace must disable " + ", ".join(required))
    # Reject configured servers before asking for live status, which may connect
    # to the configured endpoints.
    if config.get("mcp_servers") != {}:
        raise RuntimeError("Controlled Codex workspace requires an empty MCP configuration")
    _verify_controlled_features(rpc, required=required)
    _verify_empty_mcp(rpc)


def _verify_candidate_description(path, name, candidate):
    from scripts.utils import frontmatter

    metadata, _ = frontmatter(path, required=True)
    if metadata.get("name") != name:
        raise RuntimeError("Staged skill name does not match the Codex candidate")
    description = metadata.get("description")
    # Codex renders frontmatter descriptions as single lines in its catalog.
    expected = " ".join(description.split()) if isinstance(description, str) else ""
    if not expected or candidate.get("description") != expected:
        raise RuntimeError("Codex catalog description differs from the staged skill")
    extra = metadata.get("metadata")
    short = extra.get("short-description") if isinstance(extra, dict) else None
    expected_short = " ".join(short.split()) if isinstance(short, str) else None
    if (expected_short or None) != candidate.get("shortDescription"):
        raise RuntimeError("Codex catalog short description differs from the staged skill")


def _environment(candidate, skills, controlled, version, mode="quality", *, catalog_only=False,
                 text_only=False, descriptions_visible=False):
    background = []
    for skill in skills:
        if skill.get("name") == (candidate or {}).get("id"):
            continue
        content_hash = None
        try:
            content_hash = _sha(Path(skill["path"]))
        except (KeyError, OSError, TypeError):
            pass
        identity = {"name": skill.get("name"), "description": skill.get("description"),
                    "enabled": skill.get("enabled"), "content_sha256": content_hash}
        body = json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()
        background.append({"id": skill.get("name"), "hash": hashlib.sha256(body).hexdigest(),
                           "autoinvoke": skill.get("enabled")})
    background.sort(key=lambda item: str(item["id"]))
    profile = {"permissions": "skillcraft", "minimal": "read",
               "workspace_roots": "read", "outputs": "read" if mode in {"judge", "optimizer"} else "write",
               "isolated_codex_home": "deny", "network": False,
               "shell_environment_inherit": "none", "shell_path": os.defpath,
               "otel": "disabled" if catalog_only else "otlp-http-json-loopback"}
    if text_only or descriptions_visible:
        profile["web_search"] = "disabled"
    evidence = {}
    if text_only:
        profile.update(features=dict.fromkeys(_TEXT_FEATURES, False), mcp_servers=[])
        profile["isolated_dynamic_tools"] = evidence["isolated_dynamic_tools"] = True
    if descriptions_visible:
        profile.update(features=dict.fromkeys(_CONTROLLED_FEATURES, False), mcp_servers=[])
        evidence["skill_descriptions"] = "visible"
    fingerprint = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
    return {"kind": "codex-app-server", "harness": "codex", "server_version": version,
            "controlled": bool(controlled), "candidate": candidate,
            "background": background, "plugins": [], "configuration_fingerprint": fingerprint, **evidence}


class AuthorizationRequired(ValueError):
    """The isolated runner has no configured source of authorization."""


def _isolated_home(*, catalog_only=False):
    root = Path(tempfile.mkdtemp(prefix="skillcraft-codex-home-"))
    home = root / "codex"
    home.mkdir(mode=0o700)
    if catalog_only:
        return root, home
    source = os.environ.get("SKILLCRAFT_CODEX_HOME")
    if source:
        source_path = Path(source).expanduser().resolve()
        if source_path.is_dir() and (source_path / "auth.json").is_file():
            shutil.copy2(source_path / "auth.json", home / "auth.json")
            os.chmod(home / "auth.json", 0o600)
        else:
            raise AuthorizationRequired("SKILLCRAFT_CODEX_HOME must point to an authorized Codex home with auth.json")
    elif not os.environ.get("CODEX_API_KEY"):
        raise AuthorizationRequired("Provide an authorized SKILLCRAFT_CODEX_HOME or invocation-scoped CODEX_API_KEY")
    return root, home


def _configure_home(home: Path, workspace: Path, collector_port: int, mode: str, codex_binary: Path,
                    *, text_only=False, controlled_catalog=False):
    """Create a Codex-only permission profile and a loopback OTel exporter."""
    outputs = workspace / "outputs"
    output_permission = "read" if mode in {"judge", "optimizer"} else "write"
    config = home / "config.toml"
    lines = [
        'default_permissions = "skillcraft"',
        *(['web_search = "disabled"'] if text_only or controlled_catalog else []),
        "", "[analytics]", "enabled = false", "",
        "[shell_environment_policy]", 'inherit = "none"', "",
        "[shell_environment_policy.set]", f"PATH = {json.dumps(os.defpath)}", "",
        "[permissions.skillcraft.filesystem]",
        '":minimal" = "read"',
        '":workspace_roots" = "read"',
        f"{json.dumps(str(codex_binary))} = \"read\"",
        f"{json.dumps(str(outputs))} = {json.dumps(output_permission)}",
        f"{json.dumps(str(home))} = \"deny\"",
        "", "[permissions.skillcraft.network]", "enabled = false", "",
    ]
    if controlled_catalog or text_only:
        required = _CONTROLLED_FEATURES if controlled_catalog else _TEXT_FEATURES
        lines += ["[features]", *(f"{name} = false" for name in required), ""]
    if collector_port is not None:
        endpoint = json.dumps(f"http://127.0.0.1:{collector_port}")
        lines += ["[otel]", 'exporter = { "otlp-http" = { endpoint = ' + endpoint + ', protocol = "json" } }']
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(config, 0o600)
    return config


def _validate_request(r):
    if r.get("schema_version") != 1 or r.get("harness", "codex") != "codex":
        raise ValueError("Invalid Codex runner request")
    if r.get("operation", "run") not in {"run", "probe"}:
        raise ValueError("operation must be run or probe")
    if r.get("mode") not in {"quality", "trigger", "judge", "optimizer"}:
        raise ValueError("mode must be quality, trigger, judge, or optimizer")
    if not Path(r.get("directory", "")).is_absolute() or not Path(r.get("output", "")).is_absolute():
        raise ValueError("directory and output must be absolute paths")
    model = r.get("model")
    if model is not None or r.get("operation") != "probe":
        if not isinstance(model, dict) or not isinstance(model.get("id"), str) or not model["id"]:
            raise ValueError("model must be an object with an id")
        if model.get("effort") is not None and (not isinstance(model["effort"], str) or
                                                 not model["effort"] or any(c.isspace() for c in model["effort"])):
            raise ValueError("model.effort must be a non-empty token")
    if float(r.get("timeout_seconds", 180)) <= 0:
        raise ValueError("timeout_seconds must be positive")
    skill_path = r.get("skill_path")
    if (type(r.get("text_only", False)) is not bool
            or r.get("text_only") and (r["mode"] not in {"optimizer", "judge"}
                                       or r.get("operation", "run") != "run" or skill_path
                                       or r.get("output_schema") is None)):
        raise ValueError("A text-only Codex request requires a structured judge or optimizer baseline")
    if r.get("isolated_judge") and (r.get("text_only") is not True or r["mode"] != "judge"
                                   or r.get("operation", "run") != "run" or skill_path):
        raise ValueError("An isolated judge requires a text-only baseline")
    if skill_path and not Path(skill_path).is_absolute():
        raise ValueError("skill_path must be absolute")
    if "trigger_context" in r:
        if (r["mode"] != "trigger" or r.get("operation", "run") != "run"
                or r.get("attach_skill") or not skill_path or not r.get("controlled")):
            raise ValueError("Invalid native trigger context")
        _history_items(r["trigger_context"])
    if r.get("attach_skill") and not skill_path:
        raise ValueError("attach_skill requires skill_path")


def _history_items(context):
    from scripts.utils import selection_history

    return [{"type": "message", "role": role, "content": [
        {"type": "input_text" if role == "user" else "output_text", "text": text}]}
        for role, text in selection_history(context)]


def _tool_activity(events, thread_id, turn_id):
    """A tool may be visible only at startup, in progress or in the terminal snapshot."""
    for event in events:
        params = event.get("params") or {}
        if params.get("threadId", thread_id) != thread_id:
            continue
        method = event.get("method", "")
        if method == "turn/completed":
            turn = params.get("turn") or {}
            if turn.get("id") != turn_id:
                continue
            items = turn.get("items") or []
        elif params.get("turnId") == turn_id:
            if method.startswith(("item/commandExecution/", "item/fileChange/", "item/mcpToolCall/", "item/tool/")):
                return True
            items = (params.get("item"),)
        else:
            continue
        if any(isinstance(item, dict) and item.get("type") in _TOOL_ITEMS for item in items):
            return True
    return False


def _messages(r, items, thread_id, turn_id):
    prompt = r.get("prompt", "")
    skill = None
    if r.get("attach_skill"):
        skill = {"type": "skill", "name": r.get("skill_id") or Path(r["skill_path"]).parent.name,
                 "path": r["skill_path"]}
    user_content = [{"type": "text", "text": prompt}]
    if skill:
        user_content.append(skill)
    messages = [{"type": "user", "id": f"{turn_id}:user", "content": user_content}]
    workspace = Path(r["directory"]).resolve()
    for item in items:
        if item.get("type") in {"agentMessage", "assistantMessage"}:
            text = item.get("text")
            if isinstance(text, str) and text:
                messages.append({"type": "assistant", "id": item.get("id", f"{turn_id}:assistant"),
                                 "phase": item.get("phase"), "content": [{"type": "text", "text": text}]})
        elif item.get("type") == "commandExecution":
            cwd = _relative_workspace_path(item.get("cwd"), workspace)
            command = _sanitize_command(item.get("command", ""))
            state = {"status": item.get("status"), "input": {"command": command, "cwd": cwd}}
            if isinstance(item.get("exitCode"), int):
                state["exitCode"] = item["exitCode"]
            if isinstance(output := item.get("aggregatedOutput"), str):
                output, truncated = _sanitize_command_output(output)
                state["content"] = [{"type": "text", "text": output}]
                state["output_truncated"] = truncated
            messages.append({"type": "assistant", "id": item.get("id"),
                             "content": [{"type": "tool", "id": item.get("id"),
                                          "name": "commandExecution", "state": state}]})
        elif item.get("type") == "fileChange":
            changes = [{"path": _relative_workspace_path(change.get("path"), workspace),
                        "kind": change.get("kind")}
                       for change in item.get("changes", []) if isinstance(change, dict)]
            messages.append({"type": "assistant", "id": item.get("id"),
                             "content": [{"type": "tool", "id": item.get("id"), "name": "fileChange",
                                          "state": {"status": item.get("status"), "input": {"changes": changes}}}]})
        elif item.get("type") == "functionCallOutput":
            messages.append({"type": "assistant", "id": item.get("id"),
                             "content": [{"type": "tool", "id": item.get("id"),
                                          "name": item.get("name", "tool"),
                                          "state": {"status": "completed", "input": {"name": item.get("name")}}}]})
        elif item.get("type") in {"mcpToolCall", "dynamicToolCall", "collabAgentToolCall", "webSearch", "imageView"}:
            kind = item["type"]
            name = item.get("tool") or kind
            if kind == "mcpToolCall" and item.get("server"):
                name = f"{item['server']}.{name}"
            if not isinstance(name, str):
                name = kind
            state = {"status": item.get("status", "completed"), "input": {"tool": name}}
            messages.append({"type": "assistant", "id": item.get("id"),
                             "content": [{"type": "tool", "id": item.get("id"), "name": name, "state": state}]})
    return messages


def _relative_workspace_path(value, workspace):
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = workspace / path
    try:
        return path.resolve().relative_to(workspace).as_posix()
    except (OSError, ValueError):
        return "outside-workspace"


def _sanitize_command(command):
    if not isinstance(command, str):
        return ""
    return _redact_credentials(command, positional=True)[:4000]


def _redact_credentials(text, *, positional=False):
    text = re.sub(r"(?i)(\bbearer[ \t]+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", text)
    text = re.sub(r"""(?i)(\bauthorization["']?[ \t]*[:=][ \t]*["']?basic[ \t]+)[A-Za-z0-9+/=]+""",
                  r"\1[redacted]", text)
    label = r"(?:api[_-]?key|(?:access|refresh)[_-]?token|password|secret|credential)"
    assignment = rf"""(?<![A-Za-z0-9]){label}["']?[ \t]*[:=][ \t]*"""
    flag_prefix = "" if positional else "--"
    argument = rf"{flag_prefix}{label}[ \t]+"
    value = r"""("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[^\s,;}]+)"""

    def redact_value(match):
        credential = match[2]
        quote = credential[0] if credential[0] in {"'", '"'} and credential[-1] == credential[0] else ""
        return f"{match[1]}{quote}[redacted]{quote}"

    return re.sub(rf"(?i)({assignment}|{argument}){value}", redact_value, text)


def _sanitize_command_output(output):
    output = _TERMINAL_CONTROLS.sub("", output.replace("\r\n", "\n").replace("\r", "\n"))
    output = _redact_credentials(output)
    if len(output) <= MAX_COMMAND_OUTPUT_CHARS:
        return output, False
    available = MAX_COMMAND_OUTPUT_CHARS - len(_OUTPUT_TRUNCATION)
    head = available // 2
    tail = available - head
    return output[:head] + _OUTPUT_TRUNCATION + output[-tail:], True


def _final_response(items):
    assistant = [item for item in items if item.get("type") in {"agentMessage", "assistantMessage"}
                 and isinstance(item.get("text"), str)]
    final = [item for item in assistant if item.get("phase") in {"final_answer", "finalAnswer"}]
    selected = final or assistant
    return selected[-1].get("text", "") if selected else ""


def _trigger_result(telemetry, skill_id):
    hits = [x for x in telemetry.get("skill_invocations", [])
            if x.get("skill_name") == skill_id and x.get("implicit") is True]
    if hits:
        return True
    return False if telemetry.get("transport_health") else None


def _start_thread(rpc, params, *, text_only=False, isolated_judge=False):
    if not (text_only or isolated_judge):
        return rpc.request("thread/start", params)
    instruction = ("Independently judge the supplied text." if isolated_judge else "Use only the supplied text.")
    params = {**params, "isolatedDynamicTools": True, "dynamicTools": [], "environments": [],
              "baseInstructions": instruction + " Never use tools."}
    role = "isolated judge" if isolated_judge else "text-only"
    hint = f"Codex requires {role} isolation. Use an App Server that confirms isolatedDynamicTools."
    try:
        reply = rpc.request("thread/start", params)
    except RuntimeError as exc:
        raise RuntimeError(f"{exc}. {hint}") from exc
    # Older App Servers may ignore an unfamiliar field. Require positive
    # confirmation before admitting the turn or sending any task text.
    thread = reply.get("thread") if isinstance(reply, dict) else None
    if (not isinstance(thread, dict) or reply.get("isolatedDynamicTools") is not True
            or reply.get("instructionSources") != [] or thread.get("ephemeral") is not True
            or thread.get("environments") != [] or thread.get("turns") != []):
        raise RuntimeError(hint)
    return reply


def run_request(r, *, dispatch=None):
    _validate_request(r)
    output = Path(r["output"])
    output.mkdir(parents=True, exist_ok=True)
    operation = r.get("operation", "run")
    if dispatch is not None and operation != "run":
        raise ValueError("Learning dispatch is only supported for run")
    controlled_catalog = operation == "run" and r.get("controlled") and r["mode"] in {"quality", "trigger"}
    required = _CONTROLLED_FEATURES if controlled_catalog else ()
    if operation == "run" and r.get("text_only") and not controlled_catalog:
        required = _TEXT_FEATURES
    started = time.monotonic()
    run_id = r.get("run_id") or uuid.uuid4().hex
    status, error, error_code = "preflight_error", None, None
    thread_id = turn_id = None
    messages = []
    prompt = r.get("prompt", "")
    explicit_confirmed = None
    telemetry = {"status": "unavailable", "skill_invocations": [], "transport_health": []}
    collector = None
    collector_thread = None
    process = None
    isolated_root = isolated_home = None
    rpc = None
    env_result = None
    version = None
    termination = None
    items = []
    request_started_ms = None
    request_timing = None
    provider_digest = None
    try:
        isolated_root, isolated_home = _isolated_home(catalog_only=operation == "probe")
        codex_command = os.environ.get("SKILLCRAFT_CODEX", "codex")
        codex_found = shutil.which(codex_command)
        if not codex_found:
            raise RuntimeError("Codex executable was not found")
        codex_binary = Path(codex_found).resolve()
        if operation != "probe":
            collector = _OtelCollector()
            collector_thread = threading.Thread(target=collector.serve_forever, daemon=True)
            collector_thread.start()
        _configure_home(isolated_home, Path(r["directory"]), collector.server_port if collector else None,
                        r["mode"], codex_binary, text_only=r.get("text_only", False),
                        controlled_catalog=controlled_catalog)
        exec_path = os.defpath if operation == "probe" else os.environ.get("PATH", os.defpath)
        env = {"PATH": exec_path, "HOME": str(isolated_root),
               "CODEX_HOME": str(isolated_home), "TMPDIR": str(isolated_root)}
        if operation != "probe" and os.environ.get("CODEX_API_KEY"):
            env["CODEX_API_KEY"] = os.environ["CODEX_API_KEY"]
        try:
            version = _read_cli_version(codex_binary, r["directory"], env)
        except SystemExit as exc:
            # main() turns SIGTERM into SystemExit. Persist proof that App Server
            # never started before propagating that same termination to the caller.
            if exc.code != 128 + signal.SIGTERM:
                raise
            termination = exc
            raise VersionCheckInterrupted("Runner terminated during Codex CLI version check") from exc
        command = [str(codex_binary)]
        if r.get("text_only"):
            command += ["--disable", "shell_tool", "--disable", "code_mode",
                        "--disable", "multi_agent", "--disable", "multi_agent_v2"]
        command += ["app-server", "--listen", "stdio://"]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, bufsize=1, env=env,
                                   start_new_session=False, cwd=r["directory"] if required else None)
        rpc = _Rpc(process, output)
        rpc.request("initialize", {"clientInfo": {"name": "skillcraft", "title": "SkillCraft", "version": "1"},
                                    "capabilities": {"experimentalApi": True}})
        process.stdin.write(json.dumps({"method": "initialized", "params": {}}) + "\n")
        process.stdin.flush()
        if required:
            _verify_controlled_profile(rpc, r["directory"], required)
        skills_reply = rpc.request("skills/list", {"cwds": [r["directory"]], "forceReload": True})
        if not isinstance(skills_reply, dict):
            raise RuntimeError("Codex skills/list returned an unsupported catalog format")
        skill_list = skills_reply.get("skills")
        if not isinstance(skill_list, list):
            groups = skills_reply.get("data")
            if not isinstance(groups, list) or not groups or any(
                    not isinstance(group, dict) or not isinstance(group.get("skills"), list) for group in groups):
                raise RuntimeError("Codex skills/list returned an unsupported catalog format")
            skill_list = [skill for group in groups for skill in group["skills"]]
        if any(not isinstance(skill, dict) for skill in skill_list):
            raise RuntimeError("Codex skills/list returned an unsupported catalog format")
        candidate = None
        staged_path = Path(r["skill_path"]).resolve() if r.get("skill_path") else None
        if staged_path:
            name = r.get("skill_id") or staged_path.parent.name
            matches = [s for s in skill_list if s.get("name") == name]
            # Codex reports the exact SKILL.md path, which is also the path
            # carried by the native SkillUserInput item.
            if len(matches) > 1:
                raise RuntimeError("Candidate name is duplicated in Codex skills/list")
            candidate = matches[0] if matches else {}
            catalog_path = candidate.get("path")
            if not isinstance(catalog_path, str) or not Path(catalog_path).is_absolute():
                raise RuntimeError("Staged candidate missing or shadowed in Codex skills/list")
            verified_path = catalog_path if controlled_catalog else str(Path(catalog_path).resolve())
            if verified_path != str(staged_path):
                raise RuntimeError("Staged candidate missing or shadowed in Codex skills/list")
            expected_hash = r.get("skill_sha256")
            if expected_hash is not None and _sha(staged_path) != expected_hash:
                raise RuntimeError("Candidate snapshot hash mismatch")
            if controlled_catalog:
                _verify_candidate_description(staged_path, name, candidate)
            if candidate.get("enabled", not controlled_catalog) is not True:
                raise RuntimeError("Candidate is disabled in Codex skills/list")
            if r["mode"] == "trigger" and not candidate.get("description"):
                raise RuntimeError("Candidate is not advertised for implicit invocation")
            candidate = {"id": candidate["name"], "path": candidate["path"],
                         "description": candidate.get("description"), "autoinvoke": candidate.get("enabled")}
        elif any(s.get("name") == r.get("skill_id") for s in skill_list):
            raise RuntimeError("Baseline candidate leaked through Codex skills/list")
        if operation == "run":
            model = r["model"]
            start_params = {"cwd": r["directory"], "model": model["id"], "ephemeral": True,
                            "permissions": "skillcraft", "approvalPolicy": "never",
                            "runtimeWorkspaceRoots": [r["directory"]], "serviceName": "skillcraft",
                            "developerInstructions": r.get("instructions")}
            thread = _start_thread(rpc, start_params, text_only=r.get("text_only", False),
                                   isolated_judge=r.get("isolated_judge", False))
            thread_obj = thread.get("thread", thread) if isinstance(thread, dict) else {}
            thread_id = thread_obj.get("id")
            if not thread_id:
                raise RuntimeError("Codex did not return a thread id")
            provider_digest = _thread_provider_digest(thread, thread_id)
            if required:
                _verify_controlled_features(rpc, thread_id=thread_id, required=required)
                _verify_empty_mcp(rpc, thread_id=thread_id)
        env_result = _environment(candidate, skill_list, r.get("controlled", False), version, r["mode"],
                                  catalog_only=operation == "probe", text_only=r.get("text_only", False),
                                  descriptions_visible=controlled_catalog)
        _json(output / "environment.json", env_result)
        if operation == "probe":
            status = "completed"
        else:
            if "trigger_context" in r:
                rpc.request("thread/inject_items", {"threadId": thread_id,
                                                    "items": _history_items(r["trigger_context"])})
            user_input = [{"type": "text", "text": prompt}]
            if r.get("attach_skill"):
                user_input.append({"type": "skill", "name": candidate["id"], "path": str(staged_path)})
            turn_params = {"threadId": thread_id, "input": user_input, "model": model["id"]}
            if model.get("effort"):
                turn_params["effort"] = model["effort"]
            if r.get("output_schema") is not None:
                turn_params["outputSchema"] = r["output_schema"]
            dispatch_wait = wait_for_dispatch(dispatch, provider_digest)
            request_started_ms = time.monotonic_ns() // 1_000_000
            turn = rpc.request("turn/start", turn_params)
            turn_obj = turn.get("turn", turn) if isinstance(turn, dict) else {}
            turn_id = turn_obj.get("id")
            if not turn_id:
                raise RuntimeError("Codex did not return a turn id")
            status = "running"
            deadline = started + float(r.get("timeout_seconds", 180)) + dispatch_wait
            done = None
            seen_items = set()
            seen_notifications = 0
            progress = None
            if r["mode"] == "optimizer" and r.get("lesson_id") and r.get("output_schema") is not None:
                progress = _ReflectProgress(request_started_ms, thread_id, turn_id)
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Codex app-server exited during the turn")
                for event in rpc.notifications[seen_notifications:]:
                    seen_notifications += 1
                    params = event.get("params") or {}
                    if (event.get("method") == "item/completed" and params.get("turnId") == turn_id
                            and params.get("threadId", thread_id) == thread_id):
                        item = params.get("item")
                        if isinstance(item, dict) and item.get("id") not in seen_items:
                            seen_items.add(item.get("id"))
                            items.append(item)
                    if (event.get("method") == "turn/completed"
                            and (event.get("params") or {}).get("threadId") == thread_id
                            and event["params"].get("turn", {}).get("id") == turn_id):
                        done = event["params"]["turn"]
                        break
                if done:
                    break
                if progress and progress.stalled(rpc.notification_receipts):
                    status, error_code = "interrupted", "blank_output"
                    error = "Codex Reflect stopped after sustained blank output"
                    # Freeze cancellation before the interrupt. A late success
                    # cannot supply an answer or replace the local decision.
                    request_timing = _request_timing(request_started_ms, thread_id, turn_id,
                                                     rpc.notification_receipts[:progress.seen],
                                                     (time.monotonic_ns() // 1_000_000, "cancelled"))
                    break
                time.sleep(0.1)
            if not done:
                if status == "running":
                    status = "timeout"
                    request_timing = _request_timing(request_started_ms, thread_id, turn_id, rpc.notification_receipts,
                                                     (time.monotonic_ns() // 1_000_000, "timeout"))
                try:
                    rpc.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=5)
                except Exception:
                    pass
            elif done.get("status") == "completed":
                status = "completed"
            else:
                status = done.get("status") or "turn_error"
                error = "Codex turn did not complete successfully"
            if error_code == "blank_output":
                # Never copy interrupted output into the transcript.
                items.clear()
                prompt = ""
            elif not r.get("text_only"):
                messages = _messages(r, items, thread_id, turn_id)
            if r.get("attach_skill"):
                durable = []
                for event in rpc.notifications:
                    params = event.get("params") or {}
                    if params.get("threadId") != thread_id or params.get("turnId") != turn_id:
                        continue
                    item = params.get("item") or {}
                    for sk in item.get("content", []) if item.get("type") == "userMessage" else []:
                        if isinstance(sk, dict) and sk.get("type") == "skill" and sk.get("name") == candidate["id"] and Path(sk.get("path", "")).resolve() == staged_path:
                            durable.append({"method": event.get("method"), "item_id": item.get("id")})
                explicit_confirmed = bool(durable)
                _json(output / "codex_attachment.json", {
                    "schema_version": 1, "confirmed": explicit_confirmed,
                    "evidence_kind": "explicit_input_and_durable_user_item" if durable else "explicit_input_only",
                    "run_id": run_id, "thread_id": thread_id, "turn_id": turn_id,
                    "user_message_id": durable[0]["item_id"] if durable else None,
                    "skill": {"name": candidate["id"], "path": str(staged_path), "sha256": _sha(staged_path)},
                    "source_item": durable[0] if durable else None})
                if status == "completed" and not explicit_confirmed:
                    status = "attachment_unverified"
                    error = "Codex durable evidence did not confirm the explicit skill input"
            # EOF lets the server flush its local OTLP exporter before its
            # collector is closed; no telemetry destination other than the
            # loopback collector is configured in this process environment.
            process.stdin.close()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=3)
            time.sleep(0.15)
            if r.get("text_only"):
                # The process can exit before the reader reaches the end of the pipe.
                if status == "completed" and not rpc.stdout_drained.wait(timeout=3):
                    raise RuntimeError("Could not finish reading Codex events for the text-only turn")
                if _tool_activity(rpc.notifications, thread_id, turn_id):
                    if status == "completed":
                        status = "turn_error"
                    raise ValueError("Text-only Codex turn emitted a tool call")
                if error_code != "blank_output":
                    messages = _messages(r, items, thread_id, turn_id)
            relevant = [x for x in collector.records
                        if x.get("turn_id") == turn_id or
                        (x.get("kind") == "transport_health" and x.get("conversation_scoped"))]
            telemetry = {"status": "captured" if relevant else "no_matching_event",
                         "skill_invocations": [x for x in relevant if x.get("kind") == "skill_invocation"],
                         "transport_health": [x for x in relevant if x.get("kind") == "transport_health"]}
            if r.get("mode") == "trigger":
                # Silence is not evidence of non-invocation: the exporter or
                # invocation event can be unavailable for this Codex build.
                triggered = _trigger_result(telemetry, r.get("skill_id") or "")
            else:
                triggered = None
        sanitized_events = [_safe_event(event) for event in (rpc.notifications if rpc else [])]
        (output / "events.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in sanitized_events), encoding="utf-8")
        _json(output / "messages.json", messages)
        response_text = _final_response(items)
        (output / "response.txt").write_text(response_text, encoding="utf-8")
        (output / "transcript.md").write_text(
            "## Eval Prompt\n\n" + prompt + "\n\n## Messages\n\n" +
            "\n\n".join(f"### {m['type']}\n\n```json\n{json.dumps(m, ensure_ascii=False, indent=2)}\n```" for m in messages),
            encoding="utf-8")
        if r.get("attach_skill") and not (output / "codex_attachment.json").exists():
            _json(output / "codex_attachment.json", {"schema_version": 1, "confirmed": None,
                  "evidence_kind": "unverified", "run_id": run_id, "thread_id": thread_id, "turn_id": turn_id,
                  "user_message_id": None, "skill": None, "source_item": None})
        status = status if status else "transport_error"
        if status == "failed" and _retryable_turn(done, thread_id, rpc.notifications):
            error_code = "transient_transport"
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            if request_started_ms is None:
                raise
            termination = exc
            request_failure = (time.monotonic_ns() // 1_000_000, "cancelled")
            error = "Codex runner interrupted during the turn"
        else:
            request_failure = ((time.monotonic_ns() // 1_000_000, "timeout") if isinstance(exc, TimeoutError)
                               else (None, "error"))
            error = str(exc)
        if request_timing is None and request_started_ms is not None:
            request_timing = _request_timing(request_started_ms, thread_id, turn_id, rpc.notification_receipts,
                                             request_failure)
        if isinstance(exc, DispatchDenied):
            error_code = "dispatch_denied"
        elif isinstance(exc, AuthorizationRequired):
            error_code = "authorization_required"
        elif isinstance(exc, VersionCheckInterrupted):
            error_code = "service_unavailable"
        if status == "running" or (r.get("text_only") and status == "completed"):
            status = "transport_error"
        if not (output / "environment.json").exists():
            _json(output / "environment.json", {"kind": "codex-app-server", "harness": "codex", "server_version": version,
                  "controlled": False, "candidate": None, "background": [], "plugins": [], "configuration_fingerprint": None})
        if not (output / "messages.json").exists():
            _json(output / "messages.json", messages)
            if dispatch is None or request_started_ms is not None:
                (output / "response.txt").write_text("", encoding="utf-8")
        if r.get("attach_skill") and not (output / "codex_attachment.json").exists():
            _json(output / "codex_attachment.json", {"schema_version": 1, "confirmed": None,
                  "evidence_kind": "unverified", "run_id": run_id, "thread_id": thread_id, "turn_id": turn_id,
                  "user_message_id": None, "skill": None, "source_item": None})
        (output / "events.jsonl").touch(exist_ok=True)
    finally:
        duration = time.monotonic() - started
        if collector:
            collector.shutdown()
            collector.server_close()
        if process:
            try:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except OSError:
                    pass
                except subprocess.TimeoutExpired:
                    pass
        if isolated_root:
            shutil.rmtree(isolated_root, ignore_errors=True)
    if request_timing is None and request_started_ms is not None:
        request_timing = _request_timing(request_started_ms, thread_id, turn_id, rpc.notification_receipts)
    if request_timing is not None and provider_digest is not None:
        request_timing["provider_digest"] = provider_digest
    _json(output / "timing.json", {"total_duration_seconds": duration, "request": request_timing})
    # A client that lost its parent before admission has no response or usage.
    # Keep the diagnostic receipt distinct from an issued turn.
    if dispatch is None or request_started_ms is not None:
        usage = _usage_report(rpc.notifications if rpc else [], thread_id, turn_id, r.get("mode"), telemetry)
        if error_code == "blank_output" and usage["executor"] is not None:
            # Preserve the observation without feeding incomplete counts
            # into resource totals or timing samples as a final reading.
            usage["partial_executor"] = usage["executor"]
            usage["executor"] = usage["root_executor"] = None
        _json(output / "usage.json", usage)
    _json(output / "telemetry.json", telemetry)
    model = r.get("model", {})
    result = {"schema_version": 1, "harness": "codex", "run_id": run_id,
              "status": status, "thread_id": thread_id, "turn_id": turn_id,
              "triggered": locals().get("triggered"),
              "attached": explicit_confirmed if r.get("attach_skill") else False,
              "error": error, "model": model, "mode": r.get("mode"), "environment": env_result,
              "evidence_hashes": {name: _sha(output / name) for name in
        ("messages.json", "response.txt", "environment.json", "events.jsonl", "telemetry.json", "usage.json", "timing.json", "transcript.md", "codex_attachment.json")
                  if (output / name).is_file()}}
    if error_code:
        result["error_code"] = error_code
    _json(output / "run.json", result)
    if termination is not None:
        raise termination
    return result


def main(argv=None):
    def handle_termination(signum, _frame):
        raise SystemExit(128 + signum)
    with runner_cli("Run a SkillCraft Codex App Server request", argv) as (request_path, dispatch):
        request = json.loads(request_path.read_text(encoding="utf-8"))
        signal.signal(signal.SIGTERM, handle_termination)
        signal.signal(signal.SIGINT, handle_termination)
        result = run_request(request, dispatch=dispatch)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
