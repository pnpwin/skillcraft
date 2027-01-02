"""Bind existing Reflect work to a current first-pass problem, without a second queue."""
import json
from contextlib import contextmanager, nullcontext

from scripts.learning_after_turn import EXPERIENCE_WITNESS_PREFIX, witness_key
from scripts.learning_automation import permits
from scripts.learning_journal import _digest


def _table(db, name='learning_repair_jobs'):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def reference(problem):
    ref = {key: problem[key] for key in ('problem_id', 'source_id', 'version', 'name', 'defect', 'evidence_hash')}
    if problem.get('recurrence'):
        ref['recurrence'] = problem['recurrence']
    return ref


def repeat_witness(problem):
    """Reserve a repeat on the shared rolling budget when there is no early queue witness."""
    if problem and problem.get('recurrence'):
        return 'repair:' + _digest(*_key(problem))
    return None


def repeat_wait(db, problem):
    if not repeat_witness(problem):
        return None
    from scripts.learning_after_turn import status

    budget = status(db)
    if budget['attempts_24h'] >= budget['attempt_limit_24h']:
        return 'attempt_budget'
    return None


def optimizer_attempt(config, db, entry, attempt, run):
    """Only a fresh periodic repeat needs a new slot. Audits and saved proposals do not."""
    from scripts.learning_after_turn import release_attempt, reserve_attempt
    from scripts.learning_dispatch import Deferred
    from scripts.learning_retries import release_unstarted_attempt, retry_policy
    from scripts.runtime import ModelLaunchDenied

    witness = repeat_witness(entry.get('problem'))
    if not witness:
        return run()
    batch = entry['review_id']
    with retry_policy(config, db, batch, witness):
        state = reserve_attempt(db, witness, batch)
        if state == 'limit':
            raise Deferred('deferred_budget')
        if state != 'reserved':
            raise ValueError('This repair has already received an optimizer attempt')
        try:
            result = run()
        except ModelLaunchDenied as error:
            if not error.previous_attempts:
                release_attempt(db, witness, batch)
            raise
        if result.get('status') == 'preflight_error':
            release_unstarted_attempt(db, witness, batch, attempt)
        return result


def _support(facts):
    return [f for f in facts if f['role'] == 'current'
            and f['basis'] in ('independently_checked_failure', 'repeated_problem')]


def _primary(db, problem):
    return observation_ids(db, problem['name'], problem['version'], _support(problem['evidence']))


def _feedback_copies(db, name, version, repair, facts):
    """A repeated prompt alone does not identify a repeated correction."""
    from scripts.learning_observations import LEGACY_EXCERPT_LIMIT
    from scripts.learning_outcomes import _mapping
    from scripts.learning_repair_history import _family

    families, inputs = set(repair['families']), set(repair['excluded_inputs'])
    current = {i: (f['client'], f['profile_id']) for f in facts
               if f['role'] == 'current' and not f['task_check'] and 'correction' in f['verdicts']
               and f['input_id'] in inputs and _family(f) in families for i in f['observation_ids']}
    if not current or not (job := _job(db, repair)) or not (queued := _queued_inputs(db, job)):
        return set()

    def correction(row):
        details = _mapping(row['details'])
        texts = details.get('prompt'), details.get('answer'), row['excerpt']
        # Mirrored Hermes observations have their own attempt links and
        # profile aliases. Only checked mirrors can identify a task family.
        if row['kind'] != 'correction' or details.get('hermes_attempt'):
            return None
        if all(isinstance(s, str) and 0 < len(s) < LEGACY_EXCERPT_LIMIT for s in texts):
            return _digest(*texts, row['case_id'], details.get('check'), details.get('recovered_tools', []))

    # A job can also own supporting signals that were never used for training.
    # Match the actual request and its original receipt, including any late edits.
    binding = json.loads(job['receipt'])
    previous = db.execute("""
        SELECT o.*,a.client,t.profile_id FROM observations o
        JOIN messages m USING(harness,session,turn)
        JOIN outcome_attempts a ON a.answer_seq=m.seq
        JOIN outcome_tasks t ON t.id=a.task
        WHERE o.id IN (SELECT value FROM json_each(?)) AND m.role='assistant'
          AND o.skill=? AND o.version=? AND a.origin='live' AND a.state='completed'
          AND EXISTS (SELECT 1 FROM outcome_reads r WHERE r.attempt=a.id AND r.skill=o.skill
                      AND r.version=o.version AND r.source_id=? AND r.basis IN ('bound','snapshot'))
        ORDER BY o.id""",
        (queued['row_ids'], name, binding['version'], repair['source_id'])).fetchall()
    if _receipt(db, previous) != binding.get('inputs'):
        return set()
    known = {(r['client'], r['profile_id'], key) for r in previous if (key := correction(r))}
    return {r['id'] for r in _observations(db, current)
            if r['skill'] == name and r['version'] == version
            and (*current[r['id']], correction(r)) in known}


