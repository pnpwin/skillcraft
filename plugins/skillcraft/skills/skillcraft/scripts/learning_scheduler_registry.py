"""Private, atomically replaced scheduler registrations for this user."""
from contextlib import contextmanager
from contextvars import ContextVar
import errno
import fcntl
import json
import os
from pathlib import Path, PosixPath
import sqlite3
import stat
import tempfile
import time

# Largest whole Unix timestamp representable as a UTC datetime.
MAX_TIMESTAMP = 253402300799

# Enrollment lookups normally return no grant on any failure. A foreground
# check must also distinguish a temporary read failure from a withdrawn grant.
_checking = ContextVar('checking_learning_enrollment', default=False)


class EnrollmentUnavailable(Exception):
    """A timing check could not establish the current enrollment."""


class InspectionStopped(Exception):
    """An enrollment changed during a journal inspection."""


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

    def execute(self, statement, *args):
        if statement.lstrip()[:6].upper() == 'SELECT':
            return self._checked(lambda: self._db.execute(statement, *args))
        return super().execute(statement, *args)

    def begin_immediate(self):
        """Wait for a writer slot without starting any data changes."""
        self._checked(lambda: self._db.execute('BEGIN IMMEDIATE'))

    def commit(self):
        if not self.in_transaction:
            self.check()
            return
        self._checked(self._db.commit, committing=True)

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
    if not isinstance(legacy, dict) or not all(
            seq.isascii() and seq.isdecimal() and type(value) in (float, int) and 0 <= value <= MAX_TIMESTAMP
            for seq, value in legacy.items()):
        return False
    return all(type(record.get(field, 0)) is int and record.get(field, 0) >= 0
               for field in ('consecutive_failures', 'last_message_seq', 'root_misses'))


def read():
    try:
        path = _directory() / 'registry.json'
        with private_file(path, os.O_RDONLY) as stream:
            value = json.load(stream)
    except FileNotFoundError:
        return {}
    if (not isinstance(value, dict) or value.get('schema_version') != 1
            or not isinstance(value.get('scopes'), dict)
            or not all(_valid_record(identity, record) for identity, record in value['scopes'].items())):
        raise ValueError('Unsupported Learning scheduler registry')
    return value['scopes']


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


@contextmanager
def edit(*, create=False):
    with lock('registry.lock', create=create, blocking=True):
        records = read()
        original = json.dumps(records, sort_keys=True)
        yield records
        if original == json.dumps(records, sort_keys=True):
            return
        path = directory()
        descriptor, temporary = tempfile.mkstemp(prefix='.registry-', dir=path)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump({'schema_version': 1, 'scopes': records}, stream, sort_keys=True)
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
