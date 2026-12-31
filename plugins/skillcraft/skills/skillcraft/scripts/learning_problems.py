"""First-pass defects in the existing journal. No queue or publication authority."""
from collections import Counter
import json
import time

from scripts import learning, learning_outcomes
from scripts.learning_assessment import _periods, revision_groups
from scripts.learning_journal import _digest
from scripts.learning_journal_schema import enabled, installed
from scripts.learning_publications import list_pending_publications


def evidence(active, previous, linked):
    """Attach primary references after the existing exposure and input grouping."""
    counts = Counter(family for key, family in linked.items()
                     if active[key]['failed'] or active[key]['corrected'])
    families = set(linked.values())
    facts = []
    for role, records in (('current', active), ('previous', previous)):
        for key, row in records.items():
            family = row['family']
            if role == 'previous':
                if row['bad'] or family not in families:
                    continue
                basis = 'previous_pass'
            elif not row['bad']:
                continue
            elif row['native_failure']:
                basis = 'independently_checked_failure'
            elif key in linked:
                basis = 'repeated_problem' if counts[family] >= 2 else 'linked_signal'
            else:
                basis = 'unpaired_signal'
            for original, attempt in row['receipts']:
                kinds = attempt['verdicts']
                outcome = ('failure' if 'failure' in kinds else 'correction' if 'correction' in kinds
                           else 'retry' if 'first_attempt' in attempt else 'success')
                _, profile, _, client = attempt['owner']
                group = original['family']
                facts.append({
                    'role': role, 'client': client, 'profile_id': profile,
                    'family_id': _digest(group[1]) if group else None,
                    'input_id': _digest(original['input']) if original['input'] else None,
                    'unit_id': _digest(key), 'attempt_id': attempt['attempt_id'],
                    'observation_ids': sorted(attempt.get('observation_ids', ())),
                    'event_seqs': sorted(attempt.get('event_seqs', ())),
                    'verdicts': sorted(kinds & {'success', 'correction', 'failure'}),
                    'task_check': bool(attempt.get('task_check')), 'basis': basis, 'outcome': outcome,
                })
    return sorted(facts, key=lambda x: (x['role'], x['unit_id'], x['attempt_id']))


def _enabled(db, config):
    return (not config.get('hermes') and not config.get('task_profile')
            and not config.get('automation_needs_approval') and enabled(config)
            and learning_outcomes.continuous_controls(config).get('detect_regressions') and installed(db))


def _known(db, scope):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_problems'").fetchone():
        return {}
    return {key: json.loads(record) for key, record in db.execute(
        'SELECT problem_id,record FROM learning_problems WHERE scope_id=?', (scope,))}


def _current(db, config, scope, known):
    """Only an enrolled current tree can support a new or changed problem."""
    from scripts.learning_scheduler_registry import Inspection

    recheck = db.check if isinstance(db, Inspection) else None
    names = {p['name'] for p in known.values()}
    names.update(r[0] for r in db.execute('SELECT DISTINCT skill FROM outcome_reads'))
    selected = {k: v for k, v in config.get('skills', {}).items() if k in names}
    local = dict(config, skills=selected)
    targets = dict(learning.approved_skill_sources(local, recheck=recheck))
    if not targets:
        return {}, {}
    candidates = (learning.staged_candidates(config['state'], limit=None, publication_times=True, recheck=recheck)
                  if config.get('state') else [])
    turns = learning_outcomes.publication_turns(db, local, recheck=recheck, candidates=candidates)
    compare = learning_outcomes.publication_outcomes(db, local, turns=turns, include_evidence=True)
    revisions = revision_groups(candidates)
    # Older scheduled promotions have no staged candidate. Read an
    # unambiguous, catalog-verified exchange without recovering files.
    legacy = {}
    paths = {path: name for name, (path, _) in targets.items() if (_digest(path), name) not in revisions}
    if paths and config.get('state') and (config['state'] / 'revisions').is_dir():
        for group in list_pending_publications(config['state'], verified_targets=paths, recheck=recheck):
            events = group['events']
            if len(events) == 1 and events[0]['event_id'].startswith('legacy:'):
                legacy[group['target'], events[0]['after_hash']] = events[0]['before_hash']
    problems, live = {}, {}
    for name, (path, version) in targets.items():
        source = _digest(path)
        live[source] = version
        history = revisions.get((source, name), [])
        edge = _periods(history).get(version) if history else None
        before = (edge[0]['source_hash'] if edge and (not edge[2] or edge[2][1] == float('inf'))
                  else legacy.get((path, version)))
        result = compare(name, version, before)
        facts = result.get('evidence')
        if not facts:
            continue
        key = _digest(scope, source, version, 'first_pass')
        basis = sorted({f['basis'] for f in facts if f['role'] == 'current'})
        confirmed = result['risk'] and any(b in basis for b in ('independently_checked_failure', 'repeated_problem'))
        missing = [] if before else ['previous_version']
        if not confirmed:
            missing.append('independent_confirmation')
        # More physical deliveries of the same verdict can add primary
        # references without changing the independent evidence or its age.
        units = sorted({(f['role'], f['unit_id'], f['basis'], f['outcome'], tuple(f['verdicts'])) for f in facts})
        problems[key] = dict(problem_id=key, scope_id=scope, source_id=source, name=name,
                             version=version, previous_version=before, defect='first_pass',
                             state='confirmed' if confirmed else 'monitoring',
                             risk=result['risk'], signals=result['signals'], missing=missing,
                             evidence_hash=_digest(before, units), evidence=facts, basis=basis)
    return live, problems


