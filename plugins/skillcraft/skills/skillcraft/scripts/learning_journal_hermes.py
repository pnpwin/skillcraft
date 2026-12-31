"""Copy minimal task receipts, retaining the Hermes source identity across replay."""
from contextlib import closing
import re
import sqlite3

from scripts.learning_journal import DIGEST, ORIGINS, USAGE, _digest, _event, _id, _integer
from scripts.learning_journal_schema import VERSION, enabled, installed


def _profile(db):
    if installed(db):
        entry = db.execute('SELECT journal_id FROM outcome_schema WHERE id=1 AND version=?', (VERSION,)).fetchone()
        if entry and isinstance(entry[0], str) and re.fullmatch('[a-f0-9]{32}', entry[0]):
            return entry[0]
    return None


def _owner_matches(db, source, profile, *, claim=False):
    """Bind the journal once. A stale copy must not restore expired data."""
    scope = _digest(source.get('scope'), str(source['root']))
    owner = _digest(str(source['state']))
    if claim:
        db.execute('INSERT OR IGNORE INTO outcome_mirrors VALUES(?,?,?)', (scope, profile, owner))
    row = db.execute('SELECT owner FROM outcome_mirrors WHERE scope_id=? AND profile_id=?',
                     (scope, profile)).fetchone()
    return row is None or row[0] == owner


def reconcile_owner(db, hermes, source):
    """Reject copied journals before importing anything. Remove superseded receipts."""
    # The import also carries ordinary observations and scheduler stubs.
    # Honor an existing binding when outcome tracking is paused.
    if not installed(db):
        return True
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    profile = _profile(hermes) if hermes is not None else None
    if hermes is not None and installed(hermes) and not profile:
        raise ValueError('The selected Hermes outcome journal has no supported identity')
    # Even a rejected clone can displace an earlier journal at the same
    # authorized location. Retract that owner's old receipts before returning.
    accepted = not profile or _owner_matches(db, source, profile, claim=True)
    scope = _digest(source.get('scope'), str(source['root']))
    owner = _digest(str(source['state']))
    if profile and accepted:
        # An older profile had no journal ID. Adopt its existing stubs
        # at this location once, without replaying them as new activity.
        db.execute('UPDATE outcome_mirror_messages SET profile_id=? WHERE profile_id=?',
                   (profile, _digest('location', str(source['state']))))
    # Keep only the opaque enrollment binding after a journal is removed
    # or replaced. Native session IDs can be shared by unrelated profiles.
    for old, in db.execute("""SELECT profile_id FROM outcome_mirrors
                              WHERE scope_id=? AND owner=? AND profile_id!=?""",
                           (scope, owner, profile or '')).fetchall():
        db.execute("""DELETE FROM outcome_attempts WHERE origin='hermes_mirror'
                      AND task IN (SELECT id FROM outcome_tasks WHERE scope_id=? AND profile_id=?)""",
                   (scope, old))
    return accepted


def pending(db, config, session):
    """Retry only an approved session whose last completed pair was not committed."""
    from scripts.learning import config_for

    profile = _profile(db)
    if not config.get('auto_import') or not enabled(config) or not profile:
        return {}
    last = db.execute("""
        SELECT m.turn,a.id FROM messages m JOIN outcome_attempts a ON a.answer_seq=m.seq
        WHERE m.harness='hermes' AND m.session=? AND m.role='assistant' AND a.state='completed'
          AND a.origin='live' ORDER BY m.seq DESC LIMIT 1""", (session,)).fetchone()
    if not last or not isinstance(last[0], str) or not last[0] or len(last[0]) > 256:
        return {}
    target = config_for(config['root'], _clock_only=True)
    if not target or target['root'] != config['root'] or not enabled(target):
        return {}
    path = target['state'] / 'journal.sqlite'
    if path.resolve() != path or (path.exists() and not path.is_file()):
        return {}
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as shared:
            if installed(shared) and not _owner_matches(shared, config, profile):
                return {}
            if installed(shared) and shared.execute("""
                    SELECT 1 FROM outcome_attempts WHERE id=? AND origin='hermes_mirror'
                    AND user_seq IS NOT NULL AND answer_seq IS NOT NULL""", (last[1],)).fetchone():
                return {}
    return {'sync_pending': True, 'sync_pending_turn': last[0]}


def _hash(value):
    return value if isinstance(value, str) and DIGEST.fullmatch(value) else None


