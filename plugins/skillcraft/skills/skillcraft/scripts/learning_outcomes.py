"""Measure checked first-pass outcomes for exact, journaled skill versions."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import fsum
import re


VERSION = re.compile(r"[0-9a-f]{64}")


def _mapping(value):
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _key(row):
    return row['harness'], row['session'], row['turn']


def continuous_controls(config):
    from scripts.learning_automation import options

    automation = config.get('automation') or {}
    if config.get('continuous_disabled') or (not automation.get('reflect') and 'continuous_learning' not in automation):
        return {}
    return options(automation, 'continuous_learning')


def native_proof(row, details):
    proof = details.get('proof')
    if (isinstance(proof, dict) and proof.get('provenance') == 'native'
            and proof.get('case_id') == row['case_id'] and isinstance(proof.get('input_hash'), str)
            and isinstance(proof.get('artifacts'), dict) and proof['artifacts'] and proof.get('tool_event_hashes')
            and (proof.get('skill'), proof.get('version')) == (row['skill'], row['version'])):
        return proof
    return None


def verified_receipt(receipt, bindings):
    facts = receipt.get('result')
    return (receipt.get('bindings') == bindings and isinstance(facts, dict) and receipt.get('tools')
            and isinstance(receipt.get('events'), list) and receipt.get('writer') in receipt['events']
            and all(isinstance(facts.get(key), str) and facts[key] for key in ('family', 'input'))
            and facts.get('checks'))


def task_input(facts):
    """Keep the same opaque literal and normalized aliases in both journals."""
    from scripts.learning_journal import _digest

    alias = facts.get('normalized_body')
    value = alias if isinstance(alias, str) and alias else facts['input']
    return _digest('task_check', facts['family']), _digest(facts['input']), _digest(value)


def input_representatives(checks):
    """Resolve all aliases before counting. A later receipt can connect two earlier copies."""
    aliases = {}
    renamed, targets = set(), set()

    def root(key):
        while key in aliases:
            aliases[key] = aliases.get(aliases[key], aliases[key])
            key = aliases[key]
        return key

    for family, value, normalized in checks:
        if value == normalized:
            continue
        literal, target = (family, value), (family, normalized)
        renamed.add(literal)
        targets.add(target)
        left, right = root(literal), root(target)
        if left != right:
            aliases[left] = right

    # A union root depends on read order. Prefer a terminal normalization
    # with a stable tie break for branching or circular aliases.
    labels = {}
    for key in renamed | targets:
        group = root(key)
        rank = (key in renamed, key[1])
        if group not in labels or rank < labels[group]:
            labels[group] = rank

    def representative(key):
        group = root(key)
        return (group[0], labels[group][1]) if group in labels else group

    return representative


def _publication_key(row):
    # A project observation with coincident native IDs is not a profile receipt.
    if row['origin'] == 'hermes_mirror':
        return 'hermes', row['id'], row['profile_id'], 'mirror'
    return _key(row)


def _journal_reads(db, *, mirrors=False, scope=None):
    """Use only the two message anchors of a consented, automatic mirror."""
    mirror = ''
    if mirrors and db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_messages'").fetchone():
        mirror = """ OR (a.origin='hermes_mirror' AND a.client='hermes' AND t.harness='hermes'
            AND m.harness='hermes' AND m.role='assistant' AND EXISTS (
                SELECT 1 FROM messages u
                JOIN outcome_mirror_messages x ON x.seq=u.seq AND x.profile_id=t.profile_id
                JOIN outcome_mirror_messages y ON y.seq=m.seq AND y.profile_id=t.profile_id
                WHERE u.seq=a.user_seq AND u.harness=m.harness AND u.role='user'
                  AND u.session=m.session AND u.turn=m.turn))"""
    return db.execute("""
        SELECT m.harness,m.session,m.turn,m.bindings,a.task,a.ordinal,a.reason,a.client,a.origin,a.id,a.answer_seq,
               a.started_at_ms,a.finished_at_ms,t.scope_id,t.profile_id,r.skill,r.source_id,r.version,r.basis
        FROM outcome_attempts a JOIN messages m ON m.seq=a.answer_seq
        JOIN outcome_tasks t ON t.id=a.task
        LEFT JOIN outcome_reads r ON r.attempt=a.id
        WHERE a.state='completed' AND (? IS NULL OR t.scope_id=?) AND (a.origin='live'""" + mirror + """)
        ORDER BY a.task,a.ordinal""", (scope, scope))


def _bound(row):
    return (row['basis'] in ('bound', 'snapshot') and VERSION.fullmatch(row['version'] or '')
            and (row['origin'] == 'hermes_mirror' or _mapping(row['bindings']).get(row['skill']) == row['version']))


def artifact_checks(details):
    """Identify the declared checks even if a required output was missing."""
    from scripts.grade import FIXTURE_MULTISET_CHECK
    from scripts.learning_journal import _digest

    proof = details['proof']
    case = details.get('case')
    checks = case.get('checks') if isinstance(case, dict) else None
    if isinstance(checks, list) and checks and all(isinstance(c, dict) and c.get('type') for c in checks):
        target = None
        if (len(checks) == 1 and checks[0]['type'] == FIXTURE_MULTISET_CHECK
                and not checks[0].get('row_fields') and not checks[0].get('path')
                and isinstance(checks[0].get('input'), dict) and not checks[0]['input'].get('path')
                and details.get('repeated_rows') is True):
            target = _digest('preserve', 'repeated_rows')
        return _digest('artifact', checks), target
    dataset = proof.get('dataset_sha256')
    return (dataset if isinstance(dataset, str) and VERSION.fullmatch(dataset) else None), None


def _mirror_facts(db):
    from scripts.learning_journal_hermes import has_automatic_inputs, mirror_checks

    checked = {}
    if not has_automatic_inputs(db):
        return checked
    criteria = mirror_checks(db)
    for row in db.execute("""
            SELECT e.seq,e.attempt,e.origin,e.status,i.source_id,i.version,i.family,i.literal,i.normalized
            FROM outcome_mirror_inputs i JOIN outcome_events e ON i.event_seq=e.seq
            WHERE i.automatic=1 AND e.kind='verdict' AND e.origin IN ('artifact','task_check')
            ORDER BY e.seq"""):
        if not all(isinstance(row[k], str) and VERSION.fullmatch(row[k]) for k in ('family', 'literal', 'normalized')):
            continue
        key = row['attempt'], row['source_id'], row['version']
        fact = checked.setdefault(key, {'verdicts': set(), 'verified': True, 'native_failure': False})
        fact['verdicts'].add(row['status'])
        fact.setdefault('event_seqs', set()).add(row['seq'])
        fact.setdefault('inputs', set()).add((row['family'], row['literal'], row['normalized']))
        fact['native_failure'] |= row['origin'] == 'artifact' and row['status'] == 'failure'
        if row['status'] in ('failure', 'correction'):
            fact['checked_defect'] = True
        if row['seq'] in criteria:
            fact['criterion'], fact['report'] = criteria[row['seq']]
    for fact in checked.values():
        identities = fact.pop('inputs')
        if len(identities) == 1:
            (fact['family'], fact['literal'], fact['input']), = identities
        else:
            # Keep the independent failure without assigning it to the last family.
            fact.update(family=None, input=None)
    return checked


def _reconcile_attempts(db, attempts, *, sources=None, turns=None, mirrors=False, corrections=None):
    """Late feedback may invalidate an old pass. It never grants new positive evidence."""
    from scripts.learning_journal import CLIENTS

    links = defaultdict(list)
    versions = defaultdict(set)
    clients = defaultdict(set)
    disputed = set()
    loads = set()
    ambiguous = set()
    retried = set()
    checked = _mirror_facts(db) if mirrors else {}
    automatic = set()
    revisions = defaultdict(set)
    earlier = defaultdict(set)
    for row in _journal_reads(db, mirrors=mirrors):
        task, key = row['task'], _publication_key(row)
        if row['ordinal'] > 1:
            retried.add(task)
        if row['reason'] in ('missing_snapshot', 'unbound_read'):
            ambiguous.add(task)
        if row['source_id']:
            versions[task].add((row['skill'], row['source_id'], row['version']))
        if sources is not None and row['source_id']:
            owner = row['scope_id'], row['profile_id'], row['source_id'], row['client']
            window = turns.get((row['skill'], row['version'])) if turns else None
            eligible = window.reads.get(key) if window is not None else True
            if not eligible:
                ambiguous.add(task)
                if eligible is None:
                    # A copy from either side of the first exchange cannot
                    # certify a new use of the repair. Keep only its identity.
                    if (window.single and key in window.reads and _bound(row)
                            and (row['started_at_ms'] is None or row['started_at_ms'] <= window.confirmed_at)):
                        fact = attempts.get(key) or checked.get((row['id'], row['source_id'], row['version']))
                        if fact and fact['verified'] and fact['family']:
                            earlier[owner, row['skill'], fact['family']].update(
                                (fact['input'], fact.get('literal', fact['input'])))
                    continue
            clients[task].add(row['client'])
            if _bound(row) and (row['scope_id'], row['skill'], row['source_id']) in sources:
                loads.add((key, row['skill'], row['version']))
                if row['origin'] == 'hermes_mirror' and key not in attempts:
                    automatic.add(row['id'])
                    check = checked.get((row['id'], row['source_id'], row['version']))
                    if check and corrections:
                        revisions[task].update(corrections.get((row['id'], row['skill'], row['version']), ()))
                    attempts[key] = dict(name=row['skill'], version=row['version'], **(check or {
                        'family': None, 'input': None, 'verified': False, 'native_failure': False, 'verdicts': set(),
                    }))
                if key in attempts:
                    attempts[key]['owner'] = owner
                    attempts[key]['attempt_id'] = row['id']
                    attempts[key]['answer_seq'] = row['answer_seq']
                    attempts[key]['ordinal'] = row['ordinal']
                    attempts[key]['started_at_ms'] = row['started_at_ms']
                    attempts[key]['finished_at_ms'] = row['finished_at_ms']
            else:
                disputed.add(key)
            if row['reason'] in ('missing_snapshot', 'unbound_read'):
                disputed.add(key)
        if key in attempts and (not links[task] or key != links[task][-1]):
            links[task].append(key)
    feedback = defaultdict(set)
    for task, kind, origin, attempt, seq in db.execute("""
        SELECT a.task,e.status,a.origin,a.id,e.seq FROM outcome_events e JOIN outcome_attempts a ON a.id=e.attempt
        WHERE a.origin IN ('live','hermes_mirror') AND e.kind='verdict' AND e.origin='feedback'
          AND e.status IN ('failure','correction') AND e.review_seq IS NOT NULL"""):
        if origin == 'live' or attempt in automatic:
            revisions[task].add(kind)
            feedback[task].add(seq)
    for task, group in links.items():
        for key in group:
            current = attempts[key]
            mixed = task in ambiguous or len(versions[task]) != 1
            if sources is not None:
                # An exact, independently checked failure can still stand alone.
                # Unknown or mixed clients can never supply either side of a pair.
                owner = current.get('owner')
                client = owner[-1] if owner else None
                known = client in CLIENTS.get(key[0], ()) and client != 'codex'
                family = current['family']
                if prior := earlier.get((owner, current['name'], family)):
                    current['earlier_copy'] = current['input'] in prior or current.get('literal') in prior
                current['matchable'] = known and not mixed and len(clients[task]) == 1
                # Keep the independent-only pool separate even when its
                # literal input or a normalized alias also has a clean reading.
                current['family'] = (owner, family, current['matchable']) if owner and family else None
            if mixed:
                current['verdicts'].clear()
                # A later retry on another snapshot cannot invalidate an
                # independent failure bound to this exact, unambiguous read.
                if sources is not None and current['native_failure'] and key not in disputed:
                    current['verdicts'].add('failure')
                continue
            # Keep each deterministic receipt on its own turn. Only the
            # reporting identity and disqualifying feedback are shared.
            # A prior attempt may have no skill binding, or its source may
            # have expired. Its absence cannot make a retry a first pass.
            if task in retried:
                current['first_attempt'] = group[0]
            if current['verdicts'] or key == group[0]:
                current['verdicts'].update(revisions[task])
                if revisions.get(task):
                    # A failed check cannot certify a separate user
                    # instruction without evidence covering that instruction.
                    current['checked_defect'] = False
                if feedback.get(task):
                    current.setdefault('event_seqs', set()).update(feedback[task])
    return Counter((name, version) for _, name, version in loads)


def _attempts(db, config, *, sources=None, turns=None):
    """Use normalized capture and point-in-time receipts, never assistant self-reports."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'messages', 'observations'} <= tables:
        return {}, Counter(), 0
    excluded = set(config.get('excluded_skills', ()))
    attempts = {}
    loaded = Counter()
    coverage = 0
    for row in db.execute("""
        SELECT a.harness,a.session,a.turn,a.bindings,u.case_key
        FROM messages a JOIN messages u USING(harness,session,turn)
        WHERE a.role='assistant' AND u.role='user'
        """):
        bindings = _mapping(row['bindings'])
        coverage += 1
        for name, version in bindings.items():
            if name not in excluded and isinstance(version, str) and VERSION.fullmatch(version):
                loaded[name, version] += 1
        if len(bindings) != 1:
            continue
        name, version = next(iter(bindings.items()))
        if name in excluded or not isinstance(version, str) or not VERSION.fullmatch(version):
            continue
        attempts[_key(row)] = {
            'name': name, 'version': version, 'family': row['case_key'], 'input': row['case_key'],
            'verdicts': set(), 'verified': False, 'native_failure': False,
        }
    from scripts.learning_journal_hermes import feedback_receipt, mirror_feedback

    retained = mirror_feedback(db) if sources is not None else set()
    corrections = defaultdict(set)
    for row in db.execute("""
        SELECT id,harness,session,turn,kind,skill,version,topic,case_id,details,excerpt,witness
        FROM observations WHERE kind IN ('success','failure','correction')
        ORDER BY id
        """):
        attempt = attempts.get(_key(row))
        matched = attempt and (attempt['name'], attempt['version']) == (row['skill'], row['version'])
        if not matched and not (sources is not None and row['harness'] == 'hermes' and row['kind'] != 'success'):
            continue
        details = _mapping(row['details'])
        proof = native_proof(row, details)
        feedback = (details.get('review_turn') and details['review_turn'] != row['turn']
                    and bool(row['excerpt'].strip()) and not details.get('ambiguous_use'))
        if not (proof or feedback) or details.get('historical_context') or details.get('history_import'):
            continue
        if feedback and row['kind'] != 'success' and sources is not None:
            # A correction captured during a pause may have no outcome event.
            # Require its own review turn, not an annotation on the check.
            try:
                witness = json.loads(row['witness'])
            except (TypeError, ValueError):
                witness = None
            if isinstance(witness, list) and witness[:5] == [*_key(row), details['review_turn'], row['kind']]:
                if matched:
                    attempt['separate_feedback'] = True
                if retained and row['harness'] == 'hermes':
                    from scripts.learning_observations import hermes_attempts

                    receipt = feedback_receipt(row, details)
                    for k in hermes_attempts(details):
                        if (k, receipt) in retained:
                            corrections[k, row['skill'], row['version']].add(row['kind'])
        if not matched:
            continue
        attempt['verdicts'].add(row['kind'])
        attempt.setdefault('observation_ids', []).append(row['id'])
        if proof:
            attempt['family'] = ('approved_case', row['topic'], row['case_id'])
            attempt['criterion'], attempt['report'] = artifact_checks(details)
            attempt['input'] = proof['input_hash']
            attempt['verified'] = True
            attempt['checked_defect'] = row['kind'] in ('failure', 'correction')
            if row['kind'] == 'failure':
                attempt['native_failure'] = True
    if 'task_checks' in tables:
        from scripts.learning_journal import _digest
        from scripts.learning_task_receipts import report_evidence

        for row in db.execute("""
            SELECT harness,session,turn,receipt FROM task_checks WHERE status='verified'
            """):
            attempt = attempts.get(_key(row))
            if not attempt:
                continue
            receipt = _mapping(row['receipt'])
            facts = receipt.get('result')
            if not verified_receipt(receipt, {attempt['name']: attempt['version']}):
                continue
            attempt['task_check'] = True
            if not attempt['verified']:
                attempt['family'] = ('checked_task', facts['family'])
                attempt['criterion'] = _digest('task', facts['checks'])
                attempt['checked_defect'] = receipt.get('corrected') is True
                if sources is not None and receipt.get('report'):
                    attempt['report'] = report_evidence(db, _key(row), receipt)
                attempt['literal'] = facts['input']
                alias = facts.get('normalized_body')
                attempt['input'] = alias if isinstance(alias, str) and alias else facts['input']
            attempt['verified'] = True
            attempt['verdicts'].add('correction' if receipt.get('corrected') else 'success')
    if (attempts or sources) and {'outcome_attempts', 'outcome_reads', 'outcome_events', 'outcome_tasks'} <= tables:
        from scripts.learning_journal_schema import enabled

        bound = _reconcile_attempts(db, attempts, sources=sources, turns=turns, corrections=corrections,
                                    mirrors=sources is not None and enabled(config))
    else:
        bound = Counter()
    if sources is not None:
        loaded = bound
        attempts = {key: a for key, a in attempts.items()
                    if a.get('owner') and attempts[a.get('first_attempt', key)].get('owner')}
        for a in attempts.values():
            if a.get('separate_feedback'):
                a['checked_defect'] = False
        checked = [a for a in attempts.values() if 'literal' in a and a['verdicts']]
        representative = input_representatives(
            ((a['version'], a['family']), a['literal'], a['input']) for a in checked)
        for a in checked:
            a['normalized'] = a['input']
            a['input'] = representative(((a['version'], a['family']), a['literal']))[1]
    return attempts, loaded, coverage


