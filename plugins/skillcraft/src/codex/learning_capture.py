#!/usr/bin/env python3
"""Collect SkillCraft evidence from trusted Codex hook events."""

import fcntl
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit

SUBPROCESS_TIMEOUT_SECONDS = 4
RECONCILE_TIMEOUT_SECONDS = 1.25
DIAGNOSTIC_BYTES = 128 * 1024
RECOVERY_STATUSES = {
    'event_rejected', 'transcript_unavailable', 'policy_inactive', 'transcript_rejected',
    'scan_pending', 'reconciled', 'recovered', 'skipped',
}


def diagnostic(project, stage, reason, **counts):
    """Record only controlled labels and numeric counters, never hook arguments."""
    data = os.environ.get('PLUGIN_DATA')
    if not data:
        print(f'SkillCraft Codex capture: {stage}/{reason}', file=sys.stderr)
        return
    try:
        record = {
            'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'scope': hashlib.sha256(os.fsencode(Path(project).resolve())).hexdigest() if project else None,
            'stage': stage, 'reason': reason, **counts,
        }
        directory = Path(data).resolve() / 'learning-capture'
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if directory.is_symlink():
            raise OSError('Unsafe capture directory')
        path = directory / 'diagnostics.jsonl'
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise OSError('Unsafe diagnostic file')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.fstat(fd).st_size >= DIAGNOSTIC_BYTES:
                os.ftruncate(fd, 0)
            os.write(fd, (json.dumps(record, separators=(',', ':')) + '\n').encode())
        finally:
            os.close(fd)
    except (OSError, RuntimeError, ValueError):
        print(f'SkillCraft Codex capture: {stage}/{reason}', file=sys.stderr)

INSPECTION_OUTPUT_LIMIT = 8192  # Keep in sync with learning_native_inspection.MAX_RECEIPT.


def read_state(path, project=None):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(value, dict):
            return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    if project:
        diagnostic(project, 'hook', 'state_unavailable')
    return {}


def write_state(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix='.last-assistant-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def python_executable(plugin_root):
    configured = os.environ.get('SKILLCRAFT_VENV')
    if configured:
        candidate = Path(configured) / 'bin/python'
        return str(candidate) if candidate.is_file() else None
    xdg_data = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share'))
    candidates = [
        plugin_root / 'skills/skillcraft/.venv/bin/python',
        xdg_data / 'skillcraft/venv/bin/python',
        Path.home() / '.local/share/skillcraft/venv/bin/python',
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    # Desktop can run the hook with Apple's Python 3.9, even when a newer
    # Python comes first in the user's interactive shell.
    return sys.executable if sys.version_info >= (3, 11) else None


def inventory(python, script, project, *, activate=False, model=None):
    args = ['native-inventory', project, 'codex', '--include-home'] if activate else ['inventory', project]
    if activate:
        args.extend(('--codex-home', str(codex_profile().resolve())))
    if activate and model:
        args.extend(('--model', model))
    return run_capture(python, script, project, args, 'inventory', SUBPROCESS_TIMEOUT_SECONDS)


def run_capture(python, script, project, args, stage, timeout, *, payload=None, receipt=False):
    environment = os.environ.copy()
    if receipt:
        environment['SKILLCRAFT_CAPTURE_RECEIPT'] = '1'
    try:
        result = subprocess.run(
            [python, '-B', str(script), *args],
            cwd=project, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=True, text=True, env=environment,
            **({'input': json.dumps(payload)} if payload is not None else {}),
        )
        return json.loads(result.stdout) if result.stdout else True
    except subprocess.TimeoutExpired:
        diagnostic(project, stage, 'timeout')
    except subprocess.CalledProcessError:
        diagnostic(project, stage, 'nonzero_exit')
    except OSError:
        diagnostic(project, stage, 'launch_failed')
    except (ValueError, subprocess.SubprocessError):
        diagnostic(project, stage, 'invalid_receipt')
    return None


def codex_profile():
    configured_home = os.environ.get('CODEX_HOME')
    return Path(configured_home).expanduser() if configured_home else Path.home() / '.codex'


def installed_user_plugin(plugin_root):
    codex_home = codex_profile()
    packaged_root = Path(__file__).resolve().parents[2]
    return (codex_home.is_absolute() and plugin_root == packaged_root and bool(os.environ.get('PLUGIN_DATA'))
            and packaged_root.is_relative_to((codex_home / 'plugins/cache').resolve()))


def start_scheduler_lifecycle(script):
    if sys.platform != 'darwin' or not script.is_file():
        return
    import pwd

    # Do not resolve an interpreter through the project or its environment.
    try:
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return
    candidates = (
        home / '.local/share/skillcraft/venv/bin/python',
        Path('/opt/homebrew/bin/python3'), Path('/usr/local/bin/python3'), Path('/usr/bin/python3'),
    )
    python = next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)
    if python is None:
        return
    env = {key: os.environ[key] for key in (
        'HOME', 'CODEX_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME',
    ) if key in os.environ}
    env['PATH'] = '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin'
    try:
        subprocess.Popen([str(python), '-I', '-S', '-B', str(script), 'codex'], cwd='/', env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        # A failed scheduler check must leave normal Learning capture available.
        pass


def native_model(path, session, turn):
    if not isinstance(path, str):
        return None
    try:
        with Path(path).open('rb') as stream:
            first = json.loads(stream.readline(65536))
            if first.get('type') != 'session_meta' or first.get('payload', {}).get('id') != session:
                return None
            offset = stream.tell()
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(offset, size - 1024 * 1024))
            if stream.tell() > offset:
                stream.readline()
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get('type') != 'turn_context':
                    continue
                payload = entry.get('payload')
                if isinstance(payload, dict) and payload.get('turn_id') == turn:
                    model = payload.get('model')
                    return model if isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9._-]{1,160}', model) else None
    except (OSError, ValueError, AttributeError):
        pass
    return None