def repair_exclusions(db, name, version, result, *, recurring, repair=None):
    """Reserve shared feedback once for all consumers, including a resumed ordinary plan."""
    held, copies = _observation_links(db, name, version, result.get('withheld', ()))
    if repair and repair['status'] != 'superseded':
        held.update(_feedback_copies(db, name, version, repair, result.get('evidence', ())))
    if recurring and result['risk']:
        # A confirmed recurrence owns its primary feedback. A duplicate
        # on another profile is neither fresh ordinary work nor a new owner.
        _, claimed = _observation_links(db, name, version, _support(result.get('evidence', ())))
        copies.update(claimed)
    return sorted(held | copies)


def observation_ids(db, name, version, support):
    primary, _ = _observation_links(db, name, version, support)
    return primary


def _observation_links(db, name, version, support):
    ids = {i for fact in support for i in fact['observation_ids']}
    copies = set()
    mirrors = {f['attempt_id']: f['verdicts'] for f in support if f['client'] == 'hermes' and f['profile_id']}
    if mirrors:
        from scripts.learning_observations import hermes_attempts

        for i, kind, details in db.execute("""SELECT id,kind,details
                FROM observations WHERE harness='hermes' AND skill=? AND version=? AND json_valid(details)
                AND kind IN ('failure','correction','success')""", (name, version)):
            links = hermes_attempts(json.loads(details))
            if kind in mirrors.get(next(links, None), ()):
                ids.add(i)
            elif any(kind in mirrors.get(attempt, ()) for attempt in links):
                copies.add(i)
    return ids, copies - ids


def _key(problem):
    return problem['problem_id'], problem['evidence_hash']


def _job(db, problem):
    if _table(db):
        return db.execute("""SELECT * FROM learning_repair_jobs WHERE problem_id=? AND evidence_hash=?
            AND (queue_id IS NOT NULL OR batch_item_id IS NOT NULL)""", _key(problem)).fetchone()


def _queued_inputs(db, job):
    if job['batch_item_id']:
        return db.execute('SELECT row_ids FROM learning_batch_items WHERE id=?', (job['batch_item_id'],)).fetchone()
    return db.execute('SELECT row_ids FROM after_turn_queue WHERE id=?', (job['queue_id'],)).fetchone()


def queue_states(db, problem_ids):
    """Snapshot only the selected problems' jobs before review can retire or resume them."""
    if not problem_ids or not _table(db):
        return []
    return [list(row) for row in db.execute("""SELECT q.id,q.status FROM learning_repair_jobs j
        JOIN after_turn_queue q ON q.id=j.queue_id
        WHERE j.problem_id IN (SELECT value FROM json_each(?)) ORDER BY q.id""", (json.dumps(problem_ids),))]


def blocked(config, problem, *, before_exchange=True):
    from scripts.learning import skill_source
    from scripts.learning_curator import pinned_source

    policy = config.get('automation') or {}
    settings = config.get('skills', {}).get(problem['name'])
    if (not settings or not permits(config, 'background') or not policy.get('reflect')
            or not policy.get('improve') or settings.get('auto_apply') is False):
        return 'improvement_disabled'
    if before_exchange and pinned_source(config['root'], skill_source(config, settings)):
        return 'pinned'
    return None


