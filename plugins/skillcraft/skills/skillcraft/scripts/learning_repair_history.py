"""Connect one published repair to later independent outcomes in the same journal."""
import json

from scripts.learning_journal import _digest


def publication(row, path):
    """The publication window already checks the exchange, event ID, hashes and source path."""
    window = row.get('publication_ms')
    catalog = row.get('catalog')
    after = row.get('candidate_hash')
    if (row.get('status') not in ('applied_checked', 'applied_verified') or not window or window[1] is None
            or not isinstance(catalog, dict) or catalog.get('verified') is not True
            or catalog.get('target_hash') != after or catalog.get('target_path', path) != path
            or catalog.get('loaded_path', path) != path or catalog.get('loaded_hash', after) != after):
        return None
    lesson = row.get('lesson')
    periodic = row.get('periodic_problem')
    if periodic and row.get('publication_origin') == 'periodic' and row['id'].startswith('periodic-'):
        binding = periodic
        lesson_id = None
    elif isinstance(lesson, dict) and lesson.get('lesson_id'):
        binding = lesson.get('problem')
        lesson_id = lesson['lesson_id']
    else:
        return None
    if (not isinstance(binding, dict) or not isinstance(binding.get('problem_id'), str)
            or not isinstance(binding.get('evidence_hash'), str)
            or (lesson_id is not None and not isinstance(lesson_id, str))):
        return None
    return dict(binding=binding, lesson_id=lesson_id, candidate_id=row['id'], version=after,
                publication_id=f"{row['id']}:{after}", before=row['source_hash'], confirmed_at_ms=window[1])


def _family(fact):
    return _digest(fact['client'], fact['profile_id'], fact['family_id'])


def link(db, old, event):
    """A later owner edit or an arbitrary successor is not a recorded repair."""
    from scripts.learning_repairs import _job, _table

    binding = event['binding']
    if (event['before'] != old['version']
            or any(binding.get(k) != old[k] for k in ('problem_id', 'source_id', 'name', 'defect', 'version'))):
        return None
    if event['lesson_id']:
        job = _job(db, binding)
        if not job or json.loads(job['receipt']) != binding or not _table(db, 'learning_lessons'):
            return None
        row = db.execute('SELECT lesson FROM learning_lessons WHERE id=? AND candidate_id=?',
                         (event['lesson_id'], event['candidate_id'])).fetchone()
        if not row or json.loads(row[0]).get('problem') != binding:
            return None
    existing = old.get('repair')
    if existing and existing['publication_id'] == event['publication_id']:
        if (existing['evidence_hash'] != binding.get('evidence_hash')
                or existing['confirmed_at_ms'] != event['confirmed_at_ms']):
            return None
        if existing['status'] == 'superseded':
            return existing
        return dict(existing, status='awaiting_use', evidence=[])
    if old['state'] != 'confirmed' or binding.get('evidence_hash') != old['evidence_hash']:
        return None
    # Retain opaque comparison keys only. Do not retain the old observations,
    # instructions, session IDs or raw inputs after their snapshot is retired.
    families = {_family(f) for f in old['evidence'] if f['family_id']
                and f['basis'] in ('repeated_problem', 'independently_checked_failure')}
    seen = {value for f in old['evidence'] for value in (f.get('input_aliases') or [f['input_id']]) if value}
    return dict(problem_id=old['problem_id'], source_id=old['source_id'], evidence_hash=old['evidence_hash'],
                candidate_id=event['candidate_id'], publication_id=event['publication_id'], version=event['version'],
                confirmed_at_ms=event['confirmed_at_ms'], families=sorted(families), excluded_inputs=sorted(seen),
                status='awaiting_use', evidence=[], incremental_benefit='not_established')


def observe(repair, active):
    """Use a fresh checked input once. Later disqualifying feedback wins."""
    families, excluded = set(repair['families']), set(repair['excluded_inputs'])
    passed, adverse = set(), {}
    for key, item in active.items():
        group = item['family']
        if not group or not item['verified']:
            continue
        owner, family, _ = group
        sample = dict(client=owner[3], profile_id=owner[1], family_id=_digest(family))
        cohort = _family(sample)
        if cohort not in families:
            continue
        # A follow-up correction marks the whole task as retried,
        # including its own first read. Keep that read as negative evidence.
        eligible = [a for original, a in item['receipts']
                    if a is original and a['verified'] and a['ordinal'] == 1
                    and a['started_at_ms'] is not None and a['finished_at_ms'] is not None
                    and repair['confirmed_at_ms'] < a['started_at_ms'] <= a['finished_at_ms']]
        target = next((a for a in eligible if a['verdicts'] & {'failure', 'correction'}),
                      eligible[0] if eligible else None)
        if not target:
            continue
        if any(excluded.intersection(aliases(original)) for original, _ in item['receipts']):
            continue
        outcome = ('failure' if item['failed'] else 'correction' if item['corrected']
                   else 'retry' if item['bad'] else 'success')
        repair['evidence'].append(dict(sample, input_id=_digest(target['input']),
                                       attempt_id=target['attempt_id'], outcome=outcome))
        if item['bad']:
            adverse[key] = group
        else:
            passed.add(cohort)
    repair['evidence'].sort(key=lambda row: (row['family_id'], row['input_id'], row['attempt_id']))
    if adverse:
        repair['status'] = 'recurring'
    elif families and families <= passed:
        repair['status'] = 'observed'
    return adverse


def aliases(attempt):
    return sorted({_digest(attempt[key]) for key in ('input', 'literal', 'normalized') if attempt.get(key)})


def retired(old, repair):
    reason = {'awaiting_use': ['independent_use'], 'superseded': ['current_version'],
              'recurring': ['new_repair_evidence'], 'observed': []}
    return dict(old, state='superseded', risk=False, signals=[], evidence=[], repair=repair,
                basis=['repair_' + repair['status']], evidence_hash=_digest(old['previous_version'], []),
                missing=reason[repair['status']])
