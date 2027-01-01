"""Atomic reservations, text-free receipts and read-only matched follow-up results."""
from collections import Counter, defaultdict
import json
import time

from scripts.learning_assessment import _ratio
from scripts.learning_automation import FOLLOWUP_LIMITS
from scripts.learning_followup_choice import decisions
from scripts.learning_followup_samples import _exists
from scripts.learning_journal import _digest
from scripts.learning_resources import resource_totals
from scripts.learning_scheduler_registry import InspectionStopped
from scripts.runtime import ModelLaunchDenied


def _spent(db, now):
    return db.execute("""SELECT coalesce(sum(calls),0),coalesce(sum(input_bytes),0)
                         FROM followup_runs WHERE state='running' OR updated>?""", (now - 86400,)).fetchone()


def recover(db):
    """Only under the project worker lock. An interrupted group can have spent its full reservation."""
    if _exists(db, 'followup_runs') and db.execute("SELECT 1 FROM followup_runs WHERE state='running'").fetchone():
        with db:
            db.execute("""UPDATE followup_samples SET status='consumed' WHERE attempt IN
                          (SELECT attempt FROM followup_runs WHERE state='running')""")
            db.execute("UPDATE followup_runs SET state='interrupted',updated=max(updated,?) WHERE state='running'",
                       (time.time(),))


def claim(db, sample, protocol, ceiling, check):
    """Reserve every arm and the grader together, before the first admission."""
    reader = check()
    with db:
        reader.begin_immediate()
        reader.check_dependencies()
        db.execute("""CREATE TABLE IF NOT EXISTS followup_runs (
            job TEXT PRIMARY KEY, attempt TEXT UNIQUE, version TEXT, previous_version TEXT, protocol TEXT,
            updated REAL NOT NULL, state TEXT NOT NULL, calls INTEGER NOT NULL, input_bytes INTEGER NOT NULL,
            usage TEXT, grades TEXT)""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS followup_run_removed AFTER DELETE ON followup_samples BEGIN
            UPDATE followup_runs SET attempt=NULL,version=NULL,previous_version=NULL,protocol=NULL,
                usage=NULL,grades=NULL WHERE attempt=OLD.attempt; END""")
        job = _digest(sample['attempt'])
        if db.execute('SELECT 1 FROM followup_runs WHERE job=?', (job,)).fetchone():
            return 'seen'
        now = time.time()
        calls, size = _spent(db, now)
        planned = 4 if sample['previous_version'] else 3
        # The blind prompt depends on answers which do not exist yet.
        if (calls + planned > FOLLOWUP_LIMITS['max_calls_24h']
                or size + ceiling > FOLLOWUP_LIMITS['max_input_bytes_24h']):
            return 'budget_exhausted'
        db.execute("""INSERT INTO followup_runs
                      (job,attempt,version,previous_version,protocol,updated,state,calls,input_bytes)
                      VALUES(?,?,?,?,?,?,'running',?,?)""",
                   (job, sample['attempt'], sample['version'], sample['previous_version'],
                    protocol, now, planned, ceiling))
        reader.commit()
    return 'running'


def finish(db, sample, state, usage, grades, check, protocol):
    """Anchor a rolling charge at completion. A lost approval cannot produce a verdict."""
    job = _digest(sample['attempt'])

    def save():
        db.execute("""UPDATE followup_runs SET updated=max(updated,?),state=?,calls=?,input_bytes=?,
                      protocol=CASE WHEN attempt IS NOT NULL THEN ? END,
                      usage=CASE WHEN attempt IS NOT NULL THEN ? END,
                      grades=CASE WHEN attempt IS NOT NULL THEN ? END
                      WHERE job=? AND state='running'""",
                   (time.time(), state, len(usage), sum(r['input_bytes'] for r in usage.values()),
                     protocol, json.dumps(usage), json.dumps(grades) if grades else None, job))
        db.execute("UPDATE followup_samples SET status='consumed' WHERE attempt=? AND status='ready'",
                   (sample['attempt'],))

    if grades:
        try:
            reader = check()
            with db:
                reader.begin_immediate()
                save()
                reader.commit()
            return state
        except (InspectionStopped, ModelLaunchDenied, OSError, ValueError):
            grades, state = None, 'discarded'
    with db:
        if not usage and state == 'deferred':
            db.execute("DELETE FROM followup_runs WHERE job=? AND state='running'", (job,))
        else:
            save()
    return state


