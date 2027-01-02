"""Review and publish enrolled script revisions without executing the candidate."""

from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit
import re

from scripts.learning_metadata import author_skill_bytes
from scripts.learning_promotion import _changed_files, tree_modes, write_recovery_record
from scripts.utils import digest, tree_hash


def _static_checks(source, snapshot, record, settings):
    from scripts.learning_candidates import _mode_map
    from scripts.learning_worker import SCHEDULED_DRAFT_EDITABLE, editable_path

    patterns = settings.get('editable')
    if not isinstance(patterns, list) or not patterns or not all(isinstance(item, str) and item for item in patterns):
        raise ValueError('Automatic script publication needs explicitly approved editable paths')
    if ((tree_hash(source) if source is not None else None) != record['source_hash']
            or tree_hash(snapshot) != record['candidate_hash']):
        raise ValueError('Static review snapshots differ from the staged revision')
    changes = _changed_files(source, snapshot)
    modes = record['candidate_modes_map']
    if source is not None and any(modes.get(relative) != mode for relative, mode in _mode_map(source).items()):
        raise ValueError('Automatic script publication cannot remove files or change existing permissions')
    proof = record.get('metadata_stamp')
    authored_skill = None
    if proof is not None and not isinstance(proof, bool):
        skill_path = snapshot / 'SKILL.md'
        if source is None or not (source / 'SKILL.md').is_file() or not skill_path.is_file():
            raise ValueError('A revision metadata stamp requires source and candidate SKILL.md files')
        mode = modes['SKILL.md']
        if stat.S_IMODE(skill_path.stat().st_mode) not in {mode, mode & ~0o222}:
            raise ValueError('Static publication cannot change SKILL.md permissions')
        before_skill = (source / 'SKILL.md').read_bytes()
        authored_skill = author_skill_bytes(before_skill, skill_path.read_bytes(), proof)
        if authored_skill == before_skill and 'SKILL.md' in changes:
            changes.remove('SKILL.md')
    script_changes = [path for path in changes if path.startswith('scripts/')]
    reference_changes = [path for path in changes if path.startswith('references/')]
    other_changes = [path for path in changes if path not in script_changes and path not in reference_changes
                     and path != 'SKILL.md']
    if not script_changes and not reference_changes:
        raise ValueError('Static publication requires a changed script or reference')
    if other_changes:
        raise ValueError('Static publication cannot change unsupported paths')
    for relative in changes:
        path = editable_path(snapshot, relative, patterns, limits=SCHEDULED_DRAFT_EDITABLE)
        if not path.is_file() or path.is_symlink() or modes[relative] & 0o7000:
            raise ValueError(f'Unsupported entry for automatic script publication: {relative}')
        if relative == 'SKILL.md' and authored_skill is not None:
            raw = authored_skill
        else:
            with path.open('rb') as stream:
                raw = stream.read(64_001)
        if not raw or len(raw) > 64_000 or b'\0' in raw:
            raise ValueError(f'Automatic script publication needs bounded text: {relative}')
        text = raw.decode('utf-8')
        if relative in reference_changes:
            if path.suffix.lower() not in {'.md', '.txt', '.csv'}:
                raise ValueError(f'Unsupported reference format: {relative}')
            continue
        if relative == 'SKILL.md':
            continue
        if not relative.startswith('scripts/'):
            raise ValueError(f'Unsupported static publication path: {relative}')
        if path.suffix == '.py':
            try:
                compile(text, relative, 'exec', dont_inherit=True)
            except SyntaxError as exc:
                raise ValueError(f'Invalid Python syntax in {relative}, line {exc.lineno}') from exc
        elif path.suffix in {'.sh', '.bash'}:
            # A noninteractive parser with no startup environment reads only
            # stdin. It never evaluates commands, substitutions, or imports.
            result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-n'], input=raw,
                                    capture_output=True, timeout=5, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
            if result.returncode or result.stderr:
                raise ValueError(f'Invalid shell syntax in {relative}')
    if reference_changes:
        _check_reference_snapshot(source, snapshot, reference_changes, changes, authored_skill)