def observe(python, script, payload):
    project = payload['project']
    roles = {'user': 'prompt', 'assistant': 'stop', 'abandoned': 'abandon'}
    stage = roles.get(payload.get('role'), 'orphan_stop')
    result = run_capture(python, script, project, ['observe'], stage, SUBPROCESS_TIMEOUT_SECONDS,
                         payload=payload, receipt=True)
    if isinstance(result, dict):
        if result.get('inserted') is False and payload.get('role') != 'abandoned':
            diagnostic(project, stage, 'not_inserted')
            return False
        if result.get('status') in {'recovered', 'skipped'}:
            diagnostic(project, stage, result['status'])
    return result is not None


def reconcile(python, script, project, event):
    transcript = event.get('transcript_path')
    session = event.get('session_id')
    if not isinstance(session, str) or not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', session):
        return None
    if not isinstance(transcript, str):
        diagnostic(project, 'reconcile', 'transcript_unavailable')
        return None
    if not Path(transcript).is_relative_to(codex_profile().resolve() / 'sessions'):
        diagnostic(project, 'reconcile', 'transcript_rejected')
        return None
    # Send the verified event fields only. Prompt and answer come from the rollout.
    envelope = {key: event[key] for key in ('cwd', 'session_id', 'turn_id', 'hook_event_name', 'transcript_path',
                                            'stop_hook_active', 'agent_id', 'agent_type') if key in event}
    result = run_capture(python, script, project, ['observe'], 'reconcile', RECONCILE_TIMEOUT_SECONDS,
                         payload={'project': project, 'desktop_reconcile': envelope}, receipt=True)
    if not isinstance(result, dict):
        return {'status': 'scan_pending'}
    status = result.get('status')
    if status in RECOVERY_STATUSES and (status != 'reconciled' or result.get('recovered') or result.get('skipped')):
        counts = {key: result[key] for key in ('recovered', 'skipped', 'attachments')
                  if type(result.get(key)) is int and result[key] >= 0}
        diagnostic(project, 'reconcile', status, **counts)
    return result


def enabled(project, *, automation=False):
    directory = Path(project).resolve()
    for root in (directory, *directory.parents):
        path = root / '.skillcraft/learning.json'
        if not path.exists():
            continue
        if path.is_symlink() or path.parent.is_symlink():
            return False
        try:
            config = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return False
        sources = config.get('sources', ['sessions', 'evals']) if isinstance(config, dict) else []
        return (isinstance(config, dict) and config.get('schema_version') == 1
                and config.get('enabled') is True and isinstance(sources, list) and 'sessions' in sources
                and (not automation or isinstance(config.get('automation'), dict)))
    return False


