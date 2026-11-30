"""Authorize scheduled text-only publication from a confirmed reflected lesson."""
import json
import re

from scripts.learning import SECRET
from scripts.learning_reflection import _DURABLE_RULE, _evidence, basic_evidence
from scripts.utils import digest, parse_frontmatter, tree_hash


_TEACHING_PREFIX = re.compile(r'^(?:how to do it|correction|remember|save this|'
                              r'делай так|исправление|поправка|запомни|сохрани)\s*:\s*', re.I)
_ACK_REPLY = re.compile(r'(?:^|\s+)(?:(?:reply|respond)(?:\s+with)?|ответь)\s+`?ack\b`?(?:\s+only)?[.!]?\s*', re.I)
_CHAT_REPLY = re.compile(
    r'(?:^|[.!?,;]\s*|\b(?:and|then|also|finally|и|затем|также|потом)\s+)'
    r'(?:please\s+|пожалуйста,?\s+)?(?:reply|respond|answer|ответь|ответьте)\s+|'
    r'\b(?:(?:this|the current)\s+(?:reply|response|chat|turn)|'
    r'(?:этом|текущем)\s+(?:ответе|чате|сообщении))\b', re.I)
_ADDITION = re.compile(
    r'^(?:always\s+)?(?:also|additionally)[, ]+(?:add|append|include|keep|preserve|retain)\b|'
    r'^(?:всегда\s+)?(?:также|дополнительно)[, ]+(?:добав\w*|включ\w*|сохран\w*|остав\w*)\b', re.I)
_REPLACEMENT = re.compile(
    r"\b(?:and|or|but|then|never|not|no|only|remove|omit|exclude|drop|replace|instead|overwrite|without|"
    r"rather than|in place of|in lieu of|stop|unless|don't|change|substitute|"
    r"и|или|но|затем|не|никогда|только|вместо|взамен|кроме|без|удал\w*|исключ\w*|замен\w*|отмен\w*)\b"
    r"|[.!?]\s+\S|[,;\u2014]", re.I)


def owner_bound_text(rows, lesson, name, *, original=None, version=None):
    """Render only a verbatim owner instruction. Model suggestions remain private."""
    source_ids = set(lesson['source_ids'])
    evidence = {row['id']: _evidence(row) for row in rows}
    cited = [item for row_id, item in evidence.items() if row_id in source_ids]
    if not cited or any(e is None or e['kind'] != 'user_rule' for e in cited):
        raise ValueError('Publication without A/B requires a verbatim owner instruction')
    cited_feedback = {item['feedback'] for item in cited}
    if any(item and item['kind'] == 'user_rule' and item['feedback'] not in cited_feedback
           for item in evidence.values()):
        raise ValueError('Uncited owner corrections in the same lesson require review before publication')
    rule = None
    for e in cited:
        feedback = _TEACHING_PREFIX.sub('', e['feedback']).strip()
        # A standalone ACK request belongs to this chat. Keep all other
        # sentences together so later conditions cannot disappear.
        close = _ACK_REPLY.search(feedback)
        if close and (close.end() != len(feedback) or not close.start() or feedback[close.start() - 1] not in '.!?'):
            raise ValueError('The durable instruction cannot be separated from this chat reply')
        instruction = feedback[:close.start()].rstrip() if close else feedback
        if _CHAT_REPLY.search(instruction):
            raise ValueError('The owner instruction includes an ambiguous request about this chat reply')
        if (not _DURABLE_RULE.search(instruction) or len(e['feedback']) >= 700
                or len(instruction) > 360 or any(ord(char) < 32 for char in instruction)):
            raise ValueError('Publication without A/B requires a complete, clear owner instruction')
        if original is not None:
            exact_source = e['skill'] == name and e['version'] == version
            addition = _ADDITION.match(instruction)
            if not exact_source or not addition or _REPLACEMENT.search(instruction[addition.end():]):
                raise ValueError('Publication without A/B requires an additive rule bound to this exact skill version')
        if rule is not None and rule != instruction:
            raise ValueError('Conflicting owner instructions require review')
        rule = instruction
    proof = basic_evidence(rows, lesson, rule)
    proof['instruction'] = rule
    if original is not None:
        if rule in original:
            raise ValueError('The exact owner instruction is already present')
        separator = '\n' if original.endswith('\n') else '\n\n'
        return original + separator + rule + '\n', proof
    description = json.dumps(rule, ensure_ascii=False)
    return (f'---\nname: {name}\ndescription: {description}\n---\n\n'
            f'# {name.replace("-", " ").capitalize()}\n\n{rule}\n'), proof


