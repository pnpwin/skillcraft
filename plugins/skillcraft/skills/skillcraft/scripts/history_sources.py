"""Read local session stores without starting a client or moving a live cursor."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat


class HistoryRejected(ValueError):
    """Fixed reason for the machine contract, independent of native diagnostics."""
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def native_id(value):
    """Opaque native identifiers only. Never echo a selector as a diagnostic."""
    return isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}', value) is not None


def validated_selection(session_ids, turn_ids, settings):
    if not isinstance(settings, dict):
        raise ValueError('History settings must be an object')
    maximum = settings.get('max_sessions', 8)
    turns = settings.get('max_turns', 500)
    if type(maximum) is not int or maximum < 1 or type(turns) is not int or turns < 1:
        raise ValueError('History limits must be positive integers')
    if (not isinstance(session_ids, (list, tuple)) or not 1 <= len(session_ids) <= min(maximum, 32)
            or not all(map(native_id, session_ids)) or len(set(session_ids)) != len(session_ids)):
        raise ValueError('Select distinct local session IDs within the history limit')
    if (not isinstance(turn_ids, (list, tuple, set)) or len(turn_ids) > min(turns, 2000)
            or not all(map(native_id, turn_ids))):
        raise ValueError('Select valid native turn IDs within the history limit')
    return set(turn_ids)


def checked_cwd(recorded_cwd, project, scope_check):
    if not isinstance(recorded_cwd, str) or not Path(recorded_cwd).is_absolute():
        raise ValueError('The selected session needs an absolute recorded working directory')
    try:
        cwd = Path(recorded_cwd).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError('The recorded session directory is unavailable') from error
    if not cwd.is_dir() or not cwd.is_relative_to(Path(project).resolve(strict=True)):
        raise ValueError('The selected session belongs to another project')
    if scope_check is not None:
        scope_check(cwd)
    return cwd


def checked_profile(profile):
    if not isinstance(profile, (str, Path)) or not Path(profile).is_absolute():
        raise ValueError('Select a canonical absolute history profile directory')
    path = Path(profile)
    info = path.lstat()
    if (path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError('Select an owner-controlled history profile without symlinks')
    return path


@contextmanager
def open_history_db(profile, filename):
    """Keep admission and content reads on the same committed snapshot, including WAL."""
    if filename not in ('opencode.db', 'state.db', 'journal.sqlite'):
        raise ValueError('Unsupported local history store')
    path = checked_profile(profile) / filename
    for suffix in ('', '-wal', '-shm', '-journal'):
        try:
            info = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            if suffix:
                continue
            raise
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_mode & 0o022):
            raise ValueError('History requires the original owner-controlled profile database')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        if hasattr(db, 'setlimit'):
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 24_000_000)
        db.execute('BEGIN')
        yield db


SOURCES = ('codex', 'opencode', 'hermes')
# During an immediate --run the caller can supply a non-default enrolled
# profile. A later worker must rediscover that same location independently.
_current_source = ContextVar('skillcraft_history_source', default=None)


@dataclass(frozen=True)
class HistorySource:
    name: str
    profile: Path

    @property
    def identity(self):
        return sha256(f'{self.name}\0{self.profile}'.encode()).hexdigest()

    @contextmanager
    def selected(self):
        token = _current_source.set(self)
        try:
            yield
        finally:
            _current_source.reset(token)


def _opencode_profile():
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / 'opencode'


def record_binding_profile(db, seq, harness):
    """Bind the first live skill receipt to its native directory, never to a later replay."""
    if harness == 'opencode':
        path = _opencode_profile()
    elif harness == 'codex':
        path = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser()
    else:
        return
    try:
        # A missing or ambiguous origin cannot supply a historical binding.
        origin = HistorySource(harness, checked_profile(path))
    except (OSError, ValueError, RuntimeError):
        return
    db.execute('INSERT INTO history_message_profiles(seq,profile) VALUES(?,?)', (seq, origin.identity))


def approved_source(config, name, profile):
    """The owner chooses a data source separately from the optimizer."""
    from scripts.learning import config_for

    if name not in SOURCES:
        raise ValueError('Choose a supported local history source')
    settings = config['automation']['harnesses'].get(name, {})
    if name == 'codex':
        from scripts.codex_history import _codex_profile

        if 'binary' in settings:
            binary = settings['binary']
            if not isinstance(binary, str) or not Path(binary).expanduser().is_absolute():
                raise ValueError('Codex history requires an absolute configured executable path')
        _, expected = _codex_profile(settings, config['root'])
        if profile is not None and Path(profile) != expected:
            raise ValueError('Select the enrolled Codex profile or its standard default')
        profile = expected
    profile = checked_profile(profile)
    if config['scope'] != 'home' and profile.is_relative_to(config['root']):
        raise ValueError('Select a local history profile outside the project')
    if name == 'opencode' and profile != _opencode_profile():
        raise ValueError('Use the native OpenCode data directory for the selected XDG_DATA_HOME')
    if name == 'hermes':
        local = config_for(config['root'], trusted_internal=True, hermes_home=profile)
        if (not local or any(local[k] != config[k] for k in ('root', 'scope', 'fingerprint'))
                or 'sessions' not in local['sources'] or not (local.get('automation') or {}).get('reflect')):
            raise ValueError('Enable sessions and Reflect for the selected Hermes profile and project')
    return HistorySource(name, profile)


def resolve_source(config, name, identity):
    """Never use a path from imported evidence or silently switch profiles."""
    if name == 'codex':
        if identity is None and config.get('excluded_skills'):
            raise ValueError('A legacy history source cannot verify the current skill exclusions')
        if identity is None and name not in config['automation']['harnesses']:
            raise ValueError('Legacy Codex sources require current Codex enrollment')
        selected = approved_source(config, name, None)
        if identity is None or identity == selected.identity:  # pre-profile Codex receipts
            return selected
    elif name in ('opencode', 'hermes'):
        if name == 'opencode':
            profiles = [_opencode_profile()]
        else:
            active = _current_source.get()
            profiles = [active.profile if active and active.name == name else None,
                        config['automation']['harnesses'].get('hermes', {}).get('home'),
                        config.get('hermes_skill_home'), os.environ.get('HERMES_HOME'),
                        Path.home() / '.hermes']
        for path in profiles:
            if path and HistorySource(name, Path(path)).identity == identity:
                return approved_source(config, name, path)
    raise ValueError('The original history profile is unavailable or changed')


def read_sessions(config, source, session_ids, turn_ids, *, scope_check, include_owner_input=False):
    """Common reader contract. Native settings never select a model or launch Reflect."""
    from scripts.learning_worker import approved_runner

    name = source.name if source else 'codex'
    sessions = list(dict.fromkeys(session_ids))
    settings = config['automation']['harnesses'].get(name, {})
    targets = validated_selection(sessions, turn_ids, settings)
    kwargs = dict(turn_ids=turn_ids, scope_check=scope_check, include_owner_input=include_owner_input)
    if name == 'codex':
        from scripts.codex_history import read_codex_history

        with approved_runner(config, 'codex', settings):
            if 'binary' in settings:
                settings = {**settings, 'binary': os.environ['SKILLCRAFT_CODEX']}
            result = read_codex_history(config['root'], sessions, settings, **kwargs)
    else:
        if name == 'opencode':
            from scripts.opencode_history import read_opencode_history as reader
        elif name == 'hermes':
            from scripts.hermes_session_history import read_hermes_history as reader
        else:
            raise ValueError('Unsupported history source')
        limits = {key: settings[key] for key in ('max_sessions', 'max_turns') if key in settings}
        result = reader(config['root'], sessions, {'profile': source.profile, **limits}, **kwargs)
    if source and [entry['session'] for entry in result] != sessions:
        raise ValueError('Native history does not match the selected sessions')
    found = set()
    for entry in result:
        if source:
            entry.update(harness=name, history_profile=source.identity)
        seen = set()
        for turn in entry['turns']:
            tid = turn['id']
            if not native_id(tid) or tid in seen or tid in targets and tid in found:
                raise HistoryRejected('ambiguous_turn', 'Invalid or ambiguous turn ID in selected native history')
            seen.add(tid)
            found.add(tid)
    if targets - found:
        raise HistoryRejected('turn_missing_or_incomplete',
                              'A selected turn is missing or incomplete in the selected native sessions')
    if name == 'hermes':
        _hermes_receipts(config, source, result)
    return result


def require_allowed_turns(config, turns):
    """Late OpenCode stop events can exclude either side of a saved correction."""
    from scripts.learning_history import _excluded_turn

    if not turns:
        return
    with open_history_db(config['state'], 'journal.sqlite') as journal:
        for sid, ids in turns.items():
            session = {'session': sid, 'harness': 'opencode'}
            if _excluded_turn(journal, config['root'], session, ids):
                raise ValueError('An archived OpenCode turn is now excluded')


def archived_opencode_turns(archived):
    turns = {}
    for row, details in archived:
        if row['harness'] == 'opencode':
            ids = turns.setdefault(row['session'], set())
            ids.add(row['turn'])
            ids.update(details[k] for k in ('review_turn', 'history_feedback_turn') if details.get(k))
    return turns


def require_archived_profiles(config, rows):
    sources = set()
    archived = []
    for row in rows:
        details = json.loads(row['details'] or '{}')
        profile = details.get('history_profile')
        if not details.get('history_import'):
            continue
        # Older Codex imports can still supply context when no exclusion
        # requires a binding to the original profile.
        if profile is None and row['harness'] == 'codex' and not config.get('excluded_skills'):
            continue
        sources.add((row['harness'], profile))
        archived.append((row, details))
    if sources:
        guard_sources(config, sources, opencode=archived_opencode_turns(archived))


def guard_sources(config, checked, *, opencode=None):
    """Check selected profile approvals again at each model launch and retry."""
    from scripts.runtime import ModelLaunchDenied, guard_model_input

    for key in checked:
        resolve_source(config, *key)
    require_allowed_turns(config, opencode)

    def recheck(_prompt):
        from scripts.learning_history import _require_unchanged_history_scope

        try:
            current = _require_unchanged_history_scope(config, shared=True)
            if current.get('learning_permissions', {}).get('background') is False:
                raise ValueError('Background Learning is disabled by the owner')
            for key in checked:
                resolve_source(current, *key)
            require_allowed_turns(current, opencode)
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError) as error:
            raise ModelLaunchDenied('Archived history approval changed before model launch') from error

    guard_model_input(recheck)


def _hermes_receipts(config, source, sessions):
    """A native reply UID can link to an earlier live turn in this exact profile.

    A profile journal is optional. Its absence is never evidence of a past
    skill read. Profile-local turn IDs never replace native message IDs.
    """
    from scripts.learning import learning_state
    from scripts.learning_history import _history_binding_map

    state = learning_state(config['root'], source.profile)
    if not (state / 'journal.sqlite').exists():
        return
    with open_history_db(state, 'journal.sqlite') as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hermes_replies'").fetchone():
            return
        for session in sessions:
            for turn in session['turns']:
                uid = turn.get('assistant_uid')
                if not native_id(uid):
                    continue
                reply = db.execute("SELECT turn FROM hermes_replies WHERE session=? AND uid=?",
                                   (session['session'], sha256(uid.encode()).hexdigest())).fetchone()
                if reply:
                    turn['live_turn'] = reply['turn']
                    turn['profile_bindings'] = _history_binding_map(
                        db, session['session'], reply['turn'], 'hermes', profile_local=True)
