"""Profile-local task Reflect shares only policy and publication identities."""
from contextlib import ExitStack, closing, contextmanager, suppress
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat

from scripts.learning import connection, learning_state, skill_source
from scripts.learning_automation import automation_approval
from scripts.learning_scheduler_registry import (
    EnrollmentUnavailable, InspectionStopped, ProjectChanged, checking_enrollment, enrollment_error, journal_stat,
    project_identity, scope_path,
)


def profile_location(project, profile):
    """Validate the profile directories before looking up either approval."""
    profile = scope_path(profile)
    try:
        root = scope_path(project).resolve()
        if not profile.is_absolute() or os.path.realpath(profile) != str(profile):
            return None
    except RuntimeError:  # Python 3.11 reports a symlink loop this way.
        return None
    state = learning_state(root, profile)
    # Bind this in-flight operation to its directories. Do not persist inode
    # numbers in the enrollment or use them to grant a future wake.
    directories = []
    for index, path in enumerate((root, profile, profile / 'skillcraft', state.parent, state)):
        try:
            info = path.lstat()
        except OSError as error:
            enrollment_error(error)
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        if index > 0 and (info.st_uid != os.getuid() or info.st_mode & 0o022):
            return None
        if path == state and info.st_mode & 0o077:
            return None
        directories.append((info.st_dev, info.st_ino))
    try:
        project_identity(root, state=state)
    except ProjectChanged:
        return None
    return {'root': root, 'state': state, 'task_profile': profile, '_profile_directories': tuple(directories)}


def saved_profile_scope(config, *, directories_only=False):
    scope = {key: config.get(key) for key in ('root', 'state', 'task_profile', '_profile_directories')}
    if not directories_only and '_profile_journal' in config:
        scope['_profile_journal'] = config['_profile_journal']
    return scope


def profile_origin(scope):
    """Identify the parent's directories across exec. Never use this as a grant."""
    paths = [str(scope[key]) for key in ('root', 'task_profile', 'state')]
    return sha256(json.dumps([paths, scope['_profile_directories']]).encode()).hexdigest()


def worker_lock_matches(scope):
    """The inherited file must still be the literal worker.lock, even after preflight."""
    if '_profile_worker_lock' not in scope:
        return True
    try:
        info = (scope['state'] / 'worker.lock').lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == scope['_profile_worker_lock']


def same_profile(scope, current):
    """A first capture can supply the journal. Never switch an existing selection."""
    return bool(current and saved_profile_scope(current, directories_only='_profile_journal' not in scope)
                == saved_profile_scope(scope) and worker_lock_matches(scope))


def inherited_worker(project, profile, lock_fd, origin, journal_id):
    """Reject stale private commands before selecting a policy or reading idle timing."""
    if not origin or not journal_id:
        return None
    try:
        scope = profile_location(project, profile)
        if not scope or scope['root'] != project or profile_origin(scope) != origin:
            return None
        info = os.fstat(lock_fd)
        scope.update(_profile_worker_lock=(info.st_dev, info.st_ino), _profile_journal=journal_id)
        if not worker_lock_matches(scope):
            return None
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return scope if worker_current(scope) else None
    except (OSError, EnrollmentUnavailable):
        return None


def worker_current(config):
    """Revalidate the original selection before acting on an earlier result."""
    try:
        return same_profile(config, profile_context(config['root'], config['task_profile']))
    except (OSError, EnrollmentUnavailable):
        return False


def profile_context(project, profile):
    scope = profile_location(project, profile)
    if scope is None:
        return None
    state = scope['state']
    for name in ('journal.sqlite', 'journal.sqlite-journal', 'journal.sqlite-wal', 'journal.sqlite-shm'):
        try:
            info = journal_stat(state / name)
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_mode & 0o022):
            return None
        if name == 'journal.sqlite':
            scope['_profile_journal'] = (info.st_dev, info.st_ino)
    return scope


def _opening_state(path, identity):
    # A rename away and back can leave the same inode at the name even
    # though SQLite opened a different file. Treat changes during connect
    # as a reason to retry, never as proof of approval.
    try:
        parent = path.parent.lstat()
        info = journal_stat(path)
    except OSError as error:
        raise InspectionStopped from error
    if (info.st_dev, info.st_ino) != identity:
        raise InspectionStopped
    return parent.st_dev, parent.st_ino, parent.st_ctime_ns, info.st_ctime_ns


