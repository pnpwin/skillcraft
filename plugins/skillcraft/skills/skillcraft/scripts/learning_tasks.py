"""Select ordinary completed turns for scheduled Reflect in the current journal."""
from collections import Counter
from hashlib import sha256
from collections import deque
import json
import re
import sqlite3

from scripts import learning_experience
from scripts.harness import HARNESSES
from scripts.learning import CASE_TAG, prompt_key
from scripts.learning_defaults import candidate_limit
from scripts.learning_observations import (LEGACY_EXCERPT_LIMIT, OUTCOMES, STOP,
                                           WORD, topic_for, write_observation)
from scripts.learning_reflection import (MAX_TURNS, SCHEMA, _holdout_cases, _holdout_relation_turns,
                                         _holdout_text_matches, _relation_holdout_turn, _without_holdout)

EVENT = 'completed-task-v1'
CONTINUATION_EVENT = EVENT + '-continuation-'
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


def _holdout_text_files(config, *, include_datasets=False):
    """Recognize complete approved text files even when surrounded by prose."""
    from scripts.learning import local_path
    from scripts.learning_history import _excerpt
    from scripts.learning_observations import _read_inspection_input

    fixtures = {}
    for splits in (config.get('automation_inputs') or {}).get('cases', {}).values():
        if snapshot := splits.get('holdout'):
            fixtures.update(snapshot.get('fixtures', {}))
            if include_datasets:
                fixtures[snapshot['path']] = snapshot['sha256']
    for approval in (config.get('approval') or {}).values():
        fixtures.update((f['path'], f['sha256']) for f in approval.get('fixtures', []) if f['split'] == 'holdout')
        if include_datasets and (snapshot := approval.get('datasets', {}).get('holdout')):
            fixtures[snapshot['path']] = snapshot['sha256']
    for name, digest in fixtures.items():
        root = config['root']
        data = _read_inspection_input(root, local_path(root, name), digest, max_bytes=None)
        try:
            raw = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            continue
        # A catalog quotation preserves the first line's indentation.
        # Stripping it alone could change the structure of a YAML example.
        body = raw.strip('\r\n') if include_datasets else raw.strip()
        if body.strip():
            yield body
            clean = _excerpt(body, limit=None)
            if clean and clean != body.strip() and clean != '[redacted]':
                yield clean


def _contains_fixture(text, body):
    if body not in text:
        return False
    # A single scalar such as "1" should not match part of an unrelated number.
    return not body.isalnum() or any(m[0] == body for m in re.finditer(r'\w+', text))


def _catalog_fixture(text, body):
    """A multiline example can have prose before it or a common Markdown prefix."""
    def inside_word(position):
        return position > 0 and re.match(r'\w\w', text[position - 1:position + 1])

    first, newline, _ = body.partition('\n')
    head = first + newline
    breaks = body.count('\n')
    start = 0
    while (at := text.find(head, start)) >= 0:
        # A partial word can overlap the next complete example.
        start = at + 1
        if inside_word(at):
            continue
        prefix = text[text.rfind('\n', 0, at) + 1:at] if newline else ''
        # A substring starting partway through a line's indentation can
        # change YAML structure. Require the same prefix on every line.
        if prefix.strip(' \t>'):
            prefix = ''
        end = at + len(body) + len(prefix) * breaks
        if end > len(text) or inside_word(end):
            continue
        if text.startswith(body.replace('\n', '\n' + prefix) if prefix else body, at):
            return True
    return False


def catalog_guard(config):
    """Check embedded examples as well as the complete instruction file."""
    protected = learning_experience.holdout_resource_guard(config)
    fixtures = tuple(body.replace('\r\n', '\n').replace('\r', '\n')
                     for body in _holdout_text_files(config, include_datasets=True))
    if not fixtures:
        return protected

    def check(path, data):
        if protected(path, data):
            return True
        if not data or path is None or path.name != 'SKILL.md':
            return False
        text = data.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
        return _protected_copy(protected, text) or any(_catalog_fixture(text, body) for body in fixtures)

    return check