def checked_instruction(db, name, version, instruction, passes, after_ms):
    """Match the exact live attempt already verified for this source and period."""
    if not passes or not db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_lessons'").fetchone():
        return False
    matches = db.execute('''
        SELECT DISTINCT a.id
        FROM learning_lessons l, json_each(l.lesson, '$.inferred_instruction_use') i
        JOIN observations o ON o.id=json_extract(i.value,'$.source_id')
        JOIN messages m ON m.harness=o.harness AND m.session=o.session AND m.turn=o.turn AND m.role='assistant'
        JOIN outcome_attempts a ON a.answer_seq=m.seq AND a.origin='live'
        WHERE json_extract(i.value,'$.basis')='model_inference' AND o.kind='task'
          AND json_extract(i.value,'$.skill')=? AND json_extract(i.value,'$.version')=?
          AND json_extract(i.value,'$.instruction_sha256')=?
          AND o.id IN (SELECT value FROM json_each(l.source_rows))
    ''', (name, version, sha256(instruction.encode()).hexdigest()))
    return any(passes.get(row[0], after_ms) > after_ms for row in matches)


def _stats():
    return dict(loaded_turns=0, measured_tasks=0, unmeasured_loads=0, first_pass=0,
                corrections=0, failures=0, independently_checked_first_pass=0,
                repeated_tasks=0, repeated_first_pass=0, repeated_first_pass_rate=None)


