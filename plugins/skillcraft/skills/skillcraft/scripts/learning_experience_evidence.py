"""Deterministic grouping of independently repeated, natively verified experiences."""
from hashlib import sha256
from pathlib import PurePosixPath
import json
import re


MAX_OBSERVATIONS = 5000
MAX_CHECKS = 12
MAX_ACTIONS = 12
MAX_TOOL_EVENTS = 128


def _digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return sha256(raw.encode()).hexdigest()


def _check_rows(details):
    rows = details.get('checks')
    if not isinstance(rows, list) or not rows or len(rows) > MAX_CHECKS:
        return None
    result = []
    for row in rows:
        if (not isinstance(row, dict) or type(row.get('passed')) is not bool
                or not isinstance(row.get('text'), str) or not row['text'].strip()):
            return None
        result.append({'text': row['text'], 'passed': row['passed']})
    return result


def _proof(row, details, config):
    proof = details.get('proof')
    if (not isinstance(proof, dict) or proof.get('provenance') != 'native'
            or proof.get('output_window') != 'exclusive'
            or proof.get('snapshot_bound') is not True
            or proof.get('config_sha256') != config.get('fingerprint')
            or not isinstance(proof.get('input_hash'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', proof['input_hash'])
            or not isinstance(proof.get('dataset_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', proof['dataset_sha256'])
            or not isinstance(proof.get('artifacts'), dict) or not proof['artifacts']
            or not isinstance(proof.get('tool_event_hashes'), list)
            or not proof['tool_event_hashes']):
        return None
    hashes = proof['tool_event_hashes']
    if any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value) for value in hashes):
        return None
    if len(set(hashes)) != len(hashes):
        return None
    writer_hashes = proof.get('artifact_write_event_hashes') or proof.get('inspection_event_hashes')
    if (not isinstance(writer_hashes, list) or not writer_hashes
            or any(not isinstance(value, str) or value not in hashes for value in writer_hashes)):
        return None
    artifacts = proof['artifacts']
    if any(not isinstance(path, str) or not path or not isinstance(value, str)
           or not re.fullmatch(r'[0-9a-f]{64}', value) for path, value in artifacts.items()):
        return None
    fixtures = proof.get('session_fixture_hashes')
    case = details.get('case')
    if not isinstance(fixtures, dict) or not isinstance(case, dict):
        return None
    if not all(isinstance(path, str) and isinstance(digest, str)
               and re.fullmatch(r'[0-9a-f]{64}', digest) for path, digest in fixtures.items()):
        return None
    checks = _check_rows(details)
    if checks is None:
        return None
    # Bind the row to the version actually observed in native context.
    if proof.get('skill') != row['skill'] or proof.get('version') != row['version']:
        return None
    return proof, case, checks


def _input_identity(case, fixtures, relation_rows=None):
    """Conservative independence key from actual task data bytes, never case labels."""
    from scripts.grade import check_input_name

    try:
        relation_inputs = set(filter(None, map(check_input_name, case.get('checks', []))))
    except (AttributeError, TypeError, ValueError):
        return None
    files = case.get('files', [])
    if not isinstance(files, list) or not files:
        return None
    material = []
    for item in files:
        if not isinstance(item, dict):
            return None
        destination, role = item.get('destination'), item.get('role')
        if not isinstance(destination, str) or not isinstance(role, str):
            return None
        fixture_digest = fixtures.get(destination)
        if fixture_digest is None:
            # A proof with declared input files must bind every destination to bytes.
            return None
        if role != 'artifact':
            material.append({'role': role, 'sha256': fixture_digest, 'destination': destination})
    if not material:
        return None
    if relation_inputs:
        compared = {item['destination'] for item in material if item['destination'] in relation_inputs}
        if (compared != relation_inputs or not isinstance(relation_rows, list) or not relation_rows
                or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value)
                       for value in relation_rows)):
            return None
        return _digest(sorted(set(relation_rows)))
    # Explicit evidence inputs identify the task data when present; otherwise
    # use non-artifact fixtures. Case IDs, prompt prose, output names and check
    # expectations do not create independent data.
    evidence = [item for item in material if item['role'] == 'evidence']
    return _digest(sorted({item['sha256'] for item in evidence or material}))


