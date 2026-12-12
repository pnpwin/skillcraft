"""Select ordinary completed turns for scheduled Reflect in the current journal."""
from collections import Counter
from hashlib import sha256
import json
import re
import sqlite3

from scripts.harness import HARNESSES
from scripts.learning import CASE_TAG, prompt_key
from scripts.learning_experience import holdout_resource_guard
from scripts.learning_observations import OUTCOMES, STOP, WORD, retained_text, topic_for, write_observation
from scripts.learning_reflection import (MAX_TURNS, SCHEMA, _holdout_cases, _holdout_relation_turns,
                                         _relation_holdout_turn, _without_holdout)

EVENT = 'completed-task-v1'
_COMMON = STOP | set(
    'about after also before been being have here into more must same some then these they '
    'those through using what when where which will would your task result done ready '
    'без был была были было все для если или когда моих можно нужно после при свои так там '
    'того уже что этот этом задача результат готово его ещё есть она чтобы пока только куда '
    'туда надо потом под свой тоже затем когда эту мне меня'.split()
)
_TURN_FIELDS = ('harness', 'session', 'turn')
_ROW_FIELDS = ('witness', *_TURN_FIELDS, 'kind', 'topic', 'skill', 'version',
               'independent', 'excerpt', 'case_id')
_FENCED_BLOCK = re.compile(
    r'(?ms)^[ \t]*(([`~])\2{2,})[^\n]*\n(?P<body>.*?)(?:^[ \t]*\1\2*[ \t]*\r?$|\Z)'
)


def _protected_copy(protected, text):
    if protected(None, text.encode()):
        return True
    for block in _FENCED_BLOCK.finditer(text):
        body = block['body'].encode()
        if protected(None, body) or protected(None, body.rstrip(b'\r\n')):
            return True
    return False


def _turn_key(row):
    return tuple(row[field] for field in _TURN_FIELDS)


def _blocked_turns(db, tables, successes):
    # A verified result can supply the native outcome for its own completed
    # turn. Other evidence (including later corrections) still takes priority.
    blocked = set()
    for row in db.execute("SELECT id,harness,session,turn,details FROM observations "
                          "WHERE kind IN ('success','failure','correction','historical_context',"
                          "'historical_repeated_source')"):
        if successes.get(_turn_key(row), {}).get('id') == row['id']:
            continue
        blocked.add(_turn_key(row))
        details = json.loads(row['details'])
        if isinstance(details, dict) and isinstance(details.get('review_turn'), str):
            blocked.add((row['harness'], row['session'], details['review_turn']))
    for table, field in (('pending_feedback', 'target'), ('home_lesson_routes', 'source_turn')):
        if table in tables:
            for row in db.execute(f'SELECT harness,session,turn,{field} FROM {table}'):
                blocked.add(_turn_key(row))
                blocked.add((row['harness'], row['session'], row[field]))
    if 'home_skill_reads' in tables:
        blocked.update(map(tuple, db.execute('SELECT harness,session,turn FROM home_skill_reads')))
    if 'evidence' in tables:
        for row in db.execute("SELECT harness,session,turn,origin,kind FROM evidence "
                              "WHERE kind IN ('success','failure','correction')"):
            if not (row['origin'] == 'tool_check' and row['kind'] != 'failure' and _turn_key(row) in successes):
                blocked.add(_turn_key(row))
    return blocked