def command_skill_path(item, cwd, candidates):
    parts = item.get('parsed_cmd') or []
    if not isinstance(parts, list):
        return None
    if len(parts) == 1 and parts[0]['type'] == 'read':
        return (cwd / parts[0]['path']).resolve()

    # A wrapper may hide the read from the command parser. The actual
    # arguments and the parser's source text can still name the file.
    command = item.get('command')
    arguments = set(command[1:]) if isinstance(command, list) else set()
    for part in parts:
        source = part.get('cmd')
        if not isinstance(source, str):
            continue
        try:
            arguments.update(shlex.split(source, comments=True))
        except ValueError:
            continue
    paths = set()
    for argument in arguments:
        path = Path(argument)
        if path.name == 'SKILL.md':
            resolved = (cwd / path).resolve()
            if resolved in candidates:
                paths.add(resolved)
    return next(iter(paths)) if len(paths) == 1 else None


def confirmed_reads(path, session, turn, versions):
    if not isinstance(path, str) or not versions:
        return []
    matches = {}
    expected = {}
    for version in versions:
        expected.setdefault(version['hash'], {})[Path(version['path'])] = version
    # Native completion records include their own thread and turn identifiers.
    try:
        transcript = Path(path)
        if not transcript.is_file():
            return []
        with transcript.open('rb') as stream:
            size = stream.seek(0, os.SEEK_END)
            if size > 8 * 1024 * 1024:
                stream.seek(-8 * 1024 * 1024, os.SEEK_END)
                stream.readline()
            else:
                stream.seek(0)
            lines = stream.read(8 * 1024 * 1024).splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
            payload = row['payload']
            if (row['type'] != 'event_msg' or payload['type'] != 'item_completed'
                    or payload['thread_id'] != session or payload['turn_id'] != turn):
                continue
            item = payload['item']
            if item['type'] != 'CommandExecution' or item['status'] != 'completed' or item['exit_code'] != 0:
                continue
            cwd = urlsplit(item['cwd'])
            if cwd.scheme not in {'', 'file'} or cwd.netloc not in {'', 'localhost'} or not cwd.path.startswith('/'):
                continue
            output = item['aggregated_output']
            if not isinstance(output, str):
                continue
            candidates = expected.get(hashlib.sha256(output.encode()).hexdigest())
            if candidates:
                source = command_skill_path(item, Path(unquote(cwd.path)), candidates)
                if source in candidates:
                    matches[source] = candidates[source]
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            continue
    return list(matches.values())


def tool_state_path(state_path, turn):
    key = hashlib.sha256(turn.encode()).hexdigest()
    return state_path.with_name(f'{state_path.stem}.{key}.tools.json')


def native_command_evidence(row, payload, item):
    """Return bounded command evidence only when its completion interval is ordered."""
    command = item.get('command')
    output = item.get('aggregated_output')
    exit_code = item.get('exit_code')
    cwd = item.get('cwd')
    duration = item.get('duration')
    started_at_ms = payload.get('started_at_ms')
    timestamp = row.get('timestamp')
    status = item.get('status')
    if (status not in {'completed', 'failed'} or type(exit_code) is not int
            or status == 'failed' and exit_code == 0
            or not isinstance(command, (str, list))
            or isinstance(command, str) and len(command) > 8192
            or isinstance(command, list) and (not command or not all(isinstance(part, str) for part in command)
                                             or sum(map(len, command)) > 8192)
            or not isinstance(output, str) or not isinstance(cwd, str)
            or type(started_at_ms) is not int or not isinstance(timestamp, str)
            or not isinstance(duration, dict)):
        return None
    seconds, nanos = duration.get('secs'), duration.get('nanos')
    if (type(seconds) is not int or type(nanos) is not int or seconds < 0
            or not 0 <= nanos < 1_000_000_000):
        return None
    duration_ns = seconds * 1_000_000_000 + nanos
    if duration_ns <= 0:
        return None
    try:
        completed_at = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        if completed_at.tzinfo is None:
            return None
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        delta = completed_at - epoch
        end = ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000
        start = end - duration_ns
        native_start_ms = start // 1_000_000
        if start <= 0 or abs(native_start_ms - started_at_ms) > 1:
            return None
        if not cwd.startswith('/'):
            parsed_cwd = urlsplit(cwd)
            if (parsed_cwd.scheme != 'file' or parsed_cwd.netloc not in {'', 'localhost'}
                    or not parsed_cwd.path.startswith('/') or parsed_cwd.query or parsed_cwd.fragment):
                return None
            cwd = unquote(parsed_cwd.path)
    except (OverflowError, TypeError, ValueError):
        return None
    parts = [command] if isinstance(command, str) else command
    inspection = exit_code == 0 and any('verify-artifact' in part for part in parts)
    limit = INSPECTION_OUTPUT_LIMIT if inspection else 512
    return {
        'command': command,
        'output': output[:limit],
        **({'output_truncated': len(output) > limit} if inspection else {}),
        'exit_code': exit_code,
        'start': start,
        'end': end,
        'cwd': cwd,
        'cwd_explicit': True,
    }


