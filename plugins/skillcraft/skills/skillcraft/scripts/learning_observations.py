"""Store completed-turn observations separately from version-bound evidence."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
import re
import sqlite3
import stat
import sys
from pathlib import Path, PurePosixPath

from scripts.learning import CASE_TAG, classify, hermes_feedback_identity, hermes_import_identity, prompt_key, sanitize


from scripts.learning_dialogue import SCHEMA as DIALOGUE_SCHEMA
from scripts.learning_task_receipts import SCHEMA as TASK_CHECKS_SCHEMA

SCHEMA = DIALOGUE_SCHEMA + TASK_CHECKS_SCHEMA + """
CREATE TABLE IF NOT EXISTS observed_turns (
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    prompt TEXT NOT NULL, answer TEXT NOT NULL,
    PRIMARY KEY(harness, session, turn)
);
CREATE TABLE IF NOT EXISTS task_answers (
    seq INTEGER PRIMARY KEY,
    excerpt TEXT NOT NULL,
    complete INTEGER NOT NULL CHECK(complete IN (0,1))
);
CREATE TABLE IF NOT EXISTS task_prompts (
    seq INTEGER PRIMARY KEY,
    excerpt TEXT NOT NULL,
    pending_since INTEGER
);
CREATE INDEX IF NOT EXISTS task_pending ON task_prompts(pending_since) WHERE pending_since IS NOT NULL;
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY, witness TEXT NOT NULL UNIQUE,
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    kind TEXT NOT NULL, topic TEXT NOT NULL, skill TEXT, version TEXT,
    independent TEXT NOT NULL, excerpt TEXT NOT NULL, case_id TEXT,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS protected_session_cases (
    skill TEXT NOT NULL, version TEXT NOT NULL, family TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(skill, version, family)
);
CREATE TABLE IF NOT EXISTS artifact_proofs (
    id INTEGER PRIMARY KEY, witness TEXT NOT NULL UNIQUE, provenance TEXT NOT NULL,
    topic TEXT NOT NULL, case_id TEXT NOT NULL, input_hash TEXT NOT NULL,
    artifacts TEXT NOT NULL, passed INTEGER NOT NULL, details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifact_turn_snapshots (
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    topic TEXT NOT NULL, case_id TEXT NOT NULL, dataset_sha256 TEXT NOT NULL,
    outputs TEXT NOT NULL, config_sha256 TEXT NOT NULL,
    PRIMARY KEY(harness, session, turn)
);
CREATE TABLE IF NOT EXISTS artifact_inspection_windows (
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    config_sha256 TEXT NOT NULL, cases TEXT NOT NULL,
    PRIMARY KEY(harness, session, turn)
);
"""

TOPIC_TAG = re.compile(r'\[skillcraft-topic:([a-z0-9]+(?:-[a-z0-9]+)*)\]', re.I)
TEACH = re.compile(r'^(?:как надо(?: делать)?\s*:|правильный способ\s*:|'
                   r'делай так\s*:|how to do it\s*:|the correct way is\b)', re.I)
REFLECT_TEACH = re.compile(
    r'^(?:в следующий раз|всегда|на будущее|впредь|запомни(?:те)?|'
    r'(?:сохрани|закрепи)(?:те)?\s+(?:это\s+)?(?:правило|как\s+правило|на\s+будущее)|'
    r'next time|from now on|always|for future|remember|save\s+(?:this\s+)?as\s+a\s+rule)\b',
    re.I,
)
ARTIFACT = re.compile(r'\b([a-z0-9][a-z0-9_-]{2,35})\.(csv|json|md|txt|tsv)\b', re.I)
WORD = re.compile(r'[^\W\d_]{3,}', re.UNICODE)
STOP = set('the and for from this that with please create generate write file output there '
           'для это как мне надо пожалуйста сделай напиши создай файл получи'.split())
CHECK_TAG = re.compile(r'^\[skillcraft-check:(\{[^\n]{2,500}\})\]$', re.M)
SAFE_FILE = re.compile(r'[a-zA-Z0-9_-]{1,64}\.(?:csv|json|md|txt|tsv)')
TOOL_NAME = re.compile(r'^[a-zA-Z0-9_.:-]{1,96}$')
OUTCOMES = {'ok', 'error', 'unknown', 'timeout', 'denied', 'unavailable'}
TERMINAL_OUTCOMES = OUTCOMES - {'unknown'}
LEGACY_EXCERPT_LIMIT = 700
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_INSPECTION_CASES = 8
ARTIFACT_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)


def topic_for(prompt, feedback=''):
    """Prefer the operator's topic ID. Untagged prompts get a conservative grouping key."""
    tagged = TOPIC_TAG.search(feedback) or TOPIC_TAG.search(prompt)
    if tagged and len(tagged[1]) <= 64:
        return tagged[1].lower()
    output = re.search(r'\boutputs/([\w./-]+)', prompt, re.I)
    artifact = (ARTIFACT.search(output[1]) if output else None) or ARTIFACT.search(prompt)
    if artifact:
        return re.sub(r'[-_]+', '-', artifact[1].lower())
    # Multiline inputs and examples after a colon are often the variable part
    # of a recurring request.
    intent = re.split(r'[:\n]', prompt, maxsplit=1)[0]
    words = sorted({word.casefold() for word in WORD.findall(intent)} - STOP)
    if len(words) < 3:
        return ''
    # Preserve a human-readable hint for ASCII topics and disambiguate exact word sets.
    hint = '-'.join(word for word in words if word.isascii())[:31].rstrip('-') or 'workflow'
    return f'{hint}-{sha256(" ".join(words).encode()).hexdigest()[:10]}'


def observation_kind(text, config):
    automation = config.get('automation') or {}
    teaching = (config.get('automation') and TEACH.match(text.strip())
                or automation.get('reflect') and REFLECT_TEACH.match(text.strip()))
    return classify(text) or ('correction' if teaching else None)


def retained_text(text):
    return sanitize(text)[:LEGACY_EXCERPT_LIMIT]


def save_task_text(db, seq, role, text, excerpt, *, pending=False):
    """Keep complete, sanitized task text separate from shared journal previews."""
    if len(excerpt) < LEGACY_EXCERPT_LIMIT:
        return

    from scripts.learning_history import _excerpt

    clean = _excerpt(text, limit=None)
    if role == 'user':
        db.execute("INSERT INTO task_prompts(seq,excerpt,pending_since) VALUES(?,?,CASE WHEN ? THEN strftime('%s','now') END)",
                   (seq, clean, pending))
    else:
        db.execute('INSERT INTO task_answers(seq,excerpt,complete) VALUES(?,?,1)', (seq, clean))


def expire_task_prompts(db, harness, session):
    # Codex supersedes the pending turn on the next Submit. Other adapters
    # may overlap turns. Sweep lost completions on subsequent activity.
    db.execute("DELETE FROM task_prompts WHERE pending_since < strftime('%s','now','-7 days')")
    if harness == 'codex':
        db.execute("""DELETE FROM task_prompts WHERE pending_since IS NOT NULL AND seq IN (
            SELECT seq FROM messages WHERE harness=? AND session=? AND role='user'
        )""", (harness, session))


def finish_task_prompt(db, harness, session, turn, *, keep=False):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_prompts'").fetchone():
        return
    action = 'UPDATE task_prompts SET pending_since=NULL' if keep else 'DELETE FROM task_prompts'
    db.execute(action + """ WHERE seq IN (
        SELECT seq FROM messages WHERE harness=? AND session=? AND turn=? AND role='user'
    )""", (harness, session, turn))


def declared_check(feedback):
    match = CHECK_TAG.search(feedback)
    if not match:
        return None
    try:
        check = json.loads(match[1])
    except ValueError:
        return None
    if (not isinstance(check, dict) or set(check) != {'file', 'contains'}
            or not isinstance(check['file'], str) or not SAFE_FILE.fullmatch(check['file'])
            or not isinstance(check['contains'], str) or not 0 < len(check['contains']) <= 200
            or '[redacted]' in check['contains'] or sanitize(check['contains']) != check['contains']):
        return None
    return {'type': 'contains', 'text': 'The output contains the user-confirmed literal',
            'file': check['file'], 'value': check['contains']}


def derived_cases(observations):
    """Make file checks only from explicit, literal user expectations on distinct prompts."""
    by_family = {}
    ranked = sorted(observations, key=lambda row: (
        {'correction': 0, 'success': 1, 'failure': 2}.get(row['kind'], 3), row['id']))
    for row in ranked:
        if row['kind'] not in {'success', 'failure', 'correction'} or row['independent'] in by_family:
            continue
        details = json.loads(row['details'])
        proof = details.get('proof')
        if isinstance(proof, dict) and isinstance(details.get('case'), dict):
            case = details['case']
            prompt = case.get('prompt')
            checks = case.get('checks')
            if not isinstance(prompt, str) or not isinstance(checks, list) or not checks:
                continue
            prompt = CASE_TAG.sub('', TOPIC_TAG.sub('', prompt)).strip()
            if not prompt:
                continue
            by_family[row['independent']] = {
                'id': f"session-{row['id']}", 'group': row['independent'], 'prompt': prompt,
                'expectations': case.get('expectations', []), 'checks': checks,
                'files': case.get('files', []),
                'session_fixture_hashes': proof.get('session_fixture_hashes', {}),
                'protect': row['kind'] == 'success',
            }
            continue
        check = details.get('check')
        prompt = details.get('prompt')
        if not check or not isinstance(prompt, str) or '[redacted]' in prompt:
            continue
        prompt = CASE_TAG.sub('', TOPIC_TAG.sub('', prompt)).strip()
        if not prompt:
            continue
        by_family[row['independent']] = {
            'id': f'session-{row["id"]}', 'group': row['independent'], 'prompt': prompt,
            'expectations': [check['text']], 'checks': [check], 'protect': row['kind'] == 'success',
        }
    cases = list(by_family.values())
    if len(cases) < 2:
        return cases, []
    return cases[:-1], cases[-1:]


def save_protected_cases(db, skill, version, cases):
    """Preserve verified success checks and their frozen fixture hashes for the new version."""
    db.executemany(
        'INSERT OR IGNORE INTO protected_session_cases VALUES(?,?,?,?)',
        ((skill, version, case['group'], json.dumps(case, ensure_ascii=False))
         for case in cases if case.get('protect') and case.get('group')
         and (not case.get('files') or case.get('session_fixture_hashes'))),
    )


def protected_session_cases(db, skill, version):
    rows = db.execute('SELECT payload FROM protected_session_cases WHERE skill=? AND version=? ORDER BY rowid',
                      (skill, version))
    return [json.loads(row['payload']) for row in rows]


def write_observation(db, harness, session, turn, event, kind, topic, independent,
                      *, bindings=None, excerpt='', case_id=None, details=None):
    skill, version = next(iter(bindings.items())) if bindings and len(bindings) == 1 else (None, None)
    if kind in {'success', 'correction'} and details and (details.get('check') or details.get('case')):
        from scripts.learning_selection_examples import hypothesis

        # A local hint, never a comparison request or an extra outcome.
        case = details.get('case')
        if isinstance(case, dict) and isinstance(details.get('proof'), dict):
            checks = case.get('checks')
        else:
            case, checks = details, [details.get('check')]
        if hint := hypothesis(case.get('prompt'), checks):
            details = {**details, 'selection_hypothesis': hint}
    return db.execute(
        'INSERT OR IGNORE INTO observations(witness,harness,session,turn,kind,topic,skill,version,'
        'independent,excerpt,case_id,details) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (json.dumps([harness, session, turn, event, kind]), harness, session, turn, kind, topic,
         skill, version, independent, excerpt, case_id, json.dumps(details or {}, ensure_ascii=False)),
    ).rowcount


