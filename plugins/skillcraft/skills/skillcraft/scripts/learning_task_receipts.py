"""Bind a locally checked result to its own completed turn, independent of eval suites."""
from hashlib import sha256
import json
import sqlite3

from scripts.learning_defaults import candidate_limit
from scripts.learning_experience_evidence import _digest, _linked_tool_events

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_checks (
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    policy TEXT NOT NULL, snapshot TEXT NOT NULL, status TEXT NOT NULL,
    receipt TEXT, PRIMARY KEY(harness,session,turn)
);
CREATE TABLE IF NOT EXISTS task_wakes (
    policy TEXT NOT NULL, family TEXT NOT NULL, binding TEXT NOT NULL, input TEXT NOT NULL,
    ready INTEGER NOT NULL, PRIMARY KEY(policy,family,binding,input)
);
"""


def _notify(db, policy, proof):
    # A fresh pair can arrive between scheduled runs. A replay, even in a
    # different chat, does not bring the next scheduled batch forward.
    result = proof['result']
    key = policy, result['family'], _digest(proof['bindings'])
    if 'normalized_body' in result:
        # Scheduling uses the same duplicate rule as task selection. An
        # alternate spelling must not wake the worker before its normal run.
        identities = {result['input'], result['normalized_body']}
        for row in db.execute("""SELECT receipt FROM task_checks
                                 WHERE policy=? AND status='verified' AND json_valid(receipt)
                                 AND json_extract(receipt, '$.result.family')=?""", key[:2]):
            prior = json.loads(row[0])
            previous = prior['result']
            if (previous['input'] != result['input'] and prior['bindings'] == proof['bindings']
                    and identities.intersection((previous['input'], previous.get('normalized_body')))):
                return
    db.execute("""INSERT OR IGNORE INTO task_wakes
                  SELECT ?,?,?,?, EXISTS(SELECT 1 FROM task_wakes WHERE policy=? AND family=? AND binding=?)""",
               (*key, result['input'], *key))


def consume_wakes(db, config, planned):
    """Leave other checked inputs ready when the batch ran out of slots."""
    if len(planned) < candidate_limit(config['automation']):
        # Also retire obsolete notifications when no eligible work remains.
        db.execute("UPDATE task_wakes SET ready=0 WHERE ready=1")
        return
    for item in planned:
        if item['operation'] != 'reflect' or not item['name'].startswith('task-'):
            continue
        for row in item['rows']:
            result = json.loads(row['details']).get('native_result')
            if not result:
                continue
            bindings = {row['skill']: row['version']} if row['skill'] else {}
            db.execute("UPDATE task_wakes SET ready=0 WHERE policy=? AND family=? AND binding=? AND input=?",
                       (config['fingerprint'], result['family'], _digest(bindings), result['input']))


def _eligible(config):
    from scripts.learning_automation import capture_tasks
    policy = config.get('automation') or {}
    return (capture_tasks(policy)
            and not config.get('automation_needs_approval') and 'sessions' in config.get('sources', ()))


def begin(db, config, key, turn_key, prompt, inspections):
    """Register one exclusive output before the worker gets the input."""
    from scripts import learning_task_files as files, learning_task_tests as tests
    from scripts.learning_artifact_windows import (mark_uncertain_window, open_window, read_epoch,
                                                    window_transaction)
    from scripts.learning_observations import TOPIC_TAG

    from scripts.learning import SECRET

    if not _eligible(config) or TOPIC_TAG.search(prompt) or SECRET.search(prompt):
        return False
    try:
        snapshot = files.capture(config, prompt) or tests.capture(config, prompt)
        if not snapshot:
            # Keep configured inspection windows active. This read-only check
            # never declares a new file writer or supersedes an enrolled check.
            from scripts import learning_task_validation as validation

            if watch := validation.watch(config, prompt):
                db.execute("INSERT OR IGNORE INTO task_checks VALUES (?,?,?,?,?,'watching',NULL)",
                           (*turn_key, config['fingerprint'], json.dumps(watch, sort_keys=True)))
            return False
        # A registered train output must keep its original, potentially stricter checks.
        target = snapshot['output_path']
        if any('outputs/' + check['file'] == target for _, _, case in inspections for check in case['checks']):
            return False
        with window_transaction(config) as ledger:
            if ledger is not None:
                if not open_window(ledger, key, [target], epoch=read_epoch(config)):
                    return False
                db.execute("INSERT INTO task_checks VALUES (?,?,?,?,?,'pending',NULL)",
                           (*turn_key, config['fingerprint'], json.dumps(snapshot, sort_keys=True)))
                return True
        mark_uncertain_window(config, key)
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        return False
    return False


def _task_directory(event, cmd, root, harness):
    # Only for a locally recomputed output. These adapters know the effective
    # project directory even when the user omitted the optional workdir.
    if cmd.get('cwd') != str(root):
        return False
    if cmd.get('cwd_explicit', event['tool'] not in {'bash', 'shell'}) is True:
        return True
    if cmd.get('cwd_explicit') is not False:
        return False
    if harness == 'opencode':
        return event['tool'] in ('bash', 'shell')
    return (harness == 'hermes' and event['tool'] == 'terminal'
            and event.get('task_command') == cmd and cmd.get('session_cwd') is True)


def _file_scoped(event, cmd, root, harness):
    from scripts.learning_native_inspection import _successful_scoped_command

    return (_successful_scoped_command(event, cmd, str(root))
            or (cmd.get('cwd_explicit') is False and cmd.get('exit_code') == 0 and event.get('status') == 'ok'
                and _task_directory(event, cmd, root, harness)))


def _writer(events, snapshot, root, harness):
    """Attribute only the final data relation. Do not infer the command's semantics."""
    from scripts.learning_native_inspection import _inner_command, _ordered_commands, _report_command

    # The profile adapter can attest a session directory for an implicit
    # terminal call. Keep that evidence out of all configured command checks.
    events = [dict(e, native_command=e['task_command'])
              if e.get('tool') == 'terminal' and e.get('task_command') and not e.get('native_command') else e
              for e in events]
    commands = _ordered_commands(events)
    if not commands:
        return None
    source, target = snapshot['input_path'], snapshot['output_path']
    writer = None
    corrected = False
    for index, event, cmd, _ in commands:
        raw = _inner_command(cmd['command'])
        if isinstance(raw, str) and '/' in target:
            # Only the literal parent of the requested output may be prepared.
            raw = raw.removeprefix('mkdir -p ' + target.rsplit('/', 1)[0] + ' && ')
        write = _report_command(raw, str(root), project_relative=True)
        if write and write[:2] == (target, source):
            if writer is not None:
                return None
            if not _file_scoped(event, cmd, root, harness):
                # Only a failed transformation of the very same input into the
                # same output can be superseded. The final bytes are rechecked.
                if (write[2] or cmd['exit_code'] == 0 or event['status'] != 'error'
                        or not _task_directory(event, cmd, root, harness)):
                    return None
                corrected = True
                continue
            writer = index
        elif write and target == write[0]:
            return None
        elif cmd.get('exit_code') != 0 and any(path in str(cmd['command']) for path in (source, target)):
            return None
    if writer is None:
        return None
    for event in events[writer + 1:]:
        command = event.get('native_command')
        if command is not None:
            if not _file_scoped(event, command, root, harness):
                return None
        elif event['status'] != 'ok' or event['tool'].lower() not in ('read', 'read_file'):
            return None
    return sha256(events[writer]['id'].encode()).hexdigest(), corrected


