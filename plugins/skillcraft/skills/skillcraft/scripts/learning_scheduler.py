"""Resume explicitly enrolled Learning work after an idle period."""
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import errno
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
from typing import NamedTuple

from scripts import learning_capacity, learning_capacity_signals
from scripts import learning_priority as priority, learning_scheduler_registry as registry
from scripts.learning_automation import options


RETRY_DELAYS = (60, 120, 300, 600, 900)
WATCH_INTERVAL_SECONDS = 60
_RESUME = {
    'foreground_active': 'foreground_clear',
    'foreground_unavailable': 'foreground_check_available',
    'tick_capacity': 'provider_capacity',
    'provider_capacity': 'provider_capacity',
    'provider_throttled': 'provider_recheck',
    'provider_failure': 'provider_recheck',
    'foreground_slowdown': 'provider_recheck',
}
AUTHORIZATION_ERROR = re.compile(
    r'\b(?:401|403|unauthorized|unauthenticated|authentication required|not logged in|'
    r'not authenticated|invalid api key|log ?in required|sign-in required)\b', re.IGNORECASE,
)


class JournalSnapshotUnavailable(sqlite3.OperationalError):
    """Dry inspection cannot prove that the local file is a consistent snapshot."""


class WalSnapshotUnavailable(JournalSnapshotUnavailable):
    """A read-only SQLite connection cannot snapshot live WAL without SHM writes."""


def policy(config):
    if (not config or not config.get('activity_v1') or not config.get('continuous_v1')
            or config.get('automation_needs_approval')
            or config.get('learning_permissions', {}).get('background') is False):
        return None
    automation = config.get('automation') or {}
    settings = options(automation, 'scheduler')
    if automation.get('reflect') and settings['enabled']:
        return settings
    return None


def _launchagent_active():
    from scripts import learning_launchagent as agent

    if sys.platform != 'darwin':
        return False
    try:
        # A login job reads only its own scheduler registry. An isolated
        # client HOME still needs its approved standard timer.
        return Path.home().resolve() == agent._home().resolve() and agent.active()
    except (OSError, RuntimeError, ValueError):
        return False


def _standard_timer_allowed():
    from scripts.learning_agent_lifecycle import scheduler_mode

    return scheduler_mode() in ('new', 'standard') and not _launchagent_active()


def start(config, *, profile_approved=None, observed=None):
    """Register an approved journal and ensure its normal wake mechanism."""
    if not register(config):
        return False
    state = config['state']
    if not (state / 'journal.sqlite').is_file():
        return False
    if _note_activity(config, profile_approved=profile_approved, observed=observed) is False:
        return False
    if ensure_fallback() or _launchagent_active():
        return True
    from scripts.learning_agent_lifecycle import report_failure, scheduler_mode

    mode = scheduler_mode()
    if mode == 'autonomous':
        # An autonomous installation may only dispatch from a verified runtime.
        report_failure(unavailable=True)
    elif mode in ('new', 'standard'):
        _start_idle_timer(config)
        return True
    return False


def _start_idle_timer(config, *, environment=None, inherited=None):
    from scripts.learning import launch_files, profile_arguments

    script = Path(__file__).with_name('learning.py').resolve()
    with launch_files(config, scheduled=True, timer=True, inherited_timer=inherited) as files:
        if files is None:
            return False
        lock, log = files
        isolated = environment is not None or (sys.flags.isolated and sys.flags.no_site)
        command = [sys.executable, *(['-I', '-S'] if isolated else []), '-B', str(script)]
        command.extend(profile_arguments(config))
        command.append('idle-timer')
        if inherited is not None:
            renewal = timer_target(config)
            if not (renewal and _standard_timer_allowed()
                    and _timer_requested(config, _registered_scope(config), renewal)
                    and launch_approved(config, scheduled=True)):
                return False
            command.append('--renewal')
        command.extend((str(config['root']), str(lock.fileno())))
        subprocess.Popen(command, cwd=config['root'], env=environment, stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(lock.fileno(),))
        return True


def _missing_project(record):
    """Only absence of the registered project itself warrants suspension."""
    if record['journal_kind'] == 'project':
        try:
            os.lstat(record['root'])
        except FileNotFoundError:
            return True
        except OSError:
            pass
    return False


def _waiting_for_project(record, now):
    # A clock change must not strand a registration past the longest probe.
    return (record.get('journal_kind') == 'project'
            and 0 < (record.get('root_probe_at') or 0) - now <= RETRY_DELAYS[-1])


def _live_scopes(*, recover=False):
    for record in registry.read().values():
        if recover and _waiting_for_project(record, time.time()):
            yield record, None
            continue
        try:
            config = _current(record)
            if config:
                _journal(Path(record['state']))
                yield record, config
            elif recover and _recovery_scope(record) is not None:
                yield record, None
        except FileNotFoundError:
            # Keep the fallback alive even if its only project is away.
            if recover and _missing_project(record):
                yield record, None
        except (registry.EnrollmentUnavailable, registry.ProjectChanged):
            # Keep the fallback watcher alive, without arming a scope timer
            # or looking for a publication on an inconclusive policy read.
            if recover:
                yield record, None
        except (OSError, ValueError, sqlite3.Error, registry.InspectionStopped):
            continue


def rearm_idle_timers():
    """Resume the standard timers for existing enrollments without recording activity."""
    from scripts.learning_launchagent import login_environment

    if not _standard_timer_allowed():
        return
    try:
        for _, config in _live_scopes():
            try:
                _start_idle_timer(config, environment=login_environment(Path.home()))
            except (OSError, ValueError):
                continue
    except (OSError, ValueError):
        return


def _watch_file(flags):
    return registry.private_file(registry._directory() / 'fallback.lock', flags)


def _watch_lock_matches(descriptor):
    with _watch_file(os.O_RDONLY) as current:
        return os.path.samestat(os.fstat(descriptor), os.fstat(current.fileno()))


def _installed_runtime(entry):
    from scripts.learning_agent_lifecycle import STATE
    from scripts.learning_launchagent import RUNTIME

    runtime = entry.parents[1]
    state = Path.home().resolve() / STATE
    return runtime.parent in (state, state / 'fallback') and RUNTIME.fullmatch(runtime.name) is not None


def _watch_command(entry, descriptor):
    from scripts.learning_launchagent import _verifier

    if not _installed_runtime(entry.script):
        raise ValueError('Expected a verified scheduler runtime')
    return [str(entry.executable), '-I', '-S', '-B', str(_verifier(entry.script)),
            str(entry.script), 'scheduler-watch', str(descriptor)]


def _handover_watch(entry, descriptor):
    from scripts.learning_launchagent import login_environment

    # Keep the lock across exec, including when the replacement native job fails.
    os.set_inheritable(descriptor, True)
    try:
        os.execve(str(entry.executable), _watch_command(entry, descriptor), login_environment(Path.home()))
    except OSError:
        return
    finally:
        os.set_inheritable(descriptor, False)


def _notify_failure(report_failure):
    try:
        report_failure()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def ensure_fallback():
    """Arm a single detached idle scheduler for an opted-in LaunchAgent."""
    from scripts.learning_agent_lifecycle import fallback_entry, watch_allowed
    from scripts.learning_launchagent import login_environment, watch_entry

    try:
        if not watch_allowed() or not registry.read():
            return False
        with _watch_file(os.O_WRONLY | os.O_CREAT) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            if not watch_allowed() or not any(_live_scopes(recover=True)):
                return False
            entry = watch_entry() or fallback_entry()
            if entry is None:
                return False
            subprocess.Popen(_watch_command(entry, lock.fileno()), cwd=registry.directory(),
                             env=login_environment(Path.home()),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, pass_fds=(lock.fileno(),))
            return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def watch(descriptor):
    """Run the idle fallback without holding any tick or per-journal locks in standby."""
    from scripts.learning_agent_lifecycle import fallback_entry, report_failure, watch_allowed
    from scripts.learning_launchagent import WatchEntry, _verify_runtime, watch_entry

    script = Path(__file__).with_name('learning.py').resolve()
    current = WatchEntry(Path(sys.executable).resolve(), script)
    try:
        with os.fdopen(descriptor, 'wb') as lock:
            os.set_inheritable(descriptor, False)
            if not watch_allowed() or not _watch_lock_matches(descriptor):
                return
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not _installed_runtime(script):
                return
            while watch_allowed() and _watch_lock_matches(descriptor):
                try:
                    _verify_runtime(script)
                except (OSError, ValueError):
                    entry = watch_entry() or fallback_entry()
                    if entry is not None and entry.script != script:
                        _handover_watch(entry, descriptor)
                    _notify_failure(lambda: report_failure(unavailable=True))
                    return
                entry = watch_entry(current=current)
                if entry is not None and entry != current:
                    _handover_watch(entry, descriptor)
                if not any(_live_scopes(recover=True)):
                    return
                delay = WATCH_INTERVAL_SECONDS
                if not _launchagent_active() and watch_allowed():
                    _notify_failure(report_failure)
                    delay = recheck_delay(tick(_fallback=True))
                time.sleep(delay)
    except (OSError, ValueError, subprocess.SubprocessError):
        return


def home_transfers(db, config, *, paused=()):
    """Separate the next automatic transfer from Home receipts outside general draining.

    The queue owns these observations until an exact transfer or explicit
    import finishes. A due batch must not take them over or replan them.
    """
    from scripts.learning_home import TASK_PREFIX

    if (config.get('scope') != 'home' or not _table(db, 'received_home_task_status')
            or not _table(db, 'after_turn_queue')):
        return None, {}
    drain = (policy(config) or {}).get('drain_queue', True)
    routed, owned = None, {}
    for row in db.execute(
            "SELECT q.id,q.status,q.witness,q.row_ids,h.status FROM after_turn_queue q "
            "JOIN received_home_task_status h ON h.witness=substr(q.topic,?) "
            "WHERE instr(q.topic,?)=1 AND q.status IN ('running','pending') "
            "ORDER BY CASE q.status WHEN 'running' THEN 0 ELSE 1 END,q.id", (len(TASK_PREFIX) + 1, TASK_PREFIX)):
        # A project may still own the wake. A generic drain cannot take an
        # unconfirmed intake, a manual import or a rejected route.
        if drain and row[4] == 'received_automatic':
            continue
        owned[row[0]] = row[3]
        if routed is None and row[4] == 'received_automatic' and row[0] not in paused:
            routed = row
    return routed, owned


