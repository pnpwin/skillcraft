"""Deterministic grouping of natively verified repair and recovery evidence."""
from collections import Counter
from hashlib import sha256
from pathlib import PurePosixPath
import json
import re
import sqlite3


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


def _verified_repair_check(failure, repair):
    """Distinguish a known transformation from a match against a fixed example."""
    from scripts.grade import FIXTURE_MULTISET_CHECK
    from scripts.learning import sanitize

    checks = failure['case']['checks']
    before, after = failure['checks'], repair['checks']
    texts = [check['text'] for check in checks]
    if (_digest(checks) != _digest(repair['case']['checks']) or texts != [result['text'] for result in before]
            or texts != [result['text'] for result in after]):
        return None
    failed = [check for check, result in zip(checks, before, strict=True) if not result['passed']]
    if len(failed) != 1:
        return None
    check = failed[0]
    failed_proof, repaired_proof = failure['proof'], repair['proof']
    input_rows = failed_proof.get('input_rows_sha256')
    if (len(input_rows or ()) != sum(entry['type'] == FIXTURE_MULTISET_CHECK for entry in checks)
            or input_rows != repaired_proof.get('input_rows_sha256')
            or failed_proof['session_fixture_hashes'] != repaired_proof['session_fixture_hashes']):
        return None
    output_file, output_path = check.get('file'), check.get('path', [])
    if (not isinstance(output_file, str) or not isinstance(output_path, list)
            or any(type(part) not in (str, int) for part in output_path)):
        return None
    failed_bytes = failed_proof['artifacts'].get(output_file)
    repaired_bytes = repaired_proof['artifacts'].get(output_file)
    if not failed_bytes or not repaired_bytes or failed_bytes == repaired_bytes:
        return None
    if check['type'] in ('equals', 'json_equals', 'json_multiset_equals') and 'value' in check:
        # A fixed answer says nothing about how to derive it on a new input.
        return {'type': check['type'], 'sha256': _digest(check)}
    if check['type'] != FIXTURE_MULTISET_CHECK:
        return None

    def literal(value):
        return '`' + json.dumps(value, separators=(',', ':')).replace('`', r'\u0060') + '`'

    def array(role, path):
        return f'the {role} JSON array at {literal(path)}' if path else f'the {role} JSON array'

    source = array('input', check['input'].get('path', []))
    output = array('report', output_path)
    projection = (f', comparing only report keys {literal(check["row_fields"])} with the corresponding input positions'
                  if 'row_fields' in check else '')
    condition = f'the task requires {output} to contain the same rows as {source}{projection}'
    rule = ('Before returning the report, compare those rows as multisets, including duplicate counts. '
            'Correct any missing or extra rows.')
    if len(condition) > 350 or sanitize(condition) != condition:
        return None
    return {'type': FIXTURE_MULTISET_CHECK, 'sha256': _digest(check), 'applies_when': condition, 'rule': rule}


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


def _native_items(db, config, source_ids=()):
    if (not isinstance(config, dict) or config.get('automation_needs_approval') is True
            or not isinstance(config.get('fingerprint'), str)
            or config.get('automation') is None):
        return []
    from scripts.learning_experience import protected_file_hashes, protected_row_hashes
    from scripts.learning_scheduler_registry import Inspection

    protected = protected_file_hashes(config)
    protected_rows = None
    excluded = set(config.get('excluded_skills') or ())
    excluded.update(config.get('exclude') or ())
    approved_topics = (config.get('automation_inputs') or {}).get('cases') or {}
    allowed_topics = [topic for topic, value in approved_topics.items()
                      if isinstance(value, dict) and isinstance(value.get('train'), dict)
                      and value['train'].get('sha256')]
    if not allowed_topics:
        return []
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
                protected_rows = protected_row_hashes(config, recheck=db.check if isinstance(db, Inspection) else None)
            except (OSError, KeyError, TypeError, ValueError):
                # Keep the observation for diagnosis, but do not queue an
                # episode while its protected inputs cannot be checked.
                return []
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
    return candidates


def episodes(db, config, *, source_ids=()):
    """Return bounded, model-safe episodes grouped by (topic, skill, version).

    Each item links a failed observation to a passing one, or joins ordered
    native commands to an independently checked passing artifact. Holdout removal belongs immediately
    upstream: callers must filter source observations with the current reflection
    holdout policy before exposing episode summaries to a model.
    """
    return _episodes_from_items(_native_items(db, config, source_ids))


def _episodes_from_items(candidates):
    grouped = {}
    pending = {}
    emitted_inputs = set()
    emitted_groups = set()
    claimed_events = set()
    tool_groups = set()
    claimed_tool_events = set()
    for item in reversed(candidates):  # SQLite supplied newest first.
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
        episode = {
            'failure_id': fr['id'], 'repair_id': row['id'], 'group': group,
            'family': failure['family'], 'summary': summary,
        }
        if check := _verified_repair_check(failure, item):
            episode['verified_repair_check'] = check
        grouped.setdefault(key, []).append(episode)
    return grouped


def _task_turn(row):
    return row['harness'], row['session'], row['turn']


def _task_input(item):
    row = item['row']
    return row['topic'], row['skill'], row['version'], item['identity']