def normalize_events(harness, tool_events):
    """Deduplicate by native identity. A truncated or conflicting proof stays inadmissible."""
    from scripts.learning_turn_facts import MAX_EVENTS

    events = tool_events if isinstance(tool_events, list) else []
    unique, conflicts = {}, set()
    invalid = 0
    for event in events:
        if not isinstance(event, dict):
            invalid += 1
            continue
        identity, tool = event.get('id'), event.get('tool')
        if (not isinstance(identity, str) or not identity or len(identity) > 256
                or not isinstance(tool, str) or not TOOL_NAME.fullmatch(tool)):
            invalid += 1
            continue
        if unique.setdefault(identity, event) != event or event.get('native_conflict') is True:
            conflicts.add(identity)
    valid = []
    for identity, event in unique.items():
        status = event.get('status')
        if not isinstance(status, str) or status not in OUTCOMES:
            status = 'unknown'
        completed = (event.get('completed') is True if harness == 'hermes'
                     else event.get('completed', status in TERMINAL_OUTCOMES) is True)
        if harness == 'hermes' and identity.startswith('unknown:'):
            completed = False
        if identity in conflicts:
            event = {**event, 'native_conflict': True, 'countable': False}
        valid.append({**event, 'status': status, 'completed': completed})
    # Proof validators have bounded evidence windows. Never infer a verified
    # outcome from a prefix, even though the journal records the whole turn.
    complete = (isinstance(tool_events, list) and len(events) == len(valid) <= MAX_EVENTS and not conflicts)
    return valid, complete, invalid + len(conflicts)


def save_completed_turn(db, harness, session, turn, answer, bindings, tool_events, config=None, *,
                        capture_facts=None, normalized=None, joint=None):
    from scripts.learning_turn_facts import capture_summary, real_call

    user = db.execute('SELECT excerpt FROM messages WHERE harness=? AND session=? AND turn=? AND role=?',
                      (harness, session, turn, 'user')).fetchone()
    if not user or user['excerpt'] is None:
        return 0
    prompt = user['excerpt']
    db.execute('INSERT OR IGNORE INTO observed_turns VALUES (?,?,?,?,?)',
               (harness, session, turn, prompt, retained_text(answer)))
    completed_calls = 0
    valid_events, complete_event_set, _ = normalized or normalize_events(harness, tool_events)
    observe_commands = (config is not None and complete_event_set
                        and any('native_command' in event for event in valid_events)
                        and db.execute(
                            'SELECT 1 FROM artifact_turn_snapshots WHERE harness=? AND session=? AND turn=? '
                            'UNION ALL SELECT 1 FROM artifact_inspection_windows WHERE harness=? AND session=? AND turn=?',
                            (harness, session, turn, harness, session, turn),
                        ).fetchone())
    for event in valid_events:
        event_id, tool, status = event['id'], event['tool'], event.get('status')
        completed = event['completed']
        details = {'tool': tool, 'status': status, 'completed': completed}
        if not real_call(event):
            details['countable'] = False
        if completed and observe_commands and status in {'ok', 'error', 'unknown'}:
            from scripts.learning_tool_recovery import command_observation

            if command := command_observation(event.get('native_command'), config['root']):
                details['command_evidence'] = command
        inserted = write_observation(
            db, harness, session, turn, sha256(event_id.encode()).hexdigest(), 'tool',
            topic_for(prompt), f'prompt:{prompt_key(prompt)}', bindings=bindings, details=details,
        )
        if inserted and real_call(details):
            completed_calls += 1
    if config is not None:
        summary = capture_summary(valid_events, bindings, capture_facts, harness)
        for field in ('available', 'native_loaded'):
            if field in summary:
                summary[field] = [name for name in summary[field] if name in config.get('skills', {})]
        if 'available' in summary:
            from scripts import learning_selection_signals
            from scripts.learning_journal_schema import enabled

            if enabled(config):
                learning_selection_signals.capture(summary, capture_facts, config, harness)
        if summary:
            write_observation(db, harness, session, turn, 'native-turn-facts-v1', 'turn_facts',
                              topic_for(prompt), f'prompt:{prompt_key(prompt)}', details=summary)
        verify_artifact_turn(db, harness, session, turn, prompt, bindings,
                             valid_events if completed_calls else [], config=config, allow_inspection=complete_event_set,
                             joint=joint if complete_event_set else None)
    return completed_calls