def _family(topic, case):
    from scripts.grade import FIXTURE_MULTISET_CHECK, check_input_name

    checks = case.get('checks')
    if not isinstance(checks, list) or not checks:
        return None
    contract = []
    for check in checks:
        if not isinstance(check, dict):
            return None
        check_type = check.get('type')
        text = check.get('text')
        if not isinstance(check_type, str) or not isinstance(text, str):
            return None
        shape = {**check, 'text': ' '.join(text.casefold().split())}
        if check_type == 'json_multiset_equals':
            # Different source tables have different expected rows and may use
            # different output names. Preserve the JSON selector and file type.
            shape.pop('value', None)
            shape['file'] = PurePosixPath(check['file']).suffix if isinstance(check.get('file'), str) else ''
        elif check_type == FIXTURE_MULTISET_CHECK:
            try:
                check_input_name(check)
            except ValueError:
                return None
            shape['file'] = PurePosixPath(check['file']).suffix if isinstance(check.get('file'), str) else ''
            shape['input'] = {'path': check['input'].get('path', [])}
        contract.append(shape)
    return _digest({'topic': topic, 'checks': contract})


def _safe(value, limit):
    from scripts.learning_history import _excerpt

    return _excerpt(value, limit=limit).strip() if isinstance(value, str) else ''


def _actions(events):
    actions = []
    for detail in events[:MAX_ACTIONS]:
        tool, status = detail.get('tool'), detail.get('status')
        if isinstance(tool, str) and status in {'ok', 'error', 'unknown', 'timeout', 'denied', 'unavailable'}:
            actions.append({'tool': _safe(tool, 96), 'status': status,
                            'completed': detail.get('completed') is True})
    return actions


def _identity_for(row, detail, config):
    parsed = _proof(row, detail, config)
    if not parsed:
        return None
    proof, case, checks = parsed
    topic = row['topic']
    if (not topic or proof.get('case_id') != case.get('id') or row['case_id'] != case.get('id')
            or proof.get('input_hash') == ''):
        return None
    identity = _input_identity(case, proof['session_fixture_hashes'], proof.get('input_rows_sha256'))
    family = _family(topic, case)
    if identity is None or family is None:
        return None
    return proof, case, checks, identity, family


def _linked_tool_events(db, row, proof, profile):
    expected = set(proof['tool_event_hashes'])
    found = {}
    for event in db.execute("SELECT witness,details FROM observations WHERE harness=? AND session=? AND turn=? "
                            "AND kind='tool' AND (CASE WHEN json_valid(details) "
                            "THEN json_extract(details, '$.hermes_profile') END) IS ? ORDER BY id LIMIT ?",
                            (row['harness'], row['session'], row['turn'], profile, MAX_TOOL_EVENTS)):
        try:
            witness = json.loads(event['witness'])
            detail = json.loads(event['details'])
        except (TypeError, ValueError):
            continue
        if (isinstance(witness, list) and witness[5:] == ([profile] if profile else [])
                and len(witness) >= 5 and witness[:3] == [row['harness'], row['session'], row['turn']]
                and witness[4] == 'tool' and isinstance(witness[3], str) and witness[3] in expected
                and isinstance(detail, dict)):
            found[witness[3]] = {**detail, 'event_sha256': witness[3]}
    return list(found.values()) if expected == found.keys() else None


def _failed_input_identity(item):
    """Keep passing inputs from creating extra votes for the same failed rows."""
    from scripts.grade import FIXTURE_MULTISET_CHECK

    checks = item['case']['checks']
    outcomes = item['checks']
    row_hashes = item['proof'].get('input_rows_sha256') or []
    related = [index for index, check in enumerate(checks) if check['type'] == FIXTURE_MULTISET_CHECK]
    if (len(row_hashes) != len(related)
            or [check['text'] for check in checks] != [outcome['text'] for outcome in outcomes]):
        return item['identity']
    failed = {index for index, outcome in enumerate(outcomes) if not outcome['passed']}
    if not failed or not failed.issubset(related):
        return item['identity']
    return _digest(sorted({digest for index, digest in zip(related, row_hashes, strict=True) if index in failed}))


