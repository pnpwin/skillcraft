"""Observe approved Learning calls. Timing never reserves, retries, or dispatches work."""
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from threading import Lock

from scripts import learning_timing as clock, learning_timing_store as store
from scripts.learning_automation import permits
from scripts.learning_journal_schema import enabled
from scripts.learning_scheduler_registry import EnrollmentUnavailable, InspectionStopped, WorkerInspection


_JOB = ContextVar('timing_job', default=None)
_ATTEMPT = ContextVar('timing_attempt', default=None)
_MEASUREMENT_ERRORS = (EnrollmentUnavailable, InspectionStopped, OSError, KeyError, TypeError,
                       ValueError, RuntimeError, sqlite3.Error)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _artifact(folder, result, name):
    """Reuse the validated, fixed-name artifact of this invocation. No discovery by path."""
    expected = _mapping(result.get('evidence_hashes')).get(name)
    if not store._opaque(expected):
        return {}
    path = folder / name
    if path.is_symlink() or not path.is_file():
        return {}
    value = path.read_bytes()
    if sha256(value).hexdigest() != expected:
        return {}
    return _mapping(json.loads(value))


def _usage(executor, client):
    executor = _mapping(executor)
    tokens = _mapping(executor.get('tokens'))
    cache = _mapping(tokens.get('cache'))
    return {'input_tokens': tokens.get('input'), 'output_tokens': tokens.get('output'),
            'cache_read_tokens': cache.get('read'), 'cache_write_tokens': cache.get('write'),
            'cost_usd': executor.get('cost') if client == 'opencode' else None}


def _outcome(result, cancelled, request, *, no_dispatch):
    status = result.get('status')
    if cancelled or status in ('interrupted', 'cancelled', 'canceled'):
        return 'cancelled'
    dispatched = clock.number(request.get('start_ms')) is not None
    if dispatched and request.get('outcome') in ('timeout', 'cancelled'):
        return request['outcome']
    if no_dispatch and not dispatched and status == 'runner_error':
        # The Hermes runner reports a failed gateway connection without a
        # model receipt as runner_error, even after its one startup retry.
        return 'not_sent'
    if status in ('not_started', 'skipped', 'preflight_error'):
        # Codex can reject turn/start before it returns an ID. OpenCode can
        # create a session and then fail before sending the prompt.
        if not dispatched and (no_dispatch or not result.get('session_id')):
            return 'not_sent'
    if status in ('timed_out', 'timeout'):
        return 'timeout'
    if status == 'completed':
        return 'completed'
    return 'error' if status else 'unknown'


def launched(request):
    """Called only after the runner spawned. Runner launch is not a native dispatch receipt."""
    attempt = _ATTEMPT.get()
    if attempt is not None and request.get('operation') == 'run':
        attempt.update(launch_ms=clock.now_ms(), run_id=request['run_id'], client=request['harness'],
                       model=request['model'], mode=request.get('mode'))


def _sample(attempt, folder, result, cancelled, job, index):
    run_id, client = attempt['run_id'], attempt['client']
    if not isinstance(run_id, str) or not run_id or client not in store._CLIENTS:
        return
    matched = result.get('run_id') == run_id and result.get('harness') == client
    timing = _artifact(folder, result, 'timing.json') if matched else {}
    raw = _mapping(timing.get('request'))
    # The worker and its child occupy the same boot. A wall clock, a
    # failed startup, or a stale artifact cannot establish a dispatch.
    if raw.get('clock') != 'monotonic':
        raw = {}
    no_dispatch = ('request' in timing and timing['request'] is None
                   and (client != 'hermes' or timing.get('no_dispatch') is True))
    status = _outcome(result, cancelled, raw, no_dispatch=no_dispatch)
    usage = {}
    if matched and not no_dispatch and status != 'not_sent':
        usage = _usage(_artifact(folder, result, 'usage.json').get('executor'), client)
    route = _mapping(attempt['model'])
    raw = {**raw, 'outcome': status, 'provider': route.get('provider', route.get('providerID')),
           'model': route.get('id')}
    if result.get('status') == 'rate_limited' or result.get('error_code') == 'rate_limited':
        raw['throttled'] = True
    reading = store.clean(raw, usage, boot=job['boot'])
    if no_dispatch and status in ('cancelled', 'timeout'):
        reading['no_dispatch'] = True
    if client == 'codex' and (resource := store._opaque(raw.get('provider_digest'))):
        # Codex resolves the provider only when its App Server starts a thread.
        reading['resource'] = resource
    reading.update(kind='background', client=client, operation=job['operation'],
                   launch_ms=attempt['launch_ms'], retry_number=index)
    if 'start_ms' in reading and job['queued_ms'] is not None:
        reading['queued_ms'] = job['queued_ms']
    admission = result.get('prompt_id' if client == 'opencode' else 'turn_id')
    if 'start_ms' in reading and isinstance(admission, str) and admission.strip():
        reading['admitted'] = True
    key = sha256(('timing-v1:' + run_id).encode()).hexdigest()
    from scripts.learning_dispatch import observe_outcome

    observe_outcome(reading)
    with job['lock']:
        job['samples'].append((key, store._encode(reading)))