def verify_saved_artifact(db, config, harness, session, turn, *, case_id=None):
    """Manual CLI path: verify one already captured completed turn against current outputs."""
    row = db.execute('SELECT prompt FROM observed_turns WHERE harness=? AND session=? AND turn=?',
                     (harness, session, turn)).fetchone()
    if row is None:
        return {'verified': False, 'reason': 'completed_turn_not_found'}
    message = db.execute("SELECT bindings FROM messages WHERE harness=? AND session=? AND turn=? "
                         "AND role='assistant'", (harness, session, turn)).fetchone()
    bindings = json.loads(message['bindings']) if message else {}
    events = []
    for event in db.execute("SELECT witness,details FROM observations WHERE harness=? AND session=? "
                            "AND turn=? AND kind='tool' ORDER BY id", (harness, session, turn)):
        detail = json.loads(event['details'])
        try:
            witness = json.loads(event['witness'])
            event_id = witness[3] if isinstance(witness, list) and len(witness) > 3 else event['witness']
        except (TypeError, ValueError):
            event_id = event['witness']
        events.append({'id': event_id,
                       'tool': detail.get('tool', 'tool'), 'status': detail.get('status', 'unknown')})
    if not events:
        return {'verified': False, 'reason': 'completed_tool_event_not_found'}
    completion_proofs = [
        {**json.loads(artifact['details'])['proof'], '_recorded_kind': artifact['kind']}
        for artifact in db.execute("SELECT kind,details FROM observations WHERE harness=? AND session=? AND turn=? "
                                   "AND json_type(details, '$.proof')='object'", (harness, session, turn))
    ]
    result = verify_artifact_turn(db, harness, session, turn, row['prompt'], bindings, events,
                                  config=config, case_id=case_id, event_ids_are_hashed=True,
                                  completion_proofs=completion_proofs)
    if result is None:
        return {'verified': False, 'reason': 'approved_case_or_artifact_checks_not_verified'}
    return {'verified': True, 'inserted': result['inserted'], 'kind': result['kind'],
            'case_id': result['case_id'], 'proof': result['proof']}


def _approved_train_rows(config, topic=None, *, dataset_sha256=None, inspection=False):
    from scripts.learning import dataset_snapshot, local_path

    automation = config.get('automation') or {}
    approved = (config.get('automation_inputs') or {}).get('cases') or {}
    protected = set()
    if inspection:
        from scripts.learning_experience import protected_file_hashes

        protected = protected_file_hashes(config)
    for case_topic, splits in automation.get('cases', {}).items():
        if topic is not None and case_topic != topic:
            continue
        if 'train' not in splits:
            continue
        snapshot = approved.get(case_topic, {}).get('train')
        if not isinstance(snapshot, dict):
            continue
        if not protected.isdisjoint([snapshot.get('sha256'), *snapshot.get('fixtures', {}).values()]):
            continue
        if dataset_sha256 is not None and snapshot.get('sha256') != dataset_sha256:
            continue
        try:
            path = local_path(config['root'], splits['train'])
            if inspection:
                from scripts.utils import parse_evals

                raw = _read_inspection_input(config['root'], path, snapshot.get('sha256'))
                rows = parse_evals(json.loads(raw))
            else:
                raw, rows = dataset_snapshot(path)
        except (OSError, KeyError, TypeError, ValueError):
            continue
        if not inspection and sha256(raw).hexdigest() != snapshot.get('sha256'):
            continue
        for row in rows:
            yield case_topic, snapshot, row


def _case_for_prompt(config, prompt, case_id=None, topic=None, *, dataset_sha256=None,
                     inspection=False):
    """Return one exact owner-approved training case, never a holdout case."""
    tagged = case_id
    if not tagged and isinstance(prompt, str):
        tagged_match = CASE_TAG.search(prompt)
        tagged = tagged_match.group(1) if tagged_match else None
    matches = []
    for match in _approved_train_rows(config, topic, dataset_sha256=dataset_sha256, inspection=inspection):
        row = match[2]
        if tagged and row['id'] != tagged:
            continue
        if not tagged and (not isinstance(prompt, str) or row['prompt'].strip() != prompt.strip()):
            continue
        matches.append(match)
    return matches[0] if len(matches) == 1 else None


def _open_artifact_directories(parts, descriptors, parent=None):
    for part in parts:
        parent = os.open(part, ARTIFACT_DIRECTORY_FLAGS, dir_fd=parent)
        descriptors.callback(os.close, parent)
    return parent


def _capture_artifact_file(root_fd, relative, *, max_bytes=MAX_ARTIFACT_BYTES):
    """Read a bounded file through pinned directory descriptors."""
    if root_fd is None:
        return None
    file_flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with ExitStack() as descriptors:
        try:
            parent = _open_artifact_directories(relative.parts[:-1], descriptors, root_fd)
            fd = os.open(relative.name, file_flags, dir_fd=parent)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or (max_bytes is not None and before.st_size > max_bytes)):
                raise ValueError('Artifact must be a bounded, regular file')
            contents = stream.read(before.st_size + 1 if max_bytes is None else max_bytes + 1)
            after = os.fstat(fd)
            current = os.stat(relative.name, dir_fd=parent, follow_symlinks=False)
        stable = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_nlink')
        if ((max_bytes is not None and len(contents) > max_bytes) or len(contents) != after.st_size
                or any(getattr(before, field) != getattr(after, field)
                       or getattr(after, field) != getattr(current, field) for field in stable)):
            raise ValueError('Artifact changed while reading')
        return contents, {'sha256': sha256(contents).hexdigest(), 'mtime_ns': after.st_mtime_ns,
                          'size': after.st_size}


def _read_inspection_input(root, path, expected, *, max_bytes=MAX_ARTIFACT_BYTES):
    if (not expected or not root.is_absolute() or '..' in root.parts
            or not hasattr(os, 'O_NOFOLLOW') or os.open not in os.supports_dir_fd):
        raise ValueError('Inspection needs a pinned input in the project')
    relative = path.relative_to(root)
    if not relative.parts or '..' in relative.parts:
        raise ValueError('Inspection input has an invalid project path')
    with ExitStack() as descriptors:
        root_fd = _open_artifact_directories(root.parts, descriptors)
        captured = _capture_artifact_file(root_fd, relative, max_bytes=max_bytes)
    if captured is None:
        from scripts.inputs import InputUnavailable
        raise InputUnavailable('Inspection input changed since approval')
    if captured[1]['sha256'] != expected:
        raise ValueError('Inspection input changed since approval')
    return captured[0]


def _capture_outputs(root, checks, *, evaluate=False, inputs=None):
    """Capture each file once and optionally grade that exact snapshot."""
    root = Path(root)
    if (not root.is_absolute() or '..' in root.parts or not hasattr(os, 'O_NOFOLLOW')
            or os.open not in os.supports_dir_fd):
        return None
    if evaluate:
        from scripts.grade import check_snapshot

    by_path = {}
    for index, check in enumerate(checks):
        if not isinstance(check, dict) or not isinstance(check.get('file'), str):
            return None
        raw = check['file']
        relative = PurePosixPath(raw)
        if ('\\' in raw or '\0' in raw or relative.is_absolute()
                or any(part in {'', '.', '..'} for part in raw.split('/'))):
            return None
        by_path.setdefault(relative, []).append((index, check))
    signatures = {}
    grades = [None] * len(checks) if evaluate else []
    try:
        with ExitStack() as descriptors:
            root_fd = _open_artifact_directories(root.parts, descriptors)
            try:
                outputs_fd = _open_artifact_directories(('outputs',), descriptors, root_fd)
            except FileNotFoundError:
                outputs_fd = None
            for path, group in by_path.items():
                captured = _capture_artifact_file(outputs_fd, path)
                if captured is None:
                    if evaluate:
                        return None
                    signatures[path.as_posix()] = None
                    continue
                contents, signatures[path.as_posix()] = captured
                if evaluate:
                    for index, check in group:
                        grades[index] = check_snapshot(check, contents, inputs=inputs, include_input_identity=True)
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return (signatures, grades) if signatures else None


