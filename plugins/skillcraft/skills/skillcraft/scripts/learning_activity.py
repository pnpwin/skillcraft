"""Lightweight completion signals. Actual training rows are selected under worker consent."""
from hashlib import sha256
import json
import re

from scripts.learning_after_turn import ensure_schema, _stamp
from scripts.learning_automation import options

PREFIX = 'completed-activity:'
# A hint only. The reviewer determines relevance, durability and the applicable rule.
CORRECTION = re.compile(
    r'\b(?:вместо|неверно|пропустил[аи]?|исправ\w+|забыл[аи]?|передел\w+|поправ\w+|не так|'
    r'нужно было|надо было|я просил[а]?|формат|actually|instead|forgot|missed|missing|'
    r'should have|incorrect|wrong|omit\w*|fix|correction)\b', re.I)
ACK = re.compile(r'(?:ok(?:ay)?|thank(?:s| you)|да|нет|ок|хорошо|спасибо|понятно)[. !]*', re.I)


def signals(db, config, harness, session, turn, *, prompt, previous, bindings, feedback, fresh, continuation=False):
    from scripts.learning_turn_facts import turn_facts

    policy = options(config['automation'], 'after_turn')
    if not config.get('continuous_v1') or not policy['enabled']:
        return []
    facts = turn_facts(db, harness, session, turn, config=config)
    native = facts.get('review_signals') or {}
    skills = facts.get('skills') or {}
    reasons = ['completed_continuation'] if continuation else []
    calls = facts.get('tool_calls', 0)
    if (calls >= policy['tool_iterations'] or native.get('skill_review_due')
            or native.get('tool_iterations_since_skill_review', 0) >= policy['tool_iterations']):
        reasons.append('tool_iterations')
    if (policy['on_correction'] and not previous and prompt
            and db.execute("SELECT 1 FROM sqlite_master WHERE name='dialogue_targets'").fetchone()):
        # Adapters attach the reply link to the user event, before the answer is available.
        linked = db.execute("SELECT target FROM dialogue_targets WHERE harness=? AND session=? AND turn=?",
                            (harness, session, turn)).fetchone()
        previous = linked and linked['target']
    if policy['on_correction'] and (
            feedback in {'correction', 'failure'} or
            (previous and prompt and not ACK.fullmatch(prompt.strip()) and
             (len(prompt) <= 240 or CORRECTION.search(prompt)))):
        reasons.append('possible_correction')
    if policy['on_skill_gap'] and (skills.get('gaps') or any(
            row['skill'] and row['kind'] in {'failure', 'correction'} for row in fresh)):
        reasons.append('skill_gap')
    if len(bindings) > 1 or len(skills.get('loaded', {})) > 1:
        reasons.append('multiple_skills')
    if policy['on_verified_repair']:
        actions = facts.get('actions', [])
        changed = False
        for action in actions:
            if action.get('reran_failed_check'):
                reasons.append('possible_repair')
            if action.get('status') == 'ok' and action.get('operation') == 'change':
                changed = True
            if (changed and action.get('status') == 'ok'
                    and action.get('operation') in {'read', 'check', 'test'}):
                reasons.append('result_inspected')
        failed = set()
        for row in fresh:
            details = json.loads(row['details'] or '{}')
            if row['kind'] == 'tool' and details.get('completed'):
                if details.get('status') == 'error':
                    failed.add(details['tool'])
                if details.get('status') == 'ok' and details['tool'] in failed:
                    reasons.append('possible_repair')
            elif (details.get('proof') or {}).get('provenance') == 'native':
                reasons.append('checked_result')
            elif details.get('recovered_tools'):
                reasons.append('possible_repair')
    return list(dict.fromkeys(reasons))


def _activity_key(source):
    return PREFIX + sha256(json.dumps(source).encode()).hexdigest()


def _restore_unused(db, witness, stamp):
    return bool(db.execute("""UPDATE after_turn_queue SET status='pending',updated_at=?
        WHERE witness=? AND status='done' AND row_ids='[]' AND batch_id IS NULL AND attempt_batch_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM after_turn_attempts WHERE witness=?)
        AND NOT EXISTS (SELECT 1 FROM after_turn_admissions WHERE witness=?)""",
                           (stamp, witness, witness, witness)).rowcount)


def resume_replies(db, session, targets, owner):
    """The early planner may have arrived before a Goal reply's terminal event."""
    if owner not in targets.values() or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='after_turn_queue'").fetchone():
        return
    for turn, previous in targets.items():
        if previous == owner:
            _restore_unused(db, _activity_key(('codex', session, turn)), _stamp(None))


