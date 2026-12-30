"""Capture verified skill reads from local Hermes turns."""

from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Lock
from time import monotonic_ns, time_ns

from ...skills.skillcraft.scripts import python_runtime

SCRIPT = Path(__file__).resolve().parents[2] / 'skills/skillcraft/scripts/learning.py'
PACKAGE_VALID = python_runtime.valid_package(Path(__file__).resolve().parents[2])
LOCAL_SURFACES = {'cli', 'tui', 'desktop'}
MAX_SESSIONS = 128
MAX_SKILL_VIEW_HISTORY = 256
RUNTIME_MODEL = re.compile(r'[A-Za-z0-9._:/#-]{1,160}\Z')
TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
TOOL_STATUSES = {'ok', 'error', 'unknown', 'timeout', 'denied', 'unavailable'}
FAILED_TOOL_STATUSES = {'error', 'timeout', 'denied', 'unavailable'}
LOG = logging.getLogger(__name__)


def check_interpreter():
    if not PACKAGE_VALID:
        raise RuntimeError(python_runtime.PACKAGE_ERROR)
    if not python_runtime.supported(sys.version_info):
        raise RuntimeError('SkillCraft Learning is paused. ' + python_runtime.requirement(sys.version_info)
                           + ' Use a compatible Python for Hermes and restart Hermes.')


def run_learning(home, verb, *args, payload=None, interactive=False):
    check_interpreter()
    # Learning uses its bundled YAML fallback when the interpreter has no
    # PyYAML. Pass the skill root for descendant workers that use
    # `python -m scripts.hermes_runner` and exclude inherited Python paths.
    env = {key: value for key, value in os.environ.items() if not key.startswith('PYTHON')}
    env.update(PYTHONPATH=str(SCRIPT.parent.parent),
               PYTHONNOUSERSITE='1', PYTHONSAFEPATH='1')
    if verb == 'observe':
        env['SKILLCRAFT_CAPTURE_RECEIPT'] = '2'
    env.setdefault('HERMES_HOME', str(home.resolve()))
    env.setdefault('SKILLCRAFT_HERMES_PYTHON', sys.executable)
    env.pop('SKILLCRAFT_HERMES_PACKAGED', None)
    packaged = Path.home() / '.hermes/hermes-agent/hermes_bootstrap.py'
    module = getattr(sys.modules.get('hermes_bootstrap'), '__file__', None)
    # The launcher clears its temporary home pin during startup. The imported
    # module and running interpreter identify the active packaged installation.
    if module and Path(module) == packaged and env['SKILLCRAFT_HERMES_PYTHON'] == sys.executable:
        env['SKILLCRAFT_HERMES_PACKAGED'] = '1'
    launcher = Path(sys.executable).with_name('hermes')
    if launcher.is_file():
        env.setdefault('SKILLCRAFT_HERMES_BIN', str(launcher))
    command = [sys.executable, '-B', str(SCRIPT), '--hermes-home', str(home.resolve()), verb, *args]
    try:
        if interactive:
            # Let an interactive enable prompt use the caller's terminal. Keep
            # stdout captured because the CLI result remains a JSON document.
            result = subprocess.run(command, stdout=subprocess.PIPE, text=True, env=env)
        else:
            result = subprocess.run(
                command, input=json.dumps(payload) if payload is not None else '',
                capture_output=True, text=True, timeout=15, env=env,
            )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError('SkillCraft journal command timed out') from error
    if result.returncode:
        stderr = getattr(result, 'stderr', None)
        raise RuntimeError((stderr.strip() if stderr else None) or 'SkillCraft journal command failed')
    return json.loads(result.stdout)


def final_reply(message):
    return (isinstance(message, dict) and message.get('role') == 'assistant'
            and not message.get('tool_calls') and message.get('phase') != 'commentary')


def first_user_uid(history):
    if not isinstance(history, (tuple, list)):
        return None
    uid = None
    for row in history:
        if not isinstance(row, dict):
            return None
        role = row.get('role')
        if role == 'user':
            if uid or row.get('display_kind') not in (None, '', 'user'):
                return None
            uid = _native_call_id(row.get('message_uid'))
            if uid is None:
                return None
        elif uid is None and role not in ('system', 'developer'):
            return None
    return uid


def session_created_ms(home, session, opened_ms):
    """Read only the metadata of the current native session after enrollment."""
    database = home / 'state.db'
    try:
        if database.is_symlink() or not database.is_file():
            return None
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            row = db.execute(
                'SELECT started_at, source, created_source, parent_session_id, ended_at, '
                'message_count, rewind_count, archived FROM sessions WHERE id=?', (session,),
            ).fetchone()
        if row is not None:
            created, source, origin, parent, ended, messages, rewinds, archived = row
            if (source in {'local', 'cli', 'tui', 'gui', 'desktop'} and origin in LOCAL_SURFACES
                    and not parent and ended is None and messages in (0, 1) and rewinds == archived == 0
                    and type(created) in (float, int) and 0 < created < 2**53 / 1000):
                millis = int(created * 1000)
                if 0 < millis <= opened_ms:
                    return millis
    except (OSError, sqlite3.Error, OverflowError, TypeError, ValueError):
        pass
    return None


def prior_reply_uid(history, prompt):
    if not history or not isinstance(history[-1], dict):
        return None
    last = history[-1]
    if last.get('role') == 'user':
        if last.get('content') != prompt or len(history) < 2:
            return None
        last = history[-2]
    if final_reply(last):
        uid = last.get('message_uid')
        return uid if isinstance(uid, str) and uid else None
    return None


def _skill_view(value):
    try:
        view = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    if not isinstance(view, dict) or view.get('success') is not True:
        return None
    return view


def _unchanged_skill_view(view, name):
    return (view.get('name') == name and view.get('file') == 'SKILL.md'
            and view.get('status') == 'unchanged' and view.get('dedup') is True
            and view.get('content_returned') is False)


def _skill_view_path(view):
    try:
        directory = Path(view.get('skill_dir') or '.')
        return str((directory / 'SKILL.md').resolve()) if directory.is_absolute() else None
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def _confirmed_skill_view(view, inventory):
    try:
        content = view.get('content')
        if not isinstance(content, str):
            return None
        entry = inventory.get(_skill_view_path(view))
        if entry and sha256(content.encode()).hexdigest() == entry['content_hash']:
            return entry
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return None