def _turn_key(row):
    return tuple(row[field] for field in _TURN_FIELDS)


def _input_scope(entry):
    return (entry['independent'], entry['skill'], entry['version'],
            tuple(sorted((entry.get('multiple') or {}).items())))


def _blocked_turns(db, tables, successes, *, assessment=False):
    # A verified result can supply the native outcome for its own completed
    # turn. Other evidence (including later corrections) still takes priority.
    blocked = set()
    for row in db.execute("SELECT id,harness,session,turn,details,kind FROM observations "
                          "WHERE kind IN ('success','failure','correction','historical_context',"
                          "'historical_repeated_source')"):
        if successes.get(_turn_key(row), {}).get('id') == row['id']:
            continue
        details = json.loads(row['details'])
        # A checked failure is ineligible for training. An independent
        # examiner still needs to see the actual delivered answer.
        if not (assessment and row['kind'] in ('success', 'failure', 'correction') and isinstance(details, dict)
                and not (details.get('history_import') or details.get('historical_context'))):
            blocked.add(_turn_key(row))
        if isinstance(details, dict) and isinstance(details.get('review_turn'), str):
            blocked.add((row['harness'], row['session'], details['review_turn']))
    for table, field in (('pending_feedback', 'target'), ('home_lesson_routes', 'source_turn')):
        if table in tables:
            for row in db.execute(f'SELECT harness,session,turn,{field} FROM {table}'):
                blocked.add(_turn_key(row))
                blocked.add((row['harness'], row['session'], row[field]))
    if 'home_skill_reads' in tables:
        blocked.update(map(tuple, db.execute('SELECT harness,session,turn FROM home_skill_reads')))
    if 'evidence' in tables and not assessment:
        for row in db.execute("SELECT harness,session,turn,origin,kind FROM evidence "
                              "WHERE kind IN ('success','failure','correction')"):
            if not (row['origin'] == 'tool_check' and row['kind'] != 'failure' and _turn_key(row) in successes):
                blocked.add(_turn_key(row))
    return blocked