def next_queued(db, config, *, now=None, reserved=(), paused=None):
    from scripts.learning_after_turn import (EXPERIENCE_WITNESS_PREFIX, REPEATED_WITNESS_PREFIX,
                                             budget_available, ensure_schema)
    from scripts.learning_activity import PREFIX
    from scripts.learning_batch import paused_opencode

    ensure_schema(db)
    if paused is None:
        paused = paused_opencode(db)
    excluded = set(reserved).union(paused.values()) - {None}
    row = db.execute(
        "SELECT id,status,witness,row_ids FROM after_turn_queue WHERE status IN ('running','pending') "
        "AND id NOT IN (SELECT value FROM json_each(?)) AND (? OR instr(witness,?)=1) "
        "AND (? OR instr(witness,?)=1 OR instr(witness,?)=1) "
        "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END,id LIMIT 1",
        (json.dumps(list(excluded)), not config.get('task_profile'), PREFIX,
         config.get('activity_v1') is True or bool(config.get('task_profile')),
         REPEATED_WITNESS_PREFIX, EXPERIENCE_WITNESS_PREFIX)).fetchone()
    return row if row and (row[1] == 'running' or budget_available(db, now=now)) else None


def _dispatch_budget_at(db, now):
    """A running batch may be paused at the rolling limit, including on retry."""
    from scripts.learning_after_turn import budget_resume_at

    if not _table(db, 'learning_batches') or not _table(db, 'learning_batch_items'):
        return None
    running = {row[0] for row in db.execute("SELECT id FROM learning_batches WHERE status='running'")}
    if not running:
        return None
    pending = db.execute(
        "SELECT i.batch_id,i.result FROM learning_batch_items i JOIN learning_batches b ON i.batch_id=b.id "
        "WHERE b.status='running' AND i.status='pending' AND i.result IS NOT NULL")
    for batch_id, raw in pending:
        result = json.loads(raw)
        if result.get('status') == 'dispatch_pending' and result.get('reason') == 'deferred_budget':
            running.discard(batch_id)
    if not running:
        return budget_resume_at(db, now=now)
    return None


def ready(db, config, *, now=None, include_queue=True):
    from scripts.learning_batch import due, paused_opencode, _utc
    from scripts.learning_replay import automatic_lesson

    automation = config['automation']
    settings = policy(config)
    if not settings:
        return False
    paused = paused_opencode(db)
    routed, owned = home_transfers(db, config, paused=paused.values())
    if _dispatch_budget_at(db, now) is None:
        if _table(db, 'learning_batches'):
            # A paused early item keeps its running batch. Only an eligible
            # worker or its own automatic transfer can resume it.
            has_queue = any(row[1] == 'after_turn_id' for row in db.execute('PRAGMA table_info(learning_batches)'))
            column = 'after_turn_id' if has_queue else 'NULL'
            running = db.execute(f"SELECT id,{column} FROM learning_batches WHERE status='running'")
            if any(batch not in paused and (turn is None or (include_queue and turn not in owned))
                   for batch, turn in running):
                return True
        if due(db, automation, now=now, include_catchup=settings['drain_queue'], paused=paused):
            return True
    if include_queue and settings['drain_queue'] and next_queued(db, config, now=now, reserved=owned, paused=paused):
        return True
    if include_queue and routed is not None:
        from scripts.learning_after_turn import budget_available

        if routed[1] == 'running' or budget_available(db, now=now):
            return True
    if not config.get('task_profile'):
        if automation.get('periodic_review'):
            from scripts.learning_periodic_schedule import active_batch, ensure_schema, waiting_for_runner
            ensure_schema(db)
            deadline = db.execute('SELECT next_due_at FROM periodic_review_schedule WHERE id=1').fetchone()
            batch = active_batch(db)
            if batch and not waiting_for_runner(batch, config):
                return True
            if not batch and (not deadline or not deadline[0] or _utc(deadline[0]) <= _utc(now)):
                return True
        if include_queue and settings['drain_queue'] and automatic_lesson(config, db, now=now):
            return True
    return False


def _approved_automation(root, home, *, clock_only, for_recovery=False):
    if home is None:
        from scripts.learning import config_for
        try:
            config = config_for(root, trusted_internal=True, _clock_only=clock_only, _for_recovery=for_recovery)
        except OSError as error:
            if for_recovery:
                # The policy or managed enrollment can fail before the
                # project marker is read. Keep the same deferral semantics.
                registry.enrollment_error(error)
            raise
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            if for_recovery:
                raise registry.EnrollmentUnavailable from error
            raise
    else:
        from scripts.learning_profile import profile_location, profile_policy
        # Select the journal once, inside profile_policy. Two independent
        # selections can misreport a transient rename as a revoked policy.
        context = profile_location(root, home)
        config = context and profile_policy(context, clock_only=clock_only, for_recovery=for_recovery)
    if (config and config['root'] == root and config.get('automation')
            and not config.get('automation_needs_approval')
            and config.get('learning_permissions', {}).get('background') is not False):
        return config
    return None


def _load(root, home, *, clock_only=False, for_recovery=False):
    # Only a lookup that can authorize rollback needs to distinguish an
    # unreadable grant from a withdrawal, even if its peer is already absent.
    with registry.checking_enrollment() if for_recovery else nullcontext():
        config = _approved_automation(root, home, clock_only=clock_only, for_recovery=for_recovery)
    return config if policy(config) else None


class ProfileCompletion(NamedTuple):
    target: str
    seq: int


def arm(project, home, *, observed=None):
    root = Path(project).resolve()
    config = _load(root, home)
    if home is not None:
        # A newly inserted native completion arms the two scopes *before*
        # sync-hermes copies any pairs. A later sync can also replay a backlog.
        from scripts.learning_profile import connected_policies, profile_context, same_profile

        scope = profile_context(root, home)
        if not scope or (config and not same_profile(config, scope)):
            return
        connected = scope and connected_policies(scope, clock_only=bool(config))
        if observed and (not connected or timer_target({**connected[1], **scope}) != observed.target):
            return
        if connected and policy(connected[0]):
            shared, _ = connected

            def approved():
                current = connected_policies(scope, clock_only=True)
                return (current and policy(current[0]) and current[0]['state'] == shared['state']
                        and current[0]['fingerprint'] == shared['fingerprint']
                        and (not observed or timer_target({**current[1], **scope}) == observed.target))

            if config:
                start(shared, profile_approved=approved)
            else:
                # Strict A/B can disable local task work without disabling
                # sync. Only record time in the existing shared journal.
                _note_activity(shared, profile_approved=approved)
        # A shared writer may have blocked while this profile was disabled.
        config = _load(root, home, clock_only=True)
        if not same_profile(scope, config) or (observed and timer_target(config) != observed.target):
            return
    if config:
        start(config, observed=observed)


def _wait_for_idle(seconds):
    while seconds > WATCH_INTERVAL_SECONDS:
        time.sleep(WATCH_INTERVAL_SECONDS)
        if not _standard_timer_allowed():
            return False
        seconds -= WATCH_INTERVAL_SECONDS
    time.sleep(seconds)
    return _standard_timer_allowed()


def _timer_policy(root, home, *, journal_id=None):
    # A timer can outlive either directory. Check before policy lookup,
    # which may resolve the root or follow it to an enrollment marker.
    if not _unchanged_path(root) or (home is not None and not _unchanged_path(home)):
        raise _TickLocationChanged('Idle timer directory changed')
    config = _load(root, home, for_recovery=True)
    if not config and home is not None and journal_id:
        from scripts.learning_profile import profile_context, profile_location, timer_wait_policy

        location = profile_location(root, home)
        if location and not profile_context(root, home):
            waiting = timer_wait_policy(location)
            if policy(waiting):
                return waiting
    return config


def timer_target(config, *, profile_only=False):
    """Match the file and either its explicit selection or the current approvals."""
    if not config.get('_profile_journal') or not config.get('_profile_directories'):
        return None
    from scripts.learning import learning_state
    from scripts.learning_defaults import RECORD

    if config.get('managed_defaults'):
        markers = [learning_state(config['root']) / RECORD]
    else:
        markers = [config['state'] / 'enabled']
        if not profile_only:
            markers.append(learning_state(config['root']) / 'enabled')
    try:
        approvals = [(m.st_dev, m.st_ino, m.st_ctime_ns) for m in (path.lstat() for path in markers)]
    except OSError:
        return None
    authored = config.get('authored_fingerprint') or config['fingerprint']
    selection = (config['_profile_directories'], config['_profile_journal'],
                 authored if profile_only else config['fingerprint'], approvals)
    return sha256(json.dumps(selection).encode()).hexdigest()


def _timer_requested(config, record, renewal=None):
    request = (record or {}).get('profile_timer')
    return (isinstance(request, dict) and request.get('armed') is True
            and (renewal is None or request.get('approval') == renewal)
            and bool(request.get('approval')) and request['approval'] == timer_target(config)
            and request.get('target') == timer_target(config, profile_only=True))


def _accept_timer(config, identity, record):
    """Only the live owner of the requested journal can acknowledge the handoff."""
    if not _timer_requested(config, record):
        return False
    target = record['profile_timer']['approval']
    with registry.edit() as scopes:
        saved = scopes.get(registry.key(identity))
        if launch_approved(config, scheduled=True) and _timer_requested(config, saved, target):
            del saved['profile_timer']
            return True
    return False