def _native_call_id(value):
    if (isinstance(value, str) and value.strip() and len(value) <= 256
            and not value.startswith('unknown:')):
        return value
    return None


def _native_terminal_is_local(task_id):
    """Resolve the effective Hermes backend, including per-task overrides."""
    try:
        from tools.terminal_tool import _get_env_config, resolve_task_overrides
        from terminal_backends.backends import task_env_type

        config = _get_env_config()
        overrides = resolve_task_overrides(task_id)
        return task_env_type(config, overrides) == 'local'
    except (ImportError, OSError, TypeError, ValueError, RuntimeError):
        return False


def _session_file_command(args, result, status, task_id):
    """Use Hermes' per-session cwd only for a separately checked final file."""
    if not isinstance(args, dict) or 'workdir' in args or 'cwd' in args:
        return None
    try:
        from tools.terminal_tool import tool_session_cwd

        cwd = tool_session_cwd(task_id)
    except (ImportError, OSError, TypeError, ValueError, RuntimeError):
        return None
    native = _native_terminal_command({**args, 'workdir': cwd}, result, status)
    if native and native['exit_code'] == 0:
        return {**native, 'cwd_explicit': False, 'session_cwd': True}
    return None


def _native_terminal_command(args, result, status):
    """Read exact terminal evidence from Hermes' live post_tool_call receipt."""
    if not isinstance(args, dict):
        return None
    command = args.get('command')
    workdir = args.get('workdir')
    if (not isinstance(command, str) or not command.strip()
            or not isinstance(workdir, str) or not Path(workdir).is_absolute()):
        return None
    if not isinstance(result, str):
        return None
    try:
        envelope = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(envelope, dict):
        return None
    exit_code = envelope.get('exit_code')
    output = envelope.get('output')
    if (type(exit_code) is not int or not isinstance(output, str)
            or envelope.get('error') is not None):
        return None
    # Hermes derives hook status from the native terminal result: exit code 0 is
    # ok; nonzero is error. Keep this check aligned with tools/calls.py and
    # agent/display.py rather than treating status='ok' as process success.
    expected_status = 'ok' if exit_code == 0 else 'error'
    if status != expected_status:
        return None
    inspection = exit_code == 0 and 'verify-artifact' in command
    limit = 8192 if inspection else 512  # Match learning_native_inspection.MAX_RECEIPT.
    return {
        'command': command, 'output': output[:limit], 'exit_code': exit_code,
        **({'output_truncated': len(output) > limit} if inspection else {}),
        'cwd': workdir,
    }


def _local_file_receipt(tool, args, result, status, task_id):
    """Retain only digests from native local calls, never file contents or commands."""
    if tool not in {'read_file', 'write_file', 'terminal', 'execute_code'} or not isinstance(args, dict):
        return None
    if tool in {'terminal', 'execute_code'} and status != 'error':
        return None
    try:
        envelope = json.loads(result) if isinstance(result, str) else None
        if not isinstance(envelope, dict):
            return None
        if status == 'error' and str(envelope.get('error', '')).startswith('BLOCKED:'):
            if ((tool == 'terminal' and envelope.get('status') == 'blocked' and envelope.get('exit_code') == -1)
                    or (tool == 'execute_code' and envelope.get('status') == 'error'
                        and envelope.get('tool_calls_made') == 0 and envelope.get('duration_seconds') == 0)):
                return {'not_run': True}
        if (tool not in {'read_file', 'write_file'} or not isinstance(args.get('path'), str)
                or not _native_terminal_is_local(task_id)):
            return None
        # A file tool can precede the first terminal call. Ask the same resolver
        # that Hermes uses for file I/O, including the active task's overrides.
        from tools.file_tools import _resolve_or_none

        path = Path(_resolve_or_none(args['path'], task_id))
        if not path.is_absolute() or '..' in Path(args['path']).parts:
            return None
        receipt = {'path': sha256(os.fsencode(path)).hexdigest()}
        if tool == 'read_file' and status == 'error' and envelope.get('not_found') is True:
            return {**receipt, 'absent': True}
        if status != 'ok' or envelope.get('error'):
            return None
        if (tool == 'read_file' and envelope.get('not_found') is False and not envelope.get('is_binary')
                and isinstance(envelope.get('content'), str) and envelope['content']):
            return receipt
        if (tool == 'write_file' and envelope.get('verified') is True
                and envelope.get('resolved_path') == str(path) and envelope.get('files_modified') == [str(path)]
                and isinstance(args.get('content'), str)):
            data = args['content'].encode('utf-8')
            if len(data) == envelope.get('bytes_written') and len(data) <= 1 << 20:
                return {**receipt, 'output': sha256(data).hexdigest()}
    except (ImportError, OSError, TypeError, ValueError, RuntimeError):
        return None
    return None


def _ordered_file_calls(history, turn):
    """Require every live receipt in order, allowing simultaneous reads only."""
    if not any(item.get('tool') == 'write_file' for item in turn.tool_events.values()):
        return False
    if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
        return False
    last_user = next((i for i in reversed(range(len(history))) if history[i].get('role') == 'user'), None)
    if last_user is None or history[last_user].get('content') != turn.user_message:
        return False
    live = list(turn.tool_events)
    pending = set()
    index = 0
    for item in history[last_user + 1:]:
        if item.get('role') == 'assistant' and (calls := item.get('tool_calls')):
            if pending or not isinstance(calls, list):
                return False
            for call in calls:
                if not isinstance(call, dict):
                    return False
                function = call.get('function')
                call_id = _native_call_id(call.get('id'))
                event = turn.tool_events.get(call_id)
                if (not call_id or not event or not event.get('task_file') or not isinstance(function, dict)
                        or function.get('name') != event['tool'] or call_id in pending):
                    return False
                # Reads can finish in either order. Never reorder across a write.
                if len(calls) > 1 and event['tool'] != 'read_file':
                    return False
                pending.add(call_id)
            if set(live[index:index + len(calls)]) != pending:
                return False
            index += len(calls)
        elif item.get('role') == 'tool':
            call_id = _native_call_id(item.get('tool_call_id'))
            if (call_id not in pending
                    or item.get('tool_name', item.get('name')) != turn.tool_events[call_id]['tool']):
                return False
            pending.remove(call_id)
    return not pending and index == len(live)


