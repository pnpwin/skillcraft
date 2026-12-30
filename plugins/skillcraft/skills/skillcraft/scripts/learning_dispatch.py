"""Yield automatic Learning work to live prompts, including during client startup."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import tempfile
from threading import Lock, get_ident
import time
from time import sleep
import uuid

from scripts import learning_capacity as capacity, learning_capacity_signals as signals
from scripts import learning_priority as priority, learning_scheduler_registry as registry


_worker = ContextVar('automatic_learning_worker', default=None)
_reservation = ContextVar('learning_next_attempt', default=None)
_ticket = ContextVar('learning_capacity_ticket', default=None)


def current():
    return _worker.get()


class Deferred(Exception):
    """Keep the current durable slot open. No new request was admitted."""
    previous_attempts = 0

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason

    def report(self):
        if self.reason == 'opencode_unavailable':
            from scripts.scheduler_opencode import UNAVAILABLE

            return {'status': self.reason, 'reason': UNAVAILABLE, 'items': []}
        if self.reason == 'service_unavailable':
            return {'status': self.reason, 'items': []}
        return {'status': 'not_due', 'preflight_deferred': True, 'reason': self.reason, 'items': []}


def start_preparation(folder, run_id):
    """Make a reserved output path visible together with its unissued marker."""
    from scripts.utils import write_json

    folder.parent.mkdir(parents=True, exist_ok=True)
    if folder.exists() or folder.is_symlink():
        raise FileExistsError('Learning output already exists')
    staged = Path(tempfile.mkdtemp(prefix='.preparing-', dir=folder.parent))
    write_json(staged / 'request.pending.json', {
        'operation': 'run', 'output': str(folder), 'run_id': run_id,
    })
    staged.rename(folder)


def rejected_handoff(folder, request, result):
    """A closed native client can disambiguate a crash during the final checks."""
    from scripts.utils import read_json

    harness = request.get('harness')
    if (harness not in ('opencode', 'codex', 'hermes') or not result
            or result.get('error_code') != 'dispatch_denied'
            or result.get('status') != ('runner_error' if harness == 'hermes' else 'preflight_error')
            or result.get('harness', harness) != harness
            or result.get('turn_id') is not None or result.get('prompt_id') is not None):
        return False
    # A refused Hermes gateway reconnect follows a real first admission.
    if any((folder / f).exists() or (folder / f).is_symlink()
           for f in ('gateway-startup-failure.jsonl', 'hermes-requests.json')):
        return False
    path = folder / 'timing.json'
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        return False
    timing = read_json(path)
    return (isinstance(timing, dict) and 'request' in timing and timing['request'] is None
            and (harness != 'hermes' or timing.get('no_dispatch') is True))


def prepared(folder, run_id=None, *, original=None, state=None):
    """Require positive local evidence that the first turn was never admitted."""
    from scripts.utils import read_json

    if state is None and (worker := current()):
        state = worker.config['state']
    if state is None or not folder.is_dir():
        return False
    state = Path(state)
    if folder.resolve() != folder or state.resolve() != state or not folder.is_relative_to(state):
        return False
    if any((folder / f).exists() or (folder / f).is_symlink()
           for f in ('usage.json', 'response.txt')):
        return False
    marker, final = folder / 'request.pending.json', folder / 'request.json'
    lock = folder / '.preparation.lock'
    if lock.is_symlink() or marker.is_symlink() or final.is_symlink():
        return False
    promoted = final.exists()
    if promoted:
        # A normal exit always removes the empty lock. A surviving request
        # alone, or a duplicate input, is not proof of a missed admission.
        if marker.exists() or not lock.is_file():
            return False
        marker = final
    if not marker.is_file() or marker.stat().st_nlink != 1:
        return False
    if lock.exists():
        import fcntl

        # A previous worker may have died while its client is still closing.
        # Never move its working directory underneath that client.
        if not lock.is_file() or lock.stat().st_nlink != 1:
            return False
        with lock.open('rb') as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Deferred('service_unavailable') from None
    saved = read_json(marker)
    if (not isinstance(saved, dict) or saved.get('operation') != 'run'
            or run_id is not None and saved.get('run_id') != run_id
            or saved.get('output') != str(original or folder)
            or not re.fullmatch('[a-f0-9]{32}', str(saved.get('run_id')))):
        return False
    result = folder / 'run.json'
    record = None
    if result.is_symlink():
        return False
    if result.exists():
        if not result.is_file() or result.stat().st_nlink != 1:
            return False
        record = read_json(result)
        if (not isinstance(record, dict) or record.get('run_id') != saved['run_id']
                or record.get('status') not in {
                    'runner_lost', 'preflight_error', 'failed', 'runner_error', 'cancelled', 'timeout'}):
            return False
    return not promoted or rejected_handoff(folder, saved, record)


class PartialValidation(ValueError):
    """Keep an issued comparison for review without scheduling a replay."""


def validation_unissued(workspace, *, audit=False):
    """Only unissued or explicitly rejected requests can be prepared again."""
    if workspace.is_symlink() or (workspace / 'benchmark.json').exists():
        return False
    records = ('request.pending.json', 'request.json', 'run.json')
    # The audit's top-level snapshots directory contains only frozen inputs.
    # A fixture or package file may itself be named request.pending.json.
    folders = {f.parent for kind in records for f in workspace.rglob(kind)
               if not audit or not f.is_relative_to(workspace / 'snapshots')}
    return all(prepared(folder) for folder in folders)


@contextmanager
def validation_workspace(workspace, *, audit=False):
    """Retain partial A/B results and free only an unissued workspace for retry."""
    try:
        yield
    except registry.InspectionStopped:
        # A stopped input check is not an evaluator error. Leave issued
        # requests in place and retry only a proven unsubmitted comparison.
        if audit and workspace.exists() and validation_unissued(workspace, audit=True):
            workspace.rename(workspace.with_name('.unsubmitted-' + uuid.uuid4().hex))
        raise
    except Deferred as pause:
        if pause.reason != 'opencode_unavailable':
            raise
        if pause.previous_attempts or not validation_unissued(workspace, audit=audit):
            raise PartialValidation('OpenCode became unavailable during A/B. '
                                    f'Review partial results in {workspace.name}.') from pause
        if workspace.exists():
            workspace.rename(workspace.with_name('.unsubmitted-' + uuid.uuid4().hex))
        raise


def retire_prepared(folder):
    """Retain an interrupted preflight for diagnosis without reusing its client session."""
    if prepared(folder):
        retired = folder.with_name('.unsubmitted-' + uuid.uuid4().hex)
        folder.rename(retired)
        # A retry need not keep another copy of the input.
        for name in ('request.pending.json', 'request.json'):
            (retired / name).unlink(missing_ok=True)


def recover_claims(worker):
    """Reconcile the previous worker's commit-to-grant gap under the worker lock."""
    db = worker.db
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='after_turn_admissions'").fetchone():
        return
    rows = db.execute('SELECT witness,batch_id,reserved_at,output,run_id FROM after_turn_admissions').fetchall()
    if not rows:
        return
    state = Path(worker.config['state'])
    for witness, batch, stamp, relative, run_id in rows:
        # Never release a charge based on an absent response alone.
        try:
            unissued = (isinstance(relative, str) and not Path(relative).is_absolute()
                        and '..' not in Path(relative).parts and prepared(state / relative, run_id))
        except (ValueError, OSError):
            unissued = False
        if unissued:
            db.execute('DELETE FROM after_turn_attempts WHERE witness=? AND batch_id=? AND reserved_at=?',
                       (witness, batch, stamp))
        db.execute('DELETE FROM after_turn_admissions WHERE witness=? AND run_id=?', (witness, run_id))
    db.commit()