def _approved_reads(hermes, attempt, source, target):
    """Never infer a version from the file at import time."""
    from scripts.learning import same_approved_source, skill_source

    result = []
    for row in hermes.execute('SELECT * FROM outcome_reads WHERE attempt=?', (attempt,)):
        name = row['skill']
        src, dst = source['skills'].get(name), target['skills'].get(name)
        if not src or not dst or not same_approved_source(src, dst):
            return None
        identity = _digest(str(skill_source(target, dst)))
        if identity != row['source_id'] or not _hash(row['read_id']):
            return None
        basis = row['basis']
        if basis not in ('bound', 'snapshot', 'missing', 'unconfirmed'):
            return None
        version = _hash(row['version']) if basis in ('bound', 'snapshot') else None
        result.append((attempt, identity, name, version, row['read_id'], basis))
    return result


def shared_session(db, hermes, source, session):
    """Keep distinct profiles' message and retention anchors separate on ID collisions."""
    if not session or not installed(db):
        return session
    location = _digest('location', str(source['state']))
    profile = _profile(hermes) or location
    # The original message stubs may outlive their mirrored outcome. Keep
    # their ownership until deletion, even when all other receipts expire.
    alias = 'hermes-profile:' + _digest(profile, session)
    legacy = 'hermes-profile:' + _digest(location, session)
    owners = dict(db.execute("""
        SELECT DISTINCT m.session,x.profile_id FROM messages m
        JOIN outcome_mirror_messages x ON x.seq=m.seq
        WHERE m.harness='hermes' AND m.session IN (?,?,?)""", (session, alias, legacy)))
    for candidate in (alias, legacy):
        if owners.get(candidate) == profile:
            return candidate
    if owners.get(session, profile) == profile:
        return session
    if alias in owners:
        raise ValueError('The Hermes session cannot be attributed to one profile')
    return alias


def _bound_read(reads, row):
    from scripts.learning_outcomes import _mapping

    receipts = {(r[1], r[2], r[3]) for r in reads or () if r[3]}
    if len(receipts) == 1 and not row['reason']:
        receipt, = receipts
        if _mapping(row['bindings']) == {receipt[1]: receipt[2]}:
            return receipt
    return None


def _individual(event):
    return (event['kind'] == 'verdict' and event['origin'] in ('artifact', 'task_check')
            and event['event_id'] != _digest('joint', event['origin']))


def _input_receipt(hermes, event, read):
    """Match the original checked turn, not an output, message stub or session name."""
    from scripts.learning_outcomes import _mapping, artifact_checks, native_proof, task_input, verified_receipt
    from scripts.learning_task_receipts import report_evidence

    if not read:
        return None
    source, skill, version = read
    key = event['native_session'], event['native_turn']
    if event['origin'] == 'artifact':
        row = hermes.execute("""SELECT id,skill,version,kind,case_id,topic,details FROM observations
            WHERE id=? AND harness='hermes' AND session=? AND turn=?""", (event['observation_id'], *key)).fetchone()
        if (not row or (row['skill'], row['version'], row['kind']) != (skill, version, event['status'])
                or event['event_id'] != _digest('artifact', row['id'])):
            return None
        details = _mapping(row['details'])
        proof = native_proof(row, details)
        if not proof or not proof['input_hash'] or details.get('history_import') or details.get('historical_context'):
            return None
        identity = _digest(proof['input_hash'])
        inputs = source, version, _digest('approved_case', row['topic'], row['case_id']), identity, identity
        return inputs, (*artifact_checks(details), None)

    row = hermes.execute("""SELECT receipt FROM task_checks WHERE harness='hermes'
                            AND session=? AND turn=? AND status='verified'""", key).fetchone()
    receipt = _mapping(row[0]) if row else {}
    if (verified_receipt(receipt, {skill: version}) and event['event_id'] == _digest('task_check', receipt['writer'])
            and event['status'] == ('correction' if receipt.get('corrected') else 'success')):
        report = None
        if receipt.get('report') and event['artifact'] == receipt['result'].get('output'):
            report = _hash(report_evidence(hermes, ('hermes', *key), receipt))
        inputs = source, version, *task_input(receipt['result'])
        return inputs, (_digest('task', receipt['result']['checks']), report, receipt['report']['check'] if report else None)
    return None