def measured(once):
    """One wrapper per logical call. The existing retry loop supplies each attempt."""
    from scripts.learning_dispatch import Deferred
    from scripts.learning_retries import retry_number

    current = _JOB.get()
    if current is None:
        return once
    index = 0

    def execute(prompt, output, model, **kwargs):
        nonlocal index
        result, interrupted, marker = {}, False, {}
        token = _ATTEMPT.set(marker)
        try:
            result = once(prompt, output, model, **kwargs)
            return result
        except Deferred:
            result = {'status': 'not_started'}
            raise
        except KeyboardInterrupt:
            interrupted = True
            raise
        finally:
            _ATTEMPT.reset(token)
            if marker:
                try:
                    _sample(marker, Path(output), _mapping(result), interrupted, current, max(index, retry_number()))
                except (OSError, ValueError, TypeError, RecursionError, OverflowError):
                    # An unavailable measurement cannot turn into a model retry.
                    pass
                index += 1
    return execute


@contextmanager
def _measurement(db, guard):
    """Own only the transaction for this group of optional measurements."""
    guard.begin_immediate()
    try:
        yield
        guard.commit()
    except BaseException:
        # A reader can keep COMMIT busy until timeout. Do not leave a
        # pending transaction that the worker could commit later.
        db.rollback()
        raise


def _persist(db, samples, source, owner, inputs, guard):
    # Flush on the connection's owning thread, including results collected
    # by parallel evaluation workers. Never hold a SQLite writer over a call.
    if not samples:
        return
    table = store._SOURCES[source]
    # Keep the number of grant reads under the writer lock independent of
    # the number of messages. Each source and each sample is checked in turn.
    by_kind = {}
    for kind, key in inputs:
        by_kind.setdefault(kind, []).append(key)
    links = json.dumps(sorted(inputs))
    with _measurement(db, guard):
        if not guard.execute(f'SELECT 1 FROM {table} WHERE id=?', (owner,)).fetchone():
            return
        for kind, keys in by_kind.items():
            name = 'messages' if kind == 'message' else store._SOURCES[kind]
            column = 'seq' if kind == 'message' else 'id'
            if len(keys) == 1:
                if not guard.execute(f'SELECT 1 FROM {name} WHERE {column}=?', keys).fetchone():
                    return
            elif guard.execute(f"""SELECT COUNT(*) FROM {name}
                                   WHERE {column} IN (SELECT value FROM json_each(?))""",
                               (json.dumps(keys),)).fetchone()[0] != len(keys):
                return
        for kind in sorted(({source} | by_kind.keys()) - {'message'}):
            store._expire_with(guard, kind)
        for identity, sample in samples:
            inserted = guard.execute("INSERT OR IGNORE INTO request_timings VALUES(?,NULL,?,?,?)",
                                     (identity, source, owner, sample)).rowcount
            if inserted and inputs:
                guard.execute("""INSERT INTO request_inputs
                                 SELECT ?,json_extract(value,'$[0]'),json_extract(value,'$[1]')
                                 FROM json_each(?)""", (identity, links))


def _dependencies(db, rows, origin):
    refs = set()
    for row in rows:
        names = set(row.keys())
        if origin in ('observations', 'evidence') and 'id' in names:
            refs.add(('observation' if origin == 'observations' else 'evidence', row['id']))
        prefix = 'source_' if origin == 'periodic' else ''
        columns = tuple(prefix + key for key in ('harness', 'session', 'turn'))
        if set(columns) <= names:
            keys = tuple(row[k] for k in columns)
            for seq, in db.execute('SELECT seq FROM messages WHERE harness=? AND session=? AND turn=?', keys):
                refs.add(('message', seq))
    return refs