@contextmanager
def automatic(config, db, *, background):
    # Native completions and routed lessons can wake a worker without a timer.
    # Only an explicit foreground command may bypass automatic admission.
    active = Worker(config, db) if background else None
    token = _worker.set(active)
    claim = _reservation.set(None)
    try:
        if active is not None:
            recover_claims(active)
        yield
    finally:
        _reservation.reset(claim)
        _worker.reset(token)
        if active:
            for ticket in active.cooldowns.values():
                ticket.close()
        if active and active.issued and not db.in_transaction:
            # If the process exits here, the startup check preserves the charge.
            try:
                db.executemany('DELETE FROM after_turn_admissions WHERE run_id=?', active.issued)
                db.commit()
            except sqlite3.Error:
                db.rollback()


class Reservation:
    """An eligibility check cannot spend an attempt. Only the sending thread can claim it."""

    def __init__(self, witness, batch):
        self.witness = witness
        self.batch = batch
        self.lock = Lock()
        self.sent = False

    def send(self, db, grant, ready, admission):
        from scripts.learning_after_turn import release_attempt, reserve_attempt
        from scripts.runtime import ModelLaunchDenied

        # A lesson replay can start with a parallel evaluation. Its first
        # actual call owns the base reservation, whichever thread gets there.
        with self.lock:
            if self.sent:
                if not ready():
                    return False
                grant()
                return True
            reservation = reserve_attempt(db, self.witness, self.batch, dispatch=True, admission=admission)
            if reservation == 'limit':
                raise Deferred('deferred_budget')
            if reservation != 'reserved':
                raise ModelLaunchDenied('The approved Learning attempt is no longer available')
            granted = False
            try:
                # BEGIN IMMEDIATE may have waited behind the very writer
                # recording a new user turn. Re-read consent and activity now.
                if not ready():
                    return False
                granted = True
                try:
                    grant()
                except OSError:
                    granted = False
                    raise
                self.sent = True
                if admission:
                    current().issued.append((admission[1],))
                return True
            finally:
                # An interruption during the one-byte write is ambiguous.
                # Only reverse an attempt we know did not reach the child.
                if not granted:
                    release_attempt(db, self.witness, self.batch, dispatch=True)
                    db.commit()


