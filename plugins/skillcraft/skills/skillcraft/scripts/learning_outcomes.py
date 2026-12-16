"""Measure checked first-pass outcomes for exact, journaled skill versions."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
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


def _attempts(db, config):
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
    for row in db.execute("""
        SELECT harness,session,turn,kind,skill,version,topic,case_id,details,excerpt
        FROM observations WHERE kind IN ('success','failure','correction')
        ORDER BY id
        """):
        attempt = attempts.get(_key(row))
        if not attempt or (attempt['name'], attempt['version']) != (row['skill'], row['version']):
            continue
        details = _mapping(row['details'])
        proof = details.get('proof')
        native = (isinstance(proof, dict) and proof.get('provenance') == 'native'
                  and proof.get('case_id') == row['case_id'] and isinstance(proof.get('input_hash'), str)
                  and proof.get('artifacts') and proof.get('tool_event_hashes')
                  and (proof.get('skill'), proof.get('version')) == (row['skill'], row['version']))
        feedback = (details.get('review_turn') and details['review_turn'] != row['turn']
                    and bool(row['excerpt'].strip()) and not details.get('ambiguous_use'))
        if not (native or feedback) or details.get('historical_context') or details.get('history_import'):
            continue
        attempt['verdicts'].add(row['kind'])
        if native:
            attempt['family'] = ('approved_case', row['topic'], row['case_id'])
            attempt['input'] = proof['input_hash']
            attempt['verified'] = True
            if row['kind'] == 'failure':
                attempt['native_failure'] = True
    if 'task_checks' in tables:
        for row in db.execute("""
            SELECT harness,session,turn,receipt FROM task_checks WHERE status='verified'
            """):
            attempt = attempts.get(_key(row))
            if not attempt:
                continue
            receipt = _mapping(row['receipt'])
            facts = receipt.get('result')
            if (receipt.get('bindings') != {attempt['name']: attempt['version']}
                    or not isinstance(facts, dict) or not receipt.get('tools')
                    or not isinstance(receipt.get('events'), list) or receipt.get('writer') not in receipt['events']
                    or not all(isinstance(facts.get(key), str) and facts[key] for key in ('family', 'input'))
                    or not facts.get('checks')):
                continue
            if not attempt['verified']:
                attempt['family'] = ('checked_task', facts['family'])
                alias = facts.get('normalized_body')
                attempt['input'] = alias if isinstance(alias, str) and alias else facts['input']
            attempt['verified'] = True
            attempt['verdicts'].add('correction' if receipt.get('corrected') else 'success')
    return attempts, loaded, coverage


def checked_instruction(db, config, name, version, instruction):
    """Require a grounded match and a checked first pass on the very same task."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_lessons'").fetchone():
        return False
    matches = db.execute('''
        SELECT DISTINCT o.harness,o.session,o.turn
        FROM learning_lessons l, json_each(l.lesson, '$.inferred_instruction_use') i
        JOIN observations o ON o.id=json_extract(i.value,'$.source_id')
        WHERE json_extract(i.value,'$.basis')='model_inference' AND o.kind='task'
          AND json_extract(i.value,'$.skill')=? AND json_extract(i.value,'$.version')=?
          AND json_extract(i.value,'$.instruction_sha256')=?
          AND o.id IN (SELECT value FROM json_each(l.source_rows))
    ''', (name, version, sha256(instruction.encode()).hexdigest())).fetchall()
    if not matches:
        return False
    attempts, _, _ = _attempts(db, config)
    for row in matches:
        task = attempts.get(_key(row))
        if (task and task['verified'] and (task['name'], task['version']) == (name, version)
                and task['verdicts'] == {'success'}):
            return True
    return False


def _stats():
    return dict(loaded_turns=0, measured_tasks=0, unmeasured_loads=0, first_pass=0,
                corrections=0, failures=0, independently_checked_first_pass=0,
                repeated_tasks=0, repeated_first_pass=0, repeated_first_pass_rate=None)


def _ratio(numerator, denominator):
    return round(numerator / denominator, 4) if denominator else None


def _summarize(db, config):
    attempts, reads, coverage = _attempts(db, config)
    versions = defaultdict(_stats)
    families = defaultdict(set)
    measured = defaultdict(dict)
    for turn, attempt in attempts.items():
        name, version, family = (attempt[key] for key in ('name', 'version', 'family'))
        if family is not None:
            # Fresh checked inputs count independently. Same-input user
            # confirmations can establish repetition across sessions.
            identity = (version, attempt['input']) if attempt['verified'] else turn[:2]
            families[name, family].add(identity)
    for identity, count in reads.items():
        versions[identity]['loaded_turns'] = count
        versions[identity]['unmeasured_loads'] = count
    for turn, attempt in attempts.items():
        kinds = attempt['verdicts']
        if not kinds:
            continue
        name, version, family = (attempt[key] for key in ('name', 'version', 'family'))
        versions[name, version]['unmeasured_loads'] -= 1
        identity = (family, attempt['input']) if family and attempt['verified'] else (family, *turn[:2])
        previous = measured[name, version].get(identity)
        current = {
            'family': family,
            'repeated': len(families[name, family]) > 1,
            'bad': bool(kinds & {'failure', 'correction'}),
            'corrected': 'correction' in kinds,
            'failed': 'failure' in kinds,
            'verified': attempt['verified'],
            'native_failure': attempt['native_failure'],
        }
        if previous is not None:
            for field in ('bad', 'corrected', 'failed', 'verified', 'native_failure'):
                current[field] |= previous[field]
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


def publication_outcomes(db, config):
    """Give each frozen review plan a version comparison drawn from one journal view."""
    policy = continuous_controls(config)
    if not policy or not policy.get('track_reuse_after_patch', True):
        return lambda *_: {}
    versions, measured, _ = _summarize(db, config)

    def compare(name, current, previous):
        active = measured.get((name, current), {})
        baseline = measured.get((name, previous), {})
        comparable = ({item['family'] for item in baseline.values()}
                      & {item['family'] for item in active.values()}) - {None}
        matched = {
            label: [item for item in data.values() if item['family'] in comparable]
            for label, data in [('active', active), ('previous', baseline)]
        }
        rate = {label: _ratio(sum(not row['bad'] for row in rows), len(rows))
                for label, rows in matched.items()}
        trend = 'insufficient_evidence'
        if comparable:
            trend = ('higher_observed_first_pass' if rate['active'] > rate['previous'] else
                     'lower_observed_first_pass' if rate['active'] < rate['previous'] else 'same_observed_first_pass')
        passing_families = {item['family'] for item in matched['previous'] if not item['bad']}
        linked_failures = sorted(
            repr(key) for key, item in active.items()
            if item['bad'] and item['family'] in passing_families
        )
        native_failures = sorted(repr(key) for key, item in active.items() if item['native_failure'])
        signals = []
        if policy.get('detect_regressions', True):
            if linked_failures:
                signals.append('correction_or_failure_in_previously_passing_family')
            if native_failures:
                signals.append('independently_checked_failure')
        return {
            'active': {'version': current, **versions.get((name, current), _stats())},
            'previous': {'version': previous, **versions.get((name, previous), _stats())} if previous else None,
            'matched_families': len(comparable),
            'matched_measured_tasks': {label: len(rows) for label, rows in matched.items()},
            'matched_first_pass_rate': rate,
            'observed_trend': trend,
            'signals': signals,
            'risk': bool(signals and (len(linked_failures) >= 2 or native_failures)),
            'signal_hash': (sha256(json.dumps([linked_failures, native_failures]).encode()).hexdigest()
                            if signals else None),
        }

    return compare
