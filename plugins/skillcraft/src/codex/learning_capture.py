#!/usr/bin/env python3
"""Collect SkillCraft evidence from trusted Codex hook events."""

from collections import Counter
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

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'skills/skillcraft'))

from scripts import python_runtime

SUBPROCESS_TIMEOUT_SECONDS = 4
RECONCILE_TIMEOUT_SECONDS = 1.25
NATIVE_SESSION = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
DIAGNOSTIC_BYTES = 128 * 1024
TRANSCRIPT_BYTES = 8 * 1024 * 1024
ABORTED = {'turn_aborted', 'turn_failed', 'turn_interrupted'}
TURN_OUTCOMES = {'task_complete': 'completed', 'turn_aborted': 'cancelled',
                 'turn_interrupted': 'cancelled', 'turn_failed': 'error'}
TEXT_DELTAS = {'agent_message_delta', 'agent_message_content_delta'}
MAX_TIMING_FRAGMENTS = 4096
COMMAND_TOOLS = {'command', 'exec', 'exec_command', 'bash', 'shell'}
RECOVERY_STATUSES = {
    'event_rejected', 'transcript_unavailable', 'policy_inactive', 'transcript_rejected',
    'scan_pending', 'reconciled', 'recovered', 'skipped',
}
RECOVERY_SKIP_REASONS = {
    'already_captured', 'before_approval', 'generated_input', 'non_composer_input',
    'prompt_provenance_unverified', 'timestamps_unverified', 'turn_identity_unverified',
    'turn_incomplete', 'workspace_mismatch', 'workspace_unverified',
    'event_rejected', 'policy_inactive', 'state_unavailable', 'transcript_rejected',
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


class PythonUnavailable(Exception):
    def __init__(self, version=None, *, package_error=False):
        self.version = version
        self.package_error = package_error


class _TurnPython:
    """A positive prompt check can cover local bookkeeping in that turn only."""

    def __init__(self, session, turn, previous=None):
        self.scope = (session, turn, python_runtime.REQUIRED, 'SKILLCRAFT_VENV' in os.environ)
        self.previous = previous
        self.verified = None

    def stamp(self, files):
        return hashlib.sha256(os.fsencode(repr((self.scope, files)))).hexdigest()


def _python_files(path):
    """Return a reusable CPython prefix, if known, and the identity of the installation."""
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns)

    def optional(file):
        try:
            return identity(file.stat())
        except FileNotFoundError:
            return None

    try:
        if not path.is_absolute() or not os.access(path, os.X_OK):
            return None
        target = path.resolve(strict=True)
        info = target.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        directory = path.parent.resolve(strict=True)
        config_dirs = dict.fromkeys((path.parent, path.parent.parent, directory.parent))
        configs = tuple(optional(folder / 'pyvenv.cfg') for folder in config_dirs)
        files = (str(path), str(directory), str(target), identity(path.lstat()), identity(info), configs)
    except (OSError, RuntimeError, ValueError):
        return None

    # A launcher can stay in place during a framework or shared library
    # update. Unknown layouts must still get the normal version probe.
    try:
        if target.parent.name == 'bin' and re.fullmatch(r'python3\.\d+t?', target.name):
            prefix = target.parent.parent
            lib = prefix / 'lib'
            libraries = (optional(prefix / 'Python'), optional(lib / f'lib{target.name}.dylib'),
                         optional(lib / f'lib{target.name}.so.1.0'))
            stdlib = lib / target.name
            codecs = tuple(optional(stdlib / 'encodings' / name)
                           for name in ('__init__.py', 'aliases.py', 'utf_8.py'))
            if any(libraries) and all(codecs):
                # macOS framework builds launch a second executable in Python.app.
                app = optional(prefix / 'Resources/Python.app/Contents/MacOS/Python')
                return str(prefix), (*files, libraries, app, codecs, optional(stdlib / 'linecache.py'))
    except OSError:
        pass
    return None, files


# Run this optional check inside the isolated version probe. Keep the loaded
# library names in that process. A separate dependency outside the tracked
# runtime (e.g. a package manager's libintl) means we must probe each time.
_DIRECT_CHECK = """
def direct(path, prefix):
    if sys.implementation.name != 'cpython':
        return False
    import os
    # macOS can canonicalize the venv directory. Preserve the final name
    # and directory identity so a delegation to another bin does not match.
    if sys.executable != path and (
        os.path.basename(sys.executable) != os.path.basename(path) or
        os.path.realpath(os.path.dirname(sys.executable)) != os.path.realpath(os.path.dirname(path))
    ):
        return False
    if os.path.realpath(sys.base_prefix) != prefix:
        return False
    from ctypes.util import dllist
    binary = os.path.realpath(path)
    name = os.path.basename(binary)
    known = {binary, prefix + '/Python', prefix + '/Resources/Python.app/Contents/MacOS/Python',
             prefix + '/lib/lib' + name + '.dylib', prefix + '/lib/lib' + name + '.so.1.0'}
    images = dllist()
    system = ('/System/Library/', '/usr/lib/') if sys.platform == 'darwin' else ('/lib/', '/lib64/', '/usr/lib/')
    for image in images:
        if not image or image.startswith(system) or image.startswith('linux-vdso.'):
            continue
        if image not in known and not image.startswith(prefix + '/lib/' + name + '/lib-dynload/'):
            return False
    return bool(images)

try:
    if direct(sys.argv[1], sys.argv[2]):
        print(sys.argv[3])
except Exception:
    pass
"""


def _interpreter_version(path, *, prefix=None):
    """Only ask for the version. Do not send project input to an unchecked runtime."""
    try:
        command = 'import sys; print(*sys.version_info)'
        args = []
        if prefix:
            # A launcher may delegate to a different Python on every invocation.
            marker = os.urandom(16).hex()
            args = [str(path), prefix, marker]
            command += _DIRECT_CHECK
        result = subprocess.run(
            [str(path), '-I', '-S', '-B', '-c', command, *args],
            cwd='/', env={'PATH': os.defpath}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=1,
        )
    except subprocess.SubprocessError:
        # Optional inspection must not disqualify an otherwise usable Python.
        if prefix:
            return _interpreter_version(path)
        return None, False
    except OSError:
        return None, False
    output = result.stdout
    direct = bool(prefix) and output.endswith(b'\n' + marker.encode('ascii') + b'\n')
    if direct:
        output = output[:-len(marker) - 1]
    version = re.fullmatch(rb'(\d{1,3}) (\d{1,3}) (\d{1,3}) (alpha|beta|candidate|final) (\d{1,3})\n',
                           output)
    if version:
        major, minor, micro, level, serial = version.groups()
        return (int(major), int(minor), int(micro), level.decode('ascii'), int(serial)), direct
    return None, False


