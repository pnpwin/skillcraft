"""Local hypotheses about selection, separate from effectiveness and publication."""

from collections import Counter, defaultdict
from hashlib import sha256
import os
from pathlib import Path
import re

from scripts.learning_journal import DIGEST, _digest, _metadata
from scripts.learning_outcomes import _mapping


def capture(summary, facts, config, harness):
    """Keep local catalog evidence out of the model-facing turn facts."""
    if not summary.get('available') or not isinstance(facts, dict):
        return
    if harness == 'codex':
        summary['selection_profile'] = _digest(harness, str(os.environ.get('CODEX_HOME') or Path.home() / '.codex'))
    elif harness == 'opencode':
        home = os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share'
        summary['selection_profile'] = _digest(harness, str(home))
    available = [name for name in facts['available'][:128] if isinstance(name, str)]
    if (facts.get('explicit_selection') is True or facts.get('selection_uncertain') is True
            or _metadata(facts).get('exclude_candidates')
            or len(available) != len(set(available))):
        summary['selection_uncertain'] = True
    listed = facts.get('description_visibility')
    if harness != 'codex' or not isinstance(listed, list):
        return
    # Compare exact paths from the existing inventory. Never open a transcript path.
    allowed = {str(Path(config['root']) / settings['source'] / 'SKILL.md'): name
               for name in summary['available'] if name not in config.get('excluded_skills', ())
               and (settings := config['skills'].get(name, {})).get('source') and 'linked_target' not in settings}
    states = defaultdict(list)
    for entry in listed[:128]:
        if not isinstance(entry, dict) or not isinstance(entry.get('path'), str):
            continue
        name = allowed.get(entry['path'])
        state, version = entry.get('state'), entry.get('snapshot_hash')
        if name and state in ('shown', 'hidden') and isinstance(version, str) and DIGEST.fullmatch(version):
            states[name].append([state, version])
    if states:
        summary['descriptions'] = {name: items[0] for name, items in states.items() if len(items) == 1}


def _verdicts(db):
    """Only direct links can establish which attempt was corrected or confirmed."""
    confirmed, corrections, rejected, feedback = {}, {}, set(), set()
    for row in db.execute("""
        SELECT e.attempt,e.origin,e.status,e.review_seq,r.answer_seq,a.answer_seq AS answered,o.details
        FROM outcome_events e JOIN outcome_attempts a ON a.id=e.attempt
        LEFT JOIN outcome_attempts r ON r.user_seq=e.review_seq AND r.state='completed'
             AND r.origin='live' AND r.client=a.client
        LEFT JOIN messages m ON m.seq=r.answer_seq
        LEFT JOIN observations o ON o.harness=m.harness AND o.session=m.session AND o.turn=m.turn
             AND o.kind='turn_facts'
        WHERE a.origin='live' AND e.kind='verdict' ORDER BY e.seq"""):
        attempt = row['attempt']
        if row['origin'] == 'feedback':
            feedback.add(row['review_seq'])
            if row['status'] in ('failure', 'correction'):
                rejected.add(attempt)
                corrections[attempt] = row['review_seq']
            elif row['status'] == 'success' and row['answer_seq']:
                # Empty identifies legacy feedback. Only a native task check
                # can stand on its own without a feedback profile.
                profile = _mapping(row['details']).get('selection_profile') or ''
                confirmed.setdefault(attempt, (row['answer_seq'], profile))
        elif row['origin'] in ('artifact', 'task_check') and row['status'] == 'success':
            confirmed.setdefault(attempt, (row['answered'], None))
        elif row['status'] != 'success':
            rejected.add(attempt)
    return {k: v for k, v in confirmed.items() if k not in rejected}, corrections, feedback


def _description(facts, skill):
    item = facts.get('descriptions')
    pair = item.get(skill) if isinstance(item, dict) else None
    if (isinstance(pair, list) and len(pair) == 2 and pair[0] in ('shown', 'hidden')
            and isinstance(pair[1], str) and DIGEST.fullmatch(pair[1])):
        return pair
    return 'unknown', None