def stage(witness, batch):
    _reservation.set(Reservation(witness, batch))


def clear():
    _reservation.set(None)


def pending(witness, batch):
    claim = _reservation.get()
    return bool(claim and not claim.sent and (claim.witness, claim.batch) == (witness, batch))


class Worker:
    def __init__(self, config, db):
        from scripts.learning_scheduler import policy

        self.config = config
        self.db = db
        self.owner = get_ident()
        self.identity = registry.scope(config)
        self.has_timer = policy(config) is not None
        # Keep the first observation of a legacy prompt across retries even
        # when this journal has never had a scheduler registration.
        self.local_clock = dict(self.identity) if self.identity else None
        self.lock = Lock()
        self.waiters = {}
        self.issued = []
        self.cooldowns = {}

    def demand(self, route, *, resolving=False, ticket=None):
        readings = signals.Signals() if ticket is not None else None
        try:
            records = registry.read()
            if self.identity:
                key = registry.key(self.identity)
                # A stale registration must not hide our current journal.
                if not self.has_timer or records.get(key, {}).get('state') != self.identity['state']:
                    records[key] = self.local_clock
            active = priority.foreground(records=records, signals=readings,
                                         local_worker=None if self.has_timer else self.local_clock)
        except (ValueError, OSError):
            active = {priority.UNAVAILABLE}
        # A local Codex thread can discover the route without submitting a
        # turn. The channel always checks the resolved (or unknown) route.
        reason = None
        if priority.UNAVAILABLE in active:
            reason = 'foreground_unavailable'
        elif not (resolving and None not in active) and priority.conflicts({route}, active):
            reason = 'foreground_active'
        if ticket is not None:
            try:
                if not reason:
                    return ticket.check(route, readings.advice({route}, waited_ms=ticket.waited_ms))
                ticket.yield_slot()
            except (OSError, ValueError) as error:
                raise Deferred('service_unavailable') from error
        return reason

    def report(self, reason, elapsed=None):
        from scripts.learning_scheduler import _update

        if not self.identity or not self.has_timer:
            return
        with self.lock:
            previous = next(iter(self.waiters.values()), None)
            if elapsed is None:
                self.waiters[get_ident()] = reason
            else:
                self.waiters.pop(get_ident(), None)
            if self.waiters:
                reason, elapsed = next(iter(self.waiters.values())), None
                if reason == previous:
                    return
            fields = {'dispatch_state': reason, 'dispatch_wait_ms': elapsed}
            try:
                _update(self.identity, fields)
            except (OSError, ValueError):
                # Reporting cannot authorize dispatch or consume a retry.
                pass

    def wait(self, route, *, alive=None, resolving=False, ticket=None):
        from scripts.runtime import require_model_consent

        start = previous = None
        status = 'stopped'
        try:
            while True:
                require_model_consent()
                reason = self.demand(route, resolving=resolving, ticket=ticket)
                if not reason:
                    status = 'resumed'
                    return
                if start is None:
                    start = time.monotonic()
                if reason != previous:
                    self.report(reason)
                    previous = reason
                if alive is not None and not alive():
                    raise BrokenPipeError('Learning runner exited before dispatch')
                # No SQLite transaction, registry lock or provider slot is held
                # while the user is active. Keep the existing worker lock.
                sleep(min(2.0, 0.1 + (time.monotonic() - start) / 4))
        finally:
            if start is not None:
                self.report(status, round(1000 * (time.monotonic() - start)))

    def grant(self, send, *, route=None, alive=None, admission=None, prepare=None, ticket=None):
        from scripts.runtime import require_model_consent

        def permitted():
            # Resume reporting and foreground reads can both wait for I/O.
            # Check both before observing history and immediately before issue.
            require_model_consent()
            if self.demand(route, ticket=ticket):
                return False
            # History reads and the cross-process slot check can both wait.
            # Take a final live-only observation after those operations.
            if ticket is not None and self.demand(route):
                return False
            require_model_consent()
            return True

        def ready():
            return prepare(permitted) if prepare else permitted()

        claim = _reservation.get()
        while True:
            if claim is None:
                if ready():
                    send()
                    return
            elif get_ident() == self.owner:
                if claim.send(self.db, send, ready, admission):
                    return
            else:
                from scripts.learning import connection

                with connection(self.config) as db:
                    if claim.send(db, send, ready, admission):
                        return
            self.wait(route, alive=alive, ticket=ticket)