def serve(root, home, descriptor, *, journal_id=None, renewal=False, origin=None):
    with os.fdopen(descriptor, 'a') as lock:
        try:
            if origin is not None:
                from scripts.learning_profile import profile_location, profile_origin
                location = profile_location(root, home)
                if not location or location['root'] != root or profile_origin(location) != origin:
                    return
            config = _timer_policy(root, home, journal_id=journal_id)
        except (FileNotFoundError, NotADirectoryError, _DirectoryLoop, _TickLocationChanged,
                registry.EnrollmentUnavailable):
            return
        if not config or (origin is not None and profile_origin(config) != origin):
            return
        selected = config.get('_profile_journal')
        if journal_id is not None:
            # Keep waiting for the parent's journal even if it is temporarily
            # absent during child startup. This never approves a different file.
            config = {**config, '_profile_journal': journal_id}
        identity = registry.scope(config)
        path = config['state'] / 'timer.lock'
        if not os.path.samestat(path.lstat(), os.fstat(lock.fileno())):
            raise ValueError('Idle timer requires its private journal lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        resume = None
        if renewal and journal_id == selected:
            # A second enable may have completed during exec. Only an armed
            # request under the current approval for this exact file counts.
            if not _accept_timer(config, identity, _registered_scope(config)):
                return
            renewal = False
            # Inspect immediately. The normal quiet period and backoff still apply.
            resume = 0
        while _standard_timer_allowed():
            delay = resume if resume is not None else 60 * policy(config)['idle_minutes']
            if not _wait_for_idle(delay):
                return
            current = None
            try:
                current = _timer_policy(root, home, journal_id=config.get('_profile_journal'))
                if (not Path(__file__).is_file() or not path.exists()
                        or not os.path.samestat(path.lstat(), os.fstat(lock.fileno()))):
                    return
                record = _tick_record(registry.read().get(registry.key(identity), identity), config)
                try:
                    _check_tick_location(record, current)
                except _TickJournalChanged:
                    # The old timer must never open the replacement. Transfer
                    # the same held lock to a new process after explicit renewal.
                    if not current or not _timer_requested(current, record):
                        raise
                    try:
                        if _start_idle_timer(current, inherited=lock):
                            return
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
                    resume = None
                    continue
                now = time.time()
                if not current:
                    update = _recover_revoked_publication(record, dry_run=False)
                    if update['reason'] in ('policy_restored', 'worker_busy'):
                        resume = None
                        continue
                    _check_tick_location(record)
                    _update(identity, {**update, 'last_check_at': now}, snapshot=record)
                    # A new policy can allow ordinary work while still
                    # withdrawing an older revision selected for recovery.
                    current = _timer_policy(root, home, journal_id=config.get('_profile_journal'))
                    _check_tick_location(record, current)
                    if not current or current['state'] != config['state']:
                        return
                    config = current
                    resume = None
                    continue
                if current['state'] != config['state']:
                    return
                config = current
                if not _accept_timer(config, identity, record) and renewal:
                    return
                renewal = False
                try:
                    journal = _journal(Path(identity['state']))
                    update = _run_scope(record, config, journal, now=now)
                except (OSError, sqlite3.OperationalError) as error:
                    update = _inspection_failure(record, now, error)
                resume = max(1, update['next_due_at'] - now) if update['reason'] in _RESUME else None
                if (delay == 0 and update['reason'] in ('idle_wait', 'retry_wait', 'budget_wait')
                        and update.get('next_due_at') is not None):
                    # The predecessor already waited part of this interval.
                    resume = min(60 * policy(config)['idle_minutes'], max(1, update['next_due_at'] - now))
                for field in ('capacity_wait_at', 'capacity_basis', 'provider_limit'):
                    update.setdefault(field, None)
                if _update(identity, {**update, 'last_check_at': now}, snapshot=record) is False:
                    resume = None
            except _PartialRollback:
                _update(identity, {'reason': 'publication_rolled_back', 'last_check_at': now}, snapshot=record)
                resume = None
            except registry.EnrollmentUnavailable:
                # This may be the only remaining wake source. Keep its original
                # identity and retry at the next ordinary idle interval.
                resume = None
            except (_TickJournalChanged, registry.InspectionStopped, FileNotFoundError) as error:
                if not _retry_journal(config, current, error):
                    return
                # The standard timer may be the only remaining wake source.
                # Retry on the next regular idle interval with the same identity.
                resume = None
            except (NotADirectoryError, _DirectoryLoop, _TickLocationChanged, registry.ProjectChanged):
                # The registry or timer can disappear while local Learning is disabled.
                return


def _retry_journal(config, current, error):
    """Wait only for the selected journal in the original profile directories."""
    from scripts.learning_profile import profile_location, saved_profile_scope

    if not config.get('_profile_journal'):
        return False
    state = config['state']
    if isinstance(error, FileNotFoundError) and error.filename != str(state / 'journal.sqlite'):
        return False
    if profile_location(config['root'], config['task_profile']) != saved_profile_scope(config, directories_only=True):
        return False
    if current is not None:
        return current.get('fingerprint') == config.get('fingerprint')
    # A withdrawn profile can only need local restoration. Revision recovery
    # requires the original database to match swaps to unfinished checkpoints.
    return bool(_pending_candidate(config) or (state / 'revisions').is_dir())


def reconcile_home(*, codex_home, hermes_home):
    """Restore the shared Home schedule without treating project activity as a Home turn."""
    from scripts.learning_defaults import matches_home_profile
    from scripts.learning_launchagent import login_environment

    root = Path.home().resolve()
    config = _load(root, None, clock_only=True)
    if not config or config['scope'] != 'home':
        return

    def profile_matches():
        return not config['managed_defaults'] or matches_home_profile(root, codex_home, hermes_home)

    if _registered_scope(config):
        if not profile_matches():
            return
    elif not register(config, restore_if=profile_matches):
        return

    # A previous activation may have registered Home just before the timer exited.
    # Preserve both the quiet clock and the original registry entry on restart.
    _journal(config['state'])
    if _held(config['state'] / 'timer.lock'):
        return
    if not ensure_fallback() and _standard_timer_allowed():
        _start_idle_timer(config, environment=login_environment(root))


def register(config, *, renewal=None, restore_if=None):
    """Record a policy selected by enable or a native event, without opening a journal."""
    identity = registry.scope(config) if policy(config) else None
    if identity is None:
        return False
    if Path(config['state']).absolute() != Path(identity['state']):
        raise ValueError('Learning scheduler requires a canonical journal path')
    with registry.edit(create=True, registration=config) as scopes:
        item = registry.key(identity)
        previous = scopes.get(item, {})
        if restore_if is not None and (previous or not _wake_approved(config, identity) or not restore_if()):
            return False
        if any(previous.get(field) != value for field, value in identity.items()):
            scopes[item] = {**identity, 'registered_at': time.time()}
        elif previous.get('root_probe_at'):
            _canonical_path(identity['root'])
            previous.pop('root_probe_at')
            previous.pop('root_misses', None)
            previous.pop('reason', None)
        if renewal and renewal == timer_target(config, profile_only=True) and _held(config['state'] / 'timer.lock'):
            scopes[item]['profile_timer'] = {'target': renewal, 'armed': False}
    return True


class _DirectoryLoop(OSError):
    """Only strict resolution of a registered directory encountered a link loop."""


class _InvalidParent(NotADirectoryError):
    """A parent of a registered directory is no longer a directory."""


def _unchanged_path(path):
    try:
        return os.path.realpath(path, strict=True) == str(path)
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise
        raise _DirectoryLoop(error.errno, error.strerror, path) from error


@contextmanager
def _checking_directory():
    try:
        yield
    except NotADirectoryError as error:
        # Only directory validation invalidates the scope. A worker launch
        # can fail with the same errno and still needs a retry.
        raise _InvalidParent(error.errno, error.strerror, error.filename) from error


@_checking_directory()
def _journal(state):
    path = state / 'journal.sqlite'
    if not _unchanged_path(state):
        raise ValueError('Learning scheduler journal directory changed')
    directory = state.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o022:
        raise ValueError('Learning scheduler journal directory is unsafe')
    for candidate in (path, *(state / f'journal.sqlite-{suffix}' for suffix in ('journal', 'wal', 'shm'))):
        try:
            info = registry.journal_stat(candidate)
        except FileNotFoundError:
            if candidate != path:
                continue
            raise
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Learning scheduler journal file is unsafe')
    return path


def _existing_journal(path, config, *, read_only=False, immutable=False):
    if config and config.get('task_profile') and '_profile_directories' in config:
        from scripts.learning_profile import profile_database

        if path != config['state'] / 'journal.sqlite':
            raise registry.InspectionStopped
        return profile_database(config, scan_only=read_only, immutable=immutable, timeout=1)
    mode = 'ro&immutable=1' if immutable else 'ro' if read_only else 'rw'
    return closing(sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=1))


def _table(db, table):
    return db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', table)).fetchone()


def _message_seq(db):
    """Return the last live sequence, including unclassified legacy messages."""
    if not _table(db, 'messages'):
        return 0
    if not _table(db, 'scheduler_backfill'):
        return db.execute('SELECT COALESCE(MAX(seq),0) FROM messages').fetchone()[0]
    return db.execute(
        'SELECT COALESCE(b.live_seq, m.latest) FROM (SELECT COALESCE(MAX(seq),0) AS latest FROM messages) m '
        'LEFT JOIN scheduler_backfill b ON b.id=1 AND b.through_seq=m.latest'
    ).fetchone()[0]


@contextmanager
def preserve_live_activity(db):
    """Keep the live position across history imports and prompt cleanup.

    Record it alongside the new journal maximum in the same transaction.
    Deleting an excluded prompt can leave live_seq above that maximum.
    AUTOINCREMENT ensures the next new live row supersedes both positions.
    """
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    live = _message_seq(db)
    changes = db.total_changes
    yield
    if db.total_changes == changes:
        return
    latest = db.execute('SELECT COALESCE(MAX(seq),0) FROM messages').fetchone()[0]
    if latest != live:
        db.execute('CREATE TABLE IF NOT EXISTS scheduler_backfill '
                   '(id INTEGER PRIMARY KEY CHECK(id=1), through_seq INTEGER NOT NULL, live_seq INTEGER NOT NULL)')
        db.execute('INSERT OR REPLACE INTO scheduler_backfill VALUES (1,?,?)', (latest, live))


def _save_clock(db, seq, now):
    db.execute('CREATE TABLE IF NOT EXISTS scheduler_activity '
               '(id INTEGER PRIMARY KEY CHECK(id=1), message_seq INTEGER NOT NULL, observed_at REAL NOT NULL)')
    db.execute('INSERT OR REPLACE INTO scheduler_activity VALUES (1,?,?)', (seq, now))