def describe(db, problems):
    """Report the actual queue state. Reading never creates a table or claims work."""
    if not problems:
        return
    jobs = {}
    if _table(db):
        for row in db.execute("""SELECT j.problem_id,j.evidence_hash,j.queue_id,j.batch_item_id,q.status,j.reason
                FROM learning_repair_jobs j LEFT JOIN after_turn_queue q ON q.id=j.queue_id"""):
            jobs[_key(row)] = row
    budget = None
    for problem in problems:
        if problem['state'] != 'confirmed':
            continue
        row = jobs.get(_key(problem))
        if not row:
            problem['improve'] = {'status': 'pending_review'}
        elif row['reason']:
            problem['improve'] = {'status': 'deferred', 'reason': row['reason']}
        elif row['batch_item_id']:
            state = db.execute('SELECT status FROM learning_batch_items WHERE id=?', (row['batch_item_id'],)).fetchone()
            problem['improve'] = {'status': state[0] if state else 'unknown', 'batch_item_id': row['batch_item_id']}
        else:
            problem['improve'] = {'status': row['status'], 'queue_id': row['queue_id']}
            if row['status'] == 'pending':
                from scripts.learning_after_turn import status

                budget = budget or status(db)
                if budget['attempts_24h'] >= budget['attempt_limit_24h']:
                    problem['improve']['reason'] = 'attempt_budget'
        if problem['improve']['status'] in ('pending', 'pending_review') and (reason := repeat_wait(db, problem)):
            problem['improve'].update(reason=reason)


def _record(db, problem, *, job=None, reason=None, owned=()):
    if not _table(db, 'after_turn_queue'):
        from scripts.learning_after_turn import ensure_schema

        ensure_schema(db)
    db.execute("""CREATE TABLE IF NOT EXISTS learning_repair_jobs (
        problem_id TEXT NOT NULL, evidence_hash TEXT NOT NULL, queue_id INTEGER UNIQUE, batch_item_id INTEGER UNIQUE,
        receipt TEXT, reason TEXT, owned TEXT NOT NULL, PRIMARY KEY(problem_id,evidence_hash))""")
    db.execute("""INSERT INTO learning_repair_jobs VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(problem_id,evidence_hash) DO UPDATE SET queue_id=excluded.queue_id,
        batch_item_id=excluded.batch_item_id,receipt=excluded.receipt,reason=excluded.reason,owned=excluded.owned
        WHERE learning_repair_jobs.queue_id IS NULL AND learning_repair_jobs.batch_item_id IS NULL
        AND (excluded.queue_id IS NOT NULL OR excluded.batch_item_id IS NOT NULL
            OR learning_repair_jobs.reason IS NOT excluded.reason)""",
               (*_key(problem), (job or {}).get('queue_id'), (job or {}).get('batch_item_id'),
                json.dumps(job) if job else None, reason, json.dumps(sorted(owned))))


def retire(db, problems):
    """Retract only unstarted work. Running work rechecks its binding at use."""
    if not _table(db):
        return
    for problem in problems:
        if withheld := withheld_ids([problem]):
            _settle_overlaps(db, 0, withheld)
        db.execute("""UPDATE learning_repair_jobs SET reason='problem_changed'
            WHERE problem_id=? AND (evidence_hash<>? OR ?) AND reason IS NOT 'problem_changed'
            AND queue_id IN (SELECT id FROM after_turn_queue WHERE status='pending'
                AND attempt_batch_id IS NULL AND batch_id IS NULL)""",
                   (*_key(problem), problem['state'] != 'confirmed'))
        db.execute("""UPDATE after_turn_queue SET status='done' WHERE status='pending' AND id IN
            (SELECT queue_id FROM learning_repair_jobs WHERE problem_id=? AND reason='problem_changed')""",
                   (problem['problem_id'],))


def selection(db, config, rows):
    """Partition scheduled topics before unrelated feedback can occupy the same slot."""
    ids = set()
    owners = {}
    retired = set()
    if _table(db):
        for value, bound in db.execute("""SELECT s.value, j.queue_id IS NOT NULL OR j.batch_item_id IS NOT NULL
                FROM learning_repair_jobs j JOIN json_each(j.owned) s"""):
            (ids if bound else retired).add(value)
    sources = {}
    feedback = ('correction', 'success') if _table(db, 'learning_problems') else ('correction',)
    for row in rows:
        if row['id'] not in ids and row['kind'] in feedback and row['skill']:
            sources.setdefault((row['skill'], row['version']), []).append(row)
    if sources:
        for key, problem in confirmed(db, config, withheld=ids).items():
            if key in sources:
                primary = _primary(db, problem)
                if _job(db, problem) or blocked(config, problem) or repeat_wait(db, problem):
                    ids.update(primary)
                else:
                    ids.update(primary & _handled(db, sources[key]))
                    ref = dict(reference(problem), selected_ids=sorted(primary))
                    owners.update((i, ref) for i in primary)
    # Unclaimed feedback that lost its target can be considered again
    # only as part of a newly confirmed problem, never as an ordinary topic.
    return ids | (retired - owners.keys()), owners