def check_new_script_bundle(snapshot, record, settings):
    """Use the static checks for a new skill with explicitly taught scripts."""
    files = _changed_files(None, snapshot)
    scripts = [relative for relative in files if relative.startswith('scripts/')]
    if (not scripts or len(scripts) > 8 or set(files) != {'SKILL.md', *scripts}
            or any(Path(path).suffix not in {'.py', '.sh', '.bash'} for path in scripts)
            or any(record['candidate_modes_map'][path] != 0o644 for path in scripts)):
        raise ValueError('A new script bundle needs one to eight plain Python or shell scripts')
    _static_checks(None, snapshot, record, settings)
    return scripts


_LOCAL_LINK = re.compile(r'(?<!!)\[[^\]\n]+\]\(([^)]+)\)')
_ADDITIVE_LINK = re.compile(r'\s*(?:[-*]\s+)?\[[^\]\n]+\]\((references/[A-Za-z0-9._/-]+)(?:#[A-Za-z0-9._-]+)?\)\s*')


def _check_reference_snapshot(source, snapshot, changed_references, changes, authored_skill=None):
    """Check local Markdown links and ensure edited references are reachable from SKILL.md."""
    from scripts.utils import parse_frontmatter

    before = (source / 'SKILL.md').read_text(encoding='utf-8')
    after_path = snapshot / 'SKILL.md'
    if authored_skill is None:
        after = after_path.read_text(encoding='utf-8')
    else:
        after = authored_skill.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
    if parse_frontmatter(before, required=True)[0] != parse_frontmatter(after, required=True)[0]:
        raise ValueError('Reference publication must preserve SKILL.md frontmatter')
    if 'SKILL.md' in changes:
        import difflib

        prior_lines = before.splitlines(keepends=True)
        next_lines = after.splitlines(keepends=True)
        inserted = []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=prior_lines, b=next_lines).get_opcodes():
            if tag in {'delete', 'replace'}:
                raise ValueError('Reference publication may only add a link line to SKILL.md')
            if tag == 'insert':
                inserted.extend(line.rstrip('\r\n') for line in next_lines[j1:j2] if line.strip())
        linked = {_ADDITIVE_LINK.fullmatch(line).group(1) for line in inserted
                  if _ADDITIVE_LINK.fullmatch(line)}
        if (len(linked) != len(inserted) or not linked
                or not linked <= set(changed_references)):
            raise ValueError('SKILL.md may only add a Markdown link to a changed reference')

    def local_targets(document, text):
        targets = []
        for raw in _LOCAL_LINK.findall(text):
            value = raw.strip().strip('<>')
            parsed = urlsplit(value)
            if parsed.scheme or parsed.netloc or value.startswith('#'):
                continue
            if parsed.query:
                raise ValueError(f'Unsupported local reference link in {document.relative_to(snapshot)}')
            relative = unquote(parsed.path)
            if not relative:
                continue
            target = (document.parent / relative).resolve()
            if not target.is_relative_to(snapshot.resolve()) or not target.is_file() or target.is_symlink():
                raise ValueError(f'Broken or unsafe local reference link in {document.relative_to(snapshot)}')
            targets.append(target)
        return targets

    start = (snapshot / 'SKILL.md').resolve()
    reachable, pending = set(), [start]
    while pending:
        document = pending.pop()
        if document in reachable:
            continue
        reachable.add(document)
        if document.suffix.lower() in {'.md', '.markdown'}:
            text = after if document == start else document.read_text(encoding='utf-8')
            pending.extend(local_targets(document, text))
    for relative in changed_references:
        path = (snapshot / relative).resolve()
        if path not in reachable:
            raise ValueError(f'Changed reference is not reachable from SKILL.md: {relative}')


