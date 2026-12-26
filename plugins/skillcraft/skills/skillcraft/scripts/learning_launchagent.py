"""Install the opt-in macOS scheduler independently of the plugin cache."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from typing import NamedTuple
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
from xml.parsers.expat import ExpatError

LABEL = 'org.skillcraft.learning.scheduler'
PLIST = Path('Library/LaunchAgents') / f'{LABEL}.plist'
INTERVAL_SECONDS = 60
SOURCE = Path(__file__).absolute().parents[1]
SKIP = {'.git', '.venv', '__pycache__', 'node_modules', '.DS_Store'}
RUNTIME = re.compile(r'runtime-[a-f0-9]{64}')
HOMEBREW_DIRECTORIES = {
    Path('/opt/homebrew'), Path('/opt/homebrew/Cellar'),
    Path('/usr/local'), Path('/usr/local/Cellar'),
}


def _home():
    from pwd import getpwuid

    if os.getuid() == 0:
        raise ValueError('Run scheduler-agent as the signed-in macOS user')
    return Path(getpwuid(os.getuid()).pw_dir)


def _check(info, path, *, directory=False, private=False, writable=0):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    owners = {os.getuid()} if private else {0, os.getuid()}
    mode = 0o077 if private else 0o022
    if (not kind(info.st_mode) or info.st_uid not in owners or info.st_mode & (mode & ~writable)
            or (not directory and info.st_nlink != 1 and private)):
        raise ValueError(f'Unsafe scheduler path: {path}')


def _directory(path, *, create=False, private=False, interpreter=False):
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError(f'Scheduler requires an absolute path: {path}')
    for part in (*reversed(path.parents), path):
        if create:
            part.mkdir(mode=0o700, exist_ok=True)
        info = part.lstat()
        writable = 0
        if part != path and info.st_uid == 0 and info.st_mode & stat.S_ISVTX:
            # A root-owned sticky temporary directory protects entries owned
            # by other users, including disposable private installs.
            writable = 0o022
        if interpreter and part in HOMEBREW_DIRECTORIES:
            from grp import getgrnam

            if info.st_gid == getgrnam('admin').gr_gid:
                writable = 0o020
        _check(info, part, directory=True, private=private and part == path, writable=writable)


@contextmanager
def _file(path, *, private=False):
    _check(path.lstat(), path, private=private)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        _check(os.fstat(stream.fileno()), path, private=private)
        yield stream


@contextmanager
def _lock(state):
    import fcntl

    _directory(state, create=True, private=True)
    path = state / 'manage.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'rb+') as lock:
        _check(os.fstat(lock.fileno()), path, private=True)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _snapshot_tree(root, stage=None, *, source=False):
    digest = hashlib.sha256()
    copying = stage is not None or source

    def visit(directory):
        for entry in sorted(directory.iterdir()):
            if copying and (entry.name in SKIP or entry.suffix in {'.pyc', '.pyo'}):
                continue
            relative = entry.relative_to(root)
            name = os.fsencode(relative)
            digest.update(len(name).to_bytes(8, 'big'))
            digest.update(name)
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode):
                _check(info, entry, directory=True, private=not copying)
                digest.update(b'd')
                if stage is not None:
                    (stage / relative).mkdir(mode=0o700)
                visit(entry)
            else:
                with _file(entry, private=not copying) as stream:
                    content = stream.read()
                    executable = os.fstat(stream.fileno()).st_mode & 0o100
                digest.update(b'x' if executable else b'f')
                digest.update(hashlib.sha256(content).digest())
                if stage is not None:
                    target = stage / relative
                    target.write_bytes(content)
                    target.chmod(0o600 | executable)

    visit(root)
    return digest.hexdigest()


def _snapshot(source, state, *, expected=None, previous=None):
    from scripts.scheduler_opencode import prepare_bundle

    _directory(source)
    with tempfile.TemporaryDirectory(prefix='.staging-', dir=state) as temporary:
        stage = Path(temporary) / 'skillcraft'
        stage.mkdir(mode=0o700)
        digest = _snapshot_tree(source, stage)
        if expected is not None and digest != expected:
            raise ValueError('SkillCraft installation changed while preparing the scheduler')
        if not (stage / 'scripts/learning.py').is_file():
            raise ValueError('Install from the trusted SkillCraft skill directory')
        prepare_bundle(source, stage, previous)
        digest = _snapshot_tree(stage)
        runtime = state / f'runtime-{digest}'
        try:
            _directory(runtime, private=True)
        except FileNotFoundError:
            stage.rename(runtime)
        else:
            if _snapshot_tree(runtime) != digest:
                raise ValueError(f'Existing scheduler snapshot was modified: {runtime}')
        return runtime / 'scripts/learning.py'


class WatchEntry(NamedTuple):
    executable: Path
    script: Path


def _checked_python(path):
    executable = Path(path).resolve(strict=True)
    _directory(executable.parent, interpreter=True)
    with _file(executable):
        if not os.access(executable, os.X_OK):
            raise ValueError('Install the scheduler with a trusted, executable Python interpreter')
    return executable


def _python():
    # This file is also the standalone verifier. Never import the skill there
    # before verifying its private snapshot.
    from scripts import python_runtime

    if not python_runtime.supported(sys.version_info):
        raise ValueError('Cannot install the scheduler. ' + python_runtime.requirement(sys.version_info))
    return _checked_python(sys._base_executable or sys.executable)


def _verifier(script):
    runtime = script.parents[1]
    return runtime.parent / f'verify-{runtime.name}.py'


def _install_verifier(script):
    # Keep the standard-library-only verifier outside the tree it checks.
    # Each snapshot retains its own entry point across cache upgrades.
    path = _verifier(script)
    with _file(script.with_name('learning_launchagent.py'), private=True) as stream:
        contents = stream.read()
    try:
        with _file(path, private=True) as stream:
            if stream.read() == contents:
                return
    except FileNotFoundError:
        pass
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _verify_runtime(script):
    runtime = script.parents[1]
    _directory(runtime.parent, private=True)
    _directory(runtime, private=True)
    if (script != runtime / 'scripts/learning.py' or not RUNTIME.fullmatch(runtime.name)
            or runtime.name != 'runtime-' + _snapshot_tree(runtime)):
        raise ValueError('Snapshot changed. Reinstall the scheduler from a trusted skill.')


def _validate_job(args):
    executable, script = Path(args[-7]), Path(args[-2])
    _verify_runtime(script)
    _directory(executable.parent, interpreter=True)
    with _file(executable), _file(script, private=True), _file(_verifier(script), private=True) as verifier:
        if not os.access(executable, os.X_OK):
            raise ValueError('Scheduler interpreter is unavailable')
        with _file(script.with_name('learning_launchagent.py'), private=True) as source:
            if source.read() != verifier.read():
                raise ValueError('Scheduler verifier changed')


def _reserve_copy(home, state, executable, script):
    """Keep the idle timer independent of both a damaged job and a mutable plugin cache."""
    directory = state / 'fallback'
    _directory(directory, create=True, private=True)
    runtime = script.parents[1]
    copy = directory / runtime.name
    try:
        _directory(copy, private=True)
    except FileNotFoundError:
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            stage = Path(temp) / 'runtime'
            stage.mkdir(mode=0o700)
            if 'runtime-' + _snapshot_tree(runtime, stage) != runtime.name:
                raise ValueError('The verified scheduler changed during timer preparation')
            stage.rename(copy)
    entry = copy / 'scripts/learning.py'
    _verify_runtime(entry)
    _install_verifier(entry)
    _validate_job(_job(home, directory, executable, entry)['ProgramArguments'])


def login_environment(home):
    # No shell startup, Python site imports, or inherited PATH is needed to
    # start the agent. Native runners can also use their configured binaries.
    search = [
        '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin',
        str(home / '.local/bin'), str(home / '.opencode/bin'), str(home / '.bun/bin'),
    ]
    return {'HOME': str(home), 'PATH': ':'.join(search)}


def _job(home, state, executable, script):
    environment = login_environment(home)
    return {
        'Label': LABEL,
        'ProgramArguments': [
            '/usr/bin/env', '-i', *(f'{key}={value}' for key, value in environment.items()),
            str(executable), '-I', '-S', '-B', str(_verifier(script)), str(script), 'scheduler-tick',
        ],
        'WorkingDirectory': str(state),
        'RunAtLoad': True,
        'StartInterval': INTERVAL_SECONDS,
    }


def _installed(plist, home, state):
    try:
        _directory(plist.parent)
        with _file(plist, private=True) as stream:
            content = stream.read()
    except FileNotFoundError:
        return None, None
    try:
        job = plistlib.loads(content)
        args = job['ProgramArguments']
        executable, script = Path(args[-7]), Path(args[-2])
        runtime = script.parents[1]
        if (executable.is_absolute() and runtime.parent == state and RUNTIME.fullmatch(runtime.name)
                and script == runtime / 'scripts/learning.py' and job == _job(home, state, executable, script)):
            return content, args
    except (ValueError, TypeError, KeyError, IndexError, ExpatError, plistlib.InvalidFileException):
        pass
    raise ValueError(f'Existing plist is not a SkillCraft scheduler installation: {plist}')


def _command(*args):
    return subprocess.run(args, text=True, capture_output=True, timeout=15, check=False)


def _launchctl(*args):
    return _command('/bin/launchctl', *args)


def _require(result, operation):
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ValueError(f'{operation} failed ({result.returncode}): {detail}')


def _loaded(target, plist, args, *, health=None):
    result = _launchctl('print', target)
    if result.returncode == 113:
        return False
    _require(result, 'Inspect scheduler service')
    lines = [line.strip() for line in result.stdout.splitlines()]
    if not args or f'path = {plist}' not in lines or 'arguments = {' not in lines:
        raise ValueError(f'Existing launchd service does not match the SkillCraft installation: {target}')
    argument_start = lines.index('arguments = {') + 1
    if lines[argument_start:argument_start + len(args) + 1] != [*args, '}']:
        raise ValueError(f'Existing launchd service does not match the SkillCraft installation: {target}')
    if health is not None:
        for line in lines:
            if re.fullmatch(r'last exit code = -?[0-9]+', line) and int(line.split()[-1]):
                health['reason'] = 'The last scheduler process failed'
            elif line.startswith('last terminating signal = ') and not line.endswith(' = 0'):
                health['reason'] = 'The last scheduler process was terminated'
    return True


def _heartbeat(script):
    runtime = script.parents[1]
    return runtime.parent / ('tick-' + runtime.name)


def _recent(script):
    # Older, manually installed jobs did not emit a receipt.
    if not script.with_name('learning_agent_lifecycle.py').is_file():
        return True
    try:
        with _file(_heartbeat(script), private=True) as stream:
            info = os.fstat(stream.fileno())
            return (stream.read(100) == script.parents[1].name.encode()
                    and 0 <= time.time() - info.st_mtime <= 3 * INTERVAL_SECONDS)
    except FileNotFoundError:
        return False


def _confirm(script):
    deadline = time.monotonic() + 15
    while not _recent(script):
        if time.monotonic() >= deadline:
            raise ValueError('LaunchAgent did not complete its first scheduler check')
        time.sleep(0.1)


def _write(plist, content):
    with tempfile.NamedTemporaryFile(dir=plist.parent, prefix='.skillcraft-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            _require(_command('/usr/bin/plutil', '-lint', str(temporary)), 'Validate scheduler plist')
            temporary.replace(plist)
        finally:
            temporary.unlink(missing_ok=True)


def _change(action, home, state, plist, domain, *, expected=None):
    target = f'{domain}/{LABEL}'
    previous, old_args = _installed(plist, home, state)
    health = {}
    was_loaded = _loaded(target, plist, old_args, health=health)
    if action == 'remove' and previous is None:
        return False

    current = None
    if action == 'install':
        executable = _python()
        script = _snapshot(SOURCE, state, expected=expected,
                           previous=Path(old_args[-2]) if expected and old_args else None)
        _install_verifier(script)
        job = _job(home, state, executable, script)
        _validate_job(job['ProgramArguments'])
        _reserve_copy(home, state, executable, script)
        current = plistlib.dumps(job)
        if was_loaded and current == previous and not health and _recent(script):
            return True
        _directory(plist.parent, create=True)
    changed = False
    try:
        if was_loaded:
            _require(_launchctl('bootout', target), 'Unload scheduler')
            if _loaded(target, plist, old_args):
                raise ValueError('Scheduler is still loaded after bootout')
        if action == 'remove':
            plist.unlink()
            return False
        _write(plist, current)
        changed = True
        _heartbeat(script).unlink(missing_ok=True)
        _require(_launchctl('bootstrap', domain, str(plist)), 'Load scheduler')
        if not _loaded(target, plist, job['ProgramArguments']):
            raise ValueError('Scheduler is missing after bootstrap')
        _confirm(script)
        return True
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        try:
            if changed:
                if _loaded(target, plist, job['ProgramArguments']):
                    _require(_launchctl('bootout', target), 'Unload failed scheduler installation')
                    if _loaded(target, plist, job['ProgramArguments']):
                        raise ValueError('Failed scheduler installation is still loaded')
                if previous is None:
                    plist.unlink()
                else:
                    try:
                        _validate_job(old_args)
                    except (OSError, ValueError):
                        # Do not leave a failed replacement registered for login.
                        plist.unlink()
                        raise
                    _write(plist, previous)
            if was_loaded and not _loaded(target, plist, old_args):
                _validate_job(old_args)
                _require(_launchctl('bootstrap', domain, str(plist)), 'Restore previous scheduler')
                if not _loaded(target, plist, old_args):
                    raise ValueError('Previous scheduler is missing after restoration')
        except (OSError, ValueError, subprocess.SubprocessError) as recovery:
            raise ValueError(f'{error}. Scheduler recovery failed: {recovery}') from error
        raise


def manage(action, *, details=True):
    try:
        return _manage(action, details)
    except (OSError, ValueError, subprocess.SubprocessError):
        if action != 'status':
            raise
        raise ValueError('Cannot verify the scheduler plist or launchd service. '
                         'Check the login session and installation before retrying.') from None


def _manage(action, details):
    if action not in {'install', 'status', 'remove'}:
        raise ValueError(f'Unknown scheduler-agent action: {action}')
    result = {'supported': sys.platform == 'darwin', 'installed': False, 'active': False, 'label': LABEL}
    if not result['supported']:
        return {**result, 'reason': 'LaunchAgent is available only on macOS'}

    home = _home()
    state = home / 'Library/Application Support/SkillCraft/Scheduler'
    plist = home / PLIST
    domain = f'gui/{os.getuid()}'
    probe = _launchctl('print', domain)
    if action == 'status':
        from scripts.learning_agent_lifecycle import ACTIVATE_CODEX, REFRESH_FAILED, _read, refresh_status

        content, args = _installed(plist, home, state)
        result['installed'] = content is not None
        record = None
        try:
            record = _read(state)
            mode = record['mode']
            result['mode'] = ('autonomous' if result['installed'] else 'standard') if mode == 'new' else mode
            if record.get('warning'):
                warning = record['warning']
                result['warning'] = (warning if warning in (ACTIVATE_CODEX, REFRESH_FAILED) else
                                     'Check the LaunchAgent and retry installation from a trusted copy')
        except (OSError, ValueError):
            result['warning'] = 'The private scheduler installation record is unavailable'
        if probe.returncode:
            result['reason'] = f'LaunchAgent requires access to the macOS {domain} login session'
        elif _loaded(f'{domain}/{LABEL}', plist, args, health=result):
            try:
                _validate_job(args)
                if not _recent(Path(args[-2])):
                    result.setdefault('reason', 'The scheduler has no recent successful check')
                result['active'] = 'reason' not in result
                from scripts.scheduler_opencode import snapshot_command
                try:
                    snapshot_command(Path(args[-2]).parent / 'opencode-runner')
                    result['opencode'] = {'available': True}
                except RuntimeError as error:
                    result['opencode'] = {'available': False, 'reason': str(error)}
            except (OSError, ValueError) as error:
                # Filesystem exceptions may contain private installation paths.
                problem = 'Snapshot changed' if str(error).startswith('Snapshot changed.') else 'Verification failed'
                result['reason'] = f'Scheduler runtime is unavailable. {problem}. Reinstall from a trusted copy.'
        elif content is not None:
            result['reason'] = 'LaunchAgent is installed but not loaded'
        elif result.get('mode') == 'autonomous':
            result['reason'] = 'The selected LaunchAgent is missing'
        if details and record is not None:
            runtime = Path(args[-2]).parents[1].name if result['active'] else None
            result['refresh'] = refresh_status(record, runtime)
        return result

    _require(probe, f'Access macOS {domain} login session')
    from scripts.learning_agent_lifecycle import manual

    attached = manual(action, home, state, plist, domain)
    return {**result, 'installed': attached, 'active': attached}


def watch_entry(current=None):
    """Return only the validated private entry belonging to this user's job."""
    try:
        home = _home()
        state = home / 'Library/Application Support/SkillCraft/Scheduler'
        _, args = _installed(home / PLIST, home, state)
        if args:
            entry = WatchEntry(Path(args[-7]), Path(args[-2]))
            if entry != current:
                _validate_job(args)
            return entry
    except (OSError, ValueError):
        pass
    return None


def active():
    try:
        # Keep hooks on unenrolled machines out of launchctl.
        if sys.platform != 'darwin' or not (_home() / PLIST).is_file():
            return False
        return manage('status', details=False)['active']
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


if __name__ == '__main__':
    # launchd starts only this private verifier. No package import may precede
    # verification, including when the file being checked is learning.py.
    tick = len(sys.argv) == 3 and sys.argv[2] == 'scheduler-tick'
    watch = len(sys.argv) == 4 and sys.argv[2] == 'scheduler-watch' and sys.argv[3].isdecimal()
    if not (tick or watch):
        raise SystemExit('Expected the installed scheduler entry point')
    entry = Path(sys.argv[1])
    if _verifier(entry) != Path(__file__) or not sys.flags.isolated or not sys.flags.no_site:
        raise SystemExit('Invalid scheduler launch context')
    _verify_runtime(entry)
    if tick:
        os.environ['SKILLCRAFT_SCHEDULED_ENTRY'] = str(entry)
    os.execv(sys.executable, [sys.executable, '-I', '-S', '-B', str(entry), *sys.argv[2:]])