def record_live_stop(db):
    """Keep the observed time with the verified Desktop pair, without starting a worker."""
    _save_clock(db, _message_seq(db), time.time())


def _note_activity(config, *, profile_approved=None, observed=None):
    """Record the time of a new message when a native completion arms the timer."""
    identity = registry.scope(config)
    if not identity or Path(config['state']).absolute() != Path(identity['state']):
        return False

    def still_approved():
        if profile_approved:
            return profile_approved()
        current = _load(config['root'], config.get('task_profile'), clock_only=True)
        return (current and registry.scope(current) == identity
                and current.get('_profile_directories') == config.get('_profile_directories')
                and current.get('_profile_journal') == config.get('_profile_journal')
                and (not observed or timer_target(current) == observed.target)
                and current.get('fingerprint') == config.get('fingerprint'))

    record = _registered_scope(config) or {}
    request = record.get('profile_timer')
    renewal = None
    if (isinstance(request, dict) and request.get('target')
            and request['target'] == timer_target(config, profile_only=True)):
        approval = timer_target(config)
        if approval and request.get('approval') != approval:
            renewal = (request['target'], approval)
    try:
        path = _journal(Path(identity['state']))
        with _existing_journal(path, config) as db, db:
            # In rollback mode a reader can delay COMMIT. Wait for it before
            # validating consent. WAL readers can continue during this write.
            db.execute('BEGIN EXCLUSIVE')
            if not still_approved():
                return False
            now = time.time()
            seq = _message_seq(db)
            if not profile_approved and not renewal:
                # The durable tick can observe a prompt before its native timer.
                # Across enrollments, equal sequence numbers can refer to
                # different turns. Start a fresh quiet period for the first arm.
                now = _activity_time(db, record, seq, now)
            _save_clock(db, seq, now)
    except sqlite3.OperationalError as error:
        if (getattr(error, 'sqlite_errorcode', 0) & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return False
        # A busy journal cannot record the completion. Keep the time for a
        # connected project or a renewed timer. Only carry a confirmed sequence.
        if (profile_approved or renewal) and record:
            fields = {'last_activity_at': time.time()}
            if renewal and observed:
                fields['last_message_seq'] = observed.seq
            return _update(identity, fields, activity=True, approved=still_approved, renewal=renewal)
        if not still_approved():
            return False
        return
    except (OSError, registry.InspectionStopped):
        return False
    if record:
        return _update(identity, {'last_message_seq': seq, 'last_activity_at': now},
                       activity=True, approved=still_approved, renewal=renewal)


def _update(identity, fields, *, activity=False, snapshot=None, approved=None, renewal=None):
    with registry.edit() as scopes:
        if approved and not approved():
            return False
        record = scopes.get(registry.key(identity))
        if record is None or any(record.get(field) != value for field, value in identity.items()):
            return
        request = record.get('profile_timer')
        if renewal and isinstance(request, dict) and request.get('target') == renewal[0]:
            request.update(armed=True, approval=renewal[1])
        if activity and (record.get('last_activity_at') or 0) > fields.get('last_activity_at', 0):
            return
        if snapshot is not None:
            if fields.get('reason') == 'project_confirmation_required':
                try:
                    registry.project_identity(Path(record['root']), state=Path(record['state']))
                except registry.ProjectChanged:
                    pass
                else:
                    return False
            if fields.get('root_misses') and not _missing_project(record):
                # The project returned while this tick waited for registry.lock.
                return False
            # A directory or the journal can change while waiting for registry.lock.
            try:
                _check_tick_location(snapshot)
            except (_TickLocationChanged, OSError, registry.EnrollmentUnavailable):
                return False
            # Only the timer that inspected the queue can replace its decision.
            # Leave timer_busy in this pass's report, even when timestamps tie.
            if fields.get('reason') == 'timer_busy':
                return
            fields = fields.copy()
            # A fast child can already have deferred this launch before the
            # parent reports it. Keep the newer observation and its deadline.
            if (record.get('last_check_at') != snapshot.get('last_check_at')
                    and (record.get('last_check_at') or 0) > (fields.get('last_check_at') or 0)):
                fields = {k: v for k, v in fields.items() if k == 'last_started_at'}
            if record.get('last_activity_at') != snapshot.get('last_activity_at'):
                fields.pop('last_activity_at', None)
                fields.pop('last_message_seq', None)
            if record.get('last_worker_result_at') != snapshot.get('last_worker_result_at'):
                fields.pop('retry_at', None)
                fields.pop('consecutive_failures', None)
        record.update(fields)


@_checking_directory()
def _canonical_path(value):
    path = Path(value)
    if not path.is_absolute() or not _unchanged_path(path) or not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError('Registered Learning path changed')
    return path


class _TickLocationChanged(ValueError):
    """The selected profile or project directory has been replaced."""


class _TickJournalChanged(_TickLocationChanged):
    """Only the main profile database changed within the original directories."""


def _tick_record(record, selected):
    # Pass a local copy to the lock and subsequent policy reloads. The
    # durable registration keeps its path key.
    if '_profile_directories' in selected:
        return {**record, '_profile_directories': selected['_profile_directories'],
                '_profile_journal': selected.get('_profile_journal')}
    return record


def _check_tick_location(record, scope=None):
    """Keep the original directories even if this tick switches into or out of recovery."""
    if '_profile_directories' not in record:
        return
    if scope is None:
        from scripts.learning_profile import profile_context

        scope = profile_context(record['root'], record['profile'])
    if (not scope or str(scope['root']) != record['root'] or str(scope['state']) != record['state']
            or record['_profile_directories'] != scope.get('_profile_directories')):
        raise _TickLocationChanged('Hermes directories changed during the Learning tick')
    if record.get('_profile_journal') != scope.get('_profile_journal'):
        raise _TickJournalChanged('Hermes journal changed during the Learning tick')


def _current(record, *, clock_only=False, local_worker=False, for_recovery=False):
    root = _canonical_path(record['root'])
    if 'registered_at' in record:
        registry.project_identity(root, state=Path(record['state']))
    profile = _canonical_path(record['profile']) if record['profile'] else None
    if local_worker:
        config = _approved_automation(root, profile, clock_only=True)
        if not config:
            return None
    else:
        # A full scheduler lookup can select recovery. Foreground-only
        # lookups do not make a publication decision.
        for_recovery = for_recovery or not clock_only
        config = _load(root, profile, clock_only=clock_only, for_recovery=for_recovery)
        if not policy(config):
            if for_recovery:
                _check_tick_location(record)
            return None
    identity = registry.scope(config)
    if (identity is None or str(registry.scope_path(config['state']).absolute()) != identity['state']
            or any(record.get(field) != value for field, value in identity.items())):
        raise ValueError('Registered Learning scope changed')
    _check_tick_location(record, config)
    return config


def _revoked_revisions(state, db, config):
    """Leave a still-approved swap for the worker that verifies its catalog."""
    from scripts.learning_worker import _revision_receipt, pending_revision_publications

    pending = pending_revision_publications(state, db)
    if not _publication_enabled(config):
        return pending
    revoked = []
    for row in pending:
        _, name, _, attempt = row
        settings = config['skills'].get(name)
        if (settings is None or settings.get('auto_apply') is False
                or not config['automation'].get('improve')
                or _revision_receipt(attempt, 'report.json').get('policy_hash') != config['fingerprint']):
            revoked.append(row)
    return revoked


def _pending_candidate(scope):
    from scripts.learning import staged_candidates
    from scripts.learning_scheduler_creation import pending_creations

    return pending_creations(scope) or any(
        item['status'] in {'applying', 'rolling_back'}
        and any((item.get('lesson') or {}).get(flag) for flag in ('task_evidence', 'home_inference'))
        for item in staged_candidates(scope['state'], limit=None)
    )


def _recovery_scope(record, *, config=None, dry_run=False):
    """Find an unfinished publication only in the exact registered journal."""
    from scripts.learning import learning_state
    from scripts.learning_experience_publish import pending_recovery

    state = Path(record['state'])
    revisions = state / 'revisions'
    if _publication_enabled(config) and not revisions.is_dir() and not (state / 'linked-pending.json').is_file():
        return None
    if config is None:
        # A loop can hide the enrollment marker before the journal check.
        # Keep a missing directory on the normal disabled-policy path.
        try:
            _canonical_path(record['state'])
        except (FileNotFoundError, NotADirectoryError):
            return None
    elif not state.is_dir():
        return None
    root = _canonical_path(record['root'])
    profile = _canonical_path(record['profile']) if record['profile'] else None
    if (learning_state(root, profile) != state
            or bool(profile) != (record['journal_kind'] == 'hermes')
            or (record['journal_kind'] == 'home' and root != Path.home().resolve())):
        raise ValueError('Learning recovery requires its registered journal')
    scope = {'root': root, 'state': state}
    if profile is None:
        registry.project_identity(root, state=state)
    else:
        from scripts.learning_profile import profile_context

        scope = profile_context(root, profile)
        if not scope and record.get('_profile_journal'):
            raise _TickJournalChanged('Hermes journal unavailable during local recovery')
        if not scope or scope['root'] != root or scope['state'] != state:
            raise ValueError('Unsafe Hermes profile for publication recovery')
        _check_tick_location(record, scope)
    marker = state / 'linked-pending.json'
    if (not marker.exists() and not marker.is_symlink() and not (state / 'candidates').is_dir()
            and not revisions.is_dir() and not revisions.is_symlink()):
        return None
    journal = _journal(state)
    if revisions.is_dir() or revisions.is_symlink():
        # A real recovery needs committed WAL frames even before a checkpoint.
        # Only dry-run promises not to touch SQLite shared-memory read marks.
        reader = (_snapshot(journal, config=scope) if dry_run else
                  _existing_journal(journal, scope, read_only=True))
        with reader as db:
            if _revoked_revisions(state, db, config):
                return scope
    if _publication_enabled(config):
        from scripts.learning_linked_publication import withdrawn_patch

        if profile is None and marker.is_file():
            try:
                return scope if withdrawn_patch(config) else None
            except (OSError, KeyError, TypeError, ValueError):
                # Diagnose the malformed intent under the worker lock. Do not
                # let one unreadable marker stop checks of other journals.
                return scope
        return None
    if marker.is_symlink() or (profile is None and pending_recovery(scope)) or _pending_candidate(scope):
        return scope
    return None


def _publication_enabled(config):
    # Scheduling can remain enabled after automatic publication is revoked,
    # including when the required comparison is no longer allowed.
    return bool(config and (config.get('automation') or {}).get('auto_apply')
                and config.get('learning_permissions', {}).get('publication', True))


class _PublicationRestored(Exception):
    """A lock wait outlasted the decision to undo an interrupted publication."""


class _PartialRollback(Exception):
    """Report a committed restoration and keep waiting for the remaining items."""


def _check_recovery_policy(record, expected):
    """Check grants and the selected journal without scanning skill trees under a writer lock."""
    try:
        _check_tick_location(record)
        current = _current(record, clock_only=True, for_recovery=True)
    except _TickLocationChanged as error:
        # A changed selection is not an ambiguous match for a candidate.
        # Let the timer check whether it can wait for the original journal.
        raise registry.InspectionStopped from error
    if _publication_enabled(current):
        # A specific revision may be barred while other publications are
        # approved. A changed policy needs a fresh per-skill decision.
        fields = ('fingerprint', 'automation_inputs', 'linked_publication_approval')
        if not _publication_enabled(expected) or any(current.get(k) != expected.get(k) for k in fields):
            raise _PublicationRestored
    elif _publication_enabled(expected):
        raise registry.EnrollmentUnavailable


def _recover_task_publication(record, scope, db, item):
    from scripts.learning_profile import _lock_recovery_enrollment
    from scripts.learning_task_review import recover_revoked_item

    # Acquire enrollment only after obtaining the target slot and SQLite
    # writer. Commit this item's receipt before trying the next target.
    with ExitStack() as locks, db:
        def claim():
            db.execute('BEGIN IMMEDIATE')
            _lock_recovery_enrollment(scope['root'], locks)
            _check_recovery_policy(record, None)
            current = db.execute("SELECT i.* FROM learning_batch_items i JOIN learning_batches b ON i.batch_id=b.id "
                                 "WHERE i.id=? AND b.status='running'", (item['id'],)).fetchone()
            if current != item:
                raise registry.InspectionStopped

        return recover_revoked_item(scope, db, item, before_rollback=claim)


def _recover_revoked_publication(record, *, dry_run, config=None):
    from scripts import learning_promotion
    from scripts.learning import private_worker_file
    from scripts.learning_experience_publish import pending_recovery, recover_interrupted
    from scripts.learning_profile import _lock_recovery_enrollment, _unfinished_task_items
    from scripts.learning_scheduler_creation import recover_creations
    from scripts.learning_worker import recover_revoked_revision

    scope = _recovery_scope(record, config=config, dry_run=dry_run)
    if scope is None:
        return None if config is not None else {'reason': 'policy_unavailable_or_disabled'}
    state = scope['state']
    marker = state / 'linked-pending.json'
    if marker.is_symlink() or (record['profile'] is not None and marker.exists()):
        return {'reason': 'publication_recovery_blocked'}
    worker = state / 'worker.lock'
    _check_tick_location(record)
    if dry_run:
        if _held(worker):
            return {'reason': 'worker_busy'}
        current = _current(record)
        if _recovery_scope(record, config=current, dry_run=True) != scope:
            return {'reason': 'policy_restored' if _publication_enabled(current) else 'policy_unavailable_or_disabled'}
        return {'reason': 'would_check_publication_recovery'}
    with private_worker_file(worker) as lock, ExitStack() as checks:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'reason': 'worker_busy'}
        if not os.path.samestat(worker.lstat(), os.fstat(lock.fileno())):
            raise ValueError('Learning worker lock changed before recovery')
        current = _current(record)
        enabled = _publication_enabled(current)
        if _recovery_scope(record, config=current) != scope:
            return {'reason': 'policy_restored' if enabled else 'publication_recovery_blocked'}
        journal = _journal(state)
        linked_pending = marker.is_file()

        def recheck():
            _check_recovery_policy(record, current)

        checks.enter_context(learning_promotion.checking_rollback(recheck))
        restored = []
        results = set()
        try:
            recheck()
            if not enabled and record['profile'] is None:
                recover_interrupted(scope, approved=False, recovered=restored)
            with _existing_journal(journal, scope) as db, db:
                _check_tick_location(record)
                # The approval can change while opening the journal.
                current = _current(record)
                if _publication_enabled(current) != enabled:
                    if restored:
                        raise _PartialRollback
                    return {'reason': 'publication_recovery_blocked' if enabled else 'policy_restored'}
                db.row_factory = sqlite3.Row
                deferred_link = None
                limited = set()
                if enabled and linked_pending:
                    # A single skill may lose its grant while other publications
                    # remain approved. Only reconcile its own linked exchange.
                    from scripts.learning_linked_publication import recover_pending, withdrawn_patch
                    from scripts.learning_worker import _revision_receipt

                    target = _revision_receipt(state, marker.name)['record']
                    patch_name = withdrawn_patch(current)
                    row = next((r for r in _revoked_revisions(state, db, current)
                                if r[3].relative_to(state).as_posix() == target), None)
                    if patch_name or row:
                        restored.extend(recover_pending(current))
                        if marker.exists():
                            deferred_link = state / target
                            limited.add(patch_name or row[1])
                            results.add('needs_review')
                if not enabled and all(_table(db, table) for table in (
                        'learning_batches', 'learning_batch_items', 'learning_lessons')):
                    for item in _unfinished_task_items(db):
                        results.add(_recover_task_publication(record, scope, db, item))
                for revision in _revoked_revisions(state, db, current):
                    if revision[3] == deferred_link:
                        outcome = 'needs_review'
                    else:
                        with ExitStack() as locks, db:
                            db.execute('BEGIN IMMEDIATE')
                            _lock_recovery_enrollment(scope['root'], locks)
                            recheck()
                            outcome = recover_revoked_revision(scope, db, revision)
                    if outcome == 'needs_review':
                        limited.add(revision[1])
                    results.add(outcome)
            if not enabled:
                recover_creations(scope, journal, require_withdrawal=recheck, results=results)
        except (_PublicationRestored, registry.EnrollmentUnavailable) as error:
            if restored or 'rolled_back' in results:
                _check_tick_location(record)
                raise _PartialRollback from error
            if isinstance(error, _PublicationRestored):
                return {'reason': 'policy_restored'}
            raise
        except (OSError, KeyError, TypeError, ValueError, RuntimeError):
            return {'reason': 'publication_recovery_blocked'}
        if not enabled and record['profile'] is None and pending_recovery(scope):
            return {'reason': 'publication_recovery_blocked'}
        if 'needs_review' in results:
            # Keep affected names private to the in-process permission check.
            if enabled and (config is None or (marker.exists() and not deferred_link) or not limited):
                return {'reason': 'publication_recovery_blocked'}
            return {'reason': 'publication_recovery_blocked', 'individual_review': True,
                    **({'restricted_revisions': tuple(limited)} if enabled else {})}
        if restored or 'rolled_back' in results:
            return {'reason': 'publication_rolled_back'}
        if 'busy' in results:
            return {'reason': 'worker_busy'}
        if 'cleared' in results or (linked_pending and not marker.exists()):
            return {'reason': 'publication_recovery_cleared'}
        return {'reason': 'publication_recovery_blocked', 'individual_review': True}


