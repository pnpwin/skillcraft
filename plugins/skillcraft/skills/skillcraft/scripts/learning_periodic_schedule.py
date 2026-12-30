"""Local deadline and durable batch state for opt-in periodic skill review."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json


SCHEMA = """
CREATE TABLE IF NOT EXISTS periodic_review_schedule (
    id INTEGER PRIMARY KEY CHECK(id=1),
    next_due_at TEXT,
    last_review_id INTEGER
);
CREATE TABLE IF NOT EXISTS periodic_review_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL CHECK(mode IN ('audit','improve')),
    status TEXT NOT NULL CHECK(status IN ('pending','running','handled')),
    forced INTEGER NOT NULL DEFAULT 0,
    source_harness TEXT,
    source_session TEXT,
    source_turn TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    report TEXT
);
CREATE INDEX IF NOT EXISTS periodic_review_batches_active
    ON periodic_review_batches(status,id);
"""

def _utc(value=None):
    if value is None:
        value = datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _stamp(value=None):
    return _utc(value).isoformat(timespec='seconds').replace('+00:00', 'Z')


def ensure_schema(db):
    for statement in SCHEMA.split(';'):
        if statement.strip():
            db.execute(statement)
    db.execute('INSERT OR IGNORE INTO periodic_review_schedule(id,next_due_at) VALUES (1,NULL)')


def _policy(config):
    automation = config.get('automation') or {}
    review = automation.get('periodic_review') if isinstance(automation, dict) else None
    return review if isinstance(review, dict) and review.get('enabled', True) else None


def active_batch(db):
    return db.execute(
        "SELECT * FROM periodic_review_batches WHERE status IN ('pending','running') ORDER BY id LIMIT 1"
    ).fetchone()


def approval_hash(config):
    """Selection excludes holdouts across the scope, including other skills."""
    grants = [config.get('approval'), config.get('automation_inputs')]
    return sha256(json.dumps(grants, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def waiting_for_runner(batch, config):
    """Keep the original cohort, but avoid waking a worker just to wait again."""
    from scripts.scheduler_opencode import snapshot_ready

    if not batch or not batch['report']:
        return False
    saved = json.loads(batch['report'])
    return (saved.get('status') == 'opencode_unavailable' and saved.get('policy_hash') == config['fingerprint']
            and saved.get('approval_hash') == approval_hash(config)
            and not snapshot_ready())


def _create(db, policy, *, now=None, forced=False, harness=None, session=None, turn=None):
    stamp = _stamp(now)
    cursor = db.execute(
        'INSERT INTO periodic_review_batches(mode,status,forced,source_harness,source_session,source_turn,created_at,updated_at) '
        "VALUES (?, 'pending', ?, ?, ?, ?, ?, ?)",
        (policy['mode'], int(forced), harness, session, turn, stamp, stamp),
    )
    from scripts import learning_timing_store as timing
    timing.queued(db, 'periodic', cursor.lastrowid)
    return db.execute('SELECT * FROM periodic_review_batches WHERE id=?', (cursor.lastrowid,)).fetchone()


def enqueue_completed_turn(db, config, harness, session, turn, *, now=None):
    """Persist a due batch on the first newly captured completed assistant turn."""
    policy = _policy(config)
    if policy is None:
        return False
    ensure_schema(db)
    if active_batch(db) is not None:
        return True
    schedule = db.execute('SELECT next_due_at FROM periodic_review_schedule WHERE id=1').fetchone()
    if schedule['next_due_at'] is not None and _utc(schedule['next_due_at']) > _utc(now):
        return False
    _create(db, policy, now=now, harness=harness, session=session, turn=turn)
    return True


def prepare(db, config, *, force=False, now=None, reader=None):
    """Return the durable active review, or create one when due/forced."""
    policy = _policy(config)
    if policy is None:
        if force:
            raise ValueError('Periodic review is not enabled for this project')
        return None
    if reader is None:
        reader = db
    ensure_schema(reader)
    batch = active_batch(reader)
    if batch is not None:
        return None if not force and waiting_for_runner(batch, config) else batch
    schedule = reader.execute('SELECT next_due_at FROM periodic_review_schedule WHERE id=1').fetchone()
    if not force and schedule['next_due_at'] is not None and _utc(schedule['next_due_at']) > _utc(now):
        return None
    if reader is not db:
        reader.check()
    if force and schedule['next_due_at'] is None:
        first_deadline = _stamp(_utc(now) + timedelta(days=policy['interval_days']))
        db.execute('UPDATE periodic_review_schedule SET next_due_at=? WHERE id=1', (first_deadline,))
    return _create(db, policy, now=now, forced=force)


def mark_running(db, review_id, *, now=None):
    db.execute("UPDATE periodic_review_batches SET status='running',updated_at=? WHERE id=? AND status!='handled'",
               (_stamp(now), review_id))


def mark_retryable(db, review_id, *, now=None):
    db.execute("UPDATE periodic_review_batches SET status='pending',updated_at=? WHERE id=? AND status!='handled'",
               (_stamp(now), review_id))


def mark_handled(db, review_id, config, report, *, now=None):
    """Preserve deferred cohorts and close completed reviews."""
    policy = _policy(config)
    if policy is None:
        return
    stamp = _stamp(now)
    batch = db.execute('SELECT forced FROM periodic_review_batches WHERE id=?', (review_id,)).fetchone()
    if batch is None:
        raise ValueError('Unknown periodic review ID')
    if report['status'] == 'opencode_unavailable':
        wait = {'status': report['status'], 'policy_hash': config['fingerprint'], 'approval_hash': approval_hash(config)}
        db.execute("UPDATE periodic_review_batches SET status='pending',updated_at=?,report=? WHERE id=?",
                   (stamp, json.dumps(wait), review_id))
        return
    payload = json.dumps(report, ensure_ascii=False, sort_keys=True, default=str)
    db.execute("UPDATE periodic_review_batches SET status='handled',updated_at=?,report=? WHERE id=?",
               (stamp, payload, review_id))
    if not batch['forced']:
        next_due = _stamp(_utc(now) + timedelta(days=policy['interval_days']))
        db.execute('UPDATE periodic_review_schedule SET next_due_at=?,last_review_id=? WHERE id=1',
                   (next_due, review_id))
    else:
        db.execute('UPDATE periodic_review_schedule SET last_review_id=? WHERE id=1', (review_id,))


def status(db, config, *, now=None):
    if _policy(config) is None:
        return None
    ensure_schema(db)
    schedule = db.execute('SELECT next_due_at,last_review_id FROM periodic_review_schedule WHERE id=1').fetchone()
    active = active_batch(db)
    last = None
    if schedule['last_review_id'] is not None:
        row = db.execute(
            'SELECT id,mode,status,forced,report FROM periodic_review_batches WHERE id=?',
            (schedule['last_review_id'],),
        ).fetchone()
        if row:
            try:
                report = json.loads(row['report'] or '{}')
            except (TypeError, ValueError):
                report = {}
            items = report.get('items', []) if isinstance(report, dict) else []
            items = items if isinstance(items, list) else []
            by_status = {}
            audit_harnesses = verification_harnesses = 0
            regression_count = applied_count = 0
            ab_calls = reflect_enqueued = reflect_duplicates = 0
            reflect_queue_status = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_status = item.get('status')
                if isinstance(item_status, str):
                    by_status[item_status] = by_status.get(item_status, 0) + 1
                audit = item.get('audit', {})
                verification = item.get('verification', {})
                if isinstance(audit, dict):
                    audit_harnesses += len(audit)
                if isinstance(verification, dict):
                    verification_harnesses += len(verification)
                regressions = item.get('regressions', [])
                regression_count += len(regressions) if isinstance(regressions, list) else 0
                applied_count += item_status == 'applied'
                ab_calls += item.get('ab_calls', 0) if type(item.get('ab_calls', 0)) is int else 0
                queue = item.get('reflect_queue', {})
                if isinstance(queue, dict):
                    reflect_enqueued += queue.get('enqueued', 0) if type(queue.get('enqueued', 0)) is int else 0
                    reflect_duplicates += queue.get('duplicates', 0) if type(queue.get('duplicates', 0)) is int else 0
                    queue_status = queue.get('status')
                    if isinstance(queue_status, str):
                        reflect_queue_status[queue_status] = reflect_queue_status.get(queue_status, 0) + 1
            last = {
                'review_id': row['id'], 'mode': row['mode'], 'batch_status': row['status'],
                'status': report.get('status') if isinstance(report, dict) else None,
                'report_html': report.get('report_html') if isinstance(report, dict) else None,
                'items': len(items), 'by_status': by_status,
                'phases': {'audit_harnesses': audit_harnesses,
                           'verification_harnesses': verification_harnesses},
                'quality': {'regressions': regression_count, 'applied': applied_count},
                'ab_calls': ab_calls,
                'reflect_queue': {'enqueued': reflect_enqueued, 'duplicates': reflect_duplicates,
                                  'by_status': reflect_queue_status},
            }
    recent = db.execute(
        'SELECT id,mode,status,forced,source_harness,created_at,updated_at FROM periodic_review_batches '
        'ORDER BY id DESC LIMIT 10'
    ).fetchall()
    current = _utc(now)
    return {
        'mode': _policy(config)['mode'],
        'interval_days': _policy(config)['interval_days'],
        'include_existing': _policy(config).get('include_existing', True),
        'max_skills_per_batch': _policy(config)['max_skills_per_batch'],
        'next_due_at': schedule['next_due_at'],
        'due': schedule['next_due_at'] is None or _utc(schedule['next_due_at']) <= current,
        'last_review_id': schedule['last_review_id'],
        'active_review_id': active['id'] if active else None,
        'active_status': active['status'] if active else None,
        'last_review': last,
        'batches': [dict(row) for row in reversed(recent)],
    }