def _direct_file_writer(events, snapshot, root):
    """Check Hermes file-tool receipts independently of terminal command recovery."""
    from pathlib import Path
    import os

    def path_hash(key):
        return sha256(os.fsencode(Path(root) / snapshot[key])).hexdigest()

    read = False
    writer = None
    for event in events:
        receipt = event.get('task_file')
        tool, status = event.get('tool'), event.get('status')
        if not isinstance(receipt, dict) or not event.get('completed') or event.get('native_conflict'):
            return None
        if tool == 'read_file' and status == 'ok':
            if receipt.get('path') == path_hash('input_path'):
                read = True
            elif not writer or receipt.get('path') != path_hash('output_path'):
                return None
        elif tool == 'read_file' and status == 'error' and receipt.get('absent') is True:
            # Checking that the requested new destination does not exist is benign.
            if writer or receipt.get('path') != path_hash('output_path'):
                return None
        elif tool == 'write_file' and status == 'ok' and read and not writer:
            if receipt.get('path') != path_hash('output_path') or not receipt.get('output'):
                return None
            writer = sha256(event['id'].encode()).hexdigest(), receipt['output']
        elif not (tool in {'terminal', 'execute_code'} and status in {'error', 'denied'}
                  and receipt.get('not_run') is True):
            return None
    return writer