def unreserved_evidence(db, rows, *, config=None):
    """Keep the ordinary optimizer from spending again on the same receipts."""
    from scripts.learning_observations import evidence_witnesses
    from scripts.learning_periodic import _same_finding

    if not rows or not (_table(db) or _table(db, 'learning_problems')):
        return rows
    mirrors = {(r['origin'], r['witness']): r for r in rows if r['origin'] in ('session', 'tool_check')}
    if not mirrors:
        return rows
    name, version = rows[0]['skill'], rows[0]['version']
    repeated = set()
    if config and name in config.get('skills', {}):
        # A repeat can be waiting for budget even before it owns a queue
        # item. Its mirror may not route around the wait as ordinary work.
        local = dict(config, skills={name: config['skills'][name]})
        problem = confirmed(db, local, withheld=repeated).get((name, version))
        if problem and problem.get('recurrence'):
            repeated.update(_primary(db, problem))
    if _table(db):
        repeated.update(r[0] for r in db.execute("""SELECT s.value FROM learning_repair_jobs j
            JOIN json_each(j.owned) s WHERE j.queue_id IS NOT NULL OR j.batch_item_id IS NOT NULL"""))
    owned = set()
    for row in db.execute("""SELECT * FROM observations WHERE skill=? AND version=?
            AND id IN (SELECT value FROM json_each(?))""", (name, version, json.dumps(sorted(repeated)))):
        for key in evidence_witnesses(row):
            if _same_finding(row, mirrors.get(key)):
                owned.add(mirrors[key]['id'])
    return [r for r in rows if r['id'] not in owned]


def _handled(db, rows):
    from scripts.learning_observations import evidence_witnesses
    from scripts.learning_periodic import _observation_receipt, _same_finding

    if not rows:
        return set()
    used = {}
    if _table(db, 'learning_periodic_used'):
        used = dict(db.execute("""SELECT observation_id,receipt FROM learning_periodic_used
            WHERE observation_id IN (SELECT value FROM json_each(?))""", (json.dumps([r['id'] for r in rows]),)))
    consumed = {(r['origin'], r['witness']): r for r in db.execute(
        """SELECT * FROM evidence WHERE skill=? AND version=? AND consumed=1
           AND origin IN ('session','tool_check')""", (rows[0]['skill'], rows[0]['version']))}
    return {r['id'] for r in rows if used.get(r['id']) == _observation_receipt(r)
            or any(_same_finding(r, consumed.get(k)) for k in evidence_witnesses(r))}


def withheld_ids(problems):
    return {i for p in problems for i in p.get('repair', {}).get('withheld_observation_ids', ())}


def periodic_withheld(db, repairs, *, claimed=()):
    """Translate both forms of the same receipt before limiting or ranking a cohort."""
    from scripts.learning_observations import evidence_witnesses
    from scripts.learning_periodic import _same_finding

    ids = {i for repair in repairs for i in repair.get('withheld_observation_ids', ())}
    ids.update(claimed)
    if not ids:
        return set()
    excluded = {f'observation:{i}' for i in ids}
    for row in _observations(db, ids):
        if row['case_id']:
            excluded.add(f"case:{row['case_id']}")
        for origin, witness in evidence_witnesses(row):
            receipt = db.execute("SELECT * FROM evidence WHERE witness=? AND origin=? AND skill=? AND version=?",
                                 (witness, origin, row['skill'], row['version'])).fetchone()
            if _same_finding(row, receipt):
                excluded.add(f"evidence:{receipt['id']}")
    return excluded


def current_withheld(db, config, name, *, repair=None, candidate=None):
    """Recheck a late task receipt even when the frozen plan had no known repeat."""
    from scripts.learning_problems import for_skill

    if not repair and not _table(db, 'learning_problems'):
        return set()
    problems = for_skill(db, config, name, pending=candidate)
    if repair and not _confirmed(problems, repair):
        raise ValueError('The confirmed problem changed during periodic improvement')
    # A late check can also promote a weak signal to a confirmed recurrence.
    # Only its designated job may then spend the next repair attempt.
    claimed = set()
    if not repair:
        for problem in problems.values():
            if problem.get('recurrence') and problem['state'] == 'confirmed':
                claimed.update(_primary(db, problem))
    return periodic_withheld(db, [p['repair'] for p in problems.values() if p.get('repair')], claimed=claimed)


