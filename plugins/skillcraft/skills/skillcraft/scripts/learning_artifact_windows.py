"""Coordinate overlapping artifact edits across SkillCraft harnesses.

Each active turn registers its validated relative artifact paths in a shared
SQLite database. Intersecting active windows are marked conflicted on both
sides, so neither turn can use the other as clean evidence. Closed records are
retained to make deterministic turn-key replays harmless.

This module stores only path keys and turn keys. It does not inspect, open, or
follow artifact files or symlinks.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import NamedTemporaryFile
import unicodedata
from uuid import uuid4


_DB_NAME = 'artifact-windows.sqlite'
_EPOCH_NAME = 'artifact-windows.epoch'
_UNCERTAIN_DIRECTORY = 'artifact-uncertain-windows'


def _normalized_path(path: str) -> str:
    """Return a conservative, filesystem-free comparison key for a path."""
    if not isinstance(path, str) or not path or '\x00' in path:
        raise ValueError('artifact paths must be non-empty relative strings')
    if path.startswith('/') or '\\' in path:
        raise ValueError('artifact paths must use relative POSIX separators')
    parts = path.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError('artifact paths must be normalized relative paths')
    normalized = unicodedata.normalize('NFC', path)
    return unicodedata.normalize('NFC', normalized.casefold())


def _checked_database_path(shared_config) -> Path:
    if not isinstance(shared_config, dict) or 'state' not in shared_config:
        raise ValueError('shared configuration must contain a state directory')
    state = Path(shared_config['state'])
    database = state / _DB_NAME
    try:
        info = database.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('artifact window database must be a regular non-symlink file')
    return database


def read_epoch(shared_config) -> str:
    """Read the shared generation that qualifies open artifact windows."""
    marker = Path(shared_config['state']) / _EPOCH_NAME
    try:
        descriptor = os.open(marker, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 'initial'
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise ValueError('Invalid artifact window epoch file')
        value = stream.read(33).decode('ascii')
    if len(value) != 32 or any(char not in '0123456789abcdef' for char in value):
        raise ValueError('Invalid artifact window epoch')
    return value


def _invalidate_windows(shared_config) -> None:
    """Invalidate older windows independently of a busy or unavailable SQLite ledger."""
    state = Path(shared_config['state'])
    with NamedTemporaryFile(dir=state, prefix='.artifact-window-', delete=False) as marker:
        temporary = Path(marker.name)
        try:
            marker.write(uuid4().hex.encode('ascii'))
            marker.flush()
            os.replace(temporary, state / _EPOCH_NAME)
        finally:
            temporary.unlink(missing_ok=True)


def _uncertain_directory(shared_config, *, create=False) -> Path:
    directory = Path(shared_config['state']) / _UNCERTAIN_DIRECTORY
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or not os.access(directory, os.W_OK | os.X_OK):
        raise ValueError('Artifact window markers need a writable directory')
    return directory


def mark_uncertain_window(shared_config, turn_key) -> None:
    """Keep a failed registration visible even when SQLite is unavailable."""
    try:
        directory = _uncertain_directory(shared_config, create=True)
        (directory / turn_key).mkdir(mode=0o700, exist_ok=True)
    finally:
        _invalidate_windows(shared_config)


def retire_uncertain_window(shared_config, turn_key) -> None:
    """Retire only the exact turn. Advance the epoch before removing its marker."""
    try:
        marker = _uncertain_directory(shared_config) / turn_key
    except FileNotFoundError:
        return
    if marker.is_dir():
        _invalidate_windows(shared_config)
        marker.rmdir()


def proof_epoch_is_current(shared_config, epoch) -> bool:
    directory = _uncertain_directory(shared_config)
    return not any(directory.iterdir()) and read_epoch(shared_config) == epoch


def _initialize(ledger: sqlite3.Connection) -> None:
    ledger.execute('''
        CREATE TABLE IF NOT EXISTS artifact_windows (
            turn_key TEXT PRIMARY KEY,
            epoch TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
            conflicted INTEGER NOT NULL DEFAULT 0 CHECK (conflicted IN (0, 1))
        )
    ''')
    ledger.execute('''
        CREATE TABLE IF NOT EXISTS artifact_window_paths (
            turn_key TEXT NOT NULL REFERENCES artifact_windows(turn_key),
            path_key TEXT NOT NULL,
            PRIMARY KEY (turn_key, path_key)
        )
    ''')
    ledger.execute('''
        CREATE INDEX IF NOT EXISTS artifact_window_paths_by_path
        ON artifact_window_paths(path_key, turn_key)
    ''')


@contextmanager
def window_transaction(shared_config):
    """Yield a locked ledger, or ``None`` if it cannot be safely opened.

    The database is separate from the learning journal. A bounded
    ``BEGIN IMMEDIATE`` serializes registration, conflict marking, and close
    checks. Callers must fail closed for proof when the yielded value is None.
    """
    ledger = None
    try:
        database = _checked_database_path(shared_config)
        _uncertain_directory(shared_config, create=True)
        ledger = sqlite3.connect(database, timeout=0.25, isolation_level=None)
        ledger.execute('PRAGMA foreign_keys = ON')
        ledger.execute('BEGIN IMMEDIATE')
        _initialize(ledger)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        if ledger is not None:
            ledger.close()
        yield None
        return

    try:
        yield ledger
        ledger.commit()
    except BaseException:
        ledger.rollback()
        raise
    finally:
        ledger.close()


def open_window(ledger: sqlite3.Connection, turn_key: str, paths, *, epoch: str) -> bool:
    """Register a turn once and conflict it with every intersecting open turn."""
    if not isinstance(turn_key, str) or not turn_key:
        raise ValueError('turn key must be a non-empty opaque string')
    if isinstance(paths, (str, bytes)):
        raise ValueError('paths must be an iterable of relative path strings')
    path_keys = sorted({_normalized_path(path) for path in paths})

    cursor = ledger.execute(
        "INSERT OR IGNORE INTO artifact_windows(turn_key, epoch, status, conflicted) "
        "VALUES (?, ?, 'open', 0)",
        (turn_key, epoch),
    )
    if cursor.rowcount != 1:
        return False

    ledger.executemany(
        'INSERT INTO artifact_window_paths(turn_key, path_key) VALUES (?, ?)',
        ((turn_key, path) for path in path_keys),
    )
    if not path_keys:
        return True

    intersecting = set()
    for path_key in path_keys:
        intersecting.update(row[0] for row in ledger.execute(
            '''SELECT w.turn_key
               FROM artifact_windows AS w
               JOIN artifact_window_paths AS p ON p.turn_key = w.turn_key
               WHERE w.status = 'open' AND w.turn_key <> ? AND p.path_key = ?''',
            (turn_key, path_key),
        ).fetchall())
    if intersecting:
        conflict_keys = sorted(intersecting) + [turn_key]
        conflict_placeholders = ', '.join('?' for _ in conflict_keys)
        ledger.execute(
            f'''UPDATE artifact_windows SET conflicted = 1
                WHERE status = 'open' AND turn_key IN ({conflict_placeholders})''',
            conflict_keys,
        )
    return True


def close_window(ledger: sqlite3.Connection, turn_key: str, *, epoch: str | None = None) -> bool:
    """Close an open turn; return true only if it was previously clean."""
    row = ledger.execute(
        "SELECT conflicted, epoch FROM artifact_windows WHERE turn_key = ? AND status = 'open'",
        (turn_key,),
    ).fetchone()
    if row is None:
        return False
    ledger.execute(
        "UPDATE artifact_windows SET status = 'closed' "
        "WHERE turn_key = ? AND status = 'open'",
        (turn_key,),
    )
    return row[0] == 0 and row[1] == epoch