def _entries(db, config, *, original=None):
    if 'sources' in config and 'sessions' not in config['sources']:
        return []
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'observed_turns', 'messages', 'observations'} <= tables:
        return []
    from scripts.learning_experience_evidence import task_successes

    successes = task_successes(db, config, original=original)
    blocked = _blocked_turns(db, tables, successes)
    rows = db.execute("""
        SELECT t.*, u.case_key, u.excerpt AS user_excerpt, a.excerpt AS assistant_excerpt, a.bindings
        FROM observed_turns t
        JOIN messages u ON u.harness=t.harness AND u.session=t.session AND u.turn=t.turn AND u.role='user'
        JOIN messages a ON a.harness=t.harness AND a.session=t.session AND a.turn=t.turn AND a.role='assistant'
        WHERE u.seq < a.seq ORDER BY u.seq
    """)
    entries = []
    protected = holdout_resource_guard(config)
    excluded = set(config.get('excluded_skills', ()))
    skills = config.get('skills', {})
    for row in rows:
        prompt, answer = row['prompt'], row['answer']
        if (row['harness'] not in HARNESSES or not prompt.strip() or not answer.strip()
                or prompt != row['user_excerpt'] or answer != row['assistant_excerpt']
                # Legacy journal entries at the retention limit may omit a
                # qualification or a failed outcome. Require complete evidence.
                or len(prompt) >= 700 or len(answer) >= 700):
            continue
        case_key = row['case_key']
        key = case_key if case_key and re.fullmatch(r'[0-9a-f]{64}', case_key) else prompt_key(prompt)
        if not key or _turn_key(row) in blocked:
            continue
        try:
            bindings = json.loads(row['bindings'])
        except (TypeError, ValueError):
            continue
        if (not isinstance(bindings, dict) or len(bindings) > 1
                or any(name in excluded or name not in skills or not isinstance(version, str) or not version
                       for name, version in bindings.items())):
            continue
        skill, version = next(iter(bindings.items()), (None, None))
        proof = successes.get(_turn_key(row))
        if proof and (proof['skill'], proof['version']) != (skill, version):
            continue
        topic = proof['topic'] if proof else skill or topic_for(prompt) or f'conversation-{key[:16]}'
        if topic in excluded:
            continue
        details = {'prompt': retained_text(prompt), 'answer': retained_text(answer)}
        if any(_protected_copy(protected, text) for text in {prompt, answer, *details.values()}):
            continue
        independent = f'prompt:{key}'
        if proof:
            details['native_result'] = proof
            independent = 'native:' + proof['input']
        case = CASE_TAG.search(prompt)
        entries.append(dict(zip(_TURN_FIELDS, _turn_key(row))) | {
            'witness': json.dumps([*_turn_key(row), EVENT, 'task']), 'kind': 'task', 'topic': topic,
            'skill': skill, 'version': version, 'independent': independent, 'excerpt': '',
            'case_id': case[1] if case else None,
            'details': json.dumps(details, ensure_ascii=False),
        })
    if not entries:
        return []
    holdout = _holdout_cases(config, db)
    relations = _holdout_relation_turns(db, config)
    eligible = [row for row in entries if not _relation_holdout_turn(row, relations)]
    distinct = {}
    for row in _without_holdout(db, eligible, holdout, relation_turns=relations):
        distinct.setdefault(row['independent'], row)
    return list(distinct.values())


def _details(db, entry):
    details = json.loads(entry['details'])
    counts = Counter()
    for row in db.execute("SELECT details FROM observations WHERE harness=? AND session=? AND turn=? AND kind='tool'",
                          _turn_key(entry)):
        tool = json.loads(row['details'])
        if not isinstance(tool, dict) or tool.get('hermes_profile') or tool.get('history_import'):
            continue
        status = tool.get('status')
        counts[status if isinstance(status, str) and status in OUTCOMES else 'unknown'] += 1
    details['tools'] = dict(sorted(counts.items()))
    return details


def _words(text):
    # Paths and link destinations often repeat across unrelated workspaces.
    # Ignore them only for grouping. The journal and review evidence stay intact.
    words = re.sub(r'(?:[a-z]+://|/)[^\s)]+', ' ', text.casefold())
    return set(WORD.findall(words)) - _COMMON


def _match_strength(first, other):
    anchor, topic, lead, request, answer = first
    candidate, other_topic, other_lead, other_request, other_answer = other
    if (anchor['skill'], anchor['version']) != (candidate['skill'], candidate['version']):
        return 0
    if anchor.get('family') or candidate.get('family'):
        return 4 if anchor.get('family') == candidate.get('family') and anchor['topic'] == candidate['topic'] else 0
    if topic and topic == other_topic:
        return 3
    overlap = lead & other_lead
    if len(overlap) >= 2 and len(overlap) * 2 >= len(lead | other_lead):
        return 2
    # Each request names a distinct part of the other procedure, or the
    # requests and the results independently share content.
    shared_result = (answer & other_answer) - (request | other_request)
    if shared_result and (request - other_request) & other_answer and (other_request - request) & answer:
        return 1
    if len(request & other_request) >= 2 and len(shared_result) >= 2:
        return 1
    return 0


def _groups(entries, reviewed, limit):
    candidates = []
    for entry in entries:
        details = json.loads(entry['details'])
        prompt = details['prompt']
        lead = re.split(r'[:\n]', prompt, maxsplit=1)[0]
        entry['family'] = details.get('native_result', {}).get('family')
        candidates.append((entry, topic_for(prompt), _words(lead), _words(prompt), _words(details['answer'])))

    groups, assigned = [], set()
    for index, anchor in enumerate(candidates):
        if index in assigned or anchor[0]['id'] in reviewed:
            continue
        scores = []
        for other_index, other in enumerate(candidates):
            if other_index == index or other_index in assigned:
                continue
            if strength := _match_strength(anchor, other):
                scores.append((-strength, other[0]['id'] in reviewed, other_index))
        if not scores and anchor[0].get('family'):
            # Reserve this checked outcome for comparison when a second input arrives.
            continue
        selected = [index] + [other_index for _, _, other_index in sorted(scores)[:MAX_TURNS - 1]]
        assigned.update(selected)
        groups.append([candidates[other_index][0] for other_index in selected])
        if len(groups) >= limit:
            break
    return groups


def _same_source(db, row, entry):
    return (all(entry[key] == row[key] for key in _ROW_FIELDS)
            and _details(db, entry) == json.loads(row['details']))