def confirmed(db, config, *, withheld=None):
    from scripts import learning_problems

    problems = learning_problems.status(db, config)['problems']
    if withheld is not None:
        withheld.update(withheld_ids(problems))
    return {(p['name'], p['version']): p for p in problems if p['state'] == 'confirmed'}


def current(db, config, ref, *, candidate=None):
    from scripts.learning_problems import for_skill

    return _confirmed(for_skill(db, config, ref['name'], pending=candidate), ref)


def _confirmed(problems, ref):
    p = problems.get(ref['problem_id'])
    if (p and p['state'] == 'confirmed' and p.get('recurrence') == ref.get('recurrence')
            and all(ref.get(k) == v for k, v in reference(p).items())):
        return p
    return None


def _observations(db, ids):
    return db.execute('SELECT * FROM observations WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id',
                      (json.dumps(sorted(ids)),)).fetchall()


def trains_on_problem(db, problem, signals):
    """A reproduced regression can be unrelated to the defect that raised priority."""
    return any(row['case_id'] in signals for row in _observations(db, _primary(db, problem)))


def _receipt(db, rows):
    from scripts.learning_observations import with_hermes_note

    fields = ('id', 'witness', 'skill', 'version', 'kind', 'topic', 'excerpt', 'details',
              'case_id', 'independent', 'harness', 'session', 'turn')
    return _digest([tuple(row[k] for k in fields) for row in (with_hermes_note(db, r) for r in rows)])


def _eligible_jobs(db, config, problem, primary):
    from scripts.learning_reflection import early_evidence, _holdout_cases, _without_holdout, _key as lesson_key

    if not primary or not _table(db, 'after_turn_queue'):
        return [], []
    # A new fact may change the problem without supplying an instruction.
    # Retain a previous unspent input only while its original receipt and
    # eligibility still match. A real attempt is never recycled.
    reusable = {}
    if _table(db):
        reusable = {r[0]: json.loads(r[1]) for r in db.execute("""SELECT q.id,j.receipt
            FROM learning_repair_jobs j JOIN after_turn_queue q ON q.id=j.queue_id
            WHERE j.problem_id=? AND j.evidence_hash<>? AND q.status='done' AND q.batch_id IS NULL
            AND q.attempt_batch_id IS NULL""", _key(problem))}
    jobs = db.execute("""SELECT * FROM after_turn_queue q WHERE attempt_batch_id IS NULL AND batch_id IS NULL
        AND (status='pending' OR q.id IN (SELECT value FROM json_each(?)))
        AND EXISTS(SELECT 1 FROM json_each(q.row_ids) WHERE value IN (SELECT value FROM json_each(?)))
        ORDER BY q.status='done',q.id""", (json.dumps(list(reusable)), json.dumps(sorted(primary)))).fetchall()
    if not jobs:
        return [], []
    ids = {i for q in jobs for i in json.loads(q['row_ids'])}
    rows = [r for r in _observations(db, ids) if (r['skill'], r['version']) == (problem['name'], problem['version'])]
    allowed = _without_holdout(db, rows, _holdout_cases(config, db), config=config)
    by_id = {r['id']: r for r in allowed}
    handled = _handled(db, allowed)
    seen = set()
    if _table(db, 'learning_lessons'):
        seen = {key for row in db.execute('SELECT source_keys FROM learning_lessons')
                for key in json.loads(row[0])}
    experience, feedback = [], []
    for job in jobs:
        keys = set(json.loads(job['row_ids']))
        if not keys or not keys <= by_id.keys():
            continue
        if keys & handled:
            _settle(db, job['id'])
            continue
        if old := reusable.get(job['id']):
            if old['inputs'] != _receipt(db, [by_id[i] for i in sorted(keys)]):
                continue
            if all(by_id[i]['kind'] == 'correction' for i in keys) and keys <= primary:
                feedback.append((job, keys))
                continue
        if job['witness'].startswith(EXPERIENCE_WITNESS_PREFIX):
            if any(by_id[i]['kind'] == 'failure' and i in primary for i in keys):
                experience.append((job, keys))
        elif len(keys) == 1:
            row = by_id[next(iter(keys))]
            if early_evidence(row) and witness_key(row) == job['witness']:
                if lesson_key(row) in seen:
                    _settle(db, job['id'])
                elif row['kind'] == 'correction':
                    feedback.append((job, keys))
    return experience, feedback