def report_evidence(db, key, receipt, *, counts=None):
    """Bind the check to the exact retained reply. Never retain the count or the label."""
    from scripts.learning_journal import DIGEST, _digest as fingerprint
    from scripts.learning_observations import LEGACY_EXCERPT_LIMIT
    from scripts.learning_task_files import reported_count

    stored = receipt.get('report')
    if not counts and not isinstance(stored, dict):
        return None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observed_turns'").fetchone():
        return None
    turn = db.execute("""SELECT t.prompt,t.answer FROM observed_turns t
        JOIN messages u USING(harness,session,turn) JOIN messages m USING(harness,session,turn)
        WHERE t.harness=? AND t.session=? AND t.turn=? AND u.role='user' AND m.role='assistant'
          AND t.prompt=u.excerpt AND t.answer=m.excerpt""", key).fetchone()
    if not turn or not all(isinstance(s, str) and 0 < len(s) < LEGACY_EXCERPT_LIMIT for s in turn):
        return None
    if counts:
        target = reported_count(*turn, counts, receipt['result']['output'])
    else:
        target = stored.get('target')
    if not isinstance(target, str) or not DIGEST.fullmatch(target):
        return None
    check = fingerprint(target, key, *turn, {k: v for k, v in receipt.items() if k != 'report'})
    if counts:
        receipt['report'] = {'target': target, 'check': check}
    elif stored.get('check') == check:
        return target


def finish(db, config, key, turn_key, bindings, events, complete, *, joint=None):
    from scripts import learning_task_files as files, learning_task_tests as tests
    from scripts.learning_artifact_windows import (close_window, proof_epoch_is_current, read_epoch,
                                                    window_transaction)

    pending = db.execute("SELECT * FROM task_checks WHERE harness=? AND session=? AND turn=? AND status IN ('pending','watching')",
                         turn_key).fetchone()
    if pending is None:
        return False
    observing = pending['status'] == 'watching'
    status, receipt = 'missing_evidence', None
    epoch = None
    try:
        epoch = read_epoch(config)
        snapshot = json.loads(pending['snapshot'])
        if (complete and _eligible(config) and pending['policy'] == config['fingerprint']
                and (len(bindings) <= 1 or joint is not None and not observing)):
            corrected = False
            counts = {}
            if observing:
                from scripts import learning_task_validation as validation

                outcome = validation.observe(config, snapshot, events)
            elif snapshot.get('operation') == 'native-test':
                outcome = tests.diagnostic(config, snapshot, events)
            elif turn_key[0] == 'hermes' and any(e.get('tool') == 'write_file' for e in events):
                outcome = None
                if direct := _direct_file_writer(events, snapshot, config['root']):
                    writer, expected = direct
                    status = 'result_mismatch'
                    facts = files.verify(config, snapshot, counts=counts)
                    if facts['output'] == expected:
                        outcome = facts, writer
            elif completed := _writer(events, snapshot, config['root'], turn_key[0]):
                writer, corrected = completed
                status = 'result_mismatch'
                outcome = files.verify(config, snapshot, counts=counts), writer
            else:
                outcome = None
            if outcome:
                facts, witness = outcome
                ids = [sha256(event['id'].encode()).hexdigest() for event in events]
                row = dict(zip(('harness', 'session', 'turn'), turn_key))
                tools = _linked_tool_events(db, row, {'tool_event_hashes': ids}, None)
                if tools and all(t.get('completed') is True for t in tools):
                    receipt = dict(result=facts, writer=witness, events=ids, bindings=bindings, tools=_digest(tools))
                    if corrected:
                        receipt['corrected'] = True
                    if counts and len(bindings) == 1 and not corrected:
                        report_evidence(db, turn_key, receipt, counts=counts)
                    status = 'diagnostic' if facts.get('draft_only') is True else 'verified'
    except (OSError, ValueError, TypeError, KeyError, RecursionError, sqlite3.Error):
        receipt = None
    if observing:
        if receipt is None:
            db.execute("DELETE FROM task_checks WHERE harness=? AND session=? AND turn=?", turn_key)
        else:
            db.execute("UPDATE task_checks SET status=?,snapshot=?,receipt=? WHERE harness=? AND session=? AND turn=?",
                       (status, json.dumps(snapshot, sort_keys=True), json.dumps(receipt, sort_keys=True), *turn_key))
            _notify(db, config['fingerprint'], receipt)
        return False  # The configured artifact window still needs its normal completion.
    try:
        with window_transaction(config) as ledger:
            exclusive = ledger is not None and close_window(ledger, key, epoch=epoch)
        if not exclusive or not proof_epoch_is_current(config, epoch):
            status, receipt = 'uncertain_window', None
    except (OSError, sqlite3.Error, ValueError):
        status, receipt = 'uncertain_window', None
    if len(bindings) > 1 and joint is not None and receipt and status == 'verified':
        joint.update(origin='task_check', status='correction' if receipt.get('corrected') else 'success',
                     artifacts={'output': receipt['result'].get('output')})
        # Preserve the old publication gate and do not wake a worker on a joint proof.
        receipt, status = None, 'missing_evidence'
    if receipt is not None and status == 'verified':
        _notify(db, config['fingerprint'], receipt)
    db.execute("UPDATE task_checks SET status=?,receipt=? WHERE harness=? AND session=? AND turn=?",
               (status, json.dumps(receipt, sort_keys=True) if receipt else None, *turn_key))
    return True


