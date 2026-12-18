"""Read completed, normal Codex turns from native local App Server history.

Read stored turns with ``thread/read`` without resuming the session.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess
import sys

try:
    import grp
except ImportError:  # pragma: no cover - non-POSIX hosts do not use Homebrew
    grp = None

from scripts.codex_runner import _Rpc


_RPC_TIMEOUT_SECONDS = 30
_MAX_RPC_LINE_BYTES = 64 * 1024 * 1024
_MAX_SESSIONS = 32
_MAX_TURNS = 2000
_MAX_ITEMS_PER_TURN = 256
_MAX_TEXT_CHARS_PER_SESSION = 24_000_000
_MAX_MESSAGE_CHARS = 2_000_000
_NORMAL_SOURCES = {"appServer", "cli", "vscode"}
_AUTOMATED_ORIGIN = re.compile(r"(?:automation|scheduled|codex[_ -]?exec|subagent|sub-agent)", re.I)
_CHILD_ENV_KEYS = ("TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE", "TERM")
_HOMEBREW_GROUP_WRITABLE = {Path("/opt/homebrew/bin"), Path("/opt/homebrew/Caskroom")}


def _bounded_int(settings, key, default, maximum):
    value = settings.get(key, default)
    if type(value) is not int or value < 1:
        raise ValueError(f"Codex history setting {key} must be a positive integer")
    return min(value, maximum)


def _thread_id(value):
    return isinstance(value, str) and 1 <= len(value) <= 128 and not any(c.isspace() for c in value)


def _readable_cwd(value, project):
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        return False
    try:
        cwd = Path(value).resolve(strict=True)
        return cwd.is_dir() and cwd.is_relative_to(project)
    except (OSError, RuntimeError):
        return False


def is_suggestion_request(text):
    """Recognize the Desktop next-message template when no trigger metadata is available."""
    prefix = ("This is an app-generated request for a suggested next user message. "
              "The user did not write this message.\n\nYour suggestion will appear in the user")
    instruction = "\nPredict the single message this user is most likely to type next"
    return text.startswith(prefix) and instruction in text


def _text_from_user(item, *, text_only=False):
    content = item.get("content")
    if not isinstance(content, list):
        return None
    parts = []
    for block in content:
        if not isinstance(block, dict):
            return None
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif text_only:
            return None
    text = "".join(parts)
    if not text.strip() or len(text) > _MAX_MESSAGE_CHARS or is_suggestion_request(text):
        return None
    return text


def _final_assistant(items):
    messages = [item for item in items if isinstance(item, dict) and item.get("type") == "agentMessage"]
    if not messages:
        return None
    final = messages[-1]
    phase = final.get("phase")
    if phase not in (None, "final_answer"):
        return None
    text = final.get("text")
    return text if isinstance(text, str) and text.strip() and len(text) <= _MAX_MESSAGE_CHARS else None


def _normal_thread(thread, requested_id, project):
    if not isinstance(thread, dict) or thread.get("id") != requested_id:
        raise ValueError("Codex returned a different thread identity; verify the native thread ID and retry")
    source = thread.get("source")
    origin = thread.get("originator")
    thread_source = thread.get("threadSource")
    if (not isinstance(source, str) or source not in _NORMAL_SOURCES
            or thread.get("parentThreadId") or thread.get("attachedToThreadId")
            or (isinstance(origin, str) and _AUTOMATED_ORIGIN.search(origin))
            or (isinstance(thread_source, str) and _AUTOMATED_ORIGIN.search(thread_source))):
        raise ValueError(
            f"Codex thread {requested_id!r} is a subagent, automated, or unsupported source; "
            "select a normal interactive Codex, CLI, or VS Code thread"
        )
    if not _readable_cwd(thread.get("cwd"), project):
        raise ValueError(
            f"Codex thread {requested_id!r} was recorded outside the selected project; "
            "choose a thread whose native working directory is inside that project"
        )
    if isinstance(thread.get("status"), dict) and thread["status"].get("type") == "active":
        raise ValueError(f"Codex thread {requested_id!r} is active; retry after it becomes idle")


def _known_codex_locations(home):
    return (
        (Path("/opt/homebrew/bin/codex"),
         (Path("/opt/homebrew/bin"), Path("/opt/homebrew/Caskroom/codex"))),
        (Path("/usr/local/bin/codex"),
         (Path("/usr/local/bin"), Path("/usr/local/Cellar/codex"),
          Path("/usr/local/Caskroom/codex"))),
        (Path("/usr/bin/codex"), (Path("/usr/bin"),)),
        (home / ".local/bin/codex", (home / ".local/bin",)),
    )


def _safe_path_permissions(path):
    try:
        metadata = path.stat()
    except OSError:
        return False
    mode = metadata.st_mode
    owner = metadata.st_uid
    if owner not in {0, os.getuid()}:
        return False
    if mode & stat.S_IWOTH:
        return False
    if mode & stat.S_IWGRP:
        if (sys.platform != "darwin" or grp is None or path not in _HOMEBREW_GROUP_WRITABLE
                or owner != os.getuid()):
            return False
        try:
            if grp.getgrgid(metadata.st_gid).gr_name != "admin":
                return False
        except KeyError:
            return False
    return True


def _safe_install_root(root):
    current = root
    while True:
        if not _safe_path_permissions(current):
            return False
        if current == Path("/"):
            return True
        current = current.parent


def _safe_install_tree(binary, root):
    """Reject install trees with world-writable or unexpected group-writable paths."""
    current = binary
    while True:
        if not _safe_path_permissions(current):
            return False
        if current == root:
            return True
        if root not in current.parents:
            return False
        current = current.parent


def _discovered_codex_binary(home):
    for entrypoint, allowed_roots in _known_codex_locations(home):
        source_root = entrypoint.parent
        try:
            if source_root.resolve(strict=True) != source_root or not _safe_install_root(source_root):
                continue
        except (OSError, RuntimeError):
            continue
        for root in allowed_roots:
            try:
                if root.resolve(strict=True) != root or not _safe_install_root(root):
                    continue
                binary = entrypoint.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if (not binary.is_file() or not os.access(binary, os.X_OK)
                    or not binary.is_relative_to(root)
                    or not _safe_install_tree(binary, root)):
                continue
            return binary
    return None


def _codex_profile(settings, project):
    home = Path.home().resolve(strict=True)
    project = project.resolve(strict=True)
    configured = settings.get("codex_home")
    profile = Path(configured).expanduser() if configured is not None else home / ".codex"
    if not profile.is_absolute():
        raise ValueError("Codex history setting codex_home must be a canonical absolute profile directory")
    try:
        canonical = profile.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Codex history setting codex_home must be an existing canonical profile directory") from exc
    if profile != canonical or not canonical.is_dir():
        raise ValueError("Codex history setting codex_home must be an existing canonical profile directory")
    if project != home and canonical.is_relative_to(project):
        raise ValueError("Codex history profile must be outside the selected project")
    return home, canonical


def _open_server(project, settings):
    project = project.resolve(strict=True)
    home, codex_home = _codex_profile(settings, project)
    binary = settings.get("binary")
    if "binary" in settings:
        if not isinstance(binary, str) or not Path(binary).expanduser().is_absolute():
            raise ValueError("Codex history requires an absolute configured executable path")
    else:
        binary = _discovered_codex_binary(home)
    if not binary or not Path(binary).expanduser().is_file():
        raise RuntimeError("Codex CLI was not found; configure binary or install Codex CLI")
    binary = Path(binary).expanduser().resolve(strict=True)
    if "binary" not in settings and project != home and binary.is_relative_to(project):
        raise RuntimeError("Codex CLI discovery selected an executable inside the project")
    env = {key: os.environ[key] for key in _CHILD_ENV_KEYS if os.environ.get(key)}
    env.update({"HOME": str(home), "CODEX_HOME": str(codex_home), "PATH": os.defpath})
    process = subprocess.Popen(
        [str(binary), "app-server", "--listen", "stdio://"], cwd=project,
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    try:
        rpc = _Rpc(process, project, response_limit=_MAX_RPC_LINE_BYTES)
        rpc.request("initialize", {
            "clientInfo": {"name": "skillcraft-history", "title": "SkillCraft history reader", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }, timeout=_RPC_TIMEOUT_SECONDS)
        process.stdin.write('{"method":"initialized","params":{}}\n')
        process.stdin.flush()
        return process, rpc
    except Exception:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
        raise


def _selected_turns(thread, targets, max_turns, thread_id):
    turns = thread.get("turns")
    if not isinstance(turns, list):
        raise RuntimeError("Codex app-server did not return native thread turns")
    if len(turns) > _MAX_TURNS:
        raise ValueError(f"Codex thread {thread_id!r} exceeds the 2,000-turn native read limit")
    if not targets and len(turns) > max_turns:
        raise ValueError(
            f"Codex thread {thread_id!r} exceeds max_turns={max_turns}; "
            "raise the bounded limit explicitly to read it"
        )
    selected = turns
    if targets:
        by_id = {turn.get("id"): index for index, turn in enumerate(turns) if isinstance(turn, dict)}
        indexes = set()
        for target in targets:
            index = by_id.get(target)
            if index is None:
                continue
            indexes.add(index)
            for prior in range(index - 1, -1, -1):
                if turns[prior].get("status") == "completed":
                    indexes.add(prior)
                    break
        selected = [turns[index] for index in sorted(indexes)]
    if len(selected) > max_turns:
        raise ValueError(f"Codex thread {thread_id!r} selected turns exceed max_turns={max_turns}")
    return selected


def _owner_inputs(thread, targets, max_turns, thread_id):
    turns = thread.get("turns")
    if not isinstance(turns, list):
        raise RuntimeError("Codex app-server did not return native thread turns")
    if len(turns) > _MAX_TURNS:
        raise ValueError(f"Codex thread {thread_id!r} exceeds the 2,000-turn native read limit")
    indexes = {}
    for index, turn in enumerate(turns):
        if not isinstance(turn, dict) or not _thread_id(turn.get("id")):
            raise ValueError("Codex thread contains an invalid native turn ID")
        if turn["id"] in indexes:
            raise ValueError("Codex thread contains duplicate native turn IDs")
        indexes[turn["id"]] = index
    matched_targets = targets.intersection(indexes)
    if targets and not matched_targets:
        return [], set()
    start = min((indexes[target] for target in matched_targets), default=0)

    tail = turns[start:]
    if len(tail) > max_turns:
        raise ValueError(
            f"Codex thread {thread_id!r} owner-input tail exceeds max_turns={max_turns}; "
            "raise the bounded limit explicitly to read it"
        )
    result = []
    chars_read = 0
    for turn in tail:
        items = turn.get("items")
        if not isinstance(items, list) or len(items) > _MAX_ITEMS_PER_TURN:
            raise ValueError("Codex owner-input tail contains an incomplete native item list")
        if any(not isinstance(item, dict) or not isinstance(item.get("type"), str) for item in items):
            raise ValueError("Codex owner-input tail contains a malformed native item")
        users = [item for item in items if item["type"] == "userMessage"]
        if not items or turn.get("status") != "completed":
            result.append({"turn": turn["id"], "text": None})
        else:
            for user in users:
                text = _text_from_user(user, text_only=True)
                if text is not None:
                    chars_read += len(text)
                    if chars_read > _MAX_TEXT_CHARS_PER_SESSION:
                        raise ValueError(
                            f"Codex thread {thread_id!r} exceeds the bounded text-read limit; "
                            "select fewer turns or split the request"
                        )
                result.append({"turn": turn["id"], "text": text})
    return result, matched_targets


def read_codex_history(project: Path, session_ids: list[str], settings: dict, *, turn_ids=(),
                       scope_check=None, include_owner_input=False) -> list[dict]:
    """Return completed normal Codex turns for exact native thread IDs.

    ``settings`` accepts optional ``codex_home``, ``binary``, ``max_sessions``
    and ``max_turns``. ``turn_ids`` narrows item hydration to exact requested
    turn IDs plus prior completed context. ``include_owner_input`` adds raw
    owner input from the earliest selected turn through the thread tail.
    Reads stay local to App Server.
    """
    if not isinstance(settings, dict):
        raise ValueError("Codex history settings must be an object")
    try:
        project = Path(project).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError) as exc:
        raise ValueError("The selected Codex project must be an existing directory") from exc
    if not project.is_dir():
        raise ValueError("The selected Codex project must be an existing directory")
    if not isinstance(session_ids, list) or not session_ids:
        raise ValueError("Select one or more exact native Codex thread IDs")
    max_sessions = _bounded_int(settings, "max_sessions", 8, _MAX_SESSIONS)
    max_turns = _bounded_int(settings, "max_turns", 500, _MAX_TURNS)
    if len(session_ids) > max_sessions:
        raise ValueError(f"Select at most {max_sessions} Codex threads per history read")
    if any(not _thread_id(value) for value in session_ids) or len(set(session_ids)) != len(session_ids):
        raise ValueError("Codex thread IDs must be unique non-empty native IDs")
    if not isinstance(turn_ids, (list, tuple, set)) or any(not _thread_id(value) for value in turn_ids):
        raise ValueError("Selected Codex turn IDs must be native turn IDs")
    if type(include_owner_input) is not bool:
        raise ValueError("include_owner_input must be a boolean")
    targets = set(turn_ids)

    process, rpc = _open_server(project, settings)
    results = []
    matched_owner_targets = set()
    try:
        chars_read = 0
        for native_id in session_ids:
            for include_turns in ((False, True) if scope_check else (True,)):
                reply = rpc.request("thread/read", {"threadId": native_id, "includeTurns": include_turns},
                                    timeout=_RPC_TIMEOUT_SECONDS)
                thread = reply.get("thread") if isinstance(reply, dict) and isinstance(reply.get("thread"), dict) else reply
                _normal_thread(thread, native_id, project)
                if scope_check:
                    scope_check(Path(thread['cwd']).resolve(strict=True))
            if include_owner_input:
                owner_inputs, matched = _owner_inputs(thread, targets, max_turns, native_id)
                matched_owner_targets.update(matched)
            else:
                owner_inputs = None
            turns = _selected_turns(thread, targets, max_turns, native_id)
            output_turns = []
            chars_read = sum(len(item["text"]) for item in owner_inputs or ()
                             if item["text"] is not None)
            if chars_read > _MAX_TEXT_CHARS_PER_SESSION:
                raise ValueError(
                    f"Codex thread {native_id!r} exceeds the bounded text-read limit; "
                    "select fewer turns or split the request"
                )
            for turn in turns:
                if turn.get("status") != "completed":
                    continue
                items = turn["items"]
                if not isinstance(items, list) or len(items) > _MAX_ITEMS_PER_TURN:
                    continue
                users = [item for item in items if isinstance(item, dict) and item.get("type") == "userMessage"]
                if len(users) != 1:
                    continue
                user_text = _text_from_user(users[0])
                assistant_text = _final_assistant(items)
                if user_text is None or assistant_text is None:
                    continue
                chars_read += len(user_text) + len(assistant_text)
                if chars_read > _MAX_TEXT_CHARS_PER_SESSION:
                    raise ValueError(
                        f"Codex thread {native_id!r} exceeds the bounded text-read limit; "
                        "select fewer turns or split the request"
                    )
                output_turns.append({"id": turn["id"], "user": user_text, "assistant": assistant_text})
            result = {"session": native_id, "turns": output_turns}
            if include_owner_input:
                result["owner_inputs"] = owner_inputs
            results.append(result)
        if include_owner_input and targets - matched_owner_targets:
            raise ValueError("Codex thread did not contain every selected native turn ID")
    finally:
        try:
            process.terminate()
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        except OSError:
            pass
    return results
