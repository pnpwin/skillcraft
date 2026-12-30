"""Private, atomically replaced scheduler registrations for this user."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import errno
import fcntl
from functools import lru_cache
import json
import os
from pathlib import Path, PosixPath
import re
import sqlite3
import stat
import tempfile
import time

# Largest whole Unix timestamp representable as a UTC datetime.
MAX_TIMESTAMP = 253402300799
_SCOPED_DIGEST = re.compile('[0-9a-f]{64}')

# Enrollment lookups normally return no grant on any failure. A foreground
# check must also distinguish a temporary read failure from a withdrawn grant.
_checking = ContextVar('checking_learning_enrollment', default=False)


class EnrollmentUnavailable(Exception):
    """A timing check could not establish the current enrollment."""


class InspectionStopped(Exception):
    """An enrollment changed during a journal inspection."""


class ProjectChanged(ValueError):
    """A path match cannot establish continuity of a registered project."""

    def __init__(self, *, profile=False):
        option = '--hermes-home PROFILE ' if profile else ''
        super().__init__('Learning paused. If this is the same project at its original path, '
                         f'run learning.py {option}confirm-project PROJECT.')


def _known(data, state, *, check_files=True):
    from scripts.learning_defaults import RECORD

    key = str(state)
    return (key in data.get('projects', {}) or any(r['state'] == key for r in data['scopes'].values())
            or (check_files and any((state / name).exists()
                                    for name in ('enabled', RECORD, 'journal.sqlite', 'candidates'))))


def project_identity(root, *, state, registering=None):
    """Check the selected journal and its shared policy, even without a timer."""
    from scripts.learning import learning_state
    from scripts.learning_promotion import directory_identity

    if root == Path.home().resolve():
        return None
    current = directory_identity(root)
    if not current:
        raise ProjectChanged
    data = _registry() if registering is None else registering
    # Enrollment checks prior files before creating them. Under the registry
    # lock recheck existing bindings, including changes by another process.
    shared = learning_state(root)
    for path in (shared, state) if shared != state else (shared,):
        if (data.get('projects', {}).get(str(path)) != current
                and _known(data, path, check_files=registering is None)):
            raise ProjectChanged(profile=path != shared)
    return current


def bind_project(root, state, expected):
    """Capture-only projects share the registry without creating a scheduled job."""
    if expected is not None:
        with _edit_registry(create=True) as data:
            _bind(data, root, state, expected)


def _bind(data, root, state, expected):
    current = project_identity(root, state=state, registering=data)
    if expected is not None and expected != current:
        raise ProjectChanged
    if current:
        data.setdefault('projects', {})[str(state)] = current


def confirm_project(project, profile=None):
    """Reconnect only the selected journal without changing any grant."""
    from scripts.learning import learning_state
    from scripts.learning_promotion import directory_identity

    root = project.absolute()
    current = directory_identity(root)
    if not current or root.resolve(strict=True) != root or root == Path.home().resolve():
        raise ValueError('Choose the original canonical project path')
    state = learning_state(root, profile)
    with _edit_registry(create=True) as data:
        if not _known(data, state):
            raise ValueError('No Learning registration at this project path')
        if root.resolve(strict=True) != root or directory_identity(root) != current:
            raise ProjectChanged
        data.setdefault('projects', {})[str(state)] = current
        for record in data['scopes'].values():
            if record['state'] == str(state) and record.get('root_probe_at'):
                for field in ('root_misses', 'root_probe_at', 'reason'):
                    record.pop(field, None)
    return {'confirmed_project': str(root)}


class Inspection:
    """Recheck a scope between statements, including schema probes and data reads."""

    def __init__(self, db, approved):
        self._db = db
        self._approved = approved

    @property
    def in_transaction(self):
        return self._db.in_transaction

    def check(self):
        if not self._approved():
            raise InspectionStopped

    def execute(self, statement, *args):
        # A caller must be able to release its read snapshot on withdrawal.
        if not statement.startswith(('SAVEPOINT ', 'RELEASE ')):
            self.check()
        return self._db.execute(statement, *args)


class WorkerInspection(Inspection):
    """Keep worker queue reads and claims interruptible during SQLite lock waits."""

    def __init__(self, db, approved):
        super().__init__(db, approved)
        self._commit_checks = []

    def require_at_commit(self, approved):
        """Bind an additional approval to the pending claim only."""
        self._commit_checks.append(approved)

    def check_dependencies(self):
        """Check external evidence again at admission, including on read-only passes."""
        if not all(check() for check in self._commit_checks):
            raise InspectionStopped

    def execute(self, statement, *args):
        if statement.lstrip()[:6].upper() == 'SELECT':
            return self._checked(lambda: self._db.execute(statement, *args))
        return super().execute(statement, *args)

    def begin_immediate(self):
        """Wait for a writer slot without starting any data changes."""
        self._checked(lambda: self._db.execute('BEGIN IMMEDIATE'))

    def commit(self):
        if not self.in_transaction:
            self._commit_checks.clear()
            self.check()
            return

        def finish():
            self.check_dependencies()
            self._db.commit()

        self._checked(finish, committing=True)
        self._commit_checks.clear()

    def _checked(self, operation, *, committing=False):
        # A writer can delay a SELECT and a rollback-journal reader can
        # delay COMMIT. Bring the wait outside SQLite so permission can be
        # checked again. Retry only a read, lock acquisition or a still-open
        # commit. Never repeat a statement that changes data.
        self.check()
        db = self._db
        timeout = db.execute('PRAGMA busy_timeout').fetchone()[0]
        deadline = time.monotonic() + timeout / 1000
        delay = 0.001
        db.execute('PRAGMA busy_timeout=0')
        try:
            while True:
                try:
                    return operation()
                except sqlite3.OperationalError as error:
                    if (getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY
                            or (committing and not db.in_transaction)):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(delay, remaining))
                        delay = min(delay * 2, 0.05)
                    self.check()
                    if time.monotonic() >= deadline:
                        raise
        finally:
            db.execute(f'PRAGMA busy_timeout={timeout}')


def inspected_schema_current(db, schema):
    """Avoid reauthorizing a series of no-op DDL statements on an initialized journal."""
    if not isinstance(db, Inspection):
        return False
    # SQLite drops IF NOT EXISTS from stored CREATE statements. Only skip
    # setup on an exact match. Older or partial layouts take the checked
    # migration path. This query and the next data read each need approval.
    expected = [s.strip().replace(' IF NOT EXISTS ', ' ', 1) for s in schema.split(';') if s.strip()]
    placeholders = ','.join('?' for _ in expected)
    row = db.execute(f'SELECT COUNT(DISTINCT sql) FROM main.sqlite_master WHERE sql IN ({placeholders})',
                     expected).fetchone()
    return row[0] == len(expected)


@contextmanager
def checking_enrollment():
    token = _checking.set(True)
    try:
        yield
    finally:
        _checking.reset(token)


def temporary_read_error(error):
    """A missing entry, a path of the wrong type or a symlink is stale."""
    return (not isinstance(error, (FileNotFoundError, NotADirectoryError, IsADirectoryError))
            and error.errno not in (errno.ELOOP, errno.ENAMETOOLONG, errno.ENXIO))


def enrollment_error(error):
    if _checking.get() and temporary_read_error(error):
        raise EnrollmentUnavailable from error


def directory():
    # Match the shared journal's home selection. A login job and a client can
    # differ in which XDG environment variables they inherit.
    return Path.home().resolve() / '.local/share/skillcraft/scheduler'


def scope_path(value):
    """Reuse plain paths and normalize strings and subclasses before lookup."""
    return value if type(value) is PosixPath else Path(value)


def scope(config):
    profile = config.get('task_profile')
    if config.get('hermes') and not profile:
        return None
    root = scope_path(config['root'])
    state = scope_path(config['state'])
    profile = scope_path(profile) if profile else None
    # Registry identities are strings. Resolve every component on each check
    # without wrapping the result of realpath in another Path.
    return {
        'root': os.path.realpath(root),
        'journal_kind': 'hermes' if profile else config.get('scope', 'project'),
        'profile': os.path.realpath(profile) if profile else None,
        'state': os.path.realpath(state),
    }


def key(identity):
    return json.dumps([identity[field] for field in ('root', 'journal_kind', 'profile')])


def _directory(*, create=False):
    path = directory()
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if (path.resolve() != path or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
        raise ValueError('Learning scheduler requires a private registry directory')
    return path


def private_file(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    metadata = os.fstat(fd)
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
        os.close(fd)
        raise ValueError('Learning scheduler requires a private regular registry file')
    return os.fdopen(fd, 'r+b' if flags & os.O_RDWR else 'ab' if flags & os.O_WRONLY else 'rb')


def journal_stat(path):
    """Recheck a sidecar unlinked during lstat, then validate the replacement as usual."""
    info = path.lstat()
    if info.st_nlink == 0 and path.name != 'journal.sqlite':
        return path.lstat()
    return info


def scoped_retirement(key, stamp):
    # SQLite sequence IDs fit in 64 bits. Even an all-decimal digest is distinct.
    return type(stamp) is int and stamp == 0 and bool(_SCOPED_DIGEST.fullmatch(key))


def _valid_record(identity, record):
    if not isinstance(record, dict) or not {'root', 'state', 'profile', 'journal_kind', 'registered_at'} <= record.keys():
        return False
    kind = record['journal_kind']
    if (kind not in ('project', 'home', 'hermes') or (kind == 'hermes') != (record['profile'] is not None)
            or key(record) != identity):
        return False
    for field in ('root', 'state', 'profile') if kind == 'hermes' else ('root', 'state'):
        value = record[field]
        if (not isinstance(value, str) or '\x00' in value or not Path(value).is_absolute()
                or '..' in Path(value).parts or (field == 'state' and not Path(value).name)):
            return False
    for field, value in record.items():
        if field.endswith('_at') and (value is not None or field == 'registered_at'):
            if type(value) not in (float, int) or not 0 <= value <= MAX_TIMESTAMP:
                return False
    legacy = record.get('legacy_prompts', {})
    # Early Desktop builds stored retired scoped starts alongside numeric
    # sequence IDs. Only the exact digest and zero marker can be recovered.
    if not isinstance(legacy, dict) or not all(
            (seq.isascii() and seq.isdecimal() and type(value) in (float, int) and 0 <= value <= MAX_TIMESTAMP)
            or scoped_retirement(seq, value)
            for seq, value in legacy.items()):
        return False
    retired = record.get('codex_retired', [])
    if not isinstance(retired, list) or not all(isinstance(k, str) and _SCOPED_DIGEST.fullmatch(k) for k in retired):
        return False
    return all(type(record.get(field, 0)) is int and record.get(field, 0) >= 0
               for field in ('consecutive_failures', 'last_message_seq', 'root_misses'))


def _registry():
    try:
        path = _directory() / 'registry.json'
        with private_file(path, os.O_RDONLY) as stream:
            return _validated(stream.read())
    except FileNotFoundError:
        return {'schema_version': 1, 'scopes': {}}


@lru_cache(maxsize=1)
def _validated(contents):
    # A worker checks identity between statements. Reopen the private file
    # every time, but only validate the same bytes once. Writers take a copy.
    value = json.loads(contents)
    if (not isinstance(value, dict) or value.get('schema_version') != 1
            or not isinstance(value.get('projects', {}), dict)
            or not isinstance(value.get('scopes'), dict)
            or not all(_valid_record(identity, record) for identity, record in value['scopes'].items())):
        raise ValueError('Unsupported Learning scheduler registry')
    return value


def read():
    return deepcopy(_registry()['scopes'])


def project_states(config):
    """Include capture-only profile bindings without a scheduled job."""
    identity = config.get('_project_identity')
    if not identity:
        return ()
    return tuple(path for path, bound in _registry().get('projects', {}).items() if bound == identity)


@contextmanager
def lock(name, *, create=False, blocking=False):
    path = _directory(create=create) / name
    with private_file(path, os.O_WRONLY | os.O_CREAT) as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def _home_retry(data, item, *, restoring):
    """Keep the one shared Home backoff across loss of its discovery entry."""
    record = data['scopes'].get(item)
    if not record:
        return
    fields = ('retry_at', 'consecutive_failures', 'last_worker_result', 'last_worker_result_at')
    saved = data.get('home_retry')
    if restoring and isinstance(saved, dict) and saved.get('state') == record['state']:
        retry = {k: saved[k] for k in fields if k in saved}
        if (_valid_record(item, {**record, **retry}) and isinstance(retry.get('last_worker_result', ''), str)
                and (retry.get('retry_at') or 0) > time.time()):
            record.update(retry)
    if record.get('retry_at'):
        data['home_retry'] = {k: record[k] for k in ('state', *fields) if k in record}
    else:
        data.pop('home_retry', None)


@contextmanager
def edit(*, create=False, registration=None, blocking=True):
    with _edit_registry(create=create, blocking=blocking) as data:
        if registration:
            _bind(data, Path(registration['root']), Path(registration['state']), registration.get('_project_identity'))
        home = key({'root': str(Path.home().resolve()), 'journal_kind': 'home', 'profile': None})
        missing = home not in data['scopes']
        yield data['scopes']
        _home_retry(data, home, restoring=missing)


@contextmanager
def _edit_registry(*, create, blocking=True):
    with lock('registry.lock', create=create, blocking=blocking) as acquired:
        if not acquired:
            raise BlockingIOError('Scheduler registry is busy')
        data = deepcopy(_registry())
        original = json.dumps(data, sort_keys=True)
        yield data
        if original == json.dumps(data, sort_keys=True):
            return
        path = directory()
        descriptor, temporary = tempfile.mkstemp(prefix='.registry-', dir=path)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path / 'registry.json')
            directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(temporary).unlink(missing_ok=True)