def _terminal_history_positions(history, user_message, *, disputed_views=None):
    """Validate live terminal IDs and chronological positions from turn history."""
    if not isinstance(history, list) or not history or not isinstance(user_message, str):
        return {}, set(), True, {}, {}
    # History may validate identity and order, but never supplies command data.
    users = [index for index, message in enumerate(history)
             if isinstance(message, dict) and message.get('role') == 'user']
    if not users:
        return {}, set(), True, {}, {}
    turn_start = users[-1]
    if history[turn_start].get('content') != user_message:
        return {}, set(), True, {}, {}
    calls = {}
    results = {}
    ambiguous = set()
    terminal_ids = set()
    visible_results = {}
    history_statuses = {}
    incomplete = False
    for index in range(turn_start + 1, len(history)):
        message = history[index]
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'assistant' and isinstance(message.get('tool_calls'), list):
            for call in message['tool_calls']:
                if not isinstance(call, dict):
                    continue
                function = call.get('function')
                tool_name = function.get('name') if isinstance(function, dict) else None
                call_id = _native_call_id(call.get('id'))
                if tool_name == 'terminal':
                    if call_id:
                        terminal_ids.add(call_id)
                    else:
                        incomplete = True
                if not call_id:
                    continue
                if disputed_views is not None and tool_name not in (None, 'skill_view'):
                    disputed_views.add(call_id)
                if call_id in calls:
                    ambiguous.add(call_id)
                    if tool_name == 'terminal' or calls[call_id][0] == 'terminal':
                        incomplete = True
                calls[call_id] = (tool_name, index)
        elif message.get('role') == 'tool':
            tool_name = message.get('tool_name', message.get('name'))
            call_id = _native_call_id(message.get('tool_call_id'))
            if call_id:
                visible_results[call_id] = tool_name
            if tool_name == 'terminal':
                if call_id:
                    terminal_ids.add(call_id)
                else:
                    incomplete = True
            if call_id:
                if call_id in results:
                    ambiguous.add(call_id)
                    if tool_name == 'terminal' or results[call_id][0] == 'terminal':
                        incomplete = True
                results[call_id] = (tool_name, index)
                status = message.get('status')
                if disputed_views is not None and (tool_name not in (None, 'skill_view')
                                                    or isinstance(status, str) and status in FAILED_TOOL_STATUSES):
                    disputed_views.add(call_id)
                if isinstance(status, str) and status in TOOL_STATUSES:
                    history_statuses[call_id] = status
    positions = {}
    history_events = {}
    for call_id, (tool_name, start) in calls.items():
        result = results.get(call_id)
        if call_id not in ambiguous and isinstance(tool_name, str) and tool_name:
            completed = bool(result and result[1] > start and result[0] in (None, tool_name))
            history_events[call_id] = {
                'id': call_id, 'tool': tool_name[:128], 'origin': 'history',
                'completed': completed, 'countable': False,
                'status': history_statuses.get(call_id, 'unknown') if completed else 'unknown',
            }
        if call_id in ambiguous or tool_name != 'terminal' or result is None:
            if tool_name == 'terminal' or (result and result[0] == 'terminal'):
                incomplete = True
            continue
        result_tool, end = result
        if result_tool != 'terminal' or end <= start:
            incomplete = True
            continue
        positions[call_id] = (start, end)
    return positions, terminal_ids, incomplete, visible_results, history_events


def _view_receipt(requested, view, entry):
    # Hermes' result includes SKILL.md and linked names. The snapshot binds the
    # read to the exact versions of scripts and references as well.
    payload = (requested, view, entry['path'], entry['snapshot_hash'])
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _prior_skill_views(history, inventory, receipts):
    """Match still-visible full views to receipts from this enrolled session."""
    if not isinstance(history, list):
        return {}, set()
    calls, results, result_ids, ambiguous = {}, {}, set(), set()
    for message in history[-MAX_SKILL_VIEW_HISTORY:]:
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'assistant' and isinstance(message.get('tool_calls'), list):
            for call in message['tool_calls']:
                if not isinstance(call, dict) or not (call_id := _native_call_id(call.get('id'))):
                    continue
                if call_id in calls:
                    ambiguous.add(call_id)
                calls[call_id] = call.get('function')
        if message.get('role') == 'tool' and (call_id := _native_call_id(message.get('tool_call_id'))):
            if call_id in result_ids:
                ambiguous.add(call_id)
            result_ids.add(call_id)
            if call_id in calls:
                results[call_id] = message
    prior_ids = set(calls) | result_ids
    if not receipts:
        return {}, prior_ids
    confirmed = {}
    for call_id, message in results.items():
        function = calls[call_id]
        if (not isinstance(function, dict) or function.get('name') != 'skill_view'
                or message.get('tool_name', message.get('name', 'skill_view')) != 'skill_view'):
            continue
        try:
            args = json.loads(function.get('arguments', '{}'))
        except (TypeError, ValueError):
            continue
        if not isinstance(args, dict) or not isinstance(name := args.get('name'), str) or args.get('file_path'):
            continue
        view = _skill_view(message.get('content'))
        resolved = view.get('name') if view else None
        if call_id not in ambiguous and isinstance(resolved, str) and _unchanged_skill_view(view, resolved):
            # A stub through another alias cannot create a receipt, but it does
            # not replace the full result in the native cache either.
            continue
        confirmed.pop(name, None)
        if not isinstance(resolved, str):
            continue
        # A newer full view of the same canonical name may have replaced the
        # native cache entry, including a view made through a different alias.
        confirmed = {alias: prior for alias, prior in confirmed.items() if prior[0] != resolved}
        receipt = receipts.get(sha256(call_id.encode()).hexdigest())
        if (call_id not in ambiguous and receipt and (entry := _confirmed_skill_view(view, inventory))
                and _view_receipt(name, view, entry) == receipt):
            confirmed[name] = (resolved, entry, call_id)
    return confirmed, prior_ids