def _tool_recovery(item):
    """Join different commands, in source order, to one checked output."""
    from scripts.learning_tool_recovery import PROGRAMS

    artifact_paths = {sha256(path.encode()).hexdigest(): digest
                      for path, digest in item['proof']['artifacts'].items()}
    if len(item['actions']) < 2:
        return None
    # The final two observed tool completions must be the failed attempt and
    # the direct alternate write. A subsequent unknown writer cannot inherit
    # credit from the checked final artifact.
    failure, recovery = item['actions'][-2:]
    if any(action.get('completed') is not True or not isinstance(action.get('command_evidence'), dict)
           for action in (failure, recovery)):
        return None
    failed, recovered = failure['command_evidence'], recovery['command_evidence']
    artifact = recovered.get('artifact')
    if (not isinstance(artifact, str) or artifact not in artifact_paths or failed.get('artifact') != artifact
            or failed.get('outcome') != 'reported_missing_developer_tools' or recovered.get('outcome') != 'completed'
            or any(not isinstance(cmd.get('program'), str) or cmd['program'] not in PROGRAMS
                   or type(cmd.get('start')) is not int or type(cmd.get('end')) is not int
                   for cmd in (failed, recovered))
            or failed['program'] == recovered['program']
            or not 0 <= failed['start'] < failed['end'] < recovered['start'] < recovered['end']):
        return None
    row = item['row']
    return {
        'source_id': row['id'],
        'failure_event': failure['event_sha256'],
        'recovery_event': recovery['event_sha256'],
        'group': item['identity'],
        'family': _digest(['tool-recovery-v1', item['family'], row['harness'], item['profile'],
                           failed['program'], failed['outcome'], recovered['program']]),
        'summary': {
            'request': _safe(item['details'].get('prompt'), 500),
            'harness': row['harness'],
            'observed_tool_failure': {'program': failed['program'], 'diagnostic': failed['outcome'], 'event': failure['event_sha256']},
            'observed_later_command': {'program': recovered['program'], 'outcome': recovered['outcome'], 'event': recovery['event_sha256']},
            'checked_artifact_sha256': artifact_paths[artifact],
            'verified_checks': [{'text': _safe(check['text'], 160), 'passed': True} for check in item['checks']],
        },
    }


