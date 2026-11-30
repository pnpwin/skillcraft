"""Authorize scheduled text-only publication from a confirmed reflected lesson."""
import json
import re

from scripts.learning import SECRET
from scripts.learning_reflection import _DURABLE_RULE, _evidence, basic_evidence
from scripts.utils import digest, parse_frontmatter, tree_hash

_TEACHING_PREFIX = re.compile(r'^(?:how to do it|correction|remember|save this|'
                              r'делай так|исправление|поправка|запомни|сохрани)\s*:\s*', re.I)
_ACK_REPLY = re.compile(r'(?:^|\s+)(?:(?:reply|respond)(?:\s+with)?|ответь)\s+`?ack\b`?(?:\s+only)?[.!]?\s*', re.I)
_ADDITION = re.compile(r'\b(?:also|add|include|keep|preserve|retain|additionally)\b|'
                       r'\b(?:также|добав\w*|включ\w*|сохран\w*|остав\w*)\b', re.I)


def owner_bound_text(rows, lesson, name, *, original=None, version=None):
    """Render only a verbatim owner instruction. Model suggestions remain private."""
    source_ids = set(lesson['source_ids'])
    cited = [_evidence(row) for row in rows if row['id'] in source_ids]
    if not cited or any(e is None or e['kind'] != 'user_rule' for e in cited):
        raise ValueError('Publication without A/B requires a verbatim owner instruction')
    rule = None
    for e in cited:
        feedback = _TEACHING_PREFIX.sub('', e['feedback']).strip()
        # A standalone ACK request belongs to this chat. Keep all other
        # sentences together so later conditions cannot disappear.
        close = _ACK_REPLY.search(feedback)
        if close and (close.end() != len(feedback) or not close.start() or feedback[close.start() - 1] not in '.!?'):
            raise ValueError('The durable instruction cannot be separated from this chat reply')
        instruction = feedback[:close.start()].rstrip() if close else feedback
        if (not _DURABLE_RULE.search(instruction) or len(e['feedback']) >= 700
                or len(instruction) > 360 or any(ord(char) < 32 for char in instruction)):
            raise ValueError('Publication without A/B requires a complete, clear owner instruction')
        if original is not None and (e['skill'] != name or e['version'] != version or not _ADDITION.search(instruction)):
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
    from scripts.learning_worker import protected_success_cases, source_identity

    identity = {
        'policy_hash': config['fingerprint'], 'candidate_hash': record['candidate_hash'],
        'source_hash': record['source_hash'], 'lesson_id': lesson['lesson_id'],
        'binding': 'verbatim_owner_instruction_v2',
    }
    previous = record.get('basic_checks') or {}
    if record['status'] == 'applying':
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


def publish(config, db, rows, lesson, record):
    from scripts.learning_batch import publish_creation
    from scripts.learning_reflection import collision_roots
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
            )
            result['status'] = record['status']
        except (OSError, ValueError, RuntimeError) as error:
            from scripts.learning import sanitize

            result.update(status='needs_review', reason=sanitize(str(error))[:350])
    if result['status'] == 'applied_checked':
        result['candidate'] = record
    return result