def _plan_inputs(db, plan):
    ids = {'observation': set(plan.get('experience_sources', ())), 'evidence': set()}
    for item in plan.get('evidence', ()):
        kind, key = item['id'].split(':', 1)
        ids[kind].add(int(key))
    inputs = set()
    for kind, keys in ids.items():
        if not keys:
            continue
        table = store._SOURCES[kind]
        rows = db.execute(f"""SELECT id,harness,session,turn FROM {table}
                               WHERE id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(keys)),)).fetchall()
        if len(rows) != len(keys):
            # A resumed cohort can have lost a source since its selection.
            return None
        inputs.update(_dependencies(db, rows, table))
    return inputs


@contextmanager
def periodic_plan(db, plan):
    """Expire each item's requests with its own frozen inputs, even in a forced review."""
    parent = _JOB.get()
    if parent is None:
        yield
        return
    child = None
    try:
        extra = _plan_inputs(db, plan)
        if extra is not None:
            child = {**parent, 'samples': []}
            parent['plans'].append((child['samples'], extra))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, sqlite3.Error):
        # Incomplete provenance suppresses the measurement, not the review.
        pass
    token = _JOB.set(child)
    try:
        yield
    finally:
        _JOB.reset(token)


def _allowed(config):
    return (config and enabled(config) and permits(config, 'background')
            and not config.get('automation_needs_approval'))


def _same_grant(config, current):
    return (_allowed(current) and all(current.get(key) == config.get(key) for key in (
        'root', 'state', 'task_profile', 'fingerprint', 'approval', 'automation_inputs', 'continuous_v1')))


def timing_policy(config):
    """Recheck the worker's original scope without walking skills under a writer lock."""
    if config.get('task_profile') is not None:
        from scripts.learning_profile import profile_policy
        return profile_policy(config, clock_only=True)
    from scripts.learning import config_for
    return config_for(config['root'], trusted_internal=True, _clock_only=True)


def require_route_grants(grants):
    """Keep the source approvals of a routed call even on a later Home wake."""
    job = _JOB.get()
    if job is not None:
        job['route_grants'].update(grants)


@contextmanager
def job(db, config, operation, source, owner, *, queued_from=None, early_witness=None,
        rows=(), origin=None, reload_config=None, reader=None, after_commit=None):
    """Bound measurements to the job and evidence that justified it, including on deletion."""
    current = None
    if store.active(db) and _allowed(config) and source in store._SOURCES:
        # Use the original connection for recording, and the same approval
        # checks as the pending job when looking up its timing inputs.
        if reader is None:
            reader = db
        if early_witness:
            queued = reader.execute('SELECT id FROM after_turn_queue WHERE witness=?', (early_witness,)).fetchone()
            if queued:
                queued_from = ('after', queued[0])
        queue = queued_from or (source, owner)
        receipt = reader.execute('SELECT boot,queued_ms FROM request_queue WHERE source=? AND owner=?', queue).fetchone()
        boot = clock.boot_id()
        wait_from = receipt[1] if receipt and boot and boot == receipt[0] else None
        inputs = _dependencies(reader, rows, origin)
        if queued_from and queued_from != (source, owner):
            inputs.add(queued_from)
        current = {'operation': operation if operation in store._OPERATIONS else 'other',
                   'boot': boot, 'queued_ms': wait_from, 'samples': [], 'plans': [], 'lock': Lock(),
                   'route_grants': {}}
    token = _JOB.set(current)
    try:
        yield
    finally:
        _JOB.reset(token)
        if current and (current['samples'] or current['plans']):
            def approved(policy):
                if not _same_grant(config, policy) or not store.check_recording(db):
                    return False
                # Only recheck the validated scopes here. Never reopen an
                # origin journal or rescan a skill under the writer lock.
                for check in current['route_grants'].values():
                    check(destination=policy)
                return True

            def flush():
                # The worker's result and attempts must not depend on a measurement.
                with suppress(*_MEASUREMENT_ERRORS):
                    if db.in_transaction:
                        return
                    guard = WorkerInspection(db, lambda: approved(reload_config() if reload_config else config))
                    _persist(db, current['samples'], source, owner, inputs, guard)
                    for samples, extra in current['plans']:
                        _persist(db, samples, source, owner, inputs | extra, guard)

            with suppress(*_MEASUREMENT_ERRORS):
                policy = reload_config() if reload_config else config
                if approved(policy):
                    # The worker may still have to mark a result handled even
                    # if a previous transaction has already committed.
                    if after_commit is not None:
                        after_commit.append(flush)
                    elif not db.in_transaction:
                        flush()