def python_executable(plugin_root, *, check=None):
    configured = os.environ.get('SKILLCRAFT_VENV')
    if configured is not None:
        candidates = [Path(configured) / 'bin/python']
    else:
        xdg_data = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share'))
        candidates = [
            plugin_root / 'skills/skillcraft/.venv/bin/python',
            xdg_data / 'skillcraft/venv/bin/python',
            Path.home() / '.local/share/skillcraft/venv/bin/python',
        ]
    detected = None
    for candidate in dict.fromkeys(candidates):
        before = _python_files(candidate)
        if before is None:
            continue
        prefix, files = before
        stamp = check.stamp(files) if check and prefix else None
        if stamp and stamp == check.previous:
            # A receipt is never authority to launch an interpreter.
            return None
        version, direct = _interpreter_version(candidate, prefix=prefix if stamp and not check.previous else None)
        if version and python_runtime.supported(version):
            if before != _python_files(candidate):
                raise PythonUnavailable()
            if direct:
                check.verified = stamp
            return str(candidate)
        detected = detected or version
    if configured is not None:
        raise PythonUnavailable(detected)
    # Desktop can run the hook with Apple's Python 3.9, even when a newer
    # Python comes first in the user's interactive shell.
    if sys.executable and python_runtime.supported(sys.version_info):
        return sys.executable
    raise PythonUnavailable(detected or sys.version_info)