def _settle(db, queue_id):
    db.execute("""UPDATE after_turn_queue SET status='done' WHERE id=? AND status='pending'
                  AND attempt_batch_id IS NULL AND batch_id IS NULL""", (queue_id,))


def _settle_overlaps(db, queue_id, owned):
    """Same verdict on a repeated input adds references, not a second attempt."""
    for row in db.execute("""SELECT id,row_ids FROM after_turn_queue WHERE status='pending'
            AND id<>? AND attempt_batch_id IS NULL AND batch_id IS NULL AND row_ids<>'[]'""", (queue_id,)):
        if set(json.loads(row['row_ids'])) <= owned:
            _settle(db, row['id'])


def bind(db, config, problem):
    """Prefer a complete checked repair over its singleton result. Keep the oldest feedback slot."""
    from scripts.learning_reflection import MAX_TURNS

    existing = _job(db, problem)
    reason = blocked(config, problem)
    if existing:
        queue_id = existing['queue_id']
        if reason and queue_id:
            _settle(db, queue_id)
            db.execute('UPDATE learning_repair_jobs SET reason=? WHERE queue_id=?', (reason, queue_id))
            return {'status': 'deferred', 'reason': reason}
        if existing['reason'] and queue_id:
            db.execute("""UPDATE after_turn_queue SET status='pending' WHERE id=? AND status='done'
                       AND attempt_batch_id IS NULL AND batch_id IS NULL""", (queue_id,))
            db.execute('UPDATE learning_repair_jobs SET reason=NULL WHERE queue_id=?', (queue_id,))
        owned = set(json.loads(existing['owned']))
        primary = _primary(db, problem)
        if primary - owned:
            owned.update(primary)
            db.execute('UPDATE learning_repair_jobs SET owned=? WHERE problem_id=? AND evidence_hash=?',
                       (json.dumps(sorted(owned)), *_key(problem)))
        _settle_overlaps(db, queue_id or 0, owned)
        link = {'queue_id': queue_id} if queue_id else {'batch_item_id': existing['batch_item_id']}
        return {'status': 'duplicate', **link}
    # A previous worker may have prepared an attempt before this
    # feature existed. Its saved input and retry state take precedence.
    primary = _primary(db, problem)
    if _table(db, 'after_turn_queue'):
        for row in db.execute("""SELECT id,row_ids FROM after_turn_queue WHERE status='running'
                OR (status='pending' AND (attempt_batch_id IS NOT NULL OR batch_id IS NOT NULL))"""):
            claimed = set(json.loads(row['row_ids']))
            if claimed & primary:
                _settle_overlaps(db, row['id'], claimed)
                _record(db, problem, reason='existing_attempt')
                return {'status': 'deferred', 'reason': 'existing_attempt'}
    try:
        experience, feedback = _eligible_jobs(db, config, problem, primary)
    except (OSError, KeyError, TypeError, ValueError):
        # The normal preflight reports changed inputs without a call.
        return {'status': 'deferred', 'reason': 'holdout_unavailable'}
    if not experience and not feedback:
        reason = reason or 'needs_instruction_or_verified_repair'
        _record(db, problem, reason=reason)
        return {'status': 'deferred', 'reason': reason}

    if experience:
        job, ids = experience[0]
    else:
        job, ids = feedback[0]
        for extra, more in feedback[1:MAX_TURNS]:
            if extra['topic'] == job['topic']:
                ids.update(more)
        db.execute('UPDATE after_turn_queue SET row_ids=? WHERE id=?', (json.dumps(sorted(ids)), job['id']))
    if job['status'] == 'done':
        db.execute("""UPDATE learning_repair_jobs SET queue_id=NULL,reason='problem_changed'
                      WHERE queue_id=?""", (job['id'],))
        db.execute("UPDATE after_turn_queue SET status='pending' WHERE id=?", (job['id'],))
    binding = dict(reference(problem), queue_id=job['id'], inputs=_receipt(db, _observations(db, ids)))
    owned = primary | ids
    _settle_overlaps(db, job['id'], owned)
    _record(db, problem, job=binding, reason=reason, owned=owned)
    if reason:
        _settle(db, job['id'])
        return {'status': 'deferred', 'reason': reason}
    return {'status': 'enqueued', 'queue_id': job['id']}