def merge_tool_event(previous, incoming):
    """Merge a hook status without retaining command evidence across conflicts."""
    merged = {**previous, **incoming}
    prior_command = previous.get('native_command')
    next_command = incoming.get('native_command')
    command_tools = {'command', 'exec', 'bash', 'shell'}
    compatible = (previous.get('id') == incoming.get('id')
                  and isinstance(previous.get('tool'), str)
                  and previous['tool'].lower() in command_tools
                  and isinstance(incoming.get('tool'), str)
                  and incoming['tool'].lower() in command_tools)
    command = prior_command or next_command
    if compatible and command and (not prior_command or not next_command or prior_command == next_command):
        outcome = 'ok' if command['exit_code'] == 0 else 'error'
        compatible = all(event.get('status') in {outcome, 'unknown'} for event in (previous, incoming))
    else:
        compatible = False
    if compatible:
        merged['native_command'] = command
    else:
        merged.pop('native_command', None)
    return merged


def post_tool_use(event, state_path, turn, state):
    if not state_path or state.get('pending_turn') != turn or event.get('agent_id') or event.get('agent_type'):
        return
    tool, identity = event.get('tool_name'), event.get('tool_use_id')
    if (not isinstance(tool, str) or not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,96}', tool)
            or not isinstance(identity, str) or not 0 < len(identity) <= 256):
        return
    result = event.get('tool_response')
    status = 'unknown'
    if isinstance(result, dict):
        if result.get('isError') is True:
            status = 'error'
        elif type(result.get('exit_code')) is int and tool == 'Bash':
            status = 'ok' if result['exit_code'] == 0 else 'error'
    path = tool_state_path(state_path, turn)
    lock_path = path.with_suffix('.lock')
    try:
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = read_state(path)
            if read_state(state_path).get('pending_turn') == turn and (identity in data or len(data) < 128):
                sample = {'id': identity, 'tool': tool, 'status': status, 'completed': True}
                previous = data.setdefault(identity, sample)
                if isinstance(previous, dict) and (previous.get('tool'), previous.get('status')) != (tool, status):
                    previous['native_conflict'] = True
                write_state(path, data)
    except OSError:
        diagnostic(event.get('cwd'), 'tool', 'state_unavailable')


def discard_tool_state(state_path, turn):
    if state_path and isinstance(turn, str):
        path = tool_state_path(state_path, turn)
        try:
            path.unlink(missing_ok=True)
            path.with_suffix('.lock').unlink(missing_ok=True)
        except OSError:
            pass


