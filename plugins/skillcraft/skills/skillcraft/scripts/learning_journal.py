"""Record native attempts in the transaction that accepts or abandons a turn.

Only durable receipts and explicit feedback are verdicts. Native tool facts
are useful even when there is no verdict and the Reflect queue is disabled.
"""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

from scripts.learning_journal_schema import enabled, installed
from scripts.learning_turn_facts import _action, real_call

DIGEST = re.compile(r'[a-f0-9]{64}\Z')
CLIENTS = {'codex': ('codex_cli', 'codex_desktop', 'codex'), 'opencode': ('opencode',), 'hermes': ('hermes',)}
ORIGINS = ('native', 'hook', 'transcript', 'both', 'projection', 'history')
USAGE = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')


def _digest(*parts):
    return sha256(json.dumps(parts, separators=(',', ':'), sort_keys=True).encode()).hexdigest()


def _id(value):
    if isinstance(value, str) and value:
        return sha256(value.encode()).hexdigest()
    return None


def _integer(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _metadata(facts):
    value = facts.get('journal') if isinstance(facts, dict) else None
    return value if isinstance(value, dict) else {}


def adjacent_only(facts):
    return _metadata(facts).get('adjacent_only') is True


def reads(facts):
    items = _metadata(facts).get('reads')
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _path(item):
    path = item.get('path') if isinstance(item, dict) else None
    if isinstance(path, str) and path and '\0' not in path:
        try:
            return Path(path).resolve(strict=False)
        except (ValueError, OSError, RuntimeError):
            pass
    return None


def _excluded_location(scope, paths, names):
    """A read can predate an interrupted scan. Its path may only deny capture."""
    from scripts.learning_selection import _scope_roots

    gaps = scope.get('discovery_gaps')
    if not gaps:
        return False
    root = scope['root']
    roots = _scope_roots(root, scope.get('scope', 'project'), scope.get('hermes_skill_home'))
    for path in paths:
        if not path or path.name != 'SKILL.md' or path.parent.name not in names:
            continue
        source = path.parent
        if source in gaps.get('unverified', ()):
            return True
        if not gaps.get('paths'):
            continue
        name = source.name
        pin = gaps['pins'].get(name)
        if pin and (name in scope['skills'] or name in scope.get('excluded_sources', {})):
            continue
        missing = [gap for gap in gaps['paths']
                   if gap.name in (None, name) and (not pin or (root / pin).is_relative_to(gap.path))]
        if not missing:
            continue
        directory = source.parent
        if directory.is_relative_to(root):
            relative = directory.relative_to(root)
            if ((relative in roots or roots.get(relative.parent)) and (not pin or source == root / pin)
                    and any(source.is_relative_to(gap.path) for gap in missing)):
                return True
        if (any(gap.may_link for gap in missing)
                and any(directory.is_relative_to(linked) for linked in scope.get('linked_skill_roots', ()))):
            return True
    return False


def excluded(config, home, loaded, facts):
    """A stale or missing snapshot of an excluded source is still excluded."""
    from scripts.learning import skill_source

    names = set(config.get('excluded_skills', ())) | set((home or {}).get('excluded_skills', ()))
    if not names:
        return False
    paths = {_path(entry) for entry in (*loaded, *reads(facts))}
    # Disputed reads still enforce exclusions. They never reach the ledger.
    candidates = _metadata(facts).get('exclude_candidates')
    if isinstance(candidates, list):
        paths.update(_path(entry) for entry in candidates)
    if not paths:
        return False
    for scope in (config, home):
        if not scope:
            continue
        if _excluded_location(scope, paths, names):
            return True
        for name, settings in {**scope['skills'], **scope.get('excluded_sources', {})}.items():
            if name in names and skill_source(scope, settings) / 'SKILL.md' in paths:
                return True
    return False


def opencode_exclusion(db, config, key, receipt, *, remember=False):
    """Do not capture an excluded turn again after a restart loses hook data."""
    if key[0] != 'opencode':
        return False
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    witness = _digest('excluded', str(config['root']), *key)
    if remember:
        db.execute('INSERT OR IGNORE INTO opencode_exclusions VALUES(?)', (witness,))
    elif not db.execute('SELECT 1 FROM opencode_exclusions WHERE witness=?', (witness,)).fetchone():
        return False
    elif config.get('automation') is None:
        # A previous close may have found the artifact ledger busy. On a
        # restart this receipt can be the only remaining exclusion evidence.
        from scripts.learning_observations import close_artifact_turn

        close_artifact_turn(config, *key)
    if receipt is not None:
        receipt.update(status='rejected', reason='excluded')
    return True


def _versions(config, loaded, facts, bindings):
    """Match frozen receipts to canonical sources, never to today's tree hash."""
    from scripts.learning import skill_source

    confirmed = reads(facts)
    candidates = [(entry, True) for entry in confirmed] + [(entry, False) for entry in loaded]
    if not candidates:
        return [], None
    unresolved = False
    sources = {}
    for name, settings in config['skills'].items():
        try:
            sources[skill_source(config, settings) / 'SKILL.md'] = name
        except (OSError, ValueError):
            continue
    seen = set()
    receipts = {}
    for entry, frozen in candidates:
        path = _path(entry)
        if path not in sources:
            # A second, unbound source prevents individual credit. Do not
            # retain its name, path or an externally supplied identifier.
            unresolved = True
            continue
        skill = sources[path]
        version = entry.get('snapshot_hash')
        if not (isinstance(version, str) and DIGEST.fullmatch(version)
                and isinstance(entry.get('hash'), str) and DIGEST.fullmatch(entry['hash'])):
            version = None
        # A historical snapshot is not a replacement for binding()'s
        # current-file check for publication.
        basis = 'snapshot' if version else 'missing'
        if not frozen:
            if (skill, version) in seen:
                continue
            if version and bindings.get(skill) == version:
                basis = 'bound'
            elif version:
                basis = 'unconfirmed'
                version = None
        source = _digest(str(path.parent))
        seen.add((skill, version))
        identity = _id(entry.get('id')) or _digest(source, version)
        key = source, identity
        if key in receipts and receipts[key][2] != version:
            basis, version = 'unconfirmed', None
        receipts[key] = (source, skill, version, identity, basis)
    versions = list(receipts.values())
    reason = ('unbound_read' if unresolved else
              'missing_snapshot' if any(not entry[2] for entry in versions) else None)
    return versions, reason


def consistent_bindings(config, labels, facts):
    """A different read-time snapshot cannot earn the current tree credit."""
    versions, _ = _versions(config, (), facts, {})
    for _, name, version, _, _ in versions:
        if name not in labels or labels[name] != version:
            return {}
    return labels


def _keys(db, config, key):
    harness, session, turn = key
    scope = _digest(config.get('scope'), str(config['root']))
    profile = (db.execute('SELECT journal_id FROM outcome_schema WHERE id=1').fetchone()[0]
               if config.get('hermes') else '')
    prefix = scope, profile, harness, _id(session)
    return prefix, _digest(*prefix, _id(turn))


def pending_link(db, config, key, seq, target, verdict):
    """Remember only a same-session reference, never a guess based on text."""
    if not target or target == key[2] or not verdict or not enabled(config) or not installed(db):
        return
    harness, session, _ = key
    prior = db.execute("""
        SELECT a.id FROM messages m JOIN outcome_attempts a ON a.answer_seq=m.seq
        WHERE m.harness=? AND m.session=? AND m.turn=? AND m.role='assistant'
        AND a.state='completed' AND a.origin='live' AND m.seq<?""",
                       (harness, session, target, seq)).fetchone()
    if prior:
        db.execute('INSERT OR IGNORE INTO outcome_links VALUES (?,?,?)', (seq, prior[0], verdict))


def _event(db, attempt, identity, kind, origin, status, *, area=None, operation=None, completed=None,
           retry_of=None, artifact=None, review_seq=None, observation_id=None):
    db.execute("""INSERT OR IGNORE INTO outcome_events(
        attempt,event_id,kind,origin,status,area,operation,completed,retry_of,artifact,review_seq,observation_id)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
               (attempt, identity, kind, origin, status, area, operation, completed,
                retry_of, artifact, review_seq, observation_id))


def _actions(db, attempt, events):
    recorded = set()
    for event in events:
        identity = _id(event['id'])
        origin = event.get('origin')
        if origin not in ORIGINS:
            origin = 'native'
        action, _ = _action(event, event['status'])
        status = 'conflict' if event.get('native_conflict') else action['status']
        retry = _id(event.get('retry_of'))
        _event(db, attempt, identity, 'action', origin, status, area=action['area'],
               operation=action['operation'], completed=int(real_call(event)),
               retry_of=retry if retry in recorded else None)
        recorded.add(identity)


def _verdicts(db, attempt, key, bindings):
    from scripts.learning_outcomes import _mapping, native_proof, verified_receipt

    for row in db.execute("""SELECT id,kind,details,skill,version,case_id FROM observations
            WHERE harness=? AND session=? AND turn=? AND kind IN ('success','failure','correction')
            ORDER BY id""", key):
        details = _mapping(row['details'])
        proof = native_proof(row, details)
        if not proof or details.get('history_import') or details.get('historical_context'):
            continue
        artifacts = proof['artifacts']
        hashes = sorted(v for v in artifacts.values() if isinstance(v, str) and DIGEST.fullmatch(v))
        _event(db, attempt, _digest('artifact', row['id']), 'verdict', 'artifact', row['kind'],
               artifact=hashes[0] if len(hashes) == 1 else _digest(hashes) if hashes else None,
               observation_id=row['id'])
    check = db.execute("""SELECT receipt FROM task_checks WHERE harness=? AND session=? AND turn=?
                          AND status='verified'""", key).fetchone()
    if check:
        receipt = _mapping(check[0])
        if verified_receipt(receipt, bindings):
            output = receipt['result'].get('output')
            _event(db, attempt, _digest('task_check', receipt['writer']), 'verdict', 'task_check',
                   'correction' if receipt.get('corrected') else 'success',
                   artifact=output if isinstance(output, str) and DIGEST.fullmatch(output) else None)


def record(db, config, key, *, loaded=(), bindings=None, facts=None, normalized=None,
           state='completed', origin='live', feedback=True, joint=None):
    """The native turn identifies one attempt even after repeated delivery."""
    from scripts import learning_timing_store as timing

    if not enabled(config) or not installed(db):
        timing.discard(db, key)
        return
    prefix, attempt = _keys(db, config, key)
    rows = dict(db.execute('SELECT role,seq FROM messages WHERE harness=? AND session=? AND turn=?', key))
    user, answer = rows.get('user'), rows.get('assistant')
    if not user and not answer:
        return
    if state == 'completed' and not (user and answer):
        state = 'unpaired'
    if db.execute('SELECT 1 FROM outcome_attempts WHERE id=?', (attempt,)).fetchone():
        db.execute('UPDATE outcome_attempts SET duplicates=duplicates+1 WHERE id=?', (attempt,))
        return
    meta = _metadata(facts)
    client = meta.get('client')
    if client not in CLIENTS[key[0]]:
        client = key[0]
    native = _id(meta.get('task_id'))
    task = _digest(*prefix, 'task', native) if native else attempt
    link = db.execute("""DELETE FROM outcome_links WHERE user_seq=? RETURNING target,verdict""",
                      (user,)).fetchone()
    if link and feedback and state == 'completed':
        target, kind = link
        _event(db, target, _digest('feedback', attempt), 'verdict', 'feedback', kind, review_seq=user)
        if kind in ('correction', 'failure'):
            prior = db.execute('SELECT task FROM outcome_attempts WHERE id=?', (target,)).fetchone()
            if prior:
                task = prior[0]
    db.execute('INSERT OR IGNORE INTO outcome_tasks VALUES(?,?,?,?,?,?)', (task, *prefix, native))
    number = db.execute('SELECT COALESCE(MAX(ordinal),0)+1 FROM outcome_attempts WHERE task=?', (task,)).fetchone()[0]
    events, _, skipped = normalized or ([], False, 0)
    calls = sum(real_call(event) for event in events) if normalized is not None else None
    start, end = (_integer(meta.get(k)) for k in ('started_at_ms', 'finished_at_ms'))
    if start is not None and end is not None and end < start:
        end = None
    usage = meta.get('usage') if isinstance(meta.get('usage'), dict) else {}
    versions, missing = _versions(config, loaded, facts, bindings or {})
    reason = ('missing_pair' if state == 'unpaired' else 'text_only' if origin in ('desktop_text', 'cli_text') else
              missing)
    db.execute("""INSERT INTO outcome_attempts
        (id,task,ordinal,user_seq,answer_seq,turn_id,client,origin,state,reason,started_at_ms,finished_at_ms,
         input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,tool_calls,skipped)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (attempt, task, number, user, answer, _id(key[2]), client, origin, state, reason,
                start, end, *(_integer(usage.get(k)) for k in USAGE), calls, skipped))
    timing.finish(db, attempt, client, user, state, meta, direct=origin == 'live')
    db.executemany('INSERT OR IGNORE INTO outcome_reads VALUES(?,?,?,?,?,?)',
                   ((attempt, *entry) for entry in versions))
    _event(db, attempt, _digest('terminal', attempt), 'terminal', origin, state)
    _actions(db, attempt, events)
    if state == 'completed' and origin == 'live':
        _verdicts(db, attempt, key, bindings or {})
        if joint:
            hashes = sorted(v for v in joint['artifacts'].values() if isinstance(v, str) and DIGEST.fullmatch(v))
            _event(db, attempt, _digest('joint', joint['origin']), 'verdict', joint['origin'], joint['status'],
                   artifact=hashes[0] if len(hashes) == 1 else _digest(hashes) if hashes else None)


def cancelled(db, key):
    """An acknowledged cancellation is final even after a process restart."""
    return installed(db) and db.execute("""
        SELECT 1 FROM outcome_attempts a JOIN messages m ON m.seq=a.user_seq
        WHERE m.harness=? AND m.session=? AND m.turn=? AND a.state='abandoned'
    """, key).fetchone() is not None


def _matches_answer(db, config, seq, preview, answer):
    from scripts.learning import retain_task_content
    from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

    if not preview or preview != answer[:LEGACY_EXCERPT_LIMIT]:
        return False
    # History also masks custom sshpass prompts. A standalone [prompt]
    # placeholder in an ordinary template is still meaningful text.
    if '[redacted]' in answer or re.search(r'-v*P \[prompt\]', answer):
        return False
    if len(preview) < LEGACY_EXCERPT_LIMIT:
        return True
    # A reply exactly at the preview limit could still be a prefix.
    if not retain_task_content(config['automation']) or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_answers'").fetchone():
        return False
    full = db.execute('SELECT excerpt FROM task_answers WHERE seq=? AND complete=1', (seq,)).fetchone()
    return full is not None and full[0] == answer


def duplicate(db, config, key, answer, loaded, bindings, facts, tools):
    if not enabled(config) or not installed(db):
        return
    _, attempt = _keys(db, config, key)
    db.execute('UPDATE outcome_attempts SET duplicates=duplicates+1 WHERE id=?', (attempt,))
    if key[0] != 'codex' or not (tools or loaded or reads(facts)):
        return
    # Recovery can beat Stop. A matching direct receipt may add actions and
    # reads to that exact text-only record, never replay a verdict or a wake.
    recovered = db.execute("""SELECT a.client,m.seq,m.excerpt
                              FROM outcome_attempts a JOIN messages m ON m.seq=a.answer_seq
                              WHERE a.id=? AND a.state='completed'
                              AND (a.client,a.origin) IN (('codex_desktop','desktop_text'),('codex_cli','cli_text'))
                              AND m.role='assistant' AND (m.harness,m.session,m.turn)=(?,?,?)""",
                           (attempt, *key)).fetchone()
    if not recovered:
        return
    from scripts.learning_observations import LEGACY_EXCERPT_LIMIT, normalize_events

    recorded, seq, preview = recovered
    client = _metadata(facts).get('client')
    if recorded == 'codex_cli' or len(answer) >= LEGACY_EXCERPT_LIMIT:
        if client != recorded:
            return
    elif client not in (None, 'codex', 'codex_desktop'):
        # Preserve older Desktop receipts for short answers only.
        return
    if not _matches_answer(db, config, seq, preview, answer):
        return

    versions, reason = _versions(config, loaded, facts, bindings)
    events, _, skipped = normalize_events('codex', tools)
    if not versions and not events:
        return
    db.executemany('INSERT OR IGNORE INTO outcome_reads VALUES(?,?,?,?,?,?)',
                   ((attempt, *entry) for entry in versions))
    _actions(db, attempt, events)
    calls = sum(real_call(event) for event in events) if isinstance(tools, list) else None
    origin = 'cli_enriched' if recorded == 'codex_cli' else 'desktop_enriched'
    db.execute("""UPDATE outcome_attempts SET origin=?,reason=?,tool_calls=?,skipped=?
                  WHERE id=?""", (origin, reason, calls, skipped, attempt))


def cursor(project, session):
    """Use a committed native user ID as the only OpenCode restart anchor."""
    from contextlib import closing
    import sqlite3
    from scripts.learning import config_for

    if not isinstance(session, str) or not session:
        return {'status': 'rejected', 'reason': 'missing_session'}
    config = config_for(project)
    if not config or 'sessions' not in config.get('sources', ()):
        return {'status': 'rejected', 'reason': 'capture_disabled'}
    path = config['state'] / 'journal.sqlite'
    result = {'status': 'ok', 'cursor': None, 'pending': None}
    if not path.exists():
        return result
    if path.resolve() != path or not path.is_file():
        return {'status': 'rejected', 'reason': 'invalid_journal'}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
            return result
        abandoned = ("EXISTS(SELECT 1 FROM outcome_attempts a WHERE a.user_seq=u.seq AND a.state='abandoned')"
                     if installed(db) else '0')
        pending = []
        for turn, answered, cancelled in db.execute(f"""
            SELECT u.turn,m.seq IS NOT NULL,{abandoned}
            FROM messages u LEFT JOIN messages m ON m.harness=u.harness AND m.session=u.session
                                               AND m.turn=u.turn AND m.role='assistant'
            WHERE u.harness='opencode' AND u.session=? AND u.role='user'
            ORDER BY u.seq DESC""", (session,)):
            if not answered and not cancelled:
                pending.append(turn)
            elif result['cursor'] is None:
                result['cursor'] = turn
                if cancelled:
                    result['cursor_abandoned'] = True
        if pending:
            result['pending'] = pending[0]
            if len(pending) > 1:
                result['pending_turns'] = pending[::-1]
    return result


def _instruction_count(db, authorized):
    """Use existing grounded citations while their source and exact read survive."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_lessons'").fetchone():
        return 0
    uses = set()
    for row in db.execute("""
        SELECT DISTINCT a.id, r.skill, r.version, json_extract(i.value,'$.instruction_sha256')
        FROM learning_lessons l, json_each(l.lesson, '$.inferred_instruction_use') i
        JOIN observations o ON o.id=json_extract(i.value,'$.source_id')
        JOIN messages m ON m.harness=o.harness AND m.session=o.session AND m.turn=o.turn AND m.role='assistant'
        JOIN outcome_attempts a ON a.answer_seq=m.seq AND a.origin='live'
        JOIN outcome_reads r ON r.attempt=a.id AND r.skill=json_extract(i.value,'$.skill')
                             AND r.version=json_extract(i.value,'$.version')
        WHERE json_extract(i.value,'$.basis')='model_inference' AND o.kind='task'
          AND o.id IN (SELECT value FROM json_each(l.source_rows))"""):
        if row[1] in authorized and isinstance(row[3], str) and DIGEST.fullmatch(row[3]):
            uses.add(tuple(row))
    return len(uses)

def status(db, config):
    """Recompute task-level coverage. Do not assign a joint outcome to each loaded version."""
    from scripts import learning_selection_signals

    if not enabled(config):
        return {'status': 'disabled', 'reason': 'capture_disabled' if 'sessions' not in config.get('sources', ())
                else 'tracking_disabled'}
    if not installed(db):
        return {'status': 'unavailable', 'reason': 'legacy_journal'}
    counts = dict(db.execute('SELECT state,COUNT(*) FROM outcome_attempts GROUP BY state'))
    results = {r['task']: r for r in db.execute('SELECT * FROM outcome_results')}
    versions = {}
    missing = {r[0] for r in db.execute("""SELECT DISTINCT task FROM outcome_attempts
                  WHERE state='completed' AND reason IN ('missing_snapshot','unbound_read')""")}
    # A pass for an earlier attempt with no skill read cannot measure a
    # version first seen on a later unverified attempt.
    linked = {r[0] for r in db.execute("""SELECT DISTINCT a.task FROM outcome_attempts a
                 JOIN outcome_events e ON e.attempt=a.id AND e.kind='verdict'
                 WHERE a.state='completed' AND EXISTS (
                    SELECT 1 FROM outcome_reads r WHERE r.attempt=a.id AND r.version IS NOT NULL)""")}
    authorized = set(config.get('skills', ())) - set(config.get('excluded_skills', ()))
    reads = {}
    for row in db.execute("""SELECT DISTINCT a.id,a.task,r.source_id,r.skill,r.version
                             FROM outcome_attempts a JOIN outcome_reads r ON a.id=r.attempt
                             WHERE a.state='completed'"""):
        # A task can span clients. Selection needs the exact attempt, while
        # outcome attribution still uses the union of reads across the task.
        receipt = row['source_id'], row['skill'], row['version']
        if not row['version'] or row['skill'] not in authorized:
            missing.add(row['task'])
            reads[row['id']] = None
        else:
            versions.setdefault(row['task'], set()).add(receipt)
            reads[row['id']] = None if row['id'] in reads else receipt
    totals = db.execute("""SELECT COALESCE(SUM(duplicates),0),COALESCE(SUM(skipped),0),
                                  COUNT(DISTINCT CASE WHEN state='completed' AND EXISTS(
                                      SELECT 1 FROM outcome_reads r WHERE r.attempt=a.id) THEN id END)
                           FROM outcome_attempts a""").fetchone()
    facts = db.execute("""SELECT COUNT(*) FILTER(WHERE kind='action' AND status IN ('error','timeout')),
                                 COUNT(*) FILTER(WHERE kind='action' AND retry_of IS NOT NULL),
                                 COUNT(*) FILTER(WHERE kind='verdict' AND origin='feedback' AND status='correction')
                          FROM outcome_events""").fetchone()
    reasons = dict(db.execute("""SELECT reason,COUNT(*) FROM outcome_attempts
                                 WHERE reason IS NOT NULL GROUP BY reason"""))
    if totals[1]:
        reasons['invalid_or_conflicting_event'] = totals[1]
    measured = {task for task, row in results.items() if row['revision']}
    # A version can be observed several times during a task. Expose one
    # application per exact source and version, and never apportion joint credit.
    breakdown = {}
    for task, entries in versions.items():
        for source, name, version in entries:
            bucket = breakdown.setdefault((source, name, version), Counter())
            bucket['applications'] += 1
            if len(entries) != 1 or task in missing or task not in linked:
                bucket['unknown'] += 1
            else:
                bucket['measured'] += 1
                bucket['first_pass'] += results[task]['first_pass'] == 1
    details = [{'name': name, 'version': version, 'source_id': source,
                **{k: row[k] for k in ('applications', 'measured', 'first_pass', 'unknown')}}
               for (source, name, version), row in sorted(breakdown.items())]
    measured_calls, calls = db.execute('SELECT COUNT(tool_calls), SUM(tool_calls) FROM outcome_attempts').fetchone()
    legacy = db.execute("""SELECT COUNT(*) FROM messages m JOIN messages u USING(harness,session,turn)
                            WHERE m.role='assistant' AND u.role='user'
                            AND NOT EXISTS(SELECT 1 FROM outcome_attempts a WHERE a.answer_seq=m.seq)""").fetchone()[0]
    return {
        'legacy_completed_turns': legacy, 'versions': details,
        'selection': learning_selection_signals.status(db, config, reads),
        'instructions': {'inferred': _instruction_count(db, authorized), 'confirmed': None},
        'status': 'ok', 'completed_turns': counts.get('completed', 0), 'abandoned_turns': counts.get('abandoned', 0),
        'attempts': sum(counts.values()), 'tasks': len(results), 'loaded_turns': totals[2],
        'applications': sum(map(len, versions.values())),
        'attributed_tasks': sum(len(v) == 1 and task in linked and task not in missing
                                for task, v in versions.items()),
        'ambiguous_tasks': sum(len(v) > 1 for v in versions.values()),
        'unknown_outcomes': len(results) - len(measured),
        'first_pass': sum(row['first_pass'] == 1 for row in results.values()),
        'current_results': dict(Counter(row['current_result'] for row in results.values())),
        'duplicate_deliveries': totals[0], 'delivery_errors': totals[1] + counts.get('unpaired', 0),
        'tool_calls': calls, 'attempts_with_tool_counts': measured_calls,
        'tool_errors': facts[0], 'tool_retries': facts[1],
        'late_corrections': facts[2], 'reasons': reasons,
    }
