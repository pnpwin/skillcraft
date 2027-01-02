"""Join recorded decisions for display only. Never grant, enqueue or publish from this view."""
import json
from collections import Counter
from html import escape

from scripts import learning_repairs
from scripts.learning_automation import permits


def _lessons(db):
    """Match the exact delivery, including its input receipt. Never copy a lesson into the report."""
    if not (learning_repairs._table(db) and learning_repairs._table(db, 'learning_lessons')):
        return {}
    decisions = {}
    for row in db.execute("""SELECT j.problem_id, j.evidence_hash, j.receipt, l.candidate_id,
            json_extract(l.lesson, '$.problem') AS binding,
            coalesce(json_extract(l.lesson, '$.verification_status'), json_extract(l.lesson, '$.status')) AS decision,
            json_extract(l.lesson, '$.experience_hypothesis') AS inferred,
            json_extract(l.lesson, '$.ab') AS ab
        FROM learning_lessons l JOIN learning_repair_jobs j
            ON j.problem_id=json_extract(l.lesson, '$.problem.problem_id')
            AND j.evidence_hash=json_extract(l.lesson, '$.problem.evidence_hash')
        WHERE json_valid(l.lesson) AND j.receipt IS NOT NULL ORDER BY l.rowid"""):
        if json.loads(row['binding']) == json.loads(row['receipt']):
            decisions[row['problem_id'], row['evidence_hash']] = dict(row)
    return decisions


def _periodic(db, items):
    """Only consult the last visit per target, including an unsaved decision in this review."""
    decisions = {}
    if learning_repairs._table(db, 'learning_periodic_targets') and learning_repairs._table(db, 'periodic_review_batches'):
        for row in db.execute("""SELECT i.value FROM learning_periodic_targets t
                JOIN periodic_review_batches b ON b.id=t.review_id AND b.status='handled'
                JOIN json_each(CASE WHEN json_valid(b.report) THEN b.report END, '$.items') i
                WHERE t.kind='visit' AND i.type='object' AND t.target=json_extract(i.value,'$.target')
                AND json_type(i.value, '$.problem')='object'"""):
            item = json.loads(row[0])
            decisions[item['problem'].get('problem_id')] = item
    for item in items:
        if item.get('problem'):
            decisions[item['problem']['problem_id']] = item
    return decisions


def _original(db, problem, repair):
    """A retired record no longer contains primary observations. Keep only the reason and job link."""
    basis = db.execute("""SELECT basis FROM learning_problem_events
        WHERE problem_id=? AND evidence_hash=? AND state='confirmed' ORDER BY revision DESC LIMIT 1""",
                       (problem['problem_id'], repair['evidence_hash'])).fetchone()
    job = learning_repairs._job(db, repair)
    link = {}
    if job:
        if job['queue_id']:
            link['queue_id'] = job['queue_id']
            state = db.execute('SELECT status FROM after_turn_queue WHERE id=?', (job['queue_id'],)).fetchone()
        else:
            link['batch_item_id'] = job['batch_item_id']
            state = db.execute('SELECT status FROM learning_batch_items WHERE id=?', (job['batch_item_id'],)).fetchone()
        link['status'] = state[0] if state else 'unknown'
    return json.loads(basis[0]) if basis else [], link


def _periodic_blocked(config, row):
    """A strict review can draft without Reflect. A pin still blocks automatic changes."""
    from scripts.learning import skill_source
    from scripts.learning_curator import pinned_source

    policy = config['automation']
    review = policy.get('periodic_review') or {}
    settings = config.get('skills', {}).get(row['name'])
    if not settings or not policy.get('improve') or not review.get('enabled', True) or review.get('mode') != 'improve':
        return 'improvement_disabled'
    if (policy.get('auto_apply') and settings.get('auto_apply') is not False
            and pinned_source(config['root'], skill_source(config, settings))):
        return 'pinned'
    return None