def _save_inputs(db, inputs):
    """Optional extension of the existing journal. No input text or new verdicts."""
    db.execute("""CREATE TABLE IF NOT EXISTS outcome_mirror_inputs(
        event_seq INTEGER PRIMARY KEY, source_id TEXT NOT NULL, version TEXT NOT NULL,
        family TEXT NOT NULL, literal TEXT NOT NULL, normalized TEXT NOT NULL,
        automatic INTEGER NOT NULL DEFAULT 0)""")
    if not has_automatic_inputs(db):
        db.execute("ALTER TABLE outcome_mirror_inputs ADD COLUMN automatic INTEGER NOT NULL DEFAULT 0")
    db.execute("""CREATE TRIGGER IF NOT EXISTS outcome_mirror_input_removed AFTER DELETE ON outcome_events BEGIN
        DELETE FROM outcome_mirror_inputs WHERE event_seq=OLD.seq;
    END""")
    db.executemany("""INSERT INTO outcome_mirror_inputs
        SELECT seq,?,?,?,?,?,? FROM outcome_events WHERE attempt=? AND kind='verdict' AND event_id=?
        ON CONFLICT(event_seq) DO UPDATE SET
            family=excluded.family, literal=excluded.literal, normalized=excluded.normalized, automatic=excluded.automatic
        WHERE source_id=excluded.source_id AND version=excluded.version
          AND ((family,literal,normalized) != (excluded.family,excluded.literal,excluded.normalized)
               OR automatic < excluded.automatic)""", inputs)


