"""Short-lived provider demand derived from authorized local prompt receipts."""
from contextlib import closing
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


def _fallback_open(record, estimates, now, dry_run):
    """Keep fallback clocks and retired starts across changes in boot visibility."""
    previous = record.get('legacy_prompts', {}) if record else {}
    # Use the earliest defensible receipt. A retired start (zero) cannot
    # become live again when another process lacks the boot identifier.
    seen = {key: min(previous.get(key, stamp), stamp) for key, stamp in estimates.items()}
    if record and not dry_run and 'registered_at' not in record:
        # Unregistered scope supplied by the active worker. The scheduler
        # directory might not exist and a live read must not create it.
        record['legacy_prompts'] = seen
    elif record and not dry_run and seen != previous:
        with registry.edit() as records:
            row = records.get(registry.key(record))
            if row and row['state'] == record['state']:
                observed = row.setdefault('legacy_prompts', {})
                for key in previous.keys() - seen.keys():
                    observed.pop(key, None)
                for key, stamp in seen.items():
                    observed[key] = min(observed.get(key, stamp), stamp)
                    seen[key] = observed[key]
    return any(stamp and 0 <= now - stamp < MAX_OPEN_SECONDS for stamp in seen.values())


def live(db, *, record=None, dry_run=True):
    """Read only timing columns, including unresolved starts from the previous release."""
    starts = store.open_starts(db)
    boot, tick, wall = clock.boot_id(), clock.now_ms(), time.time()
    active = set()
    fallback = {}
    previous = record.get('legacy_prompts', {}) if record else {}
    for seq, source_boot, start, provider, observed in starts:
        key = str(seq)
        if previous.get(key) == 0:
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
    if _fallback_open(record, fallback, wall, dry_run):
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


def foreground(*, records=None, dry_run=False, current=None, signals=None, local_worker=None):
    """Only collect demand and optional timing inputs from currently approved scopes."""
    from scripts import learning_scheduler as scheduler

    active = set()
    # A worker can outlive the policy it started with. Recheck even its
    # own enrollment before reading any historical measurements.
    identity = registry.scope(current) if current and signals is None else None
    for record in (registry.read() if records is None else records).values():
        approved = False
        try:
            if identity and all(record.get(k) == v for k, v in identity.items()):
                config = current
            else:
                # Only this worker's own journal may lack a timer. Re-read the
                # approval even for live-only checks and never enroll it here.
                with registry.checking_enrollment():
                    config = scheduler._current(record, clock_only=True, local_worker=record is local_worker)
            if config is None or not enabled(config):
                continue
            approved = True
            path = scheduler._journal(Path(record['state']))
            # A dry run must not change WAL read marks or create sidecars.
            if dry_run:
                with scheduler._snapshot(path, read_only=True) as db:
                    hints = live(db, record=record)
                    if signals is not None:
                        signals.observe(db)
                active.update(hints)
            else:
                # Wait briefly behind a local commit. The user capture path
                # never waits for a scheduler lock to release a read snapshot.
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.01)) as db:
                    db.execute('PRAGMA trusted_schema=OFF')
                    active.update(live(db, record=record, dry_run=False))
                    if signals is not None:
                        signals.observe(db)
        except scheduler.JournalSnapshotUnavailable:
            active.add(UNAVAILABLE)
        except (registry.EnrollmentUnavailable, OSError, ValueError, sqlite3.DatabaseError) as error:
            # A temporary error can occur during path validation, before
            # approval is known. Defer without opening an unapproved journal.
            uncertain = isinstance(error, registry.EnrollmentUnavailable) or _read_unavailable(error)
            if record is local_worker or (uncertain and (approved or _possible_journal(record))):
                active.add(UNAVAILABLE)
    return active
