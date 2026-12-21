"""Additive, recoverable migration for the local outcome journal."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

VERSION = 1

# No changes to the schemas read by earlier releases. Statements run in the
# caller's transaction, including the triggers. executescript would commit it.
_SCHEMA = (
    """CREATE TABLE outcome_schema (
        id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
        journal_id TEXT NOT NULL, migrated_messages INTEGER NOT NULL)""",
    """CREATE TABLE outcome_mirrors (
        scope_id TEXT NOT NULL, profile_id TEXT NOT NULL, owner TEXT NOT NULL,
        PRIMARY KEY(scope_id,profile_id))""",
    """CREATE TABLE outcome_mirror_messages (
        seq INTEGER PRIMARY KEY, profile_id TEXT NOT NULL)""",
    "CREATE INDEX outcome_mirror_profiles ON outcome_mirror_messages(profile_id)",
    """CREATE TABLE outcome_tasks (
        id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, profile_id TEXT NOT NULL,
        harness TEXT NOT NULL, session_id TEXT NOT NULL, native_id TEXT)""",
    "CREATE INDEX outcome_sessions ON outcome_tasks(harness,session_id,profile_id)",
    """CREATE TABLE outcome_attempts (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, ordinal INTEGER NOT NULL,
        user_seq INTEGER, answer_seq INTEGER, turn_id TEXT NOT NULL,
        client TEXT NOT NULL, origin TEXT NOT NULL, state TEXT NOT NULL, reason TEXT,
        started_at_ms INTEGER, finished_at_ms INTEGER,
        input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
        tool_calls INTEGER, skipped INTEGER NOT NULL, duplicates INTEGER NOT NULL DEFAULT 0,
        UNIQUE(task,ordinal))""",
    "CREATE INDEX outcome_users ON outcome_attempts(user_seq)",
    "CREATE INDEX outcome_answers ON outcome_attempts(answer_seq)",
    """CREATE TABLE outcome_reads (
        attempt TEXT NOT NULL, source_id TEXT NOT NULL, skill TEXT NOT NULL,
        version TEXT, read_id TEXT NOT NULL, basis TEXT NOT NULL,
        PRIMARY KEY(attempt,source_id,read_id))""",
    """CREATE TABLE outcome_links (
        user_seq INTEGER PRIMARY KEY, target TEXT NOT NULL, verdict TEXT NOT NULL)""",
    "CREATE INDEX outcome_targets ON outcome_links(target)",
    """CREATE TABLE outcome_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, attempt TEXT NOT NULL, event_id TEXT NOT NULL,
        kind TEXT NOT NULL, origin TEXT NOT NULL, status TEXT NOT NULL,
        area TEXT, operation TEXT, completed INTEGER, retry_of TEXT, artifact TEXT,
        review_seq INTEGER, observation_id INTEGER, UNIQUE(attempt,kind,event_id))""",
    "CREATE INDEX outcome_reviews ON outcome_events(review_seq) WHERE review_seq IS NOT NULL",
    "CREATE INDEX outcome_proofs ON outcome_events(observation_id) WHERE observation_id IS NOT NULL",
    """CREATE TRIGGER outcome_message_removed AFTER DELETE ON messages BEGIN
        DELETE FROM outcome_mirror_messages WHERE seq=OLD.seq;
        DELETE FROM outcome_links WHERE user_seq=OLD.seq;
        DELETE FROM outcome_events WHERE review_seq=OLD.seq;
        DELETE FROM outcome_attempts WHERE user_seq=OLD.seq OR answer_seq=OLD.seq;
    END""",
    """CREATE TRIGGER outcome_attempt_removed AFTER DELETE ON outcome_attempts BEGIN
        DELETE FROM outcome_links WHERE target=OLD.id;
        DELETE FROM outcome_events WHERE review_seq=OLD.user_seq;
        DELETE FROM outcome_reads WHERE attempt=OLD.id;
        DELETE FROM outcome_events WHERE attempt=OLD.id;
        DELETE FROM outcome_tasks WHERE id=OLD.task AND NOT EXISTS (
            SELECT 1 FROM outcome_attempts WHERE task=OLD.task);
    END""",
    """CREATE TRIGGER outcome_observation_removed AFTER DELETE ON observations BEGIN
        DELETE FROM outcome_events WHERE observation_id=OLD.id;
    END""",
    """CREATE TRIGGER outcome_check_removed AFTER DELETE ON task_checks BEGIN
        DELETE FROM outcome_events WHERE origin='task_check' AND attempt IN (
            SELECT a.id FROM outcome_attempts a JOIN messages m ON m.seq=a.answer_seq
            WHERE m.harness=OLD.harness AND m.session=OLD.session AND m.turn=OLD.turn);
    END""",
    """CREATE VIEW outcome_results AS
       WITH history AS (
           SELECT a.task,COUNT(DISTINCT a.id) AS attempts,MAX(a.ordinal) AS last_attempt,
                  MIN(e.seq) AS first_seq,MAX(e.seq) AS last_seq,COUNT(e.seq) AS revision,
                  MAX(CASE WHEN e.status IN ('correction','failure') THEN 1 ELSE 0 END) AS corrected
           FROM outcome_attempts a LEFT JOIN outcome_events e ON a.id=e.attempt AND e.kind='verdict'
           WHERE a.state='completed' GROUP BY a.task)
       SELECT h.task,h.attempts,h.revision,COALESCE(f.status,'unknown') AS first_result,
              CASE WHEN l.status='correction' AND l.origin IN ('task_check','artifact') THEN 'success'
                   ELSE COALESCE(l.status,'unknown') END AS current_result,
              CASE WHEN h.revision=0 THEN NULL WHEN h.corrected OR h.last_attempt>1 THEN 0
                   WHEN f.status='success' THEN 1 END AS first_pass
       FROM history h LEFT JOIN outcome_events f ON f.seq=h.first_seq
                      LEFT JOIN outcome_events l ON l.seq=h.last_seq""",
)


def enabled(config):
    from scripts.learning_automation import options, permits

    if 'sessions' not in config.get('sources', ()) or not permits(config, 'capture'):
        return False
    policy = config.get('automation')
    return bool(policy is not None and not config.get('continuous_disabled')
                and options(policy, 'continuous_learning')['track_reuse_after_patch'])


def installed(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outcome_schema'").fetchone() is not None


def _install(db, messages):
    for statement in _SCHEMA:
        db.execute(statement)
    db.execute('INSERT INTO outcome_schema VALUES(1,?,lower(hex(randomblob(16))),?)', (VERSION, messages))
    # A legacy database rehearses both additive layouts on one backup.
    from scripts.learning_timing_store import _install as install_timings

    install_timings(db, messages)


def _counts(db):
    return tuple(db.execute('SELECT COUNT(*) FROM ' + name).fetchone()[0]
                 for name in ('messages', 'observations', 'evidence', 'task_checks'))


def _rehearse(path, counts, *, installer=_install, count_rows=_counts):
    # An unnamed SQLite backup is private to this process. It may spill to
    # disk but cannot outlive the migration or retain deleted source data.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as reader, \
            closing(sqlite3.connect('')) as backup:
        reader.backup(backup)
        installer(backup, counts[0])
        if count_rows(backup) != counts or backup.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise sqlite3.DatabaseError('Learning outcome journal backup verification failed')


@contextmanager
def migration(db, check):
    """Recheck a worker after any wait for the writer and before commit."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        if check is not None:
            check()
        yield
        if check is not None:
            check()


def ensure(db, config, *, check=None):
    """Run once with writers serialized, before the first capture transaction."""
    from scripts.learning_automation import permits

    # Session delivery IDs and exclusion receipts survive a pause in reuse
    # metrics. The writers of outcome rows still require enabled(config).
    if ('sessions' not in config.get('sources', ()) or config.get('automation') is None
            or not permits(config, 'capture')):
        return
    if not installed(db):
        with migration(db, check):
            if not installed(db):
                counts = _counts(db)
                filename = db.execute('PRAGMA database_list').fetchone()[2]
                if filename and any(counts):
                    _rehearse(Path(filename), counts)
                _install(db, counts[0])
                if _counts(db) != counts:
                    raise sqlite3.DatabaseError('Learning journal changed during migration')
    row = db.execute('SELECT version FROM outcome_schema WHERE id=1').fetchone()
    if not row or row[0] != VERSION:
        raise sqlite3.DatabaseError('Unsupported Learning outcome journal version')