def _output_snapshot(root, checks):
    """Capture bounded output signatures, including files absent at prompt time."""
    snapshot = _capture_outputs(root, checks)
    return snapshot[0] if snapshot else None


def _artifact_turn_key(config, harness, session, turn):
    # The Hermes profile journal identity separates profiles that may share session IDs.
    identity = [str(config['state']), harness, session, turn]
    return sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()


def close_artifact_turn(config, harness, session, turn):
    """Retire the known turn while preserving overlap marks on its peers."""
    from scripts.learning_artifact_windows import (_checked_database_path, close_window,
                                                   retire_uncertain_window, window_transaction)

    shared = _artifact_config(config)
    if shared is None:
        return True
    key = _artifact_turn_key(config, harness, session, turn)
    try:
        # A capture-only journal can retain old inspection rows without a ledger.
        if shared.get('automation') is not None or _checked_database_path(shared).is_file():
            with window_transaction(shared) as ledger:
                if ledger is None:
                    return False
                close_window(ledger, key)
        retire_uncertain_window(shared, key)
    except (OSError, sqlite3.Error, ValueError):
        return False  # An unclosed window is safer than accepting ambiguous attribution.
    return True


def clear_artifact_inspection(db, harness, session, turn, *, tables=None):
    key = (harness, session, turn)
    pending = 0
    if tables is None or 'task_checks' in tables:
        pending = db.execute("DELETE FROM task_checks WHERE harness=? AND session=? AND turn=? "
                             "AND status IN ('pending','watching')", key).rowcount
    if tables is None or 'artifact_inspection_windows' in tables:
        pending += db.execute('DELETE FROM artifact_inspection_windows WHERE harness=? AND session=? AND turn=?',
                              key).rowcount
    return pending


def _approved_inspection_topics(config):
    from scripts.learning_experience import protected_file_hashes

    approved = (config.get('automation_inputs') or {}).get('cases') or {}
    protected = protected_file_hashes(config)
    enrolled = {topic: train['native_artifacts'] for topic, splits in approved.items()
                if isinstance(train := splits.get('train'), dict) and train.get('native_artifacts')
                and protected.isdisjoint([train['sha256'], *train.get('fixtures', {}).values()])}
    return enrolled if sum(map(len, enrolled.values())) <= MAX_INSPECTION_CASES else {}


def _enrolled_inspections(config):
    return [match for topic, ids in _approved_inspection_topics(config).items()
            for match in _approved_train_rows(config, topic, inspection=True)
            if match[2].get('native_artifact') is True and match[2]['id'] in ids]


def _inspection_baselines(config, matches):
    baselines = []
    for match in matches:
        verified = _verify_case_match(config, match, inspection='before')
        if verified is None:
            return []
        baselines.append({'topic': verified['topic'], 'case_id': verified['case_id'],
                          'input_hash': verified['input_hash'], 'dataset_sha256': verified['dataset_sha256'],
                          'outputs': verified['output_snapshot'], 'config_sha256': config['fingerprint']})
    return baselines


def save_artifact_snapshot(db, config, harness, session, turn, prompt):
    """Remember checked output state in a shared, open native turn window."""
    from scripts.learning_artifact_windows import (close_window, mark_uncertain_window, open_window,
                                                    read_epoch, window_transaction)

    key = _artifact_turn_key(config, harness, session, turn)
    config = _artifact_config(config)
    if config is None:
        return False
    declared = (config.get('automation_inputs') or {}).get('cases') or {}
    supports_inspection = any((splits.get('train') or {}).get('native_artifacts') for splits in declared.values())
    match = _case_for_prompt(config, prompt, inspection=supports_inspection)
    configured = match is not None
    tagged = CASE_TAG.search(prompt)
    if match and match[2].get('native_artifact') is True and not tagged:
        match = None
    # An explicit case selection, even an invalid one, never falls back to native discovery.
    inspections = _enrolled_inspections(config) if not match and not tagged else []
    turn_key = (harness, session, turn)
    if not configured and not tagged:
        from scripts.learning_task_receipts import begin

        if begin(db, config, key, turn_key, prompt, inspections):
            return True
    if not match and not inspections:
        return False
    try:
        with window_transaction(config) as ledger:
            if ledger is not None:
                epoch = read_epoch(config)
                if match:
                    topic, snapshot, row = match
                    checks = row.get('checks')
                    if not isinstance(checks, list) or not checks:
                        return False
                    outputs = _output_snapshot(config['root'], checks)
                else:
                    baselines = _inspection_baselines(config, inspections)
                    outputs = {path for baseline in baselines for path in baseline['outputs']}
                if not outputs:
                    mark_uncertain_window(config, key)
                    return False
                if not open_window(ledger, key, outputs, epoch=epoch):
                    return False
                if match:
                    inserted = db.execute(
                        'INSERT OR IGNORE INTO artifact_turn_snapshots VALUES (?,?,?,?,?,?,?,?)',
                        (*turn_key, topic, row['id'], snapshot['sha256'],
                         json.dumps(outputs, sort_keys=True), config['fingerprint']),
                    ).rowcount
                else:
                    inserted = db.execute(
                        'INSERT OR IGNORE INTO artifact_inspection_windows VALUES (?,?,?,?,?)',
                        (*turn_key, config['fingerprint'], json.dumps(baselines, sort_keys=True)),
                    ).rowcount
                if not inserted:
                    close_window(ledger, key)
                return bool(inserted)
    except (OSError, sqlite3.Error, ValueError):
        pass
    # A native turn can proceed after failed registration. Keep it visible to
    # proofs from earlier and later windows until its exact completion arrives.
    try:
        mark_uncertain_window(config, key)
    except (OSError, ValueError):
        pass
    return False


def _fresh_output_snapshot(config, baseline, verified):
    before = json.loads(baseline['outputs'])
    after = _output_snapshot(config['root'], verified['case'].get('checks', []))
    if not after or set(before) != set(after) or after != verified['output_snapshot']:
        return False
    return all(before[name] != after[name] for name in after)


def _artifact_config(config):
    """Resolve Hermes artifact approval only through its explicitly shared project enrollment."""
    if not config.get('hermes'):
        return config
    if config.get('auto_import') is not True:
        return None
    from scripts.learning import config_for
    shared = config_for(config['root'])
    if (not shared or shared.get('fingerprint') != config.get('fingerprint')
            or shared.get('automation') is None or shared.get('automation_inputs') is None):
        return None
    return shared


def _verified_case(config, prompt, case_id=None, topic=None, *, dataset_sha256=None, inspection=None):
    """Check approved fixture provenance and capture the deterministic check's outputs."""
    config = _artifact_config(config)
    if config is None:
        return None
    match = _case_for_prompt(config, prompt, case_id, topic, dataset_sha256=dataset_sha256,
                             inspection=inspection is not None)
    return _verify_case_match(config, match, inspection=inspection) if match else None