@contextmanager
def _snapshot(path, *, read_only=False, approved=None, config=None):
    """Use immutable input even if SQLite switches to WAL during a preview."""

    def signature(candidate):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def state():
        return tuple(signature(path.with_name(path.name + suffix)) for suffix in ('', '-wal', '-journal'))

    before = state()
    if before[1] and before[1][1] > 32:
        # Immutable readers can miss committed frames. Ordinary read-only
        # connections can change SHM, even if the file started in rollback mode.
        raise WalSnapshotUnavailable
    if before[2] and before[2][1]:
        # A writer may have spilled uncommitted pages to the main database.
        raise JournalSnapshotUnavailable

    def check():
        after = state()
        if before != after:
            if before[1] or after[1]:
                raise WalSnapshotUnavailable
            raise JournalSnapshotUnavailable

    with _existing_journal(path, config, immutable=True) as source:
        source.execute('PRAGMA trusted_schema=OFF')
        check()
        if read_only:
            try:
                yield source
            finally:
                check()
            return
        with closing(sqlite3.connect(':memory:')) as db:
            if approved is not None and not approved():
                yield None
                return
            try:
                source.backup(db)
            finally:
                check()
            db.row_factory = sqlite3.Row
            yield db


def _timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc) if value is not None else None


def _activity_time(db, record, seq, now):
    last_activity = record.get('last_activity_at') if record.get('last_message_seq') == seq else None
    if _table(db, 'scheduler_activity'):
        row = db.execute('SELECT message_seq,observed_at FROM scheduler_activity WHERE id=1').fetchone()
        if row and row[0] == seq:
            # A profile completion can advance only the registry clock if
            # SQLite is busy. The durable sequence can itself be ahead of the
            # registry after an interruption. Neither clock may move backwards.
            last_activity = max(record.get('last_activity_at') or 0, row[1])
    return min(last_activity, now) if last_activity is not None else now


def _idle_activity(db, config, record, now):
    # Pin a single read snapshot. The first backfill can create its marker
    # and append rows between the legacy schema check and the sequence read.
    db.execute('SAVEPOINT scheduler_idle')
    try:
        seq = _message_seq(db)
        last_activity = _activity_time(db, record, seq, now)
    finally:
        db.execute('RELEASE scheduler_idle')
    idle_until = last_activity + 60 * policy(config)['idle_minutes']
    return seq, last_activity, idle_until


def _login_retry_at(db, config):
    """Return the latest durable deadline for a still-pending scheduled login check."""
    if (not (policy(config) or {}).get('retry_transient_errors')
            or not _table(db, 'learning_batch_items') or not _table(db, 'learning_batches')):
        return 0
    pending = db.execute(
        "SELECT i.result FROM learning_batches b JOIN learning_batch_items i ON i.batch_id=b.id "
        "WHERE b.status='running' AND b.manual_topic IS NULL AND i.operation='reflect' "
        "AND i.status='pending' AND i.result IS NOT NULL")
    results = (json.loads(row[0]) for row in pending)
    return max((item.get('retry_at', 0) for item in results if item.get('status') == 'authorization_required'),
               default=0)