@contextmanager
def profile_database(config, *, initialize=False, scan_only=False, immutable=False, timeout=10):
    """A selected task journal must survive both selection and SQLite open."""
    root, profile = config['root'], config['task_profile']
    journal = config['state'] / 'journal.sqlite'
    before = profile_context(root, profile)
    if not same_profile(config, before) or (not initialize and '_profile_journal' not in before):
        raise InspectionStopped
    identity = before.get('_profile_journal')
    mode = 'ro&immutable=1' if immutable else 'ro' if scan_only else 'rw'
    target = journal.as_uri() + '?mode=' + mode if identity else journal
    opening = _opening_state(journal, identity) if identity else None
    try:
        db = sqlite3.connect(target, uri=True, timeout=timeout)
    except sqlite3.OperationalError as error:
        if getattr(error, 'sqlite_errorcode', 0) & 0xff == sqlite3.SQLITE_CANTOPEN:
            raise InspectionStopped from error
        raise
    with closing(db):
        if identity and _opening_state(journal, identity) != opening:
            raise InspectionStopped
        current = profile_context(root, profile)
        if not same_profile(before, current) or '_profile_journal' not in current or not worker_lock_matches(config):
            raise InspectionStopped
        # Also bind a configuration used for the very first write to its new file.
        if '_profile_journal' not in config:
            config['_profile_journal'] = current['_profile_journal']
        yield db


def connected_policies(scope, *, clock_only=False):
    """Return both approvals for an auto-importing profile at the same root."""
    connected = _connected(scope, clock_only=clock_only)
    return connected and connected[:2]


def _connected(scope, *, clock_only, directories_only=False, for_recovery=False):
    from scripts.learning import config_for
    from scripts.learning_automation import permits

    root, profile = scope['root'], scope['task_profile']
    # A clock lookup reads the approvals before inspecting the journal.
    # Losing either approval excludes the profile from foreground decisions.
    # To authorize a local write, check both even if one is already absent.
    current = (profile_location if clock_only else profile_context)(root, profile)
    expected = saved_profile_scope(scope, directories_only=True) if clock_only else scope
    if not same_profile(expected, current):
        return None

    def lookup(home):
        try:
            return config_for(root, hermes_home=home, trusted_internal=True, _clock_only=clock_only,
                              _for_recovery=for_recovery)
        except OSError as error:
            enrollment_error(error)
            return None

    try:
        grants = []
        for home in (profile, None):
            try:
                grant = lookup(home)
            except EnrollmentUnavailable:
                if for_recovery:
                    raise
                continue
            if (not grant or grant['root'] != root or not permits(grant, 'background')
                    or 'sessions' not in grant['sources']
                    or (home is not None and (grant['state'] != scope['state'] or not grant['auto_import']))):
                if for_recovery:
                    continue
                return None
            grants.append(grant)
        if len(grants) != 2:
            if for_recovery:
                return None
            raise EnrollmentUnavailable
        local, shared = grants
        if local['fingerprint'] != shared['fingerprint']:
            return None
        if clock_only:
            current = (profile_location if directories_only else profile_context)(root, profile)
            if not same_profile(scope, current):
                return None
        if '_profile_worker_lock' in scope:
            current['_profile_worker_lock'] = scope['_profile_worker_lock']
        return shared, local, current
    except (KeyError, TypeError, ValueError) as error:
        if for_recovery:
            raise EnrollmentUnavailable from error
        return None


def profile_policy(scope, *, clock_only=False, for_recovery=False):
    """Authorize profile-local task Reflect only for a connected project."""
    connected = _connected(scope, clock_only=clock_only, for_recovery=for_recovery)
    return _task_policy(connected, for_recovery=for_recovery)


def worker_purpose(config):
    """An approved policy carries a fingerprint even when resuming an interrupted batch."""
    return 'approved' if 'fingerprint' in config else 'revoked'


def withdrawal_current(scope):
    """An unreadable grant or a restored approval cannot authorize local recovery."""
    try:
        with checking_enrollment():
            return profile_policy(scope, clock_only=True, for_recovery=True) is None and worker_current(scope)
    except (OSError, ValueError, EnrollmentUnavailable):
        return False


def timer_wait_policy(location):
    """Keep waiting while file checks fail. This scope cannot match a selected file."""
    return _task_policy(_connected(location, clock_only=True, directories_only=True))