def _approved(db, config):
    from scripts.learning_problems import tracking_enabled
    from scripts.learning_profile import reload_policy

    latest = reload_policy(config)
    return (latest and latest['fingerprint'] == config['fingerprint']
            and latest.get('automation_inputs') == config.get('automation_inputs')
            and permits(latest, 'background') and tracking_enabled(db, latest))


def _reconcile(db, config, reader):
    from scripts import learning_dispatch, learning_problems
    from scripts.learning_scheduler_registry import WorkerInspection

    if reader is None and learning_dispatch.current() is None:
        # Explicit follow-up uses the enrolled project policy, even when
        # the automatic worker service is unavailable.
        reader = WorkerInspection(db, lambda: _approved(db, config))
    result = learning_problems.reconcile(db, config, reader=reader)
    if reader is not None and result['status'] == 'ok':
        reader.check()
    return result['problems']


def pending(db, config, *, reader=None, scheduled=False):
    """Adopt native deliveries before either scheduler can consume the same observations."""
    journal = reader if reader is not None else db
    early = (_table(journal, 'after_turn_queue') and journal.execute(
        """SELECT 1 FROM after_turn_queue WHERE status='pending'
           AND attempt_batch_id IS NULL AND row_ids<>'[]' LIMIT 1""").fetchone())
    if not early and not (scheduled and _table(journal)):
        return
    # A repeated input may add a new observation without a new job.
    # Claim the additional receipt before either ordinary planner runs.
    problems = _reconcile(db, config, reader)
    if early and (withheld := withheld_ids(problems)):
        _settle_overlaps(journal, 0, withheld)
    for problem in problems:
        if problem['state'] == 'confirmed' and (early or _job(journal, problem)):
            bind(journal, config, problem)


def bound_queue(db, queue_id):
    return _table(db) and db.execute('SELECT 1 FROM learning_repair_jobs WHERE queue_id=?',
                                    (queue_id,)).fetchone()


def scheduled(db, config, item_id, rows, expected, *, reader=None):
    """Bind a scheduled or explicit topic without enabling an early trigger."""
    journal = reader if reader is not None else db
    problems = _reconcile(db, config, reader)
    ref = reference(expected)
    problem = next((p for p in problems if p['state'] == 'confirmed' and reference(p) == ref), None)
    if not problem or _job(journal, problem) or blocked(config, problem):
        if not problem:
            _record(journal, ref, reason='problem_changed', owned=expected['selected_ids'])
        return False
    primary = _primary(journal, problem)
    ids = {r['id'] for r in rows}
    if not ids or not ids <= primary or _handled(journal, rows):
        return False
    binding = dict(ref, batch_item_id=item_id, inputs=_receipt(journal, rows))
    _record(journal, problem, job=binding, owned=primary | ids)
    _settle_overlaps(journal, 0, primary | ids)
    return True


def for_batch(db, batch_id, slot, topic):
    if _table(db, 'learning_batch_items') and _table(db):
        row = db.execute("""SELECT j.receipt FROM learning_repair_jobs j
            JOIN learning_batch_items i ON i.id=j.batch_item_id
            WHERE i.batch_id=? AND i.operation='reflect' AND i.name=? AND i.topic=?""",
                         (batch_id, slot, topic)).fetchone()
        if row:
            return json.loads(row[0])
    return None


def for_witness(db, witness):
    if witness and _table(db):
        row = db.execute("""SELECT receipt FROM learning_repair_jobs j JOIN after_turn_queue q
                            ON q.id=j.queue_id WHERE q.witness=?""", (witness,)).fetchone()
        if row:
            return json.loads(row[0])
    return None


def exchanged_lesson(db, config, binding, batch_id, topic):
    """Resume an exact published or exchanged lesson without admitting a new model input."""
    from scripts.learning_candidates import load_candidate
    from scripts.learning_reflection import _candidate_already_written

    if not _table(db, 'learning_lessons'):
        return None
    rows = db.execute("""SELECT id, candidate_id, lesson FROM learning_lessons
                         WHERE topic=? AND candidate_id IS NOT NULL AND json_valid(lesson)
                           AND json_extract(lesson, '$.reflection_batch')=?""", (topic, batch_id))
    for row in rows:
        if json.loads(row['lesson']).get('problem') != binding:
            continue
        candidate, _ = load_candidate(candidate_id=row['candidate_id'], state_dir=config['state'])
        lesson = candidate.get('lesson') or {}
        if (lesson.get('lesson_id') == row['id'] and lesson.get('problem') == binding
                and _candidate_already_written(config, candidate)):
            return dict(status='already_reflected', lesson_id=row['id'], candidate_id=row['candidate_id'])
    return None