def _verify_case_match(config, match, *, inspection=None):
    from scripts.grade import check_input_name, check_snapshot, read_verified_check_file
    from scripts.inputs import input_specs
    from scripts.learning import sanitize

    topic, snapshot, row = match
    # The selected row came from an approved dataset hash. Check that row's
    # fixture bytes below without reopening the dataset or reading holdout material.
    checks = row.get('checks')
    if not isinstance(checks, list) or not checks or any(not isinstance(check, dict) for check in checks):
        return None
    def contains_secret(value):
        if isinstance(value, str):
            return sanitize(value) != value
        if isinstance(value, list):
            return any(contains_secret(item) for item in value)
        if isinstance(value, dict):
            return any(contains_secret(item) for item in value.values())
        return False
    if contains_secret({key: row.get(key) for key in ('prompt', 'expectations', 'checks', 'files')}):
        return None
    try:
        files = row.get('files', [])
        specs = input_specs(files, config['root'])
        needs = set(filter(None, map(check_input_name, checks)))
        fixture_hashes = {}
        inputs = {}
        for item, spec in zip(files, specs):
            source = Path(spec['source'])
            if inspection:
                # Bind to the path declared in the approved row, before any
                # live resolve can change which approved fixture it selects.
                source = config['root'] / (item['source'] if isinstance(item, dict) else item)
                spec['source'] = str(source)
            relative = source.relative_to(config['root']).as_posix()
            expected = snapshot.get('fixtures', {}).get(relative)
            approved_content = _read_inspection_input(config['root'], source, expected) if inspection else None
            if spec['destination'] in needs:
                if spec['role'] == 'artifact':
                    return None
                inputs[spec['destination']] = (
                    approved_content if inspection else read_verified_check_file(source, expected)
                )
            elif not inspection and (not expected or sha256(source.read_bytes()).hexdigest() != expected):
                return None
            fixture_hashes[relative] = expected
        evaluate = inspection != 'before'
        if not evaluate:
            for check in checks:
                # Exercise the check contract without reading a current output.
                check_snapshot(check, b'', inputs=inputs)
        captured = _capture_outputs(config['root'], checks, evaluate=evaluate, inputs=inputs)
        if captured is None:
            return None
        output_snapshot, grades = captured
        artifacts = {path: entry['sha256'] for path, entry in output_snapshot.items() if entry is not None}
    except (OSError, ValueError, TypeError, KeyError):
        return None
    input_identity = {'topic': topic, 'case_id': row['id'], 'prompt': row['prompt'],
                      'expectations': row.get('expectations', []), 'checks': checks,
                      'fixtures': [
                          {'destination': item['destination'], 'role': item['role'],
                           'sha256': fixture_hashes[Path(item['source']).relative_to(config['root']).as_posix()]}
                          for item in specs
                      ]}
    input_hash = sha256(json.dumps(input_identity, sort_keys=True, ensure_ascii=False,
                                   separators=(',', ':')).encode()).hexdigest()
    proof_case = {key: row[key] for key in ('id', 'prompt', 'expectations', 'checks') if key in row}
    if specs:
        proof_case['files'] = [
            {'source': spec['source'], 'destination': spec['destination'], 'role': spec['role']}
            for spec in specs
        ]
    session_fixture_hashes = {spec['destination']: fixture_hashes[
        Path(spec['source']).relative_to(config['root']).as_posix()] for spec in specs}
    return {'topic': topic, 'case_id': row['id'], 'input_hash': input_hash,
            'artifacts': artifacts, 'output_snapshot': output_snapshot,
            'passed': all(item['passed'] for item in grades) if evaluate else None,
            'check_results': [{'text': item['text'], 'passed': item['passed']} for item in grades],
            'repeated_rows': len(grades) == 1 and grades[0].get('repeated_rows') is True,
            'input_rows_sha256': [item['input_rows_sha256'] for item in grades if 'input_rows_sha256' in item],
            'case': proof_case, 'fixture_hashes': fixture_hashes,
            'session_fixture_hashes': session_fixture_hashes, 'dataset_sha256': snapshot['sha256']}


def inspect_standalone_artifact(config, topic, case_id, phase):
    """Capture a local contract snapshot without assigning it to a turn."""
    snapshot = _verified_case(config, None, case_id, topic, inspection=phase)
    if snapshot is None:
        return {'inspected': False, 'reason': 'approved_case_or_artifact_checks_not_verified'}
    return {'inspected': True, 'phase': phase, 'topic': snapshot['topic'], 'case_id': snapshot['case_id'],
            'config_sha256': config['fingerprint'], 'dataset_sha256': snapshot['dataset_sha256'],
            'input_hash': snapshot['input_hash'], 'output_state_sha256': _output_state_hash(snapshot['output_snapshot']),
            'passed': snapshot['passed']}