def _task_policy(connected, *, for_recovery=False):
    if not connected:
        return None
    shared, local, scope = connected
    profile = scope['task_profile']
    try:
        if shared['scope'] != 'project':
            return None
        policy = shared.get('automation') or {}
        models = (local.get('automation') or {}).get('harnesses', {})
        if (not policy.get('reflect') or policy.get('ab_before_apply') is not False
                or not (policy.get('create') or policy.get('improve'))
                or not reflection_harnesses({**shared, **scope, 'profile_harnesses': models}, {})
                or automation_approval(shared) != shared.get('automation_inputs')):
            return None
    except OSError as error:
        enrollment_error(error)
        return None
    except (KeyError, TypeError, ValueError) as error:
        if for_recovery:
            raise EnrollmentUnavailable from error
        return None
    # Preserve the shared target selection and approval hashes. Only the journal,
    # artifacts, runner profile and discovery of read-only skills are local.
    return {**shared, **scope, 'hermes': True, 'hermes_skill_home': profile,
            'continuous_v1': shared.get('continuous_v1') and local.get('continuous_v1'),
            'profile_harnesses': local['automation']['harnesses'], 'profile_skills': local['skills']}


def reload_policy(config):
    if config.get('task_profile') is not None:
        return profile_policy(saved_profile_scope(config))
    from scripts.learning import config_for

    return config_for(config['root'], trusted_internal=True)


def _bound_runner(profile, harness, settings):
    if harness != 'hermes':
        return settings
    configured = settings.get('home')
    if configured and Path(configured).expanduser().resolve() != profile:
        return None
    return {**settings, 'home': str(profile)}


def reflection_harnesses(config, settings, *, skill_name=None):
    harnesses = settings.get('harnesses') or config['automation'].get('harnesses', {})
    profile = config.get('task_profile')
    if profile is None:
        return harnesses
    local = config.get('profile_skills', {}).get(skill_name, {})
    allowed = local.get('harnesses') or config['profile_harnesses']
    common = {}
    for harness, options in harnesses.items():
        if options == allowed.get(harness):
            runner = _bound_runner(profile, harness, options)
            if runner is not None:
                common[harness] = runner
    return common


def reflection_optimizer(config, settings, *, skill_name=None):
    optimizer = settings.get('optimizer')
    profile = config.get('task_profile')
    if optimizer is None or profile is None:
        return optimizer
    local = config['profile_skills'].get(skill_name, {})
    if optimizer == local.get('optimizer'):
        bound = _bound_runner(profile, optimizer['harness'], optimizer)
        if bound is not None:
            return bound
    raise ValueError('Reflection optimizer is outside the joint project and profile approval')


def profile_runner(config, harness, settings, skill_name):
    skill_settings = config['skills'].get(skill_name, {})
    allowed = reflection_harnesses(config, skill_settings, skill_name=skill_name)
    if settings == allowed.get(harness):
        return settings
    override = reflection_optimizer(config, skill_settings, skill_name=skill_name)
    if override is not None and override == {'harness': harness, **settings}:
        return settings
    raise ValueError('Reflection runner is outside the joint project and profile approval')


def _same_selection(shared, local):
    # The profile marker permits collection, never a new edit scope. Only
    # the current shared approval can materialize implicit built-in paths.
    # An explicit list (including []) must always agree exactly.
    from scripts.learning_editable import DEFAULT_EDITABLE

    if local is None:
        return False
    if 'editable' not in local and shared.get('editable') == DEFAULT_EDITABLE:
        return {key: value for key, value in shared.items() if key != 'editable'} == local
    return shared == local


def confirmation_lock(config):
    """Keep the final approval check and the catalog receipt in one enrollment."""
    from scripts.learning import enrollment_lock
    from scripts.learning_defaults import _enrollment_lock

    if config.get('managed_defaults'):
        return _enrollment_lock(learning_state(config['root']))
    return enrollment_lock(config['root'])