def before_attempt(model, options):
    if (worker := current()) and options.get('operation', 'run') == 'run':
        harness = options.get('harness', 'opencode')
        if harness == 'opencode':
            from scripts.scheduler_opencode import require_runner

            require_runner((harness,))
        route = priority.resource(harness, model)
        if route is None and harness in ('codex', 'chatgpt'):
            worker.wait(route, resolving=True)
        else:
            worker.wait(route)


@contextmanager
def _slot():
    try:
        ticket = capacity.Ticket()
    except (OSError, ValueError) as error:
        raise Deferred('service_unavailable') from error
    try:
        yield ticket
    finally:
        if ticket.granted and ticket.pressure and current():
            # The journal is committed at job exit. Until then, let other
            # processes and retries see a bounded hold, with no response data.
            try:
                ticket.backoff(ticket.pressure)
            except (OSError, ValueError):
                ticket.close()
            else:
                worker = current()
                with worker.lock:
                    previous = worker.cooldowns.get(ticket.route)
                    worker.cooldowns[ticket.route] = ticket
                if previous:
                    previous.close()
        else:
            ticket.close()


def observe_outcome(reading):
    ticket = _ticket.get()
    if ticket is not None and not reading.get('no_dispatch'):
        if reading.get('throttled') is True:
            ticket.pressure = 'provider_throttled'
        elif 'start_ms' in reading and reading.get('outcome') in ('error', 'timeout'):
            ticket.pressure = 'provider_failure'


def run_attempt(execute, prompt, output, model, **options):
    from scripts.runtime import ModelLaunchDenied

    before_attempt(model, options)
    if current() is None or options.get('operation', 'run') != 'run':
        return execute(prompt, output, model, **options)
    with _slot() as ticket:
        token = _ticket.set(ticket)
        try:
            result = execute(prompt, output, model, **options)
            if result.get('status') == 'rate_limited' or result.get('error_code') == 'rate_limited':
                ticket.pressure = 'provider_throttled'
            elif result.get('status') in ('timeout', 'timed_out') and ticket.pressure is None:
                ticket.pressure = 'provider_failure'
            return result
        except (Deferred, ModelLaunchDenied) as error:
            # A private gateway reconnect can fail after a first admission.
            if ticket.granted:
                error.previous_attempts = max(1, error.previous_attempts)
            raise
        finally:
            _ticket.reset(token)


