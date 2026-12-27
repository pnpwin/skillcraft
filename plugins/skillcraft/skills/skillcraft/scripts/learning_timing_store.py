"""Private request measurements. All references are local to the existing Learning journal."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
import time

from scripts import learning_timing as clock
from scripts.learning_journal_schema import enabled, installed


_VERSION = 1
_RECORDING = ContextVar('request_journal', default=(None, 'disabled', None))
_HEX = re.compile('[a-f0-9]{64}')
_LABEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._:/#-]{0,159}')
_CLIENTS = ('codex_cli', 'codex_desktop', 'codex', 'opencode', 'hermes')
_CODEX = ('codex_cli', 'codex_desktop')
# Keep each native event within one registered Codex hook lifetime of its receipt.
_HOOK_MS = 10_000
_OPERATIONS = ('turn', 'reflect', 'create', 'improve', 'judge', 'optimizer', 'trigger', 'quality',
               'periodic', 'comparison', 'update', 'evaluate', 'reflect-verify', 'other')
_SOURCES = {'item': 'learning_batch_items', 'after': 'after_turn_queue',
            'periodic': 'periodic_review_batches', 'observation': 'observations', 'evidence': 'evidence'}
_SCHEMA = (
    "CREATE TABLE request_schema (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL)",
    "CREATE TABLE request_starts (seq INTEGER PRIMARY KEY, boot TEXT, captured_ms INTEGER NOT NULL)",
    "CREATE TABLE request_routes (seq INTEGER PRIMARY KEY, resource TEXT, observed_at INTEGER NOT NULL)",
    """CREATE TRIGGER timing_route_removed AFTER DELETE ON request_starts BEGIN
        DELETE FROM request_routes WHERE seq=OLD.seq;
    END""",
    """CREATE TABLE request_queue (
       source TEXT NOT NULL, owner INTEGER NOT NULL, boot TEXT, queued_ms INTEGER NOT NULL,
       PRIMARY KEY(source, owner))""",
    """CREATE TABLE request_timings (
       id TEXT PRIMARY KEY, attempt TEXT UNIQUE, source TEXT NOT NULL, owner INTEGER, sample TEXT NOT NULL)""",
    "CREATE INDEX request_owners ON request_timings(source, owner)",
    """CREATE TABLE request_inputs (
       sample TEXT NOT NULL, source TEXT NOT NULL, owner INTEGER NOT NULL, PRIMARY KEY(sample,source,owner))""",
    "CREATE INDEX request_origins ON request_inputs(source,owner)",
    """CREATE TRIGGER timing_removed AFTER DELETE ON request_timings BEGIN
        DELETE FROM request_inputs WHERE sample=OLD.id;
    END""",
    """CREATE TRIGGER timing_attempt_removed AFTER DELETE ON outcome_attempts BEGIN
        DELETE FROM request_timings WHERE attempt=OLD.id;
    END""",
    """CREATE TRIGGER timing_message_removed AFTER DELETE ON messages BEGIN
        DELETE FROM request_starts WHERE seq=OLD.seq;
        DELETE FROM request_timings WHERE id IN (SELECT sample FROM request_inputs
                                                WHERE source='message' AND owner=OLD.seq);
    END""",
)


def _install(db, _count):
    for statement in _SCHEMA:
        db.execute(statement)
    db.execute('INSERT INTO request_schema VALUES (1,?)', (_VERSION,))


def _exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='request_schema'").fetchone()


def _counts(db):
    from scripts.learning_journal_schema import _counts as legacy_counts

    tables = ('tasks', 'attempts', 'reads', 'links', 'events', 'mirrors', 'mirror_messages')
    return legacy_counts(db) + tuple(db.execute('SELECT COUNT(*) FROM outcome_' + table).fetchone()[0]
                                     for table in tables)


_DEFINITIONS = {statement.split()[2]: statement for statement in _SCHEMA}
_OBJECTS = (*_DEFINITIONS, *_SOURCES.values(), *(f'timing_expire_{key}' for key in _SOURCES))
_CATALOG = "SELECT name FROM sqlite_master WHERE name IN (" + ','.join('?' for _ in _OBJECTS) + ")"


def _objects(db):
    return {row[0] for row in db.execute(_CATALOG, _OBJECTS)}


def _layout(db, *, writer=False):
    """Distinguish a fresh journal, an incomplete known version and an incompatible one."""
    names = _objects(db)
    if not names.intersection(_DEFINITIONS):
        return 'absent'
    try:
        if ('request_schema' not in names or not db.execute(
                'SELECT 1 FROM request_schema WHERE id=1 AND version=?', (_VERSION,)).fetchone()):
            return 'unsupported'
        # Older v1 journals still have usable completed receipts. Only the
        # writer needs to rehearse the additive live-route migration.
        missing = _DEFINITIONS.keys() - names
        if missing and (writer or missing - {'request_routes', 'timing_route_removed'}):
            return 'incomplete'
        # Compile one projection without reading a sample or any chat data.
        route_fields = ',r.seq,r.resource,r.observed_at' if 'request_routes' in names else ''
        route_table = ',request_routes r' if route_fields else ''
        db.execute(f"""SELECT s.seq,s.boot,s.captured_ms,q.source,q.owner,q.boot,q.queued_ms,
                        t.id,t.attempt,t.source,t.owner,t.sample,i.sample,i.source,i.owner{route_fields}
                        FROM request_starts s,request_queue q,request_timings t,request_inputs i{route_table}
                        LIMIT 0""")
        # One existence check covers all sources without expiry triggers.
        # Each SQL statement in an automatic scan needs a fresh grant.
        unguarded = tuple(kind for kind in _SOURCES if f'timing_expire_{kind}' not in names)
        if unguarded:
            slots = ','.join('?' for _ in unguarded)
            if db.execute(
                    f"""SELECT 1 FROM request_queue WHERE source IN ({slots}) UNION ALL
                        SELECT 1 FROM request_timings WHERE source IN ({slots}) UNION ALL
                        SELECT 1 FROM request_inputs WHERE source IN ({slots}) LIMIT 1""",
                    unguarded * 3).fetchone():
                return 'incomplete'
    except sqlite3.OperationalError:
        return 'unsupported'
    return 'ok'


def _repair(db, _count):
    """Restore missing v1 objects and expire only orphaned or untraceable measurements."""
    names = _objects(db)
    for name, statement in _DEFINITIONS.items():
        if name not in names:
            db.execute(statement)
    db.execute('DELETE FROM request_starts WHERE seq NOT IN (SELECT seq FROM messages)')
    db.execute('DELETE FROM request_routes WHERE seq NOT IN (SELECT seq FROM request_starts)')
    db.execute("""DELETE FROM request_timings WHERE source='turn' AND NOT EXISTS (
                     SELECT 1 FROM outcome_attempts WHERE id=request_timings.attempt)""")
    if 'request_inputs' not in names:
        # Without the link table no background receipt can establish its lifetime.
        db.execute("DELETE FROM request_timings WHERE source!='turn'")
    db.execute("DELETE FROM request_timings WHERE id IN (SELECT sample FROM request_inputs "
               "WHERE source='message' AND owner NOT IN (SELECT seq FROM messages))")
    for kind, table in _SOURCES.items():
        if table in names:
            _expire_with(db, kind)
        expired = f'AND owner NOT IN (SELECT id FROM {table})' if table in names else ''
        db.execute(f'DELETE FROM request_queue WHERE source=? {expired}', (kind,))
        db.execute(f'DELETE FROM request_timings WHERE source=? {expired}', (kind,))
        db.execute(f'DELETE FROM request_timings WHERE id IN (SELECT sample FROM request_inputs '
                   f'WHERE source=? {expired})', (kind,))
    db.execute('DELETE FROM request_inputs WHERE sample NOT IN (SELECT id FROM request_timings)')


def _ensure(db, *, create=True, check=None):
    from scripts.learning_journal_schema import _rehearse, migration

    installers = {'incomplete': _repair}
    if create:
        installers['absent'] = _install
    layout = _layout(db, writer=True)
    if layout in installers:
        with migration(db, check):
            if installer := installers.get(_layout(db, writer=True)):
                counts = _counts(db)
                filename = db.execute('PRAGMA database_list').fetchone()[2]
                if filename and any(counts):
                    _rehearse(Path(filename), counts, installer=installer, count_rows=_counts)
                installer(db, counts[0])
                if _counts(db) != counts:
                    raise sqlite3.DatabaseError('Learning journal changed during timing migration')
        layout = _layout(db, writer=True)
    return layout == 'ok'


def open_starts(db):
    """Read the v1 active window from one snapshot, independent of completed metrics."""
    db.execute('SAVEPOINT foreground_starts')
    try:
        names = _objects(db)
        if not {'request_schema', 'request_starts'} <= names or not db.execute(
                'SELECT 1 FROM request_schema WHERE id=1 AND version=?', (_VERSION,)).fetchone():
            return []
        if 'request_routes' not in names:
            return db.execute('SELECT seq,boot,captured_ms,NULL,NULL FROM request_starts').fetchall()
        return db.execute("""SELECT s.seq,s.boot,s.captured_ms,r.resource,r.observed_at
                             FROM request_starts s LEFT JOIN request_routes r ON s.seq=r.seq""").fetchall()
    finally:
        # An I/O error can roll back the transaction, including this savepoint.
        # Preserve its original result code for the caller's admission decision.
        if db.in_transaction:
            db.execute('RELEASE foreground_starts')


def _supported(db):
    return _layout(db) == 'ok'


@contextmanager
def recording(db, config, *, check=None):
    state = 'disabled'
    if installed(db):
        if enabled(config):
            state = 'ok' if _ensure(db, check=check) else 'unsupported_schema'
        elif _exists(db):
            # Source deletion still has to work while measurement is paused.
            _ensure(db, create=False, check=check)
    token = _RECORDING.set((db, state, check))
    try:
        yield
    finally:
        _RECORDING.reset(token)


def _state(db):
    current, state, _ = _RECORDING.get()
    return state if db is current else 'disabled'


def check_recording(db):
    """Keep the original worker and route approvals attached to this journal."""
    current, state, check = _RECORDING.get()
    if current is not db or state != 'ok':
        return False
    if check is not None:
        check()
    return True


def active(db):
    return _state(db) == 'ok'


def _tag(group, value):
    if not isinstance(value, str) or not _LABEL.fullmatch(value) or '://' in value or '..' in value:
        return None
    return sha256(f'skillcraft:{group}:{value}'.encode()).hexdigest()


def _opaque(value):
    return value if isinstance(value, str) and _HEX.fullmatch(value) else None


def clean(raw, usage, *, boot=None, outcome='unknown', labels=True):
    """Allow only counters and ordered instants. Never retain unknown fields or provider strings."""
    meta = raw if isinstance(raw, dict) else {}
    usage = usage if isinstance(usage, dict) else {}
    result = {k: clock.number(usage.get(k)) for k in clock.COUNTERS}
    cost = usage.get('cost_usd')
    if type(cost) in (float, int) and 0 <= cost < 2**63 and math.isfinite(cost):
        result['cost_usd'] = cost
    result.update(outcome=meta.get('outcome') if meta.get('outcome') in clock.OUTCOMES else outcome,
                  retries=clock.number(meta.get('retries')),
                  throttled=meta.get('throttled') if type(meta.get('throttled')) is bool else None)
    if labels:
        result.update(resource=_tag('provider', meta.get('provider')), model=_tag('model', meta.get('model')))
    domain = meta.get('clock')
    if domain in clock.CLOCKS:
        result['clock'] = domain
        if domain == 'monotonic':
            result['boot'] = _opaque(boot)
        start, end = clock.interval(meta)
        if start is not None or end is not None:
            result.update(start_ms=start, end_ms=end)
            first, last, marks = clock.stream(meta)
            if marks:
                # A millisecond value is enough to observe ordering. Repeated
                # deliveries at the same instant cannot establish a second switch.
                result['fragments_ms'] = list(dict.fromkeys(marks))
            else:
                result.update(first_text_ms=first, last_text_ms=last)
    return {k: v for k, v in result.items() if v is not None}


def _encode(row):
    return json.dumps(row, separators=(',', ':'), allow_nan=False)


def _delivery(start_row, end, raw):
    """Align V2 subscriber times without guessing an offset for process-relative timers."""
    if raw.get('clock') != 'wall' or not isinstance(observed := raw.get('delivery'), dict):
        return
    start, finish = clock.interval(observed)
    if start is None or finish is None:
        return
    lower = upper = 0
    if 'anchor_before_ms' in observed or 'anchor_after_ms' in observed:
        before = clock.number(observed.get('anchor_before_ms'))
        after = clock.number(observed.get('anchor_after_ms'))
        if before is None or after is None or not start <= before <= after:
            return
        # The synchronous user insert lies between the two process readings.
        # Flooring both clocks to milliseconds can cost one tick at either end.
        lower, upper = start_row - after - 1, start_row - before + 1
    if not 0 <= start + lower <= start_row or finish + lower > end:
        return
    if upper > lower:
        # A bound inferred from the rounded start does not constrain a
        # differently rounded end or fragment to that same millisecond.
        upper = min(upper, start_row - start + 1, end - finish + 1)
    row = {'start_ms': start + lower, 'end_ms': finish + lower, 'uncertainty_ms': upper - lower}
    marks, wall = clock.stream(observed)[2], clock.stream(raw)[2]
    if marks and wall and len(marks) == len(wall):
        row['fragments_ms'] = list(dict.fromkeys(t + lower for t in marks))
    return row


def _stamp():
    return [clock.now_ms(), time.time_ns() // 1_000_000, clock.now_ms()]


def codex_anchor(meta):
    """Return a temporary clock reference only for a newly opened, identified prompt."""
    client = meta.get('client')
    provider = _tag('provider', meta['timing'].get('provider'))
    if client in _CODEX and provider:
        return {'client': client, 'resource': provider, 'stamp': _stamp()}


def _codex_delivery(sample, raw):
    anchor = raw.get('request_anchor')
    if (not isinstance(anchor, dict) or sample.get('clock') != 'wall' or sample['outcome'] != 'completed'
            or anchor.get('client') != sample['client'] or not sample.get('resource')
            or anchor.get('resource') != sample['resource']):
        return
    prompt = anchor.get('stamp')
    start = sample.get('start_ms')
    finish = clock.number(raw.get('delivered_ms'))
    if (not isinstance(prompt, list) or len(prompt) != 3 or any(clock.number(n) is None for n in prompt)
            or start is None or finish is None or finish != sample.get('end_ms', finish)):
        return
    before, wall, after = prompt
    left, stop, right = _stamp()
    if (not sample['capture_start_ms'] <= before <= after <= sample['capture_end_ms'] <= left <= right
            or after - before > 1 or right - left > 1 or not start <= wall < finish <= stop
            or wall - start > _HOOK_MS or stop - finish > _HOOK_MS):
        return
    # Each paired reading bounds the offset, including a tick for rounding.
    # Disjoint bounds mean the clocks jumped. Keep both extremes for overlap.
    if max(before - wall, left - stop) - min(after - wall, right - stop) >= 2:
        return
    lower, upper = min(before - wall, left - stop) - 1, max(after - wall, right - stop) + 1
    # Never extrapolate back to task_started. A wall clock adjustment before
    # our first reading cannot move the beginning of a measured interval.
    return {'start_ms': wall + lower, 'end_ms': finish + lower, 'uncertainty_ms': upper - lower,
            'prompt_lag_ms': wall - start}


def _read_codex_delivery(row, raw):
    if (not isinstance(raw, dict) or row.get('clock') != 'wall' or 'start_ms' not in row
            or not row.get('resource') or row['outcome'] != 'completed'):
        return
    start, end = clock.interval(raw)
    width = clock.number(raw.get('uncertainty_ms'))
    lag = clock.number(raw.get('prompt_lag_ms'))
    # Two one-tick brackets, their possible gap and two rounding ticks.
    if (None in (start, end, width, lag, row.get('capture_start_ms'), row.get('capture_end_ms'))
            or not 2 <= width <= 5 or lag > _HOOK_MS
            or not row['capture_start_ms'] <= start + width < end <= row['capture_end_ms']
            or end + width > row['capture_end_ms'] + 1):
        return
    offset = start - (row['start_ms'] + lag)
    first, last, marks = clock.stream(row)
    if (('end_ms' in row and row['end_ms'] + offset != end)
            or any(t is not None and not start <= t + offset <= end for t in (first, last))):
        return
    # Reuse the native series instead of saving every text instant twice.
    delivery = {'start_ms': start, 'end_ms': end, 'uncertainty_ms': width}
    if marks:
        delivery['fragments_ms'] = [t + offset for t in marks]
    elif first is not None:
        delivery['first_text_ms'] = first + offset
    return delivery


def _read_delivery(raw, capture_start, capture_end):
    if not isinstance(raw, dict) or capture_start is None or capture_end is None:
        return
    start, end = clock.interval(raw)
    width = clock.number(raw.get('uncertainty_ms'))
    slack = 1 if width else 0
    if (start is None or end is None or width is None or start > capture_start or end > capture_end
            or start + width > capture_start + slack or end + width > capture_end + slack):
        return
    row = {'start_ms': start, 'end_ms': end, 'uncertainty_ms': width}
    if marks := clock.stream(raw)[2]:
        row['fragments_ms'] = marks
    return row


def _decode(data):
    """Validate mirrored and persisted rows too. A copied journal is not a trusted event producer."""
    try:
        source = json.loads(data)
    except (ValueError, RecursionError, TypeError):
        return None
    if not isinstance(source, dict) or source.get('client') not in _CLIENTS:
        return None
    kind = source.get('kind')
    if kind not in ('foreground', 'background') or source.get('operation') not in _OPERATIONS:
        return None
    row = clean(source, source, boot=source.get('boot'), labels=False)
    row.update(kind=kind, client=source['client'], operation=source['operation'])
    if kind == 'background' and source.get('admitted') is True and 'start_ms' in row:
        row['admitted'] = True
    if kind == 'background' and source.get('no_dispatch') is True and 'start_ms' not in row:
        row['no_dispatch'] = True
    for k in ('resource', 'model', 'capture_boot'):
        if value := _opaque(source.get(k)):
            row[k] = value
    for k in ('queued_ms', 'launch_ms', 'capture_start_ms', 'capture_end_ms', 'retry_number'):
        if (value := clock.number(source.get(k))) is not None:
            row[k] = value
    if kind == 'foreground' and row.get('capture_boot') and 'delivery' in source:
        delivery = None
        if row['client'] in _CODEX:
            delivery = _read_codex_delivery(row, source['delivery'])
        elif row['client'] == 'opencode':
            delivery = _read_delivery(source['delivery'], row.get('capture_start_ms'), row.get('capture_end_ms'))
        if delivery:
            row['delivery'] = delivery
    return row


def begin(db, seq, meta):
    if active(db) and isinstance(meta, dict) and meta.get('live') is True:
        inserted = db.execute('INSERT OR IGNORE INTO request_starts VALUES(?,?,?)',
                              (seq, clock.boot_id(), clock.now_ms())).rowcount
        if inserted:
            db.execute('INSERT OR REPLACE INTO request_routes VALUES(?,?,?)',
                       (seq, _tag('provider', meta.get('provider')), int(time.time())))
            return True
    return False


def discard(db, key):
    """Expire a previous live admission when its terminal arrives during a tracking pause."""
    if _supported(db):
        db.execute("""DELETE FROM request_starts WHERE seq=(
            SELECT seq FROM messages WHERE harness=? AND session=? AND turn=? AND role='user')""", key)


def finish(db, attempt, client, user, state, meta, *, direct):
    if not active(db) or not user:
        return
    row = db.execute('DELETE FROM request_starts WHERE seq=? RETURNING boot,captured_ms', (user,)).fetchone()
    raw = meta.get('timing')
    if not row or not direct or not isinstance(raw, dict) or raw.get('live') is not True:
        return
    boot = clock.boot_id()
    aligned = boot and row[0] == boot
    outcome = 'completed' if state == 'completed' else 'unknown'
    if raw.get('clock') == 'monotonic' and not aligned:
        raw = {**raw, 'clock': None}
    sample = clean(raw, meta.get('usage'), boot=boot, outcome=outcome)
    if state != 'completed' and sample['outcome'] == 'completed':
        sample['outcome'] = 'unknown'
    sample.update(kind='foreground', operation='turn', client=client)
    if aligned:
        end = clock.now_ms()
        if end >= row[1]:
            sample.update(capture_boot=boot, capture_start_ms=row[1], capture_end_ms=end)
            if client == 'opencode' and (delivery := _delivery(row[1], end, raw)):
                sample['delivery'] = delivery
            if client in _CODEX and (delivery := _codex_delivery(sample, raw)):
                sample['delivery'] = delivery
    db.execute("INSERT OR IGNORE INTO request_timings VALUES(?,?,'turn',NULL,?)",
               (attempt, attempt, _encode(sample)))


def mirror(db, hermes, copied, *, expire_only=False):
    """Import an existing receipt once, never timestamping the arrival of history."""
    if not copied or not (active(db) or _supported(db)):
        return
    layout = _layout(hermes)
    if expire_only or not active(db) or layout != 'ok':
        # The source is read-only. Check only the identities already held
        # here, never the contents of a paused or incompatible journal.
        present = 'request_timings' in _objects(hermes)
        if present and layout == 'unsupported':
            return
        exists = "SELECT 1 FROM request_timings WHERE attempt=? AND source='turn'"
        if present and layout != 'ok':
            try:
                hermes.execute(exists + ' LIMIT 0', (None,))
            except sqlite3.OperationalError:
                return
        db.executemany("DELETE FROM request_timings WHERE attempt=? AND source='turn'",
                       ((attempt,) for attempt in copied
                        if not present or not hermes.execute(exists, (attempt,)).fetchone()))
        return
    for attempt in copied:
        row = hermes.execute("SELECT CAST(sample AS BLOB) FROM request_timings WHERE attempt=? AND source='turn'",
                             (attempt,)).fetchone()
        sample = _decode(row[0]) if row else None
        if sample and sample['client'] == 'hermes' and sample['kind'] == 'foreground' and sample['operation'] == 'turn':
            db.execute("INSERT OR IGNORE INTO request_timings VALUES(?,?,'turn',NULL,?)",
                       (attempt, attempt, _encode(sample)))
        else:
            db.execute("DELETE FROM request_timings WHERE attempt=? AND source='turn'", (attempt,))


def _expire_with(db, source):
    table = _SOURCES[source]
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS timing_expire_{source} AFTER DELETE ON {table} BEGIN
        DELETE FROM request_queue WHERE source='{source}' AND owner=OLD.id;
        DELETE FROM request_timings WHERE source='{source}' AND owner=OLD.id;
        DELETE FROM request_timings WHERE id IN (SELECT sample FROM request_inputs
                                                WHERE source='{source}' AND owner=OLD.id);
    END""")


def queued(db, source, owner):
    if not active(db):
        return
    _expire_with(db, source)
    db.execute('INSERT OR IGNORE INTO request_queue VALUES(?,?,?,?)',
               (source, owner, clock.boot_id(), clock.now_ms()))


def status(db):
    if not active(db):
        return {'status': _state(db)}
    samples, names = [], {'resource': {}, 'model': {}}
    for data, in db.execute('SELECT CAST(sample AS BLOB) FROM request_timings ORDER BY rowid'):
        sample = _decode(data)
        if not sample:
            continue
        for key, labels in names.items():
            value = sample.get(key)
            if value:
                sample[key] = labels.setdefault(value, f'{key}_{len(labels) + 1}')
        samples.append(sample)
    result = clock.report(samples)
    from scripts.learning_codex_terminal import scoped_starts

    boot = clock.boot_id()
    pending = None
    if boot:
        pending = db.execute('SELECT COUNT(*) FROM request_starts WHERE boot=?', (boot,)).fetchone()[0]
        pending += sum(row[1] == boot for row in scoped_starts(db))
    result['pending_foreground'] = pending
    return result