def _ratio(numerator, denominator):
    return round(numerator / denominator, 4) if denominator else None


def _retry_inputs(attempts):
    """A check on a linked retry can identify the task, never certify its first answer."""
    inputs = defaultdict(set)
    for row in attempts.values():
        first = row.get('first_attempt')
        if (first and row.get('matchable') and row['verified'] and row['family']
                and not attempts[first]['verified'] and row['owner'] == attempts[first]['owner']):
            inputs[first].add((row['family'], row['input']))
    return {first: next(iter(keys)) for first, keys in inputs.items() if len(keys) == 1}


def _family_evidence(row):
    # A retry disqualifies first pass, but cannot outweigh an explicit
    # correction. A one-off request cannot displace a repeated family.
    return row['corrected'] or row['failed'], row['bad'], row['repeated']


def _summarize(db, config, *, sources=None, turns=None, include_evidence=False, history=None):
    attempts, reads, coverage = _attempts(db, config, sources=sources, turns=turns)
    if history:
        from scripts.learning_problems import retain_input_labels

        retain_input_labels(history, attempts.values())
    retries = _retry_inputs(attempts) if sources is not None else {}
    versions = defaultdict(_stats)
    families = defaultdict(set)
    measured = defaultdict(dict)
    for turn, attempt in attempts.items():
        if attempt.get('first_attempt', turn) != turn:
            continue
        name, version, family = (attempt[key] for key in ('name', 'version', 'family'))
        if family is not None and attempt.get('matchable', True):
            # Fresh checked inputs count independently. Same-input user
            # confirmations can establish repetition across sessions.
            if turn in retries:
                identity = version, retries[turn]
            else:
                identity = (version, attempt['input']) if attempt['verified'] else turn[:2]
            families[name, family].add(identity)
    for identity, count in reads.items():
        versions[identity]['loaded_turns'] = count
        versions[identity]['unmeasured_loads'] = count
    for turn, attempt in attempts.items():
        kinds = attempt['verdicts']
        if not kinds:
            continue
        first = attempt.get('first_attempt', turn)
        original = attempts[first]
        name, version, family = (original[key] for key in ('name', 'version', 'family'))
        versions[name, version]['unmeasured_loads'] -= 1
        identity = ((family, original['input']) if family and original['verified']
                    else retries.get(first, (family, *first[:2])))
        previous = measured[name, version].get(identity)
        current = {
            'family': family if original.get('matchable', True) else None,
            'repeated': original.get('matchable', True) and len(families[name, family]) > 1,
            'bad': bool(kinds & {'failure', 'correction'}) or 'first_attempt' in attempt,
            'corrected': 'correction' in kinds,
            'failed': 'failure' in kinds,
            'verified': attempt['verified'],
            'native_failure': attempt['native_failure'],
        }
        if previous is not None:
            # A successful replay cannot erase a correction's original family.
            # Conflicting corrections cannot be attributed by delivery order.
            if _family_evidence(previous) > _family_evidence(current):
                current['family'] = previous['family']
                current['repeated'] = previous['repeated']
            elif _family_evidence(previous) == _family_evidence(current) and previous['family'] != current['family']:
                current['family'] = None
            for field in ('bad', 'corrected', 'failed', 'verified', 'native_failure'):
                current[field] |= previous[field]
        if include_evidence:
            current['receipts'] = previous['receipts'] if previous else []
            current['receipts'].append((original, attempt))
        measured[name, version][identity] = current
    for key, records in measured.items():
        summary = versions[key]
        for task in records.values():
            passed = not task['bad']
            summary['measured_tasks'] += 1
            summary['first_pass'] += passed
            summary['corrections'] += task['corrected']
            summary['failures'] += task['failed']
            summary['independently_checked_first_pass'] += task['verified'] and passed
            summary['repeated_tasks'] += task['repeated']
            summary['repeated_first_pass'] += task['repeated'] and passed
        summary['repeated_first_pass_rate'] = _ratio(summary['repeated_first_pass'], summary['repeated_tasks'])
    return versions, measured, coverage


