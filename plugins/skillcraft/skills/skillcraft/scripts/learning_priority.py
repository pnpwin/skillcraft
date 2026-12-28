"""Short-lived provider demand derived from authorized local prompt receipts."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import time

from scripts import learning_scheduler_registry as registry
from scripts import learning_timing as clock, learning_timing_store as store
from scripts.harness import model_ref
from scripts.learning_journal_schema import enabled


# Guard against a missing Stop after a client crash. This is a maximum lifetime
# for a hint, not a budget, an idle setting or a responsiveness target.
MAX_OPEN_SECONDS = 6 * 60 * 60
UNAVAILABLE = object()


def resource(harness, model):
    """Match the timing journal's provider tag. Codex resolves it at thread/start."""
    try:
        route = model_ref(model, harness)
    except (AttributeError, TypeError, ValueError):
        return None
    return store._tag('provider', route.get('provider', route.get('providerID')))


def resources(config):
    """Possible routes at wake time, before the worker has selected its item."""
    policy = config.get('automation') or {}
    routes = set()
    # A per-skill optimizer or judge can use a different service from
    # Reflect. At wake time any enrolled item may be selected next.
    for section in (policy, policy.get('periodic_review') or {}, *config.get('skills', {}).values()):
        for harness, settings in (section.get('harnesses') or {}).items():
            for field in ('model', 'optimizer_model', 'judge_model'):
                if field in settings:
                    routes.add(resource(harness, settings[field]))
        override = section.get('optimizer')
        if isinstance(override, dict):
            routes.add(resource(override.get('harness'), override.get('model')))
    return routes or {None}


def conflicts(wanted, occupied):
    # A missing provider means we cannot establish independence.
    return bool(occupied) and (None in wanted or None in occupied or not wanted.isdisjoint(occupied))


def observe_route(payload, home):
    """Refine a still-open Hermes receipt without recapturing a message."""
    from scripts import learning, learning_scheduler as scheduler
    from scripts.learning_profile import profile_context

    if (home is None or set(payload) != {'event', 'harness', 'project', 'session', 'turn', 'provider'}
            or payload['event'] != 'request_route' or payload['harness'] != 'hermes'
            or not all(isinstance(payload[k], str) and payload[k] for k in ('project', 'session', 'turn'))):
        return False
    scope = profile_context(payload['project'], home)
    if scope is None or str(scope['root']) != payload['project']:
        return False
    config = learning.config_for(scope['root'], hermes_home=home, _clock_only=True)
    if (not config or config['root'] != scope['root'] or config['state'] != scope['state']
            or config.get('automation_needs_approval')
            or not enabled(config)):
        return False
    # A busy or old journal keeps the conservative unknown-provider default.
    # This optional update must not run a migration or wait behind a worker.
    try:
        path = scheduler._journal(Path(config['state']))
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)) as db, db:
            db.execute('PRAGMA trusted_schema=OFF')
            if not store._supported(db) or 'request_routes' not in store._objects(db):
                return False
            return db.execute("""
                UPDATE request_routes SET resource=? WHERE seq=(
                    SELECT s.seq FROM request_starts s JOIN messages m ON m.seq=s.seq
                    WHERE m.harness='hermes' AND m.session=? AND m.turn=? AND m.role='user')
            """, (store._tag('provider', payload['provider']), payload['session'], payload['turn'])).rowcount == 1
    except (OSError, sqlite3.DatabaseError, ValueError):
        return False


def _fallback_clocks(record):
    if not record:
        return {}
    return {**record.get('legacy_prompts', {}), **dict.fromkeys(record.get('codex_retired', ()), 0)}


def _store_clocks(record, clocks):
    # Older clients prune unfamiliar IDs from legacy_prompts.
    legacy, retired = {}, []
    for key, stamp in clocks.items():
        if registry.scoped_retirement(key, stamp):
            retired.append(key)
        else:
            legacy[key] = stamp
    record['legacy_prompts'] = legacy
    if retired:
        record['codex_retired'] = sorted(retired)
    else:
        record.pop('codex_retired', None)


def _restore_clocks(records):
    # One early Desktop registration can prevent older clients from reading
    # the whole file, even when its project is absent. Only move registry
    # metadata under the lock. Never open an inactive project's journal.
    def misplaced(row):
        return any(registry.scoped_retirement(k, v) for k, v in row.get('legacy_prompts', {}).items())

    if not any('registered_at' in row and misplaced(row) for row in records.values()):
        return
    try:
        with registry.edit() as current:
            for row in current.values():
                if misplaced(row):
                    _store_clocks(row, _fallback_clocks(row))
    except OSError:
        pass  # The current reader understands both forms. Retry the repair on the next scan.


