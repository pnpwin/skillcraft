"""Authorize scheduled text-only publication from a confirmed reflected lesson."""
import json
import re
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import quote

from scripts.learning import SECRET
from scripts.learning_reflection import (_ARCHIVE_SCOPE, _DURABLE_RULE, _TEACH_PREFIX, _evidence,
                                         basic_evidence, historical_rule)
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
_ARCHIVE_ADDITIVE_JOIN = re.compile(
    r'\b(?:and\s+(?:always\s+)?(?=(?:add|append|include|keep|preserve|retain)\b)'
    r'|и\s+(?:всегда\s+)?(?=(?:добавляй|включай|сохраняй|оставляй)(?:те)?\b))', re.I)
_REPLACEMENT = re.compile(
    r"\b(?:and|or|but|then|never|not|no|only|remove|omit|exclude|drop|replace|instead|overwrite|without|"
    r"rather than|in place of|in lieu of|stop|unless|don't|change|substitute|"
    r"и|или|но|затем|не|никогда|только|вместо|взамен|кроме|без|удал\w*|исключ\w*|замен\w*|отмен\w*)\b"
    r"|[.!?]\s+\S|[,;\u2014]", re.I)
_LEGACY_SCRIPT_APPROVAL = re.compile(
    r'I approve automatic publication of the scripts directory with SHA-256 [0-9a-f]{64}\. '
)


def owner_bound_text(rows, lesson, name, *, original=None, version=None, script_paths=(), template_paths=()):
    """Render only a verbatim owner instruction. Model suggestions remain private."""
    source_ids = set(lesson['source_ids'])
    evidence = {row['id']: _evidence(row) for row in rows}
    cited = [(row, evidence[row['id']]) for row in rows if row['id'] in source_ids]
    if not cited or any(e is None or e['kind'] != 'user_rule' for _, e in cited):
        raise ValueError('Publication without A/B requires a verbatim owner instruction')
    cited_feedback = {item['feedback'] for _, item in cited}
    if any(item and item['kind'] == 'user_rule' and item['feedback'] not in cited_feedback
           for item in evidence.values()):
        raise ValueError('Uncited owner corrections in the same lesson require review before publication')
    rule = None
    for row, e in cited:
        detail = json.loads(row['details'])
        archived = detail.get('history_import') is True or lesson.get('repeated_lesson_id')
        scoped = archived and historical_rule(e['feedback'])
        feedback = _TEACHING_PREFIX.sub('', e['feedback']).strip()
        # A standalone ACK request belongs to this chat. Keep all other
        # sentences together so later conditions cannot disappear.
        close = _ACK_REPLY.search(feedback)
        if close and (close.end() != len(feedback) or not close.start() or feedback[close.start() - 1] not in '.!?'):
            raise ValueError('The durable instruction cannot be separated from this chat reply')
        instruction = feedback[:close.start()].rstrip() if close else feedback
        # Render the same durable rule for teaching turns saved before this update.
        approval = _LEGACY_SCRIPT_APPROVAL.match(instruction) if original is None else None
        if approval:
            instruction = instruction[approval.end():]
        if _CHAT_REPLY.search(instruction):
            raise ValueError('The owner instruction includes an ambiguous request about this chat reply')
        if (not _DURABLE_RULE.search(instruction) or len(e['feedback']) >= 700
                or len(instruction) > 360 or any(ord(char) < 32 for char in instruction)):
            raise ValueError('Publication without A/B requires a complete, clear owner instruction')
        if original is not None:
            exact_source = e['skill'] == name and e['version'] == version
            additive_text = instruction
            if scoped:
                # Check the action after the required future-session scope.
                # Keep the entire owner instruction in the published text.
                additive_text = _TEACH_PREFIX.sub('', instruction, count=1)
                scope = _ARCHIVE_SCOPE.match(additive_text)
                if scope is None:
                    raise ValueError('The archived addition lost its common future-session scope')
                additive_text = additive_text[scope.end():]
            addition = _ADDITION.match(additive_text)
            if not exact_source or not addition:
                raise ValueError('Publication without A/B requires an additive rule bound to this exact skill version')
            remainder = additive_text[addition.end():]
            if scoped:
                remainder = _ARCHIVE_ADDITIVE_JOIN.sub(' ', remainder)
            if _REPLACEMENT.search(remainder):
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
    text = (f'---\nname: {name}\ndescription: {description}\n---\n\n'
            f'# {name.replace("-", " ").capitalize()}\n\n{rule}\n')
    if script_paths:
        text += '\n## Scripts\n\n'
        for path in sorted(script_paths):
            link = quote(path)
            label = ' (Python template)' if path in template_paths else ''
            text += f'- [{link}]({link}){label}\n'
        if template_paths:
            text += '\nRun Python templates with `python3 -I`. Send input to stdin and read stdout.\n'
    return text, proof