class Channel:
    """One private socket per local runner. No model input crosses this socket."""

    def __init__(self, harness, model, output):
        self.worker = current()
        self.harness = harness
        self.staged = output / 'request.pending.json'
        self.final = output / 'request.json'
        self.route = priority.resource(harness, model)
        self.grants = 0
        self.admission = None

    def __enter__(self):
        self.parent, self.child = socket.socketpair()
        return self

    def __exit__(self, *_):
        self.child.close()
        self.parent.close()

    def prepare(self, permitted):
        # File promotion can also block. Recheck after the last write but
        # before admitting the client, restoring the marker on deferral.
        self.staged.replace(self.final)
        allowed = False
        try:
            allowed = permitted()
            return allowed
        finally:
            if not allowed:
                self.final.replace(self.staged)

    def send(self):
        try:
            self.parent.sendall(b'+')
        except OSError:
            # This is a one-byte local stream write. No grant escaped.
            if not self.grants:
                self.final.replace(self.staged)
            raise

    def authorize(self, proc, timeout, ticket):
        self.child.close()
        deadline = time.monotonic() + timeout
        # The two Python adapters and the Node adapter request admission
        # immediately before submitting a native turn. Only Hermes can retry
        # a rejected private gateway connection before creating a session.
        limit = 2 if self.harness == 'hermes' else 1
        with self.parent.makefile('rb', buffering=0) as stream:
            while self.grants < limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                self.parent.settimeout(remaining)
                try:
                    line = stream.readline(67)
                except TimeoutError:
                    raise subprocess.TimeoutExpired(proc.args, timeout) from None
                if not line:
                    break
                route = self.route
                if self.harness == 'codex' and re.fullmatch(rb'\?[0-9a-f]{64}\n', line):
                    route = line[1:-1].decode('ascii')
                elif line != b'?\n':
                    raise ValueError('Malformed Learning admission signal')
                start = time.monotonic()
                self.worker.wait(route, alive=lambda: proc.poll() is None, ticket=ticket)

                self.worker.grant(self.send, route=route, alive=lambda: proc.poll() is None, ticket=ticket,
                                  admission=self.admission, prepare=None if self.grants else self.prepare)
                ticket.granted = True
                deadline += time.monotonic() - start
                self.grants += 1
        return max(0, deadline - time.monotonic())


@contextmanager
def client_lock(output):
    """Keep the empty lock alive in the native client even after the parent exits."""
    import fcntl

    path = output / '.preparation.lock'
    with path.open('xb') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield guard.fileno()
        finally:
            path.unlink(missing_ok=True)


def run(command, request, output, model, *, cwd, env, timeout):
    """Keep control and consent on the original thread, including nested evaluations."""
    from contextlib import nullcontext
    from scripts.learning_timing_background import launched
    from scripts.runtime import cancel_runner

    # Drain diagnostics without blocking an initializing runner on a full pipe.
    with (Channel(request['harness'], model, output) as channel, tempfile.TemporaryFile(mode='w+') as errors,
          client_lock(output) as guard, (nullcontext(_ticket.get()) if _ticket.get() else _slot()) as ticket):
        fd = channel.child.fileno()
        if _reservation.get() is not None:
            relative = output.relative_to(channel.worker.config['state'])
            channel.admission = str(relative), request['run_id']
        proc = subprocess.Popen([*command, f'--learning-dispatch-fd={fd}'], cwd=cwd, env=env,
                                stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True,
                                pass_fds=(fd, guard, ticket.fd))
        launched(request)

        try:
            remaining = channel.authorize(proc, timeout, ticket)
            proc.wait(timeout=remaining)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            channel.parent.close()
            cancel_runner(proc, output, request)
        except BaseException as error:
            channel.parent.close()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    cancel_runner(proc, output, request)
            if not channel.grants and isinstance(error, ConnectionError):
                raise Deferred('service_unavailable') from error
            raise
        errors.seek(0)
        return proc, errors.read(), channel.grants