def _fallback_open(record, previous, estimates, now, dry_run):
    """Keep fallback clocks and retired starts across changes in boot visibility."""
    # Use the earliest defensible receipt. A retired start (zero) cannot
    # become live again when another process lacks the boot identifier.
    seen = {key: min(previous.get(key, stamp), stamp) for key, stamp in estimates.items()}
    if record and not dry_run and 'registered_at' not in record:
        # Unregistered scope supplied by the active worker. The scheduler
        # directory might not exist and a live read must not create it.
        _store_clocks(record, seen)
    elif record and not dry_run and seen != previous:
        from scripts import learning_scheduler as scheduler

        # Classify our update before merging clocks saved by another writer.
        scoped_only = all(registry.scoped_retirement(k, v) for k, v in previous.items() ^ seen.items())
        try:
            with registry.edit() as records:
                row = records.get(registry.key(record))
                if row and row['state'] == record['state']:
                    scheduler._check_tick_location(record)
                    observed = _fallback_clocks(row)
                    for key in previous.keys() - seen.keys():
                        observed.pop(key, None)
                    for key, stamp in seen.items():
                        observed[key] = min(observed.get(key, stamp), stamp)
                        seen[key] = observed[key]
                    _store_clocks(row, observed)
        except OSError:
            # Failure to persist only scoped endings cannot invalidate the
            # current observation. Keep the existing rules for numeric clocks.
            if not scoped_only:
                raise
    return any(stamp and 0 <= now - stamp < MAX_OPEN_SECONDS for stamp in seen.values())


def live(db, *, record=None, dry_run=True, config=None):
    """Read live receipts, including unresolved starts from the previous release."""
    from scripts import learning_codex_terminal

    starts = store.open_starts(db) + learning_codex_terminal.scoped_starts(db)
    active = set()
    ended = set()
    if config is not None and not config.get('task_profile'):
        if starts:
            ended = learning_codex_terminal.ended(db, config)
        active.update(learning_codex_terminal.pending_providers(db, record, config, dry_run=dry_run))
    boot, tick, wall = clock.boot_id(), clock.now_ms(), time.time()
    fallback = {}
    previous = _fallback_clocks(record)
    for seq, source_boot, start, provider, observed in starts:
        scoped = isinstance(seq, tuple)
        if seq in ended and not scoped:
            continue
        key = sha256(str(seq).encode()).hexdigest() if scoped else str(seq)
        if previous.get(key) == 0 or seq in ended:
            # A peer seeing a terminal event cannot delete the SQLite start.
            # Keep its marker until the owner actually removes that row.
            fallback[key] = 0
            continue
        if source_boot and boot:
            comparable = source_boot == boot and clock.number(start) is not None
            age = tick - start if comparable else -1
            if not 0 <= age < MAX_OPEN_SECONDS * 1000:
                # Another observer might lack a boot ID. Its wall fallback
                # must never revive a start known to predate this boot.
                fallback[key] = 0
                continue
            if observed is None:
                fallback[key] = max(0, int(wall - age / 1000))
                continue
        elif observed is None:
            fallback[key] = wall
            continue
        elif clock.number(observed) is None or not 0 <= wall - observed < MAX_OPEN_SECONDS:
            fallback[key] = 0
            continue
        active.add(store._opaque(provider))
    if _fallback_open(record, previous, fallback, wall, dry_run):
        active.add(None)
    return active


def _read_unavailable(error):
    """Distinguish a failed observation from a deleted or incompatible journal."""
    if isinstance(error, OSError):
        return registry.temporary_read_error(error)
    code = getattr(error, 'sqlite_errorcode', None)
    if code is None:
        return isinstance(error, sqlite3.OperationalError)
    # Extended result codes (e.g. IOERR_READ) retain the primary low byte.
    return (code & 0xff) in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM, sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_INTERRUPT,
        sqlite3.SQLITE_ABORT, sqlite3.SQLITE_FULL, sqlite3.SQLITE_SCHEMA, sqlite3.SQLITE_AUTH,
    )


def _possible_journal(record):
    """Rule out stale registrations using metadata only, never a SQLite read."""
    from scripts import learning_scheduler as scheduler
    from scripts.learning import learning_state

    profile = Path(record['profile']) if record['profile'] else None
    state = learning_state(Path(record['root']), profile)
    if str(state) != record['state']:
        return False
    try:
        scheduler._journal(state)
    except (OSError, ValueError) as error:
        return _read_unavailable(error)
    return True