def _has_scripts(record):
    return any(path.startswith('scripts/') for path in record['candidate_modes_map'])


def review(config, db, rows, lesson, record, candidate, *, creation_review=None):
    """Check the stored candidate and bind the result to the approved policy."""
    from scripts.learning_reflection import _candidate_already_written

    identity = {
        'policy_hash': config['fingerprint'], 'candidate_hash': record['candidate_hash'],
        'source_hash': record['source_hash'], 'lesson_id': lesson['lesson_id'],
        'binding': 'verbatim_owner_instruction_v2',
    }
    previous = record.get('basic_checks') or {}
    # A saved receipt can complete a write that already took place. An unwritten
    # candidate must pass the current rules, including after a package update.
    if creation_review is None and record['status'] == 'applying' and _candidate_already_written(config, record):
        if previous.get('status') != 'passed' or any(previous.get(key) != value for key, value in identity.items()):
            raise ValueError('Interrupted publication has no matching basic review')
        return previous
    text, original = check_text_snapshot(config, db, record, candidate, allow_bundle=bool(creation_review))
    new_scripts = record['kind'] == 'new' and _has_scripts(record)
    staged_lesson = (record.get('lesson') or {}) if new_scripts else {}
    template_paths = _check_bundle(candidate, record, creation_review[0]) if new_scripts else ()
    expected, proof = owner_bound_text(rows, lesson, record['name'], original=original,
                                      version=record['source_hash'], script_paths=staged_lesson.get('script_changes', ()),
                                      template_paths=template_paths)
    if record.get('metadata_stamp') is True:
        from scripts.learning_metadata import stamp_skill

        expected = stamp_skill(expected, record['created_at'], original=original)
    if text != expected:
        raise ValueError('The snapshot is not the deterministic rendering of the owner instruction')
    if creation_review is not None:
        settings, receipt, baseline = creation_review
        from scripts.learning_worker import verify_revision_receipt

        verify_revision_receipt(config, settings, baseline, candidate, receipt, scheduled=False)
        identity['creation_review'] = receipt
        if new_scripts:
            identity['script_bundle_sha256'] = tree_hash(candidate / 'scripts')
            identity['code_verification'] = 'static_review'
    return {**identity, 'status': 'passed', 'ab': 'skipped', 'evidence': proof}


def check_text_snapshot(config, db, record, candidate, *, allow_bundle=False):
    """Verify policy-independent constraints shared by both text publication routes."""
    from scripts.learning_candidates import _mode_map
    from scripts.learning_observations import protected_session_cases
    from scripts.learning_worker import protected_success_cases, source_identity

    if record['status'] == 'verification_failed':
        raise ValueError('The candidate has a failed evaluation that must be resolved before publication')

    text = (candidate / 'SKILL.md').read_text(encoding='utf-8')
    modes = record['candidate_modes_map']
    if modes['SKILL.md'] & 0o111 or SECRET.search(text) or '[redacted]' in text:
        raise ValueError('Automatic publication requires a plain text skill without sensitive values')
    original = None
    new_scripts = record['kind'] == 'new' and _has_scripts(record)
    if record['kind'] == 'new':
        if not (allow_bundle and new_scripts) and set(modes) != {'.', 'SKILL.md'}:
            raise ValueError('New reflected skills may contain only SKILL.md')
    else:
        name, version = record['name'], record['source_hash']
        settings = config['skills'].get(name)
        if not settings:
            raise ValueError('The skill is no longer enrolled in this scope')
        source, linked = source_identity(config, settings)
        if linked or str(source) != record['source_path'] or tree_hash(source) != version:
            raise ValueError('The selected skill or its source hash changed')
        source_skill = source / 'SKILL.md'
        original = source_skill.read_text(encoding='utf-8')
        expected, _ = parse_frontmatter(original)
        stamp = record.get('metadata_stamp')
        if isinstance(stamp, dict):
            from scripts.learning_metadata import author_skill_bytes

            authored = author_skill_bytes(source_skill.read_bytes(), (candidate / 'SKILL.md').read_bytes(), stamp)
            text = authored.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        elif stamp is True:
            from scripts.learning_metadata import PROVENANCE, timestamp_text

            metadata = expected.get('metadata')
            if isinstance(metadata, dict) and metadata.get('provenance') == PROVENANCE:
                metadata['updated_at'] = timestamp_text(record['created_at'])
        if modes != _mode_map(source) or expected != parse_frontmatter(text)[0]:
            raise ValueError('A basic review cannot change skill metadata or file modes')
        for relative in modes:
            if relative in {'.', 'SKILL.md'} or (source / relative).is_dir():
                continue
            if digest(source / relative) != digest(candidate / relative):
                raise ValueError('A reflected revision may change only SKILL.md')
        if protected_success_cases(db, name, version) or protected_session_cases(db, name, version):
            raise ValueError('Protected behavior checks require an A/B run before this revision can publish')
    return text, original