def _successful_native_item(item):
    from scripts.harness import HARNESSES

    row, proof = item['row'], item['proof']
    if (row['harness'] not in HARNESSES or row['kind'] not in {'success', 'correction'}
            or not all(check['passed'] for check in item['checks'])):
        return False
    if item['details'].get('history_import') or item['details'].get('historical_context'):
        return False
    for action in item['actions']:
        command = action.get('command_evidence')
        if (action.get('completed') is not True or action.get('status') not in ('ok', 'unknown')
                or action.get('history_import')
                or (command is not None and (not isinstance(command, dict) or command.get('outcome') != 'completed'))):
            return False
    # Reconstruct the native receipt identity. Manual checks cannot mint a
    # completion receipt, and Hermes witnesses include the enrolled profile.
    identity = {key: value for key, value in proof.items() if key not in {'dataset_sha256', 'config_sha256'}}
    receipt = sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    witness = [*_task_turn(row), f"{receipt}:{row['kind']}", row['kind']]
    if item['profile']:
        witness.append(item['profile'])
    return json.loads(row['witness']) == witness


def _approved_task_case(item, approved, root):
    from scripts.inputs import input_specs

    snapshot, case = approved
    proof, stored = item['proof'], item['case']
    fields = ('id', 'prompt', 'expectations', 'checks')
    if any(stored.get(field) != case.get(field) for field in fields):
        return False
    if ([check['text'] for check in item['checks']] != [check['text'] for check in case['checks']]
            or set(proof['artifacts']) != {check['file'] for check in case['checks']}):
        return False
    specs = input_specs(case.get('files', []), root)
    files = [{field: spec[field] for field in ('source', 'destination', 'role')} for spec in specs]
    if files != stored.get('files'):
        return False
    fixtures = {spec['destination']: snapshot['fixtures'].get(PurePosixPath(spec['source']).relative_to(root).as_posix())
                for spec in specs}
    if fixtures != proof['session_fixture_hashes']:
        return False
    inspections = proof.get('inspection_event_hashes')
    writers = proof.get('artifact_write_event_hashes')
    if writers:
        writer_inputs = proof.get('artifact_write_input_hashes')
        approved_inputs = {fixtures[spec['destination']] for spec in specs if spec['role'] != 'artifact'}
        if (inspections is not None or len(writers) != len(set(writers)) or not isinstance(writer_inputs, dict)
                or writer_inputs.keys() != proof['artifacts'].keys()
                or any(digest not in approved_inputs for digest in writer_inputs.values())):
            return False
    elif len(inspections) != 2 or len(set(inspections)) != 2:
        return False
    identity = {'topic': item['row']['topic'], 'case_id': case['id'], 'prompt': case['prompt'],
                'expectations': case.get('expectations', []), 'checks': case['checks'],
                'fixtures': [{'destination': spec['destination'], 'role': spec['role'],
                              'sha256': fixtures[spec['destination']]} for spec in specs]}
    return _digest(identity) == proof['input_hash']


def task_successes(db, config, *, original=None):
    """Return the earliest unambiguous checked task per independent input and skill version."""
    from scripts.learning import approval_still_current, selected_version
    from scripts.learning_automation import automation_approval
    from scripts.learning_experience import holdout_resource_guard
    from scripts.learning_observations import _approved_train_rows
    from scripts.learning_reflection import _holdout_cases, _without_holdout

    if (not isinstance(config, dict) or (config.get('automation') or {}).get('reflect') is not True
            or ('sources' in config and 'sessions' not in config['sources'])):
        return {}
    try:
        items = _native_items(db, config)
        if not items or automation_approval(config) != config.get('automation_inputs'):
            return {}
        if (approval := config.get('approval')) and not approval_still_current(config, approval):
            return {}
        holdout = _holdout_cases(config, db)
        protected = holdout_resource_guard(config)
        eligible_ids = {row['id'] for row in _without_holdout(
            db, [item['row'] for item in items], holdout, include_case_material=True, config=config,
        )}
        approved = {}
        for topic, snapshot, case in _approved_train_rows(config, inspection=True):
            key = topic, case['id']
            approved[key] = None if key in approved else (snapshot, case)
    except (OSError, sqlite3.Error, KeyError, RuntimeError, TypeError, ValueError):
        return {}

    episodes = _episodes_from_items(items)
    repaired = {episode.get('repair_id', episode.get('source_id'))
                for group in episodes.values() for episode in group}
    covered_inputs = {_task_input(item) for item in items if item['row']['id'] in repaired}
    turn_counts = Counter(_task_turn(item['row']) for item in items)
    successes, seen_inputs = {}, set()
    # Recovery has already verified the live candidate and its saved pre-swap tree.
    versions = {original[0]: original[1]} if original else {}
    for item in reversed(items):
        row = item['row']
        turn, input_key = _task_turn(row), _task_input(item)
        case = approved.get((row['topic'], row['case_id']))
        if (turn_counts[turn] != 1 or input_key in covered_inputs or input_key in seen_inputs
                or row['id'] not in eligible_ids or case is None):
            continue
        try:
            if (not _successful_native_item(item) or not _approved_task_case(item, case, config['root'])
                    or (row['skill'] and selected_version(config, row['skill'], versions) != row['version'])
                    or any(protected(None, check['text'].encode()) for check in item['checks'])):
                continue
        except (OSError, KeyError, RuntimeError, TypeError, ValueError):
            continue
        checks = [_safe(check['text'], 160) for check in item['checks']]
        if not all(checks):
            continue
        seen_inputs.add(input_key)
        successes[turn] = {
            'id': row['id'], 'input': item['identity'], 'family': item['family'],
            'topic': row['topic'], 'skill': row['skill'], 'version': row['version'],
            'proof_hash': _digest([item['proof'], item['checks'], item['profile']]),
            'events': sorted(item['proof']['tool_event_hashes']), 'checks': checks,
        }
    return successes
