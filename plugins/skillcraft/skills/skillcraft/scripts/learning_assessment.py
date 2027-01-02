"""Read-only, versioned assessment. Never consumed by publication or rollback."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from math import sqrt

from scripts import learning_timing_store as timing
from scripts.learning_journal import DIGEST, _digest
from scripts.learning_journal_schema import enabled, installed
from scripts.learning_outcomes import _mapping, input_representatives, native_proof, task_input, verified_receipt
from scripts.learning_resources import resource_totals

OUTCOMES = ('success', 'corrected', 'failure', 'unknown')
EFFECTS = ('helped', 'harmed', 'neutral', 'unknown')
KEY = ('scope_id', 'profile_id', 'source_id', 'name', 'version', 'client')


def _ratio(n, d):
    """Descriptive 95% Wilson interval over unique tasks, not attempts."""
    interval = None
    if d:
        z = 1.959963984540054
        p = n / d
        center = p + z*z / (2*d)
        radius = z * sqrt((p*(1-p) + z*z / (4*d)) / d)
        scale = 1 + z*z / d
        interval = [0 if not n else (center-radius) / scale, 1 if n == d else (center+radius) / scale]
    return {'numerator': n, 'denominator': d, 'rate': n / d if d else None, 'interval': interval}


def attempts(db, config, *, focus=None):
    """One bounded journal scan. Never re-bind old reads to the current file."""
    authorized = set(config.get('skills', ())) - set(config.get('excluded_skills', ()))
    rows = {}
    tasks = defaultdict(list)
    for row in db.execute("""
        SELECT a.*,t.scope_id,t.profile_id,t.harness,u.case_key,v.session,v.turn,
               v.bindings, CASE WHEN c.status='verified' THEN c.receipt END AS checked
        FROM outcome_attempts a JOIN outcome_tasks t ON t.id=a.task
        LEFT JOIN messages u ON u.seq=a.user_seq LEFT JOIN messages v ON v.seq=a.answer_seq
        LEFT JOIN task_checks c ON c.harness=v.harness AND c.session=v.session AND c.turn=v.turn
        WHERE a.state='completed' AND (? IS NULL OR a.id=?) ORDER BY a.task,a.ordinal""", (focus, focus)):
        item = dict(row, reads=defaultdict(list), events=[], sample={},
                    missing=row['reason'] in ('missing_snapshot', 'unbound_read'))
        raw = item.pop('checked')
        check = _mapping(raw) if raw else None
        bindings = item.pop('bindings')
        if check and row['origin'] != 'hermes_mirror' and verified_receipt(check, _mapping(bindings)):
            item['checked'] = task_input(check['result'])
            item['checked_bindings'] = check['bindings']
        rows[row['id']] = item
        tasks[row['task']].append(item)
    where, params = (' WHERE attempt=?', (focus,)) if focus else ('', ())
    for r in db.execute('SELECT * FROM outcome_reads' + where, params):
        a = rows.get(r['attempt'])
        if not a:
            continue
        if (r['skill'] not in authorized or r['basis'] not in ('bound', 'snapshot')
                or not DIGEST.fullmatch(r['version'] or '') or not DIGEST.fullmatch(r['source_id'])):
            a['missing'] = True
            continue
        a['reads'][r['source_id'], r['skill'], r['version']].append(r['read_id'])
    relevant = {a['id'] for group in tasks.values() if any(x['reads'] for x in group) for a in group}
    from scripts.learning_journal_hermes import mirror_inputs

    mirrored = mirror_inputs(db, focus) if any(rows[k]['origin'] == 'hermes_mirror' for k in relevant) else {}
    for event in db.execute("""
            SELECT e.*,o.skill,o.version,o.topic,o.case_id,o.details FROM outcome_events e
            LEFT JOIN observations o ON o.id=e.observation_id""" + where + ' ORDER BY e.seq', params):
        if event['attempt'] in relevant:
            entry = dict(event)
            details = entry.pop('details')
            if event['seq'] in mirrored and rows[event['attempt']]['origin'] == 'hermes_mirror':
                entry['mirror_input'] = mirrored[event['seq']]
            if details and (proof := native_proof(entry, _mapping(details))) and proof['input_hash']:
                entry['checked_input'] = _digest(proof['input_hash'])
            rows[event['attempt']]['events'].append(entry)
    if relevant and not focus and timing.active(db):
        labels = {}
        for key, raw in db.execute('SELECT attempt,CAST(sample AS BLOB) FROM request_timings '
                                   'WHERE attempt IS NOT NULL ORDER BY rowid'):
            if key in relevant:
                sample = timing._decode(raw) or {}
                if model := sample.get('model'):
                    rows[key]['model_id'] = model
                    sample['model'] = labels.setdefault(model, f'model_{len(labels) + 1}')
                rows[key]['sample'] = sample
    return [group for group in tasks.values() if group[0]['id'] in relevant]


def _fact(a, receipt):
    """Only checks of this loaded snapshot may establish its individual result."""
    source, name, version = receipt
    native, feedback, ids = set(), [], []
    family = a['case_key']
    checked = set()
    task_check = a.get('checked') if a.get('checked_bindings') == {name: version} else None
    methods = set()
    for e in a['events']:
        if e['kind'] != 'verdict':
            continue
        if e['origin'] == 'feedback':
            feedback.append(e['status'])
        elif e['origin'] in ('artifact', 'task_check'):
            if identity := e.get('mirror_input'):
                if identity[:2] != (source, version):
                    continue
                if e['origin'] == 'artifact':
                    family = identity[2]
                    checked.add(identity[2:])
                else:
                    task_check = identity[2:]
            elif e['observation_id'] is not None:
                if (e['skill'], e['version']) != (name, version):
                    continue
                family = _digest('approved_case', e['topic'], e['case_id'])
                if e.get('checked_input'):
                    checked.add((family, e['checked_input'], e['checked_input']))
            native.add(e['status'])
        else:
            continue
        methods.add(e['origin'])
        ids.append(e['event_id'])
    # An explicit repair request supersedes praise. It cannot certify the repair.
    pending = 'correction' in feedback
    negative = pending or 'failure' in feedback or 'failure' in native
    positive = 'success' in feedback or bool(native & {'success', 'correction'})
    # Prefer the approved artifact identity if both checks covered this turn.
    if not checked and 'task_check' in methods and task_check:
        family = task_check[0]
        checked.add(task_check)
    conflict = positive and negative
    outcome = ('failure' if negative and not pending else 'unknown' if pending else
               'corrected' if 'correction' in native else 'success' if positive else 'unknown')
    return outcome, pending, conflict, methods, ids, family, checked


def _conclusion(checks):
    """Reconcile checks of one delivery before folding later corrections."""
    outcomes = {check['task_outcome'] for check in checks} - {'unknown'}
    if 'failure' in outcomes and len(outcomes) > 1:
        return 'unknown', True
    if 'corrected' in outcomes:
        return 'corrected', False
    return next(iter(outcomes), 'unknown'), False


def _task(group, receipt, client, reviews):
    selected = [a for a in group if receipt in a['reads'] and a['client'] == client]
    ambiguous = any(a['missing'] or a['client'] != client or set(a['reads']) - {receipt} for a in group)
    methods, ids, effects, steps = set(), [], set(), set()
    independent = []
    result = observed = 'unknown'
    applied = conflict = changed = observed_change = False
    family = None
    inputs = set()
    for a in selected:
        ids.extend(a['reads'][receipt])
        outcome, pending, disagreement, basis, facts, key, checked = _fact(a, receipt)
        inputs.update(checked)
        ids.extend(facts)
        conflict |= disagreement
        family = family or key
        observed = outcome
        observed_change |= pending or observed in ('failure', 'corrected')
        if ambiguous:
            outcome = 'unknown'
        else:
            methods.update(basis)
        checks = reviews.get((a['id'], *receipt), ())
        if any(r['method'] == 'judge' for r in checks):
            ids.extend(e['event_id'] for e in a['events'] if e['kind'] == 'action')
        for review in checks:
            check = {k: review[k] for k in ('id', 'method', 'applied', 'task_outcome', 'instruction_effect')}
            if 'diagnosis' in review:
                check.update(instruction_id=review['instruction'], diagnosis=review['diagnosis'],
                             event_ids=review['event_ids'])
            independent.append(check)
            if review.get('instruction'):
                steps.add(review['instruction'])
            ids.append(review['id'])
            methods.add(review['method'])
            applied |= review['applied']
            if review['instruction_effect'] != 'unknown':
                effects.add(review['instruction_effect'])
        if checks:
            inferred, disputed = _conclusion(checks)
            if disputed:
                conflict = True
                if outcome != 'failure':
                    outcome = 'unknown'
            if ambiguous and inferred != 'unknown':
                # A joint result cannot grant individual credit, but a
                # contradictory check of that same delivery still counts.
                for other in a['reads']:
                    for peer in reviews.get((a['id'], *other), ()):
                        if (peer['task_outcome'] != 'unknown'
                                and (peer['task_outcome'] == 'failure') != (inferred == 'failure')):
                            ids.append(peer['id'])
                            disagreement = True
                if observed != 'unknown' and (observed == 'failure') != (inferred == 'failure'):
                    disagreement = True
                if disagreement:
                    conflict = True
                    methods.update(basis)
                    inferred = 'unknown'
            if pending and (inferred in ('success', 'corrected')
                            or any(r['instruction_effect'] == 'helped' for r in checks)):
                conflict = True
            if inferred != 'unknown' and not pending:
                if outcome != 'unknown' and (outcome == 'failure') != (inferred == 'failure'):
                    conflict = True
                    # Preserve a directly observed failure. A contrary opinion alone
                    # cannot turn a verified delivery into a second observed failure.
                    if outcome != 'failure':
                        outcome = 'unknown'
                elif outcome == 'unknown':
                    outcome = inferred
        changed |= pending or outcome == 'corrected' or a['ordinal'] > 1
        result = outcome
    if ambiguous:
        observed = 'unknown'
    if len(group) > 1 and group[-1] is not selected[-1]:
        # A retry without this version cannot lend its verdict to this version.
        result = observed = 'unknown'
    if observed == 'success' and observed_change:
        observed = 'corrected'
    if result == 'success' and changed:
        result = 'corrected'
    if conflict and result == 'success':
        result = 'unknown'
    if len(effects) > 1:
        conflict = True
    effect = next(iter(effects)) if len(effects) == 1 and not conflict else 'unknown'
    evidence = list(dict.fromkeys(ids))
    problem = None
    if not ambiguous and methods & {'artifact', 'task_check', 'feedback'}:
        if any(e['kind'] == 'verdict' and e['status'] in ('failure', 'correction')
               and e['event_id'] in evidence for a in selected for e in a['events']):
            problem = 'observed_correction_or_failure'
    families = {key[0] for key in inputs}
    if not ambiguous and len(families) == 1:
        family, = families
    result_applied = any(review['applied'] for review in reviews.get((group[-1]['id'], *receipt), ()))
    return {'task_id': group[0]['task'], 'applied': applied, 'ambiguous': ambiguous, 'conflict': conflict,
            'result_applied': result_applied,
            'checked_inputs': set() if ambiguous else inputs,
            'observed_outcome': observed,
            'task_outcome': result, 'instruction_effect': effect, 'controlled_delta': None,
            'instruction_ids': sorted(steps), 'problem': problem,
            'methods': sorted(methods) or ['read'], 'event_ids': evidence, 'independent_checks': independent,
            'data_version': _digest(evidence, [a['id'] for a in group], result, effect, applied,
                                    *(r for r in independent if 'diagnosis' in r)),
            'last_seq': max(a['answer_seq'] or 0 for a in selected), 'family': family,
            'attempts': selected if ambiguous else group}


def _independent(tasks):
    """Fold verified replays only inside one client, profile, source and snapshot."""
    representative = input_representatives(check for task in tasks for check in task['checked_inputs'])
    groups = defaultdict(list)
    for task in tasks:
        identities = {representative(check[:2]) for check in task['checked_inputs']}
        if len(identities) > 1:
            # A joint result cannot provide a third measurement of two inputs.
            # Retain this native load and its cost outside matched families.
            yield dict(task, ambiguous=True, family=None, result_applied=False, applied=False,
                       task_outcome='unknown', observed_outcome='unknown', instruction_effect='unknown')
            continue
        key = identities.pop() if len(identities) == 1 else task['task_id']
        groups[key].append(task)
    for copies in groups.values():
        if len(copies) == 1:
            yield copies[0]
            continue
        # A repeat cannot outvote a contrary observation or lend its application
        # to a different delivery. Keep all attempts for resource accounting.
        row = dict(max(copies, key=lambda t: t['last_seq']))
        row['methods'] = set().union(*(t['methods'] for t in copies))
        row['problem'] = any(t['problem'] for t in copies)
        row['conflict'] = any(t['conflict'] for t in copies)
        row['attempts'] = [a for t in copies for a in t['attempts']]
        repaired = (row['observed_outcome'] == 'corrected' and row['result_applied']
                    and not row['conflict'])
        row['applied'] = any(t['applied'] for t in copies)
        row['result_applied'] = any(t['result_applied'] for t in copies)
        for field in ('observed_outcome', 'task_outcome'):
            if len({t[field] for t in copies}) > 1 and not (repaired and row[field] == 'corrected'):
                row[field] = 'unknown'
                row['conflict'] = True
        if row['conflict'] or len({t['instruction_effect'] for t in copies}) > 1:
            row['instruction_effect'] = 'unknown'
        yield row


def _cohort(tasks):
    attempts = [a for task in tasks for a in task['attempts']]
    measured = [t for t in tasks if t['result_applied'] and t['task_outcome'] != 'unknown']
    outcomes = Counter(t['task_outcome'] for t in measured)
    n = len(measured)
    resources = {
        'tokens': resource_totals(a['input_tokens'] + a['output_tokens']
                                  if None not in (a['input_tokens'], a['output_tokens']) else None
                                  for a in attempts),
        'tool_calls': resource_totals(a['tool_calls'] for a in attempts),
        'cost_usd': resource_totals(a['sample'].get('cost_usd') for a in attempts),
    }
    return {'loaded_tasks': len(tasks), 'applied_tasks': sum(t['applied'] for t in tasks),
            'measured_tasks': n, 'first_pass': outcomes['success'], 'corrections': outcomes['corrected'],
            'failures': outcomes['failure'], 'first_pass_rate': _ratio(outcomes['success'], n),
            'correction_rate': _ratio(outcomes['corrected'], n), 'resources': resources,
            'models': dict(Counter(a['sample'].get('model') or 'unknown' for a in attempts))}


def _follow_up(tasks):
    """Describe the evidence. Only the existing worker may act on it."""
    if any(t['problem'] and t['observed_outcome'] in ('failure', 'corrected')
           and not t['conflict'] for t in tasks):
        return 'improve'
    if any(t['problem'] or t['conflict'] or t['instruction_effect'] == 'harmed'
           or t['task_outcome'] in ('failure', 'corrected') for t in tasks):
        return 'monitor'
    if any(t['result_applied'] and t['observed_outcome'] == 'success'
           and t['instruction_effect'] == 'helped' for t in tasks):
        return 'keep'
    return 'monitor'


def _version(key, tasks, as_of, deliveries):
    summary = _cohort(tasks)
    # Labels are local to the report. Bind each attempt to its validated
    # opaque timing tag so unrelated expiry cannot renumber the estimate.
    models = {a['id']: a['model_id'] for t in deliveries for a in t['attempts'] if 'model_id' in a}
    identity = dict(summary, models=models) if models else summary
    outcomes = Counter(t['task_outcome'] for t in tasks)
    observed = Counter(t['observed_outcome'] for t in tasks)
    effects = Counter(t['instruction_effect'] for t in tasks)
    support = defaultdict(Counter)
    for task in tasks:
        origin = 'judge' if 'judge' in task['methods'] else 'unknown'
        support[origin][task['instruction_effect']] += 1
    recent = sorted(deliveries, key=lambda x: x['last_seq'], reverse=True)[:20]
    return {**dict(zip(KEY, key)), **summary, 'controlled_delta': None,
            'follow_up': _follow_up(tasks),
            'data_version': _digest(key, [t['data_version'] for t in deliveries], identity),
            'observed_problems': sum(bool(t['problem']) for t in tasks),
            'methods': dict(Counter(m for t in tasks for m in t['methods'])),
            'ambiguous_tasks': sum(t['ambiguous'] for t in tasks),
            'conflicts': sum(t['conflict'] for t in tasks),
            'task_outcomes': {k: outcomes[k] for k in OUTCOMES},
            'observed_outcomes': {k: observed[k] for k in OUTCOMES},
            'instruction_effects': {k: effects[k] for k in EFFECTS},
            'effect_sources': dict(support),
            'coverage': _ratio(summary['measured_tasks'], summary['applied_tasks']),
            'judge_share': _ratio(sum('judge' in t['methods'] for t in tasks), len(tasks)),
            'recent': [dict({k: v for k, v in t.items() if k not in ('family', 'last_seq', 'attempts', 'checked_inputs')},
                            as_of=as_of) for t in recent]}


def _periods(revisions):
    """Last transition into each version, and the two adjacent exposure intervals."""
    published = {'applied_checked', 'applied_verified', 'applied_manual'}
    if any(c.get('status') not in published | {'rolled_back'} or not c.get('source_hash')
           or not c.get('candidate_hash') for c in revisions):
        return {}
    if len(revisions) == 1 and revisions[0]['status'] in published:
        # A single legacy edge has no competing occurrence. A present but
        # inconsistent receipt must never fall back to this compatibility path.
        row = revisions[0]
        if 'publication_ms' not in row or (row['publication_ms'] and row['publication_ms'][1] is None):
            return {row['candidate_hash']: (row, None, None)}
    if any(not c.get('publication_ms') for c in revisions):
        return {}
    ordered = []
    for row in sorted(revisions, key=lambda c: c['publication_ms'][0]):
        if not ordered or row != ordered[-1]:
            ordered.append(row)
    if any((a['publication_ms'][1] or a['publication_ms'][0]) >= b['publication_ms'][0]
           for a, b in zip(ordered, ordered[1:])):
        return {}
    # Do not let a dated rollback or a legacy receipt erase future evidence.
    # After such a break only two fully confirmed, adjacent periods can pair.
    skip = max((i + 1 for i, c in enumerate(ordered) if c['publication_ms'][1] is None), default=0)
    ordered = ordered[skip:]
    if any(a['candidate_hash'] != b['source_hash'] for a, b in zip(ordered, ordered[1:])):
        return {}
    starts = [-1, *(c['publication_ms'][1] for c in ordered)]
    ends = [*(c['publication_ms'][0] for c in ordered), float('inf')]
    periods = [(lower, upper, len(ordered) > 1) for lower, upper in zip(starts, ends)]
    return {c['candidate_hash']: (c, periods[i], periods[i + 1]) for i, c in enumerate(ordered)
            if not skip or i > 0}


def in_period(attempts, period):
    if period is None:
        return True
    lower, upper, require_times = period
    for attempt in attempts:
        start, end = attempt['started_at_ms'], attempt['finished_at_ms']
        if require_times and (start is None or end is None):
            return False
        if any(t is not None and not lower < t < upper for t in (start, end)):
            return False
    return True


def revision_groups(candidates):
    # Publication time is not staging time, and journal order is not release
    # order. A rollback, broken chain or tie cannot identify a unique period.
    staged = defaultdict(list)
    for c in candidates:
        if c.get('kind') == 'revision' and (
                'publication_ms' in c or c.get('status') in ('applied_checked', 'applied_verified',
                                                             'applied_manual', 'applied_manual_unverified',
                                                             'applying', 'rolled_back')):
            staged[c.get('source_id'), c['name']].append(c)
    return staged


def _comparisons(groups, candidates, gaps):
    periods = {key: _periods(rows) for key, rows in revision_groups(candidates).items()}
    successors = defaultdict(set)
    for (source, name), path in periods.items():
        for version, (record, _, _) in path.items():
            successors[source, name, record['source_hash']].add(version)
    # Include publications still awaiting their first observed use in this client.
    keys = set(groups)
    for scope, profile, source, name, version, client in groups:
        for successor in successors.get((source, name, version), ()):
            keys.add((scope, profile, source, name, successor, client))
    for key in sorted(keys):
        scope, profile, source, name, version, client = key
        path = periods.get((source, name))
        if path is None:
            continue
        if not path:
            gaps.append({**dict(zip(KEY, key)), 'reason': 'unconfirmed_lineage'})
            continue
        if version not in path:
            continue
        record, before, after = path[version]
        prior = record['source_hash']
        previous = groups.get((scope, profile, source, name, prior, client))
        if prior == version:
            continue
        if not previous or key not in groups:
            gaps.append({**dict(zip(KEY, key)), 'reason': 'unbound_period'})
            continue
        # Split before folding repeated inputs. The aggregate snapshot history
        # retains all deliveries, including ones crossing a publication.
        previous, current = [list(_independent([t for t in rows if not t['ambiguous']
                                               and in_period(t['attempts'], period)]))
                             for rows, period in ((previous, before), (groups[key], after))]
        if not previous or not current:
            gaps.append({**dict(zip(KEY, key)), 'reason': 'unbound_period'})
            continue
        families = ({t['family'] for t in previous} & {t['family'] for t in current}) - {None}
        if families:
            left, right = [_cohort([t for t in tasks if t['family'] in families])
                           for tasks in (previous, current)]
            delta = {}
            for metric in ('tokens', 'tool_calls', 'cost_usd'):
                old, new = (v['resources'][metric]['total'] for v in (left, right))
                delta[metric] = (new / right['loaded_tasks'] - old / left['loaded_tasks']
                                 if old is not None and new is not None else None)
            yield {**dict(zip(KEY, key)), 'kind': 'observational', 'previous_version': prior,
                   'candidate_id': record.get('id'), 'matched_families': len(families), 'controlled_delta': None,
                   'previous': left, 'current': right, 'observed_change_per_loaded_task': delta}


def current_assessment(db, config, *, candidates=()):
    """No model, dispatch, migration or mutation is allowed on the status path."""
    as_of = datetime.now(timezone.utc).isoformat(timespec='seconds')
    result = {'schema_version': 1, 'as_of': as_of, 'versions': [], 'comparisons': [], 'publication_comparisons': [],
              'comparison_gaps': [], 'controlled_comparison': 'not_measured', 'interval': 'wilson_95'}
    if not enabled(config) or not installed(db):
        return dict(result, status='disabled' if not enabled(config) else 'unavailable')
    from scripts import (
        learning_benefit_store,
        learning_followup,
        learning_problem_report,
        learning_problems,
    )
    from scripts.learning_automation import benefit_budget
    from scripts.learning_benefit_evidence import reflect_reviews

    groups = defaultdict(list)
    tasks = attempts(db, config)
    reviews = learning_benefit_store.reviews(db, config, tasks)
    for key, checks in reflect_reviews(db, config, candidates, tasks).items():
        reviews.setdefault(key, []).extend(checks)
    result['judge'] = learning_benefit_store.status(db, benefit_budget(config['automation']))
    result['followup_comparisons'] = learning_followup.status(db, config)
    history = learning_problems.status(db, config)
    result['problem_history'] = {**history, **learning_problem_report.summary(db, config, history)}
    if result['followup_comparisons'].get('controlled_comparison') == 'measured':
        result['controlled_comparison'] = 'measured'
    if result['judge']['enabled'] and config.get('hermes') and config['automation']['ab_before_apply']:
        result['judge']['unavailable'] = 'hermes_profile_requires_ab_before_apply_false'
    for group in tasks:
        for receipt, client in {(r, a['client']) for a in group for r in a['reads']}:
            key = group[0]['scope_id'], group[0]['profile_id'], *receipt, client
            groups[key].append(_task(group, receipt, client, reviews))
    samples = {k: list(_independent(v)) for k, v in groups.items()}
    result['versions'] = [_version(k, samples[k], as_of, groups[k]) for k in sorted(groups)]
    result['comparisons'] = list(_comparisons(groups, candidates, result['comparison_gaps']))
    result['publication_comparisons'] = [
        {'name': c['name'], 'source_id': c['source_id'], 'version': c['candidate_hash'],
         'previous_version': c['source_hash'], 'candidate_id': c['id'], **c['publication_comparison']}
        for c in candidates if c.get('publication_comparison')
    ]
    return dict(result, status='ok')