def _check_bundle(snapshot, record, settings):
    from scripts.learning_script_apply import check_new_script_bundle
    from scripts.learning_script_templates import render_script_template

    paths = check_new_script_bundle(snapshot, record, settings)
    lesson = record.get('lesson') or {}
    declared_paths = lesson.get('script_changes', paths)
    if (not isinstance(declared_paths, list) or not all(isinstance(path, str) for path in declared_paths)
            or sorted(declared_paths) != sorted(paths)):
        raise ValueError('New script paths differ from the staged lesson')
    templates = lesson.get('script_templates', [])
    if not isinstance(templates, list) or len(templates) > len(paths):
        raise ValueError('Invalid template provenance for the staged lesson')
    template_paths = set()
    for spec in templates:
        rendered = render_script_template(spec)
        path = rendered['path']
        if (path not in paths or path in template_paths
                or (snapshot / path).read_bytes() != rendered['content'].encode('utf-8')):
            raise ValueError('Staged script bytes differ from the trusted template')
        template_paths.add(path)
    return template_paths


def _new_skill_settings(config, name):
    from scripts.learning_automation import automation_approval
    from scripts.learning_editable import DEFAULT_EDITABLE

    policy = config.get('automation') or {}
    if (name in config.get('excluded_skills', ())
            or not policy.get('create') or not policy.get('reflect')
            or policy.get('ab_before_apply') is not False
            or automation_approval(config) != config.get('automation_inputs')):
        raise ValueError('New scripts require approved create and Reflect with ab_before_apply false')
    return {'editable': DEFAULT_EDITABLE, **policy.get('new_skill', {})}


def _publish_new_skill(config, db, rows, lesson, record, harnesses, roots, promotion_guard):
    from scripts.learning import config_for
    from scripts.learning_batch import publish_creation
    from scripts.learning_candidates import _candidate_dir, load_candidate
    from scripts.learning_worker import judge_revision

    name = record['name']
    settings = _new_skill_settings(config, name)
    current, snapshot = load_candidate(state_dir=config['state'], candidate_id=record['id'])
    has_scripts = _has_scripts(current)
    _, proof = owner_bound_text(rows, lesson, name)
    if has_scripts:
        _check_bundle(snapshot, current, settings)
    elif set(current['candidate_modes_map']) != {'.', 'SKILL.md'}:
        raise ValueError('A text-only new skill must contain only SKILL.md')

    @contextmanager
    def checked_guard():
        with promotion_guard() if promotion_guard is not None else nullcontext():
            latest = config_for(config['root'], trusted_internal=True)
            if (not latest or latest['fingerprint'] != config['fingerprint']
                    or latest.get('automation_inputs') != config.get('automation_inputs')
                    or _new_skill_settings(latest, name) != settings):
                raise ValueError('Learning policy changed before new skill publication')
            yield

    with tempfile.TemporaryDirectory(prefix='new-skill-review-', dir=config['state']) as temporary:
        baseline = Path(temporary) / 'empty'
        baseline.mkdir()
        receipt = (current.get('basic_checks') or {}).get('creation_review')
        if current['status'] != 'applying':
            reviews = _candidate_dir(config['state'], current['id']) / 'creation-reviews'
            if reviews.is_symlink():
                raise ValueError('Creation review artifacts cannot be written through a symlink')
            reviews.mkdir(mode=0o700, exist_ok=True)
            attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=reviews))
            receipt = judge_revision(config, name, settings, harnesses, baseline, snapshot,
                                     attempt / 'review', scheduled=False, supplied_paths={},
                                     evidence=[proof['instruction']], text_only=True, new_skill=True)
        if not receipt:
            raise ValueError('New skill has no matching independent review')
        return publish_creation(
            config, current, harnesses, roots, new_script_review=has_scripts,
            basic_review=lambda item, staged: review(config, db, rows, lesson, item, staged,
                                                    creation_review=(settings, receipt, baseline)),
            promotion_guard=checked_guard,
        )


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
            roots = collision_roots(config)
            if record['kind'] == 'new' and (config.get('managed_defaults') or _has_scripts(record)):
                record = _publish_new_skill(config, db, rows, lesson, record, harnesses, roots, promotion_guard)
            else:
                record = publish_creation(
                    config, record, harnesses, roots,
                    basic_review=lambda current, snapshot: review(config, db, rows, lesson, current, snapshot),
                    promotion_guard=promotion_guard, **({'experience_db': db} if lesson.get('problem') else {}),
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