def completed_tool_events(path, session, turn):
    """Return minimal native tool outcomes for exactly one completed Codex turn."""
    if not isinstance(path, str):
        return []
    try:
        transcript = Path(path)
        if not transcript.is_file():
            return []
        with transcript.open('rb') as stream:
            size = stream.seek(0, os.SEEK_END)
            if size > 8 * 1024 * 1024:
                stream.seek(-8 * 1024 * 1024, os.SEEK_END)
                stream.readline()
            else:
                stream.seek(0)
            lines = stream.read(8 * 1024 * 1024).splitlines()
    except OSError:
        return []

    statuses = {'ok', 'error', 'unknown', 'timeout', 'denied', 'unavailable'}
    events = {}
    command_intervals = {}
    invalid_command_order = False
    conversational_items = {'AgentMessage', 'UserMessage', 'Reasoning', 'Plan'}
    for line in lines:
        try:
            row = json.loads(line)
            payload = row.get('payload', {})
            if (row.get('type') != 'event_msg' or payload.get('type') != 'item_completed'
                    or payload.get('thread_id') != session or payload.get('turn_id') != turn):
                continue
            item = payload.get('item')
            if not isinstance(item, dict):
                invalid_command_order = True
                continue
            item_type = item.get('type')
            if not isinstance(item_type, str) or item_type not in {
                'CommandExecution', 'McpToolCall', 'ToolCall', 'DynamicToolCall', 'FileChange',
            }:
                # FileChange and new item types may hide a later write.
                invalid_command_order |= not isinstance(item_type, str) or item_type not in conversational_items
                continue
            tool = {'CommandExecution': 'command', 'McpToolCall': 'mcp',
                    'FileChange': 'file_change'}.get(item_type, 'tool')
            event_id = item.get('id')
            if not isinstance(event_id, str) or not 0 < len(event_id) <= 256:
                invalid_command_order = True
                continue
            native_status = item.get('status')
            status_name = native_status if isinstance(native_status, str) else ''
            status = status_name if status_name in statuses else 'unknown'
            if (item_type == 'McpToolCall' and status_name == 'completed' and item.get('error') is None
                    and isinstance(result := item.get('result'), dict) and isinstance(result.get('content'), list)
                    and type(result.get('isError', False)) is bool):
                # Codex uses an explicit terminal status for an MCP response.
                # The event still invalidates attribution if a write precedes it.
                status = 'error' if result.get('isError') is True else 'ok'
            elif status == 'unknown' and status_name in {'failed', 'failure'}:
                status = 'error'
            elif status == 'unknown' and status_name in {'timed_out', 'timeout'}:
                status = 'timeout'
            elif status == 'unknown' and status_name in {'rejected', 'denied'}:
                status = 'denied'
            elif status == 'unknown' and status_name in {'not_available', 'unavailable'}:
                status = 'unavailable'
            # A zero exit code is not a success signal. A nonzero native exit
            # code is an explicit failure outcome when no status says otherwise.
            if status == 'unknown' and type(item.get('exit_code')) is int and item['exit_code'] != 0:
                status = 'error'
            event = {'id': event_id, 'tool': tool, 'status': status, 'completed': True}
            if status in {'denied', 'unavailable'}:
                event['countable'] = False
            if item_type == 'FileChange':
                # The write breaks independent command attribution, even
                # though the operation itself is useful as an observation.
                invalid_command_order = True
                if status_name == 'completed':
                    event['status'] = 'ok'
                    changes = item.get('changes')
                    if isinstance(changes, dict) and len(changes) == 1:
                        file = next(iter(changes))
                        if isinstance(file, str) and file.startswith('/') and len(file) <= 512:
                            event['target'] = [file]
            elif item_type == 'McpToolCall':
                operation, server, args = item.get('tool'), item.get('server'), item.get('arguments')
                result = item.get('result')
                if isinstance(result, dict):
                    sample = result.get('structuredContent')
                    if isinstance(sample, dict):
                        encoded = json.dumps(sample)
                        if len(encoded) <= 8192:
                            event['result_sample'] = encoded
                    elif (isinstance(content := result.get('content'), list) and len(content) == 1
                          and isinstance(content[0], dict) and isinstance(content[0].get('text'), str)
                          and len(content[0]['text']) <= 8192):
                        event['result_sample'] = content[0]['text']
                if isinstance(operation, str) and len(operation) <= 80:
                    event['native_operation'] = operation
                if isinstance(server, str) and isinstance(args, dict):
                    for field in ('page_id', 'issue_id', 'issue_key', 'presentation_id', 'path'):
                        target = args.get(field)
                        if isinstance(target, (str, int)) and len(str(target)) <= 512:
                            identity = [server]
                            if field == 'path':
                                identity.extend(args.get(name, '') for name in ('owner', 'repo', 'ref'))
                            event['target'] = [*identity[:3], str(target)]
                            break
            if item_type == 'CommandExecution':
                command = item.get('command')
                if (isinstance(command, str) and len(command) <= 8192
                        or isinstance(command, list) and len(command) <= 128
                        and all(isinstance(part, str) for part in command) and sum(map(len, command)) <= 8192):
                    event['command_sample'] = {'command': command, 'cwd': item.get('cwd'),
                                               'exit_code': item.get('exit_code')}
                    if isinstance(output := item.get('aggregated_output'), str):
                        event['command_sample']['output'] = output[-512:]
                evidence = native_command_evidence(row, payload, item)
                if evidence is None:
                    invalid_command_order = True
                else:
                    event['native_command'] = evidence
                    interval = (evidence['start'], evidence['end'])
                    if event_id in command_intervals:
                        invalid_command_order = True
                    command_intervals[event_id] = interval
            previous = events.get(event_id)
            if previous and previous != event:
                conflict = {**event, 'tool': 'tool', 'status': 'unknown'}
                for field in ('native_command', 'command_sample', 'target', 'native_operation', 'result_sample'):
                    conflict.pop(field, None)
                conflict['countable'] = False
                events[event_id] = conflict
                invalid_command_order = True
            else:
                events[event_id] = event
        except (AttributeError, KeyError, TypeError, ValueError):
            invalid_command_order = True
            continue
    ordered_intervals = list(command_intervals.values())
    if any(left[1] > right[0] for left, right in zip(ordered_intervals, ordered_intervals[1:])):
        invalid_command_order = True
    for event in events.values():
        if invalid_command_order:
            event.pop('native_command', None)
        elif 'native_command' in event:
            # Inspection uses the prefix. Test summaries are at the end and
            # must stay separate from the ordered evidence used for proof.
            sample = event.get('command_sample', {})
            if sample.get('output') == event['native_command']['output']:
                event.pop('command_sample', None)
            elif 'output' in sample:
                event['command_sample'] = {'output': sample['output']}
    return list(events.values())


