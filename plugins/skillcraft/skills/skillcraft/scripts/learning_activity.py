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


def enqueue(db, config, harness, session, turn, *, fresh, now=None, continuation=False, **context):
    """Deduplicate deliveries by native turn. Never project raw chat or tool output into a queue."""
    reasons = signals(db, config, harness, session, turn, fresh=fresh, continuation=continuation, **context)
    if not reasons:
        return False
    ensure_schema(db)
    prior = db.execute('SELECT id,witness,status,row_ids FROM after_turn_queue WHERE source_harness=? '
                       'AND source_session=? AND source_turn=?', (harness, session, turn)).fetchone()
    if prior:
        if (continuation and prior['status'] == 'done' and prior['row_ids'] == '[]'
                and prior['witness'].startswith(PREFIX) and not config['automation']['ab_before_apply']):
            return bool(db.execute("UPDATE after_turn_queue SET status='pending',updated_at=? WHERE id=?",
                                   (_stamp(now), prior['id'])).rowcount)
        return False
    # Prefer the exact paired user correction over inference about the exchange.
    correction = next((row for row in fresh if row['kind'] == 'correction' and row['topic']), None)
    if not correction and config['automation']['ab_before_apply']:
        return False
    identity = sha256(json.dumps([harness, session, turn]).encode()).hexdigest()
    stamp = _stamp(now)
    from scripts import learning_timing_store as timing
    cursor = db.execute(
        'INSERT OR IGNORE INTO after_turn_queue '
        '(witness,topic,row_ids,source_harness,source_session,source_turn,created_at,updated_at) '
        'VALUES(?,?,?,?,?,?,?,?)',
        (PREFIX + identity, correction['topic'] if correction else ','.join(reasons),
         json.dumps([correction['id']] if correction else []), harness, session, turn, stamp, stamp))
    if cursor.rowcount:
        timing.queued(db, 'after', cursor.lastrowid)
    return bool(cursor.rowcount)


def plan(config, db, queued, scope_hash, reload_config, *, reader=None):
    from scripts import learning_tasks

    # Keep the original journal connection for comparison timing and dispatch.
    if reader is None:
        reader = db
    key = tuple(queued['source_' + k] for k in ('harness', 'session', 'turn'))
    from scripts.learning_semantics import comparisons
    semantic = comparisons(config, db, reload_config, scope_hash, focus=key, early_witness=queued['witness'],
                           reader=reader)
    items = learning_tasks.plan(reader, config, focus=key, scope_hash=scope_hash, semantic=semantic)
    if items:
        item = items[0]
        reader.execute('UPDATE after_turn_queue SET row_ids=?,topic=? WHERE id=?',
                       (json.dumps(sorted(row['id'] for row in item['rows'])), item['topic'], queued['id']))
    else:
        # The scheduled batch may have consumed this task or withheld protected evidence.
        reader.execute("UPDATE after_turn_queue SET status='done',updated_at=? WHERE id=?", (_stamp(None), queued['id']))
    return items

def settle(db, items):
    """Retire deferred turn identifiers when a batch already considered those exact tasks."""
    from scripts.learning_retries import WAITING_STATUSES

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
                                  AND o.session=q.source_session AND o.turn=q.source_turn)""",
                   (_stamp(None), PREFIX, item['row_ids']))