def require_publication_policy(config):
    """Bind the swap and the final receipt to the current enrollment."""
    from scripts.learning_automation import permits

    def check(record):
        current = reload_policy(config)
        if (not current or current['root'] != config['root'] or current['state'] != config['state']
                or current['fingerprint'] != config['fingerprint']
                or current.get('approval') != config.get('approval')
                or current.get('automation_inputs') != config.get('automation_inputs')
                or not current.get('automation') or not permits(current, 'background')
                or not permits(current, 'publication')
                or (config.get('continuous_v1') and not current.get('continuous_v1'))
                or automation_approval(current) != current.get('automation_inputs')):
            raise ValueError('Shared or Hermes profile approval changed before publication')
        policy = current['automation']
        name = record['name']
        if not policy.get('auto_apply') or name in current['excluded_skills']:
            raise ValueError('Target skill is outside the current publication policy')
        if record['kind'] == 'revision':
            settings = current['skills'].get(name)
            if (not policy.get('improve') or not settings or settings.get('auto_apply') is False
                    or 'linked_target' in settings or settings != config['skills'].get(name)
                    or (config.get('task_profile') is not None
                        and not _same_selection(settings, current['profile_skills'].get(name)))
                    or str(skill_source(current, settings)) != record['target_path']):
                raise ValueError('Target skill is no longer enrolled for revision')
        elif not policy.get('create') or name in current['skills']:
            # A successfully swapped tree now appears in automatic discovery.
            settings = current['skills'].get(name)
            if (not policy.get('create') or not settings
                    or record['status'] not in {'applying', 'applied_checked', 'applied_verified'}
                    or str(skill_source(current, settings)) != record['target_path']):
                raise ValueError('Target skill is no longer approved for creation')

    return check


def _unfinished_task_items(db):
    # Early queue entries and automatic retries also store their topic in
    # manual_topic. Older journals may predate either scheduling column.
    columns = {row[1] for row in db.execute('PRAGMA table_info(learning_batches)')}
    automatic = ['b.manual_topic IS NULL']
    if 'after_turn_id' in columns:
        automatic.append('b.after_turn_id IS NOT NULL')
    if 'schedule_kind' in columns:
        automatic.append("b.schedule_kind='automatic_retry'")
    return db.execute(
        "SELECT i.* FROM learning_batch_items i JOIN learning_batches b ON i.batch_id=b.id "
        f"WHERE b.status='running' AND ({' OR '.join(automatic)}) AND i.status IN ('pending','running') "
        "AND i.operation IN ('reflect','reflect-verify')"
    ).fetchall()


def recover_revoked_tasks(scope, *, scan_only=False):
    """Only still-pending task transactions can require restoration after revocation."""
    try:
        with profile_database(scope, scan_only=scan_only) as db:
            return _recover_tasks(scope, db, scan_only=scan_only)
    except (InspectionStopped, EnrollmentUnavailable):
        return False


def _recover_tasks(scope, db, *, scan_only):
    db.row_factory = sqlite3.Row
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'learning_batches', 'learning_batch_items'} <= tables:
        return False
    items = _unfinished_task_items(db)
    if scan_only:
        return bool(items)
    last = {item['batch_id']: item['id'] for item in items}
    for item in items:
        if not withdrawal_current(scope):
            raise InspectionStopped
        _recover_task(scope, db, item, lessons='learning_lessons' in tables,
                      last=last[item['batch_id']] == item['id'])
    return bool(items)


def _lock_recovery_enrollment(root, locks):
    from scripts.learning import enrollment_lock, read_learning_config
    from scripts.learning_defaults import RECORD, _enrollment_lock, _owner_file

    # A missing marker can be the reason we are here. Lock the existing
    # enrollment locations even if their corresponding record is absent.
    try:
        if read_learning_config(root) is not None:
            locks.enter_context(enrollment_lock(root))
            return
        locks.enter_context(enrollment_lock(root, initial=True))
        with suppress(FileNotFoundError):
            locks.enter_context(enrollment_lock(root))
        state = learning_state(root)
        if _owner_file(state / 'defaults.lock') is not None or _owner_file(state / RECORD) is not None:
            locks.enter_context(_enrollment_lock(state))
    except (OSError, ValueError) as error:
        raise EnrollmentUnavailable from error