def _new_python_notice(state_path, message):
    """Coalesce duplicate prompts without overwriting a pending turn or keeping its text."""
    if not state_path:
        return True
    marker = state_path.with_suffix('.python-notice')
    try:
        if marker.parent.is_symlink():
            return True
        if message is None and not marker.exists():
            return False
        # diagnostic() creates the private data directory before we get here.
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(marker, flags | (os.O_CREAT if message is not None else 0), 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                return True
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            if message is None:
                # Reset only the private digest on the descriptor we checked.
                if info.st_size == hashlib.sha256().digest_size:
                    os.ftruncate(fd, 0)
                return False
            digest = hashlib.sha256(message.encode()).digest()
            if os.read(fd, len(digest) + 1) == digest:
                return False
            os.ftruncate(fd, 0)
            os.pwrite(fd, digest, 0)
        finally:
            os.close(fd)
    except OSError:
        # A read-only profile can still receive a warning.
        pass
    return True


def inventory(python, script, project, *, activate=False, model=None, **options):
    args = ['native-inventory', project, 'codex', '--include-home'] if activate else ['inventory', project]
    if activate:
        args.extend(('--codex-home', str(codex_profile().resolve())))
    if activate and model:
        args.extend(('--model', model))
    return run_capture(python, script, project, args, 'inventory', SUBPROCESS_TIMEOUT_SECONDS, **options)


def run_capture(python, script, project, args, stage, timeout, *, payload=None, receipt=False, retry=None):
    environment = os.environ.copy()
    if receipt:
        environment['SKILLCRAFT_CAPTURE_RECEIPT'] = '2' if payload and payload.get('role') else '1'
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
        if retry:
            path, marker = retry
            try:
                write_state(path, {**read_state(path, project), 'cli_timeout': marker})
            except OSError:
                diagnostic(project, stage, 'state_unavailable')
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


def observe(python, script, payload, *, receipt=None, **options):
    project = payload['project']
    roles = {'user': 'prompt', 'assistant': 'stop', 'abandoned': 'abandon'}
    stage = roles.get(payload.get('role'), 'orphan_stop')
    result = run_capture(python, script, project, ['observe'], stage, SUBPROCESS_TIMEOUT_SECONDS,
                         payload=payload, receipt=True, **options)
    if isinstance(result, dict):
        if result.get('status') in {'duplicate', 'abandoned'}:
            return True
        if result.get('status') == 'rejected':
            diagnostic(project, stage, 'not_inserted')
            return False
        if result.get('inserted') is False and payload.get('role') != 'abandoned':
            diagnostic(project, stage, 'not_inserted')
            return False
        if receipt is not None and isinstance(result.get('request_anchor'), dict):
            receipt['request_anchor'] = result['request_anchor']
        if result.get('status') in {'recovered', 'skipped'}:
            reason = result.get('reason')
            diagnostic(project, stage, reason if isinstance(reason, str) and reason in RECOVERY_SKIP_REASONS
                       else result['status'])
    return result is not None


def recovery_event(event):
    # Prompt and answer come from the rollout, never from this envelope.
    return {key: event[key] for key in ('cwd', 'session_id', 'turn_id', 'hook_event_name', 'transcript_path',
                                        'stop_hook_active', 'agent_id', 'agent_type') if key in event}


def reconcile(python, script, project, event, *, desktop_live=False):
    transcript = event.get('transcript_path')
    session = event.get('session_id')
    if not isinstance(session, str) or not NATIVE_SESSION.fullmatch(session):
        return None
    if not isinstance(transcript, str):
        diagnostic(project, 'reconcile', 'transcript_unavailable')
        return None
    if not Path(transcript).is_relative_to(codex_profile().resolve() / 'sessions'):
        diagnostic(project, 'reconcile', 'transcript_rejected')
        return None
    result = run_capture(python, script, project, ['observe'], 'reconcile', RECONCILE_TIMEOUT_SECONDS,
                         payload={'project': project, 'desktop_reconcile': recovery_event(event)}, receipt=True)
    if not isinstance(result, dict):
        if desktop_live:
            # A busy journal or registry can outlast the scan. Retry only
            # the foreground signal, never the scan or capture of hook text.
            hint = {**recovery_event(event), 'priority_only': True}
            run_capture(python, script, project, ['observe'], 'reconcile', RECONCILE_TIMEOUT_SECONDS,
                        payload={'project': project, 'desktop_reconcile': hint}, receipt=True)
        return {'status': 'scan_pending'}
    status = result.get('status')
    if status in RECOVERY_STATUSES and (status != 'reconciled' or result.get('recovered') or result.get('skipped')):
        counts = {key: result[key] for key in ('recovered', 'skipped', 'attachments')
                  if type(result.get(key)) is int and result[key] >= 0}
        diagnostic(project, 'reconcile', status, **counts)
    reasons = result.get('skip_reasons')
    if isinstance(reasons, dict):
        for reason in sorted(RECOVERY_SKIP_REASONS & reasons.keys()):
            if type(reasons[reason]) is int and reasons[reason] > 0:
                diagnostic(project, 'reconcile', reason, skipped=reasons[reason])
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


def rollout_header(stream):
    try:
        first = json.loads(stream.readline(256 * 1024))
        header = first.get('payload') if first.get('type') == 'session_meta' else None
        return header if isinstance(header, dict) else None
    except (AttributeError, ValueError):
        return None


def same_project(project, prior_root):
    """A child directory may have its own enrollment, including an explicit opt-out."""
    if not isinstance(prior_root, str) or project == prior_root:
        return True
    from scripts.learning_defaults import native_root

    directory = Path(project)
    prior = Path(prior_root)
    if not directory.is_relative_to(prior) or '..' in directory.parts:
        return False
    try:
        if directory.resolve(strict=True) != directory:
            return False
        # Match enrollment precedence. An authored policy wins. Without one,
        # a nested repository can have its own managed approval.
        home = Path.home().resolve()
        for root in (directory, *directory.parents):
            if root == home:
                break
            try:
                (root / '.skillcraft/learning.json').lstat()
            except FileNotFoundError:
                if root == prior:
                    break
                continue
            return root == prior
        return native_root(directory) == prior
    except (OSError, RuntimeError, ValueError):
        return False


def capture_route(path, session, project, prior_root, same):
    """Distinguish a verified Desktop callback from CLI or unrecognized sources."""
    if not isinstance(path, str) or not NATIVE_SESSION.fullmatch(session):
        return None
    try:
        rollout = Path(path)
        directory = codex_profile().resolve() / 'sessions'
        if not rollout.is_absolute() or not rollout.is_relative_to(directory):
            return None
        if (not rollout.name.startswith('rollout-') or not rollout.name.endswith(f'-{session}.jsonl')
                or rollout.resolve(strict=True) != rollout):
            return 'scoped'
        with os.fdopen(os.open(rollout, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return 'scoped'
            header = rollout_header(stream)
        if not header or header.get('id') != session:
            return 'scoped'
        client = turn_client(header)
        if client == 'codex_desktop':
            if (not same or header.get('thread_source') != 'user' or header.get('parent_thread_id')
                    or not header.get('cwd') or header.get('cwd') not in (project, prior_root)):
                return 'scoped'
            return 'desktop'
        if client == 'codex_cli':
            return 'cli'
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError, ValueError):
        return 'scoped'


def requires_typed(route, result):
    if not isinstance(result, dict):
        return route == 'desktop'
    return (result.get('require_typed') is True or
            (route == 'desktop' and result.get('status') in {'event_rejected', 'scan_pending', 'transcript_rejected'}))


def rollout_tail(path):
    if not isinstance(path, str):
        return None, []
    try:
        transcript = Path(path)
        if not transcript.is_file():
            return None, []
        with transcript.open('rb') as stream:
            header = rollout_header(stream)
            size = stream.seek(0, os.SEEK_END)
            if size > TRANSCRIPT_BYTES:
                stream.seek(-TRANSCRIPT_BYTES, os.SEEK_END)
                stream.readline()
            else:
                stream.seek(0)
            return header, stream.read(TRANSCRIPT_BYTES).splitlines()
    except OSError:
        return None, []


def versioned_reads(path, session, turn, versions, *, identity=None, candidates_seen=None):
    if not versions:
        return []
    expected = {}
    for version in versions:
        if isinstance(version, dict) and isinstance(version.get('path'), str) and isinstance(version.get('hash'), str):
            expected.setdefault(version['hash'], {})[Path(version['path'])] = version
    header, lines = rollout_tail(path)
    if identity is not None and (not header or header.get('id') != session):
        return []
    matches = {}
    seen = {}
    conflicts = set()
    for line in lines:
        try:
            row = json.loads(line)
            payload = row['payload']
            if (row['type'] != 'event_msg' or payload['type'] != 'item_completed'
                    or payload['thread_id'] != session or payload['turn_id'] != turn):
                continue
            item = payload['item']
            call_id = item.get('id')
            if identity is not None and call_id != identity:
                continue
            if isinstance(call_id, str) and 0 < len(call_id) <= 256:
                if call_id in seen and seen[call_id] != item:
                    conflicts.add(call_id)
                seen[call_id] = item
            else:
                call_id = None
            if item['type'] != 'CommandExecution' or item['status'] != 'completed' or item['exit_code'] != 0:
                continue
            if identity is not None:
                parts = item.get('parsed_cmd')
                if (type(item['exit_code']) is not int or not isinstance(parts, list) or len(parts) != 1
                        or parts[0].get('type') != 'read'):
                    continue
            cwd = urlsplit(item['cwd'])
            if (cwd.scheme not in {'', 'file'} or cwd.netloc not in {'', 'localhost'} or not cwd.path.startswith('/')
                    or (identity is not None and (cwd.query or cwd.fragment))):
                continue
            output = item['aggregated_output']
            if not isinstance(output, str):
                continue
            candidates = expected.get(hashlib.sha256(output.encode()).hexdigest())
            if candidates:
                source = command_skill_path(item, Path(unquote(cwd.path)), candidates)
                if source in candidates:
                    matches[(call_id, source)] = candidates[source]
                    if candidates_seen is not None:
                        candidates_seen.add(candidates[source]['path'])
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            continue
    return [(call_id, version) for (call_id, _), version in matches.items()
            if call_id not in conflicts]


def confirmed_reads(path, session, turn, versions, tool_events=(), *, candidates_seen=None):
    # A stable tree cannot validate a failed or disputed native read.
    disputed = {event['id'] for event in tool_events
                if event.get('native_conflict') or event['status'] not in {'ok', 'unknown'}}
    reads = versioned_reads(path, session, turn, versions, candidates_seen=candidates_seen)
    return list({version['path']: version for identity, version in reads if identity not in disputed}.values())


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
    """Keep the native transcript item and corroborate it with the matching hook."""
    merged = {**previous, 'origin': 'both'}
    statuses = {previous['status'], incoming['status']} - {'unknown'}
    command = previous.get('native_command')
    same_tool = (previous['tool'].lower() == incoming['tool'].lower()
                 or previous['tool'] in {'mcp', 'tool'}
                 or previous['tool'] in COMMAND_TOOLS and incoming['tool'].lower() in COMMAND_TOOLS)
    if (incoming['id'] != previous['id'] or previous.get('native_conflict') or incoming.get('native_conflict')
            or not same_tool or len(statuses) > 1
            or ('native_command' in incoming and incoming['native_command'] != command)):
        return {'id': previous['id'], 'tool': previous['tool'], 'status': 'unknown',
                'completed': True, 'countable': False, 'origin': 'both', 'native_conflict': True}
    merged['status'] = next(iter(statuses), 'unknown')
    if command and merged['status'] not in {'unknown', 'ok' if command['exit_code'] == 0 else 'error'}:
        merged.pop('native_command', None)
    return merged


def _tool_command(event):
    inputs = event.get('tool_input')
    command = inputs.get('command') if isinstance(inputs, dict) else None
    return command if isinstance(command, str) else None


def _may_read_skill(event):
    tool = event.get('tool_name')
    if not isinstance(tool, str) or tool.lower() not in COMMAND_TOOLS:
        return False
    command = _tool_command(event)
    return command is None or 'SKILL.md' in command


def read_checkpoint(event, identity, state, python, script, project, automatic):
    """Record a fresh inventory only for a candidate read in the pending turn."""
    versions = state.get('versions')
    if not isinstance(versions, list) or not versions or (automatic and not state.get('automation')):
        return []
    names_skill = _tool_command(event) is not None  # The caller filtered out unrelated commands.
    # Older hooks can omit the command. The matching native completion can
    # also resolve relative paths before inventory is taken.
    matches = versioned_reads(event.get('transcript_path'), event['session_id'],
                              event['turn_id'], versions, identity=identity)
    if not names_skill and not matches:
        return []
    current = inventory(python, script, project)
    if not isinstance(current, list):
        return []
    # Hook arguments only decide whether to take a checkpoint. Stop binds the
    # exact file path and digest against the native completed read.
    candidates = versions if names_skill else [version for _, version in matches]
    return [{key: version[key] for key in ('path', 'hash', 'snapshot_hash')}
            for version in candidates if isinstance(version, dict) and version in current
            and isinstance(version.get('path'), str)
            and all(isinstance(version.get(key), str) and re.fullmatch(r'[0-9a-f]{64}', version[key])
                    for key in ('hash', 'snapshot_hash'))]


def post_tool_use(event, state_path, turn, state, *, python, script, project, automatic):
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
        elif type(result.get('exit_code')) is int:
            if tool.lower() in COMMAND_TOOLS and result['exit_code'] != 0:
                status = 'error'
            elif tool == 'Bash':
                status = 'ok'
    checkpoint = (read_checkpoint(event, identity, state, python, script, project, automatic)
                  if python is not None and status != 'error' and _may_read_skill(event) else [])
    path = tool_state_path(state_path, turn)
    lock_path = path.with_suffix('.lock')
    try:
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = read_state(path)
            if read_state(state_path).get('pending_turn') != turn:
                return
            sample = {'id': identity, 'tool': tool, 'status': status, 'completed': True}
            if checkpoint:
                sample['read_checkpoint'] = checkpoint
            previous = data.get(identity)
            if isinstance(previous, dict):
                statuses = {previous.get('status', 'unknown'), status} - {'unknown'}
                if previous.get('tool') != tool or len(statuses) > 1 or previous.get('native_conflict'):
                    sample.update(status='unknown', native_conflict=True, countable=False)
                    sample.pop('read_checkpoint', None)
                else:
                    sample = {**previous, **sample, 'status': next(iter(statuses), 'unknown')}
                    # Preserve the snapshot from the first hook delivery.
                    if 'read_checkpoint' in previous:
                        sample['read_checkpoint'] = previous['read_checkpoint']
                    else:
                        sample.pop('read_checkpoint', None)
            data[identity] = sample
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
                conflict.update(countable=False, native_conflict=True)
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
    header, lines = rollout_tail(path)
    header_matches = header is not None and header.get('id') == session
    for line in lines:
        try:
            row = json.loads(line)
            payload = row.get('payload', {})
            if (row.get('type') != 'event_msg' or payload.get('turn_id') != turn
                    or payload.get('root_turn_id', turn) != turn
                    or payload.get('type') not in ABORTED):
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


def request_count(state, turn):
    requests = state.get('completed_model_requests', {})
    items = requests.get(turn, []) if isinstance(requests, dict) else []
    return len({item for item in items if isinstance(item, str)}) if isinstance(items, list) else 0


def turn_usage(events, session, turn, model_steps):
    """Match untagged CLI counters only across an unambiguous series of requests."""
    if not model_steps:
        return None
    fields = {'input_tokens': 'input_tokens', 'output_tokens': 'output_tokens',
              'cached_input_tokens': 'cache_read_tokens', 'cache_write_input_tokens': 'cache_write_tokens'}
    active = previous = None
    samples = []
    for event in events:
        kind, identity = event['type'], event.get('turn_id')
        if kind == 'task_started':
            if active or not identity or (identity == turn and samples):
                return None
            active = identity
        if active == turn and (event.get('thread_id', session) != session
                               or event.get('root_turn_id', turn) != turn
                               or event.get('turn_id', turn) != turn):
            return None
        if kind in ABORTED or kind == 'task_complete':
            if active == turn:
                break
            active = None
        if kind != 'token_count':
            continue
        info = event.get('info')
        if not isinstance(info, dict):
            continue
        total, last = info.get('total_token_usage'), info.get('last_token_usage')
        if active == turn:
            if not isinstance(total, dict) or not isinstance(last, dict):
                return None
            if previous == total:
                continue
            delta = {}
            for source, target in fields.items():
                prior = previous.get(source) if isinstance(previous, dict) else 0
                current, step = total.get(source), last.get(source)
                if (all(type(v) is int and 0 <= v < 2**63 for v in (prior, current, step))
                        and current - prior == step):
                    delta[target] = step
            if 'input_tokens' not in delta or 'output_tokens' not in delta:
                return None
            samples.append(delta)
        previous = total
    if len(samples) != model_steps:
        return None
    return {key: sum(row[key] for row in samples) for key in fields.values() if all(key in row for row in samples)}


def turn_client(header):
    if not header:
        return 'codex'
    source, originator = header.get('source'), header.get('originator')
    if originator == 'skillcraft_ingress':
        return 'codex'
    desktop = originator in ('Codex Desktop', 'codex_desktop', 'codex_app') or source == 'desktop'
    cli = (originator in ('codex_cli_rs', 'codex_cli') or source == 'cli'
           or (originator == 'codex_exec' and source == 'exec'))
    if desktop and not cli:
        return 'codex_desktop'
    if cli and not desktop:
        return 'codex_cli'
    return 'codex'


def prompt_journal(path, session, *, live):
    journal = {'adjacent_only': True}
    if not live:
        return journal
    header = None
    if isinstance(path, str):
        try:
            transcript = Path(path)
            if transcript.is_file():
                with transcript.open('rb') as stream:
                    header = rollout_header(stream)
        except OSError:
            pass
    if header is None or header.get('id') == session:
        journal.update(client=turn_client(header), timing={'live': True})
        if header and journal['client'] in ('codex_desktop', 'codex_cli'):
            journal['rollout'] = path
        if header and isinstance(header.get('model_provider'), str):
            journal['timing']['provider'] = header['model_provider']
    return journal


def rollout_time_ms(row):
    timestamp = row.get('timestamp')
    if isinstance(timestamp, str):
        stamp = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        if stamp.tzinfo is not None:
            elapsed = stamp - datetime(1970, 1, 1, tzinfo=timezone.utc)
            millis = (elapsed.days * 86400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000
            if millis > 0:
                return millis
    return None


def fresh_session_ms(header, lines, session, turn, answer):
    """Prove the live answer belongs to the first user turn in the rollout."""
    origin = header.get('originator'), header.get('source')
    if (origin not in (('codex_exec', 'exec'), ('codex_cli_rs', 'cli'), ('Codex Desktop', 'vscode'))
            or header.get('session_id', session) != session or header.get('thread_source') != 'user'
            or header.get('parent_thread_id') or header.get('forked_from_id')):
        return None

    def scoped(fields):
        return (fields.get('turn_id', turn) == fields.get('root_turn_id', turn) == turn
                and fields.get('session_id', session) == fields.get('thread_id', session) == session
                and not (fields.get('parent_turn_id') or fields.get('initiating_agent_path')))

    allowed_kinds = {'user.text', 'agents_md.instructions', 'environments.environment_context',
                     'skills.selected_skill_instructions', 'host_skills.instructions', 'permissions.instructions'}
    started = user = final = False
    try:
        created = rollout_time_ms(header)
        if created is None or not lines:
            return None
        initial = json.loads(lines[0])
        if (initial.get('type') != 'session_meta' or initial.get('payload') != header
                or type(initial.get('ordinal')) is not int or initial['ordinal'] != 0
                or (recorded := rollout_time_ms(initial)) is None or created > recorded):
            return None
        for ordinal in range(1, len(lines)):
            row = json.loads(lines[ordinal])
            if type(row.get('ordinal')) is not int or row['ordinal'] != ordinal:
                return None
            row_type, payload = row['type'], row['payload']
            kind = payload.get('type')
            if row_type in {'session_meta', 'compacted'}:
                return None
            if row_type == 'event_msg' and kind == 'task_started':
                attribution = payload.get('turn_attribution')
                triggers = {'exec'} if origin[1] == 'exec' else {'composer', 'queue'}
                if (started or payload.get('turn_id') != turn or not scoped(payload)
                        or not isinstance(attribution, dict) or not scoped(attribution)
                        or attribution.get('turn_trigger') not in triggers
                        or (start := rollout_time_ms(row)) is None or start < recorded):
                    return None
                started = True
            elif row_type == 'event_msg' and kind in TURN_OUTCOMES:
                if kind != 'task_complete' or payload.get('turn_id') != turn or not scoped(payload):
                    return None
                break
            elif row_type == 'turn_context' and (not started or payload.get('turn_id') != turn or not scoped(payload)):
                return None
            elif row_type == 'response_item' and kind == 'message' and payload.get('role') in {'user', 'assistant'}:
                metadata = payload.get('internal_chat_message_metadata_passthrough')
                if (not started or not scoped(payload) or not isinstance(metadata, dict)
                        or metadata.get('turn_id') != turn or not scoped(metadata)):
                    return None
                if payload['role'] == 'user':
                    kinds = set(metadata['content_item_kinds'])
                    if not kinds or kinds - allowed_kinds:
                        return None
                    if 'user.text' in kinds:
                        if (user or final or not any(part.get('type') == 'input_text'
                                and isinstance(part.get('text'), str) and part['text'].strip()
                                for part in payload.get('content', []))):
                            return None
                        user = True
                elif payload.get('phase') == 'final_answer':
                    if not user or final:
                        return None
                    text = ''.join(part['text'] for part in payload['content'] if part['type'] == 'output_text')
                    # The Stop payload can omit a single trailing memory citation.
                    visible, marker, citation = text.partition('<oai-mem-citation>')
                    final = (text == answer or (marker and visible == answer
                             and '<oai-mem-citation>' not in citation
                             and citation.count('</oai-mem-citation>') == 1
                             and citation.rstrip().endswith('</oai-mem-citation>')))
                    if not final:
                        return None
        return created if final else None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def native_boundary_ms(row, seconds):
    coarse = seconds * 1000 if type(seconds) is int and 0 < seconds < 2**53 else None
    try:
        stamp = rollout_time_ms(row)
    except (ValueError, OverflowError):
        stamp = None
    # The envelope timestamp can refine the second recorded by the native
    # event. A timestamp outside that second cannot refine its boundary.
    if stamp is not None and (coarse is None or stamp // 1000 * 1000 == coarse):
        return coarse or stamp, stamp, True
    return coarse, coarse, False


def catalog_visibility(text, versions):
    opening = '<skills_instructions>\n## Skills\n'
    closing = '\n</skills_instructions>'
    if not text.startswith(opening) or not text.endswith(closing):
        return []
    intro, roots_heading, listing = text[len(opening):-len(closing)].partition('\n### Skill roots\n')
    roots_text, skills_heading, skills_text = listing.partition('\n### Available skills\n')
    if not roots_heading or not skills_heading or not intro.strip().startswith('A skill is a set of local instructions'):
        return []
    roots = {}
    for line in roots_text.strip().splitlines():
        entry = re.fullmatch(r'- `(r[0-9]+)` = `(/[^`]*)`', line)
        if not entry:
            return []
        alias, root = entry.groups()
        if alias in roots or any(part in ('', '.', '..') for part in root[1:].split('/')):
            return []
        roots[alias] = root
    entries = []
    for line in skills_text.strip().splitlines():
        label, marker, filename = line.rpartition(' (file: ')
        entry = re.fullmatch(r'- ([^:\s]+(?::[^:\s]+)*):(?: (.*))?', label)
        if not marker or not entry or not filename.endswith('/SKILL.md)'):
            return []
        name, description = entry.groups()
        alias, _, relative = filename[:-1].partition('/')
        if alias not in roots or any(part in ('', '.', '..') for part in relative.split('/')):
            return []
        # Compare lexical paths. Rollout strings never authorize looking up a file.
        entries.append((name, f'{roots[alias]}/{relative}', 'shown' if description and description.strip() else 'hidden'))
    names = Counter(name for name, _, _ in entries)
    paths = Counter(path for _, path, _ in entries)
    states = {path: state for name, path, state in entries
              if names[name] == paths[path] == 1 and name == Path(path).parent.name}
    candidates = [version for version in versions if isinstance(version, dict) and isinstance(version.get('path'), str)]
    version_paths = Counter(version['path'] for version in candidates)
    return [{'path': path, 'snapshot_hash': digest, 'state': states[path]}
            for version in candidates if (path := version['path']) in states and version_paths[path] == 1
            and isinstance(digest := version.get('snapshot_hash'), str) and re.fullmatch(r'[0-9a-f]{64}', digest)]


class TurnSelection:
    """Collect only the native selection evidence inside a single root turn."""

    def __init__(self, session, turn, versions):
        self.session = session
        self.turn = turn
        self.versions = versions
        self.started = self.active = self.conflict = self.input_seen = False
        self.catalog = None
        self.explicit = False

    def scoped(self, fields):
        return (fields.get('turn_id', self.turn) == self.turn
                and fields.get('root_turn_id', self.turn) == self.turn
                and fields.get('thread_id', self.session) == self.session)

    def record(self, row_type, payload, root):
        kind = payload.get('type')
        if row_type == 'event_msg' and kind == 'task_started':
            self.conflict |= self.active or (root and self.started)
            self.active = root
            self.started |= root
        elif self.active and row_type == 'event_msg' and kind in TURN_OUTCOMES:
            self.conflict |= not root or kind != 'task_complete'
            self.active = False
        elif self.active and row_type == 'session_meta':
            self.conflict = True
        elif self.active and row_type == 'turn_context':
            self.conflict |= not root
            self.input_seen |= root
        elif self.active and row_type == 'event_msg' and kind == 'user_message':
            self.input_seen |= self.scoped(payload)
        elif self.active and row_type == 'response_item' and kind == 'message':
            self.message(payload)

    def message(self, payload):
        role = payload.get('role')
        before_input = not self.input_seen
        metadata = payload.get('internal_chat_message_metadata_passthrough')
        scoped = self.scoped(payload) and (metadata is None or isinstance(metadata, dict) and self.scoped(metadata))
        self.input_seen |= role == 'user' and scoped
        if not isinstance(metadata, dict) or not isinstance(kinds := metadata.get('content_item_kinds'), list):
            return
        current = scoped and metadata.get('turn_id') == self.turn
        injected = ('agents_md.instructions', 'environments.environment_context', 'skills.selected_skill_instructions')
        if (role == 'user' and current and not self.conflict and 'skills.selected_skill_instructions' in kinds
                and all(kind in injected for kind in kinds)):
            self.explicit = True
        if role != 'developer' or not before_input or 'host_skills.instructions' not in kinds:
            return
        if self.catalog is not None:
            self.catalog = []
            return
        self.catalog = []
        content = payload.get('content')
        entries = metadata.get('content_item_metadata')
        if (not current or kinds.count('host_skills.instructions') != 1 or not isinstance(content, list)
                or not isinstance(entries, list) or len(content) != len(entries) or len(content) != len(kinds)):
            return
        index = kinds.index('host_skills.instructions')
        entry, item = entries[index], content[index]
        if (isinstance(entry, dict) and isinstance(origin := entry.get('provenance'), dict)
                and origin.get('type') == 'skills' and isinstance(item, dict) and item.get('type') == 'input_text'
                and isinstance(text := item.get('text'), str)):
            self.catalog = catalog_visibility(text, self.versions)

    def facts(self):
        facts = {'explicit_selection': True} if self.explicit else {}
        if self.conflict or not self.started or not self.input_seen:
            facts['selection_uncertain'] = True
        elif self.catalog:
            facts['description_visibility'] = self.catalog
        return facts


def turn_journal(path, session, turn, *, abandoned=False, model_steps=0, live=False, anchor=None,
                 versions=None, fresh_answer=None):
    header, lines = rollout_tail(path)
    matches = header is not None and header.get('id') == session
    journal = {'client': turn_client(header if matches else None)}
    timing = {'live': True} if live and (header is None or matches) else {}
    if timing:
        journal['timing'] = timing
    if not matches:
        return journal
    if live and not abandoned and fresh_answer is not None:
        if (created := fresh_session_ms(header, lines, session, turn, fresh_answer)) is not None:
            journal['fresh_session_ms'] = created
    starts, native_starts, finishes, native_finishes = set(), set(), set(), set()
    answers = set()
    precise_clock = True
    task_ids, outcomes = set(), set()
    fragments, seen_fragments = [], set()
    identities = {'model': set(), 'provider': set()}
    provider = header.get('model_provider')
    if provider is not None:
        identities['provider'].add(provider if isinstance(provider, str) else None)
    bound_turn = live
    usage, counters = [], []
    terminal = ABORTED if abandoned else {'task_complete'}
    counter_events = ('task_started', 'token_count', *TURN_OUTCOMES)
    active = False
    metadata_seen = False
    selection = (TurnSelection(session, turn, versions) if live and not abandoned and versions is not None
                 and journal['client'] in {'codex_cli', 'codex_desktop'} and not header.get('parent_thread_id') else None)
    for line in lines:
        try:
            row = json.loads(line)
            row_type = row.get('type')
            payload = row.get('payload')
            if not isinstance(payload, dict):
                if selection and selection.active and row_type in ('event_msg', 'response_item', 'turn_context'):
                    selection.conflict = True
                continue
            root = (payload.get('turn_id') == turn and payload.get('thread_id', session) == session
                    and payload.get('root_turn_id', turn) == turn)
            if selection:
                selection.record(row_type, payload, root)
            if row_type == 'session_meta':
                # Resumed rollouts can have another record for the same session.
                if metadata_seen:
                    journal.pop('fresh_session_ms', None)
                metadata_seen = True
                provider = payload.get('model_provider')
                if payload.get('id') == session and provider is not None:
                    identities['provider'].add(provider if isinstance(provider, str) else None)
                continue
            if not abandoned and row_type == 'event_msg':
                native = payload.get('type')
                if native == 'task_started':
                    active = root
                elif native in TURN_OUTCOMES:
                    active = False
                elif native == 'thread_goal_updated' and active and payload.get('threadId') == session:
                    journal['goal_update_seen'] = True
            if model_steps and row_type == 'event_msg' and payload.get('type') in counter_events:
                counters.append(payload)
            if not root:
                continue
            if row_type == 'turn_context':
                bound_turn = True
                for source, target in (('model', 'model'), ('model_provider', 'provider')):
                    value = payload.get(source)
                    if value is not None:
                        identities[target].add(value if isinstance(value, str) else None)
                continue
            if row_type != 'event_msg':
                continue
            kind = payload.get('type')
            if kind == 'task_started':
                bound_turn = True
                seconds = payload.get('started_at')
                coarse, precise, refined = native_boundary_ms(row, seconds)
                precise_clock &= refined
                if type(seconds) is int and 0 < seconds < 2**53:
                    starts.add(coarse)
                if precise is not None:
                    native_starts.add(precise)
            elif kind in TURN_OUTCOMES:
                bound_turn = True
                outcomes.add(TURN_OUTCOMES[kind])
                coarse, precise, refined = native_boundary_ms(row, payload.get('completed_at'))
                precise_clock &= refined
                if coarse is not None:
                    finishes.add(coarse)
                if precise is not None:
                    native_finishes.add(precise)
                if kind in terminal and isinstance(native_usage := payload.get('usage'), dict):
                    total = {field: native_usage[field] for field in ('input_tokens', 'output_tokens',
                             'cache_read_tokens', 'cache_write_tokens')
                             if type(native_usage.get(field)) is int and 0 <= native_usage[field] < 2**63}
                    if total and total not in usage:
                        usage.append(total)
                if kind not in terminal:
                    continue
            elif kind == 'item_completed':
                item = payload.get('item')
                if (isinstance(item, dict) and item.get('type') == 'AgentMessage'
                        and item.get('phase') == 'final_answer'):
                    at = payload.get('completed_at_ms')
                    answers.add(at if type(at) is int and at > 0 else None)
                continue
            elif kind in TEXT_DELTAS:
                text = payload.get('delta')
                if (not outcomes and isinstance(text, str) and text.strip() and line not in seen_fragments
                        and (stamp := rollout_time_ms(row)) is not None):
                    seen_fragments.add(line)
                    fragments.append(stamp)
                continue
            else:
                continue
            task_id = payload.get('task_id')
            if isinstance(task_id, str) and 0 < len(task_id) <= 256 and task_id != turn:
                task_ids.add(task_id)
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            if selection and selection.active:
                selection.conflict = True
            continue
    if len(starts) == 1:
        journal['started_at_ms'] = starts.pop()
    if len(native_starts) == 1:
        timing['start_ms'] = native_starts.pop()
    terminal_conflict = len(outcomes) > 1
    if len(outcomes) == 1:
        timing['outcome'] = next(iter(outcomes))
        if len(finishes) == 1 and (finished := finishes.pop()) >= journal.get('started_at_ms', 1):
            journal['finished_at_ms'] = finished
        if len(native_finishes) == 1 and (finished := native_finishes.pop()) >= timing.get('start_ms', 1):
            timing['end_ms'] = finished
    if (fragments and 'start_ms' in timing and fragments[0] >= timing['start_ms']
            and all(a <= b for a, b in zip(fragments, fragments[1:]))
            and fragments[-1] <= timing.get('end_ms', fragments[-1])):
        timing['first_text_ms'] = fragments[0]
        if 'end_ms' in timing or (live and not terminal_conflict):
            timing['last_text_ms'] = fragments[-1]
        if len(fragments) <= MAX_TIMING_FRAGMENTS:
            timing['fragments_ms'] = fragments
    if any(field in timing for field in ('start_ms', 'first_text_ms', 'end_ms')):
        timing['clock'] = 'wall'
    # Stop can precede task_complete. An explicit final answer timestamps
    # delivery only. It never completes a turn or establishes first text.
    if live and anchor and precise_clock and 'start_ms' in timing and not abandoned:
        end = timing.get('end_ms')
        if not outcomes and len(answers) == 1:
            end = answers.pop()
        if end is not None and (not outcomes or outcomes == {'completed'}):
            timing.update(request_anchor=anchor, delivered_ms=end)
    for field, values in identities.items():
        if field == 'provider' and not bound_turn:
            continue
        if (len(values) == 1 and isinstance(value := next(iter(values)), str)
                and re.fullmatch(r'[A-Za-z0-9._-]{1,160}', value)):
            timing[field] = value
    if timing:
        journal['timing'] = timing
    if len(task_ids) == 1:
        journal['task_id'] = task_ids.pop()
    if not terminal_conflict and len(usage) == 1:
        journal['usage'] = usage.pop()
    elif not terminal_conflict and not usage and (measured := turn_usage(counters, session, turn, model_steps)):
        journal['usage'] = measured
    if selection:
        selection.conflict |= terminal_conflict
        journal['selection'] = selection.facts()
    return journal


def turn_tools(path, session, turn, state_path):
    events = {item['id']: {**item, 'origin': 'transcript'} for item in completed_tool_events(path, session, turn)}
    transcript_events = bool(events)
    unordered = False
    reads = []
    hooks = read_state(tool_state_path(state_path, turn)) if state_path else {}
    for identity, item in hooks.items():
        if not isinstance(item, dict):
            continue
        checkpoint = item.pop('read_checkpoint', [])
        previous = events.get(identity)
        conflict = item.get('native_conflict') is True
        unordered |= conflict or previous is None
        if previous is not None:
            events[identity] = merge_tool_event(previous, item)
            unordered |= events[identity].get('countable') is False and previous.get('countable') is not False
        else:
            events[identity] = {**item, 'origin': 'hook'}
            if transcript_events or conflict:
                # Calls with differently named native IDs may be duplicates.
                events[identity]['countable'] = False
        if not events[identity].get('native_conflict') and events[identity]['status'] in {'ok', 'unknown'} and checkpoint:
            reads.extend({**version, 'id': read_id} for read_id, version in
                         versioned_reads(path, session, turn, checkpoint, identity=identity))
    if unordered:
        for item in events.values():
            item.pop('native_command', None)
    return list(events.values()), reads


def observe_abandoned(python, script, project, session, turn, path, state_path, state, automatic, *, live=False):
    journal = turn_journal(path, session, turn, abandoned=True, model_steps=request_count(state, turn), live=live)
    automation = state.get('automation') if automatic else enabled(project, automation=True)
    tools, reads = turn_tools(path, session, turn, state_path) if automation else ([], [])
    seen = set()
    versioned_reads(path, session, turn, state.get('versions', []), candidates_seen=seen)
    if seen:
        journal['exclude_candidates'] = [{'path': candidate} for candidate in sorted(seen)]
    fields = ('id', 'tool', 'status', 'completed', 'countable', 'origin', 'native_conflict')
    tools = [{field: tool[field] for field in fields if field in tool} for tool in tools]
    if reads:
        journal['reads'] = reads
    accepted = observe(python, script, {
        'project': project,
        **({'scope_root': project} if automatic else {}),
        'harness': 'codex', 'session': session, 'turn': turn, 'role': 'abandoned', 'text': '', 'loaded': [],
        'tool_events': tools, 'capture_facts': {'journal': journal},
    })
    if accepted and state_path:
        # A later prompt must not confirm an answer predating the cancellation.
        write_state(state_path, {
            **({'learning_root': project} if automatic else {}),
            'prompt_turns': state.get('prompt_turns', []),
        })
        discard_tool_state(state_path, turn)
    return accepted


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
    data_root = os.environ.get('PLUGIN_DATA')
    data_dir = Path(data_root).resolve() if data_root else None
    session_key = hashlib.sha256(session.encode()).hexdigest()
    state_path = data_dir / 'learning-capture' / f'{session_key}.json' if data_dir else None
    state = read_state(state_path, project) if state_path else {}
    child = bool(event.get('agent_id') or event.get('agent_type'))
    automatic = installed_user_plugin(plugin_root) and not child
    prior_root = state.get('learning_root')
    same = not automatic or same_project(project, prior_root)
    route = capture_route(event.get('transcript_path'), session, project, prior_root, same) if automatic else None
    unresolved_move = (route is None and not same
                       and (NATIVE_SESSION.fullmatch(session) or state.get('pending_turn') != turn
                            or event_name in {'SessionStart', 'UserPromptSubmit'}))
    scoped_desktop = route == 'scoped' or unresolved_move
    anchor = None
    closing = event_name == 'Stop' and state.get('pending_turn') == turn
    if not child and not scoped_desktop and (closing or event_name == 'SessionStart') and 'request_anchor' in state:
        # A rejected Stop or resumed session cannot supply a fresh clock.
        anchor = state.pop('request_anchor')
        try:
            write_state(state_path, state)
        except OSError:
            # Optional measurement must not prevent ordinary journal capture.
            diagnostic(project, 'hook', 'state_unavailable')
            anchor = None
    if not script.is_file():
        diagnostic(project, 'hook', 'script_unavailable')
        return 0
    # Desktop needs the actual callback directory even when the approved
    # journal is at an ancestor. Native inventory resolves the owner below.
    if automatic and not scoped_desktop and route != 'desktop' and isinstance(prior_root, str):
        project = prior_root
    stage = {'SessionStart': 'reconcile', 'UserPromptSubmit': 'prompt', 'Stop': 'stop',
             'PostToolUse': 'tool', 'PostModelRequest': 'hook'}.get(event_name)
    if not stage or (event_name == 'SessionStart' and not automatic):
        return 0
    if scoped_desktop and event_name in {'PostToolUse', 'PostModelRequest'}:
        return 0
    if event_name in {'PostToolUse', 'PostModelRequest'} and (
            child or not state_path or state.get('pending_turn') != turn):
        return 0
    active = automatic or enabled(project, automation=event_name == 'PostToolUse')
    if not active and event_name != 'Stop':
        return 0
    prompt = event_name == 'UserPromptSubmit' and not child
    try:
        if not python_runtime.valid_package(Path(__file__).resolve().parents[2]):
            raise PythonUnavailable(package_error=True)
        check = None
        if prompt and state_path:
            check = _TurnPython(session_key, turn)
        elif event_name == 'PostModelRequest' or (event_name == 'PostToolUse' and not _may_read_skill(event)):
            previous = state.get('turn_python')
            if isinstance(previous, str) and previous:
                check = _TurnPython(session_key, turn, previous)
        python = python_executable(plugin_root, check=check)
    except PythonUnavailable as error:
        if active:
            reason = 'python_3_14_required' if error.version else 'python_unavailable'
            diagnostic(project, stage, 'python_requirement_unavailable' if error.package_error else reason)
            if prompt:
                message = python_runtime.notice(error.version, package_error=error.package_error)
                if _new_python_notice(state_path, message):
                    print(json.dumps({'hookSpecificOutput': {
                        'hookEventName': 'UserPromptSubmit', 'additionalContext': message,
                    }}))
        return 0
    if not active:
        # Inventory starts rollback-only recovery if the approval was revoked
        # after an automatic tree swap. It will still reject normal capture.
        inventory(python, script, project)
        return 0
    if prompt:
        _new_python_notice(state_path, None)
    if event_name == 'PostToolUse':
        post_tool_use(event, state_path, turn, state, python=python, script=script,
                      project=project, automatic=automatic)
        return 0
    if event_name == 'PostModelRequest':
        if state_path:
            completed_model_request(event, project, session, turn, state_path, state)
        return 0
    if automatic and event_name == 'SessionStart' and event.get('source') in ('startup', 'resume'):
        start_scheduler_lifecycle(script.with_name('learning_agent_lifecycle.py'))
    if automatic and not state_path:
        return 0
    missed = state.get('cli_timeout')
    if event_name in {'UserPromptSubmit', 'Stop'} and isinstance(missed, dict) and missed.get('turn') == turn:
        # A redelivery cannot turn a timed-out request back into a direct
        # write, even if the native transcript is temporarily unavailable.
        if route == 'cli':
            reconcile(python, script, project, event)
        else:
            diagnostic(project, 'reconcile', 'transcript_unavailable')
        return 0
    if scoped_desktop:
        recovered = reconcile(python, script, project, event, desktop_live=prompt or event_name == 'Stop')
        if event_name == 'Stop' and (not recovered or recovered.get('latest') != turn):
            observe(python, script, {'project': project, 'desktop_stop': event})
        return 0
    if event_name == 'SessionStart':
        reconcile(python, script, project, event)
        return 0
    if automatic and event_name == 'Stop' and state.get('pending_turn') != turn:
        # The journal process verifies the current policy and native source before recovery.
        recovered = reconcile(python, script, project, event, desktop_live=route == 'desktop')
        if recovered and (recovered.get('latest') == turn or recovered.get('goal_continuation') is True):
            return 0
        returned = isinstance(recovered, dict) and recovered.get('require_typed') is True
        if ((project == state.get('learning_root') or returned) and turn not in (state.get('prompt_turns') or ())
                and state.get('last_assistant_turn') != turn):
            if returned:
                event = {**event, 'require_typed': True}
            observe(python, script, {'project': project, 'desktop_stop': event})
        return 0

    backfill = (reconcile(python, script, project, event, desktop_live=route == 'desktop')
                if automatic and prompt else None)
    if prompt and requires_typed(route, backfill):
        return 0
    path = event.get('transcript_path')
    live = state_path is not None and not (event.get('agent_id') or event.get('agent_type'))
    if (event_name == 'Stop' and state.get('pending_turn') == turn
            and aborted_turn(path, session, turn)):
        observe_abandoned(python, script, project, session, turn, path, state_path, state, automatic, live=live)
        return 0
    # Keep one opaque binding for the in-flight CLI request. Only an actual
    # timeout marks it for recovery. A rejection or missing hook never does.
    marker = state.get('cli_submit') if automatic and closing else None
    if route == 'cli' and prompt and backfill and backfill.get('cli_submit') and isinstance(event.get('prompt'), str):
        marker = hashlib.sha256((backfill['cli_submit'] + event['prompt']).encode()).hexdigest()
    retry = {}
    if isinstance(marker, str) and re.fullmatch('[a-f0-9]{64}', marker):
        retry['retry'] = state_path, {'turn': turn, 'marker': marker}
    if automatic:
        model = native_model(path, session, turn)
        resolved = inventory(python, script, project, activate=True, model=model, **retry)
        if not isinstance(resolved, dict):
            return 0
        project, versions = resolved['root'], resolved['versions']
        if not isinstance(project, str) or not isinstance(versions, list):
            diagnostic(event.get('cwd'), 'inventory', 'invalid_receipt')
            return 0
        automation_active = resolved.get('automation') is True
    else:
        versions = inventory(python, script, project)
        automation_active = enabled(project, automation=True)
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
        if isinstance(pending, str) and aborted_turn(path, session, pending):
            if not observe_abandoned(python, script, project, session, pending, path, state_path, state, automatic):
                return 0
            state = read_state(state_path) if state_path else {}
        receipt = {}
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
            'capture_facts': {'journal': prompt_journal(path, session, live=live)},
            'diagnostic': missing_read if not target_turn else None,
            'defer_feedback': True,
        }, receipt=receipt, **retry)
        if accepted and state_path:
            discard_tool_state(state_path, state.get('pending_turn'))
            recent_turns = [item for item in prompt_turns if isinstance(item, str)] + [turn]
            state.pop('turn_python', None)
            state.pop('request_anchor', None)
            state.pop('cli_submit', None)
            state.pop('cli_timeout', None)
            write_state(state_path, {
                **state,
                **receipt,
                **({'cli_submit': marker} if retry else {}),
                **({'turn_python': check.verified} if check and check.verified else {}),
                **({'learning_root': project} if automatic else {}),
                'pending_turn': turn,
                'retry_reconcile': not backfill or backfill.get('status') != 'reconciled',
                'completed_model_requests': {},
                'versions': versions,
                'automation': automation_active,
                'prompt_turns': recent_turns,
            })
    elif event_name == 'Stop':
        text = event.get('last_assistant_message')
        # Only accept a Stop for the prompt currently pending. Delayed or
        # duplicate Stops must not replace a newer pending turn or its target.
        if state.get('pending_turn') != turn:
            return 0
        if not isinstance(text, str) or not text.strip():
            if automatic:
                reconcile(python, script, project, event)
            return 0
        unchanged = [version for version in versions if version in state.get('versions', [])]
        model_steps = request_count(state, turn)
        journal = turn_journal(path, session, turn, model_steps=model_steps, live=live, anchor=anchor,
                               versions=unchanged, fresh_answer=text if route in {'cli', 'desktop'} else None)
        goal_update_seen = journal.pop('goal_update_seen', False)
        selection = journal.pop('selection', {'selection_uncertain': True})
        tool_events, reads = turn_tools(path, session, turn, state_path) if automation_active else ([], [])
        seen = set()
        loaded = [entry for entry in confirmed_reads(path, session, turn, state.get('versions', []),
                                                     tool_events, candidates_seen=seen) if entry in unchanged]
        # Retain exclusion checks even if conflicting evidence or a changed
        # snapshot prevents this source from earning a verified load.
        seen.difference_update(entry['path'] for entry in loaded)
        if seen:
            journal['exclude_candidates'] = [{'path': candidate} for candidate in sorted(seen)]
        if reads:
            journal['reads'] = reads
        if model_steps <= 0:
            model_steps = completed_model_steps(path, session, turn)
        accepted = observe(python, script, {
            'project': project,
            **({'scope_root': project} if automatic else {}),
            'harness': 'codex',
            'session': session,
            'turn': turn,
            'role': 'assistant',
            **({'goal_stop': recovery_event(event)} if automatic and goal_update_seen else {}),
            'text': text,
            'loaded': loaded,
            'tool_events': tool_events,
            'capture_facts': {'available': [Path(version['path']).parent.name for version in unchanged[:128]
                                            if isinstance(version, dict) and isinstance(version.get('path'), str)],
                              'journal': journal, **selection},
            'diagnostic': missing_read if not loaded else None,
            **({'model_steps': model_steps} if model_steps is not None else {}),
        }, **retry)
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
            # Finish direct capture first. Retry a missed or partial Submit scan
            # while we still have a trusted Desktop event and rollout path.
            if automatic and state.get('retry_reconcile', True) and journal.get('client') == 'codex_desktop':
                reconcile(python, script, project, event)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