def enqueue(db, config, harness, session, turn, *, fresh, now=None, continuation=None, **context):
    """Deduplicate a turn or its exact continuation result without retaining chat text in the queue."""
    reasons = signals(db, config, harness, session, turn, fresh=fresh, continuation=continuation is not None, **context)
    if not reasons:
        return False
    ensure_schema(db)
    source = harness, session, turn
    if continuation is None and db.execute(
            'SELECT 1 FROM after_turn_queue WHERE source_harness=? AND source_session=? AND source_turn=?',
            source).fetchone():
        return False
    # Prefer the exact paired user correction over inference about the exchange.
    correction = next((row for row in fresh if row['kind'] == 'correction' and row['topic']), None)
    if not correction and config['automation']['ab_before_apply']:
        return False
    root = _activity_key(source)
    witness = root if continuation is None else root + ':' + continuation
    topic = correction['topic'] if correction else ','.join(reasons)
    stamp = _stamp(now)
    if continuation is not None:
        if db.execute('SELECT 1 FROM after_turn_queue WHERE witness=?', (witness,)).fetchone():
            # A resumed result can reappear after the planner skipped it
            # while the Goal was active. Never revive a charged batch.
            db.execute("""UPDATE after_turn_queue SET status='done',updated_at=?
                          WHERE source_harness=? AND source_session=? AND source_turn=?
                          AND instr(witness,?)=1 AND witness<>? AND status='pending' AND row_ids='[]'
                          AND batch_id IS NULL AND attempt_batch_id IS NULL""", (stamp, *source, root, witness))
            return _restore_unused(db, witness, stamp)
        # Replace an unclaimed wake with the latest checkpoint. A bound batch
        # keeps its receipt and budget charge while the new checkpoint queues.
        updated = db.execute("""UPDATE after_turn_queue SET witness=?,topic=?,updated_at=?
            WHERE id=(SELECT id FROM after_turn_queue WHERE source_harness=? AND source_session=? AND source_turn=?
                      AND instr(witness,?)=1 AND status='pending' AND row_ids='[]'
                      AND batch_id IS NULL AND attempt_batch_id IS NULL ORDER BY id LIMIT 1)""",
                             (witness, topic, stamp, *source, root))
        if updated.rowcount:
            return True
    from scripts import learning_timing_store as timing
    cursor = db.execute(
        'INSERT OR IGNORE INTO after_turn_queue '
        '(witness,topic,row_ids,source_harness,source_session,source_turn,created_at,updated_at) '
        'VALUES(?,?,?,?,?,?,?,?)',
        (witness, topic, json.dumps([correction['id']] if correction else []), *source, stamp, stamp))
    if cursor.rowcount:
        timing.queued(db, 'after', cursor.lastrowid)
    return bool(cursor.rowcount)


def plan(config, db, queued, scope_hash, reload_config, *, reader=None, on_commit=None):
    from scripts import learning_tasks

    # Keep the original journal connection for comparison timing and dispatch.
    if reader is None:
        reader = db
    key = tuple(queued['source_' + k] for k in ('harness', 'session', 'turn'))
    from scripts.learning_semantics import comparisons
    semantic = comparisons(config, db, reload_config, scope_hash, focus=key, early_witness=queued['witness'],
                           reader=reader)
    witness = queued['witness']
    checkpoint = witness.removeprefix(PREFIX).partition(':')[2] or None
    items = learning_tasks.plan(reader, config, focus=key, scope_hash=scope_hash, semantic=semantic,
                                checkpoint=checkpoint, on_commit=on_commit)
    if items:
        item = items[0]
        ids = json.dumps(sorted(row['id'] for row in item['rows']))
        if not reader.execute('UPDATE after_turn_queue SET row_ids=?,topic=? WHERE id=? AND witness=?',
                              (ids, item['topic'], queued['id'], witness)).rowcount:
            return []
    else:
        # The scheduled batch may have consumed this task or withheld protected evidence.
        reader.execute("UPDATE after_turn_queue SET status='done',updated_at=? WHERE id=? AND witness=?",
                       (_stamp(None), queued['id'], witness))
    return items

def settle(db, items):
    """Retire deferred turn identifiers when a batch already considered those exact tasks."""
    from scripts.learning_retries import WAITING_STATUSES
    from scripts.learning_tasks import CONTINUATION_EVENT

    for item in items:
        if item['operation'] != 'reflect' or item['status'] != 'done' or not item['name'].startswith('task-'):
            continue
        result = json.loads(item['result'] or '{}')
        if result.get('status') in {
                'approval_changed', 'reflection_preflight_error', 'deferred_budget', *WAITING_STATUSES}:
            continue
        db.execute("""UPDATE after_turn_queue AS q SET status='done',updated_at=?
                      WHERE status='pending' AND instr(witness,?)=1 AND row_ids='[]'
                      AND EXISTS (SELECT 1 FROM observations o JOIN json_each(?) j ON o.id=j.value
                                  WHERE o.kind='task' AND o.harness=q.source_harness
                                  AND o.session=q.source_session AND o.turn=q.source_turn
                                  AND (length(q.witness)=? OR instr(json_extract(o.witness, '$[3]'),
                                                                  ? || substr(q.witness,-64))=1))""",
                   (_stamp(None), PREFIX, item['row_ids'], len(PREFIX) + 64, CONTINUATION_EVENT))