def mirror_checks(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_checks'").fetchone():
        return {}
    return {seq: (criterion, _hash(report)) for seq, criterion, report in db.execute(
        'SELECT event_seq,criterion,report FROM outcome_mirror_checks') if _hash(criterion)}


def _sync_checks(db, checks, *, automatic=False):
    """Keep older positional input writers compatible. Only automatic sync can grant proof."""
    if not checks:
        return
    if automatic:
        db.execute("""CREATE TABLE IF NOT EXISTS outcome_mirror_checks(
            event_seq INTEGER PRIMARY KEY, criterion TEXT NOT NULL, report TEXT, receipt TEXT)""")
        for action in ('DELETE', 'UPDATE'):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS outcome_check_on_{action} AFTER {action} ON outcome_mirror_inputs
                BEGIN DELETE FROM outcome_mirror_checks WHERE event_seq=OLD.event_seq; END""")
    elif not db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_checks'").fetchone():
        return
    if not automatic:
        db.executemany("""UPDATE outcome_mirror_checks SET report=NULL,receipt=NULL
            WHERE criterion=? AND report IS NOT NULL AND (report,receipt) IS NOT (?,?) AND event_seq IN
                (SELECT seq FROM outcome_events WHERE attempt=? AND event_id=? AND kind='verdict')""", checks)
    db.executemany("""DELETE FROM outcome_mirror_checks WHERE criterion IS NOT ? AND event_seq IN
        (SELECT seq FROM outcome_events WHERE attempt=? AND event_id=? AND kind='verdict')""",
                   ((c, attempt, event) for c, _, _, attempt, event in checks))
    if automatic:
        db.executemany("""INSERT INTO outcome_mirror_checks
            SELECT e.seq,?,?,? FROM outcome_events e JOIN outcome_mirror_inputs i ON i.event_seq=e.seq
            WHERE e.attempt=? AND e.event_id=? AND e.kind='verdict' AND i.automatic=1
            ON CONFLICT(event_seq) DO UPDATE SET report=excluded.report, receipt=excluded.receipt
            WHERE (report,receipt) IS NOT (excluded.report,excluded.receipt)""", (c for c in checks if c[0]))


def has_automatic_inputs(db):
    return any(row[1] == 'automatic' for row in db.execute('PRAGMA table_info(outcome_mirror_inputs)'))


def mirror_inputs(db, focus):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_inputs'").fetchone():
        return {}
    query = "SELECT i.event_seq,i.source_id,i.version,i.family,i.literal,i.normalized FROM outcome_mirror_inputs i"
    if focus is not None:
        query += " JOIN outcome_events e ON e.seq=i.event_seq WHERE e.attempt=?"
    rows = db.execute(query, () if focus is None else (focus,))
    return {row[0]: row[1:] for row in rows if all(_hash(value) for value in row[1:])}


def _expire_verdicts(db, hermes, source, target, attempt):
    identities = mirror_inputs(db, attempt)
    checks = []
    for row in db.execute("SELECT * FROM outcome_events WHERE attempt=? AND kind='verdict'", (attempt,)).fetchall():
        event = hermes.execute("""
            SELECT e.*,a.reason,u.session AS native_session,u.turn AS native_turn,v.bindings
            FROM outcome_events e JOIN outcome_attempts a ON a.id=e.attempt
            JOIN messages u ON u.seq=a.user_seq JOIN messages v ON v.seq=a.answer_seq
            WHERE e.attempt=? AND e.kind='verdict' AND e.event_id=? AND e.origin=? AND e.status=?
              AND u.harness='hermes' AND v.harness='hermes' AND u.session=v.session AND u.turn=v.turn""",
                               (attempt, row['event_id'], row['origin'], row['status'])).fetchone()
        if event and not _individual(event):
            continue
        if event:
            read = _bound_read(_approved_reads(hermes, attempt, source, target), event)
            identity = _input_receipt(hermes, event, read)
            if identity and identities.get(row['seq'], identity[0]) == identity[0]:
                checks.append((*identity[1], attempt, row['event_id']))
                continue
        db.execute("DELETE FROM outcome_events WHERE seq=?", (row['seq'],))
    _sync_checks(db, checks)


def _copy_event(db, event, messages, retained):
    key, kind, origin, status = (event[k] for k in ('event_id', 'kind', 'origin', 'status'))
    attempt = event['attempt']
    if not _hash(key):
        return
    if kind == 'terminal' and origin == 'live' and status == 'completed':
        _event(db, attempt, key, kind, origin, status)
    elif kind == 'verdict' and origin in ('feedback', 'task_check', 'artifact'):
        if status not in ('success', 'failure', 'correction'):
            return
        review = event['review_seq']
        seq = None
        if origin == 'feedback':
            if review not in messages:
                return
            seq, reviewer, session = messages[review]
            if key != _digest('feedback', reviewer) or session != event['native_session']:
                return
            if seq is not None:
                db.execute("""UPDATE outcome_events SET review_seq=? WHERE attempt=? AND kind='verdict'
                              AND event_id=? AND origin='feedback' AND review_seq IS NULL""", (seq, attempt, key))
        _event(db, attempt, key, kind, origin, status, artifact=_hash(event['artifact']), review_seq=seq)
        retained.add((attempt, key))
    elif kind == 'action' and origin in ORIGINS:
        area, operation = event['area'], event['operation']
        if (status not in ('ok', 'error', 'unknown', 'denied', 'timeout', 'unavailable', 'conflict')
                or area not in ('file', 'tests', 'tool', 'git', 'data', 'wiki', 'issue', 'slides')
                or operation not in ('call', 'read', 'change', 'compute', 'check')):
            return
        _event(db, attempt, key, kind, origin, status, area=area, operation=operation,
               completed=int(event['completed'] == 1), retry_of=_hash(event['retry_of']))


def feedback_receipt(row, details):
    """Match the native review on both sides, independent of the import suffix."""
    return _digest(row['session'], row['turn'], details['review_turn'], row['kind'], row['skill'], row['version'],
                   row['excerpt'], details.get('prompt'), details.get('answer'))


def mirror_feedback(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_feedback'").fetchone():
        return set()
    return {tuple(row) for row in db.execute('SELECT attempt,receipt FROM outcome_mirror_feedback')}


def _sync_feedback(db, hermes, attempts, session, *, automatic=False):
    """A retained correction can outlive its source. Refresh only the verdict link."""
    from scripts.learning_outcomes import _mapping

    if not attempts:
        return
    prior = {pair for pair in mirror_feedback(db) if pair[0] in attempts}
    if not automatic and not prior:
        return
    present = set()
    if hermes.execute("SELECT 1 FROM sqlite_master WHERE name='observations'").fetchone():
        for row in hermes.execute("""
                SELECT a.id AS attempt,o.* FROM observations o
                JOIN messages m USING(harness,session,turn)
                JOIN outcome_attempts a ON a.answer_seq=m.seq
                JOIN messages r ON r.harness=o.harness AND r.session=o.session AND r.role='user'
                    AND r.turn=CASE WHEN json_valid(o.details) THEN json_extract(o.details,'$.review_turn') END
                WHERE o.harness='hermes' AND o.kind IN ('failure','correction') AND o.skill IS NOT NULL
                  AND (? IS NULL OR o.session=?) AND r.turn!=o.turn AND a.origin='live'
                  AND EXISTS (SELECT 1 FROM outcome_reads b WHERE b.attempt=a.id AND b.skill=o.skill
                      AND b.version=o.version AND b.basis IN ('bound','snapshot'))
                  AND NOT EXISTS (SELECT 1 FROM outcome_events e WHERE e.attempt=a.id AND e.kind='verdict'
                      AND e.origin='feedback' AND e.review_seq=r.seq)""", (session, session)):
            details = _mapping(row['details'])
            if (row['attempt'] in attempts and not details.get('ambiguous_use')
                    and not details.get('history_import') and not details.get('historical_context')):
                present.add((row['attempt'], feedback_receipt(row, details)))
    if prior - present:
        db.executemany("DELETE FROM outcome_mirror_feedback WHERE attempt=? AND receipt=?", prior - present)
    if automatic and present - prior:
        db.execute("""CREATE TABLE IF NOT EXISTS outcome_mirror_feedback(
            attempt TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY(attempt,receipt))""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS outcome_feedback_removed AFTER DELETE ON outcome_attempts
            BEGIN DELETE FROM outcome_mirror_feedback WHERE attempt=OLD.id; END""")
        db.executemany("INSERT INTO outcome_mirror_feedback VALUES(?,?)", present - prior)


def mirror(db, hermes, source, target, session, destination):
    """No new messages, bindings, scheduling, or publication evidence on this path."""
    if not installed(db):
        return
    profile = _profile(hermes)
    if destination:
        owner = profile or _digest('location', str(source['state']))
        db.execute("""INSERT OR IGNORE INTO outcome_mirror_messages
                      SELECT seq,? FROM messages WHERE harness='hermes' AND session=?""",
                   (owner, destination))
    if not profile:
        return
    scope = _digest(source.get('scope'), str(source['root']))
    previous = {row[0] for row in db.execute("""
        SELECT a.id FROM outcome_attempts a JOIN outcome_tasks t ON t.id=a.task
        WHERE t.profile_id=? AND t.scope_id=? AND a.origin='hermes_mirror'
          AND (? IS NULL OR t.session_id=?)""", (profile, scope, session, _id(session)))}
    from scripts.learning_timing_store import mirror as mirror_timing
    from scripts.learning_benefit_store import mirror as mirror_assessments

    if not enabled(source) or not enabled(target):
        # Pausing measurements stops new copies, never the expiry of old
        # receipts. Compare only the keys already held by this destination.
        mirror_timing(db, hermes, previous, expire_only=True)
        mirror_assessments(db, hermes, source, previous, expire_only=True)
        _sync_feedback(db, hermes, previous, session)
        for attempt in previous:
            if not hermes.execute("SELECT 1 FROM outcome_attempts WHERE id=? AND origin='live' "
                                  "AND state='completed'", (attempt,)).fetchone():
                db.execute("DELETE FROM outcome_attempts WHERE id=? AND origin='hermes_mirror'", (attempt,))
                continue
            _expire_verdicts(db, hermes, source, target, attempt)
        return
    copied, messages, retained = set(), {}, set()
    bound, inputs, checks = {}, [], []
    pairs = hermes.execute("""
        SELECT a.*,t.native_id,t.session_id,u.session,u.turn,v.bindings
        FROM outcome_attempts a JOIN outcome_tasks t ON t.id=a.task
        JOIN messages u ON u.seq=a.user_seq JOIN messages v ON v.seq=a.answer_seq
        WHERE t.scope_id=? AND t.profile_id=? AND t.harness='hermes' AND a.origin='live'
          AND a.state='completed' AND a.client='hermes' AND u.harness='hermes' AND v.harness='hermes'
          AND u.role='user' AND v.role='assistant' AND u.session=v.session AND u.turn=v.turn
          AND (? IS NULL OR u.session=?) ORDER BY v.seq""", (scope, profile, session, session))
    for row in pairs:
        attempt, task = row['id'], row['task']
        sid, tid = _id(row['session']), _id(row['turn'])
        if (not sid or not tid or sid != row['session_id'] or tid != row['turn_id'] or not _hash(task)
                or attempt != _digest(scope, profile, 'hermes', sid, tid) or not _integer(row['ordinal'])):
            continue
        reads = _approved_reads(hermes, attempt, source, target)
        if reads is None:
            continue
        shared = dict(db.execute("""SELECT role,seq FROM messages
            WHERE harness='hermes' AND session=? AND turn=?""", (destination, row['turn'])))
        user, answer = shared.get('user'), shared.get('assistant')
        db.execute('INSERT OR IGNORE INTO outcome_tasks VALUES(?,?,?,?,?,?)',
                   (task, scope, profile, 'hermes', sid, _hash(row['native_id'])))
        if not db.execute("""SELECT 1 FROM outcome_tasks WHERE id=? AND scope_id=? AND profile_id=?
                             AND harness='hermes' AND session_id=?""", (task, scope, profile, sid)).fetchone():
            continue
        reason = row['reason'] if row['reason'] in ('missing_snapshot', 'unbound_read') else None
        stats = [_integer(row[k]) for k in ('started_at_ms', 'finished_at_ms', *USAGE, 'tool_calls')]
        db.execute("""INSERT OR IGNORE INTO outcome_attempts(
            id,task,ordinal,user_seq,answer_seq,turn_id,client,origin,state,reason,started_at_ms,finished_at_ms,
            input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,tool_calls,skipped)
            VALUES(?,?,?,?,?,?,'hermes','hermes_mirror','completed',?,?,?,?,?,?,?,?,?)""",
                   (attempt, task, row['ordinal'], user, answer, tid, reason, *stats, _integer(row['skipped']) or 0))
        if not db.execute("""SELECT 1 FROM outcome_attempts WHERE id=? AND task=? AND origin='hermes_mirror'""",
                          (attempt, task)).fetchone():
            continue
        # A manual, evidence-only import may precede the live message sync.
        if user and answer:
            db.execute("""UPDATE outcome_attempts SET user_seq=?, answer_seq=?
                          WHERE id=? AND answer_seq IS NULL""", (user, answer, attempt))
        db.executemany('INSERT OR IGNORE INTO outcome_reads VALUES(?,?,?,?,?,?)', reads)
        bound[attempt] = _bound_read(reads, row)
        copied.add(attempt)
        messages[row['user_seq']] = user, attempt, row['session']
    mirror_timing(db, hermes, copied)
    # Keep feedback order across attempts even when all turns arrive together.
    if copied:
        for event in hermes.execute("""
                SELECT e.*,u.session AS native_session,u.turn AS native_turn
                FROM outcome_events e JOIN outcome_attempts a ON a.id=e.attempt
                JOIN messages u ON u.seq=a.user_seq
                WHERE u.harness='hermes' AND (? IS NULL OR u.session=?) ORDER BY e.seq""", (session, session)):
            if event['attempt'] not in copied:
                continue
            if _individual(event):
                identity = _input_receipt(hermes, event, bound.get(event['attempt']))
                if not identity:
                    continue
                # A later manual import can replace a verdict but cannot confer
                # automatic priority on its replacement, even on a linked turn.
                db.execute("""DELETE FROM outcome_events WHERE attempt=? AND event_id=? AND kind='verdict'
                              AND (origin!=? OR status!=? OR artifact IS NOT ?)""",
                           (event['attempt'], event['event_id'], event['origin'], event['status'],
                            _hash(event['artifact'])))
                inputs.append((*identity[0], int(bool(destination)), event['attempt'], event['event_id']))
                checks.append((*identity[1], event['attempt'], event['event_id']))
            _copy_event(db, event, messages, retained)
    if inputs:
        _save_inputs(db, inputs)
        _sync_checks(db, checks, automatic=bool(destination))
    _sync_feedback(db, hermes, copied, session, automatic=bool(destination))
    # A later import reflects removal of a source attempt or its proof. A
    # manual import has no shared message rows to supply a deletion trigger.
    db.executemany("DELETE FROM outcome_attempts WHERE id=? AND origin='hermes_mirror'",
                   ((attempt,) for attempt in previous - copied))
    for attempt in previous & copied:
        for event in db.execute("SELECT event_id FROM outcome_events WHERE attempt=? AND kind='verdict'",
                                (attempt,)).fetchall():
            if (attempt, event[0]) not in retained:
                db.execute("DELETE FROM outcome_events WHERE attempt=? AND kind='verdict' AND event_id=?",
                           (attempt, event[0]))
    mirror_assessments(db, hermes, source, copied)