def episodes(db, config, *, source_ids=()):
    """Return bounded, model-safe episodes grouped by (topic, skill, version).

    Each item links a failed observation to a passing one, or joins ordered
    native commands to an independently checked passing artifact. Holdout removal belongs immediately
    upstream: callers must filter source observations with the current reflection
    holdout policy before exposing episode summaries to a model.
    """
    if (not isinstance(config, dict) or config.get('automation_needs_approval') is True
            or not isinstance(config.get('fingerprint'), str)
            or config.get('automation') is None):
        return {}
    from scripts.learning_experience import protected_file_hashes, protected_row_hashes

    protected = protected_file_hashes(config)
    protected_rows = None
    excluded = set(config.get('excluded_skills') or ())
    excluded.update(config.get('exclude') or ())
    approved_topics = (config.get('automation_inputs') or {}).get('cases') or {}
    allowed_topics = [topic for topic, value in approved_topics.items()
                      if isinstance(value, dict) and isinstance(value.get('train'), dict)
                      and value['train'].get('sha256')]
    if not allowed_topics:
        return {}
    placeholders = ','.join('?' for _ in allowed_topics)
    rows = db.execute(
        f"SELECT * FROM observations WHERE kind IN ('failure','correction','success') "
        f"AND topic IN ({placeholders}) AND json_extract(details,'$.proof.provenance')='native' "
        "AND json_extract(details,'$.proof.config_sha256')=? "
        "AND (? OR id IN (SELECT value FROM json_each(?))) ORDER BY id DESC LIMIT ?",
        (*allowed_topics, config['fingerprint'], not source_ids, json.dumps(sorted(source_ids)), MAX_OBSERVATIONS),
    ).fetchall()
    candidates = []
    for row in rows:
        if row['skill'] in excluded:
            continue
        try:
            details = json.loads(row['details'])
        except (TypeError, ValueError):
            continue
        parsed = _identity_for(row, details, config)
        if not parsed:
            continue
        proof, case, checks, identity, family = parsed
        relation_rows = proof.get('input_rows_sha256') or ()
        if relation_rows and protected_rows is None:
            try:
                protected_rows = protected_row_hashes(config)
            except (OSError, KeyError, TypeError, ValueError):
                # Keep the observation for diagnosis, but do not queue an
                # episode while its protected inputs cannot be checked.
                return {}
        if (proof['dataset_sha256'] in protected
                or not protected.isdisjoint(proof['session_fixture_hashes'].values())
                or (relation_rows and not protected_rows.isdisjoint(relation_rows))
                or not protected.isdisjoint(proof['artifacts'].values())):
            continue
        profile = details.get('hermes_profile') if row['harness'] == 'hermes' else None
        if row['harness'] == 'hermes' and (not isinstance(profile, str) or not re.fullmatch(r'[0-9a-f]{64}', profile)):
            continue
        actions = _linked_tool_events(db, row, proof, profile)
        if actions is None:
            continue
        # Require a current approved training case. The live dataset snapshot is
        # already represented in automation_inputs and bound by the native proof.
        approved = (config.get('automation_inputs') or {}).get('cases', {}).get(row['topic'], {})
        train = approved.get('train') if isinstance(approved, dict) else None
        if not isinstance(train, dict) or train.get('sha256') != proof['dataset_sha256']:
            continue
        candidates.append({'row': row, 'details': details, 'proof': proof, 'case': case,
                           'checks': checks, 'identity': identity, 'family': family, 'profile': profile, 'actions': actions})

    grouped = {}
    candidates.reverse()  # SQLite supplied newest first; process captures in order.
    pending = {}
    emitted_inputs = set()
    emitted_groups = set()
    claimed_events = set()
    tool_groups = set()
    claimed_tool_events = set()
    for item in candidates:
        row = item['row']
        key = (row['topic'], row['skill'], row['version'])
        if row['kind'] == 'failure' and not all(check['passed'] for check in item['checks']):
            input_key = (row['harness'], item['profile'], row['session'], key, item['proof']['input_hash'],
                         item['proof']['dataset_sha256'], item['proof']['config_sha256'])
            pending[input_key] = item
            continue
        if row['kind'] not in {'correction', 'success'} or not all(check['passed'] for check in item['checks']):
            continue
        if tool_episode := _tool_recovery(item):
            tool_group = (key, tool_episode['family'], tool_episode['group'])
            tool_events = {tool_episode['failure_event'], tool_episode['recovery_event']}
            if tool_group not in tool_groups and not tool_events & claimed_tool_events:
                tool_groups.add(tool_group)
                claimed_tool_events.update(tool_events)
                grouped.setdefault(key, []).append(tool_episode)
        input_key = (row['harness'], item['profile'], row['session'], key, item['proof']['input_hash'],
                     item['proof']['dataset_sha256'], item['proof']['config_sha256'])
        failure = pending.get(input_key)
        if not failure or failure['row']['id'] >= row['id']:
            continue
        fr = failure['row']
        if (failure['identity'] != item['identity'] or failure['family'] != item['family']
                or failure['proof']['artifacts'] == item['proof']['artifacts']):
            continue
        fail_events = set(failure['proof']['tool_event_hashes'])
        repair_events = set(item['proof']['tool_event_hashes'])
        pair_events = fail_events | repair_events
        if fail_events & repair_events or pair_events & claimed_events:
            continue
        input_identity = (key, failure['identity'])
        if input_identity in emitted_inputs:
            continue
        emitted_inputs.add(input_identity)
        group = _failed_input_identity(failure)
        if (key, group) in emitted_groups:
            continue
        emitted_groups.add((key, group))
        claimed_events.update(pair_events)
        summary = {
            'request': _safe(failure['details'].get('prompt'), 500),
            'failed_checks': [{'text': _safe(check['text'], 160), 'passed': False}
                              for check in failure['checks'] if not check['passed']],
            'verified_checks': [{'text': _safe(check['text'], 160), 'passed': True}
                                for check in item['checks']],
            'failure_actions': _actions(failure['actions']),
            'repair_actions': _actions(item['actions']),
            'reported_action': _safe(item['details'].get('answer'), 500),
            'reported_action_source': 'assistant_final_answer_self_report',
        }
        grouped.setdefault(key, []).append({
            'failure_id': fr['id'], 'repair_id': row['id'], 'group': group,
            'family': failure['family'], 'summary': summary,
        })
    return grouped
