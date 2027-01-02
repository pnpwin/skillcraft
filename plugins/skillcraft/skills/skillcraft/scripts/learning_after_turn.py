"""Private queue and durable model-attempt budget for after-turn Reflect."""
from datetime import timedelta
import hashlib
import json
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS after_turn_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    witness TEXT NOT NULL UNIQUE,
    topic TEXT NOT NULL,
    row_ids TEXT NOT NULL,
    source_harness TEXT NOT NULL,
    source_session TEXT NOT NULL,
    source_turn TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','running','done')),
    batch_id INTEGER,
    attempt_batch_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS after_turn_attempts (
    witness TEXT PRIMARY KEY,
    reserved_at TEXT NOT NULL,
    batch_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS after_turn_attempts_reserved_at ON after_turn_attempts(reserved_at);
CREATE TABLE IF NOT EXISTS after_turn_admissions (
    witness TEXT PRIMARY KEY,
    batch_id INTEGER NOT NULL,
    reserved_at TEXT NOT NULL,
    output TEXT NOT NULL,
    run_id TEXT NOT NULL
);
"""

MAX_ATTEMPTS_PER_WINDOW = 100
WINDOW_SECONDS = 24 * 60 * 60
REPEATED_WITNESS_PREFIX = 'repeated-history:'
EXPERIENCE_WITNESS_PREFIX = 'verified-experience:'


def ensure_schema(db):
    from scripts.learning_scheduler_registry import inspected_schema_current

    if inspected_schema_current(db, SCHEMA):
        return
    for statement in SCHEMA.split(';'):
        if statement.strip():
            db.execute(statement)
    columns = {row[1] for row in db.execute('PRAGMA table_info(after_turn_queue)')}
    if 'attempt_batch_id' not in columns:
        db.execute('ALTER TABLE after_turn_queue ADD COLUMN attempt_batch_id INTEGER')


def _stamp(value):
    from scripts.learning_batch import _stamp as stamp

    return stamp(value)


def witness_key(row):
    """Use lesson content, not event identity/version, to collapse repeats."""
    from scripts.learning import prompt_key
    from scripts.learning_reflection import early_evidence

    try:
        details = json.loads(row['details'] or '{}')
    except (KeyError, TypeError, ValueError):
        details = {}
    details = details if isinstance(details, dict) else {}
    proof = details.get('proof') if isinstance(details.get('proof'), dict) else {}
    evidence = early_evidence(row) or {}
    authority = evidence.get('kind')
    proof_identity = [proof.get(key) for key in ('case_id', 'input_hash', 'artifacts')]
    # A stand-alone rule is explicitly trigger-independent; repeated teaching
    # of the same rule for the same topic/target is one lesson.
    prompt_identity = '' if authority == 'user_rule' else prompt_key(details.get('prompt', ''))
    feedback_identity = prompt_key(row['excerpt'] or '')
    if details.get('hermes_feedback_digest') and row['kind'] == 'correction' and row['harness'] == 'hermes':
        feedback_identity = details['hermes_feedback_digest']
    value = [row['kind'], str(row['topic'] or '').casefold().strip(), row['skill'], authority,
             prompt_identity, feedback_identity, proof_identity]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
def record_delivery(db, deliveries, witness, inserted):
    """Keep the original state of each attempted job for a periodic report."""
    if deliveries is None:
        return
    if inserted.rowcount:
        deliveries[inserted.lastrowid] = None
    elif row := db.execute('SELECT id,status FROM after_turn_queue WHERE witness=?', (witness,)).fetchone():
        deliveries.setdefault(row['id'], row['status'])


def enqueue_observations(db, rows, *, allowed_hermes_turns=None, now=None, reader=None, deliveries=None):
    """Queue newly created eligible observations; callers own the journal transaction."""
    from scripts.learning_reflection import early_evidence

    # Keep the original recording connection for timing receipts.
    if reader is None:
        reader = db
    ensure_schema(reader)
    queued = []
    allowed_hermes_turns = allowed_hermes_turns or set()
    stamp = _stamp(now)
    for row in rows:
        try:
            if not early_evidence(row):
                continue
            detail = json.loads(row['details'] or '{}')
            trigger_turn = (detail.get('review_turn') or detail.get('history_feedback_turn')
                            or row['turn']) if isinstance(detail, dict) else row['turn']
            if row['harness'] == 'hermes':
                if trigger_turn not in allowed_hermes_turns:
                    continue
            witness = witness_key(row)
            inserted = reader.execute(
                "INSERT OR IGNORE INTO after_turn_queue"
                "(witness,topic,row_ids,source_harness,source_session,source_turn,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,'pending',?,?)",
                (witness, row['topic'], json.dumps([int(row['id'])]), row['harness'], row['session'],
                 trigger_turn, stamp, stamp),
            )
            record_delivery(reader, deliveries, witness, inserted)
            if inserted.rowcount:
                from scripts import learning_timing_store as timing
                queued.append(reader.execute('SELECT * FROM after_turn_queue WHERE witness=?', (witness,)).fetchone())
                timing.queued(db, 'after', queued[-1]['id'])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
    return queued


def pending(db):
    ensure_schema(db)
    return db.execute("SELECT 1 FROM after_turn_queue WHERE status='pending' LIMIT 1").fetchone() is not None


def budget_resume_at(db, *, now=None):
    """Return the first free slot in the rolling window, or None if ready."""
    ensure_schema(db)
    from datetime import datetime
    current = datetime.fromisoformat(_stamp(now).replace('Z', '+00:00'))
    cutoff = _stamp(current - timedelta(seconds=WINDOW_SECONDS))
    row = db.execute('SELECT reserved_at FROM after_turn_attempts WHERE reserved_at > ? '
                     'ORDER BY reserved_at DESC LIMIT 1 OFFSET ?', (cutoff, MAX_ATTEMPTS_PER_WINDOW - 1)).fetchone()
    if row:
        return datetime.fromisoformat(row[0].replace('Z', '+00:00')) + timedelta(seconds=WINDOW_SECONDS)
    return None


def budget_available(db, *, now=None):
    return budget_resume_at(db, now=now) is None


def reserve_attempt(db, witness, batch_id, *, now=None, dispatch=False, admission=None, claim_reader=None):
    """Recheck the rolling budget under the writer lock at native admission."""
    from scripts import learning_dispatch

    reader = db if claim_reader is None else claim_reader
    ensure_schema(reader)
    # This transaction also serializes concurrent reservations from other hooks.
    # A new automatic retry already holds the writer. Keep its uncommitted
    # batch and queue changes reversible while checking the reservation.
    keep_writer = db.in_transaction and claim_reader is not None
    if db.in_transaction and not keep_writer:
        db.commit()
    try:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as error:
        # Another process can keep the journal busy past busy_timeout.
        # No write transaction or admission has happened in this caller.
        if (learning_dispatch.current() and
                getattr(error, 'sqlite_errorcode', 0) & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}):
            if claim_reader is not None:
                claim_reader.check()
            raise learning_dispatch.Deferred('journal_busy') from error
        raise
    # A busy writer can delay admission past the rolling window boundary.
    from datetime import datetime
    stamp = _stamp(now)
    current = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    cutoff = _stamp(current - timedelta(seconds=WINDOW_SECONDS))
    existing = reader.execute('SELECT 1 FROM after_turn_attempts WHERE witness=?', (witness,)).fetchone()
    if existing:
        if not keep_writer:
            reader.commit()
        return 'already_reserved'
    count = reader.execute('SELECT COUNT(*) FROM after_turn_attempts WHERE reserved_at > ?', (cutoff,)).fetchone()[0]
    if count >= MAX_ATTEMPTS_PER_WINDOW:
        if not keep_writer:
            reader.commit()
        return 'limit'
    if not dispatch and learning_dispatch.current() is not None:
        learning_dispatch.stage(witness, batch_id)
    else:
        db.execute('INSERT INTO after_turn_attempts(witness,reserved_at,batch_id) VALUES(?,?,?)',
                   (witness, stamp, batch_id))
        if dispatch and admission:
            # Bind the charge and the unissued input in the same commit.
            db.execute('INSERT OR REPLACE INTO after_turn_admissions VALUES(?,?,?,?,?)',
                       (witness, batch_id, stamp, *admission))
    if not keep_writer:
        reader.commit()
    return 'reserved'


def release_attempt(db, witness, batch_id, *, dispatch=False):
    """Release the reservation for a confirmed preflight without a model call."""
    from scripts import learning_dispatch

    if not dispatch and learning_dispatch.pending(witness, batch_id):
        learning_dispatch.clear()
        return
    db.execute('DELETE FROM after_turn_attempts WHERE witness=? AND batch_id=?', (witness, batch_id))
    if dispatch:
        db.execute('DELETE FROM after_turn_admissions WHERE witness=? AND batch_id=?', (witness, batch_id))


def status(db, *, now=None):
    from datetime import datetime
    current = datetime.fromisoformat(_stamp(now).replace('Z', '+00:00'))
    cutoff = _stamp(current - timedelta(seconds=WINDOW_SECONDS))
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = {'pending': 0, 'attempts_24h': 0, 'attempt_limit_24h': MAX_ATTEMPTS_PER_WINDOW, 'queue_ids': []}
    if 'after_turn_queue' in tables:
        result['pending'] = db.execute("SELECT COUNT(*) FROM after_turn_queue WHERE status='pending'").fetchone()[0]
        result['queue_ids'] = [row[0] for row in db.execute(
            "SELECT id FROM after_turn_queue WHERE status='pending' ORDER BY id LIMIT 20")]
    if 'after_turn_attempts' in tables:
        result['attempts_24h'] = db.execute('SELECT COUNT(*) FROM after_turn_attempts WHERE reserved_at > ?',
                                            (cutoff,)).fetchone()[0]
    return result