def review(config, db, rows, lesson, record, candidate):
    """Check the stored candidate and bind the result to the approved policy."""
    from scripts.learning_candidates import _mode_map
    from scripts.learning_observations import protected_session_cases
    from scripts.learning_reflection import _candidate_already_written
    from scripts.learning_worker import protected_success_cases, source_identity

    identity = {
        'policy_hash': config['fingerprint'], 'candidate_hash': record['candidate_hash'],
        'source_hash': record['source_hash'], 'lesson_id': lesson['lesson_id'],
        'binding': 'verbatim_owner_instruction_v2',
    }
    previous = record.get('basic_checks') or {}
    # A saved receipt can complete a write that already took place. An unwritten
    # candidate must pass the current rules, including after a package update.
    if record['status'] == 'applying' and _candidate_already_written(config, record):
        if previous.get('status') != 'passed' or any(previous.get(key) != value for key, value in identity.items()):
            raise ValueError('Interrupted publication has no matching basic review')
        return previous
    if record['status'] == 'verification_failed':
        raise ValueError('The candidate has a failed evaluation that must be resolved before publication')

    text = (candidate / 'SKILL.md').read_text(encoding='utf-8')
    modes = record['candidate_modes_map']
    if modes['SKILL.md'] & 0o111 or SECRET.search(text) or '[redacted]' in text:
        raise ValueError('Automatic publication requires a plain text skill without sensitive values')
    original = None
    if record['kind'] == 'new':
        if set(modes) != {'.', 'SKILL.md'}:
            raise ValueError('New reflected skills may contain only SKILL.md')
    else:
        name, version = record['name'], record['source_hash']
        settings = config['skills'].get(name)
        if not settings:
            raise ValueError('The skill is no longer enrolled in this scope')
        source, linked = source_identity(config, settings)
        if linked or str(source) != record['source_path'] or tree_hash(source) != version:
            raise ValueError('The selected skill or its source hash changed')
        original = (source / 'SKILL.md').read_text(encoding='utf-8')
        if modes != _mode_map(source) or parse_frontmatter(original)[0] != parse_frontmatter(text)[0]:
            raise ValueError('A basic review cannot change skill metadata or file modes')
        for relative in modes:
            if relative in {'.', 'SKILL.md'} or (source / relative).is_dir():
                continue
            if digest(source / relative) != digest(candidate / relative):
                raise ValueError('A reflected revision may change only SKILL.md')
        if protected_success_cases(db, name, version) or protected_session_cases(db, name, version):
            raise ValueError('Protected behavior checks require an A/B run before this revision can publish')
    expected, proof = owner_bound_text(rows, lesson, record['name'], original=original, version=record['source_hash'])
    if text != expected:
        raise ValueError('The snapshot is not the deterministic rendering of the owner instruction')
    return {**identity, 'status': 'passed', 'ab': 'skipped', 'evidence': proof}


def publish(config, db, rows, lesson, record, *, promotion_guard=None):
    from scripts.learning_batch import publish_creation
    from scripts.learning_reflection import ReviewConflict, collision_roots
    from scripts.runtime import require_model_consent

    policy = config['automation']
    action = 'create' if record['kind'] == 'new' else 'improve'
    result = {'status': 'awaiting_checks', 'ab': 'skipped'}
    if record['status'] == 'applied_checked':
        result['status'] = 'applied_checked'
    elif not policy.get('auto_apply') or not policy.get(action):
        result['reason'] = 'Automatic publication is disabled for this candidate'
    else:
        settings = config['skills'].get(record['name'], {})
        harnesses = settings.get('harnesses') or policy['harnesses']
        try:
            require_model_consent()
            record = publish_creation(
                config, record, harnesses, collision_roots(config),
                basic_review=lambda current, snapshot: review(config, db, rows, lesson, current, snapshot),
                promotion_guard=promotion_guard,
            )
            result['status'] = record['status']
        except ReviewConflict as error:
            from scripts.learning import sanitize

            result.update(status='awaiting_review', reason=sanitize(str(error))[:350])
        except (OSError, ValueError, RuntimeError) as error:
            from scripts.learning import sanitize

            result.update(status='needs_review', reason=sanitize(str(error))[:350])
    if result['status'] == 'applied_checked':
        result['candidate'] = record
    return result