def completed_model_steps(path, session, turn):
    """Infer a conservative lower bound from older Codex rollout records.

    Rollout files are a private, versioned format. Fail closed when the file
    is unavailable or the turn has an explicit abort marker.
    """
    if not isinstance(path, str):
        return None
    try:
        transcript = Path(path)
        if not transcript.is_file():
            return None
        with transcript.open('rb') as stream:
            size = stream.seek(0, os.SEEK_END)
            if size > 8 * 1024 * 1024:
                stream.seek(-8 * 1024 * 1024, os.SEEK_END)
                stream.readline()
            else:
                stream.seek(0)
            lines = stream.read(8 * 1024 * 1024).splitlines()
    except OSError:
        return None

    saw_completed_message = False
    for line in lines:
        try:
            row = json.loads(line)
            payload = row.get('payload', {})
            if (row.get('type') != 'event_msg' or payload.get('thread_id') != session
                    or payload.get('turn_id') != turn):
                continue
            if payload.get('type') in {'turn_aborted', 'turn_failed', 'turn_interrupted'}:
                return None
            if payload.get('type') != 'item_completed':
                continue
            item = payload.get('item')
            if not isinstance(item, dict) or item.get('type') != 'AgentMessage':
                continue
            saw_completed_message = True
            # An AgentMessage does not prove a one-to-one model-call boundary.
            # Older runtimes lack PostModelRequest IDs, so use one lower-bound
            # step instead of counting message parts.
        except (AttributeError, TypeError, ValueError):
            continue
    return 1 if saw_completed_message else None


def aborted_turn(path, session, turn):
    if not isinstance(path, str):
        return False
    try:
        transcript = Path(path)
        if not transcript.is_file():
            return False
        with transcript.open('rb') as stream:
            try:
                first = json.loads(stream.readline(65536))
                header_matches = first.get('type') == 'session_meta' and first.get('payload', {}).get('id') == session
            except (AttributeError, ValueError):
                header_matches = False
            size = stream.seek(0, os.SEEK_END)
            if size > 8 * 1024 * 1024:
                stream.seek(-8 * 1024 * 1024, os.SEEK_END)
                stream.readline()
            else:
                stream.seek(0)
            lines = stream.read(8 * 1024 * 1024).splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            row = json.loads(line)
            payload = row.get('payload', {})
            if (row.get('type') != 'event_msg' or payload.get('turn_id') != turn
                    or payload.get('type') != 'turn_aborted'):
                continue
            if payload.get('thread_id') == session:
                return True
            # Recent rollouts bind a root interrupt to the file's session
            # header instead of repeating the thread ID on the event.
            if 'thread_id' not in payload and header_matches and payload.get('root_turn_id') == turn:
                return True
        except (AttributeError, TypeError, ValueError):
            continue
    return False


def completed_model_request(event, project, session, turn, state_path, state):
    """Persist successful main-thread model request IDs, without response text."""
    if (event.get('hook_event_name') != 'PostModelRequest'
            or event.get('status') != 'completed'
            or event.get('kind') != 'sampling'
            or event.get('agent_id') or event.get('agent_type')
            or state.get('pending_turn') != turn):
        return
    request_id = event.get('request_id')
    if not isinstance(request_id, str) or not request_id:
        return
    requests = state.get('completed_model_requests', {})
    requests = requests if isinstance(requests, dict) else {}
    turn_requests = requests.get(turn, [])
    turn_requests = [item for item in turn_requests if isinstance(item, str)] if isinstance(turn_requests, list) else []
    if request_id in turn_requests:
        return
    requests = {turn: [*turn_requests, request_id]}
    write_state(state_path, {**state, 'completed_model_requests': requests})