def checked_tasks(db, config, *, original=None):
    """Reconstruct evidence from the local journal and the exact independently checked files."""
    from scripts import learning_task_files as files, learning_task_validation as validation
    from scripts.learning import selected_version
    from scripts.learning_experience import holdout_resource_guard

    if not _eligible(config) or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_checks'").fetchone():
        return {}
    protected = holdout_resource_guard(config)
    versions = {original[0]: original[1]} if original else {}
    result = {}
    for row in db.execute("SELECT rowid,* FROM task_checks WHERE policy=? AND status='verified' ORDER BY rowid",
                          (config['fingerprint'],)):
        try:
            proof = json.loads(row['receipt'])
            snapshot = json.loads(row['snapshot'])
            facts = proof['result']
            events = proof['events']
            actions = _linked_tool_events(db, row, {'tool_event_hashes': events}, None)
            metadata = snapshot.get('operation') == validation.OPERATION
            verify = validation.verify if metadata else files.verify
            if (not actions or proof['writer'] not in events or len(set(events)) != len(events)
                    or _digest(actions) != proof['tools'] or verify(config, snapshot) != facts
                    or any(protected(None, text.encode()) for text in facts['checks'])):
                continue
            skill, version = next(iter(proof['bindings'].items()), (None, None))
            if skill and selected_version(config, skill, versions) != version:
                continue
            turn = row['harness'], row['session'], row['turn']
            result[turn] = {**facts, 'id': -row['rowid'], 'events': events, 'skill': skill, 'version': version,
                            'requirement': snapshot['requirement'],
                            'source': 'skill_metadata' if metadata else 'task_file',
                            'proof_hash': _digest([turn, row['policy'], snapshot, proof])}
        except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
            continue
    return result


def checked_diagnostics(db, config, *, original=None):
    """Recheck private unittest observations against their journal and current source bytes."""
    from scripts import learning_task_tests as tests
    from scripts.learning import selected_version
    from scripts.learning_experience import holdout_resource_guard

    if not _eligible(config) or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_checks'").fetchone():
        return {}
    protected = holdout_resource_guard(config)
    versions = {original[0]: original[1]} if original else {}
    result = {}
    for row in db.execute("SELECT * FROM task_checks WHERE policy=? AND status='diagnostic' ORDER BY rowid",
                          (config['fingerprint'],)):
        try:
            proof = json.loads(row['receipt'])
            snapshot = json.loads(row['snapshot'])
            events = proof['events']
            actions = _linked_tool_events(db, row, {'tool_event_hashes': events}, None)
            if (not actions or len(set(events)) != len(events) or _digest(actions) != proof['tools']
                    or any(action.get('completed') is not True for action in actions)):
                continue
            witness = proof['writer']
            final = next((action for action in actions if action['event_sha256'] == witness), None)
            if (final is None or final.get('status') not in {'ok', 'unknown'}
                    or not any(action.get('status') == 'error' for action in actions[:actions.index(final)])):
                continue
            facts = tests.verify(config, snapshot)
            facts['checks'].append(
                f'Native unittest reported an assertion failure, then a pass for {snapshot["test_id"]}.')
            if (facts.get('draft_only') is not True or facts != proof['result']
                    or any(protected(None, text.encode()) for text in facts['checks'])):
                continue
            skill, version = next(iter(proof['bindings'].items()), (None, None))
            if skill and selected_version(config, skill, versions) != version:
                continue
            turn = row['harness'], row['session'], row['turn']
            result[turn] = {**facts, 'events': events, 'skill': skill, 'version': version,
                            'requirement': snapshot['requirement'], 'source': 'native_unittest',
                            'observation_hash': _digest([turn, row['policy'], snapshot, proof])}
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            continue
    return result


def turn_verified_facts(db, config, harness, session, turn):
    """Use the receipt validators for outcome proof. Tool completion alone is activity."""
    from scripts.learning_experience_evidence import task_successes

    key = (harness, session, turn)
    result = task_successes(db, config).get(key) or checked_tasks(db, config).get(key)
    diagnostic = checked_diagnostics(db, config).get(key) if result is None else None
    return {'result': result, 'repair_diagnostic': diagnostic}