def _pair(graded, baseline):
    pairs, differences = [], []
    for grades, usage in graded:
        pair = grades['published'], grades[baseline]
        if 'unknown' in pair:
            continue
        pairs.append(pair)
        current, previous = usage.get('published', {}), usage.get(baseline, {})
        differences.append({k: current[k] - previous[k] for k in current.keys() & previous.keys()})
    n = len(pairs)
    wins = pairs.count(('pass', 'fail'))
    losses = pairs.count(('fail', 'pass'))
    return {'baseline': baseline, 'matched_tasks': n, 'unknown': len(graded) - n,
            'resource_delta': _resources(differences),
            'wins': wins, 'losses': losses, 'ties': n - wins - losses,
            'published_pass': _ratio(sum(p == 'pass' for p, _ in pairs), n),
            'baseline_pass': _ratio(sum(b == 'pass' for _, b in pairs), n),
            'pass_rate_delta': (wins - losses) / n if n else None}


def _resources(rows):
    return {key: resource_totals(r.get(key) for r in rows) for key in ('tokens', 'cost_usd', 'elapsed_ms')}


def _mapping(raw):
    try:
        value = json.loads(raw or '{}')
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def status(db, identity, active, config):
    result = {'calls_24h': 0, 'input_bytes_24h': 0, 'controlled_comparison': 'not_measured',
              'matched_tasks': 0, 'states': {}, 'comparisons': [], 'decisions': []}
    if not _exists(db, 'followup_runs'):
        return result
    result['calls_24h'], result['input_bytes_24h'] = _spent(db, time.time())
    fields = ('source_id', 'publication_id', 'version', 'previous_version', 'client', 'profile_id', 'protocol')
    groups = defaultdict(list)
    states = Counter()
    for row in db.execute("""SELECT s.source_id,s.publication_id,r.*,a.client,t.profile_id,
        s.prompt_key,s.session_id,s.status,t.harness,a.task,p.opened_ms,
        a.ordinal=1 AND a.state='completed' AS first_attempt,
        p.version=r.version AND p.previous_version IS r.previous_version
          AND s.started_ms>p.opened_ms AND a.user_seq>p.after_seq AS in_window
        FROM followup_runs r JOIN followup_samples s USING(attempt)
        JOIN outcome_attempts a ON a.id=s.attempt JOIN outcome_tasks t ON t.id=a.task
        LEFT JOIN followup_publications p USING(source_id,publication_id,grant_id)
        WHERE s.grant_id=? ORDER BY r.updated,r.job""", (identity,)):
        groups[tuple(row[k] for k in fields)].append(dict(row, grades=_mapping(row['grades'])))
        states[row['state']] += 1
    result['states'] = dict(states)
    for key, rows in groups.items():
        group = dict(zip(fields, key))
        resources = defaultdict(list)
        graded = []
        baselines = ['without_skill'] + (['previous_skill'] if group['previous_version'] else [])
        for row in rows:
            usage = _mapping(row['usage'])
            for arm, values in usage.items():
                resources[arm].append(values)
            if row['grades']:
                grades = {arm: row['grades'].get(arm) for arm in ['published', *baselines]}
                graded.append(({arm: v if v in ('pass', 'fail') else 'unknown' for arm, v in grades.items()}, usage))
        pairs = [_pair(graded, arm) for arm in baselines]
        matched = sum(g['published'] != 'unknown' and any(g[b] != 'unknown' for b in baselines) for g, _ in graded)
        result['matched_tasks'] += matched
        group.update(matched_tasks=matched, graded_tasks=len(graded), comparisons=pairs,
                     states=dict(Counter(r['state'] for r in rows)),
                     usage={arm: _resources(values) for arm, values in resources.items()})
        result['comparisons'].append(group)
    result['decisions'] = decisions(db, identity, groups, active, config)
    if result['matched_tasks']:
        result['controlled_comparison'] = 'measured'
    return result