def _wait(config, row, latest):
    if row['decision'] == 'awaiting_use':
        return 'data', 'repair_result_unverified' if row.get('unverified_result') else 'independent_use'
    if row['state'] == 'monitoring':
        return 'data', 'independent_confirmation'
    if row['state'] != 'confirmed':
        return None
    # A strict periodic comparison can run with Reflect disabled. Its result
    # takes precedence over a deferred Reflect delivery for the same problem.
    periodic = row.get('decision_source') == 'periodic'
    reason = None if periodic else row['job'].get('reason')
    draft = row['decision'] in ('awaiting_checks', 'awaiting_review', 'needs_review', 'qualified', 'incomplete_candidate')
    pending = (row['decision'] in ('pinned', 'deferred_budget') if periodic
               else row['job'].get('status') in ('pending', 'pending_review', 'deferred'))
    if draft or pending:
        try:
            blocked = _periodic_blocked(config, row) if periodic else learning_repairs.blocked(config, row)
        except (OSError, ValueError):
            return 'review', 'policy_unavailable'
        if blocked:
            return 'permission', blocked
    if reason == 'attempt_budget' or row['decision'] == 'deferred_budget':
        return 'budget', 'attempt_budget'
    if draft:
        policy = config['automation']
        if latest.get('ab') == 'incomplete' or row['decision'] == 'incomplete_candidate':
            return 'ab', 'incomplete_comparison'
        if (row.get('candidate_id') and (latest.get('inferred') or policy.get('ab_before_apply'))
                and not permits(config, 'comparison')):
            return 'ab', 'independent_comparison_required'
        settings = config.get('skills', {}).get(row['name'], {})
        if row.get('candidate_id') and (not policy.get('auto_apply') or settings.get('auto_apply') is False):
            return 'permission', 'publication_disabled'
        return 'review', row['decision']
    if reason in ('needs_instruction_or_verified_repair', 'holdout_unavailable'):
        return 'data', reason
    return None


def summary(db, config, history, *, items=()):
    """Compact counterpart of the detailed problems in current_assessment."""
    overview, waiting = [], []
    result = {'status': history['status'], 'overview': overview, 'waiting': waiting}
    if not history['problems']:
        return result
    active = any(p['state'] == 'confirmed' for p in history['problems'])
    lessons = _lessons(db) if active else {}
    periodic = _periodic(db, items) if active else {}
    for problem in history['problems']:
        row = {k: problem[k] for k in ('problem_id', 'source_id', 'name', 'version', 'previous_version',
                                      'current_version', 'age_seconds', 'persisted', 'state', 'basis')}
        row.update(decision=problem['state'], job=problem.get('improve', {}))
        if parent := problem.get('recurrence'):
            row['previous_problem_id'] = parent['problem_id']
        latest = {}
        if repair := problem.get('repair'):
            row['basis'], row['job'] = _original(db, problem, repair)
            counts = Counter(f['outcome'] for f in repair['evidence'])
            results = {kind: counts[kind] for kind in ('success', 'correction', 'failure', 'retry')}
            row.update(decision=repair['status'], candidate_id=repair['candidate_id'],
                       publication_id=repair['publication_id'], repair_version=repair['version'],
                       results=dict(results, total=len(repair['evidence'])),
                       incremental_benefit=repair['incremental_benefit'])
            if repair.get('unverified_result'):
                row['unverified_result'] = True
        elif problem['state'] == 'confirmed':
            latest = lessons.get((problem['problem_id'], problem['evidence_hash']), {})
            item = periodic.get(problem['problem_id'], {})
            if (not latest and item.get('finished') and item.get('problem') == learning_repairs.reference(problem)
                    and (item.get('candidate_id') or item.get('ab') == 'incomplete'
                         or item.get('status') in ('no_change', 'pinned', 'deferred_budget'))):
                latest = item
            if latest:
                row['decision_source'] = 'periodic' if latest is item else 'reflect'
                row['decision'] = latest.get('decision') or latest.get('status') or 'unknown'
                if latest.get('candidate_id'):
                    row['candidate_id'] = latest['candidate_id']
        overview.append(row)
        if need := _wait(config, row, latest):
            waiting.append({'problem_id': row['problem_id'], 'name': row['name'], 'kind': need[0], 'reason': need[1]})
    return result


def html(history):
    if not history['overview']:
        return ''
    sections = ['<h2>Problem history</h2>']
    for row in history['overview']:
        job = row['job']
        queue = ' · '.join(f'{key} {job[key]}' for key in ('queue_id', 'batch_item_id', 'status', 'reason') if key in job)
        basis = ', '.join(row['basis']) or 'none'
        parts = [f"{row['name']} · {row['problem_id'][:12]} · {row['age_seconds']} s",
                 f"Basis {basis} · decision {row['decision']}",
                 f"Problem version {row['version'][:12]} · current version {row['current_version'][:12]}",
                 f"Improve {queue or 'no bound job'}"]
        if row.get('candidate_id'):
            parts.append(f"Candidate {row['candidate_id']}")
        if counts := row.get('results'):
            parts.append(f"Repair {row['repair_version'][:12]} · first-pass successes {counts['success']}/{counts['total']}"
                         f" · additional benefit {row['incremental_benefit']}")
            if row.get('unverified_result'):
                parts.append('The task check did not verify the repaired requirement.')
        sections.append('<p>' + '<br>'.join(map(escape, parts)) + '</p>')
    if history['waiting']:
        sections.append('<h2>Waiting</h2>')
        for item in history['waiting']:
            label = f"{item['name']} · {item['problem_id'][:12]} · {item['kind']} · {item['reason']}"
            sections.append(f'<p>{escape(label)}</p>')
    return ''.join(sections)