def status(db, config):
    """Return observation coverage and measured first-pass rates without retaining task text."""
    policy = continuous_controls(config)
    if not policy or not policy.get('track_reuse_after_patch', True):
        return {'status': 'disabled'}
    versions, _, coverage = _summarize(db, config)
    numerator = sum(row['repeated_first_pass'] for row in versions.values())
    denominator = sum(row['repeated_tasks'] for row in versions.values())
    return {
        'status': 'ok', 'observed_turns': coverage,
        'repeated_first_pass': numerator, 'repeated_tasks': denominator,
        'repeated_first_pass_rate': _ratio(numerator, denominator),
        'versions': [{'name': name, 'version': version, **row}
                     for (name, version), row in sorted(versions.items())],
    }


def current_assessment(db, config, *, candidates=()):
    """Keep the live estimate independent of Curator and frozen review plans."""
    from scripts.learning_assessment import current_assessment as assess

    return assess(db, config, candidates=candidates)


def _matched_rate(rows):
    """Keep the same mix on both sides when the volumes per client or family shift."""
    counts = Counter(r['family'] for r in rows)
    passed = Counter(r['family'] for r in rows if not r['bad'])
    return _ratio(fsum(passed[k] / n for k, n in counts.items()), len(counts))


class _Period:
    def __init__(self, confirmed_at):
        self.confirmed_at = confirmed_at
        self.single = confirmed_at is not None
        # True for a whole task, False for a single valid read in a split task,
        # None for an out-of-period read. Older evidence may have no read at all.
        self.reads = {}
        self.mirrors = {}

    def allows(self, row):
        if self.single and row['harness'] == 'hermes' and 'details' in row.keys():
            # The automatic import binds this ID to the profile. Two profiles
            # can use identical session and turn names for different evidence.
            from scripts.learning_observations import hermes_attempts

            links = hermes_attempts(_mapping(row['details']))
            known = [self.mirrors[key] for key in links if key in self.mirrors]
            if known:
                return any(known)
        return self.reads.get(_key(row), self.single)