def _qualify_ab(config, name, source, snapshot, record, directory, harnesses, inputs, *,
                repeats, timeout, before_model):
    if not inputs:
        raise ValueError('Script A/B needs approved training and independent holdout cases')
    from scripts.learning_script_ab import evaluate_static_pair
    from scripts.learning_worker import families
    from scripts.utils import frontmatter

    train, holdout = inputs['train'], inputs['holdout']
    if (not train or not holdout or {row['id'] for row in train} & {row['id'] for row in holdout}
            or families(train) & families(holdout)):
        raise ValueError('Script A/B requires independent training and holdout cases')
    original_metadata, _ = frontmatter(source / 'SKILL.md', required=True)
    candidate_metadata, _ = frontmatter(snapshot / 'SKILL.md', required=True)
    if original_metadata.get('description') != candidate_metadata.get('description'):
        raise ValueError('Script A/B requires an unchanged skill description. Review selection changes separately.')
    if tree_hash(source) != record['source_hash'] or tree_hash(snapshot) != record['candidate_hash']:
        raise ValueError('Script A/B snapshots differ from the staged revision')
    original = directory / 'baseline' / name
    original.parent.mkdir()
    shutil.copytree(source, original, symlinks=True)
    if tree_hash(original) != record['source_hash']:
        raise ValueError('Source changed while freezing the script A/B baseline')
    protected = set(inputs.get('protected', ()))
    cases = [{**row, 'protect': True} if row['id'] in protected else row for row in train + holdout]
    holdout_ids = {row['id'] for row in holdout}
    comparisons = {}
    independent_gain = False
    for harness, models in harnesses.items():
        result = evaluate_static_pair(
            config, name, {'with_skill': snapshot, 'previous_skill': original},
            cases, directory / harness, harness, models, repeats=repeats, timeout=timeout,
            fixture_base=inputs['fixture_base'], before_model=before_model,
            expected_fixture_hashes=inputs.get('fixture_hashes'),
        )
        comparison = result.get('comparisons', {}).get('previous_skill', {})
        checks = comparison.get('checks', [])
        if (result.get('complete') is not True
                or result.get('snapshot_hashes') != {'with_skill': record['candidate_hash'],
                                                     'previous_skill': record['source_hash']}
                or comparison.get('paired') != len(cases) * repeats
                or not checks or {row['case_id'] for row in checks} != {row['id'] for row in cases}
                or not all(row['deterministic'] for row in checks)):
            raise ValueError(f'Script A/B is incomplete on {harness}')
        if any(row['active_passes'] < row['baseline_passes']
               or (row['protected'] and row['active_passes'] != repeats) for row in checks):
            raise ValueError(f'Script A/B found a regression or failed a protected check on {harness}')
        independent_gain |= any(row['case_id'] in holdout_ids and row['baseline_passes'] == 0
                                and row['active_passes'] == repeats for row in checks)
        comparisons[harness] = comparison
    if not independent_gain:
        raise ValueError('Script A/B did not reproduce an improvement on an independent holdout check')
    if tree_hash(source) != record['source_hash'] or tree_hash(snapshot) != record['candidate_hash']:
        raise ValueError('Script A/B snapshots changed during evaluation')
    return comparisons