def _entries(db, config, *, original=None, for_dispatch=False, assessment=False, only_turn=None):
    if 'sources' in config and 'sessions' not in config['sources']:
        return []
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'observed_turns', 'messages', 'observations'} <= tables:
        return []
    from scripts.learning_experience_evidence import task_successes
    from scripts.learning_history import _excerpt

    from scripts.learning_task_receipts import checked_diagnostics, checked_tasks

    if assessment:
        # Never substitute a derived condition, diagnostic or checked file
        # for the actual request and answer being assessed.
        successes, diagnostics = {}, {}
    else:
        successes = checked_tasks(db, config, original=original)
        successes.update(task_successes(db, config, original=original))
        diagnostics = checked_diagnostics(db, config, original=original)
    blocked = _blocked_turns(db, tables, successes, assessment=assessment)
    # A later result must not overwrite an inference already cited by a lesson.
    # Keep the original witness for tasks that were checked on first sight.
    inferred, checked, result_only = {}, set(), set()
    if 'task_checks' in tables:
        # A result can be withdrawn before the first planner pass.
        checked.update(tuple(r) for r in db.execute(
            "SELECT harness,session,turn FROM task_checks WHERE status='verified'"))
    for prior in db.execute("SELECT harness,session,turn,independent,skill,version, "
                            "json_extract(details, '$.result_only') AS result_only FROM observations "
                            "WHERE kind='task'"):
        if prior['independent'].startswith('native:'):
            checked.add(_turn_key(prior))
            if prior['result_only']:
                result_only.add(_turn_key(prior))
        elif prior['independent'].startswith(('prompt:', 'diagnostic:')):
            inferred[_turn_key(prior)] = prior
    # Older journals can be read directly and have no completion metadata.
    if 'task_answers' in tables:
        columns = "r.excerpt AS full_answer"
        joins = """
        LEFT JOIN task_answers r ON r.seq = a.seq AND r.complete=1
        """
    else:
        columns = "NULL AS full_answer"
        joins = ""
    if 'task_prompts' in tables:
        columns += ", p.excerpt AS full_prompt"
        joins += " LEFT JOIN task_prompts p ON p.seq = u.seq"
    else:
        columns += ", NULL AS full_prompt"
    order = 'u.seq < a.seq'
    order_params = ()
    if 'codex_dialogue_order' in tables:
        from scripts.learning_desktop import RECOVERED_TEXT

        # A recovered user message may be newer than its already stored answer.
        # Require the verified native turn and an unbound, exact text pair.
        order_params = tuple(RECOVERED_TEXT.values())
        order += """ OR (u.harness='codex' AND a.bindings='{}'
            AND u.diagnostic IN (?,?)
            AND EXISTS (SELECT 1 FROM codex_dialogue_order o WHERE o.session=u.session AND o.turn=u.turn))"""
    selected = ' AND (t.harness,t.session,t.turn)=(?,?,?)' if only_turn else ''
    rows = db.execute(f"""
        SELECT t.*, u.case_key, u.excerpt AS user_excerpt, a.excerpt AS assistant_excerpt, a.bindings,
               {columns}
        FROM observed_turns t
        JOIN messages u ON u.harness=t.harness AND u.session=t.session AND u.turn=t.turn AND u.role='user'
        JOIN messages a ON a.harness=t.harness AND a.session=t.session AND a.turn=t.turn AND a.role='assistant'
        {joins}
        WHERE ({order}){selected} ORDER BY u.seq
    """, order_params + tuple(only_turn or ()))
    from scripts.learning_codex_continuity import digest, sources

    continuations, unread = sources(db, config, tables)
    # A worker can arrive after a direct correction but before the timer
    # has seen its terminal record or an intervening Goal withdrawal.
    waiting = set()
    if unread and 'dialogue_targets' in tables:
        waiting = {(s, t) for s, t, prior in db.execute(
            "SELECT session,turn,target FROM dialogue_targets WHERE harness='codex'") if (s, prior) in unread}
    entries = []
    protected = learning_experience.holdout_resource_guard(config)
    holdout = _holdout_cases(config, db)
    matches_holdout, _ = _holdout_text_matches(holdout, task_text=True)
    # Even short turns can be sent with a catalog checked against these
    # fixtures. Reopen them by approved hash before dispatch, once per pass.
    holdout_text = tuple(_holdout_text_files(config, include_datasets=True) if assessment
                         else _holdout_text_files(config)) if for_dispatch else None
    excluded = set(config.get('excluded_skills', ()))
    skills = config.get('skills', {})
    for row in rows:
        prompt, answer = row['prompt'], row['answer']
        link = (row['session'], row['turn'])
        continued = row['harness'] == 'codex' and link in continuations
        if (continued and not continuations[link]) or (row['harness'] == 'codex' and link in waiting):
            continue
        proof = successes.get(_turn_key(row)) if not continued else None
        diagnostic = diagnostics.get(_turn_key(row)) if not (proof or continued) else None
        evidence = proof or diagnostic
        # Redacting a required parameter would change the meaning of the check.
        if evidence and any(_excerpt(fact, limit=None) != fact or '[redacted]' in fact
                            for fact in evidence.get('checks', ())):
            continue
        if not assessment and _turn_key(row) in checked and _turn_key(row) not in successes:
            # A valid owner check does not attest a later answer. Withdrawing
            # it still invalidates the source instead of creating an inference.
            continue
        if (row['harness'] not in HARNESSES or not prompt.strip() or not answer.strip()
                or prompt != row['user_excerpt'] or answer != row['assistant_excerpt']):
            continue
        # A preview alone cannot establish that the final condition survived.
        # Older partial records still require independent evidence.
        partial_prompt = len(prompt) >= LEGACY_EXCERPT_LIMIT and not row['full_prompt']
        partial_answer = len(answer) >= LEGACY_EXCERPT_LIMIT and not row['full_answer']
        if partial_prompt and not (evidence or {}).get('requirement'):
            continue
        if partial_answer and not evidence:
            continue
        prompt = row['full_prompt'] or prompt
        original_answer = row['full_answer'] or answer
        answer = continuations[link] if continued else original_answer
        if not prompt.strip() or not answer.strip():
            continue
        case_key = row['case_key']
        if row['full_prompt']:
            key = prompt_key(prompt, limit=None)
        else:
            key = case_key if case_key and re.fullmatch(r'[0-9a-f]{64}', case_key) else prompt_key(prompt)
        if not key or _turn_key(row) in blocked:
            continue
        try:
            bindings = json.loads(row['bindings'])
        except (TypeError, ValueError):
            continue
        if (not isinstance(bindings, dict)
                or any(name in excluded or name not in skills or not isinstance(version, str) or not version
                       for name, version in bindings.items())):
            continue
        skill, version = next(iter(bindings.items())) if len(bindings) == 1 else (None, None)
        if evidence and (evidence['skill'], evidence['version']) != (skill, version):
            continue
        topic = evidence['topic'] if evidence else skill or topic_for(prompt) or f'conversation-{key[:16]}'
        if topic in excluded:
            continue
        # A checked condition may replace the request or suppress the answer.
        # Exclude reserved examples before either source field is narrowed.
        if holdout and any(matches_holdout(text) for text in (prompt, original_answer, answer)):
            continue
        details = {'prompt': prompt, 'answer': answer}
        # A checked file proves the extracted condition, not any extra
        # instructions that may appear elsewhere in the full request.
        if evidence and (partial_prompt or evidence.get('source') == 'skill_metadata'
                         or (evidence.get('source') == 'task_file' and row['full_prompt'])):
            details['prompt'] = evidence['requirement']
        # Preserve the source of already materialized result-only drafts on revalidation.
        if evidence and (partial_answer or diagnostic or _turn_key(row) in result_only
                         or evidence.get('source') in {'task_file', 'skill_metadata'}):
            # No inferred method from a truncated or untrusted answer.
            details['answer'] = ''
            details['result_only'] = True
        if assessment or row['full_prompt'] or row['full_answer'] or continued:
            if holdout_text is None:
                holdout_text = tuple(_holdout_text_files(config))
            if any(_contains_fixture(text, body) for body in holdout_text for text in (prompt, original_answer, answer)):
                continue
        if any(_protected_copy(protected, text) for text in
               {row['prompt'], row['answer'], prompt, original_answer, answer, details['prompt'], details['answer']}):
            continue
        independent = f'prompt:{key}'
        event = EVENT
        if continued:
            details['continuation'] = True
            event = CONTINUATION_EVENT + digest(answer)
        if proof:
            prior = inferred.get(_turn_key(row))
            if prior is not None:
                if ((prior['skill'], prior['version']) != (skill, version)
                        or (prior['independent'].startswith('prompt:') and prior['independent'] != independent)):
                    continue
                event = EVENT + '-checked'
            details['native_result'] = proof
            independent = 'native:' + proof['input']
        elif diagnostic:
            details['test_diagnostic'] = diagnostic
            independent = 'diagnostic:' + diagnostic['input']
        case = CASE_TAG.search(prompt)
        entries.append(dict(zip(_TURN_FIELDS, _turn_key(row))) | {
            'witness': json.dumps([*_turn_key(row), event, 'task']), 'kind': 'task', 'topic': topic,
            'skill': skill, 'version': version, 'independent': independent, 'excerpt': '',
            'multiple': bindings if len(bindings) > 1 else None,
            'case_id': case[1] if case else None,
            'details': json.dumps(details, ensure_ascii=False),
        })
        if continued:
            entries[-1]['goal_sources'] = {row['turn']: answer}
    if not entries:
        return []
    relations = _holdout_relation_turns(db, config)
    eligible = [row for row in entries if not _relation_holdout_turn(row, relations)]
    eligible = list(_without_holdout(db, eligible, holdout, relation_turns=relations,
                                     config=config, assessment=assessment))
    if assessment:
        return eligible  # Each completed attempt, with no preceding dialogue.
    from scripts.learning_dialogue import attach_previous_dialogue

    eligible = attach_previous_dialogue(db, eligible)
    # A later example can connect an earlier literal copy with a renamed
    # version. Join all aliases before counting any independent inputs.
    aliases = {}

    def representative(key):
        while key in aliases:
            key = aliases[key]
        return key

    for row in eligible:
        fact = successes.get(_turn_key(row)) or {}
        if fact.get('source') == 'skill_metadata':
            literal = representative(row['independent'])
            renamed = representative('native:' + fact['normalized_body'])
            if literal != renamed:
                aliases[renamed] = literal
    distinct = {}
    for row in eligible:
        # A delivery has its own immutable witness. Keep different answers
        # for comparison without granting another independent input.
        key = representative(row['independent'])
        if key.startswith('prompt:'):
            key = _input_scope(row), json.loads(row['details'])['answer']
        distinct.setdefault(key, row)
    return list(distinct.values())