def publication_turns(db, config, *, recheck=None, candidates=None):
    """Map dated reads to whether their entire task belongs to the same period."""
    from itertools import groupby
    from scripts.learning import skill_source, staged_candidates
    from scripts.learning_assessment import _periods, in_period, revision_groups
    from scripts.learning_journal import _digest

    if not config.get('state'):
        return {}
    if candidates is None:
        candidates = staged_candidates(config['state'], limit=None, publication_times=True, recheck=recheck)
    windows = {}
    allowed = {}
    for (source, name), rows in revision_groups(candidates).items():
        settings = config.get('skills', {}).get(name)
        if not settings or name in config.get('excluded_skills', ()):
            continue
        try:
            if source != _digest(str(skill_source(config, settings))):
                continue
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            continue
        path = _periods(rows)
        if any(after is None for _, _, after in path.values()):
            continue  # Only a single legacy revision has no dated period.
        confirmed_at = rows[0]['publication_ms'][1] if len(rows) == 1 and path else None
        for row in rows:
            for field in ('source_hash', 'candidate_hash'):
                allowed[name, row.get(field)] = _Period(confirmed_at)
        # A broken chain must not fall back to the full snapshot history.
        for row, before, after in path.values():
            if after and after[1] == float('inf'):
                windows[source, name, row['source_hash']] = before
                windows[source, name, row['candidate_hash']] = after
    if not windows or not db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_attempts'").fetchone():
        return allowed

    scope = _digest(config.get('scope'), str(config.get('root')))
    # A linked reply with no read can correct the earlier result. Its own
    # delivery time does not extend the period in which the skill was used.
    from scripts.learning_journal_schema import enabled

    attempts = (a for a in _journal_reads(db, mirrors=enabled(config), scope=scope) if a['source_id'])
    for _, task in groupby(attempts, key=lambda a: a['task']):
        rows = list(task)
        complete = {}
        for row in rows:
            name, version = row['skill'], row['version']
            period = windows.get((row['source_id'], name, version))
            if not period:
                continue
            window = allowed[name, version]
            eligible = None
            if _bound(row) and in_period((row,), period):
                # Across an exchange only an independent failure on this read
                # can stand alone. Never borrow the verdict of another attempt.
                if period not in complete:
                    complete[period] = in_period(rows, period)
                eligible = complete[period]
            window.reads[_publication_key(row)] = eligible
            if window.single and row['origin'] == 'hermes_mirror':
                window.mirrors[row['id']] = eligible
    return allowed