def _recover_task(scope, db, item, *, lessons, last):
    from scripts.learning_task_review import recover_revoked_item

    # One commit per item. A restored approval can still resume the rest of
    # this batch. Never wait for a publication slot while holding enrollment.
    with ExitStack() as locks, db:
        claimed = False

        def claim():
            nonlocal claimed
            db.execute('BEGIN IMMEDIATE')
            _lock_recovery_enrollment(scope['root'], locks)
            if not withdrawal_current(scope):
                raise InspectionStopped
            current = db.execute("SELECT i.* FROM learning_batch_items i JOIN learning_batches b ON i.batch_id=b.id "
                                 "WHERE i.id=? AND b.status='running'", (item['id'],)).fetchone()
            if current != item:
                raise InspectionStopped
            claimed = True

        recovery = recover_revoked_item(scope, db, item, before_rollback=claim) if lessons else None
        if not claimed:
            claim()
        result = {'status': 'approval_changed'}
        if recovery:
            result['recovery'] = recovery
        db.execute("UPDATE learning_batch_items SET status='done',result=? WHERE id=?",
                   (json.dumps(result), item['id']))
        if last:
            db.execute("UPDATE learning_batches SET status='interrupted' WHERE id=?", (item['batch_id'],))
        # Owner preference files can also change outside the enrollment CLI.
        # If a swap already ran, retain its receipt with the restored files.
        if recovery != 'rolled_back' and not withdrawal_current(scope):
            raise InspectionStopped


def wake_profile(project, profile, *, after_message=None, recovery_only=False, selected=None):
    """Use the existing wake handoff against the profile's own journal."""
    with suppress(InspectionStopped):
        _wake_profile(project, profile, after_message, recovery_only, selected)


def _wake_profile(project, profile, after_message, recovery_only, selected):
    from scripts.learning import wake
    from scripts.learning_batch import due

    # A missing approval can require recovery. An unreadable one does not
    # authorize even a recovery-only wake.
    try:
        with checking_enrollment():
            scope = selected or profile_context(project, profile)
            if not scope or '_profile_journal' not in scope or (selected and not worker_current(selected)):
                return
            config = profile_policy(scope, for_recovery=True)
    except (OSError, EnrollmentUnavailable):
        return
    if config is None:
        if recover_revoked_tasks(scope, scan_only=True):
            wake(scope)
        return
    if recovery_only:
        # The last item and the batch report commit separately. If a worker
        # stopped between them, the batch still needs its final checkpoint.
        with connection(config) as db:
            running = (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_batches'").fetchone()
                       and db.execute("SELECT 1 FROM learning_batches WHERE status='running' "
                                      "AND manual_topic IS NULL LIMIT 1").fetchone())
        if running:
            wake(config)
        return
    from scripts.learning_scheduler import next_queued, worker_reader

    with connection(config, worker=after_message is not None) as db:
        reader = worker_reader(config, db, background=after_message is not None)
        completions = reader.execute(
            "SELECT COUNT(*), COALESCE(MAX(a.seq),0) FROM messages a JOIN messages u "
            "ON a.harness=u.harness AND a.session=u.session AND a.turn=u.turn "
            "WHERE a.harness='hermes' AND a.role='assistant' AND u.role='user'"
        ).fetchone()
        pending = (next_queued(reader, config) or ((after_message is None or completions[1] > after_message)
                   and completions[0] >= 2 and due(reader, config['automation'], include_catchup=True)))
        if after_message is not None:
            reader.commit()
    if pending:
        wake(config)


@contextmanager
def shared_journal(config):
    # Inherited holdouts are used for exclusions in memory only. Do not copy
    # their contents to this journal or use them as reflection material.
    journal = learning_state(config['root']) / 'journal.sqlite'
    if journal.resolve() != journal:
        raise ValueError('Shared holdout journal escaped its approved scope')
    if not journal.exists():
        yield None
        return
    if not journal.is_file():
        raise ValueError('Shared holdout journal must be a regular file')
    with closing(sqlite3.connect(f'{journal.as_uri()}?mode=ro', uri=True, timeout=5)) as db:
        yield db


def shared_holdouts(config):
    with shared_journal(config) as db:
        if db and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='protected_session_cases'").fetchone():
            return [json.loads(row[0]) for row in db.execute('SELECT DISTINCT payload FROM protected_session_cases')]
    return []


@contextmanager
def publication_slot(state, target):
    """Serialize a canonical target across profile journals without mirroring artifacts."""
    folder = Path(state) / 'publication-slots'
    if folder.resolve() != folder:
        raise ValueError('Publication slot must be in the shared Learning state')
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    metadata = folder.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise ValueError('Publication slots require a private directory')
    identity = sha256(str(Path(target).resolve()).encode()).hexdigest()
    lock = folder / f'{identity}.lock'
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Publication slot lock is not a regular file')
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield folder, identity
    finally:
        os.close(fd)