def _projection(db, config, now):
    scope = _digest(config['scope'], str(config['root']))
    known = _known(db, scope)
    live, current = _current(db, config, scope, known)
    for key, old in known.items():
        source = old['source_id']
        if key in current or source not in live:
            continue
        if live[source] != old['version'] and old['state'] != 'withdrawn':
            current[key] = dict(old, state='superseded', risk=False, missing=['verified_repair'])
        else:
            current[key] = dict(old, state='withdrawn', risk=False, basis=[], signals=[], evidence=[],
                                evidence_hash=_digest([]), missing=['current_evidence'])
    changes, items = [], []
    for key, item in sorted(current.items()):
        prior = known.get(key, {})
        change = any(prior.get(k) != item[k] for k in ('state', 'evidence_hash'))
        item.update(opened_at=prior.get('opened_at', now), updated_at=now if change else prior['updated_at'],
                    revision=prior.get('revision', 0) + int(change))
        if prior != item:
            changes.append((item, change))
        items.append(dict(item, age_seconds=max(0, now - item['opened_at']), persisted=prior == item))
    return {'status': 'ok', 'problems': items}, changes


def status(db, config, *, now=None):
    """A read-only projection, including changes since the last worker pass."""
    if not _enabled(db, config):
        return {'status': 'disabled', 'problems': []}
    return _projection(db, config, int(time.time() if now is None else now))[0]


def _save(reader, changes):
    reader.execute("""CREATE TABLE IF NOT EXISTS learning_problems (
        problem_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, source_id TEXT NOT NULL,
        version TEXT NOT NULL, defect TEXT NOT NULL, record TEXT NOT NULL,
        UNIQUE(scope_id,source_id,version,defect))""")
    reader.execute("""CREATE TABLE IF NOT EXISTS learning_problem_events (
        problem_id TEXT NOT NULL, revision INTEGER NOT NULL, changed_at INTEGER NOT NULL,
        state TEXT NOT NULL, evidence_hash TEXT NOT NULL, basis TEXT NOT NULL,
        PRIMARY KEY(problem_id,revision))""")
    for item, change in changes:
        reader.execute("""INSERT INTO learning_problems VALUES(?,?,?,?,?,?)
            ON CONFLICT(problem_id) DO UPDATE SET record=excluded.record""",
                       (item['problem_id'], item['scope_id'], item['source_id'], item['version'],
                        item['defect'], json.dumps(item, sort_keys=True)))
        if change:
            reader.execute("INSERT INTO learning_problem_events VALUES(?,?,?,?,?,?)",
                           (item['problem_id'], item['revision'], item['updated_at'], item['state'],
                            item['evidence_hash'], json.dumps(item['basis'])))


def reconcile(db, config, *, reader=None, now=None):
    """Record a consistent revision under the worker's existing approval."""
    from scripts.learning_automation import permits
    from scripts.learning_scheduler import worker_reader

    if not _enabled(db, config) or not permits(config, 'background'):
        return {'status': 'disabled', 'problems': []}
    if reader is None:
        reader = worker_reader(config, db, background=True)
    before = reader.execute('PRAGMA data_version').fetchone()[0]
    report, changes = _projection(reader, config, int(time.time() if now is None else now))
    if not changes:
        return report
    # Hashing and reading the source trees happen outside the writer slot.
    own = not db.in_transaction
    if own:
        reader.begin_immediate()
    try:
        if before != reader.execute('PRAGMA data_version').fetchone()[0]:
            return {'status': 'deferred', 'problems': []}
        db.execute('SAVEPOINT problem_sync')
        try:
            _save(reader, changes)
            reader.check()
            db.execute('RELEASE problem_sync')
        except BaseException:
            db.execute('ROLLBACK TO problem_sync')
            db.execute('RELEASE problem_sync')
            raise
        if own:
            reader.commit()
    finally:
        if own and db.in_transaction:
            db.rollback()
    for item in report['problems']:
        item['persisted'] = True
    return report