def period_rows(rows, turns):
    return rows if turns is None else [row for row in rows if turns.allows(row)]


def _publication_summary(db, config, *, turns=None, include_evidence=False, history=None):
    """Measure only the enrolled source in the right publication period."""
    from scripts.learning import skill_source
    from scripts.learning_journal import _digest

    scope = _digest(config.get('scope'), str(config.get('root')))
    sources = set()
    for name, settings in config.get('skills', {}).items():
        if name in config.get('excluded_skills', ()):
            continue
        try:
            sources.add((scope, name, _digest(str(skill_source(config, settings)))))
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            continue
    if turns is None:
        turns = publication_turns(db, config)
    return _summarize(db, config, sources=sources, turns=turns, include_evidence=include_evidence,
                      history=history)


def publication_outcomes(db, config, *, turns=None, include_evidence=False, repairs=None, history=None):
    """Give each frozen review plan a version comparison drawn from one journal view."""
    policy = continuous_controls(config)
    if not policy or not policy.get('track_reuse_after_patch', True):
        return lambda *_: {}
    from scripts.learning_journal import _digest

    versions, measured, _ = _publication_summary(db, config, turns=turns, history=history,
                                                 include_evidence=include_evidence or bool(repairs))

    def compare(name, current, previous, *, repair=None):
        active = measured.get((name, current), {})
        baseline = measured.get((name, previous), {})
        recurring, withheld = {}, {}
        if repairs and (prior := repairs.get((name, current))):
            repair = dict(prior, status='awaiting_use', evidence=[])
        if repair is not None:
            from scripts.learning_repair_history import observe

            recurring, withheld = observe(repair, active, baseline)
            active = {key: item for key, item in active.items() if key not in withheld}
        comparable = ({item['family'] for item in baseline.values()}
                      & {item['family'] for item in active.values()}) - {None}
        matched = {
            label: [item for item in data.values() if item['family'] in comparable]
            for label, data in [('active', active), ('previous', baseline)]
        }
        rate = {label: _matched_rate(rows) for label, rows in matched.items()}
        trend = 'insufficient_evidence'
        if comparable:
            trend = ('higher_observed_first_pass' if rate['active'] > rate['previous'] else
                     'lower_observed_first_pass' if rate['active'] < rate['previous'] else 'same_observed_first_pass')
        passing_families = {item['family'] for item in matched['previous'] if not item['bad']}
        linked = {key: item['family'] for key, item in active.items()
                  if item['bad'] and item['family'] in passing_families}
        # A repaired family can have only failures on its predecessor.
        # Reuse the same confirmation policy for fresh recurrences.
        linked.update(recurring)
        linked_failures = sorted(map(repr, linked))
        repeated = any(count >= 2 for count in Counter(linked.values()).values())
        native_failures = sorted(repr(key) for key, item in active.items() if item['native_failure'])
        signals = []
        if policy.get('detect_regressions', True):
            if linked.keys() - recurring.keys():
                signals.append('correction_or_failure_in_previously_passing_family')
            if recurring:
                signals.append('adverse_result_after_repair')
            if native_failures:
                signals.append('independently_checked_failure')
        result = {
            'active': {'version': current, **versions.get((name, current), _stats())},
            'previous': {'version': previous, **versions.get((name, previous), _stats())} if previous else None,
            'matched_families': len(comparable),
            'matched_measured_tasks': {label: len(rows) for label, rows in matched.items()},
            'matched_first_pass_rate': rate,
            'observed_trend': trend,
            'signals': signals,
            'risk': bool(signals and (repeated or native_failures)),
            'signal_hash': (sha256(json.dumps([linked_failures, native_failures]).encode()).hexdigest()
                            if signals else None),
        }
        if include_evidence:
            from scripts.learning_problems import evidence

            result['evidence'] = evidence(active, baseline, linked)
            if withheld:
                result['withheld'] = evidence(withheld, {}, {}, withheld=True)
            if recurring:
                recurring_units = {_digest(k) for k in recurring}
                result.setdefault('withheld', []).extend(
                    fact for fact in result['evidence']
                    if fact['basis'] == 'linked_signal' and fact['unit_id'] in recurring_units)
        return result

    return compare
