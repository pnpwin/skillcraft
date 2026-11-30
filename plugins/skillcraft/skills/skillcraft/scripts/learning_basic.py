"""Authorize scheduled text-only publication from a confirmed reflected lesson."""
from scripts.learning import SECRET
from scripts.learning_reflection import basic_evidence
from scripts.utils import digest, parse_frontmatter, tree_hash


def review(config, db, rows, lesson, record, candidate):
    """Check the stored candidate and bind the result to the approved policy."""
    from scripts.learning_candidates import _mode_map
    from scripts.learning_observations import protected_session_cases
    from scripts.learning_worker import protected_success_cases, source_identity

    identity = {
        'policy_hash': config['fingerprint'], 'candidate_hash': record['candidate_hash'],
        'source_hash': record['source_hash'], 'lesson_id': lesson['lesson_id'],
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
    evidence_text = text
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
        from difflib import ndiff
        evidence_text = '\n'.join(line[2:] for line in ndiff(original.splitlines(), text.splitlines())
                                  if line.startswith('+ '))
    proof = basic_evidence(rows, lesson, evidence_text)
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