def _foreground_wait(config, now, active=None):
    held = active() if active is not None else priority.foreground()
    if priority.UNAVAILABLE in held:
        return {'reason': 'foreground_unavailable', 'next_due_at': now + WATCH_INTERVAL_SECONDS}
    if priority.conflicts(priority.resources(config), held):
        return {'reason': 'foreground_active', 'next_due_at': now + WATCH_INTERVAL_SECONDS}
    return {}


def _wake_policy(config, record, *, local_worker=False):
    """Return only the current enrollment for this exact worker and scope."""
    try:
        fresh = _current(record, clock_only=True, local_worker=local_worker) if record else None
    except (OSError, ValueError, registry.EnrollmentUnavailable):
        return None
    if (fresh is None or config is None or not priority.same_enrollment(fresh, config)
            or fresh.get('_profile_directories') != config.get('_profile_directories')
            or ('_profile_journal' in config and fresh.get('_profile_journal') != config['_profile_journal'])):
        return None
    if '_profile_worker_lock' in config:
        from scripts.learning_profile import worker_lock_matches
        if not worker_lock_matches(config):
            return None
    return fresh


def _wake_approved(config, record):
    """A missing prompt hint is not permission to start a stale worker."""
    return _wake_policy(config, record) is not None


def worker_policy(config, *, scheduled):
    """Read the automation policy for one admission check, without a skill inventory."""
    if config.get('task_profile') is not None or config.get('automation') is None:
        return None
    return _wake_policy(config, registry.scope(config), local_worker=not scheduled and not policy(config))


def _profile_launch_approved(config, *, scheduled):
    """Keep the caller's literal paths. Resolving a stale scope can select a different profile."""
    from scripts.learning_profile import (
        profile_context, profile_policy, same_profile, saved_profile_scope, withdrawal_current, worker_purpose,
    )

    if worker_purpose(config) == 'revoked':
        return not scheduled and withdrawal_current(config)
    scope = saved_profile_scope(config)
    root, profile = scope['root'], scope['task_profile']
    try:
        with registry.checking_enrollment():
            fresh = profile_policy(scope, clock_only=True)
            return bool(fresh and not fresh.get('automation_needs_approval')
                        and fresh['fingerprint'] == config['fingerprint']
                        and (policy(fresh) or (not scheduled and not policy(config)))
                        and same_profile(config, profile_context(root, profile)))
    except (OSError, ValueError, registry.EnrollmentUnavailable):
        return False


def launch_approved(config, *, scheduled):
    """Recheck after acquiring the worker lock, including timerless wakes."""
    if config.get('task_profile') is not None:
        return _profile_launch_approved(config, scheduled=scheduled)
    if not scheduled and config.get('automation') is None:
        # A recovery-only scope has no policy. Legacy enrolled skills do,
        # even though they have no automation section.
        if 'fingerprint' not in config:
            return True
        from scripts.learning import config_for
        try:
            fresh = config_for(config['root'], trusted_internal=True, _clock_only=True)
            return bool(fresh and fresh['state'] == config['state']
                        and not fresh.get('automation_needs_approval')
                        and fresh['fingerprint'] == config['fingerprint'])
        except (OSError, ValueError, registry.EnrollmentUnavailable):
            return False
    return worker_policy(config, scheduled=scheduled) is not None


def worker_reader(config, db, *, background):
    """Recheck approval between automatic queue queries, even without a timer."""
    if not background:
        return db
    return registry.WorkerInspection(db, lambda: launch_approved(config, scheduled=False))


def _inspection(db, config, record):
    identity = record or registry.scope(config)
    return registry.Inspection(db, lambda: _wake_approved(config, identity))


def _wake_times(db, config, record, now):
    """Recheck between the idle snapshot, retry scan and queue inspection."""
    db.check()
    seq, activity, idle_until = _idle_activity(db, config, record, now)
    db.check()
    retry_at = max(record.get('retry_at') or 0, _login_retry_at(db, config))
    db.check()
    return seq, activity, idle_until, retry_at


def defer_worker(config):
    """Recheck quiet time in the scheduled child before any work or dispatch."""
    identity = registry.scope(config)
    record = registry.read().get(registry.key(identity)) if identity else None
    if not record or record['state'] != identity['state']:
        raise ValueError('Scheduled Learning registration changed')
    if not _wake_approved(config, record):
        return True
    try:
        path = _journal(Path(config['state']))
        with _existing_journal(path, config, read_only=True) as db:
            now = time.time()
            seq, activity, idle_until, retry_at = _wake_times(_inspection(db, config, record), config, record, now)
    except registry.InspectionStopped:
        return True
    except FileNotFoundError:
        if config.get('_profile_journal'):
            return True
        raise
    if not _worker_current(config):
        return True
    deadline = max(idle_until, retry_at)
    wait = (_foreground_wait(config, now) if now >= deadline else
            {'reason': 'retry_wait' if retry_at > now else 'idle_wait', 'next_due_at': deadline})
    if not wait:
        # A withdrawal during the scan can itself make the route look idle.
        return not _wake_approved(config, record)
    _update(identity, {
        **wait,
        'last_check_at': now, 'last_message_seq': seq, 'last_activity_at': activity,
    }, snapshot=record, approved=lambda: _worker_current(config))
    return True


def _worker_current(config):
    """Only a dispatched profile child has a directory and worker lock to recheck."""
    if '_profile_worker_lock' not in config:
        return True
    from scripts.learning_profile import worker_current
    return worker_current(config)


def _registered_scope(config, *, records=None):
    if not policy(config) or (identity := registry.scope(config)) is None:
        return None
    try:
        record = (registry.read() if records is None else records).get(registry.key(identity), {})
    except (OSError, ValueError):
        return None
    if record.get('state') != identity['state']:
        return None
    return record


def service_queue_allowed(config):
    settings = policy(config)
    return (not settings or settings['retry_transient_errors']
            or (_registered_scope(config) or {}).get('last_worker_result') != 'service_unavailable')


def preflight_deferred(db, config, *, routed=False):
    """Recheck native wakes too. A deferral never increments the retry count."""
    settings = policy(config)
    if not settings:
        return False
    # A native completion can wake a worker before arm() registers the
    # destination. The other enrolled scopes already supply live evidence.
    try:
        records = registry.read()
        record = _registered_scope(config, records=records) or {}
        identity = record or registry.scope(config)
        now = time.time()
        # A routed wake owns an exact intake. If the timer cannot drain it,
        # keep this worker and wait at dispatch instead of losing the wake.
        can_resume = not routed or (record and settings['drain_queue'])
        if not _worker_current(config):
            return True
        if can_resume and (wait := _foreground_wait(
                config, now, lambda: priority.foreground(records=records))):
            if record:
                _update(registry.scope(config), {**wait, 'last_check_at': now}, snapshot=record,
                        approved=lambda: _worker_current(config))
            return True
        # A registered scope can disappear from the live set on withdrawal.
        # Check the wake itself before reading retry state or starting work,
        # including routed transfers that cannot yield to the timer.
        if not _wake_approved(config, identity):
            return True
    except (OSError, ValueError):
        # A malformed or unreadable registry gives no assurance of capacity.
        return True
    if not settings['retry_transient_errors']:
        return False
    db = _inspection(db, config, record)
    try:
        login_retry = _login_retry_at(db, config)
        db.check()
        # A missing login on an early task alone does not delay a native completion.
        if not login_retry and record.get('last_worker_result') != 'service_unavailable':
            return False
        now = time.time()
        deadline = max(login_retry, record.get('retry_at') or 0, _idle_activity(db, config, record, now)[2])
        db.check()
        return now < deadline
    except registry.InspectionStopped:
        return True


def _inspect(db, config, record, now, *, check_linked=True, dry_run=False):
    from scripts.learning_batch import _utc
    from scripts.learning_activity import PREFIX
    from scripts.learning_home import pending_home_delivery

    db = _inspection(db, config, record)
    seq, last_activity, idle_until, retry_at = _wake_times(db, config, record, now)
    current = _timestamp(now)
    oldest = None
    if _table(db, 'after_turn_queue'):
        oldest = db.execute(
            "SELECT MIN(created_at) FROM after_turn_queue WHERE status!='done' AND (? OR instr(witness,?)=1)",
            (not config.get('task_profile'), PREFIX),
        ).fetchone()[0]
    deadlines = []
    automation = config['automation']
    budget_resume = _dispatch_budget_at(db, current)
    if budget_resume is not None:
        deadlines.append(budget_resume.timestamp())
    elif automation.get('create') or automation.get('improve'):
        schedule = (db.execute('SELECT next_due_at,last_started_at FROM learning_automation_schedule WHERE id=1').fetchone()
                    if _table(db, 'learning_automation_schedule') else None)
        if schedule and schedule[1]:
            deadlines.append((_utc(schedule[1]) + timedelta(days=automation.get('interval_days', 7))).timestamp())
        else:
            deadlines.append(_utc(schedule[0]).timestamp() if schedule and schedule[0] else now)
    if not config.get('task_profile') and automation.get('periodic_review'):
        deadline = (db.execute('SELECT next_due_at FROM periodic_review_schedule WHERE id=1').fetchone()
                    if _table(db, 'periodic_review_schedule') else None)
        deadlines.append(_utc(deadline[0]).timestamp() if deadline and deadline[0] else now)
    include_queue = (record.get('last_worker_result') != 'service_unavailable'
                     or policy(config)['retry_transient_errors'])
    db.check()
    pending = ready(db, config, now=current, include_queue=include_queue) or (
        check_linked and (Path(config['state']) / 'linked-pending.json').is_file())
    home_only = not pending and include_queue and pending_home_delivery(db, config, dry_run=dry_run)
    pending = pending or home_only
    if pending:
        deadlines.append(now)
    elif budget_resume is None and oldest and include_queue and policy(config)['drain_queue']:
        from scripts.learning_after_turn import budget_resume_at

        budget_resume = budget_resume_at(db, now=current)
        if budget_resume is not None:
            deadlines.append(budget_resume.timestamp())
    db.check()
    next_due = min(deadlines) if deadlines else None
    if next_due is not None:
        next_due = max(next_due, idle_until, retry_at)
    return {
        '_home_delivery': home_only,
        'last_message_seq': seq,
        'last_activity_at': last_activity,
        'oldest_task_age_seconds': max(0, int((current - _utc(oldest)).total_seconds())) if oldest else None,
        'next_due_at': next_due,
        'reason': ('retry_wait' if retry_at > now else
                   'idle_wait' if now < idle_until else 'ready' if pending else
                   'budget_wait' if budget_resume is not None else 'not_due'),
    }