def reserved_results(db):
    """Reserve each native result and replays of the same input across sessions."""
    from scripts.learning_experience_evidence import _input_identity

    ids, inputs = set(), set()
    for row in db.execute("SELECT topic, skill, version, json_extract(details, '$.native_result.id'), "
                          "json_extract(details, '$.native_result.input') FROM observations "
                          "WHERE kind='task' AND json_valid(details)"):
        if row[3] is not None:
            ids.add(row[3])
            inputs.add((row[0], row[1], row[2], row[4]))
    if not inputs:
        return ids
    for row in db.execute("SELECT id, topic, skill, version, details FROM observations "
                          "WHERE kind IN ('success','correction') AND json_valid(details) "
                          "AND json_extract(details, '$.proof.provenance')='native'"):
        if row[0] in ids:
            continue
        details = json.loads(row[4])
        proof = details['proof']
        case, fixtures = details.get('case'), proof.get('session_fixture_hashes')
        if not isinstance(case, dict) or not isinstance(fixtures, dict):
            continue
        identity = _input_identity(case, fixtures, proof.get('input_rows_sha256'))
        if identity and (row[1], row[2], row[3], identity) in inputs:
            ids.add(row[0])
    return ids


def plan(db, config, *, reserve_topic=None):
    """Reserve native inputs even when a focused review precedes the first batch."""
    try:
        entries = _entries(db, config)
    except (OSError, KeyError, TypeError, ValueError):
        return []
    if not entries:
        return []
    db.execute(SCHEMA)
    saved = {row['witness']: row for row in db.execute("SELECT * FROM observations WHERE kind='task'")}
    reviewed, used = set(), set()
    for lesson in db.execute('SELECT source_rows, lesson FROM learning_lessons'):
        identifiers = json.loads(lesson['source_rows'])
        decision = json.loads(lesson['lesson'])
        # A draft can cite just part of a group. The rest were seen but can
        # still support a future request on a different input.
        reviewed.update(decision.get('considered_task_ids', ()))
        target = reviewed if decision.get('status') == 'nothing_to_save' else used
        target.update(identifiers)
    def materialize(entry):
        row = saved.get(entry['witness'])
        if row is None:
            bindings = {entry['skill']: entry['version']} if entry['skill'] else None
            write_observation(db, *_turn_key(entry), EVENT, 'task', entry['topic'], entry['independent'],
                              bindings=bindings, case_id=entry['case_id'], details=_details(db, entry))
            row = db.execute('SELECT * FROM observations WHERE witness=?', (entry['witness'],)).fetchone()
            saved[entry['witness']] = row
        return row

    eligible = []
    for entry in entries:
        if reserve_topic is not None and entry['topic'] != reserve_topic:
            continue
        current = saved.get(entry['witness'])
        entry['id'] = current['id'] if current is not None else None
        result = json.loads(entry['details']).get('native_result')
        if result:
            if result['id'] in used:
                continue
            # Reserve even a lone result before the legacy feedback and creation
            # queues run. Wait for a second input without spending a model call.
            if current is None:
                entry['id'] = materialize(entry)['id']
        if entry['id'] not in used and (current is None or _same_source(db, current, entry)):
            eligible.append(entry)

    if reserve_topic is not None:
        # Only scheduled Reflect may initiate ordinary task comparisons.
        return []
    items = []
    limit = (config.get('automation') or {}).get('max_candidates_per_batch', 3)
    # Checked procedures take priority over drafts based on model inference.
    eligible.sort(key=lambda row: not row['independent'].startswith('native:'))
    for group in _groups(eligible, reviewed, limit):
        rows = [materialize(entry) for entry in group]
        ids = sorted(row['id'] for row in rows)
        slot = sha256(json.dumps(ids).encode()).hexdigest()[:24]
        items.append({'operation': 'reflect', 'name': f'task-{slot}', 'topic': rows[0]['topic'],
                      'source_table': 'observations', 'rows': rows})
    return items


def validate(db, config, rows, *, original=None):
    """Validate the materialized rows against live journal data and protection rules."""
    try:
        if (not 0 < len(rows) <= MAX_TURNS or len({row['id'] for row in rows}) != len(rows)
                or len({(row['skill'], row['version']) for row in rows}) != 1):
            raise ValueError('Ordinary reflection sources must form one bounded group')
        eligible = {entry['witness']: entry for entry in _entries(db, config, original=original)}
        for row in rows:
            source = db.execute('SELECT * FROM observations WHERE id=?', (row['id'],)).fetchone()
            entry = eligible.get(row['witness'])
            if source is None or dict(source) != dict(row) or entry is None or not _same_source(db, row, entry):
                raise ValueError('An ordinary reflection source is no longer eligible')
    except (OSError, KeyError, IndexError, TypeError, ValueError, sqlite3.Error) as error:
        raise ValueError('Unable to verify ordinary reflection sources') from error