def current_candidates(db, config, rows):
    """Keep the original order and planning metadata of still-eligible turns."""
    eligible = {entry['witness']: entry for entry in _entries(db, config, for_dispatch=True)}
    fields = (*_ROW_FIELDS, 'details', 'multiple', 'goal_sources')
    return [row for row in rows if (entry := eligible.get(row['witness'])) is not None
            and all(row.get(k) == entry.get(k) for k in fields)]


def _details(db, entry):
    details = json.loads(entry['details'])
    if entry['independent'].startswith('prompt:'):
        # A multi-skill turn has no single skill/version column. Preserve
        # its version set without attributing use to any particular skill.
        outcome = [details['answer'], entry.get('multiple')]
        details['outcome_key'] = sha256(json.dumps(outcome, sort_keys=True).encode()).hexdigest()
    if details.get('continuation'):
        # Tool evidence from the owner turn cannot certify a later result.
        return details | {'tools': {}}
    counts = Counter()
    for row in db.execute("SELECT details FROM observations WHERE harness=? AND session=? AND turn=? AND kind='tool'",
                          _turn_key(entry)):
        tool = json.loads(row['details'])
        if not isinstance(tool, dict) or tool.get('hermes_profile') or tool.get('history_import'):
            continue
        status = tool.get('status')
        counts[status if isinstance(status, str) and status in OUTCOMES else 'unknown'] += 1
    details['tools'] = dict(sorted(counts.items()))
    from scripts.learning_turn_facts import turn_facts

    facts = turn_facts(db, *_turn_key(entry))
    # Do not change old materialized witnesses that have no new facts.
    if facts['actions'] or facts['review_signals'] or any(facts['skills'].values()):
        details['turn_facts'] = facts
    return details