def _held(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        # Older manual workers create this file with the user's umask inside
        # the private journal directory. Match the regular worker's check.
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Learning scheduler lock is unsafe')
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def _inspection_failure(record, now, error):
    # Keep prior deadlines and failure counts when a directory is invalid.
    if isinstance(error, (_DirectoryLoop, _InvalidParent)):
        return {'reason': 'scope_or_journal_invalid'}
    return _retry(record, now, 'temporarily_unavailable')


def _retry(record, now, reason):
    count = min((record.get('consecutive_failures') or 0) + 1, len(RETRY_DELAYS))
    return {'consecutive_failures': count, 'retry_at': now + RETRY_DELAYS[count - 1], 'reason': reason}


def _demand(**options):
    readings = learning_capacity_signals.Signals()
    return priority.foreground(signals=readings, **options), readings


def _recheck_after(waited, reason, now):
    if reason == 'foreground_active':
        # All projects in this tick share one retry, even after a restart.
        # A minute advances 18 positions modulo 59, visiting every second
        # between login ticks. Counting minutes separately also keeps a
        # 59s idle timer sleep from repeating the same delay indefinitely.
        stamp = int(now)
        return 1 + (17 * stamp + stamp // WATCH_INTERVAL_SECONDS) % (WATCH_INTERVAL_SECONDS - 1)
    return WATCH_INTERVAL_SECONDS / (2 + min(4, waited / WATCH_INTERVAL_SECONDS))


def _admit(report, config, record, now, occupied, active):
    if report['reason'] != 'ready':
        return False
    _check_tick_location(record)
    held, readings = active() if active else _demand(selections={registry.key(record): record})
    since = min(now, record.get('capacity_wait_at') or now)
    waited = now - since
    routes = priority.resources(config)
    reason = _foreground_wait(config, now, lambda: held).get('reason')
    delay = _recheck_after(waited, reason, now)
    if reason is None:
        advice = readings.advice(routes, waited_ms=int(waited * 1000))
        report.update(provider_limit=advice.limit, capacity_basis=advice.basis)
        if advice.delay_ms:
            reason = advice.basis
            delay = advice.delay_ms / 1000
        elif not learning_capacity.available(routes, occupied, advice.limit):
            reason = 'tick_capacity'
    if not _wake_approved(config, record):
        report['reason'] = 'policy_unavailable_or_disabled'
        return False
    if reason is None:
        return True
    report.update(reason=reason, capacity_wait_at=since, next_due_at=now + delay)
    return False


def _run_scope(record, config, path, *, occupied=(), now, active=None):
    from scripts.learning import wake

    review = None
    recovery = _recover_revoked_publication(record, dry_run=False, config=config)
    if recovery is not None:
        if not recovery.get('individual_review'):
            return recovery
        # A manual adoption or external edit must not starve other work.
        # Re-read both permissions after releasing the recovery lock.
        limited = recovery.pop('restricted_revisions', ())
        config = _current(record)
        if not config:
            return recovery
        if _publication_enabled(config):
            # Allow other work only while each unresolved local revision
            # remains excluded or explicitly barred from publication.
            if not limited or any(name in config['skills'] and config['skills'][name].get('auto_apply') is not False
                                  for name in limited):
                return recovery
        review = recovery['reason']
    try:
        if not config.get('task_profile'):
            from scripts import learning_codex_continuity

            learning_codex_continuity.poll(config, path, now)
        with _existing_journal(path, config) as db, db:
            db.row_factory = sqlite3.Row
            if not config.get('task_profile') and priority.enabled(config):
                from scripts import learning_codex_terminal

                learning_codex_terminal.ended(_inspection(db, config, record), config, retire=True)
            report = _inspect(db, config, record, now, check_linked=not review)
    except registry.InspectionStopped:
        # Roll back any schedule writes before reporting to either timer.
        return {'reason': 'policy_unavailable_or_disabled'}
    report['publication_recovery'] = review
    home_only = report.pop('_home_delivery', False)
    if not _admit(report, config, record, now, occupied, active):
        return report
    if wake(config, scheduler=True, **({'home_delivery': True} if home_only else {})) is None:
        report['reason'] = 'worker_busy' if _wake_approved(config, record) else 'policy_unavailable_or_disabled'
    else:
        report.update(reason='started', last_started_at=now)
    return report


def _tick_scope(record, config, path, *, dry_run, occupied, now, active=None):
    from scripts.learning import private_worker_file

    state = path.parent
    # Computing the resource set can outlive the profile location checked by
    # the tick. A preview also opens the lock if it exists.
    if record['profile']:
        if config is not None and not _wake_approved(config, record):
            return {'reason': 'policy_unavailable_or_disabled'}
        if config is None and _recovery_scope(record, dry_run=dry_run) is None:
            return {'reason': 'policy_unavailable_or_disabled'}
        _check_tick_location(record)
    if dry_run:
        if _held(state / 'timer.lock'):
            return {'reason': 'timer_busy'}
        config = _current(record)
        recovery = _recover_revoked_publication(record, dry_run=True, config=config)
        if recovery is not None:
            return recovery
        with _snapshot(path, approved=lambda: _wake_approved(config, record), config=config) as db:
            if db is None:
                return {'reason': 'policy_unavailable_or_disabled'}
            report = _inspect(db, config, record, now, dry_run=True)
            admitted = _admit(report, config, record, now, occupied, active)
            if admitted or report['reason'] == 'tick_capacity':
                if _held(state / 'worker.lock'):
                    report['reason'] = 'worker_busy'
                elif admitted:
                    report['reason'] = 'would_start' if _wake_approved(config, record) else 'policy_unavailable_or_disabled'
        return report
    with private_worker_file(state / 'timer.lock') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'reason': 'timer_busy'}
        if record['profile'] and not os.path.samestat((state / 'timer.lock').lstat(), os.fstat(lock.fileno())):
            return {'reason': 'scope_or_journal_invalid'}
        current = _current(record)
        if current is None:
            return _recover_revoked_publication(record, dry_run=False)
        if config and current.get('_profile_directories') != config.get('_profile_directories'):
            return {'reason': 'scope_or_journal_invalid'}
        return _run_scope(record, current, path, occupied=occupied, now=now, active=active)


def _mechanism():
    return 'launchagent' if _launchagent_active() else 'idle-timer'


def _public(record):
    fields = ('root', 'journal_kind', 'profile', 'reason', 'publication_recovery', 'last_message_seq', 'oldest_task_age_seconds',
              'last_worker_result', 'last_check_at', 'last_started_at', 'last_completed_at',
              'last_activity_at', 'next_due_at', 'retry_at')
    result = {field: record.get(field) for field in fields}
    if record.get('root_probe_at'):
        result['next_due_at'] = record['root_probe_at']
    phase = record.get('dispatch_state')
    if phase in (*_RESUME, 'resumed', 'stopped'):
        result['dispatch_state'] = phase
        if phase in _RESUME:
            result['dispatch_resume_when'] = _RESUME[phase]
        elif type(record.get('dispatch_wait_ms')) is int and record['dispatch_wait_ms'] >= 0:
            result['dispatch_wait_ms'] = record['dispatch_wait_ms']
    if isinstance(result['reason'], str) and result['reason'] in _RESUME:
        result['resume_when'] = _RESUME[result['reason']]
    if record.get('capacity_basis') in ('unmeasured', 'healthy_overlap', 'recovering', 'foreground_slowdown',
                                        'provider_throttled', 'provider_failure') and record.get('provider_limit') in (1, 2):
        result.update(capacity_basis=record['capacity_basis'], provider_limit=record['provider_limit'])
    for field in result:
        if field.endswith('_at') and result[field] is not None:
            result[field] = _timestamp(result[field]).isoformat()
    return result


def recheck_delay(report):
    """Choose the next pass without shortening any scope's deadline."""
    now = time.time()
    delay = WATCH_INTERVAL_SECONDS
    for row in report.get('scopes', ()):
        if row.get('reason') in _RESUME and row.get('next_due_at'):
            due = datetime.fromisoformat(row['next_due_at']).timestamp()
            remaining = max(1, due - now)
            # The login job has just one follow-up. An earlier slot check
            # can run then too, but cannot keep displacing the shared retry.
            if report.get('mechanism') == 'launchagent' and row['reason'] == 'foreground_active':
                return min(WATCH_INTERVAL_SECONDS, remaining)
            delay = min(delay, remaining)
    return delay


def _tick(records, *, dry_run, retry_only=False):
    reports = []
    now = time.time()
    # Inspect other journals only if there is due work. Reuse this hint for
    # the tick. Each child independently rechecks it before starting.
    snapshot = pending = None
    selections = {}
    waiting = []

    def active():
        nonlocal snapshot, pending
        # Reuse the expensive journal scan while the set of registry
        # reservations is unchanged between admissions in this tick.
        latest = registry.read()
        observed = {key: row['codex_pending'] for key, row in latest.items() if row.get('codex_pending')}
        if snapshot is None or observed != pending:
            # A running worker can outlive the absence of its project.
            # Count it before admitting other work, even before the next probe.
            while waiting:
                row = waiting.pop()
                if not _missing_project(row):
                    count_worker(row)
            snapshot = _demand(records=latest, dry_run=dry_run, selections=selections)
            pending = observed
        return snapshot

    occupied = []
    unavailable = set()

    # A worker inherits its lock before Popen returns. Its parent can die
    # before recording the start, so timestamps alone cannot bound capacity.
    def count_worker(record):
        try:
            state = Path(record['state'])
            if ((state / 'worker.lock').exists() and (holder := _current(record))
                    and _held(_journal(state).parent / 'worker.lock')):
                occupied.append(priority.resources(holder))
        except registry.EnrollmentUnavailable:
            unavailable.add(registry.key(record))
        except (OSError, ValueError):
            pass

    for record in records.values():
        if _waiting_for_project(record, now):
            waiting.append(record)
        else:
            count_worker(record)

    def order(row):
        # A first deferral wins. For equal launch histories, give a scope with
        # observed work a chance before a new, empty periodic scan. These are
        # hints only. The scope must still pass the live eligibility checks.
        observed = row.get('last_message_seq') or row.get('oldest_task_age_seconds') is not None
        return (min(now, row.get('capacity_wait_at') or now), row.get('last_started_at') or 0,
                not observed, row.get('registered_at', now), registry.key(row))

    for record in sorted(records.values(), key=order):
        if retry_only and (record.get('reason') not in tuple(_RESUME)
                           or not record.get('next_due_at') or record['next_due_at'] > now):
            continue
        if _waiting_for_project(record, now):
            reports.append(_public(record))
            continue
        key = registry.key(record)
        record = selections.get(key, record)
        identity = {field: record[field] for field in ('root', 'journal_kind', 'profile', 'state')}
        try:
            if key in unavailable:
                raise registry.EnrollmentUnavailable
            config = _current(record)
            selected = config if config is not None else _recovery_scope(record, dry_run=dry_run)
            if selected is None:
                update = {'reason': 'policy_unavailable_or_disabled'}
            else:
                record = _tick_record(record, selected)
                # Another ready scope can request timing after this one stops.
                if '_profile_directories' in record:
                    selections[key] = record
                path = _journal(Path(record['state']))
                routes = priority.resources(config) if config else {None}
                update = _tick_scope(record, config, path, dry_run=dry_run, now=now, active=active, occupied=occupied)
                if dry_run:
                    _check_tick_location(record)
        except _TickLocationChanged:
            snapshot = None
            reports.append(_public({**record, 'reason': 'scope_or_journal_invalid'}))
            continue
        except _PartialRollback:
            update = {'reason': 'publication_rolled_back'}
        except registry.ProjectChanged:
            update = {'reason': 'project_confirmation_required', 'root_probe_at': now + RETRY_DELAYS[-1]}
        except (registry.InspectionStopped, registry.EnrollmentUnavailable):
            update = {'reason': 'policy_unavailable_or_disabled'}
        except FileNotFoundError:
            if _missing_project(record):
                misses = min(record.get('root_misses', 0) + 1, len(RETRY_DELAYS))
                update = {'reason': 'project_missing' if misses == 1 else 'project_suspended',
                          'root_misses': misses, 'root_probe_at': now + RETRY_DELAYS[misses - 1]}
            else:
                update = {'reason': 'scope_or_journal_unavailable', 'retry_at': now + RETRY_DELAYS[0]}
        except WalSnapshotUnavailable:
            update = {'reason': 'live_wal_read_only_snapshot_unavailable'}
        except JournalSnapshotUnavailable:
            update = {'reason': 'live_journal_read_only_snapshot_unavailable'}
        except (OSError, sqlite3.OperationalError) as error:
            update = _inspection_failure(record, now, error)
        except (ValueError, sqlite3.DatabaseError):
            update = {'reason': 'scope_or_journal_invalid'}
        if record.get('root_probe_at') and 'root_probe_at' not in update:
            update.update(root_misses=0, root_probe_at=None)
        if update['reason'] in {'started', 'would_start'}:
            occupied.append(routes)
        for field in ('capacity_wait_at', 'capacity_basis', 'provider_limit'):
            update.setdefault(field, None)
        update['last_check_at'] = now
        if not dry_run:
            saved = _update(identity, update, snapshot=record)
            if saved is False:
                # Discard this selection's contribution to the shared scan.
                # A worker started before the lock wait still occupies capacity.
                snapshot = None
                if update['reason'] != 'started':
                    update = {'reason': 'scope_or_journal_invalid'}
        reports.append(_public({**record, **update}))
    return reports


def tick(*, dry_run=False, _fallback=False, _retry_only=False):
    """Check registered scopes against current local demand and measured capacity."""
    report = {'mechanism': 'idle-timer' if _fallback else _mechanism(), 'dry_run': dry_run, 'scopes': []}
    try:
        if not (records := registry.read()):
            return report
        if dry_run:
            report['scopes'] = _tick(records, dry_run=True)
        else:
            with registry.lock('tick.lock') as acquired:
                if acquired:
                    if _fallback or _retry_only:
                        from scripts.learning_agent_lifecycle import watch_allowed

                        if not watch_allowed():
                            return report
                    report['scopes'] = _tick(registry.read(), dry_run=False, retry_only=_retry_only)
                else:
                    report['reason'] = 'tick_busy'
    except (OSError, ValueError):
        report['reason'] = 'registry_unavailable_or_invalid'
    return report


def status(config):
    mechanism = _mechanism()
    identity = registry.scope(config) if config else None
    if identity is None:
        return {'mechanism': mechanism, 'registered': False, 'reason': 'policy_unavailable_or_disabled'}
    try:
        record = registry.read().get(registry.key(identity))
    except (OSError, ValueError):
        return {'mechanism': mechanism, 'registered': False, 'reason': 'registry_unavailable_or_invalid'}
    if record is None or record.get('state') != identity['state']:
        reason = 'not_registered' if policy(config) else 'policy_unavailable_or_disabled'
        result = {'mechanism': mechanism, 'registered': False, 'reason': reason}
        if identity['journal_kind'] == 'home' and reason == 'not_registered':
            result['recovery'] = 'Start a fresh turn in a trusted plugin with Home active, then check status again.'
        return result
    result = {**_public(record), 'mechanism': mechanism, 'registered': True}
    if 'dispatch_resume_when' in result:
        from scripts.learning_dispatch import current

        try:
            active = current() or _held(Path(config['state']) / 'worker.lock')
        except (OSError, ValueError):
            active = None
        if active is False:
            # A hard exit can prevent the worker from closing its wait receipt.
            result['dispatch_state'] = 'stopped'
            result.pop('dispatch_resume_when')
    if not policy(config) and result['reason'] not in {
            'publication_rolled_back', 'publication_recovery_blocked', 'publication_recovery_cleared'}:
        result['reason'] = 'policy_unavailable_or_disabled'
        result.pop('resume_when', None)
    return result


def _worker_reports(result):
    if not isinstance(result, dict):
        return
    yield result
    for field in ('learning', 'periodic_review', 'result'):
        yield from _worker_reports(result.get(field))
    if isinstance(result.get('items'), list):
        for item in result['items']:
            yield from _worker_reports(item)


def _successful_reflect(report):
    if report.get('status') not in ('done', 'awaiting_checks'):
        return False
    phase = (report.get('resources') or {}).get('phases', {}).get('reflection', {})
    return phase.get('runner_attempts', 0) > phase.get('failed_runs', 0) + phase.get('unknown_outcomes', 0)


def record_worker(config, result=None, *, failed=False, scheduled=True, recovery_only=False):
    """Record scheduled outcomes and model availability without provider text or task data."""
    from scripts.learning_retries import WAITING_STATUSES, transient, waiting_status

    identity = registry.scope(config) if config and _worker_current(config) else None
    if identity is None or (not scheduled and not policy(config)):
        return
    # Preflight spent no attempt. The registry reason can already describe
    # a different tick by the time the parent processes this receipt.
    if (not failed and isinstance(result, dict) and result.get('status') == 'not_due'
            and result.get('preflight_deferred') is True):
        return
    reports = list(_worker_reports(result))
    waiting = waiting_status({report.get('status') for report in reports})
    if recovery_only and waiting:
        return
    reflected = any(map(_successful_reflect, reports))
    if not scheduled and not waiting and not reflected:
        return
    now = time.time()
    try:
        record = registry.read().get(registry.key(identity))
        if record is None:
            return
        previous = record.get('last_worker_result')
        previously_waiting = previous if previous in WAITING_STATUSES else None
        if (not scheduled and waiting == previously_waiting
                and (waiting is None or not record.get('retry_at') or now < record['retry_at'])):
            # Earlier native completions must not slide an active deadline.
            # A failed retry after that deadline needs a fresh wait.
            return
        if waiting == 'authorization_required' or (scheduled and any(
                report.get('status') in ('authentication_required', 'unauthorized')
                or (report.get('status') not in ('preflight_error', 'reflection_preflight_error')
                    and AUTHORIZATION_ERROR.search(str(report.get('error', '') or report.get('reason', ''))))
                for report in reports)):
            update = {'last_worker_result': 'authorization_required', 'retry_at': now + RETRY_DELAYS[-1]}
        elif waiting == 'opencode_unavailable':
            # A missing local runner is not a provider outage. Leave other
            # clients eligible and let the next normal wake retry this item.
            update = {'last_worker_result': waiting, 'retry_at': None, 'consecutive_failures': 0}
        elif waiting == 'service_unavailable':
            update = {'last_worker_result': waiting}
            if (policy(config) or {}).get('retry_transient_errors'):
                update.update(_retry(record if previous == waiting else {}, now, waiting))
            else:
                update.update(retry_at=None, consecutive_failures=0)
        elif scheduled and (failed or any(transient(report) for report in reports)):
            update = {'last_worker_result': 'retryable_error'}
            if (policy(config) or {}).get('retry_transient_errors'):
                update.update(_retry(record, now, 'worker_retry'))
        elif scheduled and isinstance(result, dict) and result.get('status') in (
                'blocked', 'approval_required', 'approval_changed'):
            update = {'last_worker_result': 'blocked', 'retry_at': now + RETRY_DELAYS[-1]}
        elif previously_waiting and not reflected:
            # A scheduled worker can find the queue already drained. An empty
            # pass cannot confirm that the model profile is usable again.
            return
        else:
            update = {'last_worker_result': 'completed', 'last_completed_at': now,
                      'retry_at': None, 'consecutive_failures': 0}
        _update(identity, {**update, 'last_worker_result_at': now}, approved=lambda: _worker_current(config))
    except (OSError, ValueError):
        # Reporting must never change the worker's completion or rollback behavior.
        return