def main():
    try:
        event = json.load(sys.stdin)
    except (ValueError, OSError):
        diagnostic(None, 'hook', 'invalid_payload')
        return 0
    if not isinstance(event, dict):
        diagnostic(None, 'hook', 'invalid_payload')
        return 0
    if os.environ.get('SKILLCRAFT_LEARNING_INTERNAL') == '1':
        return 0
    try:
        return capture(event)
    except Exception:
        project = event.get('cwd')
        diagnostic(project if isinstance(project, str) else None, 'hook', 'capture_failed')
        return 0


def capture(event):
    plugin_root = Path(os.environ.get('PLUGIN_ROOT') or Path(__file__).resolve().parents[2]).resolve()
    script = plugin_root / 'skills/skillcraft/scripts/learning.py'
    project = event.get('cwd')
    session = event.get('session_id')
    turn = event.get('turn_id')
    event_name = event.get('hook_event_name')
    if not isinstance(project, str) or not isinstance(session, str) or (event_name != 'SessionStart' and not isinstance(turn, str)):
        diagnostic(None, 'hook', 'invalid_payload')
        return 0
    if not script.is_file():
        diagnostic(project, 'hook', 'script_unavailable')
        return 0
    data_root = os.environ.get('PLUGIN_DATA')
    data_dir = Path(data_root).resolve() if data_root else None
    session_key = hashlib.sha256(session.encode()).hexdigest()
    state_path = data_dir / 'learning-capture' / f'{session_key}.json' if data_dir else None
    state = read_state(state_path, project) if state_path else {}
    automatic = installed_user_plugin(plugin_root) and not (event.get('agent_id') or event.get('agent_type'))
    if automatic and event_name == 'SessionStart' and event.get('source') in ('startup', 'resume'):
        start_scheduler_lifecycle(script.with_name('learning_agent_lifecycle.py'))
    if automatic and isinstance(state.get('learning_root'), str):
        project = state['learning_root']
    if not automatic and not enabled(project, automation=event_name == 'PostToolUse'):
        if event_name == 'Stop' and (python := python_executable(plugin_root)):
            # Inventory starts rollback-only recovery if the approval was revoked
            # after an automatic tree swap. It will still reject normal capture.
            inventory(python, script, project)
        return 0
    if event_name == 'PostToolUse':
        post_tool_use(event, state_path, turn, state)
        return 0
    if event_name == 'PostModelRequest':
        if state_path:
            completed_model_request(event, project, session, turn, state_path, state)
        return 0
    if event_name not in {'SessionStart', 'UserPromptSubmit', 'Stop'}:
        return 0
    if (event_name == 'SessionStart' and not automatic) or (automatic and not state_path):
        return 0
    python = python_executable(plugin_root)
    if not python:
        reason = 'python_unavailable' if os.environ.get('SKILLCRAFT_VENV') else 'python_3_11_required'
        stage = {'SessionStart': 'reconcile', 'UserPromptSubmit': 'prompt', 'Stop': 'stop'}[event_name]
        diagnostic(project, stage, reason)
        return 0
    if event_name == 'SessionStart':
        reconcile(python, script, project, event)
        return 0
    if automatic and event_name == 'Stop' and state.get('pending_turn') != turn:
        # The journal process verifies the current policy and native source before recovery.
        reconcile(python, script, project, event)
        if (project == state.get('learning_root') and turn not in (state.get('prompt_turns') or ())
                and state.get('last_assistant_turn') != turn):
            observe(python, script, {'project': project, 'desktop_stop': event})
        return 0

    backfill = reconcile(python, script, project, event) if automatic and event_name == 'UserPromptSubmit' else None
    if (event_name == 'Stop' and state.get('pending_turn') == turn
            and aborted_turn(event.get('transcript_path'), session, turn)):
        observe(python, script, {'project': project, 'harness': 'codex', 'session': session,
                                'turn': turn, 'role': 'abandoned', 'text': '', 'loaded': []})
        return 0
    if automatic:
        model = native_model(event.get('transcript_path'), session, turn)
        resolved = inventory(python, script, project, activate=True, model=model)
        if not isinstance(resolved, dict):
            return 0
        project, versions = resolved['root'], resolved['versions']
        if not isinstance(project, str) or not isinstance(versions, list):
            diagnostic(event.get('cwd'), 'inventory', 'invalid_receipt')
            return 0
    else:
        versions = inventory(python, script, project)
    if versions is None:
        return 0
    loaded = []
    missing_read = 'No complete skill read could be verified in this Codex turn.'

    if event_name == 'UserPromptSubmit':
        prompt_turns = state.get('prompt_turns', [])
        if not isinstance(prompt_turns, list):
            prompt_turns = []
        if turn in prompt_turns or state.get('pending_turn') == turn or state.get('last_assistant_turn') == turn:
            return 0
        # A newer prompt supersedes any unfinished turn; confirmation cannot
        # be attributed to an older completed answer across that gap.
        pending = state.get('pending_turn')
        target_turn = None if pending else state.get('last_assistant_turn')
        if backfill and (backfill.get('status') == 'scan_pending'
                         or backfill.get('status') == 'reconciled'
                         and (backfill.get('latest') != target_turn or backfill.get('skipped'))):
            target_turn = None
        if (isinstance(pending, str) and aborted_turn(event.get('transcript_path'), session, pending)
                and not observe(python, script, {'project': project, 'harness': 'codex', 'session': session,
                                                 'turn': pending, 'role': 'abandoned', 'text': '', 'loaded': []})):
            return 0
        accepted = observe(python, script, {
            'project': project,
            **({'scope_root': project} if automatic else {}),
            'harness': 'codex',
            'session': session,
            'turn': turn,
            'role': 'user',
            'text': event.get('prompt', '') if isinstance(event.get('prompt'), str) else '',
            'loaded': loaded,
            'target_turn': target_turn if isinstance(target_turn, str) else None,
            'diagnostic': missing_read if not target_turn else None,
            'defer_feedback': True,
        })
        if accepted and state_path:
            discard_tool_state(state_path, state.get('pending_turn'))
            recent_turns = [item for item in prompt_turns if isinstance(item, str)] + [turn]
            write_state(state_path, {
                **state,
                **({'learning_root': project} if automatic else {}),
                'pending_turn': turn,
                'completed_model_requests': {},
                'versions': versions,
                'prompt_turns': recent_turns,
            })
    elif event_name == 'Stop':
        text = event.get('last_assistant_message')
        # Only accept a Stop for the prompt currently pending. Delayed or
        # duplicate Stops must not replace a newer pending turn or its target.
        if not isinstance(text, str) or not text or state.get('pending_turn') != turn:
            return 0
        unchanged = [version for version in versions if version in state.get('versions', [])]
        loaded = confirmed_reads(event.get('transcript_path'), session, turn, unchanged)
        tool_events = {}
        automation_active = resolved.get('automation') if automatic else enabled(project, automation=True)
        if automation_active:
            tool_events = {item['id']: item for item in completed_tool_events(event.get('transcript_path'), session, turn)}
            transcript_events = bool(tool_events)
            if state_path:
                unordered = False
                for identity, item in read_state(tool_state_path(state_path, turn)).items():
                    if not isinstance(item, dict):
                        continue
                    unordered |= item.pop('native_conflict', False) is True
                    if item.get('status') != 'unknown' or identity not in tool_events:
                        previous = tool_events.get(identity)
                        unordered |= previous is None
                        if previous is None and transcript_events:
                            # Hooks and the rollout can name the same tool call
                            # differently. Count the native item set once.
                            item['countable'] = False
                        tool_events[identity] = merge_tool_event(previous, item) if isinstance(previous, dict) else item
                if unordered:
                    for item in tool_events.values():
                        item.pop('native_command', None)
        model_requests = state.get('completed_model_requests', {})
        model_requests = model_requests.get(turn, []) if isinstance(model_requests, dict) else []
        model_steps = len({item for item in model_requests if isinstance(item, str)}) if isinstance(model_requests, list) else 0
        if model_steps <= 0:
            model_steps = completed_model_steps(event.get('transcript_path'), session, turn)
        accepted = observe(python, script, {
            'project': project,
            **({'scope_root': project} if automatic else {}),
            'harness': 'codex',
            'session': session,
            'turn': turn,
            'role': 'assistant',
            'text': text,
            'loaded': loaded,
            'tool_events': list(tool_events.values()),
            'capture_facts': {'available': [Path(version['path']).parent.name for version in unchanged[:128]
                                            if isinstance(version, dict) and isinstance(version.get('path'), str)]},
            'diagnostic': missing_read if not loaded else None,
            **({'model_steps': model_steps} if model_steps is not None else {}),
        })
        if accepted and state_path:
            prompt_turns = state.get('prompt_turns', [])
            if not isinstance(prompt_turns, list):
                prompt_turns = []
            write_state(state_path, {
                **({'learning_root': project} if automatic else {}),
                'last_assistant_turn': turn,
                'prompt_turns': prompt_turns,
            })
            discard_tool_state(state_path, turn)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
