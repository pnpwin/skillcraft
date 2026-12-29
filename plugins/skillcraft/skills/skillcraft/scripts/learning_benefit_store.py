"""Durable, text-free receipts and per-journal reservations for the optional judge."""
from collections import Counter
import json
import time

from scripts.learning_assessment import EFFECTS, OUTCOMES
from scripts.learning_benefit_evidence import _retained, measurement_in_answer
from scripts.learning_journal import DIGEST, _digest
from scripts.learning_resources import resource_totals
from scripts.runtime import ModelLaunchDenied

_RETRY = ('transient', 'timeout', 'deferred', 'withdrawn', 'budget_exhausted', 'over_input_limit')
DIAGNOSIS = {
    'avoidable_work': ('unnecessary_action', 'redundant_output', 'none', 'unknown'),
    'possible_error': ('caused', 'prevented', 'none', 'unknown'),
    'improvement': ('clarify_scope', 'correct_step', 'add_check', 'remove_repetition', 'none', 'unknown'),
}


def _exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='benefit_jobs'").fetchone()


def _ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS benefit_jobs (
        seq INTEGER PRIMARY KEY, job TEXT NOT NULL, attempt TEXT, source_id TEXT, version TEXT,
        created INTEGER NOT NULL, input_bytes INTEGER, status TEXT NOT NULL,
        tokens INTEGER, cost REAL, decision TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS benefit_key ON benefit_jobs(job,seq)")
    db.execute("CREATE INDEX IF NOT EXISTS benefit_attempt ON benefit_jobs(attempt)")
    # Forget decisions with their source. Keep already spent quota anonymous.
    db.execute("""CREATE TRIGGER IF NOT EXISTS benefit_deleted AFTER DELETE ON outcome_attempts BEGIN
        DELETE FROM benefit_jobs WHERE attempt=OLD.id AND status='mirror';
        UPDATE benefit_jobs SET attempt=NULL,source_id=NULL,version=NULL,decision=NULL WHERE attempt=OLD.id;
    END""")


def _spent(db, now):
    return db.execute("""SELECT count(*),coalesce(sum(input_bytes),0) FROM benefit_jobs
                         WHERE input_bytes IS NOT NULL AND (status='reserved' OR created>?)""",
                      (now - 86400,)).fetchone()


def recover(db):
    """Only under the worker lock. Start an uncertain charge's clock at recovery."""
    if _exists(db) and db.execute("SELECT 1 FROM benefit_jobs WHERE status='reserved'").fetchone():
        with db:
            db.execute("UPDATE benefit_jobs SET status='interrupted',created=? WHERE status='reserved'",
                       (int(time.time()),))


def claim(db, item, budget, *, retry):
    """Commit a reservation *before* dispatch. Never replay an interrupted launch."""
    def previous():
        return db.execute('SELECT status FROM benefit_jobs WHERE job=? ORDER BY seq DESC LIMIT 1',
                          (item['job'],)).fetchone()

    def done(row):
        return row and (row[0] not in _RETRY or row[0] in ('timeout', 'transient') and not retry)

    if _exists(db) and done(previous()):
        return 'seen', None
    now = int(time.time())
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not _exists(db):
            _ensure(db)
        row = previous()
        if done(row):
            return 'seen', None
        calls, size = _spent(db, now)
        length = len(item['prompt'].encode())
        if calls >= budget['max_calls_24h'] or size + length > budget['max_input_bytes_24h']:
            # Only temporary exhaustion should stop the queue. An item larger
            # than a whole window must not prevent later, smaller jobs.
            reason = 'over_input_limit' if length > budget['max_input_bytes_24h'] else 'budget_exhausted'
            if not row or row[0] != reason:
                db.execute("INSERT INTO benefit_jobs(job,attempt,created,status) VALUES(?,?,?,?)",
                           (item['job'], item['attempt'], now, reason))
            return reason, None
        seq = db.execute("""INSERT INTO benefit_jobs(job,attempt,source_id,version,created,input_bytes,status)
            VALUES(?,?,?,?,?,?,'reserved')""", (item['job'], item['attempt'], item['source_id'],
                                                item['version'], now, length)).lastrowid
    return 'reserved', seq


def finish(db, seq, state, *, check, decision=None, tokens=None, cost=None, issued=True):
    with db:
        db.execute('BEGIN IMMEDIATE')
        # A writer can delay this commit past a withdrawal or a new answer.
        if decision:
            try:
                check()
            except ModelLaunchDenied:
                state, decision = 'discarded', None
        # Admission can wait for the foreground. Anchor the rolling charge
        # to completion so it never expires early after a long wait.
        db.execute("""UPDATE benefit_jobs SET status=?,tokens=?,cost=?,created=max(created,?),
                      decision=CASE WHEN attempt IS NOT NULL THEN ? END,
                      input_bytes=CASE WHEN ? THEN input_bytes END
                      WHERE seq=? AND status='reserved'""",
                   (state, tokens, cost, int(time.time()), json.dumps(decision) if decision else None, issued, seq))
    return state


def status(db, budget):
    calls, size = 0, 0
    history = []
    if _exists(db):
        calls, size = _spent(db, int(time.time()))
        history = db.execute("""SELECT status, input_bytes, tokens, cost FROM benefit_jobs
                                WHERE status!='mirror'""").fetchall()
    charged = [row for row in history if row['input_bytes'] is not None]
    return {'enabled': bool(budget), 'calls_24h': calls, 'input_bytes_24h': size,
            'limits': {k: v for k, v in budget.items() if k != 'enabled'},
            'states': dict(Counter(r['status'] for r in history)),
            'tokens': resource_totals(r['tokens'] for r in charged),
            'cost_usd': resource_totals(r['cost'] for r in charged)}


def events(a):
    # Late feedback belongs to the task fold. It cannot change which quoted
    # instruction was used in the original response or trigger a new charge.
    return [{**{k: e[k] for k in ('kind', 'status', 'area', 'operation')}, 'id': e['event_id']}
            for e in a['events'] if e['origin'] != 'feedback' and e['kind'] in ('action', 'verdict')]


def diagnosis(answer):
    """Keep only typed suggestions. A judgment cannot supply a new rule or an observed fact."""
    fields = answer.get('diagnosis', answer)
    if not isinstance(fields, dict) or any(fields.get(k) not in choices for k, choices in DIAGNOSIS.items()):
        raise ValueError('Invalid assessment categories')
    outcome = answer['task_outcome'], answer['instruction_effect']
    if ((fields['possible_error'] == 'caused' and outcome != ('failure', 'harmed'))
            or (fields['possible_error'] == 'prevented' and outcome != ('success', 'helped'))
            or (not answer['applied'] and fields['improvement'] not in ('unknown', 'none'))):
        raise ValueError('Unattributed assessment')
    return {k: fields[k] for k in DIAGNOSIS}


def _decision(raw):
    try:
        decision = json.loads(raw)
        if (type(decision['applied']) is bool and decision['task_outcome'] in OUTCOMES
                and decision['instruction_effect'] in EFFECTS
                and all(DIGEST.fullmatch(decision[k]) for k in ('dialogue', 'facts', 'check'))
                and (decision['instruction'] is None or DIGEST.fullmatch(decision['instruction']))
                and decision['applied'] == bool(decision['instruction'])
                and (decision['applied'] or decision['instruction_effect'] == 'unknown')):
            result = {k: decision[k] for k in ('task_outcome', 'instruction_effect', 'applied', 'dialogue',
                                               'facts', 'check', 'instruction')}
            if 'diagnosis' in decision:
                ids = decision['event_ids']
                if not isinstance(ids, list) or not all(DIGEST.fullmatch(i) for i in ids):
                    return None
                result.update(diagnosis=diagnosis(decision), event_ids=ids)
            if 'measurement_in_answer' in decision:
                if type(decision['measurement_in_answer']) is not bool:
                    return None
                result['measurement_in_answer'] = decision['measurement_in_answer']
            return result
    except (TypeError, KeyError, ValueError):
        pass
    return None


def _matches(db, attempt, answer, decision):
    if not answer or _digest(answer) != decision['dialogue']:
        return False
    if 'measurement_in_answer' not in decision:
        return True
    key = db.execute('''SELECT m.harness,m.session,m.turn FROM outcome_attempts a
                        JOIN messages m ON m.seq=a.answer_seq WHERE a.id=?''', (attempt,)).fetchone()
    return bool(key) and measurement_in_answer(db, key, answer[1]) is decision['measurement_in_answer']


def _supported(decision, facts):
    cited = set(decision.get('event_ids', ()))
    if decision['facts'] != _digest(facts) or cited - {event['id'] for event in facts}:
        return False
    return (decision.get('diagnosis', {}).get('avoidable_work') != 'unnecessary_action'
            or any(e['id'] in cited and e['kind'] == 'action' for e in facts))


def _journal_supports(db, row, decision):
    if not db.execute("""SELECT 1 FROM outcome_reads WHERE attempt=? AND source_id=? AND version=?
                         AND basis IN ('bound','snapshot')""",
                      (row['attempt'], row['source_id'], row['version'])).fetchone():
        return False
    rows = db.execute('SELECT * FROM outcome_events WHERE attempt=? ORDER BY seq', (row['attempt'],))
    return _supported(decision, events({'events': rows}))


def reviews(db, config, groups):
    if not _exists(db):
        return {}
    answers = dict(_retained(db, config))
    attempts = {a['id']: a for group in groups for a in group}
    result = {}
    for row in db.execute("""SELECT * FROM benefit_jobs WHERE decision IS NOT NULL ORDER BY seq"""):
        a = attempts.get(row['attempt'])
        decision = _decision(row['decision'])
        if not a or not decision or not DIGEST.fullmatch(row['job']) or a['missing']:
            continue
        if a['origin'] == 'live':
            if row['status'] != 'judged' or not _matches(db, a['id'], answers.get(a['id']), decision):
                continue
        elif a['origin'] != 'hermes_mirror' or row['status'] != 'mirror':
            continue
        if not _supported(decision, events(a)):
            continue
        for receipt in a['reads']:
            if (receipt[0], receipt[2]) == (row['source_id'], row['version']):
                result.setdefault((a['id'], *receipt), []).append(
                    {**decision, 'method': 'judge', 'id': row['job']})
    return result


def mirror(db, hermes, config, copied, *, expire_only=False):
    """Only import typed conclusions on already accepted, identical Hermes attempts."""
    if not copied or (not _exists(db) and (expire_only or not _exists(hermes))):
        return
    if expire_only:
        copied = copied.intersection(row[0] for row in db.execute(
            "SELECT DISTINCT attempt FROM benefit_jobs WHERE status='mirror'"))
        if not copied:
            return
    else:
        _ensure(db)
    if _exists(hermes):
        answers = dict(_retained(hermes, config, only=copied))
    else:
        answers = {}
    for attempt in copied:
        # A pause can retract obsolete evidence, never add or replace a decision.
        old = {(r['job'], r['source_id'], r['version']): r for r in db.execute(
            "SELECT * FROM benefit_jobs WHERE status='mirror' AND attempt=?", (attempt,))}
        incoming = hermes.execute("""SELECT * FROM benefit_jobs
                WHERE attempt=? AND status='judged' ORDER BY seq""", (attempt,)) if attempt in answers else ()
        for row in incoming:
            key = row['job'], row['source_id'], row['version']
            if expire_only and key not in old:
                continue
            decision = _decision(row['decision'])
            if (not decision or not DIGEST.fullmatch(row['job'])
                    or not _matches(hermes, attempt, answers[attempt], decision)
                    or not _journal_supports(hermes, row, decision)
                    or not _journal_supports(db, row, decision)):
                continue
            encoded = json.dumps(decision)
            if key in old and old[key]['decision'] == encoded:
                del old[key]
                continue
            if expire_only:
                continue
            db.execute("""INSERT INTO benefit_jobs(job,attempt,source_id,version,created,status,decision)
                          VALUES(?,?,?,?,?,'mirror',?)""",
                       (row['job'], attempt, row['source_id'], row['version'], int(time.time()), encoded))
        db.executemany('DELETE FROM benefit_jobs WHERE seq=?', ((r['seq'],) for r in old.values()))