def status(db, config, versions, missing, results):
    """Count leads, never label the cause of a correction or assume an implicit invocation."""
    from scripts.learning_automation import capture_tasks
    from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

    confirmed, corrections, feedback = _verdicts(db)
    retain = capture_tasks(config.get('automation'))
    counts, coverage = Counter(), Counter()
    prior, waiting = {}, {}
    observations = 0

    def signal(client, facts, receipt, basis):
        _, name, version = receipt
        if name not in facts['available']:
            return
        visibility, seen = _description(facts, name)
        if seen and seen != version:
            return
        counts[client, name, version, visibility, basis] += 1

    for row in db.execute("""
        SELECT a.id,a.task,a.client,a.ordinal,a.user_seq,a.skipped,u.excerpt,p.excerpt AS full_prompt,m.bindings,o.details,
               t.scope_id,t.profile_id,t.session_id,
               EXISTS (SELECT 1 FROM outcome_reads r WHERE r.attempt=a.id) AS has_read
        FROM outcome_attempts a JOIN outcome_tasks t ON t.id=a.task
        JOIN messages u ON u.seq=a.user_seq JOIN messages m ON m.seq=a.answer_seq
        LEFT JOIN task_prompts p ON p.seq=u.seq AND p.pending_since IS NULL AND ?
        JOIN observations o ON o.harness=m.harness AND o.session=m.session AND o.turn=m.turn
             AND o.kind='turn_facts'
        WHERE a.origin='live' AND a.state='completed' ORDER BY a.user_seq""", (retain,)):
        task, attempt, client = row['task'], row['id'], row['client']
        facts = _mapping(row['details'])
        available = facts.get('available')
        if not isinstance(available, list) or not available or facts.get('history_import') or facts.get('hermes_profile'):
            continue
        observations += 1
        for name in available:
            if isinstance(name, str) and name in config['skills'] and name not in config.get('excluded_skills', ()):
                coverage[_description(facts, name)[0]] += 1
        reads = versions.get(task, set())
        if (row['skipped'] or task not in results or task in missing or len(reads) > 1 or facts.get('selection_uncertain')
                or facts.get('reused_after_patch')):
            continue
        prompt = row['excerpt']
        if prompt and len(prompt) >= LEGACY_EXCERPT_LIMIT:
            complete = row['full_prompt']
            if not complete or not complete.startswith(prompt):
                continue
            prompt = complete
        if not prompt or '[redacted]' in prompt or 'skill.md' in prompt.casefold():
            continue
        references = re.findall(r'(?<![\w-])[$@/]([a-z0-9-]+)', prompt.casefold())
        if any(name in available for name in references):
            continue
        bindings = _mapping(row['bindings'])
        if bool(row['has_read']) != bool(bindings):
            continue
        if facts.get('native_loaded') and set(facts['native_loaded']) != set(bindings):
            continue
        receipt = next(iter(reads), None)
        if receipt:
            source, name, version = receipt
            settings = config['skills'].get(name, {})
            if ('linked_target' in settings or not settings.get('source') or not DIGEST.fullmatch(version)
                    or source != _digest(str(Path(config['root']) / settings['source']))):
                continue
        if bindings and (not receipt or bindings != {name: version}):
            continue
        profile = facts.get('selection_profile')
        scope = client, row['scope_id'], row['profile_id'], profile or row['session_id']
        accepted, reviewer = confirmed.get(attempt, (None, None))
        if reviewer is not None and reviewer != (profile or ''):
            accepted = None
        # A joined task's read set alone cannot say which attempt used the skill.
        if results[task]['attempts'] > 1:
            if attempt in corrections:
                waiting[task] = scope, corrections[attempt], facts, bool(bindings)
            elif accepted and task in waiting and results[task]['current_result'] == 'success':
                original, link, first, loaded = waiting.pop(task)
                if original == scope and link == row['user_seq'] and loaded != bool(bindings):
                    signal(client, first, receipt, 'correction_dropped_read' if loaded else 'correction_added_read')
            continue
        if row['ordinal'] != 1 or row['user_seq'] in feedback:
            continue
        # Compare complete literals only. Never merge tasks, normalize punctuation
        # away or let a later confirmation establish an earlier opportunity.
        key = scope, sha256(prompt.encode()).digest()
        if bindings and accepted:
            if key not in prior:
                prior[key] = receipt, accepted
            elif prior[key][0] != receipt:
                prior[key] = None, None
        elif not receipt and not accepted and key in prior:
            anchor, accepted = prior[key]
            if anchor and accepted < row['user_seq']:
                signal(client, facts, anchor, 'repeat_without_read')

    signals = [dict(client=client, skill=skill, version=version, visibility=visibility, basis=basis, count=n)
               for (client, skill, version, visibility, basis), n in sorted(counts.items())]
    return {
        'observed_turns': observations,
        'descriptions': {k: coverage[k] for k in ('shown', 'hidden', 'unknown')},
        'possible_misses': sum(s['count'] for s in signals if s['visibility'] != 'hidden'
                               and s['basis'] != 'correction_dropped_read'),
        'possible_false_triggers': sum(s['count'] for s in signals if s['visibility'] != 'hidden'
                                       and s['basis'] == 'correction_dropped_read'),
        'visibility_gaps': sum(s['count'] for s in signals if s['visibility'] == 'hidden'),
        'signals': signals,
    }