def _trusted_owner_plugin(home):
    """The hook must come from the loaded profile-owned plugin, never a project copy."""
    try:
        profile = Path(home).resolve(strict=True)
        expected = profile / 'plugins' / 'skillcraft'
        package = Path(__file__).resolve().parents[2]
        if expected.is_symlink() or expected.resolve(strict=True) != package:
            return False
        for path in (profile, profile / 'plugins', expected):
            if path.is_symlink():
                return False
            info = path.stat()
            if not path.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return False
        return (expected / 'plugin.yaml').is_file() and (expected / '__init__.py').is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def _runtime_model_ref(provider, model):
    """Build a model reference only from Hermes' native provider/model fields."""
    if (not isinstance(provider, str) or not isinstance(model, str)
            or not RUNTIME_MODEL.fullmatch(provider) or not RUNTIME_MODEL.fullmatch(model)):
        return None
    return f'{provider}:{model}'


def _link_calls(aliases, keys):
    """A later receipt can connect a request ID and a call number."""
    matches = {aliases[key] for key in keys if key in aliases}
    step = aliases.get(keys[0], keys[0])
    if matches - {step}:
        for alias, old in aliases.items():
            if old in matches:
                aliases[alias] = step
    for alias in keys:
        aliases[alias] = step
    return step, matches