def guard_inputs(db, config, binding, **checks):
    """Recheck the original decision at each actual model admission."""
    from scripts.runtime import guard_model_input, ModelLaunchDenied

    if not binding and not _table(db, 'learning_problems'):
        return

    def check(_):
        try:
            require(db, config, binding, **checks)
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ModelLaunchDenied('Repair evidence or permission changed before model use') from error

    require(db, config, binding, **checks)
    guard_model_input(check)


def require_before_write(db, config, binding, record):
    from scripts.learning_reflection import _candidate_already_written

    if not _candidate_already_written(config, record):
        require(db, config, binding, candidate=record)


def confirmation_guard(db, config, candidate, enrollment):
    """Keep repair evidence current through the final receipt, never across the catalog probe."""
    binding = (candidate.get('lesson') or {}).get('problem')
    if not binding:
        return enrollment
    if db is None:
        raise ValueError('Repair confirmation requires the current evidence journal')

    @contextmanager
    def confirm():
        from scripts.learning_candidates import load_candidate
        from scripts.learning_reflection import _publication_conflict

        own = not db.in_transaction
        with db if own else nullcontext():
            if own:
                db.execute('BEGIN IMMEDIATE')
            with enrollment():
                pending, _ = load_candidate(candidate_id=candidate['id'], state_dir=config['state'])
                if pending['status'] != 'applying' or pending['candidate_hash'] != candidate['candidate_hash']:
                    raise ValueError('The pending repair changed during catalog verification')
                require(db, config, binding, candidate=pending, confirming=True)
                # The staged lesson predates the result that adds the target name.
                conflict = _publication_conflict(db, config, {**pending['lesson'], 'name': pending['name']})
                if conflict:
                    raise ValueError(conflict)
                yield

    return confirm


def require(db, config, binding, *, rows=None, candidate=None, source='observation', session_checks=None,
            confirming=False):
    """A problem is justification to reconsider a lesson, never approval to publish it."""
    from scripts.learning_reflection import _holdout_cases, _without_holdout

    if not binding:
        # A late check can identify an ordinary planned lesson as a repeat.
        # Keep a mixed request intact and let the next pass reselect fresh rows.
        by_name = {}
        for row in rows or ():
            if ('skill' in row.keys() and row['skill'] in config.get('skills', {})
                    and row['kind'] in ('success', 'failure', 'correction')):
                by_name.setdefault(row['skill'], set()).add(f"{source}:{row['id']}")
        if session_checks:
            skill, checks = session_checks
            for case_id in checks:
                if case_id.startswith('session-'):
                    by_name.setdefault(skill, set()).add('observation:' + case_id.removeprefix('session-'))
        for name, ids in by_name.items():
            if ids.intersection(current_withheld(db, config, name, candidate=candidate)):
                raise ValueError('The selected observations repeat an earlier repair input')
        return
    problem = current(db, config, binding, candidate=candidate)
    # A pin after the exchange still requires confirming or restoring the pending change.
    if not problem or blocked(config, problem, before_exchange=not confirming) or not _approved(db, config):
        raise ValueError('The confirmed problem, permission or active version changed')
    job = _job(db, problem)
    if not job or json.loads(job['receipt']) != binding:
        raise ValueError('The repair is no longer bound to its original job')
    queued = _queued_inputs(db, job)
    if not queued:
        raise ValueError('The repair job is unavailable')
    actual = _observations(db, json.loads(queued['row_ids']))
    allowed = _without_holdout(db, actual, _holdout_cases(config, db), config=config)
    if (_handled(db, allowed) or _receipt(db, allowed) != binding['inputs']
            or rows is not None and _receipt(db, rows) != binding['inputs']
            or not _primary(db, problem).intersection(r['id'] for r in allowed)):
        raise ValueError('The approved repair observations changed')
    if candidate is not None and (candidate['kind'] != 'revision' or candidate['name'] != binding['name']
                                  or candidate.get('source_hash') != binding['version']
                                  or _digest(candidate.get('source_path')) != binding['source_id']
                                  or (candidate.get('lesson') or {}).get('problem') != binding):
        raise ValueError('The repair does not target its confirmed source and version')