def _words(text):
    # Paths and link destinations often repeat across unrelated workspaces.
    # Ignore them only for grouping. The journal and review evidence stay intact.
    words = re.sub(r'(?:[a-z]+://|/)[^\s)]+', ' ', text.casefold())
    return set(WORD.findall(words)) - _COMMON


def _match_strength(first, other):
    anchor, topic, lead, request, answer = first
    candidate, other_topic, other_lead, other_request, other_answer = other
    if anchor['draft_only'] or candidate['draft_only'] or anchor.get('multiple') != candidate.get('multiple'):
        return 0
    if (anchor['skill'], anchor['version']) != (candidate['skill'], candidate['version']):
        return 0
    if anchor.get('family') or candidate.get('family'):
        return 4 if anchor.get('family') == candidate.get('family') and anchor['topic'] == candidate['topic'] else 0
    if anchor.get('independent') and anchor['independent'] == candidate.get('independent'):
        return 6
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


def checked_transform(details):
    """Only the live file checker recomputes the requested operation on the input."""
    proof = details.get('native_result') or {}
    return (proof.get('source') == 'task_file' and details.get('result_only') is True
            and bool(proof.get('events') and proof.get('requirement'))
            and proof.get('checks') == [proof['requirement']])


def _groups(entries, reviewed, limit, *, recent_first=None, focus=None, semantic_pairs=None, pair_only=False):
    candidates = []
    for entry in entries:
        details = json.loads(entry['details'])
        prompt = details['prompt']
        lead = re.split(r'[:\n]', prompt, maxsplit=1)[0]
        entry['family'] = details.get('native_result', {}).get('family')
        entry['transformation'] = checked_transform(details)
        entry['draft_only'] = bool(details.get('test_diagnostic'))
        candidates.append((entry, topic_for(prompt), _words(lead), _words(prompt), _words(details['answer'])))

    groups, assigned, awaiting_pair = [], set(), 0
    anchors = deque(index for index, anchor in enumerate(candidates) if anchor[0]['id'] not in reviewed
                    and (focus is None or _turn_key(anchor[0]) == focus))
    while anchors:
        newest = recent_first is not None and bool(len(groups) % 2) != recent_first
        index = anchors.pop() if newest else anchors.popleft()
        if index in assigned:
            continue
        anchor = candidates[index]
        scores = []
        for other_index, other in enumerate(candidates):
            if other_index == index or other_index in assigned:
                continue
            if semantic_pairs and frozenset((anchor[0]['witness'], other[0]['witness'])) in semantic_pairs:
                scores.append((-5, other[0]['id'] in reviewed, other_index))
            elif strength := _match_strength(anchor, other):
                scores.append((-strength, other[0]['id'] in reviewed, other_index))
        if not scores and anchor[0].get('family') and (pair_only or not anchor[0]['transformation']):
            # Reserve this checked outcome for comparison when a second input arrives.
            awaiting_pair += 1
            continue
        if (not scores and recent_first is not None and anchor[0]['skill']
                and not anchor[0]['family'] and not anchor[0]['draft_only']):
            # Give the reviewer two differently worded examples on the same skill
            # version so it can decide if a shared procedure exists.
            for other_index, other in enumerate(candidates):
                entry = other[0]
                if (other_index != index and other_index not in assigned and entry['id'] not in reviewed
                        and not entry['family'] and not entry['draft_only']
                        and (entry['skill'], entry['version']) == (anchor[0]['skill'], anchor[0]['version'])):
                    scores.append((0, False, other_index))
                    break
        selected = [index] + [other_index for _, _, other_index in sorted(scores)[:MAX_TURNS - 1]]
        assigned.update(selected)
        groups.append([candidates[other_index][0] for other_index in selected])
        if limit is not None and len(groups) >= limit:
            break
    return groups, awaiting_pair


