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
    event = dict(binding=binding, lesson_id=lesson_id, candidate_id=row['id'], version=after,
                 publication_id=f"{row['id']}:{after}", before=row['source_hash'], confirmed_at_ms=window[1])
    proof = row.get('basic_checks')
    if lesson_id:
        event['rule_hash'] = _digest(lesson.get('rule'))
    if (lesson_id and isinstance(proof, dict) and proof.get('status') == 'passed'
            and proof.get('binding') == 'verbatim_owner_instruction_v2'
            and proof.get('lesson_id') == lesson_id and proof.get('candidate_hash') == after
            and proof.get('source_hash') == event['before'] and isinstance(proof.get('evidence'), dict)):
        from scripts.learning_task_files import report_requirement

        rule = proof['evidence'].get('instruction')
        if isinstance(rule, str) and rule == lesson.get('rule') and (target := report_requirement(rule)):
            event['report_target'] = target
    return event


def _family(fact):
    return _digest(fact['client'], fact['profile_id'], fact['family_id'])


def link(db, old, event, known):
    """A later owner edit or an arbitrary successor is not a recorded repair."""
    from scripts.learning_repairs import _job, _table
    from scripts.learning_task_files import report_requirement

    binding = event['binding']
    if (event['before'] != old['version']
            or any(binding.get(k) != old[k] for k in ('problem_id', 'source_id', 'name', 'defect', 'version'))):
        return None
    coverage = {}
    if event['lesson_id']:
        job = _job(db, binding)
        if not job or json.loads(job['receipt']) != binding or not _table(db, 'learning_lessons'):
            return None
        row = db.execute('SELECT lesson FROM learning_lessons WHERE id=? AND candidate_id=?',
                         (event['lesson_id'], event['candidate_id'])).fetchone()
        lesson = json.loads(row[0]) if row else {}
        if lesson.get('problem') != binding:
            return None
        rule = lesson.get('rule')
        if not isinstance(rule, str) or _digest(rule) != event.get('rule_hash'):
            coverage['report_target'] = None
        elif target := report_requirement(rule):
            # Re-establish the reviewed requirement on every read. A changed
            # or absent review cannot establish coverage via a different check.
            coverage['report_target'] = target if target == event.get('report_target') else None
    existing = old.get('repair')
    if existing and existing['publication_id'] == event['publication_id']:
        if (existing['evidence_hash'] != binding.get('evidence_hash')
                or existing['confirmed_at_ms'] != event['confirmed_at_ms']):
            return None
        if existing['status'] == 'superseded':
            return existing
        result = dict(existing, status='awaiting_use', evidence=[], withheld_observation_ids=[], **coverage)
        result.pop('unverified_result', None)
        return result
    if old['state'] != 'confirmed' or binding.get('evidence_hash') != old['evidence_hash']:
        return None
    # Retain opaque comparison keys only. Do not retain the old observations,
    # instructions, session IDs or raw inputs after their snapshot is retired.
    families = {_family(f) for f in old['evidence'] if f['family_id']
                and f['basis'] in ('repeated_problem', 'independently_checked_failure')}
    seen = {value for f in old['evidence'] for value in (f.get('input_aliases') or [f['input_id']]) if value}
    ancestor = old.get('recurrence')
    if ancestor:
        parent = known.get(ancestor['problem_id'], {}).get('repair')
        if (not parent or parent['publication_id'] != ancestor['publication_id']
                or parent['version'] != old['version'] or parent['source_id'] != old['source_id']):
            return None
        seen.update(parent['excluded_inputs'])
    return dict(problem_id=old['problem_id'], source_id=old['source_id'], evidence_hash=old['evidence_hash'],
                candidate_id=event['candidate_id'], publication_id=event['publication_id'], version=event['version'],
                confirmed_at_ms=event['confirmed_at_ms'], families=sorted(families), excluded_inputs=sorted(seen),
                status='awaiting_use', evidence=[], withheld_observation_ids=[], incremental_benefit='not_established',
                **coverage)


def _sample(group):
    owner, family, _ = group
    return dict(client=owner[3], profile_id=owner[1], family_id=_digest(family))


def observe(repair, active, baseline):
    """Use a fresh checked input once. Later disqualifying feedback wins."""
    families, excluded = set(repair['families']), set(repair['excluded_inputs'])
    # A check that already passed on a corrected result cannot, on its own,
    # distinguish a successful repair from a repetition of that defect.
    criteria, missed = {}, set()
    needs_report = 'report_target' in repair
    report = repair.pop('report_target', None)
    # A previous success can have served as a training control without
    # appearing in the defect's adverse evidence. It is not a new task.
    original_inputs = excluded.copy()
    for item in baseline.values():
        if item['family'] and item['verified'] and (cohort := _family(_sample(item['family']))) in families:
            for original, attempt in item['receipts']:
                if attempt['verdicts'] & {'failure', 'correction'} and original_inputs.intersection(aliases(original)):
                    if (original is attempt and attempt.get('criterion')
                            and (needs_report or attempt.get('checked_defect'))):
                        criteria.setdefault(cohort, set()).add(attempt['criterion'])
                    else:
                        missed.add(cohort)
                excluded.update(aliases(original))
    repair['excluded_inputs'] = sorted(excluded)
    passed, adverse, withheld = set(), {}, {}
    unverified = set()
    for key, item in active.items():
        group = item['family']
        if not group or not item['verified']:
            continue
        sample = _sample(group)
        cohort = _family(sample)
        if cohort not in families:
            continue
        # A follow-up correction marks the whole task as retried,
        # including its own first read. Keep that read as negative evidence.
        originals = [a for original, a in item['receipts'] if a is original]
        # The aggregate verdict includes all receipts for the input. It cannot
        # borrow a timestamp from a different delivery of the same example.
        if not originals or any(not original['verified'] or original['ordinal'] != 1 or original.get('earlier_copy')
                                or original['started_at_ms'] is None or original['finished_at_ms'] is None
                                or not repair['confirmed_at_ms'] < original['started_at_ms'] <= original['finished_at_ms']
                                or excluded.intersection(aliases(original))
                                for original, _ in item['receipts']):
            withheld[key] = item
            continue
        if not item['bad']:
            checks = criteria.get(cohort, set())
            covered = (cohort not in missed and len(checks) == 1
                       and all(a.get('criterion') in checks for a in originals))
            if needs_report:
                covered = covered and report and all(a.get('report') == report for a in originals)
            if not covered:
                unverified.add(cohort)
                continue
        # A duplicate cannot replace the original witness merely because
        # SQLite or a mirrored journal enumerated its task first.
        target = min(originals, key=lambda a: (not (a['verdicts'] & {'failure', 'correction'}),
                                               not a.get('prior_witness'), a['answer_seq']))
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
    elif unverified - passed:
        repair['unverified_result'] = True
    return adverse, withheld


def aliases(attempt):
    return sorted({_digest(attempt[key]) for key in ('input', 'literal', 'normalized') if attempt.get(key)})


def retired(old, repair):
    if repair['status'] == 'superseded':
        repair.pop('report_target', None)
        repair.pop('unverified_result', None)
        repair['withheld_observation_ids'] = []
    reason = {'awaiting_use': ['independent_use'], 'superseded': ['current_version'],
              'recurring': ['new_repair_evidence'], 'observed': []}
    if repair.get('unverified_result'):
        reason['awaiting_use'] = ['repair_result_unverified']
    return dict(old, state='superseded', risk=False, signals=[], evidence=[], repair=repair,
                basis=['repair_' + repair['status']], evidence_hash=_digest(old['previous_version'], []),
                missing=reason[repair['status']])