def _output_state_hash(outputs):
    return sha256(json.dumps(outputs, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def verify_standalone_artifact(db, config, topic, case_id):
    """Manually verify an explicitly approved case without inventing session identity."""
    verified = _verified_case(config, None, case_id, topic)
    if not verified:
        return {'verified': False, 'reason': 'approved_case_or_artifact_checks_not_verified'}
    proof = {'provenance': 'manual', 'topic': topic, 'case_id': case_id,
             'input_hash': verified['input_hash'], 'artifacts': verified['artifacts'],
             'dataset_sha256': verified['dataset_sha256'],
             'session_fixture_hashes': verified['session_fixture_hashes'],
             'config_sha256': config['fingerprint']}
    identity = {key: value for key, value in proof.items()
                if key not in {'dataset_sha256', 'config_sha256'}}
    witness = sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    details = {'proof': proof, 'checks': verified['check_results'],
               'fixtures': verified['fixture_hashes']}
    inserted = db.execute(
        'INSERT OR IGNORE INTO artifact_proofs(witness,provenance,topic,case_id,input_hash,artifacts,passed,details) '
        'VALUES (?,?,?,?,?,?,?,?)',
        (witness, 'manual', topic, case_id, verified['input_hash'],
         json.dumps(verified['artifacts'], sort_keys=True), int(verified['passed']),
         json.dumps(details, ensure_ascii=False, sort_keys=True)),
    ).rowcount > 0
    return {'verified': True, 'inserted': inserted, 'provenance': 'manual', 'topic': topic,
            'case_id': case_id, 'passed': verified['passed'], 'proof': proof}


def _observed_artifact_binding(proof):
    return 'inspection_event_hashes' in proof or 'artifact_write_event_hashes' in proof


def _report_write_binding(config, verified, writes):
    if not writes or not verified['artifacts'] or not verified['artifacts'].keys() <= writes.keys():
        return None
    approved_inputs = {Path(file['source']).relative_to(config['root']).as_posix()
                       for file in verified['case'].get('files', []) if file['role'] != 'artifact'}
    writer_ids = set()
    input_hashes = {}
    for path, digest in verified['artifacts'].items():
        event_id, source, copy = writes[path]
        if source not in approved_inputs:
            return None
        source_hash = verified['fixture_hashes'][source]
        if copy and digest != source_hash:
            return None
        writer_ids.add(sha256(event_id.encode()).hexdigest())
        input_hashes[path] = source_hash
    return {'artifact_write_event_hashes': sorted(writer_ids), 'artifact_write_input_hashes': input_hashes}


def _resolve_native_artifact(config, pending, tool_events):
    from scripts.learning_native_inspection import inspection_pair, report_writes

    approved = _approved_inspection_topics(config)
    candidates = [item for item in json.loads(pending['cases'])
                  if item['case_id'] in approved.get(item['topic'], ())]
    pair = inspection_pair(tool_events, config['root'], Path(__file__).with_name('learning.py'),
                           interpreter=sys.executable)
    if pair is not None:
        before = pair['before']
        keys = ('topic', 'case_id', 'input_hash', 'dataset_sha256', 'config_sha256')
        matches = [item for item in candidates if all(item[key] == before[key] for key in keys)
                   and set(item['outputs']).issubset(pair['written_artifacts'])
                   and _output_state_hash(item['outputs']) == before['output_state_sha256']]
    else:
        writes = report_writes(tool_events, config['root'])
        if not writes:
            return None
        matches = [item for item in candidates if set(item['outputs']).issubset(writes)]
    if len(matches) != 1:
        return None
    baseline = matches[0]
    verified = _verified_case(config, None, baseline['case_id'], baseline['topic'],
                              dataset_sha256=baseline['dataset_sha256'], inspection='after')
    if verified is None or verified['input_hash'] != baseline['input_hash']:
        return None
    if pair is not None:
        after = pair['after']
        if (verified['passed'] is not after['passed']
                or _output_state_hash(verified['output_snapshot']) != after['output_state_sha256']):
            return None
        binding = {'inspection_event_hashes': [sha256(event_id.encode()).hexdigest() for event_id in pair['event_ids']]}
    else:
        binding = _report_write_binding(config, verified, writes)
        if binding is None:
            return None
    before_outputs = baseline['outputs']
    if any(entry is not None and entry['sha256'] == verified['artifacts'].get(path)
           for path, entry in before_outputs.items()):
        return None
    baseline['outputs'] = json.dumps(before_outputs, sort_keys=True)
    return baseline, verified, binding


def _artifact_witness(harness, session, turn, event):
    return f"artifact:{harness}:{session}:{turn}:{event}"


def evidence_witnesses(row):
    """Match the native, mirrored or owner feedback receipt for one observation."""
    witness = row['witness']
    if row['harness'] == 'hermes':
        yield 'tool_check', 'hermes-tool-check:' + witness
    try:
        parts = json.loads(witness)
    except (TypeError, ValueError):
        return
    if (row['harness'] == 'hermes' and row['kind'] == 'correction' and isinstance(parts, list)
            and len(parts) == 6 and parts[:3] == ['hermes', row['session'], row['turn']]
            and parts[4] == 'correction' and isinstance(parts[5], str)
            and re.fullmatch(r'feedback:[0-9a-f]{64}', parts[5])):
        yield 'session', 'hermes-import:' + parts[5].removeprefix('feedback:')
        return
    if (isinstance(parts, list) and len(parts) == 5
            and parts[:3] == [row['harness'], row['session'], row['turn']] and parts[4] == row['kind']):
        yield 'tool_check', _artifact_witness(*parts[:4])
        if row['kind'] == 'correction':
            # record_feedback keys the reply before the task it corrected.
            correction = [*parts[:2], parts[3], parts[2], row['skill'], row['kind']]
            yield 'session', json.dumps(correction)
            # Imported IDs can coincide across profiles. An excerpt at the
            # retention limit cannot prove that the corrections were identical.
            if row['harness'] != 'hermes':
                return
            legacy = hermes_feedback_identity(correction)
            if len(row['excerpt']) < LEGACY_EXCERPT_LIMIT:
                yield 'session', 'hermes-import:' + legacy
                # An older observation can precede its first imported receipt.
                yield 'session', 'hermes-import:' + hermes_feedback_identity(
                    [correction, row['version'], row['case_id'], sanitize(row['excerpt'])])
            elif 'details' in row.keys() and json.loads(row['details']).get('hermes_feedback_receipt') == legacy:
                yield 'session', 'hermes-import:' + legacy


def verify_artifact_turn(db, harness, session, turn, prompt, bindings, tool_events,
                         config=None, case_id=None, event_ids_are_hashed=False, completion_proofs=None,
                         allow_inspection=False, joint=None):
    """Record deterministic artifact proof for a completed, tool-observed turn."""
    from scripts.learning_artifact_windows import (close_window, proof_epoch_is_current, read_epoch,
                                                    retire_uncertain_window, window_transaction)

    if config is None:
        return None
    key = _artifact_turn_key(config, harness, session, turn)
    config = _artifact_config(config)
    if config is None:
        return None
    turn_key = (harness, session, turn)
    if completion_proofs is None:
        from scripts.learning_task_receipts import finish

        if finish(db, config, key, turn_key, bindings, tool_events, allow_inspection, joint=joint):
            return None
    baseline = db.execute('SELECT * FROM artifact_turn_snapshots WHERE harness=? AND session=? AND turn=?',
                          turn_key).fetchone()
    live = completion_proofs is None
    pending = db.execute('SELECT * FROM artifact_inspection_windows WHERE harness=? AND session=? AND turn=?',
                         turn_key).fetchone() if live and baseline is None else None
    artifact_binding = None
    resolved_case = False
    saved_inspection = None
    verified = None
    epoch = None
    closed = False
    try:
        if ((baseline is None and pending is None) or not tool_events
                or len(bindings) > 1 and (joint is None or not live or not allow_inspection)):
            return None
        if live:
            epoch = read_epoch(config)
        if pending is not None and allow_inspection and pending['config_sha256'] == config['fingerprint']:
            resolved = _resolve_native_artifact(config, pending, tool_events)
            if resolved:
                baseline, verified, artifact_binding = resolved
                resolved_case = True
        if (baseline is None or baseline['config_sha256'] != config['fingerprint']
                or (case_id is not None and case_id != baseline['case_id'])):
            return None
        if verified is None:
            # The retained prompt excerpt is metadata, not a way to select a case.
            captured_inspection = any(map(_observed_artifact_binding, completion_proofs or ()))
            verified = _verified_case(config, None, baseline['case_id'], baseline['topic'],
                                      dataset_sha256=baseline['dataset_sha256'],
                                      inspection='after' if captured_inspection else None)
        if verified is None:
            return None
        if live and allow_inspection and not resolved_case and all(
            before is None or before['sha256'] != verified['artifacts'].get(path)
            for path, before in json.loads(baseline['outputs']).items()
        ):
            from scripts.learning_native_inspection import report_writes

            artifact_binding = _report_write_binding(config, verified, report_writes(tool_events, config['root']))
        exclusive = live
        snapshot_bound = live
        if not live:
            matching = [proof for proof in completion_proofs
                        if proof.get('input_hash') == verified['input_hash']
                        and proof.get('artifacts') == verified['artifacts']]
            if not matching:
                return None
            exclusive = any(proof.get('output_window') == 'exclusive' for proof in matching)
            snapshot_bound = any(proof.get('snapshot_bound') is True
                                 and proof.get('output_window') == 'exclusive' for proof in matching)
            saved_inspection = next((proof for proof in matching if _observed_artifact_binding(proof)), None)
        if not _fresh_output_snapshot(config, baseline, verified):
            return None
    except (OSError, sqlite3.Error, ValueError):
        return None
    finally:
        if live:
            try:
                if baseline is not None or pending is not None:
                    # Keep the window open through the artifact reads, so a peer can
                    # register a conflict without having to wait on that file I/O.
                    with window_transaction(config) as ledger:
                        if ledger is not None:
                            closed = close_window(ledger, key, epoch=epoch)
                retire_uncertain_window(config, key)
            except (OSError, sqlite3.Error, ValueError):
                closed = False
            if pending is not None:
                clear_artifact_inspection(db, *turn_key)
    if live:
        try:
            if not closed or not proof_epoch_is_current(config, epoch):
                return None
        except (OSError, ValueError):
            return None
    if len(bindings) > 1:
        # A joint result never becomes an individual skill's training or publication proof.
        joint.update(origin='artifact', status='success' if verified['passed'] else 'failure',
                     artifacts=verified['artifacts'])
        return None
    if saved_inspection is not None:
        # A recheck cannot move an old success past a later failure in the journal.
        original = dict(saved_inspection)
        recorded_kind = original.pop('_recorded_kind', None)
        if recorded_kind not in {'success', 'failure', 'correction'}:
            return None
        return {'inserted': False, 'kind': recorded_kind, 'case_id': verified['case_id'], 'proof': original}
    if resolved_case:
        # A later manual recheck can use only this already attributed case.
        db.execute('INSERT OR IGNORE INTO artifact_turn_snapshots VALUES (?,?,?,?,?,?,?,?)',
                   (*turn_key, baseline['topic'], baseline['case_id'], baseline['dataset_sha256'],
                    baseline['outputs'], baseline['config_sha256']))
    skill, version = next(iter(bindings.items())) if bindings else (None, None)
    independent = f"artifact:{verified['topic']}:{verified['case_id']}:{verified['input_hash']}"
    proof = {'provenance': 'native', 'case_id': verified['case_id'], 'input_hash': verified['input_hash'],
             'artifacts': verified['artifacts'],
             'tool_event_hashes': sorted(item['id'] if event_ids_are_hashed
                                         else sha256(item['id'].encode()).hexdigest()
                                         for item in tool_events if isinstance(item.get('id'), str)),
             'session_fixture_hashes': verified['session_fixture_hashes'],
             'dataset_sha256': verified['dataset_sha256'],
             'config_sha256': config['fingerprint']}
    if exclusive:
        proof['output_window'] = 'exclusive'
    if snapshot_bound:
        proof['snapshot_bound'] = True
    if artifact_binding is not None:
        proof.update(artifact_binding)
    if verified['input_rows_sha256']:
        proof['input_rows_sha256'] = verified['input_rows_sha256']
    if skill is not None:
        proof.update(skill=skill, version=version)
    completed = db.execute('SELECT answer FROM observed_turns WHERE harness=? AND session=? AND turn=?',
                           (harness, session, turn)).fetchone()
    details = {'proof': proof, 'prompt': verified['case']['prompt'] if resolved_case else prompt,
               'case': verified['case'],
               'answer': completed['answer'] if completed and not resolved_case else '',
               'checks': verified['check_results'], 'fixtures': verified['fixture_hashes']}
    if len(verified['case'].get('checks', [])) == 1:
        details['check'] = verified['case']['checks'][0]
        if verified.get('repeated_rows'):
            details['repeated_rows'] = True
    identity = {key: value for key, value in proof.items()
                if key not in {'dataset_sha256', 'config_sha256'}}
    proof_key = sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    reported_kind = 'success' if verified['passed'] else 'failure'
    if verified['passed']:
        prior = db.execute("SELECT 1 FROM observations WHERE kind='failure' AND skill IS ? AND version IS ? "
                           "AND case_id=? AND json_extract(details,'$.proof.input_hash')=? LIMIT 1",
                           (skill, version, verified['case_id'], verified['input_hash'])).fetchone()
        if prior:
            reported_kind = 'correction'
    event = proof_key + ':' + reported_kind
    witness = _artifact_witness(harness, session, turn, event)
    inserted = write_observation(db, harness, session, turn, event,
                                 reported_kind, verified['topic'], independent, bindings=bindings,
                                 case_id=verified['case_id'], details=details)
    if skill is not None:
        from scripts.learning import record
        record(db, witness, skill, version, 'tool_check', harness, session, turn, independent,
               verified['case_id'], reported_kind, f"Deterministic artifact checks: {reported_kind}", True)
    return {'inserted': inserted, 'kind': reported_kind, 'case_id': verified['case_id'], 'proof': proof}


def save_feedback(db, harness, session, turn, target, text, kind, *, reflect=False):
    prior = db.execute(
        'SELECT t.prompt,t.answer,m.bindings FROM observed_turns t JOIN messages m '
        'ON m.harness=t.harness AND m.session=t.session AND m.turn=t.turn AND m.role=? '
        'WHERE t.harness=? AND t.session=? AND t.turn=?',
        ('assistant', harness, session, target),
    ).fetchone()
    if prior is None:
        return
    bindings = json.loads(prior['bindings'])
    # Competing bindings are ambiguous rather than evidence for a new skill.
    if len(bindings) > 1 and not reflect:
        return
    prompt = prior['prompt']
    topic = next(iter(bindings)) if len(bindings) == 1 else topic_for(prompt, text)
    if reflect and not topic and (identity := prompt_key(prompt)):
        topic = f'conversation-{identity[:16]}'
    case = CASE_TAG.search(text)
    failed_tools = set()
    recovered_tools = set()
    for event in db.execute(
        "SELECT turn,details FROM observations WHERE harness=? AND session=? "
        "AND turn IN (?,?) AND kind='tool' ORDER BY id", (harness, session, target, turn),
    ):
        detail = json.loads(event['details'])
        if event['turn'] == target and detail['status'] == 'error':
            failed_tools.add(detail['tool'])
        elif detail['status'] == 'ok' and detail['tool'] in failed_tools:
            recovered_tools.add(detail['tool'])
    details = {'prompt': prompt, 'answer': prior['answer'], 'review_turn': turn,
               'recovered_tools': sorted(recovered_tools)}
    if len(bindings) > 1:
        details['ambiguous_use'] = True
    if len(bindings) <= 1 and kind in {'success', 'correction'} and (check := declared_check(text)):
        details['check'] = check
    write_observation(
        db, harness, session, target, turn, kind, topic, f'prompt:{prompt_key(prompt)}',
        bindings=bindings, excerpt=retained_text(text), case_id=case[1] if case else None,
        details=details,
    )


def save_standalone_rule(db, harness, session, turn):
    """Record an explicitly taught rule even when the session has no previous result."""
    from scripts.learning_reflection import standalone_rule

    row = db.execute('SELECT prompt FROM observed_turns WHERE harness=? AND session=? AND turn=?',
                     (harness, session, turn)).fetchone()
    if row and standalone_rule(row['prompt']):
        save_feedback(db, harness, session, turn, turn, row['prompt'], 'correction', reflect=True)


def _imported_correction(db, row, detail, approved):
    """Use only the receipts admitted from this enrollment and this import."""
    session, target, reply = row['session'], row['turn'], detail['review_turn']
    native = ['hermes', session, target, reply, 'correction']
    try:
        if not isinstance(reply, str) or not reply or json.loads(row['witness']) != native:
            return False
    except (TypeError, ValueError):
        return False

    witness = ['hermes', session, reply, target, row['skill'], 'correction']
    receipt = approved.get((session, target, reply, row['skill'], row['version'], row['case_id']))
    clipped = len(row['excerpt']) == LEGACY_EXCERPT_LIMIT
    if receipt and receipt[1][:LEGACY_EXCERPT_LIMIT] == row['excerpt']:
        identity, note = receipt
    elif clipped and row['skill'] and target != reply:
        # A clipped reply cannot distinguish a copy from a different
        # correction. Leave it at the source for the next eligible sync.
        return False
    else:
        note = sanitize(row['excerpt'])
        identity = hermes_import_identity(db, witness, row['version'], row['case_id'], note)

    if not clipped or (receipt and identity == hermes_feedback_identity(witness)):
        old = db.execute("""SELECT id FROM observations WHERE witness=? AND skill IS ? AND version IS ?
                            AND case_id IS ? AND excerpt=?""",
                         (row['witness'], row['skill'], row['version'], row['case_id'], row['excerpt'])).fetchone()
        if old:
            if clipped:
                # A confirmed replay resolves an old ambiguous preview.
                # Preserve the ID, witness, queue entry and training fingerprint.
                db.execute("""UPDATE observations SET details=json_set(details,'$.hermes_feedback_receipt',?)
                              WHERE id=? AND json_extract(details,'$.hermes_feedback_receipt') IS NULL""",
                           (identity, old[0]))
            return True

    tag = 'feedback:' if row['skill'] and target != reply else 'observation:'
    row['witness'] = json.dumps([*native, tag + identity], separators=(',', ':'))
    detail['hermes_feedback_digest'] = sha256(note.encode()).hexdigest()
    row['details'] = json.dumps(detail, sort_keys=True)
    return True


def with_hermes_note(db, row):
    """Expand a clipped preview in memory only, before checking both holdout sets."""
    if ('harness' not in row.keys() or row['harness'] != 'hermes' or 'kind' not in row.keys()
            or row['kind'] != 'correction' or 'origin' in row.keys() or 'witness' not in row.keys() or not row['skill']
            or len(row['excerpt']) != LEGACY_EXCERPT_LIMIT):
        return row
    for origin, key in evidence_witnesses(row):
        if origin != 'session' or not key.startswith('hermes-import:'):
            continue
        receipt = db.execute("""SELECT note FROM evidence WHERE witness=? AND origin='session' AND harness='hermes'
                                AND session=? AND turn=? AND skill=? AND version=? AND case_id IS ?
                                AND kind='correction'""",
                             (key, row['session'], row['turn'], row['skill'], row['version'], row['case_id'])).fetchone()
        if receipt and receipt[0][:LEGACY_EXCERPT_LIMIT] == row['excerpt']:
            return {**dict(row), '_preview': row['excerpt'], 'excerpt': sanitize(receipt[0])}
    return row


def hermes_attempts(details):
    """Only the primary attempt owns a correction. All exact copies can exclude it."""
    if not isinstance(details, dict) or not isinstance(details.get('hermes_attempt'), str):
        return
    yield details['hermes_attempt']
    copies = details.get('hermes_period_copies')
    if isinstance(copies, list):
        yield from (key for key in copies if isinstance(key, str))


def _link_imported_attempt(db, values, detail, columns):
    """Keep one exact correction and its automatic period links across profile moves."""
    prior = db.execute("SELECT * FROM observations WHERE witness=? AND json_valid(details)",
                       (values['witness'],)).fetchone()
    if not prior or any(prior[k] != values[k] for k in columns if k != 'details'):
        return
    old = json.loads(prior['details'])
    if not isinstance(old, dict):
        return
    primary = old.pop('hermes_attempt', None)
    copies = old.pop('hermes_period_copies', [])
    if old != {k: v for k, v in detail.items() if k != 'hermes_attempt'}:
        return
    attempt = detail['hermes_attempt']
    if primary is None:
        # A manual import may predate automatic consent.
        updated = values['details']
    elif (values['kind'] == 'correction' and primary != attempt
          and isinstance(copies, list) and attempt not in copies):
        # Keep the original owner for repair attribution. Extra links only
        # establish when this same retained feedback was also observed.
        old.update(hermes_attempt=primary, hermes_period_copies=[*copies, attempt])
        updated = json.dumps(old, sort_keys=True)
    else:
        return
    db.execute("UPDATE observations SET details=? WHERE id=? AND details=?",
               (updated, prior['id'], prior['details']))


def import_observations(db, source, session, config=None, *, source_profile=None, imported_sessions=None,
                        corrections=None, automatic=False):
    """Copy completed observations from an enrolled Hermes profile to its shared scope."""
    from scripts.learning_journal import _digest, _id
    from scripts.learning_journal_hermes import _profile
    from scripts.learning_journal_schema import enabled

    profile = _profile(source) if automatic and config and enabled(config) else None

    rows = source.execute("""
        WITH native_artifact_turns AS (
            SELECT DISTINCT session, turn FROM observations
            WHERE harness='hermes' AND kind IN ('success','failure','correction')
              AND (CASE WHEN json_valid(details)
                   THEN json_extract(details,'$.proof.output_window') END)='exclusive'
              AND (? IS NULL OR session=?)
        )
        SELECT o.*, n.turn IS NOT NULL AS scoped_artifact FROM observations o
        JOIN observed_turns t ON t.harness=o.harness AND t.session=o.session AND t.turn=o.turn
        LEFT JOIN native_artifact_turns n ON n.session=o.session AND n.turn=o.turn
        WHERE o.harness='hermes' AND (? IS NULL OR o.session=?) ORDER BY o.id
    """, (session, session, session, session))
    columns = ('witness', 'harness', 'session', 'turn', 'kind', 'topic', 'skill', 'version',
               'independent', 'excerpt', 'case_id', 'details')
    imported = 0
    for row in rows:
        try:
            detail = json.loads(row['details'] or '{}')
        except (TypeError, ValueError):
            continue
        proof = detail.get('proof') if isinstance(detail, dict) else None
        if isinstance(proof, dict):
            if (not config or proof.get('provenance') != 'native'
                    or proof.get('config_sha256') != config.get('fingerprint')
                    or not isinstance(proof.get('dataset_sha256'), str)
                    or row['kind'] not in {'success', 'failure', 'correction'}):
                continue
            approved_cases = (config.get('automation_inputs') or {}).get('cases', {})
            current_case = approved_cases.get(row['topic'], {}).get('train', {})
            if (proof.get('case_id') != row['case_id']
                    or proof.get('dataset_sha256') != current_case.get('sha256')):
                continue
            if row['skill'] is not None:
                if (proof.get('skill') != row['skill'] or proof.get('version') != row['version']
                        or row['skill'] not in config.get('skills', {})):
                    continue
                try:
                    from scripts.learning import skill_source
                    from scripts.utils import tree_hash
                    current = tree_hash(skill_source(config, config['skills'][row['skill']]))
                except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                    continue
                if current != row['version']:
                    continue
            elif 'skill' in proof or 'version' in proof:
                continue
        values = dict(row)
        if isinstance(detail, dict) and ('hermes_attempt' in detail or 'hermes_period_copies' in detail):
            detail.pop('hermes_attempt', None)
            detail.pop('hermes_period_copies', None)
            values['details'] = json.dumps(detail, sort_keys=True)
        if (row['kind'] == 'correction' and isinstance(detail, dict) and detail.get('review_turn')
                and not proof and not detail.get('history_import') and not detail.get('historical_context')):
            if not _imported_correction(db, values, detail, corrections or {}):
                continue
        if source_profile and (row['kind'] == 'turn_facts'
                               or row['scoped_artifact'] and (isinstance(proof, dict) or row['kind'] == 'tool')):
            try:
                witness = json.loads(row['witness'])
            except (TypeError, ValueError):
                continue
            if (not isinstance(detail, dict) or not isinstance(witness, list) or len(witness) != 5
                    or witness[:3] != ['hermes', row['session'], row['turn']] or witness[4] != row['kind']):
                continue
            # Preserve native IDs in the journal. Distinct authorized profiles
            # can have the same native IDs and must retain distinct witnesses.
            detail['hermes_profile'] = source_profile
            values['details'] = json.dumps(detail, sort_keys=True)
            values['witness'] = json.dumps([*witness, source_profile], separators=(',', ':'))
        if (profile and row['kind'] in ('failure', 'correction', 'success') and row['skill']
                and isinstance(detail, dict) and row['session'] == session):
            # Only an automatic import can link this observation to a
            # mirrored attempt. Native turn IDs alone collide across profiles.
            scope = _digest(config['scope'], str(config['root']))
            detail['hermes_attempt'] = _digest(scope, profile, 'hermes', _id(session), _id(row['turn']))
            values['details'] = json.dumps(detail, sort_keys=True)
        inserted = db.execute(
            'INSERT OR IGNORE INTO observations(' + ','.join(columns) + ') VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            tuple(values[key] for key in columns),
        ).rowcount
        if not inserted and isinstance(detail, dict) and 'hermes_attempt' in detail:
            _link_imported_attempt(db, values, detail, columns)
        imported += inserted
        if imported_sessions is not None:
            # A replay can restore a missing exclusion without adding a second observation.
            imported_sessions.add(row['session'])
        if isinstance(proof, dict) and row['skill'] is not None:
            from scripts.learning import record
            record(db, 'hermes-tool-check:' + values['witness'], row['skill'], row['version'],
                   'tool_check', row['harness'], row['session'], row['turn'], row['independent'],
                   row['case_id'], row['kind'], f"Imported deterministic artifact check: {row['kind']}", True)
    return imported