def _same_source(db, row, entry):
    current = _details(db, entry)
    saved = json.loads(row['details'])
    # Existing task lessons must still use the original source keys on resume.
    if 'outcome_key' not in saved:
        current.pop('outcome_key', None)
    if 'turn_facts' not in saved and len(current.get('turn_facts', {}).get('skills', {}).get('loaded', {})) < 2:
        current.pop('turn_facts', None)
    return all(entry[key] == row[key] for key in _ROW_FIELDS) and current == saved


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


def _attempted(db, scope_hash, defer_since):
    from scripts.learning_retries import WAITING_STATUSES, reflect_status

    if scope_hash is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_batch_items'").fetchone():
        return set(), set()
    reviewed, deferred = set(), set()
    for row in db.execute(
        "SELECT i.status,i.result,i.row_ids,b.created_at FROM learning_batch_items i "
        "JOIN learning_batches b ON b.id=i.batch_id "
        "WHERE i.scope_hash=? AND i.operation='reflect' AND i.name LIKE 'task-%'",
        (scope_hash,),
    ):
        result = reflect_status(row['result'])
        if row['status'] in {'pending', 'running'}:
            deferred.update(json.loads(row['row_ids']))
        elif row['status'] == 'done' and result not in {
                'approval_changed', 'reflection_preflight_error',
                'awaiting_review', 'deferred_budget', *WAITING_STATUSES}:
            reviewed.update(json.loads(row['row_ids']))
        elif defer_since is not None and row['created_at'] >= defer_since:
            deferred.update(json.loads(row['row_ids']))
    return reviewed, deferred