def publish_script_draft(config, candidate, settings, *, origin, promotion_guard=None, review_evidence=(),
                         ab_inputs=None, task_context=None, repair_db=None):
    """Apply one exact revision using the existing Learning approval and catalog gate."""
    from scripts.learning import approval_still_current, learning_state, require_model_approval
    from scripts.compliance import require_standard, runner_hash
    from scripts.learning_automation import automation_approval
    from scripts.learning_candidates import _candidate_dir, _save_candidate, apply_candidate, load_candidate
    from scripts.learning_batch import approved_catalog_probe
    from scripts.learning_repairs import confirmation_guard
    from scripts.learning_reflection import collision_roots
    from scripts.learning_worker import RUNNER_ENV, fingerprint, judge_revision, selected_files, source_identity, verify_revision_receipt

    record, snapshot = load_candidate(candidate_id=candidate['id'], state_dir=config['state'])
    name = record['name']
    from_task = 'task_evidence' in (record.get('lesson') or {})
    if from_task and (origin != 'reflect' or task_context is None or promotion_guard is None):
        raise ValueError('Task resources require verified native results from Reflect')
    if record['kind'] != 'revision' or not record.get('requires_manual_apply'):
        raise ValueError('Automatic script publication requires a staged revision with script changes')
    require_standard(snapshot)
    source = Path(record['source_path'])

    def checked_policy(revision=None):
        from scripts.learning_profile import reload_policy

        current = reload_policy(config)
        if not current or current['fingerprint'] != config['fingerprint']:
            raise ValueError('Owner configuration changed before script publication')
        if from_task:
            from scripts.learning_task_review import validate

            db, rows, lesson = task_context
            # During apply use the revision reloaded under the candidate lock.
            validate(db, current, rows, lesson, record if revision is None else revision)
        policy = current.get('automation') or {}
        if not (policy.get('improve') and policy.get('auto_apply')):
            raise ValueError('Automatic script publication requires improve and auto_apply')
        if (origin not in {'scheduled', 'periodic', 'reflect'}
                or (origin == 'reflect' and not policy.get('reflect'))
                or (origin == 'periodic' and (policy.get('periodic_review') or {}).get('mode') != 'improve')):
            raise ValueError('Script publication is outside the approved Learning policy')
        current_settings = current['skills'].get(name)
        if not current_settings or not current_settings.get('editable') or current_settings.get('auto_apply') is False:
            raise ValueError('Automatic script publication needs explicitly approved editable paths and auto_apply')
        if settings.get('editable') != current_settings['editable']:
            raise ValueError('Editable paths changed before script publication')
        live, linked = source_identity(current, current_settings)
        if linked or live != source or record['target_path'] != str(source):
            raise ValueError('Skill source changed before script publication')
        if (current.get('approval') != config.get('approval')
                or current.get('automation_inputs') != config.get('automation_inputs')
                or automation_approval(current) != current.get('automation_inputs')
                or not approval_still_current(current, require_model_approval(current, name=name), name=name)):
            raise ValueError('Owner approval changed before script publication')
        return current, current_settings

    current, current_settings = checked_policy()
    policy = current['automation']
    periodic_harnesses = (policy.get('periodic_review') or {}).get('harnesses') if origin == 'periodic' else None
    from scripts.learning_profile import confirmation_lock, reflection_harnesses, require_publication_policy

    confirm = confirmation_guard(repair_db, config, record, lambda: confirmation_lock(config))
    harnesses = periodic_harnesses or reflection_harnesses(current, current_settings, skill_name=name)
    if not harnesses:
        raise ValueError('No approved harness for script review and catalog verification')

    requires_ab = policy.get('ab_before_apply') is not False
    ab_root = _candidate_dir(config['state'], record['id']) / 'script-ab'
    repeats, timeout = current_settings.get('repeats', 3), current_settings.get('timeout', 180)

    def script_ab_binding():
        return fingerprint({
            'origin': origin, 'skill': name, 'policy': current['fingerprint'],
            'approvals': [current.get('approval'), current.get('automation_inputs')],
            'source': record['source_hash'], 'candidate': record['candidate_hash'],
            'candidate_modes': record['candidate_modes'], 'harnesses': harnesses,
            'repeats': repeats, 'timeout': timeout,
            'runner_settings': {
                harness: {key: models.get(key, os.environ.get(env)) for key, env in RUNNER_ENV[harness].items()}
                for harness, models in harnesses.items()
            },
            'runners': {harness: runner_hash(harness) for harness in harnesses},
            'evaluator': digest(Path(__file__).with_name('learning_script_ab.py')),
        })

    def check_ab_receipt(revision):
        if not requires_ab:
            return
        receipt = revision.get('script_ab') or {}
        path = Path(receipt.get('report', ''))
        if (receipt.get('binding') != script_ab_binding() or receipt.get('status') != 'passed'
                or not path.is_absolute() or path.is_symlink() or ab_root.is_symlink()
                or not path.resolve().is_relative_to(ab_root.resolve())
                or not path.is_file() or digest(path) != receipt.get('report_hash')):
            raise ValueError('A successful text-only script A/B is required for this exact revision')

    if requires_ab and not record.get('script_ab'):
        from scripts.learning_dispatch import validation_workspace
        from scripts.scheduler_opencode import require_runner

        if record['status'] in {'applying', 'applied_checked'}:
            raise ValueError('Interrupted script publication has no text-only A/B receipt')
        require_runner(harnesses)
        _static_checks(source, snapshot, record, current_settings)
        if ab_root.is_symlink():
            raise ValueError('Script A/B artifacts cannot be written through a symlink')
        ab_root.mkdir(mode=0o700, exist_ok=True)
        attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=ab_root))
        source_modes = tree_modes(source)
        ab_binding = script_ab_binding()

        def before_model():
            checked_policy()
            check_inputs = (ab_inputs or {}).get('before_model')
            if check_inputs is not None:
                check_inputs()

        before_model()
        with validation_workspace(attempt):
            comparisons = _qualify_ab(
                current, name, source, snapshot, record, attempt, harnesses, ab_inputs,
                repeats=repeats, timeout=timeout, before_model=before_model,
            )
        before_model()
        if tree_modes(source) != source_modes:
            raise ValueError('Source permissions changed during script A/B')
        report = attempt / 'report.json'
        write_recovery_record(report, {'binding': ab_binding, 'mode': 'text_only',
                                       'source_hash': record['source_hash'], 'candidate_hash': record['candidate_hash'],
                                       'repeats': repeats, 'comparisons': comparisons})
        record['script_ab'] = {'status': 'passed', 'binding': ab_binding, 'source_modes': source_modes,
                               'report': str(report), 'report_hash': digest(report)}
        record = _save_candidate(config['state'], record['id'], record, record['record_revision'])
    check_ab_receipt(record)

    def review(original, staged, revision, receipt):
        latest, approved_settings = checked_policy(revision)
        check_ab_receipt(revision)
        if requires_ab and revision['script_ab']['source_modes'] != tree_modes(original):
            raise ValueError('Source permissions differ from the text-only script A/B baseline')
        _static_checks(original, staged, revision, approved_settings)
        metadata_stamp = revision.get('metadata_stamp')
        intended_skill_mode = revision['candidate_modes_map'].get('SKILL.md')
        if receipt is None:
            directory = _candidate_dir(config['state'], record['id']) / 'revision-reviews'
            if directory.is_symlink():
                raise ValueError('Revision review artifacts cannot be written through a symlink')
            directory.mkdir(mode=0o700, exist_ok=True)
            attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=directory))
            from scripts.learning_experience import holdout_resource_guard

            inputs = selected_files(original, approved_settings['editable'], (),
                                    protected=holdout_resource_guard(latest))
            receipt = judge_revision(latest, name, approved_settings, harnesses, original, staged,
                                     attempt / 'review', scheduled=False, supplied_paths=inputs,
                                     evidence=review_evidence, text_only=True,
                                     metadata_stamp=metadata_stamp, intended_skill_mode=intended_skill_mode,
                                     task_lesson=bool((record.get('lesson') or {}).get('task_evidence')))
        verify_revision_receipt(latest, approved_settings, original, staged, receipt, scheduled=False,
                                metadata_stamp=metadata_stamp, intended_skill_mode=intended_skill_mode)
        return receipt

    @contextmanager
    def guard():
        if from_task:
            from scripts.learning_task_review import publication_lock

            lock = publication_lock(config, task_context[0], promotion_guard)
        else:
            lock = promotion_guard() if promotion_guard is not None else nullcontext()
        with lock:
            checked_policy()
            check_inputs = (ab_inputs or {}).get('before_model')
            if requires_ab and check_inputs is not None:
                check_inputs()
            check_ab_receipt(record)
            yield

    return apply_candidate(candidate_id=record['id'], state_dir=config['state'], project_root=config['root'],
                           collision_roots=collision_roots(current), enrolled_source=source,
                           catalog_probe=approved_catalog_probe(current, harnesses, name),
                           harness='hermes' if config.get('task_profile') is not None else next(iter(harnesses)),
                           promotion_guard=guard, revision_review=review, origin=origin, static_script_review=True,
                           write_consent=require_publication_policy(config),
                           confirmation_guard=confirm,
                           publication_state=learning_state(config['root']))