@dataclass
class Turn:
    id: str
    project: Path
    inventory: dict
    auto_import: bool
    user_message: str = None
    managed_defaults: bool = False
    model_missing: bool = False
    runtime_model: str = None
    runtime_model_conflict: bool = False
    provider_hint: str = None
    request_open: bool = False
    loaded: dict = field(default_factory=dict)
    prior_views: dict = field(default_factory=dict)
    prior_ids: set = field(default_factory=set)
    prior_call_hashes: set = field(default_factory=set)
    verified_views: dict = field(default_factory=dict)
    disputed_view_paths: set = field(default_factory=set)
    tool_events: dict = field(default_factory=dict)
    model_steps: set = field(default_factory=set)
    finished: bool = False
    abandoned: bool = False
    prior_turn_ids: set = field(default_factory=set)
    task_id: str = None
    lifecycle_loads: dict = field(default_factory=dict)
    started_at_ms: int = field(default_factory=lambda: time_ns() // 1_000_000)
    started_tick: int = field(default_factory=lambda: monotonic_ns() // 1_000_000)
    fresh_session_ms: int = None
    first_user_uid: str = None
    routes: set = field(default_factory=set)
    api_usage: dict = field(default_factory=dict)
    step_aliases: dict = field(default_factory=dict)
    usage_aliases: dict = field(default_factory=dict)

    def dispute_view(self, event_id, incoming=None):
        previous = self.verified_views.pop(event_id, None)
        if previous:
            self.disputed_view_paths.add(previous[0]['path'])
        if incoming:
            self.disputed_view_paths.add(incoming['path'])

    def journal(self, finished_at_ms, *, outcome='completed', end_tick=None):
        timing = {'live': True, 'clock': 'monotonic', 'start_ms': self.started_tick, 'outcome': outcome}
        if end_tick is not None and end_tick >= self.started_tick:
            timing['end_ms'] = end_tick
        if len(self.routes) == 1 and None not in self.routes:
            timing['provider'], timing['model'] = next(iter(self.routes))
        facts = {'client': 'hermes', 'started_at_ms': self.started_at_ms, 'timing': timing}
        if finished_at_ms >= self.started_at_ms:
            facts['finished_at_ms'] = finished_at_ms
        if self.task_id and self.task_id != self.id:
            facts['task_id'] = self.task_id
        reads = [
            {key: entry[key] for key in ('path', 'hash', 'snapshot_hash') if key in entry}
            | {'id': call_id}
            for call_id, (entry, source_id) in self.verified_views.items()
            if source_id not in self.tool_events
        ]
        if reads:
            facts['reads'] = reads
        if self.disputed_view_paths:
            facts['exclude_candidates'] = [{'path': path} for path in sorted(self.disputed_view_paths)]
        if self.api_usage:
            usage = {
                key: sum(sample[key] for sample in self.api_usage.values())
                for key in TOKEN_FIELDS if all(key in sample for sample in self.api_usage.values())
            }
            if usage:
                facts['usage'] = usage
        return facts


class Learning:
    def __init__(self, context, get_home):
        self.context = context
        self.get_home = get_home
        self.sessions = OrderedDict()
        self.created_sessions = OrderedDict()
        self.python_notices = OrderedDict()
        self.lock = Lock()
        self.lifecycle_at_turn_start = False
        # Hermes may rebuild its plugin registry between post_tool_call and
        # post_llm_call on the first gateway turn. Share only the bounded
        # in-process turn cache of the same installed adapter and profile.
        # Neither hook context nor raw command evidence is written to disk.
        try:
            home = get_home().resolve(strict=True)
            if _trusted_owner_plugin(home):
                from types import ModuleType

                identity = sha256(os.fsencode(home) + Path(__file__).read_bytes()).hexdigest()
                key = f'_skillcraft_turns_{os.getpid()}_{identity}'
                state = ModuleType(key)
                state.sessions, state.lock, state.python_notices = self.sessions, self.lock, self.python_notices
                state.created_sessions = self.created_sessions
                state = sys.modules.setdefault(key, state)
                self.sessions, self.lock = state.sessions, state.lock
                self.python_notices = state.python_notices
                self.created_sessions = state.created_sessions
        except (AttributeError, OSError, TypeError, ValueError):
            pass

    def session_opened(self, *, platform=None, reason=None, session_id=None, **_):
        if (platform not in LOCAL_SURFACES or reason not in {'create', 'resume'}
                or not PACKAGE_VALID or not python_runtime.supported(sys.version_info)
                or os.environ.get('SKILLCRAFT_LEARNING_INTERNAL') == '1'):
            return
        try:
            profile = self.get_home().resolve(strict=True)
            if _native_call_id(session_id):
                with self.lock:
                    key = profile, session_id
                    if reason == 'create' and key not in self.sessions:
                        self.created_sessions.setdefault(key, time_ns() // 1_000_000)
                        if len(self.created_sessions) > MAX_SESSIONS:
                            self.created_sessions.popitem(last=False)
                    else:
                        self.created_sessions.pop(key, None)
            if sys.platform != 'darwin':
                return
            script = SCRIPT.with_name('learning_agent_lifecycle.py')
            if not _trusted_owner_plugin(profile):
                return
            if (reason == 'resume' and _native_call_id(session_id)
                    and (profile / 'skillcraft' / 'learning').is_dir()):
                self.retry_session((profile, session_id))
            if not script.is_file() or not Path(sys.executable).is_absolute():
                return
            env = {key: os.environ[key] for key in ('HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME')
                   if key in os.environ}
            env.update(HERMES_HOME=str(profile), PATH='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin')
            subprocess.Popen([sys.executable, '-I', '-S', '-B', str(script), 'hermes'], cwd='/', env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except (OSError, RuntimeError, ValueError):
            LOG.debug('Could not start the SkillCraft scheduler check', exc_info=True)

    def retry_session(self, key, enrollment=None, *, project=None):
        try:
            if enrollment is None:
                project = project or self.context.session_cwd()
                if not project:
                    return
                enrollment = run_learning(key[0], 'inventory', str(Path(project).resolve()),
                                          f'--hermes-session={key[1]}')
            if enrollment and enrollment.get('auto_import') is True and enrollment.get('sync_pending') is True:
                self.deliver(key, Path(enrollment['root']), enrollment.get('sync_pending_turn'), True)
        except (OSError, RuntimeError, ValueError, KeyError):
            LOG.debug('Could not inspect pending Hermes experience in SkillCraft', exc_info=True)

    def deliver(self, key, project, turn_id, auto_import):
        if auto_import:
            try:
                run_learning(key[0], 'sync-hermes', str(project), key[1])
            except (OSError, RuntimeError, ValueError, KeyError):
                LOG.warning('Could not synchronize completed Hermes experience in SkillCraft', exc_info=True)
                return
        if turn_id:
            try:
                run_learning(key[0], 'periodic-turn', str(project), key[1], turn_id)
            except (OSError, RuntimeError, ValueError, KeyError):
                LOG.debug('Could not dispatch a due periodic SkillCraft review', exc_info=True)

    def key(self, session_id, turn_id):
        if (self.context.session_surface() not in LOCAL_SURFACES
                or os.environ.get('SKILLCRAFT_LEARNING_INTERNAL') == '1'):
            return None
        if not all(isinstance(value, str) and value for value in (session_id, turn_id)):
            return None
        return (self.get_home().resolve(), session_id)

    def record(self, key, turn_id, project, role, text, *, loaded=(), target=None, uid=None,
               model_steps=0, tool_events=(), scope_root=None, capture_facts=None):
        payload = {
            'harness': 'hermes', 'session': key[1], 'turn': turn_id,
            'project': str(project), 'role': role, 'text': text,
            'target_turn': target, 'loaded': list(loaded), 'hermes_uid': uid,
            'defer_feedback': role == 'user', 'model_steps': model_steps,
        }
        if role in {'assistant', 'abandoned'}:
            payload['tool_events'] = list(tool_events)
        if capture_facts is not None:
            payload['capture_facts'] = capture_facts
        if scope_root is not None:
            payload['scope_root'] = str(scope_root)
        receipt = run_learning(key[0], 'observe', payload=payload)
        status = receipt.get('status') or ('inserted' if receipt['inserted'] else 'rejected')
        return status, receipt.get('request_open') is True

    def abandon(self, key, turn, *, outcome='unknown'):
        try:
            # Keep completed call metadata when a turn is cancelled. Partial
            # command output is never sent with the abandoned marker.
            events = [{key: value for key, value in event.items()
                       if key in {'id', 'tool', 'status', 'completed', 'countable', 'origin'}}
                      for event in turn.tool_events.values()]
            self.record(key, turn.id, turn.project, 'abandoned', '',
                        scope_root=turn.project if turn.managed_defaults else None, tool_events=events,
                        capture_facts={'journal': turn.journal(
                            time_ns() // 1_000_000, outcome=outcome,
                            end_tick=monotonic_ns() // 1_000_000 if outcome != 'unknown' else None)})
        except (OSError, RuntimeError, ValueError, KeyError):
            LOG.debug('Could not close the unfinished Hermes artifact window', exc_info=True)
            return False
        turn.abandoned = True
        turn.tool_events.clear()
        turn.verified_views.clear()
        return True

    def confirm_live_view(self, key, turn, view):
        path = _skill_view_path(view)
        if path not in turn.inventory:
            return None
        # Verify the currently authorized tree while handling the tool result.
        # A turn-start inventory can predate an edit, even when SKILL.md itself
        # stays the same, and a final-turn inventory may see a later version.
        try:
            current = run_learning(key[0], 'inventory', str(turn.project))
            if not current or Path(current['root']) != turn.project:
                return None
            return _confirmed_skill_view(view, {version['path']: version for version in current['versions']})
        except (OSError, RuntimeError, ValueError, KeyError):
            LOG.debug('Could not confirm the Hermes skill snapshot at read time', exc_info=True)
            return None

    def start(self, *, session_id=None, turn_id=None, user_message=None,
              parent_session_id=None, conversation_history=None, task_id=None, is_first_turn=None, **kwargs):
        started_tick = monotonic_ns() // 1_000_000
        started_at_ms = time_ns() // 1_000_000
        key = self.key(session_id, turn_id)
        if not key or parent_session_id:
            return
        if not PACKAGE_VALID or not python_runtime.supported(sys.version_info):
            if not self.context.session_cwd() or not isinstance(user_message, str) or not user_message.strip():
                return
            for name in ('fork_origin', 'turn_origin'):
                origin = getattr(self.context, name, None)
                if callable(origin) and origin():
                    return
            with self.lock:
                if self.python_notices.get(key) == sys.version_info:
                    return
                self.python_notices[key] = sys.version_info
                self.python_notices.move_to_end(key)
                if len(self.python_notices) > MAX_SESSIONS:
                    self.python_notices.popitem(last=False)
            return {'context': python_runtime.notice(sys.version_info, hermes=True,
                                                     package_error=not PACKAGE_VALID)}
        if self.lifecycle_at_turn_start:
            self.lifecycle_at_turn_start = False
            self.session_opened(platform=self.context.session_surface(), reason='create')
        trusted_plugin = _trusted_owner_plugin(key[0])
        cwd = self.context.session_cwd()
        with self.lock:
            self.python_notices.pop(key, None)
            prior = self.sessions.get(key)
            opened = self.created_sessions.pop(key, None)
            if prior and (prior.id == turn_id or turn_id in prior.prior_turn_ids):
                return
            if prior and not (prior.finished or prior.abandoned) and not self.abandon(key, prior):
                return
            if not cwd or not isinstance(user_message, str) or not user_message.strip():
                self.sessions.pop(key, None)
                return
            project = Path(cwd).resolve()
            try:
                command = 'native-inventory' if trusted_plugin else 'inventory'
                args = (str(project), 'hermes', '--include-home') if trusted_plugin else (str(project),)
                enrollment = run_learning(key[0], command, *args, f'--hermes-session={key[1]}')
                if not enrollment:
                    self.sessions.pop(key, None)
                    return
                project = Path(enrollment['root'])
                uid = prior_reply_uid(conversation_history, user_message)
                target = (prior.id if conversation_history is None and prior and prior.finished
                          and prior.project == project else None)
                managed = enrollment.get('managed_defaults') is True
                timing = {'live': True}
                if _runtime_model_ref(kwargs.get('provider'), kwargs.get('model')):
                    timing['provider'] = kwargs['provider']
                receipt, request_open = self.record(
                    key, turn_id, project, 'user', user_message, target=target, uid=uid,
                    capture_facts={'journal': {'timing': timing}}, scope_root=project if managed else None)
                if receipt in {'inserted', 'duplicate'}:
                    self.retry_session(key, enrollment)
                if receipt != 'inserted':
                    return
            except (OSError, RuntimeError, ValueError, KeyError):
                self.sessions.pop(key, None)
                LOG.debug('Could not record the Hermes prompt in SkillCraft', exc_info=True)
                return
            inventory = {version['path']: version for version in enrollment['versions']}
            receipts = enrollment.get('skill_view_receipts', {})
            prior_views, prior_ids = _prior_skill_views(conversation_history, inventory, receipts)
            prior_turn_ids = prior.prior_turn_ids if prior else set()
            if prior:
                prior_turn_ids.add(prior.id)
            first_uid = created = None
            if opened and not prior and is_first_turn is True and enrollment.get('followup_comparisons') is True:
                try:
                    if not any(callable(origin := getattr(self.context, name, None)) and origin()
                               for name in ('fork_origin', 'turn_origin', 'in_delegated_child')):
                        first_uid = first_user_uid(conversation_history)
                        if first_uid:
                            created = session_created_ms(key[0], key[1], opened)
                except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                    LOG.debug('Could not verify the Hermes session creation metadata', exc_info=True)
            self.sessions[key] = Turn(turn_id, project, inventory, enrollment.get('auto_import', False),
                                      user_message=user_message,
                                      provider_hint=timing.get('provider'),
                                      request_open=request_open,
                                      managed_defaults=managed,
                                      model_missing=(managed and 'hermes' not in enrollment.get('models', [])),
                                      prior_views=prior_views, prior_ids=prior_ids, prior_call_hashes=set(receipts),
                                      prior_turn_ids=prior_turn_ids,
                                      task_id=_native_call_id(task_id), started_at_ms=started_at_ms,
                                      fresh_session_ms=created, first_user_uid=first_uid,
                                      started_tick=started_tick)
            self.sessions.move_to_end(key)
            if len(self.sessions) > MAX_SESSIONS:
                self.sessions.popitem(last=False)

    def end(self, *, session_id=None, turn_id=None, failed=False, interrupted=False, **kwargs):
        key = self.key(session_id, turn_id)
        if not key or (failed is not True and interrupted is not True):
            return
        with self.lock:
            turn = self.sessions.get(key)
            if turn and turn.id == turn_id and not (turn.finished or turn.abandoned):
                self.abandon(key, turn, outcome='cancelled' if interrupted is True else 'error')

    def skill_lifecycle(self, *, session_id=None, task_id=None, action=None, skill_name=None,
                        reuse_after_patch=False, **kwargs):
        # Hermes emits lifecycle events with task_id but no turn_id.
        # Require the task recorded in pre_llm_call as well as the session.
        task_id = _native_call_id(task_id)
        if (action != 'loaded' or task_id is None or not isinstance(skill_name, str)
                or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', skill_name) or len(skill_name) > 64):
            return
        key = self.key(session_id, task_id)
        if not key:
            return
        with self.lock:
            turn = self.sessions.get(key)
            if turn and turn.task_id == task_id and not (turn.finished or turn.abandoned) \
                    and len(turn.lifecycle_loads) < 128:
                turn.lifecycle_loads[skill_name] = (turn.lifecycle_loads.get(skill_name, False)
                                                     or reuse_after_patch is True)

    def tool(self, *, session_id=None, turn_id=None, tool_name=None, args=None,
             result=None, status=None, **kwargs):
        key = self.key(session_id, turn_id)
        if not key:
            return
        tool = tool_name[:128] if isinstance(tool_name, str) and tool_name else 'tool'
        stable_id = _native_call_id(kwargs.get('tool_call_id', kwargs.get('call_id')))
        event_id = stable_id or f'unknown:{tool}'
        outcome = status if stable_id and isinstance(status, str) and status in TOOL_STATUSES else 'unknown'
        # This hook is delivered after the native call completes. A stable
        # native ID is positive completion evidence even if a future
        # terminal outcome is not recognized here.
        event = {'id': event_id, 'tool': tool, 'status': outcome,
                 'completed': stable_id is not None, 'origin': 'native'}
        if status in ('blocked', 'cancelled'):
            event['countable'] = False
        if stable_id and tool in {'terminal', 'execute_code'} and status == 'blocked':
            # Hermes' pre-dispatch guard denied this call before the tool ran.
            event.update(status='denied', task_file={'not_run': True})
        elif stable_id and (receipt := _local_file_receipt(tool, args, result, outcome, kwargs.get('task_id'))):
            event['task_file'] = receipt
        local = stable_id and tool_name == 'terminal' and _native_terminal_is_local(kwargs.get('task_id'))
        if local:
            if command := _native_terminal_command(args, result, status):
                event['native_command'] = command
            elif command := _session_file_command(args, result, status, kwargs.get('task_id')):
                event['task_command'] = command
            elif status in ('ok', 'error') and isinstance(args, dict):
                # The session cwd is optional in native terminal calls. A
                # reported exit alone is useful as an observation.
                try:
                    envelope = json.loads(result) if isinstance(result, str) and len(result) <= 8192 else {}
                    source = args.get('command')
                    code = envelope.get('exit_code') if isinstance(envelope, dict) else None
                    if type(code) is int and isinstance(source, str) and len(source) <= 8192:
                        event['command_sample'] = {'command': source, 'exit_code': code}
                except ValueError:
                    pass
        elif stable_id and tool.startswith('mcp') and isinstance(args, dict):
            if isinstance(result, str) and len(result) <= 8192:
                event['result_sample'] = result
            for field_name in ('page_id', 'issue_id', 'issue_key', 'presentation_id'):
                if isinstance(value := args.get(field_name), (str, int)) and len(str(value)) <= 512:
                    service = tool.rpartition('__')[0]
                    if service:
                        event['target'] = [service, str(value)]
                    break
        view = (_skill_view(result) if tool_name == 'skill_view' and status == 'ok'
                and isinstance(args, dict) and not args.get('file_path') else None)
        with self.lock:
            turn = self.sessions.get(key)
            if not turn or turn.id != turn_id or turn.finished or turn.abandoned:
                return
            if (stable_id in turn.prior_ids
                    or stable_id and sha256(stable_id.encode()).hexdigest() in turn.prior_call_hashes):
                turn.tool_events[event_id] = {'id': event_id, 'tool': 'tool', 'status': 'unknown',
                                              'completed': event['completed'], 'countable': False,
                                              'origin': 'native'}
                return
            entry = source_id = None
            if view:
                name = args.get('name')
                previous = turn.verified_views.get(event_id)
                previous_event = turn.tool_events.get(event_id, {})
                if (previous and previous_event.get('skill_view_receipt')
                        and previous_event['skill_view_receipt'] == _view_receipt(name, view, previous[0])):
                    return
                prior = turn.prior_views.get(name) if isinstance(name, str) else None
                if prior and _unchanged_skill_view(view, prior[0]):
                    if stable_id:
                        _, entry, source_id = prior
                        event['skill_view_stub'] = _view_receipt(name, view, entry)
                elif view.get('status') != 'unchanged':
                    resolved = view.get('name')
                    turn.prior_views = {alias: saved for alias, saved in turn.prior_views.items()
                                        if alias != name and saved[0] != resolved}
                    entry = (self.confirm_live_view(key, turn, view) if stable_id
                             else _confirmed_skill_view(view, turn.inventory))
                    if stable_id and entry and isinstance(name, str) and isinstance(resolved, str):
                        event['skill_view_receipt'] = _view_receipt(name, view, entry)
            previous = turn.tool_events.get(event_id)
            if previous and previous != event:
                turn.tool_events[event_id] = {'id': event_id, 'tool': 'tool', 'status': 'unknown',
                                              'completed': bool(previous.get('completed') or event['completed']),
                                              'countable': False, 'origin': 'native'}
                turn.dispute_view(event_id, entry)
                return
            turn.tool_events[event_id] = event
            if entry and stable_id:
                turn.verified_views[event_id] = (entry, source_id)
            elif entry:
                turn.loaded[entry['path']] = entry

    def model_started(self, *, session_id=None, turn_id=None, task_id=None, provider=None, model=None,
                      parent_session_id=None, **_):
        # Hermes 1.0.4 first identifies the effective provider here. This hook
        # can receive a complete request. Forward only a validated route.
        key = self.key(session_id, turn_id)
        if not key or parent_session_id:
            return
        with self.lock:
            turn = self.sessions.get(key)
            if (not turn or not turn.request_open or turn.id != turn_id or turn.finished or turn.abandoned
                    or (turn.task_id and turn.task_id != _native_call_id(task_id))):
                return
            route = provider if _runtime_model_ref(provider, model) else None
            if route == turn.provider_hint:
                return
            try:
                result = run_learning(key[0], 'observe', payload={
                    'event': 'request_route', 'project': str(turn.project), 'harness': 'hermes',
                    'session': key[1], 'turn': turn.id, 'provider': route,
                })
                if result.get('updated'):
                    turn.provider_hint = route
            except (OSError, RuntimeError, ValueError):
                LOG.debug('Could not update the current Hermes route', exc_info=True)

    def model_finished(self, *, session_id=None, turn_id=None, api_request_id=None,
                       api_call_count=None, finish_reason=None, usage=None, **kwargs):
        key = self.key(session_id, turn_id)
        if not key:
            return
        failed = finish_reason in ('error', 'interrupted', 'cancelled', 'content_filter')
        request = _native_call_id(api_request_id)
        number = api_call_count if type(api_call_count) is int and api_call_count > 0 else None
        keys = [key for key in (number, request) if key is not None]
        if not keys:
            return
        with self.lock:
            turn = self.sessions.get(key)
            if turn and turn.id == turn_id and not (turn.finished or turn.abandoned):
                sample = {
                    field: usage[field] for field in TOKEN_FIELDS
                    if isinstance(usage, dict) and type(usage.get(field)) is int and usage[field] >= 0
                }
                # A failed receipt can connect two otherwise independent
                # aliases. It has no authority over the scheduler's step count.
                if not failed:
                    completed, previous_steps = _link_calls(turn.step_aliases, keys)
                    turn.model_steps.difference_update(previous_steps)
                    turn.model_steps.add(completed)
                step, matches = _link_calls(turn.usage_aliases, keys)
                for old in matches:
                    previous = turn.api_usage.pop(old)
                    sample = {k: v for k, v in previous.items() if sample.get(k) == v}
                turn.api_usage[step] = sample
                provider, model = kwargs.get('provider'), kwargs.get('model')
                runtime_model = _runtime_model_ref(provider, model)
                turn.routes.add((provider, model) if runtime_model else None)
                if not failed and turn.managed_defaults and runtime_model:
                    if turn.runtime_model is None and not turn.runtime_model_conflict:
                        turn.runtime_model = runtime_model
                    elif turn.runtime_model != runtime_model:
                        turn.runtime_model = None
                        turn.runtime_model_conflict = True

    def finish(self, *, session_id=None, turn_id=None, assistant_response=None,
               conversation_history=None, review_signals=None, **kwargs):
        end_tick = monotonic_ns() // 1_000_000
        finished_at_ms = time_ns() // 1_000_000
        key = self.key(session_id, turn_id)
        if not key or not isinstance(assistant_response, str) or not assistant_response.strip():
            return
        if not conversation_history:
            return
        last = conversation_history[-1]
        if not final_reply(last) or last.get('content') != assistant_response:
            return
        with self.lock:
            turn = self.sessions.get(key)
            if not turn or turn.id != turn_id or turn.finished or turn.abandoned:
                return
            try:
                if turn.managed_defaults and turn.model_missing and turn.runtime_model:
                    try:
                        run_learning(key[0], 'native-inventory', str(turn.project), 'hermes',
                                     '--model', turn.runtime_model, '--include-home')
                        turn.model_missing = False
                    except (OSError, RuntimeError, ValueError, KeyError):
                        LOG.warning('Could not enroll the Hermes runtime model for managed Learning', exc_info=True)
                uid = last.get('message_uid')
                disputed_views = set()
                positions, terminal_ids, incomplete, visible_results, history_events = _terminal_history_positions(
                    conversation_history, turn.user_message, disputed_views=disputed_views,
                )
                history_complete = (bool(terminal_ids) and not incomplete
                                    and terminal_ids == set(positions))
                if history_complete:
                    history_complete = all(
                        (event := turn.tool_events.get(event_id)) is not None
                        and event.get('id') == event_id
                        and event.get('tool') == 'terminal' and event.get('completed') is True
                        and isinstance(event.get('native_command') or event.get('task_command'), dict)
                        for event_id in terminal_ids
                    )
                if history_complete:
                    # Every visible result in this turn must have a matching
                    # completed live hook receipt. A later unobserved write or
                    # other operation can invalidate chronology for recovery.
                    history_complete = all(
                        (event := turn.tool_events.get(event_id)) is not None
                        and event.get('id') == event_id
                        and event.get('completed') is True
                        and event.get('tool') == tool_name
                        for event_id, tool_name in visible_results.items()
                    )
                if not history_complete:
                    positions = {}
                file_calls = _ordered_file_calls(conversation_history, turn)
                tool_events = []
                for existing in turn.tool_events.values():
                    call_id = existing['id']
                    history_event = history_events.pop(call_id, None)
                    if history_event and history_event['tool'] == existing['tool']:
                        existing['origin'] = 'both'
                    if existing['tool'] == 'skill_view' and call_id in disputed_views:
                        # Keep a disputed path for exclusions even if duplicate
                        # history entries cannot establish a single outcome.
                        if (history_event and history_event['tool'] == 'skill_view'
                                and history_event['status'] in FAILED_TOOL_STATUSES):
                            existing['status'] = history_event['status']
                        else:
                            existing.update(status='unknown', countable=False, native_conflict=True)
                        existing.pop('skill_view_receipt', None)
                        existing.pop('skill_view_stub', None)
                        turn.dispute_view(call_id)
                    event = dict(existing)
                    for field_name in ('task_file', 'command_sample', 'result_sample', 'target'):
                        existing.pop(field_name, None)
                    if not file_calls and not event.get('task_file', {}).get('not_run'):
                        event.pop('task_file', None)
                    # Raw command/output evidence lives only until this
                    # publication attempt. Removing it from the in-memory
                    # turn also makes a retry fail closed after any failure.
                    command = existing.pop('native_command', None)
                    session_command = existing.pop('task_command', None)
                    event.pop('task_command', None)
                    position = positions.get(event.get('id'))
                    if not position and (command_sample := command or session_command):
                        event['command_sample'] = {
                            key: command_sample[key] for key in ('command', 'cwd', 'exit_code', 'output')
                        }
                    if session_command and position and event.get('tool') == 'terminal' and event.get('completed'):
                        event['task_command'] = {**session_command, 'start': position[0], 'end': position[1]}
                    if command is not None and position and event.get('tool') == 'terminal' \
                            and event.get('completed') is True:
                        event['native_command'] = {**command, 'start': position[0], 'end': position[1]}
                    else:
                        event.pop('native_command', None)
                    tool_events.append(event)
                tool_events.extend(event for call_id, event in history_events.items()
                                   if call_id not in turn.prior_ids
                                   and sha256(call_id.encode()).hexdigest() not in turn.prior_call_hashes)
                loaded = dict(turn.loaded)
                loaded.update((entry['path'], entry) for entry, source_id in turn.verified_views.values()
                              if source_id not in turn.tool_events)
                journal = turn.journal(finished_at_ms, end_tick=end_tick)
                if turn.fresh_session_ms and first_user_uid(conversation_history) == turn.first_user_uid:
                    journal['fresh_session_ms'] = turn.fresh_session_ms
                receipt, _ = self.record(key, turn.id, turn.project, 'assistant', assistant_response,
                                            loaded=loaded.values(),
                                            uid=uid if isinstance(uid, str) and uid else None,
                                            model_steps=len(turn.model_steps),
                                            tool_events=tool_events,
                                            capture_facts={
                                                'journal': journal,
                                                'available': [Path(path).parent.name for path in list(turn.inventory)[:128]],
                                                'native_loaded': list(turn.lifecycle_loads),
                                                'reused_after_patch': [name for name, reused in turn.lifecycle_loads.items()
                                                                       if reused],
                                                'review_signals': {key: review_signals[key] for key in (
                                                    'tool_iterations_since_skill_review', 'skill_nudge_interval',
                                                    'skill_review_due', 'background_review_enabled')
                                                    if key in review_signals and type(review_signals[key]) in (int, bool)}
                                                if isinstance(review_signals, dict) else {},
                                            },
                                            scope_root=turn.project if turn.managed_defaults else None)
                turn.finished = receipt in {'inserted', 'duplicate'}
                turn.abandoned = receipt == 'abandoned'
            except (OSError, RuntimeError, ValueError, KeyError):
                LOG.debug('Could not record the Hermes reply in SkillCraft', exc_info=True)
                return
        if receipt == 'inserted':
            self.deliver(key, turn.project, turn.id, turn.auto_import)
        elif receipt == 'duplicate' and turn.auto_import:
            self.retry_session(key, project=turn.project)