def _read_scope(record, local_worker):
    from scripts import learning_scheduler as scheduler

    with registry.checking_enrollment():
        config = scheduler._current(record, clock_only=True, local_worker=record is local_worker)
    return config if config is not None and enabled(config) else None


def same_enrollment(fresh, selected):
    def identity(config):
        harnesses = (config.get('automation') or {}).get('harnesses') or {}
        return config.get('fingerprint'), (harnesses.get('codex') or {}).get('codex_home')

    return identity(fresh) == identity(selected)


def _still_current(record, local_worker, selected):
    fresh = _read_scope(record, local_worker)
    if fresh is None:
        return False
    if not same_enrollment(fresh, selected):
        # The new enrollment may still have active work. Retry with its own profile.
        raise registry.EnrollmentUnavailable
    return True


def _withdrawn(record, local_worker):
    """Only a confirmed withdrawal can discard an unavailable journal."""
    try:
        return _read_scope(record, local_worker) is None
    except (registry.EnrollmentUnavailable, OSError, ValueError):
        return False


def foreground(*, records=None, dry_run=False, current=None, signals=None, local_worker=None, selections=None,
               quiet=None):
    """Only collect demand and optional timing inputs from currently approved scopes."""
    from scripts import learning_scheduler as scheduler

    active = set()
    if records is None:
        records = registry.read()
    if not dry_run:
        _restore_clocks(records)
    # Older callers may pass a cached 'current' configuration. Scans shared
    # by several workers have no such hint. Neither path can reuse a grant.
    for key, record in records.items():
        # A returning project can have an interactive prompt before its first
        # completion re-registers it. Only skip an absent root on this path.
        if record.get('root_probe_at') and scheduler._missing_project(record):
            continue
        approved = False
        try:
            # Either the queue check or this shared scan can see a profile first.
            if selections is not None and key in selections:
                record = scheduler._tick_record(record, selections[key])
            config = _read_scope(record, local_worker)
            if config is None:
                continue
            if selections is not None and '_profile_directories' in config:
                record = selections[key] = scheduler._tick_record(record, config)
            approved = True
            path = scheduler._journal(Path(record['state']))
            # A selected journal can briefly change during SQLite open.
            identity = record.get('_profile_journal')
            if identity:
                from scripts.learning_profile import _opening_state

                opening = _opening_state(path, identity)
            # Only the timer can reuse an empty hint within one tick. Check
            # enrollment and location first. A pending turn can end without
            # changing SQLite, so always recheck active and registry holds.
            if quiet is not None:
                stamp = (config.get('fingerprint'), path, scheduler._journal_signature(path))
                if not record.get('codex_pending') and quiet.get(key) == stamp:
                    continue
                quiet.pop(key, None)
            # A dry run must not change WAL read marks or create sidecars.
            reader = (scheduler._snapshot(path, read_only=True) if dry_run else
                      closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.01)))
            with reader as source:
                if identity and _opening_state(path, identity) != opening:
                    raise scheduler.JournalSnapshotUnavailable
                if not dry_run:
                    source.execute('PRAGMA trusted_schema=OFF')
                # Opening a snapshot and processing live receipts can each
                # wait for another process. Recheck before each kind of read.
                db = registry.Inspection(source, lambda: _still_current(record, local_worker, config))
                db.check()
                hints = live(db, record=record, dry_run=dry_run, config=config)
                if signals is not None:
                    db.check()
                    signals.observe(db)
                if hints:
                    db.check()
                    active.update(hints)
            if quiet is not None and not hints and not record.get('codex_pending'):
                quiet[key] = stamp
        except registry.InspectionStopped:
            continue
        except scheduler.JournalSnapshotUnavailable:
            if not _withdrawn(record, local_worker):
                active.add(UNAVAILABLE)
        except (registry.EnrollmentUnavailable, OSError, ValueError, sqlite3.DatabaseError) as error:
            # A temporary error can occur during path validation, before
            # approval is known. Defer without opening an unapproved journal.
            uncertain = isinstance(error, registry.EnrollmentUnavailable) or _read_unavailable(error)
            if record is local_worker or (uncertain and (approved or _possible_journal(record))
                                          and not (approved and _withdrawn(record, local_worker))):
                active.add(UNAVAILABLE)
    return active