def plan(db, config, *, reserve_topic=None, recent_first=None, pair_only=False,
         queue_view=False, scope_hash=None, defer_since=None, focus=None, semantic=None, checkpoint=None,
         on_commit=None):
    """Plan ordinary comparisons, or count them without materializing task evidence."""
    empty = {'ready_groups': 0, 'ready_tasks': 0, 'waiting_for_pair': 0,
             'deferred_tasks': 0} if queue_view else []
    try:
        entries = _entries(db, config)
    except (OSError, KeyError, TypeError, ValueError):
        return {**dict.fromkeys(empty), 'status': 'unavailable'} if queue_view else []
    if not entries:
        return empty
    if checkpoint and not any(_turn_key(row) == focus and
                              json.loads(row['witness'])[3].startswith(CONTINUATION_EVENT + checkpoint)
                              for row in entries):
        return empty
    if not queue_view:
        db.execute(SCHEMA)
    saved = {row['witness']: row for row in db.execute("SELECT * FROM observations WHERE kind='task'")}
    reviewed, deferred = _attempted(db, scope_hash, defer_since)
    from scripts.learning_retries import interrupted_inputs
    used = interrupted_inputs(db, config.get('state'))
    has_lessons = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_lessons'").fetchone()
    lessons = db.execute('SELECT source_rows, lesson FROM learning_lessons') if has_lessons else ()
    from scripts.learning_replay import reconsiderable
    from scripts.learning_automation import options
    reconsidered = set()
    reconsider = (config.get('continuous_v1')
                  and options(config.get('automation') or {}, 'continuous_learning')['reconsider_on_new_evidence'])
    for lesson in lessons:
        identifiers = json.loads(lesson['source_rows'])
        decision = json.loads(lesson['lesson'])
        # A draft can cite just part of a group. The rest were seen but can
        # still support a future request on a different input.
        reviewed.update(decision.get('considered_task_ids', ()))
        if decision.get('status') == 'nothing_to_save':
            reviewed.update(identifiers)
        elif reconsider and reconsiderable(decision):
            reviewed.update(identifiers)
            reconsidered.update(identifiers)
        else:
            used.update(identifiers)
    def materialize(entry):
        row = saved.get(entry['witness'])
        if row is None:
            bindings = {entry['skill']: entry['version']} if entry['skill'] else None
            event = json.loads(entry['witness'])[3]
            write_observation(db, *_turn_key(entry), event, 'task', entry['topic'], entry['independent'],
                              bindings=bindings, case_id=entry['case_id'], details=_details(db, entry))
            row = db.execute('SELECT * FROM observations WHERE witness=?', (entry['witness'],)).fetchone()
            saved[entry['witness']] = row
        return row

    from scripts.learning_activity import ACK

    eligible = []
    seen_inputs, reserved = set(), set()
    for entry in entries:
        if reserve_topic is not None and entry['topic'] != reserve_topic:
            continue
        current = saved.get(entry['witness'])
        entry['id'] = current['id'] if current is not None else None
        if current is not None and entry['independent'].startswith('prompt:'):
            if entry['id'] in reviewed:
                seen_inputs.add(_input_scope(entry))
            if entry['id'] in used or entry['id'] in deferred:
                reserved.add(_input_scope(entry))
        details = json.loads(entry['details'])
        result = details.get('native_result')
        # An acknowledgement by itself has no procedure to compare. Keep
        # short requests, repairs, executed work and independently checked rows.
        if (not result and not details.get('test_diagnostic') and not entry['skill']
                and ACK.fullmatch(details['prompt'].strip()) and not db.execute(
                    "SELECT 1 FROM observations WHERE harness=? AND session=? AND turn=? "
                    "AND kind IN ('tool','turn_facts','correction','failure') LIMIT 1", _turn_key(entry)).fetchone()):
            continue
        if result:
            if result['id'] in used:
                continue
            # Reserve even a lone result before the legacy feedback and creation
            # queues run. The group decides if another input is necessary.
            if current is None and not queue_view:
                entry['id'] = materialize(entry)['id']
        if pair_only and not result:
            continue
        if config.get('task_profile') is not None and entry['harness'] != 'hermes':
            continue
        if entry['id'] not in used and (current is None or _same_source(db, current, entry)):
            eligible.append(entry)

    if reserve_topic is not None:
        # Only scheduled Reflect may initiate ordinary task comparisons.
        return []
    items = []
    limit = None if queue_view else candidate_limit(config.get('automation') or {})
    # The checked-pair pass always prioritizes independently established procedures.
    if recent_first is None:
        eligible.sort(key=lambda row: not row['independent'].startswith('native:'))
    available = []
    for entry in eligible:
        if entry['id'] in deferred:
            continue
        if entry['independent'].startswith('prompt:') and entry['id'] not in reviewed:
            key = _input_scope(entry)
            if key in reserved or (key in seen_inputs and not reconsider):
                continue
            entry['reopened'] = key in seen_inputs
        available.append(entry)
    pairs = None
    if semantic and not queue_view:
        pairs = semantic(available, reviewed)
        if pairs is None:
            # A denied comparison invalidates the old candidate list. Keep
            # unrelated work without requesting another comparison.
            try:
                available = current_candidates(db, config, available)
            except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
                return []
    groups, awaiting_pair = _groups(available, reviewed, limit, recent_first=recent_first,
                                   focus=focus, semantic_pairs=pairs, pair_only=pair_only)
    if queue_view:
        return {'ready_groups': len(groups), 'waiting_for_pair': awaiting_pair,
                'ready_tasks': sum(entry['id'] not in reviewed for group in groups for entry in group),
                'deferred_tasks': sum(entry['id'] in deferred and entry['id'] not in reviewed for entry in eligible)}
    from scripts.learning_codex_continuity import checkpoints_current

    for group in groups:
        if not checkpoints_current(db, config, group, on_commit=on_commit):
            continue
        rows = [materialize(entry) for entry in group]
        ids = sorted(row['id'] for row in rows)
        slot = sha256(json.dumps(ids).encode()).hexdigest()[:24]
        # A resumed batch must not bypass the consent used to select this group.
        semantic_match = pairs and any(
            frozenset((group[0]['witness'], other['witness'])) in pairs for other in group[1:])
        depends_on_continuous = bool(semantic_match or reconsidered.intersection(ids)
                                     or any(entry.get('reopened') for entry in group))
        items.append({'operation': 'reflect', 'name': f'task-{slot}', 'topic': rows[0]['topic'],
                      'requires_continuous': depends_on_continuous,
                      'source_table': 'observations', 'rows': rows})
    return items


def validate(db, config, rows, *, original=None, for_dispatch=False):
    """Check materialized rows and return their matching live entries."""
    try:
        if (not 0 < len(rows) <= MAX_TURNS or len({row['id'] for row in rows}) != len(rows)
                or len({(row['skill'], row['version']) for row in rows}) != 1):
            raise ValueError('Ordinary reflection sources must form one bounded group')
        entries = _entries(db, config, original=original, for_dispatch=for_dispatch)
        eligible = {entry['witness']: entry for entry in entries}
        for row in rows:
            source = db.execute('SELECT * FROM observations WHERE id=?', (row['id'],)).fetchone()
            entry = eligible.get(row['witness'])
            if source is None or dict(source) != dict(row) or entry is None or not _same_source(db, row, entry):
                raise ValueError('An ordinary reflection source is no longer eligible')
        return [eligible[row['witness']] for row in rows]
    except (OSError, KeyError, IndexError, TypeError, ValueError, sqlite3.Error) as error:
        raise ValueError('Unable to verify ordinary reflection sources') from error
